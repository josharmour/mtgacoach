"""Local Ollama/oMLX and optional MTGA Coach Pro hosted engine backend."""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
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

# Local single-slot (Ollama / oMLX / llama.cpp) safeguards:
# - Keep thinking ON for strategic and tactical calls with enough max_tokens headroom
#   so reasoning models like qwen3:8b do not truncate with empty content.
# - Bound local tactical thinking on the client side (matching Pro's 192/256 budgets)
#   because Ollama lacks a native thinking_token_budget parameter and otherwise rambles
#   for 500-1200+ thinking tokens (10-25s) per turn.
# - Give live foreground calls priority and preempt in-flight background work via SSE abort.
_LOCAL_TACTICAL_MIN_TOKENS = 2048
_LOCAL_STRATEGIC_MIN_TOKENS = 4096
_LOCAL_TACTICAL_THINKING_BUDGET = 144
_LOCAL_DRAFT_THINKING_BUDGET = 224
_LOCAL_BG_COOLDOWN_S = 25.0
_CANCELLED_BG_MSG = "[BACKEND ERROR] request cancelled (dropped)"
_CANCELLED_FG_MSG = "[BACKEND ERROR] request cancelled"

_ORIG_URLOPEN = urllib.request.urlopen


class _RequestCancelledError(Exception):
    """Internal sentinel raised when an in-flight local request is cancelled or preempted."""


class _ReasoningBudgetCapped(Exception):
    """Internal sentinel raised when local tactical SSE reasoning hits its client-side chunk cap."""

    def __init__(self, thought: str) -> None:
        super().__init__("reasoning budget reached")
        self.thought = thought


def _shutdown_socket(sock: Any) -> None:
    """Forcefully unblock a live HTTP socket so single-slot local servers cancel generation."""
    if sock is None:
        return
    with contextlib.suppress(OSError, ValueError, AttributeError):
        if isinstance(sock, socket.socket):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        else:
            sock.shutdown(socket.SHUT_RDWR)


