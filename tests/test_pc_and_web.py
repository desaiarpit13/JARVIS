"""Unit tests for internet access, dynamic app discovery, and Win32 input control."""

import io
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
from core.web import WebController, resolve_site_url  # noqa: E402
from core.windows import (  # noqa: E402
    ActionRequest,
    ActionStatus,
    AppManager,
    WindowsController,
    parse_direct_command,
    parse_llm_action,
)
from core.windows.input import InputController  # noqa: E402
from interface.state import AssistantState, StateManager  # noqa: E402
from tests.test_voice import _pump_until  # noqa: E402


class _FakeHttpResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        self.close()


class WebControllerTests(unittest.TestCase):
    def test_resolve_site_url_and_blocks_unsafe_schemes(self) -> None:
        self.assertEqual(resolve_site_url("youtube"), "https://www.youtube.com")
        self.assertEqual(resolve_site_url("github.com"), "https://github.com")
        self.assertEqual(resolve_site_url("https://example.org/test"), "https://example.org/test")
        self.assertIsNone(resolve_site_url("javascript:alert(1)"))
        self.assertIsNone(resolve_site_url("file:///C:/Windows/System32/cmd.exe"))
        self.assertIsNone(resolve_site_url("not a url"))

    def test_open_url_and_browser_search(self) -> None:
        opened: list[str] = []
        web = WebController(browser_opener=lambda u: (opened.append(u) or True))
        self.assertTrue(web.open_url("youtube").ok)
        self.assertEqual(opened[-1], "https://www.youtube.com")
        self.assertTrue(web.search_in_browser("python asyncio", "google").ok)
        self.assertIn("google.com/search?q=python+asyncio", opened[-1])
        self.assertTrue(web.search_in_browser("lofi beats", "youtube").ok)
        self.assertIn("youtube.com/results?search_query=lofi+beats", opened[-1])
        self.assertFalse(web.open_url("javascript:void(0)").ok)

    def test_live_search_parses_ddg_and_unwraps_redirect(self) -> None:
        sample_html = (
            '<html><body>'
            '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fwx">'
            'Mumbai Weather</a>'
            '<a class="result__snippet">Sunny and 30 degrees Celsius today.</a>'
            '</body></html>'
        )
        web = WebController(opener=lambda _req, timeout=None: _FakeHttpResp(sample_html.encode("utf-8")))
        res = web.search("weather in Mumbai")
        self.assertTrue(res.ok)
        self.assertEqual(res.data["results"][0]["url"], "https://example.com/wx")
        self.assertIn("30 degrees", res.message)

    def test_fetch_text_strips_scripts(self) -> None:
        html = "<html><head><style>body{color:red}</style><script>alert(1)</script></head><body><h1>Hello</h1><p>World</p></body></html>"
        web = WebController(opener=lambda _req, timeout=None: _FakeHttpResp(html.encode("utf-8")))
        res = web.fetch_text("https://example.com")
        self.assertTrue(res.ok)
        self.assertEqual(res.message, "Hello World")


class InputControllerTests(unittest.TestCase):
    def test_type_text_hotkey_key_scroll_click_window(self) -> None:
        sent_batches = []
        cursor_moves = []
        shown = []
        closed = []
        focused = []

        inp = InputController(
            sender=lambda items: sent_batches.append(items),
            cursor_setter=lambda x, y: cursor_moves.append((x, y)),
            fg_getter=lambda: 777,
            show_window_fn=lambda h, cmd: (shown.append((h, cmd)) or True),
            close_hwnd_fn=lambda h: (closed.append(h) or True),
            focus_fn=lambda h: (focused.append(h) or True),
            window_lister=lambda: [(555, 100, "Chrome_WidgetWin_1", "GitHub - Google Chrome")],
        )

        # Typing sends down+up per char + optional Enter
        res = inp.type_text("Hi!", press_enter=True)
        self.assertTrue(res.ok)
        self.assertEqual(len(sent_batches[-1]), 8)  # 3 chars * 2 + Enter * 2
        self.assertFalse(inp.type_text("x" * 1001).ok)

        # Single key + unknown key
        self.assertTrue(inp.press_key("enter").ok)
        self.assertEqual(len(sent_batches[-1]), 2)
        self.assertFalse(inp.press_key("nonexistent_key").ok)

        # Hotkey sends down in order, up in reverse
        self.assertTrue(inp.press_hotkey("ctrl+shift+t").ok)
        self.assertEqual(len(sent_batches[-1]), 6)

        # Scroll & click
        self.assertTrue(inp.scroll("down", clicks=4).ok)
        self.assertTrue(inp.click_mouse("right", x=120, y=340).ok)
        self.assertEqual(cursor_moves[-1], (120, 340))
        self.assertTrue(inp.click_mouse("double").ok)
        self.assertEqual(len(sent_batches[-1]), 2)

        # Window actions & focus
        self.assertTrue(inp.window_action("minimize").ok)
        self.assertTrue(inp.window_action("maximize").ok)
        self.assertTrue(inp.window_action("close").ok)
        self.assertEqual(closed, [777])
        self.assertTrue(inp.window_action("show_desktop").ok)
        self.assertTrue(inp.focus_window("chrome").ok)
        self.assertEqual(focused, [555])
        self.assertFalse(inp.focus_window("blender").ok)


