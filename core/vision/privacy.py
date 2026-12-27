"""Privacy redaction and safety classification helpers for Phase 7 vision."""

import re

_SENSITIVE_LABEL_WORDS = (
    "password", "passwd", "passcode", "secret", "api key", "apikey",
    "access token", "auth token", "bearer", "private key", "pin", "cvv",
    "card number", "ssn", "otp", "recovery code",
)

_RISKY_ACTION_RE = re.compile(
    r"\b("
    r"delete|remove|uninstall|format|reset|erase|wipe|destroy|"
    r"send|submit|post|publish|"
    r"pay|buy|purchase|checkout|order|subscribe|transfer|"
    r"allow|grant|trust|permit|disable|turn off|deactivate|"
    r"security|firewall|defender|permission|password|credential|"
    r"sign out|log out|logout|restart|reboot|shut down|shutdown|"
    r"overwrite|replace|apply changes|save changes"
    r")\b",
    re.IGNORECASE,
)

_SECRET_PATTERNS = (
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,})\b"),
    re.compile(r"\b(ghp_[A-Za-z0-9]{20,})\b"),
    re.compile(r"\b(AIza[A-Za-z0-9_\-]{20,})\b"),
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-+/=]{16,}"),
    re.compile(
        r"(?i)\b(password|passwd|api[_\s-]?key|access[_\s-]?token|secret|token)"
        r"(\s*[:=]\s*)([^\s,;]{4,})"
    ),
    re.compile(r"\b(?:\d[ -]*?){13,19}\b"),
)


def is_sensitive_element_name(name: str) -> bool:
    if not isinstance(name, str):
        return False
    lowered = name.lower()
    return any(word in lowered for word in _SENSITIVE_LABEL_WORDS)


def is_risky_action_label(label: str) -> bool:
    if not isinstance(label, str) or not label.strip():
        return True  # fail safe: unknown/unlabeled controls require confirmation
    return bool(_RISKY_ACTION_RE.search(label))


def redact_sensitive_text(text: str) -> tuple[str, int]:
    """Replace likely secrets/passwords/tokens/card numbers with [REDACTED]."""
    if not isinstance(text, str) or not text:
        return "", 0
    total = 0
    out = text

    for idx, pattern in enumerate(_SECRET_PATTERNS):
        if idx in (3, 4):
            def _repl_labeled(match) -> str:
                nonlocal total
                total += 1
                prefix = "".join(match.groups()[:-1])
                return f"{prefix}[REDACTED]"
            out = pattern.sub(_repl_labeled, out)
        else:
            def _repl(_match) -> str:
                nonlocal total
                total += 1
                return "[REDACTED]"
            out = pattern.sub(_repl, out)
    return out, total
