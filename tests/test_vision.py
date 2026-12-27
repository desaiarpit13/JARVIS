"""Unit tests for Phase 7 computer vision (all screen interactions mocked)."""

import json
import sys
import tempfile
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
from core.vision import (  # noqa: E402
    CapturedImage,
    MonitorInfo,
    OcrLine,
    OcrResult,
    Rect,
    ScreenCapturer,
    StructuredOllamaVisionBackend,
    UiElement,
    UiSnapshot,
    VisionAction,
    VisionCancelledError,
    VisionController,
    VisionError,
    VisionResult,
    WindowsOcrEngine,
    WindowsUiAutomation,
    build_screen_context,
    describe_find,
    describe_window_navigation,
    parse_vision_command,
    redact_sensitive_text,
    safe_activate_element,
)
from interface.state import AssistantState, StateManager  # noqa: E402
from tests.test_voice import (FakeAudioSource, FakeRecognizer, FakeStream,  # noqa: E402
                              _pcm_block, _pump_until)


def _sample_image(w: int = 8, h: int = 4, blank: bool = False,
                  left: int = 0, top: int = 0, title: str = "Notepad") -> CapturedImage:
    if blank:
        bgra = bytes([30, 30, 30, 255]) * (w * h)
    else:
        buf = bytearray()
        for i in range(w * h):
            v = (i * 37) % 256
            buf.extend((v, (v + 50) % 256, (v + 100) % 256, 255))
        bgra = bytes(buf)
    return CapturedImage(
        width=w, height=h, left=left, top=top,
        bgra_bytes=bgra, source_label="test", window_title=title,
    )


class _FakeCaptureBackend:
    def __init__(self, monitors=None, windows=None, fg=None, fail=None,
                 image=None) -> None:
        self.monitors = monitors if monitors is not None else [
            MonitorInfo(0, r"\\.\DISPLAY1", Rect(0, 0, 1920, 1080), is_primary=True),
            MonitorInfo(1, r"\\.\DISPLAY2", Rect(1920, 0, 1280, 720), is_primary=False),
        ]
        self.windows = windows if windows is not None else [
            type("Win", (), {"hwnd": 101, "title": "Notepad", "rect": Rect(10, 20, 800, 600)})(),
        ]
        self.fg = fg if fg is not None else self.windows[0]
        self.fail = fail
        self.image = image if image is not None else _sample_image()
        self.last_rect = None

    def list_monitors(self):
        if self.fail:
            raise self.fail
        return self.monitors

    def list_windows(self):
        return self.windows

    def get_foreground_window(self):
        return self.fg

    def capture_rect(self, rect, source_label="primary", window_title="",
                     hwnd=None, cancel_event=None):
        if cancel_event is not None and cancel_event.is_set():
            raise VisionCancelledError("cancelled")
        if self.fail:
            raise self.fail
        self.last_rect = rect
        return CapturedImage(
            width=self.image.width,
            height=self.image.height,
            left=rect.left,
            top=rect.top,
            bgra_bytes=self.image.bgra_bytes,
            source_label=source_label,
            window_title=window_title,
        )


class _FakeOllama:
    def __init__(self, reply: str = "There is a Save button visible.") -> None:
        self.reply = reply
        self.prompts: list[str] = []

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.reply


class CaptureTests(unittest.TestCase):
    def test_primary_multi_monitor_and_window_capture(self) -> None:
        backend = _FakeCaptureBackend()
        cap = ScreenCapturer(backend=backend)

        img = cap.capture_primary()
        self.assertEqual(img.left, 0)
        self.assertEqual(img.window_title, "Notepad")
        self.assertIn("1920x1080", img.source_label)

        img2 = cap.capture_monitor(1)
        self.assertEqual(img2.left, 1920)
        self.assertEqual(img2.source_label, "monitor:1")

        img_win = cap.capture_window(title_substring="note")
        self.assertEqual(img_win.window_title, "Notepad")
        self.assertEqual(img_win.left, 10)

        with self.assertRaises(VisionError):
            cap.capture_monitor(9)
        with self.assertRaises(VisionError):
            cap.capture_window(title_substring="nonexistent window")

    def test_capture_failure_and_explicit_bmp_save_and_clear(self) -> None:
        cap = ScreenCapturer(backend=_FakeCaptureBackend(fail=VisionError("BitBlt failed")))
        with self.assertRaises(VisionError):
            cap.capture_primary()

        img = _sample_image()
        with tempfile.TemporaryDirectory() as tmp:
            out = ScreenCapturer.save_bmp(img, Path(tmp) / "shot.bmp")
            self.assertTrue(out.is_file())
            self.assertEqual(out.read_bytes()[:2], b"BM")
        img.clear()
        self.assertEqual(img.bgra_bytes, b"")


