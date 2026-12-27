"""Local record of every task: what was heard, what ran, and what really happened.

Stored in SQLite on this PC only. Secrets are redacted before anything is written, typed
text is reduced to its length, and old tasks are pruned.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from core.memory.fact_store import contains_secret
from core.security.credential_stripper import strip_credentials

_SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    request TEXT NOT NULL,
    heard TEXT NOT NULL,
    origin TEXT NOT NULL,
    action TEXT NOT NULL,
    args_json TEXT NOT NULL,
    status TEXT NOT NULL,
    verified INTEGER NOT NULL,
    output TEXT NOT NULL,
    failure_reason TEXT NOT NULL,
    method TEXT NOT NULL,
    duration_ms REAL NOT NULL,
    steps_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_traces_status ON traces(status);
"""
_COLUMNS = ("id", "started_at", "request", "heard", "origin", "action", "args_json", "status",
            "verified", "output", "failure_reason", "method", "duration_ms", "steps_json")
_PRIVATE_TEXT = ("text",)       # what the user typed or dictated is not needed to debug


def redact_request(request: str, params: dict[str, Any]) -> str:
    """The request without dictated text or anything about a password."""
    if contains_secret(request or ""):
        return "[mentions a password or other secret]"
    for step in [params, *[s.get("params") or {} for s in params.get("steps") or [] if isinstance(s, dict)]]:
        text = step.get("text")
        if isinstance(text, str) and text.strip():
            request = re.sub(re.escape(text.strip()), f"<{len(text)} characters>", request, flags=re.IGNORECASE)
    return request


def _safe(value: Any) -> Any:
    if isinstance(value, str):
        return strip_credentials(value)[:300]
    if isinstance(value, dict):
        return {k: (f"<{len(v)} characters>" if k in _PRIVATE_TEXT and isinstance(v, str) else _safe(v))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe(v) for v in value]
    return value


class TraceStore:
    def __init__(self, path: Path | str | None = None, max_traces: int | None = None) -> None:
        self.path = Path(path if path is not None else config.TRACE_DB)
        self.max_traces = max(1, int(config.TRACE_MAX if max_traces is None else max_traces))
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(_SCHEMA)

    def _db(self):
        return closing(sqlite3.connect(self.path, timeout=5.0, isolation_level=None))

    def record(self, *, request: str, heard: str, origin: str, action: str, args: dict[str, Any],
               status: str, verified: bool, output: str, failure_reason: str, method: str,
               duration_ms: float, steps: list[dict[str, Any]] | None = None) -> int:
        private = isinstance(args.get("text"), str) or action in ("multi_step", "notepad_read")
        row = (
            datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            _safe(redact_request(request, args)), _safe(redact_request(heard, args)), origin, action,
            json.dumps(_safe(args), ensure_ascii=False, default=str), status, int(verified),
            _safe(output)[:80 if private else 300], _safe(failure_reason), method, float(duration_ms),
            json.dumps(_safe(steps or []), ensure_ascii=False, default=str),
        )
        with self._lock, self._db() as db:
            cur = db.execute(f"INSERT INTO traces ({', '.join(_COLUMNS[1:])}) "
                             f"VALUES ({', '.join('?' * (len(_COLUMNS) - 1))})", row)
            db.execute("DELETE FROM traces WHERE id <= ?", (cur.lastrowid - self.max_traces,))
            return int(cur.lastrowid)

    @staticmethod
    def _row(row: tuple) -> dict[str, Any]:
        d = dict(zip(_COLUMNS, row))
        d["args"] = json.loads(d.pop("args_json"))
        d["steps"] = json.loads(d.pop("steps_json"))
        d["verified"] = bool(d["verified"])
        return d

    def recent(self, limit: int = 20, failed_only: bool = False) -> list[dict[str, Any]]:
        where = "WHERE status NOT IN ('SUCCESS', 'NEEDS_CONFIRMATION')" if failed_only else ""
        with self._db() as db:
            rows = db.execute(f"SELECT {', '.join(_COLUMNS)} FROM traces {where} ORDER BY id DESC LIMIT ?",
                              (max(1, int(limit)),)).fetchall()
        return [self._row(r) for r in rows]

    def get(self, trace_id: int) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(f"SELECT {', '.join(_COLUMNS)} FROM traces WHERE id = ?", (int(trace_id),)).fetchone()
        return self._row(row) if row else None

    def summary(self) -> list[dict[str, Any]]:
        """Runs, failures and average time for each action, worst first."""
        with self._db() as db:
            rows = db.execute(
                "SELECT action, COUNT(*), SUM(status NOT IN ('SUCCESS', 'NEEDS_CONFIRMATION')), AVG(duration_ms) "
                "FROM traces GROUP BY action ORDER BY 3 DESC, 2 DESC").fetchall()
        return [{"action": a, "runs": n, "failed": f, "avg_ms": round(ms, 1)} for a, n, f, ms in rows]

    def clear(self) -> int:
        with self._lock, self._db() as db:
            count = db.execute("SELECT COUNT(*) FROM traces").fetchone()[0]
            db.execute("DELETE FROM traces")
            db.execute("VACUUM")        # deleted text must not remain in the file
        return int(count)


def format_trace(trace: dict[str, Any]) -> str:
    lines = [f"#{trace['id']}  {trace['started_at']}  {trace['status']}"
             f"{' (verified)' if trace['verified'] else ' (not verified)'}  {trace['duration_ms']:.0f} ms",
             f"  request : {trace['request'] or '-'}"]
    if trace["heard"] and trace["heard"] != trace["request"]:
        lines.append(f"  heard   : {trace['heard']}")
    lines.append(f"  action  : {trace['action']} {json.dumps(trace['args'], ensure_ascii=False)}  "
                 f"[asked by {trace['origin']}]")
    lines.append(f"  result  : {trace['output']}")
    if trace["failure_reason"]:
        lines.append(f"  reason  : {trace['failure_reason']}  (method: {trace['method']})")
    for i, step in enumerate(trace["steps"], 1):
        lines.append(f"    {i}. {step.get('name', '')}: {step.get('status', '')}  {step.get('detail', '')}")
    return "\n".join(lines)
