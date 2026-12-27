"""Persistent SQLite conversation sessions and context compressors."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from core.memory.fact_store import contains_secret
from core.security.credential_stripper import strip_credentials


class RuleBasedPrecompression:
    """Truncate overly long tool outputs and strip duplicate boilerplate without LLM calls."""

    def __init__(self, max_content_chars: int = 1500) -> None:
        self.max_content_chars = max(100, int(max_content_chars))

    def compress(self, messages: list[dict[str, str]]) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for msg in messages:
            role = str(msg.get("role", "user"))
            content = str(msg.get("content", ""))
            if role == "tool" and len(content) > self.max_content_chars:
                content = content[:self.max_content_chars] + "\n[...truncated]"
            out.append({"role": role, "content": content})
        return out


class SessionConsolidation:
    """Compress oldest fraction of conversation turns into a compact summary message."""

    def compress(self, messages: list[dict[str, str]],
                 threshold: float = config.MEMORY_COMPRESS_THRESHOLD) -> list[dict[str, str]]:
        if len(messages) <= 4:
            return list(messages)
        ratio = max(0.1, min(0.85, float(threshold)))
        split = int(len(messages) * ratio)
        if split <= 0:
            return list(messages)
        old = messages[:split]
        recent = messages[split:]
        bullets = [
            f"- [{m.get('role', 'user')}]: {' '.join(str(m.get('content', '')).split())[:100]}"
            for m in old
        ]
        summary = {
            "role": "system",
            "content": "Summary of earlier conversation:\n" + "\n".join(bullets),
        }
        return [summary, *recent]


class SessionStore:
    """SQLite-backed conversation session persistence."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path if db_path is not None else config.MEMORY_SESSIONS_DB)
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._init_schema()

    def prune_empty(self) -> None:
        """Remove sessions that never received a message."""
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE messages_json = '[]'")
            self._conn.commit()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    messages_json TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    def create(self, title: str = "New Session", session_id: str | None = None) -> str:
        sid = session_id or uuid.uuid4().hex[:10]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO sessions (id, title, created_at, updated_at, messages_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sid, title.strip()[:120] or "Session", now, now, "[]"),
            )
            self._conn.commit()
        return sid

    def append(self, session_id: str, role: str, content: str) -> None:
        safe = strip_credentials(str(content))
        if contains_secret(safe):
            safe = "[not stored: mentions a password or other secret]"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            row = self._conn.execute(
                "SELECT title, messages_json FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                title = safe[:60] if role == "user" and safe else "Session"
                messages = [{"role": role, "content": safe}]
                self._conn.execute(
                    """
                    INSERT INTO sessions (id, title, created_at, updated_at, messages_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (session_id, title, now, now, json.dumps(messages, ensure_ascii=False)),
                )
            else:
                title, raw_msgs = row
                messages = json.loads(raw_msgs)
                messages.append({"role": role, "content": safe})
                if title in ("New Session", "Session") and role == "user" and safe:
                    title = safe[:60]
                self._conn.execute(
                    "UPDATE sessions SET title = ?, updated_at = ?, messages_json = ? WHERE id = ?",
                    (title, now, json.dumps(messages, ensure_ascii=False), session_id),
                )
            self._conn.commit()

    def load(self, session_id: str) -> list[dict[str, str]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT messages_json FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return []
        try:
            data = json.loads(row[0])
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []

    def list_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, title, created_at, updated_at, messages_json FROM sessions ORDER BY updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for sid, title, created, updated, raw in rows:
            try:
                count = len(json.loads(raw))
            except json.JSONDecodeError:
                count = 0
            out.append({
                "id": sid,
                "title": title,
                "created_at": created,
                "updated_at": updated,
                "message_count": count,
            })
        return out

    def search(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        q = f"%{(query or '').strip().lower()}%"
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, title, updated_at FROM sessions WHERE lower(title) LIKE ? OR lower(messages_json) LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (q, q, max(1, int(limit))),
            ).fetchall()
        return [{"id": r[0], "title": r[1], "updated_at": r[2]} for r in rows]

    def delete(self, session_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def clear(self) -> int:
        with self._lock:
            count = self._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            self._conn.execute("DELETE FROM sessions")
            self._conn.commit()
            self._conn.execute("VACUUM")    # deleted text must not remain in the file
            return int(count)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
