"""Offline text-to-speech: Kokoro-82M ONNX (default) and legacy Windows SAPI.

Both speakers share ``speak(text: str, cancel_event: threading.Event) -> None``,
raise ``TTSError`` on failure, and stop promptly when ``cancel_event`` is set.
``KokoroSpeaker`` streams sentences through a single audio output stream so the
first sentence starts playing while subsequent sentences are synthesized.
"""

import logging
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal

import config

log = logging.getLogger("jarvis")

_SAPI_SCRIPT = (
    "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
    "Add-Type -AssemblyName System.Speech; "
    "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "$synth.Rate = [int]$env:JARVIS_TTS_RATE; "
    "$synth.Volume = [int]$env:JARVIS_TTS_VOLUME; "
    "if ($env:JARVIS_TTS_VOICE) { "
    "try { $synth.SelectVoice($env:JARVIS_TTS_VOICE) } catch {} }; "
    "$text = [Console]::In.ReadToEnd(); "
    "if (-not [string]::IsNullOrWhiteSpace($text)) { $synth.Speak($text) }"
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_LONG_CLAUSE_SPLIT_RE = re.compile(r"(?<=[,;:])\s+")
_MAX_CHUNK_CHARS = config.KOKORO_CHUNK_CHARS
_FIRST_CHUNK_CHARS = config.KOKORO_FIRST_CHUNK_CHARS
_SENTENCE_PAUSE_S = 0.04  # small gap between streamed chunks (no double pause)
_PLAY_BLOCK_FRAMES = 1024


class TTSError(Exception):
    """A speech synthesis problem the user can understand and act on."""


def _split_chunk(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    sub_parts = [s.strip() for s in _LONG_CLAUSE_SPLIT_RE.split(text) if s.strip()]
    chunks: list[str] = []
    buf = ""
    for sub in sub_parts:
        if not buf:
            buf = sub
        elif len(buf) + 1 + len(sub) <= limit:
            buf = f"{buf} {sub}"
        else:
            chunks.append(buf)
            buf = sub
    if buf:
        chunks.append(buf)
    return chunks or [text]


# "$V/R$" is a formula; "$5 to $10" is money, so a digit after the first $ rules it out.
_MATH_RE = re.compile(r"\$\$?(?=[^\d\s$])([^$\n]{1,120}?)(?<=\S)\$\$?(?!\d)")


def _speak_math(match: re.Match) -> str:
    text = re.sub(r"\\frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}", r"\1 over \2", match.group(1))
    text = re.sub(r"\\(?:times|cdot)\b", " times ", text)
    text = re.sub(r"\^\{?2\}?", " squared ", text)
    text = re.sub(r"\^\{?3\}?", " cubed ", text)
    text = text.replace("=", " equals ").replace("/", " over ").replace("^", " to the ")
    return re.sub(r"\s+", " ", re.sub(r"[\\{}_]", " ", text)).strip()


def speakable(text: str) -> str:
    """Drop the formatting a model adds, which would otherwise be read out as symbols."""
    out = _MATH_RE.sub(_speak_math, text)
    out = re.sub(r"\[([^\]]+)\]\(https?://[^)\s]+\)", r"\1", out)
    out = re.sub(r"(\*\*|__|`+)(?=\S)(.+?)(?<=\S)\1", r"\2", out)
    out = re.sub(r"(?m)^\s*(?:#{1,6}|[-*•])\s+", "", out)
    return out if out.strip() else text


def _split_sentences(text: str, max_chars: int = _MAX_CHUNK_CHARS,
                     first_max_chars: int | None = None) -> list[str]:
    """Split text into speakable chunks; chunk 0 can be shorter for low TTFA."""
    cleaned = re.sub(r"\s+", " ", text.strip())
    if not cleaned:
        return []
    first_limit = max_chars if first_max_chars is None else max(20, int(first_max_chars))
    raw_parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(cleaned) if p.strip()]
    chunks: list[str] = []
    for part in raw_parts:
        limit = first_limit if not chunks else max_chars
        chunks.extend(_split_chunk(part, limit))
    return chunks or [cleaned]


def _terminate_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2.0)
    except OSError:
        pass


