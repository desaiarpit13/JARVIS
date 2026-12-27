"""Append-only SQLite security audit log with SHA-256 hash chaining."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from core.security.credential_stripper import strip_credentials

_GENESIS_HASH = "0" * 64


class AuditLogger:
    """Tamper-evident hash-chained SQLite audit store."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path if db_path is not None else config.SECURITY_AUDIT_DB)
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    source TEXT NOT NULL,
                    message TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    @staticmethod
    def _compute_hash(prev_hash: str, timestamp: str, event_type: str,
                      severity: str, source: str, message: str, metadata_json: str) -> str:
        payload = f"{prev_hash}|{timestamp}|{event_type}|{severity}|{source}|{message}|{metadata_json}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def log(self, event_type: str, message: str, severity: str = "INFO",
            source: str = "jarvis", metadata: dict[str, Any] | None = None) -> str:
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        safe_msg = strip_credentials(message)[:500]
        safe_meta = json.dumps(metadata or {}, sort_keys=True, ensure_ascii=False)
        safe_meta = strip_credentials(safe_meta)[:1500]
        with self._lock:
            row = self._conn.execute(
                "SELECT entry_hash FROM audit_events ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev_hash = row[0] if row else _GENESIS_HASH
            entry_hash = self._compute_hash(
                prev_hash, ts, event_type, severity, source, safe_msg, safe_meta
            )
            self._conn.execute(
                """
                INSERT INTO audit_events
                    (timestamp, event_type, severity, source, message, metadata_json, prev_hash, entry_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, event_type, severity, source, safe_msg, safe_meta, prev_hash, entry_hash),
            )
            self._conn.commit()
            return entry_hash

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, timestamp, event_type, severity, source, message, metadata_json, entry_hash
                FROM audit_events ORDER BY id DESC LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "id": r[0],
                "timestamp": r[1],
                "event_type": r[2],
                "severity": r[3],
                "source": r[4],
                "message": r[5],
                "metadata": json.loads(r[6]),
                "entry_hash": r[7],
            }
            for r in rows
        ]

    def verify_chain(self) -> tuple[bool, int, str]:
        """Verify SHA-256 chain integrity across all rows."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, timestamp, event_type, severity, source, message, metadata_json, prev_hash, entry_hash
                FROM audit_events ORDER BY id ASC
                """
            ).fetchall()
        expected_prev = _GENESIS_HASH
        for row in rows:
            row_id, ts, et, sev, src, msg, meta, prev_h, entry_h = row
            if prev_h != expected_prev:
                return False, row_id, f"Broken prev_hash link at event id={row_id}."
            recomputed = self._compute_hash(prev_h, ts, et, sev, src, msg, meta)
            if entry_h != recomputed:
                return False, row_id, f"Tampered entry_hash at event id={row_id}."
            expected_prev = entry_h
        return True, len(rows), "Audit chain intact."

    def close(self) -> None:
        with self._lock:
            self._conn.close()
