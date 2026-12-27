"""Optional remote Telegram channel bridge (pure stdlib, strict chat ID allowlist)."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Callable

import config
from core.security.credential_stripper import strip_credentials

log = logging.getLogger("jarvis")


class TelegramChannel:
    """Minimal Telegram Bot API long-polling adapter restricted to allowlisted chat IDs."""

    def __init__(
        self,
        token: str | None = None,
        allowed_chat_ids: tuple[int, ...] | None = None,
        on_message: Callable[[int, str], str | None] | None = None,
        opener=None,
    ) -> None:
        self._token = token if token is not None else os.environ.get(config.TELEGRAM_BOT_TOKEN_ENV, "")
        self.allowed_chat_ids = frozenset(
            int(cid) for cid in (config.TELEGRAM_ALLOWED_CHAT_IDS if allowed_chat_ids is None else allowed_chat_ids)
        )
        self._on_message = on_message
        self._opener = opener or urllib.request.urlopen
        self._offset = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self._token and self.allowed_chat_ids)

    def _call(self, method: str, payload: dict, timeout_s: float = 15.0) -> dict | None:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            log.debug("Telegram %s error: %s", method, strip_credentials(str(error)))
            return None

    def send_message(self, chat_id: int, text: str) -> bool:
        if not self._token or int(chat_id) not in self.allowed_chat_ids:
            return False
        res = self._call("sendMessage", {"chat_id": int(chat_id), "text": strip_credentials(text)[:4000]})
        return bool(res and res.get("ok"))

    def poll_once(self) -> int:
        if not self.is_configured:
            return 0
        res = self._call("getUpdates", {"offset": self._offset, "timeout": 10}, timeout_s=15.0)
        if not res or not res.get("ok"):
            return 0
        handled = 0
        for upd in res.get("result") or []:
            self._offset = max(self._offset, int(upd.get("update_id", 0)) + 1)
            msg = upd.get("message") or {}
            chat_id = int((msg.get("chat") or {}).get("id", 0))
            text = str(msg.get("text") or "").strip()
            if not text or chat_id not in self.allowed_chat_ids:
                # Fail closed: ignore unauthorized chat IDs silently.
                continue
            handled += 1
            if self._on_message is not None:
                reply = self._on_message(chat_id, text)
                if reply:
                    self.send_message(chat_id, reply)
        return handled

    def start(self) -> bool:
        if not self.is_configured:
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop.clear()

        def _loop() -> None:
            while not self._stop.is_set():
                self.poll_once()
                time.sleep(0.5)

        self._thread = threading.Thread(target=_loop, daemon=True, name="jarvis-telegram")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
