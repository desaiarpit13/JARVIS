"""Optional multi-engine cloud LLM fallback (OpenAI, Anthropic, Gemini).

Local Ollama remains the default. Cloud providers are ONLY invoked when
``CLOUD_LLM_ENABLED = True`` in ``config.py`` AND the matching API key env var
is present. Uses pure Python stdlib (zero extra SDK dependencies).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

import config
from core.security.credential_stripper import strip_credentials


class CloudLLMError(Exception):
    """Readable error from an optional cloud LLM provider."""


def detect_configured_provider() -> tuple[str | None, str]:
    """Return ``(provider, api_key)`` if a supported cloud API key env var is set."""
    preferred = (config.CLOUD_LLM_PROVIDER or "").strip().lower()
    mapping = [
        ("openai", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("gemini", "GEMINI_API_KEY"),
    ]
    if preferred:
        for name, env_var in mapping:
            if name == preferred and os.environ.get(env_var):
                return name, os.environ[env_var]
        return None, ""
    for name, env_var in mapping:
        val = os.environ.get(env_var)
        if val:
            return name, val
    return None, ""


class CloudLLMClient:
    """Minimal stdlib HTTP client for OpenAI, Anthropic, and Gemini chat APIs."""

    def __init__(self, provider: str | None = None, api_key: str | None = None,
                 model: str | None = None, base_url: str | None = None,
                 timeout_s: float = 30.0, opener=None) -> None:
        auto_provider, auto_key = detect_configured_provider()
        self.provider = (provider or auto_provider or "").strip().lower()
        self.api_key = api_key if api_key is not None else auto_key
        self.model = model or config.CLOUD_LLM_MODEL
        self.base_url = (base_url or config.CLOUD_LLM_BASE_URL).rstrip("/")
        self.timeout_s = float(timeout_s)
        self._opener = opener or urllib.request.urlopen

    @property
    def is_configured(self) -> bool:
        return bool(self.provider and self.api_key)

    def ask(self, prompt: str, system: str = "") -> str:
        if not self.is_configured:
            raise CloudLLMError("No cloud LLM provider/API key is configured.")
        if self.provider == "openai":
            return self._ask_openai(prompt, system)
        if self.provider == "anthropic":
            return self._ask_anthropic(prompt, system)
        if self.provider == "gemini":
            return self._ask_gemini(prompt, system)
        raise CloudLLMError(f"Unsupported cloud provider '{self.provider}'.")

    def _post_json(self, url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with self._opener(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as error:
            raise CloudLLMError(f"{self.provider} returned HTTP {error.code}.") from error
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            raise CloudLLMError(strip_credentials(f"{self.provider} request failed: {error}")) from error

    def _ask_openai(self, prompt: str, system: str) -> str:
        url = f"{self.base_url or 'https://api.openai.com/v1'}/chat/completions"
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        data = self._post_json(
            url,
            {"model": self.model or "gpt-4o-mini", "messages": msgs},
            {"Authorization": f"Bearer {self.api_key}"},
        )
        try:
            return str(data["choices"][0]["message"]["content"]).strip()
        except (KeyError, IndexError, TypeError) as error:
            raise CloudLLMError("Unexpected OpenAI response format.") from error

    def _ask_anthropic(self, prompt: str, system: str) -> str:
        url = f"{self.base_url or 'https://api.anthropic.com/v1'}/messages"
        body: dict[str, Any] = {
            "model": self.model or "claude-3-5-sonnet-latest",
            "max_tokens": 512,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            body["system"] = system
        data = self._post_json(
            url,
            body,
            {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
        )
        try:
            return "".join(b.get("text", "") for b in data["content"] if isinstance(b, dict)).strip()
        except (KeyError, TypeError) as error:
            raise CloudLLMError("Unexpected Anthropic response format.") from error

    def _ask_gemini(self, prompt: str, system: str) -> str:
        model = self.model or "gemini-2.0-flash"
        base = self.base_url or "https://generativelanguage.googleapis.com/v1beta"
        url = f"{base}/models/{model}:generateContent?key={self.api_key}"
        body: dict[str, Any] = {"contents": [{"parts": [{"text": prompt}]}]}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        data = self._post_json(url, body, {})
        try:
            return str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
        except (KeyError, IndexError, TypeError) as error:
            raise CloudLLMError("Unexpected Gemini response format.") from error
