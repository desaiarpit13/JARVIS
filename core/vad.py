"""Stateful real-time Silero VAD and auto-end-of-speech detector.

Reuses the Silero VAD ONNX model bundled with ``faster-whisper`` (zero extra
dependencies or downloads) and keeps LSTM hidden state across 512-sample
(32 ms at 16 kHz) frames for low-CPU streaming speech detection.
"""

from collections import deque
import threading

import numpy as np

import config

VAD_SAMPLE_RATE = 16000
_WINDOW_SAMPLES = 512
_CONTEXT_SAMPLES = 64


class StreamingSileroVAD:
    """Incremental 16 kHz Silero VAD preserving (h, c, context) across blocks."""

    def __init__(self, sample_rate: int = VAD_SAMPLE_RATE, model=None) -> None:
        if sample_rate != VAD_SAMPLE_RATE:
            raise ValueError(
                f"StreamingSileroVAD expects {VAD_SAMPLE_RATE} Hz, got {sample_rate}."
            )
        self.sample_rate = sample_rate
        self._model = model
        self._lock = threading.Lock()
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, _CONTEXT_SAMPLES), dtype=np.float32)
        self._leftover = np.zeros(0, dtype=np.float32)

    def _ensure_model(self):
        if self._model is None:
            from faster_whisper.vad import get_vad_model

            self._model = get_vad_model()
        return self._model

    def reset(self) -> None:
        with self._lock:
            self._h = np.zeros((1, 1, 128), dtype=np.float32)
            self._c = np.zeros((1, 1, 128), dtype=np.float32)
            self._context = np.zeros((1, _CONTEXT_SAMPLES), dtype=np.float32)
            self._leftover = np.zeros(0, dtype=np.float32)

    def process(self, pcm16: bytes) -> float:
        """Return max speech probability (0.0..1.0) across complete 512-sample frames."""
        usable = len(pcm16) - (len(pcm16) % 2)
        if usable <= 0:
            return 0.0
        samples = np.frombuffer(pcm16[:usable], dtype=np.int16).astype(np.float32) / 32768.0
        if samples.size == 0:
            return 0.0

        with self._lock:
            model = self._ensure_model()
            audio = (
                np.concatenate([self._leftover, samples])
                if self._leftover.size
                else samples
            )
            num_frames = audio.size // _WINDOW_SAMPLES
            if num_frames == 0:
                self._leftover = audio
                return 0.0
            remainder = audio.size - num_frames * _WINDOW_SAMPLES
            self._leftover = audio[-remainder:].copy() if remainder else np.zeros(0, dtype=np.float32)

            max_prob = 0.0
            for idx in range(num_frames):
                frame = audio[idx * _WINDOW_SAMPLES:(idx + 1) * _WINDOW_SAMPLES].reshape(1, -1)
                inp = np.concatenate([self._context, frame], axis=1)
                out, self._h, self._c = model.session.run(
                    None,
                    {"input": inp, "h": self._h, "c": self._c},
                )
                self._context = frame[:, -_CONTEXT_SAMPLES:]
                prob = float(np.max(out))
                if prob > max_prob:
                    max_prob = prob
            return max_prob


class EndOfSpeechDetector:
    """Decides when a spoken utterance begins and finishes after a short pause."""

    def __init__(self,
                 sample_rate: int = VAD_SAMPLE_RATE,
                 threshold: float = config.AUTO_VAD_THRESHOLD,
                 pre_roll_ms: int = config.AUTO_VAD_PRE_ROLL_MS,
                 min_speech_ms: int = config.AUTO_VAD_MIN_SPEECH_MS,
                 end_silence_s: float = config.AUTO_VAD_END_SILENCE_S,
                 no_speech_timeout_s: float = config.AUTO_VAD_NO_SPEECH_TIMEOUT_S,
                 max_utterance_s: float = config.AUTO_VAD_MAX_UTTERANCE_S,
                 prob_fn=None) -> None:
        self.sample_rate = int(sample_rate)
        self.threshold = float(threshold)
        self.pre_roll_bytes = int(self.sample_rate * 2 * max(0, pre_roll_ms) / 1000)
        self.min_speech_s = max(0.0, float(min_speech_ms) / 1000.0)
        self.end_silence_s = max(0.2, float(end_silence_s))
        self.no_speech_timeout_s = max(0.5, float(no_speech_timeout_s))
        self.max_utterance_s = max(1.0, float(max_utterance_s))
        self._vad = None if prob_fn is not None else StreamingSileroVAD(self.sample_rate)
        self._prob_fn = prob_fn or self._vad.process
        self._pre_roll: deque[bytes] = deque()
        self._pre_roll_len = 0
        self.has_spoken = False
        self.speech_s = 0.0
        self.silence_s = 0.0
        self.elapsed_s = 0.0
        self._utterance_s = 0.0

    def reset(self) -> None:
        self._pre_roll.clear()
        self._pre_roll_len = 0
        self.has_spoken = False
        self.speech_s = 0.0
        self.silence_s = 0.0
        self.elapsed_s = 0.0
        self._utterance_s = 0.0
        if self._vad is not None:
            self._vad.reset()

    def _push_preroll(self, pcm16: bytes) -> None:
        if self.pre_roll_bytes <= 0 or not pcm16:
            return
        self._pre_roll.append(pcm16)
        self._pre_roll_len += len(pcm16)
        while self._pre_roll and self._pre_roll_len > self.pre_roll_bytes:
            dropped = self._pre_roll.popleft()
            self._pre_roll_len -= len(dropped)

    def flush_preroll(self) -> bytes:
        if not self._pre_roll:
            return b""
        data = b"".join(self._pre_roll)
        self._pre_roll.clear()
        self._pre_roll_len = 0
        return data

    def feed(self, pcm16_16k: bytes) -> str:
        """Process one 16 kHz mono 16-bit PCM block.

        Returns one of: ``"waiting"``, ``"speaking"``, ``"complete"``, ``"timeout"``.
        """
        usable = len(pcm16_16k) - (len(pcm16_16k) % 2)
        if usable <= 0:
            return "speaking" if self.has_spoken else "waiting"
        block = pcm16_16k[:usable]
        block_s = usable / (2.0 * self.sample_rate)
        self.elapsed_s += block_s

        prob = float(self._prob_fn(block))
        is_speech = prob >= self.threshold

        if not self.has_spoken:
            self._push_preroll(block)
            if is_speech:
                self.speech_s += block_s
                if self.speech_s >= self.min_speech_s:
                    self.has_spoken = True
                    self.silence_s = 0.0
                    self._utterance_s = self.speech_s
                    return "speaking"
            else:
                self.speech_s = 0.0
            if self.elapsed_s >= self.no_speech_timeout_s:
                return "timeout"
            return "waiting"

        self._utterance_s += block_s
        if is_speech:
            self.silence_s = 0.0
        else:
            self.silence_s += block_s
            if self.silence_s >= self.end_silence_s:
                return "complete"
        if self._utterance_s >= self.max_utterance_s:
            return "complete"
        return "speaking"
