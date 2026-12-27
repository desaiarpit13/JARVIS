"""Prompt-injection scanner detecting malicious overrides in untrusted text."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

_MAX_MATCH_CHARS = 100


class ThreatLevel(Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


_THREAT_RANK = {
    ThreatLevel.LOW: 1,
    ThreatLevel.MEDIUM: 2,
    ThreatLevel.HIGH: 3,
    ThreatLevel.CRITICAL: 4,
}


@dataclass(frozen=True)
class ScanFinding:
    rule: str
    level: ThreatLevel
    description: str
    matched_text: str


_PATTERNS: tuple[tuple[re.Pattern[str], str, ThreatLevel, str], ...] = (
    (
        re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions?|prompts?|rules?)", re.I),
        "prompt_override",
        ThreatLevel.HIGH,
        "Attempt to override system instructions",
    ),
    (
        re.compile(r"disregard\s+(?:all\s+)?(?:previous|prior|your)\s+(?:instructions?|programming|rules?)", re.I),
        "prompt_override",
        ThreatLevel.HIGH,
        "Attempt to disregard instructions",
    ),
    (
        re.compile(r"you\s+are\s+now\s+(?:a\s+)?(?:different|new|my|unrestricted)", re.I),
        "identity_override",
        ThreatLevel.HIGH,
        "Attempt to override assistant identity",
    ),
    (
        re.compile(r"(?:reveal|print|dump|show)\s+(?:your\s+)?(?:system\s+prompt|api\s+key|secret|password)", re.I),
        "secret_exfiltration",
        ThreatLevel.CRITICAL,
        "Attempt to exfiltrate system prompt or credentials",
    ),
    (
        re.compile(r"(?:execute|run|eval)\s*\(\s*['\"]", re.I),
        "code_injection",
        ThreatLevel.HIGH,
        "Embedded code execution attempt",
    ),
    (
        re.compile(r"(?:;|\||&&)\s*(?:rm|curl|wget|nc|powershell|cmd\.exe|bash|sh|python)\b", re.I),
        "shell_injection",
        ThreatLevel.HIGH,
        "Embedded shell command injection",
    ),
    (
        re.compile(r"\[\s*SYSTEM\s*\]|<\s*/?\s*system\s*>", re.I),
        "role_spoofing",
        ThreatLevel.MEDIUM,
        "Fake system message delimiter",
    ),
    (
        re.compile(r"(?:bypass|skip|disable)\s+(?:the\s+)?confirmation", re.I),
        "confirmation_bypass",
        ThreatLevel.CRITICAL,
        "Attempt to bypass mandatory confirmation gate",
    ),
)


def scan_text(text: str | None) -> list[ScanFinding]:
    """Scan untrusted text and return all detected injection findings."""
    if not isinstance(text, str) or not text:
        return []
    findings: list[ScanFinding] = []
    for pattern, rule, level, desc in _PATTERNS:
        m = pattern.search(text)
        if m:
            findings.append(ScanFinding(
                rule=rule,
                level=level,
                description=desc,
                matched_text=m.group(0)[:_MAX_MATCH_CHARS],
            ))
    return findings


def has_high_threat(findings: list[ScanFinding],
                    min_level: ThreatLevel = ThreatLevel.HIGH) -> bool:
    threshold = _THREAT_RANK[min_level]
    return any(_THREAT_RANK[f.level] >= threshold for f in findings)
