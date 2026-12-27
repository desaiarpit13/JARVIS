"""Dedicated confirmation state machine for Windows power and session operations.

States:
    IDLE -> AWAITING_CONFIRMATION -> CONFIRMATION_LISTENING -> EXECUTING -> COMPLETED | ERROR
                                 \\-> CANCELLED
                                 \\-> TIMEOUT
                                 \\-> AWAITING_CONFIRMATION (single retry on unclear input)

Guarantees:
    - Only accepts confirmation after JARVIS finishes asking the question
      (``begin_listening`` has been called).
    - Confirmation is bound by a unique token to the exact pending operation.
    - Rejects silence, unclear speech, wrong-operation confirmations, and
      stale recordings captured before the confirmation question finished.
    - Rejects duplicate confirmations atomically (single-use token).
    - Expires pending operation on confirmation, cancellation, timeout, or error.
    - Allows at most one retry on uncertain speech, then cancels.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum

import config
from core.windows.power import POWER_SPECS, PowerOperation, resolve_power_operation


class ConfirmationState(Enum):
    IDLE = "IDLE"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    CONFIRMATION_LISTENING = "CONFIRMATION_LISTENING"
    EXECUTING = "EXECUTING"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    TIMEOUT = "TIMEOUT"
    ERROR = "ERROR"


class ConfirmationVerdict(Enum):
    AFFIRMATIVE = "AFFIRMATIVE"
    NEGATIVE = "NEGATIVE"
    UNCLEAR = "UNCLEAR"
    SILENCE = "SILENCE"


@dataclass(frozen=True)
class PendingPowerOperation:
    token: str
    operation: PowerOperation
    prompt: str
    retry_prompt: str
    before_message: str
    cancelled_message: str
    timeout_s: float
    created_at: float
    question_finished_at: float = 0.0
    expires_at: float = 0.0
    attempts: int = 0
    consumed: bool = False


@dataclass(frozen=True)
class ConfirmationDecision:
    state: ConfirmationState
    outcome: str  # "execute", "cancel", "retry", "timeout", "reject"
    pending: PendingPowerOperation | None = None
    verdict: ConfirmationVerdict | None = None
    message: str = ""
    reason: str = ""


_AFFIRMATIVE_CORE = frozenset({
    "yes",
    "yeah",
    "yep",
    "yup",
    "confirm",
    "confirmed",
    "affirmative",
    "proceed",
    "go ahead",
    "do it",
    "yes please",
    "yes sir",
    "yes definitely",
    "yes of course",
    "yes go",
    "yes proceed",
    "yes confirm",
    "yes confirmed",
    "yes go ahead",
    "yes do it",
    "yes sure",
    "yeah please",
    "yeah sure",
    "yeah sir",
    "yeah proceed",
    "yeah do it",
    "yeah go ahead",
    "yep do it",
    "yup do it",
    "sure",
    "sure proceed",
    "sure do it",
    "sure go ahead",
    "please proceed",
    "please confirm",
    "i confirm",
})

_NEGATIVE_CORE = frozenset({
    "no",
    "nope",
    "nah",
    "cancel",
    "cancel it",
    "cancel that",
    "abort",
    "stop",
    "never mind",
    "nevermind",
    "don't",
    "dont",
    "do not",
    "don't do it",
    "do not do it",
    "don't proceed",
    "do not proceed",
    "no thanks",
    "no thank you",
    "no cancel",
    "no stop",
    "no don't",
    "no dont",
    "no do not",
    "no don't do it",
    "not now",
    "skip",
    "skip it",
    "negative",
})

_OP_KEYWORDS: dict[PowerOperation, tuple[str, ...]] = {
    PowerOperation.SHUTDOWN: ("shut down", "shutdown", "turn off", "power off"),
    PowerOperation.RESTART: ("restart", "reboot"),
    PowerOperation.SLEEP: ("sleep",),
    PowerOperation.HIBERNATE: ("hibernate", "hibernation"),
    PowerOperation.LOCK: ("lock",),
}

_NEGATION_TOKENS_RE = re.compile(
    r"\b(?:no|nope|nah|not|don'?t|do\s+not|never|cancel|abort|stop|wait|hold\s+on|maybe|later|negative)\b",
    re.IGNORECASE,
)


def _normalize_reply(text: str) -> str:
    cleaned = re.sub(r"[,;:]+", " ", text.strip().lower())
    cleaned = re.sub(r"[.!?\u2026]+$", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Strip trailing polite address like "yes, jarvis" or "no please".
    cleaned = re.sub(r"\s+jarvis$", "", cleaned).strip()
    return cleaned


def _mentioned_operations(cleaned: str) -> set[PowerOperation]:
    found: set[PowerOperation] = set()
    # Allow split verb forms like "shut it down", "turn it off", "power it off".
    compact = re.sub(
        r"\b(shut|turn|power)\s+(?:it|the\s+(?:pc|computer|laptop|system)|my\s+(?:pc|computer|laptop|system))\s+(down|off)\b",
        r"\1 \2",
        cleaned,
    )
    for op, phrases in _OP_KEYWORDS.items():
        for phrase in phrases:
            if re.search(rf"\b{re.escape(phrase)}\b", cleaned) or re.search(
                rf"\b{re.escape(phrase)}\b", compact
            ):
                found.add(op)
                break
    return found


def classify_confirmation_response(
    text: str | None,
    pending_operation: PowerOperation | None = None,
) -> ConfirmationVerdict:
    """Strictly classify a spoken response to an active power confirmation question.

    Rules:
        - Empty/whitespace -> SILENCE.
        - Any explicit denial or negated command -> NEGATIVE.
        - Any mention of a DIFFERENT operation than ``pending_operation`` -> UNCLEAR
          (unless explicitly negative, which cancels immediately).
        - Only clear affirmative phrases (or affirmative + exact matching operation) -> AFFIRMATIVE.
        - Questions, filler ("ok", "um", "maybe"), wake words, or original commands -> UNCLEAR.
    """
    if not isinstance(text, str):
        return ConfirmationVerdict.SILENCE
    raw = text.strip()
    if not raw:
        return ConfirmationVerdict.SILENCE
    if "?" in raw:
        return ConfirmationVerdict.UNCLEAR

    cleaned = _normalize_reply(raw)
    if not cleaned:
        return ConfirmationVerdict.SILENCE

    # Always prioritize immediate rejection / cancellation.
    if cleaned in _NEGATIVE_CORE:
        return ConfirmationVerdict.NEGATIVE
    mentioned = _mentioned_operations(cleaned)
    if cleaned.startswith(("no ", "nope ", "cancel ", "abort ", "stop ", "don't ", "dont ", "do not ", "never ")):
        return ConfirmationVerdict.NEGATIVE

    # Reject any utterance containing negation/hesitation words before affirmative checks.
    if _NEGATION_TOKENS_RE.search(cleaned):
        return ConfirmationVerdict.UNCLEAR

    # Strip leading "please" for affirmative check ("please confirm", "please go ahead").
    # Exact core match (no operation words mixed in).
    if cleaned in _AFFIRMATIVE_CORE and not mentioned:
        return ConfirmationVerdict.AFFIRMATIVE

    # Operation-qualified affirmative: e.g. "yes, shut down", "confirm restart", "yes lock it".
    if pending_operation is not None and mentioned == {pending_operation}:
        m = re.fullmatch(
            r"(?:yes|yeah|yep|yup|confirm|confirmed|proceed|go ahead|sure|please)(?:\s+please)?\s+(.+)",
            cleaned,
        )
        if m:
            tail = m.group(1).strip()
            # Ensure the remainder is strictly the matching op (optional "my/the computer/pc/screen/system/it").
            tail_words = re.sub(
                r"\b(?:the|my|this|computer|pc|laptop|system|windows|screen|workstation|it|now|please|sir|to|into)\b",
                " ",
                tail,
            )
            tail_words = re.sub(r"\s+", " ", tail_words).strip()
            valid_op_tokens = set(_OP_KEYWORDS[pending_operation])
            if tail_words in valid_op_tokens or any(
                tail_words == kw for kw in valid_op_tokens
            ):
                return ConfirmationVerdict.AFFIRMATIVE
            # Also match split forms like "yes, shut it down" -> "shut down" after pronoun strip above.
            if pending_operation is PowerOperation.SHUTDOWN and tail_words in ("shut down", "turn off", "power off"):
                return ConfirmationVerdict.AFFIRMATIVE

    # Anything else (original command, wrong wake word, different op, filler, garbled STT) is UNCLEAR.
    return ConfirmationVerdict.UNCLEAR


class PowerConfirmationMachine:
    """Thread-safe confirmation state machine for hands-free power operations."""

    def __init__(self, timeout_s: float | None = None,
                 max_retries: int | None = None) -> None:
        self._lock = threading.Lock()
        self._state = ConfirmationState.IDLE
        self._pending: PendingPowerOperation | None = None
        self._timeout_s = float(
            config.POWER_CONFIRM_TIMEOUT_S if timeout_s is None else timeout_s
        )
        self._max_retries = max(
            0,
            int(
                config.POWER_CONFIRM_MAX_RETRIES
                if max_retries is None
                else max_retries
            ),
        )

    @property
    def state(self) -> ConfirmationState:
        with self._lock:
            return self._state

    @property
    def pending(self) -> PendingPowerOperation | None:
        with self._lock:
            return self._pending

    @property
    def is_pending(self) -> bool:
        with self._lock:
            return self._pending is not None and self._state in (
                ConfirmationState.AWAITING_CONFIRMATION,
                ConfirmationState.CONFIRMATION_LISTENING,
                ConfirmationState.EXECUTING,
            )

    def begin(self, operation: str | PowerOperation,
              timeout_s: float | None = None,
              now: float | None = None) -> PendingPowerOperation:
        """Start a new confirmation flow bound to ``operation``."""
        op = resolve_power_operation(operation)
        if op is None:
            raise ValueError(f"Unsupported power operation: {operation!r}")
        spec = POWER_SPECS[op]
        ts = time.monotonic() if now is None else float(now)
        dur = self._timeout_s if timeout_s is None else max(1.0, float(timeout_s))
        pending = PendingPowerOperation(
            token=uuid.uuid4().hex,
            operation=op,
            prompt=spec.confirm_prompt,
            retry_prompt=spec.retry_prompt,
            before_message=spec.before_message,
            cancelled_message=spec.cancelled_message,
            timeout_s=dur,
            created_at=ts,
            question_finished_at=0.0,
            expires_at=ts + dur,
            attempts=0,
            consumed=False,
        )
        with self._lock:
            self._pending = pending
            self._state = ConfirmationState.AWAITING_CONFIRMATION
            return pending

    def begin_listening(self, token: str,
                        now: float | None = None) -> PendingPowerOperation | None:
        """Transition AWAITING_CONFIRMATION -> CONFIRMATION_LISTENING after TTS completes."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if (self._pending is None
                    or self._pending.token != token
                    or self._pending.consumed
                    or self._state is not ConfirmationState.AWAITING_CONFIRMATION):
                return None
            updated = PendingPowerOperation(
                token=self._pending.token,
                operation=self._pending.operation,
                prompt=self._pending.prompt,
                retry_prompt=self._pending.retry_prompt,
                before_message=self._pending.before_message,
                cancelled_message=self._pending.cancelled_message,
                timeout_s=self._pending.timeout_s,
                created_at=self._pending.created_at,
                question_finished_at=ts,
                expires_at=ts + self._pending.timeout_s,
                attempts=self._pending.attempts,
                consumed=False,
            )
            self._pending = updated
            self._state = ConfirmationState.CONFIRMATION_LISTENING
            return updated

    def submit_response(
        self,
        token: str,
        text: str | None,
        capture_started_at: float | None = None,
        now: float | None = None,
    ) -> ConfirmationDecision:
        """Evaluate a response against the active confirmation session."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            pending = self._pending
            if pending is None or pending.token != token:
                return ConfirmationDecision(
                    state=self._state,
                    outcome="reject",
                    reason="token_mismatch",
                )
            if pending.consumed:
                return ConfirmationDecision(
                    state=self._state,
                    outcome="reject",
                    reason="already_consumed",
                )
            if self._state is not ConfirmationState.CONFIRMATION_LISTENING:
                return ConfirmationDecision(
                    state=self._state,
                    outcome="reject",
                    reason="not_listening",
                )

            # Reject stale recordings / original command audio captured before TTS finished.
            if (capture_started_at is not None
                    and pending.question_finished_at > 0.0
                    and capture_started_at < pending.question_finished_at):
                return ConfirmationDecision(
                    state=self._state,
                    outcome="reject",
                    pending=pending,
                    reason="stale_recording",
                )

            # Measure expiry from when the user started responding (if valid), else now.
            check_time = capture_started_at if capture_started_at is not None else ts
            if pending.expires_at > 0.0 and check_time > pending.expires_at:
                self._state = ConfirmationState.TIMEOUT
                self._pending = None
                return ConfirmationDecision(
                    state=ConfirmationState.TIMEOUT,
                    outcome="timeout",
                    pending=pending,
                    verdict=ConfirmationVerdict.SILENCE,
                    message=f"Confirmation timed out. {pending.cancelled_message}",
                    reason="expired",
                )

            verdict = classify_confirmation_response(text, pending_operation=pending.operation)

            if verdict is ConfirmationVerdict.AFFIRMATIVE:
                consumed = PendingPowerOperation(
                    token=pending.token,
                    operation=pending.operation,
                    prompt=pending.prompt,
                    retry_prompt=pending.retry_prompt,
                    before_message=pending.before_message,
                    cancelled_message=pending.cancelled_message,
                    timeout_s=pending.timeout_s,
                    created_at=pending.created_at,
                    question_finished_at=pending.question_finished_at,
                    expires_at=pending.expires_at,
                    attempts=pending.attempts + 1,
                    consumed=True,
                )
                self._pending = consumed
                self._state = ConfirmationState.EXECUTING
                return ConfirmationDecision(
                    state=ConfirmationState.EXECUTING,
                    outcome="execute",
                    pending=consumed,
                    verdict=verdict,
                    message=consumed.before_message,
                    reason="confirmed",
                )

            if verdict is ConfirmationVerdict.NEGATIVE:
                self._state = ConfirmationState.CANCELLED
                self._pending = None
                return ConfirmationDecision(
                    state=ConfirmationState.CANCELLED,
                    outcome="cancel",
                    pending=pending,
                    verdict=verdict,
                    message=pending.cancelled_message,
                    reason="user_cancelled",
                )

            # SILENCE or UNCLEAR: allow at most max_retries retry, then cancel.
            if pending.attempts < self._max_retries:
                retried = PendingPowerOperation(
                    token=pending.token,
                    operation=pending.operation,
                    prompt=pending.prompt,
                    retry_prompt=pending.retry_prompt,
                    before_message=pending.before_message,
                    cancelled_message=pending.cancelled_message,
                    timeout_s=pending.timeout_s,
                    created_at=pending.created_at,
                    question_finished_at=0.0,
                    expires_at=ts + pending.timeout_s,
                    attempts=pending.attempts + 1,
                    consumed=False,
                )
                self._pending = retried
                self._state = ConfirmationState.AWAITING_CONFIRMATION
                return ConfirmationDecision(
                    state=ConfirmationState.AWAITING_CONFIRMATION,
                    outcome="retry",
                    pending=retried,
                    verdict=verdict,
                    message=retried.retry_prompt,
                    reason="unclear_retry" if verdict is ConfirmationVerdict.UNCLEAR else "silence_retry",
                )

            self._state = ConfirmationState.CANCELLED
            self._pending = None
            return ConfirmationDecision(
                state=ConfirmationState.CANCELLED,
                outcome="cancel",
                pending=pending,
                verdict=verdict,
                message=pending.cancelled_message,
                reason="unclear_exhausted" if verdict is ConfirmationVerdict.UNCLEAR else "silence_exhausted",
            )

    def mark_timeout(self, token: str | None = None) -> ConfirmationDecision:
        with self._lock:
            pending = self._pending
            if pending is None or (token is not None and pending.token != token):
                return ConfirmationDecision(state=self._state, outcome="reject", reason="no_pending")
            if self._state not in (
                ConfirmationState.AWAITING_CONFIRMATION,
                ConfirmationState.CONFIRMATION_LISTENING,
            ):
                return ConfirmationDecision(state=self._state, outcome="reject", reason="not_pending")
            self._state = ConfirmationState.TIMEOUT
            self._pending = None
            return ConfirmationDecision(
                state=ConfirmationState.TIMEOUT,
                outcome="timeout",
                pending=pending,
                verdict=ConfirmationVerdict.SILENCE,
                message=f"Confirmation timed out. {pending.cancelled_message}",
                reason="timeout",
            )

    def cancel(self, token: str | None = None) -> ConfirmationDecision:
        with self._lock:
            pending = self._pending
            if pending is None or (token is not None and pending.token != token):
                return ConfirmationDecision(state=self._state, outcome="reject", reason="no_pending")
            if self._state not in (
                ConfirmationState.AWAITING_CONFIRMATION,
                ConfirmationState.CONFIRMATION_LISTENING,
            ):
                return ConfirmationDecision(state=self._state, outcome="reject", reason="not_cancellable")
            self._state = ConfirmationState.CANCELLED
            self._pending = None
            return ConfirmationDecision(
                state=ConfirmationState.CANCELLED,
                outcome="cancel",
                pending=pending,
                verdict=ConfirmationVerdict.NEGATIVE,
                message=pending.cancelled_message,
                reason="cancelled",
            )

    def mark_completed(self, token: str) -> bool:
        with self._lock:
            if (self._pending is None
                    or self._pending.token != token
                    or self._state is not ConfirmationState.EXECUTING):
                return False
            self._state = ConfirmationState.COMPLETED
            self._pending = None
            return True

    def mark_error(self, token: str | None = None) -> ConfirmationDecision:
        with self._lock:
            pending = self._pending
            if pending is None or (token is not None and pending.token != token):
                return ConfirmationDecision(state=self._state, outcome="reject", reason="no_pending")
            self._state = ConfirmationState.ERROR
            self._pending = None
            return ConfirmationDecision(
                state=ConfirmationState.ERROR,
                outcome="cancel",
                pending=pending,
                message=pending.cancelled_message,
                reason="error",
            )

    def reset(self) -> None:
        """Reset to IDLE (typically after handling a terminal state)."""
        with self._lock:
            self._state = ConfirmationState.IDLE
            self._pending = None
