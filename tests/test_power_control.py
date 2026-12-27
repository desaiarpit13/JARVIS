"""Automated tests for secure Windows power/session control & hands-free confirmation.

All Win32 power operations are strictly mocked — no real shutdown, restart,
sleep, hibernation, or lock is ever performed by this suite.
"""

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
from core.audio import MicrophoneError  # noqa: E402
from core.power_confirmation import (  # noqa: E402
    ConfirmationState,
    ConfirmationVerdict,
    PowerConfirmationMachine,
    classify_confirmation_response,
)
from core.tts import TTSError  # noqa: E402
from core.vad import EndOfSpeechDetector  # noqa: E402
from core.wake import WakeWordDetector  # noqa: E402
from core.windows import (  # noqa: E402
    ActionRequest,
    ActionStatus,
    PowerApiError,
    PowerCapabilities,
    PowerController,
    PowerOperation,
    WindowsController,
    parse_direct_command,
    parse_llm_action,
)
from interface.state import AssistantState, StateManager  # noqa: E402
from tests.test_voice import FakeAudioSource, FakeRecognizer, FakeStream, _pcm_block, _pump_until  # noqa: E402


def _block(ms: int = 100, amp: int = 1200) -> bytes:
    return _pcm_block(amp, int(16000 * ms / 1000))