class OcrTests(unittest.TestCase):
    def test_ocr_extracts_reading_order_and_monitor_offset(self) -> None:
        def fake_runner(_bmp, _lang, _timeout, _cancel):
            return json.dumps({
                "language": "en-US",
                "lines": [
                    {"text": "World", "x": 120, "y": 20, "w": 50, "h": 14, "words": []},
                    {"text": "Bottom line", "x": 10, "y": 80, "w": 90, "h": 14, "words": []},
                    {"text": "Hello", "x": 10, "y": 19, "w": 45, "h": 14, "words": []},
                ],
            })

        engine = WindowsOcrEngine(runner=fake_runner)
        img = _sample_image(left=100, top=50)
        res = engine.extract_text(img)
        self.assertEqual([ln.text for ln in res.lines], ["Hello", "World", "Bottom line"])
        self.assertEqual(res.lines[0].rect.left, 110)
        self.assertEqual(res.lines[0].rect.top, 69)
        self.assertEqual(res.text, "Hello\nWorld\nBottom line")

    def test_empty_and_blank_screenshot_skips_ocr_runner(self) -> None:
        called = False

        def should_not_run(*_args):
            nonlocal called
            called = True
            return "{}"

        engine = WindowsOcrEngine(runner=should_not_run)
        self.assertEqual(engine.extract_text(_sample_image(blank=True)).text, "")
        self.assertEqual(engine.extract_text(CapturedImage(0, 0, 0, 0, b"")).text, "")
        self.assertFalse(called)

    def test_ocr_invalid_json_raises_vision_error(self) -> None:
        engine = WindowsOcrEngine(runner=lambda *_a: "not-json")
        with self.assertRaises(VisionError):
            engine.extract_text(_sample_image())


class UiaAndPrivacyTests(unittest.TestCase):
    def test_uia_inspection_redacts_passwords_and_sensitive_fields(self) -> None:
        def fake_runner(_script, _env, _timeout, _cancel):
            return json.dumps({
                "window_title": "Login",
                "window_hwnd": 555,
                "elements": [
                    {"name": "Username", "control_type": "Edit", "x": 10, "y": 10, "w": 120, "h": 24,
                     "enabled": True, "offscreen": False, "password": False, "value": "alice"},
                    {"name": "Password", "control_type": "Edit", "x": 10, "y": 40, "w": 120, "h": 24,
                     "enabled": True, "offscreen": False, "password": True, "value": "hunter2"},
                    {"name": "API Key", "control_type": "Edit", "x": 10, "y": 70, "w": 120, "h": 24,
                     "enabled": True, "offscreen": False, "password": False, "value": "sk-1234567890abcdef123456"},
                    {"name": "Sign In", "control_type": "Button", "x": 10, "y": 100, "w": 80, "h": 28,
                     "enabled": True, "offscreen": False, "password": False, "value": ""},
                ],
            })

        uia = WindowsUiAutomation(runner=fake_runner)
        snap = uia.inspect_window(hwnd=555)
        self.assertEqual(snap.window_title, "Login")
        self.assertEqual(snap.elements[0].value, "alice")
        self.assertEqual(snap.elements[1].value, "[REDACTED]")
        self.assertEqual(snap.elements[2].value, "[REDACTED]")
        self.assertEqual(snap.elements[3].control_type, "Button")

    def test_secret_text_redaction(self) -> None:
        raw = "token: abcdef1234567890 key=sk-12345678901234567890 Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        clean, count = redact_sensitive_text(raw)
        self.assertGreaterEqual(count, 3)
        self.assertNotIn("abcdef1234567890", clean)
        self.assertNotIn("sk-12345678901234567890", clean)
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", clean)


