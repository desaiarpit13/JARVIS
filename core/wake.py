"""Offline low-CPU wake-word detector ('Hey Jarvis') using Vosk grammar mode.

Reuses the already-cached ``vosk-model-small-en-in-0.4`` model with a tiny
restricted vocabulary so standby listening uses ~3% of one CPU core with zero
extra dependencies or downloads.
"""

import json
import logging
import re
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal

import config
from core.audio import MicrophoneError, StreamingPCMResampler
from core.speech import RecognitionError

log = logging.getLogger("jarvis")

WAKE_SAMPLE_RATE = 16000
_CHIME_SAMPLE_RATE = 24000


def _normalize_phrase(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def play_wake_chime() -> None:
    """Play a soft, non-blocking ~80 ms dual-tone wake confirmation chime."""
    def _play() -> None:
        try:
            import numpy as np
            import sounddevice as sd

            sr = _CHIME_SAMPLE_RATE
            n1 = int(sr * 0.04)
            n2 = int(sr * 0.05)
            t1 = np.arange(n1, dtype=np.float32) / sr
            t2 = np.arange(n2, dtype=np.float32) / sr
            env1 = np.sin(np.pi * np.linspace(0.0, 1.0, n1, dtype=np.float32))
            env2 = np.sin(np.pi * np.linspace(0.0, 1.0, n2, dtype=np.float32))
            tone1 = 0.14 * env1 * np.sin(2.0 * np.pi * 660.0 * t1)
            tone2 = 0.16 * env2 * np.sin(2.0 * np.pi * 880.0 * t2)
            audio = np.concatenate([tone1, tone2]).astype(np.float32)
            sd.play(audio, samplerate=sr, blocking=True)
        except Exception:
            log.debug("Wake chime skipped", exc_info=True)

    threading.Thread(target=_play, daemon=True, name="wake-chime").start()


class WakeWordDetector:
    """Restricted-grammar offline Vosk wake-word detector."""

    def __init__(self,
                 model_dir: Path | str = config.SPEECH_MODEL_DIR,
                 phrases: tuple[str, ...] = config.WAKE_PHRASES,
                 sample_rate: int = WAKE_SAMPLE_RATE,
                 recognizer_factory=None) -> None:
        self.model_dir = Path(model_dir)
        self.phrases = tuple(_normalize_phrase(p) for p in phrases if p.strip())
        self.sample_rate = int(sample_rate)
        self._recognizer_factory = recognizer_factory
        self._model = None
        self._rec = None
        self._lock = threading.Lock()
        self._triggered = False

    @property
    def is_loaded(self) -> bool:
        return self._rec is not None

    def load(self) -> None:
        with self._lock:
            if self._rec is not None:
                return
            if self._recognizer_factory is not None:
                self._rec = self._recognizer_factory(self.sample_rate, self.phrases)
                return
            if not (self.model_dir / "am" / "final.mdl").is_file():
                raise RecognitionError(
                    f"Wake-word model not found in {self.model_dir}. "
                    "See README.md, 'Speech models'."
                )
            t0 = time.perf_counter()
            try:
                import vosk

                vosk.SetLogLevel(-1)
                self._model = vosk.Model(str(self.model_dir))
                grammar = json.dumps([*self.phrases, "[unk]"])
                self._rec = vosk.KaldiRecognizer(self._model, self.sample_rate, grammar)
            except Exception as error:
                raise RecognitionError(
                    f"Could not load wake-word model: {error}"
                ) from error
            log.info("Wake-word detector loaded in %.2fs (%s)",
                     time.perf_counter() - t0, ", ".join(self.phrases))

    def reset(self) -> None:
        with self._lock:
            self._triggered = False
            if self._rec is not None and hasattr(self._rec, "Reset"):
                try:
                    self._rec.Reset()
                except Exception:
                    pass

    def _match_phrase(self, text: str) -> str | None:
        norm = _normalize_phrase(text)
        if not norm:
            return None
        for phrase in self.phrases:
            if re.search(rf"(?:^|\s){re.escape(phrase)}(?:\s|$)", norm):
                return phrase
        return None

    def feed(self, pcm16_16k: bytes) -> str | None:
        """Feed mono 16-bit 16 kHz PCM; returns matched phrase once per utterance."""
        if not pcm16_16k or len(pcm16_16k) < 2:
            return None
        self.load()
        with self._lock:
            if self._rec is None:
                return None
            if self._rec.AcceptWaveform(pcm16_16k):
                result_text = json.loads(self._rec.Result()).get("text", "")
                hit = self._match_phrase(result_text)
                if hit and not self._triggered:
                    self._triggered = True
                    return hit
                # Utterance boundary completed; allow future wake hits.
                self._triggered = False
                return None
            if self._triggered:
                return None
            partial_text = json.loads(self._rec.PartialResult()).get("partial", "")
            hit = self._match_phrase(partial_text)
            if hit:
                self._triggered = True
                return hit
            return None

    def close(self) -> None:
        with self._lock:
            self._rec = None
            self._model = None
            self._triggered = False


class WakeSession(QThread):
    """Continuously listens in standby for 'Hey Jarvis' off the GUI thread.

    On a wake hit, hands off the already-open ``MicrophoneSource`` so no audio
    is dropped between the wake phrase and a single-breath command.
    """

    woke = Signal(str, object)   # (matched_phrase, open MicrophoneSource)
    failed = Signal(str)

    def __init__(self, source, detector: WakeWordDetector,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.source = source
        self.detector = detector
        self._cancel = threading.Event()
        self._handed_off = False

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            self.detector.load()
            if self._cancel.is_set():
                return
            self.detector.reset()
            self.source.open()
            if self._cancel.is_set():
                return
            resampler = StreamingPCMResampler(self.source.sample_rate, WAKE_SAMPLE_RATE)
            while not self._cancel.is_set():
                data = self.source.read(0.1)
                if data is None:
                    continue
                pcm16 = resampler.resample(data)
                if not pcm16:
                    continue
                hit = self.detector.feed(pcm16)
                if hit and not self._cancel.is_set():
                    self._handed_off = True
                    self.woke.emit(hit, self.source)
                    return
        except (MicrophoneError, RecognitionError) as error:
            if not self._cancel.is_set():
                self.failed.emit(str(error))
        except Exception as error:
            log.exception("Wake-word standby failed")
            if not self._cancel.is_set():
                self.failed.emit(f"Wake-word listener failed: {error}")
        finally:
            if not self._handed_off:
                try:
                    self.source.close()
                except Exception:
                    log.exception("Could not close standby microphone")
