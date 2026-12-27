"""Unit tests for Phase 2 voice recognition using fake audio and recognizers."""

import array
import queue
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
from core.audio import MicrophoneError  # noqa: E402
from interface.state import AssistantState, StateManager  # noqa: E402


def _pcm_block(amplitude: int, samples: int = 160) -> bytes:
    return array.array("h", [amplitude] * samples).tobytes()


def _pump_until(predicate, timeout: float = 3.0) -> bool:
    app = QCoreApplication.instance()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


class FakeStream:
    def __init__(self, phrases=None, final_text: str = "") -> None:
        self._phrases = list(phrases or [])
        self._final_text = final_text
        self._partial = ""

    def feed(self, _data: bytes):
        if self._phrases:
            item = self._phrases.pop(0)
            if isinstance(item, tuple):
                kind, text = item
                if kind == "partial":
                    self._partial = text
                    return None
                if kind == "phrase":
                    self._partial = ""
                    return text
        return None

    def partial(self) -> str:
        return self._partial

    def finish(self) -> str:
        return self._final_text


class FakeRecognizer:
    def __init__(self, loaded: bool = True, load_gate: threading.Event | None = None,
                 stream_factory=None) -> None:
        self.is_loaded = loaded
        self.load_gate = load_gate
        self.stream_factory = stream_factory or (lambda _rate: FakeStream())
        self.load_calls = 0

    def load(self) -> None:
        self.load_calls += 1
        if self.load_gate is not None:
            self.load_gate.wait(timeout=5.0)
        self.is_loaded = True

    def stream(self, sample_rate: int) -> FakeStream:
        return self.stream_factory(sample_rate)


class FakeAudioSource:
    def __init__(self, blocks=None, open_error: Exception | None = None,
                 read_error: Exception | None = None) -> None:
        self.sample_rate = 16000
        self.opened = False
        self.closed = False
        self._open_error = open_error
        self._read_error = read_error
        self._queue: queue.Queue[bytes] = queue.Queue()
        for b in (blocks or []):
            self._queue.put(b)

    def push(self, block: bytes) -> None:
        self._queue.put(block)

    def open(self) -> None:
        if self._open_error is not None:
            raise self._open_error
        self.opened = True

    def read(self, timeout: float = 0.1) -> bytes | None:
        if self._read_error is not None:
            raise self._read_error
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> list[bytes]:
        items = []
        while not self._queue.empty():
            items.append(self._queue.get_nowait())
        return items

    def close(self) -> None:
        self.closed = True


