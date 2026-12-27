"""Windows UI Automation inspection and verified control invocation."""

import json
import os
import subprocess
import threading
import time

import config
from core.vision.models import (
    Rect,
    UiElement,
    UiSnapshot,
    VisionCancelledError,
    VisionError,
)
from core.vision.privacy import is_sensitive_element_name

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_UIA_INSPECT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes

$maxItems = [int]$env:JARVIS_UIA_MAX
$maxDepth = [int]$env:JARVIS_UIA_DEPTH
$hwndRaw = $env:JARVIS_UIA_HWND

$target = $null
if ($hwndRaw -and $hwndRaw -ne '0') {
    $target = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][int64]$hwndRaw)
}
if ($null -eq $target) {
    $focused = [System.Windows.Automation.AutomationElement]::FocusedElement
    if ($null -ne $focused) {
        $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
        $cur = $focused
        while ($null -ne $cur) {
            if ($cur.Current.ControlType -eq [System.Windows.Automation.ControlType]::Window -or
                $cur.Current.NativeWindowHandle -ne 0 -and
                $walker.GetParent($cur) -eq [System.Windows.Automation.AutomationElement]::RootElement) {
                $target = $cur
                break
            }
            $parent = $walker.GetParent($cur)
            if ($null -eq $parent -or $parent -eq [System.Windows.Automation.AutomationElement]::RootElement) {
                $target = $cur
                break
            }
            $cur = $parent
        }
    }
}
if ($null -eq $target) {
    Write-Output '{"window_title":"","window_hwnd":0,"elements":[]}'
    exit 0
}

$winTitle = $target.Current.Name
$winHwnd = [int64]$target.Current.NativeWindowHandle
$results = New-Object System.Collections.ArrayList
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$stack = New-Object System.Collections.Stack
$stack.Push(@{ el = $target; depth = 0 })

$keepTypes = @(
    'Button', 'Edit', 'CheckBox', 'RadioButton', 'Menu', 'MenuItem',
    'Tab', 'TabItem', 'ComboBox', 'ListItem', 'Hyperlink', 'TreeItem',
    'Window', 'Pane', 'Document', 'Text', 'Slider', 'SplitButton'
)

while ($stack.Count -gt 0 -and $results.Count -lt $maxItems) {
    $node = $stack.Pop()
    $el = $node.el
    $depth = $node.depth
    try {
        $cur = $el.Current
        $ctype = $cur.ControlType.ProgrammaticName -replace '^ControlType\.', ''
        $name = [string]$cur.Name
        $rect = $cur.BoundingRectangle
        $isPw = [bool]$cur.IsPassword
        $isOff = [bool]$cur.IsOffscreen
        if ($depth -gt 0 -and $keepTypes -contains $ctype -and ($name -or $ctype -eq 'Edit')) {
            if (-not $isOff -and -not [double]::IsInfinity($rect.Left) -and $rect.Width -gt 0 -and $rect.Height -gt 0) {
                $val = ''
                if ($isPw) {
                    $val = '[REDACTED]'
                } else {
                    try {
                        $vp = $null
                        if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
                            $val = [string]$vp.Current.Value
                            if ($val.Length -gt 80) { $val = $val.Substring(0, 80) }
                        }
                    } catch {}
                }
                [void]$results.Add(@{
                    name = $name
                    control_type = $ctype
                    x = [int][math]::Round($rect.Left)
                    y = [int][math]::Round($rect.Top)
                    w = [int][math]::Round($rect.Width)
                    h = [int][math]::Round($rect.Height)
                    enabled = [bool]$cur.IsEnabled
                    offscreen = $isOff
                    password = $isPw
                    value = $val
                    automation_id = [string]$cur.AutomationId
                })
            }
        }
        if ($depth -lt $maxDepth) {
            $child = $walker.GetFirstChild($el)
            $children = @()
            while ($null -ne $child -and $children.Count -lt 40) {
                $children += $child
                $child = $walker.GetNextSibling($child)
            }
            for ($i = $children.Count - 1; $i -ge 0; $i--) {
                $stack.Push(@{ el = $children[$i]; depth = $depth + 1 })
            }
        }
    } catch {}
}

Write-Output (@{
    window_title = $winTitle
    window_hwnd = $winHwnd
    elements = @($results)
} | ConvertTo-Json -Depth 4 -Compress)
"""

_UIA_INVOKE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes

$hwndRaw = $env:JARVIS_UIA_HWND
$targetName = $env:JARVIS_UIA_NAME
$targetType = $env:JARVIS_UIA_TYPE

if (-not $hwndRaw -or $hwndRaw -eq '0') { throw 'Missing target window handle.' }
$win = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][int64]$hwndRaw)
if ($null -eq $win) { throw 'Target window is no longer available.' }

$condName = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::NameProperty, $targetName
)
$matches = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $condName)
$found = @()
foreach ($el in $matches) {
    $cur = $el.Current
    $ctype = $cur.ControlType.ProgrammaticName -replace '^ControlType\.', ''
    if ($ctype -ieq $targetType -and -not $cur.IsOffscreen -and $cur.IsEnabled -and -not $cur.IsPassword) {
        $found += $el
    }
}
if ($found.Count -eq 0) { throw "Element '$targetName' ($targetType) not found or disabled." }
if ($found.Count -gt 1) { throw "Multiple matching elements found for '$targetName' ($targetType)." }

$el = $found[0]
$pattern = $null
if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) {
    $pattern.Invoke()
    Write-Output 'invoked'
    exit 0
}
if ($el.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pattern)) {
    $pattern.Toggle()
    Write-Output 'toggled'
    exit 0
}
if ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) {
    $pattern.Select()
    Write-Output 'selected'
    exit 0
}
throw "Element '$targetName' does not support safe UI Automation activation."
"""


