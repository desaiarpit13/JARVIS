"""Win32 keyboard, mouse, and window control via ctypes SendInput (zero extra deps)."""

import ctypes
import ctypes.wintypes
import os
import re
import time

import config
from core.windows.models import ActionResult, ActionStatus

_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_KEYEVENTF_EXTENDEDKEY = 0x0001

_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_WHEEL = 0x0800
_WHEEL_DELTA = 120

_SW_RESTORE = 9
_SW_MINIMIZE = 6
_SW_MAXIMIZE = 3
_WM_CLOSE = 0x0010
_MAX_TYPE_CHARS = 1000

_VK_MAP: dict[str, int] = {
    "backspace": 0x08, "back": 0x08, "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12,
    "pause": 0x13, "capslock": 0x14, "caps lock": 0x14,
    "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "spacebar": 0x20,
    "pageup": 0x21, "page up": 0x21, "pgup": 0x21,
    "pagedown": 0x22, "page down": 0x22, "pgdn": 0x22,
    "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "print screen": 0x2C, "prtsc": 0x2C,
    "insert": 0x2D, "ins": 0x2D,
    "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "windows": 0x5B, "super": 0x5B, "lwin": 0x5B,
    "volume mute": 0xAD, "mute": 0xAD,
    "volume down": 0xAE, "volume up": 0xAF,
    "next track": 0xB0, "media next": 0xB0,
    "previous track": 0xB1, "prev track": 0xB1, "media prev": 0xB1,
    "media stop": 0xB2,
    "play pause": 0xB3, "play/pause": 0xB3, "media play": 0xB3,
    ".": 0xBE, "period": 0xBE, "dot": 0xBE,
    ",": 0xBC, "comma": 0xBC,
    "-": 0xBD, "minus": 0xBD,
    "=": 0xBB, "plus": 0xBB, "equal": 0xBB,
    "/": 0xBF, "slash": 0xBF,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
    **{chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)},
    **{str(d): ord(str(d)) for d in range(10)},
}

_EXTENDED_VKS = frozenset({
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B,
})


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("union", _INPUT_UNION)]


def _send_inputs(items: list[_INPUT]) -> None:
    if os.name != "nt" or not items:
        return
    arr = (_INPUT * len(items))(*items)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = ctypes.c_uint
    sent = user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT))
    if sent != len(items):
        raise OSError(f"SendInput sent {sent}/{len(items)} events.")


def _vk_input(vk: int, key_up: bool = False) -> _INPUT:
    flags = (_KEYEVENTF_KEYUP if key_up else 0) | (
        _KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
    )
    return _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(
        ki=_KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)
    ))


def _unicode_input(char: str, key_up: bool = False) -> _INPUT:
    flags = _KEYEVENTF_UNICODE | (_KEYEVENTF_KEYUP if key_up else 0)
    return _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(
        ki=_KEYBDINPUT(wVk=0, wScan=ord(char), dwFlags=flags, time=0, dwExtraInfo=None)
    ))


def _mouse_input(flags: int, data: int = 0) -> _INPUT:
    return _INPUT(type=_INPUT_MOUSE, union=_INPUT_UNION(
        mi=_MOUSEINPUT(dx=0, dy=0, mouseData=ctypes.c_ulong(data & 0xFFFFFFFF).value,
                       dwFlags=flags, time=0, dwExtraInfo=None)
    ))


def resolve_vk(name: str) -> int | None:
    if not isinstance(name, str):
        return None
    cleaned = re.sub(r"\s+", " ", name.strip().lower())
    return _VK_MAP.get(cleaned)


