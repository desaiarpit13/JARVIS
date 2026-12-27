"""Security hardening package for JARVIS.

Provides prompt-injection scanning, SSRF URL protection, credential redaction,
taint tracking, and a tamper-evident hash-chained SQLite audit log.
"""

from core.security.audit import AuditLogger
from core.security.credential_stripper import strip_credentials
from core.security.injection_scanner import (
    ScanFinding,
    ThreatLevel,
    has_high_threat,
    scan_text,
)
from core.security.ssrf import is_safe_outbound_url, validate_outbound_url
from core.security.taint import TaintedText, check_untrusted_for_action

__all__ = [
    "AuditLogger",
    "ScanFinding",
    "TaintedText",
    "ThreatLevel",
    "check_untrusted_for_action",
    "has_high_threat",
    "is_safe_outbound_url",
    "scan_text",
    "strip_credentials",
    "validate_outbound_url",
]
