"""Win32 keyboard, mouse, and window control via ctypes SendInput (zero extra deps)."""

from dataclasses import dataclass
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
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_MONITORINFOF_PRIMARY = 0x00000001
_MONITOR_DEFAULTTONEAREST = 2
_GW_OWNER = 4
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_DWMWA_CLOAKED = 14
_WM_CLOSE = 0x0010
_MAX_TYPE_CHARS = 1000
_SKIP_WINDOW_CLASSES = frozenset({
    "progman", "workerw", "shell_traywnd", "shell_secondarytraywnd",
    "windows.ui.core.corewindow",
})
_BROWSER_PROCESS_NAMES = frozenset({
    "brave.exe", "chrome.exe", "msedge.exe", "firefox.exe",
})
_GENERIC_WINDOW_TARGETS = frozenset({
    "", "this", "this window", "active", "active window",
    "current", "current window", "it", "window", "the window", "my window",
})


@dataclass(frozen=True)
class MonitorRect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(1, self.right - self.left)

    @property
    def height(self) -> int:
        return max(1, self.bottom - self.top)

    def contains_point(self, x: int, y: int) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom


@dataclass(frozen=True)
class MonitorBounds:
    index: int
    name: str
    rect: MonitorRect
    work_rect: MonitorRect
    is_primary: bool
    hmonitor: int = 0

    @property
    def label(self) -> str:
        role = "primary" if self.is_primary else "secondary"
        return f"screen {self.index + 1} ({role}, {self.rect.width}x{self.rect.height})"


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.DWORD),
        ("rcMonitor", ctypes.wintypes.RECT),
        ("rcWork", ctypes.wintypes.RECT),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("szDevice", ctypes.wintypes.WCHAR * 32),
    ]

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


def _clean_window_query(name: str | None) -> str:
    if not isinstance(name, str):
        return ""
    cleaned = name.replace("\u2019", "'")
    cleaned = re.sub(r"'s\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[^\w\s]", " ", cleaned.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"^(?:my|the|a|an)\s+", "", cleaned).strip()
    cleaned = re.sub(r"\s+(?:window|app|application|program)$", "", cleaned).strip()
    if cleaned in _GENERIC_WINDOW_TARGETS:
        return ""
    return cleaned


def _normalize_monitor_target(target: str | int | None) -> str:
    if target is None:
        return "next"
    if isinstance(target, int) and not isinstance(target, bool):
        return str(target)
    cleaned = re.sub(r"\s+", " ", str(target).strip().lower())
    cleaned = re.sub(r"^(?:the|my|a|an)\s+", "", cleaned).strip()
    cleaned = re.sub(r"\s+(?:screen|monitor|display)$", "", cleaned).strip()
    cleaned = re.sub(r"^(?:screen|monitor|display)\s+", "", cleaned).strip()
    mapping = {
        "": "next",
        "next": "next",
        "other": "next",
        "another": "next",
        "second other": "next",
        "previous": "previous",
        "prev": "previous",
        "prior": "previous",
        "primary": "primary",
        "main": "primary",
        "laptop": "primary",
        "built in": "primary",
        "built-in": "primary",
        "internal": "primary",
        "first": "primary",
        "one": "1",
        "secondary": "secondary",
        "external": "secondary",
        "connected": "secondary",
        "second": "secondary",
        "two": "2",
        "to": "2",
        "too": "2",
        "three": "3",
        "third": "3",
        "left": "left",
        "right": "right",
        "top": "top",
        "upper": "top",
        "above": "top",
        "bottom": "bottom",
        "lower": "bottom",
        "below": "bottom",
    }
    return mapping.get(cleaned, cleaned)