class AnalysisAndNavigationTests(unittest.TestCase):
    def _build_context(self) -> object:
        img = _sample_image(title="Editor")
        ocr = OcrResult(
            text="Error: file missing\nBluetooth\npassword=supersecret123",
            lines=(
                OcrLine("Error: file missing", Rect(20, 20, 150, 18)),
                OcrLine("Bluetooth", Rect(20, 60, 80, 18)),
                OcrLine("password=supersecret123", Rect(20, 90, 160, 18)),
            ),
            language="en-US",
        )
        ui = UiSnapshot(
            window_title="Editor",
            window_hwnd=777,
            elements=(
                UiElement("Save", "Button", Rect(100, 200, 80, 30), True, False, False, "", "", 777, "Editor"),
                UiElement("Delete File", "Button", Rect(200, 200, 100, 30), True, False, False, "", "", 777, "Editor"),
                UiElement("Disabled Btn", "Button", Rect(310, 200, 100, 30), False, False, False, "", "", 777, "Editor"),
            ),
        )
        return build_screen_context(img, ocr, ui)

    def test_distinguishes_uia_vs_ocr_and_redacts_prompt(self) -> None:
        ctx = self._build_context()
        self.assertGreaterEqual(ctx.redacted_count, 1)
        prompt_text = ctx.to_prompt_context()
        self.assertIn("[UIA]", prompt_text)
        self.assertIn("[OCR]", prompt_text)
        self.assertNotIn("supersecret123", prompt_text)

        found_uia = describe_find("save", ctx, control_type="Button")
        self.assertTrue(found_uia.ok)
        self.assertEqual(found_uia.data["source"], "uia")
        self.assertIn("UI control Button 'Save'", found_uia.message)

        found_ocr = describe_find("bluetooth", ctx)
        self.assertTrue(found_ocr.ok)
        self.assertEqual(found_ocr.data["source"], "ocr")
        self.assertIn("not confirmed as a clickable UI control", found_ocr.message)

        missing = describe_find("nonexistent", ctx)
        self.assertFalse(missing.ok)

        nav = describe_window_navigation(ctx)
        self.assertTrue(nav.ok)
        self.assertIn("Save", nav.message)

    def test_safe_activate_blocks_ocr_disabled_and_requires_confirmation_for_risky(self) -> None:
        ctx = self._build_context()
        invoked = []

        class FakeUia:
            def invoke_element(self, hwnd, name, ctype, cancel_event=None):
                invoked.append((hwnd, name, ctype))
                return True, f"{ctype} '{name}' invoked."

        fake_uia = FakeUia()

        # Cannot click OCR-only text
        res_ocr = safe_activate_element("Bluetooth", ctx, fake_uia)
        self.assertFalse(res_ocr.ok)
        self.assertIn("guessed screen coordinates", res_ocr.message)

        # Cannot click disabled button
        res_dis = safe_activate_element("Disabled Btn", ctx, fake_uia)
        self.assertFalse(res_dis.ok)
        self.assertIn("disabled", res_dis.message)

        # Risky button requires confirmation first
        res_risky = safe_activate_element("Delete File", ctx, fake_uia)
        self.assertFalse(res_risky.ok)
        self.assertTrue(res_risky.requires_confirmation)
        self.assertEqual(invoked, [])

        # Approved risky button invokes via UIA
        res_ok = safe_activate_element("Delete File", ctx, fake_uia, confirmed=True)
        self.assertTrue(res_ok.ok)
        self.assertEqual(invoked, [(777, "Delete File", "Button")])

        # Safe button invokes immediately via UIA
        res_safe = safe_activate_element("Save", ctx, fake_uia)
        self.assertTrue(res_safe.ok)
        self.assertEqual(len(invoked), 2)

    def test_structured_ollama_backend_uses_text_context_not_pixels(self) -> None:
        ctx = self._build_context()
        ollama = _FakeOllama("I see a Save button and a missing file error.")
        backend = StructuredOllamaVisionBackend(ollama_client=ollama)
        reply = backend.analyze(ctx, "Read the error on my screen")
        self.assertEqual(reply, ollama.reply)
        self.assertEqual(len(ollama.prompts), 1)
        self.assertIn("[UIA]", ollama.prompts[0])
        self.assertIn("[OCR]", ollama.prompts[0])
        self.assertNotIn("supersecret123", ollama.prompts[0])

    def test_controller_falls_back_gracefully_when_uia_unsupported(self) -> None:
        cap = ScreenCapturer(backend=_FakeCaptureBackend())
        ocr = WindowsOcrEngine(runner=lambda *_a: json.dumps({
            "language": "en-US",
            "lines": [{"text": "Dialog Error", "x": 5, "y": 5, "w": 80, "h": 14, "words": []}],
        }))
        uia = WindowsUiAutomation(runner=lambda *_a: (_ for _ in ()).throw(VisionError("UIA unavailable")))
        ctrl = VisionController(capturer=cap, ocr=ocr, uia=uia)
        res = ctrl.execute(VisionAction("read_screen", {"question": "read my screen"}))
        self.assertTrue(res.ok)
        self.assertIn("Dialog Error", res.message)
        self.assertEqual(len(res.data["warnings"]), 1)

    def test_controller_cancellation(self) -> None:
        cancel = threading.Event()
        cancel.set()
        ctrl = VisionController(
            capturer=ScreenCapturer(backend=_FakeCaptureBackend()),
            ocr=WindowsOcrEngine(runner=lambda *_a: "{}"),
            uia=WindowsUiAutomation(runner=lambda *_a: "{}"),
        )
        res = ctrl.execute(VisionAction("describe_screen"), cancel_event=cancel)
        self.assertFalse(res.ok)
        self.assertTrue(res.cancelled)


class ParserAndAssistantVisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def test_parse_vision_commands_without_conflicting_with_phase6(self) -> None:
        self.assertEqual(parse_vision_command("read the error on my screen").action, "read_screen")
        self.assertEqual(parse_vision_command("Hey Jarvis, what's on my screen?").action, "describe_screen")
        self.assertEqual(parse_vision_command("what is on my screen").action, "describe_screen")
        self.assertEqual(parse_vision_command("help me navigate this window").action, "navigate_help")
        find_save = parse_vision_command("where is the save button")
        self.assertEqual(find_save.action, "find_element")
        self.assertEqual(find_save.params, {"query": "save", "control_type": "Button"})
        find_bt = parse_vision_command("find the bluetooth settings")
        self.assertEqual(find_bt.action, "find_element")
        self.assertEqual(find_bt.params, {"query": "bluetooth settings"})
        click = parse_vision_command("click the delete button")
        self.assertEqual(click.action, "activate_element")
        self.assertEqual(click.params, {"query": "delete", "control_type": "Button"})

        # Must NOT hijack Phase 6 commands
        self.assertIsNone(parse_vision_command("open settings"))
        self.assertIsNone(parse_vision_command("open downloads"))
        self.assertIsNone(parse_vision_command("check battery"))

    def _speak(self, assistant: Assistant, text: str) -> None:
        source = FakeAudioSource([_pcm_block(1200)])
        stream = FakeStream(phrases=[("phrase", text)])
        assistant._source_factory = lambda: source
        assistant.recognizer = FakeRecognizer(loaded=True, stream_factory=lambda _r: stream)
        assistant.toggle_listening()
        _pump_until(lambda: assistant.states.state is AssistantState.LISTENING)
        assistant.toggle_listening()

    def test_assistant_vision_confirmation_flow_and_background_cancel(self) -> None:
        invoked = []
        win = type("Win", (), {"hwnd": 888, "title": "Files", "rect": Rect(10, 20, 800, 600)})()
        cap = ScreenCapturer(backend=_FakeCaptureBackend(windows=[win], fg=win))
        ocr = WindowsOcrEngine(runner=lambda *_a: json.dumps({"language": "en-US", "lines": []}))

        class FakeUia:
            def inspect_window(self, hwnd=None, cancel_event=None):
                return UiSnapshot(
                    window_title="Files",
                    window_hwnd=888,
                    elements=(
                        UiElement("Delete", "Button", Rect(10, 10, 60, 25),
                                  True, False, False, "", "", 888, "Files"),
                    ),
                )

            def invoke_element(self, hwnd, name, ctype, cancel_event=None):
                invoked.append((hwnd, name, ctype))
                return True, f"{ctype} '{name}' invoked."

        ctrl = VisionController(capturer=cap, ocr=ocr, uia=FakeUia())
        states = StateManager()
        replies: list[str] = []
        with patch.object(config, "THINKING_MIN_MS", 20), \
                patch.object(config, "SPEAKING_HOLD_MS", 20):
            assistant = Assistant(states, vision_controller=ctrl)
            assistant.reply.connect(replies.append)

            self._speak(assistant, "click the delete button")
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            self.assertIn("yes to confirm", replies[0].lower())
            self.assertEqual(invoked, [])
            self.assertTrue(_pump_until(lambda: states.state is AssistantState.IDLE))

            self._speak(assistant, "yes")
            self.assertTrue(_pump_until(lambda: len(replies) == 2))
            self.assertEqual(invoked, [(888, "Delete", "Button")])
            assistant.shutdown()

    def test_assistant_cancel_active_vision_session(self) -> None:
        started = threading.Event()
        gate = threading.Event()

        class SlowVision:
            def execute(self, action, confirmed=False, cancel_event=None):
                started.set()
                while not gate.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        return VisionResult(ok=False, message="cancelled", cancelled=True)
                    time.sleep(0.01)

        states = StateManager()
        errors: list[str] = []
        assistant = Assistant(states, vision_controller=SlowVision())
        assistant.error.connect(errors.append)

        self.assertTrue(assistant.run_vision(VisionAction("describe_screen")))
        self.assertTrue(started.wait(timeout=2.0))
        self.assertEqual(states.state, AssistantState.THINKING)

        # Clicking orb cancels active vision without emitting an error.
        assistant.toggle_listening()
        self.assertTrue(_pump_until(lambda: states.state is AssistantState.IDLE))
        self.assertEqual(errors, [])
        gate.set()
        assistant.shutdown()


if __name__ == "__main__":
    unittest.main()
