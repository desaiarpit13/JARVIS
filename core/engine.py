"""What JARVIS needs from a local model server, and how to pick one.

Another local engine (llama.cpp server, LM Studio) needs one class with these methods and
one line in ``ENGINES``. Nothing else in JARVIS talks to a model server directly.
"""

from __future__ import annotations

from typing import Callable, Protocol

import config
from core.ollama_client import EngineHealth, OllamaClient


class LocalEngine(Protocol):
    model: str

    def ask(self, prompt: str) -> str: ...
    def ask_stream(self, prompt: str, on_chunk=None, cancel_event=None) -> str: ...
    def generate(self, prompt: str, system: str = "", schema: dict | None = None,
                 timeout: float = 120.0) -> str: ...
    def health(self) -> EngineHealth: ...
    def warm_up(self) -> bool: ...
    def clear_history(self) -> None: ...


ENGINES: dict[str, Callable[[], LocalEngine]] = {"ollama": OllamaClient}


def create_engine(name: str | None = None) -> LocalEngine:
    key = (name or config.LLM_ENGINE).strip().lower()
    if key not in ENGINES:
        raise ValueError(f"Unknown LLM_ENGINE {key!r}. Available: {', '.join(sorted(ENGINES))}")
    return ENGINES[key]()
