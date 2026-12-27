"""Background thread that joins the microphone to the recognizer.

Supports both streaming recognizers (Vosk ``SpeechRecognizer``) and
utterance-mode recognizers (``WhisperSpeechRecognizer``) through the same
Qt signal interface.
"""

import logging
import threading
import time

from collections import deque

from PySide6.QtCore import QObject, QThread, Signal

import config
from core.audio import (
    MicrophoneError,
    StreamingPCMResampler,
    pcm16_clip_ratio,
    pcm16_peak,
)
from core.speech import RecognitionError
from core.vad import VAD_SAMPLE_RATE, EndOfSpeechDetector

log = logging.getLogger("jarvis")


class ListenSession(QThread):
    """One click-to-click or auto-end recording. Talks to the GUI via signals."""

    mic_opened = Signal()
    partial = Signal(str)   # words so far in the current sentence
    phrase = Signal(str)    # a completed sentence
    hint = Signal(str)      # non-fatal warning / status (e.g. near-silent mic)
    timed_out = Signal()    # no speech heard before auto-end timeout
    failed = Signal(str)    # readable error message

    def __init__(self, source, recognizer, parent: QObject | None = None,
                 auto_end: bool = False,
                 eos_detector: EndOfSpeechDetector | None = None,
                 pre_opened: bool = False) -> None:
        super().__init__(parent)
        self.source = source
        self.recognizer = recognizer
        self.auto_end = bool(auto_end)
        self._eos = eos_detector
        self._pre_opened = bool(pre_opened)
        self._stop = threading.Event()
        self._cancel = threading.Event()

    def stop(self) -> None:
        """Stop recording and finalize transcription; returns immediately."""
        self._stop.set()

    def cancel(self) -> None:
        """Abort recording and skip any remaining transcription immediately."""
        self._cancel.set()
        self._stop.set()

    def run(self) -> None:
        try:
            self.recognizer.load()
            if self._stop.is_set() or self._cancel.is_set():
                return
            if not self._pre_opened:
                self.source.open()
                if self._stop.is_set() or self._cancel.is_set():
                    return
            self.mic_opened.emit()
            stream = self.recognizer.stream(self.source.sample_rate)
            is_streaming = bool(getattr(stream, "supports_streaming", True))
            eos = None
            resampler = None
            native_preroll: deque[bytes] = deque()
            native_preroll_len = 0
            native_preroll_cap = int(
                self.source.sample_rate * 2 * config.AUTO_VAD_PRE_ROLL_MS / 1000
            )
            fed_preroll = False
            if self.auto_end:
                eos = self._eos if self._eos is not None else EndOfSpeechDetector()
                eos.reset()
                resampler = StreamingPCMResampler(self.source.sample_rate, VAD_SAMPLE_RATE)

            last_partial = ""
            near_silent_since: float | None = None
            heard_audio = False
            hint_sent = False
            clip_warned = False
            while not self._stop.is_set():
                data = self.source.read(0.1)
                if data is None:
                    continue
                if not clip_warned and pcm16_clip_ratio(data) >= 0.01:
                    clip_warned = True
                    log.warning(
                        "Microphone input is near clipping (>= %d/32767). "
                        "Consider lowering Windows input volume.",
                        config.MIC_CLIP_PEAK,
                    )
                if not hint_sent and not heard_audio:
                    if pcm16_peak(data) <= config.MIC_NEAR_SILENT_PEAK:
                        now = time.monotonic()
                        if near_silent_since is None:
                            near_silent_since = now
                        elif now - near_silent_since >= config.MIC_NEAR_SILENT_S:
                            hint_sent = True
                            self.hint.emit(
                                "Microphone level is very low. "
                                "Run: python main.py --mic-test")
                    else:
                        heard_audio = True
                        near_silent_since = None

                if eos is not None and resampler is not None:
                    if not fed_preroll and native_preroll_cap > 0:
                        native_preroll.append(data)
                        native_preroll_len += len(data)
                        while native_preroll and native_preroll_len > native_preroll_cap:
                            native_preroll_len -= len(native_preroll.popleft())
                    pcm_16k = resampler.resample(data)
                    status = eos.feed(pcm_16k)
                    if status == "timeout":
                        self.source.close()
                        if not self._cancel.is_set():
                            self.timed_out.emit()
                        return
                    if status == "waiting":
                        continue
                    if not fed_preroll:
                        fed_preroll = True
                        heard_audio = True
                        if self.source.sample_rate == VAD_SAMPLE_RATE:
                            feed_bytes = eos.flush_preroll() or data
                        else:
                            eos.flush_preroll()
                            feed_bytes = b"".join(native_preroll) or data
                        native_preroll.clear()
                        native_preroll_len = 0
                        text = stream.feed(feed_bytes)
                        if text is not None:
                            last_partial = ""
                            self._emit_phrase(text)
                        if status == "complete":
                            break
                        continue
                    if status == "complete":
                        text = stream.feed(data)
                        if text is not None:
                            last_partial = ""
                            self._emit_phrase(text)
                        break

                text = stream.feed(data)
                if text is not None:
                    last_partial = ""
                    if text:
                        heard_audio = True
                    self._emit_phrase(text)
                elif is_streaming and (words := stream.partial()) != last_partial:
                    last_partial = words
                    if words:
                        heard_audio = True
                    self.partial.emit(words)
            self.source.close()             # mic off before the final pass
            if self._cancel.is_set():
                return
            for data in self.source.drain():
                text = stream.feed(data)
                if text is not None:
                    self._emit_phrase(text)
            if not is_streaming and heard_audio:
                self.hint.emit("Transcribing…")
            if is_streaming:
                final_text = stream.finish()
            else:
                final_text = stream.finish(cancel_event=self._cancel)
            if not self._cancel.is_set():
                self._emit_phrase(final_text)
        except (MicrophoneError, RecognitionError) as error:
            if not self._cancel.is_set():
                self.failed.emit(str(error))
        except Exception as error:          # never let the thread die silently
            log.exception("Listening failed")
            if not self._cancel.is_set():
                self.failed.emit(f"Listening failed: {error}")
        finally:
            try:
                self.source.close()
            except Exception:
                log.exception("Could not close the microphone")

    def _emit_phrase(self, text: str) -> None:
        if text:
            self.phrase.emit(text)
