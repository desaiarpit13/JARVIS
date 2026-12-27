"""Built-in tool registry and deterministic utilities (calculator, weather, FX, RSS, files, git, HTTP)."""

from core.tools.builtins import (
    build_default_registry,
    convert_currency,
    fetch_rss_headlines,
    fetch_weather,
    git_log,
    git_status,
    safe_calculate,
    safe_file_read,
    safe_file_write,
    safe_http_get,
)
from core.tools.registry import ToolRegistry, ToolResult, ToolSpec

__all__ = [
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "build_default_registry",
    "convert_currency",
    "fetch_rss_headlines",
    "fetch_weather",
    "git_log",
    "git_status",
    "safe_calculate",
    "safe_file_read",
    "safe_file_write",
    "safe_http_get",
]
