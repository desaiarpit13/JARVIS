"""Reusable Windows application interaction framework.

Provides a standard lifecycle shared across desktop app adapters (Notepad, Brave,
and future apps):

    REQUEST -> PLAN -> VALIDATE -> EXECUTE -> VERIFY -> REPORT

All concrete adapters operate on real windows via Win32 / UI Automation /
supported automation protocols and never simulate success.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import time
from dataclasses import dataclass
from typing import Callable

from core.windows.models import ActionResult, ActionStatus, TaskStep

_SW_RESTORE = 9
_SW_SHOW = 5


@dataclass(frozen=True)
class WindowInfo:
    """Verified visible top-level window belonging to an application."""

    hwnd: int
    pid: int
    class_name: str
    title: str
    process_name: str = ""


def find_app_windows(
    process_names: tuple[str, ...] = (),
    class_names: tuple[str, ...] = (),
    title_contains: tuple[str, ...] = (),
    window_lister: Callable | None = None,
    proc_lister: Callable | None = None,
) -> list[WindowInfo]:
    """Return visible top-level windows matching the given app criteria."""
    from core.windows.apps import _enum_visible_windows, _list_all_processes

    lister = window_lister or _enum_visible_windows
    procs_fn = proc_lister or _list_all_processes

    wanted_procs = {p.lower() for p in process_names if p}
    wanted_classes = {c.lower() for c in class_names if c}
    wanted_titles = tuple(t.lower() for t in title_contains if t)

    proc_map = procs_fn() if wanted_procs else {}
    matched: list[WindowInfo] = []
    for hwnd, pid, cls_name, title in lister():
        img = proc_map.get(pid, "") if wanted_procs else ""
        proc_ok = (not wanted_procs) or (img.lower() in wanted_procs)
        cls_ok = (not wanted_classes) or (cls_name.lower() in wanted_classes)
        title_low = (title or "").lower()
        title_ok = (not wanted_titles) or any(tok in title_low for tok in wanted_titles)
        if proc_ok and (cls_ok or (wanted_titles and title_ok)):
            if wanted_classes and wanted_titles:
                if cls_ok or title_ok:
                    matched.append(WindowInfo(hwnd, pid, cls_name, title, img))
            elif wanted_titles and not title_ok:
                continue
            else:
                matched.append(WindowInfo(hwnd, pid, cls_name, title, img))
    return matched


def get_foreground_hwnd() -> int:
    if os.name != "nt":
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wt.HWND
    return int(user32.GetForegroundWindow() or 0)


def bring_window_to_foreground(hwnd: int, timeout_s: float = 2.0) -> bool:
    """Reliably restore and focus ``hwnd``, returning True only if verified foreground."""
    if os.name != "nt" or not hwnd:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.IsWindow.argtypes = [wt.HWND]
    user32.IsWindow.restype = wt.BOOL
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = wt.BOOL
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    user32.BringWindowToTop.argtypes = [wt.HWND]
    user32.BringWindowToTop.restype = wt.BOOL
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    user32.AttachThreadInput.restype = wt.BOOL
    kernel32.GetCurrentThreadId.restype = wt.DWORD

    if not user32.IsWindow(hwnd):
        return False

    deadline = time.monotonic() + max(0.3, float(timeout_s))
    while time.monotonic() < deadline:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, _SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, _SW_SHOW)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        if int(user32.GetForegroundWindow() or 0) == int(hwnd):
            return True

        # Standard Windows workaround when a background thread requests focus:
        # temporarily attach thread input to the current foreground window's thread.
        fg = int(user32.GetForegroundWindow() or 0)
        if fg and fg != hwnd:
            cur_tid = kernel32.GetCurrentThreadId()
            fg_tid = user32.GetWindowThreadProcessId(fg, None)
            target_tid = user32.GetWindowThreadProcessId(hwnd, None)
            attached_fg = False
            attached_tg = False
            try:
                if fg_tid and fg_tid != cur_tid:
                    attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
                if target_tid and target_tid != cur_tid and target_tid != fg_tid:
                    attached_tg = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached_tg:
                    user32.AttachThreadInput(cur_tid, target_tid, False)
                if attached_fg:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)
        if int(user32.GetForegroundWindow() or 0) == int(hwnd):
            return True
        time.sleep(0.08)
    return int(user32.GetForegroundWindow() or 0) == int(hwnd)


def format_steps(steps: list[TaskStep]) -> list[dict[str, str]]:
    return [
        {"name": s.name, "status": s.status.value, "detail": s.detail}
        for s in steps
    ]


class TaskRunner:
    """Runs and records ordered steps for a multi-step application task."""

    def __init__(self, on_progress: Callable[[str], None] | None = None) -> None:
        self.steps: list[TaskStep] = []
        self._on_progress = on_progress

    def report(self, message: str) -> None:
        if self._on_progress is not None and message:
            try:
                self._on_progress(message)
            except Exception:
                pass

    def record(self, name: str, status: ActionStatus, detail: str = "") -> None:
        self.steps.append(TaskStep(name=name, status=status, detail=detail))

    def fail(self, step_name: str, message: str, failure_reason: str = "",
             execution_method: str = "", data: dict | None = None,
             status: ActionStatus = ActionStatus.FAILED) -> ActionResult:
        self.record(step_name, status, message)
        payload = dict(data or {})
        payload["steps"] = format_steps(self.steps)
        payload["failed_step"] = step_name
        return ActionResult(
            ok=False,
            status=status,
            verified=False,
            message=message,
            data=payload,
            execution_method=execution_method or step_name,
            failure_reason=failure_reason or step_name,
        )

    def succeed(self, step_name: str, message: str, verified: bool = True,
                execution_method: str = "", data: dict | None = None,
                status: ActionStatus = ActionStatus.SUCCESS) -> ActionResult:
        self.record(step_name, status, message)
        payload = dict(data or {})
        payload["steps"] = format_steps(self.steps)
        return ActionResult(
            ok=status is ActionStatus.SUCCESS,
            status=status,
            verified=verified,
            message=message,
            data=payload,
            execution_method=execution_method or step_name,
        )


class BaseAppAdapter:
    """Base contract for reusable Windows desktop application adapters."""

    app_name: str = ""

    def ensure_open(self) -> WindowInfo | None:
        raise NotImplementedError

    def focus(self, hwnd: int | None = None) -> bool:
        raise NotImplementedError

    def get_state(self) -> dict:
        raise NotImplementedError
