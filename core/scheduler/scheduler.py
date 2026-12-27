"""SQLite-persisted reminder and recurring task scheduler (no external deps)."""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import config


@dataclass(frozen=True)
class ScheduledTask:
    id: int
    kind: str           # "reminder" | "interval" | "daily"
    message: str
    next_run_ts: float
    interval_s: float = 0.0
    status: str = "active"

    @property
    def next_run_iso(self) -> str:
        return datetime.fromtimestamp(self.next_run_ts).strftime("%Y-%m-%d %H:%M")


def parse_reminder_command(text: str) -> tuple[float, str] | None:
    """Parse phrases like 'remind me in 10 minutes to drink water' -> (delay_s, message)."""
    if not isinstance(text, str):
        return None
    cleaned = re.sub(
        r"^(?:(?:hey|hi|ok|okay)\s+)?(?:jarvis[\s,.:;-]+)?(?:please\s+)?",
        "",
        text.strip(),
        flags=re.IGNORECASE,
    ).rstrip(".!?")
    m = re.fullmatch(
        r"remind\s+me\s+in\s+(\d+)\s*(sec|second|seconds|min|minute|minutes|hour|hours|hr|hrs)\s+(?:to\s+)?(.+)",
        cleaned,
        re.IGNORECASE,
    )
    if not m:
        return None
    qty = int(m.group(1))
    unit = m.group(2).lower()
    msg = m.group(3).strip()
    if qty <= 0 or not msg:
        return None
    mult = 1.0 if unit.startswith("sec") else (60.0 if unit.startswith("min") else 3600.0)
    return qty * mult, msg


class TaskScheduler:
    """Thread-safe SQLite scheduler supporting one-shot, interval, and daily tasks."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        on_trigger: Callable[[ScheduledTask], None] | None = None,
        poll_s: float | None = None,
    ) -> None:
        self.db_path = Path(db_path if db_path is not None else config.SCHEDULER_DB_PATH)
        self._on_trigger = on_trigger
        self._poll_s = max(0.2, float(config.SCHEDULER_POLL_S if poll_s is None else poll_s))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    message TEXT NOT NULL,
                    next_run_ts REAL NOT NULL,
                    interval_s REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active'
                )
                """
            )
            self._conn.commit()

    def schedule_once(self, message: str, delay_s: float, now: float | None = None) -> ScheduledTask:
        ts = (time.time() if now is None else float(now)) + max(0.1, float(delay_s))
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO tasks (kind, message, next_run_ts, interval_s, status) VALUES ('reminder', ?, ?, 0, 'active')",
                (message.strip(), ts),
            )
            self._conn.commit()
            return ScheduledTask(cur.lastrowid, "reminder", message.strip(), ts, 0.0, "active")

    def schedule_interval(self, message: str, interval_s: float, now: float | None = None) -> ScheduledTask:
        iv = max(1.0, float(interval_s))
        ts = (time.time() if now is None else float(now)) + iv
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO tasks (kind, message, next_run_ts, interval_s, status) VALUES ('interval', ?, ?, ?, 'active')",
                (message.strip(), ts, iv),
            )
            self._conn.commit()
            return ScheduledTask(cur.lastrowid, "interval", message.strip(), ts, iv, "active")

    def schedule_daily(self, message: str, hour: int, minute: int = 0) -> ScheduledTask:
        now_dt = datetime.now()
        target = now_dt.replace(hour=max(0, min(23, int(hour))), minute=max(0, min(59, int(minute))), second=0, microsecond=0)
        if target <= now_dt:
            target += timedelta(days=1)
        ts = target.timestamp()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO tasks (kind, message, next_run_ts, interval_s, status) VALUES ('daily', ?, ?, 86400, 'active')",
                (message.strip(), ts),
            )
            self._conn.commit()
            return ScheduledTask(cur.lastrowid, "daily", message.strip(), ts, 86400.0, "active")

    def list_active(self) -> list[ScheduledTask]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, kind, message, next_run_ts, interval_s, status FROM tasks WHERE status='active' ORDER BY next_run_ts ASC"
            ).fetchall()
        return [ScheduledTask(*r) for r in rows]

    def cancel(self, task_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tasks SET status='cancelled' WHERE id=? AND status='active'",
                (int(task_id),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def poll_due(self, now: float | None = None) -> list[ScheduledTask]:
        """Fire all due tasks and return them."""
        ts = time.time() if now is None else float(now)
        due: list[ScheduledTask] = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, kind, message, next_run_ts, interval_s, status FROM tasks WHERE status='active' AND next_run_ts <= ?",
                (ts,),
            ).fetchall()
            for row in rows:
                task = ScheduledTask(*row)
                due.append(task)
                if task.kind == "reminder":
                    self._conn.execute("UPDATE tasks SET status='done' WHERE id=?", (task.id,))
                else:
                    nxt = ts + max(1.0, task.interval_s)
                    self._conn.execute("UPDATE tasks SET next_run_ts=? WHERE id=?", (nxt, task.id))
            if due:
                self._conn.commit()
        if self._on_trigger is not None:
            for task in due:
                try:
                    self._on_trigger(task)
                except Exception:
                    pass
        return due

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def _loop() -> None:
            while not self._stop.wait(self._poll_s):
                self.poll_due()

        self._thread = threading.Thread(target=_loop, daemon=True, name="jarvis-scheduler")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def close(self) -> None:
        self.stop()
        with self._lock:
            self._conn.close()