class KokoroSpeaker:
    """Offline neural TTS via Kokoro-82M INT8 ONNX with pipelined streaming."""

    def __init__(self,
                 model_path: Path | str = config.KOKORO_MODEL_PATH,
                 voices_path: Path | str = config.KOKORO_VOICES_PATH,
                 voice: str = config.KOKORO_VOICE,
                 lang: str = config.KOKORO_LANG,
                 speed: float = config.KOKORO_SPEED,
                 volume: int = config.TTS_VOLUME,
                 cpu_threads: int = config.KOKORO_CPU_THREADS,
                 sentence_pause: float = config.KOKORO_SENTENCE_PAUSE_S,
                 clause_pause: float = config.KOKORO_CLAUSE_PAUSE_S,
                 timeout: float = config.TTS_TIMEOUT_S,
                 engine_loader=None,
                 audio_player=None) -> None:
        self.model_path = Path(model_path)
        self.voices_path = Path(voices_path)
        self.voice = voice
        self.lang = lang
        self.speed = max(0.5, min(2.0, float(speed)))
        self.volume = max(0, min(100, int(volume)))
        self.cpu_threads = max(1, int(cpu_threads))
        self.sentence_pause = max(0.0, float(sentence_pause))
        self.clause_pause = max(0.0, float(clause_pause))
        self.timeout = float(timeout)
        self._engine_loader = engine_loader
        self._audio_player = audio_player
        self._kokoro = None
        self._lock = threading.Lock()
        self._warmed = False

    def _synth(self, text: str):
        text = speakable(text)
        try:
            return self._kokoro.create(
                text,
                voice=self.voice,
                speed=self.speed,
                lang=self.lang,
                sentence_pause=self.sentence_pause,
                clause_pause=self.clause_pause,
            )
        except TypeError:
            # Compatibility with lightweight fake Kokoro engines in unit tests.
            return self._kokoro.create(
                text, voice=self.voice, speed=self.speed, lang=self.lang
            )

    @property
    def is_loaded(self) -> bool:
        return self._kokoro is not None

    def load(self) -> None:
        with self._lock:
            if self._kokoro is not None:
                return
            if self._engine_loader is None:
                if not self.model_path.is_file():
                    raise TTSError(
                        f"Kokoro TTS model not found at {self.model_path}.")
                if not self.voices_path.is_file():
                    raise TTSError(
                        f"Kokoro voices file not found at {self.voices_path}.")
            t0 = time.perf_counter()
            try:
                if self._engine_loader is not None:
                    self._kokoro = self._engine_loader()
                else:
                    import kokoro_onnx
                    import onnxruntime as rt

                    opts = rt.SessionOptions()
                    opts.graph_optimization_level = rt.GraphOptimizationLevel.ORT_ENABLE_ALL
                    opts.intra_op_num_threads = self.cpu_threads
                    opts.inter_op_num_threads = 1
                    sess = rt.InferenceSession(
                        str(self.model_path),
                        sess_options=opts,
                        providers=["CPUExecutionProvider"],
                    )
                    self._kokoro = kokoro_onnx.Kokoro.from_session(
                        sess, str(self.voices_path)
                    )
            except Exception as error:
                raise TTSError(f"Could not load Kokoro TTS: {error}") from error
            log.info(
                "Kokoro TTS loaded in %.2fs (voice=%s, lang=%s, threads=%d)",
                time.perf_counter() - t0, self.voice, self.lang, self.cpu_threads,
            )

    def prewarm(self) -> None:
        """Load and run a tiny warmup synthesis so the first reply starts fast."""
        try:
            self.load()
            with self._lock:
                if self._warmed or self._kokoro is None:
                    return
                self._synth("Hi.")
                self._warmed = True
            log.debug("Kokoro TTS prewarm complete")
        except Exception as error:
            log.warning("Kokoro TTS prewarm skipped: %s", error)

    def _play_stream(self, item_queue: "queue.Queue",
                     cancel_event: threading.Event | None,
                     on_first_audio=None) -> None:
        """Play synthesized sentence arrays seamlessly on one OutputStream."""
        import numpy as np
        import sounddevice as sd

        gain = self.volume / 100.0
        stream = None
        current_sr = 0
        notified = False
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return
                if time.monotonic() >= deadline:
                    raise TTSError(f"Speech playback timed out after {self.timeout:.0f}s.")
                try:
                    item = item_queue.get(timeout=0.05)
                except queue.Empty:
                    continue
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                samples, sample_rate = item
                audio = np.asarray(samples, dtype=np.float32).reshape(-1) * gain
                if audio.size == 0:
                    continue
                sr = int(sample_rate)
                if stream is None or sr != current_sr:
                    if stream is not None:
                        stream.stop()
                        stream.close()
                    stream = sd.OutputStream(samplerate=sr, channels=1, dtype="float32")
                    stream.start()
                    current_sr = sr
                if not notified:
                    notified = True
                    if on_first_audio is not None:
                        on_first_audio()
                for idx in range(0, audio.size, _PLAY_BLOCK_FRAMES):
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    chunk = audio[idx: idx + _PLAY_BLOCK_FRAMES].reshape(-1, 1)
                    stream.write(chunk)
        finally:
            if stream is not None:
                try:
                    stream.stop()
                finally:
                    stream.close()

    def speak(self, text: str, cancel_event: threading.Event | None = None,
              on_first_audio=None) -> None:
        """Synthesize and stream sentences until done, cancelled, or failed."""
        cleaned = text.strip() if isinstance(text, str) else ""
        if not cleaned:
            raise TTSError("Cannot speak empty text.")
        chunks = _split_sentences(
            cleaned,
            max_chars=_MAX_CHUNK_CHARS,
            first_max_chars=_FIRST_CHUNK_CHARS,
        )
        if not chunks:
            return
        self.speak_chunks(chunks, cancel_event=cancel_event, on_first_audio=on_first_audio)

    def speak_chunks(self, chunk_iter, cancel_event: threading.Event | None = None,
                     on_first_audio=None) -> None:
        """Synthesize and stream an iterable/generator of text chunks."""
        if cancel_event is not None and cancel_event.is_set():
            return
        self.load()
        if cancel_event is not None and cancel_event.is_set():
            return

        # Fast path when given a single pre-split chunk with a fake audio_player.
        if self._audio_player is not None and isinstance(chunk_iter, (list, tuple)) and len(chunk_iter) == 1:
            t0 = time.perf_counter()
            try:
                samples, sr = self._synth(chunk_iter[0])
            except Exception as error:
                raise TTSError(f"Kokoro synthesis failed: {error}") from error
            if cancel_event is not None and cancel_event.is_set():
                return
            log.debug("Kokoro single chunk in %.2fs", time.perf_counter() - t0)
            if on_first_audio is not None:
                on_first_audio()
            try:
                self._audio_player(samples, int(sr), cancel_event)
            except Exception as error:
                raise TTSError(f"Kokoro audio playback failed: {error}") from error
            return

        item_queue: queue.Queue = queue.Queue(maxsize=2)
        stop_producer = threading.Event()

        def _put(obj) -> bool:
            while not stop_producer.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    return False
                try:
                    item_queue.put(obj, timeout=0.05)
                    return True
                except queue.Full:
                    continue
            return False

        def _produce() -> None:
            try:
                emitted = 0
                for raw_chunk in chunk_iter:
                    if stop_producer.is_set() or (cancel_event is not None and cancel_event.is_set()):
                        return
                    chunk = raw_chunk.strip() if isinstance(raw_chunk, str) else ""
                    if not chunk:
                        continue
                    t0 = time.perf_counter()
                    samples, sr = self._synth(chunk)
                    if emitted == 0:
                        log.info("Kokoro first-chunk TTFA: %.2fs", time.perf_counter() - t0)
                    elif _SENTENCE_PAUSE_S > 0:
                        import numpy as np

                        pause = np.zeros(int(sr * _SENTENCE_PAUSE_S), dtype=np.float32)
                        if not _put((pause, int(sr))):
                            return
                    if not _put((samples, int(sr))):
                        return
                    emitted += 1
                _put(None)
            except Exception as error:
                _put(TTSError(f"Kokoro synthesis failed: {error}"))

        producer = threading.Thread(target=_produce, daemon=True, name="kokoro-synth")
        producer.start()
        notified = False
        try:
            if self._audio_player is not None:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    try:
                        item = item_queue.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if item is None:
                        return
                    if isinstance(item, Exception):
                        raise item
                    samples, sr = item
                    if not notified:
                        notified = True
                        if on_first_audio is not None:
                            on_first_audio()
                    try:
                        self._audio_player(samples, int(sr), cancel_event)
                    except Exception as error:
                        raise TTSError(f"Kokoro audio playback failed: {error}") from error
            else:
                self._play_stream(item_queue, cancel_event, on_first_audio=on_first_audio)
        finally:
            stop_producer.set()
            producer.join(timeout=2.0)

    def close(self) -> None:
        with self._lock:
            self._kokoro = None
            self._warmed = False


