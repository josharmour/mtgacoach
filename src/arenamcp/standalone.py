"""Standalone MTGA Coach - Lightweight MCP client with voice I/O.

This app runs the MCP server and connects to it as an MCP client,
using an LLM via mtgacoach.com (online) or a local model (Ollama/LM Studio)
for coaching advice with voice support.

Usage:
    python -m arenamcp.standalone --backend online
    python -m arenamcp.standalone --backend local
    python -m arenamcp.standalone --draft --set MH3

The MCP server handles all game state tracking; this client just:
- Polls MCP tools for state changes
- Passes state to local LLM for advice
- Handles voice I/O (PTT/VOX input, TTS output)
"""


# Load .env before other imports
def _load_dotenv():
    """Load environment variables from .env file if it exists."""
    import os
    from pathlib import Path

    for env_path in [Path(".env"), Path(__file__).parent.parent.parent / ".env"]:
        if env_path.exists():
            with open(env_path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, _, value = line.partition("=")
                        os.environ.setdefault(key.strip(), value.strip())
            break


_load_dotenv()

import argparse
import contextlib
import copy
import logging
import os
import signal
import subprocess  # noqa: F401  # test contract: monkeypatched via standalone.subprocess.Popen
import sys
import threading
import time
import traceback
from datetime import datetime
from typing import Any

from arenamcp.backend_health import (
    LOCAL_FALLBACK_PREFIX,
    BackendHealth,
    HealthState,
    is_backend_error_text,
    strip_health_tags,
)
from arenamcp.decision_arbiter import arbitrate
from arenamcp.emote_replies import _EmoteRepliesMixin
from arenamcp.game_plan import STRATEGIC_LANE, background_llm_allowed, circuit_snapshot, llm_available
from arenamcp.logging_config import LOG_DIR, LOG_FILE, configure_logging
from arenamcp.mana import get_local_seat_id
from arenamcp.plan_card import PlanCard
from arenamcp.settings import get_settings
from arenamcp.standalone_auto_queue import _AutoQueueMixin
from arenamcp.standalone_auto_reload import _AutoReloadMixin
from arenamcp.standalone_autopilot_capture import _AutopilotCaptureMixin
from arenamcp.standalone_concede import _ConcedeMixin
from arenamcp.standalone_deck import _DeckAnalysisMixin
from arenamcp.standalone_decks import _DeckLibraryMixin
from arenamcp.standalone_diagnostics import _DiagnosticsMixin
from arenamcp.standalone_draft_event import _DraftEventMixin
from arenamcp.standalone_hotkeys import _StandaloneHotkeysMixin
from arenamcp.standalone_mcp import MCPClient
from arenamcp.standalone_oops import _OopsMixin
from arenamcp.standalone_postmatch import _PostMatchMixin
from arenamcp.standalone_startup import _StartupMixin
from arenamcp.standalone_tempo import _TempoTracker
from arenamcp.standalone_ui import CLIAdapter, UIAdapter
from arenamcp.standalone_voice import _PipeVoiceOutput, _probe_sounddevice_import
from arenamcp.standalone_windows import _StandaloneWindowsMixin

__all__ = ["StandaloneCoach", "_PipeVoiceOutput"]

# Configure logging (shared with server.py via logging_config)
# Console handler disabled -- GUI/pipe adapter handles user-facing output.
configure_logging(console=False)

WATCHDOG_SCREENSHOT_DIR = LOG_DIR / "watchdog_screenshots"
WATCHDOG_SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
WATCHDOG_SCREENSHOT_MAX = 20  # Keep last N screenshots (pruned at match end)

logger = logging.getLogger(__name__)


class StandaloneCoach(
    _AutoQueueMixin,
    _AutoReloadMixin,
    _DraftEventMixin,
    _AutopilotCaptureMixin,
    _ConcedeMixin,
    _OopsMixin,
    _EmoteRepliesMixin,
    _StartupMixin,
    _DeckAnalysisMixin,
    _DeckLibraryMixin,
    _PostMatchMixin,
    _DiagnosticsMixin,
    _StandaloneWindowsMixin,
    _StandaloneHotkeysMixin,
):
    """Standalone coaching app using MCP client + local LLM."""

    def __init__(
        self,
        backend: str = "proxy",
        model: str | None = None,
        voice_mode: str = "ptt",
        draft_mode: bool = False,
        set_code: str | None = None,
        ui_adapter: UIAdapter | None = None,
        register_hotkeys: bool = True,
        autopilot: bool = False,
        dry_run: bool = False,
        afk: bool = False,
    ):
        self._register_keyboard = register_hotkeys

        # Load settings
        self.settings = get_settings()

        # Online-only: local mode was removed from the product (2026-06-11).
        # api.mtgacoach.com owns model routing; developer machines cycle
        # through its served models instead of pointing at local servers.
        requested_backend = backend or self.settings.get("mode", "online")
        if requested_backend not in (None, "online"):
            logger.info(f"Ignoring requested backend {requested_backend!r}: app is online-only")
        self._backend_name = "online"
        self._voice_mode = voice_mode or self.settings.get("voice_mode", "ptt")

        # Model resolution: only carry over saved model if it was saved for
        # online mode.
        if model:
            self._model_name = model
        else:
            saved_model = self.settings.get("model")
            saved_mode = self.settings.get("mode", "online")
            from arenamcp.gateway_models import is_test_model

            if is_test_model(saved_model):
                # An outside test model is a per-session choice. A restart
                # goes back to the served model, never silently to a paid one.
                saved_model = None
            if saved_model and saved_mode == self._backend_name:
                self._model_name = saved_model
            else:
                self._model_name = None

        self.draft_mode = draft_mode
        self.set_code = set_code.upper() if set_code else None

        # Autopilot
        # If the caller didn't explicitly opt in via --autopilot, restore
        # the last saved state so a launcher restart doesn't silently
        # leave autopilot off (previously caused long "pauses" where
        # priority was on the user but nothing was acting on advice).
        saved_autopilot = bool(self.settings.get("autopilot_enabled", False))
        self._autopilot_enabled = bool(autopilot or saved_autopilot)
        self._autopilot_restored_from_settings = bool(saved_autopilot) and not bool(autopilot)
        self._autopilot_dry_run = dry_run
        self._autopilot_afk = afk
        self._autopilot: Any | None = None  # AutopilotEngine instance
        self._autopilot_backend: Any | None = None  # Separate LLM backend for autopilot
        self._autopilot_capture_lock = threading.RLock()
        self._auto_queue_enabled = bool(self.settings.get("auto_queue_enabled", False))
        self._auto_queue_since = time.time()
        # On from the last session: Arena may be idle after a match (see
        # _arm_auto_queue_after_restart).
        self._auto_queue_restart_pending = self._auto_queue_enabled

        # State
        # advice_style can be "quick" (terse, speakable) or "chatty" (longer,
        # explanatory). Legacy values "concise"/"verbose" are still accepted.
        self.advice_style = "quick"
        self._advice_frequency = self.settings.get("advice_frequency", "every_priority")
        self._auto_deck_strategy = bool(self.settings.get("auto_deck_strategy", True))
        self._auto_post_match_analysis = bool(self.settings.get("auto_post_match_analysis", False))

        # TTS always enabled
        self._auto_speak = True
        self._screenshot_analysis_in_progress = False

        self.ui = ui_adapter or CLIAdapter()

        # Save validated configuration back to settings (ensure consistency)
        self.settings.set("mode", self._backend_name, save=False)
        self.settings.set("model", self._model_name, save=False)
        self.settings.set("voice_mode", self._voice_mode, save=False)
        self.settings.set("advice_frequency", self._advice_frequency, save=True)

        self._start_time = datetime.now()
        self._running = False
        self._restart_requested = False
        self._deck_analyzed = False
        self._mcp: MCPClient | None = None

        # Voice components
        self._voice_input = None
        self._voice_output = None

        # LLM backend
        self._coach = None
        self._trigger = None

        # Threads
        self._coaching_thread: threading.Thread | None = None
        self._voice_thread: threading.Thread | None = None
        # monotonic time the coaching loop last started an iteration
        self._loop_heartbeat: float | None = None

        # Background win plan
        self._win_plan_turn = 0  # Last turn a win plan was launched
        self._thinking_model = None  # Cached thinking model ID (lazy-init)
        self._pending_win_plan: str | None = None  # Stored viable plan text
        self._pending_win_plan_turns: int = 0  # N in "win-in-N"
        self._pending_win_plan_turn: int = 0  # Game turn when plan was generated

        # Match tracking for LLM context
        self._match_number: int = 0  # Incremented on each new match

        # Rolling in-match advice history (used for post-match analysis)
        self._advice_history: list[dict] = []

        # Post-match analysis
        # Bug B: per-match staging dict keyed by match_id string.
        # Value is {"advice_history", "missed_decisions", "result",
        #           "final_state", "replay_path"}.
        self._staged_analyses: dict[str, dict] = {}
        # Bug A: deep-copied snapshot from analysis-completion time,
        # plus the completed analysis text, for F7 bug reports.
        self._post_match_snapshot: dict | None = None
        self._post_match_analysis_text: str | None = None
        self._post_match_result: str | None = None
        self._game_end_handled: bool = False  # Prevents duplicate triggers
        # Game-end ownership (_PostMatchMixin): matches watched in play ->
        # game number, and recorded game ids -> result. Created on first use.
        self._watched_match_games = None
        self._recorded_game_ends = None
        self._match_boundary_ts: float = 0.0  # Suppress stale triggers after reset
        self._last_game_end_check_error: str = ""
        self._post_match_analysis_running: bool = False
        # Log offsets for the match in progress (arenamcp.match_bundle).
        self._match_bundle_ctx = None
        # Lightweight turn-by-turn replay recorder for opted-in subscribers.
        from arenamcp.match_replay import LiveReplayRecorder

        self._replay_recorder = LiveReplayRecorder()

        # Vision watchdog: tempo anomaly detection + missed decision tracking
        self._tempo_tracker = _TempoTracker()
        self._missed_decisions: list[dict] = []  # Accumulated per match
        self._vision_mapper: Any | None = None  # VisionMapper (shared with autopilot)
        self._vlm_card_cache: dict[int, str] = {}  # grpId -> resolved name (persists per match)
        self._vlm_card_failures: set[int] = set()  # grpIds we already tried and failed
        self._recent_gre_log: list[str] = []  # Ring buffer of recent GRE/decision log lines
        self._recent_gre_log_max = 30

        # Backend health status (deduped to avoid noisy UI writes)
        self._last_backend_status: str = ""
        self._last_backend_error: str = ""

        # Backend failure fallback state: when a backend fails with
        # auth/billing errors, we temporarily switch ALL calls to Ollama
        # and show a persistent error.  Cleared when user changes provider.
        self._backend_failed: bool = False
        self._original_backend: str | None = None
        self._original_model: str | None = None

        # Autopilot decision backstop: force decision triggers when parser noise
        # causes missed trigger edges after an executed action.
        self._last_forced_decision_sig: str | None = None
        self._last_forced_decision_ts: float = 0.0
        self._last_advised_decision_sig: str | None = None

        # Bridge decision poller: proactive decision detection via BepInEx plugin
        from arenamcp.gre_bridge import get_poller

        self._bridge_poller = get_poller()

        # Decision watchdog: autoplay never lets Arena's clock run out on a
        # pending request, whatever the triggers did (decision_watchdog.py).
        from arenamcp.decision_watchdog import DecisionWatchdog

        self._decision_watchdog = DecisionWatchdog()

        # Deterministic "dead no matter what" check: recommend conceding, and
        # with autoplay on, concede after a cancellable countdown.
        self._init_concede()
        # Arena's "Oops" emote when the autopilot gets stuck or clearly blunders.
        self._init_oops()

    @staticmethod
    def _build_pending_decision_signature(game_state: dict[str, Any]) -> str | None:
        pending = str(game_state.get("pending_decision") or "").strip()
        if not pending:
            return None

        decision_context = game_state.get("decision_context") or {}
        decision_type = str(decision_context.get("type") or "").strip()
        source_card = str(decision_context.get("source_card") or "").strip()
        source_id = decision_context.get("source_id")
        option_cards = decision_context.get("option_cards") or []
        legal_actions = game_state.get("legal_actions") or []

        if pending == "Action Required":
            return f"{pending}|{decision_type}|{len(legal_actions)}"

        parts = [
            pending,
            decision_type,
            source_card,
            str(source_id or ""),
            "|".join(str(card) for card in option_cards[:8]),
            "|".join(str(action) for action in legal_actions[:8]),
        ]
        return "||".join(parts)

    def _queue_screenshot_analysis(self) -> None:
        """Run screenshot analysis in the background (an automatic read, not the user's button)."""
        threading.Thread(
            target=self.take_screenshot_analysis,
            kwargs={"automatic": True},
            daemon=True,
        ).start()

    def _handle_unresolved_generic_selection(
        self,
        curr_state: dict[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        """Refresh a generic selection prompt and kick off vision if needed.

        Returns the refreshed state plus a boolean indicating whether the
        current trigger batch should stop so the selection can be resolved
        before lower-priority triggers fire.
        """
        pending = curr_state.get("pending_decision") or ""
        decision_context = curr_state.get("decision_context") or {}
        decision_type = str(decision_context.get("type") or "").lower()
        if pending not in ("Group Selection", "Order Cards", "Select Cards"):
            return curr_state, False

        time.sleep(0.2)
        try:
            self._mcp.poll_log()
        except Exception as e:
            logger.debug(f"poll_log failed before generic selection refresh: {e}")
        try:
            curr_state = self._normalize_turn_snapshot(self._mcp.get_game_state())
        except Exception as e:
            logger.debug(f"Failed to refresh generic selection state: {e}")

        pending = curr_state.get("pending_decision") or pending
        decision_context = curr_state.get("decision_context") or {}
        decision_type = str(decision_context.get("type") or "").lower()
        # A London-mulligan bottom shows hand cards the state already knows;
        # the planner (or the coach's bottom section) decides it. 2026-10-19
        # 09:30:33: the vision read said "Put Boltwave on the bottom" while
        # the autopilot bottomed Shock.
        if decision_type in ("scry", "surveil", "mulligan_bottom"):
            logger.info(
                "Resolved generic selection to %s without vision",
                decision_type,
            )
            return curr_state, False
        # The autopilot answers this selection through the bridge itself. A
        # screenshot read beside it is ~4 s of model time whose spoken advice
        # can contradict the submitted pick (ledger #81, 2026-10-19 11:35:29:
        # "Exile one of your duplicate Tectonic Hazards" 18 ms after the
        # autopilot exiled Shock). Coaching without the autopilot keeps it.
        if self._autopilot_drives(curr_state):
            logger.info(
                "Generic selection (%s/%s) is the autopilot's to answer — no screenshot analysis",
                pending,
                decision_type or "unknown",
            )
            return curr_state, False

        logger.info(
            f"Generic selection still unresolved ({pending}/{decision_type or 'unknown'}) — triggering screenshot analysis"
        )
        self._queue_screenshot_analysis()
        return curr_state, True

    def _set_backend_status(self, status: str) -> None:
        """Update backend status in UI only when the value actually changes."""
        if status == self._last_backend_status:
            return
        self._last_backend_status = status
        try:
            self.ui.status("BACKEND", status)
        except Exception as e:
            logger.debug(f"UI status update failed: {e}")

    def _report_backend_failure(self, detail: str) -> None:
        """Surface backend failures in UI/logs with deduping."""
        self._set_backend_status(f"ERROR ({self.backend_name})")
        short = (detail or "backend failure").strip().replace("\n", " ")[:180]
        if short and short != self._last_backend_error:
            self._last_backend_error = short
            try:
                self.ui.log(f"\n[BACKEND] {short}\n")
            except Exception as e:
                logger.debug(f"UI log update failed: {e}")

    def _mark_backend_healthy(self) -> None:
        """Clear backend failure status after successful responses."""
        self._last_backend_error = ""
        self._set_backend_status(f"OK ({self.backend_name})")

    @staticmethod
    def _get_local_seat_from_state(game_state: dict[str, Any]) -> int | None:
        """Return the local seat id from a serialized snapshot, if known."""
        return get_local_seat_id(game_state)

    def speak_advice(self, text: str, blocking: bool = True, *, speech_category: str | None = None) -> None:
        """Speak advice using local Kokoro TTS."""
        if not text:
            return

        # TTS must never read health tags aloud — display text keeps them.
        text = strip_health_tags(text)
        if not text:
            return

        # Filter out passive calls from TTS (User Request): Wait, Pass, etc.
        if self._is_passive_advice(text):
            return

        # Pass narrations are spoken at most once per cooldown window — one
        # "no responses, passing" explanation is useful, five per opponent
        # turn are not.
        if self._is_pass_narration(text):
            now = time.time()
            if now - getattr(self, "_last_pass_narration_at", 0.0) < self._PASS_NARRATION_COOLDOWN_S:
                logger.info(f"Muting repeated pass narration: {text[:60]!r}")
                return
            self._last_pass_narration_at = now

        # What was said and when: the only record of speech (2026-09-24
        # "advice way late" report had nothing to go on).
        logger.info(f"SPEAK: {text[:160]!r}")

        # Use local Kokoro TTS
        if self._voice_output:
            try:
                extra = (
                    {"category": speech_category or "advice"}
                    if hasattr(self.ui, "emit_speech_request")
                    else {}
                )
                self._voice_output.speak(text, blocking=blocking, **extra)
            except Exception as e:
                logger.error(f"Kokoro TTS error: {e}")
                # Kokoro ONNX sometimes raises access violations on the first
                # synthesis after model load. Retry once — subsequent calls
                # typically succeed.
                try:
                    import time as _time

                    _time.sleep(0.1)
                    self._voice_output.speak(text, blocking=blocking, **extra)
                    logger.info("Kokoro speak retry succeeded")
                except Exception as e2:
                    logger.error(f"Kokoro speak retry also failed: {e2}")

    def _probe_backend_health_at_startup(self) -> None:
        """Probe the LLM gateway once at boot and wire health transitions to the UI.

        A dead gateway must be announced at startup — not discovered mid-match
        as a stream of tagged error advice.
        """
        self._startup_connection_error = ""
        try:
            backend = getattr(self._coach, "_backend", None) if self._coach else None
            if backend is None:
                return
            # Import/construct the SDK at boot, outside a match's short action
            # deadline. A cold OpenAI client import can take several seconds.
            from arenamcp.backends.proxy import ProxyBackend

            if isinstance(backend, ProxyBackend):
                self._startup_status(
                    "initializing_client", "Preparing the LLM connection locally; advice waits until ready…"
                )
                backend.prepare_client()

            def _on_health_transition(snapshot: dict[str, Any]) -> None:
                try:
                    snapshot = dict(snapshot)
                    # The tracker keeps the last success detail; the boot
                    # probe's "OK (208ms)" must not narrate later recoveries.
                    boot_detail = getattr(self, "_startup_probe_detail", "")
                    if (
                        snapshot.get("state") == "ok"
                        and getattr(self, "_startup_probe_reported", False)
                        and boot_detail
                        and snapshot.get("detail") == boot_detail
                    ):
                        snapshot["detail"] = "model responding again"
                    emit = getattr(self.ui, "emit_backend_health", None)
                    if callable(emit):
                        emit(snapshot)
                    state = snapshot.get("state")
                    if state == "ok":
                        if getattr(self, "_startup_connection_error", ""):
                            self._startup_connection_error = ""
                            self._startup_complete()
                    elif state in ("degraded", "down") and snapshot.get("total_failures", 0):
                        if not getattr(self, "_startup_finished", False):
                            # Still starting up: a failing gateway IS a startup
                            # problem, and the startup card is the right place.
                            self._startup_connection_error = snapshot.get("detail") or "Model request failed"
                            self._startup_complete()
                        # else (#215): mid-match trouble is transient — a 4 s
                        # stream stall or a slow first token recovers on its
                        # own. The backend_health event above drives the
                        # sidebar's small status line; re-opening the "Startup
                        # needs attention" card here made a healthy install
                        # look broken mid-game.
                    logger.info(
                        f"Backend health transition: {snapshot.get('state')} — {snapshot.get('detail')}"
                    )
                except Exception as e:
                    logger.debug(f"Backend health transition emit failed: {e}")

            BackendHealth.instance().add_listener(_on_health_transition)

            # Only HTTP-style backends expose a probeable base URL.
            if not getattr(backend, "_base_url", None):
                logger.debug("Backend has no _base_url; skipping startup health probe")
                return

            # Class-level lookup: a Mock/SimpleNamespace backend in tests must
            # not look probeable just because attribute access succeeds.
            probe_inference = (
                getattr(backend, "probe_inference", None)
                if getattr(type(backend), "probe_inference", None) is not None
                else None
            )
            if not callable(probe_inference):
                logger.debug("Backend has no probe_inference; skipping startup health probe")
                return
            self._startup_status("checking_connection", "Checking the model server connection…")
            # A 1-token completion, not GET /models: LiteLLM answers the model
            # list with vLLM dead ("OK (208ms)" at 18:50:46 on 2026-10-06).
            state, detail = self._probe_inference_health(probe_inference)
            if state is HealthState.DOWN:
                self._startup_connection_error = detail
            logger.info(f"Backend health: {state.value.upper()} ({detail})")
            self.ui.log(f"Backend health: {state.value.upper()} ({detail})")
            if state is HealthState.DOWN:
                logger.warning(
                    "Backend health: DOWN — coaching will emit [BACKEND ERROR] until the gateway recovers"
                )
                with contextlib.suppress(Exception):
                    self.ui.log(
                        "[red]LLM gateway unreachable — coaching will show "
                        "[BACKEND ERROR] until it recovers.[/]"
                    )
            # Emit the boot snapshot so pipe-mode UIs get an initial state even
            # when no transition fired (probe OK from a fresh OK tracker).
            boot = BackendHealth.instance().snapshot()
            _on_health_transition(boot)
            self._startup_probe_detail = boot.get("detail") or ""
            self._startup_probe_reported = True
            self._start_public_gateway_canary(backend)
        except Exception as e:
            self._startup_connection_error = str(e)
            logger.debug(f"Startup backend health probe failed (non-fatal): {e}")

    _PUBLIC_CANARY_INTERVAL_S = 60.0

    def _start_public_gateway_canary(self, backend: Any) -> None:
        """Monitor public ``api.mtgacoach.com`` in the background when a local ``gateway_url`` override is active."""
        from arenamcp.backends.proxy import ONLINE_BASE_URL

        base_url = getattr(backend, "_base_url", None)
        if not base_url or base_url == ONLINE_BASE_URL or not getattr(backend, "_is_online", False):
            return
        if getattr(self, "_public_canary_started", False):
            return
        self._public_canary_started = True
        self._public_gateway_ok: bool | None = None
        logger.info(
            f"[PUBLIC GATEWAY] Local gateway_url override active ({base_url}); "
            f"monitoring public {ONLINE_BASE_URL} every {self._PUBLIC_CANARY_INTERVAL_S:.0f}s"
        )
        with contextlib.suppress(Exception):
            self.ui.log(f"Gateway override active: {base_url} (monitoring public api.mtgacoach.com)")

        def _loop() -> None:
            while getattr(self, "_running", True):
                self._check_public_gateway_once(backend)
                for _ in range(int(self._PUBLIC_CANARY_INTERVAL_S * 2)):
                    if not getattr(self, "_running", True):
                        return
                    time.sleep(0.5)

        threading.Thread(target=_loop, name="public-gateway-canary", daemon=True).start()

    def _check_public_gateway_once(self, backend: Any) -> bool:
        """Probe public ``api.mtgacoach.com`` once and report any DOWN/RECOVERED transitions."""
        from arenamcp.backends.proxy import ONLINE_BASE_URL, probe_public_gateway

        base_url = getattr(backend, "_base_url", ONLINE_BASE_URL)
        license_key = getattr(backend, "_api_key", "") or ""
        ok, detail = probe_public_gateway(license_key=license_key, timeout=6.0)
        prev = getattr(self, "_public_gateway_ok", None)
        self._public_gateway_ok = ok
        if not ok and prev is not False:
            logger.warning(
                f"[PUBLIC GATEWAY] DOWN — {ONLINE_BASE_URL} is unreachable ({detail}); "
                f"local gateway_url override ({base_url}) is still active"
            )
            with contextlib.suppress(Exception):
                self.ui.log(
                    f"[bold red]⚠ Public api.mtgacoach.com is DOWN ({detail}) — "
                    f"local override ({base_url}) is still active.[/]"
                )
                self.ui.status(f"⚠ Public api.mtgacoach.com DOWN ({detail})")
        elif ok and prev is False:
            logger.info(f"[PUBLIC GATEWAY] RECOVERED — {ONLINE_BASE_URL} is responding again ({detail})")
            with contextlib.suppress(Exception):
                self.ui.log(f"[green]✓ Public api.mtgacoach.com recovered ({detail}).[/]")
        elif ok and prev is None:
            logger.info(
                f"[PUBLIC GATEWAY] Canary OK ({detail}) while using gateway_url override ({base_url})"
            )
        return ok

    @staticmethod
    def _probe_inference_health(probe: Any) -> tuple[HealthState, str]:
        """Run the backend's 1-token inference probe; record it unless the probe did.

        ProxyBackend.probe_inference records its own outcome in BackendHealth
        and the shared circuit breaker; recording it again would count one
        failure twice.
        """
        tracker = BackendHealth.instance()
        before = tracker.snapshot()
        try:
            result = probe(timeout=8.0)
        except Exception as error:
            result = (False, f"inference probe failed: {error}")
        if isinstance(result, tuple) and len(result) == 2:
            ok, detail = bool(result[0]), str(result[1])
        else:
            ok, detail = bool(result), "inference probe"
        after = tracker.snapshot()
        recorded = (after.get("total_successes"), after.get("total_failures")) != (
            before.get("total_successes"),
            before.get("total_failures"),
        )
        if not recorded:
            if ok:
                tracker.record_success(detail=detail)
            else:
                tracker.record_failure(error=detail)
        return (HealthState.OK if ok else HealthState.DOWN), detail

    def _game_plan_card(self) -> PlanCard | None:
        """The sidebar plan card's one emitter, shared with the autopilot; None without a UI hook."""
        card = getattr(self, "_plan_card", None)
        if card is None:
            ui = getattr(self, "ui", None)
            ui_fn = getattr(ui, "game_plan", None) if ui is not None else None
            if not callable(ui_fn):
                return None
            card = self._plan_card = PlanCard(ui_fn)
        return card

    def _publish_game_plan(self, game_state: dict | None = None, *, throttled: bool = False) -> None:
        """Push the plan card (plan + board facts + outlook for ``game_state``).

        Deduped against what the card shows (the loop and the autopilot share
        the card); ``throttled`` pushes at most every ``SYNC_INTERVAL_S``. The
        source is "autopilot" while it is playing, else "coach". Never raises
        into the coaching loop; safe on a reform thread.
        """
        try:
            card = self._game_plan_card()
            coach = getattr(self, "_coach", None)
            if card is None or coach is None:
                return
            ensure = getattr(coach, "_ensure_game_plan_mgr", None)
            mgr = ensure() if callable(ensure) else getattr(coach, "_game_plan_mgr", None)
            if mgr is None:
                return
            # No window argument: is_window_given_up clears the given-up
            # window as it checks, which belongs to the coaching loop alone.
            source = "autopilot" if self._autopilot_drives() else "coach"
            push = card.sync if throttled else card.publish
            push(mgr, game_state, source=source)
        except Exception as error:
            logger.debug(f"plan card push failed: {error}")

    def _sync_game_plan(self, state: dict[str, Any]) -> None:
        """Repaint the plan card from this loop snapshot when what it shows changed (throttled).

        Runs every coaching-loop iteration whoever is playing: the opponent's
        turn fires only quiet triggers, so no advice or decision call repaints
        the card there (2026-10-18 match 02fc3a1d: the outlook showed
        "lethal on T14" for 22 s after the board said "dead in 2 turns").
        """
        if getattr(self, "draft_mode", False):
            return
        turn = state.get("turn") or {}
        if turn.get("turn_number") and state.get("match_id"):
            self._publish_game_plan(state, throttled=True)

    def _latest_game_state(self) -> dict[str, Any] | None:
        """The current snapshot, or None when it cannot be read (any thread)."""
        try:
            state = self._normalize_turn_snapshot(self._mcp.get_game_state())
        except Exception as error:
            logger.debug(f"latest game state unavailable: {error}")
            return None
        return state if isinstance(state, dict) and state else None

    # ----- LLM call discipline -----------------------------------------------
    #
    # 2026-10-06 standalone.log: with the autopilot driving, the coach still
    # made 14 threat_detected advice calls, a win-probability call and 31
    # win-in-N calls (none ever read), and re-ran plan_actions on 15
    # fall-throughs, all on the one vLLM server the autopilot's decision calls
    # use. During the 18:49-18:54 outage every trigger kept paying for failing
    # calls, and the empty-advice counter restarted the backend twice.

    def _autopilot_drives(self, state: dict[str, Any] | None = None) -> bool:
        """The autopilot is actually playing (this window), so the coach makes no model calls.

        False whenever the player has to act, and the coach then advises as
        before (2026-10-07 review: 537 of 798 fall-throughs got model advice
        under the old code, e.g. "Choose X = 2 ..." in advise-only standby or
        "Block Hushbringer with Icetill Explorer." with the bridge offline):
        the setting is off; its engine has not started; it is PAUSED; it stands
        by after the player's own play; its bridge is offline (a missing bridge
        must never break the coach); or it handed ``state``'s window to the
        player (MANUAL REQUIRED).
        """
        if not getattr(self, "_autopilot_enabled", False):
            return False
        engine = getattr(self, "_autopilot", None)
        if engine is None:
            return False
        try:
            if self._autopilot_control_status() != "AP:ON":
                return False
            cooling = getattr(engine, "in_manual_play_cooldown", None)
            if callable(cooling) and cooling() is True:
                return False
            bridge = getattr(engine, "_gre_bridge", None)
            if bridge is not None and getattr(bridge, "connected", True) is False:
                return False
            if state is not None:
                given_up = getattr(engine, "is_window_given_up", None)
                if callable(given_up) and given_up(state) is True:
                    return False
        except Exception as error:  # a status probe must never silence the coach
            logger.debug(f"autopilot status check failed: {error}")
            return False
        return True

    def _coach_backend(self) -> Any | None:
        return getattr(getattr(self, "_coach", None), "_backend", None)

    def _coach_llm_available(self) -> bool:
        """False only while the model server's circuit breaker is open."""
        backend = self._coach_backend()
        return True if backend is None else llm_available(backend)

    @staticmethod
    def _backend_failure_total() -> int:
        try:
            return int(BackendHealth.instance().snapshot().get("total_failures") or 0)
        except Exception:
            return 0

    def _empty_advice_is_backend_failure(self, failures_before: int) -> bool:
        """Count an empty answer toward a backend restart only when a model call failed.

        Deterministic empties (the planner withheld harmful targets: two were
        counted at 18:57:32 on 2026-10-06) and calls skipped while the breaker
        is open are not evidence of a hung backend, and restarting then only
        started more failing deck-analysis calls (18:51:16, 18:57:44).
        """
        if not self._coach_llm_available():
            return False
        if int(circuit_snapshot(self._coach_backend()).get("consecutive_failures") or 0) > 0:
            # The breaker has counted this failure: an outage is its job (it
            # opens after 3-5), and a restart cannot fix the server. A fast
            # failure (connection refused, instant 502) re-forced every 0.5 s
            # reached 3 empties in ~2.7 s, before the breaker's 5th failure,
            # and _reinit_coach threw the CoachEngine away (2026-10-07 review).
            return False
        return self._backend_failure_total() > failures_before

    def _poll_model_circuit(self) -> None:
        """One banner when the model server's circuit breaker opens, one when it closes."""
        backend = self._coach_backend()
        if backend is None:
            return
        open_now = not llm_available(backend)
        if open_now == getattr(self, "_model_circuit_open", False):
            return
        self._model_circuit_open = open_now
        circuit = circuit_snapshot(backend)
        if open_now:
            retry = circuit.get("retry_in_s")
            retry_text = f"; retry in {retry:.0f}s" if isinstance(retry, (int, float)) else ""
            detail = (
                f"Model server unavailable (circuit open{retry_text}): advice uses board math "
                "and the autopilot its deterministic fallbacks until it is back"
            )
            logger.warning(detail)
        else:
            detail = "Model server reachable again (circuit closed)"
            logger.info(detail)
        with contextlib.suppress(Exception):
            self.ui.log(f"[BACKEND] {detail}")
        emit = getattr(self.ui, "emit_backend_health", None)
        if callable(emit):
            snapshot = dict(BackendHealth.instance().snapshot())
            snapshot.update(
                state="down" if open_now else "ok", detail=detail, circuit=circuit, timestamp=time.time()
            )
            with contextlib.suppress(Exception):
                emit(snapshot)

    def _local_threat_line(self, game_state: dict[str, Any], threat: dict[str, Any]) -> str:
        """The deterministic threat line (tagged), for display without a model call."""
        line = ""
        if threat.get("combo"):
            # The drain-loop warning already names the combo and our answer;
            # the generic threat line would pick an unrelated card to "use on it".
            return f"{LOCAL_FALLBACK_PREFIX} {threat.get('warning', '')}".strip()
        advise = getattr(getattr(self, "_coach", None), "deterministic_advice", None)
        if callable(advise):
            with contextlib.suppress(Exception):
                line = advise(game_state, threat=threat) or ""
        if not line:
            line = f"Warning! {threat.get('name', 'Threat')}. {threat.get('warning', '')}".strip()
        return f"{LOCAL_FALLBACK_PREFIX} {line}"

    def _advise_without_llm(self, game_state: dict[str, Any], trigger: str, window_sig: str | None) -> None:
        """The autopilot is still playing but fell through this trigger: advise with no model call.

        (A window it handed to the player never gets here: see
        :meth:`_autopilot_drives`.) Reuses the autopilot's own advice for the
        window when it has some,
        else the deterministic line (combat solver or board math), at most
        once per window and advice text.
        """
        advice = None
        source = "autopilot plan"
        reuse = getattr(self._autopilot, "get_reusable_advice", None)
        if callable(reuse):
            with contextlib.suppress(Exception):
                advice = reuse(game_state)
        if not advice:
            source = "board math"
            advise = getattr(getattr(self, "_coach", None), "deterministic_advice", None)
            line = ""
            if callable(advise):
                with contextlib.suppress(Exception):
                    line = advise(game_state, trigger=trigger) or ""
            advice = f"{LOCAL_FALLBACK_PREFIX} {line}" if line else None
        if not advice:
            logger.info(f"Autopilot on: no coach model call for {trigger}, and no local advice to give")
            return
        turn = game_state.get("turn") or {}
        window = (
            game_state.get("match_id"),
            turn.get("turn_number"),
            turn.get("phase"),
            turn.get("step"),
            window_sig or game_state.get("pending_decision"),
            advice,
        )
        if window == getattr(self, "_last_local_advice_window", None):
            logger.debug(f"Local advice already given for this window: {advice[:60]!r}")
            return
        self._last_local_advice_window = window
        logger.info(f"ADVICE ({source}, autopilot on, no model call): {advice}")
        self._record_advice(advice, trigger, game_state=game_state)
        with contextlib.suppress(Exception):
            self.ui.advice(advice, "AUTOPILOT" if source == "autopilot plan" else "LOCAL")
        self.speak_advice(advice, blocking=False, speech_category="routine")

    def _maybe_refresh_game_plan(self, state: dict[str, Any]) -> None:
        """Start a due game-plan reform while no decision is pending (no-op when none is due).

        The plan for our next turn then forms during the opponent's turn
        without sharing the server with a decision call. The manager's
        cadence, the strategic lane and the breaker decide whether anything
        is sent.
        """
        coach = getattr(self, "_coach", None)
        ensure = getattr(coach, "_ensure_game_plan_mgr", None)
        if not callable(ensure) or getattr(self, "draft_mode", False):
            return
        turn = state.get("turn") or {}
        if not turn.get("turn_number") or not state.get("match_id") or state.get("game_over"):
            return
        if state.get("pending_decision") or state.get("stack"):
            return
        if getattr(self, "_autopilot_enabled", False):
            # The autopilot makes no strategy calls in AFK / land-drop modes.
            config = getattr(getattr(self, "_autopilot", None), "_config", None)
            if getattr(config, "afk_mode", False) or getattr(config, "land_drop_mode", False):
                return
        try:
            mgr = ensure()
            if mgr is None:
                return
            mgr.seed(getattr(coach, "_deck_strategy", None))

            def on_updated() -> None:
                # The answer lands 10-60 s after the reform started: show the
                # new plan against the board as it is now, not ``state``.
                self._publish_game_plan(self._latest_game_state() or state)

            mgr.request_reform(state, on_updated=on_updated)
        except Exception as error:
            logger.debug(f"game-plan refresh skipped: {error}")

    def _auto_win_plan_allowed(self, state: dict[str, Any]) -> bool:
        """Whether the automatic win-in-2/3 check may run at the start of our turn.

        On by default for coaching (setting ``auto_win_plan``; False turns it
        off). On 2026-10-06 it made 31 calls, 0 useful, and both "VIABLE"
        answers came while the opponent had lethal on board, so it never runs
        while the autopilot setting is on, while the model server is down, or
        when the board math says they kill us next attack or we have no clock.
        """
        if getattr(self, "_autopilot_enabled", False):
            return False
        settings = getattr(self, "settings", None)
        if settings is not None and not bool(settings.get("auto_win_plan", True)):
            return False
        backend = self._coach_backend()
        if backend is not None and not background_llm_allowed(backend):
            return False
        try:
            from arenamcp.board_assessment import assess

            assessment = assess(state)
        except Exception as error:
            logger.debug(f"board assessment unavailable for the win-in-N gate: {error}")
            assessment = None
        if assessment is not None and (
            assessment.opp_lethal_on_board or assessment.their_clock == 1 or assessment.our_clock is None
        ):
            logger.info(f"Win-in-N check skipped (board math): {assessment.facts_line()}")
            return False
        return True

    def _run_win_plan_worker(self, state: dict[str, Any]) -> None:
        """The win-in-N worker, holding the strategic lane (one background job at a time)."""
        token = STRATEGIC_LANE.try_acquire("win_in_n")
        if token is None:
            logger.info(f"Win-in-N check skipped: {STRATEGIC_LANE.holder} holds the strategic lane")
            return
        try:
            self._win_plan_worker(state)
        finally:
            STRATEGIC_LANE.release(token)

    @property
    def backend_name(self) -> str:
        return self._backend_name

    @backend_name.setter
    def backend_name(self, value: str):
        self._backend_name = value
        self.settings.set("mode", value)

    @property
    def model_name(self) -> str | None:
        return self._model_name

    @model_name.setter
    def model_name(self, value: str | None):
        self._model_name = value
        from arenamcp.gateway_models import is_test_model

        if is_test_model(value):
            return  # never the saved default: see __init__
        if value:
            self.settings.set("model", value)

    @property
    def voice_mode(self) -> str:
        return self._voice_mode

    @voice_mode.setter
    def voice_mode(self, value: str):
        self._voice_mode = value
        self.settings.set("voice_mode", value)
        if hasattr(self, "_voice_input") and self._voice_input:
            # Propagate to input handler if running
            # (Note: VoiceInput might need restart to change mode fully, preventing hot-swap here)
            pass

    @property
    def advice_frequency(self) -> str:
        return self._advice_frequency

    @advice_frequency.setter
    def advice_frequency(self, value: str):
        self._advice_frequency = value
        self.settings.set("advice_frequency", value)

    def _init_mcp(self) -> None:
        """Initialize MCP client connection."""
        logger.info("Initializing MCP server...")
        self._mcp = MCPClient()

        # Warm local databases in the background so the UI becomes usable
        # immediately. Scryfall stays fully lazy to avoid startup downloads.
        if not getattr(self, "_card_cache_warm_started", False):
            self._card_cache_warm_started = True
            threading.Thread(
                target=self._warm_local_card_caches,
                daemon=True,
                name="card-cache-warm",
            ).start()

    def _warm_local_card_caches(self) -> None:
        """Warm local card data sources without blocking startup."""
        logger.info("Warming local card databases in background...")
        try:
            from arenamcp.card_db import get_card_database

            get_card_database()
            logger.info("Local card database warmup complete")
        except Exception as e:
            logger.warning(f"Failed to warm local card databases: {e}")

    def _init_llm(self) -> None:
        """Initialize LLM backend for coaching."""
        if self.draft_mode:
            return  # Draft mode uses MCP's built-in draft helper

        from arenamcp.coach import CoachEngine, GameStateTrigger, create_backend

        # Pass UI subtask callback for real-time progress display
        progress_cb = self.ui.subtask if self.ui else None

        llm_backend = create_backend(self.backend_name, model=self.model_name, progress_callback=progress_cb)
        actual_model = getattr(llm_backend, "model", "unknown")

        logger.info(f"Created {self.backend_name} backend with model: {actual_model}")
        self._validate_model_on_launch()
        self._coach = CoachEngine(backend=llm_backend)
        self._sync_narration_mode()
        # Log full backend diagnostics at startup
        backend_info = self._coach.get_backend_info()
        logger.info(f"[BACKEND-DIAG] {backend_info}")
        self.ui.log(f"  Backend: {backend_info['backend_name']} | Model: {backend_info['model']}")
        self._trigger = GameStateTrigger()

        # Track consecutive failures for automatic fallback
        self._consecutive_errors = 0
        self._max_errors_before_fallback = 3

    def _init_vision_mapper(self) -> None:
        """Vision mapper is disabled in streamlined mode."""
        self._vision_mapper = None

    def _game_plan_background_suspended(self) -> bool:
        """Whether background game-plan work must wait for a deck analysis.

        #205: the coach's gate waits only ``_PLAN_WAITS_FOR_DECK_ANALYSIS_S``
        for the playbook, then the plan forms on the board facts (and whatever
        archetype seed exists) while the analysis keeps building in the
        background. Waiting for the whole analysis left the first match on a
        changed deck list with no plan for turns 3-5.
        """
        coach = getattr(self, "_coach", None)
        if coach is None:
            return False
        try:
            return bool(coach._deck_analysis_blocks_plan())
        except Exception:
            return False

    def _init_autopilot(self) -> None:
        """Initialize autopilot components (requires LLM backend + MCP)."""
        try:
            from arenamcp.action_planner import ActionPlanner
            from arenamcp.autopilot import AutopilotConfig, AutopilotEngine
            from arenamcp.coach import create_backend

            if not self._mcp:
                self._init_mcp()

            if not self._coach:
                self._init_llm()
            if not self._coach:
                self.ui.log("[red]Autopilot: no LLM backend available[/]")
                return

            # Autoplay acts only through the GRE bridge on every platform. On
            # native macOS without the injected bridge library this engine
            # still starts and hands each window back to the player (MANUAL
            # REQUIRED with the relaunch hint); the coach keeps advising from
            # the log (docs/DECISIONS.md 2026-10-18).
            autopilot_backend = create_backend(self._backend_name, model=self._model_name)
            self._autopilot_backend = autopilot_backend

            config = AutopilotConfig(
                dry_run=self._autopilot_dry_run,
                afk_mode=self._autopilot_afk,
                enable_tts_preview=True,
            )

            planner = ActionPlanner(
                autopilot_backend,
                timeout=config.planning_timeout,
                land_drop_first=config.land_drop_first,
                deck_strategy_fn=self.get_deck_strategy,
                deck_playbook_fn=self.get_deck_playbook,
                separate_strategy_planning=bool(self.settings.get("separate_strategy_planning", False)),
                pivotal_thinking=bool(self.settings.get("pivotal_thinking", True)),
            )

            config.autoplay_speech = self.settings.get("autoplay_speech", "actions")
            self._autopilot = AutopilotEngine(
                planner=planner,
                get_game_state=self._mcp.get_game_state,
                config=config,
                speak_fn=lambda text, blocking: self.speak_advice(text, blocking, speech_category="routine"),
                ui_advice_fn=self.ui.advice if self.ui else None,
                decision_progress_fn=self._mark_coaching_progress,
                bug_report_fn=self._auto_bug_report_bridge_fallback,
                ui_turn_plan_fn=(self.ui.turn_plan if self.ui and hasattr(self.ui, "turn_plan") else None),
                ui_game_plan_fn=(self.ui.game_plan if self.ui and hasattr(self.ui, "game_plan") else None),
            )
            self._autopilot._advice_recorder = self._record_advice
            self._autopilot._stuck_report_fn = self._auto_capture_autopilot_stuck
            self._autopilot._oops_fn = self._oops_report
            # #711: a plan that returns after this game's concede was accepted
            # is obsolete even before the snapshot shows the intermission. The
            # game key is captured before planning, so the next game's counter
            # cannot hide the acknowledgment for the game being planned.
            self._autopilot._game_key_fn = self._autopilot_game_key
            self._autopilot._conceded_game_fn = self._conceded_game_for_autopilot
            # A typed decision's model call is cancelled when the bridge
            # prefetch thread sees a different request (BridgeDecisionPoller).
            _watch = getattr(getattr(self, "_bridge_poller", None), "watch_requests", None)
            if callable(_watch):
                self._autopilot._request_watch_fn = _watch
            # The log catch-up wait reads Player.log itself (not just the parsed state).
            self._autopilot._poll_log_fn = self._mcp.poll_log if self._mcp else None
            # One plan card for the loop and the autopilot: one dedupe, one picture.
            self._autopilot._plan_card = self._game_plan_card()
            if self._coach:
                self._autopilot._game_plan_mgr = self._coach._ensure_game_plan_mgr()
                if self._autopilot._game_plan_mgr:
                    sep_active = (
                        planner._separate_strategy_active()
                        if hasattr(planner, "_separate_strategy_active")
                        else bool(getattr(planner, "separate_strategy_planning", False))
                    )
                    self._autopilot._game_plan_mgr.separate_strategy_planning = sep_active
                    # #205: wait only briefly for a deck analysis (the coach's
                    # bounded gate). Suspending on _deck_strategy_pending for
                    # the whole multi-minute playbook build left the first
                    # match on a changed deck list with no game plan at all.
                    self._autopilot._game_plan_mgr.background_suspended_fn = (
                        self._game_plan_background_suspended
                    )

            mode = "DRY-RUN" if self._autopilot_dry_run else "LIVE"
            afk = " (AFK)" if self._autopilot_afk else ""
            self.ui.log(f"[bold green]Autopilot initialized (GRE bridge): {mode}{afk}[/]")
            logger.info(f"Autopilot initialized: {mode}{afk}")
        except ImportError as e:
            self.ui.log(f"[red]Autopilot unavailable (missing deps): {e}[/]")
            self._autopilot_enabled = False
        except Exception as e:
            self.ui.log(f"[red]Autopilot init failed: {e}[/]")
            logger.error(f"Autopilot init failed: {e}", exc_info=True)
            self._autopilot_enabled = False

    def _sync_narration_mode(self) -> None:
        coach = getattr(self, "_coach", None)
        if coach is not None:
            engine = getattr(self, "_autopilot", None)
            paused = getattr(getattr(engine, "state", None), "value", None) == "paused"
            coach.narration_mode = (
                "autopilot" if getattr(self, "_autopilot_enabled", False) and not paused else "advisor"
            )

    def _completed_match_wait(self, state: dict[str, Any]) -> bool:
        """A finished match must not generate more tactical advice or inputs."""
        from arenamcp import server

        match_id = state.get("match_id")
        finished_id = server.get_completed_match_for_navigation().get("match_id")
        if state.get("_bridge_match_finished") is True:
            idle_id = getattr(server.watcher, "idle_completed_match_id", None)
            if idle_id and match_id in (None, idle_id):
                match_id = finished_id = idle_id
        if not match_id or finished_id != match_id:
            self._completed_match_notice_id = None
            return False
        if getattr(self, "_completed_match_notice_id", None) != match_id:
            self._completed_match_notice_id = match_id
            self.ui.advice("Match finished.", "MATCH")
        return True

    def _bridge_judged_state(self, curr_state: dict[str, Any], bridge_up: bool) -> dict[str, Any]:
        """The snapshot to arbitrate a decision from while the bridge is up.

        The loop overlays bridge fields only when poll() reports a NEW
        decision, so a decision that is still pending (re-forced by the
        backstop) reads as "bridge connected and idle" and gets dropped. Judge
        from a copy carrying the poller's latest result instead; the live
        snapshot itself stays un-overlaid (#205: stale bridge actions).
        """
        if not bridge_up or self._bridge_poller is None or curr_state.get("_bridge_request_class"):
            return curr_state
        judged = copy.deepcopy(curr_state)
        with contextlib.suppress(Exception):
            self._bridge_poller.enrich_snapshot(judged)
        return judged

    def _live_request_handed_to_user(self, resp: dict[str, Any] | None = None) -> bool:
        """The bridge's live request is one the autopilot already declared MANUAL REQUIRED for."""
        engine = getattr(self, "_autopilot", None)
        check = getattr(engine, "request_handed_to_user", None)
        if not callable(check):
            return False
        if resp is None:
            latest = getattr(getattr(self, "_bridge_poller", None), "latest_pending", None)
            resp = latest() if callable(latest) else None
        return bool(resp) and bool(check(resp))

    def _bridge_pending_label(self) -> str | None:
        """Label of the request the bridge last saw pending ("Search Library"), else None."""
        poller = getattr(self, "_bridge_poller", None)
        latest = getattr(poller, "latest_pending", None)
        if not callable(latest):
            return None
        try:
            resp = latest()
        except Exception as e:
            logger.debug(f"bridge pending label failed: {e}")
            return None
        if not resp:
            return None
        from arenamcp.gre_bridge import _get_bridge_request_label

        return _get_bridge_request_label(resp.get("request_type"), resp.get("request_class"))

    def _live_autoplay_active(self) -> bool:
        """True when autopilot is enabled for live (non-dry-run, non-land-drop) execution."""
        engine = getattr(self, "_autopilot", None)
        config = getattr(engine, "_config", None)
        return bool(
            getattr(self, "_autopilot_enabled", False)
            and engine is not None
            and not getattr(config, "dry_run", False)
            and not getattr(config, "land_drop_mode", False)
        )

    def _tick_decision_watchdog(self, curr_state: dict[str, Any]) -> str | None:
        """Escalate a bridge request that autoplay has left unanswered.

        Runs every loop iteration, independent of triggers. Returns "replan"
        (the caller forces decision_required), "submitted" (a safe default
        went to Arena; this iteration's snapshot is stale), "alerted", or None.
        See arenamcp.decision_watchdog for the thresholds.
        """
        watchdog = getattr(self, "_decision_watchdog", None)
        if watchdog is None:
            return None
        engine = getattr(self, "_autopilot", None)
        poller = getattr(self, "_bridge_poller", None)
        if not self._live_autoplay_active() or engine is None or poller is None:
            watchdog.reset()
            return None
        bridge = getattr(poller, "_bridge", None)
        frozen = getattr(bridge, "client_frozen_reason", None)
        if isinstance(frozen, str) and frozen:
            from arenamcp.autopilot_models import AutopilotState

            watchdog.reset()
            # Never overwrite an unrelated manual pause with a readiness wait reason,
            # otherwise refresh_automation_readiness() would unpause it on recovery.
            if getattr(engine, "_state", None) != AutopilotState.PAUSED or getattr(
                engine, "_automation_wait_reason", None
            ):
                engine._automation_wait_reason = frozen
            engine._state = AutopilotState.PAUSED
            notice = (getattr(bridge, "connection_generation", None), frozen)
            if getattr(self, "_frozen_client_notice", None) != notice:
                self._frozen_client_notice = notice
                logger.error("[WATCHDOG] %s", frozen)
                with contextlib.suppress(Exception):
                    self.ui.advice(frozen, "AUTOPILOT")
                self.speak_advice(frozen, blocking=False, speech_category="essential")
            return "paused"
        from arenamcp.autopilot_models import AutopilotState

        was_frozen = getattr(self, "_frozen_client_notice", None) is not None
        self._frozen_client_notice = None
        refresh = getattr(engine, "refresh_automation_readiness", None)
        resumed = bool(callable(refresh) and refresh(curr_state))
        if was_frozen and (resumed or getattr(engine, "_state", None) != AutopilotState.PAUSED):
            logger.info("[WATCHDOG] Arena main thread resumed — autoplay ready")
        if not poller.connected:
            watchdog.reset()
            return None
        try:
            resp = poller.latest_pending()
        except Exception as e:
            logger.debug(f"watchdog: bridge read failed: {e}")
            return None
        if not resp:
            # Bug #206: the bridge can miss Arena's follow-up priority request
            # entirely (after our own shouldStop cast it reported the old
            # decision cleared and never surfaced the new one). Player.log
            # still knows whose decision it is: let the engine synthesize a
            # request from decisionPlayer + TimerState so the watchdog can
            # act when the bridge reports nothing.
            synth = getattr(engine, "log_priority_request", None)
            if callable(synth):
                synthesized: Any = None
                with contextlib.suppress(Exception):
                    synthesized = synth(curr_state)
                if isinstance(synthesized, dict) and synthesized:
                    resp = synthesized
        bridge = getattr(poller, "_bridge", None)
        last_answer = float(getattr(bridge, "last_submission_at", 0.0) or 0.0)
        from arenamcp.decision_clock import decision_seconds_remaining
        from arenamcp.request_tracker import request_window

        current_window = request_window(curr_state)
        watchdog_window = (
            (curr_state.get("match_id"), curr_state.get("game_number"), *current_window)
            if current_window is not None
            else None
        )
        remaining = decision_seconds_remaining(
            curr_state,
            not_before=watchdog.clock_window_started_at(resp, window=watchdog_window) - 3.0,
        )
        judged = curr_state
        handed = False
        if watchdog.may_act(
            resp, window=watchdog_window, last_answer_at=last_answer, clock_remaining_s=remaining
        ):
            judged = self._bridge_judged_state(curr_state, True)
            with contextlib.suppress(Exception):
                cooling = getattr(engine, "in_manual_play_cooldown", None)
                handed = bool(
                    self._autopilot_control_status() != "AP:ON"
                    or (callable(cooling) and cooling())
                    or engine.is_window_given_up(judged)
                    or self._live_request_handed_to_user(resp)
                )
        step = watchdog.step(
            resp,
            window=watchdog_window,
            last_answer_at=last_answer,
            clock_remaining_s=remaining,
            handed_to_user=handed,
        )
        if step is None:
            return None
        if step.action == "replan":
            logger.warning(f"[WATCHDOG] {step.describe()} — forcing a re-plan")
            return "replan"
        if step.action == "safe_default":
            logger.warning(f"[WATCHDOG] {step.describe()} — submitting a safe default")
            submitted, detail = engine.watchdog_safe_default(judged, reason=step.describe())
            if not submitted and detail in ("autopilot busy", "no request pending"):
                # A plan holds the engine, or the request was just answered:
                # look again next iteration instead of crying wolf. Exception
                # (#206): a log-derived request the bridge cannot see has no
                # safe default that could ever submit — fall through to the
                # loud alert instead of deferring until Arena's rope expires.
                log_derived = isinstance(resp, dict) and bool(resp.get("_log_derived"))
                # A log-only signal just after a successful submission can be
                # the gap between a cost and its search. Give the bridge a
                # bounded chance to publish the successor, unless time is critical.
                settling = log_derived and watchdog.bridge_settling(last_answer, step)
                if detail == "autopilot busy" or not log_derived or settling:
                    logger.info(f"[WATCHDOG] safe default deferred for {step.label}: {detail}")
                    watchdog.retry_safe_default()
                    return None
            watchdog.note_safe_default(submitted)
            if submitted:
                logger.warning(f"[WATCHDOG] safe default sent for {step.label}: {detail}")
                text = f"Autoplay took too long on {step.label}, so it {detail}."
                with contextlib.suppress(Exception):
                    self.ui.advice(text, "AUTOPILOT")
                self.speak_advice(text, blocking=False, speech_category="essential")
                return "submitted"
            logger.warning(f"[WATCHDOG] no safe default for {step.label}: {detail}")
            step = watchdog.step(
                resp,
                window=watchdog_window,
                last_answer_at=last_answer,
                clock_remaining_s=remaining,
                handed_to_user=handed,
            )
            if step is None:
                return None
        clock = f" — about {step.remaining_s:.0f} seconds left" if step.remaining_s is not None else ""
        text = (
            f"MANUAL REQUIRED: answer {step.label} in Arena now{clock}. Autoplay has no safe choice for it."
        )
        logger.warning(f"[WATCHDOG] {step.describe()} — {text}")
        with contextlib.suppress(Exception):
            self.ui.advice(text, "AUTOPILOT")
            self.ui.log(f"[WATCHDOG] {text}")
        self.speak_advice(text, blocking=False, speech_category="essential")
        return "alerted"

    def _autopilot_control_status(self) -> str:
        if not self._autopilot_enabled:
            return "AP:OFF"
        engine = self._autopilot
        state = getattr(engine, "state", None)
        if getattr(state, "value", None) == "paused":
            return "AP:PAUSED"
        return "AP:ON"

    def set_autopilot(self, enabled: bool) -> bool:
        """Idempotently set the autopilot state. Returns the resulting state.

        Unlike toggle_autopilot, repeated or raced calls converge on the
        requested state instead of flip-flopping (fable-improvements.md
        item 6 — live 2026-06-09: a state probe and a UI click
        double-toggled autopilot off mid-match).
        """
        currently_on = bool(self._autopilot_enabled and self._autopilot)
        if currently_on == bool(enabled):
            return currently_on
        return self.toggle_autopilot()

    def toggle_autopilot(self) -> bool:
        """Toggle autopilot on/off at runtime. Returns new enabled state."""
        # Any autoplay switch is the user taking over: stop a concede countdown
        # and drop any Oops waiting to be sent.
        self.cancel_concede("autopilot toggled")
        self._oops_clear("autoplay was toggled")
        if self._autopilot_enabled and self._autopilot:
            # Turn OFF: abort any in-flight plan, disable
            self._autopilot.on_abort()
            self._autopilot_enabled = False
            self._suspend_auto_queue()
            # Clean up the separate autopilot backend
            ap_backend = getattr(self, "_autopilot_backend", None)
            if ap_backend:
                if hasattr(ap_backend, "close"):
                    try:
                        ap_backend.close()
                    except Exception as e:
                        logger.debug(f"Autopilot backend close error: {e}")
                self._autopilot_backend = None
            logger.info("Autopilot toggled OFF")
            self._sync_narration_mode()
            try:
                self.settings.set("autopilot_enabled", False)
            except Exception as e:
                logger.debug(f"Failed to persist autopilot_enabled=False: {e}")
            return False
        else:
            # Turn ON: initialize if needed, then enable
            if not self._autopilot:
                self._autopilot_dry_run = False
                self._autopilot_afk = False
                self._init_autopilot()
            if self._autopilot:
                # Reset lock only if the owner thread is gone. Force-releasing
                # a lock held by a live thread silently corrupts state.
                if self._autopilot._lock.locked():
                    owner_id = self._autopilot._lock_owner_thread_id
                    owner_alive = owner_id is not None and any(
                        t.ident == owner_id and t.is_alive() for t in threading.enumerate()
                    )
                    if owner_alive:
                        logger.error(
                            f"Autopilot: lock held by alive thread {owner_id} — "
                            f"refusing to force-release. Wait a few seconds or restart the coach."
                        )
                        self.ui.log(
                            "[red]Autopilot: previous session still running. "
                            "Try again shortly or restart the coach.[/]"
                        )
                        return False
                    logger.warning("Autopilot: lock owner thread is gone, safely resetting")
                    self._autopilot._release_lock()
                # Clear abort/skip/confirm events from previous session —
                # on_abort() sets _abort_event which persists across toggles
                # and causes process_trigger() to bail out immediately.
                if getattr(self, "_autopilot_bug_needs_reset", False):
                    # A request already running when the bug was captured may
                    # have re-filled the planner memo after our first abort.
                    # We have verified its owner is gone; discard that intent.
                    planner = getattr(self._autopilot, "_planner", None)
                    if planner is not None:
                        planner._turn_memo = None
                        planner._turn_intent = None
                    self._autopilot_bug_needs_reset = False
                self._autopilot._clear_events()
                self._frozen_client_notice = None
                bridge = getattr(getattr(self, "_bridge_poller", None), "_bridge", None)
                if getattr(bridge, "client_frozen_reason", None):
                    probe = getattr(bridge, "probe_frozen_recovery", None)
                    if callable(probe):
                        with contextlib.suppress(Exception):
                            if probe(timeout=1.0):
                                refresh = getattr(self._autopilot, "refresh_automation_readiness", None)
                                if callable(refresh):
                                    refresh({})
                self._autopilot_enabled = True
                self._finish_autopilot_recovery("autopilot_resumed")
                self._sync_narration_mode()
                logger.info("Autopilot toggled ON")
                try:
                    self.settings.set("autopilot_enabled", True)
                except Exception as e:
                    logger.debug(f"Failed to persist autopilot_enabled=True: {e}")
                return True
            else:
                logger.warning("Autopilot toggle failed: init unsuccessful")
                return False

    def _validate_model_on_launch(self) -> None:
        """Warn (and fall back) if the configured model isn't actually served.

        The gateway can advertise stale aliases; a saved model that no longer
        exists silently misroutes. Query the endpoint's live /v1/models and,
        if our model isn't there, reset to the server-assigned default.
        Best-effort: never blocks startup.
        """
        model = self.model_name
        if not model:
            return  # None == server-assigned default; always valid
        try:
            from arenamcp.coach import get_models_for_mode

            served = {mid for _label, mid in get_models_for_mode(self.backend_name) if mid}
            if served and model not in served:
                self.ui.log(
                    f"[yellow]Configured model '{model}' is not served by this "
                    f"endpoint — using the default. Available: "
                    f"{', '.join(sorted(served))}[/]"
                )
                logger.warning(
                    "Configured model %r not in served list %s — falling back to default",
                    model,
                    sorted(served),
                )
                self.model_name = None
                self.settings.set("model", None, save=True)
        except Exception as e:
            logger.debug("model validation skipped: %s", e)

    def _init_voice(self) -> None:
        """Initialize voice I/O components.

        Uses a subprocess probe to detect when sounddevice/PortAudio hangs
        during audio device enumeration (e.g. problematic ASIO/virtual drivers).
        """
        logger.info(f"_init_voice called, backend_name={self.backend_name}")

        # In pipe mode (native GUI), delegate speech to the desktop UI worker
        # instantly without loading duplicate ONNX models in this process.
        if hasattr(self.ui, "emit_game_state"):
            self._voice_output = _PipeVoiceOutput(self.ui)
            voice_id, voice_desc = self._voice_output.current_voice
            self.ui.status("VOICE", f"{voice_desc}")
            self.ui.log(f"TTS ready: {voice_desc}")
            return

        sd_ok, sd_reason = _probe_sounddevice_import(timeout_seconds=8.0)

        if not sd_ok:
            logger.error(f"sounddevice probe failed - disabling voice: {sd_reason}")
            self.ui.status("VOICE", "Audio init failed - voice disabled")
            self.ui.error("Audio driver issue: voice/TTS disabled. Check audio devices.")
            return

        try:
            from arenamcp.tts import VoiceOutput
        except Exception as e:
            logger.error(f"TTS import failed - disabling voice: {e}")
            self.ui.status("VOICE", "TTS unavailable - voice disabled")
            self.ui.error("Voice/TTS modules unavailable. Check install/audio setup.")
            return

        # Initialize local TTS
        try:
            logger.info("Initializing TTS...")
            self._voice_output = VoiceOutput()
            voice_id, voice_desc = self._voice_output.current_voice
            logger.info(f"TTS voice: {voice_desc}")
            self.ui.status("VOICE", f"TTS Voice: {voice_desc}")

            # Warm up ONNX model in background so first speak() is fast
            threading.Thread(target=self._voice_output.warmup, daemon=True, name="tts-warmup").start()
        except Exception as e:
            logger.error(f"TTS init failed - disabling voice: {e}")
            self._voice_output = None
            self.ui.status("VOICE", "TTS init failed - voice disabled")
            self.ui.error("TTS failed to initialize. Check audio devices/drivers.")
            return

        self._voice_input = None

    def _emit_control_status_snapshot(self, actual_model: str | None) -> None:
        """Emit the current control-state snapshot for GUI frontends."""
        self.ui.status("AUTO_QUEUE", "ON" if getattr(self, "_auto_queue_enabled", False) else "OFF")
        streak = self._reconcile_saved_loss_streak()
        limit = self._loss_limit()
        if not self._auto_queue_enabled and limit > 0 and streak.get("losses", 0) >= limit:
            self.ui.status("AUTO_QUEUE_DETAIL", self._loss_stop_detail(limit))
            self._emit_loss_safeguard_advice()
        model_value = actual_model or self.model_name or "default"
        self.ui.status("MODEL", str(model_value))
        self.ui.status("STYLE", self.advice_style)
        self.ui.status("AUTOPILOT", self._autopilot_control_status())
        self.ui.status("DRY_RUN", "ON" if getattr(self, "_autopilot_dry_run", False) else "OFF")

        afk_enabled = self._autopilot_afk
        if self._autopilot is not None:
            afk_enabled = bool(getattr(self._autopilot, "_afk", afk_enabled))
        self.ui.status("AFK", "ON" if afk_enabled else "OFF")

        land_only = False
        if self._autopilot is not None:
            land_only = bool(getattr(self._autopilot, "_land_only", False))
        self.ui.status("LAND_ONLY", "ON" if land_only else "OFF")

        voice_output = self._voice_output
        if voice_output is not None:
            try:
                _voice_id, voice_desc = voice_output.current_voice
                self.ui.status("VOICE", voice_desc)
            except Exception:
                pass

            try:
                speed = float(voice_output.speed)
                self.ui.status("SPEED", f"{speed:.1f}x")
            except Exception:
                pass

            try:
                muted = bool(voice_output.muted)
                self.ui.status("MUTE", "Muted" if muted else "Unmuted")
            except Exception:
                pass

    # --- Urgency-aware polling intervals ---
    _POLL_BRIDGE = 0.15  # Bridge connected with pending decision (fast)
    _POLL_URGENT = 0.5  # Pending decision, mulligan, stack interaction
    _POLL_ACTIVE = 1.0  # Our turn with priority, combat phase
    _POLL_NORMAL = 1.5  # Opponent's turn, calm board state
    _POLL_IDLE = 2.5  # No active match

    # A wake (new GRE request in the log, changed bridge request) ends the
    # sleep early, but loop iterations stay at least this far apart so a
    # chatty log cannot spin the loop (each iteration emits UI snapshots and
    # asks the bridge for card positions).
    _WAKE_MIN_GAP_S = 0.05

    def _loop_wake_event(self) -> threading.Event | None:
        wake = getattr(getattr(self, "_mcp", None), "wake_event", None)
        return wake if isinstance(wake, threading.Event) else None

    def _wait_for_wake(self, timeout: float) -> bool:
        """Sleep up to ``timeout``; return early (True) when the loop is woken.

        Threads: the log watcher and the bridge prefetch thread only set the
        event; this (the coaching thread) is the only one that clears it, right
        after waking, so a wake that arrives during the next iteration is kept.
        """
        wake = self._loop_wake_event()
        if wake is None:
            time.sleep(timeout)
            return False
        started = time.monotonic()
        woken = wake.wait(timeout)
        if woken:
            wake.clear()
            gap = self._WAKE_MIN_GAP_S - (time.monotonic() - started)
            if gap > 0:
                time.sleep(gap)
        return woken

    def _start_bridge_prefetch(self) -> None:
        """Fetch the bridge's pending request on its own ~50 ms thread (BridgeDecisionPoller)."""
        start = getattr(self._bridge_poller, "start_prefetch", None)
        if not callable(start):
            return
        try:
            start(self._loop_wake_event())
        except Exception as e:
            logger.debug(f"bridge prefetch did not start: {e}")

    def _get_poll_interval(self, game_state: dict[str, Any]) -> float:
        """Determine polling interval based on game state urgency.

        Uses short-lived bursts during high-urgency windows (pending decisions,
        combat, stack) and calmer intervals during idle or opponent turns.

        Args:
            game_state: Current game state dict.

        Returns:
            Sleep interval in seconds.
        """
        # No match active — idle polling
        turn = game_state.get("turn", {})
        turn_num = turn.get("turn_number", 0)
        if turn_num == 0:
            return self._POLL_IDLE

        # Pending decision — urgent (player must act)
        # Use faster bridge polling when bridge is providing decision data
        if game_state.get("pending_decision"):
            if self._bridge_poller.connected:
                return self._POLL_BRIDGE
            return self._POLL_URGENT

        # Stack has items — something is resolving, need quick updates
        stack = game_state.get("stack", [])
        if stack:
            return self._POLL_URGENT

        # Combat phase — fast transitions between declare/block/damage
        phase = turn.get("phase", "")
        if "Combat" in phase:
            return self._POLL_ACTIVE

        # Our turn with priority — we may need to act
        local_seat = game_state.get("local_seat_id")
        priority = turn.get("priority_player")
        if local_seat and priority == local_seat:
            return self._POLL_ACTIVE

        # Default: opponent's turn or calm state
        return self._POLL_NORMAL

    def _emit_pipe_snapshots(
        self,
        *,
        game_state: dict[str, Any] | None = None,
        draft_state: dict[str, Any] | None = None,
    ) -> None:
        """Forward pipe-mode snapshots to the desktop frontend when available."""
        emit_game_state = getattr(self.ui, "emit_game_state", None)
        if callable(emit_game_state) and isinstance(game_state, dict):
            emit_game_state(game_state)

        emit_draft_state = getattr(self.ui, "emit_draft_state", None)
        if callable(emit_draft_state) and isinstance(draft_state, dict):
            emit_draft_state(draft_state)

        # Emit periodic heartbeat to desktop frontend
        now_ts = time.time()
        if now_ts - getattr(self, "_last_pipe_heartbeat_time", 0.0) >= 2.0:
            self._last_pipe_heartbeat_time = now_ts
            emit_hb = getattr(self.ui, "emit_heartbeat", None)
            if callable(emit_hb):
                emit_hb({"time": now_ts})

        emit_mcts_tree = getattr(self.ui, "emit_mcts_tree", None)
        if callable(emit_mcts_tree) and isinstance(game_state, dict) and game_state.get("turn"):
            turn = game_state.get("turn", {})
            sig = (
                turn.get("turn_number"),
                turn.get("phase"),
                turn.get("step"),
                turn.get("active_player"),
                len(game_state.get("hand", [])),
                len(game_state.get("battlefield", [])),
                len(game_state.get("stack", [])),
                game_state.get("pending_decision"),
            )
            if getattr(self, "_last_emitted_mcts_sig", None) != sig:
                self._last_emitted_mcts_sig = sig
                try:
                    from arenamcp.mcts_evaluator import MCTSEvaluator

                    mcts_eval = MCTSEvaluator.evaluate(game_state)
                    if mcts_eval:
                        emit_mcts_tree(mcts_eval.to_dict())
                except Exception as exc:
                    logger.debug(f"emit_mcts_tree failed: {exc}")

    def _reconcile_wedged_target(self, curr_state: dict[str, Any]) -> bool:
        """Reconcile a bridge-idle reading against a wedged target decision.

        The arbiter drops ``decision_required`` when the bridge is connected
        and idle (the 2026-06-09 ghost-decision guard). But if the snapshot
        shows a target/selection decision whose source spell is STILL on the
        stack, "idle" may be a premature "cleared" from the plugin — the
        multi-target wedge (Sheltered by Ghosts / Shardmage's Rescue), where
        an Aura sits on the stack waiting for a target the bridge thinks it
        already submitted.

        Force ONE fresh live poll. If MTGA now reports a pending request, let
        the trigger through (the overlay merely lagged). If the live poll is
        also idle while the spell is still stuck, surface a manual-required
        notice ONCE per wedged spell, then keep suppressing so we don't spam
        autopilot/TTS.

        Returns True to DROP the trigger (suppress), False to LET IT THROUGH.
        """
        if not hasattr(self, "_wedge_source"):
            self._wedge_source: int | None = None
            self._wedge_since: float = 0.0
            self._wedge_notified: bool = False

        ctx = curr_state.get("decision_context") or {}
        pending = str(curr_state.get("pending_decision") or "")
        is_target_wait = (
            str(ctx.get("type") or "") in ("target_selection", "select_n", "search")
            or "Target" in pending
            or "Select" in pending
        )
        if not is_target_wait:
            return True  # nothing target-shaped to reconcile; drop as arbitered

        try:
            source_id = int(ctx.get("source_id") or 0)
        except (TypeError, ValueError):
            source_id = 0
        stack_ids = {
            int(c.get("instance_id") or 0) for c in (curr_state.get("stack") or []) if isinstance(c, dict)
        }
        if not source_id or source_id not in stack_ids:
            # Source already resolved / left the stack → genuinely stale.
            self._wedge_source = None
            self._wedge_notified = False
            return True

        # Snapshot overlay may lag MTGA — force a fresh live poll.
        bridge = getattr(self._bridge_poller, "_bridge", None)
        if bridge is not None:
            try:
                live = bridge.get_pending_actions()
            except Exception as e:
                logger.debug(f"wedge reconcile live poll failed: {e}")
                live = None
            if live and live.get("has_pending"):
                logger.info(
                    "Arbiter reconcile: live bridge poll shows a pending request "
                    "— letting decision_required through"
                )
                return False

        # Genuine wedge: spell stuck on the stack, bridge can't see the request.
        now = time.time()
        if self._wedge_source != source_id:
            self._wedge_source = source_id
            self._wedge_since = now
            self._wedge_notified = False
        if (now - self._wedge_since) > 2.5 and not self._wedge_notified:
            self._wedge_notified = True
            name = str(ctx.get("source_card") or "a spell")
            logger.warning(
                "Autopilot wedged: %s is waiting for a target the bridge can't submit — manual action needed",
                name,
            )
            with contextlib.suppress(Exception):
                self.ui.status("MANUAL", f"Select target for {name} in MTGA")
        return True

    def _mark_coaching_progress(self) -> None:
        """A submitted nested decision is progress even before the loop cycles."""
        # Background/UI activity must not conceal a blocked coaching thread.
        if threading.current_thread() is getattr(self, "_coaching_thread", None):
            self._loop_heartbeat = time.monotonic()

    _LOOP_STALL_WARN_S = 15.0
    _LOOP_STALL_POLL_S = 2.0

    def _coaching_stall_watchdog(self) -> None:
        """Log where the coaching thread is stuck when the loop stops cycling.

        2026-09-24: the loop froze twice for ~70s inside the attack solver and
        the log showed only a silent gap. Every trigger, bridge poll and
        spoken line waits on this thread, so a stall must name its cause.
        """
        stalled_since: float | None = None
        while self._running:
            time.sleep(self._LOOP_STALL_POLL_S)
            beat = self._loop_heartbeat
            thread = self._coaching_thread
            if beat is None or thread is None or not thread.is_alive():
                continue
            now = time.monotonic()
            if now - beat < self._LOOP_STALL_WARN_S:
                if stalled_since is not None:
                    logger.warning(f"Coaching loop resumed after ~{beat - stalled_since:.0f}s stalled")
                    stalled_since = None
                continue
            if stalled_since == beat:
                continue
            stalled_since = beat
            frame = sys._current_frames().get(thread.ident)
            stack = "".join(traceback.format_stack(frame)[-15:]) if frame else "(no frame)\n"
            logger.warning(f"Coaching loop stalled for {now - beat:.0f}s; coaching thread is at:\n{stack}")

    def _coaching_loop(self) -> None:
        """Poll MCP for game state and provide coaching, with auto-draft detection."""
        logger.info("Coaching loop started")

        # Now that the coaching loop is running, we can optionally kick off
        # TTS warmup in a background thread. On this machine the Kokoro ONNX
        # load can still monopolize the GIL for long stretches even from a
        # worker thread, which stalls the live coaching loop after its first
        # iteration and leaves the GUI stuck on "waiting for MTGA".
        #
        # Keep eager warmup for the legacy in-process UI, but skip it for the
        # pipe/desktop frontend where coaching responsiveness matters more than
        # hiding first-speech latency.
        if self._voice_output and hasattr(self._voice_output, "warmup"):
            if hasattr(self.ui, "emit_game_state"):
                logger.info("Skipping eager TTS warmup in pipe mode to keep coaching loop responsive")
            else:
                threading.Thread(target=self._voice_output.warmup, daemon=True, name="tts-warmup").start()

        prev_state: dict[str, Any] = {}
        seat_announced = False
        last_priority_log_signature = None
        last_priority_state_line = ""
        last_priority_progress_note = "startup"
        last_actionable_window_signature = None
        last_actionable_window_started_at = 0.0
        last_actionable_window_log_at = 0.0
        actionable_window_stall_seconds = 4.0

        last_advice_turn = 0
        last_advice_phase = ""
        _hb_consecutive_failures = 0
        # Critical triggers that always fire regardless of frequency setting
        # Combat triggers removed - too noisy for "start_of_turn" mode
        # decision_required added - scry, discard, target choices need immediate advice
        CRITICAL_PRIORITY = {
            "stack_spell",
            "stack_spell_yours",
            "stack_spell_opponent",
            "low_life",
            "opponent_low_life",
            "decision_required",
            "threat_detected",
            "losing_badly",
        }

        # Match ID tracking — reset coaching state when match changes
        last_match_id = None

        # Draft/Sealed detection state
        in_draft_mode = False
        in_sealed_mode = False
        sealed_analyzed = False
        last_draft_pack = 0
        last_draft_pick = 0
        last_active_draft_at = 0.0
        draft_inactive_grace_seconds = 5.0

        while self._running:
            self._loop_heartbeat = time.monotonic()
            try:
                self._sync_narration_mode()
                self._publish_arena_connection_status()
                self._poll_model_circuit()
                # Poll for new log content (watchdog backup - Windows often misses events)
                self._mcp.poll_log()

                # Emit a game_state heartbeat EVERY iteration so the UI panel
                # stays in sync, even when the loop later `continue`s out
                # (draft path, stale-advice retry, etc.) and skips the
                # bottom-of-loop emit. Without this, the Game State panel
                # gets stuck on its initial placeholder while advice still
                # flows through the LLM-based events.
                try:
                    hb_state = self._mcp.get_game_state()
                    if isinstance(hb_state, dict):
                        _hb_consecutive_failures = 0
                        self._emit_pipe_snapshots(game_state=hb_state)
                except Exception:
                    _hb_consecutive_failures += 1
                    if _hb_consecutive_failures >= 5:
                        logger.warning(
                            "MCP heartbeat failed %d consecutive times — "
                            "coach is blind (log parsing or MCP may be down)",
                            _hb_consecutive_failures,
                        )

                # Check for active draft/sealed first
                draft_pack = self._mcp.get_draft_pack()
                self._emit_pipe_snapshots(draft_state=draft_pack)
                if draft_pack.get("is_active") or draft_pack.get("is_building"):
                    self._poll_deck_preparation(False)

                # Autoplay of a joined draft event owns its picks, deck and
                # event screens; advice-only draft handling stays out of its way.
                if self._poll_draft_event(draft_pack):
                    time.sleep(0.5)
                    continue

                if draft_pack.get("is_building"):
                    self.ui.status("DECK", "Building a 40-card draft deck")
                    self._advise_draft_build(draft_pack)
                    in_draft_mode = False
                    in_sealed_mode = False
                    self.draft_mode = False
                    time.sleep(1.0)
                    continue

                if draft_pack.get("is_active"):
                    pack_num = draft_pack.get("pack_number", 0)
                    pick_num = draft_pack.get("pick_number", 0)
                    is_sealed = draft_pack.get("is_sealed", False)

                    # Don't reset the active-draft timer on stale pack ghosts.
                    # Once the draft ends, MTGA stops sending events but the old
                    # pack data lives in is_active = True forever. Without this
                    # guard the timer resets every loop and the draft-ended
                    # detection at line ~2135 never fires — meaning the post-draft
                    # pool analysis and deck suggestion are silently skipped.
                    if not (pack_num == last_draft_pack and pick_num == last_draft_pick and in_draft_mode):
                        last_active_draft_at = time.time()

                    if is_sealed:
                        # SEALED MODE
                        if not in_sealed_mode:
                            in_sealed_mode = True
                            in_draft_mode = False
                            self.draft_mode = True
                            set_code = draft_pack.get("set_code", "???")
                            if not self.set_code:
                                self.set_code = set_code
                            self.ui.status("SEALED", f"Detected sealed event: {set_code}")
                            self.ui.log("[SEALED] Waiting for pool to be opened...\n")
                            logger.info(f"Auto-detected sealed: {set_code}")

                        # Check if pool is ready for analysis
                        if not sealed_analyzed:
                            sealed_result = self._mcp.get_sealed_pool()
                            pool_size = sealed_result.get("pool_size", 0)

                            if pool_size > 0:
                                sealed_analyzed = True
                                self.ui.log(f"\n[SEALED] Pool opened ({pool_size} cards)")
                                self.ui.log(sealed_result.get("detailed_text", ""))
                                self.ui.log("")

                                # Speak the recommendation
                                advice = sealed_result.get("spoken_advice", "")
                                if advice:
                                    logger.info(f"SEALED ADVICE: {advice}")
                                    self.speak_advice(advice)

                        time.sleep(2.0)  # Slower polling for sealed
                        continue

                    else:
                        # DRAFT MODE
                        pack_num = draft_pack.get("pack_number", 0)
                        pick_num = draft_pack.get("pick_number", 0)
                        cards = draft_pack.get("cards", [])

                        # New pack detected
                        if cards and (pack_num != last_draft_pack or pick_num != last_draft_pick):
                            if not in_draft_mode:
                                in_draft_mode = True
                                in_sealed_mode = False
                                self.draft_mode = True
                                set_code = draft_pack.get("set_code", "???")
                                if not self.set_code:
                                    self.set_code = set_code
                                self.ui.status("DRAFT", f"Detected draft: {set_code}")
                                self.ui.log("[DRAFT] Auto-switching to draft advice mode\n")
                                logger.info(f"Auto-detected draft: {set_code}")

                            # Use composite evaluation (WR + on-color + synergy + card type)
                            eval_result = self._mcp.evaluate_draft_pack()
                            if eval_result.get("is_active") and eval_result.get("evaluations"):
                                backend = getattr(getattr(self, "_coach", None), "_backend", None)
                                if backend is not None:
                                    from arenamcp.draft_advisor import DraftAdvisor

                                    if getattr(self, "_draft_advisor", None) is None:
                                        self._draft_advisor = DraftAdvisor(backend)
                                    eval_result = self._draft_advisor.recommend(draft_pack, eval_result)
                                self._mcp.poll_log()
                                live_pack = self._mcp.get_draft_pack()
                                if (
                                    not live_pack.get("is_active")
                                    or live_pack.get("event_name") != draft_pack.get("event_name")
                                    or live_pack.get("pack_number") != pack_num
                                    or live_pack.get("pick_number") != pick_num
                                    or [card.get("grp_id") for card in live_pack.get("cards", [])]
                                    != [card.get("grp_id") for card in cards]
                                    or live_pack.get("picked_cards") != draft_pack.get("picked_cards")
                                ):
                                    logger.info(
                                        "Draft window changed while planning; discarding stale recommendation"
                                    )
                                    continue
                                advice = eval_result["spoken_advice"]
                                picked = eval_result.get("picked_count", 0)

                                # Log detailed scores for the top picks
                                top_evals = eval_result["evaluations"]
                                detail_parts = []
                                for e in top_evals[:3]:
                                    wr = f"{e['gih_wr'] * 100:.0f}%" if e.get("gih_wr") else "N/A"
                                    reasons = ", ".join(e.get("all_reasons", []))
                                    detail_parts.append(
                                        f"  {e['name']}: score={e['score']:.0f} WR={wr} [{reasons}]"
                                    )
                                detail_log = "\n".join(detail_parts)
                                self.ui.log(
                                    f"\n[DRAFT P{pack_num}P{pick_num}] ({picked} picked)\n{detail_log}\n"
                                )
                                logger.info(f"DRAFT: P{pack_num}P{pick_num} - {advice}")
                                show_advice = getattr(self.ui, "advice", None)
                                if callable(show_advice):
                                    show_advice(eval_result.get("detailed_advice") or advice, "DRAFT")
                                self.speak_advice(advice, blocking=False)
                                last_draft_pack = pack_num
                                last_draft_pick = pick_num
                            elif eval_result.get("is_active"):
                                self.ui.log(f"\n[DRAFT P{pack_num}P{pick_num}] No evaluated picks\n")
                                logger.warning(
                                    f"Draft eval returned no evaluations for P{pack_num}P{pick_num}"
                                )
                                last_draft_pack = pack_num
                                last_draft_pick = pick_num

                        time.sleep(1.0)  # Faster polling during draft
                        continue

                else:
                    if in_draft_mode or in_sealed_mode:
                        inactive_for = time.time() - last_active_draft_at
                        if inactive_for < draft_inactive_grace_seconds:
                            # MTGA briefly clears the current pack between picks.
                            # Keep draft mode alive until the next pack arrives.
                            time.sleep(0.5)
                            continue

                # Not in draft/sealed - regular game coaching
                if in_draft_mode or in_sealed_mode:
                    mode_name = "Sealed" if in_sealed_mode else "Draft"
                    in_draft_mode = False
                    in_sealed_mode = False
                    sealed_analyzed = False
                    self.draft_mode = False
                    last_active_draft_at = 0.0
                    self.ui.log(f"\n[{mode_name.upper()}] {mode_name} complete, switching to game coaching\n")
                    logger.info(f"{mode_name} ended, resuming game coaching")
                    last_draft_pack = 0
                    last_draft_pick = 0

                curr_state = self._normalize_turn_snapshot(self._mcp.get_game_state())

                self._emit_pipe_snapshots(game_state=curr_state, draft_state=draft_pack)

                turn = curr_state.get("turn", {})
                turn_num = turn.get("turn_number", 0)
                phase = turn.get("phase", "")
                curr_match_id = curr_state.get("match_id")
                step = turn.get("step", "")
                active_player = turn.get("active_player", 0)
                priority_player = turn.get("priority_player", 0)
                local_seat = self._get_local_seat_from_state(curr_state)
                pending_decision = str(curr_state.get("pending_decision") or "").strip()
                legal_actions = curr_state.get("legal_actions", []) or []
                priority_owner = "YOU" if local_seat and priority_player == local_seat else "OPP"
                active_owner = "YOU" if local_seat and active_player == local_seat else "OPP"
                priority_signature = (
                    curr_match_id,
                    turn_num,
                    phase,
                    step,
                    active_player,
                    priority_player,
                    local_seat,
                    pending_decision,
                    len(legal_actions),
                )
                pending_suffix = f" | decision={pending_decision}" if pending_decision else ""
                state_line = (
                    f"T{turn_num} {phase}/{step or '-'} | active={active_owner}({active_player}) "
                    f"| priority={priority_owner}({priority_player}) | legal={len(legal_actions)}"
                    f"{pending_suffix}"
                )
                if turn_num > 0 and priority_signature != last_priority_log_signature:
                    self.ui.log(f"[STATE] {state_line}")
                    last_priority_log_signature = priority_signature
                    last_priority_state_line = state_line

                if turn_num > 0 and self._has_actionable_priority_window(curr_state):
                    actionable_window_signature = (
                        priority_signature,
                        tuple(str(action or "") for action in legal_actions[:8]),
                    )
                    now = time.time()
                    if actionable_window_signature != last_actionable_window_signature:
                        last_actionable_window_signature = actionable_window_signature
                        last_actionable_window_started_at = now
                        last_actionable_window_log_at = 0.0
                    else:
                        elapsed = now - last_actionable_window_started_at
                        if (
                            elapsed >= actionable_window_stall_seconds
                            and now - last_actionable_window_log_at >= actionable_window_stall_seconds
                        ):
                            window_summary = self._summarize_actionable_window(curr_state)
                            self.ui.log(
                                "[STUCK?] "
                                f"priority still YOU for {elapsed:.1f}s | {last_priority_state_line or state_line} "
                                f"| window={window_summary} | last={last_priority_progress_note}"
                            )
                            last_actionable_window_log_at = now
                else:
                    last_actionable_window_signature = None
                    last_actionable_window_started_at = 0.0
                    last_actionable_window_log_at = 0.0

                # Resolve unknown cards via VLM (only when using a local VLM backend)
                # ── GAME END DETECTION ──
                # PRIMARY: the parser thread's game-end signal (IntermissionReq,
                # the bridge's intermission or finalMatchResult). It fires
                # immediately even if the loop was blocked on the LLM, names its
                # match and game, and is taken exactly once: recorded for a game
                # this loop watched in play (whether or not there is advice),
                # discarded otherwise (log catch-up on startup). Ownership is the
                # watched match, not last_match_id, so an end that lands with the
                # match-boundary reset below (X -> None) is still recorded.
                try:
                    from arenamcp.server import game_state as gs

                    if gs.game_ended_event.is_set():
                        self._take_game_end_signal(gs, curr_state)
                except Exception as e:
                    msg = str(e)
                    if msg != self._last_game_end_check_error:
                        self._last_game_end_check_error = msg
                        logger.warning(f"Game-end event check failed: {e}")

                # SECONDARY: Detect match boundary via match_id change.
                # Two cases:
                #   (a) match_id goes FROM something TO a different value (new match started)
                #   (b) match_id goes FROM something TO None (match ended, back to menu)
                match_id_changed = curr_match_id != last_match_id
                if match_id_changed and last_match_id is not None:
                    self._match_number += 1
                    logger.info(
                        f"Match boundary detected ({last_match_id} -> {curr_match_id}), match #{self._match_number}, resetting coaching state"
                    )

                    # New game state can name dynamic grpIds the previous
                    # one couldn't — allow the bridge to re-ask.
                    try:
                        from arenamcp import dynamic_cards

                        dynamic_cards.reset_asked()
                    except Exception:
                        pass

                    # A1: card-facts record-use log lines are once per card
                    # per match; forget them with the other coaching state so
                    # a card served in two matches logs again.
                    try:
                        from arenamcp import line_search_moves

                        line_search_moves.reset_record_use_log()
                    except Exception:
                        pass

                    # Fallback for a game end the signal above never brought.
                    # A move to another match proves the game is over; a drop
                    # to no match without a game end is a reset Arena resumes
                    # from (Bo3 game 2's mulligan "ghost state" reset), so its
                    # packet and bundle stay open and nothing is recorded.
                    from arenamcp.match_bundle import game_bundle_id

                    left_game = game_bundle_id(last_match_id, self._watched_games().get(last_match_id))
                    if left_game not in self._recorded_games() and (
                        curr_match_id is not None or self._has_explicit_game_end_evidence()
                    ):
                        boundary_result = self._detect_match_result() or "unknown"
                        # Trigger analysis if game_end detection above missed it
                        if self._advice_history and not self._game_end_handled:
                            self._game_end_handled = True
                            self._remember_recorded_game(left_game, boundary_result)
                            self._stage_post_match_analysis(
                                match_result=boundary_result,
                                final_state=dict(prev_state) if prev_state else None,
                                replay_path=self._get_latest_replay_path(),
                                match_id=left_game,
                                reason="match-boundary",
                            )
                        packet_path = None
                        try:
                            from arenamcp.match_packets import stop_match_packet

                            packet_path = self._finalize_match_packet(
                                stop_match_packet(), boundary_result, dict(prev_state) if prev_state else None
                            )
                        except Exception as e:
                            logger.warning(f"Failed to save match packet on match-boundary: {e}")
                        self._finish_match_bundle(
                            result=boundary_result,
                            final_state=dict(prev_state) if prev_state else None,
                            packet_path=packet_path,
                            reason="match-boundary",
                        )

                    prev_state = {}
                    last_advice_turn = 0
                    last_advice_phase = ""
                    seat_announced = False
                    self._advice_history = []
                    self._deck_analyzed = False
                    self._game_end_handled = False
                    # Note: _post_match_analysis_text is NOT cleared here —
                    # it persists until F7 is pressed or a new analysis replaces it.
                    self._tempo_tracker.reset()
                    recorder = getattr(self, "_replay_recorder", None)
                    if recorder is not None:
                        recorder.reset()
                    self._missed_decisions = []
                    self._recent_gre_log.clear()
                    self._vlm_card_cache.clear()
                    self._vlm_card_failures.clear()
                    self._bridge_poller.reset()
                    if self._coach:
                        self._coach.clear_deck_strategy()
                    # Suppress stale triggers for one cycle after match
                    # boundary reset. prev_state={} causes check_triggers to
                    # fire false positives (new_turn, land_played, etc.)
                    # because it sees the reconstructed state as entirely new.
                    self._match_boundary_ts = time.time()
                if match_id_changed:
                    last_match_id = curr_match_id
                    if curr_match_id is not None:
                        # Packet and bundle for this match's current game (game
                        # 2/3 of a Bo3 after the between-games reset included).
                        self._start_game_recording(curr_match_id, curr_state.get("game_number"))
                # A room/mulligan observed before turn 1 is already our match:
                # an opponent can concede there (15b43f5b, #5 recurrence).
                # MatchCompleted also re-binds old IDs during startup catch-up;
                # that finished match must not acquire ownership after its end
                # was discarded above merely because its ID is visible again.
                if curr_match_id is not None and (
                    turn_num > 0 or (gs.last_ended_game() or {}).get("match_id") != curr_match_id
                ):
                    self._note_watched_game(curr_match_id, curr_state.get("game_number"))

                try:
                    self._observe_loss_review(curr_state, gs)
                except Exception:
                    logger.exception("Loss-streak observation failed")

                # Debug: Log if turn_num is 0 (every 30 seconds)
                if turn_num == 0:
                    if not hasattr(self, "_last_turn0_log"):
                        self._last_turn0_log = 0
                    if time.time() - self._last_turn0_log > 30:
                        logger.debug(
                            f"turn_num=0, players={len(curr_state.get('players', []))}, battlefield={len(curr_state.get('battlefield', []))}"
                        )
                        self._last_turn0_log = time.time()

                # TERTIARY: Detect new game (turn number decreased) — fallback for same-match restarts
                if turn_num > 0 and turn_num < last_advice_turn:
                    self._match_number += 1
                    logger.info(
                        f"New game detected in coaching loop (turn {last_advice_turn} -> {turn_num}), match #{self._match_number}, resetting advice tracking"
                    )

                    # Only launch fallback post-match analysis when we have
                    # explicit end-of-game evidence. A turn drop can also happen
                    # after relaunch or mid-game resync, and using it alone
                    # causes false "post-match analysis" loops.
                    if (
                        self._advice_history
                        and not self._game_end_handled
                        and self._has_explicit_game_end_evidence()
                    ):
                        self._game_end_handled = True
                        self._stage_post_match_analysis(
                            match_result=self._detect_match_result(),
                            final_state=dict(prev_state) if prev_state else None,
                            replay_path=self._get_latest_replay_path(),
                            reason="turn-drop",
                        )
                    elif self._advice_history and not self._game_end_handled:
                        logger.info(
                            "Skipping fallback post-match analysis on turn-drop: "
                            "no explicit game-end evidence"
                        )
                    # Bo3: game 2/3 of the same match id gets its own packet and
                    # bundle (the game-end signal consumed game 1's context); runs
                    # before the advice history is cleared below.
                    self._begin_next_game_bundle(curr_match_id)

                    prev_state = {}
                    last_advice_turn = 0
                    last_advice_phase = ""
                    seat_announced = False  # Re-announce seat for new game
                    # Clear advice history for new match
                    self._advice_history = []
                    self._game_end_handled = False
                    # Note: _post_match_analysis_text is NOT cleared here —
                    # it persists until F7 is pressed or a new analysis replaces it.
                    self._tempo_tracker.reset()
                    recorder = getattr(self, "_replay_recorder", None)
                    if recorder is not None:
                        recorder.reset()
                    self._missed_decisions = []
                    self._recent_gre_log.clear()
                    self._vlm_card_cache.clear()
                    self._vlm_card_failures.clear()
                    self._bridge_poller.reset()
                    if self._coach:
                        self._coach.clear_deck_strategy()
                    self._match_boundary_ts = time.time()
                    self._last_logged_deck_reconstruct_count = 0
                    logger.info("Cleared advice history for new match")

                # Post-match UI navigation has exclusive ownership of inputs.
                # End-state staging above runs first; navigation never delays
                # those records or overlaps with the in-match autopilot.
                match_finished = self._completed_match_wait(curr_state)

                # Record lightweight board transitions after game-end / match-boundary
                # handling so a new match's first frame never wipes the previous match
                # before upload and finished-match frames do not repopulate a reset recorder.
                recorder = getattr(self, "_replay_recorder", None)
                if (
                    recorder is not None
                    and isinstance(curr_state, dict)
                    and curr_match_id
                    and not match_finished
                ):
                    with contextlib.suppress(Exception):
                        recorder.record_snapshot(curr_state)
                # An armed engine reload completes only at a safe boundary;
                # cancellation keeps the current engine running.
                if self._engine_reload_checkpoint_due(curr_state):
                    self._complete_engine_reload()
                    prev_state = curr_state
                    time.sleep(0.3)
                    continue
                # A reload requested between matches holds navigation until the
                # desktop swaps the engine (standalone_auto_reload.py).
                if self._auto_reload_holds(curr_state):
                    prev_state = curr_state
                    time.sleep(0.3)
                    continue
                self._poll_deck_preparation(not curr_match_id or match_finished, curr_state)
                navigating = self._poll_auto_queue(curr_state)
                # Engine code changed on disk? Reload now if this is between matches.
                self._maybe_request_auto_reload(curr_state)
                if navigating or match_finished:
                    prev_state = curr_state
                    time.sleep(0.3)
                    continue

                # Announce seat detection when game starts
                if not seat_announced:
                    players = curr_state.get("players", [])
                    for p in players:
                        if p.get("is_local"):
                            seat_id = p.get("seat_id")
                            self.ui.status("SEAT_INFO", f"Seat {seat_id}")
                            self.ui.log(f"Detected as Seat {seat_id} (F8 to swap)")
                            logger.info(f"Game detected, local seat = {seat_id}")
                            seat_announced = True
                            # Auto-enable replay recording for debug reports
                            self._enable_replay_recording()
                            break

                self._try_restore_engine_resume(curr_state)

                # Reanalyze when the deck or designated commander changes.
                self._maybe_analyze_deck(curr_state)
                # Plan our next turn while no decision is pending.
                self._maybe_refresh_game_plan(curr_state)
                # Keep the sidebar's plan card on this board, triggers or not.
                self._sync_game_plan(curr_state)

                # Dead no matter what? Recommend conceding (once per game) and,
                # with autoplay on, run the cancellable auto-concede countdown.
                self._observe_concede(curr_state, (curr_match_id, self._match_number))
                # Stuck or clear blunder with autoplay on? Send Arena's "Oops" emote.
                self._observe_oops(curr_state, (curr_match_id, self._match_number))
                self._observe_emote_replies(curr_state)

                # FORCE CHECK: Always check triggers if trigger detector exists.
                # prev_state starts as {} (falsy) but check_triggers handles empty
                # prev_state gracefully via .get() defaults — this allows mulligan
                # triggers to fire on the very first poll cycle.
                if self._trigger:
                    # Auto-detect draft mode
                    try:
                        draft_state = self._mcp.get_draft_pack()
                        is_draft_active = draft_state.get("is_active", False)

                        if is_draft_active and not self.draft_mode:
                            logger.info("Auto-detected draft - enabling draft mode")
                            self.draft_mode = True
                            self.ui.status("MODE", "Draft")
                        elif not is_draft_active and self.draft_mode:
                            logger.info("Draft ended - disabling draft mode")
                            self.draft_mode = False
                            self.ui.status("MODE", "Game")
                    except Exception as e:
                        logger.debug(f"Draft detection error: {e}")

                    # --- Bridge-first decision detection ---
                    # Poll the GRE bridge BEFORE log-based triggers. When the
                    # bridge is connected, it authoritatively detects decision
                    # state changes (new pending interaction, cleared, or
                    # action list changed) — no log-diff heuristics needed.
                    bridge_trigger = None
                    if self._bridge_poller:
                        bridge_trigger = self._bridge_poller.poll()
                        # Only enrich the snapshot when poll() returns a new decision.
                        # When poll() returns None, _last_poll_result is stale and
                        # enrich_snapshot would overlay stale bridge actions/targets
                        # onto the current game state — a correctness bug (#205).
                        if bridge_trigger:
                            self._bridge_poller.enrich_snapshot(curr_state)

                        # Update bridge status in UI (only on change). Where a
                        # bridge can never exist (native Mac client), report
                        # the designed state — "Log mode" — instead of an
                        # alarming red "Disconnected" for something that was
                        # never going to connect.
                        _bridge_now = self._bridge_poller.connected
                        # Which client holds the bridge matters when the game can be
                        # on this computer or the phone; the UI shows it.
                        _bridge_runtime = getattr(self._bridge_poller, "client_runtime", None)
                        if not hasattr(self, "_last_bridge_ui_status"):
                            self._last_bridge_ui_status = None
                        if (_bridge_now, _bridge_runtime) != self._last_bridge_ui_status:
                            self._last_bridge_ui_status = (_bridge_now, _bridge_runtime)
                            if _bridge_now:
                                self.ui.status(
                                    "BRIDGE",
                                    f"Connected ({_bridge_runtime})" if _bridge_runtime else "Connected",
                                )
                            elif self._bridge_capable_install():
                                self.ui.status("BRIDGE", "Disconnected")
                            else:
                                self.ui.status("BRIDGE", "Log mode")

                        # BRIDGE-DRIVEN MATCH END:
                        # The bridge sees IntermissionRequest as soon as MTGA
                        # transitions to the post-match screen. The log-side
                        # GREMessageType_IntermissionReq path (which calls
                        # prepare_for_game_end + reset) can lag behind by minutes
                        # if Player.log hasn't flushed. Drive the same pipeline
                        # directly when the bridge sees intermission so the coach
                        # stops running on stale mid-match state.
                        if curr_state.get("_bridge_in_intermission") and not self._game_end_handled:
                            try:
                                from arenamcp.server import game_state as gs

                                # This game's end, not any earlier one's: an
                                # untaken event once blocked this for whole games.
                                if gs.match_id and not gs.game_over_signalled():
                                    logger.info(
                                        "Bridge Intermission detected (match=%s) — "
                                        "triggering match-end pipeline",
                                        gs.match_id,
                                    )
                                    gs.prepare_for_game_end()
                                    gs.reset()
                            except Exception as e:
                                logger.debug(f"Bridge-driven match end failed: {e}")

                    triggers = self._trigger.check_triggers(prev_state, curr_state)

                    # Bridge-detected decision takes priority over log-based detection
                    if bridge_trigger and bridge_trigger["trigger"] == "decision_required":
                        if "decision_required" not in triggers:
                            triggers.insert(0, "decision_required")
                        # Attach bridge data for downstream consumers (autopilot, prompts)
                        curr_state["_bridge_trigger"] = bridge_trigger

                    # BACKSTOP: Force decision_required for pending decisions
                    # that trigger detection may have missed (short-lived scry,
                    # autopilot continuation, malformed GRE chunks).
                    # Only needed when bridge is NOT providing decision detection.
                    bridge_active = self._bridge_poller and self._bridge_poller.connected
                    _frozen_autoplay = bool(
                        self._live_autoplay_active()
                        and getattr(
                            getattr(self._bridge_poller, "_bridge", None),
                            "client_frozen_reason",
                            None,
                        )
                    )
                    pending_now = curr_state.get("pending_decision")
                    if not pending_now:
                        self._last_advised_decision_sig = None

                    if not bridge_active and not _frozen_autoplay:
                        if pending_now and "decision_required" not in triggers:
                            pending_sig = self._build_pending_decision_signature(curr_state)
                            # Force decision_required for time-critical decisions if not yet advised
                            if (
                                pending_sig != self._last_advised_decision_sig
                                and pending_now != "Action Required"
                            ):
                                triggers.append("decision_required")
                                logger.info(f"Forced decision_required for {pending_now}")

                    # Autopilot backstop: force decision_required when autopilot
                    # is enabled and a decision is pending but no trigger fired.
                    # Runs regardless of bridge status — the bridge detects
                    # *transitions* but the autopilot needs to act on *any*
                    # pending decision that hasn't been handled yet.
                    # The bridge's live request counts even when the log has
                    # none: a library search's GreToClientEvent exceeds
                    # Player.log's 50-object limit and is summarized, so the
                    # log never sees the SearchReq (all 7 Brawl searches on
                    # 2026-10-18; at 18:35:41 nothing re-forced it and the
                    # game was lost on time).
                    if not pending_now and bridge_active:
                        pending_now = self._bridge_pending_label()
                    if self._autopilot_enabled and self._autopilot and pending_now and not _frozen_autoplay:
                        if "decision_required" not in triggers:
                            # The loop only overlays bridge fields when poll()
                            # reports a NEW decision, so judge this window from a
                            # copy carrying the poller's latest result. Without
                            # it the arbiter read a still-pending decision as
                            # "bridge idle" (never re-forced after a stand-down),
                            # and the given-up check below compared the
                            # autopilot's bridge-stamped window signature with
                            # an unstamped one (never matched → MANUAL REQUIRED
                            # plus an LLM call every ~2s). 2026-09-24.
                            _arb_state = self._bridge_judged_state(curr_state, bool(bridge_active))
                            # Don't re-force a window the autopilot has already
                            # handed to the user (MANUAL REQUIRED), nor while it
                            # stands by for the user's own play. Re-forcing
                            # replans + re-speaks the same advice every ~2s
                            # against a window only the user can resolve.
                            _given_up = False
                            with contextlib.suppress(Exception):
                                _cooling = getattr(self._autopilot, "in_manual_play_cooldown", None)
                                _given_up = bool(
                                    self._autopilot.is_window_given_up(_arb_state)
                                    or (callable(_cooling) and _cooling())
                                    or self._live_request_handed_to_user()
                                )
                            # Arbiter: never force a decision the bridge says
                            # doesn't exist (connected + idle ⇒ pending_now is
                            # stale log state).
                            _arb = arbitrate(_arb_state, bridge_connected=bool(bridge_active))
                            dec_ctx = curr_state.get("decision_context") or {}
                            dec_type = dec_ctx.get("type", "")
                            legal = curr_state.get("legal_actions", []) or []
                            sig = f"{pending_now}|{dec_type}|{len(legal)}"
                            now = time.time()
                            if (
                                not _given_up
                                and _arb is not None
                                and (
                                    sig != self._last_forced_decision_sig
                                    or (now - self._last_forced_decision_ts) > 2.0
                                )
                            ):
                                triggers.append("decision_required")
                                self._last_forced_decision_sig = sig
                                self._last_forced_decision_ts = now
                                logger.info(
                                    f"Autopilot backstop: forced decision_required for '{pending_now}'"
                                )
                    else:
                        self._last_forced_decision_sig = None

                    # Decision watchdog: a request still unanswered after the
                    # triggers above gets a re-plan, then a safe default,
                    # then a loud MANUAL REQUIRED — never a silent clock.
                    _watchdog = self._tick_decision_watchdog(curr_state)
                    if _watchdog == "replan" and "decision_required" not in triggers:
                        triggers.insert(0, "decision_required")
                    elif _watchdog in ("submitted", "paused"):
                        triggers = []

                    # Suppress stale triggers right after a match boundary
                    # reset. prev_state={} causes check_triggers to see the
                    # reconstructed game state as entirely new, firing false
                    # new_turn/land_played/opponent_low_life triggers against
                    # a game that already ended (bridge shows Intermission).
                    # BUT: keep bridge-detected triggers — those are real
                    # (e.g. mulligan prompt in a new game).
                    _boundary_age = time.time() - getattr(self, "_match_boundary_ts", 0)
                    is_mulligan_pending = self._is_mulligan_pending(curr_state)
                    if triggers and _boundary_age < 2.0 and not bridge_trigger and not is_mulligan_pending:
                        logger.info(
                            f"Suppressing {len(triggers)} stale triggers "
                            f"{triggers} ({_boundary_age:.1f}s after match boundary)"
                        )
                        triggers = []

                    # Debug: Log trigger results
                    if triggers:
                        logger.info(f"Triggers detected: {triggers}")
                        last_priority_progress_note = f"triggers={','.join(triggers[:2])}"

                    # Feed the GRE log ring buffer for watchdog context
                    _turn = curr_state.get("turn", {})
                    _gre_line = (
                        f"{datetime.now().strftime('%H:%M:%S')} "
                        f"T{_turn.get('turn_number', 0)} "
                        f"{_turn.get('phase', '')} "
                        f"{_turn.get('step', '')} "
                        f"active={_turn.get('active_player', '?')} "
                        f"prio={_turn.get('priority_player', '?')} "
                        f"decision={curr_state.get('pending_decision')} "
                        f"last_cleared={curr_state.get('last_cleared_decision')} "
                        f"triggers={triggers or 'none'}"
                    )
                    self._recent_gre_log.append(_gre_line)
                    if len(self._recent_gre_log) > self._recent_gre_log_max:
                        self._recent_gre_log.pop(0)

                    if not triggers:
                        # Log why no triggers (every 30 seconds to avoid spam)
                        if not hasattr(self, "_last_no_trigger_log"):
                            self._last_no_trigger_log = 0
                        if time.time() - self._last_no_trigger_log > 30:
                            local_s = curr_state.get("turn", {}).get("active_player", 0)
                            priority = curr_state.get("turn", {}).get("priority_player", 0)
                            logger.debug(
                                f"No triggers: turn={turn_num}, active={local_s}, priority={priority}, phase={phase}"
                            )
                            self._last_no_trigger_log = time.time()

                    # Clear pending combat steps after checking (they're now processed)
                    self._mcp.clear_pending_combat_steps()

                    # Sort triggers by priority to ensure we handle the most critical one only
                    # Priority order: Decision > Stack > Action > Combat > Turn > Priority
                    trigger_priorities = {
                        "decision_required": 11,
                        "stack_spell": 10,
                        "stack_spell_yours": 10,
                        "stack_spell_opponent": 10,
                        "losing_badly": 9,
                        "low_life": 9,
                        "opponent_low_life": 8,
                        "land_played": 7,  # After land drop, what's next?
                        "spell_resolved": 7,  # After spell resolves, what's next?
                        "combat_attackers": 6,
                        "combat_blockers": 6,
                        "new_turn": 5,
                        "priority_gained": 1,
                    }

                    triggers.sort(key=lambda x: trigger_priorities.get(x, 0), reverse=True)

                    stale_retry_enqueued = False
                    for trigger in triggers:
                        raw_new_turn = trigger == "new_turn"
                        # Critical triggers always fire (stack spells, low life)
                        # BUT: "Action Required" is just generic main-phase priority,
                        # not a real decision (Mulligan/Scry/Discard/Target). Suppress
                        # it if we already advised this turn+phase to avoid duplicates.
                        # Advice frequency must not swallow a real combat
                        # window merely because Player.log retains a cost label (#325).
                        is_critical = trigger in CRITICAL_PRIORITY or (
                            self._autopilot_enabled
                            and self._autopilot is not None
                            and trigger in ("combat_attackers", "combat_blockers")
                        )

                        if trigger == "decision_required":
                            # Arbiter (fable-improvements.md item 4): when the
                            # bridge is connected and idle, a log-derived
                            # pending decision is stale — drop the trigger
                            # before it reaches autopilot OR coaching/TTS.
                            _bridge_up = bool(self._bridge_poller and self._bridge_poller.connected)
                            if (
                                arbitrate(
                                    self._bridge_judged_state(curr_state, _bridge_up),
                                    bridge_connected=_bridge_up,
                                )
                                is None
                            ):
                                # Bridge idle — but if a spell is wedged on the
                                # stack waiting for a target, reconcile before
                                # dropping (multi-target wedge recovery).
                                if self._reconcile_wedged_target(curr_state):
                                    logger.info(
                                        "Arbiter: no real decision (bridge connected "
                                        "and idle) — dropping decision_required"
                                    )
                                    continue
                                logger.info(
                                    "Arbiter reconcile: wedged target decision is "
                                    "live — proceeding with decision_required"
                                )
                            pending = curr_state.get("pending_decision")
                            if (
                                pending == "Action Required"
                                and turn_num == last_advice_turn
                                and phase == last_advice_phase
                                and not (self._autopilot_enabled and self._autopilot)
                            ):
                                logger.info(
                                    "Suppressing decision_required: 'Action Required' already advised this turn+phase"
                                )
                                continue

                        # New turn triggers once per turn
                        # DELAY BUFFER: For new_turn triggers, wait briefly for Hand zone to update
                        # This prevents "missing draw" bugs where we advise before the drawn card arrives
                        if raw_new_turn:
                            # Reset seen threats on new game (turn 1)
                            if turn_num == 1 and hasattr(self._trigger, "_seen_threats"):
                                self._trigger._seen_threats.clear()
                                logger.info("New game detected - cleared seen threats")
                            time.sleep(0.4)  # 400ms to allow Draw Step zone update
                            # Force a log poll to ensure we have latest updates
                            try:
                                self._mcp.poll_log()
                            except Exception as e:
                                logger.debug(f"poll_log failed after new_turn delay: {e}")
                            # Re-fetch game state to get updated hand
                            try:
                                curr_state = self._normalize_turn_snapshot(self._mcp.get_game_state())
                            except Exception as e:
                                logger.debug(f"Failed to re-fetch state after new_turn delay: {e}")

                            # Clear stale pending win plan if game has advanced
                            if self._pending_win_plan and turn_num > self._pending_win_plan_turn + 1:
                                logger.info(
                                    f"Clearing stale win plan (plan turn {self._pending_win_plan_turn}, now {turn_num})"
                                )
                                self._pending_win_plan = None
                                self.ui.status("WIN-PLAN", "")

                            # Background win-in-N worker (non-blocking): opt-in,
                            # never while the autopilot drives, board-math gated,
                            # and one strategic background job at a time.
                            _active = curr_state.get("turn", {}).get("active_player", 0)
                            _local = self._get_local_seat_from_state(curr_state)
                            _is_my_turn = (_active == _local) if _local else False
                            if (
                                _is_my_turn
                                and turn_num > self._win_plan_turn
                                and self._auto_win_plan_allowed(curr_state)
                            ):
                                self._win_plan_turn = turn_num
                                threading.Thread(
                                    target=self._run_win_plan_worker,
                                    args=(curr_state,),
                                    daemon=True,
                                    name="win-plan",
                                ).start()

                        # VISION TRIGGER: Scry/Surveil (Group Selection) decisions
                        # need a screenshot because the card identity isn't in the
                        # game state — only visible on screen.
                        if trigger == "decision_required":
                            curr_state, waiting_on_vision = self._handle_unresolved_generic_selection(
                                curr_state
                            )
                            if waiting_on_vision:
                                # Do not immediately burn time on another critical
                                # trigger from the same batch while a real decision
                                # is still unresolved on screen.
                                break

                        # Best-effort mulligan refresh: SubmitDeckReq arrives just
                        # before the GameStateMessage with hand cards, so a snapshot
                        # taken on the same poll tick can briefly miss the opening
                        # hand. Skip when bridge detected the decision — bridge data
                        # is already live. Otherwise poll-and-refetch up to ~150ms,
                        # exiting as soon as the hand has cards.
                        bridge_detected = curr_state.get("_bridge_trigger") is not None
                        if (
                            trigger == "decision_required"
                            and curr_state.get("pending_decision") == "Mulligan"
                            and not bridge_detected
                        ):
                            for _ in range(3):
                                try:
                                    self._mcp.poll_log()
                                except Exception as e:
                                    logger.debug(f"poll_log failed during mulligan refresh: {e}")
                                try:
                                    curr_state = self._normalize_turn_snapshot(self._mcp.get_game_state())
                                except Exception as e:
                                    logger.debug(f"Failed to re-fetch state during mulligan refresh: {e}")
                                    break
                                hand = curr_state.get("hand") or []
                                if hand:
                                    break
                                time.sleep(0.05)

                        # DELAY BUFFER: For spell_resolved, wait briefly for ETB triggers to resolve.
                        # When spells like Sheltered by Ghosts resolve, the exile/removal happens
                        # via a subsequent ETB trigger that needs another game state diff.
                        if trigger == "spell_resolved":
                            time.sleep(0.4)  # 400ms to allow ETB triggers to resolve
                            try:
                                self._mcp.poll_log()
                            except Exception as e:
                                logger.debug(f"poll_log failed after spell_resolved delay: {e}")
                            try:
                                curr_state = self._normalize_turn_snapshot(self._mcp.get_game_state())
                            except Exception as e:
                                logger.debug(f"Failed to re-fetch state after spell_resolved delay: {e}")

                        turn = curr_state.get("turn", {})
                        turn_num = turn.get("turn_number", 0)
                        phase = turn.get("phase", "")
                        local_seat = self._get_local_seat_from_state(curr_state)
                        active_seat = turn.get("active_player", 0)
                        is_my_turn = (active_seat == local_seat) if local_seat else False

                        # CRITICAL: Filter turn-specific triggers based on refreshed turn ownership.
                        # "new_turn" advice only makes sense on YOUR turn (play lands, cast spells)
                        # On opponent's turn, rename to "opponent_turn" for strategy analysis
                        # "combat_attackers" only on YOUR turn (you declare attackers)
                        # "combat_blockers" only on OPPONENT's turn (you declare blockers)
                        if raw_new_turn and not is_my_turn:
                            trigger = "opponent_turn"
                            logger.info(f"Opponent's turn started (turn {turn_num})")
                        if trigger == "combat_attackers" and not is_my_turn:
                            logger.debug("Suppressing combat_attackers trigger (opponent's turn)")
                            continue
                        if trigger == "combat_blockers" and is_my_turn:
                            logger.debug("Suppressing combat_blockers trigger (my turn, not blocking)")
                            continue

                        # New turn triggers once per turn
                        is_new_turn = trigger == "new_turn" and turn_num > last_advice_turn

                        # Opponent turn triggers once per opponent turn
                        is_opponent_turn = trigger == "opponent_turn" and turn_num > last_advice_turn

                        # Check if there's a pending decision (scry, discard, target, etc.)
                        # If so, suppress step-by-step "what's next" triggers until decision resolves
                        pending_decision = curr_state.get("pending_decision")
                        has_pending_decision = pending_decision is not None
                        pending_decision_sig = (
                            self._build_pending_decision_signature(curr_state)
                            if has_pending_decision
                            else None
                        )

                        # Step-by-step triggers: land_played, spell_resolved, and combat
                        # BUT suppress if there's a pending decision - wait for it to resolve first
                        is_step_by_step = (
                            trigger
                            in ("land_played", "spell_resolved", "combat_attackers", "combat_blockers")
                            and not has_pending_decision
                        )

                        # Log when we're waiting for a decision
                        if trigger in ("land_played", "spell_resolved") and has_pending_decision:
                            logger.debug(f"Suppressing {trigger} - waiting for decision: {pending_decision}")

                        # Combat and priority triggers only in "every_priority" mode.
                        # NOTE: "every_priority" now means "every *meaningful*
                        # priority" — the meaningful-window gate below drops
                        # pass-only/no-instant filler, so these fire frequently
                        # but only when the human has a real choice.
                        is_frequent = (
                            self.advice_frequency in ("every_priority", "smart")
                            and trigger
                            in (
                                "priority_gained",
                                "combat_attackers",
                                "combat_blockers",
                                "decision_required",
                                "land_played",
                            )
                            and (
                                turn_num > last_advice_turn
                                or phase != last_advice_phase
                                or has_pending_decision
                                or trigger in ("decision_required", "land_played")
                            )
                        )

                        # Additional check: Don't spam priority triggers if we just advised on new_turn
                        # unless distinct phase
                        if trigger == "priority_gained" and is_new_turn:
                            continue

                        # DECISION PRIORITY: If there's a decision required, skip non-critical triggers
                        # in the same batch to ensure the decision is the primary focus.
                        if (
                            "decision_required" in triggers
                            and trigger != "decision_required"
                            and not is_critical
                        ):
                            continue

                        # MEANINGFUL-WINDOW GATE: the coach should talk frequently
                        # but only on windows where the human actually has a real
                        # choice. For the noisy "filler" triggers below, skip
                        # trivial windows entirely — pass-only priority, opponent
                        # priority with no instant-speed response, or empty legal
                        # moves with no pending decision. Skipping here means NO
                        # LLM call, NO Coach-Log line, and NO TTS for filler.
                        #
                        # The gate is deliberately scoped to FILLER triggers only.
                        # It must NOT touch real decision points:
                        #   - critical triggers (decision_required/low_life/
                        #     threat_detected/stack_spell*/...) always fire;
                        #   - combat_attackers/combat_blockers are genuine attack/
                        #     block decisions (and combat_blockers fires on the
                        #     OPPONENT's turn, where priority_player can read as the
                        #     opponent and a block is not an instant — gating it
                        #     would wrongly silence a real block);
                        #   - new_turn is the once-per-turn plan and stays.
                        # The predicate itself biases toward speaking when
                        # uncertain. This is what makes "every_priority" mean
                        # "every *meaningful* priority" rather than literally every
                        # pass/wait window.
                        if not is_critical and trigger in self._MEANINGFUL_GATE_TRIGGERS:
                            window_has_instants = self._trigger._has_castable_instants(curr_state)
                            if not self._is_meaningful_advice_window(
                                curr_state, has_castable_instants=window_has_instants
                            ):
                                # INFO (not debug) so the quiet decision is
                                # visible in the normal Coach-Log: a silent
                                # window should be distinguishable from a hung
                                # coach. Mirrors the existing "Quiet:" lines.
                                logger.info(
                                    "Quiet: %s (no meaningful play) "
                                    "[turn=%s phase=%s prio=%s pending=%s instants=%s legal=%s]",
                                    trigger,
                                    turn_num,
                                    phase,
                                    curr_state.get("turn", {}).get("priority_player"),
                                    pending_decision,
                                    window_has_instants,
                                    len(curr_state.get("legal_actions", []) or []),
                                )
                                continue

                        should_advise = (
                            is_critical or is_new_turn or is_opponent_turn or is_step_by_step or is_frequent
                        )

                        if not should_advise:
                            continue

                        suppress_coach_advice = (
                            has_pending_decision
                            and pending_decision != "Action Required"
                            and pending_decision_sig
                            and pending_decision_sig == self._last_advised_decision_sig
                        )
                        if suppress_coach_advice and not (self._autopilot_enabled and self._autopilot):
                            # Advice-only mode: coach already spoke this
                            # decision; nothing else to do.
                            logger.info(
                                "Suppressing duplicate unresolved decision advice: %s via %s",
                                pending_decision,
                                trigger,
                            )
                            continue
                        # When autopilot is on, fall through so autopilot can
                        # retry the action even if the coach has already
                        # advised. Coach re-entry is blocked below using the
                        # same flag so we don't pay for another LLM call.

                        logger.info(f"TRIGGER: {trigger}")

                        # NOISE SUPPRESSION: Skip advice when something is on the stack
                        # and player can't respond. Prevents confusing "let it resolve" advice
                        # when an ETB trigger (yours or opponent's) is just passing through.
                        # NOTE: "new_turn" is excluded — when the player's turn starts, they
                        # always need advice even if a stale ability is still on the stack.
                        stack = curr_state.get("stack", [])
                        # Quiet advice still needs an actual pass from Autopilot
                        # when Arena holds priority for us (#327).
                        autoplay = self._autopilot_enabled and self._autopilot is not None
                        if (
                            not autoplay
                            and stack
                            and trigger in ("land_played", "spell_resolved", "priority_gained")
                            and not has_pending_decision
                        ):
                            has_instants = self._trigger._has_castable_instants(curr_state)
                            if not has_instants:
                                logger.info(f"Quiet: {trigger} (stack active, no responses)")
                                continue

                        # NOISE SUPPRESSION: Skip LLM call when player has no meaningful options.
                        # Saves ~3-5s API call + TTS for obvious "pass priority" situations.
                        QUIET_TRIGGERS = {
                            "stack_spell_yours",
                            "stack_spell_opponent",
                            "priority_gained",
                            "spell_resolved",
                            "opponent_turn",
                        }
                        if not autoplay and trigger in QUIET_TRIGGERS and not has_pending_decision:
                            has_instants = self._trigger._has_castable_instants(curr_state)
                            stack = curr_state.get("stack", [])

                            # Own spell on stack with no instants to respond → auto-pass
                            if trigger == "stack_spell_yours" and not has_instants:
                                logger.info(f"Quiet: {trigger} (own spell, no responses)")
                                continue

                            # Opponent spell/ability on stack with no instant-speed responses → quiet
                            # This covers both opponent's turn AND your turn (e.g. opponent ETB triggers)
                            if trigger == "stack_spell_opponent" and not has_instants:
                                logger.info(f"Quiet: {trigger} (no instant-speed responses)")
                                continue

                            # Opponent's action or priority with no instant-speed options → quiet
                            if not is_my_turn and not has_instants:
                                logger.info(f"Quiet: {trigger} (opp turn, no instants)")
                                continue

                            # Spell resolved but nothing castable in hand and not my main phase
                            if trigger == "spell_resolved" and not has_instants and not is_my_turn:
                                logger.info(f"Quiet: {trigger} (resolved, no options)")
                                continue

                            # Opponent's turn with no instant-speed responses → quiet
                            if trigger == "opponent_turn" and not has_instants:
                                logger.info(f"Quiet: {trigger} (no instant-speed responses)")
                                continue

                        # THREAT DETECTION: fast targeted coaching for dangerous permanents.
                        if trigger == "losing_badly" and self._coach:
                            _driving = self._autopilot_drives(curr_state)
                            if _driving or not self._coach_llm_available():
                                logger.info(
                                    "Skipping win probability check: "
                                    + (
                                        "the autopilot is driving (no coach model call)"
                                        if _driving
                                        else "model server unavailable"
                                    )
                                )
                                continue
                            if self._concede_recommended_this_game((curr_match_id, self._match_number)):
                                logger.info(
                                    "Skipping win probability check: the board-math concede "
                                    "recommendation already fired this game"
                                )
                                continue
                            logger.info("Proactive win probability check (losing badly)")
                            self._inject_library_summary_if_needed(curr_state)
                            opp_cards = self._get_match_context().get("opponent_played_cards", [])
                            prob = self._coach.generate_win_probability(curr_state, opp_cards)
                            if prob:
                                self._record_advice(prob, trigger, game_state=curr_state)
                                last_advice_turn = turn_num
                                last_advice_phase = phase
                                self.ui.advice(prob, "WIN PROBABILITY")
                                self.speak_advice(prob)
                            continue

                        if trigger == "threat_detected" and hasattr(self._trigger, "_last_threat"):
                            threat = self._trigger._last_threat
                            if self._autopilot_drives(curr_state):
                                # The autopilot narrates its own plays; a coach
                                # call here only competes with its decision calls.
                                local = self._local_threat_line(curr_state, threat)
                                logger.info(f"THREAT (autopilot on, no model call): {local}")
                                with contextlib.suppress(Exception):
                                    self.ui.log(f"[THREAT] {local}")
                                if threat.get("combo"):
                                    # A drain loop kills between two clicks
                                    # (2026-10-11): say it aloud even while
                                    # the autopilot drives, since the player
                                    # may be passing priority too. No model call.
                                    self._record_advice(local, trigger, game_state=curr_state)
                                    with contextlib.suppress(Exception):
                                        self.ui.advice(local, "THREAT")
                                    self.speak_advice(local, blocking=False, speech_category="essential")
                                continue
                            advice = (
                                self._coach.get_advice(
                                    curr_state,
                                    trigger="threat_detected",
                                    style=self.advice_style,
                                    threat=threat,
                                )
                                if self._coach
                                else f"Warning! {threat['name']}. {threat['warning']}"
                            )
                            logger.info(f"THREAT ALERT: {advice}")
                            self._record_advice(advice, trigger, game_state=curr_state)
                            last_advice_turn = turn_num
                            last_advice_phase = phase

                            # Speak immediately and display
                            self.ui.advice(advice, "THREAT")
                            self.speak_advice(advice)
                            continue  # Don't send to LLM

                        # AUTOPILOT: If enabled, route trigger through autopilot.
                        # On success, skip coaching. On failure, fall through to
                        # regular coaching so the user still gets advice.
                        if self._autopilot_enabled and self._autopilot:
                            try:
                                handled = self._autopilot.process_trigger(curr_state, trigger)
                                if handled:
                                    last_priority_progress_note = f"autopilot handled {trigger}"
                                    last_actionable_window_signature = None
                                    last_actionable_window_started_at = time.time()
                                    last_actionable_window_log_at = 0.0
                                    last_advice_turn = turn_num
                                    last_advice_phase = phase
                                    # A handled action may open a different prompt.
                                    # Re-poll before dispatching another trigger
                                    # built from this pre-submission snapshot.
                                    break
                                else:
                                    last_priority_progress_note = f"autopilot fell through {trigger}"
                                    logger.info(
                                        f"Autopilot did not handle trigger '{trigger}' — "
                                        "falling through to coaching"
                                    )
                            except Exception as e:
                                last_priority_progress_note = f"autopilot error {trigger}"
                                logger.error(f"Autopilot error: {e}", exc_info=True)
                            # Fall through to coaching below

                        # When autopilot retried a decision the coach has
                        # already advised on, skip re-running the LLM. The
                        # user already heard the advice; just wait for the
                        # autopilot to succeed (engine_busy window expiring,
                        # bridge reconnecting, etc.).
                        if suppress_coach_advice:
                            logger.debug(
                                "Autopilot retry without re-advising: %s via %s",
                                pending_decision,
                                trigger,
                            )
                            continue

                        # Emrakul, the Promised End / Mindslaver: the LLM
                        # would advise playing the opponent's cards for them.
                        controlled = curr_state.get("controlled_turn") or {}
                        if controlled.get("deciding_for_opponent") or controlled.get(
                            "you_controlled_by_opponent"
                        ):
                            if getattr(self, "_controlled_turn_advised", None) != turn_num:
                                self._controlled_turn_advised = turn_num
                                advice = (
                                    "You control your opponent's turn. Waste it: don't play their land "
                                    "or cast their spells, don't attack, decline anything optional."
                                    if controlled.get("deciding_for_opponent")
                                    else "Your opponent controls this turn. Nothing to do until it ends."
                                )
                                logger.info(f"ADVICE: {advice}")
                                self._record_advice(advice, trigger, game_state=curr_state)
                                self.ui.advice(advice, "CONTROLLED TURN")
                                self.speak_advice(advice, blocking=False)
                            last_advice_turn = turn_num
                            last_advice_phase = phase
                            continue

                        # The autopilot is playing this window (not paused,
                        # standing by, bridge-less or MANUAL REQUIRED): the
                        # coach makes no model calls of its own. It reuses the
                        # autopilot's advice for this window or gives
                        # board-math advice. Otherwise the player acts and the
                        # coach advises as before.
                        if self._autopilot_drives(curr_state):
                            self._advise_without_llm(curr_state, trigger, pending_decision_sig)
                            continue

                        if self._coach:
                            # Snapshot turn state BEFORE the (slow) LLM call
                            pre_advice_turn = turn_num
                            failures_before = self._backend_failure_total()
                            pre_advice_phase = phase
                            pre_advice_active_player = turn.get("active_player")

                            # Inject library targets when a tutor spell is in hand
                            self._inject_library_summary_if_needed(curr_state)

                            # Inject match identifier so persistent backends
                            # know when a new game starts and reset context
                            curr_state["_match_number"] = self._match_number

                            # Unified advice path: use the action planner for
                            # both autopilot actions AND coaching advice. The
                            # planner constrains itself to legal actions only.
                            #
                            # Exception (2026-07-16): the planner's voice_advice
                            # is terse by design ("Play Forest"), which silently
                            # overrode the user's chatty style — advice-mode
                            # chatty routes to the style-aware LLM instead so
                            # the coach narrates the turn (what to do with the
                            # mana, not just the land drop). Autopilot and the
                            # quick style keep the fast planner path.
                            # Model server down: get_advice answers with board
                            # math at once; the planner would only come back empty.
                            use_planner_advice = (
                                self._autopilot
                                and hasattr(self._autopilot, "_planner")
                                and (
                                    self._autopilot_enabled or self.advice_style not in ("chatty", "verbose")
                                )
                                and self._coach_llm_available()
                            )
                            if use_planner_advice:
                                # P2-3: when autopilot just planned this exact
                                # window and fell through, reuse its advice
                                # instead of re-running plan_actions on the
                                # identical state (8 duplicate calls / ~58s on
                                # 2026-07-05, incl. the night's largest 28.8s
                                # call — most of it then discarded as stale).
                                plan = None
                                reused = None
                                try:
                                    reused = self._autopilot.get_reusable_advice(curr_state)
                                except Exception:
                                    reused = None
                                if reused:
                                    logger.info(
                                        "Coach: reusing autopilot plan advice for "
                                        "this window (no duplicate LLM call)"
                                    )
                                    advice = reused
                                else:
                                    legal_actions = self._autopilot._get_legal_actions(curr_state)
                                    decision_context = curr_state.get("decision_context")
                                    plan = self._autopilot._planner.plan_actions(
                                        curr_state, trigger, legal_actions, decision_context
                                    )
                                    # The decision watchdog declares this attack
                                    # if it has to answer the request moments
                                    # from now (#67, 2026-10-19 11:14:39).
                                    note_plan = getattr(self._autopilot, "note_advised_plan", None)
                                    if callable(note_plan):
                                        note_plan(plan, curr_state)
                                    advice = plan.spoken_actions()
                                if advice and advice.strip().lower().rstrip(".").startswith(
                                    "no actionable play"
                                ):
                                    advice = None
                            else:
                                advice = self._coach.get_advice(
                                    curr_state, trigger=trigger, style=self.advice_style
                                )
                                # The advice call took seconds: the card shows the board now.
                                self._publish_game_plan(self._latest_game_state() or curr_state)
                                if advice and advice.strip().lower().rstrip(".").startswith(
                                    "no actionable play"
                                ):
                                    advice = None
                            logger.info(f"ADVICE: {advice}")

                            # STALENESS CHECK: Re-poll game state after the LLM call.
                            # Only discard advice when the TURN changed (whole turn
                            # advanced while waiting).  Phase/step changes within the
                            # same turn are normal during a 5-12s LLM call and the
                            # advice is usually still relevant (e.g. "Play X" during
                            # Main1 is fine even if we're now in BeginCombat).
                            # Combat-specific triggers are the exception — "attack
                            # with X" is useless once combat is over.
                            fresh_state = self._normalize_turn_snapshot(self._mcp.get_game_state())
                            fresh_turn = fresh_state.get("turn", {})
                            fresh_turn_num = fresh_turn.get("turn_number", 0)
                            fresh_phase = fresh_turn.get("phase", "")

                            if trigger == "opponent_turn":
                                # Opponent analysis: allow turn to advance by 1
                                is_stale = fresh_turn_num > pre_advice_turn + 1
                            elif trigger in ("combat_attackers", "combat_blockers"):
                                # Combat advice: stale if no longer in combat
                                is_stale = fresh_turn_num != pre_advice_turn or "Combat" not in fresh_phase
                            elif trigger == "decision_required":
                                # Decision advice: stale if the specific decision was resolved or changed while LLM was thinking
                                fresh_decision = fresh_state.get("pending_decision")
                                fresh_sig = self._build_pending_decision_signature(fresh_state)
                                fresh_active = fresh_turn.get("active_player")
                                is_stale = (
                                    (fresh_turn_num != pre_advice_turn)
                                    or (fresh_active != pre_advice_active_player)
                                    or (fresh_decision != pending_decision)
                                    or bool(pending_decision_sig and fresh_sig != pending_decision_sig)
                                )
                            else:
                                # General advice: stale if turn number or active player changed
                                fresh_active = fresh_turn.get("active_player")
                                is_stale = (fresh_turn_num != pre_advice_turn) or (
                                    fresh_active != pre_advice_active_player
                                )

                            if is_stale:
                                stale_label = "[STALE - discarded]"
                                logger.info(
                                    f"Discarding stale advice: turn {pre_advice_turn}->{fresh_turn_num}, "
                                    f"phase {pre_advice_phase}->{fresh_phase}, "
                                    f"decision {pending_decision}->{fresh_state.get('pending_decision')}"
                                )
                                self._record_advice(f"{stale_label} {advice}", trigger, game_state=curr_state)
                                curr_state = fresh_state
                                turn = curr_state.get("turn", {})
                                turn_num = turn.get("turn_number", 0)
                                phase = turn.get("phase", "")
                                if (
                                    not stale_retry_enqueued
                                    and self._has_meaningful_local_action_window(fresh_state)
                                    and "decision_required" not in triggers
                                ):
                                    stale_retry_enqueued = True
                                    triggers.append("decision_required")
                                    logger.info(
                                        "Re-queued decision_required after stale discard "
                                        "(fresh actionable local window)"
                                    )
                                # DON'T update last_advice_turn — stale advice shouldn't
                                # suppress future triggers on the same turn
                                continue

                            # Build seat info for display
                            local_seat = None
                            for p in curr_state.get("players", []):
                                if p.get("is_local"):
                                    local_seat = p.get("seat_id")
                                    break

                            battlefield = curr_state.get("battlefield", [])
                            your_cards = [c for c in battlefield if c.get("owner_seat_id") == local_seat]
                            untapped_lands = sum(
                                1
                                for c in your_cards
                                if "land" in c.get("type_line", "").lower() and not c.get("is_tapped")
                            )
                            seat_info = (
                                f"Seat {local_seat}|{untapped_lands} mana|{self.backend_name}"
                                if local_seat
                                else "Seat ?"
                            )

                            # Skip empty responses (e.g. from timeout/lock busy)
                            # NOTE: Do NOT update last_advice_turn before this check.
                            # Empty responses should not suppress future triggers.
                            if not advice or not advice.strip():
                                if not self._empty_advice_is_backend_failure(failures_before):
                                    logger.info(
                                        "Empty advice without a model failure (deterministic, "
                                        "or model offline) — not counted toward a backend restart"
                                    )
                                    continue
                                self._consecutive_errors = getattr(self, "_consecutive_errors", 0) + 1
                                max_errors = getattr(self, "_max_errors_before_fallback", 3)
                                logger.warning(
                                    f"Empty advice response ({self._consecutive_errors}/{max_errors}) — "
                                    "model timeout or backend hung"
                                )
                                self._report_backend_failure(
                                    "Empty advice response (model timeout or backend hung)"
                                )
                                if self._consecutive_errors >= max_errors:
                                    # Try restarting the backend process first
                                    logger.warning("Too many empty responses, restarting backend...")
                                    self.ui.log("\n[BACKEND] Restarting (too many empty responses)...")
                                    try:
                                        be = self._coach._backend
                                        if hasattr(be, "close"):
                                            be.close()
                                        self._reinit_coach()
                                        self._consecutive_errors = 0
                                        self.ui.log("[BACKEND] Restarted successfully\n")
                                    except Exception as e:
                                        logger.error(f"Backend restart failed: {e}")
                                        # Final fallback — switch to Ollama
                                        if self.fallback_to_ollama(reason="Backend hung (empty responses)"):
                                            continue
                                continue

                            # Check for backend auth/billing failures → auto-fallback
                            if self.check_advice_for_backend_failure(advice):
                                continue  # Fallback triggered, retry with new backend

                            # Don't speak error/fallback messages aloud
                            from arenamcp.backend_detect import is_query_failure_retriable as _is_err

                            if (
                                is_backend_error_text(advice)
                                or "didn't catch that" in advice
                                or (_is_err(advice) and len(advice) < 200)
                            ):
                                logger.warning(f"Suppressing error advice from TTS: {advice[:80]}")
                                self._report_backend_failure(advice)
                                self.ui.error(advice)
                            elif (
                                not is_critical
                                and trigger in self._MEANINGFUL_GATE_TRIGGERS
                                and not has_pending_decision
                                and (self._is_passive_advice(advice) or self._is_pass_narration(advice))
                            ):
                                # The meaningful-window gate let this filler
                                # window through (e.g. an instant was technically
                                # castable), but the model decided to pass/wait.
                                # That's low-value: skip it entirely like a
                                # trivial window — no Coach-Log line, no TTS, and
                                # don't update dedup state (so a later real play
                                # this turn/phase still fires).
                                logger.info(
                                    "Quiet: %s (model advised pass/wait: %r)",
                                    trigger,
                                    advice[:60],
                                )
                                continue
                            else:
                                # Advice was successfully generated — NOW update dedup state
                                # so only real, delivered advice suppresses future triggers.
                                last_priority_progress_note = f"coached {trigger}"
                                last_actionable_window_signature = None
                                last_actionable_window_started_at = time.time()
                                last_actionable_window_log_at = 0.0
                                last_advice_turn = turn_num
                                last_advice_phase = phase
                                self._last_advised_decision_sig = pending_decision_sig
                                self._record_advice(advice, trigger, game_state=curr_state)
                                self._mark_backend_healthy()
                                self.ui.advice(advice, seat_info)
                                # Non-blocking TTS: lets the loop poll for new
                                # game states (e.g. Select Targets) immediately.
                                # New advice will interrupt stale speech.
                                self.speak_advice(advice, blocking=False)

                prev_state = curr_state

            except Exception as e:
                logger.error(f"Coaching loop error: {e}")
                logger.debug(traceback.format_exc())
                self._record_error(str(e), "coaching_loop")

            # Urgency-aware polling: shorter sleep during decisions/combat,
            # longer sleep during idle/opponent turns
            try:
                poll_interval = self._get_poll_interval(curr_state)
            except NameError:
                poll_interval = self._POLL_NORMAL
            self._loop_heartbeat = time.monotonic()
            self._wait_for_wake(poll_interval)

        logger.info("Coaching loop stopped")

    def start(self) -> None:
        """Start the standalone coach."""
        logger.info(
            f"start() called: backend_name={self.backend_name}, model={self.model_name}, draft={self.draft_mode}"
        )
        if self._running:
            logger.info("Already running, returning early")
            return

        self._running = True
        self._startup_started = time.monotonic()
        self._startup_finished = False
        self._load_engine_resume()
        self._startup_status("starting", "Starting coaching engine…")
        # Fingerprint the code this engine runs, for reloads between matches.
        self._init_auto_reload()
        with contextlib.suppress(Exception):
            from arenamcp.guard_settings import describe_guard_modes

            logger.info("Autopilot guards: %s", describe_guard_modes())

        # Initialize components — emit progress to pipe so GUI shows what's happening
        # Android: MTGA runs on an adb-tethered phone. Mirror its log before the
        # watcher starts, since the watcher reads MTGA_LOG_PATH once.
        if (os.environ.get("MTGACOACH_GAME_DEVICE") or self.settings.get("game_device")) == "android":
            from arenamcp.android_link import start_android_link

            self.ui.log("Linking Android phone...")
            self._android_link = start_android_link()
            if self._android_link is None:
                self.ui.log("[yellow]Android: no phone with MTGA over adb; using this computer's MTGA log[/]")
                self.ui.status("DEVICE", "ANDROID_NONE")
            else:
                self.ui.log(f"Android: linked {self._android_link.device_name}")
                self.ui.status("DEVICE", f"ANDROID:{self._android_link.device_name}")
        self.ui.log("Initializing game state tracker...")
        self._startup_status("loading_cards", "Preparing card data and reconnecting to Arena…")
        self._init_mcp()
        self.ui.log("Initializing voice (background)...")
        self._init_voice()

        # Track actual model name for display
        actual_model = self.model_name

        if self.draft_mode:
            # Use MCP's built-in draft helper
            logger.info("Starting MCP draft helper...")
            result = self._mcp.start_draft_helper(self.set_code)
            logger.info(f"Draft helper: {result}")
        else:
            # Initialize LLM for coaching
            self.ui.log("Connecting to LLM backend...")
            self._startup_status("initializing_client", "Preparing the LLM client; advice waits until ready…")
            self._init_llm()
            self._probe_backend_health_at_startup()
            if self._coach and hasattr(self._coach, "_backend"):
                actual_model = getattr(self._coach._backend, "model", self.model_name)
                if actual_model and actual_model != self.model_name:
                    self.model_name = actual_model
                    self.settings.set("model", actual_model, save=True)

            if self._autopilot_enabled:
                self._startup_status(
                    "resuming_match", "Connecting to Arena controls and restoring match context…"
                )
                self._init_autopilot()
                if getattr(self, "_autopilot_restored_from_settings", False):
                    logger.info("Autopilot re-enabled automatically from last session")
                    with contextlib.suppress(Exception):
                        self.ui.log(
                            "[cyan]Autopilot re-enabled automatically "
                            "(saved from previous session). Toggle off if "
                            "you want to play manually.[/]"
                        )

            # Start coaching thread
            self._startup_complete()
            logger.info(f"Starting coaching thread for backend: {self.backend_name}")
            self._coaching_thread = threading.Thread(target=self._coaching_loop, daemon=True, name="coaching")
            self._coaching_thread.start()
            self._start_bridge_prefetch()
            threading.Thread(
                target=self._coaching_stall_watchdog, daemon=True, name="coaching-watchdog"
            ).start()

        # Register hotkeys in a background thread (the keyboard module's
        # low-level Windows hook install can take a few seconds).
        threading.Thread(target=self._register_hotkeys, daemon=True, name="hotkey-register").start()
        with contextlib.suppress(Exception):
            from arenamcp import cloud_sync

            cloud_sync.backfill_on_startup_async()
        if self.draft_mode:
            self._startup_complete()

        # Print status
        _is_pipe = hasattr(self.ui, "emit_game_state")

        self._emit_control_status_snapshot(actual_model)

        if _is_pipe:
            # Pipe mode: status snapshot is already emitted above.
            self.ui.status("BACKEND", f"{self.backend_name} ({actual_model or 'default'})")
            self.ui.log("Waiting for MTGA...")
        else:
            # CLI mode: full banner with hotkeys
            self.ui.log("\n" + "=" * 50)
            if self.draft_mode:
                self.ui.log("MTGA DRAFT HELPER")
                self.ui.log("=" * 50)
                self.ui.log(f"Set: {self.set_code or 'auto-detect'}")
                self.ui.log("Using MCP server's draft evaluation")
            else:
                if self._autopilot_enabled:
                    mode = "DRY-RUN" if self._autopilot_dry_run else "LIVE"
                    afk = " AFK" if self._autopilot_afk else ""
                    self.ui.log(f"MTGA AUTOPILOT ({mode}{afk})")
                else:
                    self.ui.log("MTGA COACH")
                self.ui.log("=" * 50)
                self.ui.status("BACKEND", f"{self.backend_name} ({actual_model or 'default'})")
                self.ui.status("VOICE", "PTT (F4) + Kokoro")
            self.ui.log("-" * 50)
            self.ui.log("F5=mute F6=voice F7=bug F8=seat F9=restart F10=speed F12=model Num1=land")
            self.ui.log("=" * 50)
            self.ui.log("\nWaiting for MTGA...")
            self.ui.log("F8=swap seat if wrong | F9=restart coach\n")

    def stop(self) -> None:
        """Stop the coach and clean up all resources.

        This method ensures proper termination of all threads and resources:
        1. Signals threads to stop via _running flag
        2. Stops voice input/output
        3. Stops MCP server watcher
        4. Waits for threads to terminate
        """
        # First, even when a shutdown path already cleared _running (stdin
        # EOF, restart): a countdown must never outlive the coach.
        self._poll_deck_preparation(False)
        self.abort_concede("the coach stopped")
        self._oops_clear("the coach stopped")
        if not self._running:
            return

        logger.info("Stopping coach - beginning cleanup...")
        self._suspend_auto_queue()
        self._finish_autopilot_recovery("coach_stopped")
        self._running = False

        # 0. Abort autopilot if active
        if self._autopilot:
            try:
                self._autopilot.on_abort()
            except Exception as e:
                logger.debug(f"Autopilot abort during cleanup failed: {e}")

        # 1. Unregister hotkeys first to prevent new events
        self._unregister_hotkeys()

        # 2. Stop voice input immediately (releases PTT hotkey, stops VOX stream)
        if self._voice_input:
            try:
                logger.debug("Stopping voice input...")
                self._voice_input.stop()
            except Exception as e:
                logger.debug(f"Voice input stop error (non-fatal): {e}")
            self._voice_input = None

        # 3. Stop voice output (TTS) - interrupts any playing audio
        if self._voice_output:
            try:
                logger.debug("Stopping voice output...")
                self._voice_output.stop()
            except Exception as e:
                logger.debug(f"Voice output stop error (non-fatal): {e}")
            self._voice_output = None

        # 4. Stop draft helper if active
        if self.draft_mode and self._mcp:
            try:
                logger.debug("Stopping draft helper...")
                self._mcp.stop_draft_helper()
            except Exception as e:
                logger.debug(f"Draft helper stop error (non-fatal): {e}")

        # 6. Stop MCP server's log watcher
        if self._mcp:
            try:
                logger.debug("Stopping MCP watcher...")
                from arenamcp.server import stop_watching

                stop_watching()
            except Exception as e:
                logger.debug(f"Watcher stop error (non-fatal): {e}")

        if self._bridge_poller is not None and hasattr(self._bridge_poller, "stop_prefetch"):
            with contextlib.suppress(Exception):
                self._bridge_poller.stop_prefetch()

        # 7. Wait for daemon threads to finish (with timeout)
        # These should exit quickly since _running is False
        if self._coaching_thread and self._coaching_thread.is_alive():
            logger.debug("Waiting for coaching thread...")
            self._coaching_thread.join(timeout=2.0)
            if self._coaching_thread.is_alive():
                logger.warning("Coaching thread did not terminate cleanly")
        self._coaching_thread = None

        if self._voice_thread and self._voice_thread.is_alive():
            logger.debug("Waiting for voice thread...")
            self._voice_thread.join(timeout=2.0)
            if self._voice_thread.is_alive():
                logger.warning("Voice thread did not terminate cleanly")
        self._voice_thread = None

        # 8. Clear references to allow garbage collection
        if self._coach and hasattr(self._coach, "_backend"):
            backend = self._coach._backend
            close_fn = getattr(backend, "close", None)
            if callable(close_fn):
                try:
                    logger.debug("Closing LLM backend...")
                    close_fn()
                except Exception as e:
                    logger.debug(f"Backend close error (non-fatal): {e}")

        self._mcp = None
        self._coach = None
        self._trigger = None

        logger.info("Coach stopped - cleanup complete")
        self.ui.log(f"\nStopped. Log: {LOG_FILE}")

    def run_speed_test(self):
        """Run latency test against all providers."""
        if not self.ui:
            return

        self.ui.log("\n[bold yellow]Running API Speed Test (3 passes)...[/]")

        # Define test cases: (Provider, Mode, Model Name)
        from arenamcp.coach import create_backend

        tests = [
            ("Online (default)", "online", None),
        ]

        import time

        for name, mode, model_id in tests:
            try:
                self.ui.log(f"Testing {name}...")
                latencies = []

                # Init backend once
                backend = create_backend(mode, model=model_id)

                # Warmup / 3 passes
                for _i in range(3):
                    start_req = time.perf_counter()
                    response = backend.complete("You are a helpful assistant.", "Say 'ok' and nothing else.")
                    req_ms = (time.perf_counter() - start_req) * 1000

                    if is_backend_error_text(response):
                        raise Exception(response)

                    latencies.append(req_ms)
                    # Small delay between requests
                    time.sleep(0.1)

                avg_ms = sum(latencies) / len(latencies)
                min_ms = min(latencies)
                max_ms = max(latencies)

                self.ui.log(f"[green]PASS {name}: Avg {avg_ms:.0f}ms (Range: {min_ms:.0f}-{max_ms:.0f}ms)[/]")

            except Exception as e:
                self.ui.log(f"[red]FAIL {name}: {e}[/]")

        self.ui.log("[bold yellow]Speed Test Complete.[/]\n")

    def run_forever(self) -> None:
        """Run until interrupted."""
        self.start()

        def signal_handler(sig, frame):
            print("\n\nShutting down...")
            self.stop()
            sys.exit(0)

        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

        while self._running:
            time.sleep(1)


def main():
    """Entry point."""
    parser = argparse.ArgumentParser(
        description="MTGA Coach - AI-powered game coaching via mtgacoach.com",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m arenamcp.standalone
  python -m arenamcp.standalone --draft --set MH3
        """,
    )

    parser.add_argument(
        "--backend",
        "-b",
        choices=["auto", "online", "local"],
        default=None,
        help="(legacy) Accepted for compatibility; the app is online-only and always uses api.mtgacoach.com",
    )
    parser.add_argument("--model", "-m", help="Model name override")
    parser.add_argument("--provider", help="(deprecated) Alias for --model")
    parser.add_argument(
        "--voice", "-v", choices=["ptt", "vox"], default=None, help="Voice input: ptt (F4) or vox (auto)"
    )
    parser.add_argument("--draft", action="store_true", help="Draft helper mode (no LLM needed)")
    parser.add_argument("--set", "-s", dest="set_code", help="Set code for draft (e.g., MH3, BLB)")
    parser.add_argument(
        "--autopilot",
        action="store_true",
        help="Enable autopilot (acts through the GRE bridge; coaching only without it)",
    )
    parser.add_argument(
        "--afk", action="store_true", help="Start in AFK mode (auto-pass all priority without LLM)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Autopilot dry run: plan actions but log instead of clicking"
    )
    parser.add_argument("--show-log", action="store_true", help="Show log file and exit")
    parser.add_argument(
        "--language", "-l", default=None, help="Language code for voice (e.g., en, nl, es, fr, de, ja)"
    )
    parser.add_argument("--cli", action="store_true", help="Run in headless CLI mode (no GUI)")
    parser.add_argument(
        "--pipe", action="store_true", help="Pipe mode: JSON lines on stdout/stdin (for native GUI launcher)"
    )
    parser.add_argument("--diagnose", action="store_true", help="Run diagnostic checks and exit")

    args = parser.parse_args()

    # --provider: deprecated alias for --model
    if args.provider and not args.model:
        args.model = args.provider

    # --language: persist to settings
    if args.language:
        settings = get_settings()
        settings.set("language", args.language)

    # --diagnose: run diagnostic checks and exit
    if args.diagnose:
        from arenamcp.diagnose import run_diagnostics

        sys.exit(run_diagnostics())

    # Pipe mode: headless JSON lines for native GUI frontend
    if args.pipe:
        from arenamcp.pipe_adapter import PipeAdapter

        pipe = PipeAdapter()
        coach = StandaloneCoach(
            backend=args.backend,
            model=args.model,
            voice_mode=args.voice,
            draft_mode=args.draft,
            set_code=args.set_code,
            ui_adapter=pipe,
            register_hotkeys=False,
            autopilot=args.autopilot,
            dry_run=args.dry_run,
            afk=getattr(args, "afk", False),
        )
        pipe.bind_coach(coach)
        # Start stdin reader AFTER coach.start() is called inside run_forever()
        # to avoid a race where stdin EOF kills the coach before it starts.
        import threading

        def _delayed_stdin():
            # Wait for coach to be running before reading stdin
            for _ in range(50):
                if coach._running:
                    break
                time.sleep(0.1)
            pipe.start_stdin_reader()

        threading.Thread(target=_delayed_stdin, daemon=True).start()
        try:
            coach.run_forever()
        except KeyboardInterrupt:
            coach.stop()
        except Exception as e:
            logger.error(f"Fatal: {e}")
            pipe.error(str(e))
            sys.exit(1)
        # Pipe-mode restart = full process restart: the desktop frontend
        # respawns us on exit (fresh interpreter, fresh code from disk).
        # Plain `return` left the process half-dead when any non-daemon
        # thread (bridge poller, TTS glue) survived run_forever — the
        # frontend never saw an exit, so the Restart Coach button did
        # nothing. Force the exit.
        with contextlib.suppress(Exception):
            from arenamcp.gre_bridge import shutdown_bridge

            shutdown_bridge()
        with contextlib.suppress(Exception):
            coach.stop()
        logger.info(
            "Pipe-mode coach exiting (restart_requested=%s)",
            coach._restart_requested,
        )
        logging.shutdown()
        os._exit(0)

    if args.show_log:
        print(f"Log: {LOG_FILE}")
        if LOG_FILE.exists():
            with open(LOG_FILE) as f:
                for line in f.readlines()[-30:]:
                    print(line, end="")
        return

    logger.info(f"Starting: backend={args.backend}, draft={args.draft}")

    while True:
        coach = StandaloneCoach(
            backend=args.backend,
            model=args.model,
            voice_mode=args.voice,
            draft_mode=args.draft,
            set_code=args.set_code,
            autopilot=args.autopilot,
            dry_run=args.dry_run,
            afk=getattr(args, "afk", False),
        )

        try:
            coach.run_forever()
        except KeyboardInterrupt:
            coach.stop()
            break  # Exit on Ctrl+C
        except Exception as e:
            logger.error(f"Fatal: {e}")
            logger.debug(traceback.format_exc())
            print(f"\nError: {e}\nSee: {LOG_FILE}")
            sys.exit(1)

        # Check if restart was requested (F9)
        if coach._restart_requested:
            print("\n" + "=" * 50)
            print("RESTARTING...")
            print("=" * 50 + "\n")
            logger.info("Restarting coach...")
            continue
        else:
            break  # Normal exit


if __name__ == "__main__":
    main()
