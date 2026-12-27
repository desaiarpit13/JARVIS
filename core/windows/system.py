"""Windows volume (Core Audio COM) and brightness (WMI) with readback verification."""

import ctypes
import ctypes.wintypes
import math
import os
import time
import subprocess

import config
from core.windows.models import ActionResult, ActionStatus, WindowsControlError

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_CLSCTX_ALL = 23
_COINIT_MULTITHREADED = 0x0
_RPC_E_CHANGED_MODE = -2147417850
_E_RENDER = 0
_E_CONSOLE = 0

_BRIGHTNESS_GET_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$b = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness; "
    "if (-not $b) { throw 'unsupported' }; "
    "($b | Select-Object -First 1 -ExpandProperty CurrentBrightness)"
)

# Sets (absolute or relative) and polls the panel in ONE PowerShell process. Starting
# three processes took 1.4-2.2 s, and the driver ramps for a moment after a change.
_BRIGHTNESS_SET_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "function Read-Level { [int](Get-CimInstance -Namespace root/WMI "
    "-ClassName WmiMonitorBrightness | Select-Object -First 1 -ExpandProperty CurrentBrightness) }; "
    "$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods | "
    "Select-Object -First 1; "
    "if (-not $m) { throw 'unsupported' }; "
    "$old = Read-Level; "
    "if ($env:JARVIS_BRIGHTNESS_DELTA) { $level = $old + [int]$env:JARVIS_BRIGHTNESS_DELTA } "
    "else { $level = [int]$env:JARVIS_BRIGHTNESS }; "
    "$level = [Math]::Max(0, [Math]::Min(100, $level)); "
    "$null = Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness "
    "-Arguments @{ Timeout = [uint32]0; Brightness = [byte]$level }; "
    "foreach ($i in 1..15) { $now = Read-Level; "
    "if ([Math]::Abs($now - $level) -le 1) { break }; Start-Sleep -Milliseconds 100 }; "
    "\"$old $level $now\""
)


def _is_unsupported_brightness(stderr: str) -> bool:
    """True only when Windows says this display has no brightness interface."""
    text = (stderr or "").lower()
    return not text or "unsupported" in text or "not supported" in text or "0x8004100c" in text


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.wintypes.DWORD),
        ("Data2", ctypes.wintypes.WORD),
        ("Data3", ctypes.wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, text: str) -> "_GUID":
        cleaned = text.strip().strip("{}").replace("-", "")
        data = bytes.fromhex(cleaned)
        d4 = (ctypes.c_ubyte * 8)(*data[8:16])
        return cls(
            int.from_bytes(data[0:4], "big"),
            int.from_bytes(data[4:6], "big"),
            int.from_bytes(data[6:8], "big"),
            d4,
        )


def _vtable_fn(obj_ptr: ctypes.c_void_p, index: int, restype, *argtypes):
    vtable = ctypes.cast(
        ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
        ctypes.POINTER(ctypes.c_void_p),
    )
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtable[index])


def _release(obj_ptr: ctypes.c_void_p | None) -> None:
    if obj_ptr and obj_ptr.value:
        _vtable_fn(obj_ptr, 2, ctypes.c_ulong)(obj_ptr)