def _is_real_app_window(hwnd: int) -> bool:
    """Return True if hwnd is a genuine user-facing top-level window (not cloaked/tool/0x0)."""
    if os.name != "nt" or not hwnd:
        return True
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowLongW.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.GetWindow.argtypes = [ctypes.wintypes.HWND, ctypes.c_uint]
        user32.GetWindow.restype = ctypes.wintypes.HWND
        user32.IsIconic.argtypes = [ctypes.wintypes.HWND]
        user32.IsIconic.restype = ctypes.wintypes.BOOL
        user32.GetWindowRect.argtypes = [
            ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.RECT),
        ]
        user32.GetWindowRect.restype = ctypes.wintypes.BOOL

        if user32.GetWindowLongW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOOLWINDOW:
            return False
        if user32.GetWindow(hwnd, _GW_OWNER):
            return False
        try:
            dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
            dwmapi.DwmGetWindowAttribute.argtypes = [
                ctypes.wintypes.HWND, ctypes.wintypes.DWORD,
                ctypes.c_void_p, ctypes.c_size_t,
            ]
            dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
            cloaked = ctypes.c_int(0)
            if dwmapi.DwmGetWindowAttribute(
                hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
            ) == 0 and cloaked.value != 0:
                return False
        except OSError:
            pass
        if not user32.IsIconic(hwnd):
            rc = ctypes.wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                if (rc.right - rc.left) < 80 or (rc.bottom - rc.top) < 60:
                    return False
        return True
    except OSError:
        return True


def _poll_until(predicate, timeout_s: float = 0.3, interval_s: float = 0.03) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)


