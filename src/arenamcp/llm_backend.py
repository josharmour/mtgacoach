"""Local Ollama and optional MTGA Coach Patreon custom-model backend."""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from arenamcp.settings import get_settings

logger = logging.getLogger(__name__)

MTGACOACH_ONLINE_URL = "https://api.mtgacoach.com/v1"
MTGACOACH_ONLINE_MODEL = "current"


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


@dataclass
class LLMBackend:
    """Thin OpenAI-compatible chat completions client."""

    base_url: str
    model: str
    api_key: str = ""
    provider_name: str = "ollama"
    timeout: float = 90.0

    def chat(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 2048) -> str:
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.25,
            "max_tokens": max_tokens,
        }
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "mtgacoach-open/4.2",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="ignore")[:240]
            raise RuntimeError(f"Model request failed ({exc.code}): {body or exc.reason}") from exc
        except Exception as exc:
            raise RuntimeError(f"Could not reach {self.provider_name} at {self.base_url}: {exc}") from exc

        choices = data.get("choices") or []
        if not choices:
            return ""
        choice = choices[0]
        msg = choice.get("message") or {}
        content = _THINK_BLOCK_RE.sub("", str(msg.get("content") or "")).strip()
        if not content and choice.get("finish_reason") == "length":
            raise RuntimeError(
                f"{self.model} spent all {max_tokens} tokens thinking without producing an answer."
            )
        return content


def _ollama_root(base_url: str) -> str:
    clean = (base_url or "http://localhost:11434/v1").strip().rstrip("/")
    if clean.endswith("/v1"):
        clean = clean[:-3]
    return clean


def list_ollama_models(base_url: str = "http://localhost:11434/v1", timeout: float = 3.0) -> list[str]:
    """Query local Ollama (``/api/tags``) or OpenAI-compatible (``/v1/models``, e.g. oMLX) endpoints."""
    root = _ollama_root(base_url)
    req = urllib.request.Request(f"{root}/api/tags", headers={"User-Agent": "mtgacoach-open/4.2"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = [str(m.get("name") or "") for m in data.get("models") or [] if m.get("name")]
        if models:
            return models
    except Exception as exc:
        logger.debug("Ollama /api/tags discovery failed (%s): %s", root, exc)

    # Fallback for local OpenAI-compatible servers such as oMLX / llama.cpp
    models_req = urllib.request.Request(f"{root}/v1/models", headers={"User-Agent": "mtgacoach-open/4.2"})
    try:
        with urllib.request.urlopen(models_req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [str(m.get("id") or "") for m in data.get("data") or [] if m.get("id")]
    except Exception as exc:
        logger.debug("Local /v1/models discovery failed (%s): %s", root, exc)
        return []


def create_backend(settings_override: dict[str, Any] | None = None) -> LLMBackend:
    """Create the configured LLMBackend from settings (local Ollama or Patreon custom model)."""
    s = get_settings()
    cfg = {**s.as_dict(), **(settings_override or {})}
    provider = str(cfg.get("provider") or "ollama").strip().lower()

    if provider == "mtgacoach":
        key = str(cfg.get("license_key") or "").strip()
        if not key:
            raise ValueError("Enter a Patreon license key to use the MTGA Coach custom model.")
        return LLMBackend(
            base_url=MTGACOACH_ONLINE_URL,
            model=MTGACOACH_ONLINE_MODEL,
            api_key=key,
            provider_name="MTGA Coach Custom Model",
        )

    # Default: local Ollama
    base = str(cfg.get("ollama_url") or "http://localhost:11434/v1").strip()
    if not base.rstrip("/").endswith("/v1"):
        base = base.rstrip("/") + "/v1"
    model = str(cfg.get("ollama_model") or "qwen3:8b").strip()
    return LLMBackend(
        base_url=base,
        model=model,
        api_key="ollama",
        provider_name="Ollama",
    )
