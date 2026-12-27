"""Hybrid local RAG store: SQLite FTS5 BM25 + optional Ollama embeddings with RRF."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import struct
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import config
from core.knowledge.chunker import SUPPORTED_EXTENSIONS, chunk_text, read_document_text
from core.security.credential_stripper import strip_credentials

_RRF_K = 60.0


@dataclass(frozen=True)
class KnowledgeHit:
    chunk_id: int
    source: str
    content: str
    score: float
    bm25_rank: int | None = None
    vector_rank: int | None = None


def _encode_vec(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _decode_vec(blob: bytes) -> list[float]:
    if not blob or len(blob) % 4 != 0:
        return []
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _ollama_embed(text: str, model: str = config.KNOWLEDGE_EMBED_MODEL,
                  url: str = config.OLLAMA_URL, timeout_s: float = 8.0) -> list[float] | None:
    payload = json.dumps({"model": model, "input": text}).encode("utf-8")
    req = urllib.request.Request(
        f"{url.rstrip('/')}/api/embed",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        embs = data.get("embeddings")
        if isinstance(embs, list) and embs and isinstance(embs[0], list):
            return [float(v) for v in embs[0]]
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return None
    return None


def _fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+", (query or "").strip())
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens[:12])


class KnowledgeStore:
    """Offline-first local knowledge store combining FTS5 BM25 and dense cosine RRF."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        embed_fn: Callable[[str], list[float] | None] | None = None,
        use_embeddings: bool = True,
    ) -> None:
        self.db_path = Path(db_path if db_path is not None else config.KNOWLEDGE_DB_PATH)
        self._embed_fn = embed_fn if embed_fn is not None else (_ollama_embed if use_embeddings else None)
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    embedding BLOB,
                    indexed_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
                USING fts5(content, source, content='chunks', content_rowid='id')
                """
            )
            self._conn.commit()

    def index_text(self, source: str, text: str) -> int:
        safe = strip_credentials(text or "")
        pieces = chunk_text(safe)
        if not pieces:
            return 0
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            old_ids = [
                r[0] for r in self._conn.execute(
                    "SELECT id FROM chunks WHERE source = ?", (source,)
                ).fetchall()
            ]
            for oid in old_ids:
                self._conn.execute("DELETE FROM chunks_fts WHERE rowid = ?", (oid,))
            self._conn.execute("DELETE FROM chunks WHERE source = ?", (source,))

            for idx, piece in enumerate(pieces):
                emb_blob = None
                if self._embed_fn is not None:
                    vec = self._embed_fn(piece)
                    if vec:
                        emb_blob = _encode_vec(vec)
                cur = self._conn.execute(
                    "INSERT INTO chunks (source, chunk_index, content, embedding, indexed_at) VALUES (?, ?, ?, ?, ?)",
                    (source, idx, piece, emb_blob, now),
                )
                row_id = cur.lastrowid
                self._conn.execute(
                    "INSERT INTO chunks_fts (rowid, content, source) VALUES (?, ?, ?)",
                    (row_id, piece, source),
                )
            self._conn.commit()
        return len(pieces)

    def index_file(self, path: Path | str) -> tuple[bool, int, str]:
        p = Path(path).resolve()
        ok, text, err = read_document_text(p)
        if not ok:
            return False, 0, err
        count = self.index_text(str(p), text)
        return True, count, ""

    def index_directory(self, directory: Path | str, max_files: int = 100) -> dict[str, Any]:
        root = Path(directory)
        if not root.is_dir():
            return {"ok": False, "files": 0, "chunks": 0, "error": f"Directory not found: {root}"}
        files_done = 0
        total_chunks = 0
        errors: list[str] = []
        for path in root.rglob("*"):
            if files_done >= max_files:
                break
            if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            if any(part.startswith(".") or part == "__pycache__" for part in path.parts):
                continue
            ok, n_chunks, err = self.index_file(path)
            if ok:
                files_done += 1
                total_chunks += n_chunks
            else:
                errors.append(err)
        return {"ok": True, "files": files_done, "chunks": total_chunks, "errors": errors[:5]}

    def search(self, query: str, limit: int = 5) -> list[KnowledgeHit]:
        top_k = max(1, int(limit))
        fts_q = _fts_query(query)
        bm25_ranks: dict[int, int] = {}
        vector_ranks: dict[int, int] = {}
        row_cache: dict[int, tuple[str, str]] = {}

        with self._lock:
            if fts_q:
                try:
                    rows = self._conn.execute(
                        """
                        SELECT c.id, c.source, c.content
                        FROM chunks_fts f
                        JOIN chunks c ON c.id = f.rowid
                        WHERE chunks_fts MATCH ?
                        ORDER BY bm25(chunks_fts)
                        LIMIT ?
                        """,
                        (fts_q, top_k * 4),
                    ).fetchall()
                    for rank, (cid, src, content) in enumerate(rows, start=1):
                        bm25_ranks[cid] = rank
                        row_cache[cid] = (src, content)
                except sqlite3.OperationalError:
                    pass

            if self._embed_fn is not None:
                q_vec = self._embed_fn(query)
                if q_vec:
                    vec_rows = self._conn.execute(
                        "SELECT id, source, content, embedding FROM chunks WHERE embedding IS NOT NULL"
                    ).fetchall()
                    scored = []
                    for cid, src, content, blob in vec_rows:
                        sim = _cosine(q_vec, _decode_vec(blob))
                        if sim > 0.15:
                            scored.append((sim, cid, src, content))
                    scored.sort(key=lambda item: item[0], reverse=True)
                    for rank, (_sim, cid, src, content) in enumerate(scored[:top_k * 4], start=1):
                        vector_ranks[cid] = rank
                        row_cache.setdefault(cid, (src, content))

        all_ids = set(bm25_ranks) | set(vector_ranks)
        fused: list[KnowledgeHit] = []
        for cid in all_ids:
            score = 0.0
            if cid in bm25_ranks:
                score += 1.0 / (_RRF_K + bm25_ranks[cid])
            if cid in vector_ranks:
                score += 1.0 / (_RRF_K + vector_ranks[cid])
            src, content = row_cache[cid]
            fused.append(KnowledgeHit(
                chunk_id=cid,
                source=src,
                content=content,
                score=round(score, 5),
                bm25_rank=bm25_ranks.get(cid),
                vector_rank=vector_ranks.get(cid),
            ))
        fused.sort(key=lambda h: h.score, reverse=True)
        return fused[:top_k]

    def stats(self) -> dict[str, int]:
        with self._lock:
            chunks = self._conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            sources = self._conn.execute("SELECT COUNT(DISTINCT source) FROM chunks").fetchone()[0]
        return {"sources": int(sources), "chunks": int(chunks)}

    def close(self) -> None:
        with self._lock:
            self._conn.close()
