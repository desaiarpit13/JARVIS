"""Unit tests for STT recovery: audio preprocessing, Whisper engine, and integration."""

import array
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QCoreApplication

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from core.assistant import Assistant  # noqa: E402
from core.audio import (  # noqa: E402
    MicrophoneError,
    MicrophoneSource,
    _prefer_wasapi_match,
    pcm16_clip_ratio,
    pcm16_peak,
    pcm16_rms,
    resample_pcm16_to_float32,
)
from core.speech import RecognitionError, SpeechRecognizer  # noqa: E402
from core.whisper_speech import WhisperSpeechRecognizer, create_recognizer  # noqa: E402
from interface.state import AssistantState, StateManager  # noqa: E402
from tests.test_voice import FakeAudioSource, _pcm_block, _pump_until  # noqa: E402


def _sine_pcm(freq_hz: float, sr: int, duration_s: float = 0.5, amp: int = 8000) -> bytes:
    t = np.arange(int(sr * duration_s)) / sr
    sig = (np.sin(2 * np.pi * freq_hz * t) * amp).astype(np.int16)
    return sig.tobytes()


class _FakeWhisperModel:
    def __init__(self, segments=None, language: str = "en", prob: float = 0.94,
                 fail: Exception | None = None) -> None:
        self.segments = segments if segments is not None else [
            SimpleNamespace(text="Hello Jarvis", no_speech_prob=0.05, avg_logprob=-0.2)
        ]
        self.language = language
        self.prob = prob
        self.fail = fail
        self.calls: list[dict] = []

    def transcribe(self, audio, **kwargs):
        self.calls.append({"len": len(audio), **kwargs})
        if self.fail:
            raise self.fail
        info = SimpleNamespace(
            language=self.language,
            language_probability=self.prob,
            duration=len(audio) / 16000.0,
            duration_after_vad=len(audio) / 16000.0,
        )
        return iter(self.segments), info


class AudioPreprocessingTests(unittest.TestCase):
    def test_pcm_metrics_peak_rms_and_clip_ratio(self) -> None:
        pcm = array.array("h", [0, 1000, -32500, 32600]).tobytes()
        self.assertEqual(pcm16_peak(pcm), 32600)
        self.assertGreater(pcm16_rms(pcm), 15000.0)
        self.assertAlmostEqual(pcm16_clip_ratio(pcm, threshold=32000), 0.5)
        self.assertEqual(pcm16_peak(b""), 0)
        self.assertEqual(pcm16_rms(b""), 0.0)

    def test_resample_48k_to_16k_preserves_duration_and_amplitude(self) -> None:
        pcm_48k = _sine_pcm(440.0, sr=48000, duration_s=0.5, amp=10000)
        out = resample_pcm16_to_float32(pcm_48k, src_rate=48000, dst_rate=16000)
        self.assertEqual(out.dtype, np.float32)
        self.assertAlmostEqual(len(out), 8000, delta=200)
        self.assertGreater(float(np.max(np.abs(out))), 0.2)
        self.assertLess(float(np.max(np.abs(out))), 0.5)

    def test_resample_16k_passthrough_and_empty(self) -> None:
        pcm_16k = _sine_pcm(440.0, sr=16000, duration_s=0.25, amp=8000)
        out = resample_pcm16_to_float32(pcm_16k, 16000, 16000)
        self.assertEqual(len(out), 4000)
        self.assertEqual(len(resample_pcm16_to_float32(b"", 48000, 16000)), 0)

    def test_prefer_wasapi_match_uses_prefix(self) -> None:
        devices = [
            (1, "Microphone Array (AMD Audio Dev", "MME"),
            (15, "Microphone Array (AMD Audio Device)", "Windows WASAPI"),
        ]
        with patch.object(config, "MIC_PREFER_WASAPI", True):
            self.assertEqual(_prefer_wasapi_match(None, 1, devices), 15)
        with patch.object(config, "MIC_PREFER_WASAPI", False):
            self.assertEqual(_prefer_wasapi_match(None, 1, devices), 1)

    def test_callback_records_portaudio_status_warning(self) -> None:
        src = MicrophoneSource()
        src._callback(_pcm_block(500), 160, None, "input overflow")
        self.assertEqual(src.status_warnings, 1)
        drained = src.drain()
        self.assertEqual(len(drained), 1)


class WhisperRecognizerTests(unittest.TestCase):
    def test_loads_once_and_reuses_across_utterances(self) -> None:
        load_count = 0
        fake_model = _FakeWhisperModel()

        def loader():
            nonlocal load_count
            load_count += 1
            return fake_model

        rec = WhisperSpeechRecognizer(
            model_name="small", model_loader=loader,
            beam_size=5, cpu_threads=4, language=None, vad_filter=True,
        )
        pcm = _sine_pcm(440.0, 16000, duration_s=0.4, amp=6000)
        self.assertEqual(rec.transcribe_pcm(pcm, 16000), "Hello Jarvis")
        self.assertEqual(rec.transcribe_pcm(pcm, 16000), "Hello Jarvis")
        self.assertEqual(load_count, 1)
        self.assertTrue(rec.is_loaded)
        self.assertEqual(fake_model.calls[0]["beam_size"], 5)
        self.assertIsNone(fake_model.calls[0]["language"])
        self.assertTrue(fake_model.calls[0]["vad_filter"])
        self.assertFalse(fake_model.calls[0]["condition_on_previous_text"])
        self.assertTrue(fake_model.calls[0]["without_timestamps"])
        self.assertEqual(fake_model.calls[0]["initial_prompt"], config.WHISPER_INITIAL_PROMPT)
        self.assertEqual(fake_model.calls[0]["hotwords"], config.WHISPER_HOTWORDS)
        self.assertEqual(config.WHISPER_LANGUAGE, "en")
        self.assertIn("lock my screen", fake_model.calls[0]["initial_prompt"].lower())
        self.assertIsNone(fake_model.calls[0]["hotwords"])  # slower and echoed over hum
        self.assertEqual(fake_model.calls[0]["vad_parameters"]["min_silence_duration_ms"],
                         config.WHISPER_VAD_MIN_SILENCE_MS)
        rec.close()
        self.assertFalse(rec.is_loaded)

    def test_skips_near_silent_and_filters_silence_hallucinations(self) -> None:
        hallucinated = _FakeWhisperModel(segments=[
            SimpleNamespace(text="Thank you.", no_speech_prob=0.95, avg_logprob=-1.5),
            SimpleNamespace(text="Open Notepad", no_speech_prob=0.10, avg_logprob=-0.3),
        ])
        rec = WhisperSpeechRecognizer(model_loader=lambda: hallucinated)
        # Near-silent audio does not invoke transcribe() at all.
        self.assertEqual(rec.transcribe_pcm(_pcm_block(10, 1600), 16000), "")
        self.assertEqual(len(hallucinated.calls), 0)
        self.assertEqual(rec.last_info["skipped"], "near_silent")

        # Real audio drops high-confidence silence hallucination, keeps real text.
        text = rec.transcribe_pcm(_sine_pcm(300.0, 16000, 0.4, 5000), 16000)
        self.assertEqual(text, "Open Notepad")

    def test_missing_offline_model_raises_clear_error(self) -> None:
        rec = WhisperSpeechRecognizer(
            model_name="nonexistent_model_xyz",
            model_dir=ROOT / "assets" / "models" / "missing_dir",
            offline_only=True,
        )
        with self.assertRaises(RecognitionError) as ctx:
            rec.load()
        self.assertIn("not found", str(ctx.exception))

    def test_factory_supports_whisper_and_vosk(self) -> None:
        self.assertIsInstance(create_recognizer("whisper"), WhisperSpeechRecognizer)
        self.assertIsInstance(create_recognizer("vosk"), SpeechRecognizer)
        with self.assertRaises(RecognitionError):
            create_recognizer("unknown_engine")


class ListenerWhisperIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def test_utterance_flow_handles_pauses_and_emits_phrase(self) -> None:
        fake_model = _FakeWhisperModel(
            segments=[SimpleNamespace(text="Open Calculator", no_speech_prob=0.05, avg_logprob=-0.2)],
            language="en",
            prob=0.92,
        )
        rec = WhisperSpeechRecognizer(model_loader=lambda: fake_model, language=None)
        # Simulated speech -> mid-sentence pause -> resumed speech -> tail block.
        blocks = [
            _sine_pcm(300.0, 16000, 0.2, 6000),
            _pcm_block(2, 1600),
            _sine_pcm(350.0, 16000, 0.2, 7000),
        ]
        src = FakeAudioSource(blocks=blocks)
        states = StateManager()
        phrases: list[str] = []
        hints: list[str] = []
        assistant = Assistant(states, recognizer=rec, source_factory=lambda: src)
        assistant.phrase.connect(phrases.append)
        assistant.hint.connect(hints.append)

        with patch.object(config, "THINKING_MIN_MS", 20):
            assistant.toggle_listening()
            self.assertTrue(_pump_until(lambda: states.state is AssistantState.LISTENING))
            _pump_until(lambda: False, timeout=0.08)
            assistant.toggle_listening()
            self.assertTrue(_pump_until(lambda: states.state is AssistantState.IDLE))

        self.assertEqual(phrases, ["Open Calculator"])
        self.assertIn("Transcribing…", hints)
        self.assertTrue(src.closed)
        self.assertEqual(len(fake_model.calls), 1)
        assistant.shutdown()

    def test_cancel_on_shutdown_skips_transcription(self) -> None:
        gate = threading.Event()
        fake_model = _FakeWhisperModel()
        rec = WhisperSpeechRecognizer(model_loader=lambda: fake_model)
        src = FakeAudioSource(blocks=[_sine_pcm(300.0, 16000, 0.2, 6000)])
        states = StateManager()
        phrases: list[str] = []
        assistant = Assistant(states, recognizer=rec, source_factory=lambda: src)
        assistant.phrase.connect(phrases.append)

        assistant.toggle_listening()
        self.assertTrue(_pump_until(lambda: states.state is AssistantState.LISTENING))
        assistant.shutdown()
        self.assertTrue(src.closed)
        self.assertEqual(len(fake_model.calls), 0)
        self.assertEqual(phrases, [])
        gate.set()

    def test_prevents_duplicate_listening_sessions_and_handles_transcribe_error(self) -> None:
        fake_model = _FakeWhisperModel(fail=RuntimeError("boom"))
        rec = WhisperSpeechRecognizer(model_loader=lambda: fake_model)
        src = FakeAudioSource(blocks=[_sine_pcm(300.0, 16000, 0.2, 6000)])
        states = StateManager()
        errors: list[str] = []
        assistant = Assistant(states, recognizer=rec, source_factory=lambda: src)
        assistant.error.connect(errors.append)

        assistant.toggle_listening()
        first = assistant._session
        self.assertTrue(_pump_until(lambda: states.state is AssistantState.LISTENING))
        # Direct start_listening while active must not spawn a duplicate session.
        assistant.start_listening()
        self.assertIs(assistant._session, first)

        assistant.toggle_listening()
        self.assertTrue(_pump_until(lambda: states.state is AssistantState.ERROR))
        self.assertEqual(len(errors), 1)
        self.assertIn("boom", errors[0])
        assistant.shutdown()


if __name__ == "__main__":
    unittest.main()