class _WinCoreAudioBackend:
    """Zero-dependency ctypes wrapper around Windows IAudioEndpointVolume."""

    _CLSID_MMDeviceEnumerator = _GUID.from_string("BCDE0395-E52F-467C-8E3D-C4579291692E")
    _IID_IMMDeviceEnumerator = _GUID.from_string("A95664D2-9614-4F35-A746-DE8DB63617E6")
    _IID_IAudioEndpointVolume = _GUID.from_string("5CDF2C82-841E-4546-9722-0CF74078229A")

    def _with_endpoint(self, fn):
        if os.name != "nt":
            raise WindowsControlError("Volume control is only supported on Windows.")
        ole32 = ctypes.OleDLL("ole32")
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.wintypes.DWORD,
            ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None

        need_uninit = False
        try:
            hr = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
            need_uninit = hr in (0, 1)
        except OSError as error:
            if getattr(error, "winerror", None) != _RPC_E_CHANGED_MODE:
                raise WindowsControlError(f"Audio COM init failed: {error}") from error

        enumerator = ctypes.c_void_p()
        device = ctypes.c_void_p()
        endpoint = ctypes.c_void_p()
        try:
            ole32.CoCreateInstance(
                ctypes.byref(self._CLSID_MMDeviceEnumerator),
                None,
                _CLSCTX_ALL,
                ctypes.byref(self._IID_IMMDeviceEnumerator),
                ctypes.byref(enumerator),
            )
            get_default = _vtable_fn(
                enumerator, 4, ctypes.c_long,
                ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
            )
            hr = get_default(enumerator, _E_RENDER, _E_CONSOLE, ctypes.byref(device))
            if hr < 0 or not device.value:
                raise WindowsControlError(
                    f"No default audio output device found (HRESULT {hr:#x}).")

            activate = _vtable_fn(
                device, 3, ctypes.c_long,
                ctypes.POINTER(_GUID), ctypes.wintypes.DWORD,
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
            )
            hr = activate(
                device, ctypes.byref(self._IID_IAudioEndpointVolume),
                _CLSCTX_ALL, None, ctypes.byref(endpoint),
            )
            if hr < 0 or not endpoint.value:
                raise WindowsControlError(
                    f"Could not access audio volume control (HRESULT {hr:#x}).")

            return fn(endpoint)
        except WindowsControlError:
            raise
        except OSError as error:
            raise WindowsControlError(f"Windows audio API failed: {error}") from error
        finally:
            _release(endpoint)
            _release(device)
            _release(enumerator)
            if need_uninit:
                ole32.CoUninitialize()

    def get_volume(self) -> int:
        def _op(endpoint):
            val = ctypes.c_float(0.0)
            fn = _vtable_fn(endpoint, 9, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
            hr = fn(endpoint, ctypes.byref(val))
            if hr < 0:
                raise WindowsControlError(f"Could not read volume (HRESULT {hr:#x}).")
            return max(0, min(100, round(val.value * 100.0)))
        return self._with_endpoint(_op)

    def set_volume(self, percent: int) -> None:
        def _op(endpoint):
            fn = _vtable_fn(endpoint, 7, ctypes.c_long, ctypes.c_float, ctypes.c_void_p)
            hr = fn(endpoint, ctypes.c_float(percent / 100.0), None)
            if hr < 0:
                raise WindowsControlError(f"Could not set volume (HRESULT {hr:#x}).")
        self._with_endpoint(_op)

    def is_muted(self) -> bool:
        def _op(endpoint):
            muted = ctypes.wintypes.BOOL(0)
            fn = _vtable_fn(endpoint, 15, ctypes.c_long, ctypes.POINTER(ctypes.wintypes.BOOL))
            hr = fn(endpoint, ctypes.byref(muted))
            if hr < 0:
                raise WindowsControlError(f"Could not read mute state (HRESULT {hr:#x}).")
            return bool(muted.value)
        return self._with_endpoint(_op)

    def set_mute(self, muted: bool) -> None:
        def _op(endpoint):
            fn = _vtable_fn(endpoint, 14, ctypes.c_long, ctypes.wintypes.BOOL, ctypes.c_void_p)
            hr = fn(endpoint, ctypes.wintypes.BOOL(bool(muted)), None)
            if hr < 0:
                raise WindowsControlError(f"Could not change mute state (HRESULT {hr:#x}).")
        self._with_endpoint(_op)


def _validate_percent(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    level = round(num)
    if level < 0 or level > 100:
        return None
    return level


def _validate_delta(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num)


class PlaybackSilencer:
    """Mute the PC while the microphone is open, then put it back.

    Leaves the sound alone if it was already muted, or if someone else unmutes meanwhile.
    """

    def __init__(self, volume: "VolumeController | None" = None) -> None:
        self._volume = volume or VolumeController()
        self._muted_by_us = False

    def begin(self) -> None:
        state = self._volume.get_volume()
        if state.ok and not state.data.get("muted"):
            self._muted_by_us = self._volume.set_mute(True).ok

    def end(self) -> None:
        if not self._muted_by_us:
            return
        for _ in range(3):          # never leave the PC silent because one call failed
            if self._volume.set_mute(False).ok:
                self._muted_by_us = False
                return
            time.sleep(0.05)


class VolumeController:
    """System master volume and mute controller with readback verification."""

    def __init__(self, backend=None,
                 default_step: int = config.WIN_VOLUME_STEP,
                 tolerance: int = config.WIN_VERIFY_TOLERANCE) -> None:
        self._backend = backend or _WinCoreAudioBackend()
        self.default_step = max(1, min(100, int(default_step)))
        self.tolerance = max(0, int(tolerance))

    def get_volume(self) -> ActionResult:
        try:
            level = self._backend.get_volume()
            muted = self._backend.is_muted()
        except WindowsControlError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED, message=str(error),
                execution_method="core_audio_com", failure_reason=str(error),
            )
        except Exception as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not read volume: {error}",
                execution_method="core_audio_com", failure_reason=str(error),
            )
        suffix = " (muted)" if muted else ""
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=f"Volume is at {level}%{suffix}.",
            data={"volume": level, "muted": muted},
            execution_method="core_audio_com",
        )

    def _unmute_if_audible(self, level: int) -> bool:
        """Clear mute after asking for an audible level.

        Windows keeps mute separate from the level, so "set volume to 40" while
        muted changed the number, was reported as success, and stayed silent.
        """
        if level <= 0 or not self._backend.is_muted():
            return False
        self._backend.set_mute(False)
        if self._backend.is_muted():
            raise WindowsControlError("The volume level changed, but Windows kept the audio muted.")
        return True

    def set_volume(self, percent) -> ActionResult:
        level = _validate_percent(percent)
        if level is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Volume must be a number between 0 and 100.",
                execution_method="validation",
                failure_reason="out_of_range",
            )
        try:
            self._backend.set_volume(level)
            actual = self._backend.get_volume()
            unmuted = self._unmute_if_audible(level)
        except WindowsControlError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED, message=str(error),
                execution_method="core_audio_com", failure_reason=str(error),
            )
        except Exception as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not set volume: {error}",
                execution_method="core_audio_com", failure_reason=str(error),
            )
        if abs(actual - level) > self.tolerance:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                verified=False,
                message=(f"Requested volume {level}%, but Windows reports "
                         f"{actual}%."),
                data={"requested": level, "volume": actual},
                execution_method="core_audio_com",
                failure_reason=f"verify_mismatch:{actual}!={level}",
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=f"Volume set to {actual}%{' and unmuted' if unmuted else ''}.",
            data={"requested": level, "volume": actual, "unmuted": unmuted},
            execution_method="core_audio_com",
        )

    def change_volume(self, delta=None) -> ActionResult:
        step = self.default_step if delta is None else _validate_delta(delta)
        if step is None:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Volume change must be a valid number.",
                execution_method="validation",
                failure_reason="invalid_delta",
            )
        try:
            current = self._backend.get_volume()
            target = max(0, min(100, current + step))
            self._backend.set_volume(target)
            actual = self._backend.get_volume()
            unmuted = step > 0 and self._unmute_if_audible(target)
        except WindowsControlError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED, message=str(error),
                execution_method="core_audio_com", failure_reason=str(error),
            )
        except Exception as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not adjust volume: {error}",
                execution_method="core_audio_com", failure_reason=str(error),
            )
        if abs(actual - target) > self.tolerance:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                verified=False,
                message=(f"Requested volume {target}%, but Windows reports "
                         f"{actual}%."),
                data={"previous": current, "requested": target, "volume": actual},
                execution_method="core_audio_com",
                failure_reason=f"verify_mismatch:{actual}!={target}",
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=(f"Volume is already at {actual}%{' and is now unmuted' if unmuted else ''}."
                     if actual == current
                     else f"Volume set to {actual}%{' and unmuted' if unmuted else ''}."),
            data={"volume": actual, "requested": target, "previous": current, "unmuted": unmuted},
            execution_method="core_audio_com",
        )

    def set_mute(self, muted: bool) -> ActionResult:
        if not isinstance(muted, bool):
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Mute state must be true or false.",
                execution_method="validation",
                failure_reason="invalid_mute",
            )
        try:
            self._backend.set_mute(muted)
            actual = self._backend.is_muted()
        except WindowsControlError as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED, message=str(error),
                execution_method="core_audio_com", failure_reason=str(error),
            )
        except Exception as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not change mute: {error}",
                execution_method="core_audio_com", failure_reason=str(error),
            )
        if bool(actual) != muted:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                verified=False,
                message="Windows did not confirm the requested mute state.",
                data={"requested_muted": muted, "muted": actual},
                execution_method="core_audio_com",
                failure_reason=f"verify_mismatch:{actual}!={muted}",
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message="Audio muted." if actual else "Audio unmuted.",
            data={"muted": actual},
            execution_method="core_audio_com",
        )


