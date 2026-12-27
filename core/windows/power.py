"""Secure Windows power and session management via trusted Win32 APIs.

Operations supported:
    - shutdown  : advapi32.InitiateSystemShutdownExW (bForceAppsClosed=False)
    - restart   : advapi32.InitiateSystemShutdownExW (bRebootAfterShutdown=True, bForceAppsClosed=False)
    - sleep     : powrprof.SetSuspendState(False, False, False)
    - hibernate : powrprof.SetSuspendState(True, False, False)
    - lock      : user32.LockWorkStation()
    - cancel    : advapi32.AbortSystemShutdownW(None) (for scheduled shutdown/restart)

Security guarantees:
    - No shell, CMD, PowerShell, or arbitrary LLM-generated commands.
    - No forced app termination (never sets force flags).
    - No silent privilege escalation (never calls runas / UAC).
    - Every power/session operation checks support/policy and requires explicit confirmation.
    - Honest reporting: distinguishes issuing/initiating a request from entering a state.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

import config
from core.windows.models import ActionRequest, ActionResult, ActionStatus

power_log = logging.getLogger("jarvis.actions")

# Win32 constants
_TOKEN_ADJUST_PRIVILEGES = 0x0020
_TOKEN_QUERY = 0x0008
_SE_PRIVILEGE_ENABLED = 0x00000002
_SE_SHUTDOWN_NAME = "SeShutdownPrivilege"
_SHTDN_REASON_MAJOR_OTHER = 0x00000000
_SHTDN_REASON_MINOR_OTHER = 0x00000000
_SHTDN_REASON_FLAG_PLANNED = 0x80000000

_ERROR_ACCESS_DENIED = 5
_ERROR_NOT_SUPPORTED = 50
_ERROR_SHUTDOWN_IN_PROGRESS = 1115
_ERROR_NO_SHUTDOWN_IN_PROGRESS = 1116
_ERROR_NOT_ALL_ASSIGNED = 1300
_ERROR_PRIVILEGE_NOT_HELD = 1314


class PowerOperation(Enum):
    """Allowlisted Windows power and session operations."""

    SHUTDOWN = "shutdown"
    RESTART = "restart"
    SLEEP = "sleep"
    HIBERNATE = "hibernate"
    LOCK = "lock"


@dataclass(frozen=True)
class OperationSpec:
    """User-facing prompts and metadata for a single power operation."""

    operation: PowerOperation
    command_name: str
    verb_phrase: str
    noun: str
    confirm_prompt: str
    retry_prompt: str
    before_message: str
    cancelled_message: str


POWER_SPECS: dict[PowerOperation, OperationSpec] = {
    PowerOperation.SHUTDOWN: OperationSpec(
        operation=PowerOperation.SHUTDOWN,
        command_name="shutdown_pc",
        verb_phrase="shut down your computer",
        noun="shutdown",
        confirm_prompt="Are you sure you want me to shut down your computer? Please say yes or no.",
        retry_prompt="I didn't catch a clear yes or no. Are you sure you want me to shut down your computer? Please say yes or no.",
        before_message="Shutting down your computer.",
        cancelled_message="Shutdown cancelled.",
    ),
    PowerOperation.RESTART: OperationSpec(
        operation=PowerOperation.RESTART,
        command_name="restart_pc",
        verb_phrase="restart your computer",
        noun="restart",
        confirm_prompt="Are you sure you want me to restart your computer? Please say yes or no.",
        retry_prompt="I didn't catch a clear yes or no. Are you sure you want me to restart your computer? Please say yes or no.",
        before_message="Restarting your computer.",
        cancelled_message="Restart cancelled.",
    ),
    PowerOperation.SLEEP: OperationSpec(
        operation=PowerOperation.SLEEP,
        command_name="sleep_pc",
        verb_phrase="put your computer to sleep",
        noun="sleep",
        confirm_prompt="Are you sure you want me to put your computer to sleep? Please say yes or no.",
        retry_prompt="I didn't catch a clear yes or no. Are you sure you want me to put your computer to sleep? Please say yes or no.",
        before_message="Putting your computer to sleep.",
        cancelled_message="Sleep cancelled.",
    ),
    PowerOperation.HIBERNATE: OperationSpec(
        operation=PowerOperation.HIBERNATE,
        command_name="hibernate_pc",
        verb_phrase="hibernate your computer",
        noun="hibernation",
        confirm_prompt="Are you sure you want me to hibernate your computer? Please say yes or no.",
        retry_prompt="I didn't catch a clear yes or no. Are you sure you want me to hibernate your computer? Please say yes or no.",
        before_message="Putting your computer into hibernation.",
        cancelled_message="Hibernation cancelled.",
    ),
    PowerOperation.LOCK: OperationSpec(
        operation=PowerOperation.LOCK,
        command_name="lock_screen",
        verb_phrase="lock your computer",
        noun="lock",
        confirm_prompt="Are you sure you want me to lock your computer? Please say yes or no.",
        retry_prompt="I didn't catch a clear yes or no. Are you sure you want me to lock your computer? Please say yes or no.",
        before_message="Locking your computer.",
        cancelled_message="Lock cancelled.",
    ),
}

COMMAND_TO_OPERATION: dict[str, PowerOperation] = {
    spec.command_name: op for op, spec in POWER_SPECS.items()
}


def resolve_power_operation(value: str | PowerOperation | None) -> PowerOperation | None:
    """Map a command name or operation string to a ``PowerOperation`` enum."""
    if isinstance(value, PowerOperation):
        return value
    if not isinstance(value, str):
        return None
    key = value.strip().lower()
    if key in COMMAND_TO_OPERATION:
        return COMMAND_TO_OPERATION[key]
    try:
        return PowerOperation(key)
    except ValueError:
        return None


def get_power_spec(value: str | PowerOperation | None) -> OperationSpec | None:
    """Return ``OperationSpec`` for an operation or command name, or None."""
    op = resolve_power_operation(value)
    return POWER_SPECS.get(op) if op is not None else None


@dataclass(frozen=True)
class PowerCapabilities:
    """Hardware and policy capabilities reported by Windows."""

    sleep_supported: bool
    hibernate_supported: bool
    hibernate_file_present: bool
    hibernate_enabled_policy: bool | None = None
    modern_standby: bool = False
    error: str = ""


class PowerApiError(Exception):
    """Structured error raised when a Win32 power API fails or is refused."""

    def __init__(self, message: str, winerror: int | None = None,
                 unsupported: bool = False, permission_denied: bool = False,
                 code: str = "") -> None:
        super().__init__(message)
        self.winerror = winerror
        self.unsupported = unsupported
        self.permission_denied = permission_denied
        self.code = code


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wt.DWORD), ("HighPart", ctypes.c_long)]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", wt.DWORD)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", wt.DWORD), ("Privileges", _LUID_AND_ATTRIBUTES * 1)]


class _BATTERY_REPORTING_SCALE(ctypes.Structure):
    _fields_ = [("Granularity", wt.DWORD), ("Capacity", wt.DWORD)]


class _SYSTEM_POWER_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("PowerButtonPresent", wt.BOOLEAN),
        ("SleepButtonPresent", wt.BOOLEAN),
        ("LidPresent", wt.BOOLEAN),
        ("SystemS1", wt.BOOLEAN),
        ("SystemS2", wt.BOOLEAN),
        ("SystemS3", wt.BOOLEAN),
        ("SystemS4", wt.BOOLEAN),
        ("SystemS5", wt.BOOLEAN),
        ("HiberFilePresent", wt.BOOLEAN),
        ("FullWake", wt.BOOLEAN),
        ("VideoDimPresent", wt.BOOLEAN),
        ("ApmPresent", wt.BOOLEAN),
        ("UpsPresent", wt.BOOLEAN),
        ("ThermalControl", wt.BOOLEAN),
        ("ProcessorThrottle", wt.BOOLEAN),
        ("ProcessorMinThrottle", ctypes.c_ubyte),
        ("ProcessorMaxThrottle", ctypes.c_ubyte),
        ("FastSystemS4", wt.BOOLEAN),
        ("Hiberboot", wt.BOOLEAN),
        ("WakeAlarmPresent", wt.BOOLEAN),
        ("AoAc", wt.BOOLEAN),
        ("DiskSpinDown", wt.BOOLEAN),
        ("HiberFileType", ctypes.c_ubyte),
        ("AoAcConnectivitySupported", wt.BOOLEAN),
        ("spare3", ctypes.c_ubyte * 6),
        ("SystemBatteriesPresent", wt.BOOLEAN),
        ("BatteriesAreShortTerm", wt.BOOLEAN),
        ("BatteryScale", _BATTERY_REPORTING_SCALE * 3),
        ("AcOnLineWake", ctypes.c_int),
        ("SoftLidWake", ctypes.c_int),
        ("RtcWake", ctypes.c_int),
        ("MinDeviceWakeState", ctypes.c_int),
        ("DefaultLowLatencyWake", ctypes.c_int),
    ]


def _format_win_error(code: int) -> str:
    if code <= 0:
        return "unknown Windows error"
    try:
        return ctypes.FormatError(code).strip() or f"Windows error {code}"
    except Exception:
        return f"Windows error {code}"


def _read_hibernate_policy() -> bool | None:
    """Read HKLM\\SYSTEM\\CurrentControlSet\\Control\\Power\\HibernateEnabled if accessible."""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Power",
            0,
            winreg.KEY_READ,
        ) as key:
            val, _ = winreg.QueryValueEx(key, "HibernateEnabled")
            return bool(val)
    except OSError:
        return None


def _read_sleep_policy() -> bool | None:
    """Read optional Windows policy preventing standby/sleep if configured."""
    if os.name != "nt":
        return None
    try:
        import winreg

        # Check Group Policy / Power setting if explicitly disabling standby (AC=0 means allowed).
        # Note: values vary across policies; only treat explicit HibernateEnabled=0 / known lockouts.
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Policies\Microsoft\Power\PowerSettings\abfc2519-3608-4c2a-94ea-171b0ed546ab",
            0,
            winreg.KEY_READ,
        ) as key:
            ac_val, _ = winreg.QueryValueEx(key, "ACSettingIndex")
            dc_val, _ = winreg.QueryValueEx(key, "DCSettingIndex")
            if ac_val == 0 and dc_val == 0:
                return False
    except OSError:
        return None
    return None


class _WinPowerBackend:
    """Direct ctypes wrapper around trusted Win32 power and session APIs."""

    @staticmethod
    def _ensure_windows() -> None:
        if os.name != "nt":
            raise PowerApiError(
                "Windows power controls are only available on Windows.",
                unsupported=True,
                code="non_windows",
            )

    def get_capabilities(self) -> PowerCapabilities:
        self._ensure_windows()
        powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
        powrprof.GetPwrCapabilities.argtypes = [ctypes.POINTER(_SYSTEM_POWER_CAPABILITIES)]
        powrprof.GetPwrCapabilities.restype = wt.BOOLEAN

        caps = _SYSTEM_POWER_CAPABILITIES()
        ctypes.set_last_error(0)
        ok = powrprof.GetPwrCapabilities(ctypes.byref(caps))
        if not ok:
            err = ctypes.get_last_error()
            return PowerCapabilities(
                sleep_supported=False,
                hibernate_supported=False,
                hibernate_file_present=False,
                hibernate_enabled_policy=None,
                error=f"Could not query Windows power capabilities: {_format_win_error(err)}",
            )
        sleep_supported = bool(
            caps.SystemS1 or caps.SystemS2 or caps.SystemS3 or caps.AoAc
        )
        return PowerCapabilities(
            sleep_supported=sleep_supported,
            hibernate_supported=bool(caps.SystemS4),
            hibernate_file_present=bool(caps.HiberFilePresent),
            hibernate_enabled_policy=_read_hibernate_policy(),
            modern_standby=bool(caps.AoAc),
        )

    def _enable_shutdown_privilege(self) -> None:
        """Enable SeShutdownPrivilege ONLY if already held by the current user token.

        Never elevates privileges and never triggers UAC.
        """
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        kernel32.GetCurrentProcess.restype = wt.HANDLE
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        kernel32.CloseHandle.restype = wt.BOOL

        advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
        advapi32.OpenProcessToken.restype = wt.BOOL
        advapi32.LookupPrivilegeValueW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.POINTER(_LUID)]
        advapi32.LookupPrivilegeValueW.restype = wt.BOOL
        advapi32.AdjustTokenPrivileges.argtypes = [
            wt.HANDLE, wt.BOOL, ctypes.POINTER(_TOKEN_PRIVILEGES),
            wt.DWORD, ctypes.c_void_p, ctypes.c_void_p,
        ]
        advapi32.AdjustTokenPrivileges.restype = wt.BOOL

        token = wt.HANDLE()
        ctypes.set_last_error(0)
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(),
            _TOKEN_ADJUST_PRIVILEGES | _TOKEN_QUERY,
            ctypes.byref(token),
        ):
            err = ctypes.get_last_error()
            raise PowerApiError(
                f"Permission denied opening process token: {_format_win_error(err)}",
                winerror=err,
                permission_denied=err in (_ERROR_ACCESS_DENIED, _ERROR_PRIVILEGE_NOT_HELD),
                code=f"winerror:{err}",
            )
        try:
            luid = _LUID()
            ctypes.set_last_error(0)
            if not advapi32.LookupPrivilegeValueW(None, _SE_SHUTDOWN_NAME, ctypes.byref(luid)):
                err = ctypes.get_last_error()
                raise PowerApiError(
                    f"Could not look up shutdown privilege: {_format_win_error(err)}",
                    winerror=err,
                    permission_denied=err in (_ERROR_ACCESS_DENIED, _ERROR_PRIVILEGE_NOT_HELD),
                    code=f"winerror:{err}",
                )
            tp = _TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = _SE_PRIVILEGE_ENABLED
            ctypes.set_last_error(0)
            ok = advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None)
            err = ctypes.get_last_error()
            if not ok or err == _ERROR_NOT_ALL_ASSIGNED:
                raise PowerApiError(
                    "Your Windows account does not have permission to shut down or restart this computer.",
                    winerror=err or _ERROR_PRIVILEGE_NOT_HELD,
                    permission_denied=True,
                    code=f"winerror:{err or _ERROR_PRIVILEGE_NOT_HELD}",
                )
        finally:
            kernel32.CloseHandle(token)

    def _initiate_shutdown(self, reboot: bool, delay_s: int, message: str) -> None:
        self._ensure_windows()
        self._enable_shutdown_privilege()
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.InitiateSystemShutdownExW.argtypes = [
            wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, wt.BOOL, wt.BOOL, wt.DWORD,
        ]
        advapi32.InitiateSystemShutdownExW.restype = wt.BOOL

        reason = (
            _SHTDN_REASON_MAJOR_OTHER
            | _SHTDN_REASON_MINOR_OTHER
            | _SHTDN_REASON_FLAG_PLANNED
        )
        delay = max(0, int(delay_s))
        op_name = "restart" if reboot else "shutdown"
        ctypes.set_last_error(0)
        # bForceAppsClosed=False preserves unsaved-work warnings and never force-closes apps.
        ok = advapi32.InitiateSystemShutdownExW(
            None,
            message,
            delay,
            False,
            bool(reboot),
            reason,
        )
        err = ctypes.get_last_error() if not ok else 0
        power_log.log(
            logging.INFO if ok else logging.ERROR,
            "POWER_API op=%s api=InitiateSystemShutdownExW ok=%s delay_s=%d force=False reboot=%s winerror=%d detail=%s",
            op_name,
            bool(ok),
            delay,
            bool(reboot),
            err,
            _format_win_error(err) if not ok else "initiated",
        )
        if not ok:
            if err == _ERROR_SHUTDOWN_IN_PROGRESS:
                raise PowerApiError(
                    "A shutdown or restart is already in progress.",
                    winerror=err,
                    code="shutdown_in_progress",
                )
            raise PowerApiError(
                f"Windows refused the {op_name} request (error {err}): "
                f"{_format_win_error(err)}",
                winerror=err,
                permission_denied=err in (_ERROR_ACCESS_DENIED, _ERROR_PRIVILEGE_NOT_HELD),
                code=f"winerror:{err}",
            )

    def shutdown(self, delay_s: int = 15) -> None:
        self._initiate_shutdown(
            reboot=False,
            delay_s=delay_s,
            message="JARVIS initiated a Windows shutdown at your confirmed request.",
        )

    def restart(self, delay_s: int = 15) -> None:
        self._initiate_shutdown(
            reboot=True,
            delay_s=delay_s,
            message="JARVIS initiated a Windows restart at your confirmed request.",
        )

    def abort_shutdown(self) -> None:
        self._ensure_windows()
        self._enable_shutdown_privilege()
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.AbortSystemShutdownW.argtypes = [wt.LPCWSTR]
        advapi32.AbortSystemShutdownW.restype = wt.BOOL

        ctypes.set_last_error(0)
        ok = advapi32.AbortSystemShutdownW(None)
        err = ctypes.get_last_error() if not ok else 0
        power_log.log(
            logging.INFO if ok else logging.WARNING,
            "POWER_API op=abort api=AbortSystemShutdownW ok=%s winerror=%d detail=%s",
            bool(ok),
            err,
            _format_win_error(err) if not ok else "aborted",
        )
        if not ok:
            if err == _ERROR_NO_SHUTDOWN_IN_PROGRESS:
                raise PowerApiError(
                    "There is no scheduled shutdown or restart to cancel.",
                    winerror=err,
                    code="no_shutdown_in_progress",
                )
            raise PowerApiError(
                f"Windows refused to cancel the shutdown (error {err}): {_format_win_error(err)}",
                winerror=err,
                permission_denied=err in (_ERROR_ACCESS_DENIED, _ERROR_PRIVILEGE_NOT_HELD),
                code=f"winerror:{err}",
            )

    def sleep(self) -> None:
        self._ensure_windows()
        policy = _read_sleep_policy()
        if policy is False:
            raise PowerApiError(
                "Sleep is disabled by Windows policy on this computer.",
                unsupported=True,
                code="sleep_policy_disabled",
            )
        powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
        powrprof.SetSuspendState.argtypes = [wt.BOOLEAN, wt.BOOLEAN, wt.BOOLEAN]
        powrprof.SetSuspendState.restype = wt.BOOLEAN
        ctypes.set_last_error(0)
        # Hibernate=False, bForce=False, bWakeupEventsDisabled=False
        ok = powrprof.SetSuspendState(False, False, False)
        if not ok:
            err = ctypes.get_last_error()
            power_log.error(
                "POWER_API op=sleep api=SetSuspendState ok=False winerror=%d detail=%s",
                err, _format_win_error(err),
            )
            raise PowerApiError(
                f"Windows refused to enter sleep (error {err}): {_format_win_error(err)}",
                winerror=err,
                unsupported=err == _ERROR_NOT_SUPPORTED,
                permission_denied=err in (_ERROR_ACCESS_DENIED, _ERROR_PRIVILEGE_NOT_HELD),
                code=f"winerror:{err}",
            )
        power_log.info("POWER_API op=sleep api=SetSuspendState ok=True winerror=0")

    def hibernate(self) -> None:
        self._ensure_windows()
        powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
        powrprof.SetSuspendState.argtypes = [wt.BOOLEAN, wt.BOOLEAN, wt.BOOLEAN]
        powrprof.SetSuspendState.restype = wt.BOOLEAN
        ctypes.set_last_error(0)
        # Hibernate=True, bForce=False, bWakeupEventsDisabled=False
        ok = powrprof.SetSuspendState(True, False, False)
        if not ok:
            err = ctypes.get_last_error()
            power_log.error(
                "POWER_API op=hibernate api=SetSuspendState ok=False winerror=%d detail=%s",
                err, _format_win_error(err),
            )
            raise PowerApiError(
                f"Windows refused to enter hibernation (error {err}): {_format_win_error(err)}",
                winerror=err,
                unsupported=err == _ERROR_NOT_SUPPORTED,
                permission_denied=err in (_ERROR_ACCESS_DENIED, _ERROR_PRIVILEGE_NOT_HELD),
                code=f"winerror:{err}",
            )
        power_log.info("POWER_API op=hibernate api=SetSuspendState ok=True winerror=0")

    def lock(self) -> None:
        self._ensure_windows()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.LockWorkStation.argtypes = []
        user32.LockWorkStation.restype = wt.BOOL
        ctypes.set_last_error(0)
        ok = user32.LockWorkStation()
        if not ok:
            err = ctypes.get_last_error()
            power_log.error(
                "POWER_API op=lock api=LockWorkStation ok=False winerror=%d detail=%s",
                err, _format_win_error(err),
            )
            raise PowerApiError(
                f"Windows refused to lock the workstation (error {err}): {_format_win_error(err)}",
                winerror=err,
                permission_denied=err in (_ERROR_ACCESS_DENIED, _ERROR_PRIVILEGE_NOT_HELD),
                code=f"winerror:{err}",
            )
        power_log.info("POWER_API op=lock api=LockWorkStation ok=True winerror=0")


class PowerController:
    """Secure, confirmation-gated facade for Windows power and session operations."""

    def __init__(self, backend=None, shutdown_delay_s: int | None = None) -> None:
        self._backend = backend or _WinPowerBackend()
        self.shutdown_delay_s = max(
            0,
            int(
                config.POWER_SHUTDOWN_DELAY_S
                if shutdown_delay_s is None
                else shutdown_delay_s
            ),
        )

    def check_support(self, operation: str | PowerOperation) -> tuple[bool, str, str]:
        """Check whether ``operation`` is supported and enabled on this computer.

        Returns ``(supported, user_message, failure_code)``.
        """
        op = resolve_power_operation(operation)
        if op is None:
            return False, f"Unsupported power operation: {operation}", "unsupported_operation"
        if op in (PowerOperation.LOCK, PowerOperation.SHUTDOWN, PowerOperation.RESTART):
            if self._backend is not None:
                return True, "", ""
            return False, "Power backend unavailable.", "backend_unavailable"
        try:
            caps = self._backend.get_capabilities()
        except PowerApiError as error:
            return False, str(error), error.code or "capabilities_error"
        except Exception as error:
            return False, f"Could not check Windows power capabilities: {error}", "capabilities_error"
        if caps.error:
            return False, caps.error, "capabilities_error"
        if op is PowerOperation.SLEEP:
            if not caps.sleep_supported:
                return False, "Sleep is not supported on this computer.", "sleep_unsupported"
            return True, "", ""
        if op is PowerOperation.HIBERNATE:
            if not caps.hibernate_supported:
                return (
                    False,
                    "Hibernation is not supported on this computer.",
                    "hibernate_unsupported",
                )
            if caps.hibernate_enabled_policy is False:
                return (
                    False,
                    "Hibernation is disabled by Windows settings or policy.",
                    "hibernate_policy_disabled",
                )
            if not caps.hibernate_file_present:
                return (
                    False,
                    "Hibernation is currently unavailable because the hibernation file is not enabled.",
                    "hibernate_file_missing",
                )
            return True, "", ""
        return False, f"Unsupported power operation: {operation}", "unsupported_operation"

    def request_operation(self, operation: str | PowerOperation,
                          confirmed: bool = False) -> ActionResult:
        """Validate support and enforce mandatory confirmation before executing."""
        op = resolve_power_operation(operation)
        if op is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.UNSUPPORTED,
                message=f"Unsupported power operation: {operation}",
                execution_method="win32_power_validation",
                failure_reason="unsupported_operation",
            )
        spec = POWER_SPECS[op]

        # Check hardware/policy availability early so we don't ask to confirm an unavailable op.
        supported, reason, code = self.check_support(op)
        if not supported:
            return ActionResult(
                ok=False,
                status=ActionStatus.UNSUPPORTED,
                message=reason,
                data={"power_operation": op.value, "command": spec.command_name},
                execution_method="win32_power_capabilities",
                failure_reason=code,
            )

        if not confirmed:
            return ActionResult(
                ok=False,
                status=ActionStatus.NEEDS_CONFIRMATION,
                requires_confirmation=True,
                pending_action=ActionRequest("power_action", {"operation": op.value}),
                message=spec.confirm_prompt,
                data={
                    "power_operation": op.value,
                    "command": spec.command_name,
                    "before_message": spec.before_message,
                    "cancelled_message": spec.cancelled_message,
                    "retry_prompt": spec.retry_prompt,
                },
                execution_method="power_confirmation_gate",
                failure_reason="needs_confirmation",
            )

        return self.execute_confirmed(op)

    def execute_confirmed(self, operation: str | PowerOperation) -> ActionResult:
        """Execute an already-confirmed power operation using trusted Win32 APIs."""
        op = resolve_power_operation(operation)
        if op is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.UNSUPPORTED,
                message=f"Unsupported power operation: {operation}",
                execution_method="win32_power_validation",
                failure_reason="unsupported_operation",
            )
        spec = POWER_SPECS[op]

        supported, reason, code = self.check_support(op)
        if not supported:
            return ActionResult(
                ok=False,
                status=ActionStatus.UNSUPPORTED,
                message=reason,
                data={"power_operation": op.value, "command": spec.command_name},
                execution_method="win32_power_capabilities",
                failure_reason=code,
            )

        method_map = {
            PowerOperation.LOCK: "win32_LockWorkStation",
            PowerOperation.SLEEP: "win32_SetSuspendState_suspend",
            PowerOperation.HIBERNATE: "win32_SetSuspendState_hibernate",
            PowerOperation.SHUTDOWN: "win32_InitiateSystemShutdownExW_shutdown",
            PowerOperation.RESTART: "win32_InitiateSystemShutdownExW_restart",
        }
        exec_method = method_map[op]

        try:
            if op is PowerOperation.LOCK:
                self._backend.lock()
                message = "Lock request was issued to Windows."
            elif op is PowerOperation.SLEEP:
                self._backend.sleep()
                message = "Sleep request was issued to Windows."
            elif op is PowerOperation.HIBERNATE:
                self._backend.hibernate()
                message = "Hibernation request was issued to Windows."
            elif op is PowerOperation.SHUTDOWN:
                self._backend.shutdown(self.shutdown_delay_s)
                if self.shutdown_delay_s > 0:
                    message = (
                        f"Windows shutdown has been initiated ({self.shutdown_delay_s} seconds). "
                        "Windows will ask you to save any unsaved work. Say cancel shutdown to abort."
                    )
                else:
                    message = (
                        "Windows shutdown has been initiated. "
                        "Windows will ask you to save any unsaved work."
                    )
            elif op is PowerOperation.RESTART:
                self._backend.restart(self.shutdown_delay_s)
                if self.shutdown_delay_s > 0:
                    message = (
                        f"Windows restart has been initiated ({self.shutdown_delay_s} seconds). "
                        "Windows will ask you to save any unsaved work. Say cancel shutdown to abort."
                    )
                else:
                    message = (
                        "Windows restart has been initiated. "
                        "Windows will ask you to save any unsaved work."
                    )
            else:
                return ActionResult(
                    ok=False,
                    status=ActionStatus.UNSUPPORTED,
                    message=f"Unsupported power operation: {op.value}",
                    execution_method=exec_method,
                    failure_reason="unsupported_operation",
                )
        except PowerApiError as error:
            status = ActionStatus.UNSUPPORTED if error.unsupported else ActionStatus.FAILED
            return ActionResult(
                ok=False,
                status=status,
                message=str(error),
                data={
                    "power_operation": op.value,
                    "command": spec.command_name,
                    "winerror": error.winerror,
                    "permission_denied": error.permission_denied,
                },
                execution_method=exec_method,
                failure_reason=error.code or ("permission_denied" if error.permission_denied else "api_error"),
            )
        except OSError as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not perform {spec.noun}: {error}",
                data={"power_operation": op.value, "command": spec.command_name},
                execution_method=exec_method,
                failure_reason=str(error),
            )
        except Exception as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not perform {spec.noun}: {error}",
                data={"power_operation": op.value, "command": spec.command_name},
                execution_method=exec_method,
                failure_reason=str(error),
            )

        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            # Issuing a Win32 request does NOT independently prove the power state was entered.
            verified=False,
            message=message,
            data={
                "power_operation": op.value,
                "command": spec.command_name,
                "initiated": True,
                "verified_state_change": False,
                "delay_s": self.shutdown_delay_s if op in (PowerOperation.SHUTDOWN, PowerOperation.RESTART) else 0,
            },
            execution_method=exec_method,
        )

    def cancel_scheduled_shutdown(self) -> ActionResult:
        """Abort a scheduled Windows shutdown or restart via AbortSystemShutdownW."""
        try:
            self._backend.abort_shutdown()
        except PowerApiError as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=str(error),
                data={"command": "cancel_shutdown", "winerror": error.winerror},
                execution_method="win32_AbortSystemShutdownW",
                failure_reason=error.code or "api_error",
            )
        except Exception as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not cancel shutdown: {error}",
                data={"command": "cancel_shutdown"},
                execution_method="win32_AbortSystemShutdownW",
                failure_reason=str(error),
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=False,
            message="Cancellation request for the scheduled shutdown or restart was issued.",
            data={"command": "cancel_shutdown", "initiated": True},
            execution_method="win32_AbortSystemShutdownW",
        )


# --- Safe natural-language guards and parser ---

_NEGATED_POWER_RE = re.compile(
    r"\b(?:don'?t|do\s+not|never|avoid|stop\s+yourself\s+from|no\s+don'?t)\b",
    re.IGNORECASE,
)

_QUESTION_POWER_RE = re.compile(
    r"^(?:should|would|could|can|may|will|do|did|does|is|are|was|were|what|why|when|how|where|if|suppose)\b",
    re.IGNORECASE,
)

_DEFERRED_POWER_RE = re.compile(
    r"\b(?:later|tomorrow|tonight|eventually|sometime|after\s+|when\s+i|in\s+(?:\d+|a|an|one|two|three|four|five|ten|fifteen|twenty|thirty)\s+(?:sec|second|seconds|min|minute|minutes|hour|hours|hr|hrs))\b",
    re.IGNORECASE,
)

_POWER_CANCEL_PHRASES = frozenset({
    "cancel shutdown",
    "cancel shut down",
    "abort shutdown",
    "abort shut down",
    "stop shutdown",
    "stop shut down",
    "cancel restart",
    "abort restart",
    "stop restart",
    "cancel reboot",
    "abort reboot",
    "cancel sleep",
    "cancel hibernate",
    "cancel hibernation",
    "cancel lock",
})

_POWER_CANCEL_RE = re.compile(
    r"(?:cancel|abort|stop) (?:(?:the|that|my|this|pending|scheduled) )*"
    r"(?:shut ?down|restart|reboot|power off|sleep|hibernat(?:e|ion)|lock)(?: now)?"
)


def is_power_cancel_phrase(cleaned: str) -> bool:
    return cleaned in _POWER_CANCEL_PHRASES or bool(_POWER_CANCEL_RE.fullmatch(cleaned))


_POWER_TOPIC_RE = re.compile(
    r"\b(?:shut\s?down|turn\s+off|switch\s+off|power\s+off|restart|reboot|sleep|hibernat(?:e|ion)|lock(?:\s+(?:the|my|this))?\s+(?:(?:windows\s+)?screen|computer|pc|laptop|windows|workstation|system|device|desktop|display|monitor))\b",
    re.IGNORECASE,
)


def is_dangerous_power_confusion(text: str) -> bool:
    """Return True if ``text`` mentions power ops in a negated, hypothetical, or deferred way."""
    if not isinstance(text, str):
        return False
    cleaned = re.sub(r"\s+", " ", text.strip().lower()).rstrip(".!?")
    cleaned = re.sub(r"^(?:(?:hey|hi|hello|ok|okay|yo)[\s,]+)?jarvis[\s,.:;-]+", "", cleaned).strip()
    if not _POWER_TOPIC_RE.search(cleaned):
        return False
    if is_power_cancel_phrase(cleaned):
        return False
    # Explicit polite commands like "can you / could you / would you shut down..." are checked
    # after stripping the polite prefix in parse_power_command, NOT treated as hypothetical here.
    without_polite = re.sub(
        r"^(?:please|can you|could you|would you|kindly)(?:[\s,]+please)?[\s,]+",
        "",
        cleaned,
    ).strip()
    if _NEGATED_POWER_RE.search(cleaned):
        return True
    if _DEFERRED_POWER_RE.search(cleaned):
        return True
    if _QUESTION_POWER_RE.search(without_polite):
        return True
    if re.search(r"\bwhat\s+happens\s+if\b", cleaned):
        return True
    return False


def parse_power_command(cleaned: str, raw_text: str | None = None) -> ActionRequest | None:
    """Parse normalized, lead-in-stripped text into a strict power ActionRequest.

    Rejects negated, hypothetical, interrogative, and deferred/scheduled phrases.
    """
    if not isinstance(cleaned, str) or not cleaned:
        return None

    # Handle explicit cancellation commands first (never initiates a power action).
    if is_power_cancel_phrase(cleaned):
        return ActionRequest("run_command", {"name": "cancel_shutdown"})

    if is_dangerous_power_confusion(raw_text if raw_text is not None else cleaned):
        return None
    if _NEGATED_POWER_RE.search(cleaned) or _DEFERRED_POWER_RE.search(cleaned):
        return None
    if _QUESTION_POWER_RE.search(cleaned):
        return None

    if re.fullmatch(
        r"lock(?: (?:the|my|this))? (?:(?:windows )?screen|computer|pc|laptop|windows|workstation|system|device|desktop|display|monitor)",
        cleaned,
    ):
        return ActionRequest("run_command", {"name": "lock_screen"})

    if re.fullmatch(
        r"(?:sleep|go to sleep|sleep(?: (?:the|my|this))? (?:pc|computer|laptop|system|device)|put(?: (?:the|my|this))? (?:pc|computer|laptop|system|device) to sleep)",
        cleaned,
    ):
        return ActionRequest("run_command", {"name": "sleep_pc"})

    if re.fullmatch(
        r"(?:hibernate|go into hibernation|hibernate(?: (?:the|my|this))? (?:pc|computer|laptop|system|device)|put(?: (?:the|my|this))? (?:pc|computer|laptop|system|device) (?:to|into) (?:hibernate|hibernation))",
        cleaned,
    ):
        return ActionRequest("run_command", {"name": "hibernate_pc"})

    if re.fullmatch(
        r"(?:restart|reboot)(?: (?:(?:the|my|this) )?(?:pc|computer|laptop|windows|system))?",
        cleaned,
    ):
        return ActionRequest("run_command", {"name": "restart_pc"})

    if re.fullmatch(
        r"(?:shut\s?down(?: (?:(?:the|my|this) )?(?:pc|computer|laptop|windows|system))?|(?:power|turn|switch) off(?: (?:the|my|this))? (?:pc|computer|laptop|windows|system)|(?:power|turn|switch|shut) (?:(?:the|my|this) )?(?:pc|computer|laptop|system) (?:off|down))",
        cleaned,
    ):
        return ActionRequest("run_command", {"name": "shutdown_pc"})

    return None
