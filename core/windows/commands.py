"""Restricted allowlist command execution (no shell, no elevation, no raw AI text)."""

import subprocess
from typing import Any

import config
from core.windows.models import ActionRequest, ActionResult, ActionStatus

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DISALLOWED_BINARIES = frozenset({"runas", "runas.exe", "sudo", "sudo.exe"})
_MAX_OUTPUT_CHARS = 240


class CommandRunner:
    """Executes only predefined allowlisted commands with strict argument checks."""

    def __init__(self, commands: dict[str, dict[str, Any]] | None = None,
                 timeout_s: float = config.WIN_COMMAND_TIMEOUT_S,
                 runner=None) -> None:
        self._commands = dict(commands if commands is not None else config.WIN_COMMANDS)
        self._timeout_s = max(1.0, float(timeout_s))
        self._runner = runner or self._default_run

    @staticmethod
    def _default_run(argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        return subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )

    def list_commands(self) -> list[str]:
        return sorted(self._commands.keys())

    def run(self, name: str, args: dict[str, Any] | None = None,
            confirmed: bool = False) -> ActionResult:
        if not isinstance(name, str) or not name.strip():
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="No command name was provided.",
                execution_method="validation",
                failure_reason="empty_command",
            )
        key = name.strip().lower()
        spec = self._commands.get(key)
        if spec is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Command '{name}' is not allowed.",
                data={"command": name},
                execution_method="allowlist_check",
                failure_reason="not_allowlisted",
            )

        allowed_args = spec.get("allowed_args") or {}
        supplied = args if isinstance(args, dict) else ({} if args is None else None)
        if supplied is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Command arguments must be a dictionary.",
                execution_method="validation",
                failure_reason="invalid_args_type",
            )
        unexpected = set(supplied.keys()) - set(allowed_args.keys())
        if unexpected:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=(f"Command '{key}' does not accept arguments: "
                         f"{', '.join(sorted(unexpected))}."),
                data={"command": key},
                execution_method="validation",
                failure_reason="unexpected_args",
            )
        for arg_name, allowed_values in allowed_args.items():
            if arg_name in supplied and supplied[arg_name] not in allowed_values:
                return ActionResult(
                    ok=False,
                    status=ActionStatus.FAILED,
                    message=f"Invalid value for argument '{arg_name}' in command '{key}'.",
                    data={"command": key},
                    execution_method="validation",
                    failure_reason=f"invalid_arg:{arg_name}",
                )

        if spec.get("power_managed", False):
            if spec.get("requires_confirmation", False) and not confirmed:
                return ActionResult(
                    ok=False,
                    status=ActionStatus.NEEDS_CONFIRMATION,
                    requires_confirmation=True,
                    pending_action=ActionRequest("run_command", {"name": key, "args": dict(supplied)}),
                    message=(f"Are you sure you want me to {spec.get('description', key).lower()}? "
                             "Please say yes or no."),
                    data={"command": key},
                    execution_method="power_confirmation_gate",
                    failure_reason="needs_confirmation",
                )
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Power command '{key}' must be executed via PowerController.",
                data={"command": key},
                execution_method="safety_guard",
                failure_reason="power_controller_required",
            )

        argv = [str(part) for part in spec.get("argv", ())]
        if not argv:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Command '{key}' has no configured executable.",
                execution_method="config_check",
                failure_reason="missing_argv",
            )
        if argv[0].lower() in _DISALLOWED_BINARIES:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Privilege escalation commands are not allowed.",
                execution_method="safety_guard",
                failure_reason="privilege_escalation_blocked",
            )

        description = spec.get("description", key)
        if spec.get("requires_confirmation", False) and not confirmed:
            return ActionResult(
                ok=False,
                status=ActionStatus.NEEDS_CONFIRMATION,
                requires_confirmation=True,
                pending_action=ActionRequest(
                    "run_command", {"name": key, "args": dict(supplied)}),
                message=(f"Are you sure you want to {description.lower()}? "
                         "Say yes to confirm, or no to cancel."),
                data={"command": key},
                execution_method="confirmation_guard",
                failure_reason="needs_confirmation",
            )

        timeout = float(spec.get("timeout_s", self._timeout_s))
        try:
            proc = self._runner(argv, timeout)
        except subprocess.TimeoutExpired:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Command '{key}' timed out after {timeout:.0f}s.",
                data={"command": key},
                execution_method="subprocess_allowlist",
                failure_reason="timeout",
            )
        except OSError as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not run command '{key}': {error}",
                data={"command": key},
                execution_method="subprocess_allowlist",
                failure_reason=str(error),
            )

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            detail = f": {err[:_MAX_OUTPUT_CHARS]}" if err else "."
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Command '{key}' failed (exit code {proc.returncode}){detail}",
                data={"command": key, "returncode": proc.returncode},
                execution_method="subprocess_allowlist",
                failure_reason=f"exit_code:{proc.returncode}",
            )

        if spec.get("capture_output", False):
            out = " ".join((proc.stdout or "").split())
            if len(out) > _MAX_OUTPUT_CHARS:
                out = out[:_MAX_OUTPUT_CHARS - 3] + "..."
            if out:
                return ActionResult(
                    ok=True,
                    status=ActionStatus.SUCCESS,
                    verified=True,
                    message=out,
                    data={"command": key, "output": out, "returncode": 0},
                    execution_method="subprocess_allowlist",
                )
            return ActionResult(
                ok=False,
                status=ActionStatus.PARTIAL,
                verified=False,
                message=f"Command '{key}' ran, but returned no output.",
                data={"command": key, "output": "", "returncode": 0},
                execution_method="subprocess_allowlist",
                failure_reason="empty_output",
            )

        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=f"Done: {description}.",
            data={"command": key, "returncode": 0},
            execution_method="subprocess_allowlist",
        )
