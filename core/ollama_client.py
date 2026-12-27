"""Local Ollama API client and background worker (no UI or audio here)."""

import json
import logging
import re
import socket
import threading
import urllib.error
import urllib.request

from PySide6.QtCore import QObject, QThread, Signal

import config

log = logging.getLogger("jarvis")

_STREAM_SENTENCE_RE = re.compile(r"^(.*?[.!?])\s+(.*)$", re.DOTALL)
_STREAM_FIRST_CLAUSE_RE = re.compile(r"^(.*?[,;:])\s+(.*)$", re.DOTALL)


class OllamaError(Exception):
    """A problem talking to Ollama that the user can understand and act on."""


class OllamaClient:
    """Maintains session chat history and queries a local Ollama model."""

    def __init__(self, base_url: str = config.OLLAMA_URL,
                 model: str = config.OLLAMA_MODEL,
                 timeout: float = config.OLLAMA_TIMEOUT_S,
                 max_history: int = config.OLLAMA_MAX_HISTORY,
                 think: bool | None = config.OLLAMA_THINK,
                 opener=None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = float(timeout)
        self.max_history = max(2, int(max_history))
        self.think = think
        self._opener = opener or urllib.request.urlopen
        self._history: list[dict[str, str]] = []
        self._lock = threading.Lock()

    @property
    def history(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._history)

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def ask(self, prompt: str) -> str:
        """Send prompt with session history to Ollama and return the reply."""
        cleaned = prompt.strip() if isinstance(prompt, str) else ""
        if not cleaned:
            raise OllamaError("Cannot send an empty prompt to Ollama.")

        with self._lock:
            prior = list(self._history)

        messages = [*prior, {"role": "user", "content": cleaned}][-self.max_history:]
        body = {
            "model": self.model,
            "messages": messages,
            "stream": False,
        }
        if self.think is not None:
            body["think"] = bool(self.think)
        payload = json.dumps(body).encode("utf-8")

        req = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with self._opener(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            detail = self._extract_http_error(error)
            raise OllamaError(
                f"Ollama error ({error.code}) for model '{self.model}': {detail}"
            ) from error
        except urllib.error.URLError as error:
            if isinstance(error.reason, (TimeoutError, socket.timeout)):
                raise OllamaError(
                    f"Ollama timed out after {self.timeout:.0f}s.") from error
            raise OllamaError(
                f"Could not connect to Ollama at {self.base_url}. "
                "Make sure Ollama is running.") from error
        except (TimeoutError, socket.timeout) as error:
            raise OllamaError(
                f"Ollama timed out after {self.timeout:.0f}s.") from error
        except OSError as error:
            raise OllamaError(
                f"Network error talking to Ollama: {error}") from error

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as error:
            raise OllamaError("Received invalid JSON from Ollama.") from error

        if isinstance(data, dict) and data.get("error"):
            raise OllamaError(str(data["error"]))

        reply = ((data.get("message") or {}).get("content")
                 if isinstance(data, dict) else None)
        if not isinstance(reply, str) or not reply.strip():
            raise OllamaError("Ollama returned an empty response.")
        reply = reply.strip()

        with self._lock:
            self._history.append({"role": "user", "content": cleaned})
            self._history.append({"role": "assistant", "content": reply})
            if len(self._history) > self.max_history:
                self._history = self._history[-self.max_history:]

        return reply

    def ask_stream(self, prompt: str, on_chunk=None,
                   cancel_event: threading.Event | None = None) -> str:
        """Stream reply tokens from Ollama, emitting speakable sentence chunks.

        Buffers replies that start with ``{`` or backtick so structured JSON
        Windows-control actions are never sent to TTS.
        """
        cleaned = prompt.strip() if isinstance(prompt, str) else ""
        if not cleaned:
            raise OllamaError("Cannot send an empty prompt to Ollama.")

        with self._lock:
            prior = list(self._history)

        messages = [*prior, {"role": "user", "content": cleaned}][-self.max_history:]
        body = {
            "model": self.model,
            "messages": messages,
            "stream": True,
        }
        if self.think is not None:
            body["think"] = bool(self.think)
        payload = json.dumps(body).encode("utf-8")

        req = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        full_parts: list[str] = []
        pending = ""
        is_json_mode: bool | None = None
        emitted_count = 0

        def _flush_pending(final: bool = False) -> None:
            nonlocal pending, emitted_count
            if on_chunk is None or is_json_mode:
                return
            while pending.strip():
                if emitted_count == 0 and len(pending) >= config.KOKORO_FIRST_CHUNK_CHARS:
                    m_clause = _STREAM_FIRST_CLAUSE_RE.match(pending)
                    if m_clause and len(m_clause.group(1).strip()) >= 12:
                        chunk, pending = m_clause.group(1).strip(), m_clause.group(2)
                        emitted_count += 1
                        on_chunk(chunk)
                        continue
                m = _STREAM_SENTENCE_RE.match(pending)
                if m:
                    chunk, pending = m.group(1).strip(), m.group(2)
                    if chunk:
                        emitted_count += 1
                        on_chunk(chunk)
                    continue
                if final:
                    chunk = pending.strip()
                    pending = ""
                    if chunk:
                        emitted_count += 1
                        on_chunk(chunk)
                break

        try:
            with self._opener(req, timeout=self.timeout) as resp:
                for raw_line in resp:
                    if cancel_event is not None and cancel_event.is_set():
                        return ""
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(data, dict) and data.get("error"):
                        raise OllamaError(str(data["error"]))
                    token = ((data.get("message") or {}).get("content")
                             if isinstance(data, dict) else None)
                    if isinstance(token, str) and token:
                        full_parts.append(token)
                        pending += token
                        if is_json_mode is None:
                            stripped = pending.lstrip()
                            if stripped:
                                is_json_mode = stripped[0] in ("{", "`")
                        if is_json_mode is False:
                            _flush_pending(final=False)
                    if isinstance(data, dict) and data.get("done"):
                        break
        except urllib.error.HTTPError as error:
            detail = self._extract_http_error(error)
            raise OllamaError(
                f"Ollama error ({error.code}) for model '{self.model}': {detail}"
            ) from error
        except urllib.error.URLError as error:
            if isinstance(error.reason, (TimeoutError, socket.timeout)):
                raise OllamaError(
                    f"Ollama timed out after {self.timeout:.0f}s.") from error
            raise OllamaError(
                f"Could not connect to Ollama at {self.base_url}. "
                "Make sure Ollama is running.") from error
        except (TimeoutError, socket.timeout) as error:
            raise OllamaError(
                f"Ollama timed out after {self.timeout:.0f}s.") from error
        except OSError as error:
            raise OllamaError(
                f"Network error talking to Ollama: {error}") from error

        if cancel_event is not None and cancel_event.is_set():
            return ""
        reply = "".join(full_parts).strip()
        if not reply:
            raise OllamaError("Ollama returned an empty response.")

        if is_json_mode is False:
            _flush_pending(final=True)

        with self._lock:
            self._history.append({"role": "user", "content": cleaned})
            self._history.append({"role": "assistant", "content": reply})
            if len(self._history) > self.max_history:
                self._history = self._history[-self.max_history:]

        return reply

    @staticmethod
    def _extract_http_error(error: urllib.error.HTTPError) -> str:
        try:
            body = error.read().decode("utf-8", errors="replace")
            parsed = json.loads(body)
            if isinstance(parsed, dict) and parsed.get("error"):
                return str(parsed["error"])
            return body.strip() or str(error.reason)
        except Exception:
            return str(error.reason)


class ReplySession(QThread):
    """Runs one Ollama request off the GUI thread."""

    replied = Signal(str)
    failed = Signal(str)

    def __init__(self, client: OllamaClient, prompt: str,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.prompt = prompt
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        try:
            text = self.client.ask(self.prompt)
            if not self._cancelled.is_set():
                self.replied.emit(text)
        except OllamaError as error:
            if not self._cancelled.is_set():
                self.failed.emit(str(error))
        except Exception as error:
            log.exception("Ollama request failed")
            if not self._cancelled.is_set():
                self.failed.emit(f"AI request failed: {error}")


class StreamReplySession(QThread):
    """Streams sentence chunks from Ollama while returning the full reply."""

    chunk_ready = Signal(str)
    replied = Signal(str)
    failed = Signal(str)

    def __init__(self, client: OllamaClient, prompt: str,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.prompt = prompt
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        def _on_chunk(chunk: str) -> None:
            if not self._cancelled.is_set() and chunk:
                self.chunk_ready.emit(chunk)

        try:
            text = self.client.ask_stream(
                self.prompt,
                on_chunk=_on_chunk,
                cancel_event=self._cancelled,
            )
            if not self._cancelled.is_set():
                self.replied.emit(text)
        except OllamaError as error:
            if not self._cancelled.is_set():
                self.failed.emit(str(error))
        except Exception as error:
            log.exception("Ollama streaming request failed")
            if not self._cancelled.is_set():
                self.failed.emit(f"AI request failed: {error}")
