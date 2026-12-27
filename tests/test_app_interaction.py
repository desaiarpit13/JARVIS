"""Automated unit tests for real Notepad, Brave browser, and YouTube interaction."""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from core.assistant import Assistant  # noqa: E402
from core.vision.models import Rect, UiElement, UiSnapshot  # noqa: E402
from core.windows import (  # noqa: E402
    ActionRequest,
    ActionResult,
    ActionStatus,
    BraveBrowserController,
    NotepadAdapter,
    WindowInfo,
    WindowsController,
    YouTubeController,
    parse_direct_command,
    parse_youtube_search_results,
    rank_youtube_candidates,
)
from core.windows.adapters.browser import detect_page_blocker, is_safe_http_url  # noqa: E402
from interface.state import AssistantState, StateManager  # noqa: E402
from tests.test_voice import FakeAudioSource, FakeRecognizer, FakeStream, _pcm_block, _pump_until  # noqa: E402


class _FakeHttpResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class _FakeNotepadDoc:
    """In-memory Notepad document driven by fake InputController events."""

    def __init__(self, initial: str = "") -> None:
        self.text = initial
        self.selected_all = False
        self.actions: list[str] = []

    def type_text(self, text: str, press_enter: bool = False) -> ActionResult:
        if self.selected_all:
            self.text = ""
            self.selected_all = False
        self.text += text + ("\n" if press_enter else "")
        self.actions.append(f"type:{text}")
        return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=f"Typed: {text}")

    def press_hotkey(self, keys: str) -> ActionResult:
        self.actions.append(f"hotkey:{keys}")
        if keys == "ctrl+a":
            self.selected_all = True
        return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=f"Pressed {keys}")

    def press_key(self, key: str) -> ActionResult:
        self.actions.append(f"key:{key}")
        if key in ("delete", "backspace") and self.selected_all:
            self.text = ""
            self.selected_all = False
        elif key == "enter":
            self.text += "\n"
        return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=f"Pressed {key}")


class _FakeApps:
    def __init__(self, open_ok: bool = True, on_open=None) -> None:
        self.open_ok = open_ok
        self.on_open = on_open
        self.opened: list[str] = []

    def open_app(self, name: str) -> ActionResult:
        self.opened.append(name)
        if not self.open_ok:
            return ActionResult(ok=False, status=ActionStatus.FAILED, message=f"Could not open {name}.")
        if self.on_open:
            self.on_open(name)
        return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=f"Opened {name}.")


