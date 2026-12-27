"""Real Windows Notepad adapter with UI Automation / Win32 focus and verification.

Supports both classic Win32 Notepad (``Edit``) and Windows 11 tabbed Notepad
(``RichEditD2DPT`` / UIA ``Document``). Every write, clear, and save operation
reads back the actual document or file to verify completion.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Callable

import config
from core.windows.app_interaction import (
    BaseAppAdapter,
    TaskRunner,
    WindowInfo,
    bring_window_to_foreground,
    find_app_windows,
)
from core.windows.apps import AppManager
from core.windows.input import InputController
from core.windows.models import ActionRequest, ActionResult, ActionStatus

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_WM_GETTEXTLENGTH = 0x000E
_WM_GETTEXT = 0x000D

_UIA_NOTEPAD_READ_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes

$hwnd = [IntPtr][int64]$env:JARVIS_NP_HWND
$win = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
if ($null -eq $win) { throw 'Notepad window not found.' }

$condDoc = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Document
)
$condEdit = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Edit
)
$target = $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condDoc)
if ($null -eq $target) {
    $target = $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condEdit)
}
if ($null -eq $target) { throw 'Notepad text editor control not found.' }

$tp = $null
if ($target.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$tp)) {
    [Console]::Out.Write($tp.DocumentRange.GetText(-1))
    exit 0
}
$vp = $null
if ($target.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
    [Console]::Out.Write([string]$vp.Current.Value)
    exit 0
}
throw 'Notepad editor does not expose TextPattern or ValuePattern.'
"""

_UIA_NOTEPAD_FOCUS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes

$hwnd = [IntPtr][int64]$env:JARVIS_NP_HWND
$win = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
if ($null -eq $win) { throw 'Notepad window not found.' }

$condDoc = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Document
)
$condEdit = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Edit
)
$target = $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condDoc)
if ($null -eq $target) {
    $target = $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condEdit)
}
if ($null -eq $target) { throw 'Notepad text editor control not found.' }
$target.SetFocus()
Write-Output 'focused'
"""

_UIA_SAVE_DIALOG_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes

$dlgHwnd = [IntPtr][int64]$env:JARVIS_SAVE_HWND
$fullPath = [string]$env:JARVIS_SAVE_PATH
$dlg = [System.Windows.Automation.AutomationElement]::FromHandle($dlgHwnd)
if ($null -eq $dlg) { throw 'Save dialog not found.' }

$condId = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::AutomationIdProperty, '1001'
)
$condEdit = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Edit
)
$andCond = New-Object System.Windows.Automation.AndCondition($condId, $condEdit)
$box = $dlg.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $andCond)
if ($null -eq $box) {
    $condName = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::NameProperty, 'File name:'
    )
    $box = $dlg.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condName)
}
if ($null -eq $box) { throw 'Save dialog filename box not found.' }

$vp = $null
if ($box.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
    $vp.SetValue($fullPath)
} else {
    $box.SetFocus()
    throw 'filename_needs_keyboard'
}

$condSaveId = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::AutomationIdProperty, '1'
)
$condBtn = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Button
)
$btn = $dlg.FindFirst([System.Windows.Automation.TreeScope]::Descendants,
    (New-Object System.Windows.Automation.AndCondition($condSaveId, $condBtn)))
if ($null -eq $btn) {
    $condSaveName = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::NameProperty, 'Save'
    )
    $btn = $dlg.FindFirst([System.Windows.Automation.TreeScope]::Descendants,
        (New-Object System.Windows.Automation.AndCondition($condSaveName, $condBtn)))
}
if ($null -eq $btn) { throw 'Save button not found.' }

$ip = $null
if ($btn.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$ip)) {
    $ip.Invoke()
    Write-Output 'saved'
    exit 0
}
throw 'Save button does not support InvokePattern.'
"""


def _normalize_doc_text(text: str) -> str:
    return text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


def _default_ps_run(script: str, env_vars: dict[str, str], timeout: float = 6.0) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update(env_vars)
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
        creationflags=_CREATE_NO_WINDOW,
    )


