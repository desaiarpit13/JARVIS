"""Durable long-term memory, persistent sessions, and context compression."""

from core.memory.extractor import extract_facts_from_text
from core.memory.fact_store import Fact, FactStore
from core.memory.sessions import (
    RuleBasedPrecompression,
    SessionConsolidation,
    SessionStore,
)

__all__ = [
    "Fact",
    "FactStore",
    "RuleBasedPrecompression",
    "SessionConsolidation",
    "SessionStore",
    "extract_facts_from_text",
]
