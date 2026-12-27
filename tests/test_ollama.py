"""Unit tests for Phase 4 Ollama integration and safeguards."""

import io
import json
import sys
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from core.assistant import Assistant  # noqa: E402
from core.ollama_client import OllamaClient, OllamaError  # noqa: E402
from interface.state import AssistantState, StateManager  # noqa: E402
from tests.test_voice import (FakeAudioSource, FakeRecognizer, FakeStream,  # noqa: E402
                              _pcm_block, _pump_until)


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None


class OllamaClientTests(unittest.TestCase):
    def test_uses_jarvis_latest_and_maintains_history_limit(self) -> None:
        recorded_requests = []

        def fake_opener(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            recorded_requests.append((req.full_url, body, timeout))
            idx = len(recorded_requests)
            return _FakeHTTPResponse({"message": {"content": f"Reply {idx}"}})

        client = OllamaClient(
            base_url="http://localhost:11434",
            model="jarvis:latest",
            timeout=15.0,
            max_history=20,
            opener=fake_opener,
        )
        self.assertEqual(client.history, [])

        for i in range(12):
            reply = client.ask(f"Question {i}")
            self.assertEqual(reply, f"Reply {i + 1}")

        # 12 turns = 24 messages, trimmed to the 20-message limit.
        self.assertEqual(len(client.history), 20)
        self.assertEqual(client.history[0]["content"], "Question 2")
        self.assertEqual(client.history[-1]["content"], "Reply 12")

        url, body, timeout = recorded_requests[-1]
        self.assertEqual(url, "http://localhost:11434/api/chat")
        self.assertEqual(body["model"], "jarvis:latest")
        self.assertFalse(body["stream"])
        self.assertIs(body["think"], False)
        self.assertEqual(timeout, 15.0)
        self.assertLessEqual(len(body["messages"]), 20)

        # Fresh client simulates fresh application launch with empty history.
        fresh = OllamaClient(opener=fake_opener)
        self.assertEqual(fresh.history, [])

    def test_rejects_empty_prompt(self) -> None:
        client = OllamaClient(opener=lambda *_a, **_kw: None)
        with self.assertRaises(OllamaError):
            client.ask("")
        with self.assertRaises(OllamaError):
            client.ask("   \n\t  ")

    def test_connection_timeout_and_http_errors(self) -> None:
        def refuse(*_a, **_kw):
            raise urllib.error.URLError(ConnectionRefusedError("refused"))

        client = OllamaClient(opener=refuse)
        with self.assertRaises(OllamaError) as ctx:
            client.ask("Hello")
        self.assertIn("Could not connect to Ollama", str(ctx.exception))

        def timeout(*_a, **_kw):
            raise TimeoutError("timed out")

        client = OllamaClient(timeout=5.0, opener=timeout)
        with self.assertRaises(OllamaError) as ctx:
            client.ask("Hello")
        self.assertIn("timed out", str(ctx.exception))

        def http_err(req, **_kw):
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", {},
                io.BytesIO(b'{"error":"model \'jarvis:latest\' not found"}'))

        client = OllamaClient(opener=http_err)
        with self.assertRaises(OllamaError) as ctx:
            client.ask("Hello")
        self.assertIn("jarvis:latest", str(ctx.exception))


class FakeOllamaClient:
    def __init__(self, reply: str = "At your service, Sir.",
                 error: Exception | None = None,
                 gate: threading.Event | None = None) -> None:
        self.reply = reply
        self.error = error
        self.gate = gate
        self.prompts = []

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.gate is not None:
            self.gate.wait(timeout=5.0)
        if self.error is not None:
            raise self.error
        return self.reply


class AssistantOllamaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def test_voice_to_ollama_state_flow(self) -> None:
        stream = FakeStream(
            phrases=[("phrase", "What is the time")],
            final_text="",
        )
        rec = FakeRecognizer(loaded=True, stream_factory=lambda _r: stream)
        src = FakeAudioSource(blocks=[_pcm_block(900)])
        ollama = FakeOllamaClient(reply="It is morning, Sir.")
        states = StateManager()
        assistant = Assistant(states, recognizer=rec,
                              source_factory=lambda: src,
                              ollama_client=ollama)

        seen_states = []
        replies = []
        states.state_changed.connect(seen_states.append)
        assistant.reply.connect(replies.append)

        with patch.object(config, "THINKING_MIN_MS", 20), \
                patch.object(config, "SPEAKING_HOLD_MS", 30):
            assistant.toggle_listening()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.LISTENING))
            assistant.toggle_listening()
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.IDLE))

        self.assertEqual(ollama.prompts, ["What is the time"])
        self.assertEqual(replies, ["It is morning, Sir."])
        self.assertEqual(seen_states, [
            AssistantState.LISTENING,
            AssistantState.THINKING,
            AssistantState.SPEAKING,
            AssistantState.IDLE,
        ])

    def test_prevents_overlapping_requests_and_rejects_empty_prompt(self) -> None:
        gate = threading.Event()
        ollama = FakeOllamaClient(reply="Done.", gate=gate)
        states = StateManager()
        assistant = Assistant(states, recognizer=FakeRecognizer(loaded=True),
                              source_factory=FakeAudioSource,
                              ollama_client=ollama)

        self.assertFalse(assistant.ask_ai("   "))
        self.assertEqual(states.state, AssistantState.IDLE)

        with patch.object(config, "SPEAKING_HOLD_MS", 20):
            t0 = time.monotonic()
            self.assertTrue(assistant.ask_ai("First question"))
            # GUI thread returns immediately while Ollama is blocked.
            self.assertLess(time.monotonic() - t0, 0.2)
            self.assertEqual(states.state, AssistantState.THINKING)

            # Overlapping ask_ai and orb click are ignored while request runs.
            self.assertFalse(assistant.ask_ai("Second question"))
            assistant.toggle_listening()
            self.assertIsNone(assistant._session)

            gate.set()
            self.assertTrue(_pump_until(
                lambda: states.state is AssistantState.IDLE))

        self.assertEqual(ollama.prompts, ["First question"])

    def test_clean_shutdown_during_active_ollama_request(self) -> None:
        gate = threading.Event()
        ollama = FakeOllamaClient(reply="Should not emit", gate=gate)
        states = StateManager()
        assistant = Assistant(states, recognizer=FakeRecognizer(loaded=True),
                              source_factory=FakeAudioSource,
                              ollama_client=ollama)

        replies = []
        assistant.reply.connect(replies.append)

        self.assertTrue(assistant.ask_ai("Long running"))
        session = assistant._reply_session
        self.assertIsNotNone(session)
        self.assertTrue(session.isRunning())

        gate.set()
        assistant.shutdown()
        self.assertFalse(session.isRunning())
        self._app.processEvents()
        self.assertEqual(replies, [])

    def test_ollama_failure_sets_error_state(self) -> None:
        ollama = FakeOllamaClient(
            error=OllamaError("Could not connect to Ollama at http://localhost:11434."))
        states = StateManager()
        assistant = Assistant(states, recognizer=FakeRecognizer(loaded=True),
                              source_factory=FakeAudioSource,
                              ollama_client=ollama)

        errors = []
        assistant.error.connect(errors.append)

        self.assertTrue(assistant.ask_ai("Hello"))
        self.assertTrue(_pump_until(
            lambda: states.state is AssistantState.ERROR))
        self.assertEqual(len(errors), 1)
        self.assertIn("Could not connect", errors[0])


if __name__ == "__main__":
    unittest.main()
