"""Lightweight tool registry for JARVIS agents and direct deterministic dispatch."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from core.tools.schema import validate_args


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    content: str
    data: dict[str, Any] = field(default_factory=dict)
    source: str = "local"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[..., ToolResult]
    requires_confirmation: bool = False
    category: str = "general"
    timeout_s: float = 30.0


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def list_tools(self) -> list[ToolSpec]:
        return [self._tools[k] for k in sorted(self._tools)]

    def format_catalog(self) -> str:
        lines = []
        for spec in self.list_tools():
            params = ", ".join(_as_schema(spec.parameters)["properties"])
            lines.append(f"- {spec.name}({params}): {spec.description}")
        return "\n".join(lines)

    def execute(self, name: str, args: dict[str, Any] | None = None,
                confirmed: bool = False) -> ToolResult:
        spec = self._tools.get(name)
        if spec is None:
            return ToolResult(ok=False, content=f"Unknown tool '{name}'.")
        if spec.requires_confirmation and not confirmed:
            return ToolResult(
                ok=False,
                content=f"Tool '{name}' requires explicit user confirmation before executing.",
                data={"requires_confirmation": True, "tool": name},
            )
        clean, problem = validate_args(_as_schema(spec.parameters), args)
        if problem:
            return ToolResult(ok=False, content=f"Invalid arguments for '{name}': {problem}")
        try:
            return run_bounded(lambda: spec.fn(**clean), spec.timeout_s)
        except TimeoutError:
            return ToolResult(ok=False, content=f"Tool '{name}' took longer than {spec.timeout_s:g} seconds.",
                              data={"timeout": True})
        except TypeError as error:
            return ToolResult(ok=False, content=f"Invalid arguments for '{name}': {error}")
        except Exception as error:
            return ToolResult(ok=False, content=f"Tool '{name}' failed: {error}")


def _as_schema(parameters: dict[str, Any]) -> dict[str, Any]:
    if parameters.get("type") == "object":
        return parameters
    return {"properties": {k: v if isinstance(v, dict) else {} for k, v in parameters.items()}}


def run_bounded(fn: Callable[[], Any], timeout_s: float) -> Any:
    """Run ``fn`` on a worker thread and stop waiting after ``timeout_s``.

    Python cannot kill a thread, so late work may still finish in the background. The
    caller must therefore say "I stopped waiting", never "it did not happen".
    """
    box: dict[str, Any] = {}

    def _work() -> None:
        try:
            box["value"] = fn()
        except BaseException as error:  # handed to the caller below
            box["error"] = error

    worker = threading.Thread(target=_work, daemon=True, name="jarvis-tool")
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        raise TimeoutError
    if "error" in box:
        raise box["error"]
    return box["value"]
