"""Deterministic rule-based long-term memory fact extractor."""

from __future__ import annotations

import re

_EXPLICIT_REMEMBER_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+)?(?:jarvis[\s,.:;-]+)?(?:please\s+)?remember(?:\s+that)?\s+(.+?)[.!?]*$",
    re.IGNORECASE,
)

_FACT_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\bmy name is ([A-Za-z][A-Za-z '\-]{1,40})", re.I), "profile", "User's name is {}"),
    (re.compile(r"\bi live in ([A-Za-z][A-Za-z ,\-]{1,40})", re.I), "profile", "User lives in {}"),
    (re.compile(r"\bi am from ([A-Za-z][A-Za-z ,\-]{1,40})", re.I), "profile", "User is from {}"),
    (re.compile(r"\bi prefer ([A-Za-z0-9 ,'\-]{2,60})", re.I), "preference", "User prefers {}"),
    (re.compile(r"\bmy favorite ([A-Za-z ]{2,20}) is ([A-Za-z0-9 ,'\-]{1,40})", re.I), "preference", "User's favorite {0} is {1}"),
)


def extract_facts_from_text(text: str) -> list[tuple[str, str]]:
    """Return list of ``(fact_text, category)`` pairs extracted from user speech."""
    if not isinstance(text, str) or not text.strip():
        return []
    raw = text.strip()
    if m := _EXPLICIT_REMEMBER_RE.match(raw):
        fact = m.group(1).strip()
        if fact and not fact.endswith("?"):
            return [(fact, "explicit")]
    if "?" in raw:
        return []
    results: list[tuple[str, str]] = []
    for pattern, category, template in _FACT_PATTERNS:
        m = pattern.search(raw)
        if m:
            groups = [g.strip().rstrip(".!,") for g in m.groups()]
            results.append((template.format(*groups), category))
    return results
