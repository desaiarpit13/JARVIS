"""Unit tests for Phase 5 offline text-to-speech (TTS) integration."""

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from core.assistant import Assistant  # noqa: E402
from core.tts import SapiSpeaker, TTSError  # noqa: E402
from interface.state import AssistantState, StateManager  # noqa: E402
from tests.test_ollama import FakeOllamaClient  # noqa: E402
from tests.test_voice import FakeAudioSource, FakeRecognizer, _pump_until  # noqa: E402


class FakeSpeaker:
    def __init__(self, error: Exception | None = None,
                 gate: threading.Event | None = None) -> None:
        self.error = error
        self.gate = gate
        self.spoken: list[str] = []
        self.started = threading.Event()
        self.cancelled = False

    def speak(self, text: str, cancel_event: threading.Event | None = None) -> None:
        self.spoken.append(text)
        self.started.set()
        if self.gate is not None:
            while not self.gate.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    self.cancelled = True
                    return
                time.sleep(0.01)
        if cancel_event is not None and cancel_event.is_set():
            self.cancelled = True
            return
        if self.error is not None:
            raise self.error


class SapiSpeakerTests(unittest.TestCase):
    def test_rejects_empty_text(self) -> None:
        speaker = SapiSpeaker()
        with self.assertRaises(TTSError):
            speaker.speak("")
        with self.assertRaises(TTSError):
            speaker.speak("   \n  ")

    def test_pre_cancelled_does_not_spawn_process(self) -> None:
        speaker = SapiSpeaker()
        cancel = threading.Event()
        cancel.set()
        with patch("core.tts.subprocess.Popen") as popen:
            speaker.speak("Hello", cancel)
            popen.assert_not_called()

    def test_clamps_rate_and_volume(self) -> None:
        speaker = SapiSpeaker(voice=None, rate=99, volume=-5)
        self.assertEqual(speaker.voice, "")
        self.assertEqual(speaker.rate, 10)
        self.assertEqual(speaker.volume, 0)


class AssistantTTSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def _make_assistant(self, speaker=None, ollama=None):
        states = StateManager()
        assistant = Assistant(
            states,
            recognizer=FakeRecognizer(loaded=True),
            source_factory=FakeAudioSource,
            ollama_client=ollama,
            speaker=speaker,
        )
        return states, assistant

    def test_speaks_normal_ai_response_and_returns_to_idle(self) -> None:
        ollama = FakeOllamaClient(reply="At your service, Sir.")
        speaker = FakeSpeaker()
        states, assistant = self._make_assistant(speaker=speaker, ollama=ollama)

        seen_states = []
        replies = []
        states.state_changed.connect(seen_states.append)
        assistant.reply.connect(replies.append)

        with patch.object(config, "TTS_ENABLED", True):
            self.assertTrue(assistant.ask_ai("Are you online?"))
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.IDLE
                and assistant._speech_session is None))

        self.assertEqual(replies, ["At your service, Sir."])
        self.assertEqual(speaker.spoken, ["At your service, Sir."])
        self.assertEqual(seen_states, [
            AssistantState.THINKING,
            AssistantState.SPEAKING,
            AssistantState.IDLE,
        ])

    def test_empty_response_is_ignored(self) -> None:
        speaker = FakeSpeaker()
        states, assistant = self._make_assistant(speaker=speaker)

        self.assertFalse(assistant.speak(""))
        self.assertFalse(assistant.speak("   "))
        self.assertEqual(speaker.spoken, [])
        self.assertEqual(states.state, AssistantState.IDLE)

    def test_playback_completion_waits_for_worker_and_ui_stays_responsive(self) -> None:
        gate = threading.Event()
        speaker = FakeSpeaker(gate=gate)
        states, assistant = self._make_assistant(speaker=speaker)

        t0 = time.monotonic()
        self.assertTrue(assistant.speak("Testing playback."))
        # Returns immediately without blocking the GUI thread.
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertTrue(speaker.started.wait(timeout=2.0))
        self.assertTrue(_pump_until(lambda: states.state is AssistantState.SPEAKING))

        # Still SPEAKING until worker actually completes.
        _pump_until(lambda: False, timeout=0.1)
        self.assertEqual(states.state, AssistantState.SPEAKING)

        gate.set()
        self.assertTrue(_pump_until(
            lambda: states.state is AssistantState.IDLE
            and assistant._speech_session is None))

    def test_stop_interruption_via_orb_click(self) -> None:
        gate = threading.Event()
        speaker = FakeSpeaker(gate=gate)
        states, assistant = self._make_assistant(speaker=speaker)

        self.assertTrue(assistant.speak("Long sentence to interrupt."))
        self.assertTrue(speaker.started.wait(timeout=2.0))
        self.assertTrue(_pump_until(lambda: states.state is AssistantState.SPEAKING))

        # Clicking the orb while speaking interrupts playback.
        assistant.toggle_listening()
        self.assertTrue(_pump_until(
            lambda: states.state is AssistantState.IDLE
            and assistant._speech_session is None))
        self.assertTrue(speaker.cancelled)
        self.assertIsNone(assistant._session)

    def test_tts_failure_preserves_reply_and_returns_to_idle(self) -> None:
        ollama = FakeOllamaClient(reply="Systems are nominal.")
        speaker = FakeSpeaker(error=TTSError("Audio output unavailable."))
        states, assistant = self._make_assistant(speaker=speaker, ollama=ollama)

        replies = []
        errors = []
        tts_errors = []
        assistant.reply.connect(replies.append)
        assistant.error.connect(errors.append)
        assistant.tts_error.connect(tts_errors.append)

        with patch.object(config, "TTS_ENABLED", True):
            self.assertTrue(assistant.ask_ai("Status?"))
            self.assertTrue(_pump_until(
                lambda: len(tts_errors) == 1
                and states.state is AssistantState.IDLE
                and assistant._speech_session is None))

        self.assertEqual(replies, ["Systems are nominal."])
        self.assertEqual(errors, [])
        self.assertIn("Audio output unavailable", tts_errors[0])

    def test_no_overlapping_playback_or_requests(self) -> None:
        gate = threading.Event()
        speaker = FakeSpeaker(gate=gate)
        ollama = FakeOllamaClient(reply="Ignored")
        states, assistant = self._make_assistant(speaker=speaker, ollama=ollama)

        self.assertTrue(assistant.speak("First utterance."))
        self.assertTrue(speaker.started.wait(timeout=2.0))

        # Overlapping speak() and ask_ai() are rejected while speaking.
        self.assertFalse(assistant.speak("Second utterance."))
        self.assertFalse(assistant.ask_ai("New question"))
        self.assertEqual(speaker.spoken, ["First utterance."])

        gate.set()
        self.assertTrue(_pump_until(
            lambda: states.state is AssistantState.IDLE
            and assistant._speech_session is None))

    def test_clean_shutdown_during_active_playback(self) -> None:
        gate = threading.Event()
        speaker = FakeSpeaker(gate=gate)
        states, assistant = self._make_assistant(speaker=speaker)

        self.assertTrue(assistant.speak("Speaking during exit."))
        self.assertTrue(speaker.started.wait(timeout=2.0))
        session = assistant._speech_session
        self.assertIsNotNone(session)
        self.assertTrue(session.isRunning())

        assistant.shutdown()
        self.assertFalse(session.isRunning())
        self.assertTrue(speaker.cancelled)