class DynamicAppManagerTests(unittest.TestCase):
    def test_dynamic_open_lnk_exe_uwp_and_blocks_shell_injection(self) -> None:
        launched = []
        opened = []
        catalog = [
            {"name": "Spotify", "norm": "spotify", "kind": "uwp", "target": "SpotifyAB.SpotifyMusic!Spotify"},
            {"name": "Discord", "norm": "discord", "kind": "lnk", "target": r"C:\Apps\Discord.lnk"},
            {"name": "VLC media player", "norm": "vlc media player", "kind": "exe", "target": r"C:\VLC\vlc.exe"},
        ]
        mgr = AppManager(
            allow_dynamic=True,
            catalog_loader=lambda: catalog,
            launcher=lambda argv: launched.append(argv),
            file_opener=lambda p: opened.append(p),
            which_fn=lambda _x: None,
        )
        self.assertTrue(mgr.open_app("spotify").ok)
        self.assertEqual(launched[-1], ["explorer.exe", r"shell:AppsFolder\SpotifyAB.SpotifyMusic!Spotify"])
        self.assertTrue(mgr.open_app("discord").ok)
        self.assertEqual(opened[-1], r"C:\Apps\Discord.lnk")
        self.assertTrue(mgr.open_app("vlc").ok)
        self.assertEqual(launched[-1], [r"C:\VLC\vlc.exe"])
        # Shell injection still blocked!
        self.assertFalse(mgr.open_app("rm -rf / && evil.exe").ok)

    def test_dynamic_close_matches_window_and_protects_os_processes(self) -> None:
        state = {"open": True}
        closed_hwnds = []

        def fake_windows():
            if state["open"]:
                return [(4001, 888, "Chrome_WidgetWin_1", "Spotify Premium")]
            return []

        def fake_close(hwnds):
            closed_hwnds.extend(hwnds)
            state["open"] = False
            return len(hwnds)

        mgr = AppManager(
            allow_dynamic=True,
            close_timeout_s=0.3,
            window_lister=fake_windows,
            all_procs_lister=lambda: ({888: "Spotify.exe", 999: "svchost.exe"} if state["open"] else {999: "svchost.exe"}),
            hwnd_closer=fake_close,
        )
        res = mgr.close_app("spotify")
        self.assertTrue(res.ok)
        self.assertEqual(closed_hwnds, [4001])

        prot = mgr.close_app("svchost")
        self.assertFalse(prot.ok)
        self.assertEqual(prot.status, ActionStatus.FAILED)


class RouterAndWebAssistantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def test_direct_command_routing_for_input_and_web(self) -> None:
        self.assertEqual(
            parse_direct_command("Hey Jarvis, type Hello World!"),
            ActionRequest("type_text", {"text": "Hello World!", "press_enter": False}),
        )
        self.assertEqual(
            parse_direct_command("type python tutorial and press enter"),
            ActionRequest("type_text", {"text": "python tutorial", "press_enter": True}),
        )
        self.assertEqual(parse_direct_command("copy"), ActionRequest("press_hotkey", {"keys": "ctrl+c"}))
        self.assertEqual(parse_direct_command("press ctrl s"), ActionRequest("press_hotkey", {"keys": "ctrl s"}))
        self.assertEqual(parse_direct_command("press enter"), ActionRequest("press_key", {"key": "enter"}))
        self.assertEqual(parse_direct_command("close tab"), ActionRequest("press_hotkey", {"keys": "ctrl+w"}))
        self.assertEqual(parse_direct_command("close window"), ActionRequest("window_action", {"action": "close"}))
        self.assertEqual(parse_direct_command("minimize window"), ActionRequest("window_action", {"action": "minimize"}))
        self.assertEqual(parse_direct_command("switch to Chrome"), ActionRequest("focus_window", {"name": "chrome"}))
        self.assertEqual(parse_direct_command("scroll down"), ActionRequest("scroll", {"direction": "down", "clicks": 5}))
        self.assertEqual(parse_direct_command("click at 500 300"), ActionRequest("click_mouse", {"button": "left", "x": 500, "y": 300}))
        self.assertEqual(parse_direct_command("open youtube"), ActionRequest("open_url", {"url": "youtube"}))
        self.assertEqual(parse_direct_command("open github.com"), ActionRequest("open_url", {"url": "github.com"}))
        self.assertEqual(parse_direct_command("open spotify"), ActionRequest("open_app", {"name": "spotify"}))
        self.assertEqual(parse_direct_command("search youtube for lo-fi"), ActionRequest("search_in_browser", {"query": "lo-fi", "engine": "youtube"}))
        self.assertEqual(parse_direct_command("google Python docs"), ActionRequest("search_in_browser", {"query": "python docs", "engine": "google"}))
        self.assertEqual(parse_direct_command("search for weather in Pune"), ActionRequest("web_search", {"query": "weather in pune"}))
        self.assertIsNotNone(parse_llm_action('{"action": "web_search", "params": {"query": "latest news"}}'))

    def test_web_search_summarizes_with_ollama(self) -> None:
        sample_html = (
            '<html><body>'
            '<a class="result__a" href="https://example.com/wx">Pune Weather</a>'
            '<a class="result__snippet">Clear skies and 28C.</a>'
            '</body></html>'
        )
        seen_prompts: list[str] = []

        class _FakeOllama:
            def ask(self, prompt: str) -> str:
                seen_prompts.append(prompt)
                return "It is clear and 28 degrees in Pune."

        ctrl = WindowsController(
            web=WebController(opener=lambda _req, timeout=None: _FakeHttpResp(sample_html.encode("utf-8")))
        )
        states = StateManager()
        replies: list[str] = []
        with patch.object(config, "TTS_ENABLED", False), \
                patch.object(config, "SPEAKING_HOLD_MS", 20):
            assistant = Assistant(states, ollama_client=_FakeOllama(), windows_controller=ctrl)
            assistant.reply.connect(replies.append)
            self.assertTrue(assistant.run_action(ActionRequest("web_search", {"query": "weather in Pune"})))
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            self.assertEqual(replies, ["It is clear and 28 degrees in Pune."])
            self.assertIn("28C", seen_prompts[0])
            assistant.shutdown()


if __name__ == "__main__":
    unittest.main()
