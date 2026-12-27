"""Windows volume (Core Audio COM) and brightness (WMI) with readback verification."""

import ctypes
import ctypes.wintypes
import math
import os
import subprocess
import time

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

_BRIGHTNESS_SET_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$level = [byte][int]$env:JARVIS_BRIGHTNESS; "
    "$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods | "
    "Select-Object -First 1; "
    "if (-not $m) { throw 'unsupported' }; "
    "$r = Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness "
    "-Arguments @{ Timeout = [uint32]1; Brightness = $level }; "
    "if ($null -eq $r) { throw 'failed' }"
)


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
            message=f"Volume set to {actual}%.",
            data={"requested": level, "volume": actual},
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
            message=f"Volume set to {actual}%.",
            data={"volume": actual, "requested": target, "previous": current},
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
        try:
            proc = self._runner(
                _BRIGHTNESS_SET_SCRIPT, {"JARVIS_BRIGHTNESS": str(level)}, 6.0)
        except subprocess.TimeoutExpired:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Setting screen brightness timed out.",
                execution_method="wmi_brightness", failure_reason="timeout",
            )
        except (OSError, subprocess.SubprocessError) as error:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Could not set screen brightness: {error}",
                execution_method="wmi_brightness", failure_reason=str(error),
            )
        if proc.returncode != 0:
            return ActionResult(
                ok=False,
                status=ActionStatus.UNSUPPORTED,
                message="Screen brightness control is not supported on this display.",
                execution_method="wmi_brightness",
                failure_reason=(proc.stderr or "wmi_unsupported").strip()[:120],
            )

        # Readback verification (allow a brief driver settle window).
        actual = None
        read_status = ActionStatus.FAILED
        read_err = ""
        for attempt in range(2):
            actual, read_status, read_err = self._read_raw()
            if actual is not None and abs(actual - level) <= self.tolerance:
                break
            if attempt == 0 and self._runner is _default_ps_runner:
                time.sleep(0.15)
        if actual is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.PARTIAL,
                verified=False,
                message=(f"Brightness change to {level}% was sent, "
                         f"but could not be verified ({read_err})."),
                data={"requested": level},
                execution_method="wmi_brightness",
                failure_reason=f"verify_unavailable:{read_status.value}",
            )
        if abs(actual - level) > self.tolerance:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                verified=False,
                message=(f"Requested brightness {level}%, but Windows reports "
                         f"{actual}%."),
                data={"requested": level, "brightness": actual},
                execution_method="wmi_brightness",
                failure_reason=f"verify_mismatch:{actual}!={level}",
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=f"Screen brightness set to {actual}%.",
            data={"requested": level, "brightness": actual},
            execution_method="wmi_brightness",
        )

    def change_brightness(self, delta=None) -> ActionResult:
        step = self.default_step if delta is None else _validate_delta(delta)
        if step is None:
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message="Brightness change must be a valid number.",
                execution_method="validation",
                failure_reason="invalid_delta",
            )
        current, status, err = self._read_raw()
        if current is None:
            return ActionResult(
                ok=False, status=status, message=err,
                execution_method="wmi_brightness", failure_reason=err,
            )
        target = max(0, min(100, current + step))
        result = self.set_brightness(target)
        if result.ok:
            data = dict(result.data)
            data["previous"] = current
            return ActionResult(
                ok=True,
                status=ActionStatus.SUCCESS,
                verified=True,
                message=result.message,
                data=data,
                execution_method="wmi_brightness",
            )
        return result