def _find_child_edit_hwnd(parent_hwnd: int) -> int:
    """Return the visible/active Notepad editor child HWND (classic Edit or Win11 RichEditD2DPT)."""
    if os.name != "nt" or not parent_hwnd:
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.EnumChildWindows.argtypes = [
        wt.HWND, ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM), wt.LPARAM
    ]
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL

    matches: list[tuple[int, bool]] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(child_hwnd, _lp):
        buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(child_hwnd, buf, 128)
        if buf.value in ("RichEditD2DPT", "Edit"):
            matches.append((int(child_hwnd), bool(user32.IsWindowVisible(child_hwnd))))
        return True

    user32.EnumChildWindows(parent_hwnd, _cb, 0)
    if not matches:
        return 0
    for hwnd_val, is_vis in matches:
        if is_vis:
            return hwnd_val
    return matches[0][0]


def _win32_send_wm_char(child_hwnd: int, text: str) -> bool:
    """Send exact Unicode characters directly to a Notepad Edit/RichEditD2DPT control."""
    if os.name != "nt" or not child_hwnd:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    _WM_CHAR = 0x0102
    _WM_KEYDOWN = 0x0100
    _WM_KEYUP = 0x0101
    _VK_RETURN = 0x0D
    norm = _normalize_doc_text(text)
    for ch in norm:
        if ch == "\n":
            user32.SendMessageW(child_hwnd, _WM_KEYDOWN, _VK_RETURN, 0x001C0001)
            user32.SendMessageW(child_hwnd, _WM_KEYUP, _VK_RETURN, 0xC01C0001)
        elif ch == "\t":
            user32.SendMessageW(child_hwnd, _WM_CHAR, 0x09, 1)
        else:
            # Emoji and other characters above 0xFFFF go as two UTF-16 units.
            units = ch.encode("utf-16-le")
            for i in range(0, len(units), 2):
                user32.SendMessageW(child_hwnd, _WM_CHAR, int.from_bytes(units[i:i + 2], "little"), 1)
    return True


def _win32_clear_editor(child_hwnd: int) -> None:
    """Select everything in the editor control and delete it.

    Messages go to that control. Ctrl+A and Delete by keyboard go to whichever
    window has focus at that instant, which may not be Notepad.
    """
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.SendMessageW(child_hwnd, 0x00B1, 0, -1)      # EM_SETSEL: all
    user32.SendMessageW(child_hwnd, 0x0303, 0, 0)       # WM_CLEAR


def _win32_read_edit_text(parent_hwnd: int) -> str | None:
    if os.name != "nt" or not parent_hwnd:
        return None
    child = _find_child_edit_hwnd(parent_hwnd)
    if not child:
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    length = int(user32.SendMessageW(child, _WM_GETTEXTLENGTH, 0, 0))
    if length < 0 or length > 200_000:
        return None
    if length == 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    copied = int(user32.SendMessageW(
        child, _WM_GETTEXT, length + 2, ctypes.cast(buf, ctypes.c_void_p).value or 0
    ))
    return buf.value[:copied]


def _resolve_save_path(filename: str, directory: str | None = None) -> tuple[Path | None, str]:
    if not isinstance(filename, str) or not filename.strip():
        return None, "Please provide a filename to save as."
    raw = filename.strip().strip("\"'")
    if ".." in raw:
        return None, "Invalid filename: parent directory traversal is not allowed."
    # Allow explicit absolute path only if inside user's home or jarvis folder?
    # Reject raw paths with shell metacharacters.
    if any(ch in raw for ch in ('<', '>', '|', '?', '*', '\x00')):
        return None, "Filename contains invalid characters."

    candidate = Path(raw)
    if candidate.is_absolute():
        dest = candidate.resolve()
    else:
        if "/" in raw or "\\" in raw:
            return None, "Filename must not contain folder separators unless using a full path."
        base_key = (directory or config.NOTEPAD_DEFAULT_DIR or "documents").strip().lower()
        rel = config.WIN_COMMON_DIRS.get(base_key)
        if rel is None:
            dest_dir = Path.home() / "Documents"
        elif Path(rel).is_absolute():
            dest_dir = Path(rel)
        else:
            dest_dir = Path.home() / rel
        dest = (dest_dir / raw).resolve()

    if not dest.suffix:
        dest = dest.with_suffix(".txt")
    if dest.suffix.lower() in config.WIN_BLOCKED_EXTENSIONS:
        return None, f"Refusing to save with executable/script extension '{dest.suffix}'."
    return dest, ""