def _terminate_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2.0)
    except OSError:
        pass


def _default_ps_runner(script: str, env_vars: dict[str, str], timeout: float,
                       cancel_event: threading.Event | None) -> str:
    env = os.environ.copy()
    env.update(env_vars)
    try:
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive",
             "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError as error:
        raise VisionError(f"Could not start Windows UI Automation: {error}") from error

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain(stream, bucket: list[bytes]) -> None:
        if stream is not None:
            try:
                bucket.append(stream.read())
            except OSError:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    try:
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_proc(proc)
                raise VisionCancelledError("UI Automation cancelled.")
            if time.monotonic() >= deadline:
                _terminate_proc(proc)
                raise VisionError(f"UI Automation timed out after {timeout:.0f}s.")
            time.sleep(0.05)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        if cancel_event is not None and cancel_event.is_set():
            raise VisionCancelledError("UI Automation cancelled.")
        if proc.returncode != 0:
            detail = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
            raise VisionError(
                detail[:240] if detail else "Windows UI Automation is unavailable."
            )
        return b"".join(out_chunks).decode("utf-8", errors="replace").strip()
    finally:
        _terminate_proc(proc)


class WindowsUiAutomation:
    """Inspects and safely activates verified Windows UI Automation controls."""

    def __init__(self, max_elements: int = config.VISION_UIA_MAX_ELEMENTS,
                 max_depth: int = config.VISION_UIA_MAX_DEPTH,
                 timeout_s: float = config.VISION_UIA_TIMEOUT_S,
                 runner=None) -> None:
        self.max_elements = max(1, int(max_elements))
        self.max_depth = max(1, int(max_depth))
        self.timeout_s = float(timeout_s)
        self._runner = runner or _default_ps_runner

    def inspect_window(self, hwnd: int | None = None,
                       cancel_event: threading.Event | None = None) -> UiSnapshot:
        if cancel_event is not None and cancel_event.is_set():
            raise VisionCancelledError("UI Automation cancelled.")
        env = {
            "JARVIS_UIA_MAX": str(self.max_elements),
            "JARVIS_UIA_DEPTH": str(self.max_depth),
            "JARVIS_UIA_HWND": str(int(hwnd)) if hwnd else "0",
        }
        raw = self._runner(_UIA_INSPECT_SCRIPT, env, self.timeout_s, cancel_event)
        if not raw:
            return UiSnapshot(window_title="", window_hwnd=int(hwnd or 0), elements=())
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as error:
            raise VisionError(f"UI Automation returned invalid JSON: {error}") from error

        win_title = str(payload.get("window_title", "")).strip()
        win_hwnd = int(payload.get("window_hwnd", hwnd or 0))
        raw_elements = payload.get("elements") or []
        if isinstance(raw_elements, dict):
            raw_elements = [raw_elements]

        elements: list[UiElement] = []
        for item in raw_elements:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            ctype = str(item.get("control_type", "")).strip()
            is_pw = bool(item.get("password", False))
            raw_val = str(item.get("value", ""))
            if is_pw or is_sensitive_element_name(name):
                value = "[REDACTED]" if raw_val else ""
                is_pw = is_pw or is_sensitive_element_name(name)
            else:
                value = raw_val
            rect = Rect(
                int(item.get("x", 0)),
                int(item.get("y", 0)),
                int(item.get("w", 0)),
                int(item.get("h", 0)),
            )
            elements.append(UiElement(
                name=name,
                control_type=ctype,
                rect=rect,
                is_enabled=bool(item.get("enabled", True)),
                is_offscreen=bool(item.get("offscreen", False)),
                is_password=is_pw,
                value=value,
                automation_id=str(item.get("automation_id", "")),
                window_hwnd=win_hwnd,
                window_title=win_title,
            ))
        return UiSnapshot(
            window_title=win_title,
            window_hwnd=win_hwnd,
            elements=tuple(elements),
        )

    def invoke_element(self, hwnd: int, name: str, control_type: str,
                       cancel_event: threading.Event | None = None) -> tuple[bool, str]:
        if cancel_event is not None and cancel_event.is_set():
            raise VisionCancelledError("UI Automation cancelled.")
        if not hwnd or not name or not control_type:
            return False, "Missing verified window handle, element name, or control type."
        env = {
            "JARVIS_UIA_HWND": str(int(hwnd)),
            "JARVIS_UIA_NAME": name,
            "JARVIS_UIA_TYPE": control_type,
        }
        try:
            action = self._runner(_UIA_INVOKE_SCRIPT, env, self.timeout_s, cancel_event)
        except VisionCancelledError:
            raise
        except VisionError as error:
            return False, str(error)
        verb = action.strip() or "activated"
        return True, f"{control_type} '{name}' {verb}."