def _parse_sse_or_json_response(
    resp: Any,
    *,
    is_cancelled: Callable[[], bool],
    deadline: float | None = None,
    sock: Any = None,
    max_reasoning_chunks: int | None = None,
) -> dict[str, Any]:
    """Read an OpenAI-compatible SSE stream (or plain JSON fallback) with per-chunk cancel, deadline & budget checks."""

    def _apply_deadline() -> None:
        if deadline is None:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise TimeoutError("Streaming response exceeded request timeout")
        if sock is not None:
            with contextlib.suppress(OSError, ValueError, AttributeError):
                sock.settimeout(max(0.1, remaining))

    content_type = ""
    headers = getattr(resp, "headers", None)
    if headers is not None:
        with contextlib.suppress(Exception):
            content_type = str(headers.get("Content-Type") or "").lower()

    if "application/json" in content_type and "text/event-stream" not in content_type:
        _apply_deadline()
        raw = resp.read()
        if is_cancelled():
            raise _RequestCancelledError()
        return json.loads(raw.decode("utf-8"))

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    reasoning_chunks = 0
    finish_reason: str | None = None
    buffered_json: list[bytes] = []
    saw_sse = False
    saw_done = False

    while True:
        if is_cancelled():
            raise _RequestCancelledError()
        _apply_deadline()
        raw_line = resp.readline()
        if is_cancelled():
            raise _RequestCancelledError()
        if not raw_line:
            break

        stripped = raw_line.strip()
        if not stripped:
            continue

        if not saw_sse and stripped.startswith(b"{"):
            buffered_json.append(raw_line)
            _apply_deadline()
            rest = resp.read()
            if is_cancelled():
                raise _RequestCancelledError()
            if rest:
                buffered_json.append(rest)
            return json.loads(b"".join(buffered_json).decode("utf-8"))

        if not stripped.startswith(b"data:"):
            continue

        saw_sse = True
        data_bytes = stripped[5:].strip()
        if data_bytes == b"[DONE]":
            saw_done = True
            break
        try:
            chunk = json.loads(data_bytes.decode("utf-8"))
        except ValueError:
            continue
        if not isinstance(chunk, dict):
            continue
        if chunk.get("error"):
            raise RuntimeError(f"Model stream error: {chunk['error']}")

        choices = chunk.get("choices") or []
        if not choices or not isinstance(choices, list):
            continue
        choice = choices[0]
        if not isinstance(choice, dict):
            continue
        if choice.get("finish_reason"):
            finish_reason = str(choice["finish_reason"])
        delta = choice.get("delta")
        if isinstance(delta, dict):
            text = delta.get("content")
            if text:
                content_parts.append(str(text))
            reasoning = delta.get("reasoning") or delta.get("reasoning_content")
            if reasoning:
                reasoning_parts.append(str(reasoning))
                reasoning_chunks += 1
                if (
                    max_reasoning_chunks is not None
                    and max_reasoning_chunks > 0
                    and not content_parts
                    and reasoning_chunks >= max_reasoning_chunks
                ):
                    _shutdown_socket(sock)
                    raise _ReasoningBudgetCapped("".join(reasoning_parts).strip())
        else:
            msg = choice.get("message")
            if isinstance(msg, dict) and msg.get("content"):
                content_parts.append(str(msg["content"]))

    if is_cancelled():
        raise _RequestCancelledError()
    if saw_sse and not saw_done and not finish_reason and not content_parts:
        raise RuntimeError("Incomplete model stream (connection closed before completion)")

    message: dict[str, Any] = {"content": "".join(content_parts)}
    if reasoning_parts:
        message["reasoning"] = "".join(reasoning_parts)
    return {
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": message,
            }
        ]
    }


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
    """OpenAI-compatible chat completions client for local Ollama/oMLX or MTGA Coach Pro hosted engine."""

    base_url: str
    model: str
    api_key: str = ""
    provider_name: str = "ollama"
    timeout: float = 90.0
    prompt_profile: str = "local_compact"
    enable_thinking: bool = True
    local_bg_cooldown_s: float = _LOCAL_BG_COOLDOWN_S
    local_tactical_thinking_budget: int = _LOCAL_TACTICAL_THINKING_BUDGET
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
    _slot_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    _fg_inflight: int = field(default=0, init=False, repr=False, compare=False)
    _fg_last_done: float = field(default=0.0, init=False, repr=False, compare=False)
    _active_bg_events: set[threading.Event] = field(
        default_factory=set, init=False, repr=False, compare=False
    )
    _active_bg_sockets: set[Any] = field(default_factory=set, init=False, repr=False, compare=False)
    _active_tactical_sockets: set[Any] = field(default_factory=set, init=False, repr=False, compare=False)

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

    # ── Local single-slot foreground priority & cancellation helpers ──

    def is_foreground_busy(self) -> bool:
        """True when a local foreground call is running or recently finished (cooldown window)."""
        if self._is_online:
            return False
        with self._slot_lock:
            if self._fg_inflight > 0:
                return True
            if self._fg_last_done > 0.0 and self.local_bg_cooldown_s > 0.0:
                return (time.monotonic() - self._fg_last_done) < self.local_bg_cooldown_s
            return False

    def _preempt_local_background(self) -> None:
        """Abort any in-flight local background request so live tactical advice takes slot 0 immediately."""
        if self._is_online:
            return
        with self._slot_lock:
            for ev in self._active_bg_events:
                ev.set()
            socks = list(self._active_bg_sockets)
        for sock in socks:
            _shutdown_socket(sock)

    def abort_tactical(self) -> None:
        """Abort any in-flight cancellable local tactical HTTP socket when a turn/decision becomes stale."""
        if self._is_online:
            return
        with self._slot_lock:
            if self._active_tactical_cancel is not None:
                self._active_tactical_cancel.set()
            socks = list(self._active_tactical_sockets)
        for sock in socks:
            _shutdown_socket(sock)

    def abort_all(self) -> None:
        """Abort all in-flight local tactical and background sockets (used on clean shutdown)."""
        self.abort_tactical()
        self._preempt_local_background()

    @contextlib.contextmanager
    def foreground_priority(self) -> Iterator[None]:
        """Reserve local single-slot priority for a live foreground coaching/Q&A call (re-entrant)."""
        if self._is_online:
            yield
            return
        with self._slot_lock:
            self._fg_inflight += 1
            for ev in self._active_bg_events:
                ev.set()
            socks = list(self._active_bg_sockets)
        for sock in socks:
            _shutdown_socket(sock)
        try:
            yield
        finally:
            with self._slot_lock:
                self._fg_inflight = max(0, self._fg_inflight - 1)
                if self._fg_inflight == 0:
                    self._fg_last_done = time.monotonic()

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

        is_game_plan = call_class == _GAME_PLAN_CALL_CLASS
        is_strategic = is_game_plan or (call_class in _STRATEGIC_CALL_CLASSES)

        if self._is_online:
            if call_class:
                headers["X-MTGACoach-Call-Class"] = call_class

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
        else:
            # Local Ollama / oMLX / llama.cpp:
            # - Keep thinking ON for all strategic and tactical calls with enough max_tokens headroom
            #   so reasoning models (e.g. qwen3:8b) never truncate mid-thought with empty content.
            # - Honor explicit enable_thinking=False only on non-strategic calls.
            if enable_thinking is False and not is_strategic:
                payload["reasoning_effort"] = "none"
            elif is_strategic:
                payload["max_tokens"] = max(effective_max, _LOCAL_STRATEGIC_MIN_TOKENS)
            elif call_class:
                payload["max_tokens"] = max(effective_max, _LOCAL_TACTICAL_MIN_TOKENS)

        return payload, headers

    def _send_streaming_http(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        *,
        timeout_s: float,
        is_background: bool,
        cancel_events: tuple[threading.Event, ...],
        max_reasoning_chunks: int | None = None,
    ) -> dict[str, Any]:
        """Execute a cancellable streaming HTTP request to a local OpenAI-compatible server."""

        def _is_cancelled() -> bool:
            return any(ev.is_set() for ev in cancel_events)

        deadline = time.monotonic() + max(0.1, float(timeout_s))
        stream_payload = dict(payload)
        stream_payload["stream"] = True
        stream_headers = dict(headers)
        stream_headers["Connection"] = "close"
        track_tactical_socket = (not is_background) and bool(cancel_events)

        def _attempt(
            scheme: str,
            host: str,
            port: int,
            path: str,
            body_dict: dict[str, Any],
            *,
            reasoning_cap: int | None = None,
        ) -> tuple[int, str, dict[str, Any] | None]:
            if _is_cancelled():
                raise _RequestCancelledError()
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise TimeoutError(f"Request timed out after {timeout_s:.1f}s")

            conn: http.client.HTTPConnection
            if scheme == "https":
                conn = http.client.HTTPSConnection(
                    host,
                    port,
                    timeout=max(0.1, remaining),
                    context=ssl.create_default_context(),
                )
            else:
                conn = http.client.HTTPConnection(host, port, timeout=max(0.1, remaining))

            sock_set = (
                self._active_bg_sockets
                if is_background
                else (self._active_tactical_sockets if track_tactical_socket else None)
            )
            registered_sock: Any = None
            try:
                conn.connect()
                registered_sock = conn.sock
                if registered_sock is not None:
                    with self._slot_lock:
                        if _is_cancelled() or (is_background and self._fg_inflight > 0):
                            _shutdown_socket(registered_sock)
                            registered_sock = None
                            raise _RequestCancelledError()
                        if sock_set is not None:
                            sock_set.add(registered_sock)

                body_bytes = json.dumps(body_dict).encode("utf-8")
                conn.request("POST", path, body=body_bytes, headers=stream_headers)
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise TimeoutError(f"Request timed out after {timeout_s:.1f}s")
                if registered_sock is not None:
                    with contextlib.suppress(OSError, ValueError, AttributeError):
                        registered_sock.settimeout(max(0.1, remaining))

                resp = conn.getresponse()
                if _is_cancelled():
                    raise _RequestCancelledError()
                if resp.status < 200 or resp.status >= 300:
                    err_body = resp.read(240).decode("utf-8", errors="ignore")
                    return resp.status, err_body or resp.reason, None
                data = _parse_sse_or_json_response(
                    resp,
                    is_cancelled=_is_cancelled,
                    deadline=deadline,
                    sock=registered_sock,
                    max_reasoning_chunks=reasoning_cap,
                )
                return resp.status, "", data
            except (_RequestCancelledError, _ReasoningBudgetCapped):
                raise
            except Exception as exc:
                if _is_cancelled():
                    raise _RequestCancelledError() from exc
                raise
            finally:
                if registered_sock is not None and sock_set is not None:
                    with self._slot_lock:
                        sock_set.discard(registered_sock)
                with contextlib.suppress(Exception):
                    conn.close()

        recorded_failure = False
        try:
            parsed = urllib.parse.urlparse(url)
            scheme = parsed.scheme.lower()
            host = parsed.hostname or "localhost"
            port = parsed.port or (443 if scheme == "https" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"

            active_payload = stream_payload
            try:
                status, err_body, data = _attempt(
                    scheme,
                    host,
                    port,
                    path,
                    active_payload,
                    reasoning_cap=max_reasoning_chunks,
                )
                if status == 400 and (
                    "response_format" in active_payload or "reasoning_effort" in active_payload
                ):
                    active_payload = {
                        k: v
                        for k, v in active_payload.items()
                        if k not in ("response_format", "reasoning_effort")
                    }
                    r_status, r_err, r_data = _attempt(
                        scheme,
                        host,
                        port,
                        path,
                        active_payload,
                        reasoning_cap=max_reasoning_chunks,
                    )
                    if 200 <= r_status < 300 and r_data is not None:
                        return r_data
                    status, err_body, data = r_status, r_err, r_data
            except _ReasoningBudgetCapped as capped:
                # Pass 2: Close the bounded thought cleanly using the exact KV-cached prompt prefix.
                if _is_cancelled():
                    raise _RequestCancelledError() from capped
                final_payload = dict(active_payload)
                msgs = [dict(m) for m in (final_payload.get("messages") or [])]
                if msgs:
                    last_content = str(msgs[-1].get("content") or "")
                    thought_text = capped.thought.strip()
                    if thought_text:
                        msgs[-1]["content"] = (
                            f"{last_content}\n\n[Reasoning notes completed:\n{thought_text}\n]\n"
                            "Output ONLY the final answer now."
                        )
                    else:
                        msgs[-1]["content"] = f"{last_content}\n\nOutput ONLY the final answer now."
                final_payload["messages"] = msgs
                final_payload["reasoning_effort"] = "none"
                base_max_tokens = int(active_payload.get("max_tokens") or _LOCAL_TACTICAL_MIN_TOKENS)
                final_payload["max_tokens"] = min(base_max_tokens, 1024)
                status, err_body, data = _attempt(
                    scheme,
                    host,
                    port,
                    path,
                    final_payload,
                    reasoning_cap=None,
                )
                if status == 400 and (
                    "response_format" in final_payload or "reasoning_effort" in final_payload
                ):
                    retry_final = {
                        k: v
                        for k, v in final_payload.items()
                        if k not in ("response_format", "reasoning_effort")
                    }
                    # Restore headroom when reasoning_effort="none" is rejected so servers that
                    # keep thinking enabled do not truncate with empty content.
                    retry_final["max_tokens"] = max(base_max_tokens, _LOCAL_TACTICAL_MIN_TOKENS)
                    r_status, r_err, r_data = _attempt(
                        scheme,
                        host,
                        port,
                        path,
                        retry_final,
                        reasoning_cap=None,
                    )
                    if 200 <= r_status < 300 and r_data is not None:
                        return r_data
                    status, err_body, data = r_status, r_err, r_data
                if status < 200 or status >= 300 or data is None:
                    err_msg = f"Model request failed ({status}): {err_body}"
                    self._record_failure(err_msg)
                    recorded_failure = True
                    raise RuntimeError(err_msg) from capped
                return data

            if status < 200 or status >= 300 or data is None:
                err_msg = f"Model request failed ({status}): {err_body}"
                self._record_failure(err_msg)
                recorded_failure = True
                raise RuntimeError(err_msg)
            return data
        except _RequestCancelledError:
            raise
        except RuntimeError as exc:
            if not recorded_failure:
                self._record_failure(str(exc))
            raise
        except Exception as exc:
            err_msg = f"Could not reach {self.provider_name} at {self.base_url}: {exc}"
            self._record_failure(err_msg)
            raise RuntimeError(err_msg) from exc

    def _send_request(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
        *,
        timeout_s: float,
        is_background: bool = False,
        cancel_events: tuple[threading.Event, ...] = (),
        use_streaming: bool = False,
        max_reasoning_chunks: int | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        if (
            use_streaming
            and not self._is_online
            and urllib.request.urlopen is _ORIG_URLOPEN
            and url.lower().startswith(("http://", "https://"))
        ):
            return self._send_streaming_http(
                url,
                payload,
                headers,
                timeout_s=timeout_s,
                is_background=is_background,
                cancel_events=cancel_events,
                max_reasoning_chunks=max_reasoning_chunks,
            )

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
            # Local OpenAI-compatible backends (older Ollama models) sometimes reject optional keys.
            if (
                exc.code == 400
                and not self._is_online
                and ("response_format" in payload or "reasoning_effort" in payload)
            ):
                retry_payload = {
                    k: v for k, v in payload.items() if k not in ("response_format", "reasoning_effort")
                }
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
        """Attach or clear a cancellation event for an in-flight tactical advice/mulligan call."""
        with self._slot_lock:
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
        del first_token_timeout_s
        effective_cancel = cancel_event
        if effective_cancel is None and call_class in ("coach.advice", "decision.mulligan"):
            with self._slot_lock:
                effective_cancel = self._active_tactical_cancel
        if effective_cancel is not None and effective_cancel.is_set():
            return _CANCELLED_FG_MSG

        is_background = bool(call_class and call_class.startswith("background.")) or bool(
            kwargs.get("background")
        )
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

        if is_background and not self._is_online and self.is_foreground_busy():
            return _CANCELLED_BG_MSG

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

        is_strategic = (call_class == _GAME_PLAN_CALL_CLASS) or (call_class in _STRATEGIC_CALL_CLASSES)
        local_reasoning_cap: int | None = None
        if (
            not self._is_online
            and not is_background
            and not is_strategic
            and enable_thinking is not False
            and self.local_tactical_thinking_budget > 0
        ):
            if (
                thinking_token_budget is not None
                and not isinstance(thinking_token_budget, bool)
                and int(thinking_token_budget) > 0
            ):
                local_reasoning_cap = max(64, min(512, int(thinking_token_budget)))
            elif call_class in ("coach.sideboard", "draft.pick"):
                local_reasoning_cap = max(self.local_tactical_thinking_budget, _LOCAL_DRAFT_THINKING_BUDGET)
            else:
                local_reasoning_cap = self.local_tactical_thinking_budget

        def _execute(preempt_ev: threading.Event | None = None) -> str:
            if effective_cancel is not None and effective_cancel.is_set():
                return _CANCELLED_FG_MSG
            if preempt_ev is not None and preempt_ev.is_set():
                return _CANCELLED_BG_MSG
            cancel_tuple = tuple(ev for ev in (effective_cancel, preempt_ev) if ev is not None)
            try:
                data = self._send_request(
                    payload,
                    headers,
                    timeout_s=effective_timeout,
                    is_background=is_background,
                    cancel_events=cancel_tuple,
                    use_streaming=not self._is_online,
                    max_reasoning_chunks=local_reasoning_cap,
                )
                if preempt_ev is not None and preempt_ev.is_set():
                    return _CANCELLED_BG_MSG
                if effective_cancel is not None and effective_cancel.is_set():
                    return _CANCELLED_FG_MSG
                return self._extract_content(data, max_tokens=int(payload["max_tokens"]))
            except _RequestCancelledError:
                if preempt_ev is not None and preempt_ev.is_set():
                    return _CANCELLED_BG_MSG
                return _CANCELLED_FG_MSG
            except Exception as exc:
                if raise_on_error:
                    raise
                return f"[BACKEND ERROR] {exc}"

        if is_background:
            with self._background_lock:
                if not self._is_online:
                    preempt_ev = threading.Event()
                    with self._slot_lock:
                        if self._fg_inflight > 0 or (
                            self._fg_last_done > 0.0
                            and self.local_bg_cooldown_s > 0.0
                            and (time.monotonic() - self._fg_last_done) < self.local_bg_cooldown_s
                        ):
                            return _CANCELLED_BG_MSG
                        self._active_bg_events.add(preempt_ev)
                    try:
                        return _execute(preempt_ev)
                    finally:
                        with self._slot_lock:
                            self._active_bg_events.discard(preempt_ev)
                return _execute()

        if not self._is_online:
            with self.foreground_priority():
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
    """Create the configured LLMBackend from settings (local Ollama/oMLX/llama.cpp or MTGA Coach Pro)."""
    s = get_settings()
    cfg = {**s.as_dict(), **(settings_override or {})}
    provider = str(cfg.get("provider") or "ollama").strip().lower()
    profile = resolve_prompt_profile(provider, cfg.get("prompt_profile", "auto"))

    if provider == "mtgacoach":
        key = str(cfg.get("license_key") or "").strip()
        if not key:
            raise ValueError("Enter a Pro trial or Patreon license key to use the MTGA Coach hosted engine.")
        return LLMBackend(
            base_url=MTGACOACH_ONLINE_URL,
            model=MTGACOACH_ONLINE_MODEL,
            api_key=key,
            provider_name="MTGA Coach Pro (Hosted)",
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
