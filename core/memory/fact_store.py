"""Long-term facts and preferences in a local SQLite file, searchable with FTS5.

This is the persistent side of memory. The running conversation (temporary context) lives
in ``OllamaClient`` and disappears when JARVIS closes.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from core.security.credential_stripper import strip_credentials

_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL,
    text TEXT NOT NULL,
    category TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    confidence REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(text, content='facts', content_rowid='seq', tokenize='porter');
CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
    INSERT INTO facts_fts(rowid, text) VALUES (new.seq, new.text);
END;
CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
    INSERT INTO facts_fts(facts_fts, rowid, text) VALUES ('delete', old.seq, old.text);
END;
"""

# "my password is ...", "the OTP is ...": spoken secrets have no recognisable shape, so
# the sentence itself is refused.
_SECRET_TOPIC_RE = re.compile(
    r"\b(?:password|passcode|pass\s?phrase|pin(?:\s+(?:code|number))?|otp|cvv|one[- ]time (?:code|password)|"
    r"(?:api|secret|private|access|recovery|security)\s+(?:key|code|token)|auth(?:entication)?\s+token|"
    r"(?:credit|debit)\s+card\s+number|seed phrase)\b", re.IGNORECASE)
_STOPWORDS = frozenset("the a an is are was were my me i you your what which who when where do does did "
                       "about of to in on for and or that this it".split())
_COLS = "id, text, category, source, created_at, confidence"


@dataclass(frozen=True)
class Fact:
    id: str
    text: str
    category: str
    source: str
    created_at: str
    confidence: float = 0.9


def contains_secret(text: str) -> bool:
    return bool(_SECRET_TOPIC_RE.search(text)) or strip_credentials(text) != text


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"\w+", (text or "").lower()) if len(w) > 1 and w not in _STOPWORDS]


class FactStore:
    """Deduplicated facts. An older ``.jsonl`` file is imported once and left in place."""

    def __init__(self, path: Path | str | None = None, max_facts: int | None = None) -> None:
        given = Path(path if path is not None else config.MEMORY_FACTS_PATH)
        self.path = given.with_suffix(".db")
        self.max_facts = max(1, int(config.MEMORY_MAX_FACTS if max_facts is None else max_facts))
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not self.path.exists()
        with self._db() as db:
            db.executescript(_SCHEMA)
        legacy = given.with_suffix(".jsonl")
        if is_new and legacy.is_file():
            self._import_jsonl(legacy)

    def _db(self):
        return closing(sqlite3.connect(self.path, timeout=5.0, isolation_level=None))

    def _import_jsonl(self, legacy: Path) -> None:
        for line in legacy.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
                self.add(str(row["text"]), str(row.get("category", "general")),
                         str(row.get("source", "user")), float(row.get("confidence", 0.9)))
            except (ValueError, KeyError, TypeError):
                continue

    def add(self, text: str, category: str = "general",
            source: str = "user", confidence: float = 0.9) -> Fact | None:
        """Store a fact. Returns None for empty text and for anything that looks secret."""
        cleaned = " ".join((text or "").split()).strip()
        if len(cleaned) < 2 or contains_secret(cleaned):
            return None
        norm = cleaned.lower().rstrip(".!?")
        with self._lock, self._db() as db:
            for row in db.execute(f"SELECT {_COLS} FROM facts"):
                if row[1].lower().rstrip(".!?") == norm:
                    return Fact(*row)
            fact = Fact(uuid.uuid4().hex[:8], cleaned, category, source,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        max(0.0, min(1.0, float(confidence))))
            db.execute(f"INSERT INTO facts ({_COLS}) VALUES (?, ?, ?, ?, ?, ?)", tuple(asdict(fact).values()))
            db.execute("DELETE FROM facts WHERE seq NOT IN (SELECT seq FROM facts ORDER BY seq DESC LIMIT ?)",
                       (self.max_facts,))
        return fact

    def list_facts(self, category: str | None = None, limit: int = 50) -> list[Fact]:
        where, args = ("WHERE lower(category) = ?", [category.lower()]) if category else ("", [])
        with self._db() as db:
            rows = db.execute(f"SELECT {_COLS} FROM facts {where} ORDER BY seq DESC LIMIT ?",
                              (*args, max(1, int(limit)))).fetchall()
        return [Fact(*r) for r in reversed(rows)]

    def search(self, query: str, limit: int = 10) -> list[Fact]:
        words = _words(query)
        if not words:
            return self.list_facts(limit=limit) if not (query or "").strip() else []
        match = " OR ".join(f'"{w}"*' for w in words)
        cols = ", ".join(f"f.{c}" for c in _COLS.split(", "))
        with self._db() as db:
            rows = db.execute(f"SELECT {cols} FROM facts_fts JOIN facts f ON f.seq = facts_fts.rowid "
                              "WHERE facts_fts MATCH ? ORDER BY rank LIMIT ?",
                              (match, max(1, int(limit)))).fetchall()
        return [Fact(*r) for r in rows]

    def forget(self, query: str) -> int:
        """Delete the fact with this id, or every fact that contains all of these words."""
        q = (query or "").strip().lower()
        words = _words(q)
        with self._lock, self._db() as db:
            doomed = [row[0] for row in db.execute("SELECT id, text FROM facts").fetchall()
                      if row[0] == q or (words and set(words) <= set(_words(row[1])))]
            db.executemany("DELETE FROM facts WHERE id = ?", [(i,) for i in doomed])
            if doomed:
                db.execute("VACUUM")
        return len(doomed)

    def clear(self) -> int:
        with self._lock, self._db() as db:
            count = db.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
            db.execute("DELETE FROM facts")
            db.execute("VACUUM")
        return int(count)

    def format_context(self, limit: int = 10, query: str = "") -> str:
        """Facts for the model: who the user is, plus whatever matches ``query``."""
        if query:
            profile = [f for f in self.list_facts(limit=self.max_facts) if f.category in ("profile", "preference")]
            chosen = list(dict.fromkeys(self.search(query, limit=limit) + profile[-limit:]))[:limit]
        else:
            chosen = self.list_facts(limit=limit)
        if not chosen:
            return ""
        return "Known user facts:\n" + "\n".join(f"- {f.text}" for f in chosen)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [asdict(f) for f in self.list_facts(limit=self.max_facts)]
