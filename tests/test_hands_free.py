"""Unit tests for hands-free wake word, auto-end-of-speech, streaming Ollama, and synced TTS."""

import io
import json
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
from core.listener import ListenSession  # noqa: E402
from core.ollama_client import OllamaClient  # noqa: E402
from core.tts import KokoroSpeaker, TTSError, _split_sentences  # noqa: E402
from core.vad import EndOfSpeechDetector  # noqa: E402
from core.wake import WakeWordDetector  # noqa: E402
from interface.state import AssistantState, StateManager  # noqa: E402
from tests.test_voice import FakeAudioSource, FakeRecognizer, FakeStream, _pcm_block, _pump_until  # noqa: E402


def _block(ms: int = 100, amp: int = 500) -> bytes:
    samples = int(16000 * ms / 1000)
    return _pcm_block(amp, samples)


class _FakeVoskRec:
    def __init__(self, events: list[tuple[bool, str]]) -> None:
        self._events = list(events)
        self._current = (False, "")
        self.reset_count = 0

    def AcceptWaveform(self, _data: bytes) -> bool:
        self._current = self._events.pop(0) if self._events else (False, "")
        return self._current[0]

    def Result(self) -> str:
        return json.dumps({"text": self._current[1]})

    def PartialResult(self) -> str:
        return json.dumps({"partial": self._current[1]})

    def Reset(self) -> None:
        self.reset_count += 1


class _FakeSyncedSpeaker:
    def __init__(self, delay_s: float = 0.08, fail: bool = False) -> None:
        self.delay_s = delay_s
        self.fail = fail
        self.spoken: list[str] = []
        self.gate = threading.Event()

    def speak(self, text: str, cancel_event: threading.Event | None = None,
              on_first_audio=None) -> None:
        self.spoken.append(text)
        deadline = time.monotonic() + self.delay_s
        while time.monotonic() < deadline and not self.gate.is_set():
            if cancel_event is not None and cancel_event.is_set():
                return
            time.sleep(0.005)
        if self.fail:
            raise TTSError("audio device busy")
        if on_first_audio is not None:
            on_first_audio()
        time.sleep(0.02)

    def close(self) -> None:
        pass


class _FakeStreamingSpeaker:
    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.first_audio_called = threading.Event()

    def speak_chunks(self, chunk_iter, cancel_event=None, on_first_audio=None) -> None:
        for chunk in chunk_iter:
            if cancel_event is not None and cancel_event.is_set():
                return
            self.chunks.append(chunk)
            if not self.first_audio_called.is_set():
                self.first_audio_called.set()
                if on_first_audio is not None:
                    on_first_audio()
        time.sleep(0.02)

    def speak(self, text: str, cancel_event=None, on_first_audio=None) -> None:
        self.speak_chunks([text], cancel_event=cancel_event, on_first_audio=on_first_audio)

    def close(self) -> None:
        pass


class _FakeStreamOllama:
    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens

    def ask_stream(self, _prompt: str, on_chunk=None, cancel_event=None) -> str:
        # Use real sentence splitting logic via OllamaClient over a fake HTTP stream.
        body = "".join(
            json.dumps({"message": {"content": t}, "done": False}) + "\n"
            for t in self.tokens
        ) + json.dumps({"done": True}) + "\n"

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                self.close()

        client = OllamaClient(opener=lambda _req, timeout=None: _FakeResp(body.encode("utf-8")))
        return client.ask_stream("test", on_chunk=on_chunk, cancel_event=cancel_event)


class EndOfSpeechTests(unittest.TestCase):
    def test_timeout_when_no_speech(self) -> None:
        eos = EndOfSpeechDetector(
            threshold=0.5, min_speech_ms=150, end_silence_s=0.4,
            no_speech_timeout_s=0.6, prob_fn=lambda _b: 0.1,
        )
        statuses = [eos.feed(_block(200)) for _ in range(3)]
        self.assertEqual(statuses, ["waiting", "waiting", "timeout"])

    def test_brief_spike_ignored_and_pause_completes(self) -> None:
        probs = iter([
            0.1, 0.9, 0.1,          # 100ms noise spike (< 150ms min_speech) ignored
            0.9, 0.9,               # real speech begins -> speaking
            0.1, 0.9,               # short 100ms mid-sentence pause stays speaking
            0.1, 0.1, 0.1, 0.1,     # 400ms trailing silence -> complete
        ])
        eos = EndOfSpeechDetector(
            threshold=0.5, pre_roll_ms=300, min_speech_ms=150,
            end_silence_s=0.4, no_speech_timeout_s=5.0,
            prob_fn=lambda _b: next(probs),
        )
        results = [eos.feed(_block(100)) for _ in range(11)]
        self.assertEqual(results[:4], ["waiting", "waiting", "waiting", "waiting"])
        self.assertEqual(results[4], "speaking")
        self.assertEqual(results[5:10], ["speaking"] * 5)
        self.assertEqual(results[10], "complete")
        preroll = eos.flush_preroll()
        self.assertGreater(len(preroll), 0)

    def test_max_utterance_cap_completes(self) -> None:
        eos = EndOfSpeechDetector(
            threshold=0.5, min_speech_ms=100, end_silence_s=1.0,
            max_utterance_s=1.0, prob_fn=lambda _b: 0.95,
        )
        statuses = [eos.feed(_block(200)) for _ in range(6)]
        self.assertEqual(statuses[-1], "complete")


