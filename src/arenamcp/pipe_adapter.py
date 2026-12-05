"""Pipe-based UI adapter for headless operation with a native GUI frontend.

Writes JSON lines to stdout (coach -> GUI) and reads JSON lines from stdin
(GUI -> coach). Used by the desktop app to keep the coaching engine isolated
from the UI process.
"""

from __future__ import annotations

import ast
import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Any

from arenamcp.backend_health import (
    BACKEND_ERROR_PREFIX,
    LOCAL_FALLBACK_PREFIX,
    is_backend_error_text,
    is_local_fallback_text,
)

if TYPE_CHECKING:
    from arenamcp.standalone import StandaloneCoach

logger = logging.getLogger(__name__)

# Backend-health tags are bracketed like Rich markup but are *content*, not
# formatting: `[BACKEND ERROR]` / `[LOCAL FALLBACK]` exist precisely so the
# user can see that the text did not come from the LLM. The markup stripper
# used to eat them (they match `[a-zA-Z_][a-zA-Z0-9_ ...]*`), so the desktop
# UI never displayed a single one. Guard them explicitly.
_HEALTH_TAGS = (BACKEND_ERROR_PREFIX, LOCAL_FALLBACK_PREFIX)
_HEALTH_TAG_GUARD = "".join(f"(?!{re.escape(tag)})" for tag in _HEALTH_TAGS)

# Regex to strip Textual/Rich markup tags like [bold], [red], [/], [link=...]
_MARKUP_RE = re.compile(_HEALTH_TAG_GUARD + r"\[/?[a-zA-Z_][a-zA-Z0-9_ =.:#/\"'-]*\]|\[/\]")
_ISSUE_URL_RE = re.compile(r"/issues/(\d+)(?:$|[?#])")


def strip_markup(text: str) -> str:
    """Remove Rich/Textual markup tags from text, preserving health tags.

    ``[BACKEND ERROR]`` and ``[LOCAL FALLBACK]`` survive this pass — they are
    the whole point of the backend-health work and must reach the GUI.
    """
    return _MARKUP_RE.sub("", text).strip()


def health_tag_of(text: str) -> str:
    """Structured health marker for a piece of coach text.

    Returns ``"backend_error"``, ``"local_fallback"`` or ``""``. Emitted
    alongside the text so the UI can badge the message without re-parsing
    the prefix (and so the marker survives even if some other layer strips
    the bracketed tag).
    """
    if is_backend_error_text(text):
        return "backend_error"
    if is_local_fallback_text(text):
        return "local_fallback"
    return ""


def _spoken_model_name(model) -> str:
    """A model id as a short spoken sentence ("or-gemma-4-26b" -> "Model: OpenRouter gemma 4 26b")."""
    name = str(model or "default").strip()
    if name.lower().startswith("or-"):
        name = "OpenRouter " + name[3:]
    return "Model: " + name.replace("-", " ").replace("_", " ")


_PROXY_METRICS_MARKER = "[PROXY] Request metrics: "
_GAME_PLAN_REFORM_MARKER = "Game plan reform ("
_TELEMETRY_CALL_PREFIXES = (
    "background.game_plan",
    "background.deck_playbook",
    "background.commentary",
    "decision.",
)


class _InferenceTelemetryHandler(logging.Handler):
    """Forward structured proxy & game-plan telemetry logs over the pipe.

    Subscribes to ``arenamcp.backends.proxy`` and ``arenamcp.game_plan`` so the
    desktop Command Deck can display live Strategic (GPU 1) and Tactical (GPU 0)
    health, latency, and reasoning-token budgets without modifying the proxy.
    """

    def __init__(self, emit_fn) -> None:
        super().__init__(level=logging.INFO)
        self._emit = emit_fn

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if _PROXY_METRICS_MARKER in msg:
                raw = msg.split(_PROXY_METRICS_MARKER, 1)[1].strip()
                parsed = ast.literal_eval(raw)
                if not isinstance(parsed, dict):
                    return
                call_class = str(parsed.get("call_class") or "")
                if not any(call_class.startswith(prefix) for prefix in _TELEMETRY_CALL_PREFIXES):
                    return
                self._emit(
                    {
                        "type": "inference_metrics",
                        "data": {
                            "call_class": call_class,
                            "status": str(parsed.get("status") or "ok"),
                            "total_ms": parsed.get("total_ms"),
                            "reasoning_tokens": parsed.get("reasoning_tokens"),
                            "output_tokens": parsed.get("output_tokens"),
                            "input_tokens": parsed.get("input_tokens"),
                            "cached_input_tokens": parsed.get("cached_input_tokens"),
                            "finish_reason": str(parsed.get("finish_reason") or ""),
                            "model": str(parsed.get("model") or ""),
                            "error": str(parsed.get("error") or ""),
                        },
                    }
                )
            elif _GAME_PLAN_REFORM_MARKER in msg:
                reason = msg.split(_GAME_PLAN_REFORM_MARKER, 1)[1].split(")", 1)[0].strip()
                self._emit(
                    {
                        "type": "inference_metrics",
                        "data": {
                            "call_class": "background.game_plan",
                            "status": "in_flight",
                            "reason": reason,
                        },
                    }
                )
        except Exception:  # noqa: BLE001 - telemetry must never disrupt logging
            return