def _type_chunked(input_ctrl: InputController, text: str, chunk_size: int = 400) -> ActionResult:
    norm = _normalize_doc_text(text)
    if not norm:
        return ActionResult(ok=True, status=ActionStatus.SUCCESS, message="Nothing to type.")
    for start in range(0, len(norm), chunk_size):
        chunk = norm[start:start + chunk_size]
        res = input_ctrl.type_text(chunk, press_enter=False)
        if not res.ok:
            return res
    return ActionResult(
        ok=True, status=ActionStatus.SUCCESS, verified=True,
        message=f"Typed {len(norm)} characters.",
        data={"length": len(norm)},
        execution_method="win32_sendinput",
    )


class NotepadAdapter(BaseAppAdapter):
    """Reusable, verified Windows Notepad interaction adapter."""

    app_name = "notepad"

    def __init__(self,
                 apps: AppManager | None = None,
                 input_ctrl: InputController | None = None,
                 ps_runner=None,
                 window_finder=None,
                 focus_fn=None,
                 doc_reader=None,
                 editor_focuser=None,
                 save_dialog_fn=None,
                 window_timeout_s: float | None = None,
                 save_timeout_s: float | None = None) -> None:
        self._apps = apps or AppManager()
        self._input = input_ctrl or InputController()
        self._ps_runner = ps_runner or _default_ps_run
        self._window_finder = window_finder
        self._focus_fn = focus_fn or bring_window_to_foreground
        self._doc_reader = doc_reader
        self._editor_focuser = editor_focuser
        self._save_dialog_fn = save_dialog_fn
        self._window_timeout_s = float(
            config.NOTEPAD_WINDOW_TIMEOUT_S if window_timeout_s is None else window_timeout_s
        )
        self._save_timeout_s = float(
            config.NOTEPAD_SAVE_TIMEOUT_S if save_timeout_s is None else save_timeout_s
        )

    def _find_windows(self) -> list[WindowInfo]:
        if self._window_finder is not None:
            return list(self._window_finder())
        return find_app_windows(
            process_names=("Notepad.exe", "notepad.exe"),
            class_names=("Notepad",),
            title_contains=("notepad",),
        )

    def _find_save_dialog(self, pid: int | None = None) -> WindowInfo | None:
        from core.windows.apps import _enum_visible_windows

        for hwnd, win_pid, cls_name, title in _enum_visible_windows():
            if cls_name == "#32770" and title.lower() in ("save as", "save", "save file"):
                if pid is None or win_pid == pid:
                    return WindowInfo(hwnd, win_pid, cls_name, title)
        return None

    def ensure_open(self, open_if_needed: bool = True) -> WindowInfo | None:
        wins = self._find_windows()
        if wins:
            return wins[0]
        if not open_if_needed:
            return None
        res = self._apps.open_app("notepad")
        if not res.ok:
            return None
        deadline = time.monotonic() + self._window_timeout_s
        while time.monotonic() < deadline:
            wins = self._find_windows()
            if wins:
                return wins[0]
            time.sleep(0.1)
        return None

    def focus(self, hwnd: int | None = None) -> bool:
        target = hwnd
        if not target:
            win = self.ensure_open(open_if_needed=False)
            if win is None:
                return False
            target = win.hwnd
        if not self._focus_fn(target):
            return False
        self._focus_editor(target)
        return True

    def _focus_editor(self, hwnd: int) -> bool:
        if self._editor_focuser is not None:
            return bool(self._editor_focuser(hwnd))
        if os.name != "nt" or not hwnd:
            return False
        # Fast path: Win32 child Edit/RichEdit handle if classic Notepad.
        child = _find_child_edit_hwnd(hwnd)
        if child:
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                # Ensure focus lands on the editor control.
                user32.SendMessageW(child, 0x0007, 0, 0)  # WM_SETFOCUS (best effort)
            except OSError:
                pass
        try:
            proc = self._ps_runner(
                _UIA_NOTEPAD_FOCUS_SCRIPT,
                {"JARVIS_NP_HWND": str(int(hwnd))},
                4.0,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return bool(child)

    def read_document_text(self, hwnd: int) -> tuple[bool, str, str]:
        """Read actual document contents. Returns ``(ok, text, method_or_error)``."""
        if self._doc_reader is not None:
            return self._doc_reader(hwnd)
        if os.name != "nt" or not hwnd:
            return False, "", "Notepad window is not available."
        # Try UI Automation first (works on both Win11 tabbed Notepad & classic Notepad).
        try:
            proc = self._ps_runner(
                _UIA_NOTEPAD_READ_SCRIPT,
                {"JARVIS_NP_HWND": str(int(hwnd))},
                5.0,
            )
            if proc.returncode == 0:
                return True, _normalize_doc_text(proc.stdout or ""), "uia_text_pattern"
        except (OSError, subprocess.SubprocessError):
            pass
        # Fallback: direct Win32 WM_GETTEXT for classic Edit control.
        win32_text = _win32_read_edit_text(hwnd)
        if win32_text is not None:
            return True, _normalize_doc_text(win32_text), "win32_wm_gettext"
        return False, "", "Could not read text back from Notepad."

    def get_state(self) -> dict:
        wins = self._find_windows()
        if not wins:
            return {"open": False, "hwnd": 0, "title": "", "text": ""}
        win = wins[0]
        ok, text, method = self.read_document_text(win.hwnd)
        return {
            "open": True,
            "hwnd": win.hwnd,
            "title": win.title,
            "readable": ok,
            "text": text if ok else "",
            "read_method": method,
        }

    def read_text(self, open_if_needed: bool = False) -> ActionResult:
        runner = TaskRunner()
        win = self.ensure_open(open_if_needed=open_if_needed)
        if win is None:
            return runner.fail(
                "locate_notepad",
                "Notepad is not open.",
                failure_reason="notepad_not_open",
                execution_method="notepad_uia",
            )
        runner.record("locate_notepad", ActionStatus.SUCCESS, win.title)
        ok, text, method = self.read_document_text(win.hwnd)
        if not ok:
            return runner.fail(
                "read_document",
                f"Could not read Notepad contents: {method}",
                failure_reason="read_failed",
                execution_method=method,
            )
        preview = text[:200] + ("..." if len(text) > 200 else "")
        msg = f"Notepad contains: {preview}" if text else "Notepad is currently empty."
        return runner.succeed(
            "read_document",
            msg,
            verified=True,
            execution_method=method,
            data={"text": text, "hwnd": win.hwnd, "length": len(text)},
        )

    def write_text(
        self,
        text: str,
        mode: str = "append",
        open_if_needed: bool = True,
        on_progress: Callable[[str], None] | None = None,
    ) -> ActionResult:
        """Open/focus Notepad, type exact text, and verify via UIA/Win32 readback."""
        runner = TaskRunner(on_progress=on_progress)
        if not isinstance(text, str) or not text:
            return runner.fail(
                "validate",
                "No text was provided to write in Notepad.",
                failure_reason="empty_text",
                execution_method="validation",
            )
        norm_text = _normalize_doc_text(text)
        mode_clean = (mode or "append").strip().lower()
        if mode_clean not in ("append", "newline", "replace"):
            mode_clean = "append"

        # 1. Open / locate Notepad
        existing = self._find_windows()
        if not existing and open_if_needed:
            runner.report("Opening Notepad…")
        win = self.ensure_open(open_if_needed=open_if_needed)
        if win is None:
            return runner.fail(
                "open_notepad",
                "Could not open Notepad or verify its window.",
                failure_reason="notepad_unavailable",
                execution_method="notepad_launch",
            )
        runner.record("open_notepad", ActionStatus.SUCCESS, f"hwnd={win.hwnd}")

        # 2. Bring to foreground & focus editor
        if not self._focus_fn(win.hwnd):
            return runner.fail(
                "focus_window",
                "Opened Notepad, but could not bring its window to the foreground.",
                failure_reason="focus_failed",
                execution_method="win32_focus",
                data={"hwnd": win.hwnd},
            )
        self._focus_editor(win.hwnd)
        runner.record("focus_editor", ActionStatus.SUCCESS, "Notepad focused")

        # 3. Read current baseline
        before_ok, before_text, _ = self.read_document_text(win.hwnd)
        before_norm = _normalize_doc_text(before_text) if before_ok else ""

        # 4. Prepare insertion point
        runner.report("Writing text in Notepad…")
        editor = (_find_child_edit_hwnd(win.hwnd)
                  if self._doc_reader is None and os.name == "nt" else 0)
        if mode_clean == "replace":
            if editor:
                _win32_clear_editor(editor)
            else:
                self._input.press_hotkey("ctrl+a")
                self._input.press_key("backspace")
        else:
            if before_norm and (self._doc_reader is not None or os.name != "nt"):
                self._input.press_hotkey("ctrl+end")
                if mode_clean == "newline" and not before_norm.endswith("\n"):
                    self._input.press_key("enter")

        # 5. Type text reliably (prefer direct WM_CHAR on Notepad's editor child
        #    on real Windows to avoid Win11 RichEditD2DPT batched SendInput corruption).
        typed_via_wm_char = False
        if self._doc_reader is None and os.name == "nt":
            child_hwnd = _find_child_edit_hwnd(win.hwnd)
            if child_hwnd:
                to_send = norm_text
                if mode_clean == "newline" and before_norm and not before_norm.endswith("\n"):
                    to_send = "\n" + norm_text
                # Move caret to end via EM_SETSEL(-1, -1) only if appending, else clear already ran.
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
                user32.SendMessageW.restype = ctypes.c_ssize_t
                if mode_clean != "replace":
                    user32.SendMessageW(child_hwnd, 0x00B1, 0x7FFFFFFF, 0x7FFFFFFF)  # EM_SETSEL to end
                typed_via_wm_char = _win32_send_wm_char(child_hwnd, to_send)
        if not typed_via_wm_char:
            typed_res = _type_chunked(self._input, norm_text)
            if not typed_res.ok:
                return runner.fail(
                    "type_text",
                    f"Focused Notepad, but typing failed: {typed_res.message}",
                    failure_reason=typed_res.failure_reason or "type_failed",
                    execution_method="win32_sendinput",
                    data={"hwnd": win.hwnd},
                )
        runner.record(
            "type_text",
            ActionStatus.SUCCESS,
            f"{len(norm_text)} chars sent ({'wm_char' if typed_via_wm_char else 'sendinput'})",
        )

        # 6. Verify actual document text in Notepad
        verify_ok = False
        after_text = ""
        method = "none"
        attempts = 3 if self._doc_reader is None else 1
        for attempt in range(attempts):
            if attempt > 0:
                time.sleep(0.15)
            verify_ok, after_text, method = self.read_document_text(win.hwnd)
            if verify_ok:
                after_norm = _normalize_doc_text(after_text)
                wanted = norm_text.strip()
                # The text must be NEW: it may have been in the document already.
                already = 0 if mode_clean == "replace" else before_norm.count(wanted)
                if after_norm.count(wanted) > already:
                    preview = norm_text.strip()
                    if len(preview) > 60:
                        preview = preview[:57] + "..."
                    return runner.succeed(
                        "verify_text",
                        f"Wrote and verified in Notepad: {preview}",
                        verified=True,
                        execution_method=method,
                        data={
                            "hwnd": win.hwnd,
                            "text": after_norm,
                            "written": norm_text,
                            "mode": mode_clean,
                        },
                    )
        if not verify_ok:
            return runner.succeed(
                "verify_text",
                "Sent the text to Notepad, but could not verify the document contents.",
                verified=False,
                execution_method=method,
                status=ActionStatus.PARTIAL,
                data={"hwnd": win.hwnd, "written": norm_text, "mode": mode_clean},
            )
        return runner.fail(
            "verify_text",
            "Notepad did not contain the expected text after typing.",
            failure_reason="text_verification_mismatch",
            execution_method=method,
            status=ActionStatus.PARTIAL,
            data={"hwnd": win.hwnd, "expected": norm_text, "actual": after_text[:200]},
        )

    def clear_text(
        self,
        open_if_needed: bool = False,
        on_progress: Callable[[str], None] | None = None,
    ) -> ActionResult:
        runner = TaskRunner(on_progress=on_progress)
        win = self.ensure_open(open_if_needed=open_if_needed)
        if win is None:
            return runner.fail(
                "locate_notepad",
                "Notepad is not open.",
                failure_reason="notepad_not_open",
                execution_method="notepad_uia",
            )
        if not self._focus_fn(win.hwnd):
            return runner.fail(
                "focus_window",
                "Could not bring Notepad to the foreground.",
                failure_reason="focus_failed",
                execution_method="win32_focus",
            )
        self._focus_editor(win.hwnd)
        runner.report("Clearing Notepad…")
        editor = (_find_child_edit_hwnd(win.hwnd)
                  if self._doc_reader is None and os.name == "nt" else 0)
        if editor:
            _win32_clear_editor(editor)
            time.sleep(0.05)
        else:
            self._input.press_hotkey("ctrl+a")
            self._input.press_key("delete")
        ok, after_text, method = self.read_document_text(win.hwnd)
        if not ok:
            return runner.succeed(
                "verify_clear",
                "Sent clear commands to Notepad, but could not verify the document is empty.",
                verified=False,
                execution_method=method,
                status=ActionStatus.PARTIAL,
                data={"hwnd": win.hwnd},
            )
        if _normalize_doc_text(after_text).strip() != "":
            return runner.fail(
                "verify_clear",
                "Notepad still contains text after attempting to clear it.",
                failure_reason="clear_verification_failed",
                execution_method=method,
                status=ActionStatus.PARTIAL,
                data={"hwnd": win.hwnd, "remaining_length": len(after_text)},
            )
        return runner.succeed(
            "verify_clear",
            "Cleared Notepad and verified the document is empty.",
            verified=True,
            execution_method=method,
            data={"hwnd": win.hwnd},
        )

    def select_all(self, open_if_needed: bool = False) -> ActionResult:
        runner = TaskRunner()
        win = self.ensure_open(open_if_needed=open_if_needed)
        if win is None:
            return runner.fail(
                "locate_notepad",
                "Notepad is not open.",
                failure_reason="notepad_not_open",
                execution_method="notepad_uia",
            )
        if not self._focus_fn(win.hwnd):
            return runner.fail(
                "focus_window",
                "Could not bring Notepad to the foreground.",
                failure_reason="focus_failed",
                execution_method="win32_focus",
            )
        self._focus_editor(win.hwnd)
        res = self._input.press_hotkey("ctrl+a")
        if not res.ok:
            return runner.fail(
                "select_all",
                f"Could not select all text: {res.message}",
                failure_reason=res.failure_reason,
                execution_method="win32_sendinput",
            )
        ok, text, _ = self.read_document_text(win.hwnd)
        detail = f" ({len(text)} characters)" if ok else ""
        return runner.succeed(
            "select_all",
            f"Selected all text in Notepad{detail}.",
            verified=True,
            execution_method="win32_sendinput",
            data={"hwnd": win.hwnd, "length": len(text) if ok else None},
        )

    def save_as(
        self,
        filename: str,
        directory: str | None = None,
        confirmed: bool = False,
        on_progress: Callable[[str], None] | None = None,
    ) -> ActionResult:
        """Save the current Notepad document through the normal Save As dialog."""
        runner = TaskRunner(on_progress=on_progress)
        dest, err = _resolve_save_path(filename, directory=directory)
        if dest is None:
            return runner.fail(
                "validate_path",
                err,
                failure_reason="invalid_save_path",
                execution_method="validation",
            )
        if dest.exists() and not confirmed:
            return ActionResult(
                ok=False,
                status=ActionStatus.NEEDS_CONFIRMATION,
                requires_confirmation=True,
                pending_action=ActionRequest(
                    "notepad_save",
                    {"filename": str(dest), "directory": directory},
                ),
                message=(
                    f"The file {dest.name} already exists in {dest.parent}. "
                    "Are you sure you want to overwrite it? Please say yes or no."
                ),
                data={"path": str(dest), "exists": True},
                execution_method="overwrite_guard",
                failure_reason="needs_confirmation",
            )

        win = self.ensure_open(open_if_needed=False)
        if win is None:
            return runner.fail(
                "locate_notepad",
                "Notepad is not open, so there is nothing to save.",
                failure_reason="notepad_not_open",
                execution_method="notepad_save",
            )
        if not self._focus_fn(win.hwnd):
            return runner.fail(
                "focus_window",
                "Could not bring Notepad to the foreground to save.",
                failure_reason="focus_failed",
                execution_method="win32_focus",
            )

        try:
            before_stat = dest.stat()
        except OSError:
            before_stat = None

        runner.report(f"Saving as {dest.name}…")
        if self._save_dialog_fn is not None:
            ok, detail = self._save_dialog_fn(win, dest, confirmed)
            if not ok:
                return runner.fail(
                    "save_dialog",
                    detail,
                    failure_reason="save_dialog_failed",
                    execution_method="notepad_save_dialog",
                    data={"path": str(dest)},
                )
        else:
            # Ensure destination parent exists.
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                return runner.fail(
                    "prepare_dir",
                    f"Could not access folder {dest.parent}: {error}",
                    failure_reason="dir_error",
                    execution_method="filesystem",
                )
            # Open normal Save As dialog (Ctrl+Shift+S) and fill path via UIA.
            self._input.press_hotkey("ctrl+shift+s")
            dlg = None
            deadline = time.monotonic() + self._save_timeout_s
            while time.monotonic() < deadline:
                dlg = self._find_save_dialog(pid=win.pid)
                if dlg is not None:
                    break
                time.sleep(0.1)
            if dlg is None:
                return runner.fail(
                    "open_save_dialog",
                    "Could not detect the Notepad Save As dialog.",
                    failure_reason="save_dialog_not_found",
                    execution_method="notepad_save_dialog",
                    data={"path": str(dest)},
                )
            try:
                proc = self._ps_runner(
                    _UIA_SAVE_DIALOG_SCRIPT,
                    {"JARVIS_SAVE_HWND": str(int(dlg.hwnd)), "JARVIS_SAVE_PATH": str(dest)},
                    self._save_timeout_s,
                )
                if proc.returncode != 0:
                    # Fallback: focus Save dialog filename and type path + Enter.
                    bring_window_to_foreground(dlg.hwnd, timeout_s=1.0)
                    self._input.press_hotkey("alt+n")
                    self._input.press_hotkey("ctrl+a")
                    self._input.type_text(str(dest), press_enter=True)
            except (OSError, subprocess.SubprocessError) as error:
                return runner.fail(
                    "save_dialog",
                    f"Failed interacting with the Save As dialog: {error}",
                    failure_reason="save_dialog_error",
                    execution_method="notepad_save_dialog",
                    data={"path": str(dest)},
                )

            # Handle overwrite confirmation dialog if it appears.
            time.sleep(0.25)
            confirm_dlg = self._find_confirm_overwrite_dialog()
            if confirm_dlg is not None:
                if not confirmed:
                    self._input.press_key("esc")
                    return ActionResult(
                        ok=False,
                        status=ActionStatus.NEEDS_CONFIRMATION,
                        requires_confirmation=True,
                        pending_action=ActionRequest("notepad_save", {"filename": str(dest)}),
                        message=(
                            f"The file {dest.name} already exists. "
                            "Do you want to overwrite it? Please say yes or no."
                        ),
                        data={"path": str(dest)},
                        execution_method="overwrite_guard",
                        failure_reason="needs_confirmation",
                    )
                bring_window_to_foreground(confirm_dlg.hwnd, timeout_s=1.0)
                self._input.press_key("left")
                self._input.press_key("enter")

        # Verify file actually exists on disk.
        verify_deadline = time.monotonic() + self._save_timeout_s
        while time.monotonic() < verify_deadline:
            try:
                after_stat = dest.stat()
            except OSError:
                after_stat = None
            # When overwriting, the old file already exists; only a changed one counts.
            if after_stat is not None and (
                    before_stat is None or after_stat.st_mtime_ns != before_stat.st_mtime_ns):
                size = after_stat.st_size
                return runner.succeed(
                    "verify_file",
                    f"Saved and verified {dest.name} in {dest.parent}.",
                    verified=True,
                    execution_method="notepad_save_dialog",
                    data={"path": str(dest), "size": size, "hwnd": win.hwnd},
                )
            time.sleep(0.1)

        return runner.fail(
            "verify_file",
            f"Save command was issued, but {dest} was not found on disk.",
            failure_reason="file_not_created",
            execution_method="notepad_save_dialog",
            data={"path": str(dest)},
        )

    @staticmethod
    def _find_confirm_overwrite_dialog() -> WindowInfo | None:
        from core.windows.apps import _enum_visible_windows

        for hwnd, pid, cls_name, title in _enum_visible_windows():
            if cls_name == "#32770" and "confirm save as" in title.lower():
                return WindowInfo(hwnd, pid, cls_name, title)
        return None