def _default_ps_runner(script: str, env_vars: dict[str, str] | None = None,
                       timeout: float = 6.0) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if env_vars:
        env.update(env_vars)
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        shell=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        creationflags=_CREATE_NO_WINDOW,
    )


class BrightnessController:
    """Windows WMI screen brightness controller with readback verification."""

    def __init__(self, runner=None,
                 default_step: int = config.WIN_BRIGHTNESS_STEP,
                 tolerance: int = config.WIN_VERIFY_TOLERANCE) -> None:
        self._runner = runner or _default_ps_runner
        self.default_step = max(1, min(100, int(default_step)))
        self.tolerance = max(0, int(tolerance))

    def _read_raw(self) -> tuple[int | None, ActionStatus, str]:
        try:
            proc = self._runner(_BRIGHTNESS_GET_SCRIPT, None, 6.0)
        except subprocess.TimeoutExpired:
            return None, ActionStatus.FAILED, "Reading screen brightness timed out."
        except (OSError, subprocess.SubprocessError) as error:
            return None, ActionStatus.FAILED, f"Screen brightness control failed: {error}"
        if proc.returncode != 0 and not _is_unsupported_brightness(proc.stderr):
            return None, ActionStatus.FAILED, "Windows could not read the screen brightness."
        if proc.returncode != 0:
            return (
                None,
                ActionStatus.UNSUPPORTED,
                "Screen brightness control is not supported on this display.",
            )
        text = (proc.stdout or "").strip()
        if not text:
            return (
                None,
                ActionStatus.UNSUPPORTED,
                "Screen brightness control is not supported on this display.",
            )
        try:
            level = int(float(text.splitlines()[0].strip()))
        except ValueError:
            return None, ActionStatus.FAILED, f"Could not parse brightness level: {text!r}"
        return max(0, min(100, level)), ActionStatus.SUCCESS, ""

    def get_brightness(self) -> ActionResult:
        level, status, err = self._read_raw()
        if level is None:
            return ActionResult(
                ok=False, status=status, message=err,
                execution_method="wmi_brightness", failure_reason=err,
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=f"Screen brightness is at {level}%.",
            data={"brightness": level},
            execution_method="wmi_brightness",
        )

    def set_brightness(self, percent) -> ActionResult:
        level = _validate_percent(percent)
        if level is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Brightness must be a number between 0 and 100.",
                execution_method="validation",
                failure_reason="out_of_range",
            )
        return self._apply({"JARVIS_BRIGHTNESS": str(level), "JARVIS_BRIGHTNESS_DELTA": ""})

    def change_brightness(self, delta=None) -> ActionResult:
        step = self.default_step if delta is None else _validate_delta(delta)
        if step is None:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Brightness change must be a valid number.",
                execution_method="validation",
                failure_reason="invalid_delta",
            )
        return self._apply({"JARVIS_BRIGHTNESS": "", "JARVIS_BRIGHTNESS_DELTA": str(step)})

    def _apply(self, env: dict[str, str]) -> ActionResult:
        """Run the set-and-verify script; ``env`` carries validated integers only."""
        def _fail(message: str, reason: str, status=ActionStatus.FAILED, **data) -> ActionResult:
            return ActionResult(ok=False, status=status, message=message, data=data,
                                execution_method="wmi_brightness", failure_reason=reason)
        try:
            proc = self._runner(_BRIGHTNESS_SET_SCRIPT, env, 10.0)
        except subprocess.TimeoutExpired:
            return _fail("Setting screen brightness timed out.", "timeout")
        except (OSError, subprocess.SubprocessError) as error:
            return _fail(f"Could not set screen brightness: {error}", str(error))
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()
            if _is_unsupported_brightness(detail):
                return _fail("Screen brightness control is not supported on this display.",
                             detail[:120] or "wmi_unsupported", ActionStatus.UNSUPPORTED)
            return _fail("Windows refused the brightness change.", detail[:120])
        try:
            old, level, actual = (int(n) for n in (proc.stdout or "").split()[-3:])
        except ValueError:
            return _fail("The brightness change was sent, but could not be verified.",
                         "verify_unavailable", ActionStatus.PARTIAL)
        data = {"previous": old, "requested": level, "brightness": actual}
        if abs(actual - level) > self.tolerance:
            return _fail(f"Requested brightness {level}%, but Windows reports {actual}%.",
                         f"verify_mismatch:{actual}!={level}", **data)
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=(f"Screen brightness is already at {actual}%." if old == actual
                     else f"Screen brightness set to {actual}%."),
            data=data,
            execution_method="wmi_brightness",
        )