class NotepadAdapterTests(unittest.TestCase):
    def _make_adapter(self, doc: _FakeNotepadDoc, initially_open: bool = False,
                      open_ok: bool = True, focus_ok: bool = True,
                      read_ok: bool = True, save_fn=None):
        state = {"open": initially_open}
        win = WindowInfo(hwnd=1001, pid=42, class_name="Notepad", title="Untitled - Notepad", process_name="Notepad.exe")
        apps = _FakeApps(open_ok=open_ok, on_open=lambda _n: state.__setitem__("open", True))
        adapter = NotepadAdapter(
            apps=apps,
            input_ctrl=doc,
            window_finder=lambda: [win] if state["open"] else [],
            focus_fn=lambda _hwnd: focus_ok,
            editor_focuser=lambda _hwnd: True,
            doc_reader=lambda _hwnd: (read_ok, doc.text, "mock_uia" if read_ok else "read_error"),
            save_dialog_fn=save_fn,
            window_timeout_s=0.3,
            save_timeout_s=0.3,
        )
        return adapter, apps, win

    def test_open_write_short_multiline_append_and_verify(self) -> None:
        doc = _FakeNotepadDoc()
        adapter, apps, _ = self._make_adapter(doc, initially_open=False)

        r1 = adapter.write_text("Hello, how are you?", mode="append", open_if_needed=True)
        self.assertTrue(r1.ok)
        self.assertTrue(r1.verified)
        self.assertEqual(apps.opened, ["notepad"])
        self.assertEqual(doc.text, "Hello, how are you?")

        r2 = adapter.write_text("this is my JARVIS assistant.", mode="newline", open_if_needed=True)
        self.assertTrue(r2.ok)
        self.assertTrue(r2.verified)
        self.assertEqual(doc.text, "Hello, how are you?\nthis is my JARVIS assistant.")
        # Did not reopen Notepad redundantly.
        self.assertEqual(apps.opened, ["notepad"])

        r3 = adapter.write_text("Line 1\nLine 2\nLine 3", mode="replace", open_if_needed=True)
        self.assertTrue(r3.ok)
        self.assertEqual(doc.text, "Line 1\nLine 2\nLine 3")

    def test_select_all_and_clear_verified(self) -> None:
        doc = _FakeNotepadDoc("Existing notes")
        adapter, _, _ = self._make_adapter(doc, initially_open=True)

        sel = adapter.select_all()
        self.assertTrue(sel.ok)
        self.assertTrue(doc.selected_all)

        clr = adapter.clear_text()
        self.assertTrue(clr.ok)
        self.assertTrue(clr.verified)
        self.assertEqual(doc.text, "")

    def test_save_new_file_and_overwrite_requires_confirmation(self) -> None:
        doc = _FakeNotepadDoc("Important text")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "notes.txt"

            def fake_save(_win, path: Path, _confirmed: bool):
                path.write_text(doc.text, encoding="utf-8")
                return True, "saved"

            adapter, _, _ = self._make_adapter(doc, initially_open=True, save_fn=fake_save)

            # New file saves cleanly and verifies disk existence.
            r1 = adapter.save_as(str(dest))
            self.assertTrue(r1.ok)
            self.assertTrue(r1.verified)
            self.assertEqual(dest.read_text(encoding="utf-8"), "Important text")

            # Existing file MUST require confirmation before overwrite!
            r2 = adapter.save_as(str(dest), confirmed=False)
            self.assertFalse(r2.ok)
            self.assertTrue(r2.requires_confirmation)
            self.assertEqual(r2.status, ActionStatus.NEEDS_CONFIRMATION)

            # Confirmed overwrite succeeds.
            doc.text = "Updated text"
            r3 = adapter.save_as(str(dest), confirmed=True)
            self.assertTrue(r3.ok)
            self.assertEqual(dest.read_text(encoding="utf-8"), "Updated text")

            # Blocked script extension refused.
            r4 = adapter.save_as(str(Path(tmp) / "evil.ps1"))
            self.assertFalse(r4.ok)
            self.assertEqual(r4.status, ActionStatus.FAILED)

    def test_unverified_readback_reports_partial_and_missing_notepad_fails(self) -> None:
        doc = _FakeNotepadDoc()
        adapter_unverified, _, _ = self._make_adapter(doc, initially_open=True, read_ok=False)
        res = adapter_unverified.write_text("Hello")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, ActionStatus.PARTIAL)
        self.assertFalse(res.verified)

        adapter_missing, _, _ = self._make_adapter(doc, initially_open=False, open_ok=False)
        res2 = adapter_missing.write_text("Hello")
        self.assertFalse(res2.ok)
        self.assertEqual(res2.status, ActionStatus.FAILED)


def _yt_html(videos: list[dict]) -> str:
    payload = {
        "contents": {
            "twoColumnSearchResultsRenderer": {
                "primaryContents": {
                    "sectionListRenderer": {
                        "contents": [
                            {
                                "itemSectionRenderer": {
                                    "contents": [{"videoRenderer": v} for v in videos]
                                }
                            }
                        ]
                    }
                }
            }
        }
    }
    return f"<html><script>var ytInitialData = {json.dumps(payload)};</script></html>"


def _vid(vid_id: str, title: str, channel: str, verified: bool = False, artist: bool = False) -> dict:
    badges = []
    if artist:
        badges.append({"metadataBadgeRenderer": {"style": "BADGE_STYLE_TYPE_VERIFIED_ARTIST"}})
    elif verified:
        badges.append({"metadataBadgeRenderer": {"style": "BADGE_STYLE_TYPE_VERIFIED"}})
    return {
        "videoId": vid_id,
        "title": {"runs": [{"text": title}]},
        "ownerText": {"runs": [{"text": channel}]},
        "lengthText": {"simpleText": "3:24"},
        "viewCountText": {"simpleText": "10M views"},
        "ownerBadges": badges,
    }


