"""Unit tests for internet access, dynamic app discovery, and Win32 input control."""

import json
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
from core.windows.input import InputController, MonitorBounds, MonitorRect  # noqa: E402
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

    def test_human_check_is_reported_and_not_dodged(self) -> None:
        asked: list[str] = []

        def _open(req, timeout=None):
            asked.append(req.full_url)
            if "duckduckgo" in req.full_url:
                return _FakeHttpResp(b"<div class='anomaly-modal__title'>bots use DuckDuckGo too</div>")
            return _FakeHttpResp(json.dumps({"query": {"pages": {
                "2": {"index": 2, "title": "Other", "extract": "Second."},
                "1": {"index": 1, "title": "Solid-state battery", "extract": "Uses a solid electrolyte."}}}}).encode())

        web = WebController(opener=_open)
        res = web.search("solid state batteries")
        self.assertTrue(res.ok)
        self.assertIn("from Wikipedia. Uses a solid electrolyte.", res.message)
        self.assertEqual(res.data["results"][0]["url"], "https://en.wikipedia.org/wiki/Solid-state_battery")
        asked.clear()
        res = web.search("weather in Pune today")
        self.assertEqual((res.ok, res.failure_reason), (False, "search_blocked"))
        self.assertEqual(len(asked), 1, "an old article must not pass for live information")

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

    def test_window_target_fullscreen_and_move_between_monitors(self) -> None:
        mon1 = MonitorBounds(
            index=0, name=r"\\.\DISPLAY1",
            rect=MonitorRect(0, 0, 1920, 1080),
            work_rect=MonitorRect(0, 0, 1920, 1040),
            is_primary=True, hmonitor=101,
        )
        mon2 = MonitorBounds(
            index=1, name=r"\\.\DISPLAY2",
            rect=MonitorRect(1920, 0, 3840, 1080),
            work_rect=MonitorRect(1920, 0, 3840, 1040),
            is_primary=False, hmonitor=202,
        )
        state = {
            "monitors": [mon1, mon2],
            "win_mon": {555: 101, 666: 202},
            "win_rect": {555: (100, 100, 900, 700), 666: (1920, 0, 3840, 1040)},
            "zoomed": {555: False, 666: True},
            "iconic": {555: False, 666: False},
            "allow_move": True,
        }
        shown: list[tuple[int, int]] = []
        moved: list[tuple[int, int, int, int, int]] = []
        focused: list[int] = []

        def fake_set_pos(hwnd: int, x: int, y: int, w: int, h: int) -> bool:
            moved.append((hwnd, x, y, w, h))
            if state["allow_move"]:
                state["win_rect"][hwnd] = (x, y, x + w, y + h)
                cx = x + w // 2
                cy = y + h // 2
                for m in state["monitors"]:
                    if m.rect.contains_point(cx, cy):
                        state["win_mon"][hwnd] = m.hmonitor
                        break
            return True

        def fake_show(hwnd: int, cmd: int) -> bool:
            shown.append((hwnd, cmd))
            if cmd == 3:
                state["zoomed"][hwnd] = True
                state["iconic"][hwnd] = False
            elif cmd == 9:
                state["zoomed"][hwnd] = False
                state["iconic"][hwnd] = False
            return True

        inp = InputController(
            fg_getter=lambda: 555,
            show_window_fn=fake_show,
            focus_fn=lambda h: (focused.append(h) or True),
            window_lister=lambda: [
                (555, 200, "Chrome_WidgetWin_1", "YouTube - Brave"),
                (666, 300, "Notepad", "notes.txt"),
            ],
            procs_lister=lambda: {200: "brave.exe", 300: "Notepad.exe"},
            monitors_lister=lambda: list(state["monitors"]),
            window_rect_getter=lambda h: state["win_rect"].get(h),
            window_pos_setter=fake_set_pos,
            window_monitor_getter=lambda h: state["win_mon"].get(h, 0),
            is_zoomed_fn=lambda h: state["zoomed"].get(h, False),
            is_iconic_fn=lambda h: state["iconic"].get(h, False),
        )

        # list_monitors reports both connected screens.
        list_res = inp.list_monitors()
        self.assertTrue(list_res.ok)
        self.assertEqual(list_res.data["count"], 2)

        # Fullscreen/maximize specific window by app name.
        max_res = inp.window_action("fullscreen", name="brave")
        self.assertTrue(max_res.ok)
        self.assertTrue(max_res.verified)
        self.assertIn(555, focused)
        self.assertIn((555, 3), shown)
        self.assertTrue(state["zoomed"][555])

        # Move maximized Brave to secondary screen (preserves maximize: restore -> move -> maximize).
        shown.clear()
        mv_res = inp.move_window_to_monitor(target="secondary", name="brave")
        self.assertTrue(mv_res.ok)
        self.assertTrue(mv_res.verified)
        self.assertEqual(state["win_mon"][555], 202)
        self.assertEqual(shown[0], (555, 9))
        self.assertEqual(shown[-1], (555, 3))
        self.assertTrue(state["zoomed"][555])

        # Already on secondary screen -> honest no-op success.
        same_res = inp.move_window_to_monitor(target="2", name="brave")
        self.assertTrue(same_res.ok)
        self.assertIn("already on", same_res.message.lower())

        # Move Notepad (matched by process name, not title!) from screen 2 back to laptop/primary.
        np_res = inp.move_window_to_monitor(target="laptop", name="notepad")
        self.assertTrue(np_res.ok)
        self.assertEqual(state["win_mon"][666], 101)
        self.assertTrue(state["zoomed"][666])

        # Moving small active window with maximize=True moves and maximizes on destination.
        state["win_mon"][555] = 101
        state["zoomed"][555] = False
        state["win_rect"][555] = (100, 100, 900, 700)
        mv_max = inp.move_window_to_monitor(target="right", maximize=True)
        self.assertTrue(mv_max.ok)
        self.assertEqual(state["win_mon"][555], 202)
        self.assertTrue(state["zoomed"][555])

        # Move failure when OS keeps window on original screen -> FAILED.
        state["allow_move"] = False
        state["win_mon"][555] = 101
        fail_res = inp.move_window_to_monitor(target="next", name="brave")
        self.assertFalse(fail_res.ok)
        self.assertEqual(fail_res.status, ActionStatus.FAILED)

        # Single monitor connected -> honest UNSUPPORTED.
        state["monitors"] = [mon1]
        one_res = inp.move_window_to_monitor(target="other")
        self.assertFalse(one_res.ok)
        self.assertEqual(one_res.status, ActionStatus.UNSUPPORTED)

        # Unknown target window -> honest FAILED.
        self.assertFalse(inp.window_action("maximize", name="blender").ok)

        # Generic "browser" matches whichever browser is actually open (Brave here).
        state["zoomed"][555] = False
        br_res = inp.window_action("maximize", name="browser")
        self.assertTrue(br_res.ok)
        self.assertTrue(state["zoomed"][555])

        # Possessive window names normalize cleanly ("Brave's window").
        state["zoomed"][555] = False
        pos_res = inp.window_action("maximize", name="Brave's window")
        self.assertTrue(pos_res.ok)
        self.assertTrue(state["zoomed"][555])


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
        self.assertEqual(
            parse_direct_command("Make my Brave full screen."),
            ActionRequest("window_action", {"action": "maximize", "name": "brave"}),
        )
        self.assertEqual(
            parse_direct_command("make this window full screen"),
            ActionRequest("window_action", {"action": "maximize"}),
        )
        self.assertEqual(
            parse_direct_command("maximize chrome"),
            ActionRequest("window_action", {"action": "maximize", "name": "chrome"}),
        )
        self.assertEqual(
            parse_direct_command("make notepad bigger"),
            ActionRequest("window_action", {"action": "maximize", "name": "notepad"}),
        )
        self.assertEqual(
            parse_direct_command("make notepad smaller"),
            ActionRequest("window_action", {"action": "restore", "name": "notepad"}),
        )
        self.assertEqual(
            parse_direct_command("exit full screen"),
            ActionRequest("window_action", {"action": "restore"}),
        )
        self.assertEqual(
            parse_direct_command("move brave to the second screen"),
            ActionRequest("move_window_to_monitor", {"target": "secondary", "name": "brave"}),
        )
        self.assertEqual(
            parse_direct_command("shift this window to the other screen"),
            ActionRequest("move_window_to_monitor", {"target": "next"}),
        )
        self.assertEqual(
            parse_direct_command("send notepad to my laptop screen"),
            ActionRequest("move_window_to_monitor", {"target": "primary", "name": "notepad"}),
        )
        self.assertEqual(
            parse_direct_command("move chrome to monitor 2 and make it full screen"),
            ActionRequest("move_window_to_monitor", {"target": "2", "name": "chrome", "maximize": True}),
        )
        self.assertEqual(
            parse_direct_command("move to other screen"),
            ActionRequest("move_window_to_monitor", {"target": "next"}),
        )
        self.assertEqual(
            parse_direct_command("Make Brave's window full screen."),
            ActionRequest("window_action", {"action": "maximize", "name": "brave"}),
        )
        self.assertEqual(
            parse_direct_command("Move Brave from this screen to the other screen."),
            ActionRequest("move_window_to_monitor", {"target": "next", "name": "brave"}),
        )
        self.assertEqual(
            parse_direct_command("Move Brave from screen 1 to screen 2."),
            ActionRequest("move_window_to_monitor", {"target": "2", "name": "brave"}),
        )
        self.assertEqual(
            parse_direct_command("Move this window from one screen to another."),
            ActionRequest("move_window_to_monitor", {"target": "next"}),
        )
        self.assertEqual(
            parse_direct_command("Switch Brave to the second screen."),
            ActionRequest("move_window_to_monitor", {"target": "secondary", "name": "brave"}),
        )
        self.assertEqual(
            parse_direct_command("Throw Brave on the other screen."),
            ActionRequest("move_window_to_monitor", {"target": "next", "name": "brave"}),
        )
        self.assertEqual(
            parse_direct_command("Take Brave to the second screen."),
            ActionRequest("move_window_to_monitor", {"target": "secondary", "name": "brave"}),
        )
        self.assertEqual(
            parse_direct_command("Move brave to screen to"),
            ActionRequest("move_window_to_monitor", {"target": "2", "name": "brave"}),
        )
        self.assertEqual(
            parse_direct_command("how many screens are connected"),
            ActionRequest("list_monitors"),
        )
        # Non-monitor phrases must NOT trigger move_window_to_monitor.
        self.assertIsNone(parse_direct_command("send email to john"))
        self.assertIsNone(parse_direct_command("move file to downloads"))
        self.assertIsNone(parse_direct_command("move this to another"))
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
        self.assertEqual(
            parse_llm_action('{"action": "move_window_to_monitor", "params": {"target": "secondary", "name": "brave", "maximize": true}}'),
            ActionRequest("move_window_to_monitor", {"target": "secondary", "name": "brave", "maximize": True}),
        )
        self.assertEqual(
            parse_llm_action('{"action": "window_action", "params": {"action": "maximize", "name": "brave"}}'),
            ActionRequest("window_action", {"action": "maximize", "name": "brave"}),
        )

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
