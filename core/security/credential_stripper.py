"""Automatic credential and secret redaction for logs, tool outputs, and prompts."""

from __future__ import annotations

import re

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # OpenAI / Anthropic / general sk-* keys
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_API_KEY]"),
    # Google API keys
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"), "[REDACTED_GOOGLE_KEY]"),
    # GitHub tokens
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    # AWS access keys
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    # Slack tokens
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{16,}\b"), "[REDACTED_SLACK_TOKEN]"),
    # Telegram bot tokens
    (re.compile(r"\b\d{8,12}:[A-Za-z0-9_\-]{30,40}\b"), "[REDACTED_TELEGRAM_TOKEN]"),
    # Bearer tokens
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9\-._~+/]+=*"), r"\1[REDACTED_TOKEN]"),
    # JWTs
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"), "[REDACTED_JWT]"),
    # key=value secrets
    (re.compile(r"(?i)\b(password|passwd|secret|api_key|apikey|access_token|auth_token)\s*([:=])\s*['\"]?([^\s'\",;]{4,})['\"]?"), r"\1\2[REDACTED]"),
)


def strip_credentials(text: str | None) -> str:
    """Redact known API keys, tokens, JWTs, and password assignments."""
    if not isinstance(text, str) or not text:
        return "" if text is None else str(text)
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out