class SapiSpeaker:
    """Legacy offline Windows System.Speech TTS fallback."""

    def __init__(self, voice: str | None = config.TTS_VOICE,
                 rate: int = config.TTS_RATE,
                 volume: int = config.TTS_VOLUME,
                 timeout: float = config.TTS_TIMEOUT_S) -> None:
        self.voice = voice or ""
        self.rate = max(-10, min(10, int(rate)))
        self.volume = max(0, min(100, int(volume)))
        self.timeout = float(timeout)

    def speak(self, text: str, cancel_event: threading.Event | None = None,
              on_first_audio=None) -> None:
        """Speak ``text`` synchronously until done, cancelled, or timed out."""
        cleaned = text.strip() if isinstance(text, str) else ""
        if not cleaned:
            raise TTSError("Cannot speak empty text.")
        if cancel_event is not None and cancel_event.is_set():
            return
        cleaned = speakable(cleaned)

        env = os.environ.copy()
        env["JARVIS_TTS_VOICE"] = self.voice
        env["JARVIS_TTS_RATE"] = str(self.rate)
        env["JARVIS_TTS_VOLUME"] = str(self.volume)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive",
                 "-Command", _SAPI_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=creationflags,
            )
        except OSError as error:
            raise TTSError(f"Could not start Windows speech engine: {error}") from error
        if on_first_audio is not None:
            on_first_audio()

        stderr_chunks: list[bytes] = []

        def _drain_stderr() -> None:
            if proc.stderr is not None:
                try:
                    stderr_chunks.append(proc.stderr.read())
                except OSError:
                    pass

        reader = threading.Thread(target=_drain_stderr, daemon=True)
        reader.start()

        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.write(cleaned.encode("utf-8"))
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass

            deadline = time.monotonic() + self.timeout
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_process(proc)
                    return
                if time.monotonic() >= deadline:
                    _terminate_process(proc)
                    raise TTSError(
                        f"Speech playback timed out after {self.timeout:.0f}s.")
                time.sleep(0.05)

            reader.join(timeout=1.0)
            if cancel_event is not None and cancel_event.is_set():
                return
            if proc.returncode != 0:
                detail = b"".join(stderr_chunks).decode(
                    "utf-8", errors="replace").strip()
                raise TTSError(
                    f"Windows speech engine failed (code {proc.returncode})"
                    + (f": {detail}" if detail else "."))
        finally:
            _terminate_process(proc)