class VoicePhase2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def _make_assistant(self, recognizer, sources):
        states = StateManager()
        it = iter(sources)
        assistant = Assistant(states, recognizer=recognizer,
                              source_factory=lambda: next(it))
        return states, assistant

    def test_click_start_stop_states_and_phrases(self) -> None:
        stream = FakeStream(
            phrases=[("partial", "hello"), ("phrase", "hello jarvis")],
            final_text="done",
        )
        rec = FakeRecognizer(loaded=True, stream_factory=lambda _r: stream)
        src = FakeAudioSource(blocks=[_pcm_block(1000), _pcm_block(1000)])
        states, assistant = self._make_assistant(rec, [src])

        seen_states = []
        partials = []
        phrases = []
        states.state_changed.connect(seen_states.append)
        assistant.partial.connect(partials.append)
        assistant.phrase.connect(phrases.append)

        with patch.object(config, "THINKING_MIN_MS", 30):
            assistant.toggle_listening()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.LISTENING))
            self.assertTrue(_pump_until(lambda: "hello jarvis" in phrases))

            assistant.toggle_listening()
            self.assertEqual(states.state, AssistantState.THINKING)
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.IDLE))

        self.assertTrue(src.opened)
        self.assertTrue(src.closed)
        self.assertIn("hello", partials)
        self.assertEqual(phrases, ["hello jarvis", "done"])
        self.assertEqual(seen_states, [
            AssistantState.LISTENING,
            AssistantState.THINKING,
            AssistantState.IDLE,
        ])

    def test_error_on_disconnect_then_retry(self) -> None:
        rec = FakeRecognizer(loaded=True)
        bad_src = FakeAudioSource(
            read_error=MicrophoneError("The microphone stopped sending audio."))
        good_src = FakeAudioSource(blocks=[_pcm_block(800)])
        states, assistant = self._make_assistant(rec, [bad_src, good_src])

        errors = []
        assistant.error.connect(errors.append)

        with patch.object(config, "THINKING_MIN_MS", 30):
            assistant.toggle_listening()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.ERROR))
            self.assertEqual(len(errors), 1)
            self.assertIn("stopped sending audio", errors[0])

            # Clicking again retries and recovers.
            assistant.toggle_listening()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.LISTENING))
            assistant.toggle_listening()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.IDLE))

        self.assertTrue(bad_src.closed)
        self.assertTrue(good_src.opened)
        self.assertTrue(good_src.closed)

    def test_stop_while_model_is_loading(self) -> None:
        gate = threading.Event()
        rec = FakeRecognizer(loaded=False, load_gate=gate)
        src = FakeAudioSource()
        states, assistant = self._make_assistant(rec, [src])

        seen_states = []
        states.state_changed.connect(seen_states.append)

        with patch.object(config, "THINKING_MIN_MS", 30):
            t0 = time.monotonic()
            assistant.toggle_listening()
            # UI thread returns immediately without waiting for model load.
            self.assertLess(time.monotonic() - t0, 0.2)
            self.assertEqual(states.state, AssistantState.THINKING)

            # Second click while still loading requests stop.
            assistant.toggle_listening()
            self.assertEqual(states.state, AssistantState.THINKING)

            gate.set()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.IDLE))

        self.assertFalse(src.opened)
        self.assertNotIn(AssistantState.LISTENING, seen_states)

    def test_near_silent_mic_shows_hint_and_keeps_listening(self) -> None:
        rec = FakeRecognizer(loaded=True)
        src = FakeAudioSource()
        states, assistant = self._make_assistant(rec, [src])

        hints = []
        errors = []
        assistant.hint.connect(hints.append)
        assistant.error.connect(errors.append)

        with patch.object(config, "MIC_NEAR_SILENT_PEAK", 50), \
                patch.object(config, "MIC_NEAR_SILENT_S", 0.05), \
                patch.object(config, "THINKING_MIN_MS", 30):
            assistant.toggle_listening()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.LISTENING))

            # Feed near-silent blocks (amplitude 10 out of 32767) over > 0.05s.
            for _ in range(4):
                src.push(_pcm_block(10))
                _pump_until(lambda: False, timeout=0.03)

            self.assertTrue(_pump_until(lambda: len(hints) == 1))
            self.assertIn("--mic-test", hints[0])
            self.assertEqual(states.state, AssistantState.LISTENING)
            self.assertEqual(errors, [])

            assistant.toggle_listening()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.IDLE))

    def test_pause_after_speech_does_not_trigger_near_silent_hint(self) -> None:
        rec = FakeRecognizer(loaded=True)
        src = FakeAudioSource()
        states, assistant = self._make_assistant(rec, [src])

        hints = []
        assistant.hint.connect(hints.append)

        with patch.object(config, "MIC_NEAR_SILENT_PEAK", 50), \
                patch.object(config, "MIC_NEAR_SILENT_S", 0.05), \
                patch.object(config, "THINKING_MIN_MS", 30):
            assistant.toggle_listening()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.LISTENING))

            # Normal speech audio first, followed by a quiet pause > 0.05s.
            src.push(_pcm_block(1000))
            _pump_until(lambda: False, timeout=0.03)
            for _ in range(4):
                src.push(_pcm_block(10))
                _pump_until(lambda: False, timeout=0.03)

            assistant.toggle_listening()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.IDLE))

        self.assertEqual(hints, [])

    def test_shutdown_stops_background_thread_cleanly(self) -> None:
        rec = FakeRecognizer(loaded=True)
        src = FakeAudioSource()
        states, assistant = self._make_assistant(rec, [src])

        assistant.toggle_listening()
        self.assertTrue(_pump_until(
            lambda: states.state is AssistantState.LISTENING))
        session = assistant._session
        self.assertIsNotNone(session)
        self.assertTrue(session.isRunning())

        assistant.shutdown()
        self.assertFalse(session.isRunning())
        self.assertTrue(src.closed)


if __name__ == "__main__":
    unittest.main()