def get_process_audio_peak(process_names: tuple[str, ...]) -> float | None:
    """Return max Core Audio peak level (0.0..1.0) for matching Windows processes.

    Returns ``None`` when Core Audio session inspection is unavailable or on non-Windows.
    """
    if os.name != "nt" or not process_names:
        return None
    wanted = {p.lower() for p in process_names if p}
    if not wanted:
        return None

    from core.windows.apps import _list_all_processes

    procs = _list_all_processes()
    target_pids = {pid for pid, img in procs.items() if img.lower() in wanted}
    if not target_pids:
        return 0.0

    ole32 = ctypes.OleDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.wintypes.DWORD,
        ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    clsid_enum = _GUID.from_string("BCDE0395-E52F-467C-8E3D-C4579291692E")
    iid_enum = _GUID.from_string("A95664D2-9614-4F35-A746-DE8DB63617E6")
    iid_mgr2 = _GUID.from_string("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F")
    iid_ctrl2 = _GUID.from_string("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D")
    iid_meter = _GUID.from_string("C02216F6-8C67-4B5B-9D00-D008E73E0064")

    need_uninit = False
    try:
        hr = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        need_uninit = hr in (0, 1)
    except OSError as error:
        if getattr(error, "winerror", None) != _RPC_E_CHANGED_MODE:
            return None

    enumerator = ctypes.c_void_p()
    device = ctypes.c_void_p()
    mgr2 = ctypes.c_void_p()
    session_enum = ctypes.c_void_p()
    max_peak = 0.0
    found_session = False
    try:
        ole32.CoCreateInstance(
            ctypes.byref(clsid_enum), None, _CLSCTX_ALL,
            ctypes.byref(iid_enum), ctypes.byref(enumerator),
        )
        get_default = _vtable_fn(
            enumerator, 4, ctypes.c_long,
            ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
        )
        if get_default(enumerator, _E_RENDER, _E_CONSOLE, ctypes.byref(device)) < 0 or not device.value:
            return None
        activate = _vtable_fn(
            device, 3, ctypes.c_long,
            ctypes.POINTER(_GUID), ctypes.wintypes.DWORD,
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )
        if activate(device, ctypes.byref(iid_mgr2), _CLSCTX_ALL, None, ctypes.byref(mgr2)) < 0 or not mgr2.value:
            return None
        # IAudioSessionManager2::GetSessionEnumerator is vtable index 5
        get_sessions = _vtable_fn(mgr2, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
        if get_sessions(mgr2, ctypes.byref(session_enum)) < 0 or not session_enum.value:
            return None
        get_count = _vtable_fn(session_enum, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
        get_session = _vtable_fn(session_enum, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
        count = ctypes.c_int(0)
        if get_count(session_enum, ctypes.byref(count)) < 0:
            return None
        for idx in range(count.value):
            ctrl = ctypes.c_void_p()
            ctrl2 = ctypes.c_void_p()
            meter = ctypes.c_void_p()
            try:
                if get_session(session_enum, idx, ctypes.byref(ctrl)) < 0 or not ctrl.value:
                    continue
                qi = _vtable_fn(
                    ctrl, 0, ctypes.c_long,
                    ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
                )
                if qi(ctrl, ctypes.byref(iid_ctrl2), ctypes.byref(ctrl2)) < 0 or not ctrl2.value:
                    continue
                # IAudioSessionControl2::GetProcessId is vtable index 14
                get_pid = _vtable_fn(ctrl2, 14, ctypes.c_long, ctypes.POINTER(ctypes.wintypes.DWORD))
                pid = ctypes.wintypes.DWORD(0)
                if get_pid(ctrl2, ctypes.byref(pid)) < 0 or pid.value not in target_pids:
                    continue
                if qi(ctrl, ctypes.byref(iid_meter), ctypes.byref(meter)) < 0 or not meter.value:
                    continue
                # IAudioMeterInformation::GetPeakValue is vtable index 3
                get_peak = _vtable_fn(meter, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
                peak = ctypes.c_float(0.0)
                if get_peak(meter, ctypes.byref(peak)) >= 0:
                    found_session = True
                    max_peak = max(max_peak, float(peak.value))
            finally:
                _release(meter)
                _release(ctrl2)
                _release(ctrl)
        return max_peak if found_session else 0.0
    except OSError:
        return None
    finally:
        _release(session_enum)
        _release(mgr2)
        _release(device)
        _release(enumerator)
        if need_uninit:
            ole32.CoUninitialize()


def read_system_status(sample_s: float = 0.4) -> ActionResult:
    """Processor load, memory, system drive space and battery, straight from Windows."""
    if os.name != "nt":
        return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="System status needs Windows.")
    import shutil

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _Memory(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (n, ctypes.c_ulonglong) for n in ("total", "avail", "a", "b", "c", "d", "e")]

    class _Power(ctypes.Structure):
        _fields_ = [("ac", ctypes.c_ubyte), ("flag", ctypes.c_ubyte), ("percent", ctypes.c_ubyte),
                    ("saver", ctypes.c_ubyte), ("life", ctypes.c_ulong), ("full", ctypes.c_ulong)]

    def _times() -> tuple[int, int]:
        idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
        if not kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            raise ctypes.WinError(ctypes.get_last_error())
        return idle.value, kernel.value + user.value     # kernel time includes idle

    idle0, total0 = _times()
    time.sleep(sample_s)
    idle1, total1 = _times()
    cpu = round(100 * (1 - (idle1 - idle0) / max(1, total1 - total0)))
    mem = _Memory(length=ctypes.sizeof(_Memory))
    power = _Power()
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel32.GetSystemPowerStatus(ctypes.byref(power))
    disk = shutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\")
    data = {"cpu_percent": cpu, "memory_percent": int(mem.load),
            "memory_free_gb": round(mem.avail / 2**30, 1), "disk_free_gb": round(disk.free / 2**30, 1),
            "battery_percent": int(power.percent) if power.percent <= 100 else None, "plugged_in": power.ac == 1}
    message = (f"The processor is at {cpu} percent and memory at {mem.load} percent, with "
               f"{data['memory_free_gb']} gigabytes free. The system drive has {data['disk_free_gb']:.0f} gigabytes free.")
    if data["battery_percent"] is not None:
        message += f" The battery is at {power.percent} percent, {'plugged in' if power.ac == 1 else 'on battery'}."
    return ActionResult(ok=True, verified=True, message=message, data=data, execution_method="win32_counters")
