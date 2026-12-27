"""In-memory Windows screen and window capture using pure ctypes GDI.

Runs safely on a background thread without blocking PySide6's GUI thread.
Never writes screenshots to disk unless ``save_bmp`` is explicitly called.
"""

import ctypes
import ctypes.wintypes
import os
import threading
import time
from pathlib import Path

from core.vision.models import (
    CapturedImage,
    MonitorInfo,
    Rect,
    VisionCancelledError,
    VisionError,
    WindowInfo,
)

_SRCCOPY = 0x00CC0020
_CAPTUREBLT = 0x40000000
_DIB_RGB_COLORS = 0
_BI_RGB = 0
_MONITORINFOF_PRIMARY = 0x00000001
_PW_RENDERFULLCONTENT = 0x00000002


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.wintypes.DWORD),
        ("biWidth", ctypes.wintypes.LONG),
        ("biHeight", ctypes.wintypes.LONG),
        ("biPlanes", ctypes.wintypes.WORD),
        ("biBitCount", ctypes.wintypes.WORD),
        ("biCompression", ctypes.wintypes.DWORD),
        ("biSizeImage", ctypes.wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.wintypes.LONG),
        ("biYPelsPerMeter", ctypes.wintypes.LONG),
        ("biClrUsed", ctypes.wintypes.DWORD),
        ("biClrImportant", ctypes.wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.wintypes.DWORD * 3),
    ]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.DWORD),
        ("rcMonitor", ctypes.wintypes.RECT),
        ("rcWork", ctypes.wintypes.RECT),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("szDevice", ctypes.wintypes.WCHAR * 32),
    ]


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise VisionCancelledError("Screen capture cancelled.")


def _win_user32():
    if os.name != "nt":
        raise VisionError("Screen capture is only supported on Windows.")
    return ctypes.WinDLL("user32", use_last_error=True)


def _win_gdi32():
    if os.name != "nt":
        raise VisionError("Screen capture is only supported on Windows.")
    return ctypes.WinDLL("gdi32", use_last_error=True)


def _rect_from_win(rc: ctypes.wintypes.RECT) -> Rect:
    return Rect(rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top)


