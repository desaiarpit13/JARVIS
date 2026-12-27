"""Document loader and overlapping text chunker for local RAG."""

from __future__ import annotations

from pathlib import Path

import config

SUPPORTED_EXTENSIONS = frozenset({".txt", ".md", ".py", ".json", ".csv", ".log", ".pdf"})


def read_document_text(path: Path | str) -> tuple[bool, str, str]:
    """Read readable text from a local file. Returns ``(ok, text, error)``."""
    p = Path(path)
    if not p.is_file():
        return False, "", f"File not found: {p}"
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        try:
            import pdfplumber

            with pdfplumber.open(str(p)) as pdf:
                pages = [pg.extract_text() or "" for pg in pdf.pages]
            return True, "\n\n".join(pages).strip(), ""
        except ImportError:
            try:
                import pypdf

                reader = pypdf.PdfReader(str(p))
                pages = [pg.extract_text() or "" for pg in reader.pages]
                return True, "\n\n".join(pages).strip(), ""
            except ImportError:
                return False, "", "PDF reading requires 'pdfplumber' or 'pypdf' (not installed)."
        except Exception as error:
            return False, "", f"Could not read PDF '{p.name}': {error}"
    if suffix not in SUPPORTED_EXTENSIONS:
        return False, "", f"Unsupported file extension '{suffix}' for indexing."
    try:
        return True, p.read_text(encoding="utf-8", errors="replace"), ""
    except OSError as error:
        return False, "", f"Could not read '{p.name}': {error}"


def chunk_text(
    text: str,
    chunk_chars: int = config.KNOWLEDGE_CHUNK_CHARS,
    overlap_chars: int = config.KNOWLEDGE_CHUNK_OVERLAP,
) -> list[str]:
    """Split text into overlapping chunks preserving paragraph boundaries where possible."""
    cleaned = (text or "").replace("\r\n", "\n").strip()
    if not cleaned:
        return []
    size = max(120, int(chunk_chars))
    overlap = max(0, min(size // 2, int(overlap_chars)))
    if len(cleaned) <= size:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    length = len(cleaned)
    while start < length:
        end = min(length, start + size)
        if end < length:
            nl = cleaned.rfind("\n\n", start + size // 2, end)
            if nl < 0:
                nl = cleaned.rfind("\n", start + size // 2, end)
            if nl < 0:
                nl = cleaned.rfind(" ", start + size // 2, end)
            if nl > start:
                end = nl
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks
