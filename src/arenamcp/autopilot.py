"""Autopilot Mode - Core Orchestration Engine.

Ties ActionPlanner + ScreenMapper + InputController together with
human-in-the-loop confirmation gates (spacebar to confirm, escape to skip).

The autopilot layers onto the existing coaching loop without replacing it:

    GameState polling → Triggers → ActionPlanner.plan_actions() → Preview
    → [SPACEBAR confirm] → InputController.execute() → Verify state → Loop
"""

import contextlib
import dataclasses
import hashlib
import logging
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from typing import Any

from arenamcp import llm_trace
from arenamcp.action_planner import (
    FALLBACK_AUTO_PICK,
    FALLBACK_LLM_UNAVAILABLE,
    ActionPlan,
    ActionPlanner,
    ActionType,
    GameAction,
    board_math_legacy_plan,
)
from arenamcp.autopilot_bridge import _BridgeSubmitMixin, bridge_shows_pending
from arenamcp.autopilot_exec import _REQUEST_SCOPED_ACTIONS, _ActionExecMixin
from arenamcp.autopilot_models import AutopilotConfig, AutopilotState, ClickResult, ExecutionPath
from arenamcp.autopilot_modes import _AutopilotModesMixin
from arenamcp.autopilot_progress import (
    DecisionProgressGuard,
    ProgressBridge,
    decision_kind,
    decision_semantics,
)
from arenamcp.autopilot_targets import _normalize_planner_card_name
from arenamcp.autopilot_telemetry import _AutopilotTelemetryMixin
from arenamcp.decision_arbiter import arbitrate
from arenamcp.gre_bridge import (
    _ACTIONS_AVAILABLE_BRIDGE_REQUESTS,
    UNMAPPED_INTERACTION_TYPE,
    GREBridge,
    enrich_snapshot_from_pending_response,
    get_bridge,
)
from arenamcp.sideboarding import SIDEBOARD_WAIT_MESSAGE, is_sideboarding
from arenamcp.stack_order import stack_top
from arenamcp.target_effects import source_effect_text, target_effect_is_harmful

logger = logging.getLogger(__name__)


def _canonical_turn(turn: Any) -> tuple[str, str]:
    """``(phase, step)`` of a snapshot's turn dict in log form ("Step_DeclareBlock").

    Log-derived snapshots say "Phase_Combat"/"Step_DeclareBlock"; the bridge's
    turn overlay (Windows plugin and native Mac alike) says "Combat"/
    "DeclareBlock" and step "None". Compare phases and steps only in this form.
    """
    from arenamcp.board_model import canonical_phase_step

    return canonical_phase_step(turn if isinstance(turn, dict) else None)


