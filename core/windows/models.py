"""Shared strict execution types for Phase 6 Windows control."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class WindowsControlError(Exception):
    """A safe, user-readable Windows control error."""


class ActionStatus(Enum):
    """Deterministic outcome classification (Request -> Plan -> Validate -> Execute -> Verify -> Report)."""

    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    PARTIAL = "PARTIAL"
    UNSUPPORTED = "UNSUPPORTED"
    NEEDS_CONFIRMATION = "NEEDS_CONFIRMATION"
    NEEDS_USER_INTERACTION = "NEEDS_USER_INTERACTION"


@dataclass(frozen=True)
class TaskStep:
    """Outcome record for a single step in a multi-step application task."""

    name: str
    status: ActionStatus
    detail: str = ""


@dataclass(frozen=True)
class ActionRequest:
    """Validated structured request routed to a deterministic Python handler."""

    action: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ActionResult:
    """Verified outcome of executing a Windows control action."""

    ok: bool
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False
    pending_action: ActionRequest | None = None
    status: ActionStatus | None = None
    verified: bool = False
    execution_method: str = ""
    failure_reason: str = ""
    duration_ms: float = 0.0

    def __post_init__(self) -> None:
        if self.status is None:
            if self.requires_confirmation:
                inferred = ActionStatus.NEEDS_CONFIRMATION
            elif self.ok:
                inferred = ActionStatus.SUCCESS
            else:
                inferred = ActionStatus.FAILED
            object.__setattr__(self, "status", inferred)
