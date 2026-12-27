"""Lightweight taint tracking separating untrusted external content from user intent."""

from __future__ import annotations

from dataclasses import dataclass

from core.security.injection_scanner import ThreatLevel, has_high_threat, scan_text

_PRIVILEGED_ACTIONS = frozenset({
    "power_action",
    "run_command",
    "file_write",
    "notepad_save",
    "close_app",
})


@dataclass(frozen=True)
class TaintedText:
    text: str
    source: str  # e.g. "web_search", "http_get", "ocr", "rss", "pdf", "mcp"
    trusted: bool = False


def check_untrusted_for_action(data: TaintedText, action_name: str) -> tuple[bool, str]:
    """Ensure untrusted content cannot silently trigger privileged actions or injections."""
    if data.trusted:
        return True, ""
    findings = scan_text(data.text)
    if has_high_threat(findings, ThreatLevel.HIGH):
        rules = ", ".join(sorted({f.rule for f in findings}))
        return False, f"Blocked suspicious content from {data.source} ({rules})."
    if action_name in _PRIVILEGED_ACTIONS:
        return False, f"Untrusted content from {data.source} cannot authorize '{action_name}'."
    return True, ""
