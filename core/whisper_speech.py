"""Offline multilingual faster-whisper recognizer (matches core/speech.py API).

Loads the cached CTranslate2 INT8 model once off the UI thread and reuses it
across all subsequent utterances. Uses band-limited resampling (via PyAV) when
the microphone runs at 44.1/48 kHz and speech-preserving Silero VAD so normal
mid-sentence pauses and initial/final syllables are kept intact.
"""

import logging
import re
import threading
import time
from pathlib import Path

import config
from core.audio import pcm16_peak, resample_pcm16_to_float32
from core.speech import RecognitionError, SpeechRecognizer

log = logging.getLogger("jarvis")

WHISPER_SAMPLE_RATE = 16000


# What Whisper writes over silence and hum; it learned them from video subtitles.
_SUBTITLE_NOISE_RE = re.compile(
    r"^(?:thanks?(?: you)?(?: so much| very much)? for (?:watching|listening)|please (?:like and )?subscribe.*|"
    r"subtitles? (?:by|provided by).*|see you (?:in the )?next (?:time|video)|.*amara\.org.*)$", re.IGNORECASE)


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def _is_not_speech(text: str, prompt: str | None) -> str:
    """Name the reason when ``text`` was invented by the model, else return ""."""
    words = _words(text)
    if not words:
        return "empty"
    if _SUBTITLE_NOISE_RE.match(text.strip().rstrip(".!")):
        return "subtitle_noise"
    if len(words) >= 8 and len(set(words)) <= max(2, len(words) // 5):
        return "repetition"
    if prompt and len(words) >= 4 and text.count(",") >= 2:
        # The vocabulary list read back word for word is an echo of the prompt.
        if f" {' '.join(words)} " in f" {' '.join(_words(prompt))} ":
            return "prompt_echo"
    return ""


def _is_model_cached(model_name: str, download_root: Path) -> bool:
    repo_dir = download_root / f"models--Systran--faster-whisper-{model_name}"
    if repo_dir.exists() and any(repo_dir.glob("snapshots/*/model.bin")):
        return True
    # Also support passing a direct local model folder containing model.bin.
    direct = Path(model_name)
    return direct.is_dir() and (direct / "model.bin").is_file()


class WhisperSpeechRecognizer:
    """Persistent CPU INT8 faster-whisper recognizer (English & Hinglish)."""

    def __init__(self,
                 model_name: str = config.WHISPER_MODEL_NAME,
                 model_dir: Path | str = config.WHISPER_MODEL_DIR,
                 compute_type: str = config.WHISPER_COMPUTE_TYPE,
                 cpu_threads: int = config.WHISPER_CPU_THREADS,
                 beam_size: int = config.WHISPER_BEAM_SIZE,
                 language: str | None = config.WHISPER_LANGUAGE,
                 vad_filter: bool = config.WHISPER_VAD_FILTER,
                 vad_min_silence_ms: int = config.WHISPER_VAD_MIN_SILENCE_MS,
                 vad_speech_pad_ms: int = config.WHISPER_VAD_SPEECH_PAD_MS,
                 condition_on_previous_text: bool = config.WHISPER_CONDITION_ON_PREVIOUS_TEXT,
                 without_timestamps: bool = config.WHISPER_WITHOUT_TIMESTAMPS,
                 initial_prompt: str | None = config.WHISPER_INITIAL_PROMPT,
                 hotwords: str | None = config.WHISPER_HOTWORDS,
                 offline_only: bool = config.WHISPER_OFFLINE_ONLY,
                 model_loader=None) -> None:
        self.model_name = model_name
        self.model_dir = Path(model_dir)
        self.compute_type = compute_type
        self.cpu_threads = max(1, int(cpu_threads))
        self.beam_size = max(1, int(beam_size))
        self.language = language
        self.vad_filter = bool(vad_filter)
        self.vad_min_silence_ms = int(vad_min_silence_ms)
        self.vad_speech_pad_ms = int(vad_speech_pad_ms)
        self.condition_on_previous_text = bool(condition_on_previous_text)
        self.without_timestamps = bool(without_timestamps)
        self.initial_prompt = initial_prompt
        self.hotwords = hotwords
        self.offline_only = bool(offline_only)
        self._model_loader = model_loader
        self._model = None
        self._lock = threading.Lock()
        self.last_info: dict = {}

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            if self.offline_only and self._model_loader is None:
                if not _is_model_cached(self.model_name, self.model_dir):
                    raise RecognitionError(
                        f"Whisper model '{self.model_name}' not found in "
                        f"{self.model_dir}. Download it once with "
                        f"tools/test_whisper.py --model {self.model_name}."
                    )
            t0 = time.perf_counter()
            try:
                if self._model_loader is not None:
                    self._model = self._model_loader()
                else:
                    from faster_whisper import WhisperModel

                    self.model_dir.mkdir(parents=True, exist_ok=True)
                    self._model = WhisperModel(
                        self.model_name,
                        device="cpu",
                        compute_type=self.compute_type,
                        cpu_threads=self.cpu_threads,
                        download_root=str(self.model_dir),
                        local_files_only=self.offline_only,
                    )
            except Exception as error:
                raise RecognitionError(
                    f"Could not load Whisper model '{self.model_name}': {error}"
                ) from error
            log.info(
                "Whisper '%s' loaded in %.2fs (cpu, %s, threads=%d)",
                self.model_name, time.perf_counter() - t0,
                self.compute_type, self.cpu_threads,
            )

    def stream(self, sample_rate: int) -> "WhisperUtteranceStream":
        self.load()
        return WhisperUtteranceStream(self, sample_rate)

    def transcribe_pcm(self, pcm: bytes, sample_rate: int,
                       cancel_event: threading.Event | None = None) -> str:
        """Transcribe a complete mono 16-bit PCM utterance offline."""
        if cancel_event is not None and cancel_event.is_set():
            return ""
        if not pcm or len(pcm) < 2:
            self.last_info = {"skipped": "empty"}
            return ""
        peak = pcm16_peak(pcm)
        if peak <= config.MIC_NEAR_SILENT_PEAK:
            self.last_info = {"skipped": "near_silent", "peak": peak}
            return ""

        self.load()
        if cancel_event is not None and cancel_event.is_set():
            return ""

        audio = resample_pcm16_to_float32(pcm, sample_rate, WHISPER_SAMPLE_RATE)
        if audio.size == 0:
            self.last_info = {"skipped": "empty"}
            return ""

        vad_params = (
            {
                "min_silence_duration_ms": self.vad_min_silence_ms,
                "speech_pad_ms": self.vad_speech_pad_ms,
            }
            if self.vad_filter else None
        )
        t0 = time.perf_counter()
        try:
            segments, info = self._model.transcribe(
                audio,
                beam_size=self.beam_size,
                language=self.language,
                vad_filter=self.vad_filter,
                vad_parameters=vad_params,
                condition_on_previous_text=self.condition_on_previous_text,
                without_timestamps=self.without_timestamps,
                initial_prompt=self.initial_prompt,
                hotwords=self.hotwords,
            )
            parts: list[str] = []
            scores: list[float] = []
            for seg in segments:
                if cancel_event is not None and cancel_event.is_set():
                    return ""
                # Drop high-confidence silence hallucinations.
                if (getattr(seg, "no_speech_prob", 0.0) > 0.85
                        and getattr(seg, "avg_logprob", 0.0) < -1.0):
                    continue
                cleaned = seg.text.strip()
                if cleaned:
                    parts.append(cleaned)
                    scores.append(float(getattr(seg, "avg_logprob", 0.0)))
        except Exception as error:
            raise RecognitionError(f"Whisper transcription failed: {error}") from error

        latency = time.perf_counter() - t0
        text = " ".join(parts)
        invented = _is_not_speech(text, f"{self.initial_prompt or ''} {self.hotwords or ''}") if text else ""
        if invented:
            log.info("Ignored a transcription that was not speech (%s)", invented)
            text = ""
        self.last_info = {
            "model": self.model_name,
            "language": getattr(info, "language", ""),
            "language_probability": round(
                float(getattr(info, "language_probability", 0.0)), 3
            ),
            "duration_s": round(float(getattr(info, "duration", 0.0)), 2),
            "duration_after_vad_s": round(
                float(getattr(info, "duration_after_vad", 0.0)), 2
            ),
            "latency_s": round(latency, 3),
            "peak": peak,
            "rejected": invented,
            "confidence": round(sum(scores) / len(scores), 2) if scores else None,
        }
        # Numbers only: they show a quiet microphone or poor audio without recording what was said.
        logging.getLogger("jarvis.actions").info(
            "SPEECH audio_s=%.2f speech_s=%.2f peak=%d confidence=%s latency_s=%.2f words=%d rejected=%s",
            self.last_info["duration_s"], self.last_info["duration_after_vad_s"], peak,
            self.last_info["confidence"], latency, len(text.split()), invented or "no")
        log.info(
            "Whisper [%s p=%.2f] %.2fs audio -> %.2fs latency: %s",
            self.last_info["language"],
            self.last_info["language_probability"],
            self.last_info["duration_s"],
            latency,
            text or "<empty>",
        )
        return text

    def close(self) -> None:
        """Release the loaded model reference explicitly on shutdown."""
        with self._lock:
            self._model = None


class WhisperUtteranceStream:
    """Buffers one click-to-click recording and transcribes on finish()."""

    supports_streaming = False

    def __init__(self, recognizer: WhisperSpeechRecognizer, sample_rate: int) -> None:
        self._recognizer = recognizer
        self.sample_rate = sample_rate
        self._chunks: list[bytes] = []

    def feed(self, data: bytes) -> str | None:
        if data:
            self._chunks.append(data)
        return None

    def partial(self) -> str:
        return ""

    def finish(self, cancel_event: threading.Event | None = None) -> str:
        pcm = b"".join(self._chunks)
        self._chunks.clear()
        return self._recognizer.transcribe_pcm(
            pcm, self.sample_rate, cancel_event=cancel_event
        )


def create_recognizer(engine: str | None = None):
    """Build the configured STT recognizer (``whisper`` or legacy ``vosk``)."""
    selected = (engine or config.STT_ENGINE).strip().lower()
    if selected == "whisper":
        return WhisperSpeechRecognizer()
    if selected == "vosk":
        return SpeechRecognizer(config.SPEECH_MODEL_DIR)
    raise RecognitionError(
        f"Unsupported STT_ENGINE {selected!r}. Expected 'whisper' or 'vosk'."
    )