class InputController:
    """Safe keyboard, mouse, and active-window controller."""

    def __init__(self, sender=None, window_lister=None, cursor_setter=None,
                 fg_getter=None, show_window_fn=None, close_hwnd_fn=None,
                 focus_fn=None) -> None:
        self._sender = sender or _send_inputs
        self._window_lister = window_lister
        self._cursor_setter = cursor_setter or self._default_set_cursor
        self._fg_getter = fg_getter or self._default_get_fg
        self._show_window = show_window_fn or self._default_show_window
        self._close_hwnd = close_hwnd_fn or self._default_close_hwnd
        self._focus_hwnd = focus_fn or self._default_focus_hwnd

    @staticmethod
    def _default_set_cursor(x: int, y: int) -> None:
        if os.name != "nt":
            return
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        # Clamp to virtual screen coordinates (supports multi-monitor).
        vx = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        vy = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        vw = max(1, user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = max(1, user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        cx = max(vx, min(int(x), vx + vw - 1))
        cy = max(vy, min(int(y), vy + vh - 1))
        user32.SetCursorPos(cx, cy)

    @staticmethod
    def _default_get_fg() -> int:
        if os.name != "nt":
            return 0
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
        return int(user32.GetForegroundWindow() or 0)

    @staticmethod
    def _default_show_window(hwnd: int, cmd: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        return bool(user32.ShowWindow(hwnd, cmd))

    @staticmethod
    def _default_close_hwnd(hwnd: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        return bool(user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0))

    @staticmethod
    def _default_focus_hwnd(hwnd: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, _SW_RESTORE)
        return bool(user32.SetForegroundWindow(hwnd))

    def _guard(self) -> ActionResult | None:
        if not config.WIN_INPUT_ENABLED:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Keyboard and mouse control is disabled in config.py.",
                execution_method="config_check", failure_reason="input_disabled",
            )
        return None

    def type_text(self, text: str, press_enter: bool = False) -> ActionResult:
        if err := self._guard():
            return err
        if not isinstance(text, str) or not text:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="No text was provided to type.",
                execution_method="validation", failure_reason="empty_text",
            )
        if len(text) > _MAX_TYPE_CHARS:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Text is too long to type (max {_MAX_TYPE_CHARS} characters).",
                execution_method="validation", failure_reason="text_too_long",
            )
        events: list[_INPUT] = []
        for ch in text:
            if ch == "\n":
                events.append(_vk_input(0x0D, False))
                events.append(_vk_input(0x0D, True))
            elif ch == "\t":
                events.append(_vk_input(0x09, False))
                events.append(_vk_input(0x09, True))
            elif ord(ch) <= 0xFFFF:
                events.append(_unicode_input(ch, False))
                events.append(_unicode_input(ch, True))
        if press_enter:
            events.append(_vk_input(0x0D, False))
            events.append(_vk_input(0x0D, True))
        try:
            self._sender(events)
        except OSError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not type text: {error}",
                execution_method="win32_sendinput", failure_reason=str(error),
            )
        preview = text if len(text) <= 50 else text[:47] + "..."
        return ActionResult(
            ok=True, status=ActionStatus.SUCCESS, verified=True,
            message=f"Typed: {preview}",
            data={"length": len(text), "press_enter": bool(press_enter)},
            execution_method="win32_sendinput",
        )

    def press_key(self, key: str) -> ActionResult:
        if err := self._guard():
            return err
        vk = resolve_vk(key)
        if vk is None:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Unknown key: '{key}'.",
                execution_method="validation", failure_reason="unknown_key",
            )
        try:
            self._sender([_vk_input(vk, False), _vk_input(vk, True)])
        except OSError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not press {key}: {error}",
                execution_method="win32_sendinput", failure_reason=str(error),
            )
        return ActionResult(
            ok=True, status=ActionStatus.SUCCESS, verified=True,
            message=f"Pressed {key}.",
            data={"key": key},
            execution_method="win32_sendinput",
        )

    def press_hotkey(self, keys: str | list[str]) -> ActionResult:
        if err := self._guard():
            return err
        if isinstance(keys, str):
            parts = [p.strip() for p in re.split(r"\s*\+\s*|\s+", keys.strip()) if p.strip()]
        elif isinstance(keys, (list, tuple)):
            parts = [str(p).strip() for p in keys if str(p).strip()]
        else:
            parts = []
        if not parts:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="No shortcut keys provided.",
                execution_method="validation", failure_reason="empty_hotkey",
            )
        vks: list[int] = []
        for part in parts:
            vk = resolve_vk(part)
            if vk is None:
                return ActionResult(
                    ok=False, status=ActionStatus.FAILED,
                    message=f"Unknown key '{part}' in shortcut.",
                    execution_method="validation", failure_reason=f"unknown_key:{part}",
                )
            vks.append(vk)
        events = [_vk_input(vk, False) for vk in vks] + [
            _vk_input(vk, True) for vk in reversed(vks)
        ]
        try:
            self._sender(events)
        except OSError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not press shortcut: {error}",
                execution_method="win32_sendinput", failure_reason=str(error),
            )
        combo = "+".join(parts)
        return ActionResult(
            ok=True, status=ActionStatus.SUCCESS, verified=True,
            message=f"Pressed {combo}.",
            data={"keys": parts},
            execution_method="win32_sendinput",
        )

    def scroll(self, direction: str = "down", clicks: int = 5) -> ActionResult:
        if err := self._guard():
            return err
        dir_low = str(direction).strip().lower()
        if dir_low not in ("up", "down"):
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Scroll direction must be up or down.",
                execution_method="validation", failure_reason="invalid_direction",
            )
        steps = max(1, min(20, int(clicks)))
        delta = (_WHEEL_DELTA * steps) if dir_low == "up" else (-_WHEEL_DELTA * steps)
        try:
            self._sender([_mouse_input(_MOUSEEVENTF_WHEEL, data=delta)])
        except OSError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not scroll {dir_low}: {error}",
                execution_method="win32_sendinput", failure_reason=str(error),
            )
        return ActionResult(
            ok=True, status=ActionStatus.SUCCESS, verified=True,
            message=f"Scrolled {dir_low}.",
            data={"direction": dir_low, "clicks": steps},
            execution_method="win32_sendinput",
        )

    def move_mouse(self, x: int, y: int) -> ActionResult:
        if err := self._guard():
            return err
        try:
            tx, ty = int(x), int(y)
            self._cursor_setter(tx, ty)
        except (TypeError, ValueError, OSError) as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not move mouse: {error}",
                execution_method="win32_cursor", failure_reason=str(error),
            )
        return ActionResult(
            ok=True, status=ActionStatus.SUCCESS, verified=True,
            message=f"Moved pointer to {tx}, {ty}.",
            data={"x": tx, "y": ty},
            execution_method="win32_cursor",
        )

    def click_mouse(self, button: str = "left", x: int | None = None,
                    y: int | None = None) -> ActionResult:
        if err := self._guard():
            return err
        btn = str(button).strip().lower()
        if btn not in ("left", "right", "double"):
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Mouse button must be left, right, or double.",
                execution_method="validation", failure_reason="invalid_button",
            )
        try:
            if x is not None and y is not None:
                self._cursor_setter(int(x), int(y))
            if btn == "right":
                self._sender([_mouse_input(_MOUSEEVENTF_RIGHTDOWN),
                              _mouse_input(_MOUSEEVENTF_RIGHTUP)])
            elif btn == "double":
                self._sender([_mouse_input(_MOUSEEVENTF_LEFTDOWN),
                              _mouse_input(_MOUSEEVENTF_LEFTUP)])
                if self._sender is _send_inputs:
                    time.sleep(0.05)
                self._sender([_mouse_input(_MOUSEEVENTF_LEFTDOWN),
                              _mouse_input(_MOUSEEVENTF_LEFTUP)])
            else:
                self._sender([_mouse_input(_MOUSEEVENTF_LEFTDOWN),
                              _mouse_input(_MOUSEEVENTF_LEFTUP)])
        except (TypeError, ValueError, OSError) as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not click mouse: {error}",
                execution_method="win32_sendinput", failure_reason=str(error),
            )
        where = f" at {x}, {y}" if (x is not None and y is not None) else ""
        label = {"left": "Clicked", "right": "Right-clicked", "double": "Double-clicked"}[btn]
        return ActionResult(
            ok=True, status=ActionStatus.SUCCESS, verified=True,
            message=f"{label}{where}.",
            data={"button": btn, "x": x, "y": y},
            execution_method="win32_sendinput",
        )

    def window_action(self, action: str) -> ActionResult:
        if err := self._guard():
            return err
        act = str(action).strip().lower()
        if act == "show_desktop":
            return self.press_hotkey("win+d")
        if act == "switch":
            return self.press_hotkey("alt+tab")
        hwnd = self._fg_getter()
        if not hwnd:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="No active window found.",
                execution_method="win32_window", failure_reason="no_foreground_window",
            )
        if act == "minimize":
            ok = self._show_window(hwnd, _SW_MINIMIZE)
            msg = "Minimized the active window."
        elif act == "maximize":
            ok = self._show_window(hwnd, _SW_MAXIMIZE)
            msg = "Maximized the active window."
        elif act == "restore":
            ok = self._show_window(hwnd, _SW_RESTORE)
            msg = "Restored the active window."
        elif act == "close":
            ok = self._close_hwnd(hwnd)
            msg = "Closed the active window."
        else:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Unsupported window action: '{action}'.",
                execution_method="validation", failure_reason="unknown_window_action",
            )
        return ActionResult(
            ok=bool(ok),
            status=ActionStatus.SUCCESS if ok else ActionStatus.FAILED,
            verified=bool(ok),
            message=msg if ok else f"Could not {act} the active window.",
            data={"window_action": act, "hwnd": hwnd},
            execution_method="win32_window",
        )

    def focus_window(self, name: str) -> ActionResult:
        if err := self._guard():
            return err
        query = re.sub(r"\s+", " ", str(name).strip().lower())
        if not query:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Which window would you like to switch to?",
                execution_method="validation", failure_reason="empty_name",
            )
        from core.windows.apps import _enum_visible_windows

        lister = self._window_lister or _enum_visible_windows
        best = None
        for hwnd, _pid, _cls, title in lister():
            tlow = title.lower()
            if not tlow:
                continue
            if query in tlow:
                best = (hwnd, title)
                break
        if best is None:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not find an open window matching '{name}'.",
                execution_method="window_search", failure_reason="window_not_found",
            )
        hwnd, title = best
        ok = self._focus_hwnd(hwnd)
        return ActionResult(
            ok=bool(ok),
            status=ActionStatus.SUCCESS if ok else ActionStatus.FAILED,
            verified=bool(ok),
            message=f"Switched to {title}." if ok else f"Could not focus {title}.",
            data={"hwnd": hwnd, "title": title},
            execution_method="win32_focus",
        )