class WindowsGdiCapture:
    """Default zero-dependency Windows GDI screen capture backend."""

    def list_monitors(self) -> list[MonitorInfo]:
        user32 = _win_user32()
        monitors: list[MonitorInfo] = []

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
            ctypes.wintypes.HANDLE, ctypes.POINTER(_MONITORINFOEXW)
        ]
        user32.GetMonitorInfoW.restype = ctypes.wintypes.BOOL

        def _callback(hmonitor, _hdc, _lprect, _lparam) -> bool:
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                monitors.append(MonitorInfo(
                    index=len(monitors),
                    name=info.szDevice,
                    rect=_rect_from_win(info.rcMonitor),
                    is_primary=bool(info.dwFlags & _MONITORINFOF_PRIMARY),
                ))
            return True

        if not user32.EnumDisplayMonitors(None, None, monitor_enum_proc(_callback), 0):
            raise VisionError("Could not enumerate display monitors.")
        return monitors

    def get_foreground_window(self) -> WindowInfo | None:
        user32 = _win_user32()
        user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        return self._window_info(user32, hwnd)

    def list_windows(self) -> list[WindowInfo]:
        user32 = _win_user32()
        windows: list[WindowInfo] = []
        enum_proc = ctypes.WINFUNCTYPE(
            ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM
        )
        user32.EnumWindows.argtypes = [enum_proc, ctypes.wintypes.LPARAM]
        user32.EnumWindows.restype = ctypes.wintypes.BOOL
        user32.IsWindowVisible.argtypes = [ctypes.wintypes.HWND]
        user32.IsWindowVisible.restype = ctypes.wintypes.BOOL

        def _callback(hwnd, _lparam) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            info = self._window_info(user32, hwnd)
            if info is not None and info.title and info.rect.is_valid:
                windows.append(info)
            return True

        user32.EnumWindows(enum_proc(_callback), 0)
        return windows

    @staticmethod
    def _window_info(user32, hwnd: int) -> WindowInfo | None:
        user32.GetWindowTextLengthW.argtypes = [ctypes.wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [
            ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR, ctypes.c_int
        ]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowRect.argtypes = [
            ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.RECT)
        ]
        user32.GetWindowRect.restype = ctypes.wintypes.BOOL

        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
        rc = ctypes.wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return None
        return WindowInfo(hwnd=int(hwnd), title=title, rect=_rect_from_win(rc))

    def capture_rect(self, rect: Rect, source_label: str = "primary",
                     window_title: str = "",
                     hwnd: int | None = None,
                     cancel_event: threading.Event | None = None) -> CapturedImage:
        _check_cancel(cancel_event)
        if not rect.is_valid:
            raise VisionError(f"Invalid capture region: {rect}")

        user32 = _win_user32()
        gdi32 = _win_gdi32()

        user32.GetDC.argtypes = [ctypes.wintypes.HWND]
        user32.GetDC.restype = ctypes.wintypes.HDC
        user32.ReleaseDC.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.HDC]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.PrintWindow.argtypes = [
            ctypes.wintypes.HWND, ctypes.wintypes.HDC, ctypes.wintypes.UINT
        ]
        user32.PrintWindow.restype = ctypes.wintypes.BOOL

        gdi32.CreateCompatibleDC.argtypes = [ctypes.wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = ctypes.wintypes.HDC
        gdi32.CreateCompatibleBitmap.argtypes = [
            ctypes.wintypes.HDC, ctypes.c_int, ctypes.c_int
        ]
        gdi32.CreateCompatibleBitmap.restype = ctypes.wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [ctypes.wintypes.HDC, ctypes.wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = ctypes.wintypes.HGDIOBJ
        gdi32.BitBlt.argtypes = [
            ctypes.wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.wintypes.DWORD,
        ]
        gdi32.BitBlt.restype = ctypes.wintypes.BOOL
        gdi32.GetDIBits.argtypes = [
            ctypes.wintypes.HDC, ctypes.wintypes.HBITMAP, ctypes.wintypes.UINT,
            ctypes.wintypes.UINT, ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO),
            ctypes.wintypes.UINT,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int
        gdi32.DeleteObject.argtypes = [ctypes.wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = ctypes.wintypes.BOOL
        gdi32.DeleteDC.argtypes = [ctypes.wintypes.HDC]
        gdi32.DeleteDC.restype = ctypes.wintypes.BOOL

        w, h = rect.width, rect.height
        src_dc = user32.GetDC(None)
        if not src_dc:
            raise VisionError("Could not acquire screen device context.")
        mem_dc = None
        bmp = None
        old_obj = None
        try:
            mem_dc = gdi32.CreateCompatibleDC(src_dc)
            if not mem_dc:
                raise VisionError("Could not create compatible memory DC.")
            bmp = gdi32.CreateCompatibleBitmap(src_dc, w, h)
            if not bmp:
                raise VisionError("Could not allocate screenshot bitmap.")
            old_obj = gdi32.SelectObject(mem_dc, bmp)

            _check_cancel(cancel_event)
            copied = False
            if hwnd is not None:
                copied = bool(user32.PrintWindow(hwnd, mem_dc, _PW_RENDERFULLCONTENT))
            if not copied:
                copied = bool(gdi32.BitBlt(
                    mem_dc, 0, 0, w, h, src_dc, rect.left, rect.top,
                    _SRCCOPY | _CAPTUREBLT,
                ))
            if not copied:
                raise VisionError("Screen capture BitBlt failed.")

            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h  # top-down scanlines
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = _BI_RGB

            buf_size = w * h * 4
            buf = ctypes.create_string_buffer(buf_size)
            lines = gdi32.GetDIBits(
                mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), _DIB_RGB_COLORS
            )
            if lines != h:
                raise VisionError("Could not read screenshot pixel data.")
            _check_cancel(cancel_event)
            return CapturedImage(
                width=w,
                height=h,
                left=rect.left,
                top=rect.top,
                bgra_bytes=buf.raw,
                source_label=source_label,
                window_title=window_title,
                captured_at=time.monotonic(),
            )
        finally:
            if mem_dc and old_obj:
                gdi32.SelectObject(mem_dc, old_obj)
            if bmp:
                gdi32.DeleteObject(bmp)
            if mem_dc:
                gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, src_dc)


class ScreenCapturer:
    """High-level screen and window capture service."""

    def __init__(self, backend=None) -> None:
        self._backend = backend or WindowsGdiCapture()

    def list_monitors(self) -> list[MonitorInfo]:
        return self._backend.list_monitors()

    def list_windows(self) -> list[WindowInfo]:
        return self._backend.list_windows()

    def get_foreground_window(self) -> WindowInfo | None:
        return self._backend.get_foreground_window()

    def capture_primary(self, cancel_event: threading.Event | None = None) -> CapturedImage:
        _check_cancel(cancel_event)
        monitors = self._backend.list_monitors()
        if not monitors:
            raise VisionError("No display monitors detected.")
        primary = next((m for m in monitors if m.is_primary), monitors[0])
        fg = self._backend.get_foreground_window()
        title = fg.title if fg is not None else ""
        return self._backend.capture_rect(
            primary.rect,
            source_label=f"primary monitor ({primary.rect.width}x{primary.rect.height})",
            window_title=title,
            cancel_event=cancel_event,
        )

    def capture_monitor(self, index: int,
                        cancel_event: threading.Event | None = None) -> CapturedImage:
        _check_cancel(cancel_event)
        monitors = self._backend.list_monitors()
        if index < 0 or index >= len(monitors):
            raise VisionError(
                f"Monitor index {index} is out of range (found {len(monitors)})."
            )
        target = monitors[index]
        return self._backend.capture_rect(
            target.rect,
            source_label=f"monitor:{target.index}",
            cancel_event=cancel_event,
        )

    def capture_window(self, hwnd: int | None = None,
                       title_substring: str | None = None,
                       cancel_event: threading.Event | None = None) -> CapturedImage:
        _check_cancel(cancel_event)
        target: WindowInfo | None = None
        if hwnd is not None:
            for win in self._backend.list_windows():
                if win.hwnd == hwnd:
                    target = win
                    break
            if target is None:
                raise VisionError(f"Window handle {hwnd} was not found.")
        elif title_substring:
            needle = title_substring.strip().lower()
            for win in self._backend.list_windows():
                if needle in win.title.lower():
                    target = win
                    break
            if target is None:
                raise VisionError(f"No visible window matching '{title_substring}' found.")
        else:
            target = self._backend.get_foreground_window()
            if target is None or not target.rect.is_valid:
                raise VisionError("No active window could be captured.")
        return self._backend.capture_rect(
            target.rect,
            source_label=f"window:{target.title or target.hwnd}",
            window_title=target.title,
            hwnd=target.hwnd,
            cancel_event=cancel_event,
        )

    @staticmethod
    def save_bmp(image: CapturedImage, path: Path) -> Path:
        """Persist a screenshot ONLY when explicitly requested by the user."""
        out_path = Path(path).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(image.to_bmp_bytes())
        return out_path
