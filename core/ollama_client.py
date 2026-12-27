"""Local Ollama API client and background worker (no UI or audio here)."""

import json
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass

from PySide6.QtCore import QObject, QThread, Signal

import config

log = logging.getLogger("jarvis")

_STREAM_SENTENCE_RE = re.compile(r"^(.*?[.!?])\s+(.*)$", re.DOTALL)
_STREAM_FIRST_CLAUSE_RE = re.compile(r"^(.*?[,;:])\s+(.*)$", re.DOTALL)


class OllamaError(Exception):
    """A problem talking to Ollama that the user can understand and act on."""


class OllamaUnavailable(OllamaError):
    """Ollama is not running or refused the connection."""


class OllamaTimeout(OllamaError):
    """The model did not answer in time."""


class ModelMissing(OllamaError):
    """Ollama is running but the configured model is not installed."""


@dataclass(frozen=True)
class EngineHealth:
    ok: bool
    detail: str
    version: str = ""
    models: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()


class OllamaClient:
    """Maintains session chat history and queries a local Ollama model."""

    def __init__(self, base_url: str = config.OLLAMA_URL,
                 model: str = config.OLLAMA_MODEL,
                 timeout: float = config.OLLAMA_TIMEOUT_S,
                 max_history: int = config.OLLAMA_MAX_HISTORY,
                 think: bool | None = config.OLLAMA_THINK,
                 opener=None, retry_delay_s: float = 1.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = float(timeout)
        self.max_history = max(2, int(max_history))
        self.think = think
        self.retry_delay_s = max(0.0, float(retry_delay_s))
        self._opener = opener or urllib.request.urlopen
        self._history: list[dict[str, str]] = []
        self._context = ""
        self._lock = threading.Lock()

    @property
    def history(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._history)

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def set_context(self, text: str) -> None:
        """Background facts for the next question only. They are not kept in the history."""
        self._context = (text or "").strip()

    def replace_last_prompt(self, text: str) -> None:
        """Swap a long internal prompt, such as web results, for what the user actually asked."""
        with self._lock:
            if len(self._history) >= 2 and self._history[-2]["role"] == "user":
                self._history[-2] = {"role": "user", "content": text}

    # --- Requests ---

    @contextmanager
    def _open(self, path: str, body: dict | None = None, timeout: float | None = None, retry: bool = True):
        """Open a request, retrying one refused connection, with readable errors."""
        limit = self.timeout if timeout is None else timeout
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="GET" if body is None else "POST")
        try:
            try:
                resp = self._opener(req, timeout=limit)
            except (urllib.error.URLError, ConnectionError) as error:
                reason = getattr(error, "reason", error)
                if not retry or isinstance(error, urllib.error.HTTPError) or not isinstance(
                        reason, ConnectionError):
                    raise
                time.sleep(self.retry_delay_s)      # Ollama restarts itself after an update
                resp = self._opener(req, timeout=limit)
            with resp:
                yield resp
        except urllib.error.HTTPError as error:
            detail = self._extract_http_error(error)
            kind = ModelMissing if error.code == 404 and "not found" in detail.lower() else OllamaError
            raise kind(f"Ollama error ({error.code}) for model '{self.model}': {detail}") from error
        except urllib.error.URLError as error:
            if isinstance(error.reason, (TimeoutError, socket.timeout)):
                raise OllamaTimeout(f"Ollama timed out after {limit:.0f}s.") from error
            raise OllamaUnavailable(
                f"Could not connect to Ollama at {self.base_url}. "
                "Make sure Ollama is running.") from error
        except (TimeoutError, socket.timeout) as error:
            raise OllamaTimeout(f"Ollama timed out after {limit:.0f}s.") from error
        except OSError as error:
            raise OllamaUnavailable(f"Network error talking to Ollama: {error}") from error

    def _body(self, messages: list[dict[str, str]], stream: bool, max_tokens: int | None = None) -> dict:
        body = {
            "model": self.model,
            "messages": messages,
            "stream": stream,
            "keep_alive": config.OLLAMA_KEEP_ALIVE,
            "options": {"num_predict": int(max_tokens or config.OLLAMA_NUM_PREDICT)},
        }
        if self.think is not None:
            body["think"] = bool(self.think)
        return body

    def _chat_messages(self, prompt: str) -> list[dict[str, str]]:
        """Recent history that fits the context window, then the prompt with its facts."""
        context, self._context = self._context, ""
        with self._lock:
            prior = self._history[-(self.max_history - 1):]
        size = 0
        kept: list[dict[str, str]] = []
        for message in reversed(prior):
            size += len(message["content"])
            if size > config.OLLAMA_HISTORY_CHARS:
                break
            kept.append(message)
        kept.reverse()
        content = f"{context}\n\nUser: {prompt}" if context else prompt
        return [*kept, {"role": "user", "content": content}]

    def _remember(self, prompt: str, reply: str) -> None:
        with self._lock:
            self._history.append({"role": "user", "content": prompt})
            self._history.append({"role": "assistant", "content": reply})
            if len(self._history) > self.max_history:
                self._history = self._history[-self.max_history:]

    @staticmethod
    def _reply_text(raw: str) -> str:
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
        return reply.strip()

    def ask(self, prompt: str) -> str:
        """Send prompt with session history to Ollama and return the reply."""
        cleaned = prompt.strip() if isinstance(prompt, str) else ""
        if not cleaned:
            raise OllamaError("Cannot send an empty prompt to Ollama.")
        with self._open("/api/chat", self._body(self._chat_messages(cleaned), False)) as resp:
            raw = resp.read().decode("utf-8")
        reply = self._reply_text(raw)
        self._remember(cleaned, reply)
        return reply

    def generate(self, prompt: str, system: str = "", schema: dict | None = None,
                 timeout: float = 120.0) -> str:
        """One answer outside the conversation. ``schema`` forces JSON of that shape."""
        messages = [{"role": "user", "content": prompt}]
        if system:      # replaces the assistant persona from the Modelfile
            messages.insert(0, {"role": "system", "content": system})
        body = self._body(messages, False)
        if schema is not None:
            body["format"] = schema
            body["options"]["temperature"] = 0
        with self._open("/api/chat", body, timeout=timeout) as resp:
            return self._reply_text(resp.read().decode("utf-8"))

    # --- Health ---

    def health(self) -> EngineHealth:
        """Is Ollama up, is the model installed, and what can it do? Never raises."""
        try:
            with self._open("/api/version", timeout=3.0, retry=False) as resp:
                version = str(json.loads(resp.read()).get("version", ""))
            with self._open("/api/tags", timeout=3.0, retry=False) as resp:
                models = tuple(m.get("name", "") for m in json.loads(resp.read()).get("models") or [])
            wanted = self.model if ":" in self.model else f"{self.model}:latest"
            if wanted not in models:
                return EngineHealth(False, f"Ollama {version} is running, but the model {wanted} is not "
                                           f"installed. Run: ollama create {self.model.split(':')[0]} -f Modelfile",
                                    version, models)
            with self._open("/api/show", {"model": self.model}, timeout=5.0, retry=False) as resp:
                capabilities = tuple(json.loads(resp.read()).get("capabilities") or ())
            return EngineHealth(True, f"Ollama {version}, model {wanted} ready", version, models, capabilities)
        except (OllamaError, ValueError, AttributeError, TypeError) as error:
            return EngineHealth(False, str(error))

    def warm_up(self) -> bool:
        """Load the model into memory so the first question is quick. Never raises."""
        try:
            with self._open("/api/generate", {"model": self.model, "keep_alive": config.OLLAMA_KEEP_ALIVE},
                            timeout=120.0) as resp:
                resp.read()
            return True
        except OllamaError as error:
            log.warning("Could not preload the model: %s", error)
            return False

    def ask_stream(self, prompt: str, on_chunk=None,
                   cancel_event: threading.Event | None = None) -> str:
        """Stream reply tokens from Ollama, emitting speakable sentence chunks.

        Buffers replies that start with ``{`` or backtick so structured JSON
        Windows-control actions are never sent to TTS.
        """
        cleaned = prompt.strip() if isinstance(prompt, str) else ""
        if not cleaned:
            raise OllamaError("Cannot send an empty prompt to Ollama.")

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

        with self._open("/api/chat", self._body(self._chat_messages(cleaned), True)) as resp:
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

        if cancel_event is not None and cancel_event.is_set():
            return ""
        reply = "".join(full_parts).strip()
        if not reply:
            raise OllamaError("Ollama returned an empty response.")

        if is_json_mode is False:
            _flush_pending(final=True)

        self._remember(cleaned, reply)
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

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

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

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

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
