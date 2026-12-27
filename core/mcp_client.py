"""Pure-stdlib Model Context Protocol (MCP) JSON-RPC 2.0 client (stdio & HTTP)."""

from __future__ import annotations

import itertools
import json
import subprocess
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from core.security.ssrf import validate_outbound_url


class MCPError(Exception):
    """Error raised when communicating with an MCP server."""


@dataclass(frozen=True)
class MCPTool:
    name: str
    description: str
    input_schema: dict[str, Any]


class MCPStdioTransport:
    """Line-delimited JSON-RPC 2.0 transport over a local subprocess (shell=False)."""

    def __init__(self, command: list[str], env: dict[str, str] | None = None) -> None:
        if not command:
            raise ValueError("MCP stdio command must not be empty.")
        self._command = [str(part) for part in command]
        self._env = env
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        if self._proc is not None:
            return
        self._proc = subprocess.Popen(
            self._command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            shell=False,
            env=self._env,
        )

    def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.start()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        line = json.dumps(payload, ensure_ascii=False)
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()
        raw = self._proc.stdout.readline()
        if not raw:
            raise MCPError("MCP server closed stdout unexpectedly.")
        try:
            return json.loads(raw)
        except json.JSONDecodeError as error:
            raise MCPError(f"Invalid JSON from MCP server: {error}") from error

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None


class MCPHttpTransport:
    """JSON-RPC 2.0 HTTP transport (SSRF-checked unless loopback is explicit)."""

    def __init__(self, endpoint_url: str, timeout_s: float = 10.0,
                 allow_private: bool = True, opener=None) -> None:
        allowed, reason = validate_outbound_url(endpoint_url, allow_private=allow_private)
        if not allowed:
            raise MCPError(reason)
        self.endpoint_url = endpoint_url
        self.timeout_s = float(timeout_s)
        self._opener = opener or urllib.request.urlopen

    def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            self.endpoint_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            raise MCPError(f"MCP HTTP request failed: {error}") from error

    def close(self) -> None:
        pass


class MCPClient:
    """Thread-safe MCP client implementing initialize, tools/list, and tools/call."""

    def __init__(self, transport) -> None:
        self._transport = transport
        self._id_counter = itertools.count(1)
        self._lock = threading.RLock()
        self._initialized = False

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        with self._lock:
            req_id = next(self._id_counter)
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params or {},
            }
            resp = self._transport.send(payload)
            if not isinstance(resp, dict):
                raise MCPError("MCP response must be a JSON object.")
            if "error" in resp and resp["error"]:
                err = resp["error"]
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise MCPError(f"MCP error ({method}): {msg}")
            return resp.get("result")

    def initialize(self) -> dict[str, Any]:
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "JARVIS", "version": "1.0.0"},
            },
        )
        self._initialized = True
        return result if isinstance(result, dict) else {}

    def list_tools(self) -> list[MCPTool]:
        if not self._initialized:
            self.initialize()
        result = self._rpc("tools/list") or {}
        tools_raw = result.get("tools") or []
        return [
            MCPTool(
                name=str(t.get("name", "")),
                description=str(t.get("description", "")),
                input_schema=dict(t.get("inputSchema") or {}),
            )
            for t in tools_raw
            if isinstance(t, dict) and t.get("name")
        ]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self._initialized:
            self.initialize()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        return result if isinstance(result, dict) else {"content": result}

    def close(self) -> None:
        self._transport.close()
