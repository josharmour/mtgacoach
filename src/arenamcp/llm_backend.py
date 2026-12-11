"""Local Ollama/oMLX and optional MTGA Coach Patreon custom-model backend."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from arenamcp.settings import get_settings

logger = logging.getLogger(__name__)

MTGACOACH_ONLINE_URL = "https://api.mtgacoach.com/v1"
MTGACOACH_ONLINE_MODEL = "current"
MTGACOACH_STRATEGIC_MODEL = "current-strategic"
MTGACOACH_MTGA_STRATEGIC_MODEL = "current-mtga-strategic"

_STRATEGIC_CALL_CLASSES = frozenset(
    {
        "background.deck_playbook",
        "background.deck_study",
        "background.win_plan",
        "background.set_primer",
        "draft.build",
        "coach.postmatch",
    }
)
_GAME_PLAN_CALL_CLASS = "background.game_plan"

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CHANNEL_THOUGHT_RE = re.compile(r"<\|channel>thought.*?<channel\|>", re.DOTALL | re.IGNORECASE)
_UNCLOSED_THINK_RE = re.compile(r"<(?:think|\|channel>thought).*", re.DOTALL | re.IGNORECASE)

_CIRCUIT_OPEN_AFTER_FAILURES = 4
_CIRCUIT_COOLDOWN_S = 30.0
_BACKGROUND_BLOCK_AFTER_FAILURES = 2


def strip_thinking_blocks(text: str) -> str:
    """Remove model thought tags (<think>...</think> and <|channel>thought...<channel|>)."""
    cleaned = _THINK_BLOCK_RE.sub("", text or "")
    cleaned = _CHANNEL_THOUGHT_RE.sub("", cleaned)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    return cleaned.strip()


def resolve_prompt_profile(provider: str, setting_value: Any = "auto") -> str:
    """Resolve effective prompt profile ('local_compact' or 'hosted_full')."""
    raw = str(setting_value or "auto").strip().lower()
    if raw in ("compact", "local_compact"):
        return "local_compact"
    if raw in ("full", "hosted_full"):
        return "hosted_full"
    return "hosted_full" if str(provider or "").strip().lower() == "mtgacoach" else "local_compact"


def _is_hosted_gateway_url(base_url: str) -> bool:
    return "api.mtgacoach.com" in str(base_url or "").strip().lower()


@dataclass
class LLMBackend:
    """OpenAI-compatible chat completions client for local Ollama/oMLX or Patreon hosted models."""

    base_url: str
    model: str
    api_key: str = ""
    provider_name: str = "ollama"
    timeout: float = 90.0
    prompt_profile: str = "local_compact"
    enable_thinking: bool = True
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    _consecutive_failures: int = field(default=0, init=False, repr=False, compare=False)
    _circuit_open_until: float = field(default=0.0, init=False, repr=False, compare=False)
    _last_error: str = field(default="", init=False, repr=False, compare=False)
    _background_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )
    _active_tactical_cancel: threading.Event | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def model_name(self) -> str:
        return self.model

    @property
    def timeout_s(self) -> float:
        return self.timeout

    @property
    def _base_url(self) -> str:
        return self.base_url

    @property
    def _is_online(self) -> bool:
        return _is_hosted_gateway_url(self.base_url) or self.provider_name.lower().startswith("mtga coach")

    # ── Circuit breaker health interface expected by Shared Core ──

    def available(self) -> bool:
        with self._lock:
            if self._circuit_open_until <= 0.0:
                return True
            if time.monotonic() >= self._circuit_open_until:
                self._circuit_open_until = 0.0
                return True
            return False

    def background_blocked(self) -> bool:
        if not self.available():
            return True
        with self._lock:
            return self._consecutive_failures >= _BACKGROUND_BLOCK_AFTER_FAILURES

    def circuit_snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            retry_in = max(0.0, self._circuit_open_until - now) if self._circuit_open_until > now else 0.0
            return {
                "state": "open" if retry_in > 0 else "closed",
                "consecutive_failures": self._consecutive_failures,
                "retry_in_s": round(retry_in, 1),
                "last_error": self._last_error,
            }

    def _record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._circuit_open_until = 0.0
            self._last_error = ""

    def _record_failure(self, err: str) -> None:
        with self._lock:
            self._consecutive_failures += 1
            self._last_error = err[:240]
            if self._consecutive_failures >= _CIRCUIT_OPEN_AFTER_FAILURES:
                self._circuit_open_until = time.monotonic() + _CIRCUIT_COOLDOWN_S

    # ── Routing & payload helpers ──

    def _route_model(self, call_class: str | None) -> str:
        if not self._is_online or not call_class:
            return self.model
        if self.model != MTGACOACH_ONLINE_MODEL:
            return self.model
        if call_class == _GAME_PLAN_CALL_CLASS:
            return MTGACOACH_MTGA_STRATEGIC_MODEL
        if call_class in _STRATEGIC_CALL_CLASSES:
            return MTGACOACH_STRATEGIC_MODEL
        return self.model

    def _build_payload(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int,
        temperature: float,
        call_class: str | None,
        priority: int | None,
        enable_thinking: bool | None,
        reasoning_effort: str | int | None,
        thinking_token_budget: int | None,
        response_format: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        routed_model = self._route_model(call_class)
        effective_max = max(1, int(max_tokens or 2048))

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "mtgacoach-open/5.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload: dict[str, Any] = {
            "model": routed_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": effective_max,
        }

        if response_format is not None:
            payload["response_format"] = response_format

        if self._is_online:
            if call_class:
                headers["X-MTGACoach-Call-Class"] = call_class

            is_game_plan = call_class == _GAME_PLAN_CALL_CLASS
            is_strategic = is_game_plan or (call_class in _STRATEGIC_CALL_CLASSES)

            # Strategic calls keep thinking ON and control latency with native token budgets.
            budget: int | None = None
            if (
                thinking_token_budget is not None
                and not isinstance(thinking_token_budget, bool)
                and int(thinking_token_budget) > 0
            ):
                budget = int(thinking_token_budget)
            elif is_game_plan:
                budget = 768

            if is_game_plan:
                budget = max(128, min(1024, budget or 768))
                payload["max_tokens"] = max(effective_max, 3500)
                payload["thinking_token_budget"] = budget
                payload["chat_template_kwargs"] = {"enable_thinking": True}
            elif is_strategic:
                if budget is not None:
                    payload["thinking_token_budget"] = max(128, min(2048, budget))
                    payload["max_tokens"] = max(effective_max, payload["thinking_token_budget"] + 768)
                else:
                    payload["max_tokens"] = max(effective_max, 3500)
                payload["chat_template_kwargs"] = {"enable_thinking": True}
            else:
                if enable_thinking is False:
                    payload["chat_template_kwargs"] = {"enable_thinking": False}
                else:
                    if budget is None:
                        budget = 256 if call_class in ("coach.sideboard", "draft.pick") else 192
                    clamped = max(64, min(512, budget))
                    payload["thinking_token_budget"] = clamped
                    payload["max_tokens"] = max(effective_max, 1024, clamped + 768)
                    payload["chat_template_kwargs"] = {"enable_thinking": True}

            if priority is not None and not isinstance(priority, bool):
                payload["priority"] = int(priority)
            elif call_class and call_class.startswith("background."):
                payload["priority"] = 10

            if reasoning_effort is not None and not is_strategic:
                payload["reasoning_effort"] = reasoning_effort

        return payload, headers

    def _send_request(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="ignore")[:240]
            # Local OpenAI-compatible backends (older Ollama models) sometimes reject json_schema/json_object.
            if exc.code == 400 and not self._is_online and "response_format" in payload:
                retry_payload = {k: v for k, v in payload.items() if k != "response_format"}
                retry_req = urllib.request.Request(
                    url,
                    data=json.dumps(retry_payload).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(retry_req, timeout=timeout_s) as resp:
                        return json.loads(resp.read().decode("utf-8"))
                except Exception:
                    pass
            err_msg = f"Model request failed ({exc.code}): {body or exc.reason}"
            self._record_failure(err_msg)
            raise RuntimeError(err_msg) from exc
        except Exception as exc:
            err_msg = f"Could not reach {self.provider_name} at {self.base_url}: {exc}"
            self._record_failure(err_msg)
            raise RuntimeError(err_msg) from exc

    def _extract_content(self, data: dict[str, Any], *, max_tokens: int) -> str:
        choices = data.get("choices") or []
        if not choices:
            return ""
        choice = choices[0]
        msg = choice.get("message") or {}
        content = strip_thinking_blocks(str(msg.get("content") or ""))
        if not content and choice.get("finish_reason") == "length":
            raise RuntimeError(
                f"{self.model} spent all {max_tokens} tokens thinking without producing an answer."
            )
        self._record_success()
        return content

    def chat(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 2048) -> str:
        """Simple chat completion entrypoint (preserved for direct callers and tests)."""
        payload, headers = self._build_payload(
            system_prompt,
            user_prompt,
            max_tokens=max_tokens,
            temperature=0.25,
            call_class=None,
            priority=None,
            enable_thinking=None,
            reasoning_effort=None,
            thinking_token_budget=None,
            response_format=None,
        )
        data = self._send_request(payload, headers, timeout_s=self.timeout)
        return self._extract_content(data, max_tokens=int(payload["max_tokens"]))

    def set_tactical_cancel_event(self, cancel_event: threading.Event | None) -> None:
        """Attach or clear a cancellation event for an in-flight tactical ``coach.advice`` call."""
        self._active_tactical_cancel = cancel_event

    def complete(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 2048,
        *,
        temperature: float = 0.25,
        call_class: str | None = None,
        priority: int | None = None,
        enable_thinking: bool | None = None,
        reasoning_effort: str | int | None = None,
        thinking_token_budget: int | None = None,
        response_format: dict[str, Any] | None = None,
        request_timeout_s: float | None = None,
        first_token_timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
        raise_on_error: bool = False,
        **kwargs: Any,
    ) -> str:
        """Shared Core completion interface with call-class routing and thinking-budget support."""
        del first_token_timeout_s, kwargs
        effective_cancel = cancel_event
        if effective_cancel is None and call_class == "coach.advice":
            effective_cancel = self._active_tactical_cancel
        if effective_cancel is not None and effective_cancel.is_set():
            return "[BACKEND ERROR] request cancelled"

        is_background = bool(call_class and call_class.startswith("background."))
        if is_background and self.background_blocked():
            return "[BACKEND ERROR] model server unavailable (backend down; background call skipped)"
        if not self.available():
            snap = self.circuit_snapshot()
            return (
                f"[BACKEND ERROR] model server unavailable "
                f"(circuit open; retry in {int(snap.get('retry_in_s', 0))}s)"
            )

        # Allow test subclasses overriding only chat() to work seamlessly with Core CoachEngine.
        if type(self).chat is not LLMBackend.chat:
            try:
                return self.chat(system_prompt, user_message, max_tokens=max_tokens)
            except Exception as exc:
                if raise_on_error:
                    raise
                return f"[BACKEND ERROR] {exc}"

        effective_timeout = float(request_timeout_s) if request_timeout_s else self.timeout
        payload, headers = self._build_payload(
            system_prompt,
            user_message,
            max_tokens=max_tokens,
            temperature=temperature,
            call_class=call_class,
            priority=priority,
            enable_thinking=enable_thinking,
            reasoning_effort=reasoning_effort,
            thinking_token_budget=thinking_token_budget,
            response_format=response_format,
        )

        def _execute() -> str:
            if effective_cancel is not None and effective_cancel.is_set():
                return "[BACKEND ERROR] request cancelled"
            try:
                data = self._send_request(payload, headers, timeout_s=effective_timeout)
                if effective_cancel is not None and effective_cancel.is_set():
                    return "[BACKEND ERROR] request cancelled"
                return self._extract_content(data, max_tokens=int(payload["max_tokens"]))
            except Exception as exc:
                if raise_on_error:
                    raise
                return f"[BACKEND ERROR] {exc}"

        if is_background:
            with self._background_lock:
                return _execute()
        return _execute()


def _ollama_root(base_url: str) -> str:
    clean = (base_url or "http://localhost:11434/v1").strip().rstrip("/")
    if clean.endswith("/v1"):
        clean = clean[:-3]
    return clean


def list_ollama_models(
    base_url: str = "http://localhost:11434/v1",
    timeout: float = 3.0,
    api_key: str = "",
) -> list[str]:
    """Query local Ollama (``/api/tags``) or OpenAI-compatible (``/v1/models``, e.g. oMLX / llama.cpp)."""
    root = _ollama_root(base_url)
    headers = {"User-Agent": "mtgacoach-open/5.0"}
    clean_key = str(api_key or "").strip()
    if clean_key:
        headers["Authorization"] = f"Bearer {clean_key}"

    req = urllib.request.Request(f"{root}/api/tags", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = [str(m.get("name") or "") for m in data.get("models") or [] if m.get("name")]
        if models:
            return models
    except Exception as exc:
        logger.debug("Ollama /api/tags discovery failed (%s): %s", root, exc)

    # Fallback for local OpenAI-compatible servers such as oMLX / llama.cpp / LM Studio
    models_req = urllib.request.Request(f"{root}/v1/models", headers=headers)
    try:
        with urllib.request.urlopen(models_req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [str(m.get("id") or "") for m in data.get("data") or [] if m.get("id")]
    except Exception as exc:
        logger.debug("Local /v1/models discovery failed (%s): %s", root, exc)
        return []


def create_backend(settings_override: dict[str, Any] | None = None) -> LLMBackend:
    """Create the configured LLMBackend from settings (local Ollama/oMLX/llama.cpp or Patreon custom model)."""
    s = get_settings()
    cfg = {**s.as_dict(), **(settings_override or {})}
    provider = str(cfg.get("provider") or "ollama").strip().lower()
    profile = resolve_prompt_profile(provider, cfg.get("prompt_profile", "auto"))

    if provider == "mtgacoach":
        key = str(cfg.get("license_key") or "").strip()
        if not key:
            raise ValueError("Enter a Patreon license key to use the MTGA Coach custom model.")
        return LLMBackend(
            base_url=MTGACOACH_ONLINE_URL,
            model=MTGACOACH_ONLINE_MODEL,
            api_key=key,
            provider_name="MTGA Coach Custom Model",
            prompt_profile=profile,
        )

    # Default: local Ollama / oMLX / llama.cpp
    base = str(cfg.get("ollama_url") or "http://localhost:11434/v1").strip()
    if not base.rstrip("/").endswith("/v1"):
        base = base.rstrip("/") + "/v1"
    model = str(cfg.get("ollama_model") or "qwen3:8b").strip()
    local_key = str(cfg.get("local_api_key") or "").strip()
    return LLMBackend(
        base_url=base,
        model=model,
        api_key=local_key or "ollama",
        provider_name="Ollama",
        prompt_profile=profile,
    )