class WakeWordDetectorTests(unittest.TestCase):
    def test_matches_once_per_utterance_and_resets_after_boundary(self) -> None:
        seen_phrases = []
        fake_rec = _FakeVoskRec([
            (False, "hello"),
            (False, "hey jarvis"),
            (False, "hey jarvis"),       # debounced duplicate partial
            (True, "hey jarvis"),        # final of same utterance -> still debounced
            (False, "hey jarvis"),       # new utterance -> triggers again!
        ])

        def factory(_sr, phrases):
            seen_phrases.append(phrases)
            return fake_rec

        det = WakeWordDetector(phrases=("hey jarvis", "ok jarvis"), recognizer_factory=factory)
        det.load()
        self.assertEqual(seen_phrases, [("hey jarvis", "ok jarvis")])

        b = _block(100)
        self.assertIsNone(det.feed(b))
        self.assertEqual(det.feed(b), "hey jarvis")
        self.assertIsNone(det.feed(b))
        self.assertIsNone(det.feed(b))
        self.assertEqual(det.feed(b), "hey jarvis")


class SplitSentenceLatencyTests(unittest.TestCase):
    def test_first_chunk_is_shorter_than_later_chunks(self) -> None:
        text = (
            "Good morning sir, I have checked your battery and system memory, "
            "and everything is running smoothly without any warnings right now. "
            "Let me know which application you would like me to open next."
        )
        chunks = _split_sentences(text, max_chars=150, first_max_chars=60)
        self.assertGreaterEqual(len(chunks), 3)
        self.assertLessEqual(len(chunks[0]), 60)


class OllamaStreamTests(unittest.TestCase):
    def test_streams_sentences_and_buffers_json_actions(self) -> None:
        # Normal prose streams sentence chunks early.
        chunks: list[str] = []
        client = _FakeStreamOllama(["Hello sir. ", "Your battery is at 80%. ", "Ready."])
        full = client.ask_stream("status", on_chunk=chunks.append)
        self.assertEqual(chunks, ["Hello sir.", "Your battery is at 80%.", "Ready."])
        self.assertEqual(full, "Hello sir. Your battery is at 80%. Ready.")

        # JSON Windows-control reply must NEVER emit TTS chunks.
        json_chunks: list[str] = []
        json_client = _FakeStreamOllama(['{"action": ', '"open_app", ', '"params": {"name": "paint"}}'])
        jfull = json_client.ask_stream("open paint", on_chunk=json_chunks.append)
        self.assertEqual(json_chunks, [])
        self.assertEqual(json.loads(jfull)["action"], "open_app")


class HandsFreeAndCaptionSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def test_caption_waits_for_first_audio_frame(self) -> None:
        speaker = _FakeSyncedSpeaker(delay_s=0.15)
        states = StateManager()
        replies: list[str] = []
        with patch.object(config, "TTS_ENABLED", True):
            assistant = Assistant(states, speaker=speaker)
            assistant.reply.connect(replies.append)
            self.assertTrue(assistant.speak("All systems operational."))
            # Before first audio frame arrives: still THINKING, caption NOT shown yet!
            _pump_until(lambda: False, timeout=0.04)
            self.assertEqual(replies, [])
            self.assertIs(states.state, AssistantState.THINKING)

            # Once playback begins: SPEAKING and caption emitted together!
            speaker.gate.set()
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            self.assertEqual(replies, ["All systems operational."])
            self.assertTrue(_pump_until(lambda: states.state is AssistantState.IDLE))
            assistant.shutdown()

    def test_caption_still_shown_if_tts_fails_before_audio(self) -> None:
        speaker = _FakeSyncedSpeaker(delay_s=0.02, fail=True)
        states = StateManager()
        replies: list[str] = []
        tts_errors: list[str] = []
        with patch.object(config, "TTS_ENABLED", True):
            assistant = Assistant(states, speaker=speaker)
            assistant.reply.connect(replies.append)
            assistant.tts_error.connect(tts_errors.append)
            self.assertTrue(assistant.speak("Fallback reply."))
            self.assertTrue(_pump_until(lambda: len(replies) == 1 and len(tts_errors) == 1))
            self.assertEqual(replies, ["Fallback reply."])
            assistant.shutdown()

    def test_listen_session_auto_end_and_timeout(self) -> None:
        # Auto-end completes on silence without manual stop().
        probs = iter([0.9, 0.9, 0.1, 0.1, 0.1])
        eos = EndOfSpeechDetector(
            threshold=0.5, min_speech_ms=100, end_silence_s=0.3,
            no_speech_timeout_s=5.0, prob_fn=lambda _b: next(probs, 0.1),
        )
        src = FakeAudioSource([_block(100, 1200) for _ in range(5)])
        stream = FakeStream(phrases=[("phrase", "lock my screen")])
        rec = FakeRecognizer(loaded=True, stream_factory=lambda _r: stream)
        session = ListenSession(src, rec, auto_end=True, eos_detector=eos)
        phrases: list[str] = []
        session.phrase.connect(phrases.append)
        session.start()
        self.assertTrue(_pump_until(lambda: session.isFinished(), timeout=2.0))
        self.assertEqual(phrases, ["lock my screen"])
        self.assertTrue(src.closed)

        # Silent timeout emits timed_out without invoking Whisper finish().
        eos_timeout = EndOfSpeechDetector(
            threshold=0.5, min_speech_ms=100, end_silence_s=0.3,
            no_speech_timeout_s=0.5, prob_fn=lambda _b: 0.05,
        )
        src2 = FakeAudioSource([_block(200, 10) for _ in range(4)])
        rec2 = FakeRecognizer(loaded=True, stream_factory=lambda _r: FakeStream())
        session2 = ListenSession(src2, rec2, auto_end=True, eos_detector=eos_timeout)
        timed_out: list[bool] = []
        session2.timed_out.connect(lambda: timed_out.append(True))
        session2.start()
        self.assertTrue(_pump_until(lambda: session2.isFinished(), timeout=2.0))
        self.assertEqual(timed_out, [True])
        self.assertTrue(src2.closed)

    def test_wake_to_command_to_streaming_tts_and_resume(self) -> None:
        wake_rec = _FakeVoskRec([(False, "hey jarvis")])
        wake_det = WakeWordDetector(
            phrases=("hey jarvis",),
            recognizer_factory=lambda _sr, _ph: wake_rec,
        )
        # First source serves wake hit, then hands off directly to command capture!
        sources: list[FakeAudioSource] = []

        def source_factory():
            src = FakeAudioSource([_block(100, 1200) for _ in range(10)])
            sources.append(src)
            return src

        eos_probs = iter([0.9, 0.9, 0.1, 0.1, 0.1])
        ollama = _FakeStreamOllama(["Hello sir. ", "Everything is ready."])
        speaker = _FakeStreamingSpeaker()
        states = StateManager()
        phrases: list[str] = []
        replies: list[str] = []

        with patch.object(config, "TTS_ENABLED", True), \
                patch.object(config, "WAKE_WORD_ENABLED", True), \
                patch.object(config, "WAKE_PLAY_CHIME", False), \
                patch.object(config, "WAKE_COOLDOWN_S", 0.02):
            assistant = Assistant(
                states,
                recognizer=FakeRecognizer(
                    loaded=True,
                    stream_factory=lambda _r: FakeStream(phrases=[("phrase", "how are you")]),
                ),
                source_factory=source_factory,
                ollama_client=ollama,
                speaker=speaker,
                wake_detector=wake_det,
                eos_factory=lambda: EndOfSpeechDetector(
                    threshold=0.5, min_speech_ms=100, end_silence_s=0.3,
                    no_speech_timeout_s=5.0, prob_fn=lambda _b: next(eos_probs, 0.1),
                ),
            )
            assistant.phrase.connect(phrases.append)
            assistant.reply.connect(replies.append)

            assistant.start_wake_standby()
            self.assertTrue(_pump_until(lambda: len(phrases) == 1, timeout=3.0))
            self.assertEqual(phrases, ["how are you"])
            self.assertTrue(_pump_until(lambda: len(speaker.chunks) == 2, timeout=3.0))
            self.assertTrue(_pump_until(lambda: states.state is AssistantState.IDLE, timeout=3.0))
            self.assertEqual(speaker.chunks, ["Hello sir.", "Everything is ready."])
            self.assertTrue(len(replies) >= 1)
            self.assertEqual(replies[-1], "Hello sir. Everything is ready.")
            # Wake standby resumes after cooldown!
            self.assertTrue(_pump_until(lambda: assistant._wake_session is not None, timeout=2.0))
            assistant.shutdown()


if __name__ == "__main__":
    unittest.main()