class AutopilotEngine(
    _BridgeSubmitMixin,
    _ActionExecMixin,
    _AutopilotTelemetryMixin,
    _AutopilotModesMixin,
):
    """Core autopilot orchestration engine.

    Coordinates action planning, GRE bridge submission, and human
    confirmation to execute MTGA actions automatically.
    """

    _MAX_CONTINUATION_DEPTH: int = 5
    _CRITICAL_DECISION_TYPES: frozenset[str] = frozenset(
        {
            UNMAPPED_INTERACTION_TYPE,
            "declare_attackers",
            "declare_blockers",
            "modal_choice",
            "target_selection",
            "select_n",
            "search",
            "distribution",
            "numeric_input",
            "choose_starting_player",
            "select_replacement",
            "select_counters",
            "casting_time_options",
            "order_triggers",
            "select_n_group",
            "select_from_groups",
            "search_from_groups",
            "gather",
            "assign_damage",
            "order_combat_damage",
            "pay_costs",
        }
    )

    def __init__(
        self,
        planner: ActionPlanner,
        get_game_state: Callable[[], dict[str, Any]] | None = None,
        config: AutopilotConfig | None = None,
        speak_fn: Callable[[str, bool], None] | None = None,
        ui_advice_fn: Callable[[str, str], None] | None = None,
        bug_report_fn: Callable[[str, dict], None] | None = None,
        ui_turn_plan_fn: Callable[[dict[str, Any] | None], None] | None = None,
        ui_game_plan_fn: Callable[[dict[str, Any] | None], None] | None = None,
        decision_progress_fn: Callable[[], None] | None = None,
    ):
        """Initialize the autopilot engine."""
        self._planner = planner
        self._game_state_fn = get_game_state or (lambda: {})
        self._config = config or AutopilotConfig()
        self._speak_fn = speak_fn
        self._ui_advice_fn = ui_advice_fn
        self._decision_progress_fn = decision_progress_fn
        self._bug_report_fn = bug_report_fn
        self._stuck_report_fn: Callable[[str, dict], None] | None = None
        # Set by standalone: (kind, key, detail, game_state) -> None. Reports
        # stuck/self-cancel incidents for the "Oops" emote (arenamcp.oops).
        self._oops_fn: Callable[[str, Any, str, dict | None], Any] | None = None
        # #711: the coach's per-game identity, captured before planning and
        # asked after it whether that exact game's concede was accepted.
        self._game_key_fn: Callable[[Any], Any] | None = None
        self._conceded_game_fn: Callable[[Any], bool] | None = None
        # Evidence the Oops blunder checks match against log facts: targets the
        # autopilot submitted, and the board each attack was declared on.
        self._oops_targets: deque = deque(maxlen=16)
        self._oops_attacks: deque = deque(maxlen=4)
        self._progress_guard = DecisionProgressGuard(clock=lambda: time.monotonic())
        self._progress_game_state: dict[str, Any] = {}
        self._progress_last_poll: dict[str, Any] | None = None
        self._given_up_semantics: dict[str, Any] | None = None
        self._ui_turn_plan_fn = ui_turn_plan_fn
        self._ui_game_plan_fn = ui_game_plan_fn
        # The sidebar plan card's emitter (arenamcp.plan_card.PlanCard); the
        # standalone coach shares its own so the loop and this engine dedupe together.
        self._plan_card: Any | None = None
        # Optional callback to record autopilot-driven decisions into the
        # app's advice_history. Set by standalone after construction.
        self._advice_recorder: Any | None = None
        # Buffer of fallback bug events collected during the current match.
        # On match end, we sample up to `_max_fallback_bugs_per_match` at
        # random and dispatch those. Rest are discarded — goal is
        # representative telemetry without spam.
        self._pending_fallback_bugs: list[tuple[str, dict]] = []
        # P1-8: recent takeover records (by-reference extras) awaiting
        # possible self_recovered_replan reclassification.
        self._recent_takeovers: list[dict[str, Any]] = []
        # P1-4: manual-play detection state.
        self._last_seen_own_stack: set[str] = set()
        # Turn of the first stack look and when this engine started: own
        # spells already on the stack then are not manual plays (#62).
        self._own_stack_first_turn: int | None = None
        self._started_at: float = time.monotonic()
        self._manual_play_cooldown_until: float = 0.0
        self._recent_bot_submissions: list[tuple[float, str]] = []
        # Activated-ability submissions this turn, keyed (turn, "iid"|"name", key).
        self._activation_counts: dict[tuple[int, str, Any], int] = {}
        self._equipment_activation_states: set[tuple] = set()
        self._last_activation_note: tuple | None = None
        # Casts/activations the autopilot itself cancelled at a follow-up step
        # this turn, keyed (turn, actionType, instanceId, abilityGrpId, name).
        self._self_cancelled_plays: set[tuple] = set()
        self._last_typed_play: tuple | None = None
        # (monotonic, turn) of our last attack declaration, and the turn whose
        # attack tax we cancelled (#210): Archangel of Tithes / Ghostly Prison
        # make every attacker cost {1}, the unpayable PayCosts cancel fires,
        # and Arena re-offers DeclareAttackers with the selections still set.
        self._last_attack_declared: tuple | None = None
        self._attack_tax_unpaid_turn: int = 0
        self._max_fallback_bugs_per_match: int = 5

        # State
        self._state = AutopilotState.IDLE
        self._current_plan = None
        self._current_action_idx = 0
        self._lock = threading.Lock()
        # Track which thread owns _lock so toggle_autopilot can distinguish
        # a stuck lock (owner thread dead/gone) from a live one before
        # force-releasing. Force-releasing a live owner's lock corrupts state.
        self._lock_owner_thread_id: int | None = None

        # Confirmation events
        self._confirm_event = threading.Event()
        self._skip_event = threading.Event()
        self._abort_event = threading.Event()
        # P2-3: (window signature, advice text, ts) of the last computed
        # plan, for coach fall-through reuse.
        self._last_plan_advice: tuple[Any, str, float] | None = None

        # Statistics
        self._actions_executed = 0
        # Wall-clock of the last successful execution; used to tell "user
        # took over" apart from "our own previous plan already advanced the
        # state" when a redundant overlapping plan comes back stale.
        self._last_exec_success_ts: float = 0.0
        self._actions_skipped = 0
        self._plans_completed = 0
        self._consecutive_failed_verifications = 0

        # Land-drop dedup: track last turn we played a land to prevent
        # double-triggers when game state hasn't updated yet
        self._land_drop_last_turn: int = -1

        # GRE bridge for direct action submission (bypasses mouse clicks)
        self._gre_bridge: GREBridge = get_bridge()
        self._gre_bridge_failed_methods: set[str] = set()
        # Last time a bridge-reconnect wait expired without the plugin
        # showing up — used to avoid stacking multi-second waits on every
        # action of every plan while the plugin is genuinely gone.
        self._last_bridge_wait_failed_at: float = 0.0

        # Cross-window livelock protection (live 2026-06-09: a cast that
        # can't complete — unpayable cost, rejected targeting — gets rolled
        # back, re-planned, and re-cast across NEW windows, so per-window
        # guards never trip; the cycle ran at machine speed and locked the
        # user out of the UI).
        self._cast_rollback_counts: dict[tuple[int, str], int] = {}
        # Game-wide rollback totals by card name: a cast that keeps rolling
        # back on DIFFERENT turns is the same livelock stretched out (live
        # 2026-07-01: Patriar's Humiliation wedged at targeting, rolled back
        # on the timer, and was re-picked the next turn — the per-turn key
        # above reset each time).
        self._cast_rollback_totals: dict[str, int] = {}
        self._last_cast_submitted: tuple[int, str] | None = None
        self._last_cast_submitted_ts: float = 0.0
        self._max_seen_turn: int = 0
        self._max_seen_turn_match: Any = None
        self._window_first_seen_at: float = 0.0
        self._given_up_window_sig: tuple[Any, ...] | None = None
        self._recent_submission_times: deque = deque(maxlen=32)
        # Per-request submission FSM (fable Phase C) — content-addressed
        # request identity, one in-flight submission per request.
        from arenamcp.request_tracker import RequestTracker

        self._request_tracker = RequestTracker()
        self._blind_select_n_auto_responded: set[tuple[Any, Any]] = set()
        self._runaway_tripped_turn: int | None = None
        self._escape_budget_turn: int = -1
        self._escape_count_this_turn: int = 0
        self._bridge_preloaded_actions: list[dict[str, Any]] | None = None

        # Persistent strategic GAME PLAN layer (win conditions + path), reformed
        # only on material board changes and threaded into the planner's prompt
        # so the autopilot develops toward a win instead of reacting per-window.
        try:
            from arenamcp.game_plan import GamePlanManager

            sep_active = (
                self._planner._separate_strategy_active()
                if hasattr(self._planner, "_separate_strategy_active")
                else getattr(self._planner, "separate_strategy_planning", False) is True
            )
            self._game_plan_mgr: Any | None = GamePlanManager(
                self._planner._backend,
                separate_strategy_planning=sep_active,
            )
        except Exception as e:  # never block construction on the strategic layer
            logger.debug("GamePlanManager unavailable: %s", e)
            self._game_plan_mgr = None

        # Execution path tracking
        self._path_stats: dict[str, int] = {}
        # The LLM requests behind the last plan (#231): queue/first-token/
        # generation/cancellation timings, logged with the submitted action.
        self._last_decision_trace: dict[str, Any] | None = None

        # Consecutive planning failure tracking (timeout/empty plan escalation)
        self._consecutive_plan_failures: int = 0
        self._effective_planning_timeout: float = self._base_planning_timeout()
        planner_timeout = getattr(self._planner, "_timeout", None)
        if (
            isinstance(planner_timeout, (int, float))
            and not isinstance(planner_timeout, bool)
            and planner_timeout > self._effective_planning_timeout
        ):
            # Also bounds plan_actions calls made outside process_trigger
            # (stuck recovery, the coach's fall-through) on this shared planner.
            self._planner._timeout = self._effective_planning_timeout
        # Why the last plan or typed decision did not come from the model
        # (action_planner.FALLBACK_* / ""). FALLBACK_LLM_UNAVAILABLE tells the
        # coach the model server failed, so re-asking it is pointless.
        self.last_plan_fallback_reason: str = ""

        # Stashed combat decision context (survives across triggers)
        self._last_combat_context: dict[str, Any] | None = None
        self._last_combat_context_time: float = 0.0
        # The combat window handed to the user by MANUAL REQUIRED
        # (match, turn, step, decision type): never re-planned while it lasts.
        self._manual_window: tuple[Any, ...] | None = None
        self._last_combat_context_turn: int = -1

        # Post-plan continuation depth (prevents runaway recursion)
        self._continuation_depth: int = 0

        # Retry suppression for actions that failed to advance the GRE state
        self._blocked_action_keys: set[tuple[Any, ...]] = set()
        self._blocked_action_window_sig: tuple[Any, ...] | None = None
        self._blocked_action_match_key: tuple[Any, ...] | None = None
        # Bug-report dedup for repeated failures in the same priority window.
        self._reported_bridge_bug_keys: set[tuple[Any, ...]] = set()
        self._reported_bridge_bug_window_sig: tuple[Any, ...] | None = None
        # Persistent failure counter (#231): _blocked_action_keys gets cleared
        # whenever _bridge_game_state_id ticks, which lets a perpetually failing
        # action (e.g. SelectTargets from Optimistic Scavenger that the bridge
        # has no handler for) retry forever as long as MTGA re-issues the same
        # logical decision with a new gameStateId. Track consecutive failures
        # by action key here so we can escalate to a "hard block" that survives
        # priority-window resets.
        self._persistent_failure_counts: dict[tuple[Any, ...], int] = {}
        self._HARD_BLOCK_FAILURE_THRESHOLD = 5
        # Universal loop-breaker: count how many times we've processed the SAME
        # interactive window without it clearing. Some interactive submits
        # ("Choose a color" SelectN, X-value, target picks) report success to
        # the bridge but the GRE silently rejects them and re-presents the same
        # window, so the failure counter above never trips and the harness
        # re-fires forever. After _AUTO_RESPOND_LOOP_THRESHOLD no-progress
        # repeats we escalate to the GRE's own auto_respond() — it always picks
        # a legal default, so the game advances unattended even on a request
        # type we don't have an explicit handler for.
        self._window_repeat_sig: tuple[Any, ...] | None = None
        self._window_repeat_count: int = 0
        self._auto_respond_escaped_sig: tuple[Any, ...] | None = None
        self._AUTO_RESPOND_LOOP_THRESHOLD = 3

    @property
    def state(self) -> AutopilotState:
        """Current autopilot state."""
        return self._state

    @property
    def current_plan(self) -> ActionPlan | None:
        """Currently active action plan."""
        return self._current_plan

    # plan_actions budget. A 30-45 s planner call blocked the whole coaching
    # loop ("Coaching loop stalled") when the server saturated on 2026-10-06;
    # healthy calls took p90 6.5 s (p90 9.3 s with two other calls running).
    _PLANNER_BUDGET_CAP_S = 15.0

    def _base_planning_timeout(self) -> float:
        """The configured planning timeout, capped at :attr:`_PLANNER_BUDGET_CAP_S`."""
        try:
            configured = float(self._config.planning_timeout)
        except (TypeError, ValueError):
            return self._PLANNER_BUDGET_CAP_S
        return min(configured, self._PLANNER_BUDGET_CAP_S)

    @staticmethod
    def _backend_struggling() -> bool:
        """The shared health tracker shows recent backend failures (degraded or down)."""
        try:
            from arenamcp.backend_health import BackendHealth, HealthState

            return BackendHealth.instance().state in (HealthState.DEGRADED, HealthState.DOWN)
        except Exception:
            return False

    def _note_typed_fallback(self) -> None:
        """Record whether the last typed decision fell back because the model failed."""
        failure = getattr(self._planner, "last_llm_failure", "")
        self.last_plan_fallback_reason = (
            FALLBACK_LLM_UNAVAILABLE if isinstance(failure, str) and failure == "unavailable" else ""
        )

    def _announce_game_plan(self, game_state: dict[str, Any] | None = None) -> None:
        """Show background strategy separately from submitted-action speech."""
        if self._game_plan_mgr is None:
            return
        # Structured plan + current board facts (role, clocks, lookahead) →
        # UI strategy card. Independent of TTS wiring and deduped on payload
        # so the card only repaints when the plan or the facts change.
        card = getattr(self, "_plan_card", None)
        if card is None:
            if self._ui_game_plan_fn is None:
                return
            from arenamcp.plan_card import PlanCard

            card = self._plan_card = PlanCard(self._ui_game_plan_fn)
        card.publish(self._game_plan_mgr, game_state, source="autopilot")

    def _refresh_game_plan(self, game_state: dict[str, Any]) -> None:
        """Attach current strategy and refresh it without delaying tactics."""
        mgr = self._game_plan_mgr
        if mgr is None:
            return
        try:
            mgr.observe(game_state)
            provider = getattr(self._planner, "_deck_strategy_fn", None)
            if callable(provider):
                mgr.seed(provider())
            set_playbook = getattr(mgr, "set_playbook_source", None)
            if callable(set_playbook):
                set_playbook(getattr(self._planner, "_deck_playbook_fn", None))
            self._planner.set_game_plan(mgr.plan_text())
            # Each prompt re-renders ROLE + this turn + facts from its own
            # snapshot (board_assessment), then this plan.
            source = getattr(mgr, "strategy_block", None)
            set_source = getattr(self._planner, "set_game_plan_source", None)
            if callable(source) and callable(set_source):
                step_source = getattr(mgr, "current_step", None)
                if callable(step_source):
                    set_source(source, step_source=step_source)
                else:
                    set_source(source)
            # The reform reads what we did since the last plan.
            feed = getattr(self._planner, "recent_decisions_text", None)
            set_feed = getattr(mgr, "set_recent_actions_source", None)
            if callable(feed) and callable(set_feed):
                set_feed(feed)
            per_turn = getattr(self._planner, "decisions_for_turn", None)
            set_per_turn = getattr(mgr, "set_turn_decisions_source", None)
            if callable(per_turn) and callable(set_per_turn):
                set_per_turn(per_turn)
            # A live decision preempts any in-flight reform rather than sharing the server with it.
            yield_fn = getattr(mgr, "cancel_in_flight_for_decision", None) or getattr(
                mgr, "yield_for_decision", None
            )
            set_yield = getattr(self._planner, "set_background_yield", None)
            if callable(yield_fn) and callable(set_yield):
                set_yield(yield_fn)
            self._announce_game_plan(game_state)
            if self._config.afk_mode or self._config.land_drop_mode:
                return

            def updated() -> None:
                self._planner.set_game_plan(mgr.plan_text())
                # The answer lands 10-60 s after the reform started: show the
                # new plan against the board as it is now, not ``game_state``.
                try:
                    latest = self._get_game_state()
                except Exception as error:
                    logger.debug("game-plan card: latest state unavailable: %s", error)
                    latest = None
                self._announce_game_plan(latest if isinstance(latest, dict) and latest else game_state)

            mgr.request_reform(game_state, on_updated=updated)
        except Exception as error:
            logger.debug("game-plan refresh skipped: %s", error)

    def _preempt_background_plan_for_decision(self) -> None:
        """Preempt any in-flight background game-plan reform before a live decision begins."""
        mgr = getattr(self, "_game_plan_mgr", None)
        cancel_fn = getattr(mgr, "cancel_in_flight_for_decision", None)
        if callable(cancel_fn):
            try:
                cancel_fn()
            except Exception as error:
                logger.debug("background plan preemption skipped: %s", error)

    def _announce_submitted_action(self, action: GameAction, game_state: dict[str, Any]) -> None:
        """Narrate the accepted submission, after live guards and any override."""
        from arenamcp.narration import submission_narration

        advice = submission_narration(ActionPlan(actions=[action]).spoken_actions())
        self._last_plan_advice = (self._priority_window_signature(game_state), advice, time.time())
        self._notify("AUTOPILOT", advice)
        if (
            getattr(self._config, "autoplay_speech", "actions") != "actions"
            or not self._config.enable_tts_preview
            or not self._speak_fn
            or (
                action.action_type == ActionType.PASS_PRIORITY
                and not self._should_speak_pass_plan(game_state)
            )
        ):
            return
        try:
            # The callback queues nonblocking speech. Calling in submission
            # order avoids per-action threads racing to enqueue old advice.
            self._speak_fn(advice, False)
        except Exception as error:
            logger.debug("Submitted-action speech failed: %s", error)

    @staticmethod
    def _is_local_active_turn(game_state: dict[str, Any]) -> bool:
        """True when it's our turn (or seat is unknown — treat as ours)."""
        local_seat = next(
            (p.get("seat_id") for p in game_state.get("players", []) if p.get("is_local")),
            None,
        )
        if local_seat is None:
            return True
        return (game_state.get("turn", {}) or {}).get("active_player") == local_seat

    @staticmethod
    def _decision_type(game_state: dict[str, Any]) -> str:
        """Return the normalized decision type for the current state."""
        ctx = game_state.get("decision_context") or {}
        dec_type = str(ctx.get("type", "") or "")
        if dec_type:
            return dec_type
        if game_state.get("pending_decision") == "Manual Required":
            return UNMAPPED_INTERACTION_TYPE
        return ""

    @staticmethod
    def _priority_window_signature(game_state: dict[str, Any]) -> tuple[Any, ...]:
        """Build a signature for the current bridge priority window."""
        turn = game_state.get("turn", {}) or {}
        return (
            int(game_state.get("_bridge_game_state_id", 0) or 0),
            game_state.get("_bridge_request_type"),
            game_state.get("_bridge_request_class"),
            game_state.get("pending_decision"),
            turn.get("turn_number", 0),
            turn.get("phase", ""),
            turn.get("step", ""),
        )

    # --- R1: decision-window identity ------------------------------------
    # The log-parsed turn counter lags the bridge at turn boundaries, so
    # turn/phase staleness checks discard plans whose window is still open
    # (Arcane Signet discarded as "turn advanced 5→6" then re-planned and
    # cast on the SAME window 11s later — 2026-07-05, ~4 wasted LLM calls).
    # The bridge request identity is stable for the lifetime of one window.

    @staticmethod
    def _normalize_request_type(rtype: Any) -> str:
        s = str(rtype or "")
        for suffix in ("Request", "Req"):
            if s.endswith(suffix):
                s = s[: -len(suffix)]
        return s

    def _snapshot_window_identity(self, game_state: dict[str, Any]) -> tuple[Any, ...] | None:
        """Window identity from a bridge-overlaid snapshot, or None."""
        gsid = int(game_state.get("_bridge_game_state_id", 0) or 0)
        rtype = self._normalize_request_type(
            game_state.get("_bridge_request_type") or game_state.get("_bridge_request_class")
        )
        if not gsid or not rtype:
            return None
        actions = game_state.get("_bridge_actions")
        n = len(actions) if isinstance(actions, list) else -1
        return (gsid, rtype, n)

    # P1-4: how long autopilot stays advise-only after spotting a manual play.
    _MANUAL_PLAY_COOLDOWN_S = 20.0
    # Bot submissions within this window explain an own stack object.
    _MANUAL_PLAY_BOT_WINDOW_S = 15.0
    # After a start in the middle of a game, own stack objects of that turn
    # this soon are the previous coach process's casts (tools/ladder_report.py
    # applies the same 30 s rule).
    _RESTART_STACK_GRACE_S = 30.0

    def _detect_manual_play(self, game_state: dict[str, Any]) -> bool:
        """True when a NEW own-controlled stack object wasn't bot-submitted.

        Tracks the set of own stack names between polls; a new one that no
        recent bot submission explains means the user is casting manually —
        the autopilot enters an advise-only cooldown and says so instead of
        fighting the user's plays (P1-4, live 2026-07-06 01:02).
        """
        local_seat = game_state.get("local_seat_id")
        if local_seat is None:
            return False
        # Only spells count: triggered abilities (ETB, upkeep, …) land on our
        # stack without anyone casting them — an Aura's ETB trigger read as a
        # "manual play" stood the autopilot down mid-targeting (2026-09-24).
        own_stack = {
            str(e.get("name") or "").strip().lower()
            for e in (game_state.get("stack") or [])
            if isinstance(e, dict)
            and (e.get("controller_seat_id") or e.get("owner_seat_id")) == local_seat
            and e.get("name")
            and str(e.get("object_kind") or "").upper() != "ABILITY"
            and not str(e.get("name")).lower().startswith("ability (id:")
        }
        turn = self._turn_number(game_state)
        first_look = getattr(self, "_own_stack_first_turn", None) is None
        if first_look:
            self._own_stack_first_turn = turn
        new_names = own_stack - self._last_seen_own_stack
        self._last_seen_own_stack = own_stack
        if not new_names:
            return False
        now = time.monotonic()
        recent_bot_names = {
            name for ts, name in self._recent_bot_submissions if now - ts <= self._MANUAL_PLAY_BOT_WINDOW_S
        }
        unexplained = {n for n in new_names if n not in recent_bot_names}
        if not unexplained:
            return False
        # 2026-10-19 11:14:30 (#62, match 115944ce): the coach restarted while
        # the Iroh's Demonstration the previous process had cast was on the
        # stack; the new process knew none of its submissions, read the spell
        # as the user's and stood down for 20 s — the decision watchdog then
        # had to attack with 20 s left on Arena's clock. What is already on
        # our stack when this engine first looks, and (for a start in the
        # middle of a game, while the log catches up) what appears in that
        # same turn within the first 30 s, was cast before this engine ran.
        inherited = first_look or (
            turn > 0
            and turn == getattr(self, "_own_stack_first_turn", None)
            and now - getattr(self, "_started_at", float("-inf")) <= self._RESTART_STACK_GRACE_S
        )
        if inherited:
            logger.info(
                "Autopilot: %s on our stack since before this coach started — not a manual play",
                sorted(unexplained),
            )
            return False
        already_cooling = time.time() < self._manual_play_cooldown_until
        self._manual_play_cooldown_until = time.time() + self._MANUAL_PLAY_COOLDOWN_S
        if not already_cooling:
            logger.info(
                f"Autopilot: manual play detected ({sorted(unexplained)}) — "
                f"advise-only for {self._MANUAL_PLAY_COOLDOWN_S:.0f}s"
            )
            self._notify(
                "AUTOPILOT",
                "You're playing — autopilot standing by (advice only)",
            )
        return True

    def in_manual_play_cooldown(self) -> bool:
        """True while standing by after a detected manual play."""
        return time.time() < self._manual_play_cooldown_until

    _EQUIPMENT_ACTIVATIONS_PER_STATE = 1
    _ACTIVATIONS_PER_TURN = 3

    @staticmethod
    def _turn_number(game_state: dict[str, Any]) -> int:
        return int(((game_state or {}).get("turn") or {}).get("turn_number", 0) or 0)

    def _activation_limit(self, game_state: dict[str, Any], instance_id: int, name: str) -> int:
        local_seat = next(
            (p.get("seat_id") for p in (game_state or {}).get("players", []) or [] if p.get("is_local")),
            None,
        )
        for card in (game_state or {}).get("battlefield", []) or []:
            if not isinstance(card, dict):
                continue
            if instance_id and int(card.get("instance_id") or 0) != instance_id:
                continue
            if not instance_id and (
                str(card.get("name") or "").strip().lower() != name
                or card.get("controller_seat_id") != local_seat
            ):
                continue
            if "equipment" in str(card.get("type_line") or "").lower():
                return self._EQUIPMENT_ACTIVATIONS_PER_STATE
            break
        return self._ACTIVATIONS_PER_TURN

    def _activation_exhausted(self, game_state: dict[str, Any], instance_id: int = 0, name: str = "") -> bool:
        """Limit equipment per creature state, other abilities per turn."""
        name = (name or "").strip().lower()
        turn = self._turn_number(game_state)
        limit = self._activation_limit(game_state, instance_id, name)
        if limit == self._EQUIPMENT_ACTIVATIONS_PER_STATE:
            return self._equipment_activation_key(game_state, instance_id, name) in getattr(
                self, "_equipment_activation_states", set()
            )
        count = max(
            self._activation_counts.get((turn, "iid", instance_id), 0) if instance_id else 0,
            self._activation_counts.get((turn, "name", name), 0) if name else 0,
        )
        return count >= limit

    def _equipment_activation_key(self, game_state: dict[str, Any], instance_id: int, name: str) -> tuple:
        local_seat = game_state.get("local_seat_id") or next(
            (player.get("seat_id") for player in game_state.get("players", []) if player.get("is_local")),
            None,
        )
        board = game_state.get("battlefield") or []
        source_id = instance_id or next(
            (
                int(card.get("instance_id") or 0)
                for card in board
                if str(card.get("name") or "").strip().lower() == name
                and (card.get("controller_seat_id") or card.get("owner_seat_id")) == local_seat
            ),
            0,
        )
        creatures = tuple(
            sorted(
                (
                    int(card.get("instance_id") or 0),
                    bool(card.get("is_tapped")),
                    bool(card.get("is_attacking")),
                )
                for card in board
                if (card.get("controller_seat_id") or card.get("owner_seat_id")) == local_seat
                and (
                    "creature" in str(card.get("type_line") or "").lower()
                    or "CardType_Creature" in (card.get("card_types") or [])
                )
            )
        )
        return self._turn_number(game_state), game_state.get("match_id"), source_id or name, creatures

    def _note_activation(self, game_state: dict[str, Any], instance_id: int = 0, name: str = "") -> None:
        turn = self._turn_number(game_state)
        self._activation_counts = {k: v for k, v in self._activation_counts.items() if k[0] == turn}
        name = (name or "").strip().lower()
        equipment_key = None
        if self._activation_limit(game_state, instance_id, name) == self._EQUIPMENT_ACTIVATIONS_PER_STATE:
            self._equipment_activation_states = {
                key for key in getattr(self, "_equipment_activation_states", set()) if key[0] == turn
            }
            equipment_key = self._equipment_activation_key(game_state, instance_id, name)
            self._equipment_activation_states.add(equipment_key)
        if instance_id:
            key = (turn, "iid", instance_id)
            self._activation_counts[key] = self._activation_counts.get(key, 0) + 1
        if name:
            key = (turn, "name", name)
            self._activation_counts[key] = self._activation_counts.get(key, 0) + 1
        self._last_activation_note = (time.monotonic(), turn, instance_id, name, equipment_key)

    # A cancel this soon after an activation is that activation's own
    # targets/costs step being backed out, not a later request's.
    _ACTIVATION_ROLLBACK_MAX_AGE_S = 10.0
    # An unpayable cost within this window after our attack declaration is an
    # attack tax (#210), not the cast's own cost.
    _ATTACK_TAX_RECENT_S = 5.0

    def _undo_activation_after_cancel(self, game_state: dict[str, Any], why: str) -> None:
        """A cancelled follow-up rolls the activation back; it used nothing.

        2026-10-04 22:50: Greaves' equip was cancelled at its target step, yet
        still counted, so the guard hid the equip for the rest of the window.
        """
        note = getattr(self, "_last_activation_note", None)
        self._last_activation_note = None
        if not note:
            return
        noted_at, turn, instance_id, name, equipment_key = note
        if time.monotonic() - noted_at > self._ACTIVATION_ROLLBACK_MAX_AGE_S:
            return
        if turn != self._turn_number(game_state):
            return
        context = game_state.get("decision_context") or {}
        try:
            parent = int(context.get("source_parent_instance_id") or 0)
        except (TypeError, ValueError):
            parent = 0
        if parent and instance_id and parent != instance_id:
            return
        if equipment_key is not None:
            getattr(self, "_equipment_activation_states", set()).discard(equipment_key)
        for key in (
            (turn, "iid", instance_id) if instance_id else None,
            (turn, "name", name) if name else None,
        ):
            if key is not None and self._activation_counts.get(key, 0) > 0:
                self._activation_counts[key] -= 1
        logger.info(
            "Repeat-activation guard: %r was rolled back (%s); not counting it", name or instance_id, why
        )

    # A cast or activation the autopilot backed out of itself (declined its
    # targets/costs and cancelled) is withheld for the rest of the turn: the
    # same board gets the same refusal. 2026-10-06 18:57 (bug_20261006_185803):
    # Theoretical Necromancer was activated and cancelled at its target step
    # four times in 13 s, each rollback un-counted, until the user force-stopped.
    _SELF_CANCEL_KINDS = (
        "ActionType_Cast",
        "ActionType_CastOmen",
        "ActionType_Activate",
        "ActionType_Special",
    )

    @classmethod
    def _play_name(cls, label: str) -> tuple[str, str]:
        """(actionType, lowercased card name) of a "Cast X" / "Activate: X" label."""
        text = str(label or "").strip()
        if text.lower().startswith("cast "):
            name = re.sub(r"\s*\(cannot auto-pay\)$", "", cls._plain_card_name(text[5:]))
            return "ActionType_Cast", name.lower()
        source = cls._activation_source_name(text)
        return ("ActionType_Activate", cls._plain_card_name(source).lower()) if source else ("", "")

    @classmethod
    def _typed_play_name(cls, game_state: dict[str, Any], option: Any) -> str:
        """Use the actual Omen face, which has a different stack name from its creature."""
        if option.meta.get("actionType") == "ActionType_Special":
            from arenamcp.play_safety import find_source

            return cls._plain_card_name(str(find_source(game_state, option.meta).get("name") or "")).lower()
        if option.meta.get("actionType") == "ActionType_CastOmen":
            from arenamcp.play_safety import find_source

            source = find_source(game_state, option.meta)
            for face in [source, *(source.get("related_faces") or [])]:
                if face.get("grp_id") == option.meta.get("grpId") and face.get("name"):
                    return cls._plain_card_name(str(face["name"])).lower()
        return cls._play_name(option.label)[1]

    def _note_typed_play(self, game_state: dict[str, Any], option: Any) -> None:
        """Remember the cast/activation just submitted so its own cancel can be attributed."""
        kind = option.meta.get("actionType")
        if kind not in self._SELF_CANCEL_KINDS:
            return
        name = self._typed_play_name(game_state, option)
        if kind == "ActionType_CastOmen" and name:
            recent = getattr(self, "_recent_bot_submissions", [])
            recent.append((time.monotonic(), name))
            self._recent_bot_submissions = recent[-24:]
        self._last_typed_play = (
            time.monotonic(),
            self._turn_number(game_state),
            kind,
            int(option.meta.get("instanceId") or 0),
            int(option.meta.get("abilityGrpId") or 0),
            name,
        )

    @classmethod
    def _cancelled_request_spell(cls, game_state: dict[str, Any]) -> str:
        """Lowercased name of OUR spell on the stack that the pending request belongs to, else "".

        The request's source instance is exact; abilities (triggers,
        activations) and other players' spells give "".
        """
        source = 0
        for container in (game_state.get("_bridge_request_payload"), game_state.get("decision_context")):
            if isinstance(container, dict) and not source:
                try:
                    source = int(container.get("sourceId") or container.get("source_id") or 0)
                except (TypeError, ValueError):
                    source = 0
        if not source:
            return ""
        local_seat = game_state.get("local_seat_id") or next(
            (p.get("seat_id") for p in game_state.get("players") or [] if p.get("is_local")), None
        )
        for entry in game_state.get("stack") or []:
            if not isinstance(entry, dict) or int(entry.get("instance_id") or 0) != source:
                continue
            name = str(entry.get("name") or "").strip()
            if (
                local_seat is None
                or (entry.get("controller_seat_id") or entry.get("owner_seat_id")) != local_seat
                or str(entry.get("object_kind") or "").upper() == "ABILITY"
                or int(entry.get("parent_instance_id") or 0) > 0
                or not name
                or name.lower().startswith("ability (id:")
            ):
                return ""
            return cls._plain_card_name(name).lower()
        return ""

    def _withhold_after_self_cancel(self, game_state: dict[str, Any], why: str) -> None:
        note = getattr(self, "_last_typed_play", None)
        self._last_typed_play = None
        # 2026-10-19 (#71, match 115944ce): every way out below used to be
        # silent, and the guard said nothing through 11 cast/cancel loops of
        # Iroh's Demonstration (its memory had been wiped, see process_trigger).
        # Say why nothing is withheld, and when the memory is gone but the
        # cancelled request belongs to our own spell on the stack (a cast the
        # previous coach process submitted), withhold that spell instead.
        missing = ""
        if not note:
            missing = "no cast or activation of ours is on record"
        else:
            age = time.monotonic() - note[0]
            pending_omen = (
                note[2] == "ActionType_CastOmen"
                and note[1] == self._turn_number(game_state)
                and self._cancelled_request_spell(game_state)
            )
            if age > self._ACTIVATION_ROLLBACK_MAX_AGE_S and not pending_omen:
                missing = f"the last recorded play ({note[5] or note[3]!r}) is {age:.0f}s old"
            elif note[1] != self._turn_number(game_state):
                missing = f"the last recorded play ({note[5] or note[3]!r}) was on turn {note[1]}"
        if missing:
            spell = self._cancelled_request_spell(game_state)
            if not spell:
                logger.info("Self-cancel guard: nothing withheld for the cancelled %s (%s)", why, missing)
                return
            logger.info(
                "Self-cancel guard: %s; the cancelled %s belongs to our spell %r on the stack",
                missing,
                why,
                spell,
            )
            kind = "ActionType_Cast"
            if any(
                str(card.get("name") or "").lower() == spell
                and "omen" in str(card.get("type_line") or "").lower()
                for card in game_state.get("stack") or []
            ):
                kind = "ActionType_CastOmen"
            note = (time.monotonic(), self._turn_number(game_state), kind, 0, 0, spell)
        noted_at, turn, kind, instance_id, ability_id, name = note
        context = game_state.get("decision_context") or {}
        try:
            parent = int(context.get("source_parent_instance_id") or 0)
        except (TypeError, ValueError):
            parent = 0
        if (
            kind in ("ActionType_Activate", "ActionType_Special")
            and parent
            and instance_id
            and parent != instance_id
        ):
            logger.info(
                "Self-cancel guard: the cancelled %s belonged to another source (%s), "
                "not to the activation of %r",
                why,
                parent,
                name or instance_id,
            )
            return
        if kind in ("ActionType_Cast", "ActionType_CastOmen") and (
            parent or self._request_source_is_ability(game_state, context)
        ):
            # The declined request belongs to an ability, not to the spell: a
            # resolved creature's ETB trigger asking for targets. Cancelling it
            # steps back to that trigger; the cast itself stands. 2026-10-06
            # 18:11:46: Divining Duelist resolved, its trigger's target was
            # declined, and the GRE re-asked for the trigger's mode.
            logger.info(
                "Self-cancel guard: the cancelled %s belonged to an ability, not to the cast of %r",
                why,
                name or instance_id,
            )
            return
        self._self_cancelled_plays = {
            entry for entry in getattr(self, "_self_cancelled_plays", set()) if entry[0] == turn
        }
        self._self_cancelled_plays.add((turn, kind, instance_id, ability_id, name))
        from arenamcp.removal_windows import plains_cap_targets

        caps = {k: v for k, v in getattr(self, "_self_cancelled_target_caps", {}).items() if k[0] == turn}
        cap = plains_cap_targets(game_state, instance_id, name) if kind == "ActionType_Cast" else None
        if cap is not None:
            caps[(turn, kind, instance_id, ability_id, name)] = cap
        self._self_cancelled_target_caps = caps
        # Payment failure is recoverable after a real resource increase and
        # a new Arena payment solution. Other cancellations remain withheld.
        budgets = {
            key: value
            for key, value in getattr(self, "_self_cancelled_payment_budgets", {}).items()
            if key[0] == turn
        }
        if kind == "ActionType_Activate" and why.startswith("PayCosts cancelled"):
            from arenamcp.play_safety import exact_mana_total

            total = exact_mana_total(game_state)
            if total is not None:
                budgets[(turn, kind, instance_id, ability_id, name)] = total
        self._self_cancelled_payment_budgets = budgets
        logger.warning(
            "Self-cancel guard: %s %r was cancelled by the autopilot (%s); withholding it for the rest of turn %d",
            "cast" if kind in ("ActionType_Cast", "ActionType_CastOmen") else "activation",
            name or instance_id,
            why,
            turn,
        )
        # One incident per play per game: the same misjudgement recurs on later
        # turns (Theoretical Necromancer, 17:51, 17:52 and 18:57 today) and
        # must not spend the game's Oops budget twice.
        self._report_oops(
            "self_cancel",
            (kind, name or instance_id, ability_id),
            f"the autopilot started {'casting' if kind in ('ActionType_Cast', 'ActionType_CastOmen') else 'activating'} "
            f"{name or instance_id!r} and cancelled it ({why})",
            game_state,
        )

    def _recent_own_play_name(self, game_state: dict[str, Any]) -> str:
        """Name of the cast/activation the autopilot submitted moments ago, else ""."""
        now = time.monotonic()
        last_cast = self._last_cast_submitted
        current_turn = (game_state.get("turn") or {}).get("turn_number")
        if (
            last_cast
            and now - self._last_cast_submitted_ts <= self._OPTIONAL_COST_OWN_ACTION_WINDOW_S
            and (current_turn is None or last_cast[0] == current_turn)
        ):
            return str(last_cast[1])
        note = getattr(self, "_last_typed_play", None)
        if note:
            noted_at, turn, _kind, instance_id, _ability_id, name = note
            fresh = now - noted_at <= self._OPTIONAL_COST_OWN_ACTION_WINDOW_S
            if fresh and turn == self._turn_number(game_state):
                return str(name or instance_id)
        return ""

    def _cancel_unpayable_costs(self, game_state: dict[str, Any], trigger: str, why: str) -> bool:
        """Cancel a PayCosts the autopilot cannot pay and back its play out for the turn.

        The play that opened it — a legacy cast or a typed cast/activation —
        cannot be paid on this board: count the rollback, un-count the
        activation, and withhold it so the planner stops re-picking it
        (2026-10-07 18:03:51: the same unpayable channel was picked again
        five seconds after the first cancel).

        When the cost followed our own attack declaration within seconds
        (#210), it is an attack tax (Archangel of Tithes, Ghostly Prison):
        there is no cast to blame, so the self-cancel guard must not
        withhold the last typed play — match cd673437 T13 had it eat
        Herald's Horn instead — and the turn is marked so the attack
        submission withdraws to a deliberate no-attack instead of looping.
        """
        if not self._progress_bridge(game_state).cancel_action():
            return False
        self._log_execution_path(ExecutionPath.GRE_AWARE, "cancel PayCosts")
        self._note_cast_rollback(why)
        self._undo_activation_after_cancel(game_state, why)
        if self._attack_tax_follows_declaration(game_state):
            turn = self._turn_number(game_state)
            self._attack_tax_unpaid_turn = turn
            logger.info(
                "Autopilot: the cancelled cost follows our attack declaration "
                "(%ss ago) — an attack tax on turn %s; no cast is withheld and "
                "the next attack request withdraws to no attackers",
                f"{time.monotonic() - (self._last_attack_declared or (0.0, 0))[0]:.1f}",
                turn,
            )
        else:
            self._withhold_after_self_cancel(game_state, why)
        self._record_autopilot_decision(game_state, trigger, action_type="pay_costs", summary=why)
        return True

    def _attack_tax_follows_declaration(self, game_state: dict[str, Any]) -> bool:
        """Our attack declaration just preceded this unpayable cost (#210).

        True only when the declaration is fresher than every cast/activation
        we submitted — otherwise the cost belongs to that play and the
        ordinary self-cancel attribution stands.
        """
        note = getattr(self, "_last_attack_declared", None)
        if not note:
            return False
        declared_at, declared_turn = note[0], int(note[1] or 0)
        if time.monotonic() - declared_at > self._ATTACK_TAX_RECENT_S:
            return False
        if declared_turn != self._turn_number(game_state):
            return False
        last_play = getattr(self, "_last_typed_play", None)
        if last_play and last_play[0] > declared_at:
            return False
        if getattr(self, "_last_cast_submitted_ts", 0.0) > declared_at:
            return False
        return True

    def _attack_tax_pending(self, game_state: dict[str, Any]) -> bool:
        """This turn's attack tax was cancelled unpaid: withdraw, don't re-declare."""
        turn = self._turn_number(game_state)
        return turn > 0 and int(getattr(self, "_attack_tax_unpaid_turn", 0) or 0) == turn

    def _clear_attack_tax(self) -> None:
        """The taxed turn's attack request has been answered; resume normal attacks."""
        self._attack_tax_unpaid_turn = 0

    @staticmethod
    def _request_source_is_ability(game_state: dict[str, Any], context: dict[str, Any]) -> bool:
        """The pending request's source is an ability on the stack (a trigger), not a spell."""
        try:
            source = int(context.get("source_id") or context.get("sourceId") or 0)
        except (TypeError, ValueError):
            return False
        if not source:
            return False
        return any(
            isinstance(entry, dict)
            and int(entry.get("instance_id") or 0) == source
            and (
                str(entry.get("object_kind") or "").upper() == "ABILITY"
                or int(entry.get("parent_instance_id") or 0) > 0
            )
            for entry in game_state.get("stack") or []
        )

    def _report_oops(
        self, kind: str, key: Any, detail: str, game_state: dict[str, Any] | None = None
    ) -> None:
        """Tell the Oops emote controller about a stuck/self-cancel incident; never raises."""
        callback = getattr(self, "_oops_fn", None)
        if not callable(callback):
            return
        try:
            callback(kind, key, detail, game_state)
        except Exception:
            logger.debug("Oops report failed", exc_info=True)

    def _note_oops_targets(self, game_state: dict[str, Any], poll: dict | None, target_ids: Any) -> None:
        """Remember targets the autopilot just submitted, with their source (for arenamcp.oops)."""
        try:
            # GREBridge.submit_targets takes one id or a list: the single-
            # candidate auto-submit passes a bare int.
            ids = target_ids if isinstance(target_ids, (list, tuple, set)) else [target_ids]
            targets = [int(t) for t in ids if int(t or 0) > 0]
            if not targets:
                return
            poll = poll or {}
            source = 0
            for context in (
                poll.get("decision_context"),
                poll.get("request_payload"),
                game_state.get("decision_context"),
            ):
                if not source and isinstance(context, dict):
                    source = int(context.get("source_id") or context.get("sourceId") or 0)
            source = int(poll.get("source_instance_id") or 0) or source
            self._note_oops_evidence(
                self._oops_targets,
                {
                    "at": time.monotonic(),
                    "match_id": game_state.get("match_id"),
                    "game_number": game_state.get("game_number"),
                    "turn": self._turn_number(game_state),
                    "source_id": source,
                    "targets": targets,
                },
            )
        except Exception:
            logger.debug("Oops target record failed", exc_info=True)

    def _note_attack_declared(
        self, game_state: dict[str, Any], attacker_ids: list[int], pending: dict | None = None
    ) -> None:
        """Remember the board an attack was declared on (for the Oops attack check)."""
        try:
            attackers = [int(a) for a in attacker_ids or [] if int(a or 0) > 0]
            if attackers and isinstance(game_state, dict):
                # (monotonic, turn) of the declaration: an unpayable cost right
                # after this is an attack tax, not a cast's own cost (#210).
                self._last_attack_declared = (time.monotonic(), self._turn_number(game_state))
                self._note_oops_evidence(
                    self._oops_attacks,
                    {
                        "at": time.monotonic(),
                        "match_id": game_state.get("match_id"),
                        "game_number": game_state.get("game_number"),
                        "turn": self._turn_number(game_state),
                        "attackers": attackers,
                        "state": game_state,
                        "pending": pending,
                    },
                )
        except Exception:
            logger.debug("Oops attack record failed", exc_info=True)

    @staticmethod
    def _note_oops_evidence(store: deque, record: dict[str, Any]) -> None:
        """Add a record, first dropping any from an earlier game.

        A best-of-three's games share the match id and restart turn numbers:
        a record from another game number, or from a later turn than this
        one, belongs to a game that is over.
        """
        from arenamcp.oops import same_game

        for old in [
            old
            for old in store
            if not same_game(old, record) or int(old.get("turn") or 0) > int(record.get("turn") or 0)
        ]:
            store.remove(old)
        store.append(record)

    def oops_evidence(self) -> dict[str, list[dict]]:
        """Targets submitted and attacks declared lately, for the Oops blunder checks."""
        return {
            "targets": list(getattr(self, "_oops_targets", ()) or ()),
            "attacks": list(getattr(self, "_oops_attacks", ()) or ()),
        }

    def window_still_given_up(self, game_state: dict[str, Any]) -> bool:
        """is_window_given_up without its side effect: never clears the stand-down."""
        semantic = getattr(self, "_given_up_semantics", None)
        try:
            if semantic is not None:
                return semantic == decision_semantics(self._progress_poll_from_state(game_state), game_state)
            sig = getattr(self, "_given_up_window_sig", None)
            return sig is not None and self._priority_window_signature(game_state) == sig
        except Exception:
            return False

    def _self_cancel_withheld(
        self, game_state: dict[str, Any], kind: str, instance_id: int = 0, ability_id: int = 0, name: str = ""
    ) -> bool:
        """True when this cast/activation was self-cancelled earlier this turn."""
        turn = self._turn_number(game_state)
        name = (name or "").strip().lower()
        for entry_turn, entry_kind, entry_iid, entry_ability, entry_name in getattr(
            self, "_self_cancelled_plays", set()
        ):
            if entry_turn != turn or entry_kind != kind:
                continue
            if ability_id and entry_ability and ability_id != entry_ability:
                continue
            if (instance_id and entry_iid == instance_id) or (name and entry_name == name):
                key = (entry_turn, entry_kind, entry_iid, entry_ability, entry_name)
                budget = getattr(self, "_self_cancelled_payment_budgets", {}).get(key)
                if budget is not None and kind == "ActionType_Activate":
                    from arenamcp.mana import has_autotap_solution
                    from arenamcp.play_safety import exact_mana_total

                    total = exact_mana_total(game_state)
                    payable = any(
                        action.get("actionType") == kind
                        and action.get("instanceId") == entry_iid
                        and action.get("abilityGrpId") == entry_ability
                        and has_autotap_solution(action)
                        for action in game_state.get("_bridge_actions") or []
                        if isinstance(action, dict)
                    )
                    if payable and total is not None and total > budget:
                        self._self_cancelled_plays.discard(key)
                        self._self_cancelled_payment_budgets.pop(key, None)
                        logger.info("Self-cancel guard: new mana and payment solution reopen %s", name)
                        return False
                before = getattr(self, "_self_cancelled_target_caps", {}).get(key)
                if before is not None and kind == "ActionType_Cast":
                    from arenamcp.removal_windows import plains_cap_targets

                    now = plains_cap_targets(game_state, instance_id or entry_iid, name or entry_name)
                    if now is not None and now[0] > before[0] and now[1] - before[1]:
                        self._self_cancelled_plays.discard(key)
                        self._self_cancelled_target_caps.pop(key, None)
                        logger.info(
                            "Self-cancel guard: new Plains cap opens opponent targets for %s",
                            name or entry_name,
                        )
                        return False
                return True
        return False

    @staticmethod
    def _activation_source_name(label: str) -> str:
        """Source name from "Activate Ability: X [OK]" / "Activate: X" labels, else ""."""
        text = str(label or "").strip()
        for prefix in ("Activate Ability:", "Activate:"):
            if text.startswith(prefix):
                return text[len(prefix) :].split("[")[0].strip()
        return ""

    @staticmethod
    def _label_sibling_activations(decision: Any, describe: Any = None) -> Any:
        from arenamcp.decisions import label_sibling_activations

        return label_sibling_activations(decision, describe)

    def _pin_activation_ability(self, action: GameAction, game_state: dict[str, Any]) -> bool:
        """Bind a planned activation to one ability before it executes.

        The bridge's no-ref fallback submits the first Activate whose card
        name matches, so an unresolved planeswalker activation would go out as
        whichever loyalty ability Arena listed first. Returns False when the
        source offers several abilities and the plan doesn't name one.
        """
        if action.action_type != ActionType.ACTIVATE_ABILITY:
            return True
        from arenamcp.gre_action_matcher import GREActionRef, activation_candidates, resolve_activation

        actions = self._bridge_preloaded_actions
        if not actions and self._gre_bridge is not None:
            try:
                live = self._gre_bridge.get_pending_actions() or {}
            except Exception:
                live = {}
            actions = live.get("actions") if live.get("has_pending") else None
        if not actions:
            return True

        def lookup(grp_id: int) -> str | None:
            try:
                from arenamcp import server

                return server.get_card_info(grp_id).get("name")
            except Exception:
                return None

        ref = getattr(action, "gre_action_ref", None)
        ref_ability = int(getattr(ref, "ability_grp_id", 0) or 0)
        ref_instance = int(getattr(ref, "instance_id", 0) or 0)
        if ref_ability and ref_instance:
            candidates = [
                raw
                for raw in actions
                if str(raw.get("actionType", "")).removeprefix("ActionType_") == "Activate"
                and int(raw.get("instanceId") or 0) == ref_instance
            ]
        else:
            game_objects = {
                int(card.get("instance_id") or 0): card
                for zone in ("battlefield", "command")
                for card in game_state.get(zone) or []
                if isinstance(card, dict)
            }
            candidates = activation_candidates(action, actions, game_objects, lookup)
        if len({int(raw.get("abilityGrpId") or 0) for raw in candidates}) < 2:
            return True
        raw = resolve_activation(
            candidates,
            ability_grp_id=ref_ability or int(getattr(action, "ability_grp_id", 0) or 0),
            hint=action.card_name or "",
        )
        if raw is None:
            logger.warning(
                "Refusing to activate %r: it offers abilities %s and the plan does not say which",
                action.card_name,
                sorted({int(r.get("abilityGrpId") or 0) for r in candidates}),
            )
            return False
        if ref_ability != int(raw.get("abilityGrpId") or 0):
            action.gre_action_ref = GREActionRef.from_raw(raw)
        return True

    def _play_controlled_opponent_turn(self, game_state: dict[str, Any]) -> bool:
        """Answer the opponent's requests while we control their turn.

        Emrakul, the Promised End / Mindslaver route the opponent's decisions
        to us. 2026-09-24 the planner took them for our own and played the
        opponent's land and cast their Weapons Vendor. Their turn is ours to
        waste: pass, no attacks, decline or cancel anything optional. A
        forced choice with no safe default goes to the player.
        """
        if self._config.dry_run or not (self._gre_bridge.connected or self._gre_bridge.connect()):
            return False
        try:
            poll = self._gre_bridge.get_pending_actions() or {}
        except Exception as e:
            logger.debug(f"controlled-turn poll failed: {e}")
            return False
        if not poll.get("has_pending"):
            return False
        request = str(poll.get("request_class") or poll.get("request_type") or "")
        done = ""
        if "ActionsAvailable" in request:
            if poll.get("can_pass") and self._progress_bridge(game_state).submit_pass():
                done = "passed (their land and spells stay unused)"
        elif "DeclareAttacker" in request:
            resp = self._progress_bridge(game_state).submit_attackers_raw([])
            if resp and resp.get("ok"):
                done = "declared no attackers"
        elif "Optional" in request:
            if self._progress_bridge(game_state).submit_optional(False):
                done = "declined the optional action"
        elif ("SelectN" in request or "Search" in request) and int(poll.get("select_n_min") or 0) == 0:
            if self._progress_bridge(game_state).submit_selection([]):
                done = "selected nothing"
        elif poll.get("can_cancel") and self._progress_bridge(game_state).cancel_action():
            done = f"cancelled {request or 'the request'}"
        if done:
            self._notify("AUTOPILOT", f"Controlling the opponent's turn: {done}")
            self._actions_executed += 1
            self._last_exec_success_ts = time.time()
            self._state = AutopilotState.IDLE
            return True
        self._pause_for_manual(
            f"You control the opponent's turn — choose for them ({request or 'unknown request'})",
            game_state,
        )
        return True

    def _drop_exhausted_activations(self, legal_actions: list[str], game_state: dict[str, Any]) -> list[str]:
        kept = []
        for label in legal_actions or []:
            source = self._activation_source_name(label)
            if source and self._activation_exhausted(game_state, 0, source):
                logger.info(f"Repeat-activation guard: hiding {label!r} until useful progress")
                continue
            kind, name = self._play_name(label)
            if kind and self._self_cancel_withheld(game_state, kind, name=name):
                logger.info(f"Self-cancel guard: hiding {label!r} for the rest of the turn")
                continue
            kept.append(label)
        return kept

    def get_reusable_advice(self, game_state: dict[str, Any]) -> str | None:
        """Advice from the plan just computed for this same decision window.

        The coach fall-through used to re-run plan_actions on the identical
        state (8 duplicate calls / ~58s on 2026-07-05) — P2-3. Returns None
        when the window changed or the plan is older than 20s.
        """
        entry = self._last_plan_advice
        if not entry:
            return None
        sig, advice, ts = entry
        if not advice or time.time() - ts > 20.0:
            return None
        if sig != self._priority_window_signature(game_state):
            return None
        return advice

    def _live_pending_request_is(self, expected_norm: str) -> bool | None:
        """Live-verify the pending bridge request family.

        Returns True/False when a live poll answers, None when it cannot
        (bridge offline / poll error) — callers keep their snapshot-based
        behavior on None rather than guessing.
        """
        if not (self._gre_bridge.connected or self._gre_bridge.connect()):
            return None
        try:
            live = self._gre_bridge.get_pending_actions() or {}
        except Exception:
            return None
        if not live.get("has_pending"):
            return False
        return (
            self._normalize_request_type(live.get("request_type") or live.get("request_class"))
            == expected_norm
        )

    def _live_window_identity(self) -> tuple[Any, ...] | None:
        """Window identity from a live bridge poll, or None when idle/offline."""
        if not (self._gre_bridge.connected or self._gre_bridge.connect()):
            return None
        try:
            poll = self._gre_bridge.get_pending_actions() or {}
        except Exception:
            return None
        return self._poll_window_identity(poll)

    @classmethod
    def _poll_window_identity(cls, poll: Any) -> tuple[Any, ...] | None:
        """Window identity of a get_pending_actions() response, or None when idle."""
        if not isinstance(poll, dict) or not poll.get("has_pending"):
            return None
        try:
            gsid = int(poll.get("game_state_id") or 0)
        except (TypeError, ValueError):
            return None
        rtype = cls._normalize_request_type(poll.get("request_type") or poll.get("request_class"))
        if not gsid or not rtype:
            return None
        actions = poll.get("actions")
        n = len(actions) if isinstance(actions, list) else -1
        return (gsid, rtype, n)

    def _plan_window_identity(self, game_state: dict[str, Any]) -> tuple[Any, ...] | None:
        """Identity of the window a strategic plan answers, or None.

        The snapshot's when it carries the bridge board's id (Windows). The
        Mac bridge never publishes one (its board lags the GRE), so there the
        window checks never ran and a plan for a request Arena had replaced
        was executed anyway (2026-10-18 18:18:26: assign_damage against the
        commander's OptionalAction). The live request stands in for it while
        it is still the snapshot's request family.
        """
        identity = self._snapshot_window_identity(game_state)
        if identity is not None:
            return identity
        snapshot_type = self._normalize_request_type(
            game_state.get("_bridge_request_type") or game_state.get("_bridge_request_class")
        )
        if not snapshot_type:
            return None
        live = self._live_window_identity()
        return live if live is not None and live[1] == snapshot_type else None

    @staticmethod
    def _window_identities_match(pre: tuple[Any, ...] | None, fresh: tuple[Any, ...] | None) -> bool:
        """True only when both identities are known and denote the same window.

        Action counts of -1 (unknown) compare as wildcards — older plugin
        builds omit the action list on some request families.
        """
        if not pre or not fresh:
            return False
        if pre[0] != fresh[0] or pre[1] != fresh[1]:
            return False
        return pre[2] == fresh[2] or pre[2] == -1 or fresh[2] == -1

    @staticmethod
    def _plan_game_changed(pre_key: Any, fresh_key: Any) -> bool:
        """Whether the game this plan answers was replaced while it was in flight.

        The coach's per-game counter is authoritative. A match id that only
        became known (None -> value) with the same counter is the same game,
        not a new one; a missing identity on either side proves nothing.
        """
        if not isinstance(pre_key, tuple) or not isinstance(fresh_key, tuple):
            return False
        if len(pre_key) != 2 or len(fresh_key) != 2:
            return False
        pre_match, pre_number = pre_key
        fresh_match, fresh_number = fresh_key
        if pre_number is None or fresh_number is None:
            return False
        if pre_number != fresh_number:
            return True
        return bool(pre_match and fresh_match and str(pre_match) != str(fresh_match))

    def _game_ended_during_planning(self, game_state: dict[str, Any], pre_game_key: Any = None) -> str:
        """Why the game this plan answers is over, or "" when it is not.

        Only authoritative signals count. An empty poll, a concession
        countdown or a refused concede proves nothing about the game: the
        bridge's durable intermission flags, the log's own match end and a
        concede this exact game's bridge accepted do. ``pre_game_key`` is the
        identity captured before planning started, so a concede acknowledged
        for that game still counts after the coach moved on to the next one.
        """
        if game_state.get("_bridge_in_intermission"):
            return "bridge intermission"
        if game_state.get("match_ended"):
            return "match ended"
        if str(game_state.get("pending_decision") or "") == "Intermission":
            return "intermission decision"
        request = self._normalize_request_type(
            game_state.get("_bridge_request_type") or game_state.get("_bridge_request_class")
        )
        if request.startswith("Intermission"):
            return "intermission request"
        conceded = getattr(self, "_conceded_game_fn", None)
        if callable(conceded) and pre_game_key is not None:
            try:
                if conceded(pre_game_key):
                    return "concede acknowledged"
            except Exception as e:
                logger.debug(f"concede evidence check failed: {e}")
        return ""

    def _typed_boundary_reason(
        self,
        snapshots: tuple[dict[str, Any], ...],
        pre_game_key: Any = None,
        poll: dict[str, Any] | None = None,
    ) -> str:
        """Why a typed decision planned against ``pre_game_key``'s game is obsolete.

        The bridge's request fingerprint only proves the *request* is still
        pending; it says nothing about the game behind it. An accepted
        concession or the next game starting leaves that fingerprint
        unchanged (#711), so the same authoritative signals the legacy path
        uses decide whether the planned options may still be submitted.
        """
        if poll:
            request = self._normalize_request_type(poll.get("request_type") or poll.get("request_class"))
            if request.startswith("Intermission"):
                return "intermission request"
        # An accepted concession is terminal evidence on its own; it must not
        # depend on a snapshot being available.
        conceded = getattr(self, "_conceded_game_fn", None)
        if callable(conceded) and pre_game_key is not None:
            try:
                if conceded(pre_game_key):
                    return "concede acknowledged"
            except Exception as e:
                logger.debug(f"concede evidence check failed: {e}")
        for snapshot in snapshots:
            reason = self._game_ended_during_planning(snapshot or {})
            if reason:
                return reason
        key_fn = getattr(self, "_game_key_fn", None)
        if callable(key_fn):
            # A snapshot that gained a match id while planning is enrichment,
            # not a new game; a *changed* known id with the same counter is.
            fresh_match = None
            for snapshot in reversed(snapshots):
                if snapshot and snapshot.get("match_id"):
                    fresh_match = snapshot.get("match_id")
                    break
            try:
                fresh_key = key_fn(fresh_match)
            except Exception as e:
                logger.debug(f"post-plan game key check failed: {e}")
                return ""
            if self._plan_game_changed(pre_game_key, fresh_key):
                return f"next game started during planning ({pre_game_key!r} -> {fresh_key!r})"
        return ""

    def _discard_typed_plan(self, decision: Any, option_ids: list[str], reason: str) -> None:
        """Drop a typed plan whose game ended while it was being planned (#711)."""
        logger.info(
            "typed-decision %s: discarding plan — %s; %d option(s) dropped",
            decision.request_type,
            reason,
            len(option_ids),
        )
        self._state = AutopilotState.IDLE

    def _refresh_blocked_action_window(self, game_state: dict[str, Any]) -> None:
        """Reset blocked-action suppression when the priority window or match changes.

        Actions that have hit the persistent-failure threshold survive window
        resets within the same match — see #231. Without this, an action that
        the bridge can't handle (e.g. a SelectTargets sub-type with no bridge
        serializer) keeps getting retried every time MTGA re-issues the same
        logical decision with a new gameStateId, locking up gameplay.
        Match/game boundaries always wipe persistent failure counts so a prior
        game can never poison a fresh match.
        """
        match_id = game_state.get("match_id")
        if match_id:
            curr_game = game_state.get("game_number")
            prev_key = getattr(self, "_blocked_action_match_key", None)
            if prev_key is not None:
                prev_match, prev_game = prev_key
                match_changed = match_id != prev_match
                # Only treat game_number change as a new Bo3 game when both
                # sides are non-None/truthy (early snapshots can have None -> 1).
                game_changed = bool(prev_game and curr_game and curr_game != prev_game)
                if match_changed or game_changed:
                    self._blocked_action_keys.clear()
                    self._persistent_failure_counts.clear()
                    self._blocked_action_window_sig = None
                    self._blocked_action_match_key = (match_id, curr_game)
                elif curr_game and not prev_game:
                    self._blocked_action_match_key = (match_id, curr_game)
            else:
                self._blocked_action_match_key = (match_id, curr_game)

        sig = self._priority_window_signature(game_state)
        if sig != self._blocked_action_window_sig:
            self._blocked_action_window_sig = sig
            # Preserve hard-blocked actions across the window boundary.
            hard_blocked = {
                key
                for key in self._blocked_action_keys
                if self._persistent_failure_counts.get(key, 0) >= self._HARD_BLOCK_FAILURE_THRESHOLD
            }
            self._blocked_action_keys = hard_blocked

        # Universal loop-breaker bookkeeping: track consecutive repeats of the
        # exact same window so a non-clearing interactive request can be
        # escaped via auto_respond() (see _maybe_escape_stuck_window).
        if sig == self._window_repeat_sig:
            self._window_repeat_count += 1
        else:
            self._window_repeat_sig = sig
            self._window_repeat_count = 0
            self._window_first_seen_at = time.monotonic()
            self._auto_respond_escaped_sig = None
        if sig != self._reported_bridge_bug_window_sig:
            self._reported_bridge_bug_window_sig = sig
            self._reported_bridge_bug_keys.clear()

    def _action_block_key(self, action: GameAction, game_state: dict[str, Any]) -> tuple[Any, ...]:
        """Return a stable key for suppressing reattempts in one window."""
        gre_ref = getattr(action, "gre_action_ref", None)
        instance_id = 0
        grp_id = 0
        ability_grp_id = 0
        if gre_ref is not None:
            instance_id = int(getattr(gre_ref, "instance_id", 0) or 0)
            grp_id = int(getattr(gre_ref, "grp_id", 0) or 0)
            ability_grp_id = int(getattr(gre_ref, "ability_grp_id", 0) or 0)

        if not instance_id and action.action_type == ActionType.PAY_COSTS:
            instance_id = int(((game_state.get("decision_context") or {}).get("source_id")) or 0)

        target_names = tuple(sorted(name.lower() for name in (action.target_names or [])))
        attacker_names = tuple(sorted(name.lower() for name in (action.attacker_names or [])))
        blocker_assignments = tuple(
            sorted(
                (blocker.lower(), attacker.lower())
                for blocker, attacker in (action.blocker_assignments or {}).items()
            )
        )
        selection_names = tuple(sorted(name.lower() for name in (action.select_card_names or [])))
        distribution = tuple(
            sorted((name.lower(), amount) for name, amount in (action.distribution or {}).items())
        )

        # Generic flow/UI buttons (click_button | done, pass, resolve) carry no
        # card/instance identity and are reused across completely unrelated
        # windows (e.g. SelectN, DeclareAttackers, DeclareBlockers). Scope their
        # block key to the logical decision window (excluding gameStateId) so
        # a repeated failure still breaks loops in one stuck prompt without
        # poisoning future combat steps or turns.
        window_scope: tuple[Any, ...] = ()
        if action.action_type in (
            ActionType.CLICK_BUTTON,
            ActionType.PASS_PRIORITY,
            ActionType.RESOLVE,
        ):
            turn = game_state.get("turn", {}) or {}
            rtype = self._normalize_request_type(
                game_state.get("_bridge_request_type")
                or game_state.get("_bridge_request_class")
                or game_state.get("pending_decision")
            )
            window_scope = (
                turn.get("turn_number", 0),
                turn.get("phase", ""),
                turn.get("step", ""),
                rtype,
            )

        return (
            action.action_type.value,
            instance_id,
            grp_id,
            ability_grp_id,
            action.card_name.lower() if action.card_name else "",
            target_names,
            attacker_names,
            blocker_assignments,
            selection_names,
            distribution,
            action.modal_index,
            action.numeric_value,
            action.play_or_draw.lower() if action.play_or_draw else "",
            window_scope,
        )

    def _mark_action_blocked(self, action: GameAction, game_state: dict[str, Any], reason: str) -> None:
        """Block an action from being retried in the current priority window.

        Also bumps a persistent failure counter (#231). When the counter
        reaches _HARD_BLOCK_FAILURE_THRESHOLD, the block survives priority
        window changes — pause for manual instead of looping forever.
        """
        key = self._action_block_key(action, game_state)
        self._blocked_action_keys.add(key)
        count = self._persistent_failure_counts.get(key, 0) + 1
        self._persistent_failure_counts[key] = count
        if count >= self._HARD_BLOCK_FAILURE_THRESHOLD:
            logger.error(
                "Hard-blocking action after %d consecutive failures: %s (%s)",
                count,
                action,
                reason,
            )
            self._pause_for_manual(
                f"Action repeatedly failed ({count}x): {action.action_type.value}"
                f" {action.card_name or ''}".strip(),
                game_state,
            )
        else:
            logger.warning(
                "Blocking action for current window (failure %d/%d): %s (%s)",
                count,
                self._HARD_BLOCK_FAILURE_THRESHOLD,
                action,
                reason,
            )

    def _reset_persistent_failure(self, action: GameAction, game_state: dict[str, Any]) -> None:
        """Clear the persistent-failure counter for an action that just succeeded."""
        key = self._action_block_key(action, game_state)
        self._persistent_failure_counts.pop(key, None)

    def _is_action_blocked(self, action: GameAction, game_state: dict[str, Any]) -> bool:
        """Whether this action already failed to advance the current window."""
        return self._action_block_key(action, game_state) in self._blocked_action_keys

    def _pick_single_target_candidate(
        self,
        game_state: dict[str, Any],
    ) -> int | None:
        """Return the sole legal target instance_id if there's exactly one
        AND auto-submit would be a good thing.

        Requires exactly one legal candidate with a known controller and
        a known beneficial effect for us or harmful effect for the opponent.
        """

        def _extract_ids(resp: dict[str, Any]) -> list[int]:
            if not resp or not resp.get("has_pending"):
                return []
            cands = resp.get("target_candidates") or []
            ids: list[int] = []
            for c in cands:
                try:
                    iid = int(c.get("targetInstanceId") or 0)
                except (TypeError, ValueError):
                    continue
                if iid and iid not in ids:
                    ids.append(iid)
            return ids

        # Snapshot first; fall back to live bridge poll.
        snap_resp = game_state.get("_bridge_last_poll") or game_state.get("_bridge_trigger")
        ids = _extract_ids(snap_resp) if isinstance(snap_resp, dict) else []
        live_resp = None
        if not ids:
            try:
                if self._gre_bridge.connected or self._gre_bridge.connect():
                    live_resp = self._gre_bridge.get_pending_actions() or {}
                    ids = _extract_ids(live_resp)
            except Exception as e:
                logger.debug(f"_pick_single_target_candidate bridge query failed: {e}")
                return None
        observed = live_resp or snap_resp
        if isinstance(observed, dict):
            self._progress_last_poll = observed
        if len(ids) != 1:
            return None

        only_id = ids[0]

        local_seat = None
        for p in game_state.get("players", []) or []:
            if p.get("is_local"):
                local_seat = p.get("seat_id")
                break

        # Look up candidate ownership.
        controller = None
        for card in game_state.get("battlefield", []) or []:
            try:
                iid = int(card.get("instance_id") or 0)
            except (TypeError, ValueError):
                continue
            if iid == only_id:
                # gamestate emits controller_seat_id (never controller_id).
                controller = card.get("controller_seat_id") or card.get("owner_seat_id")
                break

        # Opponent-controlled sole target: only auto-submit when
        # the source spell is harmful to the opponent's permanent.
        # When the opponent is casting a buff on their own thing, we
        # should not confirm it for them.
        if local_seat is None or controller is None:
            return None
        if controller != local_seat:
            if self._source_spell_is_harmful_to_target(game_state, snap_resp, live_resp):
                return only_id
            logger.info(
                f"Autopilot: declining auto-submit for target {only_id} — "
                "sole candidate is opponent-controlled but the source spell "
                "looks beneficial to the opponent. Letting the LLM decide."
            )
            return None

        # Self-controlled (or unknown controller): only auto-submit when
        # the source spell's oracle text reads as a positive / beneficial
        # targeting effect. Otherwise, pause so the LLM can cancel or
        # target deliberately.
        if self._source_spell_is_harmful_to_target(game_state, snap_resp, live_resp) is not False:
            logger.info(
                f"Autopilot: declining auto-submit for target {only_id} — "
                "sole candidate is self-controlled and the source spell "
                "is harmful or unclassified. Letting the LLM decide."
            )
            return None

        return only_id

    def _resolve_decision_source(
        self,
        game_state: dict[str, Any],
        snap_resp: dict[str, Any] | None = None,
        live_resp: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Resolve (name, lowercased oracle text) of the decision's source.

        Order: decision_context sourceId → matching stack entry, else top of
        stack, else oracle from the bridge request payload. Empty strings
        when nothing resolves.
        """
        oracle = ""
        name = ""

        stack = game_state.get("stack", []) or []
        ctx = game_state.get("decision_context") or {}
        source_id = None
        for key in ("sourceId", "source_id", "source_instance_id"):
            try:
                v = ctx.get(key)
                if v:
                    source_id = int(v)
                    break
            except (TypeError, ValueError):
                continue

        picked = None
        if source_id:
            for entry in stack:
                try:
                    if int(entry.get("instance_id") or 0) == source_id:
                        picked = entry
                        break
                except (TypeError, ValueError):
                    continue
        if picked is None and stack:
            picked = stack_top(game_state)  # index 0 (arenamcp.stack_order)

        if picked:
            matched = bool(source_id) and str(picked.get("instance_id")) == str(source_id)
            parent_oracle = str(
                (picked.get("source_card") or {}).get("oracle_text")
                or (ctx.get("source_card_oracle_text") if matched else "")
                or ""
            )
            oracle = source_effect_text(str(picked.get("oracle_text") or ""), parent_oracle).lower()
            name = str(picked.get("name") or "")

        # Bridge may include oracle in target_candidates / request payload;
        # use it as a backup.
        for resp in (snap_resp, live_resp):
            if oracle or not resp:
                continue
            rp = resp.get("request_payload") or {}
            for k in ("sourceOracleText", "oracleText", "oracle_text"):
                if rp.get(k):
                    oracle = str(rp[k]).lower()
                    break

        return name, oracle

    # A cast/activation the autopilot submitted within this window opens a
    # PayCosts that is part of the normal casting flow — always auto-pay it.
    _OPTIONAL_COST_OWN_ACTION_WINDOW_S = 10.0

    def _source_spell_is_harmful_to_target(
        self,
        game_state: dict[str, Any],
        snap_resp: dict[str, Any] | None,
        live_resp: dict[str, Any] | None,
    ) -> bool | None:
        """Does the spell on the stack read like a removal / hurt effect?

        We find the source card in this order:
          1. decision_context (bridge-supplied sourceId → stack entry)
          2. top of the stack (spell currently resolving targets)
        Unknown or mixed effects return None and must not auto-target our board.
        """
        name, oracle = self._resolve_decision_source(game_state, snap_resp, live_resp)

        harmful = target_effect_is_harmful(oracle)
        logger.debug("Autopilot: source spell %r target polarity: %s", name, harmful)
        return harmful

    # A cast rolled back this many times in one turn is hidden from the
    # planner for the rest of the turn — it cannot complete and re-trying
    # is the engine of the cast→cancel→re-cast livelock.
    _CAST_ROLLBACK_LIMIT = 2
    # Across turns: the same cast wedging on different turns is the same
    # livelock; after this many total rollbacks the cast is off the menu
    # for the rest of the game.
    _CAST_ROLLBACK_GAME_LIMIT = 3
    # auto_respond escapes allowed per turn. Each new gameStateId makes a
    # new window signature, so the old once-per-window guard allowed an
    # escape every cycle of a cross-window loop — i.e. forever.
    _MAX_ESCAPES_PER_TURN = 2
    # A window must be stuck this long (wall clock) before auto_respond may
    # escape it — the repeat counter alone trips in <1s of trigger spam.
    _ESCAPE_MIN_WINDOW_AGE_S = 12.0

    # A cast submission older than this cannot be the thing that just rolled
    # back — 2026-07-05 a PayCosts cancel of an ability activation was blamed
    # on a Rampant Growth cast submitted 2 minutes earlier, charging strikes
    # toward the innocent card's game-wide suppression limit.
    _CAST_ROLLBACK_ATTRIBUTION_MAX_AGE_S = 10.0

    def _note_cast_rollback(self, why: str) -> None:
        """Record that the most recently submitted cast was rolled back."""
        last = self._last_cast_submitted
        if not last:
            return
        age = time.monotonic() - self._last_cast_submitted_ts
        if age > self._CAST_ROLLBACK_ATTRIBUTION_MAX_AGE_S:
            logger.info(
                f"Ignoring rollback attribution to {last[1]!r} — submission is "
                f"{age:.0f}s old, the rollback belongs to something newer: {why}"
            )
            self._last_cast_submitted = None
            return
        self._cast_rollback_counts[last] = self._cast_rollback_counts.get(last, 0) + 1
        self._cast_rollback_totals[last[1]] = self._cast_rollback_totals.get(last[1], 0) + 1
        n = self._cast_rollback_counts[last]
        logger.warning(
            f"Cast rollback #{n} for {last[1]!r} (turn {last[0]}, "
            f"game total {self._cast_rollback_totals[last[1]]}): {why}"
        )
        # One submission = at most one rollback; clear so a later detection
        # pass can't double-count the same wedge.
        self._last_cast_submitted = None

    @staticmethod
    def _plain_card_name(text: str) -> str:
        """Strip (P/T) and trailing [TAG]s from a legal-action card name."""
        text = re.sub(r"\s*\([\dxX*+-]+/[\dxX*+-]+\)\s*$", "", text or "").strip()
        prev = None
        while prev != text:
            prev = text
            text = re.sub(r"\s*\[[^\]]*\]\s*$", "", text).strip()
        return text

    def _filter_rolled_back_casts(self, legal_actions: list[str], game_state: dict[str, Any]) -> list[str]:
        """Hide 'Cast X' from the planner once X was rolled back twice this turn.

        A cast that reached PayCosts/targeting and got cancelled cannot
        complete with the current resources; offering it to the planner
        again just re-arms the livelock (live 2026-06-09).
        """
        if not legal_actions or not (self._cast_rollback_counts or self._cast_rollback_totals):
            return legal_actions
        turn = int((game_state.get("turn") or {}).get("turn_number", 0) or 0)
        out: list[str] = []
        for la in legal_actions:
            la_lower = la.lower().strip()
            # P0-6: ability activations wedge through PayCosts the same way
            # casts do — suppress both once they hit the rollback limits.
            name = None
            if la_lower.startswith("cast "):
                name = self._plain_card_name(la.strip()[5:]).lower()
            elif la_lower.startswith("activate ability: "):
                name = self._plain_card_name(la.strip()[len("activate ability: ") :]).lower()
            if name:
                if self._cast_rollback_counts.get((turn, name), 0) >= self._CAST_ROLLBACK_LIMIT:
                    logger.info(
                        f"Suppressing legal action {la!r} — rolled back "
                        f"{self._CAST_ROLLBACK_LIMIT}+ times this turn"
                    )
                    continue
                if self._cast_rollback_totals.get(name, 0) >= self._CAST_ROLLBACK_GAME_LIMIT:
                    # #40: never game-lock the commander — it's the deck's
                    # centerpiece and its PayCosts failures are usually the
                    # late-autotap-child bridge gap, not unpayability. The
                    # per-turn limit above still breaks live loops.
                    command_names = {
                        str(c.get("name") or "").strip().lower() for c in game_state.get("command", []) or []
                    }
                    if name in command_names:
                        logger.info(
                            f"Not game-suppressing {la!r} — command-zone card (per-turn limit still applies)"
                        )
                    else:
                        logger.info(
                            f"Suppressing legal action {la!r} — rolled back "
                            f"{self._CAST_ROLLBACK_GAME_LIMIT}+ times this game"
                        )
                        continue
            out.append(la)
        return out

    def _try_auto_respond_escape(self, game_state: dict[str, Any] | None, reason: str) -> bool:
        """Escape a stuck interactive request via the GRE's own auto_respond().

        ``auto_respond()`` invokes the pending request's ``AutoRespond()`` on
        the MTGA side. Some request families reject that message entirely;
        others need a validated choice. Those use explicit handlers instead.
        Restricted to interactive
        (non-ActionsAvailable) requests; ActionsAvailable windows pass/play
        through their own paths.
        """
        if self._config.dry_run or self._gre_bridge is None:
            return False
        if is_sideboarding(game_state or {}):
            return False
        if not getattr(self._gre_bridge, "connected", False):
            return False
        breq = str((game_state or {}).get("_bridge_request_type") or "")
        bcls = str((game_state or {}).get("_bridge_request_class") or "")
        if not (breq or bcls):
            return False
        if "SelectN" in breq + bcls:
            from arenamcp.card_name_choice import is_card_name_request
            from arenamcp.decisions import build_pending_decision, is_zone_selection_request
            from arenamcp.request_tracker import decision_fingerprint, request_window

            try:
                pending = self._gre_bridge.get_pending_actions() or {}
            except Exception:
                return False
            if is_card_name_request(pending):
                return False  # Naming a card is strategic, never an arbitrary escape.
            if is_zone_selection_request(pending):
                # Arena rejects AutoResp on zone-selection SelectNReq with
                # FailureReason_UnexpectedMessage (bug_20261122_000617).
                return False
            attempted = getattr(self, "_blind_select_n_auto_responded", None)
            if attempted:
                live_decision = build_pending_decision(pending)
                if live_decision is not None:
                    key = (decision_fingerprint(live_decision), request_window(game_state))
                    if key in attempted:
                        return False  # Already tried AutoResp for this SelectN window.
        if any(
            kind in breq + bcls
            for kind in (
                "SelectTargets",
                "CastingTimeOption",
                "PayCosts",
                "NumericInput",
                "DeclareBlock",
                "DeclareAttack",
                "Search",
                "Distribution",
            )
        ) or (
            self._decision_type(game_state or {})
            in (
                "target_selection",
                "casting_time_options",
                "pay_costs",
                "numeric_input",
                "declare_blockers",
                "declare_attackers",
                "search",
                "distribution",
            )
        ):
            logger.info("Refusing unvalidated auto-response for %s", breq or bcls)
            return False
        # Don't auto_respond an ordinary priority window — those pass/play.
        if breq in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS or bcls in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS:
            return False
        # A MulliganReq accepts only a MulliganResp: AutoResp drew
        # GREMessageType_IllegalRequest (FailureReason_UnexpectedMessage) live
        # 2026-10-06 13:53:53. A truly stuck mulligan is kept instead.
        if breq in self._MULLIGAN_REQUESTS or bcls in self._MULLIGAN_REQUESTS:
            return self._escape_stuck_mulligan(game_state or {}, reason)
        if not self._escape_budget_left(game_state, breq or bcls):
            return False
        try:
            if self._progress_bridge(game_state).auto_respond():
                self._escape_count_this_turn += 1
                if any(k in (breq + bcls) for k in ("SelectTargets", "PayCosts", "CastingTimeOption")):
                    # Escaping a casting-flow window rolls back the cast.
                    self._note_cast_rollback(f"auto_respond escape on {breq or bcls}")
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    f"auto_respond escape on stuck {breq or bcls} ({reason})",
                )
                # Feed the strategic layer: a plan step we couldn't enact.
                if self._game_plan_mgr is not None:
                    with contextlib.suppress(Exception):
                        self._game_plan_mgr.note_stall(f"{breq or bcls} ({reason})")
                self._state = AutopilotState.IDLE
                return True
        except Exception as e:
            logger.debug(f"auto_respond escape failed: {e}")
        return False

    def _escape_budget_left(self, game_state: dict[str, Any] | None, label: str) -> bool:
        """Whether this turn still allows an escape.

        Window signatures change every gameStateId, so a cross-window loop
        presents a "new" window each cycle and the once-per-window guard never
        limits anything — observed live 2026-06-09 as an escape every ~3s,
        each one cancelling the user's own cast.
        """
        turn = int(((game_state or {}).get("turn") or {}).get("turn_number", 0) or 0)
        if turn != self._escape_budget_turn:
            self._escape_budget_turn = turn
            self._escape_count_this_turn = 0
        if self._escape_count_this_turn >= self._MAX_ESCAPES_PER_TURN:
            logger.warning(
                "auto_respond escape budget exhausted for turn %s — leaving %s for the user",
                turn,
                label,
            )
            return False
        return True

    _MULLIGAN_REQUESTS = frozenset({"Mulligan", "MulliganReq", "MulliganRequest"})

    def _escape_stuck_mulligan(self, game_state: dict[str, Any], reason: str) -> bool:
        """Keep a mulligan Arena keeps re-presenting after our own answers; never AutoResp it.

        2026-10-06 13:53:53 (match 3da54de9, game 2): the macOS bridge reports
        game_state_id 0, so every mulligan round had one window signature. The
        repeat counter (bumped on every state fetch) reached 12 while the GRE
        waited ~15s for the opponent's mulligan; the first trigger for our NEXT
        MulliganReq then "escaped" it with AutoResp, which the GRE answered
        with IllegalRequest (FailureReason_UnexpectedMessage).

        Stuck means the request tracker saw this exact request rejected
        (re-presented after our submissions). A fresh request, or one whose
        answer is still in flight, belongs to the planner.
        """
        tracker = getattr(self, "_request_tracker", None)
        if tracker is None:
            return False
        if getattr(tracker, "_in_flight", None) is not None:
            logger.info("Mulligan escape skipped: a submitted decision is still in flight (%s)", reason)
            return False
        from arenamcp.decisions import build_pending_decision
        from arenamcp.request_tracker import decision_fingerprint

        bridge = self._progress_bridge(game_state)
        try:
            decision = build_pending_decision(bridge.get_pending_actions() or {})
        except Exception as error:
            logger.debug("Mulligan escape: cannot read the live request: %s", error)
            return False
        if decision is None or decision.request_type != "Mulligan":
            return False
        fingerprint = decision_fingerprint(decision)
        if not tracker.may_escape(fingerprint):
            logger.info(
                "Mulligan escape skipped: request %s has %d rejected answer(s), so it is not stuck (%s)",
                decision.request_id,
                tracker.rejections(fingerprint),
                reason,
            )
            return False
        if not self._escape_budget_left(game_state, "Mulligan"):
            return False
        try:
            submitted = bridge.submit_mulligan(True)
        except Exception as error:
            logger.debug("Mulligan escape keep failed: %s", error)
            return False
        if not submitted:
            return False
        tracker.note_submitted(fingerprint)
        self._escape_count_this_turn += 1
        self._log_execution_path(ExecutionPath.GRE_AWARE, f"stuck Mulligan escape: Keep ({reason})")
        self._state = AutopilotState.IDLE
        return True

    def _maybe_escape_stuck_window(self, game_state: dict[str, Any]) -> bool:
        """If the same interactive window has repeated too many times, escape it.

        Handles the case where an interactive submit reports success to the
        bridge but the GRE silently rejects it (wrong id/type) and re-presents
        the same window — the per-action failure counter never trips because
        nothing "failed", so without this the harness re-fires forever (observed
        live as the 'Choose a color' SelectN loop submitting 19 times).
        """
        # Choice dialogs use observed semantic progress and real submissions.
        # Repeated polls or a long model call must never trigger a blind pick.
        if decision_semantics(self._progress_poll_from_state(game_state), game_state) is not None:
            return False
        sig = self._window_repeat_sig
        # Age gate: the repeat counter increments on every trigger ping and
        # several pings land per second for one window, so the count alone
        # said "stuck" within ~0.5s of a cast — the escape then fired BEFORE
        # the real handler got one attempt, and its AutoRespond consumed
        # MTGA's client-side request object while the GRE kept waiting. The
        # game froze on the targeting arrow until a human clicked (live
        # 2026-06-09: Ruthless Negotiation, Withering Torment). Only escape
        # windows that have been stuck for real wall-clock time.
        window_age = time.monotonic() - getattr(self, "_window_first_seen_at", 0.0)
        if (
            self._window_repeat_count >= self._AUTO_RESPOND_LOOP_THRESHOLD
            and window_age >= self._ESCAPE_MIN_WINDOW_AGE_S
            and sig is not None
            and sig != self._auto_respond_escaped_sig
        ) and self._try_auto_respond_escape(game_state, f"window repeated {self._window_repeat_count}x"):
            self._auto_respond_escaped_sig = sig
            self._window_repeat_count = 0
            return True
        return False

    def _try_submit_plan_advancing_play(self, game_state: dict[str, Any] | None) -> bool:
        """Submit a legal plan-advancing play instead of passing it away.

        Last-ditch guard used before the auto-pass fallback: on our own
        ActionsAvailable window, if the bridge offers a land drop or a castable
        spell that the plan wants, submit it by index rather than passing
        priority. This is what stops the autopilot from silently skipping a
        castable creature (e.g. Spellbook Vendor / Veteran Survivor) when the
        planner's chosen action failed to match and we'd otherwise auto-pass.

        Deliberately conservative: only fires for an unambiguous choice — the
        plan's wanted card, the sole legal land drop, or the sole legal cast.
        When several casts are legal and none matches the plan, it declines
        (returns False) and lets the caller pass, since blindly casting a random
        spell is worse than passing.
        """
        if self._config.dry_run or self._gre_bridge is None:
            return False
        if not getattr(self._gre_bridge, "connected", False):
            return False
        if game_state is None or not self._is_local_active_turn(game_state):
            return False
        breq = str(game_state.get("_bridge_request_type") or "")
        bcls = str(game_state.get("_bridge_request_class") or "")
        if not (breq in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS or bcls in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS):
            return False
        try:
            pending = self._gre_bridge.get_pending_actions()
        except Exception:
            return False
        if not pending or not pending.get("has_pending"):
            return False
        actions = pending.get("actions") or []

        def _norm(a: dict) -> str:
            return str(a.get("actionType", "")).replace("ActionType_", "").lower()

        from arenamcp.play_safety import find_source, unsafe_play_reason

        candidates = [
            (index, action)
            for index, action in enumerate(actions)
            if _norm(action) in ("play", "cast")
            and not unsafe_play_reason(game_state, find_source(game_state, action), _norm(action), action)
        ]
        if not candidates:
            return False

        chosen_idx: int | None = None
        # 1. Prefer the card the plan actually wanted.
        wanted = ""
        if self._current_plan and getattr(self._current_plan, "actions", None):
            first = self._current_plan.actions[0]
            if first.action_type in (ActionType.PLAY_LAND, ActionType.CAST_SPELL):
                wanted = _normalize_planner_card_name(first.card_name or "").lower()
        if wanted:
            for i, a in candidates:
                grp = a.get("grpId", 0)
                name = ""
                if grp:
                    try:
                        from arenamcp import server

                        name = (server.get_card_info(grp).get("name", "") or "").lower()
                    except Exception:
                        name = ""
                if name and (wanted == name or wanted in name or name in wanted):
                    chosen_idx = i
                    break
        # 2. Else an unambiguous sole land drop, then a sole cast.
        if chosen_idx is None:
            plays = [i for i, a in candidates if _norm(a) == "play"]
            casts = [i for i, a in candidates if _norm(a) == "cast"]
            if len(plays) == 1:
                chosen_idx = plays[0]
            elif len(casts) == 1:
                chosen_idx = casts[0]
        if chosen_idx is None:
            return False
        try:
            if self._progress_bridge(game_state).submit_action_by_index(
                chosen_idx, auto_pass=self._config.auto_pass_priority, expected=actions[chosen_idx]
            ):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    f"plan-advancing play submitted instead of auto-pass (idx={chosen_idx})",
                )
                return True
        except Exception as e:
            logger.debug(f"plan-advancing submit failed: {e}")
        return False

    @staticmethod
    def _combat_window_key(game_state: dict[str, Any] | None) -> tuple[Any, ...] | None:
        """(match, turn, step, decision type) for a declare-attackers/blockers window, else None."""
        if not isinstance(game_state, dict):
            return None
        dec_type = str((game_state.get("decision_context") or {}).get("type") or "")
        if dec_type not in ("declare_attackers", "declare_blockers"):
            return None
        turn = game_state.get("turn") or {}
        _, step = _canonical_turn(turn)
        return (game_state.get("match_id"), turn.get("turn_number"), step, dec_type)

    def _pause_for_manual(self, reason: str, game_state: dict[str, Any] | None = None) -> None:
        """Pause the autopilot and surface that manual input is required.

        Appends a short bridge-gap hint to the user-facing notification so
        the operator can tell *why* autopilot stopped: a known unhandled
        request type ("Bridge gap: SelectTargets") reads very differently
        from "bridge offline" or "no request pending". Without this hint
        the user just sees "MANUAL REQUIRED: Bridge couldn't handle X" and
        has no signal whether to file a bug, reconnect, or just wait.
        """
        # Never pass away a legal, plan-advancing play. Before the graceful
        # auto-pass below, if this is our own ActionsAvailable window and the
        # bridge offers an unambiguous land drop or castable spell the plan
        # wants, submit it instead of passing. This is what fixes the autopilot
        # silently skipping a castable creature when the planner's action failed
        # to match the bridge.
        if self._abort_event.is_set():
            self._state = AutopilotState.PAUSED
            return
        window = self._combat_window_key(game_state)
        if window is not None:
            # bug_20261008_172415: after "take this action manually" on a
            # declare-attackers window the user attacked by hand; the
            # backstop re-planned the same window 51 s later and the retry
            # hit "window closed before submission". The user owns it now.
            self._manual_window = window
        if not self._config.dry_run and self._try_submit_plan_advancing_play(game_state):
            self._state = AutopilotState.IDLE
            return

        # Graceful auto-pass: if we're stuck on a normal ActionsAvailable
        # priority window where passing is legal, advance the game by passing
        # instead of halting for manual input. This keeps a match moving when
        # the planner's chosen action can't be submitted (e.g. it wanted a
        # second land it doesn't have, or an aura with no legal target) —
        # passing priority is the correct fallback and prevents a dead-loop.
        # Non-ActionsAvailable interactive requests (Group/SelectN/Search/...)
        # are handled earlier by the safe-default net (passing them is illegal),
        # so we only auto-pass here when the bridge explicitly allows a pass.
        if (
            not self._config.dry_run
            and game_state is not None
            and self._gre_bridge is not None
            and getattr(self._gre_bridge, "connected", False)
            and bool(game_state.get("_bridge_can_pass"))
        ):
            breq = str(game_state.get("_bridge_request_type") or "")
            bcls = str(game_state.get("_bridge_request_class") or "")
            if breq in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS or bcls in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS:
                try:
                    if self._progress_bridge(game_state).submit_pass():
                        self._log_execution_path(
                            ExecutionPath.GRE_AWARE,
                            f"auto-pass to advance (could not act: {reason})",
                        )
                        self._state = AutopilotState.IDLE
                        return
                except Exception as e:
                    logger.debug(f"auto-pass fallback failed: {e}")

        # Final universal escape before surfacing manual-required: if there's a
        # pending interactive (non-ActionsAvailable) request we couldn't handle,
        # let the GRE auto-respond with a legal default so the match keeps
        # going. Optimality is secondary to staying hands-free.
        # Age-gated like _maybe_escape_stuck_window: this path fired ~5s into
        # a London-bottoming GroupRequest (live 2026-06-09 19:01) and
        # auto-responded the user's mulligan bottoming before the proper
        # group handler ran. A young window is not stuck — let the normal
        # handlers have it first.
        window_age = time.monotonic() - getattr(self, "_window_first_seen_at", 0.0)
        if (
            not self._config.dry_run
            and window_age >= self._ESCAPE_MIN_WINDOW_AGE_S
            and self._try_auto_respond_escape(game_state, f"manual-required fallback: {reason}")
        ):
            return

        # The plan could not be enacted here — tell the strategic layer so a
        # repeatedly-unexecutable plan gets reformed into a different line.
        if self._game_plan_mgr is not None:
            with contextlib.suppress(Exception):
                self._game_plan_mgr.note_stall(reason)

        self._state = AutopilotState.PAUSED
        # Stand down for THIS window: the user has been told to act. Without
        # this, the coaching loop's backstop re-forces decision_required
        # every ~2s, each cycle replanning (LLM call) and re-speaking the
        # same advice against a window only the user can resolve (live
        # 2026-06-09: dead SelectTargets window → TTS loop).
        if game_state is not None:
            self._given_up_semantics = decision_semantics(
                self._progress_poll_from_state(game_state), game_state
            )
            try:
                self._given_up_window_sig = self._priority_window_signature(game_state)
            except Exception:
                self._given_up_window_sig = None
        hint = self._format_bridge_gap_hint(game_state)
        details = ""
        if game_state:
            details = (
                f" pending={game_state.get('pending_decision')!r}"
                f" bridge={game_state.get('_bridge_request_type') or game_state.get('_bridge_request_class')!r}"
            )
        logger.warning("Autopilot manual required: %s%s", reason, details)
        suffix = f" [{hint}]" if hint else ""
        self._notify("AUTOPILOT", f"MANUAL REQUIRED: {reason}{suffix}")
        if game_state is not None:
            window = repr((self._given_up_window_sig, self._given_up_semantics)).encode("utf-8", "replace")
            self._report_oops(
                "stuck_manual", (reason, hashlib.sha1(window).hexdigest()[:16]), reason, game_state
            )

    def is_window_given_up(self, game_state: dict[str, Any]) -> bool:
        """True if MANUAL REQUIRED was already declared for the current window.

        The coaching loop uses this to stop re-forcing decision_required
        for a window the autopilot has handed to the user. Self-clears as
        soon as the window signature changes (user acted / game advanced).
        """
        semantic = getattr(self, "_given_up_semantics", None)
        if semantic is not None:
            current = decision_semantics(self._progress_poll_from_state(game_state), game_state)
            if current is not None:
                if semantic == current:
                    return True
                self._given_up_semantics = None
                self._given_up_window_sig = None
                return False
        sig = getattr(self, "_given_up_window_sig", None)
        if sig is None:
            return False
        try:
            return self._priority_window_signature(game_state) == sig
        except Exception:
            return False

    # The watchdog declares a planner attack this fresh instead of its own default (#67).
    _WATCHDOG_PLAN_MAX_AGE_S = 2.0
    _EVASION = ("flying", "menace")

    def note_advised_plan(self, plan: Any, game_state: dict[str, Any]) -> None:
        """Remember the planner's latest attack (the advice shown while autoplay stands by)."""
        try:
            action = next(
                (
                    a
                    for a in plan.actions or []
                    if a.action_type == ActionType.DECLARE_ATTACKERS and a.attacker_names
                ),
                None,
            )
        except Exception:
            return
        if action is not None:
            self._advised_attack = (
                time.monotonic(),
                game_state.get("match_id"),
                self._turn_number(game_state),
                action,
            )

    def _watchdog_attack(self, state: dict[str, Any], poll: dict[str, Any]) -> tuple[bool, str] | None:
        """The watchdog's attack: the planner's if it is fresh, else the solver's plus free evasive attackers.

        2026-10-19 11:14:39 (match 115944ce, #67): standing by after a
        (misread) manual play, the planner advised "Attack with Slickshot
        Show-Off, Slickshot Show-Off, and Emberheart Challenger" at .443; the
        watchdog's safe default at .554 declared the solver's attack,
        Emberheart alone, though the opponent had no untapped creature. A plan
        younger than _WATCHDOG_PLAN_MAX_AGE_S is declared as it stands (the
        bridge path checks it against the request); with no untapped potential
        blocker on their side, no flier or menace creature is held back.
        Returns None to fall back to the usual safe default.
        """
        from arenamcp.combat_targets import attack_candidates, recipient_key, recipient_label

        candidates = attack_candidates(state, poll) or []
        if any(
            isinstance(entry, dict) and (entry.get("selectedDamageRecipient") or entry.get("mustAttack"))
            for entry in candidates
        ):
            return None  # a selection in progress or a forced attacker: the usual default handles both
        noted = getattr(self, "_advised_attack", None)
        if noted is not None:
            at, match_id, turn, action = noted
            age = time.monotonic() - at
            if (
                age <= self._WATCHDOG_PLAN_MAX_AGE_S
                and turn == self._turn_number(state)
                and match_id == state.get("match_id")
            ):
                result = self._try_bridge_declare_attackers(dataclasses.replace(action))
                if result is not None and result.success:
                    names = list(
                        getattr(result.submitted_action, "attacker_names", None) or action.attacker_names
                    )
                    self._record_autopilot_decision(
                        state,
                        "watchdog",
                        action_type="safe_default",
                        summary="planner attack: " + ", ".join(names),
                    )
                    return True, "declared the planner's attack with " + ", ".join(names)
                # It may have reached Arena in part: the usual safe default
                # checks the request before it declares anything.
                logger.info("[WATCHDOG] the planner's attack (%.1fs old) could not be declared", age)
                return None

        from arenamcp.combat_keywords import has_combat_keyword
        from arenamcp.combat_strategy import combat_choice

        local = state.get("local_seat_id") or next(
            (p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")), None
        )
        battlefield = [card for card in state.get("battlefield") or [] if isinstance(card, dict)]
        if local is None or any(
            (card.get("controller_seat_id") or card.get("owner_seat_id")) not in (None, local)
            and "creature" in str(card.get("type_line") or "").lower()
            and not card.get("is_tapped")
            for card in battlefield
        ):
            return None
        cards = {int(card.get("instance_id") or 0): card for card in battlefield}
        choice = combat_choice(state)
        assignments = dict(choice.assignments) if choice is not None else {}
        for entry in candidates:
            identity = int(entry.get("attackerInstanceId") or 0) if isinstance(entry, dict) else 0
            card = cards.get(identity)
            if not card or identity in assignments:
                continue
            text = str(card.get("oracle_text") or "").lower()
            if not (any(has_combat_keyword(card, kw) for kw in self._EVASION) or "can't be blocked" in text):
                continue
            legal = [r for r in entry.get("legalDamageRecipients") or [] if isinstance(r, dict)]
            try:
                player = next((r for r in legal if recipient_key(r)[0] == "player"), None)
            except ValueError:
                player = None
            if player is not None:
                assignments[identity] = player
        if choice is not None and len(assignments) == len(choice.assignments):
            return None  # the solver already sends every free evasive attacker
        if not assignments:
            return None
        names, identities, targets = [], [], {}
        for identity, recipient in assignments.items():
            name = f"{(cards.get(identity) or {}).get('name') or 'Creature'} [id:{identity}]"
            names.append(name)
            identities.append(identity)
            targets[name] = recipient_label(recipient, state)
        action = GameAction(
            action_type=ActionType.DECLARE_ATTACKERS,
            attacker_names=names,
            attacker_instance_ids=identities,
            attacker_targets=targets,
            reasoning="Safe default: the solver's attack; no evasive attacker held back from an empty board",
        )
        result = self._try_bridge_declare_attackers(action)
        if result is None or not result.success:
            return None
        declared = list(getattr(result.submitted_action, "attacker_names", None) or names)
        logger.info("Safe-default attacks (no untapped blockers): %s", ", ".join(declared))
        self._record_autopilot_decision(
            state, "watchdog", action_type="safe_default", summary="attack: " + ", ".join(declared)
        )
        return True, "attacked with " + ", ".join(declared)

    def _typed_request_key(self, decision: Any, fp: Any, game_state: dict[str, Any]) -> tuple:
        """The live request's identity: its content plus Arena's (gameStateId, msgId) when known."""
        request_id = tuple(getattr(decision, "request_id", (0, 0)) or (0, 0))
        return (fp, request_id) if any(request_id) else (fp, self._turn_number(game_state))

    def _hand_typed_request_to_user(
        self, decision: Any, fp: Any, game_state: dict[str, Any], poll: dict[str, Any] | None = None
    ) -> None:
        """Remember the request MANUAL REQUIRED is about to be declared for, and the model's pick.

        The pick is kept only when the target gate refused it as ambiguous
        (unknown polarity, not unsafe): with Arena's clock nearly out it beats
        a timeout (watchdog_safe_default).
        """
        from arenamcp.decision_watchdog import request_key

        pick: list[str] = []
        trace_fn = getattr(getattr(self, "_planner", None), "get_last_decision_trace", None)
        if decision.request_type == "SelectTargets" and callable(trace_fn):
            try:
                pick = [str(oid) for oid in (trace_fn() or {}).get("ambiguous_target_pick") or []]
            except Exception:
                pick = []
        self._typed_handoff = (self._typed_request_key(decision, fp, game_state), pick)
        identified = bool(poll) and bool(poll.get("game_state_id") or poll.get("msg_id"))
        self._typed_handoff_live_key = request_key(poll) if identified else None

    def _typed_request_handed_to_user(self, decision: Any, fp: Any, game_state: dict[str, Any]) -> bool:
        handoff = getattr(self, "_typed_handoff", None)
        if handoff is None:
            return False
        if handoff[0] == self._typed_request_key(decision, fp, game_state):
            return True
        self._typed_handoff = None
        self._typed_handoff_live_key = None
        return False

    def request_handed_to_user(self, resp: dict[str, Any] | None) -> bool:
        """True while the bridge's live request is one MANUAL REQUIRED was declared for.

        Keyed by Arena's request identity, not the board: the coaching loop's
        board-based is_window_given_up missed the 2026-10-18 20:49:09 stand-down
        and re-forced the window 0.2 s later.
        """
        from arenamcp.decision_watchdog import request_key

        live_key = getattr(self, "_typed_handoff_live_key", None)
        return live_key is not None and request_key(resp) == live_key

    def _handed_off_model_pick(self, decision: Any, state: dict[str, Any]) -> list[str]:
        """The model's refused-as-ambiguous pick for this exact live request, if any."""
        from arenamcp.decisions import expand_target_selection
        from arenamcp.request_tracker import decision_fingerprint

        handoff = getattr(self, "_typed_handoff", None)
        if not handoff or not handoff[1]:
            return []
        if handoff[0] != self._typed_request_key(decision, decision_fingerprint(decision), state):
            return []
        pick = list(handoff[1])
        return pick if expand_target_selection(decision, pick) else []

    def watchdog_safe_default(self, game_state: dict[str, Any], reason: str = "") -> tuple[bool, str]:
        """Answer the live request with a safe legal default (decision watchdog).

        Called when a request has gone unanswered too long or Arena's clock
        is nearly out (arenamcp.decision_watchdog). Never races a plan in
        progress: returns ``(False, "autopilot busy")`` when the engine lock
        is held. Defaults, by request: priority — the unambiguous
        plan-advancing play, else pass; Search — the offered cards
        (``search_safe_default``), never a timeout; Mulligan — keep;
        everything else — the existing typed safe-default net (solver-checked
        blocks/attacks, controller-aware targets, group/select defaults,
        AutoRespond as the last resort). Returns ``(submitted, detail)``.
        """
        if self._config.dry_run:
            return False, "dry run"
        if self._abort_event.is_set():
            return False, "autoplay was stopped"
        if self._gre_bridge is None or not (self._gre_bridge.connected or self._gre_bridge.connect()):
            return False, "bridge offline"
        if not self._acquire_lock(blocking=False):
            return False, "autopilot busy"
        try:
            poll = self._gre_bridge.get_pending_actions() or {}
            if not poll.get("has_pending"):
                return False, "no request pending"
            state = dict(game_state or {})
            enrich_snapshot_from_pending_response(state, poll, bridge_connected=True)
            self._progress_game_state = state
            rtype = str(poll.get("request_type") or "")
            rclass = str(poll.get("request_class") or "")
            label = rtype or rclass
            logger.warning("[WATCHDOG] safe default for %s (%s)", label, reason or "unanswered")
            bridge = self._progress_bridge(state, poll=poll)
            if rtype in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS or rclass in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS:
                if self._try_submit_plan_advancing_play(state):
                    return True, "made the plan's unambiguous play"
                if poll.get("can_pass") and bridge.submit_pass():
                    self._log_execution_path(ExecutionPath.GRE_AWARE, "watchdog: passed priority")
                    return True, "passed priority"
                return False, "priority window cannot be passed"
            if "DeclareAttack" in rtype + rclass:
                declared = self._watchdog_attack(state, poll)
                if declared is not None:
                    return declared
            from arenamcp.decisions import (
                build_pending_decision,
                search_from_groups_safe_default,
                search_safe_default,
                submit_option,
            )
            from arenamcp.request_tracker import decision_fingerprint, request_window

            decision = build_pending_decision(poll)
            if decision is not None and decision.request_type in ("Search", "SearchFromGroups"):
                if decision.request_type == "SearchFromGroups":
                    chosen = search_from_groups_safe_default(decision, state)
                else:
                    chosen = search_safe_default(decision)
                if chosen is not None and submit_option(bridge, decision, chosen):
                    names = [decision.find(option_id).label for option_id in chosen]
                    self._request_tracker.note_submitted(
                        decision_fingerprint(decision), request_window(state)
                    )
                    self._log_execution_path(ExecutionPath.GRE_AWARE, f"watchdog: search -> {names}")
                    return True, ("chose " + ", ".join(names)) if names else "found nothing"
                return False, "search selection was not accepted"
            if decision is not None and decision.request_type == "Mulligan" and decision.find("mull:keep"):
                if submit_option(bridge, decision, ["mull:keep"]):
                    return True, "kept the hand"
                return False, "keep was not accepted"
            submitted = self._try_interactive_safe_default(state, "watchdog")
            if submitted:
                return True, "submitted the safe default"
            return False, "no safe default for this request"
        except Exception as error:
            logger.warning("[WATCHDOG] safe default failed: %s", error, exc_info=True)
            return False, f"error: {error}"
        finally:
            self._release_lock()

    def _format_bridge_gap_hint(self, game_state: dict[str, Any] | None) -> str:
        """Build a short user-facing explanation of why the bridge couldn't act.

        Possible shapes:
          - "Bridge gap: SelectTargetsRequest" — bridge has a pending request
            but no handler for that type yet.
          - "Bridge offline"                   — bridge isn't connected.
          - "No bridge request pending"        — bridge connected but quiet.
          - ""                                 — no game_state available.
        """
        if not game_state:
            return ""

        connected = game_state.get("_bridge_connected")
        if connected is None:
            connected = getattr(getattr(self, "_gre_bridge", None), "connected", None)
        if connected is False:
            from arenamcp.platform_integration import bridge_offline_hint

            return f"Bridge offline. {bridge_offline_hint()}"

        req = game_state.get("_bridge_request_type") or game_state.get("_bridge_request_class")
        if not req:
            pending = game_state.get("pending_decision")
            if pending:
                return f"No bridge request pending (pending_decision={pending!r})"
            return "No bridge request pending"

        decision_type = ""
        ctx = game_state.get("decision_context") or {}
        if isinstance(ctx, dict):
            decision_type = str(ctx.get("type") or "")
        if decision_type:
            return f"Bridge gap: {req} (type={decision_type})"
        return f"Bridge gap: {req}"

    def _manual_required_bridge_result(
        self,
        action: GameAction,
        game_state: dict[str, Any],
        reason_tag: str,
        message: str,
    ) -> ClickResult:
        """Report a bridge miss, pause autopilot, and return a failed result."""
        self._report_fallback_bug(action, game_state, reason_tag)
        self._pause_for_manual(message, game_state)
        return ClickResult(False, 0, 0, action.card_name or action.action_type.value, "manual required")

    def _run_bridge_action(self, action: GameAction, game_state: dict[str, Any]) -> bool:
        """Execute a bridge action, or no-op it in dry-run mode."""
        if self._config.dry_run:
            logger.info("[DRY RUN] bridge-only action: %s", action)
            return True
        result = self._execute_action(action, game_state)
        if result.success and not any(
            tag in (result.error or "") for tag in ("no-op", "stale-skip", "intermission")
        ):
            self._announce_submitted_action(result.submitted_action or action, game_state)
        return result.success

    def _is_planner_action_stale_vs_bridge(
        self,
        action: GameAction,
        game_state: dict[str, Any],
    ) -> bool:
        """Detect "planner picked an action the bridge no longer offers".

        Known stale-state shapes:

        0. **Bridge has no pending request at all** — the priority window
           closed between plan-generation and submission. Any planner action
           would just produce ``bridge_submit_failed``; treat as stale so we
           re-plan cleanly instead of filing a noise bug report. Cluster:
           issues #191 #194 (post-resolution race) and the duplicates #192
           #193 (match-boundary takeover).
        1. ``play_land`` / ``cast_spell`` against an ActionsAvailable request
           that has no matching Play/Cast entries — planner saw stale
           ``legal_actions`` (e.g. user already used their land drop). Cluster
           that produced this code path: issues #136 #137 #139 #140.
        2. ``play_land`` / ``cast_spell`` against a non-ActionsAvailable
           request type entirely (SelectN, Search, SelectTargets, PayCosts,
           CastingTimeOption, etc.). A new decision window opened between
           plan-generation and submission; the plan's first step is no
           longer applicable until that window resolves. Cluster: SelectN
           bridge gap from #189 and the rest of the v2.3.0 SelectN reports.
        3. ``declare_attackers`` / ``declare_blockers`` against a non-combat
           request class — rules_engine synthesizes "Declare Attackers: ..."
           into legal_actions during main phase, but the actual GRE pending is
           still ActionsAvailable / SelectN / etc. (window changes during the
           planner's LLM call). Surfacing manual-required is misleading
           because the user can't act on a step that hasn't started yet.
        4. ``select_n`` / ``select_target`` / ``search_library`` /
           ``select_counters`` against a non-selection bridge request. These
           need SelectN / SelectTargets / Search / Group request types.

        For everything else we return False so the normal
        ``bridge_submit_failed`` path still files a bug — those are real
        bridge issues worth investigating.
        """
        bridge_type = str(game_state.get("_bridge_request_type") or "")
        bridge_class = str(game_state.get("_bridge_request_class") or "")

        # Shape 0: bridge connected but no pending request at all. Any submit
        # would hit "no pending window" — the priority window closed. Skip
        # rather than file a bridge_submit_failed bug. Excluded action types:
        # ones that legitimately submit while no GRE request is pending (none
        # currently — every submit path needs a target request).
        if not bridge_type and not bridge_class:
            return True

        if action.action_type in (
            ActionType.PLAY_LAND,
            ActionType.CAST_SPELL,
            # Shape 2a (2026-07-29): ACTIVATE_ABILITY — same shape: planner
            # picked an ability activation but the bridge has a different
            # request type pending (SelectTargets / Search / PayCosts / etc.).
            # In the July 2-6 cluster (#392 Mutagen, #407 Utter Insignificance)
            # the planner kept picking activate_ability against stale game
            # state that was no longer offering that ability. Treat as stale
            # so the system re-plans cleanly instead of filing a
            # bridge_submit_failed noise bug.
            ActionType.ACTIVATE_ABILITY,
        ):
            # Shape 2: bridge has a different request type pending entirely.
            is_actions_available = (
                bridge_type in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS
                or bridge_class in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS
            )
            if not is_actions_available:
                return True

            # Shape 1: bridge IS ActionsAvailable but doesn't offer the
            # specific Play/Cast the planner picked.
            # ACTIVATE_ABILITY skips Shape 1 — the bridge doesn't enumerate
            # activations as top-level actionType entries in ActionsAvailable
            # (they're card-contextual). Let the normal execute path decide.
            if action.action_type in (ActionType.PLAY_LAND, ActionType.CAST_SPELL):
                bridge_actions = game_state.get("_bridge_actions") or []
                if not bridge_actions:
                    return False
                target_type = "Play" if action.action_type == ActionType.PLAY_LAND else "Cast"
                for ba in bridge_actions:
                    ba_type = ba.get("actionType") or ""
                    if ba_type == target_type or ba_type == f"ActionType_{target_type}":
                        return False
                return True

        if action.action_type in (ActionType.DECLARE_ATTACKERS, ActionType.DECLARE_BLOCKERS):
            expected = (
                "DeclareAttacker" if action.action_type == ActionType.DECLARE_ATTACKERS else "DeclareBlockers"
            )
            if expected in bridge_class or expected in bridge_type:
                return False
            # Bridge doesn't have the combat request the planner targeted —
            # planner's legal_actions snapshot was stale.
            return True

        # Shape #4: selection-family — SelectN / SelectTargets / Search /
        # Group / SelectReplacement etc. all expect a "selection-class"
        # bridge request to be pending. If the bridge has a different
        # request, it's stale — the planner saw a decision that's already
        # been resolved or hasn't started.
        if action.action_type in (
            ActionType.SELECT_N,
            ActionType.SELECT_TARGET,
            ActionType.SEARCH_LIBRARY,
            ActionType.SELECT_COUNTERS,
            ActionType.SELECT_REPLACEMENT,
        ):
            looks_compatible = any(
                kw in bridge_class or kw in bridge_type
                for kw in ("SelectN", "SelectTarget", "Search", "Group", "SelectReplacement")
            )
            if looks_compatible:
                return False
            # No matching bridge request — race or already-resolved.
            return True

        # Shape 6: an X / number answer when the pending request no longer
        # asks for one. 2026-09-24: a second trigger re-planned Green Sun's
        # Zenith's X from stale log state after Arena had moved to the library
        # search; the failed submit_x went MANUAL REQUIRED and marked the
        # search window given up, so the autopilot never searched.
        if action.action_type == ActionType.NUMERIC_INPUT:
            return not any(
                kw in bridge_class or kw in bridge_type for kw in ("NumericInput", "CastingTimeOption")
            )
        if action.action_type == ActionType.CASTING_OPTIONS:
            return "CastingTimeOption" not in bridge_class and "CastingTimeOption" not in bridge_type

        # Shape 7: an answer only one request family takes (its bridge
        # handler submits nothing else) while another request is pending.
        # 2026-10-18 18:18:26: assign_damage planned for AssignDamage reached
        # the commander's return-to-command-zone OptionalAction and went
        # MANUAL REQUIRED as a "Bridge gap: OptionalAction".
        families = _REQUEST_SCOPED_ACTIONS.get(action.action_type)
        if families is not None:
            return not any(kw in bridge_class or kw in bridge_type for kw in families)

        # Shape 5: pass/resolve against a non-passable window. SubmitPass
        # only exists on ActionsAvailableRequest — if the window changed to
        # PayCosts / CastingTimeOption / a selection request between plan
        # and submit (a cast started resolving, or the user acted manually),
        # "Cannot pass on current interaction" is guaranteed. Stale: the
        # next plan cycle sees the new window. Cluster: bug_20260610_121152
        # (planned pass landed on PayCostsReq while the user manually cast
        # Sapling Nursery).
        if action.action_type in (ActionType.PASS_PRIORITY, ActionType.RESOLVE):
            is_actions_available = (
                bridge_type in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS
                or bridge_class in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS
            )
            if not is_actions_available:
                return True

        return False

    def _is_critical_decision_state(
        self,
        game_state: dict[str, Any],
        action: GameAction | None = None,
    ) -> bool:
        """Whether the current state should never fall back to auto_respond."""
        if self._decision_type(game_state) in self._CRITICAL_DECISION_TYPES:
            return True

        return bool(
            action
            and action.action_type
            in {
                ActionType.DECLARE_ATTACKERS,
                ActionType.DECLARE_BLOCKERS,
                ActionType.MODAL_CHOICE,
                ActionType.SELECT_TARGET,
                ActionType.SELECT_N,
                ActionType.PAY_COSTS,
                ActionType.SEARCH_LIBRARY,
                ActionType.DISTRIBUTE,
                ActionType.NUMERIC_INPUT,
                ActionType.CHOOSE_STARTING_PLAYER,
                ActionType.SELECT_REPLACEMENT,
                ActionType.SELECT_COUNTERS,
                ActionType.CASTING_OPTIONS,
                ActionType.ORDER_TRIGGERS,
                ActionType.ASSIGN_DAMAGE,
                ActionType.ORDER_COMBAT_DAMAGE,
            }
        )

    def _should_allow_auto_respond(
        self,
        game_state: dict[str, Any],
        action: GameAction | None = None,
    ) -> bool:
        """Return True when auto_respond is a safe fallback."""
        if self._is_critical_decision_state(game_state, action):
            return False
        return self._decision_type(game_state) == "optional_action"

    def _get_game_state(self) -> dict[str, Any]:
        """Fetch a fresh game state and enrich it with live bridge metadata."""
        state = self._game_state_fn() or {}
        if not isinstance(state, dict):
            state = {}

        state.setdefault("_bridge_connected", False)
        state.setdefault("_bridge_game_state_id", int(state.get("_bridge_game_state_id", 0) or 0))
        state.setdefault("game_engine_busy", False)
        state.setdefault("engine_busy", {})

        bridge_connected = self._gre_bridge.connected or self._gre_bridge.connect()
        if bridge_connected:
            pending = self._gre_bridge.get_pending_actions()
            enrich_snapshot_from_pending_response(
                state,
                pending,
                bridge_connected=self._gre_bridge.connected,
            )
            has_pending = bool(pending and pending.get("has_pending"))
            state["_bridge_has_pending"] = has_pending
        else:
            state["_bridge_has_pending"] = False

        self._refresh_blocked_action_window(state)
        return state

    def _log_execution_path(self, path: str, action_desc: str) -> None:
        """Log which execution path was used for an action."""
        logger.info(f"[{path}] {action_desc}{self._decision_suffix()}")
        self._path_stats[path] = self._path_stats.get(path, 0) + 1

    def _decision_suffix(self) -> str:
        """The decision behind a submission: its fallback and request timings (#231).

        A land play or a pass after a stalled model call looks identical to a
        deliberate one in the log; this names the fallback and how long the
        decision took, so a masked delay is visible where it was submitted.
        """
        # Engines built without __init__ (test doubles) have no trace yet; the
        # suffix is log decoration and must never break a submission.
        trace = getattr(self, "_last_decision_trace", None) or {}
        parts: list[str] = []
        fallback = getattr(self, "last_plan_fallback_reason", "")
        if fallback:
            parts.append(f"fallback={fallback}")
        if trace.get("elapsed_ms") is not None:
            parts.append(f"decision={trace['elapsed_ms']}ms")
            parts.append(f"requests={len(trace.get('requests') or [])}")
            if trace.get("cancelled"):
                parts.append(f"cancelled={trace['cancelled']}")
        return f" ({', '.join(parts)})" if parts else ""

    def _plan_with_trace(self, *args: Any, **kwargs: Any) -> ActionPlan:
        """Plan one decision and record the LLM requests that made it up (#231)."""
        trace = llm_trace.start()
        try:
            plan = self._planner.plan_actions(*args, **kwargs)
        finally:
            llm_trace.finish(trace)
        summary = trace.summary()
        self._last_decision_trace = summary
        if summary["requests"]:
            logger.info(
                "[AUTOPILOT] Decision trace: %s fallback=%r actions=%d",
                llm_trace.describe(summary),
                getattr(plan, "fallback_reason", "") or "",
                len(getattr(plan, "actions", None) or []),
            )
        return plan

    @staticmethod
    def _progress_poll_from_state(state: dict[str, Any]) -> dict[str, Any]:
        context = state.get("decision_context") or {}
        return {
            "has_pending": bool(
                state.get("pending_decision")
                or state.get("_bridge_has_pending")
                or state.get("_bridge_request_type")
                or state.get("_bridge_request_class")
            ),
            "request_type": state.get("_bridge_request_type")
            or state.get("_bridge_request_class")
            or context.get("type"),
            "decision_context": context,
        }

    def _observe_decision_progress(self, poll: dict, game_state: dict) -> bool:
        self._progress_last_poll = poll
        guard = self._progress_guard
        proof = guard.observe(poll, game_state)
        if proof:
            reason = (
                f"The same {decision_kind(poll)} choice did not advance after "
                f"{proof['attempts']} submissions over {proof['elapsed_s']:.0f}s."
            )
            # Stop new inputs but retain the committed plan until the callback
            # has copied the evidence. The callback owns local capture/cleanup.
            self.on_abort()
            self._state = AutopilotState.PAUSED
            self._notify("AUTOPILOT", f"Autoplay paused: {reason} Recording this issue for manual recovery.")
            # Before the capture below, which turns autoplay off.
            self._report_oops("stuck_loop", proof.get("signature") or reason, reason, game_state)
            callback = getattr(self, "_stuck_report_fn", None)
            if callable(callback):
                try:
                    callback(reason, {"semantic_progress": proof})
                except Exception:
                    logger.exception("Automatic stuck-decision capture failed")
            self._state = AutopilotState.PAUSED
            return True
        return guard.blocked

    def _progress_bridge(self, game_state: dict | None = None, *, poll: dict | None = None) -> ProgressBridge:
        if game_state is not None:
            self._progress_game_state = game_state
        state = getattr(self, "_progress_game_state", {})

        def before_submit(observed, command, args, kwargs):
            if self._abort_event.is_set():
                return False
            if self._config.dry_run:
                return False
            if observed is None:
                observed = poll or state.get("_bridge_last_poll") or state.get("_bridge_trigger")
            if observed is None:
                state_poll = self._progress_poll_from_state(state)
                last = self._progress_last_poll
                observed = last if last and decision_kind(last) == decision_kind(state_poll) else state_poll
            if self._observe_decision_progress(observed, state):
                return False
            self._progress_guard.note_attempt(command, {"args": args, "kwargs": kwargs})
            return True

        def after_submit(observed, command, args, kwargs, result):
            if command == "submit_targets" and result and args:
                self._note_oops_targets(state, observed or poll, args[0])

        return ProgressBridge(self._gre_bridge, before_submit, poll=poll, after_submit=after_submit)

    def on_spacebar(self) -> None:
        """Handle spacebar press (confirm current action/plan)."""
        logger.info("Autopilot: spacebar pressed (confirm)")
        self._confirm_event.set()

    def on_escape(self) -> None:
        """Handle escape press (skip current action)."""
        logger.info("Autopilot: escape pressed (skip)")
        self._skip_event.set()

    def on_abort(self) -> None:
        """Handle abort (double-escape or F11 toggle off)."""
        logger.info("Autopilot: abort requested")
        self._abort_event.set()
        self._confirm_event.set()  # Unblock any waiting
        self._skip_event.set()

    def force_stop(self) -> None:
        """Panic button: abort in-flight work and drop all queued intent.

        Wired to the UI's Force Stop control for autopilot spirals
        (repeated cast/target loops). The caller also disables autopilot;
        this clears engine-side momentum — current plan, the planner's
        locked turn memo/intent, and the per-request submission FSM — so
        nothing resumes or re-locks the same doomed plan when autopilot
        is re-enabled.
        """
        logger.warning("Autopilot FORCE STOP requested")
        self._abort_event.set()
        self._confirm_event.set()
        self._skip_event.set()
        self._current_plan = None
        self._given_up_semantics = None
        self._given_up_window_sig = None
        self._blocked_action_keys.clear()
        self._persistent_failure_counts.clear()
        self._blocked_action_window_sig = None
        self._blocked_action_match_key = None
        self._state = AutopilotState.IDLE
        if hasattr(self, "_progress_guard"):
            self._progress_guard.reset()
        with contextlib.suppress(Exception):
            self._request_tracker.reset()
        if hasattr(self, "_blind_select_n_auto_responded"):
            self._blind_select_n_auto_responded.clear()
        planner = getattr(self, "_planner", None)
        if planner is not None:
            planner._turn_memo = None
            planner._turn_intent = None

    def _clear_events(self) -> None:
        """Clear all confirmation events."""
        self._confirm_event.clear()
        self._skip_event.clear()
        self._abort_event.clear()

    def _acquire_lock(self, blocking: bool = True, timeout: float = -1) -> bool:
        """Acquire self._lock and record owner thread on success."""
        acquired = self._lock.acquire(blocking=blocking, timeout=timeout)
        if acquired:
            self._lock_owner_thread_id = threading.get_ident()
        return acquired

    def _release_lock(self) -> None:
        """Release self._lock and clear owner thread.

        Safe to call when the lock isn't held by the current thread
        (e.g. after a force-release recovery).
        """
        self._lock_owner_thread_id = None
        with contextlib.suppress(RuntimeError):
            self._lock.release()

    def _wait_for_cancel(self, timeout: float | None = None) -> str:
        """Countdown timer that auto-executes unless user cancels.

        The autopilot previews its plan, then auto-executes after a brief
        countdown. Pressing F1 or F4 during the countdown cancels execution.

        Args:
            timeout: Seconds to wait. Defaults to config.auto_execute_delay.

        Returns:
            "execute" if countdown expires (no user input),
            "cancel" if user presses F1 or F4,
            "abort" if abort event is set.
        """
        if timeout is None:
            timeout = self._config.auto_execute_delay

        self._confirm_event.clear()
        self._skip_event.clear()

        remaining = timeout
        while remaining > 0:
            if self._abort_event.is_set():
                return "abort"
            # F1 (confirm_event) or F4 (skip_event) = cancel
            if self._confirm_event.wait(timeout=0.05):
                logger.info("User cancelled auto-execute (F1)")
                return "cancel"
            if self._skip_event.is_set():
                logger.info("User cancelled auto-execute (F4)")
                return "cancel"
            remaining -= 0.05

        # Timeout expired with no user input → auto-execute
        return "execute"

    def _wait_for_confirmation(self, timeout: float = 60.0) -> str:
        """Legacy: wait for explicit user confirmation.

        Only used when confirm_plan or confirm_each_action is True.

        Returns:
            "confirm" if F1, "skip" if F4, "abort" if abort.
        """
        self._confirm_event.clear()
        self._skip_event.clear()

        while True:
            if self._abort_event.is_set():
                return "abort"
            if self._confirm_event.wait(timeout=0.1):
                return "confirm"
            if self._skip_event.is_set():
                return "skip"
            timeout -= 0.1
            if timeout <= 0:
                return "skip"

    def refresh_automation_readiness(self, game_state: dict) -> bool:
        """Resume only our temporary readiness pause, never a user/manual stop."""
        from arenamcp.bridge_readiness import automation_blocker, incomplete_hand_blocker

        if not getattr(self, "_automation_wait_reason", None) or self._abort_event.is_set():
            return False
        if automation_blocker(self._gre_bridge):
            return False
        if (
            game_state.get("match_id")
            and not game_state.get("match_ended")
            and incomplete_hand_blocker(game_state)
        ):
            return False
        if self._state != AutopilotState.PAUSED:
            return False
        self._state = AutopilotState.IDLE
        self._automation_wait_reason = None
        return True

    def _wait_for_sideboard(self, game_state: dict) -> bool:
        if not is_sideboarding(game_state):
            self._sideboard_waiting = False
            return False
        self._current_plan = None
        self._state = AutopilotState.IDLE
        if not getattr(self, "_sideboard_waiting", False):
            self._notify("AUTOPILOT", SIDEBOARD_WAIT_MESSAGE)
        self._sideboard_waiting = True
        return True

    def _bridge_decision_available(self, game_state: dict, trigger: str) -> bool:
        if arbitrate(game_state, bridge_connected=True) is not None:
            return True
        # Unity's main thread can lag behind the log. Give the bridge its usual
        # catch-up window before treating this trigger as idle.
        poll = self._poll_bridge_for_pending(self._BRIDGE_CATCH_UP_WAIT_S)
        if not (poll and poll.get("has_pending")):
            return False
        enrich_snapshot_from_pending_response(game_state, poll, bridge_connected=self._gre_bridge.connected)
        if game_state.get("match_ended"):
            return False
        game_state["_bridge_has_pending"] = True
        logger.info("Autopilot: bridge caught up on retry — proceeding with trigger '%s'", trigger)
        return True

    def process_trigger(
        self,
        game_state: dict[str, Any],
        trigger: str,
    ) -> bool:
        """Main entry point from the coaching loop.

        Processes a game state trigger through the full autopilot pipeline:
        1. PLANNING: Generate action plan via LLM
        2. PREVIEWING: Display plan, wait for confirmation
        3. EXECUTING: Execute each action with per-action confirmation
        4. VERIFYING: Verify state changes after each action

        Args:
            game_state: Current game state dict.
            trigger: Trigger name (e.g., "new_turn", "combat_attackers").

        Returns:
            True if handled or deferred; False if coaching may take over.
        """
        if not self._acquire_lock(blocking=False):
            logger.info("Autopilot: deferring %s while another trigger is in progress", trigger)
            return True

        try:
            from arenamcp.log_utils import expected_arena_account_mismatch

            mismatch = expected_arena_account_mismatch()
        except Exception:
            mismatch = None
        if mismatch:
            now = time.monotonic()
            if now - getattr(self, "_last_account_mismatch_log", 0.0) >= 15.0:
                self._last_account_mismatch_log = now
                logger.warning("Autopilot blocked (%s): %s", trigger, mismatch)
                with contextlib.suppress(Exception):
                    self._notify("AUTOPILOT", mismatch)
            self._release_lock()
            return True

        try:
            self._progress_game_state = game_state
            self._last_plan_advice = None
            if self._abort_event.is_set():
                self._state = AutopilotState.IDLE
                return False
            if self._wait_for_sideboard(game_state):
                return True
            if not self._config.dry_run:
                from arenamcp.bridge_readiness import automation_blocker, incomplete_hand_blocker

                blocked = automation_blocker(self._gre_bridge)
                if not blocked and incomplete_hand_blocker(game_state):
                    # An opponent spell can wake us when Arena needs no input.
                    # A partial hand only merits a warning if a decision is waiting.
                    if game_state.get("match_ended") or not self._bridge_decision_available(
                        game_state, trigger
                    ):
                        self._state = AutopilotState.IDLE
                        self._current_plan = None
                        self._automation_wait_reason = None
                        return True
                    blocked = incomplete_hand_blocker(game_state)
                if blocked:
                    self._state = AutopilotState.PAUSED
                    self._current_plan = None
                    if getattr(self, "_automation_wait_reason", None) != blocked:
                        self._automation_wait_reason = blocked
                        self._notify("AUTOPILOT", blocked)
                        if getattr(self, "_ui_turn_plan_fn", None):
                            self._notify_turn_plan(None)
                    return True  # handled by waiting: do not start another automatic plan
            self._automation_wait_reason = None
            generation = getattr(self._gre_bridge, "connection_generation", None)
            previous_generation = getattr(self, "_planning_bridge_generation", None)
            if previous_generation is not None and generation != previous_generation:
                self._current_plan = None
                self._given_up_semantics = self._given_up_window_sig = None
                self._bridge_preloaded_actions = None
                self._planner._turn_memo = self._planner._turn_intent = None
                for tracker_name in ("_progress_guard", "_request_tracker"):
                    tracker = getattr(self, tracker_name, None)
                    if tracker is not None:
                        tracker.reset()
            self._planning_bridge_generation = generation
            if game_state.get("game_engine_busy") and not bridge_shows_pending(game_state):
                logger.info("Autopilot: engine busy; waiting without starting another plan")
                self._state = AutopilotState.IDLE
                return True

            turn_num = int((game_state.get("turn") or {}).get("turn_number", 0) or 0)
            # A later game of the same match restarts the turn count; another
            # match is a new game whatever its turn (game_number can still be
            # unset early in a game, so it is not compared).
            match_id = game_state.get("match_id")
            last_match = getattr(self, "_max_seen_turn_match", None)
            new_game = bool(match_id and last_match and match_id != last_match)
            if (turn_num and turn_num < self._max_seen_turn) or new_game:
                # Turn counter went backwards (or the match changed) → new
                # game. Drop per-game livelock memories, and start counting
                # turns again from this one. 2026-10-19 (match 115944ce): the
                # previous game ended on turn 9 and the high-water mark stayed
                # 9, so every trigger of turns 1-8 of the next game wiped these
                # memories again — the cast noted at 11:12:55 was gone by its
                # SelectTargets cancel at 11:13:04 and the self-cancel guard
                # stayed silent through 11 cast/cancel loops (#71).
                logger.info(
                    "Autopilot: new game (turn %s after %s); per-game livelock memories cleared",
                    turn_num,
                    self._max_seen_turn,
                )
                self._cast_rollback_counts.clear()
                self._cast_rollback_totals.clear()
                self._last_cast_submitted = None
                self._self_cancelled_plays = set()
                self._self_cancelled_target_caps = {}
                self._self_cancelled_payment_budgets = {}
                self._last_typed_play = None
                self._runaway_tripped_turn = None
                self._blocked_action_keys.clear()
                self._persistent_failure_counts.clear()
                self._blocked_action_window_sig = None
                self._request_tracker.reset()
                if hasattr(self, "_blind_select_n_auto_responded"):
                    self._blind_select_n_auto_responded.clear()
                self._progress_guard.reset()
                self._max_seen_turn = 0
            self._max_seen_turn = max(self._max_seen_turn, turn_num)
            if match_id:
                self._max_seen_turn_match = match_id

            # P1-4: the user casting manually while autopilot runs. On
            # 2026-07-06 01:02 the bot fought the user's manual plays for
            # ~50s (activated the user's aura 3x, target attempts failing
            # "Pending is null"). When an own-controlled stack object
            # appears that WE didn't submit, stand down to advise-only for
            # a cooldown instead of racing the user.
            if self._detect_manual_play(game_state):
                return False  # fall through to coaching (advise-only)
            if time.time() < self._manual_play_cooldown_until:
                logger.info("Autopilot: user is playing — standing by (advise-only)")
                return False

            # Silent-rollback detection: we submitted a cast, and the SAME
            # cast is being offered again in a later priority window while
            # nothing of ours sits on the stack. The 2026-07-01 wedges rolled
            # back on MTGA's action timer with no cancel/escape event on our
            # side, so only this re-offer signature reveals them. The 5s
            # floor keeps stale snapshots from the submission window itself
            # from counting.
            last_cast = self._last_cast_submitted
            if last_cast is not None and time.monotonic() - self._last_cast_submitted_ts > 5.0:
                offered = {
                    self._plain_card_name(a.strip()[5:]).lower()
                    for a in self._get_legal_actions(game_state)
                    if a.lower().strip().startswith("cast ")
                }
                if last_cast[1] in offered:
                    stack_owned = any(
                        isinstance(c, dict) and str(c.get("name") or "").strip().lower() == last_cast[1]
                        for c in (game_state.get("stack") or [])
                    )
                    if not stack_owned:
                        self._note_cast_rollback("cast re-offered in a later window (timer rollback)")

            # Runaway protection: once tripped, stand down for the rest of
            # the turn no matter how many triggers fire. Self-clears on the
            # next turn.
            if self._runaway_tripped_turn is not None:
                if turn_num == self._runaway_tripped_turn:
                    logger.info(
                        "Autopilot: runaway protection active (turn %s) — standing down",
                        turn_num,
                    )
                    self._state = AutopilotState.IDLE
                    return False
                self._runaway_tripped_turn = None

            # Given-up window: MANUAL REQUIRED was already declared for this
            # exact window — replanning it would only repeat the same LLM
            # call and TTS line. Stay silent until the window changes.
            if self.is_window_given_up(game_state):
                logger.debug("Autopilot: window already declared manual-required; standing by for the user")
                self._state = AutopilotState.PAUSED
                return False

            if (game_state.get("controlled_turn") or {}).get("deciding_for_opponent"):
                return self._play_controlled_opponent_turn(game_state)

            self._clear_events()

            # --- BRIDGE PRELOAD: stash bridge actions for execution phase ---
            # When the trigger was bridge-detected, actions are already fetched.
            # Avoids redundant get_pending_actions() call in _try_gre_bridge().
            bridge_trigger = game_state.get("_bridge_trigger")
            self._bridge_preloaded_actions = bridge_trigger.get("actions") if bridge_trigger else None
            self._refresh_blocked_action_window(game_state)

            # Universal loop-breaker: if the same interactive window keeps
            # re-presenting despite our submits, escape via auto_respond() so the
            # game advances unattended instead of looping forever.
            if self._maybe_escape_stuck_window(game_state):
                return True

            is_fallback = getattr(self._gre_bridge, "_fallback_mode", False)
            bridge_connected = bool(
                not is_fallback
                and (
                    game_state.get("_bridge_connected")
                    or game_state.get("bridge_connected")
                    or (
                        self._gre_bridge.connected()
                        if callable(getattr(self._gre_bridge, "connected", None))
                        else bool(getattr(self._gre_bridge, "connected", False))
                    )
                )
            )
            if bridge_connected and not self._bridge_decision_available(game_state, trigger):
                logger.info(
                    "Autopilot: bridge connected but idle — no decision exists (arbiter); dropping trigger '%s'",
                    trigger,
                )
                self._state = AutopilotState.IDLE
                return True

            if self._decision_type(game_state) == UNMAPPED_INTERACTION_TYPE:
                self._pause_for_manual("Unmapped GRE interaction", game_state)
                return False

            # --- TYPED-DECISION PATH (fable Phase B) ---
            # Interactive request families flow as structured options:
            # the planner picks option ids, submission is by id, and no
            # display string is parsed. ActionsAvailable migrated here in
            # Phase E, so priority windows are typed-path-owned too; the
            # legacy strategic path below only runs when the typed path
            # declines (returns None: no bridge, no options, dry run).
            typed_result = self._try_typed_decision_path(game_state, trigger)
            if isinstance(typed_result, dict):
                game_state = typed_result  # combat continues below on the caught-up board
            elif typed_result is not None:
                return typed_result

            # --- AFK MODE: auto-pass everything without LLM ---
            if self._config.afk_mode:
                return self._handle_afk(game_state, trigger)

            # --- LAND DROP MODE: auto-play one land per turn without LLM ---
            if self._config.land_drop_mode:
                return self._handle_land_drop(game_state, trigger)

            # --- Quick shortcuts: auto-pass/resolve without LLM ---
            # These save 5-15s by not calling the LLM for obvious actions.
            pending = game_state.get("pending_decision")
            has_decision = (
                pending is not None and pending != "Action Required" and pending != "Priority (Pass Only)"
            )
            bridge_request_type = game_state.get("_bridge_request_type") or ""
            bridge_request_class = game_state.get("_bridge_request_class") or ""
            turn = game_state.get("turn", {})
            local_seat = None
            for p in game_state.get("players", []):
                if p.get("is_local"):
                    local_seat = p.get("seat_id")
            is_my_turn = turn.get("active_player") == local_seat if local_seat else False

            # Bridge zeroes out request_type/class during Intermission (see
            # gre_bridge._process_bridge_overlay), so the string-prefix check
            # alone misses the common end-of-match case. Use the durable
            # _bridge_in_intermission signal as the primary guard.
            if (
                game_state.get("_bridge_in_intermission")
                or game_state.get("match_ended")
                or pending == "Intermission"
                or bridge_request_type.startswith("Intermission")
                or bridge_request_class.startswith("Intermission")
            ):
                logger.info("Autopilot: ignoring non-actionable intermission request")
                self._state = AutopilotState.IDLE
                return True

            # SelectTargets single-candidate auto-submit. When there's
            # exactly one legal target (common: "Target a creature you
            # control" with only one creature in play), skip the LLM
            # and submit immediately — saves ~4s of latency and avoids
            # the stale-plan race that leaves the request stuck.
            if (
                "SelectTargets" in bridge_request_class
                or bridge_request_type in ("SelectTargets", "SelectTargetsReq")
                or (game_state.get("decision_context") or {}).get("type") == "target_selection"
            ):
                auto_id = self._pick_single_target_candidate(game_state)
                if auto_id is not None:
                    logger.info(f"Autopilot: auto-submitting single-candidate target (instance_id={auto_id})")
                    if not self._config.dry_run and (
                        self._gre_bridge.connected or self._gre_bridge.connect()
                    ):
                        if self._progress_bridge(game_state).submit_targets(auto_id):
                            self._log_execution_path(
                                ExecutionPath.GRE_AWARE,
                                f"auto-submit single target {auto_id}",
                            )
                            self._record_autopilot_decision(
                                game_state,
                                trigger,
                                action_type="select_target",
                                summary=f"auto-selected only legal target (instance_id={auto_id})",
                            )
                            self._state = AutopilotState.IDLE
                            return True
                        if self._abort_event.is_set():
                            return True
                        logger.warning(
                            f"Autopilot: submit_targets({auto_id}) failed — falling through to LLM planning"
                        )

            # Fetch legal actions once for all shortcut checks below
            legal = self._get_legal_actions(game_state)

            # PayCostsRequest — accept autotap if available, otherwise only
            # cancel when we genuinely have no resolvable payment route.
            if (
                bridge_request_type in ("PayCosts", "PayCostsReq", "pay_costs")
                or bridge_request_class in ("PayCostsRequest",)
                or (game_state.get("decision_context") or {}).get("type") == "pay_costs"
            ):
                # P1-5: one trigger batch dispatches every trigger against
                # the SAME snapshot. On 2026-07-05 23:01:01 the first
                # dispatch paid the PayCosts and the second re-entered this
                # branch on the consumed snapshot → "Pending is null" →
                # blind cancel_action() → false MANUAL REQUIRED + a 316KB
                # bug report. Verify the window still exists before acting.
                if not self._config.dry_run:
                    still_pending = self._live_pending_request_is("PayCosts")
                    if still_pending is False:
                        logger.info(
                            "Autopilot: PayCosts snapshot is stale (window "
                            "already consumed) — dropping trigger"
                        )
                        self._state = AutopilotState.IDLE
                        return True
                # Optional-cost gate (2026-07-05 Go-Shintai incident): only
                # blind auto-pay costs of actions we initiated; out-of-band
                # cancellable harmful triggers get a pay/decline decision.
                decline_reason = self._should_decline_optional_cost(game_state)
                if decline_reason:
                    logger.warning(f"Autopilot: NOT auto-paying — {decline_reason}")
                    if self._config.dry_run:
                        self._record_autopilot_decision(
                            game_state,
                            trigger,
                            action_type="pay_costs",
                            summary=f"[dry-run] would decline optional cost: {decline_reason}",
                        )
                        return True
                    if (self._gre_bridge.connected or self._gre_bridge.connect()) and self._progress_bridge(
                        game_state
                    ).cancel_action():
                        self._log_execution_path(ExecutionPath.GRE_AWARE, "decline optional PayCosts")
                        self._record_autopilot_decision(
                            game_state,
                            trigger,
                            action_type="pay_costs",
                            summary=f"declined optional cost: {decline_reason}",
                        )
                        return True
                    self._record_autopilot_decision(
                        game_state,
                        trigger,
                        action_type="pay_costs",
                        summary=f"decline failed, needs manual: {decline_reason}",
                    )
                    self._manual_required_bridge_result(
                        GameAction(
                            action_type=ActionType.PAY_COSTS,
                            card_name="decline",
                            reasoning=decline_reason,
                        ),
                        game_state,
                        "bridge_submit_failed",
                        "Optional cost needs a manual pay/decline decision",
                    )
                    return False
                # Player.log's PayCostsReq lists every way to pay: an Auto Pay
                # solution, mana abilities to activate, floating mana. With
                # none, submit_auto_tap can only fail (2026-10-07 18:03:46: a
                # {2}{G} channel with every land tapped, "no AutoTapActions-
                # Request available" twice per attempt) — cancel at once.
                pay_context = game_state.get("decision_context") or {}
                if (
                    pay_context.get("type") == "pay_costs"
                    and pay_context.get("no_payment_route") is True
                    and not self._config.dry_run
                    and (self._gre_bridge.connected or self._gre_bridge.connect())
                ):
                    logger.info(
                        "Autopilot: nothing can pay %s's %s (no Auto Pay solution, mana source "
                        "or floating mana); cancelling PayCostsRequest",
                        pay_context.get("source_card") or "the pending cost",
                        pay_context.get("mana_cost") or "cost",
                    )
                    if self._cancel_unpayable_costs(
                        game_state, trigger, "PayCosts cancelled (no payment route)"
                    ):
                        return True
                    if self._live_pending_request_is("PayCosts") is False:
                        self._state = AutopilotState.IDLE  # already answered elsewhere
                        return True
                    self._pause_for_manual(
                        f"Cancel {pay_context.get('source_card') or 'the pending cost'} manually — "
                        "nothing can pay its cost",
                        game_state,
                    )
                    return True
                # User preference (2026-04-30): always click Auto Pay when
                # MTGA offers it — never try to manually decide which lands
                # to tap. submit_auto_tap walks PayCostsRequest's children
                # for the AutoTapActionsRequest and submits its solution
                # (= what the in-game Auto Pay button does).
                logger.info("Autopilot: submitting AutoTap solution for PayCosts")
                if not self._config.dry_run and (self._gre_bridge.connected or self._gre_bridge.connect()):
                    auto_tap_ok = self._progress_bridge(game_state).submit_auto_tap()
                    if not auto_tap_ok:
                        # #40 (live 2026-07-06): the AutoTapActionsRequest
                        # child can populate a beat AFTER the PayCostsRequest
                        # appears — an immediate poll saw "no AutoTapActions-
                        # Request available" on an [OK]-tagged commander cast,
                        # cancelled, and 3 strikes game-suppressed Hei Bai.
                        # One short retry before concluding it's unpayable.
                        time.sleep(0.4)
                        auto_tap_ok = self._progress_bridge(game_state).submit_auto_tap()
                        if auto_tap_ok:
                            logger.info("Autopilot: AutoTap child arrived late — retry succeeded")
                    if not auto_tap_ok and self._live_pending_request_is("PayCosts") is False:
                        # The P1-5 guard above checks the window on entry, but
                        # the window can also be consumed *while* we are here:
                        # a concurrent trigger pays it, or the 0.4s retry sleep
                        # gives another dispatch time to land. "Pending is null"
                        # then means the cost was paid, not that payment failed
                        # — escalating to MANUAL REQUIRED here is a false alarm
                        # (issue #405, and the same 316KB bug report).
                        logger.info(
                            "Autopilot: PayCosts window consumed during auto-pay "
                            "(paid by a concurrent trigger) — treating as done"
                        )
                        self._record_autopilot_decision(
                            game_state,
                            trigger,
                            action_type="pay_costs",
                            summary="PayCosts already paid by a concurrent trigger",
                        )
                        self._state = AutopilotState.IDLE
                        return True
                    if auto_tap_ok:
                        self._log_execution_path(ExecutionPath.GRE_AWARE, "auto_pay via submit_auto_tap")
                        self._record_autopilot_decision(
                            game_state,
                            trigger,
                            action_type="pay_costs",
                            summary="submitted AutoTap solution via bridge",
                        )
                        return True
                    # No Auto Pay (an X spell taking every source, 2026-10-18
                    # 21:40): pay one mana source per round as Arena's bot does;
                    # the server's next PayCostsReq asks for what is left.
                    from arenamcp.mana_payment import choose_payment_source, payment_shortfall

                    # The bridge can reach PayCosts before the triggering
                    # snapshot has the log's payment details. Re-read after
                    # the AutoTap retry instead of treating missing metadata
                    # as a payable cast requiring manual intervention.
                    fresh = self._get_game_state()
                    fresh_context = fresh.get("decision_context") or {}
                    if (
                        fresh.get("match_id") == game_state.get("match_id")
                        and self._turn_number(fresh) == self._turn_number(game_state)
                        and fresh_context.get("type") == "pay_costs"
                        and fresh_context.get("requirements_modeled") is not None
                        and (
                            not pay_context.get("source_id")
                            or fresh_context.get("source_id") == pay_context.get("source_id")
                        )
                    ):
                        pay_context = fresh_context

                    # Arena's own Auto Pay solution says the cost is payable.
                    shortfall = "" if pay_context.get("has_autotap") else payment_shortfall(pay_context)
                    if shortfall:
                        logger.info(
                            "Autopilot: %s's %s cannot be paid (%s); cancelling PayCostsRequest",
                            pay_context.get("source_card") or "the pending cost",
                            pay_context.get("mana_cost") or "cost",
                            shortfall,
                        )
                        if self._cancel_unpayable_costs(
                            game_state, trigger, f"PayCosts cancelled ({shortfall})"
                        ):
                            return True
                    step = choose_payment_source(pay_context)
                    if step and self._progress_bridge(game_state).submit_payment_action(
                        step["instance_id"], step["ability_grp_id"], step["color"]
                    ):
                        self._log_execution_path(
                            ExecutionPath.GRE_AWARE, "manual mana via submit_payment_action"
                        )
                        self._record_autopilot_decision(
                            game_state,
                            trigger,
                            action_type="pay_costs",
                            summary=f"paid {step['color']} from instance {step['instance_id']} (no Auto Pay)",
                        )
                        return True
                    # Issue #414: our own just-submitted cast reaching a
                    # PayCosts with no autotap child is a LEGAL cast that
                    # MTGA wants paid manually (observed on every command-
                    # zone Hei Bai cast — even [OK]-tagged ones). Cancelling
                    # silently fizzles the spell and accrues rollback
                    # strikes; hand it to the user instead. Typed-path plays
                    # (every priority window since Phase E) count too.
                    own_play = self._recent_own_play_name(game_state)
                    if own_play:
                        self._pause_for_manual(
                            f"Pay for {own_play} manually "
                            "(tap lands or click Auto Pay) — the bridge found "
                            "no auto-payment route for this cast",
                            game_state,
                        )
                        return True
                    # No autotap child available — fall back to cancel.
                    logger.info("Autopilot: no AutoTap solution; cancelling PayCostsRequest")
                    if self._cancel_unpayable_costs(game_state, trigger, "PayCosts cancelled (no autotap)"):
                        return True
                self._record_autopilot_decision(
                    game_state,
                    trigger,
                    action_type="pay_costs",
                    summary="auto-pay attempt failed",
                )
                self._manual_required_bridge_result(
                    GameAction(
                        action_type=ActionType.PAY_COSTS,
                        card_name="auto_pay",
                        reasoning="submit AutoTap via GRE bridge",
                    ),
                    game_state,
                    "bridge_submit_failed",
                    "GRE bridge submit_auto_tap did not advance Pay Costs",
                )
                return False

            # "Done (confirm attackers/blockers)" — auto-submit when it's
            # the only meaningful action. MTGA auto-selected creatures;
            # just confirm via bridge SubmitAttackers/SubmitBlockers.
            has_done_confirm = any(a.lower().startswith("done (confirm") for a in legal)
            meaningful_non_done = [
                a
                for a in legal
                if not a.lower().startswith("done (confirm")
                and a.lower() not in {"pass", "action: activate_mana", "action: floatmana"}
                and "Wait" not in a
            ]
            if has_done_confirm and not meaningful_non_done:
                done_action = next(a for a in legal if a.lower().startswith("done (confirm"))
                if "attacker" in done_action.lower():
                    solver_action = self._solver_attack_action(game_state)
                    if solver_action is not None:
                        return self._run_bridge_action(solver_action, game_state)
                    context = game_state.get("decision_context") or {}
                    payload = game_state.get("_bridge_request_payload") or {}
                    offered = payload.get("qualifiedAttackers") or payload.get("attackers") or []
                    if offered and not context.get("legal_attackers"):
                        self._pause_for_manual(
                            "Arena offers attackers but their choices were not resolved. Choose attackers manually; no empty attack was submitted.",
                            game_state,
                        )
                        return True
                logger.info(f"Autopilot: auto-confirming '{done_action}'")
                self._record_autopilot_decision(
                    game_state,
                    trigger,
                    action_type="click_button",
                    summary=f"auto-confirmed '{done_action}'",
                )
                if "attacker" in done_action.lower():
                    # Do NOT silently confirm an empty attack when this turn's
                    # plan intended to swing. If an attack was planned and the
                    # bridge is presenting legal attackers, declare them instead
                    # of submitting DeclareAttackersSubmit with nobody attacking.
                    intended_attackers: list[str] = []
                    if self._planner.has_pending_attack_intent():
                        ctx = game_state.get("decision_context") or {}
                        intended_attackers = [
                            str(name) for name in (ctx.get("legal_attackers") or []) if name
                        ]
                        if intended_attackers:
                            logger.info(
                                "Autopilot: attack intended this turn — declaring "
                                f"{intended_attackers} instead of confirming empty"
                            )
                    return self._run_bridge_action(
                        GameAction(
                            action_type=ActionType.DECLARE_ATTACKERS,
                            attacker_names=intended_attackers,
                            reasoning=f"auto-confirmed '{done_action}'",
                        ),
                        game_state,
                    )
                if "blocker" in done_action.lower():
                    return self._run_bridge_action(
                        GameAction(
                            action_type=ActionType.DECLARE_BLOCKERS,
                            blocker_assignments={},
                            reasoning=f"auto-confirmed '{done_action}'",
                        ),
                        game_state,
                    )
                return self._run_bridge_action(
                    GameAction(
                        action_type=ActionType.CLICK_BUTTON,
                        card_name="done",
                        reasoning=f"auto-confirmed '{done_action}'",
                    ),
                    game_state,
                )

            # Optional actions with no meaningful actions — auto-decline via
            # submit_optional(False). submit_pass() would fail here because the
            # pending request is OptionalActionMessageRequest, not an
            # ActionsAvailableRequest, and the plugin rejects pass in that state.
            if (
                bridge_request_type
                in (
                    "OptionalAction",
                    "OptionalActionReq",
                    "OptionalActionRequest",
                    "OptionalActionMessage",
                    "OptionalActionMessageRequest",
                    "OptionalActionMessageReq",
                )
                or bridge_request_class
                in (
                    "OptionalAction",
                    "OptionalActionReq",
                    "OptionalActionRequest",
                    "OptionalActionMessage",
                    "OptionalActionMessageRequest",
                    "OptionalActionMessageReq",
                )
                or ((game_state.get("decision_context") or {}).get("type") == "optional_action")
            ):
                legal = self._get_legal_actions(game_state)
                # Accept / Decline are the actual meaningful choices and must
                # flow through to the planner so the LLM decides — they are
                # NOT filtered out here on purpose.
                meaningful = [
                    a
                    for a in legal
                    if a.lower() not in {"pass", "action: activate_mana", "action: floatmana"}
                    and "Wait" not in a
                ]
                if not meaningful:
                    logger.info("Autopilot: auto-declining optional action (no meaningful actions)")
                    if not self._config.dry_run:
                        if self._gre_bridge.connected or self._gre_bridge.connect():
                            if self._progress_bridge(game_state).submit_optional(False):
                                self._log_execution_path(
                                    ExecutionPath.GRE_AWARE,
                                    "auto-decline optional via submit_optional(False)",
                                )
                                return True
                            logger.warning("Autopilot: submit_optional(False) failed — cannot auto-decline")
                        self._manual_required_bridge_result(
                            GameAction(
                                action_type=ActionType.CLICK_BUTTON,
                                card_name="decline",
                                reasoning="auto-decline optional action via GRE bridge",
                            ),
                            game_state,
                            "bridge_submit_failed",
                            "GRE bridge could not decline the optional action",
                        )
                        return False
                    return True

            # "Priority (Pass Only)" means only Pass is legal — auto-pass immediately
            # without LLM planning. MTGA may also auto-pass these, so speed is key.
            if pending == "Priority (Pass Only)":
                logger.info("Autopilot: auto-passing (pass-only priority)")
                self._record_autopilot_decision(
                    game_state,
                    trigger,
                    action_type="pass_priority",
                    summary="pass-only priority, auto-passed",
                )
                return self._run_bridge_action(
                    GameAction(
                        action_type=ActionType.PASS_PRIORITY,
                        reasoning="pass-only priority, auto-passed",
                    ),
                    game_state,
                )

            # NEVER auto-pass when there's a pending decision (scry, discard, target, etc.)
            if not has_decision:
                # Get legal actions once to check if we can actually do anything
                legal = self._get_legal_actions(game_state)
                # Filter out mana/utility actions that don't represent real decisions.
                # During combat, "Activate Ability" + mana taps are optional and
                # shouldn't prevent auto-pass (the "Next" button in MTGA).
                _PASSTHROUGH = {"pass", "action: activate_mana", "action: floatmana"}
                meaningful = [a for a in legal if a.lower() not in _PASSTHROUGH]

                # During combat, optional ability activations aren't worth calling
                # the LLM for — treat as passthrough (click "Next").
                phase = turn.get("phase", "")
                if "Combat" in phase and meaningful:
                    # Only cast/play/declare actions are meaningful during combat
                    combat_meaningful = [a for a in meaningful if not a.lower().startswith("activate ")]
                    if not combat_meaningful:
                        logger.info(
                            f"Autopilot: combat auto-pass (only optional activations: "
                            f"{[a for a in meaningful]})"
                        )
                        meaningful = []

                can_do_anything = bool(meaningful) and not all("Wait" in a for a in meaningful)

                if self._config.auto_pass_priority and trigger == "priority_gained":
                    if not can_do_anything:
                        logger.info("Autopilot: auto-passing priority (no actions)")
                        return self._run_bridge_action(
                            GameAction(
                                action_type=ActionType.PASS_PRIORITY,
                                reasoning="no legal actions; auto-pass via GRE bridge",
                            ),
                            game_state,
                        )

                if self._config.auto_resolve and trigger == "spell_resolved":
                    if not is_my_turn and not can_do_anything:
                        logger.info("Autopilot: auto-resolving (opponent's spell, no responses)")
                        return self._run_bridge_action(
                            GameAction(
                                action_type=ActionType.RESOLVE,
                                reasoning="opponent spell resolved; auto-resolve via GRE bridge",
                            ),
                            game_state,
                        )

                # Auto-pass stack triggers with no instant-speed responses
                if trigger in ("stack_spell_yours", "stack_spell_opponent"):
                    if not can_do_anything:
                        logger.info(f"Autopilot: auto-passing {trigger} (no instant responses)")
                        return self._run_bridge_action(
                            GameAction(
                                action_type=ActionType.PASS_PRIORITY,
                                reasoning=f"{trigger}: auto-pass via GRE bridge",
                            ),
                            game_state,
                        )

                # Auto-pass opponent's turn with no responses
                if trigger == "opponent_turn" and not can_do_anything:
                    logger.info("Autopilot: auto-passing opponent turn (no responses)")
                    return True  # Just skip, don't click anything

            # --- Clear stashed combat context on turn change ---
            current_turn_num = turn.get("turn_number", 0)
            if current_turn_num != self._last_combat_context_turn and self._last_combat_context is not None:
                logger.debug("Clearing stashed combat context (turn changed)")
                self._last_combat_context = None

            # A combat window already handed to the user (MANUAL REQUIRED)
            # is theirs until the step changes; planning it again races their
            # clicks (bug_20261008_172415: "window closed before submission").
            manual_window = self._combat_window_key(game_state)
            if manual_window is not None and manual_window == self._manual_window:
                logger.info(
                    "Autopilot: %s window was handed to the user (manual required) — not re-planning it",
                    manual_window[3],
                )
                self._state = AutopilotState.IDLE
                return True

            # --- COMBAT STEP GUARD ---
            # During DeclareBlock/DeclareAttack, the LLM often fails to parse
            # and the fallback picks "Pass" which is wrong.  If the game is in
            # a combat step that needs creature selection, handle it directly:
            # click Done (submit with current selection — "no blocks" or
            # "no attacks" if nothing was selected by the planner).
            # Steps compare in log form: the bridge's turn overlay says
            # "DeclareBlock", so an exact "Step_DeclareBlock" match never
            # fired while the bridge supplied the turn (Mac and Windows).
            _, step = _canonical_turn(turn)
            if step in ("Step_DeclareBlock", "Step_DeclareAttack"):
                decision_ctx = game_state.get("decision_context") or {}
                dec_type = decision_ctx.get("type", "")
                bridge_request = str(
                    game_state.get("_bridge_request_class") or game_state.get("_bridge_request_type") or ""
                )
                wanted_request = "DeclareAttacker" if trigger == "combat_attackers" else "DeclareBlocker"
                if dec_type in ("declare_blockers", "declare_attackers"):
                    # Stash this combat context so we can recover it if the
                    # planning call times out and a follow-up trigger fires
                    # without decision_context.
                    self._last_combat_context = dict(decision_ctx)
                    self._last_combat_context_time = time.time()
                    self._last_combat_context_turn = current_turn_num
                    # Let the LLM plan — but if it fails, don't fall back to Pass.
                    # Instead fall through to the planning section which will call
                    # the LLM.  We'll fix the fallback below.
                    pass
                elif (
                    trigger in ("combat_blockers", "combat_attackers")
                    and bridge_request
                    and wanted_request not in bridge_request
                ):
                    # The bridge has another request pending (a cost, a
                    # replacement, ...). Neither a stashed declaration nor an
                    # empty one answers it; plan the request that is there.
                    logger.info(
                        "Autopilot: %s at %s but the bridge has %s pending — planning that instead",
                        trigger,
                        step,
                        bridge_request,
                    )
                elif trigger in ("combat_blockers", "combat_attackers"):
                    # We got a combat trigger but no decision_context — check
                    # if we have a stashed context from a recent trigger.
                    stashed = self._last_combat_context
                    stashed_age = time.time() - self._last_combat_context_time if stashed else 999
                    stashed_type = (stashed or {}).get("type", "")
                    expected = "declare_attackers" if trigger == "combat_attackers" else "declare_blockers"
                    if stashed and stashed_age < 10.0 and stashed_type == expected:
                        logger.info(
                            f"Autopilot: restoring stashed combat context "
                            f"({stashed_type}, {stashed_age:.1f}s old)"
                        )
                        game_state["decision_context"] = stashed
                        self._last_combat_context = None
                        # Fall through to planning with restored context
                    else:
                        # No usable stashed context — submit via GRE bridge, never mouse.
                        logger.info(
                            f"Autopilot: combat step {step} without decision context — submitting via GRE bridge"
                        )
                        if trigger == "combat_attackers":
                            return self._run_bridge_action(
                                GameAction(
                                    action_type=ActionType.DECLARE_ATTACKERS,
                                    attacker_names=[],
                                    reasoning=f"{trigger}: no usable combat context",
                                ),
                                game_state,
                            )
                        return self._run_bridge_action(
                            GameAction(
                                action_type=ActionType.DECLARE_BLOCKERS,
                                blocker_assignments={},
                                reasoning=f"{trigger}: no usable combat context",
                            ),
                            game_state,
                        )

            # Repeated request recaptures can cancel every model call before
            # it finishes. Use the current board's checked solver next time.
            try:
                if self._recover_cancelled_combat(game_state, trigger):
                    self._state = AutopilotState.IDLE
                    return True
            except Exception:
                logger.debug("Cancelled combat recovery unavailable", exc_info=True)

            # --- 1. PLANNING ---
            self._state = AutopilotState.PLANNING
            self._notify("AUTOPILOT", f"Planning: {trigger}...")

            # Apply escalated timeout to planner if failures have accumulated
            if self._effective_planning_timeout != self._planner._timeout:
                self._planner._timeout = self._effective_planning_timeout

            # Snapshot state before planning (for staleness check)
            pre_plan_turn = game_state.get("turn", {})
            pre_turn_num = pre_plan_turn.get("turn_number", 0)
            pre_phase = pre_plan_turn.get("phase", "")
            # Compared in log form: the fresh state can come from the other
            # source ("Main1" from the bridge vs "Phase_Main1" from the log).
            pre_phase_canonical = _canonical_turn(pre_plan_turn)[0]
            pre_active = pre_plan_turn.get("active_player", 0)
            # R1: bridge window identity beats the log-lagged turn counter
            # for staleness decisions (None when the bridge is offline).
            pre_window_identity = self._plan_window_identity(game_state)
            # Bridge state id we'll use to detect "the bridge has processed
            # our submit" after execution. If this id hasn't advanced when we
            # try to re-trigger, the post-plan continuation would race against
            # an in-flight ETB / triggered ability and burn a wasted LLM call
            # against stale legal_actions. Captured here, used at line ~1813.
            pre_bridge_state_id = int(game_state.get("_bridge_game_state_id", 0) or 0)

            legal_actions = self._get_legal_actions(game_state)
            legal_actions = self._filter_rolled_back_casts(legal_actions, game_state)
            decision_context = game_state.get("decision_context")

            corr_id = f"req_{uuid.uuid4().hex[:12]}"
            logger.info(
                f"Autopilot planning: trigger={trigger}, "
                f"legal_actions={len(legal_actions or [])} "
                f"({legal_actions[:3] if legal_actions else []}{'...' if legal_actions and len(legal_actions) > 3 else ''}), "
                f"decision={decision_context.get('type') if decision_context else None}, "
                f"bridge={game_state.get('_bridge_request_type')}, "
                f"correlation_id={corr_id}"
            )

            if decision_context and decision_context.get("type") == "declare_attackers":
                # 2026-10-11 10:44: Arena offered two attackers, the menu had
                # one, and no record said where the other went. Log both sides.
                local_seat = game_state.get("local_seat_id")
                ours = [
                    f"{c.get('name')}#{c.get('instance_id')}"
                    for c in game_state.get("battlefield") or []
                    if c.get("controller_seat_id") in (None, local_seat)
                    and "creature" in str(c.get("type_line") or "").lower()
                ]
                logger.info(
                    "Attack window: offered=%s ids=%s menu=%s our creatures=%s",
                    decision_context.get("legal_attackers"),
                    decision_context.get("legal_attacker_ids"),
                    [a for a in legal_actions or [] if str(a).startswith("Attack with")],
                    ours,
                )

            self._refresh_game_plan(game_state)

            _plan_started_at = time.perf_counter()
            # #711: capture which game this plan answers before the call. A
            # concede acknowledged for it must still count if the coach's
            # counter moves on to the next game while the plan is in flight.
            pre_game_key = None
            key_fn = getattr(self, "_game_key_fn", None)
            if callable(key_fn):
                try:
                    pre_game_key = key_fn(game_state.get("match_id"))
                except Exception as e:
                    logger.debug(f"pre-plan game key capture failed: {e}")
            legal_actions = self._drop_exhausted_activations(legal_actions, game_state)
            # A different request appearing mid-call cancels the model call,
            # as on the typed path; the next cycle plans the new request.
            cancel = threading.Event()
            cancel._cancel_source = "request_changed"
            unwatch = self._cancel_on_window_change(pre_window_identity, cancel)
            set_cancel = getattr(self._planner, "set_decision_cancel_event", None)
            set_corr = getattr(self._planner, "set_decision_correlation_id", None)
            if callable(set_cancel):
                set_cancel(cancel)
            if callable(set_corr):
                set_corr(corr_id)
            try:
                self._preempt_background_plan_for_decision()
                plan = self._plan_with_trace(game_state, trigger, legal_actions, decision_context)
            finally:
                if callable(set_corr):
                    set_corr(None)
                if callable(set_cancel):
                    set_cancel(None)
                unwatch()
            if cancel.is_set():
                self._note_cancelled_combat(game_state)
                logger.info(
                    "Autopilot: request changed during planning (%s gsid=%s correlation_id=%s); model call cancelled, "
                    "yielding for a fresh decision",
                    pre_window_identity[1],
                    pre_window_identity[0],
                    corr_id,
                )
                self._state = AutopilotState.IDLE
                return True

            # #711: the game can end while the plan is in flight — a concede
            # acknowledged 99 ms before an old SelectN plan returned. Nothing
            # in that plan is legal any more, and a normal game end must not
            # be reported as a takeover or a bridge failure. Pre-game plans
            # (mulligan, starting player) cannot be overtaken by a game end and
            # their bridge poll can block during animations, so they only
            # consult the snapshot they planned from.
            fresh_for_end: dict[str, Any] = {}
            _pregame_plan = bool(plan.actions) and plan.actions[0].action_type in (
                ActionType.MULLIGAN_KEEP,
                ActionType.MULLIGAN_MULL,
                ActionType.CHOOSE_STARTING_PLAYER,
            )
            if not _pregame_plan:
                try:
                    fresh_for_end = self._get_game_state()
                except Exception as e:
                    logger.debug(f"post-plan terminal check poll failed: {e}")
                if not isinstance(fresh_for_end, dict):
                    fresh_for_end = {}
            ended_reason = self._game_ended_during_planning(
                fresh_for_end, pre_game_key
            ) or self._game_ended_during_planning(game_state, pre_game_key)
            if ended_reason:
                logger.info(
                    "Autopilot: discarding plan — the game ended during planning (%s); "
                    "%d planned action(s) dropped",
                    ended_reason,
                    len(plan.actions),
                )
                self._state = AutopilotState.IDLE
                return True

            # #711: a game can also end naturally while the plan is in flight.
            # The new game's snapshot has no terminal flags left, so compare the
            # coach's authoritative per-game key captured before the call with
            # the one it reports now. A match id that only became known with an
            # unchanged counter is the same game, not a new one.
            fresh_game_key = None
            if callable(key_fn):
                try:
                    fresh_game_key = key_fn(fresh_for_end.get("match_id"))
                except Exception as e:
                    logger.debug(f"post-plan game key check failed: {e}")
            if self._plan_game_changed(pre_game_key, fresh_game_key):
                logger.info(
                    "Autopilot: discarding plan — the next game started during planning "
                    "(game %r -> %r); %d planned action(s) dropped",
                    pre_game_key,
                    fresh_game_key,
                    len(plan.actions),
                )
                self._state = AutopilotState.IDLE
                return True

            reason = getattr(plan, "fallback_reason", "")
            self.last_plan_fallback_reason = reason if isinstance(reason, str) else ""
            llm_unavailable = self.last_plan_fallback_reason == FALLBACK_LLM_UNAVAILABLE

            # Surface any newly-built turn plan to the UI immediately so the
            # static panel populates before the first action lands. Safe to
            # call when there's no active plan — the helper short-circuits.
            self._emit_turn_plan_payload()

            # Empty/unusable plans also need freshness validation. They
            # otherwise reach recovery/manual handoff before the normal
            # post-plan check below, using a request that may have expired.
            if (
                pre_window_identity is not None
                and self._plan_cannot_legally_submit(plan)
                and not self._window_identities_match(pre_window_identity, self._live_window_identity())
            ):
                logger.info("Autopilot: empty plan belongs to an expired request; yielding for fresh state")
                self._state = AutopilotState.IDLE
                return True

            # --- SAFE-DEFAULT NET for non-passable interactive requests ---
            # The planner/fallback can only ever emit pass/resolve for many
            # interactive GRE requests (Group bottoming, SelectN, Search,
            # NumericInput, SelectTargets, ...). Those requests do NOT accept a
            # pass, so submitting one livelocks the GRE and the "blocked action
            # repeated" guard then halts the turn forever (observed live with
            # the London-mulligan bottoming GroupRequest). When the plan can't
            # produce a real submission for such a request, submit a typed safe
            # default via the bridge instead so the game always advances. This
            # never touches the ActionsAvailable priority path.
            if self._is_non_passable_interactive(game_state) and self._plan_cannot_legally_submit(plan):
                net = self._try_interactive_safe_default(game_state, trigger)
                if net is not None:
                    self._consecutive_plan_failures = 0
                    self._state = AutopilotState.IDLE
                    if net:
                        return True
                    self._pause_for_manual(
                        "Safe-default submission failed for non-passable request",
                        game_state,
                    )
                    return False

            if not plan.actions and llm_unavailable:
                # The model server failed (circuit open, timeout, transport or
                # HTTP error). Decide now without it: retrying or a longer
                # budget only stalls the coaching loop (2026-10-06 18:53: the
                # escalation reached 45 s while the server was saturated).
                # Critical choices (targets, modes, combat) stay manual here.
                logger.warning(
                    "Autopilot: model unavailable for %s — deterministic fallback, no timeout escalation",
                    trigger,
                )
                if not self._is_critical_decision_state(game_state):
                    plan = board_math_legacy_plan(game_state, legal_actions, trigger)
            elif not plan.actions:
                self._consecutive_plan_failures += 1
                logger.warning(
                    f"Autopilot: planner returned no actions "
                    f"(consecutive failures: {self._consecutive_plan_failures})"
                )

                # After 2 failures: escalate timeout (×1.5, cap 45s) — only
                # while the backend is healthy. A failing backend gets no
                # more answers from a longer wait.
                if self._consecutive_plan_failures >= 2 and not self._backend_struggling():
                    new_timeout = min(
                        self._effective_planning_timeout * 1.5,
                        45.0,
                    )
                    if new_timeout != self._effective_planning_timeout:
                        self._effective_planning_timeout = new_timeout
                        logger.info(
                            f"Autopilot: escalated planning timeout to "
                            f"{self._effective_planning_timeout:.1f}s"
                        )

                # After 4 failures: use the deterministic board-math fallback
                # (the removed autopilot_modes._deterministic_fallback raised
                # TypeError on every call and never produced a plan).
                if self._consecutive_plan_failures >= 4 and not self._is_critical_decision_state(game_state):
                    logger.warning("Autopilot: 4+ consecutive failures, using deterministic fallback")
                    plan = board_math_legacy_plan(
                        game_state,
                        legal_actions,
                        trigger,
                        lead="Planner failed repeatedly",
                        fallback_reason=FALLBACK_AUTO_PICK,
                    )

            if not plan.actions:
                if self._is_critical_decision_state(game_state):
                    self._pause_for_manual("Planner produced no safe action", game_state)
                    return False

                # Planner couldn't produce actions. Try auto_respond only
                # for explicitly safe low-risk fallback cases.
                if (
                    not self._config.dry_run
                    and self._should_allow_auto_respond(game_state)
                    and (self._gre_bridge.connected or self._gre_bridge.connect())
                ) and self._progress_bridge(game_state).auto_respond():
                    self._log_execution_path(ExecutionPath.GRE_AWARE, "auto_respond (planner empty)")
                    logger.warning(
                        f"AUTO_RESPOND_FALLBACK (planner empty): trigger={trigger}, "
                        f"legal_actions={legal_actions}, "
                        f"decision={(decision_context or {}).get('type')}, "
                        f"bridge={game_state.get('_bridge_request_type')} — "
                        "needs proper planner/bridge handling"
                    )
                    self._state = AutopilotState.IDLE
                    return True
                # Last resort: try pass
                meaningful = [
                    a
                    for a in (legal_actions or [])
                    if a.lower() not in {"pass", "action: activate_mana", "action: floatmana"}
                    and "Wait" not in a
                ]
                if not meaningful:
                    logger.info("Autopilot: auto-passing (planner empty, no meaningful actions)")
                    passed = self._run_bridge_action(
                        GameAction(action_type=ActionType.PASS_PRIORITY), game_state
                    )
                    self._state = AutopilotState.IDLE
                    return passed
                self._state = AutopilotState.IDLE
                return False

            # --- STALENESS CHECK ---
            # Re-poll game state after planning (LLM call may take 5-15s).
            # If the game has moved on (different turn, phase, or active player),
            # discard the stale plan instead of executing outdated actions.
            # Skip for pre-game actions (mulligan, choose starting player) —
            # nothing to go stale and the bridge poll can block during animations.
            _skip_staleness = plan.actions and plan.actions[0].action_type in (
                ActionType.MULLIGAN_KEEP,
                ActionType.MULLIGAN_MULL,
                ActionType.CHOOSE_STARTING_PLAYER,
                ActionType.PASS_PRIORITY,
                ActionType.RESOLVE,
                ActionType.CLICK_BUTTON,
            )
            if not _skip_staleness:
                try:
                    fresh_state = self._get_game_state()
                    fresh_turn = fresh_state.get("turn", {})
                    stale = False
                    _plan_ms = (time.perf_counter() - _plan_started_at) * 1000.0

                    # R1: when the SAME bridge window is still pending, the
                    # plan is fresh no matter what the log-parsed counters
                    # say — they lag the bridge at turn boundaries.
                    fresh_window_identity = self._live_window_identity() if pre_window_identity else None
                    window_fresh = self._window_identities_match(pre_window_identity, fresh_window_identity)
                    if window_fresh:
                        logger.info(
                            "Staleness: decision window unchanged "
                            f"({pre_window_identity[1]} gsid={pre_window_identity[0]}, "
                            f"planning took {_plan_ms:.0f}ms) — plan is fresh"
                        )
                    elif pre_window_identity and fresh_window_identity:
                        logger.warning(
                            "STALE: decision window changed "
                            f"{pre_window_identity} → {fresh_window_identity} "
                            f"(planning took {_plan_ms:.0f}ms)"
                        )
                        stale = True
                    elif fresh_turn.get("turn_number", 0) != pre_turn_num:
                        logger.warning(
                            f"STALE: turn advanced {pre_turn_num} → "
                            f"{fresh_turn.get('turn_number')} "
                            f"(planning took {_plan_ms:.0f}ms)"
                        )
                        stale = True
                    elif fresh_turn.get("active_player", 0) != pre_active:
                        logger.warning(
                            f"STALE: active player changed {pre_active} → {fresh_turn.get('active_player')}"
                        )
                        stale = True
                    elif _canonical_turn(fresh_turn)[0] != pre_phase_canonical:
                        is_sorcery_play = any(
                            a.action_type in (ActionType.PLAY_LAND, ActionType.CAST_SPELL)
                            for a in plan.actions
                        )
                        has_combat_action = any(
                            a.action_type in (ActionType.DECLARE_ATTACKERS, ActionType.DECLARE_BLOCKERS)
                            for a in plan.actions
                        )
                        now_combat = "Combat" in fresh_turn.get("phase", "")

                        # Only discard a sorcery-speed plan that got overtaken by
                        # combat. If the plan ALSO includes a combat action
                        # (declare attackers/blockers), moving into combat is
                        # exactly where we want to be — keep the plan; the
                        # executor stale-skips the now-illegal sorcery steps and
                        # submits the combat action.
                        if is_sorcery_play and now_combat and not has_combat_action:
                            logger.warning(
                                f"STALE: phase changed {pre_phase} → {fresh_turn.get('phase')} (sorcery plan in combat)"
                            )
                            stale = True
                        else:
                            logger.info(
                                f"Phase changed {pre_phase} → {fresh_turn.get('phase')}, proceeding with caution"
                            )

                    if stale:
                        self._notify("AUTOPILOT", "Plan discarded (game moved on)")
                        self._record_user_takeover(
                            plan,
                            fresh_state,
                            reason="plan_went_stale_after_llm",
                        )
                        self._state = AutopilotState.IDLE
                        # An expired window is handled even when the bridge
                        # is now idle. Re-poll next cycle instead of coaching
                        # from the old snapshot or handing control to the user.
                        return True

                    # Use the fresh state for execution (more accurate coordinates)
                    game_state = fresh_state
                except Exception as e:
                    logger.error(f"Staleness check failed: {e}")
                    # Continue with original state if re-poll fails

            self._current_plan = plan
            self._current_action_idx = 0

            # --- 2. PREVIEWING (auto-execute countdown) ---
            self._state = AutopilotState.PREVIEWING
            plan_text = self._format_plan_preview(plan)

            self._notify("AUTOPILOT", plan_text)

            # Auto-execute countdown: executes after delay unless user cancels
            if self._config.confirm_plan:
                # Legacy mode: wait for explicit F1 confirm
                logger.info("Waiting for plan confirmation (F1)...")
                result = self._wait_for_confirmation()
                if result == "abort":
                    self._state = AutopilotState.IDLE
                    self._notify("AUTOPILOT", "Aborted")
                    return False
                if result == "skip":
                    self._state = AutopilotState.IDLE
                    self._actions_skipped += len(plan.actions)
                    self._notify("AUTOPILOT", "Plan skipped")
                    return False
            elif self._config.auto_execute_delay > 0:
                # New default: auto-execute after countdown, F1/F4 cancels
                delay = self._config.auto_execute_delay
                self._notify("AUTOPILOT", f"Executing in {delay:.1f}s... [F1/F4 to cancel]")
                result = self._wait_for_cancel(delay)
                if result == "abort":
                    self._state = AutopilotState.IDLE
                    self._notify("AUTOPILOT", "Aborted")
                    return False
                if result == "cancel":
                    self._state = AutopilotState.IDLE
                    self._actions_skipped += len(plan.actions)
                    self._notify("AUTOPILOT", "Plan cancelled by user")
                    return False
                # result == "execute" → proceed

            # --- PRE-EXECUTION STALENESS RECHECK ---
            # The countdown may have consumed up to 1s. Re-poll game state to
            # make sure the game hasn't moved on during that window.
            try:
                exec_state = self._get_game_state()
                exec_turn = exec_state.get("turn", {})
                if (
                    exec_turn.get("turn_number", 0) != pre_turn_num
                    or exec_turn.get("active_player", 0) != pre_active
                ):
                    # R1: trust the bridge window over the log-lagged turn
                    # counter — same rule as the post-planning check.
                    if self._window_identities_match(pre_window_identity, self._live_window_identity()):
                        logger.info(
                            "Pre-execution: turn counter drifted but the "
                            "decision window is unchanged — proceeding"
                        )
                        game_state = exec_state
                    else:
                        logger.warning("STALE at execution time — game moved on during countdown")
                        self._notify("AUTOPILOT", "Plan discarded (game moved during countdown)")
                        self._record_user_takeover(
                            plan,
                            exec_state,
                            reason="plan_went_stale_during_countdown",
                        )
                        self._state = AutopilotState.IDLE
                        return True
                else:
                    game_state = exec_state  # Use freshest state
            except Exception as e:
                logger.error(f"Pre-execution recheck failed: {e}")

            # --- LEGAL ACTIONS GUARDRAIL ---
            # Reject cast/play actions the LLM hallucinated — if the card
            # isn't in MTGA's legal actions list, it can't be played.
            fresh_legal = self._get_legal_actions(game_state) or []
            if fresh_legal and plan.actions:
                validated = []
                for action in plan.actions:
                    if action.action_type in (ActionType.CAST_SPELL, ActionType.ACTIVATE_ABILITY):
                        from arenamcp.play_safety import find_source, unsafe_play_reason

                        kind = "Cast" if action.action_type == ActionType.CAST_SPELL else "Activate"
                        card_info = find_source(game_state, {}, action.card_name)
                        reason = unsafe_play_reason(game_state, card_info, kind)
                        if reason:
                            logger.info("Pre-execution safety: withholding %s: %s", action.card_name, reason)
                            continue
                    if action.action_type in (ActionType.CAST_SPELL, ActionType.PLAY_LAND):
                        card = (action.card_name or "").lower().strip()
                        # Check if any legal action mentions this card
                        legal_match = any(
                            card and card in la.lower()
                            for la in fresh_legal
                            if la.lower() not in {"pass", "action: activate_mana", "action: floatmana"}
                        )
                        if not legal_match and card:
                            # R1/P1-2: distinguish a model hallucination from
                            # a window that moved while we were planning —
                            # they need different fixes and the old log
                            # blamed the model for both.
                            was_plan_time_legal = any(card in la.lower() for la in (legal_actions or []))
                            if was_plan_time_legal:
                                logger.warning(
                                    f"Dropping stale-window action: {action.action_type.value} "
                                    f"'{action.card_name}' was legal at plan time but the "
                                    f"window moved; now: {fresh_legal[:5]}"
                                )
                                self._notify(
                                    "AUTOPILOT",
                                    f"Skipped: {action.card_name} (window moved)",
                                )
                            else:
                                logger.warning(
                                    f"Rejecting hallucinated action: {action.action_type.value} "
                                    f"'{action.card_name}' not in legal actions: {fresh_legal[:5]}"
                                )
                                self._notify("AUTOPILOT", f"Rejected: {action.card_name} (not legal)")
                            continue
                    validated.append(action)
                if len(validated) < len(plan.actions):
                    logger.info(
                        f"Legal actions guardrail: {len(plan.actions)} planned -> {len(validated)} valid"
                    )
                    plan = ActionPlan(
                        actions=validated,
                        overall_strategy=plan.overall_strategy,
                        fallback_reason=plan.fallback_reason,
                    )

            # P0-4: a fallback "[auto-pick] Pass" is a shrug, not a decision.
            # On our own window, try an unambiguous plan-advancing play first
            # (the guard is deliberately conservative: the plan's wanted
            # card, the sole legal land drop, or the sole legal cast). 30
            # fallback passes on 2026-07-05 skipped castable [OK] spells —
            # The Spirit Oasis was passed away twice on the same menu.
            is_fallback_pass = (
                (plan.overall_strategy or "").startswith("[auto-pick]")
                and plan.actions
                and all(a.action_type == ActionType.PASS_PRIORITY for a in plan.actions)
            )
            if is_fallback_pass and self._try_submit_plan_advancing_play(game_state):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    "fallback pass replaced by plan-advancing play",
                )
                self._actions_executed += 1
                self._last_exec_success_ts = time.time()
                self._state = AutopilotState.IDLE
                return True

            plan.voice_advice = plan.spoken_actions()
            self._current_plan = plan
            self._last_plan_advice = None

            # --- 3. EXECUTING ---
            self._state = AutopilotState.EXECUTING
            self._gre_bridge_failed_methods = set()

            for i, action in enumerate(plan.actions):
                if self._abort_event.is_set():
                    self._state = AutopilotState.IDLE
                    return False

                # Some backends still emit an extra "click done" after actions
                # whose handlers already click Done internally.
                if (
                    i > 0
                    and action.action_type == ActionType.CLICK_BUTTON
                    and action.card_name.lower().strip() == "done"
                    and plan.actions[i - 1].action_type
                    in (
                        ActionType.DECLARE_ATTACKERS,
                        ActionType.DECLARE_BLOCKERS,
                        ActionType.SELECT_N,
                        ActionType.ORDER_BLOCKERS,
                    )
                ):
                    logger.info("Skipping redundant Done action after auto-confirming handler")
                    continue

                self._current_action_idx = i
                action.model_choice = not plan.fallback_reason

                action_text = f"[{i + 1}/{len(plan.actions)}] {action}"
                self._notify("AUTOPILOT", action_text)

                if self._is_action_blocked(action, game_state):
                    # Backstop: never dead-loop on a non-passable interactive
                    # request. If the blocked action is a pass/resolve the GRE
                    # won't accept here, submit a typed safe default instead of
                    # halting the turn forever.
                    is_passive_confirm_click = (
                        action.action_type == ActionType.CLICK_BUTTON
                        and (action.card_name or "").strip().lower()
                        in ("", "done", "pass", "resolve", "skip", "no blocks")
                        and self._normalize_request_type(
                            game_state.get("_bridge_request_type")
                            or game_state.get("_bridge_request_class")
                            or game_state.get("pending_decision")
                        )
                        != "DeclareAttackers"
                    )
                    if (
                        action.action_type in (ActionType.PASS_PRIORITY, ActionType.RESOLVE)
                        or is_passive_confirm_click
                    ) and self._is_non_passable_interactive(game_state):
                        net = self._try_interactive_safe_default(game_state, trigger)
                        if net:
                            self._state = AutopilotState.IDLE
                            return True
                    self._pause_for_manual("Blocked action repeated in the same priority window", game_state)
                    return False

                if action.action_type == ActionType.ACTIVATE_ABILITY and self._activation_exhausted(
                    game_state, 0, action.card_name or ""
                ):
                    logger.info(
                        f"Repeat-activation cap: skipping {action.card_name!r} for the rest of the turn"
                    )
                    self._actions_skipped += 1
                    continue
                play_kind = {
                    ActionType.ACTIVATE_ABILITY: "ActionType_Activate",
                    ActionType.CAST_SPELL: "ActionType_Cast",
                }.get(action.action_type)
                if play_kind and self._self_cancel_withheld(
                    game_state, play_kind, name=action.card_name or ""
                ):
                    logger.info(f"Self-cancel guard: skipping {action.card_name!r} for the rest of the turn")
                    self._actions_skipped += 1
                    continue

                # Per-action staleness check: verify game hasn't advanced
                # between multi-step actions (e.g., declare attackers then done)
                if i > 0:
                    try:
                        step_state = self._get_game_state()
                        step_turn = step_state.get("turn", {})
                        if step_turn.get("turn_number", 0) != pre_turn_num:
                            logger.warning(f"STALE mid-execution: turn advanced at action {i + 1}")
                            self._notify("AUTOPILOT", "Stopping: game advanced mid-plan")
                            self._state = AutopilotState.IDLE
                            return False
                        game_state = step_state
                    except Exception as e:
                        logger.debug(f"Mid-execution staleness check failed (non-fatal): {e}")

                # Legacy per-action confirmation (only if explicitly enabled)
                if self._config.confirm_each_action:
                    result = self._wait_for_confirmation()
                    if result == "abort":
                        self._state = AutopilotState.IDLE
                        return False
                    if result == "skip":
                        self._actions_skipped += 1
                        continue

                if not self._pin_activation_ability(action, game_state):
                    self._notify(
                        "AUTOPILOT",
                        f"Not activating {action.card_name}: the plan didn't say which ability",
                    )
                    self._mark_action_blocked(action, game_state, "ability not identified")
                    self._actions_skipped += 1
                    continue

                # Snapshot state before action (for verification)
                pre_state = self._get_game_state() if self._config.verify_after_action else None

                # Execute
                click_result = self._execute_action(action, game_state)
                if not click_result.success:
                    logger.warning(f"Action failed: {click_result}")
                    self._notify("AUTOPILOT", f"FAILED: {click_result.error}")
                    # Block this action from being retried in the same priority
                    # window. Without this, an action the bridge can't handle
                    # (e.g. an auto-pick fallback whose name doesn't resolve)
                    # gets re-planned on every backstop tick → infinite loop.
                    self._mark_action_blocked(action, game_state, f"execute failed: {click_result.error}")
                    if self._state == AutopilotState.PAUSED or action.action_type in (
                        ActionType.DECLARE_ATTACKERS,
                        ActionType.DECLARE_BLOCKERS,
                    ):
                        self._state = AutopilotState.PAUSED
                        self._given_up_semantics = decision_semantics(
                            self._progress_poll_from_state(game_state), game_state
                        )
                        if getattr(self, "_given_up_window_sig", None) is None:
                            try:
                                self._given_up_window_sig = self._priority_window_signature(game_state)
                            except Exception:
                                pass
                    # A failed declaration/selection leaves the current dialog
                    # unresolved. Never continue to Done or another plan step.
                    if self._state != AutopilotState.PAUSED:
                        self._state = AutopilotState.IDLE
                    return False

                # Stale-skip: bridge has moved on (different request type
                # pending, or in a step the planner's action doesn't apply
                # to). The action wasn't actually submitted — break out of
                # the current plan loop and let the next plan cycle pick
                # against the fresh bridge state. Continuing through later
                # plan steps would just stale-skip them all and leave us
                # with a "Plan complete (N actions)" log line for actions
                # nothing actually happened on.
                if click_result.error and "stale-skip" in click_result.error:
                    logger.info(
                        f"Autopilot: stale-skip detected ({click_result.error}); "
                        "invalidating plan and yielding to next cycle"
                    )
                    if action.action_type in (ActionType.PLAY_LAND, ActionType.CAST_SPELL):
                        # One re-plan per window: planning the same unoffered
                        # play again hits "Blocked action repeated" instead of
                        # looping (issues #136-#140).
                        self._mark_action_blocked(action, game_state, "not offered by the bridge (stale)")
                    try:
                        self._planner.invalidate_turn_plan("bridge moved past plan step (stale-skip)")
                        self._notify_turn_plan(None)
                    except Exception as e:
                        logger.debug(f"invalidate_turn_plan on stale-skip failed: {e}")
                    self._state = AutopilotState.IDLE
                    return True

                # P1-6: "no-op, window closed" means the action did NOT
                # happen. Counting it executed let a coach-mandated lethal
                # attack silently evaporate on 2026-07-05 23:02:30 — the
                # no-op was "verified" by unrelated phase drift, marked
                # "Plan complete", and never re-attempted (and the false
                # completion fed a hallucinated "we attacked" into the next
                # prompt). Keep the turn-plan step pending (attack intent
                # survives for the next DeclareAttackers window) and yield.
                if click_result.error and "window closed" in click_result.error:
                    logger.warning(
                        f"Autopilot: {action.action_type.value} was a "
                        "window-closed no-op — not executed; keeping the plan "
                        "step pending and yielding to next cycle"
                    )
                    self._notify(
                        "AUTOPILOT",
                        f"Window closed before {action.action_type.value} — will retry",
                    )
                    self._state = AutopilotState.IDLE
                    return True

                # Combat handlers may refine the attacker set or replace a
                # Done click. Telemetry, verification, and speech must all
                # describe the action actually accepted by the bridge.
                action = click_result.submitted_action or action
                plan.actions[i] = action
                self._actions_executed += 1
                self._last_exec_success_ts = time.time()
                # P0-9: plan-executed actions belong in the match packet too
                # (only typed decisions were recorded before — match 1 on
                # 2026-07-05 saved decisions=0 despite 8 submissions).
                try:
                    from arenamcp.match_packets import get_current_packet

                    _packet = get_current_packet()
                    if _packet:
                        _packet.add_executed_action(
                            action.action_type.value,
                            card_name=action.card_name or "",
                            detail=str(action)[:200],
                            turn=(game_state.get("turn") or {}).get("turn_number"),
                            path=str(getattr(click_result, "description", "") or ""),
                        )
                except Exception as e:
                    logger.debug(f"MatchPacket executed-action record failed: {e}")
                # Clear the persistent-failure counter for this action key
                # so a future failure starts counting from 0 (#231).
                self._reset_persistent_failure(action, game_state)

                # Livelock bookkeeping: count real submissions (not no-ops)
                # toward runaway protection, and remember the last cast so a
                # later rollback (PayCosts cancel / targeting escape) can be
                # attributed to it.
                result_src = click_result.error or ""
                is_real_submission = not any(k in result_src for k in ("stale-skip", "no-op", "intermission"))
                if is_real_submission:
                    if not self._config.dry_run:
                        self._announce_submitted_action(action, game_state)
                    now_ts = time.monotonic()
                    self._recent_submission_times.append(now_ts)
                    if (
                        len(self._recent_submission_times) >= 15
                        and now_ts - self._recent_submission_times[-15] <= 10.0
                    ):
                        self._runaway_tripped_turn = pre_turn_num
                        self._pause_for_manual(
                            "Runaway protection: 15+ submissions in 10s — "
                            "autopilot standing down until next turn",
                            game_state,
                        )
                        return False
                    if (
                        action.action_type in (ActionType.CAST_SPELL, ActionType.ACTIVATE_ABILITY)
                        and action.card_name
                    ):
                        # P0-6: activations roll back through PayCosts exactly
                        # like casts (Utter Insignificance activated 3x into
                        # an unpayable {C} on 2026-07-05 — no record, no
                        # strikes, livelock).
                        self._last_cast_submitted = (
                            pre_turn_num,
                            action.card_name.strip().lower(),
                        )
                        self._last_cast_submitted_ts = time.monotonic()
                        # P1-4: bot submissions explain own stack objects.
                        self._recent_bot_submissions.append(
                            (time.monotonic(), action.card_name.strip().lower())
                        )
                        del self._recent_bot_submissions[:-12]
                        if action.action_type == ActionType.ACTIVATE_ABILITY:
                            self._note_activation(game_state, 0, action.card_name)

                # --- 4. VERIFYING ---
                action_verified = True
                if self._config.verify_after_action and pre_state:
                    self._state = AutopilotState.VERIFYING
                    verified = self._verify_action(action, pre_state)
                    if not verified:
                        action_verified = False
                        logger.warning(f"Action verification failed for: {action}")
                        self._notify("AUTOPILOT", "Verification: state unchanged (may be OK)")
                        self._consecutive_failed_verifications += 1

                        if self._consecutive_failed_verifications >= 3:
                            self._recover_stuck()
                    else:
                        self._consecutive_failed_verifications = 0

                # Advance the multi-step turn plan when an action lands.
                # On mismatch, drop the plan and re-emit so the UI shows
                # a "Replanned: ..." note before the panel hides — the
                # next own-turn LLM call will produce a fresh plan.
                if action_verified:
                    # P1-7: the verified execution is the ONLY source of
                    # "Already executed this turn" prompt facts.
                    try:
                        self._planner.note_executed(action)
                    except Exception as e:
                        logger.debug(f"note_executed failed: {e}")
                    # P1-8: an execution matching a just-recorded "takeover"
                    # proves it was turn-counter lag — relabel in place so
                    # the match-end flush drops it.
                    try:
                        self._reclassify_matching_takeovers(action)
                    except Exception as e:
                        logger.debug(f"takeover reclassify failed: {e}")
                    try:
                        outcome = self._planner.advance_turn_plan(action)
                    except Exception as e:
                        logger.debug(f"advance_turn_plan failed: {e}")
                        outcome = "neutral"
                    if outcome == "advanced":
                        self._emit_turn_plan_payload()
                    elif outcome == "diverged" and self._planner.get_turn_plan_payload() is not None:
                        # A user-visible action matched no remaining step —
                        # real divergence. (P2-8: "neutral" outcomes — passes,
                        # cost payments, sub-decisions — used to land here and
                        # killed 6/6 match-2 turn plans within seconds.)
                        self._planner.invalidate_turn_plan("executed action diverged from plan")
                        self._notify_turn_plan(None)

                # Delay between actions
                if i < len(plan.actions) - 1:
                    # The next action can go as soon as MTGA shows the next
                    # request; action_delay is only the upper bound.
                    self._poll_bridge_for_pending(self._config.action_delay)

            if self._abort_event.is_set() or self._state == AutopilotState.PAUSED:
                return False

            # Preserve PAUSED state if _pause_for_manual fired mid-plan
            # (e.g. bridge-mismatch on one action). Overwriting PAUSED with
            # IDLE here is what stranded users with a stale current_plan in
            # the UI while the engine reported idle — see #230.
            if self._state != AutopilotState.PAUSED:
                self._state = AutopilotState.IDLE
            self._plans_completed += 1
            plan_had_failures = self._consecutive_failed_verifications > 0
            self._notify("AUTOPILOT", f"Plan complete ({len(plan.actions)} actions)")

            # Reset consecutive failure counter + timeout on success
            if self._consecutive_plan_failures > 0:
                logger.info(
                    f"Autopilot: resetting plan failure counter (was {self._consecutive_plan_failures})"
                )
                self._consecutive_plan_failures = 0
                self._effective_planning_timeout = self._base_planning_timeout()

            # --- POST-PLAN: continue turn if we still have priority ---
            # After executing a plan, we may still have priority with legal
            # actions (e.g. played a land, can still cast spells).  Re-poll
            # immediately and re-trigger rather than waiting ~10-20s for the
            # coaching loop to detect a state change.
            try:
                # Wait for the bridge to settle: poll until either
                # _bridge_game_state_id advances past the pre-execute id (meaning
                # the bridge processed our submit and any chained ETB request),
                # or a 500ms deadline passes. Without this gate, the continuation
                # races the bridge and re-plans against still-stale legal_actions —
                # producing a 3-4s wasted LLM call that gets discarded when the
                # bridge finally surfaces the new request (e.g. SearchRequest from
                # a fetchland's triggered ability).
                _settle_deadline = time.time() + 0.5
                post_plan_state = self._get_game_state()
                while (
                    int(post_plan_state.get("_bridge_game_state_id", 0) or 0) <= pre_bridge_state_id
                    and time.time() < _settle_deadline
                ):
                    time.sleep(0.05)
                    post_plan_state = self._get_game_state()
                post_pending = post_plan_state.get("pending_decision")
                should_continue = False

                if post_pending:
                    # ETB choices, scry, discard, target selection, etc.
                    logger.info(f"Post-plan follow-up decision detected: '{post_pending}'")
                    should_continue = True
                else:
                    # Check if we still have priority with meaningful actions
                    post_turn = post_plan_state.get("turn", {})
                    post_local_seat = None
                    for p in post_plan_state.get("players", []):
                        if p.get("is_local"):
                            post_local_seat = p.get("seat_id")
                    has_priority = (
                        post_turn.get("priority_player") == post_local_seat and post_local_seat is not None
                    )
                    if has_priority:
                        post_legal = self._get_legal_actions(post_plan_state)
                        _PASSTHROUGH = {"pass", "action: activate_mana", "action: floatmana"}
                        post_meaningful = [a for a in post_legal if a.lower() not in _PASSTHROUGH]
                        if post_meaningful:
                            logger.info(
                                f"Post-plan: still have priority with {len(post_meaningful)} "
                                f"meaningful actions, continuing turn"
                            )
                            should_continue = True

                # Skip continuation if the plan had failed verifications —
                # the game state hasn't actually changed and re-planning
                # will likely repeat the same failed action (e.g. grabbing
                # the wrong card due to hand sort mismatch).
                if plan_had_failures and not post_pending:
                    logger.info(
                        "Post-plan: skipping continuation (verification "
                        "failures — game state may not have changed)"
                    )
                    should_continue = False

                if should_continue and self._continuation_depth < self._MAX_CONTINUATION_DEPTH:
                    # Release lock temporarily so process_trigger can re-acquire
                    self._release_lock()
                    self._continuation_depth += 1
                    try:
                        self.process_trigger(post_plan_state, "decision_required")
                    finally:
                        self._continuation_depth -= 1
                        # Re-acquire for the outer finally block
                        self._acquire_lock()
                elif should_continue:
                    logger.warning(
                        f"Post-plan: skipping continuation (depth {self._continuation_depth} "
                        f">= max {self._MAX_CONTINUATION_DEPTH})"
                    )
            except Exception as e:
                logger.warning(f"Post-plan follow-up handling failed: {e}")

            return True
        finally:
            # Invariant: state == IDLE implies no in-flight plan. Multiple
            # IDLE transitions throughout process_trigger don't clear the
            # plan reference individually; enforcing the invariant here
            # keeps get_debug_info() honest and prevents the "stale plan
            # visible while engine reports idle" symptom from #230.
            if self._state == AutopilotState.IDLE:
                self._current_plan = None
                self._current_action_idx = 0
            self._release_lock()

    def _get_legal_actions(self, game_state: dict[str, Any]) -> list[str]:
        """Get legal actions from the rules engine."""
        try:
            from arenamcp.rules_engine import RulesEngine

            return RulesEngine.get_legal_actions(game_state)
        except Exception as e:
            logger.error(f"Failed to get legal actions: {e}")
            return []

    def _should_speak_pass_plan(self, game_state: dict[str, Any]) -> bool:
        """Decide whether this pass-only plan deserves a spoken explanation.

        - Forced pass (nothing legal beyond pass/mana abilities): never —
          there was no decision, so narrating it is pure noise.
        - Chosen pass: once per turn. The first "no useful responses,
          passing" of a turn is informative; the re-phrasings at every later
          priority window of the same turn are not.
        """
        legal = game_state.get("legal_actions") or []
        meaningful = [
            action
            for action in legal
            if str(action) != "Pass"
            and not str(action).startswith(("Action: Activate_Mana", "Action: FloatMana", "Wait"))
        ]
        if not meaningful:
            return False
        turn = (game_state.get("turn") or {}).get("turn_number") or 0
        if turn and turn == getattr(self, "_last_pass_speech_turn", -1):
            return False
        self._last_pass_speech_turn = turn
        return True

    def _format_plan_preview(self, plan: ActionPlan) -> str:
        """Format a plan for human-readable preview.

        Hotkey hints (F1/F4/F11) are intentionally not appended here — the
        advice overlay should show only the advice itself. Hotkeys are
        documented in the desktop UI and remain functional regardless.
        """
        from arenamcp.narration import action_narration

        preview = action_narration(plan.spoken_actions(), planned=True).removeprefix("Plan: ")
        lines = [f"PLAN: {preview}"]
        for i, action in enumerate(plan.actions, 1):
            lines.append(f"  {i}. {action}")
        return "\n".join(lines)

    def _notify(self, label: str, text: str) -> None:
        """Send notification to UI."""
        logger.info(f"[{label}] {text}")
        if self._ui_advice_fn:
            try:
                self._ui_advice_fn(text, label)
            except Exception as e:
                logger.debug(f"UI notification callback failed: {e}")

    def _notify_turn_plan(self, payload: dict[str, Any] | None) -> None:
        """Forward a turn-plan payload to the UI panel callback.

        ``payload`` may be ``None`` to clear/hide the panel (replan/invalidate).
        """
        if self._ui_turn_plan_fn is None:
            return
        try:
            self._ui_turn_plan_fn(payload)
        except Exception as e:
            logger.debug(f"UI turn-plan callback failed: {e}")

    def _emit_turn_plan_payload(self) -> None:
        """Re-emit the planner's current turn-plan payload (or None)."""
        try:
            payload = self._planner.get_turn_plan_payload()
        except Exception as e:
            logger.debug(f"get_turn_plan_payload failed: {e}")
            return
        self._notify_turn_plan(payload)

    def _recover_stuck(self) -> None:
        """Attempt to recover from a stuck state (UI prompts, dialogs, etc)."""
        self._notify("AUTOPILOT", "STUCK DETECTED: Attempting recovery...")
        fresh_state: dict[str, Any] = {}

        # 1. Re-poll state to see if there's a pending decision we can re-plan for
        try:
            fresh_state = self._get_game_state()
            pending = fresh_state.get("pending_decision")
            if pending and pending != "Action Required":
                logger.info(f"Stuck recovery: found pending decision '{pending}', re-planning")
                self._notify("AUTOPILOT", f"Re-planning for: {pending}")
                legal = self._get_legal_actions(fresh_state)
                plan = self._plan_with_trace(fresh_state, "decision_required", legal)
                if plan.actions:
                    for action in plan.actions:
                        self._execute_action(action, fresh_state)
                        time.sleep(self._config.action_delay)
                    self._consecutive_failed_verifications = 0
                    return
        except Exception as e:
            logger.error(f"Stuck recovery re-plan failed: {e}")

        logger.warning("Stuck recovery: bridge-only mode will not click through the UI")
        self._pause_for_manual(
            "Autopilot is stuck and needs a manual bridge-safe recovery step",
            fresh_state or None,
        )
        self._consecutive_failed_verifications = 0

    # --- Action Execution Handlers ---

    # Interactive families served by the typed-decision path, including
    # Mulligan and — since Phase E — ActionsAvailable (priority windows),
    # which previously stayed on the legacy strategic path.
    _TYPED_DECISION_FAMILIES = frozenset(
        {
            "SelectTargets",
            "SelectN",
            "Search",
            "Mulligan",
            "Group",
            "SelectFromGroups",
            "SearchFromGroups",
            "ActionsAvailable",
            "CastingTimeOptions",
            "OptionalAction",
        }
    )

    # Bug #206: after our own cast with shouldStop, Arena holds priority for
    # us and sends a fresh request addressed to our seat. The bridge reported
    # the old decision cleared and never surfaced the new one, nothing
    # re-triggered the autopilot, and Arena's NonActivePlayer rope ended the
    # game 45 s later. Poll the bridge directly after such a cast instead of
    # trusting the trigger plumbing; bound everything.
    # Yield to the request watcher/outer loop instead of polling a stale request for six seconds.
    _POST_CAST_PRIORITY_POLL_S = 1.0
    _POST_CAST_PRIORITY_POLL_INTERVAL_S = 0.25
    _MAX_POST_CAST_PRIORITY_HOPS = 1
    _MAX_MECHANICAL_POST_CAST_HOPS = 3
    _MECHANICAL_SUBSTEP_REQUEST_TYPES = frozenset(
        {
            "SelectTargets",
            "CastingTimeOptions",
            "Search",
            "SearchFromGroups",
            "SelectFromGroups",
            "SelectN",
            "OptionalAction",
            "Group",
        }
    )

    # Set by the coaching runtime to BridgeDecisionPoller.watch_requests:
    # listener(response) runs on the bridge prefetch thread whenever the
    # pending request changes. None (tests, no bridge) = no early cancel.
    _request_watch_fn: Callable[[Callable[[dict[str, Any]], None]], Callable[[], None]] | None = None

    @staticmethod
    def _combat_retry_key(state: dict[str, Any]) -> tuple | None:
        from arenamcp.request_tracker import request_window

        kind = (state.get("decision_context") or {}).get("type")
        window = request_window(state)
        if kind != "declare_blockers" or window is None:
            return None
        return (state.get("match_id"), state.get("game_number"), kind, window)

    def _note_cancelled_combat(self, state: dict[str, Any]) -> None:
        key = self._combat_retry_key(state)
        if key is None:
            self._cancelled_combat = None
            return
        old = getattr(self, "_cancelled_combat", None)
        now = time.monotonic()
        count = old[1] + 1 if old and old[0] == key and now - old[2] <= 10 else 1
        self._cancelled_combat = (key, count, now)

    def _recover_cancelled_combat(self, state: dict[str, Any], trigger: str) -> bool:
        """After repeated cancelled plans, try fresh solver-checked combat (#237)."""
        old = getattr(self, "_cancelled_combat", None)
        if not old or old[0] != self._combat_retry_key(state) or old[1] < 2:
            return False
        if time.monotonic() - old[2] > 10 or self._config.dry_run or self._abort_event.is_set():
            return False
        if self.in_manual_play_cooldown() or self.is_window_given_up(state):
            return False
        # A new request may have appeared since this loop's snapshot. Do not
        # feed its menu to a solver using the previous combat's board.
        identity = self._plan_window_identity(state)
        if identity is None or not self._window_identities_match(identity, self._live_window_identity()):
            return False
        pending = self._gre_bridge.get_pending_actions() or {}
        expected = "DeclareBlock"
        kind = str(pending.get("request_type") or pending.get("request_class") or "")
        if not pending.get("has_pending") or expected not in kind:
            return False
        if not self._window_identities_match(identity, self._poll_window_identity(pending)):
            return False

        def accepted(detail: str) -> bool:
            self._log_execution_path(ExecutionPath.GRE_AWARE, f"cancelled combat recovery: {detail}")
            self._record_autopilot_decision(state, trigger, "safe_default", detail)
            self._cancelled_combat = None
            return True

        return bool(self._safe_default_blocks(state, pending, accepted))

    def _cancel_on_request_change(
        self,
        decision: Any,
        fp: Any,
        cancel: threading.Event,
        game_state: dict[str, Any] | None = None,
    ) -> Callable[[], None]:
        """Set ``cancel`` once the bridge shows a different request than ``decision``.

        Only a different *pending* request counts: a momentarily empty poll
        between GRE messages is not proof the request is gone, and the
        post-planning revalidation still rejects a consumed one. Runs the
        comparison on the prefetch thread; touches only ``cancel``.
        """
        from arenamcp.decisions import build_pending_decision
        from arenamcp.request_tracker import decision_fingerprint

        def listener(resp: dict[str, Any]) -> None:
            if cancel.is_set() or resp.get("ok") is False or not resp.get("has_pending"):
                return
            try:
                live = build_pending_decision(
                    resp,
                    resolve_instance=lambda _iid: "",
                    mana_source_ids=frozenset(
                        o.meta["instanceId"] for o in decision.options if o.meta.get("hasteRelayMana")
                    ),
                    game_state=game_state,
                )
            except Exception:
                return
            live_fp = decision_fingerprint(live) if live else None
            if live_fp != fp or (live is not None and live.request_id != decision.request_id):
                cancel.set()

        return self._watch_requests(listener)

    def _cancel_on_window_change(
        self, identity: tuple[Any, ...] | None, cancel: threading.Event
    ) -> Callable[[], None]:
        """The strategic path's _cancel_on_request_change: set ``cancel`` once
        the bridge shows a different pending request than window ``identity``.

        2026-10-18 18:18:21: assign_damage was planned for an AssignDamage
        request, Arena moved on to the commander's return-to-command-zone
        OptionalAction 2 s in, and the 5 s answer was still submitted against
        it (MANUAL REQUIRED). Same rule as the post-planning window check;
        an empty poll does not cancel.
        """
        if identity is None:
            return lambda: None

        def listener(resp: dict[str, Any]) -> None:
            if cancel.is_set() or resp.get("ok") is False:
                return
            live = self._poll_window_identity(resp)
            if live is not None and not self._window_identities_match(identity, live):
                cancel.set()

        return self._watch_requests(listener)

    def _watch_requests(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Register ``listener`` with the bridge request watch; returns the unsubscribe."""
        watch = self._request_watch_fn
        if not callable(watch):
            return lambda: None
        try:
            return watch(listener) or (lambda: None)
        except Exception as error:
            logger.debug("request watch unavailable: %s", error)
            return lambda: None

    _LOG_CATCH_UP_TIMEOUT_S = 3.0
    # Condition polls that replaced fixed sleeps (2026-10-11 audit): poll
    # interval, and the old 0.35 s "bridge lags the log" retry as the bound.
    _BRIDGE_POLL_S = 0.03
    _BRIDGE_CATCH_UP_WAIT_S = 0.35
    _VERIFY_FAST_POLL_S = 0.03

    def _poll_bridge_for_pending(self, max_wait: float) -> dict[str, Any] | None:
        """Poll the bridge every 30 ms until it shows a pending request, up to ``max_wait``.

        Returns the last response (the pending one, or the poll at the
        deadline). Replaces fixed sleeps that waited out the whole bound even
        when MTGA answered in ~25 ms.
        """
        deadline = time.monotonic() + max(0.0, float(max_wait))
        resp = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._abort_event.is_set():
                return resp
            time.sleep(min(self._BRIDGE_POLL_S, remaining))
            try:
                resp = self._gre_bridge.get_pending_actions()
            except Exception as error:
                logger.debug("bridge pending poll failed: %s", error)
                resp = None
            if resp and resp.get("has_pending"):
                return resp

    _LOG_CATCH_UP_POLL_S = 0.03
    # Set by the coaching runtime to the MCP poll_log(): reads Player.log now.
    # The wait below used to re-read only the parsed state, so when nothing
    # else read the log (macOS before kqueue; the coaching loop is the caller
    # here) it timed out (31x/day, p50 4.3 s on 2026-10-10).
    _poll_log_fn: Callable[[], None] | None = None
    _SEARCH_IDENTITY_WAIT_S = 10.0
    # A SelectN over our own hand (a loot's discard) only waits for the log to
    # name the card just drawn; it is never handed to the user over a name.
    _SELECT_N_IDENTITY_WAIT_S = 2.5

    def _wait_for_search_identities(self, decision: Any, game_state: dict[str, Any]) -> bool:
        """Let newly revealed search cards arrive without spending a model call.

        An unidentified candidate is a transient observation, not an instruction
        to cancel or fail to find. Yield to the normal bridge pump so its next
        poll can resolve those identities; cap the wait for genuinely unreadable
        choices. Returning True owns this trigger and prevents legacy fallback.
        """
        is_search = decision.request_type in ("Search", "SearchFromGroups")
        unknown = is_search and any(option.meta.get("identity_known") is False for option in decision.options)
        if decision.request_type == "SelectN" and not unknown:
            # Only a choice among our own hand cards (a loot's discard) can be
            # missing a name the log is about to supply; crew/payment and
            # trigger-ordering choices are decided as they come.
            hand_ids = {
                int(card.get("instance_id") or 0)
                for card in game_state.get("hand") or []
                if isinstance(card, dict)
            }
            option_ids = []
            for option in decision.options:
                try:
                    option_ids.append(int(str(option.option_id).split(":", 1)[1]))
                except (IndexError, ValueError):
                    option_ids.append(0)
            unknown = any(oid in hand_ids for oid in option_ids) and any(
                option.meta.get("identity_known") is False for option in decision.options
            )
        if not unknown:
            self._search_identity_wait = None
            return False
        key = (
            game_state.get("match_id"),
            tuple(option.option_id for option in decision.options),
            decision.min_select,
            decision.max_select,
        )
        waiting = getattr(self, "_search_identity_wait", None)
        now = time.monotonic()
        limit = self._SEARCH_IDENTITY_WAIT_S if is_search else self._SELECT_N_IDENTITY_WAIT_S
        if waiting is None or waiting[0] != key:
            self._search_identity_wait = (key, now, False)
            if is_search:
                self._notify("AUTOPILOT", "Waiting for Arena to reveal the search choices…")
            else:
                # 2026-10-08 game 1: a loot's SelectN arrived before the log
                # had the card just drawn, so the model chose among "Option
                # 256" entries (and discarded Sphinx's Approach unseen).
                logger.info("typed-decision: SelectN names an unknown card; waiting for the log to name it")
        elif now - waiting[1] >= limit:
            if is_search:
                if not waiting[2]:
                    self._search_identity_wait = (key, waiting[1], True)
                    self._pause_for_manual("Search choices are still unreadable — pick manually", game_state)
                return True
            logger.info(
                "typed-decision: SelectN identities still unknown after %.1fs; deciding anyway", limit
            )
            self._search_identity_wait = None
            return False
        self._state = AutopilotState.IDLE
        return True

    def _await_log_catch_up(self, poll: dict[str, Any], game_state: dict[str, Any]) -> dict[str, Any] | None:
        """The board (log-derived) no older than the bridge's live request, or None.

        The bridge reports the request MTGA is showing right now; the planner
        reads the board parsed from the log, which trails it (on Android by
        0.3-1 s: flush + adb stream). On 2026-09-24 a follow-up plan built on
        the opponent's turn-12 board (0 mana) was answered against the new
        turn-13 Main 1 request: Pass, twice, and the whole turn was skipped.
        Unknown ids (0) keep the old behaviour.

        Search and SelectN carry their own legal choices in the bridge.
        Private-library updates may never appear in Player.log, so waiting
        for their state id can deadlock. Submission still rechecks the live
        request after planning.
        """
        if poll.get("request_type") in {"Search", "SearchRequest", "SelectN", "SelectNRequest"}:
            return game_state
        # Windows 6f45efd6: a summarized event left the log at 199 while
        # request 204 offered only Pass. Waiting for board details that never
        # arrive wastes 31 seconds before the watchdog sends the same answer.
        # Inspect the RAW menu: filtering casts/mana on a stale board must not
        # turn a real choice into an apparent forced pass. Normal request and
        # game-boundary revalidation still runs immediately before submission.
        actions = poll.get("actions")
        if (
            poll.get("ok") is not False
            and poll.get("has_pending") is True
            and poll.get("request_type")
            in {"ActionsAvailable", "ActionsAvailableReq", "ActionsAvailableRequest"}
            and poll.get("can_pass") is True
            and not poll.get("can_cancel")
            and isinstance(actions, list)
            and len(actions) == 1
            and isinstance(actions[0], dict)
            and actions[0].get("actionType") in {"Pass", "ActionType_Pass"}
        ):
            return game_state
        want = int(poll.get("game_state_id") or 0)
        have = int(game_state.get("_log_game_state_id", 0) or 0)
        if not want or not have or have >= want:
            return game_state

        def visible_board_is_current(state: dict[str, Any]) -> bool:
            # A summarized log may never catch up. Only a complete visible
            # board from the bridge can replace it; the request id alone says
            # nothing about the cards playback is currently showing.
            return (
                int(state.get("_bridge_visible_game_state_id") or 0) >= want
                and not state.get("_bridge_state_stale")
                and not state.get("_bridge_state_incomplete")
                and state.get("_bridge_connected") is True
            )

        if visible_board_is_current(game_state):
            return game_state
        deadline = time.monotonic() + self._LOG_CATCH_UP_TIMEOUT_S
        while time.monotonic() < deadline:
            if self._abort_event.is_set():
                return None
            time.sleep(self._LOG_CATCH_UP_POLL_S)
            poll_log = self._poll_log_fn
            if callable(poll_log):
                try:
                    poll_log()
                except Exception as error:
                    logger.debug("poll_log during log catch-up failed: %s", error)
            fresh = self._get_game_state()
            have = int(fresh.get("_log_game_state_id", 0) or 0)
            if have >= want or visible_board_is_current(fresh):
                logger.info("typed-decision: board caught up to gameStateId %s", want)
                return fresh
        logger.info("typed-decision: log still behind the bridge (gameStateId %s < %s); yielding", have, want)
        return None

    def _clock_wrap_up(self, game_state: dict[str, Any]) -> str:
        """Why this turn of ours must wrap up now (Arena's clock), or "" (decision_clock.wrap_up_reason)."""
        from arenamcp.decision_clock import wrap_up_reason

        turn = game_state.get("turn") or {}
        seat = game_state.get("local_seat_id") or next(
            (p.get("seat_id") for p in game_state.get("players") or [] if p.get("is_local")), None
        )
        try:
            return wrap_up_reason(
                game_state.get("timer_state"),
                seat,
                self._turn_number(game_state),
                turn.get("active_player"),
            )
        except Exception as error:
            logger.debug("clock wrap-up check failed: %s", error, exc_info=True)
            return ""

    def _wrap_up_with_pass(
        self, decision: Any, fp: Any, game_state: dict[str, Any], poll: dict[str, Any], trigger: str
    ) -> bool:
        """Out of time on our turn: pass priority now instead of starting another play.

        2026-10-19 (match 115944ce T8, #66): a cast/cancel loop spent the turn
        clock; Arena's timeout came at 11:14:00 and its AI took our seat over
        at 11:14:30, cancelling the pending cast and passing Main 1. The
        autopilot kept recasting the spell till then (and once more in Main 2
        after a restart). Once Arena has charged a timeout this turn or our
        rope is down to decision_clock.WRAP_UP_REMAINING_S, a priority window
        is answered with a pass, no model call: nothing optional is started or
        recast, combat comes next (its attack is planned as usual) or the turn
        ends. Returns True when the pass was submitted.
        """
        reason = self._clock_wrap_up(game_state)
        if not reason or decision.find("pass") is None:
            return False
        from arenamcp.decisions import submit_option
        from arenamcp.request_tracker import request_window

        turn = self._turn_number(game_state)
        if getattr(self, "_wrap_up_announced_turn", None) != (game_state.get("match_id"), turn):
            self._wrap_up_announced_turn = (game_state.get("match_id"), turn)
            logger.warning(
                "[CLOCK] wrap-up on turn %d: %s — no more optional plays; passing priority", turn, reason
            )
            self._notify("AUTOPILOT", "Running out of time on this turn — passing on")
        else:
            logger.info("[CLOCK] wrap-up (%s): passing priority", reason)
        if not submit_option(self._progress_bridge(game_state, poll=poll), decision, ["pass"]):
            logger.info("[CLOCK] wrap-up: the pass was not accepted; planning the window as usual")
            return False
        self._request_tracker.note_submitted(fp, request_window(game_state))
        self._last_typed_play = None
        self._log_execution_path(ExecutionPath.GRE_AWARE, f"clock wrap-up: passed priority ({reason})")
        self._record_autopilot_decision(
            game_state, trigger, action_type="pass", summary=f"clock wrap-up: passed ({reason})"
        )
        self._state = AutopilotState.IDLE
        return True

    @staticmethod
    def _untargeted_mode_for_no_kill(
        decision: Any, game_state: dict[str, Any], option_ids: list[str]
    ) -> list[str]:
        """Swap a no-kill targeted damage mode for the spell's one-sided untargeted mode.

        2026-10-19 (match 115944ce T8, #65): Iroh's Demonstration's "4 damage
        to target creature" was chosen against a 7/7; its target was declined,
        the cast cancelled and the spell hidden for the turn, prowess and
        Slickshot pumps with it. "1 damage to each creature your opponents
        control" keeps the cast (cast_triggers.untargeted_mode_instead), but
        only while a cast trigger on one of our attackers makes that payoff
        real (#329); otherwise the selected mode stands.
        """
        from arenamcp.cast_triggers import untargeted_mode_instead

        try:
            swap = untargeted_mode_instead(decision, list(option_ids or []), game_state)
        except Exception as error:
            logger.debug("modal switch check failed: %s", error, exc_info=True)
            return option_ids
        if swap is None:
            return option_ids
        logger.warning("Modal switch: %s", swap[1])
        return [swap[0]]

    def _try_typed_decision_path(
        self, game_state: dict[str, Any], trigger: str, depth: int = 0
    ) -> bool | dict[str, Any] | None:
        """Handle interactive requests via the typed PendingDecision pipeline.

        A combat request hands its synchronized board back to the strategic planner.

        Returns True/False when the path owned the decision (submitted /
        definitively failed), or None to fall through to the legacy path
        (no bridge, unmapped family, no options). ``depth`` bounds the
        post-cast priority chain (bug #206): each shouldStop play can hand
        priority straight back to us with a fresh request, which this path
        then answers itself.
        """
        if self._config.dry_run:
            return None
        if not (self._gre_bridge.connected or self._gre_bridge.connect()):
            return None
        try:
            poll = self._gre_bridge.get_pending_actions() or {}
        except Exception as e:
            logger.debug(f"typed-decision poll failed: {e}")
            self._state = AutopilotState.IDLE
            return True

        # A connected bridge owns decision freshness. Between an accepted
        # optional effect and its Search dialog it can briefly have no pending
        # request. Falling into legacy planning here replays the old Accept
        # menu and can strand the new Search as manual-required.
        if not poll or poll.get("ok") is False or poll.get("has_pending") is False:
            if poll.get("has_pending") is False and poll.get("ok") is not False:
                self._request_tracker.observe(None)
            self._state = AutopilotState.IDLE
            return True

        from arenamcp.decisions import (
            build_pending_decision,
            is_zone_selection_request,
            native_sole_pass_request,
            select_n_needs_arena_default,
            submit_option,
        )
        from arenamcp.request_tracker import decision_fingerprint

        # Plan on a board at least as new as the request we would answer.
        caught_up = self._await_log_catch_up(poll, game_state)
        if caught_up is None:
            self._state = AutopilotState.IDLE
            return True
        # The freshly observed request may differ from the queued trigger's
        # snapshot (OptionalAction -> Search is a common ETB transition).
        # Keep the planner's context aligned with its actual typed option set.
        game_state = dict(caught_up)
        game_state.pop("_native_sole_pass_request", None)
        sole_pass = native_sole_pass_request(poll)
        enrich_snapshot_from_pending_response(game_state, poll, bridge_connected=True)
        self._progress_game_state = game_state
        if self._wait_for_sideboard(game_state):
            return True
        if self._observe_decision_progress(poll, game_state):
            return True

        def _resolve_instance(iid: int) -> str:
            for zone in (
                "hand",
                "battlefield",
                "stack",
                "graveyard",
                "command",
                "exile",
                "library_visible",
                "pending_selection_objects",
            ):
                for c in game_state.get(zone) or []:
                    if isinstance(c, dict) and int(c.get("instance_id") or 0) == iid:
                        return str(c.get("name") or "")
            return ""

        from arenamcp.mana import haste_relay_mana_sources

        mana_source_ids = haste_relay_mana_sources(game_state)
        decision = build_pending_decision(
            poll,
            resolve_instance=_resolve_instance,
            mana_source_ids=mana_source_ids,
            game_state=game_state,
        )
        from arenamcp.card_name_choice import is_card_name_request

        if decision is None and is_card_name_request(poll):
            self._pause_for_manual("Card-name choices are unavailable — choose a name in Arena", game_state)
            return True
        if poll.get("payment_selection") and self._should_decline_optional_cost(game_state):
            return None
        if poll.get("payment_selection") and decision is None:
            self._pause_for_manual(
                "Non-mana payment choices are incomplete — select payment manually", game_state
            )
            return True
        if poll.get("payment_selection"):
            game_state = {**game_state, "_payment_selection_approved": True}
        # Feed the tracker the current decision (or None) so any in-flight
        # submission settles as ADVANCED/REJECTED before we act.
        from arenamcp.request_tracker import request_window

        fp = decision_fingerprint(decision) if decision else None
        self._request_tracker.observe(fp, request_window(game_state))
        if decision is None or decision.request_type not in self._TYPED_DECISION_FAMILIES:
            if (game_state.get("decision_context") or {}).get("type") in {
                "declare_attackers",
                "declare_blockers",
            }:
                return game_state
            return None
        assert fp is not None
        if self._typed_request_handed_to_user(decision, fp, game_state):
            # MANUAL REQUIRED was already declared for this very request.
            # 2026-10-18 20:49:09/20:49:11: the backstop re-forced the window
            # 0.2 s after the stand-down, the board-based given-up check did
            # not match, and the same choice was re-planned (a second LLM
            # call), refused and announced again with a second Oops incident.
            # The decision watchdog still answers it before Arena's clock ends.
            logger.debug("typed-decision: %s already handed to the user; standing by", decision.request_type)
            self._state = AutopilotState.PAUSED
            return True
        if self._wait_for_search_identities(decision, game_state):
            return True
        if depth > self._MAX_POST_CAST_PRIORITY_HOPS:
            still_mechanical = (
                decision.request_type in self._MECHANICAL_SUBSTEP_REQUEST_TYPES
                or self._is_sole_pass_decision(decision)
                or self._is_mechanical_own_stack_pass(decision, game_state)
            )
            if not still_mechanical:
                logger.warning(
                    "post-cast priority: request drifted to non-mechanical %s at hop %s/%s; "
                    "yielding to the watchdog",
                    decision.request_type,
                    depth,
                    self._MAX_MECHANICAL_POST_CAST_HOPS,
                )
                self._state = AutopilotState.IDLE
                return True
        if decision.request_type == "ActionsAvailable":
            from arenamcp.play_safety import filter_play_options

            decision = filter_play_options(decision, game_state)
            kept = tuple(
                o
                for o in decision.options
                if not (
                    o.meta.get("actionType") == "ActionType_Activate"
                    and self._activation_exhausted(
                        game_state,
                        int(o.meta.get("instanceId") or 0),
                        self._activation_source_name(o.label),
                    )
                )
            )
            if len(kept) != len(decision.options):
                logger.info(
                    "Repeat-activation guard: hiding %s until useful progress",
                    [o.label for o in decision.options if o not in kept],
                )
                decision = dataclasses.replace(decision, options=kept)
            withheld = [
                o
                for o in decision.options
                if o.meta.get("actionType") in self._SELF_CANCEL_KINDS
                and self._self_cancel_withheld(
                    game_state,
                    o.meta["actionType"],
                    int(o.meta.get("instanceId") or 0),
                    int(o.meta.get("abilityGrpId") or 0),
                    self._typed_play_name(game_state, o),
                )
            ]
            if withheld:
                logger.info(
                    "Self-cancel guard: hiding %s for the rest of the turn", [o.label for o in withheld]
                )
                decision = dataclasses.replace(
                    decision, options=tuple(o for o in decision.options if o not in withheld)
                )
            decision = self._label_sibling_activations(decision)

        if not self._request_tracker.may_submit(fp):
            if self._request_tracker.exhausted(fp):
                # Let the semantic guard's time gate settle before capturing;
                # the request cap still prevents a fourth submission meanwhile.
                if self._progress_guard.snapshot()["attempts"] >= 3:
                    self._state = AutopilotState.IDLE
                    return True
                # Answered MAX times without the game advancing — a human
                # is needed. Declare once (sets the given-up window) and
                # own the trigger so coaching doesn't replan it either.
                self._pause_for_manual(
                    f"{decision.request_type} not accepted after "
                    f"{self._request_tracker.MAX_SUBMISSIONS_PER_REQUEST} "
                    "submissions",
                    game_state,
                )
                return True
            # A submission is in flight — give it time to settle.
            logger.debug(
                "typed-decision: submission in flight for %s; waiting",
                decision.request_type,
            )
            self._state = AutopilotState.IDLE
            return True

        if decision.request_type == "ActionsAvailable" and self._wrap_up_with_pass(
            decision, fp, game_state, poll, trigger
        ):
            return True

        # Typed priority/target/search decisions must receive the same evolving
        # strategy as the legacy planner. Use the caught-up state and keep the
        # strategic model request off the tactical deadline.
        self._refresh_game_plan(game_state)

        # #711: capture which game this decision answers before the model
        # call; an accepted concession or a new game must still be visible
        # after it returns.
        pre_game_key = None
        key_fn = getattr(self, "_game_key_fn", None)
        if callable(key_fn):
            try:
                pre_game_key = key_fn(game_state.get("match_id"))
            except Exception as e:
                logger.debug(f"pre-plan game key capture failed: {e}")

        corr_id = f"req_{uuid.uuid4().hex[:12]}"
        cancel = threading.Event()
        cancel._cancel_source = "request_changed"
        unwatch = self._cancel_on_request_change(decision, fp, cancel, game_state=game_state)
        set_cancel = getattr(self._planner, "set_decision_cancel_event", None)
        set_corr = getattr(self._planner, "set_decision_correlation_id", None)
        if callable(set_cancel):
            set_cancel(cancel)
        if callable(set_corr):
            set_corr(corr_id)
        try:
            if decision.request_type == "SelectN" and decision.max_select == 0:
                # A look selection ("Click OK to continue") has one legal answer:
                # select nothing. 2026-10-20 13:52:03 the model, told to pick one,
                # chose the revealed Plains and every answer was refused.
                option_ids = []
            else:
                # Planning and terminal checks must observe the same state.
                # The witness belongs only to this call and its original poll.
                if sole_pass is not None:
                    game_state["_native_sole_pass_request"] = sole_pass
                self._preempt_background_plan_for_decision()
                option_ids = self._planner.plan_decision_options(decision, game_state)
        finally:
            game_state.pop("_native_sole_pass_request", None)
            if callable(set_corr):
                set_corr(None)
            if callable(set_cancel):
                set_cancel(None)
            unwatch()
        if cancel.is_set():
            logger.info(
                "typed-decision: request changed during planning; model call cancelled, yielding (correlation_id=%s)",
                corr_id,
            )
            self._state = AutopilotState.IDLE
            return True
        # #711: the game can end while this decision is being planned. Check
        # the cheap authoritative signals before any fallback, decline,
        # cancel, pass or submission below.
        boundary = self._typed_boundary_reason((game_state,), pre_game_key)
        if boundary:
            self._discard_typed_plan(decision, option_ids, boundary)
            return True
        self._emit_turn_plan_payload()
        self._note_typed_fallback()
        if decision.request_type == "CastingTimeOptions":
            option_ids = self._untargeted_mode_for_no_kill(decision, game_state, option_ids)
        if decision.request_type == "Group" and (
            len(option_ids) != decision.min_select or not decision.selection_is_valid(option_ids)
        ):
            return None
        from arenamcp.action_planner import DECLINE_DECISION

        if self._abort_event.is_set():
            self._state = AutopilotState.IDLE
            return True
        try:
            fresh_poll = self._gre_bridge.get_pending_actions() or {}
            fresh_decision = build_pending_decision(
                fresh_poll,
                resolve_instance=_resolve_instance,
                mana_source_ids=mana_source_ids,
                game_state=game_state,
            )
        except Exception as exc:
            logger.info("typed-decision: cannot revalidate request after planning: %s", exc)
            self._state = AutopilotState.IDLE
            return True
        fresh_fp = decision_fingerprint(fresh_decision) if fresh_decision else None
        if (
            fresh_fp != fp
            or fresh_decision.request_id != decision.request_id
            # A newly offered mana action can disappear from the typed menu while
            # the request ID and fingerprint stay equal. Recheck the raw evidence.
            or (sole_pass is not None and native_sole_pass_request(fresh_poll) != sole_pass)
        ):
            self._request_tracker.observe(fresh_fp, request_window(game_state))
            logger.info(
                "typed-decision: request changed during planning; yielding for a fresh decision (correlation_id=%s)",
                corr_id,
            )
            self._state = AutopilotState.IDLE
            return True
        if self._abort_event.is_set():
            self._state = AutopilotState.IDLE
            return True
        # #711: the re-polled request can still be the same fingerprint while
        # the game behind it has ended (accepted concession, next game). The
        # poll itself is authoritative for an intermission request.
        boundary = self._typed_boundary_reason((game_state,), pre_game_key, fresh_poll)
        if boundary:
            self._discard_typed_plan(decision, option_ids, boundary)
            return True

        if option_ids == [DECLINE_DECISION]:
            # Safe move is to not take this window at all (e.g. harmful
            # targeting whose only legal candidates are our own permanents).
            if decision.can_cancel and self._progress_bridge(game_state, poll=fresh_poll).cancel_action():
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    f"typed-decision {decision.request_type}: declined (cancel)",
                )
                if decision.request_type != "ActionsAvailable":
                    self._undo_activation_after_cancel(game_state, f"{decision.request_type} cancelled")
                    self._withhold_after_self_cancel(game_state, f"{decision.request_type} cancelled")
                self._record_autopilot_decision(
                    game_state,
                    trigger,
                    action_type="decision",
                    summary=f"declined {decision.request_type} (no safe choice)",
                )
                self._state = AutopilotState.IDLE
                return True
            blind_key = (fp, request_window(game_state))
            attempted = getattr(self, "_blind_select_n_auto_responded", None)
            if (
                select_n_needs_arena_default(decision)
                and not is_zone_selection_request(fresh_poll)
                and (attempted is None or blind_key not in attempted)
                and self._request_tracker.rejections(fp) == 0
                and self._progress_bridge(game_state, poll=fresh_poll).auto_respond()
            ):
                # A selection whose every legal answer includes objects nobody
                # can identify (eedf1ae3 2026-11-09 23:26:45: 85 unidentified
                # "Option NNN" choices after Etali's Favor's discover 3; the
                # capture records no zone for them). The request cannot be
                # cancelled, so declining outright would stall; Arena's own
                # default is a legal, completed answer — the same fallback the
                # stuck-window escape trusts. Record both the tracker submit
                # and a per-(fp, window) one-shot guard so a rejected AutoResp
                # (FailureReason_UnexpectedMessage) or transient empty poll
                # never loops (bug_20261122_000617).
                if attempted is not None:
                    if len(attempted) >= 32:
                        attempted.clear()
                    attempted.add(blind_key)
                self._request_tracker.note_submitted(fp, request_window(game_state))
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    f"typed-decision {decision.request_type}: Arena's default (no identified options)",
                )
                self._record_autopilot_decision(
                    game_state,
                    trigger,
                    action_type="decision",
                    summary=(
                        f"answered {decision.request_type} with Arena's default (no identified options)"
                    ),
                )
                self._state = AutopilotState.IDLE
                return True
            self._hand_typed_request_to_user(decision, fp, game_state, fresh_poll)
            self._pause_for_manual(
                f"{decision.request_type}: no safe automatic choice — pick manually",
                game_state,
            )
            return True
        # Search may find nothing; an "up to N" SelectTargets may take no
        # (more) targets — the planner answers that way when the only
        # candidates would hurt us or have a ward we cannot pay.
        empty_selection = (
            not option_ids
            and (
                decision.request_type in {"Search", "SelectTargets"}
                or (
                    decision.request_type == "SelectN"
                    and (decision.max_select == 0 or decision.min_select == 0)
                )
            )
            and decision.selection_is_valid([])
        )
        if (not option_ids and not empty_selection) or any(
            decision.find(option_id) is None for option_id in option_ids
        ):
            if poll.get("payment_selection"):
                self._pause_for_manual(
                    "No valid automatic non-mana payment — select payment manually", game_state
                )
                return True
            self._state = AutopilotState.IDLE
            return True

        labels = [(decision.find(oid).label if decision.find(oid) else oid) for oid in option_ids]
        bridge = self._progress_bridge(game_state, poll=fresh_poll)
        if submit_option(bridge, decision, option_ids, sole_pass_request=sole_pass):
            # A nested post-cast decision can finish without returning to the
            # outer coaching loop. Count actual submitted decisions as progress,
            # not polling/model tokens, so a genuinely stuck call still warns.
            progress = getattr(self, "_decision_progress_fn", None)
            if progress is not None:
                try:
                    progress()
                except Exception as error:
                    logger.debug("Decision progress callback failed: %s", error)
            # A previous transient "unidentified Search" manual hold must not
            # disable the retry/verification backstop for this later submission.
            # The request tracker still requires Arena to advance and caps retries.
            self._given_up_semantics = None
            self._given_up_window_sig = None
            self._request_tracker.note_submitted(fp, request_window(game_state))
            if decision.request_type == "ActionsAvailable":
                # A new priority action supersedes the last play's attribution.
                self._last_typed_play = None
            for oid in option_ids:
                opt = decision.find(oid)
                if opt is not None and decision.request_type == "ActionsAvailable":
                    self._note_typed_play(game_state, opt)
                if opt is not None and opt.meta.get("actionType") == "ActionType_Activate":
                    self._note_activation(
                        game_state,
                        int(opt.meta.get("instanceId") or 0),
                        self._activation_source_name(opt.label),
                    )
            for label in labels:
                clean_name = str(label or "").strip().lower()
                for prefix in (
                    "cast ",
                    "play land: ",
                    "play ",
                    "activate ability: ",
                    "activate: ",
                    "activate ",
                ):
                    if clean_name.startswith(prefix):
                        clean_name = clean_name[len(prefix) :].strip()
                        break
                clean_name = clean_name.split("[")[0].strip()
                if clean_name:
                    self._recent_bot_submissions.append((time.monotonic(), clean_name))
            del self._recent_bot_submissions[:-24]
            get_evidence = getattr(self._planner, "get_decision_evidence", None)
            evidence = get_evidence(decision, game_state, option_ids) if callable(get_evidence) else {}
            evidence = evidence if isinstance(evidence, dict) else {}
            reasoning = evidence.get("reasoning", "")
            reasoning = reasoning if isinstance(reasoning, str) else ""
            explanation = " ".join(ActionPlanner._humanize_legal_action(label) for label in labels)
            if decision.request_type in ("Search", "SearchFromGroups"):
                explanation = f"Choose {', '.join(labels)}." if labels else "Find no cards."
            elif decision.request_type == "SelectTargets" and not labels:
                explanation = "Choose no targets."
            elif decision.request_type == "CastingTimeOptions":
                # "Done" casts the spell; read as a pass it was spoken "Passing" (ledger #119).
                from arenamcp.casting_options import casting_option_speech

                explanation = casting_option_speech(decision, option_ids, game_state) or explanation
            from arenamcp.narration import submission_narration

            explanation = submission_narration(explanation, reasoning)
            try:
                from arenamcp.match_packets import get_current_packet

                packet = get_current_packet()
                if packet:
                    trace = evidence.get("trace")
                    packet.add_decision(
                        decision,
                        option_ids,
                        trace=trace or None,
                        explanation=explanation,
                        game_state=game_state,
                    )
            except Exception as e:
                logger.warning(f"MatchPacket: failed to record decision: {e}")
            self._log_execution_path(
                ExecutionPath.GRE_AWARE,
                f"typed-decision {decision.request_type}: {explanation}",
            )
            self._notify(
                "AUTOPILOT",
                explanation,
            )
            from arenamcp.commentary.rationale import remember_explanation

            remember_explanation(self, decision, option_ids, explanation, game_state)
            if (
                reasoning
                and decision.request_type == "ActionsAvailable"
                and self._config.enable_tts_preview
                and getattr(self._config, "autoplay_speech", "actions") == "actions"
                and self._speak_fn
                and (option_ids != ["pass"] or self._should_speak_pass_plan(game_state))
            ):
                try:
                    self._speak_fn(explanation, False)
                except Exception as error:
                    logger.debug("Typed-decision speech failed: %s", error)
            self._actions_executed += 1
            self._last_exec_success_ts = time.time()
            if decision.request_type == "ActionsAvailable" and self._submitted_should_stop(
                fresh_poll, option_ids
            ):
                # Arena holds priority for us after this action (shouldStop):
                # a fresh request addressed to our seat follows. #206: the
                # bridge reported the old decision cleared and never surfaced
                # it — poll for it here instead of going silent for 45 s.
                self._surface_post_cast_priority(decision, option_ids, fresh_poll, game_state, trigger, depth)
            # A chained target/payment request can require manual intervention.
            # Do not erase its PAUSED state after the outer cast succeeded: the
            # dwell reporter must not call the still-pending request resolved.
            if self._state != AutopilotState.PAUSED:
                self._state = AutopilotState.IDLE
            return True
        if self._abort_event.is_set():
            return True
        if sole_pass is not None:
            # The native proof expired or submission was uncertain. Let the next
            # cycle read the current window instead of retrying via the legacy path.
            self._state = AutopilotState.IDLE
            return True
        if decision.request_type in {"SelectN", "Group"}:
            # #341: triggered-ability SelectN advanced to scry between the
            # final poll and submission. Reusing that failed choice in the
            # legacy planner poisoned the new Group window and paused it.
            # Own this trigger when it expired; the next cycle plans the
            # current request with its own ids and destination semantics.
            try:
                latest = self._gre_bridge.get_pending_actions() or {}
                current = build_pending_decision(latest, resolve_instance=_resolve_instance)
            except Exception as exc:
                logger.info("typed-decision: cannot revalidate failed selection: %s", exc)
                self._state = AutopilotState.IDLE
                return True
            current_fp = decision_fingerprint(current) if current else None
            if current_fp != fp or current.request_id != decision.request_id:
                self._request_tracker.observe(current_fp, request_window(game_state))
                logger.info(
                    "typed-decision: %s moved on after failed submit; yielding", decision.request_type
                )
                self._state = AutopilotState.IDLE
                return True
        if poll.get("payment_selection"):
            self._pause_for_manual("Non-mana payment submission failed — select payment manually", game_state)
            return True
        if decision.request_type == "SelectTargets":
            # A failed submission against a request that has since moved on
            # (answered by the player's own click, or advanced by our first
            # slot) is stale, not a bridge gap: re-plan the live one. Seam Rip
            # 2026-10-18 18:26:12 — the player clicked the only target 40 ms
            # before our submit, and MANUAL REQUIRED was announced for a
            # resolved spell.
            # The bridge can also tell that the player answered first while the
            # request is still pending (its OnSubmit spent, the GRE's reply not
            # in yet): Silkguard 21:15:30, the reply took 1.7 s.
            answered = getattr(self._gre_bridge, "last_targets_answered_by_player", False) is True
            latest = self._gre_bridge.get_pending_actions() or {}
            current = build_pending_decision(latest, resolve_instance=_resolve_instance)
            if current is None or current.request_id != decision.request_id or answered:
                logger.info(
                    "typed-decision: SelectTargets %s after a failed submit; yielding",
                    "was answered by the player" if answered else "moved on",
                )
                self._request_tracker.observe(decision_fingerprint(current) if current else None)
                self._state = AutopilotState.IDLE
                return True
            if not option_ids:
                self._pause_for_manual(
                    "SelectTargets: choose no targets manually — the bridge could not submit an empty selection",
                    game_state,
                )
                return True
            self._pause_for_manual("Target selection was not verified — check targets manually", game_state)
            return True
        if decision.request_type in {"OptionalAction", "CastingTimeOptions"}:
            latest = self._gre_bridge.get_pending_actions() or {}
            current = build_pending_decision(latest, game_state=game_state)
            if current is None or current.request_id != decision.request_id:
                self._request_tracker.observe(decision_fingerprint(current) if current else None)
                self._state = AutopilotState.IDLE
                return True
            self._pause_for_manual(
                f"{decision.request_type}: submission was not accepted; choose manually", game_state
            )
            return True
        logger.info(
            "typed-decision submit failed for %s (%s); falling back to legacy path",
            decision.request_type,
            option_ids,
        )
        return None

    @staticmethod
    def _submitted_should_stop(poll: dict[str, Any], option_ids: list[str]) -> bool:
        """Whether a submitted ActionsAvailable option carries Arena's ``shouldStop``.

        ``shouldStop`` on the raw action means Arena keeps priority with us
        once the action resolves: a fresh request addressed to our seat
        follows (bug #206). The typed options' meta does not carry it, so
        read it straight off the poll that was submitted against.
        """
        actions = poll.get("actions") or []
        for option_id in option_ids:
            if not str(option_id).startswith("idx:"):
                continue
            try:
                index = int(str(option_id).split(":", 1)[1])
            except ValueError:
                continue
            if 0 <= index < len(actions) and actions[index].get("shouldStop"):
                return True
        return False

    @staticmethod
    def _is_sole_pass_decision(decision: Any) -> bool:
        """True when an ActionsAvailable window offers only a non-cancellable Pass action."""
        options = getattr(decision, "options", ()) or ()
        if (
            getattr(decision, "request_type", None) != "ActionsAvailable"
            or len(options) != 1
            or options[0].option_id != "pass"
            or getattr(decision, "can_pass", False) is not True
            or getattr(decision, "can_cancel", False) is not False
        ):
            return False
        try:
            return bool(decision.selection_is_valid(["pass"]))
        except Exception:
            return False

    def _is_mechanical_own_stack_pass(self, decision: Any, state: dict[str, Any]) -> bool:
        """Side-effect-free check matching NN3 own-stack continuation for post-cast priority."""
        if (
            getattr(decision, "request_type", None) != "ActionsAvailable"
            or getattr(decision, "can_pass", False) is not True
            or getattr(decision, "can_cancel", False) is not False
            or decision.find("pass") is None
            or not isinstance(state, dict)
            or not state.get("stack")
        ):
            return False
        try:
            from arenamcp.action_planner import _lethal_this_turn, own_stack_only
            from arenamcp.decision_memory import _TURN_STEPS, lethal_reach, turn_window
            from arenamcp.play_safety import (
                aura_waits_for_creature,
                find_source,
                own_stack_reserved_option,
            )

            if not own_stack_only(decision, state):
                return False
            combat_windows = {
                _TURN_STEPS.index(step)
                for step in (
                    "begincombat",
                    "declareattack",
                    "declareblock",
                    "firststrikedamage",
                    "combatdamage",
                    "endcombat",
                )
            }
            window = turn_window(state)
            phase = str((state.get("turn") or {}).get("phase") or "").lower()
            if (
                (window is not None and window in combat_windows)
                or "combat" in phase
                or any(
                    isinstance(card, dict) and (card.get("is_attacking") or card.get("is_blocking"))
                    for card in state.get("battlefield") or []
                )
            ):
                return False
            if _lethal_this_turn(state) is True or lethal_reach(decision, state) is not None:
                return False
            payable = [o for o in decision.options if o.option_id != "pass" and o.payable is not False]
            if not payable:
                return True
            planner = getattr(self, "_planner", None)
            step_source = getattr(planner, "_plan_step_source", None) if planner is not None else None
            raw_step = step_source(state) if callable(step_source) else None
            is_real_step_source = callable(step_source) and (raw_step is None or isinstance(raw_step, dict))
            plan_step = raw_step if isinstance(raw_step, dict) else None
            plan_text_fn = getattr(planner, "_plan_text_now", None) if planner is not None else None
            raw_text = (
                plan_text_fn(state)
                if callable(plan_text_fn)
                else (getattr(planner, "_game_plan", "") if planner is not None else "")
            )
            plan_text = raw_text if isinstance(raw_text, str) else ""
            for option in payable:
                card = find_source(state, option.meta or {})
                why = own_stack_reserved_option(
                    option,
                    card,
                    state,
                    plan_step=plan_step,
                    plan_text=plan_text,
                    step_source_active=is_real_step_source,
                )
                if (
                    not why
                    and (option.meta or {}).get("actionType") == "ActionType_Cast"
                    and aura_waits_for_creature(state, card)
                ):
                    why = "waiting for our creature to resolve before casting its Aura"
                if not why:
                    return False
            return True
        except Exception:
            return False

    def _surface_post_cast_priority(
        self,
        decision: Any,
        option_ids: list[str],
        poll: dict[str, Any],
        game_state: dict[str, Any],
        trigger: str,
        depth: int = 0,
    ) -> None:
        """After our own shouldStop play, watch for the priority Arena hands back.

        Bug #206 (2026-10-20 17:30): the cast was accepted, the bridge
        reported ``decision cleared`` — and never surfaced the follow-up
        priority request. Nothing re-triggered the autopilot, no coach line
        appeared for 45 s and Arena's NonActivePlayer rope auto-passed the
        window. Poll the bridge directly until a new request appears (then
        decide on it immediately) or the window closes; every loop is bounded.
        """
        from arenamcp.decisions import build_pending_decision
        from arenamcp.request_tracker import decision_fingerprint

        answered_fp = decision_fingerprint(decision)
        deadline = time.monotonic() + self._POST_CAST_PRIORITY_POLL_S
        while time.monotonic() < deadline and not self._abort_event.is_set():
            time.sleep(self._POST_CAST_PRIORITY_POLL_INTERVAL_S)
            try:
                latest = self._gre_bridge.get_pending_actions() or {}
            except Exception as error:
                logger.debug("post-cast priority poll failed: %s", error)
                continue
            if latest.get("ok") is False:
                continue
            if not latest.get("has_pending"):
                # Priority moved on (the stack resolved past us, or the
                # opponent is responding): nothing to surface.
                logger.info("post-cast priority: window closed with no follow-up request")
                return
            try:
                live = build_pending_decision(
                    latest,
                    resolve_instance=lambda _iid: "",
                    mana_source_ids=frozenset(
                        o.meta["instanceId"] for o in decision.options if o.meta.get("hasteRelayMana")
                    ),
                )
            except Exception as error:
                logger.debug("post-cast priority decision build failed: %s", error)
                continue
            if live is None:
                # A declaration/payment family handled by the outer loop is
                # already waiting. Do not consume the full six-second poll.
                if latest.get("request_type") != decision.request_type:
                    logger.info("post-cast priority: yielding to %s", latest.get("request_type"))
                    return
                continue
            if live.request_id == decision.request_id and decision_fingerprint(live) == answered_fp:
                # The request we just answered, still winding down.
                continue
            logger.info(
                "post-cast priority: new %s request surfaced after our shouldStop play",
                live.request_type,
            )
            state: dict[str, Any] | None = None
            beyond_primary_limit = depth + 1 > self._MAX_POST_CAST_PRIORITY_HOPS
            if beyond_primary_limit:
                if depth + 1 > self._MAX_MECHANICAL_POST_CAST_HOPS:
                    logger.warning(
                        "post-cast priority: mechanical hop limit (%s/%s) reached; leaving %s to the watchdog",
                        depth + 1,
                        self._MAX_MECHANICAL_POST_CAST_HOPS,
                        live.request_type,
                    )
                    return
                substep = live.request_type in self._MECHANICAL_SUBSTEP_REQUEST_TYPES
                sole_pass = self._is_sole_pass_decision(live)
                stack_pass_candidate = (
                    live.request_type == "ActionsAvailable"
                    and live.can_pass is True
                    and live.can_cancel is False
                    and live.find("pass") is not None
                )
                if not (substep or sole_pass or stack_pass_candidate):
                    logger.warning(
                        "post-cast priority: primary hop limit (%s) reached for non-mechanical %s (hop %s); "
                        "leaving to the watchdog",
                        self._MAX_POST_CAST_PRIORITY_HOPS,
                        live.request_type,
                        depth + 1,
                    )
                    return
            # Decide on a fresh snapshot: the request tracker settles the
            # previous submission against the game window (turn/phase/stack),
            # and a stale pre-cast board would read the follow-up request as
            # "the same request still in flight" and wait instead of acting.
            try:
                state = self._get_game_state()
            except Exception as error:
                logger.debug("post-cast priority fresh snapshot failed: %s", error)
                state = None
            if not isinstance(state, dict) or not state:
                # The cast may have changed mana, targets, or the board. Do
                # not plan a new request against the pre-cast snapshot.
                logger.warning("post-cast priority: fresh snapshot unavailable; yielding for a fresh poll")
                return
            if beyond_primary_limit and not (substep or sole_pass):
                caught_up = self._await_log_catch_up(latest, state)
                if caught_up is None:
                    logger.warning(
                        "post-cast priority: log catch-up unavailable before mechanical stack check; "
                        "yielding to the watchdog"
                    )
                    return
                state = dict(caught_up)
            enrich_snapshot_from_pending_response(
                state, latest, bridge_connected=getattr(self._gre_bridge, "connected", False)
            )
            if beyond_primary_limit:
                if not (substep or sole_pass) and not self._is_mechanical_own_stack_pass(live, state):
                    logger.warning(
                        "post-cast priority: primary hop limit (%s) reached for non-mechanical %s (hop %s); "
                        "leaving to the watchdog",
                        self._MAX_POST_CAST_PRIORITY_HOPS,
                        live.request_type,
                        depth + 1,
                    )
                    return
                logger.info(
                    "post-cast priority: continuing mechanical %s at hop %s/%s",
                    live.request_type,
                    depth + 1,
                    self._MAX_MECHANICAL_POST_CAST_HOPS,
                )
            else:
                self._notify("AUTOPILOT", "Holding priority — deciding on the next play.")
            self._progress_game_state = state
            try:
                self._try_typed_decision_path(state, trigger, depth=depth + 1)
            except Exception as error:
                logger.warning("post-cast priority re-decide failed: %s", error, exc_info=True)
            return
        logger.warning(
            "post-cast priority: no follow-up request within %.1fs of our shouldStop play "
            "(the decision watchdog backs this up)",
            self._POST_CAST_PRIORITY_POLL_S,
        )

    def log_priority_request(self, game_state: dict[str, Any] | None) -> dict[str, Any] | None:
        """A stand-in pending request read from Player.log while the bridge is quiet.

        Bug #206 (2026-10-20 17:30): after our own shouldStop cast the bridge
        reported the old decision cleared and never surfaced Arena's follow-up
        priority request; the decision watchdog — fed only bridge requests —
        stood down and Arena's NonActivePlayer rope ended the game 45 s later.
        When Player.log says the decision is ours (``turn.decision_player``
        == our seat) and our timer is ticking, Arena is waiting on us whether
        or not the bridge sees a request: hand the watchdog a minimal
        synthetic request so it can escalate (re-plan, then a loud MANUAL
        REQUIRED) instead of going silent. Requires some sign of a live
        window (a pending decision in the log, or anything on the stack);
        returns None when any signal is missing.
        """
        if not isinstance(game_state, dict) or game_state.get("match_ended"):
            return None
        if not getattr(self._gre_bridge, "connected", False):
            return None
        turn = game_state.get("turn") or {}
        seat = game_state.get("local_seat_id") or next(
            (p.get("seat_id") for p in game_state.get("players") or [] if p.get("is_local")), None
        )
        if not seat:
            return None
        decision_player = int(turn.get("decision_player") or 0)
        priority_player = int(turn.get("priority_player") or 0)
        if decision_player:
            if decision_player != seat:
                return None
        elif priority_player != seat:
            return None
        pending = game_state.get("pending_decision")
        stack = game_state.get("stack") or []
        if not pending and not stack:
            # Quiet priority with nothing to answer: no window to lose.
            return None
        from arenamcp.decision_clock import seconds_remaining

        if seconds_remaining(game_state.get("timer_state"), seat) is None:
            return None
        # Synthetic identity controls escalation only, never submission.
        # Unrelated game-state updates cannot renew a missing request's clock.
        msg_id = repr(
            (
                game_state.get("match_id"),
                game_state.get("game_number"),
                turn.get("turn_number"),
                turn.get("phase"),
                turn.get("step"),
                seat,
            )
        )
        return {
            "has_pending": True,
            "request_type": "ActionsAvailable",
            "request_class": "",
            "game_state_id": 0,
            "msg_id": msg_id,
            "actions": [],
            "_log_derived": True,
        }

    def _wait_for_bridge_reconnect(self) -> bool:
        """Briefly wait for the GRE bridge plugin to reconnect.

        In bridge-only mode the bridge is the sole execution path; when it
        drops (MTGA scene transition, Python server restart) the plugin's
        reconnect loop comes back within ~0.2-2s. Waiting here converts a
        transient drop into a successful submit instead of a per-action
        MANUAL REQUIRED cascade.

        Returns True only if the bridge is connected on exit. After an
        unsuccessful wait, further waits are skipped for
        ``bridge_reconnect_wait_cooldown`` seconds so a genuinely dead
        plugin (e.g. BepInEx not injected) doesn't slow every action.
        """
        if self._config.dry_run or not self._config.bridge_only_when_connected:
            return False
        wait_budget = self._config.bridge_reconnect_wait
        if wait_budget <= 0:
            return False
        if getattr(self._gre_bridge, "connected", False):
            return True
        now = time.monotonic()
        if now - self._last_bridge_wait_failed_at < self._config.bridge_reconnect_wait_cooldown:
            return False
        self._notify(
            "AUTOPILOT",
            f"Bridge offline — waiting up to {wait_budget:.0f}s for the plugin to reconnect...",
        )
        deadline = now + wait_budget
        while time.monotonic() < deadline and not self._abort_event.is_set():
            try:
                if self._gre_bridge.connected or self._gre_bridge.connect():
                    logger.info("Bridge reconnected during wait; retrying via bridge")
                    return True
            except Exception as e:
                logger.debug(f"Bridge reconnect attempt failed: {e}")
            time.sleep(0.25)
        self._last_bridge_wait_failed_at = time.monotonic()
        from arenamcp.platform_integration import bridge_offline_hint

        logger.warning(
            "Bridge still offline after %.1fs wait. %s",
            wait_budget,
            bridge_offline_hint(),
        )
        return False

    # --- State Verification ---

    def _verify_action(self, action: GameAction, pre_state: dict[str, Any]) -> bool:
        """Verify that an action caused the expected state change.

        Polls game state for up to verification_timeout seconds.

        Args:
            action: The action that was executed.
            pre_state: Game state snapshot from before the action.

        Returns:
            True if state changed as expected.
        """
        card_name = action.card_name.lower() if action.card_name else ""
        pre_pending = pre_state.get("pending_decision")
        pre_bridge_state_id = int(pre_state.get("_bridge_game_state_id", 0) or 0)
        bridge_state_authoritative = pre_bridge_state_id > 0
        last_post_state: dict[str, Any] | None = None

        # MTGA needs a moment to process the action and update the log: a
        # fixed post_action_delay sleep. With a bridge game_state_id to watch
        # (the only proof the bridge path accepts), the advance is polled for
        # every 30 ms during that window instead (it shows up in ~25 ms), then
        # every 150 ms; the overall deadline is unchanged. Log-diff checks
        # keep the initial sleep: the log trails the action.
        fast_until = time.time() + self._config.post_action_delay
        if not bridge_state_authoritative:
            time.sleep(self._config.post_action_delay)
        deadline = fast_until + self._config.verification_timeout
        poll_interval = 0.15

        while time.time() < deadline:
            try:
                post_state = self._get_game_state()
                last_post_state = post_state

                post_bridge_state_id = int(post_state.get("_bridge_game_state_id", 0) or 0)
                if (
                    post_bridge_state_id
                    and pre_bridge_state_id
                    and post_bridge_state_id != pre_bridge_state_id
                ):
                    logger.info(
                        "Action verified: bridge game_state_id advanced (%s -> %s)",
                        pre_bridge_state_id,
                        post_bridge_state_id,
                    )
                    return True

                if bridge_state_authoritative:
                    time.sleep(self._VERIFY_FAST_POLL_S if time.time() < fast_until else poll_interval)
                    continue

                # Consecutive damage requests retain the same display label.
                # A newer log request for entirely different assigners proves
                # progress; changed amounts/targets on the same assigner do not.
                if action.action_type == ActionType.ASSIGN_DAMAGE:
                    from arenamcp.damage_assignment import log_assigners

                    def assigner_ids(state):
                        return {
                            a.get("instanceId")
                            for a in log_assigners(state.get("decision_context"))
                            if isinstance(a.get("instanceId"), int) and a["instanceId"] > 0
                        }

                    before_ids, after_ids = assigner_ids(pre_state), assigner_ids(post_state)
                    before_gsid = int(pre_state.get("_log_game_state_id") or 0)
                    after_gsid = int(post_state.get("_log_game_state_id") or 0)
                    if (
                        before_ids
                        and after_ids
                        and before_ids.isdisjoint(after_ids)
                        and before_gsid > 0
                        and after_gsid > before_gsid
                    ):
                        logger.info("Action verified: next damage assigner request")
                        return True

                # 0. New pending decision appeared (ETB choices, mana payments, etc.)
                # This means the action was processed and MTGA is waiting for a
                # follow-up choice (e.g. shock land "Pay 2 life?", scry, etc.)
                post_pending = post_state.get("pending_decision")
                if post_pending != pre_pending:
                    if post_pending:
                        logger.info(f"Action verified: pending decision changed to '{post_pending}'")
                    else:
                        logger.info("Action verified: pending decision cleared")
                    return True

                # 1. Global state changes (Turn, Phase, Priority)
                pre_turn = pre_state.get("turn", {})
                post_turn = post_state.get("turn", {})

                # Phase/step in log form: one snapshot may carry the bridge's
                # names and the other the log's.
                if (
                    _canonical_turn(post_turn) != _canonical_turn(pre_turn)
                    or post_turn.get("priority_player") != pre_turn.get("priority_player")
                    or post_turn.get("turn_number") != pre_turn.get("turn_number")
                ):
                    logger.info(
                        f"Action verified: global state changed ({pre_turn.get('phase')} -> {post_turn.get('phase')})"
                    )
                    return True

                # 2. Specific Action Verification
                if action.action_type in (ActionType.PLAY_LAND, ActionType.CAST_SPELL):
                    # Card should no longer be in hand, or should be on stack/battlefield/GY
                    pre_hand = [c.get("instance_id") for c in pre_state.get("hand", [])]
                    post_hand = [c.get("instance_id") for c in post_state.get("hand", [])]

                    if len(post_hand) < len(pre_hand):
                        logger.info(f"Action verified: card '{action.card_name}' left hand")
                        return True

                    # Check if card appeared on battlefield
                    post_bf = [c.get("name", "").lower() for c in post_state.get("battlefield", [])]
                    if any(card_name in name for name in post_bf):
                        # This is a bit weak if the card was already there, but better than nothing
                        # Ideally we'd track instance_id movement
                        pass

                if action.action_type == ActionType.PAY_COSTS:
                    pre_local = next(
                        (p.get("seat_id") for p in pre_state.get("players", []) if p.get("is_local")), None
                    )
                    post_local = next(
                        (p.get("seat_id") for p in post_state.get("players", []) if p.get("is_local")), None
                    )
                    if pre_local is not None and post_local == pre_local:
                        pre_tapped = sum(
                            1
                            for card in pre_state.get("battlefield", [])
                            if card.get("controller_seat_id") == pre_local and card.get("is_tapped")
                        )
                        post_tapped = sum(
                            1
                            for card in post_state.get("battlefield", [])
                            if card.get("controller_seat_id") == post_local and card.get("is_tapped")
                        )
                        if post_tapped > pre_tapped:
                            logger.info("Action verified: mana sources tapped")
                            return True

                if action.action_type == ActionType.DECLARE_ATTACKERS:
                    # Check if any creatures are now attacking that weren't before
                    pre_atk = sum(1 for c in pre_state.get("battlefield", []) if c.get("is_attacking"))
                    post_atk = sum(1 for c in post_state.get("battlefield", []) if c.get("is_attacking"))
                    if post_atk > pre_atk or (post_atk == 0 and pre_atk > 0):  # attacking finished
                        logger.info("Action verified: attackers declared")
                        return True

                if action.action_type == ActionType.DECLARE_BLOCKERS:
                    # Blocks don't change zone or phase — combat damage is the
                    # same step as Declare Blockers. The reliable signal is
                    # the bridge's pending request moving off DeclareBlockers
                    # (next step is usually ActionsAvailable for second main /
                    # combat damage triggers, or the phase advancing).
                    pre_bridge_class = pre_state.get("_bridge_request_class") or ""
                    post_bridge_class = post_state.get("_bridge_request_class") or ""
                    if "DeclareBlockers" in pre_bridge_class and "DeclareBlockers" not in post_bridge_class:
                        logger.info(
                            f"Action verified: bridge moved off DeclareBlockers "
                            f"({pre_bridge_class!r} -> {post_bridge_class!r})"
                        )
                        return True

                # 3. Generic fallback: did ANYTHING change?
                # Hand size changed
                if len(post_state.get("hand", [])) != len(pre_state.get("hand", [])):
                    logger.info("Action verified: hand size changed")
                    return True

                # Battlefield count changed
                if len(post_state.get("battlefield", [])) != len(pre_state.get("battlefield", [])):
                    logger.info("Action verified: battlefield count changed")
                    return True

                # Stack size changed
                if len(post_state.get("stack", [])) != len(pre_state.get("stack", [])):
                    logger.info("Action verified: stack changed")
                    return True

            except Exception as e:
                logger.error(f"Verification poll error: {e}")

            time.sleep(poll_interval)

        if last_post_state and last_post_state.get("game_engine_busy"):
            logger.warning(
                "Action verification timed out while the engine was still busy; not blocking action yet"
            )
            return False

        post_bridge_state_id = int((last_post_state or {}).get("_bridge_game_state_id", 0) or 0)
        if pre_bridge_state_id and post_bridge_state_id == pre_bridge_state_id:
            self._mark_action_blocked(
                action,
                pre_state,
                f"bridge game_state_id stayed at {pre_bridge_state_id}",
            )

        logger.warning(f"Action verification timed out after {self._config.verification_timeout}s")
        return False
