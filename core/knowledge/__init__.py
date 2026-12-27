"""Local RAG & hybrid search package (SQLite FTS5 BM25 + optional Ollama embeddings)."""

from core.knowledge.chunker import chunk_text, read_document_text
from core.knowledge.store import KnowledgeHit, KnowledgeStore

__all__ = [
    "KnowledgeHit",
    "KnowledgeStore",
    "chunk_text",
    "read_document_text",
]
