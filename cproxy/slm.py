"""Ollama SLM adapter.

A thin wrapper around Ollama's HTTP API with:
- model + token-budget awareness pulled from :class:`~cproxy.config.Config`,
- a connectivity probe, and
- graceful degradation: when Ollama is unreachable and
  ``offline_fallback`` is enabled, callers can detect ``available == False``
  and use heuristic (non-LLM) summarization instead of crashing.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import List, Optional

import requests

from .config import Config
from .logging_setup import get_logger
from .utils import eprint

log = get_logger("slm")


class SLMError(RuntimeError):
    """Raised for unrecoverable SLM errors when no fallback is allowed."""


@dataclass
class SLMResult:
    text: str
    used_model: bool  # True if the LLM produced this; False if a fallback did.


class SLM:
    def __init__(self, config: Config):
        self.config = config
        self.host = str(config.ollama_host).rstrip("/")
        self.model = config.model
        self.timeout = int(config.request_timeout)
        self._available: Optional[bool] = None

    # ---------------------------------------------------------------- probing
    def available(self) -> bool:
        """Return True if the Ollama server responds. Cached per instance."""
        if self._available is not None:
            return self._available
        try:
            resp = requests.get(f"{self.host}/api/tags", timeout=5)
            self._available = resp.status_code == 200
        except requests.RequestException:
            self._available = False
        log.info("ollama %s at %s (model=%s)",
                 "reachable" if self._available else "UNREACHABLE", self.host, self.model)
        return self._available

    def model_present(self) -> bool:
        """Return True if the configured model is pulled locally."""
        try:
            resp = requests.get(f"{self.host}/api/tags", timeout=5)
            if resp.status_code != 200:
                return False
            names = [m.get("name", "") for m in resp.json().get("models", [])]
            base = self.model.split(":")[0]
            return any(n == self.model or n.split(":")[0] == base for n in names)
        except requests.RequestException:
            return False

    # ------------------------------------------------------------- generation
    def generate(self, prompt: str, system: Optional[str] = None) -> SLMResult:
        """Single-turn generation. Falls back to empty text when unavailable."""
        if not self.available():
            if self.config.offline_fallback:
                return SLMResult(text="", used_model=False)
            raise SLMError(
                f"Ollama is not reachable at {self.host}. Start it with 'ollama serve' "
                f"or set offline_fallback: true."
            )

        payload = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": float(self.config.temperature)},
        }
        if system:
            payload["system"] = system
        log.info("generate -> model=%s prompt_chars=%d", self.model, len(prompt))
        started = time.perf_counter()
        try:
            resp = requests.post(
                f"{self.host}/api/generate", json=payload, timeout=self.timeout
            )
            if resp.status_code == 404:
                eprint(
                    f"[cproxy] model '{self.model}' not found. Pull it with "
                    f"'ollama pull {self.model}'."
                )
                if self.config.offline_fallback:
                    return SLMResult(text="", used_model=False)
                raise SLMError(f"Model '{self.model}' not available.")
            resp.raise_for_status()
            data = resp.json()
            text = data.get("response", "").strip()
            log.info("generate done in %.2fs -> response_chars=%d",
                     time.perf_counter() - started, len(text))
            return SLMResult(text=text, used_model=True)
        except requests.RequestException as exc:
            log.warning("generate failed after %.2fs: %s", time.perf_counter() - started, exc)
            if self.config.offline_fallback:
                eprint(f"[cproxy] SLM request failed ({exc}); using fallback.")
                return SLMResult(text="", used_model=False)
            raise SLMError(str(exc)) from exc

    def chat(self, messages: List[dict]) -> SLMResult:
        """Multi-turn chat. ``messages`` are {'role', 'content'} dicts."""
        if not self.available():
            if self.config.offline_fallback:
                return SLMResult(text="", used_model=False)
            raise SLMError(f"Ollama is not reachable at {self.host}.")
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": float(self.config.temperature)},
        }
        try:
            resp = requests.post(
                f"{self.host}/api/chat", json=payload, timeout=self.timeout
            )
            resp.raise_for_status()
            data = resp.json()
            return SLMResult(
                text=data.get("message", {}).get("content", "").strip(),
                used_model=True,
            )
        except requests.RequestException as exc:
            if self.config.offline_fallback:
                return SLMResult(text="", used_model=False)
            raise SLMError(str(exc)) from exc

    def status(self) -> dict:
        return {
            "host": self.host,
            "model": self.model,
            "available": self.available(),
            "model_present": self.model_present() if self.available() else False,
        }