class FakePowerBackend:
    def __init__(self, caps: PowerCapabilities | None = None,
                 fail_with: PowerApiError | None = None) -> None:
        self.caps = caps or PowerCapabilities(
            sleep_supported=True,
            hibernate_supported=True,
            hibernate_file_present=True,
            hibernate_enabled_policy=True,
            modern_standby=True,
        )
        self.fail_with = fail_with
        self.calls: list[str] = []

    def get_capabilities(self) -> PowerCapabilities:
        return self.caps

    def shutdown(self, delay_s: int = 15) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append(f"shutdown:{delay_s}")

    def restart(self, delay_s: int = 15) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append(f"restart:{delay_s}")

    def sleep(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append("sleep")

    def hibernate(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append("hibernate")

    def lock(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append("lock")

    def abort_shutdown(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append("abort")


class _FakeSpeakerWithEvents:
    """Tracks exact TTS start/end timestamps so tests verify mic opens ONLY after TTS finishes."""

    def __init__(self, duration_s: float = 0.08, fail_on_call: int | None = None) -> None:
        self.duration_s = duration_s
        self.fail_on_call = fail_on_call
        self.spoken: list[str] = []
        self.events: list[tuple[str, float, str]] = []
        self.speaking_now = threading.Event()
        self._call_count = 0

    def speak(self, text: str, cancel_event: threading.Event | None = None,
              on_first_audio=None) -> None:
        self._call_count += 1
        self.spoken.append(text)
        if self.fail_on_call == self._call_count:
            raise TTSError("TTS synthesis failed")
        self.speaking_now.set()
        self.events.append(("tts_start", time.monotonic(), text))
        if on_first_audio is not None:
            on_first_audio()
        deadline = time.monotonic() + self.duration_s
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                self.speaking_now.clear()
                return
            time.sleep(0.005)
        self.events.append(("tts_end", time.monotonic(), text))
        self.speaking_now.clear()

    def close(self) -> None:
        pass


class _TrackedAudioSource(FakeAudioSource):
    def __init__(self, blocks: list[bytes], event_log: list[tuple[str, float, str]] | None = None,
                 speaker_flag: threading.Event | None = None,
                 fail_open: bool = False) -> None:
        super().__init__(blocks)
        self._event_log = event_log
        self._speaker_flag = speaker_flag
        self._fail_open = fail_open
        self.opened_while_speaking = False

    def open(self) -> None:
        if self._speaker_flag is not None and self._speaker_flag.is_set():
            self.opened_while_speaking = True
        if self._event_log is not None:
            self._event_log.append(("mic_open", time.monotonic(), ""))
        if self._fail_open:
            raise MicrophoneError("Microphone unplugged during confirmation.")
        super().open()


class _FakeVoskRec:
    def __init__(self, events: list[tuple[bool, str]]) -> None:
        self._events = list(events)
        self._current = (False, "")

    def AcceptWaveform(self, _data: bytes) -> bool:
        self._current = self._events.pop(0) if self._events else (False, "")
        return self._current[0]

    def Result(self) -> str:
        return json.dumps({"text": self._current[1]})

    def PartialResult(self) -> str:
        return json.dumps({"partial": self._current[1]})

    def Reset(self) -> None:
        pass


class PowerParsingAndSafetyTests(unittest.TestCase):
    def test_natural_voice_variations_for_all_five_operations(self) -> None:
        cases = [
            ("Jarvis, shut down my computer.", "shutdown_pc"),
            ("Jarvis, turn off the computer.", "shutdown_pc"),
            ("Hey Jarvis, power off my pc", "shutdown_pc"),
            ("Jarvis, restart the system.", "restart_pc"),
            ("Jarvis, reboot my computer.", "restart_pc"),
            ("Jarvis, put the computer to sleep.", "sleep_pc"),
            ("go to sleep", "sleep_pc"),
            ("Jarvis, hibernate my computer.", "hibernate_pc"),
            ("put my laptop into hibernation", "hibernate_pc"),
            ("Jarvis, lock my computer.", "lock_screen"),
            ("Jarvis, lock the screen.", "lock_screen"),
            ("cancel shutdown", "cancel_shutdown"),
            ("abort restart", "cancel_shutdown"),
            ("cancel sleep", "cancel_shutdown"),
        ]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(
                    parse_direct_command(phrase),
                    ActionRequest("run_command", {"name": expected}),
                )

    def test_dangerous_command_confusion_never_triggers_power_action(self) -> None:
        safe_ignored = [
            "Don't shut down",
            "Do not restart my computer",
            "Should I restart?",
            "What happens if I shut down?",
            "Restart later",
            "Shut down in 5 minutes",
            "Turn off my computer tomorrow",
            "How do I hibernate my computer?",
            "Why did my computer restart?",
            "Never lock my screen",
            "Can I sleep my laptop?",
            "What does hibernate do?",
        ]
        for phrase in safe_ignored:
            with self.subTest(phrase=phrase):
                self.assertIsNone(parse_direct_command(phrase))

    def test_llm_cannot_bypass_confirmation_or_trigger_on_dangerous_prompt(self) -> None:
        # Even if Ollama outputs a strict power_action JSON for a question/negation, reject it!
        raw_shutdown = json.dumps({"action": "power_action", "params": {"operation": "shutdown"}})
        self.assertIsNone(parse_llm_action(raw_shutdown, user_prompt="What happens if I shut down?"))
        self.assertIsNone(parse_llm_action(raw_shutdown, user_prompt="Don't shut down"))
        self.assertIsNone(parse_llm_action(raw_shutdown, user_prompt="Restart later"))

        # Even if a valid LLM JSON reaches WindowsController, PowerController ALWAYS gates it!
        backend = FakePowerBackend()
        ctrl = WindowsController(power=PowerController(backend=backend))
        req = parse_llm_action(raw_shutdown, user_prompt="Shutdown now")
        self.assertIsNotNone(req)
        res = ctrl.execute(req, confirmed=False)
        self.assertFalse(res.ok)
        self.assertTrue(res.requires_confirmation)
        self.assertEqual(res.status, ActionStatus.NEEDS_CONFIRMATION)
        self.assertEqual(backend.calls, [])

        # Same for run_command lock_screen from LLM!
        raw_lock = json.dumps({"action": "run_command", "params": {"name": "lock_screen"}})
        res_lock = ctrl.execute(parse_llm_action(raw_lock, user_prompt="Lock it"), confirmed=False)
        self.assertFalse(res_lock.ok)
        self.assertTrue(res_lock.requires_confirmation)
        self.assertEqual(backend.calls, [])


class PowerControllerTests(unittest.TestCase):
    def test_every_operation_requires_confirmation_and_reports_honestly(self) -> None:
        for op in PowerOperation:
            with self.subTest(op=op.value):
                backend = FakePowerBackend()
                power = PowerController(backend=backend, shutdown_delay_s=15)

                # Unconfirmed -> refused with exact prompt, backend NOT called.
                res1 = power.request_operation(op, confirmed=False)
                self.assertFalse(res1.ok)
                self.assertTrue(res1.requires_confirmation)
                self.assertEqual(res1.status, ActionStatus.NEEDS_CONFIRMATION)
                self.assertIn("Please say yes or no.", res1.message)
                self.assertEqual(backend.calls, [])

                # Confirmed -> invokes backend exactly once, honest initiation message.
                res2 = power.request_operation(op, confirmed=True)
                self.assertTrue(res2.ok)
                self.assertFalse(res2.verified)
                self.assertTrue(res2.data.get("initiated"))
                self.assertFalse(res2.data.get("verified_state_change"))
                self.assertEqual(len(backend.calls), 1)
                if op is PowerOperation.LOCK:
                    self.assertIn("Lock request was issued", res2.message)
                elif op is PowerOperation.SLEEP:
                    self.assertIn("Sleep request was issued", res2.message)
                elif op is PowerOperation.HIBERNATE:
                    self.assertIn("Hibernation request was issued", res2.message)
                else:
                    self.assertIn("initiated", res2.message.lower())

    def test_unsupported_hibernation_cases(self) -> None:
        # Hardware S4 unsupported
        p1 = PowerController(backend=FakePowerBackend(PowerCapabilities(
            sleep_supported=True, hibernate_supported=False, hibernate_file_present=False)))
        r1 = p1.request_operation(PowerOperation.HIBERNATE, confirmed=False)
        self.assertFalse(r1.ok)
        self.assertEqual(r1.status, ActionStatus.UNSUPPORTED)
        self.assertFalse(r1.requires_confirmation)

        # Hibernation file missing
        p2 = PowerController(backend=FakePowerBackend(PowerCapabilities(
            sleep_supported=True, hibernate_supported=True, hibernate_file_present=False)))
        r2 = p2.request_operation(PowerOperation.HIBERNATE, confirmed=False)
        self.assertEqual(r2.status, ActionStatus.UNSUPPORTED)
        self.assertIn("hibernation file", r2.message.lower())

        # Disabled by policy
        p3 = PowerController(backend=FakePowerBackend(PowerCapabilities(
            sleep_supported=True, hibernate_supported=True,
            hibernate_file_present=True, hibernate_enabled_policy=False)))
        r3 = p3.request_operation(PowerOperation.HIBERNATE, confirmed=False)
        self.assertEqual(r3.status, ActionStatus.UNSUPPORTED)
        self.assertIn("policy", r3.message.lower())

    def test_sleep_unsupported_and_api_permission_failure(self) -> None:
        p_nosleep = PowerController(backend=FakePowerBackend(PowerCapabilities(
            sleep_supported=False, hibernate_supported=False, hibernate_file_present=False)))
        r_nosleep = p_nosleep.request_operation(PowerOperation.SLEEP)
        self.assertEqual(r_nosleep.status, ActionStatus.UNSUPPORTED)

        err = PowerApiError(
            "Your Windows account does not have permission to shut down or restart this computer.",
            winerror=1300, permission_denied=True, code="winerror:1300",
        )
        p_denied = PowerController(backend=FakePowerBackend(fail_with=err))
        r_denied = p_denied.execute_confirmed(PowerOperation.SHUTDOWN)
        self.assertFalse(r_denied.ok)
        self.assertEqual(r_denied.status, ActionStatus.FAILED)
        self.assertTrue(r_denied.data.get("permission_denied"))
        self.assertIn("permission", r_denied.message.lower())


class ConfirmationStateMachineTests(unittest.TestCase):
    def test_response_classifier_strictness(self) -> None:
        # Affirmative
        for txt in ("Yes.", "Yes, proceed.", "Confirm.", "yes please", "go ahead", "yes do it",
                    "Yes, sir.", "Yeah, sure.", "Yes, definitely.", "Yes, shut it down."):
            self.assertEqual(classify_confirmation_response(txt, PowerOperation.SHUTDOWN),
                             ConfirmationVerdict.AFFIRMATIVE, msg=txt)
        # Matching operation-qualified affirmative
        self.assertEqual(classify_confirmation_response("yes, shut down", PowerOperation.SHUTDOWN),
                         ConfirmationVerdict.AFFIRMATIVE)
        # Different pending action MUST be UNCLEAR
        self.assertEqual(classify_confirmation_response("yes, shut down", PowerOperation.RESTART),
                         ConfirmationVerdict.UNCLEAR)
        # Negative
        for txt in ("No.", "Cancel.", "Don't do it.", "cancel shutdown", "no thanks", "never mind"):
            self.assertEqual(classify_confirmation_response(txt, PowerOperation.SHUTDOWN),
                             ConfirmationVerdict.NEGATIVE, msg=txt)
        # Silence
        self.assertEqual(classify_confirmation_response("", PowerOperation.SHUTDOWN),
                         ConfirmationVerdict.SILENCE)
        self.assertEqual(classify_confirmation_response("   ", PowerOperation.SHUTDOWN),
                         ConfirmationVerdict.SILENCE)
        # Unclear / filler / wrong wake word / original command
        for txt in ("okay", "maybe", "uh huh", "hey jarvis", "shut down my computer",
                    "what is the weather?", "yes?", "wait no yes"):
            self.assertNotEqual(classify_confirmation_response(txt, PowerOperation.SHUTDOWN),
                                ConfirmationVerdict.AFFIRMATIVE, msg=txt)

    def test_state_machine_security_invariants(self) -> None:
        sm = PowerConfirmationMachine(timeout_s=15.0, max_retries=1)
        self.assertIs(sm.state, ConfirmationState.IDLE)

        # Cannot confirm before asking!
        self.assertEqual(sm.submit_response("fake", "yes").outcome, "reject")

        p = sm.begin(PowerOperation.SHUTDOWN, now=100.0)
        self.assertIs(sm.state, ConfirmationState.AWAITING_CONFIRMATION)

        # Cannot confirm before begin_listening (TTS must finish first)!
        self.assertEqual(sm.submit_response(p.token, "yes", now=101.0).outcome, "reject")

        listening = sm.begin_listening(p.token, now=102.0)
        self.assertIsNotNone(listening)
        self.assertIs(sm.state, ConfirmationState.CONFIRMATION_LISTENING)

        # Stale recording captured before question finished is REJECTED!
        stale = sm.submit_response(p.token, "yes", capture_started_at=101.5, now=103.0)
        self.assertEqual(stale.outcome, "reject")
        self.assertEqual(stale.reason, "stale_recording")

        # Wrong token is rejected!
        self.assertEqual(sm.submit_response("wrong-token", "yes", now=103.0).outcome, "reject")

        # First unclear -> retry once!
        d_retry = sm.submit_response(p.token, "mumble maybe", capture_started_at=103.0, now=103.5)
        self.assertEqual(d_retry.outcome, "retry")
        self.assertIs(sm.state, ConfirmationState.AWAITING_CONFIRMATION)

        # Re-open listening after retry prompt TTS finishes.
        sm.begin_listening(p.token, now=105.0)

        # Second unclear -> cancelled immediately!
        d_cancel = sm.submit_response(p.token, "still unclear", capture_started_at=106.0, now=106.5)
        self.assertEqual(d_cancel.outcome, "cancel")
        self.assertIs(sm.state, ConfirmationState.CANCELLED)
        self.assertEqual(d_cancel.message, "Shutdown cancelled.")
        self.assertIsNone(sm.pending)

        # Duplicate confirmation after cancel -> rejected!
        self.assertEqual(sm.submit_response(p.token, "yes", now=107.0).outcome, "reject")

    def test_duplicate_confirmation_executes_only_once(self) -> None:
        sm = PowerConfirmationMachine(timeout_s=15.0)
        p = sm.begin(PowerOperation.RESTART, now=10.0)
        sm.begin_listening(p.token, now=12.0)
        d1 = sm.submit_response(p.token, "yes, proceed", capture_started_at=13.0, now=13.2)
        self.assertEqual(d1.outcome, "execute")
        self.assertIs(sm.state, ConfirmationState.EXECUTING)

        # Duplicate confirm while executing -> rejected!
        d2 = sm.submit_response(p.token, "yes", capture_started_at=13.5, now=13.6)
        self.assertEqual(d2.outcome, "reject")

        self.assertTrue(sm.mark_completed(p.token))
        self.assertIs(sm.state, ConfirmationState.COMPLETED)

        # Duplicate confirm after completed -> rejected!
        d3 = sm.submit_response(p.token, "confirm", capture_started_at=14.0, now=14.1)
        self.assertEqual(d3.outcome, "reject")


class HandsFreePowerFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def _run_hands_free_flow(self, initial_cmd: str, confirm_reply: str | list[str],
                             speaker: _FakeSpeakerWithEvents | None = None,
                             fail_confirm_mic: bool = False,
                             confirm_timeout_s: float = 1.0,
                             sim_silence_timeout: bool = False,
                             backend: FakePowerBackend | None = None):
        backend = backend or FakePowerBackend()
        power = PowerController(backend=backend, shutdown_delay_s=15)
        controller = WindowsController(power=power)
        speaker = speaker or _FakeSpeakerWithEvents(duration_s=0.06)
        states = StateManager()
        replies: list[str] = []
        errors: list[str] = []
        c_states: list[ConfirmationState] = []

        reply_queue = [confirm_reply] if isinstance(confirm_reply, str) else list(confirm_reply)
        wake_rec = _FakeVoskRec([(False, "hey jarvis")])
        wake_det = WakeWordDetector(
            phrases=("hey jarvis",),
            recognizer_factory=lambda _sr, _ph: wake_rec,
        )

        mic_calls = {"n": 0}
        confirm_sources: list[_TrackedAudioSource] = []

        def source_factory():
            mic_calls["n"] += 1
            if mic_calls["n"] == 1:
                return _TrackedAudioSource([_block(100) for _ in range(8)])
            src = _TrackedAudioSource(
                [_block(100) for _ in range(8)],
                event_log=speaker.events,
                speaker_flag=speaker.speaking_now,
                fail_open=fail_confirm_mic,
            )
            confirm_sources.append(src)
            return src

        stream_idx = {"n": 0}

        def stream_factory(_rate):
            stream_idx["n"] += 1
            if stream_idx["n"] == 1:
                return FakeStream(phrases=[("phrase", initial_cmd)])
            text = reply_queue.pop(0) if reply_queue else ""
            return FakeStream(phrases=[("phrase", text)] if text else [])

        eos_idx = {"n": 0}

        def eos_factory():
            eos_idx["n"] += 1
            if eos_idx["n"] > 1 and sim_silence_timeout:
                return EndOfSpeechDetector(
                    threshold=0.5, min_speech_ms=100, end_silence_s=0.2,
                    no_speech_timeout_s=0.5, prob_fn=lambda _b: 0.01,
                )
            probs = iter([0.9, 0.9, 0.1, 0.1, 0.1])
            return EndOfSpeechDetector(
                threshold=0.5, min_speech_ms=100, end_silence_s=0.2,
                no_speech_timeout_s=3.0, prob_fn=lambda _b: next(probs, 0.1),
            )

        with patch.object(config, "TTS_ENABLED", True), \
                patch.object(config, "WAKE_WORD_ENABLED", True), \
                patch.object(config, "WAKE_PLAY_CHIME", False), \
                patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.04), \
                patch.object(config, "POWER_CONFIRM_TIMEOUT_S", confirm_timeout_s):
            assistant = Assistant(
                states,
                recognizer=FakeRecognizer(loaded=True, stream_factory=stream_factory),
                source_factory=source_factory,
                speaker=speaker,
                windows_controller=controller,
                wake_detector=wake_det,
                eos_factory=eos_factory,
            )
            assistant.reply.connect(replies.append)
            assistant.error.connect(errors.append)
            assistant.confirmation_state_changed.connect(c_states.append)
            assistant.start_wake_standby()
            return assistant, backend, speaker, replies, errors, c_states, confirm_sources

    def test_hands_free_tts_completes_before_mic_opens_and_executes_once(self) -> None:
        assistant, backend, speaker, replies, errors, c_states, confirm_sources = (
            self._run_hands_free_flow("Jarvis, shut down my computer.", "Yes, proceed.")
        )
        try:
            with patch.object(config, "TTS_ENABLED", True), \
                    patch.object(config, "WAKE_PLAY_CHIME", False), \
                    patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                    patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.04), \
                    patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 2.0):
                self.assertTrue(_pump_until(lambda: len(backend.calls) == 1, timeout=4.0))
                self.assertTrue(_pump_until(lambda: assistant.states.state is AssistantState.IDLE, timeout=2.0))
                self.assertEqual(backend.calls, ["shutdown:15"])
                self.assertEqual(errors, [])

                # Exact spoken sequence: question -> before_message -> honest initiation result.
                self.assertEqual(
                    speaker.spoken[0],
                    "Are you sure you want me to shut down your computer? Please say yes or no.",
                )
                self.assertEqual(speaker.spoken[1], "Shutting down your computer.")
                self.assertIn("initiated", speaker.spoken[2].lower())

                # Mic MUST have opened strictly AFTER TTS finished speaking the question!
                self.assertTrue(len(confirm_sources) >= 1)
                self.assertFalse(confirm_sources[0].opened_while_speaking)
                q_end = next(ts for ev, ts, txt in speaker.events if ev == "tts_end" and "Are you sure" in txt)
                mic_open = next(ts for ev, ts, _ in speaker.events if ev == "mic_open")
                self.assertGreater(mic_open, q_end)

                # State machine traversed full lifecycle.
                self.assertIn(ConfirmationState.AWAITING_CONFIRMATION, c_states)
                self.assertIn(ConfirmationState.CONFIRMATION_LISTENING, c_states)
                self.assertIn(ConfirmationState.EXECUTING, c_states)
                self.assertIn(ConfirmationState.COMPLETED, c_states)
        finally:
            assistant.shutdown()

    def test_hands_free_cancellation_and_wake_resumes(self) -> None:
        assistant, backend, speaker, _replies, _errors, c_states, _srcs = (
            self._run_hands_free_flow("hibernate my computer", "Cancel.")
        )
        try:
            with patch.object(config, "TTS_ENABLED", True), \
                    patch.object(config, "WAKE_PLAY_CHIME", False), \
                    patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                    patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.04), \
                    patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 2.0):
                self.assertTrue(_pump_until(lambda: "Hibernation cancelled." in speaker.spoken, timeout=4.0))
                self.assertEqual(backend.calls, [])
                self.assertIn(ConfirmationState.CANCELLED, c_states)
                # Returns to normal wake-word standby after cancellation!
                self.assertTrue(_pump_until(lambda: assistant._wake_session is not None, timeout=2.0))
        finally:
            assistant.shutdown()

    def test_hands_free_silence_timeout_cancels_and_resumes_wake(self) -> None:
        assistant, backend, speaker, _replies, _errors, c_states, _srcs = (
            self._run_hands_free_flow(
                "lock my computer",
                "",
                sim_silence_timeout=True,
                confirm_timeout_s=0.6,
            )
        )
        try:
            with patch.object(config, "TTS_ENABLED", True), \
                    patch.object(config, "WAKE_PLAY_CHIME", False), \
                    patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                    patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.04), \
                    patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 0.6):
                self.assertTrue(_pump_until(
                    lambda: any("timed out" in s.lower() for s in speaker.spoken),
                    timeout=4.0,
                ))
                self.assertEqual(backend.calls, [])
                self.assertIn(ConfirmationState.TIMEOUT, c_states)
                self.assertTrue(_pump_until(lambda: assistant._wake_session is not None, timeout=2.0))
        finally:
            assistant.shutdown()

    def test_hands_free_unclear_retries_once_then_cancels(self) -> None:
        assistant, backend, speaker, _replies, _errors, c_states, _srcs = (
            self._run_hands_free_flow(
                "put my computer to sleep",
                ["maybe later", "purple elephant"],
            )
        )
        try:
            with patch.object(config, "TTS_ENABLED", True), \
                    patch.object(config, "WAKE_PLAY_CHIME", False), \
                    patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                    patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.04), \
                    patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 2.0):
                self.assertTrue(_pump_until(lambda: "Sleep cancelled." in speaker.spoken, timeout=5.0))
                self.assertEqual(backend.calls, [])
                self.assertTrue(any("didn't catch a clear yes or no" in s.lower() for s in speaker.spoken))
                self.assertIn(ConfirmationState.CANCELLED, c_states)
        finally:
            assistant.shutdown()

    def test_hands_free_mic_failure_cancels_safely(self) -> None:
        assistant, backend, _speaker, _replies, errors, c_states, _srcs = (
            self._run_hands_free_flow("restart my computer", "yes", fail_confirm_mic=True)
        )
        try:
            with patch.object(config, "TTS_ENABLED", True), \
                    patch.object(config, "WAKE_PLAY_CHIME", False), \
                    patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                    patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.04), \
                    patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 2.0):
                self.assertTrue(_pump_until(lambda: len(errors) >= 1, timeout=4.0))
                self.assertEqual(backend.calls, [])
                self.assertIn(ConfirmationState.ERROR, c_states)
                self.assertIn("unplugged", errors[0].lower())
        finally:
            assistant.shutdown()

    def test_tts_failure_on_question_cancels_instead_of_blind_listening(self) -> None:
        speaker = _FakeSpeakerWithEvents(duration_s=0.05, fail_on_call=1)
        assistant, backend, _speaker, _replies, _errors, c_states, confirm_sources = (
            self._run_hands_free_flow("shut down my computer", "yes", speaker=speaker)
        )
        try:
            with patch.object(config, "TTS_ENABLED", True), \
                    patch.object(config, "WAKE_PLAY_CHIME", False), \
                    patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                    patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.04), \
                    patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 2.0):
                self.assertTrue(_pump_until(lambda: ConfirmationState.ERROR in c_states, timeout=4.0))
                self.assertEqual(backend.calls, [])
                self.assertEqual(confirm_sources, [])
        finally:
            assistant.shutdown()

    def test_hands_free_lock_end_to_end_and_wrong_op_rejected(self) -> None:
        # Correct confirmation for lock:
        assistant, backend, speaker, _replies, errors, c_states, confirm_sources = (
            self._run_hands_free_flow("Jarvis, lock the screen.", "Confirm.")
        )
        try:
            with patch.object(config, "TTS_ENABLED", True), \
                    patch.object(config, "WAKE_PLAY_CHIME", False), \
                    patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                    patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.04), \
                    patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 2.0):
                self.assertTrue(_pump_until(lambda: len(backend.calls) == 1, timeout=4.0))
                self.assertTrue(_pump_until(lambda: len(speaker.spoken) >= 3, timeout=2.0))
                self.assertEqual(backend.calls, ["lock"])
                self.assertEqual(errors, [])
                self.assertFalse(confirm_sources[0].opened_while_speaking)
                self.assertEqual(
                    speaker.spoken[0],
                    "Are you sure you want me to lock your computer? Please say yes or no.",
                )
                self.assertEqual(speaker.spoken[1], "Locking your computer.")
                self.assertIn("Lock request was issued", speaker.spoken[2])
                self.assertIn(ConfirmationState.COMPLETED, c_states)
        finally:
            assistant.shutdown()

        # Saying "yes, shut down" for a pending restart MUST NOT execute either!
        assistant2, backend2, speaker2, _r2, _e2, c_states2, _s2 = (
            self._run_hands_free_flow("restart the system", ["yes, shut down", "yes, shut down"])
        )
        try:
            with patch.object(config, "TTS_ENABLED", True), \
                    patch.object(config, "WAKE_PLAY_CHIME", False), \
                    patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                    patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.04), \
                    patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 2.0):
                self.assertTrue(_pump_until(lambda: "Restart cancelled." in speaker2.spoken, timeout=5.0))
                self.assertEqual(backend2.calls, [])
                self.assertIn(ConfirmationState.CANCELLED, c_states2)
        finally:
            assistant2.shutdown()

    def test_slow_cpu_whisper_transcription_does_not_abort_valid_yes(self) -> None:
        """Reproduces Ryzen CPU Whisper taking longer than 15s after user spoke 'Yes'."""
        class _SlowConfirmStream(FakeStream):
            def finish(self, cancel_event=None):
                deadline = time.monotonic() + 0.35
                while time.monotonic() < deadline:
                    if cancel_event is not None and cancel_event.is_set():
                        return ""
                    time.sleep(0.01)
                return "Yes."

        backend = FakePowerBackend()
        power = PowerController(backend=backend, shutdown_delay_s=15)
        controller = WindowsController(power=power)
        speaker = _FakeSpeakerWithEvents(duration_s=0.04)
        states = StateManager()
        errors: list[str] = []
        wake_rec = _FakeVoskRec([(False, "hey jarvis")])
        wake_det = WakeWordDetector(
            phrases=("hey jarvis",),
            recognizer_factory=lambda _sr, _ph: wake_rec,
        )
        idx = {"n": 0}

        def stream_factory(_rate):
            idx["n"] += 1
            if idx["n"] == 1:
                return FakeStream(phrases=[("phrase", "Shut down my laptop.")])
            return _SlowConfirmStream()

        eos_idx = {"n": 0}

        def eos_factory():
            eos_idx["n"] += 1
            probs = iter([0.9, 0.9, 0.1, 0.1, 0.1])
            return EndOfSpeechDetector(
                threshold=0.5, min_speech_ms=100, end_silence_s=0.2,
                no_speech_timeout_s=3.0, prob_fn=lambda _b: next(probs, 0.1),
            )

        with patch.object(config, "TTS_ENABLED", True), \
                patch.object(config, "WAKE_WORD_ENABLED", True), \
                patch.object(config, "WAKE_PLAY_CHIME", False), \
                patch.object(config, "WAKE_COOLDOWN_S", 0.03), \
                patch.object(config, "POWER_CONFIRM_POST_TTS_DELAY_S", 0.02), \
                patch.object(config, "POWER_CONFIRM_TIMEOUT_S", 0.2):
            assistant = Assistant(
                states,
                recognizer=FakeRecognizer(loaded=True, stream_factory=stream_factory),
                source_factory=lambda: _TrackedAudioSource([_block(100) for _ in range(8)]),
                speaker=speaker,
                windows_controller=controller,
                wake_detector=wake_det,
                eos_factory=eos_factory,
            )
            assistant.error.connect(errors.append)
            assistant.start_wake_standby()
            try:
                # 0.35s transcription > 0.2s confirm timeout; MUST still execute because
                # recording finished before the timeout expired!
                self.assertTrue(_pump_until(lambda: len(backend.calls) == 1, timeout=4.0))
                self.assertEqual(backend.calls, ["shutdown:15"])
                self.assertEqual(errors, [])
            finally:
                assistant.shutdown()


if __name__ == "__main__":
    unittest.main()