def _compute_target_rect(
    src_rect: tuple[int, int, int, int],
    src_work: MonitorRect,
    dst_work: MonitorRect,
    maximize_after: bool,
) -> tuple[int, int, int, int]:
    """Compute (x, y, width, height) inside dst_work preserving window visibility."""
    wl, wt, wr, wb = src_rect
    ww = max(200, wr - wl)
    wh = max(150, wb - wt)
    new_w = min(ww, dst_work.width)
    new_h = min(wh, dst_work.height)

    if maximize_after:
        # Place comfortably inside destination work area so SW_MAXIMIZE targets it cleanly.
        new_x = dst_work.left + max(0, (dst_work.width - new_w) // 2)
        new_y = dst_work.top + max(0, (dst_work.height - new_h) // 2)
        return new_x, new_y, new_w, new_h

    rel_x = (wl - src_work.left) / max(1, src_work.width)
    rel_y = (wt - src_work.top) / max(1, src_work.height)
    raw_x = dst_work.left + round(rel_x * dst_work.width)
    raw_y = dst_work.top + round(rel_y * dst_work.height)
    max_x = max(dst_work.left, dst_work.right - new_w)
    max_y = max(dst_work.top, dst_work.bottom - new_h)
    new_x = max(dst_work.left, min(raw_x, max_x))
    new_y = max(dst_work.top, min(raw_y, max_y))
    return new_x, new_y, new_w, new_h


def _resolve_target_monitor(
    target: str | int | None,
    monitors: list[MonitorBounds],
    current: MonitorBounds,
) -> MonitorBounds | None:
    norm = _normalize_monitor_target(target)
    if not monitors:
        return None

    if norm == "next":
        idx = next((i for i, m in enumerate(monitors) if m.index == current.index), 0)
        return monitors[(idx + 1) % len(monitors)]
    if norm == "previous":
        idx = next((i for i, m in enumerate(monitors) if m.index == current.index), 0)
        return monitors[(idx - 1) % len(monitors)]
    if norm == "primary":
        return next((m for m in monitors if m.is_primary), monitors[0])
    if norm == "secondary":
        return next((m for m in monitors if not m.is_primary), monitors[min(1, len(monitors) - 1)])
    if norm == "left":
        left_candidates = [m for m in monitors if m.rect.left < current.rect.left]
        if left_candidates:
            return max(left_candidates, key=lambda m: m.rect.left)
        return min(monitors, key=lambda m: m.rect.left)
    if norm == "right":
        right_candidates = [m for m in monitors if m.rect.left > current.rect.left]
        if right_candidates:
            return min(right_candidates, key=lambda m: m.rect.left)
        return max(monitors, key=lambda m: m.rect.left)
    if norm == "top":
        top_candidates = [m for m in monitors if m.rect.top < current.rect.top]
        if top_candidates:
            return max(top_candidates, key=lambda m: m.rect.top)
        return min(monitors, key=lambda m: m.rect.top)
    if norm == "bottom":
        bottom_candidates = [m for m in monitors if m.rect.top > current.rect.top]
        if bottom_candidates:
            return min(bottom_candidates, key=lambda m: m.rect.top)
        return max(monitors, key=lambda m: m.rect.top)
    if norm.isdigit():
        num = int(norm)
        if 1 <= num <= len(monitors):
            return monitors[num - 1]
    return None


class InputController:
    """Safe keyboard, mouse, and active-window controller."""

    def __init__(self, sender=None, window_lister=None, cursor_setter=None,
                 fg_getter=None, show_window_fn=None, close_hwnd_fn=None,
                 focus_fn=None, monitors_lister=None, window_rect_getter=None,
                 window_pos_setter=None, window_monitor_getter=None,
                 is_zoomed_fn=None, is_iconic_fn=None, procs_lister=None) -> None:
        self._sender = sender or _send_inputs
        self._window_lister = window_lister
        self._cursor_setter = cursor_setter or self._default_set_cursor
        self._fg_getter = fg_getter or self._default_get_fg
        self._show_window = show_window_fn or self._default_show_window
        self._close_hwnd = close_hwnd_fn or self._default_close_hwnd
        self._focus_hwnd = focus_fn or self._default_focus_hwnd
        self._monitors_lister = monitors_lister or self._default_list_monitors
        self._window_rect_getter = window_rect_getter or self._default_get_window_rect
        self._window_pos_setter = window_pos_setter or self._default_set_window_pos
        self._window_monitor_getter = window_monitor_getter or self._default_get_window_monitor
        self._is_zoomed = is_zoomed_fn or self._default_is_zoomed
        self._is_iconic = is_iconic_fn or self._default_is_iconic
        self._procs_lister = procs_lister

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
        user32.GetWindowThreadProcessId.argtypes = [
            ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
        hwnd = int(user32.GetForegroundWindow() or 0)
        if hwnd:
            pid = ctypes.wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) != os.getpid():
                return hwnd
        # If foreground is empty or JARVIS's own orb, pick the topmost normal user window.
        from core.windows.apps import _enum_visible_windows

        own_pid = os.getpid()
        for win_hwnd, win_pid, cls_name, title in _enum_visible_windows():
            if win_pid == own_pid:
                continue
            if cls_name.lower() in _SKIP_WINDOW_CLASSES:
                continue
            if not title:
                continue
            if not _is_real_app_window(win_hwnd):
                continue
            return win_hwnd
        return hwnd

    @staticmethod
    def _default_show_window(hwnd: int, cmd: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindow.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.wintypes.BOOL
        return bool(user32.ShowWindow(hwnd, cmd))

    @staticmethod
    def _default_close_hwnd(hwnd: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.PostMessageW.argtypes = [
            ctypes.wintypes.HWND, ctypes.wintypes.UINT,
            ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM,
        ]
        user32.PostMessageW.restype = ctypes.wintypes.BOOL
        return bool(user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0))

    @staticmethod
    def _default_focus_hwnd(hwnd: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsIconic.argtypes = [ctypes.wintypes.HWND]
        user32.IsIconic.restype = ctypes.wintypes.BOOL
        user32.ShowWindow.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [ctypes.wintypes.HWND]
        user32.SetForegroundWindow.restype = ctypes.wintypes.BOOL
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, _SW_RESTORE)
        return bool(user32.SetForegroundWindow(hwnd))

    @staticmethod
    def _default_is_zoomed(hwnd: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsZoomed.argtypes = [ctypes.wintypes.HWND]
        user32.IsZoomed.restype = ctypes.wintypes.BOOL
        return bool(user32.IsZoomed(hwnd))

    @staticmethod
    def _default_is_iconic(hwnd: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsIconic.argtypes = [ctypes.wintypes.HWND]
        user32.IsIconic.restype = ctypes.wintypes.BOOL
        return bool(user32.IsIconic(hwnd))

    @staticmethod
    def _default_get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
        if os.name != "nt" or not hwnd:
            return None
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowRect.argtypes = [
            ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.RECT),
        ]
        user32.GetWindowRect.restype = ctypes.wintypes.BOOL
        rc = ctypes.wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return None
        return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))

    @staticmethod
    def _default_set_window_pos(hwnd: int, x: int, y: int, w: int, h: int) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWindowPos.argtypes = [
            ctypes.wintypes.HWND, ctypes.wintypes.HWND,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.wintypes.UINT,
        ]
        user32.SetWindowPos.restype = ctypes.wintypes.BOOL
        flags = _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_SHOWWINDOW
        return bool(user32.SetWindowPos(hwnd, 0, int(x), int(y), int(w), int(h), flags))

    @staticmethod
    def _default_list_monitors() -> list[MonitorBounds]:
        if os.name != "nt":
            return []
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        raw: list[MonitorBounds] = []
        monitor_enum_proc = ctypes.WINFUNCTYPE(
            ctypes.wintypes.BOOL,
            ctypes.wintypes.HANDLE,
            ctypes.wintypes.HDC,
            ctypes.POINTER(ctypes.wintypes.RECT),
            ctypes.wintypes.LPARAM,
        )
        user32.EnumDisplayMonitors.argtypes = [
            ctypes.wintypes.HDC,
            ctypes.POINTER(ctypes.wintypes.RECT),
            monitor_enum_proc,
            ctypes.wintypes.LPARAM,
        ]
        user32.EnumDisplayMonitors.restype = ctypes.wintypes.BOOL
        user32.GetMonitorInfoW.argtypes = [
            ctypes.wintypes.HANDLE, ctypes.POINTER(_MONITORINFOEXW),
        ]
        user32.GetMonitorInfoW.restype = ctypes.wintypes.BOOL

        def _callback(hmonitor, _hdc, _lprect, _lparam) -> bool:
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                rc = info.rcMonitor
                wk = info.rcWork
                raw.append(MonitorBounds(
                    index=0,
                    name=info.szDevice,
                    rect=MonitorRect(int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)),
                    work_rect=MonitorRect(int(wk.left), int(wk.top), int(wk.right), int(wk.bottom)),
                    is_primary=bool(info.dwFlags & _MONITORINFOF_PRIMARY),
                    hmonitor=int(hmonitor or 0),
                ))
            return True

        if not user32.EnumDisplayMonitors(None, None, monitor_enum_proc(_callback), 0):
            return []
        # Primary monitor is always screen 1; additional screens follow left-to-right.
        raw.sort(key=lambda m: (0 if m.is_primary else 1, m.rect.left, m.rect.top))
        return [
            MonitorBounds(
                index=idx,
                name=m.name,
                rect=m.rect,
                work_rect=m.work_rect,
                is_primary=m.is_primary,
                hmonitor=m.hmonitor,
            )
            for idx, m in enumerate(raw)
        ]

    @staticmethod
    def _default_get_window_monitor(hwnd: int) -> int:
        if os.name != "nt" or not hwnd:
            return 0
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MonitorFromWindow.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.DWORD]
        user32.MonitorFromWindow.restype = ctypes.wintypes.HANDLE
        return int(user32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST) or 0)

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
            else:
                units = ch.encode("utf-16-le")      # two units above 0xFFFF (emoji)
                for i in range(0, len(units), 2):
                    unit = chr(int.from_bytes(units[i:i + 2], "little"))
                    events.append(_unicode_input(unit, False))
                    events.append(_unicode_input(unit, True))
        if press_enter:
            events.append(_vk_input(0x0D, False))
            events.append(_vk_input(0x0D, True))
        try:
            if self._sender is _send_inputs:
                # Send each key down+up pair separately to prevent Windows 11
                # RichEditD2DPT / TextInputFramework from collapsing batched
                # KEYEVENTF_UNICODE events to the trailing character.
                for idx in range(0, len(events), 2):
                    self._sender(events[idx:idx + 2])
                    if idx + 2 < len(events):
                        time.sleep(0.004)
            else:
                self._sender(events)
        except OSError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not type text: {error}",
                execution_method="win32_sendinput", failure_reason=str(error),
            )
        preview = text if len(text) <= 50 else text[:47] + "..."
        return ActionResult(
            ok=True, status=ActionStatus.SUCCESS, verified=False,
            message=f"Typed: {preview}",
            data={"length": len(text), "press_enter": bool(press_enter),
                  "target_window": self._foreground_title()},
            execution_method="win32_sendinput",
        )

    def _foreground_title(self) -> str:
        """Title of the window that received the keystrokes, for the action trace."""
        if self._sender is not _send_inputs:
            return ""
        from core.windows.apps import _enum_visible_windows
        hwnd = self._fg_getter()
        return next((w[3] for w in _enum_visible_windows() if w[0] == hwnd), "")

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
            ok=True, status=ActionStatus.SUCCESS, verified=False,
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
            if self._sender is _send_inputs:
                # Send each key down+up pair separately to prevent Windows 11
                # RichEditD2DPT / TextInputFramework from collapsing batched
                # KEYEVENTF_UNICODE events to the trailing character.
                for idx in range(0, len(events), 2):
                    self._sender(events[idx:idx + 2])
                    if idx + 2 < len(events):
                        time.sleep(0.004)
            else:
                self._sender(events)
        except OSError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not press shortcut: {error}",
                execution_method="win32_sendinput", failure_reason=str(error),
            )
        combo = "+".join(parts)
        return ActionResult(
            ok=True, status=ActionStatus.SUCCESS, verified=False,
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
            ok=True, status=ActionStatus.SUCCESS, verified=False,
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
            ok=True, status=ActionStatus.SUCCESS, verified=False,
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
            ok=True, status=ActionStatus.SUCCESS, verified=False,
            message=f"{label}{where}.",
            data={"button": btn, "x": x, "y": y},
            execution_method="win32_sendinput",
        )

    def _find_window(self, name: str) -> tuple[int, str] | None:
        """Find best matching visible user window by title, WIN_APPS alias, or process name."""
        query = _clean_window_query(name)
        if not query:
            return None
        from core.windows.apps import _enum_visible_windows, _list_all_processes

        lister = self._window_lister or _enum_visible_windows
        real_win32 = self._window_lister is None
        own_pid = os.getpid()
        windows = [
            (hwnd, pid, cls_name, title)
            for hwnd, pid, cls_name, title in lister()
            if pid != own_pid
            and cls_name.lower() not in _SKIP_WINDOW_CLASSES
            and (not real_win32 or _is_real_app_window(hwnd))
        ]
        if not windows:
            return None

        # 1. Resolve against known WIN_APPS aliases (handles "vs code", "explorer", "brave", etc.).
        app_proc_names: set[str] = set()
        app_classes: set[str] = set()
        app_titles: tuple[str, ...] = ()
        if query == "browser":
            # Match whichever browser is actually open (Brave, Chrome, Edge, Firefox).
            app_proc_names.update(_BROWSER_PROCESS_NAMES)
        else:
            for key, spec in getattr(config, "WIN_APPS", {}).items():
                candidates = {key.lower(), str(spec.get("label", "")).lower()}
                candidates.update(str(a).lower() for a in spec.get("aliases", ()))
                if query in candidates:
                    app_proc_names.update(str(p).lower() for p in spec.get("process_names", ()))
                    app_classes.update(str(c).lower() for c in spec.get("window_classes", ()))
                    app_titles = tuple(str(t).lower() for t in spec.get("window_title_contains", ()))
                    break

        # 2. Direct title substring match first (fast, avoids spawning tasklist if not needed).
        title_matches: list[tuple[int, int, str]] = []
        for hwnd, _pid, _cls_name, title in windows:
            if not title:
                continue
            tlow = title.lower()
            if query in tlow:
                score = 2 if tlow == query else 1
                title_matches.append((score, hwnd, title))
        if title_matches and not app_proc_names:
            title_matches.sort(key=lambda item: -item[0])
            return title_matches[0][1], title_matches[0][2]

        # 3. Match by process image name (essential for apps whose title doesn't include app name).
        procs_fn = self._procs_lister
        if procs_fn is None:
            procs_fn = _list_all_processes if self._window_lister is None else (lambda: {})
        procs = procs_fn()
        compact_query = query.replace(" ", "")

        scored: list[tuple[int, int, str]] = []
        for hwnd, pid, cls_name, title in windows:
            tlow = title.lower()
            cls_low = cls_name.lower()
            img_low = str(procs.get(pid, "")).lower()
            img_stem = os.path.splitext(img_low)[0].replace("_", " ").replace("-", " ")

            score = 0
            if app_proc_names and img_low in app_proc_names:
                score = 5
            elif app_classes and cls_low in app_classes and (
                not app_titles or any(tok in tlow for tok in app_titles)
            ):
                score = 4
            elif img_stem and (img_stem == query or img_stem.replace(" ", "") == compact_query):
                score = 4
            elif query in tlow:
                score = 3 if title else 0
            elif img_stem and query in img_stem:
                score = 2
            elif app_titles and any(tok in tlow for tok in app_titles):
                score = 2

            if score > 0 and title:
                scored.append((score, hwnd, title))

        if not scored:
            if title_matches:
                title_matches.sort(key=lambda item: -item[0])
                return title_matches[0][1], title_matches[0][2]
            return None
        scored.sort(key=lambda item: -item[0])
        return scored[0][1], scored[0][2]

    def _resolve_window_target(self, name: str | None) -> tuple[int | None, str, ActionResult | None]:
        query = _clean_window_query(name)
        if query:
            found = self._find_window(name or "")
            if found is None:
                return None, "", ActionResult(
                    ok=False,
                    status=ActionStatus.FAILED,
                    message=f"Could not find an open window matching '{name}'.",
                    execution_method="window_search",
                    failure_reason="window_not_found",
                )
            return found[0], found[1], None

        hwnd = self._fg_getter()
        if not hwnd:
            return None, "", ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="No active window found.",
                execution_method="win32_window",
                failure_reason="no_foreground_window",
            )
        return hwnd, "the active window", None

    def _current_monitor(self, hwnd: int, monitors: list[MonitorBounds]) -> MonitorBounds:
        hmon = self._window_monitor_getter(hwnd)
        if hmon:
            for mon in monitors:
                if mon.hmonitor and mon.hmonitor == hmon:
                    return mon
        rect = self._window_rect_getter(hwnd)
        if rect is not None:
            cx = (rect[0] + rect[2]) // 2
            cy = (rect[1] + rect[3]) // 2
            for mon in monitors:
                if mon.rect.contains_point(cx, cy):
                    return mon
        return next((m for m in monitors if m.is_primary), monitors[0])

    def list_monitors(self) -> ActionResult:
        if err := self._guard():
            return err
        monitors = self._monitors_lister()
        if not monitors:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Could not detect any connected screens.",
                execution_method="win32_monitors",
                failure_reason="no_monitors",
            )
        desc = "; ".join(m.label for m in monitors)
        plural = "screen" if len(monitors) == 1 else "screens"
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=f"Detected {len(monitors)} {plural}: {desc}.",
            data={
                "count": len(monitors),
                "monitors": [
                    {
                        "index": m.index,
                        "name": m.name,
                        "primary": m.is_primary,
                        "width": m.rect.width,
                        "height": m.rect.height,
                        "left": m.rect.left,
                        "top": m.rect.top,
                    }
                    for m in monitors
                ],
            },
            execution_method="win32_monitors",
        )

    def window_action(self, action: str, name: str | None = None) -> ActionResult:
        if err := self._guard():
            return err
        act = str(action).strip().lower()
        if act in ("fullscreen", "full_screen", "full screen"):
            act = "maximize"
        elif act in ("unmaximize", "unfullscreen", "exit_fullscreen"):
            act = "restore"

        if act == "show_desktop":
            return self.press_hotkey("win+d")
        if act == "switch":
            if _clean_window_query(name):
                return self.focus_window(name or "")
            return self.press_hotkey("alt+tab")

        hwnd, label, err_res = self._resolve_window_target(name)
        if err_res is not None or hwnd is None:
            return err_res  # type: ignore[return-value]

        explicit_target = bool(_clean_window_query(name))
        real_win32 = self._show_window is self._default_show_window
        if act == "minimize":
            ok = self._show_window(hwnd, _SW_MINIMIZE)
            if real_win32:
                verified = _poll_until(lambda: self._is_iconic(hwnd), timeout_s=0.3)
                ok = bool(ok or verified)
            else:
                verified = bool(ok)
            msg = f"Minimized {label}." if verified else f"Tried to minimize {label}, but Windows did not confirm it."
        elif act == "maximize":
            ok = self._show_window(hwnd, _SW_MAXIMIZE)
            if real_win32:
                verified = _poll_until(lambda: self._is_zoomed(hwnd), timeout_s=0.2)
                if not verified:
                    self._show_window(hwnd, _SW_MAXIMIZE)
                    verified = _poll_until(lambda: self._is_zoomed(hwnd), timeout_s=0.25)
                ok = bool(ok or verified)
            else:
                verified = bool(ok)
            if explicit_target and ok:
                self._focus_hwnd(hwnd)
            msg = f"Maximized {label}." if verified else f"Tried to maximize {label}, but Windows did not confirm it."
        elif act == "restore":
            ok = self._show_window(hwnd, _SW_RESTORE)
            if real_win32:
                verified = _poll_until(
                    lambda: not self._is_zoomed(hwnd) and not self._is_iconic(hwnd),
                    timeout_s=0.3,
                )
                ok = bool(ok or verified)
            else:
                verified = bool(ok)
            if explicit_target and ok:
                self._focus_hwnd(hwnd)
            msg = f"Restored {label}." if verified else f"Tried to restore {label}, but Windows did not confirm it."
        elif act == "close":
            ok = self._close_hwnd(hwnd)
            verified = bool(ok)
            msg = f"Closed {label}."
            if ok and self._close_hwnd is self._default_close_hwnd:
                user32 = ctypes.WinDLL("user32")
                user32.IsWindow.argtypes = [ctypes.wintypes.HWND]
                verified = _poll_until(lambda: not user32.IsWindow(hwnd), timeout_s=3.0)
                ok = verified
                if not verified:
                    return ActionResult(
                        ok=False, status=ActionStatus.FAILED, verified=False,
                        message=f"I asked {label} to close, but it is still open. It may be asking to save changes.",
                        data={"window_action": act, "hwnd": hwnd, "title": label},
                        execution_method="win32_window", failure_reason="still_open",
                    )
        else:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Unsupported window action: '{action}'.",
                execution_method="validation", failure_reason="unknown_window_action",
            )
        final_ok = bool(verified if real_win32 and act in ("maximize", "minimize", "restore") else ok)
        return ActionResult(
            ok=final_ok,
            status=ActionStatus.SUCCESS if final_ok else ActionStatus.FAILED,
            verified=verified if final_ok else False,
            message=msg if final_ok else (
                msg if real_win32 and act in ("maximize", "minimize", "restore") else f"Could not {act} {label}."
            ),
            data={"window_action": act, "hwnd": hwnd, "title": label},
            execution_method="win32_window",
            failure_reason="" if final_ok else f"{act}_failed",
        )

    def move_window_to_monitor(
        self,
        target: str | int = "next",
        name: str | None = None,
        maximize: bool = False,
    ) -> ActionResult:
        if err := self._guard():
            return err

        monitors = self._monitors_lister()
        if not monitors:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Could not detect connected screens.",
                execution_method="win32_move_monitor",
                failure_reason="no_monitors",
            )
        if len(monitors) < 2:
            return ActionResult(
                ok=False,
                status=ActionStatus.UNSUPPORTED,
                message="Only one screen is currently connected, so I can't move the window to another display.",
                data={"monitor_count": len(monitors)},
                execution_method="win32_move_monitor",
                failure_reason="single_monitor",
            )

        hwnd, label, err_res = self._resolve_window_target(name)
        if err_res is not None or hwnd is None:
            return err_res  # type: ignore[return-value]

        src_mon = self._current_monitor(hwnd, monitors)
        dst_mon = _resolve_target_monitor(target, monitors, src_mon)
        if dst_mon is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not find screen '{target}'. You have {len(monitors)} screens connected.",
                data={"monitor_count": len(monitors), "target": str(target)},
                execution_method="validation",
                failure_reason="invalid_monitor_target",
            )

        if dst_mon.index == src_mon.index:
            if maximize:
                max_res = self.window_action("maximize", name=name)
                if max_res.ok:
                    return ActionResult(
                        ok=True,
                        status=ActionStatus.SUCCESS,
                        verified=max_res.verified,
                        message=f"{label} is already on {dst_mon.label}; maximized it.",
                        data={"hwnd": hwnd, "title": label, "monitor_index": dst_mon.index},
                        execution_method="win32_move_monitor",
                    )
                return max_res
            return ActionResult(
                ok=True,
                status=ActionStatus.SUCCESS,
                verified=True,
                message=f"{label} is already on {dst_mon.label}.",
                data={"hwnd": hwnd, "title": label, "monitor_index": dst_mon.index},
                execution_method="win32_move_monitor",
            )

        was_maximized = bool(self._is_zoomed(hwnd))
        was_minimized = bool(self._is_iconic(hwnd))
        want_maximize = bool(maximize or was_maximized)
        real_win32 = self._window_pos_setter is self._default_set_window_pos

        if was_maximized or was_minimized:
            self._show_window(hwnd, _SW_RESTORE)
            if real_win32:
                _poll_until(
                    lambda: not self._is_zoomed(hwnd) and not self._is_iconic(hwnd),
                    timeout_s=0.35,
                )

        src_rect = self._window_rect_getter(hwnd)
        if src_rect is None:
            src_rect = (
                src_mon.work_rect.left + 80,
                src_mon.work_rect.top + 80,
                src_mon.work_rect.left + min(1000, src_mon.work_rect.width - 80),
                src_mon.work_rect.top + min(700, src_mon.work_rect.height - 80),
            )

        new_x, new_y, new_w, new_h = _compute_target_rect(
            src_rect, src_mon.work_rect, dst_mon.work_rect, maximize_after=want_maximize,
        )
        moved = bool(self._window_pos_setter(hwnd, new_x, new_y, new_w, new_h))
        if real_win32:
            _poll_until(
                lambda: self._current_monitor(hwnd, monitors).index == dst_mon.index,
                timeout_s=0.2,
            )

        if want_maximize:
            self._show_window(hwnd, _SW_MAXIMIZE)
            if real_win32:
                _poll_until(lambda: self._is_zoomed(hwnd), timeout_s=0.25)
        self._focus_hwnd(hwnd)

        # Readback verification: confirm the window landed on dst_mon.
        after_mon = self._current_monitor(hwnd, monitors)
        verified = moved and (after_mon.index == dst_mon.index)
        if real_win32 and not verified:
            # Retry once in case per-monitor DPI scaling shifted the initial SetWindowPos.
            self._show_window(hwnd, _SW_RESTORE)
            _poll_until(
                lambda: not self._is_zoomed(hwnd) and not self._is_iconic(hwnd),
                timeout_s=0.3,
            )
            moved = bool(self._window_pos_setter(hwnd, new_x, new_y, new_w, new_h))
            _poll_until(
                lambda: self._current_monitor(hwnd, monitors).index == dst_mon.index,
                timeout_s=0.25,
            )
            if want_maximize:
                self._show_window(hwnd, _SW_MAXIMIZE)
                _poll_until(lambda: self._is_zoomed(hwnd), timeout_s=0.25)
            self._focus_hwnd(hwnd)
            after_mon = self._current_monitor(hwnd, monitors)
            verified = moved and (after_mon.index == dst_mon.index)

        if not verified:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                verified=False,
                message=(
                    f"Could not move {label} to {dst_mon.label} "
                    "(it may be running as Administrator or locked by Windows)."
                ),
                data={
                    "hwnd": hwnd,
                    "title": label,
                    "source_monitor": src_mon.index,
                    "target_monitor": dst_mon.index,
                    "actual_monitor": after_mon.index,
                },
                execution_method="win32_move_monitor",
                failure_reason="move_verify_failed",
            )

        suffix = " and maximized it" if want_maximize and not was_maximized else ""
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=f"Moved {label} to {dst_mon.label}{suffix}.",
            data={
                "hwnd": hwnd,
                "title": label,
                "source_monitor": src_mon.index,
                "target_monitor": dst_mon.index,
                "maximized": want_maximize,
            },
            execution_method="win32_move_monitor",
        )

    def focus_window(self, name: str) -> ActionResult:
        if err := self._guard():
            return err
        if not _clean_window_query(name):
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Which window would you like to switch to?",
                execution_method="validation", failure_reason="empty_name",
            )
        best = self._find_window(name)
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