def create_speaker(engine: str | None = None):
    """Build the configured TTS speaker (``kokoro`` or legacy ``sapi``)."""
    selected = (engine or config.TTS_ENGINE).strip().lower()
    if selected == "kokoro":
        return KokoroSpeaker()
    if selected == "sapi":
        return SapiSpeaker()
    raise TTSError(f"Unsupported TTS_ENGINE {selected!r}. Expected 'kokoro' or 'sapi'.")


class SpeechSession(QThread):
    """Runs one TTS playback request off the GUI thread."""

    started_speaking = Signal()
    playback_started = Signal()  # emitted right as first audio frame begins
    finished_speaking = Signal()
    failed = Signal(str)

    def __init__(self, speaker, text: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.speaker = speaker
        self.text = text
        self._cancelled = threading.Event()
        self._playback_notified = False

    def stop(self) -> None:
        """Request immediate cancellation; returns without blocking."""
        self._cancelled.set()

    def _emit_playback_started(self) -> None:
        if not self._playback_notified and not self._cancelled.is_set():
            self._playback_notified = True
            self.playback_started.emit()

    def run(self) -> None:
        try:
            if self._cancelled.is_set():
                return
            self.started_speaking.emit()
            try:
                self.speaker.speak(
                    self.text,
                    self._cancelled,
                    on_first_audio=self._emit_playback_started,
                )
            except TypeError:
                # Compatibility with fake speakers accepting only (text, cancel_event).
                self._emit_playback_started()
                self.speaker.speak(self.text, self._cancelled)
            if not self._cancelled.is_set():
                self.finished_speaking.emit()
        except TTSError as error:
            if not self._cancelled.is_set():
                self.failed.emit(str(error))
        except Exception as error:
            log.exception("TTS playback failed")
            if not self._cancelled.is_set():
                self.failed.emit(f"Speech playback failed: {error}")


class StreamSpeechSession(QThread):
    """Feeds sentence chunks from a live generator directly into Kokoro TTS."""

    playback_started = Signal()
    chunk_text = Signal(str)
    finished_speaking = Signal()
    failed = Signal(str)

    def __init__(self, speaker, chunk_iter, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.speaker = speaker
        self.chunk_iter = chunk_iter
        self._cancelled = threading.Event()
        self._playback_notified = False

    def stop(self) -> None:
        self._cancelled.set()

    def _emit_playback_started(self) -> None:
        if not self._playback_notified and not self._cancelled.is_set():
            self._playback_notified = True
            self.playback_started.emit()

    def run(self) -> None:
        try:
            if self._cancelled.is_set():
                return
            self.speaker.speak_chunks(
                self.chunk_iter,
                cancel_event=self._cancelled,
                on_first_audio=self._emit_playback_started,
            )
            if not self._cancelled.is_set():
                self.finished_speaking.emit()
        except TTSError as error:
            if not self._cancelled.is_set():
                self.failed.emit(str(error))
        except Exception as error:
            log.exception("Streaming TTS playback failed")
            if not self._cancelled.is_set():
                self.failed.emit(f"Speech playback failed: {error}")