class _FakeCdp:
    def __init__(self, available: bool = False, states: list[dict] | None = None) -> None:
        self.available = available
        self.states = list(states or [])
        self.navigated: list[str] = []
        self.clicked: list[str] = []
        self.evals: list[str] = []

    def is_available(self) -> bool:
        return self.available

    def pick_tab(self, prefer_domain: str = "youtube.com"):
        return {"url": "https://www.youtube.com", "title": "YouTube", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/page/1"}

    def open_tab(self, url: str):
        self.navigated.append(url)
        return {"url": url, "webSocketDebuggerUrl": "ws://127.0.0.1:9222/page/1"}

    def navigate(self, _ws: str, url: str) -> bool:
        self.navigated.append(url)
        return True

    def eval_value(self, _ws: str, expr: str):
        self.evals.append(expr)
        if "readyState" in expr and "querySelector" not in expr:
            return "complete"
        if "querySelector('video')" in expr and ".pause()" in expr:
            self.states = [{"found": True, "paused": True, "ended": False, "readyState": 4, "currentTime": 10.0, "title": "Believer", "url": "https://www.youtube.com/watch?v=7wtfhZwyrcc", "text": ""}]
            return None
        if "querySelector('video')" in expr and ".play()" in expr:
            self.states = [{"found": True, "paused": False, "ended": False, "readyState": 4, "currentTime": 10.5, "title": "Believer", "url": "https://www.youtube.com/watch?v=7wtfhZwyrcc", "text": ""}]
            return None
        if "querySelector('video')" in expr:
            if len(self.states) > 1:
                return self.states.pop(0)
            return self.states[0] if self.states else None
        if "el.click()" in expr:
            self.clicked.append(expr)
            # Simulate autoplay click starting playback.
            self.states = [
                {"found": True, "paused": False, "ended": False, "readyState": 4, "currentTime": 0.2, "title": "Believer", "url": "https://www.youtube.com/watch?v=7wtfhZwyrcc", "text": ""},
                {"found": True, "paused": False, "ended": False, "readyState": 4, "currentTime": 1.1, "title": "Believer", "url": "https://www.youtube.com/watch?v=7wtfhZwyrcc", "text": ""},
            ]
            return True
        return None


class _FakeUia:
    def __init__(self, snapshots: list[UiSnapshot]) -> None:
        self.snapshots = list(snapshots)
        self.invoked: list[tuple[int, str, str]] = []

    def inspect_window(self, hwnd: int | None = None, cancel_event=None):
        if len(self.snapshots) > 1:
            return self.snapshots.pop(0)
        return self.snapshots[0] if self.snapshots else UiSnapshot("", hwnd or 0, ())

    def invoke_element(self, hwnd: int, name: str, control_type: str, cancel_event=None):
        self.invoked.append((hwnd, name, control_type))
        return True, f"invoked {name}"


class BraveAndYouTubeTests(unittest.TestCase):
    def test_url_safety_and_blocker_detection(self) -> None:
        self.assertTrue(is_safe_http_url("https://www.youtube.com/watch?v=abc12345"))
        self.assertFalse(is_safe_http_url("javascript:alert(1)"))
        self.assertFalse(is_safe_http_url("file:///C:/Windows/win.ini"))
        self.assertFalse(is_safe_http_url("brave://settings/passwords"))

        self.assertEqual(detect_page_blocker("Please complete captcha to continue")[0], "captcha")
        self.assertEqual(detect_page_blocker("This video is age-restricted")[0], "age_restricted")
        self.assertEqual(detect_page_blocker("Sign in to confirm you're not a bot")[0], "login_required")
        self.assertEqual(detect_page_blocker("", "https://consent.youtube.com/m")[0], "consent_required")
        self.assertIsNone(detect_page_blocker("Imagine Dragons - Believer"))

    def test_search_parsing_and_official_ranking(self) -> None:
        html = _yt_html([
            _vid("cov123456", "Believer Piano Cover", "RandomCovers"),
            _vid("7wtfhZwyrcc", "Imagine Dragons - Believer (Official Music Video)", "ImagineDragonsVEVO", verified=True, artist=True),
            _vid("rea123456", "Believer Reaction!", "ReactGuy"),
        ])
        cands = parse_youtube_search_results(html)
        self.assertEqual(len(cands), 3)
        ranked = rank_youtube_candidates(cands, "Believer", artist="Imagine Dragons")
        self.assertEqual(ranked[0][1].video_id, "7wtfhZwyrcc")

    def test_play_verifies_playback_and_recovers_blocked_autoplay_via_cdp(self) -> None:
        html = _yt_html([
            _vid("7wtfhZwyrcc", "Imagine Dragons - Believer (Official Music Video)", "ImagineDragonsVEVO", artist=True),
        ])
        cdp = _FakeCdp(available=True, states=[
            # Autoplay initially blocked (paused=True) -> controller clicks .ytp-play-button and verifies advancing currentTime!
            {"found": True, "paused": True, "ended": False, "readyState": 4, "currentTime": 0.0, "title": "Believer", "url": "https://www.youtube.com/watch?v=7wtfhZwyrcc", "text": ""},
        ])
        win = WindowInfo(2001, 77, "Chrome_WidgetWin_1", "YouTube - Brave", "brave.exe")
        browser = BraveBrowserController(
            cdp=cdp,
            window_finder=lambda: [win],
            focus_fn=lambda _h: True,
        )
        yt = YouTubeController(
            browser=browser,
            opener=lambda _req, timeout=None: _FakeHttpResp(html.encode("utf-8")),
            verify_timeout_s=3.0,
        )
        res = yt.play("Believer", artist="Imagine Dragons")
        self.assertTrue(res.ok)
        self.assertTrue(res.verified)
        self.assertEqual(res.status, ActionStatus.SUCCESS)
        self.assertEqual(cdp.navigated, ["https://www.youtube.com/watch?v=7wtfhZwyrcc"])
        self.assertEqual(len(cdp.clicked), 1)
        self.assertIn("Now playing", res.message)

        # Pause / Resume / Stop verify state via CDP.
        self.assertTrue(yt.control_media("pause").ok)
        self.assertTrue(yt.control_media("resume").ok)
        self.assertTrue(yt.control_media("stop").ok)

    def test_play_via_uia_clicks_play_button_when_autoplay_blocked(self) -> None:
        html = _yt_html([
            _vid("pesamale123", "Pesamale Official Video", "MusicOfficial", artist=True),
        ])
        play_snap = UiSnapshot("Pesamale - YouTube - Brave", 2001, (
            UiElement("Play (k)", "Button", Rect(10, 10, 40, 40), True, False, False),
        ))
        pause_snap = UiSnapshot("Pesamale - YouTube - Brave", 2001, (
            UiElement("Pause (k)", "Button", Rect(10, 10, 40, 40), True, False, False),
        ))
        uia = _FakeUia([play_snap, pause_snap])
        peaks = iter([0.0, 0.25])
        win = WindowInfo(2001, 77, "Chrome_WidgetWin_1", "YouTube - Brave", "brave.exe")
        browser = BraveBrowserController(
            cdp=_FakeCdp(available=False),
            uia=uia,
            window_finder=lambda: [win],
            focus_fn=lambda _h: True,
            input_ctrl=_FakeNotepadDoc(),
            audio_peak_fn=lambda: next(peaks, 0.25),
            exe_resolver=lambda: "brave.exe",
            launcher=lambda _argv: None,    # never open a real tab from a unit test
            page_load_timeout_s=0.3,
        )
        yt = YouTubeController(
            browser=browser,
            opener=lambda _req, timeout=None: _FakeHttpResp(html.encode("utf-8")),
            verify_timeout_s=2.0,
        )
        res = yt.play("Pesamale")
        self.assertTrue(res.ok)
        self.assertTrue(res.verified)
        self.assertEqual(uia.invoked, [(2001, "Play (k)", "Button")])

    def test_brave_navigate_reuses_existing_window_via_ipc(self) -> None:
        launched: list[list[str]] = []
        win = WindowInfo(3933, 55, "Chrome_WidgetWin_1", "Pesamale - YouTube - Brave", "brave.exe")
        browser = BraveBrowserController(
            cdp=_FakeCdp(available=False),
            window_finder=lambda: [win],
            focus_fn=lambda _h: True,
            exe_resolver=lambda: r"C:\Users\Test\AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe",
            launcher=lambda argv: launched.append(argv),
            page_load_timeout_s=0.2,
        )
        ok, method, data = browser.navigate("https://www.youtube.com/watch?v=ptwUYrguUI8", reuse_tab=True)
        self.assertTrue(ok)
        self.assertEqual(method, "brave_ipc_tab")
        self.assertTrue(data.get("reused_window"))
        self.assertEqual(
            launched,
            [[r"C:\Users\Test\AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe", "https://www.youtube.com/watch?v=ptwUYrguUI8"]],
        )

    def test_ambiguous_results_and_unavailable_results_and_blocker(self) -> None:
        # Unavailable results
        yt_empty = YouTubeController(
            browser=BraveBrowserController(cdp=_FakeCdp(available=False), window_finder=lambda: []),
            opener=lambda _req, timeout=None: _FakeHttpResp(_yt_html([]).encode("utf-8")),
        )
        r_empty = yt_empty.play("nonexistent song xyz")
        self.assertFalse(r_empty.ok)
        self.assertEqual(r_empty.status, ActionStatus.FAILED)

        # Ambiguous top 2 verified artists with different titles
        html_amb = _yt_html([
            _vid("vid_adele1", "Hello - Adele Official", "AdeleVEVO", verified=True, artist=True),
            _vid("vid_lionel", "Hello (1983) Lionel", "LionelRichieVEVO", verified=True, artist=True),
        ])
        yt_amb = YouTubeController(
            browser=BraveBrowserController(cdp=_FakeCdp(available=False), window_finder=lambda: []),
            opener=lambda _req, timeout=None: _FakeHttpResp(html_amb.encode("utf-8")),
        )
        r_amb = yt_amb.play("Hello")
        self.assertFalse(r_amb.ok)
        self.assertEqual(r_amb.status, ActionStatus.NEEDS_USER_INTERACTION)
        self.assertEqual(len(r_amb.data["clarify_choices"]), 2)

        # Blocker (age restricted / sign in) reported honestly without bypassing!
        html_one = _yt_html([_vid("blk123456", "Song Title", "ArtistVEVO", artist=True)])
        cdp_blk = _FakeCdp(available=True, states=[
            {"found": False, "title": "YouTube", "url": "https://www.youtube.com/watch?v=blk123456",
             "text": "Sign in to confirm your age. This video may be inappropriate for some users."}
        ])
        win = WindowInfo(2001, 77, "Chrome_WidgetWin_1", "YouTube - Brave", "brave.exe")
        yt_blk = YouTubeController(
            browser=BraveBrowserController(cdp=cdp_blk, window_finder=lambda: [win], focus_fn=lambda _h: True),
            opener=lambda _req, timeout=None: _FakeHttpResp(html_one.encode("utf-8")),
            verify_timeout_s=1.0,
        )
        r_blk = yt_blk.play("Song Title")
        self.assertFalse(r_blk.ok)
        self.assertEqual(r_blk.status, ActionStatus.NEEDS_USER_INTERACTION)
        self.assertIn("age-restricted", r_blk.message.lower())


class AppInteractionRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def test_direct_command_parsers_for_notepad_and_youtube(self) -> None:
        self.assertEqual(
            parse_direct_command("Jarvis, open Notepad and write Hello, how are you?"),
            ActionRequest("notepad_write", {"text": "Hello, how are you?", "mode": "append", "open_if_needed": True}),
        )
        self.assertEqual(
            parse_direct_command("Write Hello World in Notepad."),
            ActionRequest("notepad_write", {"text": "Hello World", "mode": "append", "open_if_needed": True}),
        )
        self.assertEqual(
            parse_direct_command("Add another line saying this is my JARVIS assistant."),
            ActionRequest("notepad_write", {"text": "this is my JARVIS assistant.", "mode": "newline", "open_if_needed": True}),
        )
        self.assertEqual(
            parse_direct_command("Write a paragraph about artificial intelligence."),
            ActionRequest("notepad_write_generated", {"topic": "artificial intelligence", "style": "paragraph"}),
        )
        req_date = parse_direct_command("Write today's date.")
        self.assertIsNotNone(req_date)
        self.assertEqual(req_date.action, "notepad_write")
        self.assertEqual(parse_direct_command("Clear the text in Notepad."), ActionRequest("notepad_clear", {"open_if_needed": False}))
        self.assertEqual(parse_direct_command("Select all text."), ActionRequest("notepad_select_all", {"open_if_needed": False}))
        self.assertEqual(parse_direct_command("Save this file as notes.txt."), ActionRequest("notepad_save", {"filename": "notes.txt"}))

        self.assertEqual(parse_direct_command("Play Pesamale."), ActionRequest("youtube_play", {"query": "Pesamale"}))
        self.assertEqual(parse_direct_command("Open Brave, YouTube, and play Pesamale."), ActionRequest("youtube_play", {"query": "Pesamale"}))
        self.assertEqual(parse_direct_command("Open Brave and play Pesamale."), ActionRequest("youtube_play", {"query": "Pesamale"}))
        self.assertEqual(parse_direct_command("Open Brave, go to YouTube, and play Pesamale."), ActionRequest("youtube_play", {"query": "Pesamale"}))
        self.assertEqual(parse_direct_command("Open YouTube and play Pesamale."), ActionRequest("youtube_play", {"query": "Pesamale"}))
        self.assertEqual(parse_direct_command("Play Pesamale on YouTube."), ActionRequest("youtube_play", {"query": "Pesamale"}))
        self.assertEqual(parse_direct_command("Play Pesamale in Brave."), ActionRequest("youtube_play", {"query": "Pesamale"}))
        self.assertEqual(parse_direct_command("Play Pesamale on YouTube in Brave."), ActionRequest("youtube_play", {"query": "Pesamale"}))
        self.assertEqual(parse_direct_command("Open Brave and play Believer by Imagine Dragons."), ActionRequest("youtube_play", {"query": "Believer Imagine Dragons", "artist": "Imagine Dragons"}))
        self.assertEqual(parse_direct_command("Play Believer by Imagine Dragons on YouTube."), ActionRequest("youtube_play", {"query": "Believer Imagine Dragons", "artist": "Imagine Dragons"}))
        self.assertEqual(parse_direct_command("Play next."), ActionRequest("media_control", {"command": "next"}))
        self.assertEqual(
            parse_direct_command("Play Believer by Imagine Dragons."),
            ActionRequest("youtube_play", {"query": "Believer Imagine Dragons", "artist": "Imagine Dragons"}),
        )
        self.assertEqual(parse_direct_command("Play some relaxing music."), ActionRequest("youtube_play", {"query": "relaxing music"}))
        self.assertEqual(parse_direct_command("Play instrumental music."), ActionRequest("youtube_play", {"query": "instrumental music"}))
        self.assertEqual(
            parse_direct_command("Play the latest song by Arijit Singh."),
            ActionRequest("youtube_play", {"query": "latest song by arijit singh", "artist": "arijit singh", "latest": True}),
        )
        self.assertEqual(parse_direct_command("Pause the song."), ActionRequest("media_control", {"command": "pause"}))
        self.assertEqual(parse_direct_command("Resume playback."), ActionRequest("media_control", {"command": "resume"}))
        self.assertEqual(parse_direct_command("Play the next song."), ActionRequest("media_control", {"command": "next"}))
        self.assertEqual(parse_direct_command("Play the previous song."), ActionRequest("media_control", {"command": "previous"}))
        self.assertEqual(parse_direct_command("Stop the music."), ActionRequest("media_control", {"command": "stop"}))
        self.assertEqual(parse_direct_command("Increase the music volume."), ActionRequest("change_volume", {"direction": 1, "delta": None}))
        self.assertEqual(parse_direct_command("Decrease the music volume."), ActionRequest("change_volume", {"direction": -1, "delta": None}))

    def test_ollama_paragraph_generation_writes_and_verifies_in_notepad(self) -> None:
        doc = _FakeNotepadDoc()
        win = WindowInfo(1001, 42, "Notepad", "Untitled - Notepad", "Notepad.exe")
        notepad = NotepadAdapter(
            apps=_FakeApps(open_ok=True),
            input_ctrl=doc,
            window_finder=lambda: [win],
            focus_fn=lambda _h: True,
            editor_focuser=lambda _h: True,
            doc_reader=lambda _h: (True, doc.text, "mock_uia"),
        )

        class _FakeOllama:
            def ask(self, _prompt: str) -> str:
                return "Artificial intelligence enables machines to learn patterns and assist humans."

        states = StateManager()
        replies: list[str] = []
        with patch.object(config, "TTS_ENABLED", False), \
                patch.object(config, "SPEAKING_HOLD_MS", 20):
            assistant = Assistant(
                states,
                ollama_client=_FakeOllama(),
                windows_controller=WindowsController(notepad=notepad),
            )
            assistant.reply.connect(replies.append)
            assistant._source_factory = lambda: FakeAudioSource([_pcm_block(1200)])
            assistant.recognizer = FakeRecognizer(
                loaded=True,
                stream_factory=lambda _r: FakeStream(phrases=[("phrase", "Write a paragraph about artificial intelligence.")]),
            )
            assistant.toggle_listening()
            _pump_until(lambda: states.state is AssistantState.LISTENING)
            assistant.toggle_listening()
            self.assertTrue(_pump_until(lambda: len(replies) == 1, timeout=3.0))
            self.assertIn("Artificial intelligence enables machines", doc.text)
            self.assertIn("Wrote and verified in Notepad", replies[0])
            assistant.shutdown()


if __name__ == "__main__":
    unittest.main()
