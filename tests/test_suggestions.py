"""Unit tests for contextual post-action suggestions."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from core.assistant import Assistant  # noqa: E402
from core.suggestions import SuggestionEngine  # noqa: E402
from core.windows import ActionRequest, ActionResult, ActionStatus, VolumeController, WindowsController  # noqa: E402
from interface.state import StateManager  # noqa: E402
from tests.test_voice import _pump_until  # noqa: E402


class _FakeVol:
    def __init__(self, level: int = 50) -> None:
        self.level = level

    def get_volume(self) -> int:
        return self.level

    def set_volume(self, p: int) -> None:
        self.level = p

    def is_muted(self) -> bool:
        return False

    def set_mute(self, _m: bool) -> None:
        pass


class SuggestionEngineTests(unittest.TestCase):
    def test_contextual_suggestions_for_actions_and_thresholds(self) -> None:
        eng = SuggestionEngine()

        # Browser vs editor vs Spotify
        ok = ActionResult(ok=True, message="Opened Chrome.", data={"app": "chrome"})
        self.assertIn("search", eng.for_action(ActionRequest("open_app", {"name": "chrome"}), ok).lower())

        ok_np = ActionResult(ok=True, message="Opened Notepad.", data={"app": "notepad"})
        self.assertIn("type", eng.for_action(ActionRequest("open_app", {"name": "notepad"}), ok_np).lower())

        ok_sp = ActionResult(ok=True, message="Opened Spotify.", data={"app": "spotify"})
        self.assertIn("play", eng.for_action(ActionRequest("open_app", {"name": "spotify"}), ok_sp).lower())

        # Volume high vs normal
        loud = ActionResult(ok=True, message="Volume set to 90%.", data={"volume": 90})
        self.assertIn("loud", eng.for_action(ActionRequest("set_volume", {"percent": 90}), loud).lower())

        # Low battery warning
        bat = ActionResult(ok=True, message="Battery: 18% (on battery)")
        self.assertIn("charger", eng.for_action(ActionRequest("run_command", {"name": "battery_status"}), bat).lower())

        # Lock screen & confirmations stay silent
        lock = ActionResult(ok=True, message="Done: Lock the Windows screen.")
        self.assertEqual(eng.for_action(ActionRequest("run_command", {"name": "lock_screen"}), lock), "")
        confirm = ActionResult(ok=False, requires_confirmation=True, message="Are you sure?")
        self.assertEqual(eng.for_action(ActionRequest("run_command", {"name": "restart_pc"}), confirm), "")

        # Typing & copy shortcuts
        typed = ActionResult(ok=True, message="Typed: hello")
        self.assertIn("enter", eng.for_action(ActionRequest("type_text", {"text": "hello", "press_enter": False}), typed).lower())
        copied = ActionResult(ok=True, message="Pressed ctrl+c.")
        self.assertIn("paste", eng.for_action(ActionRequest("press_hotkey", {"keys": "ctrl+c"}), copied).lower())

        # YouTube open
        yt = ActionResult(ok=True, message="Opened youtube.", data={"url": "https://www.youtube.com"})
        self.assertIn("youtube", eng.for_action(ActionRequest("open_url", {"url": "youtube"}), yt).lower())

        # Vision follow-ups
        self.assertIn("click", eng.for_vision("find_element", True, False).lower())
        self.assertEqual(eng.for_vision("read_screen", False, False), "")

    def test_anti_repetition_cycles_variants(self) -> None:
        eng = SuggestionEngine()
        res = ActionResult(ok=True, message="Scrolled down.")
        req = ActionRequest("scroll", {"direction": "down"})
        s1 = eng.for_action(req, res)
        s2 = eng.for_action(req, res)
        self.assertTrue(s1 and s2)
        self.assertNotEqual(s1, s2)


class AssistantSuggestionIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def test_assistant_appends_suggestion_when_enabled_and_skips_when_disabled(self) -> None:
        ctrl = WindowsController(volume=VolumeController(backend=_FakeVol(50)))
        states = StateManager()
        replies: list[str] = []

        with patch.object(config, "TTS_ENABLED", False), \
                patch.object(config, "SPEAKING_HOLD_MS", 20), \
                patch.object(config, "SUGGESTIONS_ENABLED", True):
            assistant = Assistant(states, windows_controller=ctrl)
            assistant.reply.connect(replies.append)
            self.assertTrue(assistant.run_action(ActionRequest("set_volume", {"percent": 90})))
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            self.assertIn("Volume set to 90%.", replies[0])
            self.assertIn("loud", replies[0].lower())
            assistant.shutdown()

        replies.clear()
        with patch.object(config, "TTS_ENABLED", False), \
                patch.object(config, "SPEAKING_HOLD_MS", 20), \
                patch.object(config, "SUGGESTIONS_ENABLED", False):
            assistant = Assistant(states, windows_controller=ctrl)
            assistant.reply.connect(replies.append)
            self.assertTrue(assistant.run_action(ActionRequest("set_volume", {"percent": 90})))
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            self.assertEqual(replies[0], "Volume set to 90%.")
            assistant.shutdown()


if __name__ == "__main__":
    unittest.main()