class KokoroSpeakerTests(unittest.TestCase):
    def test_loads_once_reuses_and_cancels_cleanly(self) -> None:
        from core.tts import KokoroSpeaker, SapiSpeaker, create_speaker

        loads = 0
        played = []

        class FakeKokoro:
            def create(self, text, voice, speed, lang):
                return ([0.1, -0.1, 0.2], 24000)

        def loader():
            nonlocal loads
            loads += 1
            return FakeKokoro()

        spk = KokoroSpeaker(
            voice="bm_george", lang="en-gb", speed=1.0,
            engine_loader=loader,
            audio_player=lambda s, sr, _c: played.append((len(s), sr)),
        )
        spk.speak("Hello Sir.")
        spk.speak("Second sentence.")
        self.assertEqual(loads, 1)
        self.assertTrue(spk.is_loaded)
        self.assertEqual(played, [(3, 24000), (3, 24000)])

        ev = threading.Event()
        ev.set()
        spk.speak("Should not play.", cancel_event=ev)
        self.assertEqual(len(played), 2)
        spk.close()
        self.assertFalse(spk.is_loaded)

        self.assertIsInstance(create_speaker("kokoro"), KokoroSpeaker)
        self.assertIsInstance(create_speaker("sapi"), SapiSpeaker)
        with self.assertRaises(TTSError):
            create_speaker("unknown_tts")

    def test_missing_model_and_empty_text_raise_tts_error(self) -> None:
        from core.tts import KokoroSpeaker

        spk = KokoroSpeaker(
            model_path=ROOT / "assets" / "models" / "kokoro" / "missing.onnx",
            voices_path=ROOT / "assets" / "models" / "kokoro" / "missing.bin",
        )
        with self.assertRaises(TTSError):
            spk.speak("")
        with self.assertRaises(TTSError):
            spk.speak("Hello")

    def test_split_sentences_and_long_clauses(self) -> None:
        from core.tts import _split_sentences

        self.assertEqual(
            _split_sentences("Hello Sir. How are you? Ready!"),
            ["Hello Sir.", "How are you?", "Ready!"],
        )
        long_text = (
            "First we inspect the voltage regulator output carefully, "
            "then we measure the ripple across the filter capacitor, "
            "and finally we verify the switching waveform under full load conditions."
        )
        chunks = _split_sentences(long_text, max_chars=90)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(all(len(c) <= 95 for c in chunks))

    def test_streams_first_sentence_before_second_finishes_and_cancels(self) -> None:
        from core.tts import KokoroSpeaker

        events = []
        second_gate = threading.Event()
        cancel = threading.Event()

        class StagedKokoro:
            def __init__(self):
                self.count = 0

            def create(self, text, voice, speed, lang):
                self.count += 1
                events.append(("synth", self.count, text))
                if self.count == 2:
                    second_gate.wait(timeout=2.0)
                return ([0.1, 0.2], 24000)

        def player(samples, sr, _c):
            if len(samples) == 2:
                events.append(("play", 1))
                # First sentence MUST play before second sentence is released!
                self.assertFalse(second_gate.is_set())
                cancel.set()
                second_gate.set()

        spk = KokoroSpeaker(engine_loader=StagedKokoro, audio_player=player)
        spk.prewarm()
        spk.speak("First sentence. Second sentence. Third sentence.", cancel_event=cancel)
        # First chunk played immediately while chunk 2 was still blocked.
        self.assertIn(("play", 1), events)
        synth_texts = [e[2] for e in events if e[0] == "synth"]
        self.assertNotIn("Third sentence.", synth_texts)

    def test_prewarm_runs_once_and_swallows_errors(self) -> None:
        from core.tts import KokoroSpeaker

        calls = 0

        class WarmKokoro:
            def create(self, text, voice, speed, lang):
                nonlocal calls
                calls += 1
                return ([0.0], 24000)

        spk = KokoroSpeaker(engine_loader=WarmKokoro)
        spk.prewarm()
        spk.prewarm()
        self.assertEqual(calls, 1)

        bad = KokoroSpeaker(
            model_path=ROOT / "assets" / "models" / "kokoro" / "nope.onnx",
            voices_path=ROOT / "assets" / "models" / "kokoro" / "nope.bin",
        )
        bad.prewarm()  # must not raise


if __name__ == "__main__":
    unittest.main()
