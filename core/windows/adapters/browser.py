"""Reusable Brave browser controller with CDP + UI Automation dual backend.

Backend selection:
    1. Localhost Chrome DevTools Protocol (CDP) via ``websockets`` when Brave
       exposes ``http://127.0.0.1:<port>/json/list``. Never passes unsafe flags,
       never reads cookies, passwords, or saved credentials.
    2. Win32 + Windows UI Automation fallback for any existing Brave window,
       including Core Audio session peak inspection for real media verification.

Security guarantees:
    - Only allows ``http://`` and ``https://`` navigation URLs.
    - Never executes arbitrary LLM-generated JavaScript.
    - Never reads cookies, passwords, saved credentials, or payment forms.
    - Detects and reports login walls, age restrictions, CAPTCHAs, and consent
      screens honestly as ``NEEDS_USER_INTERACTION`` without bypassing them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

import config
from core.vision.models import UiSnapshot
from core.vision.uia import WindowsUiAutomation
from core.windows.app_interaction import (
    BaseAppAdapter,
    WindowInfo,
    bring_window_to_foreground,
    find_app_windows,
)
from core.windows.apps import AppManager
from core.windows.input import InputController
from core.windows.system import get_process_audio_peak

browser_log = logging.getLogger("jarvis.actions")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)

_BLOCKER_PATTERNS: list[tuple[str, str, tuple[str, ...]]] = [
    (
        "captcha",
        "A CAPTCHA or human-verification challenge is blocking the page. Please complete it in Brave.",
        ("i'm not a robot", "verify you are human", "recaptcha", "captcha", "unusual traffic"),
    ),
    (
        "age_restricted",
        "This video is age-restricted and requires your confirmation in Brave.",
        ("age-restricted", "confirm your age", "inappropriate for some users", "sign in to confirm your age"),
    ),
    (
        "login_required",
        "YouTube is asking you to sign in before playing this video. Please sign in directly in Brave.",
        ("sign in to confirm you", "sign in to continue", "sign in to watch"),
    ),
    (
        "consent_required",
        "YouTube is displaying a cookie or privacy consent screen. Please choose your preference in Brave.",
        ("before you continue to youtube", "before you continue to google"),
    ),
    (
        "video_unavailable",
        "This video is unavailable or cannot be played on YouTube.",
        ("this video is unavailable", "video unavailable", "this video has been removed", "private video"),
    ),
    (
        "network_error",
        "Brave could not load the page due to a network or site error.",
        ("no internet", "this site can’t be reached", "this site can't be reached", "dns_probe_finished"),
    ),
]


def is_safe_http_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urllib.parse.urlparse(url.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def detect_page_blocker(text: str = "", url: str = "") -> tuple[str, str] | None:
    """Return ``(blocker_code, user_message)`` if a page blocker is detected, else None."""
    ulow = (url or "").lower()
    if "accounts.google.com" in ulow:
        return (
            "login_required",
            "The browser was redirected to a sign-in page. Please sign in directly in Brave.",
        )
    if "consent.youtube.com" in ulow or "consent.google.com" in ulow:
        return (
            "consent_required",
            "A privacy consent screen is open. Please choose your preference in Brave.",
        )
    blob = (text or "").lower()
    if not blob:
        return None
    for code, message, markers in _BLOCKER_PATTERNS:
        if any(m in blob for m in markers):
            return code, message
    return None


def discover_brave_installation() -> tuple[str | None, str]:
    """Discover the actual Brave executable path and install scope on Windows.

    Checks HKCU/HKLM App Paths registry keys, PATH, and standard per-user /
    system-wide locations. Returns ``(exe_path, scope)`` where scope is
    ``"per-user"``, ``"system-wide"``, or ``"unknown"``.
    """
    def _scope_for(path: str) -> str:
        low = path.lower()
        local = os.environ.get("LOCALAPPDATA", "").lower()
        if local and low.startswith(local):
            return "per-user"
        if "\\users\\" in low:
            return "per-user"
        if "program files" in low:
            return "system-wide"
        return "unknown"

    if os.name == "nt":
        try:
            import winreg

            queries = [
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\brave.exe", "per-user"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\brave.exe", "system-wide"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\brave.exe", "system-wide"),
            ]
            for hive, subkey, scope in queries:
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        raw = str(winreg.QueryValue(key, None) or "").strip().strip('"')
                        if raw and os.path.isfile(raw):
                            return raw, scope
                except OSError:
                    continue
        except ImportError:
            pass

    on_path = shutil.which("brave.exe")
    if on_path and os.path.isfile(on_path):
        return on_path, _scope_for(on_path)

    candidates = [
        (os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"), "per-user"),
        (os.path.expandvars(r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe"), "system-wide"),
        (os.path.expandvars(r"%ProgramFiles(x86)%\BraveSoftware\Brave-Browser\Application\brave.exe"), "system-wide"),
    ]
    for path, scope in candidates:
        if path and os.path.isfile(path):
            return path, scope
    return None, "missing"


def _resolve_brave_exe() -> str | None:
    exe, _scope = discover_brave_installation()
    return exe


class _LocalCdpClient:
    """Minimal localhost-only Chrome DevTools Protocol helper using ``websockets``."""

    def __init__(self, port: int = config.BROWSER_CDP_PORT, timeout_s: float = 4.0) -> None:
        self.port = int(port)
        self.timeout_s = float(timeout_s)

    def _http_json(self, path: str, method: str = "GET") -> Any | None:
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(url, method=method)
        try:
            with urllib.request.urlopen(req, timeout=min(1.5, self.timeout_s)) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            return None

    def is_available(self) -> bool:
        return self._http_json("/json/version") is not None

    def list_tabs(self) -> list[dict[str, Any]]:
        data = self._http_json("/json/list")
        if not isinstance(data, list):
            return []
        return [t for t in data if isinstance(t, dict) and t.get("type") == "page"]

    def pick_tab(self, prefer_domain: str = "youtube.com") -> dict[str, Any] | None:
        tabs = self.list_tabs()
        if not tabs:
            return None
        for tab in tabs:
            if prefer_domain and prefer_domain in str(tab.get("url", "")).lower():
                return tab
        return tabs[0]

    def open_tab(self, url: str) -> dict[str, Any] | None:
        enc = urllib.parse.quote(url, safe="")
        data = self._http_json(f"/json/new?{enc}", method="PUT")
        if isinstance(data, dict):
            return data
        return None

    def send_command(self, ws_url: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if not ws_url or not ws_url.startswith("ws://127.0.0.1:"):
            return None

        async def _run() -> dict[str, Any] | None:
            import websockets

            async with websockets.connect(ws_url, open_timeout=self.timeout_s, close_timeout=1.0) as ws:
                payload = {"id": 1, "method": method, "params": params or {}}
                await ws.send(json.dumps(payload))
                deadline = time.monotonic() + self.timeout_s
                while time.monotonic() < deadline:
                    raw = await asyncio.wait_for(ws.recv(), timeout=max(0.2, deadline - time.monotonic()))
                    msg = json.loads(raw)
                    if msg.get("id") == 1:
                        return msg
            return None

        try:
            return asyncio.run(_run())
        except Exception:
            return None

    def navigate(self, ws_url: str, url: str) -> bool:
        if not is_safe_http_url(url):
            return False
        resp = self.send_command(ws_url, "Page.navigate", {"url": url})
        return bool(resp and not resp.get("error"))

    def eval_value(self, ws_url: str, expression: str) -> Any:
        resp = self.send_command(
            ws_url,
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": False},
        )
        if not resp or resp.get("error"):
            return None
        result = resp.get("result", {}).get("result", {})
        if result.get("type") == "undefined":
            return None
        return result.get("value")


class BraveBrowserController(BaseAppAdapter):
    """Reusable controller for launching, navigating, inspecting, and controlling Brave."""

    app_name = "brave"
    _PROCESS_NAMES = ("brave.exe",)
    _WINDOW_CLASSES = ("Chrome_WidgetWin_1",)

    def __init__(self,
                 apps: AppManager | None = None,
                 input_ctrl: InputController | None = None,
                 uia: WindowsUiAutomation | None = None,
                 cdp: _LocalCdpClient | None = None,
                 window_finder: Callable | None = None,
                 focus_fn: Callable | None = None,
                 audio_peak_fn: Callable | None = None,
                 exe_resolver: Callable | None = None,
                 launcher: Callable | None = None,
                 page_load_timeout_s: float | None = None) -> None:
        self._apps = apps or AppManager()
        self._input = input_ctrl or InputController()
        self._uia = uia or WindowsUiAutomation(max_elements=100, max_depth=8, timeout_s=8.0)
        self._cdp = cdp or _LocalCdpClient(port=config.BROWSER_CDP_PORT)
        self._window_finder = window_finder
        self._focus_fn = focus_fn or bring_window_to_foreground
        self._audio_peak_fn = audio_peak_fn or (lambda: get_process_audio_peak(self._PROCESS_NAMES))
        self._exe_resolver = exe_resolver or _resolve_brave_exe
        self._launcher = launcher
        self._page_load_timeout_s = float(
            config.BROWSER_PAGE_LOAD_TIMEOUT_S if page_load_timeout_s is None else page_load_timeout_s
        )

    def find_window(self) -> WindowInfo | None:
        wins = self._find_windows()
        return wins[0] if wins else None

    def _find_windows(self) -> list[WindowInfo]:
        if self._window_finder is not None:
            return list(self._window_finder())
        wins = find_app_windows(
            process_names=self._PROCESS_NAMES,
            class_names=self._WINDOW_CLASSES,
        )
        # Brave also owns untitled helper windows (tooltips, status bubbles).
        return [w for w in wins if w.title]

    def window_titles(self) -> list[str]:
        return [w.title for w in self._find_windows()]

    def is_cdp_available(self) -> bool:
        try:
            return bool(self._cdp.is_available())
        except Exception:
            return False

    def ensure_open(self, url: str | None = None) -> WindowInfo | None:
        """Reuse an existing Brave window if open; otherwise launch Brave cleanly."""
        if url is not None and not is_safe_http_url(url):
            return None
        wins = self._find_windows()
        if wins:
            return wins[0]

        exe = self._exe_resolver()
        if exe:
            argv = [exe]
            if url:
                argv.append(url)
            try:
                if self._launcher is not None:
                    self._launcher(argv)
                else:
                    subprocess.Popen(
                        argv,
                        shell=False,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=_DETACHED_PROCESS,
                    )
            except OSError:
                res = self._apps.open_app("brave")
                if not res.ok:
                    return None
        else:
            res = self._apps.open_app("brave")
            if not res.ok:
                return None

        deadline = time.monotonic() + config.WIN_OPEN_TIMEOUT_S
        while time.monotonic() < deadline:
            wins = self._find_windows()
            if wins:
                return wins[0]
            time.sleep(0.15)
        return None

    def focus(self, hwnd: int | None = None) -> bool:
        target = hwnd
        if not target:
            win = self.find_window()
            if win is None:
                return False
            target = win.hwnd
        return bool(self._focus_fn(target))

    def get_media_audio_peak(self) -> float | None:
        try:
            return self._audio_peak_fn()
        except Exception:
            return None

    def get_state(self) -> dict[str, Any]:
        win = self.find_window()
        peak = self.get_media_audio_peak()
        state: dict[str, Any] = {
            "open": win is not None,
            "hwnd": win.hwnd if win else 0,
            "title": win.title if win else "",
            "audio_peak": peak,
            "cdp": False,
            "url": "",
            "ready_state": "",
        }
        if self.is_cdp_available():
            tab = self._cdp.pick_tab()
            if tab is not None:
                state["cdp"] = True
                state["url"] = str(tab.get("url", ""))
                state["title"] = str(tab.get("title", state["title"]))
                ws = str(tab.get("webSocketDebuggerUrl", ""))
                if ws:
                    rs = self._cdp.eval_value(ws, "document.readyState")
                    if isinstance(rs, str):
                        state["ready_state"] = rs
        return state

    def navigate(
        self,
        url: str,
        reuse_tab: bool = True,
        prefer_domain: str = "youtube.com",
        wait_for_title_not: tuple[str, ...] = (),
        timeout_s: float | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        """Navigate Brave to a validated http(s) URL, reusing existing window/tab."""
        if not is_safe_http_url(url):
            return False, f"Blocked unsafe or invalid URL: {url!r}", {"reason": "invalid_url"}

        wait_s = self._page_load_timeout_s if timeout_s is None else float(timeout_s)
        existing_win = self.find_window()

        # Prefer CDP when already exposed by Brave.
        if self.is_cdp_available():
            tab = self._cdp.pick_tab(prefer_domain=prefer_domain) if reuse_tab else None
            if tab is None:
                tab = self._cdp.open_tab(url)
                if tab is not None:
                    ws = str(tab.get("webSocketDebuggerUrl", ""))
                    if existing_win:
                        self._focus_fn(existing_win.hwnd)
                    self._wait_cdp_load(ws, wait_s)
                    return True, "cdp_new_tab", {"ws_url": ws, "url": url, "hwnd": existing_win.hwnd if existing_win else 0}
            else:
                ws = str(tab.get("webSocketDebuggerUrl", ""))
                if self._cdp.navigate(ws, url):
                    if existing_win:
                        self._focus_fn(existing_win.hwnd)
                    self._wait_cdp_load(ws, wait_s)
                    return True, "cdp_navigate", {"ws_url": ws, "url": url, "hwnd": existing_win.hwnd if existing_win else 0}

        # Standard Brave window: use Brave's native single-instance IPC
        # (`brave.exe <url>`). When Brave is already open, this opens the EXACT
        # URL in a new tab of the existing window without duplicating windows,
        # without overwriting the active tab, and without SendInput corruption.
        exe = self._exe_resolver()
        if existing_win is None:
            win = self.ensure_open(url=url)
            if win is None:
                browser_log.error(
                    "BRAVE_NAV method=launch ok=False exe=%s reason=brave_unavailable url=%s",
                    exe or "missing", url,
                )
                return False, "Could not launch Brave browser or detect its window.", {"reason": "brave_unavailable"}
            self._focus_fn(win.hwnd)
            title = self._wait_title_ready(win.hwnd, wait_for_title_not, wait_s)
            browser_log.info(
                "BRAVE_NAV method=brave_launch_url ok=True hwnd=%s title=%r url=%s",
                win.hwnd, title, url,
            )
            return True, "brave_launch_url", {"hwnd": win.hwnd, "title": title, "url": url, "loaded": bool(title) and title.lower() not in ("new tab - brave", "brave", "untitled - brave")}

        prev_title = existing_win.title
        if exe:
            try:
                if self._launcher is not None:
                    self._launcher([exe, url])
                else:
                    subprocess.Popen(
                        [exe, url],
                        shell=False,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=_DETACHED_PROCESS,
                    )
                self._focus_fn(existing_win.hwnd)
                skip = tuple(t.lower() for t in wait_for_title_not)
                title = self._wait_title_ready(existing_win.hwnd, skip, wait_s, prev_title=prev_title)
                browser_log.info(
                    "BRAVE_NAV method=brave_ipc_tab ok=True hwnd=%s reused=True title=%r url=%s",
                    existing_win.hwnd, title, url,
                )
                return True, "brave_ipc_tab", {
                    "hwnd": existing_win.hwnd,
                    "title": title,
                    "url": url,
                    "loaded": title != prev_title,
                    "reused_window": True,
                }
            except OSError as error:
                browser_log.warning("BRAVE_NAV ipc_failed=%s falling back to address bar", error)

        if not self._focus_fn(existing_win.hwnd):
            return False, "Found Brave, but could not bring its window to the foreground.", {
                "reason": "focus_failed",
                "hwnd": existing_win.hwnd,
            }

        if not reuse_tab:
            self._input.press_hotkey("ctrl+t")
            time.sleep(0.15)
        self._input.press_hotkey("ctrl+l")
        time.sleep(0.1)
        res = self._input.type_text(url, press_enter=True)
        if not res.ok:
            return False, f"Could not enter URL into Brave: {res.message}", {"reason": "type_url_failed"}

        skip = tuple(t.lower() for t in wait_for_title_not)
        title = self._wait_title_ready(existing_win.hwnd, skip, wait_s, prev_title=prev_title)
        return True, "win32_address_bar", {
            "hwnd": existing_win.hwnd, "title": title, "url": url, "loaded": title != prev_title}

    def _wait_cdp_load(self, ws_url: str, timeout_s: float) -> bool:
        if not ws_url:
            return False
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            rs = self._cdp.eval_value(ws_url, "document.readyState")
            if rs == "complete":
                return True
            time.sleep(0.2)
        return False

    def _wait_title_ready(
        self,
        hwnd: int,
        not_matching: tuple[str, ...],
        timeout_s: float,
        prev_title: str = "",
    ) -> str:
        deadline = time.monotonic() + timeout_s
        last_title = prev_title
        while time.monotonic() < deadline:
            wins = self._find_windows()
            match = next((w for w in wins if w.hwnd == hwnd), wins[0] if wins else None)
            if match is not None:
                title = match.title.strip()
                last_title = title
                tlow = title.lower()
                if title and tlow != prev_title.lower() and not any(tlow == s for s in not_matching):
                    if tlow not in ("new tab - brave", "brave", "untitled - brave"):
                        return title
            time.sleep(0.25)
        return last_title

    def inspect_elements(self, hwnd: int | None = None) -> UiSnapshot | None:
        win_hwnd = hwnd or (self.find_window().hwnd if self.find_window() else 0)
        if not win_hwnd:
            return None
        try:
            return self._uia.inspect_window(hwnd=win_hwnd)
        except Exception:
            return None

    def click_element(self, hwnd: int, name: str, control_type: str = "Button") -> tuple[bool, str]:
        try:
            return self._uia.invoke_element(hwnd, name, control_type)
        except Exception as error:
            return False, str(error)

    def get_cdp_media_state(self, ws_url: str) -> dict[str, Any] | None:
        if not ws_url:
            return None
        expr = (
            "(function(){"
            "var v=document.querySelector('video');"
            "var b=document.body?document.body.innerText.slice(0,1800):'';"
            "if(!v){return {found:false,title:document.title,url:location.href,text:b};}"
            "return {found:true,paused:!!v.paused,ended:!!v.ended,"
            "readyState:v.readyState||0,currentTime:v.currentTime||0,"
            "muted:!!v.muted,volume:typeof v.volume==='number'?v.volume:1,"
            "title:document.title,url:location.href,text:b};"
            "})()"
        )
        val = self._cdp.eval_value(ws_url, expr)
        return val if isinstance(val, dict) else None

    def click_cdp_selector(self, ws_url: str, selector: str) -> bool:
        if not ws_url or not re.fullmatch(r"[#.\w\-\[\]='\" ]+", selector):
            return False
        expr = (
            f"(function(){{var el=document.querySelector({json.dumps(selector)});"
            "if(!el){return false;} el.click(); return true;})()"
        )
        return bool(self._cdp.eval_value(ws_url, expr))