class PipeAdapter:
    """UIAdapter that communicates via JSON lines over stdin/stdout."""

    def __init__(self) -> None:
        self._coach: StandaloneCoach | None = None
        self._stdin_thread: threading.Thread | None = None
        self._stdout_thread: threading.Thread | None = None
        self._running = False
        self._lock = threading.Lock()
        self._interaction_jobs: dict[tuple[str, str, str], threading.Event] = {}
        # Non-blocking write queue — prevents coaching loop from freezing
        # when the parent process is slow to read stdout
        import queue

        self._write_queue: queue.Queue[str] = queue.Queue(maxsize=500)
        # User-initiated public reports wait here until the user explicitly
        # confirms the destination and contents. Nothing is read or sent while
        # a request is pending.
        self._pending_bugreports: dict[str, dict[str, Any]] = {}
        self._pending_bugreports_lock = threading.Lock()
        from arenamcp.speech_completion import SpeechCompletion

        # Desktop acknowledgments for speech the engine must wait on.
        self.speech_completion = SpeechCompletion()
        self._commentary = None
        self._telemetry_handler: _InferenceTelemetryHandler | None = None
        self._last_deck_screen_key: tuple[Any, ...] | None = None

    def _install_telemetry_handler(self) -> None:
        if self._telemetry_handler is not None:
            return
        handler = _InferenceTelemetryHandler(self._emit)
        self._telemetry_handler = handler
        for logger_name in ("arenamcp.backends.proxy", "arenamcp.game_plan"):
            logging.getLogger(logger_name).addHandler(handler)

    def _remove_telemetry_handler(self) -> None:
        handler = self._telemetry_handler
        if handler is None:
            return
        self._telemetry_handler = None
        for logger_name in ("arenamcp.backends.proxy", "arenamcp.game_plan"):
            logging.getLogger(logger_name).removeHandler(handler)

    def bind_coach(self, coach: StandaloneCoach) -> None:
        """Bind to a coach instance for command dispatch."""
        self._coach = coach
        # Start the stdout writer thread IMMEDIATELY — before coach.start()
        # emits initialization events. Otherwise those events queue up
        # unbounded and eventually get dropped.
        self._running = True
        if self._stdout_thread is None:
            self._stdout_thread = threading.Thread(target=self._stdout_loop, daemon=True, name="pipe-stdout")
            self._stdout_thread.start()
        self._install_telemetry_handler()
        # Startup beacon — confirms pipe is alive
        self._emit({"type": "log", "message": "Pipe adapter connected."})

    def start_stdin_reader(self) -> None:
        """Start the stdin reader thread. Stdout thread was already started
        in bind_coach() so no events are dropped during coach init."""
        self._running = True
        if self._stdin_thread is None:
            self._stdin_thread = threading.Thread(target=self._stdin_loop, daemon=True, name="pipe-stdin")
            self._stdin_thread.start()
        # Stdout thread is already running from bind_coach(); start it here
        # only if it somehow wasn't started (defensive)
        if self._stdout_thread is None:
            self._stdout_thread = threading.Thread(target=self._stdout_loop, daemon=True, name="pipe-stdout")
            self._stdout_thread.start()

        # Emit initial statuses so GUI is immediately in sync
        coach = self._coach
        if coach is not None:
            ap_on = getattr(coach, "_autopilot_enabled", False)
            self.status("AUTOPILOT", "AP:ON" if ap_on else "AP:OFF")
            self.status(
                "MUTE",
                "ON"
                if bool(
                    getattr(getattr(coach, "_voice_output", None), "muted", False)
                    or getattr(coach, "_muted", False)
                )
                else "OFF",
            )
            self.status("STYLE", getattr(coach, "_style", "Quick").title())

    def stop(self) -> None:
        self._running = False
        self._remove_telemetry_handler()
        if self._commentary is not None:
            self._commentary.close()

    # ── UIAdapter interface ──────────────────────────────────────────

    def log(self, message: str) -> None:
        self._emit({"type": "log", "message": strip_markup(message)})

    def advice(self, text: str, seat_info: str) -> None:
        clean = strip_markup(text)
        self._emit(
            {
                "type": "advice",
                "text": clean,
                "seat_info": seat_info,
                "health_tag": health_tag_of(clean),
            }
        )

    def limited_deck_preview(self, payload: dict) -> None:
        self._emit({"type": "limited_deck_preview", "data": payload})
        if isinstance(payload, dict):
            self.emit_limited_pool_detected(
                {
                    "event": str(payload.get("event") or ""),
                    "pool_size": int(payload.get("pool_size") or len(payload.get("pool") or [])),
                    "option_count": len(payload.get("options") or []),
                    "preview": payload,
                }
            )

    def turn_plan(self, payload: dict[str, Any] | None) -> None:
        """Emit the static turn-plan panel payload (or None to clear).

        Wholesale-replace event: the UI replaces the panel contents on each
        emission rather than appending. ``payload=None`` (or empty) tells
        the UI to hide the panel.
        """
        self._emit({"type": "turn_plan", "data": payload or {}})

    def game_plan(self, payload: dict[str, Any] | None = None) -> None:
        """Forward the structured strategic game plan to the GUI.

        Wholesale-replace event like ``turn_plan``: the UI swaps its strategy
        card contents on each emission; empty/None reverts the card to plain
        advice.
        """
        self._emit({"type": "game_plan", "data": payload or {}})

    def concede_countdown(self, payload: dict[str, Any] | None = None) -> None:
        """Forward the auto-concede countdown to the GUI banner.

        ``state`` is armed (with ``seconds``), cancelled, aborted, conceding,
        conceded or failed; every event carries the countdown ``id``.
        """
        self._emit({"type": "concede_countdown", "data": dict(payload or {})})

    def status(self, key: str, value: str) -> None:
        self._emit({"type": "status", "key": key, "value": strip_markup(value)})

    def error(self, message: str) -> None:
        clean = strip_markup(message)
        self._emit({"type": "error", "message": clean, "health_tag": health_tag_of(clean)})

    def speak(self, text: str) -> None:
        # Forward to voice output if available
        if self._coach and self._coach._voice_output:
            self._coach._voice_output.speak(text, blocking=False)
            return
        self._emit({"type": "speak", "text": strip_markup(text), "speech_category": "workflow"})

    def emit_speech_audio(
        self,
        *,
        path: str,
        text: str,
        duration: float,
        voice_id: str,
        voice_name: str,
    ) -> None:
        self._emit(
            {
                "type": "speak_audio",
                "path": path,
                "text": strip_markup(text),
                "duration": round(duration, 3),
                "voice_id": voice_id,
                "voice_name": voice_name,
            }
        )

    def emit_speech_request(
        self,
        *,
        text: str,
        voice_id: str,
        voice_name: str,
        speed: float,
        speech_id: str | None = None,
        category: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "type": "speak_request",
            "text": strip_markup(text),
            "voice_id": voice_id,
            "voice_name": voice_name,
            "speed": speed,
        }
        if category:
            payload["speech_category"] = category
        if speech_id:
            # The desktop answers with speech_status commands for this id.
            payload["speech_id"] = speech_id
        self._emit(payload)

    def emit_speech_stop(self) -> None:
        self._emit({"type": "speak_stop"})

    def subtask(self, status: str) -> None:
        self._emit({"type": "subtask", "status": strip_markup(status)})

    def emit_heartbeat(self, data: dict[str, Any] | None = None) -> None:
        """Emit a periodic heartbeat to indicate backend liveness."""
        self._emit({"type": "heartbeat", "data": data or {}})

    def emit_game_state(self, snapshot: dict[str, Any]) -> None:
        """Emit a game state snapshot to the GUI."""
        if self._coach is not None:
            from arenamcp.commentary.context import deck_overview

            overview = deck_overview(self._coach, snapshot)
            if overview:
                snapshot = {**snapshot, "commentary_deck_overview": overview}
        if self._coach is not None:
            explanations = getattr(getattr(self._coach, "_autopilot", None), "_commentary_explanations", ())
            if explanations:
                snapshot = {**snapshot, "commentary_action_explanations": explanations}
        # Keep the verified inventory in the announcer projection and off the shared state.
        from arenamcp.commentary.private_outs import player_library_facts

        event = {"type": "game_state", "data": snapshot}
        inventory, private_outs = player_library_facts(self._coach, snapshot)
        if inventory is not None:
            event["commentary_library_inventory"] = inventory
            snapshot = {**snapshot, "commentary_library_inventory": inventory}
        if private_outs:
            event["private_library_removal"] = private_outs
        self._emit(event)
        if self._coach is not None:
            from arenamcp.synergy_tracker import player_synergy_facts

            synergies = player_synergy_facts(self._coach, snapshot)
            if synergies is not None:
                snapshot = {**snapshot, "commentary_synergies": synergies}
            if self._commentary is None:
                from arenamcp.commentary.service import CommentaryService

                self._commentary = CommentaryService(
                    settings=lambda: getattr(self._coach, "settings", {}),
                    backend=lambda: getattr(getattr(self._coach, "_coach", None), "_backend", None),
                    emit=self._emit,
                    muted=lambda: bool(
                        getattr(getattr(self._coach, "_voice_output", None), "muted", False)
                        or getattr(self._coach, "_muted", False)
                    ),
                )
            self._commentary.offer(snapshot)

        self._maybe_emit_deck_screen_context(snapshot)

    def _maybe_emit_deck_screen_context(self, snapshot: dict[str, Any]) -> None:
        if not isinstance(snapshot, dict):
            return
        try:
            from arenamcp.deck_workshop_ops import detect_arena_deck_screen_context

            if self._is_in_match(snapshot):
                ctx = None
            else:
                coach = self._coach
                library = getattr(coach, "_deck_library", None) if coach is not None else None
                card_db = getattr(coach, "_card_db", None) if coach is not None else None
                if card_db is None and coach is not None:
                    inner = getattr(coach, "_coach", None)
                    card_db = getattr(inner, "_card_db", None) if inner is not None else None
                ctx = detect_arena_deck_screen_context(snapshot, library=library, card_db=card_db)
            if ctx:
                key = (
                    ctx.get("deck_id", ""),
                    ctx.get("deck_name", ""),
                    ctx.get("format_key", ""),
                    ctx.get("status", ""),
                    ctx.get("pill_label", ""),
                )
                if key != self._last_deck_screen_key:
                    self._last_deck_screen_key = key
                    self.emit_deck_screen_context(ctx)
            elif self._last_deck_screen_key is not None:
                self._last_deck_screen_key = None
                self.emit_deck_screen_context({})
        except Exception:
            return

    def emit_mcts_tree(self, tree_data: dict[str, Any]) -> None:
        """Emit a structured MCTS search tree evaluation to the GUI."""
        self._emit({"type": "mcts_tree", "data": tree_data or {}})

    def emit_draft_state(self, snapshot: dict[str, Any]) -> None:
        """Emit a draft state snapshot to the GUI."""
        self._emit({"type": "draft_state", "data": snapshot})

    def emit_suggested_actions(self, actions: list[dict[str, Any]]) -> None:
        """Emit an ordered list of suggested match actions.

        Each action is a dict with keys:
          action_type, instance_id, grp_id, card_name, reason,
          target_instance_ids (optional list).

        The match overlay uses this to draw sequenced highlights
        (numbered rings) over the target cards in MTGA.
        """
        self._emit({"type": "suggested_actions", "actions": list(actions or [])})

    def emit_startup_status(self, snapshot: dict[str, Any]) -> None:
        """Keep preparation/readiness separate from connectivity health."""
        self._emit({**snapshot, "type": "startup_status"})

    def emit_backend_health(self, snapshot: dict[str, Any]) -> None:
        """Emit a backend-health snapshot (ok/degraded/down) to the GUI."""
        snap = dict(snapshot or {})
        self._emit(
            {
                "type": "backend_health",
                "state": snap.get("state", "unknown"),
                "detail": snap.get("detail", ""),
                "timestamp": snap.get("timestamp", time.time()),
                "data": snap,
            }
        )

    def emit_post_match_feedback_request(self, analysis: str, match_result: str) -> None:
        self._emit(
            {
                "type": "post_match_feedback_request",
                "analysis": strip_markup(analysis),
                "match_result": match_result,
            }
        )

    # ── Internal ─────────────────────────────────────────────────────

    def _emit(self, event: dict[str, Any]) -> None:
        """Queue a JSON line for the stdout writer thread.

        Non-blocking: if the queue is full (parent not reading), drops
        the oldest event to prevent the coaching loop from freezing.
        """
        try:
            line = json.dumps(event, default=str, ensure_ascii=False) + "\n"
        except Exception as e:
            logger.error("pipe _emit JSON encode failed: %s (event type: %s)", e, event.get("type", "?"))
            return

        import queue

        try:
            self._write_queue.put_nowait(line)
        except queue.Full:
            # Drop oldest to make room — better than blocking the coaching loop
            with contextlib.suppress(queue.Empty):
                self._write_queue.get_nowait()
            with contextlib.suppress(queue.Full):
                self._write_queue.put_nowait(line)

    def _copy_to_clipboard(self, text: str) -> bool:
        """Copy text to the clipboard without depending on UI thread state."""
        try:
            import pyperclip

            pyperclip.copy(text)
            return True
        except ImportError:
            pass
        except Exception as e:
            logger.debug("pyperclip failed in pipe adapter: %s", e)

        try:
            process = subprocess.Popen(["clip"], stdin=subprocess.PIPE, shell=True)
            process.communicate(input=text.encode("utf-8"), timeout=2)
            return process.returncode == 0
        except subprocess.TimeoutExpired:
            with contextlib.suppress(Exception):
                process.kill()
            logger.debug("clip command timed out in pipe adapter")
            return False
        except Exception as e:
            logger.debug("clip command failed in pipe adapter: %s", e)
            return False

    @staticmethod
    def _subprocess_kwargs_for_detached_io(*, capture_output: bool = False) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
        }
        if capture_output:
            kwargs.update(
                {
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "text": True,
                }
            )
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return kwargs

    def _get_github_token(self) -> str:
        token = (
            os.environ.get("MTGACOACH_GITHUB_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip()
        )
        if token:
            return token

        import shutil

        gh = shutil.which("gh")
        if not gh:
            return ""

        try:
            result = subprocess.run(
                [gh, "auth", "token"],
                timeout=5,
                **self._subprocess_kwargs_for_detached_io(capture_output=True),
            )
            if result.returncode == 0:
                return (result.stdout or "").strip()
            logger.warning("gh auth token failed: %s", (result.stderr or "").strip())
        except Exception as e:
            logger.warning("Unable to read GitHub token from gh: %s", e)
        return ""

    def _format_issue_success_message(
        self,
        *,
        url: str,
        issue_number: int | None = None,
    ) -> str:
        if issue_number is None:
            match = _ISSUE_URL_RE.search(url)
            if match:
                try:
                    issue_number = int(match.group(1))
                except Exception:
                    issue_number = None
        if issue_number is not None:
            return f"Bug report submitted: #{issue_number} {url}"
        return f"Bug report submitted: {url}"

    def _stdout_loop(self) -> None:
        """Background thread that drains the write queue to stdout.

        Writes directly to the underlying binary buffer. On Windows this
        uses WriteFile which blocks, but the Python buffered writer's
        Lock is avoided and the write is one syscall per line.
        """
        # Get the raw binary writer (bypass text encoding layer)
        try:
            raw_out = sys.stdout.buffer
        except AttributeError:
            raw_out = sys.stdout

        while self._running:
            try:
                line = self._write_queue.get(timeout=0.5)
            except Exception:
                if not self._running:
                    break
                continue

            try:
                if isinstance(line, str):
                    raw_out.write(line.encode("utf-8"))
                else:
                    raw_out.write(line)
                raw_out.flush()
            except (OSError, ValueError, BrokenPipeError):
                # Parent exited or pipe broken
                self._running = False
                if self._coach:
                    self._abort_concede(self._coach, "the desktop went away")
                    self._coach._running = False
                break

    def _stdin_loop(self) -> None:
        """Read JSON line commands from stdin and dispatch to coach."""
        while self._running:
            try:
                line = sys.stdin.readline()
                if not line:
                    # stdin closed (GUI exited)
                    logger.info("stdin closed, stopping coach")
                    # The desktop spawns the next coach right away: free the
                    # bridge port before anything that can stall shutdown.
                    try:
                        from arenamcp.gre_bridge import shutdown_bridge

                        shutdown_bridge()
                    except Exception as e:
                        logger.debug("bridge shutdown on stdin close failed: %s", e)
                    if self._coach:
                        self._abort_concede(self._coach, "the desktop closed")
                        self._coach._running = False
                    break
                line = line.strip()
                if not line:
                    continue
                cmd = json.loads(line)
                self._dispatch(cmd)
            except json.JSONDecodeError as e:
                logger.warning("Bad JSON from stdin: %s", e)
            except Exception as e:
                logger.error("stdin reader error: %s", e)

    def _dispatch(self, cmd: dict[str, Any]) -> None:
        """Dispatch a command dict to the appropriate coach method."""
        action = cmd.get("cmd", "")

        # Confirmation commands are handled before the coach check: cancelling
        # a pending public report must work even if the coach is unavailable,
        # and must never touch credentials or the network.
        if action == "confirm_bugreport":
            self._confirm_bugreport(str(cmd.get("request_id", "")))
            return
        if action == "cancel_bugreport":
            self._cancel_bugreport(str(cmd.get("request_id", "")))
            return

        coach = self._coach
        if coach is None:
            return

        try:
            if action == "toggle_autopilot":
                # Deprecated alias — prefer set_autopilot (idempotent).
                enabled = coach.toggle_autopilot()
                self.status("AUTOPILOT", "AP:ON" if enabled else "AP:OFF")
            elif action == "inspect_auto_quest":
                coach.inspect_auto_quest()
            elif action == "set_auto_quest":
                coach.set_auto_quest(
                    cmd.get("enabled") is True,
                    cmd.get("goal", "mastery"),
                    cmd.get("minutes", 60),
                    cmd.get("deadline"),
                )
            elif action == "set_auto_queue":
                coach.set_auto_queue(cmd.get("enabled") is True)
            elif action == "set_auto_queue_mode":
                coach.set_auto_queue_mode(str(cmd.get("mode") or "same"))
            elif action == "list_available_events":
                threading.Thread(target=coach.list_available_events, daemon=True).start()
            elif action == "build_event_deck":
                threading.Thread(target=coach.build_event_deck, args=(dict(cmd),), daemon=True).start()
            elif action == "configure_event_queue":
                try:
                    coach.configure_event_queue(dict(cmd.get("config") or cmd))
                except ValueError as exc:
                    logger.warning("Rejected event queue configuration: %s", exc)
                    self.status("AUTO_QUEUE_DETAIL", str(exc))
            elif action == "respond_event_reentry":
                threading.Thread(
                    target=coach.respond_event_reentry,
                    args=(
                        str(cmd.get("request_id") or ""),
                        str(cmd.get("action") or "pause"),
                        str(cmd.get("currency") or ""),
                        int(cmd.get("quantity") or 0),
                    ),
                    daemon=True,
                ).start()
            elif action == "clear_loss_safeguard":
                coach.clear_loss_safeguard(enable_auto_queue=cmd.get("enable_auto_queue", True) is not False)
            elif action == "set_autopilot":
                # Idempotent control plane (fable-improvements.md item 6):
                # raced/repeated calls converge on the requested state.
                target = bool(cmd.get("enabled"))
                if hasattr(coach, "set_autopilot"):
                    enabled = coach.set_autopilot(target)
                else:
                    enabled = coach.toggle_autopilot()
                self.status("AUTOPILOT", "AP:ON" if enabled else "AP:OFF")
            elif action == "force_stop":
                self._cancel_concede(coach, "force_stop")
                # Panic button: kill the spiral, not just the switch. Turns
                # autopilot off AND drops in-flight plan/turn-memo state so
                # re-enabling doesn't resume the same doomed loop.
                if hasattr(coach, "set_autopilot"):
                    coach.set_autopilot(False)
                else:
                    if getattr(coach, "_autopilot_enabled", False):
                        coach.toggle_autopilot()
                ap = getattr(coach, "_autopilot", None)
                if ap is not None:
                    try:
                        ap.force_stop()
                    except Exception as e:
                        self.error(f"Force stop: engine cleanup failed: {e}")
                self.status("AUTOPILOT", "AP:OFF")
                self.log("FORCE STOP: autopilot halted, in-flight plan cleared")
            elif action == "get_status":
                ap = getattr(coach, "_autopilot", None)
                bridge_connected = False
                try:
                    from arenamcp.gre_bridge import get_bridge

                    bridge_connected = bool(getattr(get_bridge(), "connected", False))
                except Exception:
                    pass
                backend = getattr(getattr(coach, "_coach", None), "_backend", None)
                self._emit(
                    {
                        "type": "status_report",
                        "autopilot_enabled": bool(getattr(coach, "_autopilot_enabled", False)),
                        "autopilot_initialized": ap is not None,
                        "autopilot_state": str(getattr(ap, "_state", "") or ""),
                        "autopilot_execution_backend": "gre-bridge",
                        "bridge_connected": bridge_connected,
                        "model_alias": str(getattr(backend, "model", "") or ""),
                        "served_model": str(getattr(backend, "last_served_model", "") or ""),
                    }
                )
            elif action == "get_backend_health":
                from arenamcp.backend_health import BackendHealth

                self.emit_backend_health(BackendHealth.instance().snapshot())
            elif action == "toggle_mute":
                if coach._voice_output:
                    muted = coach._voice_output.toggle_mute()
                    if self._commentary is not None and muted:
                        self._commentary.cancelled.set()
                    self.status("MUTE", "Muted" if muted else "Unmuted")
                    self.log(f"Voice {'muted' if muted else 'unmuted'}")
            elif action == "sync_voice_preferences":
                self._handle_sync_voice_preferences(cmd)
            elif action == "cycle_mode":
                # Legacy frontends only — local mode was removed (online-only).
                self.log("Local mode was removed — the app is online-only.")
            elif action in {
                "dev_challenge_preflight",
                "dev_challenge_record_offer",
                "dev_challenge_verify_offer",
            }:
                from arenamcp.dev_challenge_pair import source_enabled

                if source_enabled():
                    threading.Thread(
                        target=self._check_dev_challenge_pair, args=(action,), daemon=True
                    ).start()
            elif action == "cycle_model":
                self._cycle_model()
            elif action == "cycle_voice":
                coach._on_voice_cycle_hotkey()
            elif action == "cycle_speed":
                coach._on_speed_hotkey()
            elif action == "toggle_style":
                coach._on_style_toggle_hotkey()
            elif action == "toggle_afk":
                if coach._autopilot:
                    coach._autopilot._afk = not coach._autopilot._afk
                    state = "ON" if coach._autopilot._afk else "OFF"
                    self.status("AFK", state)
                    self.log(f"AFK mode: {state}")
            elif action == "toggle_land_only":
                if coach._autopilot:
                    coach._autopilot._land_only = not getattr(coach._autopilot, "_land_only", False)
                    state = "ON" if coach._autopilot._land_only else "OFF"
                    self.status("LAND_ONLY", state)
                    self.log(f"Land-only mode: {state}")
            elif action == "autopilot_cancel":
                self._cancel_concede(coach, "autopilot_cancel")
                if coach._autopilot:
                    # The engine's "skip this action" is on_escape.
                    cancel = getattr(coach._autopilot, "on_escape", None)
                    if callable(cancel):
                        cancel()
            elif action == "autopilot_abort":
                self._cancel_concede(coach, "autopilot_abort")
                if coach._autopilot:
                    coach._autopilot.on_abort()
            elif action == "cancel_concede":
                if not self._cancel_concede(coach, "ui"):
                    logger.info("cancel_concede: no auto-concede countdown is running")
            elif action == "set_auto_concede":
                enabled = cmd.get("enabled") is True
                setter = getattr(coach, "set_auto_concede", None)
                if callable(setter):
                    setter(enabled)
                else:
                    coach.settings.set("auto_concede", enabled)
                self.log(f"Auto-concede when lost {'on' if enabled else 'off'}")
            elif action == "set_oops_emote":
                enabled = cmd.get("enabled") is True
                setter = getattr(coach, "set_oops_emote", None)
                if callable(setter):
                    setter(enabled)
                else:
                    coach.settings.set("oops_emote", enabled)
                self.log(f"'Oops' emote when autoplay gets stuck or blunders {'on' if enabled else 'off'}")
            elif action == "set_share_match_logs":
                enabled = cmd.get("enabled") is True
                setter = getattr(coach, "set_share_match_logs", None)
                if callable(setter):
                    setter(enabled)
                else:
                    coach.settings.set("share_match_logs", enabled)
                self.log(f"Sharing match logs to improve the coach {'on' if enabled else 'off'}")
            elif action == "analyze_screen":
                threading.Thread(target=coach.take_screenshot_analysis, daemon=True).start()
            elif action == "debug_report":
                # Optional screenshot paths provided by the UI (coach + MTGA window).
                screenshots = cmd.get("screenshots") or {}
                threading.Thread(
                    target=self._handle_debug_report,
                    args=(screenshots,),
                    daemon=True,
                    # An automatic engine reload waits for it (standalone_auto_reload.py).
                    name="debug-report",
                ).start()
            elif action == "read_win_plan":
                coach._on_read_win_plan()
            elif action == "win_probability":
                threading.Thread(target=self._handle_win_probability, daemon=True).start()
            elif action == "list_decks":
                self._handle_list_decks()
            elif action == "get_collection":
                threading.Thread(
                    target=self._handle_deck_bridge, args=("collection_async",), daemon=True
                ).start()
            elif action == "update_deck":
                from arenamcp import deck_workshop_ops

                threading.Thread(
                    target=deck_workshop_ops.update_deck_with_lineage_and_refresh,
                    args=(
                        coach,
                        self,
                        str(cmd.get("deck_id") or ""),
                        cmd.get("piles") or {},
                    ),
                    kwargs={"changes_summary": str(cmd.get("changes_summary") or "")},
                    daemon=True,
                ).start()
            elif action == "create_deck":
                threading.Thread(
                    target=self._handle_deck_bridge,
                    args=(
                        "create_deck_async",
                        str(cmd.get("source_deck_id") or ""),
                        str(cmd.get("name") or ""),
                    ),
                    daemon=True,
                ).start()
            elif action == "craft":
                threading.Thread(
                    target=self._handle_deck_bridge,
                    args=("craft_async", cmd.get("cards") or []),
                    daemon=True,
                ).start()
            elif action == "import_synced_deck":
                from arenamcp import deck_workshop_ops

                threading.Thread(
                    target=deck_workshop_ops.import_synced_deck_in_place_or_create,
                    args=(coach, self, cmd.get("deck") or {}),
                    daemon=True,
                ).start()
            elif action == "brew_deck":
                from arenamcp import deck_workshop_ops

                threading.Thread(
                    target=deck_workshop_ops.handle_brew_deck,
                    args=(coach, self, cmd),
                    daemon=True,
                ).start()
            elif action == "adapt_deck":
                from arenamcp import deck_workshop_ops

                threading.Thread(
                    target=deck_workshop_ops.handle_adapt_deck,
                    args=(coach, self, cmd),
                    daemon=True,
                ).start()
            elif action == "apply_limited_deck":
                from arenamcp import deck_workshop_ops

                threading.Thread(
                    target=deck_workshop_ops.handle_apply_limited_deck,
                    args=(coach, self, cmd),
                    daemon=True,
                ).start()
            elif action == "tune_deck":
                threading.Thread(
                    target=self._handle_tune_deck,
                    args=(cmd,),
                    daemon=True,
                ).start()
            elif action == "deck_card_study":
                self._start_deck_card_study(cmd)
            elif action == "analyze_deck":
                self._handle_analyze_deck(cmd)
            elif action == "analyze_all_decks":
                self._handle_analyze_all_decks()
            elif action == "deck_strategy":
                threading.Thread(target=self._handle_deck_strategy, daemon=True).start()
            elif action == "bugreport":
                msg = cmd.get("text", "")
                extra_context = {
                    "source": cmd.get("source", ""),
                    "analysis": cmd.get("analysis", ""),
                    "match_result": cmd.get("match_result", ""),
                    "user_feedback": msg,
                }
                threading.Thread(
                    target=self._handle_bugreport, args=(msg, extra_context), daemon=True, name="bug-report"
                ).start()
            elif action == "subscribe":
                threading.Thread(target=self._handle_subscribe, daemon=True).start()
            elif action == "set_local_endpoint":
                self._handle_local_config(cmd.get("text", ""))
            elif action == "switch_online":
                threading.Thread(target=self._handle_switch_online, daemon=True).start()
            elif action == "set_license_key":
                self._handle_set_key(cmd.get("text", ""))
            elif action == "analyze_match":
                threading.Thread(target=self._handle_analyze_match, daemon=True).start()
            elif action in ("sideboard", "sideboard_recommendation"):
                threading.Thread(target=self._handle_sideboard_recommendation, daemon=True).start()
            elif action == "toggle_frequency":
                coach._on_frequency_toggle_hotkey()
            elif action == "replay_advice":
                self._handle_replay_advice()
            elif action == "force_advice":
                threading.Thread(target=self._handle_force_advice, daemon=True).start()
            elif action == "autopilot_bug":
                coach.capture_autopilot_bug(str(cmd.get("capture_id", "")), str(cmd.get("clicked_at", "")))
            elif action == "autopilot_bug_screenshots":
                coach.attach_autopilot_bug_screenshots(
                    str(cmd.get("capture_id", "")),
                    cmd.get("screenshots") or {},
                    str(cmd.get("screenshot_error", "")),
                )
            elif action == "prepare_engine_reload":
                coach.prepare_engine_reload()
            elif action == "cancel_engine_reload":
                cancel = getattr(coach, "cancel_engine_reload", None)
                if callable(cancel):
                    cancel()
            elif action == "restart":
                self._abort_concede(coach, "the engine is restarting")
                coach._restart_requested = True
                coach._running = False
            elif action == "toggle_fallback_mode":
                self._handle_toggle_fallback_mode()
            elif action == "set_draft_commentary":
                enabled = cmd.get("enabled") is True
                coach.settings.set("draft_commentary", enabled)
                self.log(f"Draft pick commentary {'on' if enabled else 'off'}")
            elif action == "set_draft_research_online":
                enabled = cmd.get("enabled") is True
                coach.settings.set("draft_research_online", enabled)
                self.log(
                    f"Online draft research {'on' if enabled else 'off'} (applies to the next set strategy built)"
                )
            elif action == "set_guard_mode":
                from arenamcp.guard_settings import (
                    GUARD_ENV,
                    GUARD_MODES,
                    GUARD_SETTINGS,
                    describe_guard_modes,
                    guard_mode,
                    guard_source,
                )

                kind = str(cmd.get("guard") or "")
                mode = str(cmd.get("mode") or "").strip().lower()
                if kind in GUARD_SETTINGS and (mode in GUARD_MODES or mode == "default"):
                    # 'default' clears the setting: the guard follows GUARD_DEFAULTS.
                    coach.settings.set(GUARD_SETTINGS[kind], None if mode == "default" else mode)
                    note = ""
                    if guard_source(kind) == "env":
                        note = f" (but {GUARD_ENV[kind]}={guard_mode(kind)} overrides it)"
                    elif mode == "default":
                        note = f" ({guard_mode(kind)})"
                    self.log(f"Autopilot guard {kind}: {mode}{note}")
                    logger.info("Autopilot guards: %s", describe_guard_modes())
                else:
                    logger.warning("set_guard_mode: unknown guard %r or mode %r", kind, mode)
            elif action == "configure_commentary":
                from arenamcp.commentary.config import CommentaryConfig

                config = CommentaryConfig.from_wire(cmd.get("config") or {})
                coach.settings.set("autoplay_speech", config.mode)
                for key, value in config.to_wire().items():
                    if key not in {"mode", "private_information"}:
                        coach.settings.set("commentary_" + key, value)
                autopilot = getattr(coach, "_autopilot", None)
                if autopilot is not None:
                    autopilot._config.autoplay_speech = config.mode
                if self._commentary is not None:
                    self._commentary.configure()
                self._emit({"type": "commentary_config", "config": config.to_wire()})
            elif action == "commentary_delivery":
                if self._commentary is not None:
                    self._commentary.delivery(
                        str(cmd.get("utterance_id") or ""),
                        str(cmd.get("state") or ""),
                        str(cmd.get("reason") or "")[:80],
                    )
            elif action == "speech_status":
                self.speech_completion.update(str(cmd.get("speech_id") or ""), str(cmd.get("state") or ""))
            elif action == "stop_speech":
                # The stop button is also "keep playing" during a concede countdown.
                self._cancel_concede(coach, "stop_speech")
                if self._commentary is not None:
                    self._commentary.suppress_opening("user_stop")
                voice_output = getattr(coach, "_voice_output", None)
                if voice_output is not None and hasattr(voice_output, "stop"):
                    with contextlib.suppress(Exception):
                        voice_output.stop()
            else:
                logger.warning("Unknown pipe command: %s", action)
        except Exception as e:
            logger.error("Command dispatch error (%s): %s", action, e)
            self.error(f"Command failed: {action}: {e}")

    @staticmethod
    def _cancel_concede(coach: Any, source: str) -> bool:
        """Cancel a running auto-concede countdown; False when none was running."""
        cancel = getattr(coach, "cancel_concede", None)
        if not callable(cancel):
            return False
        try:
            return bool(cancel(source))
        except Exception as e:
            logger.warning("cancel_concede failed: %s", e)
            return False

    @staticmethod
    def _abort_concede(coach: Any, reason: str) -> bool:
        """Stop a running countdown without declining the game (shutdown paths)."""
        abort = getattr(coach, "abort_concede", None)
        if not callable(abort):
            return PipeAdapter._cancel_concede(coach, reason)
        try:
            return bool(abort(reason))
        except Exception as e:
            logger.warning("abort_concede failed: %s", e)
            return False

    def _handle_toggle_fallback_mode(self) -> None:
        """Bridge-only mode is fixed on; legacy fallback toggles do nothing."""
        self.log("Bridge-only autopilot is always on. Mouse fallback has been removed.")

    def _handle_debug_report(self, screenshots: dict[str, str] | None = None) -> None:
        """Save a bug report and notify the GUI of the path.

        Args:
            screenshots: Optional dict {'coach': path, 'mtga': path} of PNGs
                already saved by the UI. Embedded into the JSON report so
                they can be referenced from the GitHub issue body and kept
                alongside the local report.

        Emits a structured `bug_report_saved` event so the UI can copy the
        path to the clipboard and offer an upload dialog.
        """
        coach = self._coach
        if coach is None:
            self.error("Cannot save debug report: coach engine is still starting")
            self._emit(
                {
                    "type": "bug_report_saved",
                    "path": "",
                    "error": "Coach engine is still starting",
                }
            )
            return
        try:
            extra = {"screenshots": screenshots or {}}
            bug_path = coach.save_bug_report(
                "Launcher Debug Report",
                announce=False,
                extra_context=extra,
            )
            if bug_path:
                self.log(f"Bug report saved: {bug_path}")
                if screenshots:
                    for kind, p in screenshots.items():
                        self.log(f"  Screenshot ({kind}): {p}")
                self._emit(
                    {
                        "type": "bug_report_saved",
                        "path": str(bug_path),
                        "screenshots": screenshots or {},
                    }
                )
            else:
                self.error("Failed to save bug report")
                self._emit(
                    {
                        "type": "bug_report_saved",
                        "path": "",
                        "error": "Failed to save bug report",
                    }
                )
        except Exception as e:
            self.error(f"Bug report failed: {e}")
            self._emit(
                {
                    "type": "bug_report_saved",
                    "path": "",
                    "error": str(e),
                }
            )

    @staticmethod
    def _is_in_match(game_state: dict[str, Any]) -> bool:
        """True when the snapshot shows a live match.

        The get_game_state snapshot nests the turn counter under ``turn``
        (there is no top-level ``turn_number`` or ``in_match`` key); the
        hand/battlefield checks cover early states before turn 1 and
        topdeck/board-wipe states are still covered by the turn counter.
        """
        if not game_state:
            return False
        try:
            turn_number = int((game_state.get("turn") or {}).get("turn_number") or 0)
        except (TypeError, ValueError):
            turn_number = 0
        return bool(turn_number > 0 or game_state.get("hand") or game_state.get("battlefield"))

    def _handle_game_assessment(self) -> None:
        """Perform a full game state assessment: evaluate win plan, path to victory, and concede decision."""
        coach = self._coach
        if not coach or not coach._coach:
            self.log("Coach not available")
            return

        game_state = coach._mcp.get_game_state() if coach._mcp else {}
        is_in_match = self._is_in_match(game_state)

        if not is_in_match:
            msg = "No active match in progress. Enter an MTGA match to get a live game assessment & win plan."
            self.log(msg)
            coach.speak_advice(msg, blocking=False)
            return

        self.log("Evaluating game assessment & win plan...")
        try:
            coach._inject_library_summary_if_needed(game_state)
            question = (
                "Assess our full game position. What is our primary win strategy and path to victory? "
                "If we have a viable path, outline the key steps. If there is NO realistic path to victory left, "
                "explicitly advise to CONCEDE and state why. Keep spoken advice to 2 clear sentences."
            )
            response = coach._coach.get_advice(game_state, question=question)
            if response:
                self.advice(response, "GAME ASSESSMENT")
                coach.speak_advice(response, blocking=False)
            else:
                self.log("Game assessment unavailable.")
        except Exception as e:
            self.error(f"Game assessment error: {e}")

    def _handle_sync_voice_preferences(self, cmd: dict[str, Any]) -> None:
        coach = self._coach
        if coach is None or coach.settings is None:
            return

        from arenamcp.settings import clamp_voice_volume

        voice_id = str(cmd.get("voice", "") or "").strip()
        speed_value = cmd.get("voice_speed")
        muted_value = cmd.get("muted")
        volume_value = cmd.get("voice_volume")

        if voice_id:
            coach.settings.set("voice", voice_id)
        if speed_value is not None:
            with contextlib.suppress(TypeError, ValueError):
                coach.settings.set("voice_speed", float(speed_value))
                coach.settings.set("speech_speed", float(speed_value))
        clamped_volume: float | None = None
        if volume_value is not None:
            default_vol = clamp_voice_volume(coach.settings.get("voice_volume", 1.0))
            clamped_volume = clamp_voice_volume(volume_value, default=default_vol)
            coach.settings.set("voice_volume", clamped_volume)
        if muted_value is not None:
            coach.settings.set("muted", bool(muted_value))

        voice_output = coach._voice_output
        if voice_output is None:
            return

        if voice_id:
            try:
                voice_output.set_voice(voice_id)
            except Exception as e:
                logger.warning("Failed to sync voice preference %s: %s", voice_id, e)

        if speed_value is not None:
            try:
                applied_speed = voice_output.set_speed(float(speed_value))
                self.status("SPEED", f"{applied_speed:.1f}x")
            except (TypeError, ValueError):
                pass
            except Exception as e:
                logger.warning("Failed to sync voice speed %s: %s", speed_value, e)

        if clamped_volume is not None and hasattr(voice_output, "set_volume"):
            try:
                voice_output.set_volume(clamped_volume)
            except Exception as e:
                logger.warning("Failed to sync voice volume %s: %s", clamped_volume, e)

        if muted_value is not None:
            try:
                should_mute = bool(muted_value)
                if bool(getattr(voice_output, "muted", False)) != should_mute:
                    voice_output.toggle_mute()
                self.status("MUTE", "Muted" if should_mute else "Unmuted")
            except Exception as e:
                logger.warning("Failed to sync mute preference: %s", e)

        try:
            _voice_id, voice_name = voice_output.current_voice
            self.status("VOICE", voice_name)
        except Exception:
            pass

    def _check_dev_challenge_pair(self, action="dev_challenge_preflight"):
        from arenamcp.dev_challenge_pair import PairStatus, PairUnavailable, configured_pair

        try:
            configured_pair()
        except PairUnavailable as exc:
            self.log(str(exc))
            return
        bridge = getattr(getattr(self._coach, "_autopilot", None), "_gre_bridge", None)
        if (
            bridge is None
            or not getattr(bridge, "_connected", False)
            or not getattr(bridge, "_mac_adapter", None)
        ):
            self.log("A connected native reflection bridge on this machine is needed for the pairing check.")
            return
        try:
            if action not in {
                "dev_challenge_preflight",
                "dev_challenge_record_offer",
                "dev_challenge_verify_offer",
            }:
                return
            result = bridge._send_command({"action": action}, timeout=5.0)
        except Exception:
            self.log("The local bridge could not complete the pairing check.")
            return
        code = result.get("pair_status") if isinstance(result, dict) else None
        feedback = PairStatus.__members__.get(code) if type(code) is str else None
        self.log(feedback.value if feedback else "The pairing check was unavailable.")

    def _cycle_model(self) -> None:
        """Cycle through the models the online gateway serves.

        The server controls the active model for customers, so this is a
        no-op for them — upstream model swaps stay invisible. Developer
        machines (MTGACOACH_DEV / settings developer_mode, never shipped)
        cycle through whatever api.mtgacoach.com's /v1/models lists, for
        live model comparison.
        """
        coach = self._coach
        if coach is None:
            return

        try:
            from arenamcp.coach import get_models_for_mode
            from arenamcp.settings import is_developer_mode

            if not is_developer_mode():
                return
            mode = "online"

            models = get_models_for_mode(mode)
            # Developer machines also see the gateway's outside test models
            # (names starting "or-"), for head-to-head comparison runs.
            from arenamcp.backends.proxy import resolve_online_base_url
            from arenamcp.client_metadata import get_client_headers
            from arenamcp.gateway_models import developer_test_models
            from arenamcp.settings import get_settings

            models = list(models) + developer_test_models(
                resolve_online_base_url(), get_settings().get("license_key", ""), get_client_headers()
            )
            if len(models) <= 1:
                self.log(f"Only one model for {mode}")
                return

            current = coach.model_name
            idx = -1
            for i, (_, mid) in enumerate(models):
                if mid == current:
                    idx = i
                    break

            next_idx = (idx + 1) % len(models)
            next_name, next_id = models[next_idx]
            self.log(f"Switching model to {next_name}...")

            def _do_switch():
                try:
                    coach.set_backend(mode, next_id)
                    actual_model = coach.model_name
                    self.status("MODEL", actual_model or "default")
                    self.log(f"Switched to {actual_model}")
                    # Say it: the switch has no on-screen control, so the voice
                    # is the confirmation of which model is now playing.
                    try:
                        coach.speak_advice(_spoken_model_name(actual_model), blocking=False)
                    except Exception as error:
                        logger.debug("Model switch announcement failed: %s", error)
                except Exception as e:
                    self.error(f"Model switch failed: {e}")

            threading.Thread(target=_do_switch, daemon=True).start()
        except Exception as e:
            self.error(f"Cycle model failed: {e}")

    # --- Slash command interception for chat input ---

    # --- Handler implementations ---

    def _handle_win_probability(self) -> None:
        """Estimate win probability and display/speak it."""
        coach = self._coach
        if not coach or not coach._coach:
            self.log("Coach not available")
            return
        self.log("Evaluating win probability...")
        try:
            game_state = coach._mcp.get_game_state() if coach._mcp else {}
            coach._inject_library_summary_if_needed(game_state)
            opp_cards = getattr(coach, "_opponent_played_cards", None)
            if opp_cards is None:
                opp_cards = game_state.get("_match_context", {}).get("opponent_played_cards", [])
            result = coach._coach.generate_win_probability(game_state, opp_cards)
            if result:
                self.advice(result, "WIN PROBABILITY")
                coach.speak_advice(result, blocking=False)
            else:
                self.log("Could not estimate win probability.")
        except Exception as e:
            self.error(f"Win probability error: {e}")

    def _handle_deck_strategy(self) -> None:
        """Generate or recall deck strategy in match; suggest decks otherwise."""
        coach = self._coach
        if not coach:
            self.log("Coach not available")
            return

        game_state = coach._mcp.get_game_state() if coach._mcp else {}

        if self._is_in_match(game_state):
            existing = coach.get_deck_strategy()
            if existing:
                self.advice(existing, "DECK STRATEGY")
                coach.speak_advice(existing, blocking=False)
                return
            self._handle_game_assessment()
        else:
            self._handle_out_of_match_deck_suggestions()

    def emit_deck_list(self, decks: list[dict[str, Any]], error: str = "") -> None:
        self._emit({"type": "deck_list", "decks": decks, "error": error})

    def emit_deck_analysis(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "deck_analysis", **payload})

    def emit_collection(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "collection", **payload})

    def emit_deck_op(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "deck_op", **payload})

    def emit_deck_intervention(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "deck_intervention", **payload})

    def emit_deck_tune(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "deck_tune", **payload})

    def emit_deck_brew(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "deck_brew", **payload})

    def emit_deck_screen_context(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "deck_screen_context", **payload})

    def emit_limited_pool_detected(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "limited_pool_detected", **payload})

    def _handle_tune_deck(self, cmd: dict[str, Any]) -> None:
        coach = self._coach
        runner = getattr(coach, "tune_deck_async", None)
        if not callable(runner):
            self.emit_deck_tune({"ok": False, "error": "Deck tuning unavailable in this engine."})
            return
        try:
            runner(
                str(cmd.get("deck_id") or ""),
                deck=cmd.get("deck") if isinstance(cmd.get("deck"), dict) else None,
                format_name=str(cmd.get("format_name") or ""),
                goal=str(cmd.get("goal") or ""),
                owned_only=bool(cmd.get("owned_only", True)),
                collection=cmd.get("collection") if isinstance(cmd.get("collection"), dict) else None,
                wildcards=cmd.get("wildcards") if isinstance(cmd.get("wildcards"), dict) else None,
            )
        except Exception as error:
            logger.warning("Deck tune command failed: %s", error)
            self.emit_deck_tune({"ok": False, "error": str(error)})

    def emit_available_events(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "available_events", **payload})

    def emit_event_deck_built(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "event_deck_built", **payload})

    def emit_event_queue_state(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "event_queue_state", **payload})

    def emit_event_reentry_prompt(self, payload: dict[str, Any]) -> None:
        self._emit({"type": "event_reentry_prompt", **payload})

    def _handle_deck_bridge(self, method: str, *args: Any) -> None:
        """Run one deck-library bridge call (collection/edit/craft) on the coach."""
        coach = self._coach
        runner = getattr(coach, method, None)
        if not callable(runner):
            self.emit_deck_op({"ok": False, "error": f"Deck bridge command unavailable: {method}"})
            return
        try:
            runner(*args)
        except Exception as error:
            logger.warning("Deck bridge command %s failed: %s", method, error)
            self.emit_deck_op({"ok": False, "error": str(error)})

    def _start_deck_card_study(self, cmd: dict[str, Any]) -> None:
        stop = None
        if cmd.get("scope") in ("interactions", "sequencing", "switches") and cmd.get("operation") in (
            "build",
            "cancel",
        ):
            key = (cmd.get("deck_id"), cmd.get("identity"), cmd.get("token"))
            if any(not isinstance(v, str) or not v for v in key):
                return
            with self._lock:
                if cmd["operation"] == "cancel":
                    if job := self._interaction_jobs.get(key):
                        job.set()
                    return
                if key in self._interaction_jobs:
                    return
                stop = self._interaction_jobs[key] = threading.Event()
        threading.Thread(target=self._handle_deck_card_study, args=(cmd, stop), daemon=True).start()

    def _handle_deck_card_study(self, cmd: dict[str, Any], stop: threading.Event | None = None) -> None:
        try:
            if stop is None:
                result = self._coach.deck_card_study(cmd)
            else:
                result = self._coach.deck_card_study(cmd, cancelled=stop.is_set)
        except Exception:
            result = {k: cmd.get(k) for k in ("token", "deck_id", "identity", "card")}
            result["error"] = "The local card study is unavailable."
        finally:
            if stop is not None:
                with self._lock:
                    self._interaction_jobs.pop((cmd["deck_id"], cmd["identity"], cmd["token"]), None)
        self._emit({"type": "deck_card_study", **result})

    def _handle_list_decks(self) -> None:
        coach = self._coach
        lister = getattr(coach, "list_decks_async", None)
        if not callable(lister):
            self.emit_deck_list([], "Deck library unavailable")
            return
        lister()

    def _handle_analyze_deck(self, cmd: dict[str, Any]) -> None:
        coach = self._coach
        runner = getattr(coach, "analyze_deck_async", None)
        deck_id = str(cmd.get("deck_id") or "")
        if not callable(runner) or not deck_id:
            self.emit_deck_analysis(
                {"deck_id": deck_id, "status": "error", "error": "Deck analysis unavailable"}
            )
            return
        runner(deck_id, refresh=bool(cmd.get("refresh")))

    def _handle_analyze_all_decks(self) -> None:
        coach = self._coach
        runner = getattr(coach, "analyze_all_decks_async", None)
        if callable(runner):
            runner()

    def _handle_out_of_match_deck_suggestions(self) -> None:
        self.log("Deck builder is disabled in streamlined mode.")
        self.advice(
            "Deck builder is disabled in streamlined mode. In-game coaching and draft assistance are active.",
            "DECK ADVICE",
        )

    def _handle_replay_advice(self) -> None:
        """Re-emit and re-speak the most recent advice (F4)."""
        coach = self._coach
        if not coach:
            self.log("Coach not available")
            return
        history = getattr(coach, "_advice_history", None) or []
        last = history[-1] if history else {}
        advice = str(last.get("advice") or "").strip()
        if not advice:
            self.status("REPLAY", "No advice yet")
            self.log("No advice to replay yet.")
            return
        trigger = str(last.get("trigger") or "advice")
        self.status("REPLAY", "Replaying last advice")
        self.advice(advice, f"REPLAY|{trigger}")
        # Speak via the voice output directly: an explicit replay request
        # should bypass the passive-advice and pass-narration mute filters.
        voice = getattr(coach, "_voice_output", None)
        if voice is not None:
            try:
                voice.speak(advice, blocking=False)
            except Exception as e:
                logger.debug("Replay advice TTS failed: %s", e)

    def _handle_force_advice(self) -> None:
        """Request fresh advice for the current game state right now (F5)."""
        coach = self._coach
        if not coach or not coach._coach:
            self.log("Coach not available")
            return
        self.status("ADVICE", "Requested")
        self.log("Advice requested — analyzing current game state...")
        try:
            if coach._mcp:
                coach._mcp.poll_log()
                game_state = coach._mcp.get_game_state()
            else:
                game_state = {}
            coach._inject_library_summary_if_needed(game_state)
            advice = coach._coach.get_advice(game_state, trigger="user_request", style=coach.advice_style)
            if advice and advice.strip():
                coach._record_advice(advice, "force_advice", game_state=game_state)
                self.advice(advice, "ON DEMAND")
                coach.speak_advice(advice, blocking=False)
                self.status("ADVICE", "Delivered")
            else:
                self.status("ADVICE", "Unavailable")
                self.log("No advice available right now.")
        except Exception as e:
            self.status("ADVICE", "Failed")
            self.error(f"Force advice failed: {e}")

    def _handle_bugreport(
        self,
        user_message: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> None:
        """Save a bug report locally and ask before filing it publicly.

        Saving is local-only. No credential is read and no network, subprocess,
        or browser call is made until the user confirms the destination and the
        exact title/body in a separate ``confirm_bugreport`` command.
        """
        coach = self._coach
        if not coach:
            self.error("Coach not available")
            return

        self.log("Preparing debug report...")

        report_path = None
        if hasattr(coach, "save_bug_report"):
            report_path = coach.save_bug_report(
                f"/bugreport {user_message}".strip(),
                announce=False,
                progress_cb=self.log,
                extra_context=extra_context,
            )
        if not report_path:
            self.error("Failed to save bug report.")
            return

        report_path = Path(report_path)
        self.log(f"Bug report saved locally: {report_path}")

        try:
            report_data = json.loads(report_path.read_text(encoding="utf-8"))
        except Exception as e:
            self.error(f"Failed to read bug report: {e}")
            return

        from arenamcp.bugreport import GITHUB_ISSUES_URL, GITHUB_REPO, build_issue_payload

        title, body = build_issue_payload(report_data, report_path, user_message)
        request_id = uuid.uuid4().hex
        request = {
            "request_id": request_id,
            "destination": GITHUB_ISSUES_URL,
            "repo": GITHUB_REPO,
            "title": title,
            "body": body,
            "labels": ["bug"],
            "report_path": str(report_path),
        }
        with self._pending_bugreports_lock:
            self._pending_bugreports[request_id] = request
        self._emit({"type": "bug_report_confirmation_request", **request})
        self.log(
            f"Public filing requires confirmation. Destination: {GITHUB_ISSUES_URL}. "
            "Review the title and body, then confirm or cancel."
        )

    def _confirm_bugreport(self, request_id: str) -> None:
        """Consume the pending request, then submit it off the command reader."""
        with self._pending_bugreports_lock:
            request = self._pending_bugreports.pop(request_id, None)
        if request is None:
            self.error("No pending bug report confirmation (it may have been cancelled or already used).")
            return
        try:
            threading.Thread(
                target=self._submit_confirmed_bugreport_safe,
                args=(request,),
                daemon=True,
                name="bug-report-submit",
            ).start()
        except Exception as e:
            logger.exception("Failed to start confirmed bug report submission")
            self.error(f"Failed to start bug report submission: {e}")

    def _submit_confirmed_bugreport_safe(self, request: dict[str, Any]) -> None:
        """Worker entry point: never let a submission exception escape the thread."""
        try:
            self._submit_confirmed_bugreport(request)
        except Exception as e:
            logger.exception("Confirmed bug report submission failed")
            self.error(f"Bug report submission failed: {e}")

    def _cancel_bugreport(self, request_id: str) -> None:
        """Discard a pending public filing without reading credentials or sending anything."""
        with self._pending_bugreports_lock:
            request = self._pending_bugreports.pop(request_id, None)
        if request is None:
            self.log("No pending bug report to cancel.")
            return
        self.log(f"Public filing cancelled. Local report kept at {request['report_path']}.")

    def _submit_confirmed_bugreport(self, request: dict[str, Any]) -> None:
        """Submit a user-confirmed report. Only this path may publish publicly."""
        from arenamcp.bugreport import GITHUB_REPO, build_issue_url

        title = str(request["title"])
        body = str(request["body"])
        labels = list(request.get("labels") or ["bug"])

        try:
            import requests

            token = self._get_github_token()
            if token:
                self.log("Submitting confirmed bug report to GitHub API...")
                response = requests.post(
                    f"https://api.github.com/repos/{GITHUB_REPO}/issues",
                    headers={
                        "Accept": "application/vnd.github+json",
                        "Authorization": f"Bearer {token}",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    json={"title": title, "body": body, "labels": labels},
                    timeout=12,
                )
                if response.ok:
                    payload = response.json()
                    url = str(payload.get("html_url", "")).strip()
                    issue_number = payload.get("number")
                    self.log(
                        self._format_issue_success_message(
                            url=url,
                            issue_number=int(issue_number) if issue_number is not None else None,
                        )
                    )
                    if url and self._copy_to_clipboard(url):
                        self.log("GitHub issue URL copied to clipboard.")
                    return
                self.error(f"GitHub API issue creation failed: {response.status_code} {response.text[:240]}")
        except Exception as e:
            logger.warning("GitHub API submission failed: %s", e)

        import shutil

        gh = shutil.which("gh")
        if gh:
            try:
                self.log("GitHub API unavailable. Trying GitHub CLI...")
                result = subprocess.run(
                    [gh, "issue", "create", "--repo", GITHUB_REPO, "--title", title, "--body", body],
                    timeout=10,
                    **self._subprocess_kwargs_for_detached_io(capture_output=True),
                )
                if result.returncode == 0:
                    url = result.stdout.strip()
                    self.log(self._format_issue_success_message(url=url))
                    if url and self._copy_to_clipboard(url):
                        self.log("GitHub issue URL copied to clipboard.")
                    return
                stderr = (result.stderr or "").strip()
                logger.warning("gh issue create failed: %s", stderr)
                if stderr:
                    self.log(f"GitHub CLI issue creation failed: {stderr}")
            except Exception as e:
                logger.warning("gh issue submission failed: %s", e)
                self.log(f"GitHub CLI issue creation failed: {e}")

        issue_url = build_issue_url(title, body)
        self.log("Direct submission unavailable. Opening a prefilled GitHub issue in the browser...")
        if self._copy_to_clipboard(issue_url):
            self.log("Prefilled GitHub issue URL copied to clipboard.")
        try:
            opened = webbrowser.open(issue_url)
            if opened:
                self.log("Browser opened with prefilled issue draft.")
            else:
                self.log(
                    "Browser launch was not confirmed. Open the saved report and submit manually if needed."
                )
        except Exception as e:
            self.error(f"Bug report submission failed: {e}")

    def _handle_subscribe(self) -> None:
        """Show subscription status."""
        try:
            from arenamcp.settings import get_settings
            from arenamcp.subscription import SUBSCRIBE_URL, check_subscription

            license_key = get_settings().get("license_key", "")
            if not license_key:
                self.log(
                    f"No license key configured. Visit {SUBSCRIBE_URL} to subscribe, "
                    "then use /key YOUR_LICENSE_KEY"
                )
                return

            status = check_subscription(license_key, force=True)
            if status.is_valid:
                msg = f"Subscription active! Status: {status.status}"
                if status.expires_at:
                    msg += f", expires: {status.expires_at}"
                self.log(msg)
            else:
                self.log(f"Subscription issue: {status.message}. Visit {SUBSCRIBE_URL}")
        except Exception as e:
            self.error(f"Subscription check failed: {e}")

    def _handle_local_config(self, text: str) -> None:
        """Legacy /local command — local mode was removed (online-only)."""
        self.log(
            "Local mode was removed — the app is online-only via "
            "api.mtgacoach.com. Use /online to reconnect after an outage."
        )

    def _handle_switch_online(self) -> None:
        """Switch to online mode with validation."""
        coach = self._coach
        if not coach:
            return
        try:
            from arenamcp.backend_detect import validate_backend
            from arenamcp.settings import get_settings

            key = get_settings().get("license_key", "")
            if not key:
                self.error("No license key configured. Use /key to set one.")
                return

            self.log("Connecting to Online...")
            ok, err = validate_backend("online")
            if not ok:
                self.error(f"Online unavailable: {err}")
                return

            coach.set_backend("online", None)
            self.status("BACKEND", f"{coach.backend_name} ({coach.model_name or 'default'})")
            self.status("MODEL", coach.model_name or "default")
            self.log(f"Switched to {coach.backend_name}/{coach.model_name or 'default'}")
        except Exception as e:
            self.error(f"Online switch failed: {e}")

    def _handle_set_key(self, text: str) -> None:
        """Set license key and update live online backends immediately."""
        raw = (text or "").strip()
        if raw.startswith("/"):
            parts = raw.split(maxsplit=1)
            key = parts[1].strip() if len(parts) >= 2 else ""
        else:
            key = raw
        if not key:
            self.log("Usage: /key YOUR_LICENSE_KEY")
            return

        from arenamcp.settings import get_settings

        get_settings().set("license_key", key)
        coach = self._coach
        if coach is not None:
            seen: set[int] = set()
            for backend in (
                getattr(getattr(coach, "_coach", None), "_backend", None),
                getattr(coach, "_autopilot_backend", None),
            ):
                if backend is not None and id(backend) not in seen and hasattr(backend, "set_api_key"):
                    seen.add(id(backend))
                    backend.set_api_key(key)
        self.log(f"License key set: {key[:8]}...")

    def _handle_analyze_match(self) -> None:
        """Run post-match analysis on current game state."""
        coach = self._coach
        if not coach or not coach._coach:
            self.log("Coach not available")
            return
        try:
            coach.trigger_match_analysis()
        except Exception as e:
            self.error(f"Match analysis failed: {e}")

    def _handle_sideboard_recommendation(self) -> None:
        """Run Bo3 sideboarding recommendation."""
        coach = self._coach
        if not coach:
            self.log("Coach not available")
            return
        try:
            coach.get_sideboard_recommendations()
        except Exception as e:
            self.error(f"Sideboarding recommendation failed: {e}")
