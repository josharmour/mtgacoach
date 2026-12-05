"""Structured LLM Action Planning for Autopilot Mode.

Converts game state + trigger into structured JSON action commands
via a separate LLM call with a constrained schema prompt.
"""

import concurrent.futures
import contextvars
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from arenamcp.action_response_parser import (
    normalize_action_payload as normalize_action_payload,
)
from arenamcp.action_response_parser import (
    parse_action_plan_response,
    parse_turn_plan_response,
    strip_json_fences,
)
from arenamcp.action_types import (
    _ACTIONS_AVAILABLE_BRIDGE_REQUESTS,
    _ARENA_TARGET_MARKS,
    BLOCK_DANGER_LIFE,
    BLOCK_DANGER_MARGIN,
    DECLINE_DECISION,
    FALLBACK_ATTACK_PUSH,
    FALLBACK_AUTO_PICK,
    FALLBACK_BIG_BOARD,
    FALLBACK_LLM_UNAVAILABLE,
    FALLBACK_NO_ACTIONS,
    FALLBACK_PREFLIGHT_LAND_DROP,
    NO_TARGETS_DECISION,
    ActionPlan,
    ActionType,
    GameAction,
    LLMUnavailableError,
    SecondLookError,
    TurnPlan,
    TurnPlanStep,
    _accepted_extras,
    _as_int,
    _autopilot_task_rules,
    _dynamic_autopilot_rules,
    _is_opponent_turn,
    _walker_loyalty,
    is_decision_cancelled_error,
    is_llm_unavailable_error,
    is_time_budget_error,
    linked_cast_note,
    power_only_note,
)
from arenamcp.action_types import (
    _AUTOPILOT_SITUATIONAL_LINES as _AUTOPILOT_SITUATIONAL_LINES,
)
from arenamcp.action_types import (
    _BACKEND_FAILURE_TYPES as _BACKEND_FAILURE_TYPES,
)
from arenamcp.action_types import (
    ACTION_SCHEMA as ACTION_SCHEMA,
)
from arenamcp.action_types import (
    AUTOPILOT_SYSTEM_PROMPT as AUTOPILOT_SYSTEM_PROMPT,
)
from arenamcp.action_types import (
    POWER_ONLY_NOTE as POWER_ONLY_NOTE,
)
from arenamcp.action_types import (
    _strip_attacker_annotations as _strip_attacker_annotations,
)
from arenamcp.action_types import (
    autopilot_system_prompt as autopilot_system_prompt,
)
from arenamcp.backend_health import is_backend_error_text
from arenamcp.backends.proxy import first_token_budget
from arenamcp.big_board import big_board_declaration, compress_menu, declaration_effort, group_menu
from arenamcp.board_math_picks import (
    _DAMAGED_RE as _DAMAGED_RE,
)
from arenamcp.board_math_picks import (
    _FACE_TARGET_RE as _FACE_TARGET_RE,
)
from arenamcp.board_math_picks import (
    _ID_MENTION_RE as _ID_MENTION_RE,
)
from arenamcp.board_math_picks import (
    _REACTIVE_CAST_ROLES as _REACTIVE_CAST_ROLES,
)
from arenamcp.board_math_picks import (
    _UNDAMAGED_RE as _UNDAMAGED_RE,
)
from arenamcp.board_math_picks import (
    _controller_seat,
    _legal_payable,
    _lethal_this_turn,
    _local_seat,
    _local_turn,
    _model_reasoning,
    _modes_line,
    _opponent_tapped_out,
    _option_prints,
    _option_text,
    _unmodelled_options,
    board_math_agreement,
    board_math_option_pick,
    line_casts_option,
    line_fallback_option_pick,
    own_stack_only,
)
from arenamcp.board_math_picks import (
    _kill_names as _kill_names,
)
from arenamcp.board_math_picks import (
    _line_text as _line_text,
)
from arenamcp.board_math_picks import (
    _no_board_math_reason as _no_board_math_reason,
)
from arenamcp.board_math_picks import (
    _own_main_phase_with_empty_stack as _own_main_phase_with_empty_stack,
)
from arenamcp.board_math_picks import (
    _reasoning_names_target as _reasoning_names_target,
)
from arenamcp.board_math_picks import (
    board_math_legacy_plan as board_math_legacy_plan,
)
from arenamcp.cast_notes import (
    combat_cast_note,
    creature_payment_note,
    graveyard_flashback_note,
    loot_mode_note,
    trick_timing_note,
    turn_investments_note,
    unpayable_graveyard_flashback,
)
from arenamcp.channel_zones import battlefield_channel_note, channel_land_note
from arenamcp.damage_assignment import fallback_plan as damage_fallback_plan
from arenamcp.damage_assignment import is_assign_damage_window
from arenamcp.decision_memory import (
    PROPOSED,
    DecisionMemory,
    burn_combo_note,
    critical_decision,
    lethal_reach,
)
from arenamcp.decisions import SELECT_N_DECLINE, expand_target_selection
from arenamcp.mana import LAND_PLAY_ACTION_TYPES, SPELL_CAST_TYPES
from arenamcp.mana_potential import mana_reach_note
from arenamcp.match_context import (
    SHARED_TACTICAL_RULES_PARTS,
    STRATEGIC_POLICY_CORE,
    dynamic_strategic_policy,
    prepare_match_context,
    shared_match_system_prompt,
    split_deck_reference,
    strategic_policy,
    with_deck_reference,
)
from arenamcp.play_safety import (
    affordable_x,
    attack_trigger_damage,
    each_opponent_damage,
    exact_mana_total,
    exiles_graveyard_card,
    face_burn_damage,
    filter_play_options,
    find_source,
    shrink_note,
    unsafe_play_reason,
)
from arenamcp.situational_rules import SUBJECTS as SITUATIONAL_SUBJECTS
from arenamcp.situational_rules import compose as compose_rules
from arenamcp.situational_rules import deck_subjects, dynamic_subjects
from arenamcp.target_effects import (
    GOOD_TARGET,
    aura_entry_payoff,
    effect_mentions_benefit,
    effect_mentions_blink,
    effect_mentions_harm,
    enchant_effect_text,
    highlight_is_bad,
    names_a_target_you_control,
    offered_target_ids,
    source_effect_text,
    target_effect_has_polarity,
    target_effect_is_harmful,
    target_highlight,
)
from arenamcp.ward import (
    pay_decision_facts,
    pending_ward_payment,
    targeting_mana,
    untapped_land_drop,
    ward_cast_note,
    ward_of,
    ward_payable,
)

logger = logging.getLogger(__name__)


def _ability_rules_text(ability_grp_id: int) -> str:
    """Arena rules text of one ability id (e.g. a modal spell's chosen mode), or ""."""
    try:
        from arenamcp.card_db import get_card_database

        return str(get_card_database().get_ability_text(int(ability_grp_id)) or "")
    except Exception:
        return ""


_DISPOSABLE_NONCREATURE_TOKENS = frozenset(
    {"treasure", "food", "clue", "map", "blood", "powerstone", "gold", "junk", "lander"}
)
_THREATENING_TOKEN_KEYWORDS = (
    "flying",
    "deathtouch",
    "lifelink",
    "double strike",
    "first strike",
    "menace",
    "infect",
    "toxic",
    "annihilator",
    "trample",
    "hexproof",
    "indestructible",
)
_VALUE_TOKEN_TEXT_RE = re.compile(
    r"\b(?:draw|add \{|add one mana|create|whenever|search your library)\b",
    re.IGNORECASE,
)


def _disposable_token_only_removal(
    card: dict,
    game_state: dict,
    opp_bf: list[dict],
    local_seat: int | None,
) -> tuple[bool, list[str]]:
    """True when non-aura sorcery/permanent removal only hits small disposable tokens."""
    from arenamcp.combat_keywords import has_combat_keyword, is_creature_now
    from arenamcp.mana import mana_cost_to_cmc
    from arenamcp.rules_engine import RulesEngine

    if not card or local_seat is None or not opp_bf or not _own_main_phase_with_empty_stack(game_state):
        return False, []
    type_line = str(card.get("type_line") or "").lower()
    if any(t in type_line for t in ("aura", "creature", "planeswalker", "battle", "saga", "class")):
        return False, []
    clean = re.sub(r"\([^)]*\)", " ", str(card.get("oracle_text") or "")).lower()
    if not re.search(r"\b(?:exile|destroy) target\b", clean):
        return False, []
    if "instant" not in type_line and "sorcery" not in type_line:
        if not re.search(r"\bwhen\b[^.\n:]*?\benters\b[^.\n:]*?\b(?:exile|destroy) target\b", clean):
            return False, []
    if any(
        phrase in clean
        for phrase in (
            "choose ",
            "you may",
            "up to",
            "any target",
            "target player",
            "return it",
            "return that",
        )
    ):
        return False, []
    req = RulesEngine._infer_target_requirements(clean)
    if req["player_target"] or req["must_control"] == "you":
        return False, []
    if req["zones"] - {"battlefield"} or not (req["types"] or req["permanent_target"]):
        return False, []
    if any(not p.get("type_line") for p in opp_bf):
        return False, []
    matches = RulesEngine._match_battlefield_targets(opp_bf, local_seat, None, req)
    max_mv = req.get("mana_value_le")
    if max_mv is None:
        mv_match = re.search(r"mana value (\d+) or less", clean)
        if mv_match:
            max_mv = int(mv_match.group(1))
    min_mv = req.get("mana_value_ge")
    filtered = []
    for p in matches:
        is_tok = bool(p.get("is_token")) or "token" in str(p.get("object_kind") or "").lower()
        if p.get("cmc") is not None:
            mv: int | None = int(p["cmc"])
        elif p.get("mana_cost"):
            mv = mana_cost_to_cmc(str(p["mana_cost"]))
        elif is_tok:
            mv = 0
        else:
            mv = None
        if max_mv is not None and mv is not None and mv > max_mv:
            continue
        if min_mv is not None and mv is not None and mv < min_mv:
            continue
        filtered.append(p)
    if not filtered:
        return False, []

    our_life = next(
        (
            _as_int(pl.get("life_total"))
            for pl in game_state.get("players") or []
            if isinstance(pl, dict) and pl.get("is_local") and pl.get("life_total") is not None
        ),
        None,
    )
    opp_power = 0
    for p in opp_bf:
        if is_creature_now(p):
            pwr = p.get("power")
            if type(pwr) is not int:
                return False, []
            opp_power += max(0, pwr)
    if our_life is None or our_life <= opp_power + 4:
        return False, []

    turn_num = _as_int((game_state.get("turn") or {}).get("turn_number"))
    for mine in game_state.get("battlefield") or []:
        if not isinstance(mine, dict):
            continue
        mctrl = mine.get("controller_seat_id")
        if mctrl is None:
            mctrl = mine.get("owner_seat_id")
        if mctrl != local_seat:
            continue
        if is_creature_now(mine):
            sick = bool(
                mine.get("summoning_sickness")
                or (turn_num is not None and mine.get("turn_entered_battlefield") == turn_num)
            ) and not has_combat_keyword(mine, "haste")
            pwr = mine.get("power")
            if not mine.get("is_tapped") and not sick and (type(pwr) is not int or pwr >= 1):
                return False, []
        m_oracle = str(mine.get("oracle_text") or "").lower()
        if any(k in m_oracle for k in ("eerie", "constellation", "whenever an enchantment")):
            return False, []

    opp_commanders = {
        cid
        for pl in game_state.get("players") or []
        if isinstance(pl, dict) and not pl.get("is_local")
        for cid in (pl.get("commander_ids") or ())
    }
    token_names: list[str] = []
    for p in filtered:
        is_tok = bool(p.get("is_token")) or "token" in str(p.get("object_kind") or "").lower()
        if not is_tok or p.get("instance_id") in opp_commanders:
            return False, []
        p_oracle = re.sub(r"\([^)]*\)", " ", str(p.get("oracle_text") or "")).lower()
        if is_creature_now(p):
            pwr = p.get("power")
            tgh = p.get("toughness")
            if type(pwr) is not int or type(tgh) is not int or pwr > 2 or tgh > 2:
                return False, []
            kws = " ".join(str(k).lower() for k in (p.get("keywords") or []))
            if any(kw in kws or kw in p_oracle for kw in _THREATENING_TOKEN_KEYWORDS):
                return False, []
            if _VALUE_TOKEN_TEXT_RE.search(p_oracle):
                return False, []
        else:
            p_label = f"{p.get('name') or ''} {p.get('type_line') or ''}".lower()
            if not any(tok in p_label for tok in _DISPOSABLE_NONCREATURE_TOKENS):
                return False, []
            if "whenever" in p_oracle:
                return False, []
        token_names.append(str(p.get("name") or "token"))
    return True, token_names


from arenamcp.action_legality import _ActionLegalityMixin


def llm_circuit_open(backend: Any) -> bool:
    """True while the proxy's shared circuit breaker reports the model server down.

    Only an explicit ``False`` from ``backend.available()`` counts, so
    backends without a breaker (and test doubles) are treated as available.
    """
    probe = getattr(backend, "available", None)
    try:
        state = probe() if callable(probe) else probe
    except Exception as error:  # a broken health probe must never block a decision
        logger.debug("backend availability probe failed: %s", error)
        return False
    return state is False


def llm_degraded(backend: Any) -> bool:
    """True while the proxy's breaker reports the server not generating (no first token / stalled).

    Only an explicit ``True`` from ``backend.degraded()`` counts.
    """
    probe = getattr(backend, "degraded", None)
    try:
        return callable(probe) and probe() is True
    except Exception as error:  # a broken health probe must never block a decision
        logger.debug("backend degraded probe failed: %s", error)
        return False


class ActionPlanner(_ActionLegalityMixin):
    """Converts game state + trigger into structured JSON action commands via LLM."""

    # Ring buffer size for recent planning diagnostics (kept for debug reports)
    _DIAG_BUFFER_SIZE = 10

    separate_strategy_planning = False
    pivotal_thinking = False

    def __init__(
        self,
        backend: Any,
        timeout: float = 5.0,
        land_drop_first: bool = True,
        deck_strategy_fn: Callable[[], str | None] | None = None,
        deck_playbook_fn: Callable[[], Any] | None = None,
        separate_strategy_planning: bool = False,
        pivotal_thinking: bool = False,
    ):
        """Initialize the action planner.

        Args:
            backend: An LLMBackend instance (same interface as CoachEngine uses).
            timeout: Maximum seconds to wait for LLM response.
            land_drop_first: When True, deterministically play a land if one is
                legal and we've played 0 lands this turn — short-circuits the
                LLM. Set False for landfall-synergy decks.
            deck_strategy_fn: Read the current match's deck analysis, including
                results that arrive asynchronously after the planner is created.
        """
        self._backend = backend
        self.separate_strategy_planning = separate_strategy_planning
        self.pivotal_thinking = bool(pivotal_thinking)
        if separate_strategy_planning and self.pivotal_thinking and not self._explicit_pivotal_env():
            logger.warning(
                "separate_strategy_planning=True is deprecated and suppresses E4 pivotal_thinking selection "
                "(decisions use flat bounded 'low' effort instead). Set separate_strategy_planning=False "
                "to enable E4 selective pivotal thinking."
            )
        logger.info(
            "Planner mode: %s",
            "separate strategy (low-effort actions, concurrent background plans)"
            if separate_strategy_planning
            else "existing decision policy",
        )
        self._timeout = timeout
        self._land_drop_first = land_drop_first
        self._deck_strategy_fn = deck_strategy_fn
        self._deck_playbook_fn = deck_playbook_fn
        # Recent planning diagnostics ring buffer for debug reports
        self._recent_diagnostics: list[dict[str, Any]] = []
        # R3: the numbered menu shown in the most recent prompt; {"pick": N}
        # answers resolve against it (1-based).
        self._last_menu: list[str] = []
        # Turn-consistency memo: cache the last plan we produced for a turn
        # so subsequent priority windows in the same turn see it and are
        # nudged to stay committed to the same strategy instead of re-reasoning
        # from scratch. Cleared on turn change.
        self._turn_memo_turn: int = -1
        self._turn_memo: ActionPlan | None = None
        # Executed actions this turn (by string repr); used to tell the LLM
        # "you already did X" in subsequent priority windows.
        self._turn_executed: list[str] = []
        # Locked turn intent: the first non-trivial overall_strategy the LLM
        # produced this turn, captured and held for the rest of the turn so
        # subsequent priority windows reason as "continue the plan" instead
        # of re-deriving strategy from scratch (the flip-flop pattern).
        self._turn_intent: str | None = None
        # Our own recent typed decisions (this match): prompt memory, reversal
        # detection and the game-plan reform's action feed (decision_memory.py).
        self._decision_memory: DecisionMemory | None = DecisionMemory()
        from arenamcp.opponent_read import OpponentRead

        self._opponent_read = OpponentRead()
        # Active multi-step turn plan: the ordered list of user-visible plays
        # we intend to make this turn. Parsed from a "turn_plan" key requested
        # on the first own-turn action call (one merged LLM call), then
        # advanced as actions execute and dropped on divergence.
        # Cleared on turn change.
        self._active_turn_plan: TurnPlan | None = None
        # Turn number we last requested a turn plan on. Used to suppress
        # repeated requests within the same turn after a failure — without
        # this, every priority window in a turn whose turn plan failed to
        # parse would ask for it again.
        self._turn_plan_attempted_for_turn: int = -1
        # Persistent GAME PLAN block (strategic spine) injected into every
        # per-decision prompt. Owned externally by a GamePlanManager and set via
        # set_game_plan(); unlike _turn_intent it survives turn changes. "" when
        # no plan has been formed yet.
        self._game_plan: str = ""
        # Optional live renderer (GamePlanManager.strategy_block): the plan
        # plus board facts recomputed from each decision's own snapshot.
        self._game_plan_source: Callable[[dict], str] | None = None
        self._planned_recovery: tuple[str, int, int, int] | None = None
        # Why the last typed decision fell back to a deterministic pick:
        # "unavailable" (model server failed or circuit open), "bad_answer"
        # (it answered, but nothing usable), or "" (the model decided).
        self.last_llm_failure: str = ""

    def set_background_yield(self, fn: Callable[[], bool | None] | None) -> None:
        """Called before each decision call so background strategy work gets out of its way.

        2026-10-10 15:28: a high-effort game-plan reform (23 s, 3000 reasoning
        tokens) shared the server with the declare-blockers call, which then
        ran past its 15 s budget and fell to the safe-default blocks.
        """
        self._background_yield = fn

    @staticmethod
    def _explicit_pivotal_env() -> str:
        return os.environ.get("ARENAMCP_PIVOTAL_THINKING", "").strip().lower()

    def _separate_strategy_active(self) -> bool:
        """Whether separate_strategy_planning suppresses E4 selection (explicit E4 env wins)."""
        if not self.separate_strategy_planning:
            return False
        return self._explicit_pivotal_env() not in {"1", "true", "yes", "on"}

    def _yield_background(self) -> bool:
        """Ask background work to step aside for a decision; False when a reform stays in flight."""
        if self._separate_strategy_active():
            return True  # Separate strategy may continue; actions never wait for it.
        yield_fn = getattr(self, "_background_yield", None)
        if not callable(yield_fn):
            return True
        owner = getattr(yield_fn, "__self__", None)
        isolated_fn = getattr(owner, "_isolated_strategic_lane", None)
        if callable(isolated_fn):
            try:
                if isolated_fn():
                    # Isolated strategic lane (e.g. GPU 1) has no GPU 0 contention;
                    # let it continue without marking live decisions as busy/downgraded.
                    return True
            except Exception as error:
                logger.debug("isolated strategic lane probe failed: %s", error)
        try:
            return yield_fn() is not False
        except Exception as error:  # never block a decision on the hook
            logger.debug("background yield failed: %s", error)
            return True

    def set_decision_cancel_event(self, event: threading.Event | None) -> None:
        """Cancel the decision calls made while ``event`` is installed once it is set.

        The autopilot installs one around a typed decision and sets it when
        the bridge shows a different request: the answer could only be
        discarded ("request changed during planning", 95 calls on
        2026-10-10), so the call stops and frees the model server.
        """
        self._decision_cancel_event = event

    def set_decision_correlation_id(self, correlation_id: str | None) -> None:
        """Attach a bounded correlation ID to decision calls for the active window."""
        self._decision_correlation_id = correlation_id

    @staticmethod
    def _mark_and_set_cancel(event: threading.Event, source: str) -> None:
        """Tag a local hedge cancel event with its source if untagged, then set it."""
        if getattr(event, "_cancel_source", None) is None:
            event._cancel_source = source
        event.set()

    def set_game_plan_source(self, source: Callable[..., str] | None, *, step_source=None) -> None:
        """Render the strategy block per decision from the live snapshot.

        ``source(state, with_lines=...)`` (``GamePlanManager.strategy_block``)
        returns ROLE + this turn's plan + board facts, then the game plan. Without a source the static plan text from
        :meth:`set_game_plan` follows freshly computed board facts.
        """
        self._game_plan_source = source
        self._plan_step_source = step_source

    def set_game_plan(self, plan_text: str | None) -> None:
        """Set the persistent strategic GAME PLAN block injected into prompts.

        Owned by a :class:`arenamcp.game_plan.GamePlanManager`; the autopilot
        refreshes it before planning. Persists across turns (it is NOT cleared on
        turn change, unlike the per-turn intent/memo).
        """
        self._game_plan = (plan_text or "").strip()

    def _plan_text_now(self, game_state: dict[str, Any]) -> str:
        """The game plan as of THIS window (#228): the live renderer's block when one is set, else
        the static plan text. The hold policy recomputes against it every window, so a hold never
        outlives the plan that justified it (f5169733 T8-T12: GamePlan T11 said "Chip with Hazard
        now" while the frozen hold passed three turns running)."""
        source = getattr(self, "_game_plan_source", None)
        if source is not None:
            try:
                return str(source(game_state) or "")
            except Exception:
                logger.debug("plan-text renderer failed; falling back to the static plan", exc_info=True)
        return str(getattr(self, "_game_plan", "") or "")

    def _deck_playbook(self):
        provider = getattr(self, "_deck_playbook_fn", None)
        return provider() if provider else None

    def _with_live_synergies(self, game_state: dict[str, Any]) -> dict[str, Any]:
        """Attach live G4 synergy piece groups so board search explores full synergy lines."""
        if not isinstance(game_state, dict):
            return game_state
        try:
            playbook = self._deck_playbook()
            if playbook is None or not isinstance(getattr(playbook, "data", None), dict):
                return game_state
            from arenamcp.synergy_tracker import entries_from_playbook, evaluate_synergies

            raw_cat = getattr(playbook, "catalog", None)
            catalog = raw_cat if isinstance(raw_cat, dict) else None
            entries = entries_from_playbook(playbook, deck_cards=game_state.get("deck_cards") or ())
            if not entries:
                return game_state
            snap = evaluate_synergies(entries, game_state, catalog=catalog)
            groups = [s["pieces"] for s in snap.live if len(s.get("pieces") or ()) >= 2]
            if groups:
                return {**game_state, "_synergy_groups": groups}
        except Exception as exc:
            logger.debug("live synergy group enrichment skipped: %s", exc)
        return game_state

    def _has_deck_rule(self, *kinds: str) -> bool:
        playbook = self._deck_playbook()
        return bool(
            playbook
            and any(
                "all" in rule["decisions"] or set(kinds).intersection(rule["decisions"])
                for rule in playbook.data["decision_rules"]
            )
        )

    def _committed_commander_return(self, state: dict, context: dict) -> bool:
        """Carry a priced recovery trade through its immediate zone choice."""
        intent = self._planned_recovery
        if intent is None:
            return False
        match, turn, gid, iid = intent
        if state.get("match_id") != match or (state.get("turn") or {}).get("turn_number") != turn:
            self._planned_recovery = None
            return False
        recipients = set(context.get("recipient_ids") or [])
        if iid in recipients:
            return True
        local = state.get("local_seat_id")
        return any(
            c.get("instance_id") in recipients and c.get("grp_id") == gid and c.get("owner_seat_id") == local
            for zone in ("graveyard", "exile")
            for c in state.get(zone, [])
        )

    def _grounded_plan_block(self, state: dict | None, *, with_lines: bool = True) -> str:
        """ROLE + this turn + clocks/lethal facts for ``state``, then the game plan.

        ``with_lines=False`` asks for the block without the search's LINES line
        (``GamePlanManager.strategy_block`` / ``grounded_facts_block``).
        """
        source = getattr(self, "_game_plan_source", None)
        if state is not None and callable(source):
            try:
                block = source(state, with_lines=with_lines)
                if isinstance(block, str) and block.strip():
                    return block.strip()
            except Exception as error:  # the strategic layer never blocks a decision
                logger.debug("game-plan source failed: %s", error)
        parts = []
        if state is not None:
            from arenamcp.game_plan import grounded_facts_block

            facts = grounded_facts_block(state, with_lines=with_lines)
            if facts:
                parts.append(facts)
        if getattr(self, "_game_plan", ""):
            parts.append(self._game_plan)
        return "\n".join(parts)

    def _strategy_context(
        self, state: dict | None = None, *, with_lines: bool = True, request_type: str | None = None
    ) -> str:
        """Deck strategy or playbook, the grounded plan block, and the playbook's decision rules.

        ``with_lines=False``: the plan block leaves out the line search's LINES
        line (a typed decision shows it above its options). ``request_type``
        (a typed decision's) selects the playbook rules for that request.
        """
        parts = []
        stable = self._stable_strategy_context(state, request_type=request_type)
        if stable:
            parts.append(stable)
        grounded = self._grounded_plan_block(state, with_lines=with_lines)
        self._last_plan_block = grounded or ""
        if grounded:
            parts.append(grounded)
        return "\n\n".join(parts)

    def _stable_strategy_context(self, state: dict | None, *, request_type: str | None = None) -> str:
        """The call-to-call STABLE strategy text (#224): deck strategy and playbook rules.

        The typed-decision prompt puts this BEFORE the volatile decision text
        (PENDING DECISION / OPTIONS / GAME STATE), so vLLM's prefix cache keeps
        matching from the deck reference straight through the strategy instead
        of stopping at the first per-window byte. The per-turn grounded facts
        stay in the volatile tail: they legitimately change every turn.
        """
        parts = []
        playbook = self._deck_playbook()
        if playbook is None or state is None:
            provider = getattr(self, "_deck_strategy_fn", None)
            strategy = provider() if provider else None
            if strategy:
                parts.append(f"DECK STRATEGY:\n{strategy}")
        if playbook is not None and state is not None:
            # The full Oracle reference already accompanies the live state.
            # Reuse just the plan and relevant rules instead of repeating the
            # entire playbook, every source quotation, and then these rules.
            parts.append(playbook.decision_context(state, request_type=request_type))
        return "\n\n".join(parts)

    @staticmethod
    def _split_playbook_context(context: str) -> tuple[str, str]:
        """Opaque rendered text has no trustworthy field boundaries."""
        return context, ""

    def _playbook_context_parts(self, context: str, state: dict, request_type: str) -> tuple[str, str]:
        from arenamcp.deck_strategy import DeckPlaybook

        try:
            book = self._deck_playbook()
            if type(book) is DeckPlaybook:
                # Only the native field renderer defines trustworthy ownership.
                # Do not accept a subclass's arbitrary echoed-original/parts.
                fields, core = DeckPlaybook._decision_context_lines(book, state, request_type=request_type)
                if (
                    type(fields) is list
                    and all(type(field) is str for field in fields)
                    and type(core) is set
                    and all(type(index) is int and 0 <= index < len(fields) for index in core)
                    and "\n".join(fields) == context
                ):
                    return (
                        "\n".join(field for index, field in enumerate(fields) if index in core),
                        "\n".join(field for index, field in enumerate(fields) if index not in core),
                    )
        except Exception:
            # Optional cache ordering cannot invalidate an already captured
            # strategy. Preserve its exact text without logging private content.
            pass
        # Provider changed, failed or custom renderer: preserve captured block.
        return self._split_playbook_context(context)

    # Ledger #219 (Sealed 98c89a24 T15/T17/T19): with the attack bug (#216) gone
    # the model still held real creatures behind blockers for whole turns while
    # ahead on board ("hold value creatures behind blockers"). Deterministic
    # nudge in the decision prompt; set ARENAMCP_LIMITED_AGGRESSION=0 to
    # disable while live judgement is re-judged on real games.
    LIMITED_AGGRESSION_ENV = "ARENAMCP_LIMITED_AGGRESSION"

    @staticmethod
    def _limited_aggression_enabled() -> bool:
        return os.environ.get(ActionPlanner.LIMITED_AGGRESSION_ENV, "").strip() != "0"

    def _note_llm_cache_metrics(self) -> None:
        """Surface the backend's cached-input count in the decision trace (#224).

        vLLM's prefix cache is on server-side; whether it actually hit is only
        visible if the response's usage survives the gateway. The proxy records
        ``cached_input_tokens`` per request (None when the backend does not
        report it); copy the last request's counts into the trace and log a hit
        so cache behaviour is checkable end-to-end from the decision logs.
        """
        metrics = getattr(getattr(self, "_backend", None), "last_request_metrics", None)
        if not isinstance(metrics, dict):
            return
        cached = metrics.get("cached_input_tokens")
        input_tokens = metrics.get("input_tokens")
        if cached is None and input_tokens is None:
            return  # backend reports no usage at all (older gateways)
        self._last_decision_trace["llm_usage"] = {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
        }
        if cached:
            logger.info(
                "typed-decision: prefix cache hit: %s of %s input tokens cached",
                cached,
                input_tokens,
            )

    @staticmethod
    def _board_creatures(state: dict, seat: int | None) -> tuple[int, int]:
        """Our (or their) creature count and total power on the battlefield."""
        count = power = 0
        for card in state.get("battlefield") or []:
            if not isinstance(card, dict):
                continue
            controller = card.get("controller_seat_id", card.get("owner_seat_id"))
            if seat is not None and controller != seat:
                continue
            types = card.get("card_types") or []
            type_line = str(card.get("type_line") or "")
            if "CardType_Creature" not in types and "creature" not in type_line.lower():
                continue
            count += 1
            try:
                power += int(float(card.get("power") or 0))
            except (TypeError, ValueError):
                pass
        return count, power

    def _limited_aggression_note(self, state: dict | None) -> str:
        """A tempo nudge when we are ahead on board in a limited/sealed format (#219).

        Empty unless the format is limited (40-45 card deck or a draft/sealed/
        jump-in/cube event id), we strictly lead on BOTH creature count and
        total power with at least two creatures, and the nudge is enabled.
        """
        if state is None or not self._limited_aggression_enabled():
            return ""
        deck_size = len(state.get("deck_cards") or [])
        event = str(state.get("event_id") or state.get("event_name") or "").lower()
        limited = 40 <= deck_size <= 45 or any(
            kind in event for kind in ("draft", "sealed", "jump_in", "cube")
        )
        if not limited:
            return ""
        local = state.get("local_seat_id") or next(
            (p.get("seat_id") for p in state.get("players", []) if isinstance(p, dict) and p.get("is_local")),
            None,
        )
        opponent = state.get("opponent_seat_id") or next(
            (
                p.get("seat_id")
                for p in state.get("players", [])
                if isinstance(p, dict) and not p.get("is_local")
            ),
            None,
        )
        our_count, our_power = self._board_creatures(state, local)
        their_count, their_power = self._board_creatures(state, opponent)
        if our_count < 2 or our_count <= their_count or our_power <= their_power:
            return ""
        return (
            f"LIMITED AGGRESSION: you are ahead on board ({our_count} creatures/{our_power} power "
            f"vs their {their_count}/{their_power}). In limited, tempo and chip damage win races: "
            "attack with your real creatures this turn when the crackback cannot kill you and the "
            "blocks are not disastrous. Do NOT hold value creatures behind blockers while ahead — "
            "a held creature deals zero damage. Hold back only what must survive as blockers against "
            "a lethal crackback."
        )

    def _opponent_reader(self):
        reader = getattr(self, "_opponent_read", None)
        if reader is None:
            from arenamcp.opponent_read import OpponentRead

            reader = OpponentRead()
            self._opponent_read = reader
        return reader

    def _adversarial_posture_note(self, game_state: dict[str, Any], *, grounded: str = "") -> str:
        """Race-aware public opponent posture/constraint lines for the volatile decision tail."""
        if not isinstance(game_state, dict):
            return ""
        try:
            posture = self._opponent_reader().opponent_posture(game_state)
        except Exception as error:
            logger.debug("adversarial posture note skipped: %s", error)
            return ""
        if not posture.known or posture.tapped_out:
            return ""
        if "OPP POSTURE:" in grounded or "OPP CONSTRAINT:" in grounded:
            missing_passes = [sig for sig in posture.pass_signals if sig not in grounded]
            return ("OPP TEMPO: " + "; ".join(missing_passes)) if missing_passes else ""
        try:
            from arenamcp.board_assessment import assess

            assessment = assess(game_state)
        except Exception as error:
            logger.debug("adversarial posture assessment skipped: %s", error)
            assessment = None
        lines = posture.constraint_lines(assessment, include_interaction="OPP INTERACTION:" not in grounded)
        return "\n".join(line.lstrip() for line in lines)

    # Decision calls give up on a server that has produced no first token by
    # then (bug_20261006_185403: saturated, no token in 30 s / 12 s). Proxies
    # without first-token support ignore it and keep the overall budget.
    _FIRST_TOKEN_TIMEOUT_S = 8.0
    # plan_actions prompts are the big ones (50-75k chars dominated the slow
    # first tokens): real plan calls that succeeded had their first token at
    # 11.3 s (total 13.1 s) and 11.7 s (12.5 s) on a busy shared server
    # (2026-10-04/06). Kept 2 s inside the planner budget.
    _PLAN_FIRST_TOKEN_TIMEOUT_S = 12.0

    # Ledger #182: a typed decision's legs keep their answer time after a big prompt's later
    # first token (``first_token_budget``), up to this long.
    _SIZED_BUDGET_CAP_S = 18.0

    def _plan_first_token_timeout(self, input_chars: int = 0) -> float:
        """The plan call's first-token limit; a big prompt (ledger #182) may use up to 2 s inside
        the planner budget."""
        budget = float(self._timeout or 0.0)
        base = min(self._PLAN_FIRST_TOKEN_TIMEOUT_S, max(self._FIRST_TOKEN_TIMEOUT_S, budget - 2.0))
        return min(first_token_budget(base, input_chars), max(base, budget - 2.0))

    def _sized_budget(self, budget_s: float, first_token_s: float) -> float:
        """``budget_s`` plus however much later than usual the first token may come (ledger #182),
        so the answer keeps its time; at most ``_SIZED_BUDGET_CAP_S`` (or ``budget_s`` if longer)."""
        later = first_token_s - self._FIRST_TOKEN_TIMEOUT_S
        if later <= 0:
            return budget_s
        return min(max(budget_s, self._SIZED_BUDGET_CAP_S), budget_s + later)

    def _trace_context_kwargs(self, game_state: Any) -> dict[str, Any]:
        """Return sanitized match_id, monotonic int decision_seq, and deck_hash for trace_context."""
        if not isinstance(game_state, dict):
            return {}
        match_id = game_state.get("match_id")
        raw_seq = game_state.get("decision_seq")
        if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 0:
            seq = raw_seq
        else:
            key = str(match_id or "")
            counters = getattr(self, "_trace_decision_seq_by_match", None)
            if not isinstance(counters, dict):
                counters = {}
                self._trace_decision_seq_by_match = counters
            seq = counters.get(key, 0) + 1
            counters[key] = seq
        deck_hash = game_state.get("deck_hash")
        if not deck_hash:
            try:
                from arenamcp.deck_strategy import deck_identity

                deck_hash = deck_identity(game_state) or None
            except Exception:
                deck_hash = None
        return {
            "match_id": match_id,
            "decision_seq": seq,
            "deck_hash": deck_hash,
        }

    def _call_llm(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int,
        *,
        timeout_s: float,
        call_class: str,
        first_token_timeout_s: float | None = None,
        reasoning_effort: str | None = None,
        cancel_event: threading.Event | None = None,
        yield_background: bool = True,
        selective_thinking: bool = False,
        thinking_token_budget: int | None = None,
        stack_active: bool = False,
        pivotal: bool = False,
        combat_active: bool = False,
        remaining_clock_s: float | None = None,
    ) -> str:
        """One planner model call: deterministic, raising on backend errors, labelled.

        ``reasoning_effort`` ("high" for a critical decision) is forwarded to
        backends whose complete() accepts it; the proxy sends "low" otherwise.

        Raises :class:`LLMUnavailableError` for an error-sentinel answer
        (legacy backends without raise_on_error), so no caller ever parses one.
        """

        def require_current_request():
            # Local hedge/repair tokens must not hide an already-cancelled
            # outer request. Refuse before dispatch, including legacy retries.
            if call_class.startswith("decision."):
                outer = getattr(self, "_decision_cancel_event", None)
                if any(token is not None and token.is_set() for token in (outer, cancel_event)):
                    raise LLMUnavailableError("request changed during planning")

        require_current_request()
        if yield_background and call_class.startswith("decision."):
            self._yield_background()
        complete = self._backend.complete
        extras: dict[str, Any] = {"call_class": call_class}
        if selective_thinking:
            extras["selective_thinking"] = True
        if thinking_token_budget is not None and thinking_token_budget > 0:
            extras["thinking_token_budget"] = thinking_token_budget
        # Forward bounded-thinking hints only when complete() explicitly declares them
        # (so **kwargs wrapper backends forwarding to older signatures never hit TypeError).
        try:
            import inspect as _inspect

            _explicit_params = _inspect.signature(complete).parameters
        except (TypeError, ValueError):
            _explicit_params = {}
        if stack_active and "stack_active" in _explicit_params:
            extras["stack_active"] = True
        if pivotal and "pivotal" in _explicit_params:
            extras["pivotal"] = True
        if combat_active and "combat_active" in _explicit_params:
            extras["combat_active"] = True
        if remaining_clock_s is not None and "remaining_clock_s" in _explicit_params:
            extras["remaining_clock_s"] = remaining_clock_s
        if self._separate_strategy_active() and call_class.startswith("decision."):
            reasoning_effort = "low"
        if call_class in {"decision.typed", "decision.mulligan", "decision.stack"}:
            # bug_20261028_192726: a fast answer chose pass but left its
            # reasoning unquoted. Request JSON generation, not just prose
            # instructions; option IDs still pass the normal legality checks.
            extras["response_format"] = {"type": "json_object"}
        if first_token_timeout_s is not None:
            extras["first_token_timeout_s"] = min(first_token_timeout_s, timeout_s)
        if reasoning_effort:
            extras["reasoning_effort"] = reasoning_effort
        if cancel_event is None:
            cancel_event = getattr(self, "_decision_cancel_event", None)
        if cancel_event is not None and call_class.startswith("decision."):
            extras["cancel_event"] = cancel_event
        corr_id = getattr(self, "_decision_correlation_id", None)
        if corr_id and call_class.startswith("decision."):
            extras["correlation_id"] = corr_id
        extras = _accepted_extras(complete, extras)
        try:
            try:
                require_current_request()
                response = complete(
                    system_prompt,
                    user_message,
                    max_tokens,
                    temperature=0.0,
                    request_timeout_s=timeout_s,
                    raise_on_error=True,
                    **extras,
                )
            except TypeError as error:
                # A **kwargs wrapper may forward to an older backend. Remove
                # only the unsupported JSON option, retaining budgets and cancellation.
                if (
                    "response_format" not in extras
                    or "unexpected keyword argument 'response_format'" not in str(error)
                ):
                    raise
                extras.pop("response_format")
                require_current_request()
                response = complete(
                    system_prompt,
                    user_message,
                    max_tokens,
                    temperature=0.0,
                    request_timeout_s=timeout_s,
                    raise_on_error=True,
                    **extras,
                )
        except TypeError:
            # Older backends: no raise_on_error / request budget / temperature.
            try:
                require_current_request()
                response = complete(system_prompt, user_message, max_tokens, temperature=0.0)
            except TypeError:
                require_current_request()
                response = complete(system_prompt, user_message)
        if response and is_backend_error_text(response):
            raise LLMUnavailableError(str(response)[:200])
        return response

    def _wait_for_model(self, future, deadline: float):
        """Stop waiting when the live request changes, including legacy backends."""
        while True:
            cancelled = getattr(self, "_decision_cancel_event", None)
            if cancelled is not None and cancelled.is_set():
                raise LLMUnavailableError("request changed during planning")
            if future.done():
                return future.result()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise concurrent.futures.TimeoutError()
            try:
                return future.result(timeout=min(0.05, remaining))
            except concurrent.futures.TimeoutError:
                if future.done():
                    return future.result()

    def _bounded_call(self, call: Callable[[], str], *, timeout_s: float | None = None) -> str:
        """Bound a call without joining a slow backend; repair shares the original budget."""
        budget = self._timeout if timeout_s is None else timeout_s
        if budget <= 0:
            raise concurrent.futures.TimeoutError()
        deadline = time.monotonic() + budget
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="planner-llm")
        try:
            ctx = contextvars.copy_context()
            return self._wait_for_model(pool.submit(ctx.run, call), deadline)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _hedged_declaration(
        self,
        complete: Callable[..., str],
        *,
        deadline: float | None = None,
        usable: Callable[[str], bool] | None = None,
    ) -> str:
        """Return the first usable declaration and cancel the other model call.

        #222/#265/#277: waiting for high to exhaust its budget after low had
        already answered consumed combat windows. Check the ordinary parser's
        legal actions before accepting a fast answer. If neither answer is
        usable, retain a response for the caller's bounded repair path.
        """
        started = time.monotonic()
        if deadline is None:
            deadline = started + float(self._timeout or 0.0)
        if deadline <= started:
            raise concurrent.futures.TimeoutError()
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="planner-llm")
        cancels = [threading.Event(), threading.Event()]
        winner_leg: str | None = None
        try:
            ctx_high = contextvars.copy_context()
            ctx_low = contextvars.copy_context()
            pending = {
                "high": pool.submit(ctx_high.run, complete, "decision.plan", "high", cancel_event=cancels[0]),
                "low": pool.submit(ctx_low.run, complete, "decision.plan", None, cancel_event=cancels[1]),
            }
            answers: dict[str, str] = {}
            errors: dict[str, Exception] = {}
            while pending:
                outer = getattr(self, "_decision_cancel_event", None)
                if outer is not None and outer.is_set():
                    raise LLMUnavailableError("request changed during planning")
                for leg, future in list(pending.items()):
                    if not future.done():
                        continue
                    del pending[leg]
                    try:
                        answer = future.result()
                        answers[leg] = answer
                        valid = usable(answer) if usable is not None else bool(answer)
                        if valid:
                            winner_leg = leg
                            logger.info(
                                "Declaration plan: %s won in %.0f ms; other effort not awaited",
                                leg,
                                (time.monotonic() - started) * 1000,
                            )
                            return answer
                    except Exception as error:
                        errors[leg] = error
                        logger.info("Declaration plan: %s effort failed (%s)", leg, error)
                remaining = deadline - time.monotonic()
                if not pending or remaining <= 0:
                    break
                concurrent.futures.wait(
                    pending.values(),
                    timeout=min(0.05, remaining),
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
            for leg in ("high", "low"):
                if leg in answers:
                    winner_leg = leg
                    return answers[leg]
            if errors:
                raise errors.get("high", next(iter(errors.values())))
            raise concurrent.futures.TimeoutError()
        finally:
            # Stop outstanding network work after a winner, timeout or
            # request change; shutdown(wait=False) alone only stops waiting.
            outer = getattr(self, "_decision_cancel_event", None)
            source = (
                "request_changed"
                if (outer is not None and outer.is_set())
                else ("hedge_loser" if winner_leg is not None else "timeout")
            )
            for cancel in cancels:
                self._mark_and_set_cancel(cancel, source)
            pool.shutdown(wait=False, cancel_futures=True)

    def _llm_unavailable_plan(
        self, trigger: str, turn: int, diag: dict[str, Any], start: float, failure: str
    ) -> ActionPlan:
        """An empty plan that tells the autopilot to decide without the model now."""
        diag["failure"] = failure
        diag["elapsed_ms"] = (time.perf_counter() - start) * 1000
        self._record_diagnostic(diag)
        return ActionPlan(
            trigger=trigger,
            turn_number=turn,
            fallback_reason=FALLBACK_LLM_UNAVAILABLE,
            fallback_detail=failure,
        )

    def plan_actions(
        self,
        game_state: dict[str, Any],
        trigger: str,
        legal_actions: list[str] | None = None,
        decision_context: dict[str, Any] | None = None,
        legal_actions_raw: list[dict] | None = None,
    ) -> ActionPlan:
        """Plan actions for the current game state.

        Args:
            game_state: Full game state dict from get_game_state().
            trigger: The trigger that caused this planning (e.g. "new_turn").
            legal_actions: Optional pre-computed legal actions list.
            decision_context: Optional decision context from game state.
            legal_actions_raw: Optional raw GRE action dicts for GRE matching.

        Returns:
            ActionPlan with structured actions to execute.
        """
        start = time.perf_counter()
        try:
            self._opponent_reader().observe_posture(game_state)
        except Exception as error:
            logger.debug("opponent posture observe skipped: %s", error)
        from arenamcp.decision_clock import model_deadline as arena_model_deadline

        arena_deadline = arena_model_deadline(game_state)
        effective_legal_actions = self._filter_legal_actions_for_planning(game_state, legal_actions or [])
        if legal_actions and (
            not effective_legal_actions
            or effective_legal_actions in (["No legal targets"], ["No useful X values"])
        ):
            return ActionPlan(trigger=trigger, fallback_reason=FALLBACK_NO_ACTIONS)
        dec_ctx = decision_context or game_state.get("decision_context") or {}
        dec_type = str(dec_ctx.get("type") or "").lower()
        if (
            dec_type == "optional_action"
            and dec_ctx.get("commander_return")
            and (
                self._committed_commander_return(game_state, dec_ctx)
                or not self._has_deck_rule("commander_zone")
            )
        ):
            plan = ActionPlan(
                actions=[
                    GameAction(
                        ActionType.CLICK_BUTTON,
                        card_name="accept",
                        target_names=list(dec_ctx.get("recipient_names") or []),
                        commander_return=True,
                        reasoning="Preserve access to the commander by returning it to the command zone.",
                    )
                ],
                overall_strategy="Return the commander to the command zone.",
                trigger=trigger,
                turn_number=game_state.get("turn", {}).get("turn_number", 0),
                fallback_reason="planner_commander_return",
            )
            plan.voice_advice = plan.spoken_actions()
            return plan
        _plan_turn = game_state.get("turn") if isinstance(game_state.get("turn"), dict) else {}
        if not effective_legal_actions and dec_type == "discard":
            option_cards = dec_ctx.get("option_cards") or []
            if not option_cards:
                option_cards = [c.get("name") for c in game_state.get("hand", []) if c.get("name")]
            if option_cards:
                effective_legal_actions = [f"Discard {c}" for c in option_cards]

        # Clear turn memo on turn change, and record what was executed in the
        # previous window so the next prompt sees it.
        current_turn = _plan_turn.get("turn_number", 0)
        if current_turn != self._turn_memo_turn:
            if self._turn_memo:
                logger.debug(
                    f"Turn changed ({self._turn_memo_turn} -> {current_turn}), clearing planner memo"
                )
            self._turn_memo = None
            self._turn_memo_turn = current_turn
            self._turn_executed = []
            self._turn_intent = None
            # Drop the multi-step turn plan on a turn change unless it is
            # already a same-turn GamePlan projection from plan_decision_options.
            if not (
                getattr(self, "_turn_plan_from_game_plan", False)
                and self._active_turn_plan is not None
                and self._active_turn_plan.turn_number == current_turn
            ):
                self._active_turn_plan = None
            # Reset the per-turn turn-plan attempt guard so the new turn
            # gets one attempt to build a fresh plan.
            self._turn_plan_attempted_for_turn = -1
        if callable(getattr(self, "_plan_step_source", None)):
            try:
                self.sync_turn_plan_from_game_plan(game_state)
            except Exception as error:
                logger.debug("GamePlan turn-plan projection skipped in plan_actions: %s", error)
        # P1-7: _turn_executed is now appended ONLY from the autopilot's
        # verified-execution callback (note_executed). The old
        # executed-by-assumption append here recorded guardrail-rejected
        # proposals as done — a land drop that never hit the battlefield
        # showed up as "Already executed this turn: play_land(Forest)"
        # (2026-07-05 22:47).

        diag: dict[str, Any] = {
            "timestamp": time.time(),
            "trigger": trigger,
            "turn": current_turn,
            "legal_actions": legal_actions,
            "effective_legal_actions": effective_legal_actions,
            "decision_context_type": (decision_context or {}).get("type"),
            "bridge_request": game_state.get("_bridge_request_type"),
        }

        # Land-drop preflight — if we have a legal Play Land and 0 lands
        # played this turn, short-circuit the LLM. Fixes the "drops land
        # after combat" pattern where the LLM picks declare_attackers /
        # cast_spell from a window that also offered Play Land.
        forced_land = self._should_force_land_drop(game_state, effective_legal_actions, decision_context)
        if forced_land:
            preflight_plan = self._build_preflight_plan(
                forced_land,
                trigger=trigger,
                turn_number=current_turn,
                tag="land-drop-first",
                fallback_reason=FALLBACK_PREFLIGHT_LAND_DROP,
            )
            if preflight_plan.actions:
                raw = self._resolve_raw_actions_for_matching(game_state, legal_actions_raw)
                if raw:
                    self._attach_gre_refs(preflight_plan, raw, game_state)
                diag["preflight"] = "land_drop_first"
                diag["elapsed_ms"] = (time.perf_counter() - start) * 1000
                diag["planned_actions"] = 1
                diag["strategy"] = preflight_plan.overall_strategy
                self._record_diagnostic(diag)
                self._turn_memo = preflight_plan
                self._turn_memo_turn = current_turn
                logger.info(f"Planner preflight: {preflight_plan.overall_strategy}")
                return preflight_plan

        # P2-6: a menu with no real choice needs no LLM. 7+ full calls on
        # 2026-07-05 fired on Wait-only / pass-only windows (incl. every
        # combat trigger while the opponent held priority) and every
        # response was discarded or auto-picked anyway.
        _trivial = {"pass", "action: activate_mana", "action: floatmana"}
        has_real_choice = any(
            a.strip().lower() not in _trivial and not a.strip().lower().startswith("wait (")
            for a in effective_legal_actions
        )
        if effective_legal_actions and not has_real_choice:
            plan = self._fallback_plan("", effective_legal_actions)
            if plan.actions:
                plan.trigger = trigger
                plan.turn_number = current_turn
                diag["preflight"] = "trivial_window_no_llm"
                diag["elapsed_ms"] = (time.perf_counter() - start) * 1000
                diag["planned_actions"] = len(plan.actions)
                self._record_diagnostic(diag)
                logger.info(
                    f"Planner short-circuit: trivial window ({effective_legal_actions}) — no LLM call"
                )
                return plan

        big = big_board_declaration(game_state, effective_legal_actions)
        if big and any(a.lower().startswith("block with:") for a in effective_legal_actions):
            from arenamcp.combat_strategy import safe_default_blocks

            block_state = {
                **game_state,
                "decision_context": decision_context or game_state.get("decision_context") or {},
            }
            if safe_default_blocks(block_state) is None:
                # A large board is not proof the solver can represent it.
                # Do not suppress the model and then hand off immediately
                # because the same solver cannot produce a declaration.
                logger.warning("Big-board block solver unavailable; retaining bounded model planning")
                diag["big_board_solver_unavailable"] = True
                big = ""
        if big:
            # Ledger #155/#162 (match 2bb162d7, 14:27-14:29): 25-39 attackers and 41 creatures on
            # the battlefield; every attack answer was dropped and the block plans ran out the 15 s
            # budget, so the solver's safe default decided each combat after the wait anyway.
            logger.warning("Big board (%s): the combat solver declares; the model is not asked", big)
            diag["preflight"] = "big_board_solver"
            plan = ActionPlan(
                trigger=trigger,
                turn_number=current_turn,
                fallback_reason=FALLBACK_BIG_BOARD,
                fallback_detail=big,
            )
            # Ledger #178 (c0af235f T12): the solver held all twenty attackers while the line
            # search attacks; the push judges the solver's declaration like the model's.
            self._push_solver_attack(
                plan, game_state, decision_context or game_state.get("decision_context") or {}
            )
            diag["elapsed_ms"] = (time.perf_counter() - start) * 1000
            diag["planned_actions"] = len(plan.actions)
            self._record_diagnostic(diag)
            return plan

        # Circuit open: the model server is known down. Waiting out the full
        # planning budget here stalled the coaching loop 30 s per window in
        # the 2026-10-06 18:53 outage; the autopilot's deterministic paths
        # (safe-default combat, board-math priority play) decide instead.
        if llm_circuit_open(self._backend):
            logger.warning("Action planning skipped: model server unavailable (circuit open)")
            return self._llm_unavailable_plan(
                trigger, current_turn, diag, start, "llm_unavailable: circuit open"
            )

        # R2: the turn plan rides along on the FIRST own-turn action call
        # instead of being a separate blocking LLM call. The old serial
        # game_plan → plan_turn → plan_actions chain took 17-23s on slow
        # backends and self-induced its own staleness discards (2026-07-05,
        # four calls / 23.0s / net effect zero at 22:46:17). The attempt
        # guard prevents re-requesting across priority windows after a
        # failure (parse error, timeout, etc.).
        want_turn_plan = (
            self._active_turn_plan is None
            and self._turn_plan_attempted_for_turn != current_turn
            and self._is_own_actions_available_window(game_state, decision_context)
        )
        if want_turn_plan:
            self._turn_plan_attempted_for_turn = current_turn

        # Build the prompt: match-immutable shared system prompt + shared
        # deck/playbook/seen prefix; dynamic situational rules ride late in user.
        game_state = prepare_match_context(
            game_state, compact_decision=True, compact_starting_deck=True, source_ids_complete=True
        )
        match_subjects = deck_subjects(game_state)
        dyn_subjects = dynamic_subjects(
            game_state, extra_text=effective_legal_actions or [], match_subjects=match_subjects
        )
        stable_reference = str(
            game_state.get("deck_reference_stable") or game_state.get("deck_reference") or ""
        )
        reference_head, _seen_rules = split_deck_reference(stable_reference)
        stable_strategy = self._stable_strategy_context(game_state, request_type="")
        playbook_core, _playbook_tail = self._playbook_context_parts(stable_strategy, game_state, "")
        system_prompt = shared_match_system_prompt(
            game_state, reference_head=reference_head, playbook_core=playbook_core
        )
        user_message = self._build_action_prompt(
            game_state,
            trigger,
            effective_legal_actions,
            decision_context,
            match_subjects=match_subjects,
            dyn_subjects=dyn_subjects,
            include_task_rules=True,
            include_match_prefix=False,
        )
        if want_turn_plan:
            user_message += (
                "\n\nADDITIONALLY: this is the first decision of your turn. "
                'Include a top-level "turn_plan" key in the SAME JSON '
                "response with the full ordered list of user-visible plays "
                "for this turn (3-7 items; skip mana abilities and "
                "sub-decisions): "
                '{"turn_plan": {"steps": [{"action_type": "play_land", '
                '"card_name": "Forest", "rationale": "fix mana"}]}}. '
                "Your actions[0] must be the first step you can take right now."
            )
        diag["prompt_len"] = len(user_message)

        # Call LLM with enforced timeout.
        # Use temperature=0 for deterministic planning — avoids different
        # actions being proposed across priority windows in the same turn.
        # raise_on_error: never let the "[BACKEND ERROR] ..." sentinel
        # reach the JSON parser — during a backend outage the parse yields 0
        # actions and _fallback_plan would submit a real game action (blind
        # passes, 2026-07-05). _call_llm raises on a sentinel as well.
        model_deadline = time.monotonic() + self._timeout
        if arena_deadline is not None:
            model_deadline = min(model_deadline, arena_deadline)

        declaration_admission = None
        blocking_window = any(entry.lower().startswith("block with:") for entry in effective_legal_actions)
        attacking_window = any(entry.lower().startswith("attack with:") for entry in effective_legal_actions)
        combat_active = blocking_window or attacking_window

        def _complete(
            call_class: str = "decision.plan",
            effort: str | None = None,
            *,
            cancel_event: threading.Event | None = None,
        ) -> str:
            remaining = model_deadline - time.monotonic()
            call_token_budget: int | None = None
            if declaration_admission is not None:
                effort, admitted = declaration_admission.admit(
                    now=time.monotonic(),
                    degraded=llm_degraded(self._backend),
                    plan_in_flight=not self._yield_background(),
                    correction=declaration_admission.calls > 0,
                )
                call_token_budget = declaration_admission.token_budget_for(effort)
                effort = "high" if effort == "high" else None
                remaining = min(remaining, admitted)
                diag["pivotal_thinking"].update(
                    calls=declaration_admission.calls, high_calls=declaration_admission.high_calls
                )
            if remaining <= 0:
                raise concurrent.futures.TimeoutError()
            previous_metrics = getattr(self._backend, "last_request_metrics", None)
            answer = self._call_llm(
                system_prompt,
                user_message,
                4096,
                timeout_s=remaining,
                call_class=call_class,
                first_token_timeout_s=self._plan_first_token_timeout(len(system_prompt) + len(user_message)),
                reasoning_effort=effort,
                cancel_event=cancel_event,
                thinking_token_budget=call_token_budget,
                combat_active=combat_active,
                pivotal=bool(
                    effort == "high" or (declaration_admission is not None and declaration_admission.reasons)
                ),
                remaining_clock_s=remaining,
            )
            if declaration_admission is not None:
                metrics = getattr(self._backend, "last_request_metrics", None)
                usage = (
                    metrics.get("reasoning_tokens")
                    if isinstance(metrics, dict) and metrics is not previous_metrics
                    else None
                )
                event = {
                    "category": "pivotal"
                    if declaration_admission.reasons or declaration_admission.high_calls
                    else "routine",
                    "reasoning_tokens": usage,
                    "effort": effort or "low",
                    "thinking_token_budget": call_token_budget,
                }
                diag["pivotal_thinking"].setdefault("call_usage", []).append(event)
                logger.info("E4 call metrics: %s", json.dumps(event, sort_keys=True))
            return answer

        def _cancel_source_for_error(
            outer_ev: threading.Event | None, err: BaseException | None
        ) -> str | None:
            if outer_ev is not None and outer_ev.is_set():
                src = getattr(outer_ev, "_cancel_source", None)
                return src if isinstance(src, str) and src else "request_changed"
            if err is not None and (
                isinstance(err, concurrent.futures.TimeoutError) or is_time_budget_error(err)
            ):
                return "timeout"
            return None

        def _bounded_complete(call_class: str = "decision.plan") -> str:
            # A future timeout stops only the waiter. Cancel the underlying
            # call too, as the typed/declaration hedges already do, so it does
            # not compete with the next live request. Repair gets a fresh token
            # but shares the original (possibly Arena-clamped) deadline.
            outer = getattr(self, "_decision_cancel_event", None)
            cancel = threading.Event()
            try:
                return self._bounded_call(
                    lambda: _complete(call_class, cancel_event=cancel),
                    timeout_s=model_deadline - time.monotonic(),
                )
            except BaseException as err:
                source = _cancel_source_for_error(outer, err)
                if source:
                    self._mark_and_set_cancel(cancel, source)
                else:
                    cancel.set()
                raise

        # Ledger #159 (be1a945f T10): declarations ran at low effort with 25 power against their
        # 12 life. Within lethal reach or in danger they think at high effort, a low-effort
        # answer racing alongside as the hedge (``_hedged_declaration``).
        effort, effort_why = declaration_effort(game_state, effective_legal_actions)
        separate_active = self._separate_strategy_active()
        if separate_active:
            effort = None
        from arenamcp.selective_thinking import (
            PivotalCallBudget,
            close_combat_reason,
            pivotal_enabled,
            unmodelled_attack_trigger_reason,
        )

        if pivotal_enabled(self.pivotal_thinking) and not separate_active:
            from arenamcp.board_assessment import assess

            assessment = assess(game_state)
            close = close_combat_reason(getattr(assessment, "line_search", None))
            unmodelled_atk = unmodelled_attack_trigger_reason(assessment)
            reasons = tuple(reason for reason in (effort_why, close, unmodelled_atk) if reason)
            declaration_admission = PivotalCallBudget(
                deadline=model_deadline,
                normal_seconds=min(self._timeout, 12.0),
                pivotal_seconds=max(self._timeout, 12.0),
                reasons=reasons,
            )
            diag["pivotal_thinking"] = {
                "reasons": list(reasons),
                "category": "pivotal" if reasons else "routine",
            }
        if effort:
            logger.info("Declaration plan: high reasoning effort (%s)", effort_why)
            diag["effort"] = effort_why

        from arenamcp.backends.proxy import trace_context
        from arenamcp.game_plan import live_decision_call

        _trace_kwargs = self._trace_context_kwargs(game_state)
        with (
            live_decision_call(),
            trace_context(**_trace_kwargs),
        ):
            try:
                response = (
                    self._hedged_declaration(
                        _complete,
                        deadline=model_deadline,
                        usable=lambda answer: bool(
                            self._parse_response(
                                answer,
                                effective_legal_actions,
                                decision_context=decision_context,
                                bridge_request=game_state.get("_bridge_request_type"),
                                game_state=game_state,
                            ).actions
                        ),
                    )
                    if effort and declaration_admission is None
                    else _bounded_complete()
                )
                elapsed = (time.perf_counter() - start) * 1000
                logger.info(f"Action planning took {elapsed:.0f}ms")
            except concurrent.futures.TimeoutError:
                elapsed = (time.perf_counter() - start) * 1000
                logger.error(f"Action planning timed out after {elapsed:.0f}ms (limit {self._timeout}s)")
                return self._llm_unavailable_plan(trigger, current_turn, diag, start, "timeout")
            except LLMUnavailableError as e:
                logger.error(f"Backend returned error sentinel; no plan: {str(e)[:160]}")
                return self._llm_unavailable_plan(
                    trigger, current_turn, diag, start, f"llm_error_sentinel: {str(e)[:160]}"
                )
            except Exception as e:
                cancel_event = getattr(self, "_decision_cancel_event", None)
                if cancel_event is not None and cancel_event.is_set():
                    # The autopilot cancelled it: a newer request replaced this one.
                    logger.info(f"Action planning cancelled (request changed): {e}")
                else:
                    logger.error(f"Action planning LLM call failed: {e}")
                return self._llm_unavailable_plan(trigger, current_turn, diag, start, f"llm_error: {e}")

        diag["elapsed_ms"] = (time.perf_counter() - start) * 1000
        diag["response_len"] = len(response) if response else 0
        diag["response_preview"] = (response or "")[:300]

        # R2: extract the piggybacked turn plan from the same response.
        if want_turn_plan and response:
            try:
                tp = self._parse_turn_plan_response(response, current_turn)
                if tp and tp.steps:
                    self._active_turn_plan = tp
                    logger.info(
                        f"Turn plan locked (turn {current_turn}, merged call): "
                        + ", ".join(
                            (f"{s.action_type}:{s.card_name}" if s.card_name else s.action_type)
                            for s in tp.steps
                        )
                    )
            except Exception as e:
                logger.debug(f"merged turn-plan parse failed (non-fatal): {e}")

        # Parse response — pass bridge request + decision context so we can
        # accept decision-type actions (select_n, search_library, etc.) even
        # when legal_actions is stale.
        plan = self._parse_response(
            response,
            effective_legal_actions,
            decision_context=decision_context,
            bridge_request=game_state.get("_bridge_request_type"),
            game_state=game_state,
        )
        plan.trigger = trigger
        _turn_dict = game_state.get("turn") if isinstance(game_state.get("turn"), dict) else {}
        plan.turn_number = _turn_dict.get("turn_number", 0)

        repair_unavailable = False
        if not plan.actions and (blocking_window or attacking_window) and not llm_circuit_open(self._backend):
            repair_kind = "block" if blocking_window else "attack"
            repair_instruction = (
                "\n\nYour previous response did not specify a valid complete block: "
                + str(response or "")[:1000]
                + '\nReturn one action_type="declare_blockers" with blocker_assignments '
                "using the exact COMBAT IDENTITIES labels, including [id:N], for both "
                "blocker and attacker (never ambiguous #1/#2 copy ordinals). "
                'A bare "pick" cannot specify the attacker. Use {} only to deliberately decline all blocks.'
            )
            if attacking_window and not blocking_window:
                repair_instruction = (
                    "\n\nYour previous response did not specify a valid attack: "
                    + str(response or "")[:1000]
                    + '\nReturn one action_type="declare_attackers" with attacker_names '
                    "using exact COMBAT IDENTITIES labels including [id:N]. "
                    "Do not guess between unequal copies or omit intended attackers. "
                    "Use [] only to deliberately decline all attacks."
                )
            user_message += repair_instruction
            try:
                with live_decision_call(), trace_context(**_trace_kwargs):
                    repair_response = _bounded_complete(f"decision.{repair_kind}_repair")
                plan = self._parse_response(
                    repair_response,
                    effective_legal_actions,
                    decision_context=decision_context,
                    bridge_request=game_state.get("_bridge_request_type"),
                    game_state=game_state,
                )
                plan.trigger = trigger
                plan.turn_number = current_turn
                diag[f"{repair_kind}_repair_preview"] = (repair_response or "")[:300]
            except Exception as error:
                repair_unavailable = is_llm_unavailable_error(error)
                logger.warning("%s assignment repair failed: %s", repair_kind.capitalize(), error)

        if not plan.actions and is_assign_damage_window(
            game_state, decision_context, effective_legal_actions
        ):
            # #102 (2026-10-19 12:22:20): the model's assign_damage JSON was cut
            # off, the fallback picked the menu's "Done", and the bridge can only
            # send that as a pass, which AssignDamage refuses. No model needed.
            logger.warning(
                f"Planner JSON parse returned 0 actions on AssignDamage, response="
                f"{response[:200] if response else 'None'!r}; assigning the deterministic split"
            )
            plan = damage_fallback_plan(game_state, decision_context, trigger)
            plan.turn_number = current_turn

        if not plan.actions:
            logger.warning(
                f"Planner JSON parse returned 0 actions for trigger={trigger}, "
                f"legal_actions={effective_legal_actions}, response={response[:200] if response else 'None'!r}"
            )
            fallback = self._fallback_plan(response, effective_legal_actions)
            fallback.trigger = trigger
            fallback.turn_number = plan.turn_number
            if fallback.actions:
                logger.info(f"Planner fallback recovered: {fallback.overall_strategy}")
                plan = fallback
            else:
                diag["failure"] = "empty_plan"
                if repair_unavailable:
                    plan.fallback_reason = FALLBACK_LLM_UNAVAILABLE
                logger.warning(
                    f"Planner fallback also failed: trigger={trigger}, "
                    f"{len(effective_legal_actions)} legal actions"
                )

        self._check_block_menace(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._check_block_survival(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._check_block_recovery(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._ensure_free_blocks(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._ensure_walker_saving_blocks(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._follow_line_attack(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._check_losing_attacks(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._ensure_free_attacks(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._check_attack_crackback(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._check_attack_line(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._check_attack_premises(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )
        self._ensure_mandatory_attacks(
            plan, game_state, decision_context or game_state.get("decision_context") or {}
        )

        # Attach GRE action refs if raw actions are available. If the bridge says
        # the current request has no actions (e.g. PayCostsReq), do not fall back
        # to stale ActionsAvailable actions from the previous window.
        raw = self._resolve_raw_actions_for_matching(game_state, legal_actions_raw)
        if raw and plan.actions:
            self._attach_gre_refs(plan, raw, game_state)

        diag["planned_actions"] = len(plan.actions)
        diag["strategy"] = plan.overall_strategy
        self._record_diagnostic(diag)

        # Cache the plan as the turn memo so subsequent priority windows see
        # it and stay consistent. Skip caching for mulligan and pass-only
        # plans (no commitment to preserve).
        if plan.actions and plan.actions[0].action_type.value not in (
            "pass_priority",
            "mulligan_keep",
            "mulligan_mull",
        ):
            self._turn_memo = plan
            self._turn_memo_turn = current_turn

        # Capture the turn intent: the first non-trivial overall_strategy
        # produced this turn becomes the locked plan that subsequent windows
        # follow. Skip preflight/fallback tags and pure-pass plans — those
        # are reactive rather than strategic.
        self._maybe_capture_turn_intent(plan, game_state, current_turn)

        if declaration_admission is not None:
            diag["pivotal_thinking"]["category"] = (
                "pivotal" if declaration_admission.reasons or declaration_admission.high_calls else "routine"
            )
            logger.info("E4 declaration metrics: %s", json.dumps(diag["pivotal_thinking"], sort_keys=True))
        logger.info(f"Planned {len(plan.actions)} actions: {plan.overall_strategy}")
        return plan

    def _follow_line_attack(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """No attack planned while the opponent is tapped out and the searched line attacks: attack as it does.

        2026-10-19 10:35:26 (match a9cd5a2e T4, ledger #54): Emberheart
        Challenger (2/2 haste) faced one untapped 2/2 with every opposing land
        tapped; the board facts' line was "Mountain + Emberheart Challenger,
        attack with Emberheart Challenger" and the game plan attacked too, yet
        the model kept it home "to grow with burn spells". The free-attack rule
        needs every attacker to survive their best blocks (a trade is not
        free), so the empty declaration stood.

        Only at a live DeclareAttackers request, for a plan that attacks with
        nobody, with every opposing land tapped (no trick, no flash blocker),
        when the searched line's posture is attack or lethal and its first step
        attacks with creatures the request offers. The losing-attack and
        crackback guards that run next still judge the declaration.
        """
        if str(context.get("type") or "").lower() != "declare_attackers" or not plan.actions:
            return
        actions = plan.actions
        declared = next((a for a in actions if a.action_type == ActionType.DECLARE_ATTACKERS), None)
        if declared is not None:
            if declared.attacker_names or len(actions) != 1:
                return
        elif not all(a.action_type in (ActionType.CLICK_BUTTON, ActionType.PASS_PRIORITY) for a in actions):
            return
        if not _opponent_tapped_out(state):
            return
        try:
            from arenamcp.board_assessment import assess

            assessment = assess(state)
            result = getattr(assessment, "line_search", None)
            if assessment is None or result is None or not assessment.our_turn:
                return
            if getattr(result, "posture", "") not in ("attack", "lethal") or not result.best.steps:
                return
            step = result.best.steps[0]
            summary = result.best.summary()
        except Exception as error:  # the strategic layer never blocks a declaration
            logger.debug("line attack skipped: %s", error)
            return
        if not step.attack:
            return
        eligible = [int(i) for i in context.get("legal_attacker_ids") or [] if str(i).isdigit()] or [
            int(entry.get("attackerInstanceId") or 0) for entry in context.get("raw_attackers") or []
        ]
        cards = {_as_int(card.get("instance_id")): card for card in state.get("battlefield") or []}
        # The step lists its attackers by name in instance-id order.
        ids = sorted(_as_int(i) for i in (step.plays[2] if len(step.plays) == 3 else ()) or ())
        if len(ids) != len(step.attack):
            ids = []
            for name in step.attack:
                match = next(
                    (i for i in eligible if i not in ids and str((cards.get(i) or {}).get("name")) == name),
                    None,
                )
                if match is None:
                    return
                ids.append(match)
        if not ids or any(i not in eligible for i in ids):
            return
        names = [
            str((cards.get(i) or {}).get("name") or name) for i, name in zip(ids, step.attack, strict=True)
        ]
        walkers = dict(step.at_walkers)
        original = _model_reasoning(plan, actions[0])
        attack = GameAction(
            ActionType.DECLARE_ATTACKERS,
            attacker_names=list(names),
            attacker_instance_ids=list(ids),
            attacker_targets={name: walkers.get(name, "Opponent") for name in names},
        )
        from arenamcp.narration import spoken_list, spoken_name

        who = spoken_list([spoken_name(name) for name in names])
        attack.reasoning = (
            f"Line attack: the opponent is tapped out and the searched line attacks with {who}: {summary}."
        )
        attack.model_reasoning = original
        logger.warning(
            "Line attack: the plan attacks with nobody while the opponent is tapped out; the searched line "
            "attacks with %s (%s) [model planned: %s]",
            ", ".join(names),
            summary,
            original[:200] or "no reason given",
        )
        plan.actions = [attack]
        plan.fallback_reason = "planner_line_attack"
        plan.overall_strategy = (
            f"Attack with {who}: the opponent is tapped out and the board-math line attacks."
        )
        plan.voice_advice = f"Attacking with {who}: they are tapped out, and the board math attacks here."

    def _remember_guard_hold(self, state: dict, what: str, why: str) -> None:
        """Put a guard's attack hold into the decision memory the next prompt of the turn reads (ledger #60)."""
        try:
            self._memory().note(state, "DeclareAttackers", what, why)
        except Exception as error:  # memory never blocks a declaration
            logger.debug("decision memory note skipped: %s", error)

    def _check_block_menace(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Make planned blocks legal against menace before the survival check weighs them.

        2026-10-19 07:34:34 (match cd41ad5a): the plan put one Rabbit on
        Biting-Palm Ninja, menace from a counter. Every check counted it as a
        block and Arena rejected the declaration (CombatRestrictionViolated).
        ``combat_strategy.repair_menace_blocks`` drops such a block (or adds a
        partner when dropping it is lethal); the bridge repeats the check on
        the final declaration.
        """
        if len(plan.actions) != 1 or plan.actions[0].action_type != ActionType.DECLARE_BLOCKERS:
            return
        action = plan.actions[0]
        identities = dict(action.blocker_instance_assignments or {})
        if not identities or len(identities) != len(action.blocker_assignments):
            return
        from arenamcp.combat_strategy import repair_menace_blocks

        raw = context.get("raw_blockers")
        final, notes = repair_menace_blocks(
            state, identities, {"blockers": raw} if isinstance(raw, list) else None
        )
        if not notes:
            return
        cards = {c.get("instance_id"): c for c in state.get("battlefield", [])}

        def label(iid):
            card = cards.get(iid, {})
            token = card.get("is_token") or "token" in str(card.get("object_kind", "")).lower()
            return f"{'*' if token else ''}{card.get('name', 'Creature')} [id:{iid}]"

        kept = [
            (labels, ids)
            for labels, ids in zip(action.blocker_assignments.items(), identities.items(), strict=True)
            if final.get(ids[0]) == ids[1]
        ]
        kept += [((label(b), label(a)), (b, a)) for b, a in final.items() if b not in identities]
        for note in notes:
            logger.warning("Menace guard: %s", note)
        action.blocker_assignments = dict(labels for labels, _ in kept)
        action.blocker_instance_assignments = dict(ids for _, ids in kept)
        action.reasoning = "; ".join(part for part in (action.reasoning, *notes) if part)
        plan.voice_advice = plan.spoken_actions()

    def _check_block_survival(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Never submit blocks that let lethal damage through when a legal block survives.

        2026-10-04 23:32: at 25 life against a 9/9 and an unblockable 18/19
        flyer, the planner declined to chump the 9/9 ("absorb 9 damage") and
        took 27. Damage counts every attacker, not only the blockable ones.

        Blocks that leave us at BLOCK_DANGER_LIFE or less are also replaced
        when the solver keeps BLOCK_DANGER_MARGIN more life: 2026-10-05 the
        planner kept a 6/5 Dragon back from a 13/11 and went 16 -> 3, then
        died to the next attack. That plan was a bare "done" click, which
        declines every block just like an empty declaration.

        2026-10-19 T21 (match cd41ad5a): Shark Shredder's first-strike hit put
        a Hare Apparent from our graveyard onto the battlefield attacking; the
        guard counted 12 into 14 ("survives at 2") and the real 14 killed us.
        Attackers carry their combat-damage trigger's extra damage
        (``combat_strategy.with_hit_bonus``), so chumping Shark ranks first;
        and an attacker Arena's request shows withdrawn is not counted
        (``combat_strategy.phantom_attackers``, 2026-10-19 T9 match 6175f002).
        """
        if len(plan.actions) != 1:
            return
        declined = context.get("type") == "declare_blockers" and plan.actions[0].action_type in (
            ActionType.CLICK_BUTTON,
            ActionType.PASS_PRIORITY,
        )
        if plan.actions[0].action_type != ActionType.DECLARE_BLOCKERS and not declined:
            return
        from arenamcp.attack_potential import pumped_attackers
        from arenamcp.combat_loss import loss_state
        from arenamcp.combat_solver import _death_life, _resolve_attacker, blocker_options, optimal_blocks
        from arenamcp.combat_strategy import extra_combat_damage, phantom_attackers, with_hit_bonus
        from arenamcp.death_triggers import annotate_death_swings

        local = next((p for p in state.get("players", []) if p.get("is_local")), None)
        life = (local or {}).get("life_total")
        if type(life) is not int or life <= 0:
            return
        local_seat = local.get("seat_id")
        annotate_death_swings(state.get("battlefield") or [])
        cards = {
            c.get("instance_id"): c
            for c in state.get("battlefield", [])
            if isinstance(c, dict) and c.get("instance_id") is not None
        }
        attackers = [
            c
            for c in cards.values()
            if c.get("is_attacking") and (c.get("controller_seat_id") or c.get("owner_seat_id")) != local_seat
        ]
        phantoms = phantom_attackers(
            state, [c.get("instance_id") for c in attackers], context.get("raw_blockers")
        )
        # Their pumps after blocks (Treasure-fed Captain Lannery Storms, ledger #193) count too.
        attackers = with_hit_bonus(
            pumped_attackers([c for c in attackers if c.get("instance_id") not in phantoms], state),
            state,
            local_seat,
        )
        legal_ids = {int(i) for i in context.get("legal_blocker_ids") or [] if str(i).isdigit()}
        blockers = [cards[i] for i in legal_ids if i in cards]
        if not attackers or not blockers:
            return
        if any(not isinstance(c.get("power"), int) for c in attackers):
            return
        face_attackers = [a for a in attackers if a.get("attack_target_id") not in cards]
        if not face_attackers:
            return
        action = plan.actions[0]
        planned = {} if declined else action.blocker_instance_assignments or {}
        through = 0
        hit_loss = False
        alternate = loss_state(state)
        for atk in attackers:
            outcome = _resolve_attacker(
                atk, [cards[b] for b, a in planned.items() if a == atk["instance_id"] and b in cards]
            )
            if atk.get("attack_target_id") not in cards:
                hit_loss |= outcome.player_loses
                alternate = alternate.hit(outcome.poison_given, outcome.cards_milled)
                through += outcome.damage_through
            through -= _death_life(atk, outcome)[0]
        # An extra combat follows this one (Aurelia, ledger #191): its damage through the blockers
        # these blocks leave counts as this turn's.
        through += extra_combat_damage(state, face_attackers, planned)
        hit_loss |= alternate.lost or alternate.draw_loses
        lethal = hit_loss or through >= life
        if not lethal and life - through > BLOCK_DANGER_LIFE:
            return
        allowed = blocker_options(context.get("raw_blockers") or [], context.get("blocker_options"))
        survival = optimal_blocks(
            face_attackers,
            blockers,
            life,
            blocker_allowed_attackers=allowed or None,
            defender=loss_state(state),
        )
        if survival is None or not survival.assignments:
            return
        survival_through = survival.net_life_lost + extra_combat_damage(
            state, face_attackers, survival.assignments
        )
        if survival.player_loses or survival.draw_loss_pending or survival_through >= life:
            return
        if not lethal and survival_through > through - BLOCK_DANGER_MARGIN:
            return  # the solver's blocks do not keep meaningfully more life

        def label(iid):
            card = cards[iid]
            token = card.get("is_token") or "token" in str(card.get("object_kind", "")).lower()
            return f"{'*' if token else ''}{card.get('name', 'Creature')} [id:{iid}]"

        original = _model_reasoning(plan, plan.actions[0])
        logger.warning(
            "%s block guard: planned blocks %s let %d damage through at %d life; using %s [model planned: %s]",
            "Lethal" if lethal else "Danger-zone",
            planned,
            through,
            life,
            survival.explanation,
            original[:200] or "no reason given",
        )
        if declined:
            action = plan.actions[0] = GameAction(action_type=ActionType.DECLARE_BLOCKERS)
        action.blocker_instance_assignments = dict(survival.assignments)
        action.blocker_assignments = {label(b): label(a) for b, a in survival.assignments.items()}
        outcome = (
            "lose the game to a combat-hit trigger, poison, or the next draw"
            if hit_loss
            else ("were lethal" if lethal else f"left us at {life - through}")
        )
        action.reasoning = (
            f"Planned blocks {outcome} ({through} damage at {life} life); {survival.explanation}."
        )
        action.model_reasoning = action.model_reasoning or original
        plan.fallback_reason = "planner_lethal_block" if lethal else "planner_danger_block"
        plan.overall_strategy = f"Survive combat: {survival.explanation}."
        blocks = "; ".join(f"{label(b)} against {label(a)}" for b, a in survival.assignments.items())
        risk = "not blocking was lethal" if lethal else f"not blocking left us at {life - through} life"
        plan.voice_advice = f"Blocking with {blocks}; {risk}."

    def _ensure_free_blocks(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Declare every free block whatever the model planned (the free-attack rule's mirror).

        2026-10-19 T9 (match a74bbc90): Slickshot Show-Off 1/2 could block the
        attacking 1/1 Pest, kill it and survive; the plan said "Preserve
        Slickshot as the sole wincon; absorb minor damage" and declined every
        block. :func:`combat_strategy.free_blocks` names blocks that kill the
        attacker while the blocker survives; each is added for a blocker the
        plan leaves idle against an attacker it leaves unblocked. The plan's
        own blocks stand.
        """
        if str(context.get("type") or "").lower() != "declare_blockers" or len(plan.actions) != 1:
            return
        action = plan.actions[0]
        declined = action.action_type in (ActionType.CLICK_BUTTON, ActionType.PASS_PRIORITY)
        if action.action_type != ActionType.DECLARE_BLOCKERS and not declined:
            return
        planned = {} if declined else dict(action.blocker_instance_assignments or {})
        if not declined and len(planned) != len(action.blocker_assignments or {}):
            return  # blocks bound by name only: leave them alone
        from arenamcp.combat_strategy import free_blocks

        raw = context.get("raw_blockers")
        try:
            free = free_blocks(state, {"blockers": raw} if isinstance(raw, list) else None)
        except Exception as error:  # never block a declaration on the rule's own failure
            logger.debug("free-block rule failed: %s", error)
            return
        added = {
            blocker: entry
            for blocker, entry in free.items()
            if blocker not in planned and entry[0] not in planned.values()
        }
        if not added:
            return
        cards = {c.get("instance_id"): c for c in state.get("battlefield", [])}

        def label(iid):
            card = cards.get(iid, {})
            token = card.get("is_token") or "token" in str(card.get("object_kind", "")).lower()
            return f"{'*' if token else ''}{card.get('name', 'Creature')} [id:{iid}]"

        if declined:
            action = plan.actions[0] = GameAction(action_type=ActionType.DECLARE_BLOCKERS)
        for blocker, (attacker, _reason) in added.items():
            action.blocker_instance_assignments[blocker] = attacker
            action.blocker_assignments[label(blocker)] = label(attacker)
        reasons = "; ".join(reason for _attacker, reason in added.values())
        logger.warning("Free block: adding %s", reasons)
        action.reasoning = (action.reasoning + " " if action.reasoning else "") + f"Free block: {reasons}."
        plan.fallback_reason = "planner_free_block"
        plan.overall_strategy = f"Free block: {reasons}."
        plan.voice_advice = plan.spoken_actions()

    def _ensure_walker_saving_blocks(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Add cheap blocks that save an attacked planeswalker the plan left to die.

        2026-11-22 T14 (match 639f4fba): Studious First-Year (6/6) attacked
        6-loyalty Nissa, Who Shakes the World; the plan declined all blocks
        and let Nissa die instead of chumping with a 1/1 Hobbit token.
        Uses :func:`combat_strategy.walker_saving_blocks` only for unassigned
        blockers cheaper than the threatened planeswalker.
        """
        if str(context.get("type") or "").lower() != "declare_blockers" or len(plan.actions) != 1:
            return
        action = plan.actions[0]
        declined = action.action_type in (ActionType.CLICK_BUTTON, ActionType.PASS_PRIORITY)
        if action.action_type != ActionType.DECLARE_BLOCKERS and not declined:
            return
        planned = {} if declined else dict(action.blocker_instance_assignments or {})
        if not declined and len(planned) != len(action.blocker_assignments or {}):
            return
        local = next((p for p in state.get("players", []) if p.get("is_local")), None)
        if local is None:
            return
        local_seat = local.get("seat_id")
        from arenamcp.attack_potential import pumped_attackers
        from arenamcp.combat_solver import blocker_options
        from arenamcp.combat_strategy import (
            _known_body,
            phantom_attackers,
            walker_saving_blocks,
            with_hit_bonus,
        )

        cards = {
            c.get("instance_id"): c
            for c in state.get("battlefield") or []
            if isinstance(c, dict) and c.get("instance_id") is not None
        }
        attackers = [
            c
            for c in cards.values()
            if c.get("is_attacking") and (c.get("controller_seat_id") or c.get("owner_seat_id")) != local_seat
        ]
        if not attackers:
            return
        phantoms = phantom_attackers(
            state, [c.get("instance_id") for c in attackers], context.get("raw_blockers")
        )
        attackers = with_hit_bonus(
            pumped_attackers([c for c in attackers if c.get("instance_id") not in phantoms], state),
            state,
            local_seat,
        )
        legal_ids = {int(i) for i in context.get("legal_blocker_ids") or [] if str(i).isdigit()}
        blockers = [cards[i] for i in legal_ids if i in cards and _known_body(cards[i])]
        if not attackers or not blockers:
            return
        allowed = blocker_options(context.get("raw_blockers") or [], context.get("blocker_options"))
        if not allowed:
            return
        added = walker_saving_blocks(
            attackers,
            blockers,
            planned,
            allowed,
            cards,
            local_seat,
            own_commanders=set(local.get("commander_ids") or ()),
        )
        if not added:
            return

        def label(iid):
            card = cards.get(iid, {})
            token = card.get("is_token") or "token" in str(card.get("object_kind", "")).lower()
            return f"{'*' if token else ''}{card.get('name', 'Creature')} [id:{iid}]"

        if declined:
            action = plan.actions[0] = GameAction(action_type=ActionType.DECLARE_BLOCKERS)
        parts = []
        for blocker_id, attacker_id in added.items():
            action.blocker_instance_assignments[blocker_id] = attacker_id
            action.blocker_assignments[label(blocker_id)] = label(attacker_id)
            walker_id = cards.get(attacker_id, {}).get("attack_target_id")
            walker_name = cards.get(walker_id, {}).get("name", "planeswalker")
            parts.append(
                f"{cards.get(blocker_id, {}).get('name', 'Creature')} blocks "
                f"{cards.get(attacker_id, {}).get('name', 'Attacker')} to save {walker_name}"
            )
        summary = "; ".join(parts)
        logger.warning("Walker-saving block guard: adding %s", summary)
        action.reasoning = (
            action.reasoning + " " if action.reasoning else ""
        ) + f"Save planeswalker: {summary}."
        plan.fallback_reason = "planner_walker_block"
        plan.overall_strategy = f"Save planeswalker: {summary}."
        plan.voice_advice = plan.spoken_actions()

    def _check_losing_attacks(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Hold back attackers that only feed an untapped blocker.

        bug_20261006_135027: the model sent a 1/1 Fblthp at a 1-loyalty Jace
        token past an untapped 3/2 Keeper of the Quiet Hour with no mana up
        ("Trade Fblthp into Jace"). Keeper blocked; Fblthp died; nothing else
        happened. The bridge's solver override skips attacks with explicit or
        planeswalker recipients, and the zero-power filter ignores 1-power
        creatures, so the plan went straight to submission.

        Runs only at a live DeclareAttackers decision, where the board is the
        one the declaration will meet; main-phase plans may still change it.
        See ``combat_strategy.losing_attackers`` for the conservative rules.
        """
        if str(context.get("type") or "").lower() != "declare_attackers":
            return
        from arenamcp.combat_identity import resolve_combatants
        from arenamcp.combat_strategy import losing_attackers

        eligible = [int(i) for i in context.get("legal_attacker_ids") or [] if str(i).isdigit()] or [
            int(entry.get("attackerInstanceId") or 0) for entry in context.get("raw_attackers") or []
        ]
        for action in plan.actions:
            if action.action_type != ActionType.DECLARE_ATTACKERS or not action.attacker_names:
                continue
            identities = list(action.attacker_instance_ids)
            if len(identities) != len(action.attacker_names):
                try:
                    identities = resolve_combatants(action.attacker_names, state, eligible, local_side=True)
                except (ValueError, TypeError, KeyError):
                    continue  # cannot tell which creatures attack: keep the plan
            strategy_text = f"{plan.overall_strategy or ''} {action.reasoning or ''}".strip()
            # #127 (2026-10-19 T15): an attack at a planeswalker is judged by what it does to the walker.
            shared = action.target_names[0] if len(action.target_names) == 1 else ""
            recipients = {
                identity: action.attacker_targets.get(name) or shared
                for name, identity in zip(action.attacker_names, identities, strict=True)
            }
            losing = losing_attackers(
                state, identities, strategy_text=strategy_text, attacker_targets=recipients
            )
            if not losing:
                continue
            kept = [
                (name, identity)
                for name, identity in zip(action.attacker_names, identities, strict=True)
                if identity not in losing
            ]
            dropped = [
                (name, identity)
                for name, identity in zip(action.attacker_names, identities, strict=True)
                if identity in losing
            ]
            original = _model_reasoning(plan, action)
            for name, identity in dropped:
                logger.warning(
                    "Losing-attack guard: not attacking with %s [%d] (planned target: %s): %s [model planned: %s]",
                    name,
                    identity,
                    action.attacker_targets.get(name) or ", ".join(action.target_names) or "unspecified",
                    losing[identity],
                    original[:200] or "no reason given",
                )
            action.attacker_names = [name for name, _ in kept]
            action.attacker_instance_ids = [identity for _, identity in kept]
            action.attacker_targets = {
                name: target
                for name, target in action.attacker_targets.items()
                if name in action.attacker_names
            }
            if not kept:
                action.target_names = []
                action.guard_hold = True
            from arenamcp.narration import spoken_list, spoken_name

            held = spoken_list([spoken_name(name) for name, _ in dropped])
            outcome = "they would die to blocks" if len(dropped) > 1 else "it would die to a block"
            outcome += " for nothing"
            if any("cost our last blocker" in losing[i] for _, i in dropped):
                outcome = "the attack would scry 1 but cost our last blocker"
            elif all("for free:" in losing[i] for _, i in dropped):  # ledger #120: nothing dies
                outcome = ("they" if len(dropped) > 1 else "it") + " would be blocked for nothing"
            elif all("keep the engine" in losing[i] for _, i in dropped):  # ledger #113
                outcome = "our burn can kill that blocker instead of a trade"
            action.reasoning = f"Held back {held}: " + "; ".join(losing[i] for _, i in dropped) + "."
            action.model_reasoning = action.model_reasoning or original
            # 2026-10-19 10:56:24 (ledger #60): nothing recorded the hold, and the
            # next decision still said "proceed to attack ... for lethal".
            self._remember_guard_hold(
                state,
                f"attack held by guard: {', '.join(name for name, _ in dropped)} not attacking",
                "; ".join(losing[i] for _, i in dropped),
            )
            plan.fallback_reason = "planner_losing_attack"
            plan.overall_strategy = f"Hold back {held}: {outcome}."
            plan.voice_advice = f"Not attacking with {held}: {outcome}." + (
                f" {plan.spoken_actions()}" if kept else ""
            )

    # After an attack that is not lethal by the board math, the planned taps must
    # not leave us at or under this life against their best crackback.
    _CRACKBACK_DANGER_LIFE = 2

    def _check_attack_crackback(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Strip a false "lethal this turn" from an attack plan and keep blockers home when it is not lethal.

        2026-10-10 game 3, turn 34 at 4 life: the model locked "All-out attack
        for lethal this turn" (11 power into 10 life through blockers; the
        board math said lethal on T36 at best), tapped all three creatures,
        and the crackback plus a top-decked removal spell ended the game. The
        typed-decision path already corrects such claims; this is the combat
        plan's equivalent, plus a crackback check the free-attack rule only
        applied to its own additions. Deterministic: the attack's worst-case
        crackback (combat_solver.evaluate_attack) against our remaining
        untapped blockers must leave us above ``_CRACKBACK_DANGER_LIFE``;
        otherwise attackers are held back, cheapest damage first, until it
        does. Lethal and all-in boards are left alone.
        """
        if str(context.get("type") or "").lower() != "declare_attackers":
            return
        declared = next((a for a in plan.actions if a.action_type == ActionType.DECLARE_ATTACKERS), None)
        if declared is None or not declared.attacker_names:
            return
        try:
            from arenamcp import board_assessment

            facts = board_assessment.assess(state)
        except Exception as error:  # the strategic layer never blocks a declaration
            logger.debug("crackback guard: no assessment (%s)", error)
            return
        if facts is None or facts.all_in:
            return
        best = facts.lines[0] if getattr(facts, "lines", None) else None
        lethal = facts.lethal_now or facts.posture == "lethal" or (best is not None and best.win_at == 1)
        if not lethal:
            try:
                from arenamcp.sneak import sneak_main_hold

                if sneak_main_hold(state, declare_step=True, force_declaration=True) is not None:
                    lethal = True
            except Exception:
                pass
        strategy = plan.overall_strategy or ""
        claims = [
            sentence
            for sentence in re.split(r"(?<=[.!?])\s+", strategy)
            if self._LETHAL_NOW.search(sentence) and not self._LETHAL_LATER.search(sentence)
        ]
        if claims and not lethal:
            when = (
                f"; the best line is lethal on T{best.win_turn}" if best is not None and best.win_turn else ""
            )
            correction = f"Board math: not lethal this turn (they are at {facts.opp_life}{when})."
            plan.overall_strategy = " ".join(
                [sentence for sentence in re.split(r"(?<=[.!?])\s+", strategy) if sentence not in claims]
                + [correction]
            ).strip()
            logger.warning(
                "Attack plan claims lethal this turn but the board math does not (%s); %s",
                " / ".join(claim[:120] for claim in claims),
                correction,
            )
        if lethal:
            return
        try:
            from arenamcp.combat_keywords import annotate_cant_be_blocked
            from arenamcp.combat_solver import evaluate_attack
            from arenamcp.combat_strategy import _controller, _eligible_blockers, _has, _is_int, _types
        except Exception as error:
            logger.debug("crackback guard unavailable: %s", error)
            return
        players = state.get("players") or []
        local = next((pl for pl in players if pl.get("is_local")), None)
        opponent = next((pl for pl in players if not pl.get("is_local")), None)
        if local is None or opponent is None:
            return
        battlefield = state.get("battlefield") or []
        annotate_cant_be_blocked(battlefield)
        ours = [
            card
            for card in battlefield
            if _controller(card) == local.get("seat_id")
            and "creature" in _types(card)
            and not card.get("is_tapped")
            and _is_int(card.get("power"))
            and _is_int(card.get("toughness"))
        ]
        by_name = {str(card.get("name", "")).lower(): card for card in ours}
        by_id = {card.get("instance_id"): card for card in ours}
        attacking = []
        for index, name in enumerate(declared.attacker_names):
            identity = (
                declared.attacker_instance_ids[index] if index < len(declared.attacker_instance_ids) else None
            )
            card = by_id.get(identity) or by_name.get(name.lower())
            if card is not None and card not in attacking:
                attacking.append(card)
        if not attacking:
            return
        theirs = [
            card
            for card in battlefield
            if _controller(card) == opponent.get("seat_id") and "creature" in _types(card)
        ]
        blockers = _eligible_blockers(state, opponent.get("seat_id"))
        our_life = int(local.get("life_total", 20))
        opp_life = int(opponent.get("life_total", 20))
        raw_attackers = (
            context.get("raw_attackers") or (state.get("decision_context") or {}).get("raw_attackers") or []
        )
        forced_ids = {
            int(entry.get("attackerInstanceId", entry.get("instanceId", 0)) or 0)
            for entry in raw_attackers
            if isinstance(entry, dict) and entry.get("mustAttack")
        }

        def life_after(attack_set: list[dict]) -> int:
            home = [
                card
                for card in ours
                if (card not in attack_set and card.get("instance_id") not in forced_ids)
                or _has(card, "vigilance")
            ]
            result = evaluate_attack(attack_set, home, blockers, opp_life, our_life, theirs, state=state)
            # Lifelink from this attack is available before their crackback.
            # 74ffd931 T14: a free 5-point lifelink hit from 4 life funds a
            # surviving Vendor chump; ignoring it wrongly held the Spider.
            return our_life + int(result.life_gained) - int(result.worst_case_crackback)

        try:
            initial_after = life_after(attacking)
        except Exception as error:
            logger.debug("crackback guard skipped: %s", error)
            return
        after = initial_after
        if after > self._CRACKBACK_DANGER_LIFE:
            return
        held: list[dict] = []
        remaining = list(attacking)
        while remaining and after <= self._CRACKBACK_DANGER_LIFE:
            # Hold the attacker that buys the most life per point of attack given up.
            # Mandatory attackers (mustAttack) cannot be held back.
            options = []
            for card in remaining:
                if card.get("instance_id") in forced_ids:
                    continue
                trial = [c for c in remaining if c is not card]
                try:
                    gain = life_after(trial) - after
                except Exception:
                    continue
                options.append((gain / max(1, int(card.get("power") or 0)), gain, card))
            if not options:
                break
            _ratio, gain, card = max(options, key=lambda item: (item[0], item[1]))
            if gain <= 0 and after > 0:
                break  # no hold helps and we survive: let it stand
            remaining = [c for c in remaining if c is not card]
            held.append(card)
            after = life_after(remaining) if remaining else life_after([])
        if not held or after <= initial_after:
            return
        held_names = [str(card.get("name") or "") for card in held]
        if after <= self._CRACKBACK_DANGER_LIFE and not remaining:
            note = f"holding everything back keeps us at {after}"
        else:
            note = f"holding {', '.join(held_names)} back keeps us at {after}"
        logger.warning(
            "Crackback guard: the planned attack leaves us at %d after their best attack (danger line %d); %s",
            life_after(attacking),
            self._CRACKBACK_DANGER_LIFE,
            note,
        )
        kept_ids = {card.get("instance_id") for card in remaining}
        kept_names = {str(card.get("name") or "").lower() for card in remaining}
        pairs = list(
            zip(
                declared.attacker_names,
                declared.attacker_instance_ids or [None] * len(declared.attacker_names),
                strict=False,
            )
        )
        keep = [
            (name, identity)
            for name, identity in pairs
            if (identity in kept_ids if identity is not None else name.lower() in kept_names)
        ]
        declared.attacker_names = [name for name, _ in keep]
        declared.guard_hold = not keep
        if declared.attacker_instance_ids:
            declared.attacker_instance_ids = [identity for _, identity in keep]
        declared.attacker_targets = {
            name: target
            for name, target in declared.attacker_targets.items()
            if name in declared.attacker_names
        }
        declared.reasoning = (declared.reasoning + " " if declared.reasoning else "") + (
            f"Crackback guard: not lethal this turn, and attacking with everything would leave us at "
            f"{life_after(attacking)} after their best attack; {note}."
        )
        self._remember_guard_hold(
            state,
            f"attack held by guard: {', '.join(held_names)} not attacking",
            f"crackback: attacking with everything would leave us at {life_after(attacking)}; {note}",
        )
        plan.fallback_reason = "planner_crackback_guard"
        from arenamcp.narration import spoken_list, spoken_name

        plan.voice_advice = (
            f"Holding {spoken_list([spoken_name(n) for n in held_names])} back: not lethal this turn, "
            f"and their crackback would leave us at {life_after(attacking)}."
        )

    def _push_solver_attack(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """On a big board (no model call), push the line search's attack over the combat solver's
        declaration when it ends worse (``_push_line_attack``, ledger #178).

        The bridge declares the solver's pick (``combat_strategy.combat_choice``) for an empty plan;
        that pick is computed here on the same snapshot (memoized, so the bridge's own call is
        free when the board has not moved) and judged like a model's declaration.
        """
        if str(context.get("type") or "").lower() != "declare_attackers" or plan.actions:
            return
        try:
            from arenamcp import line_guard

            if line_guard.attack_push_mode() == "off":
                return
            from arenamcp.combat_strategy import combat_choice

            choice = combat_choice(state)
        except Exception as error:  # the strategic layer never blocks a declaration
            logger.debug("solver attack push skipped: %s", error)
            return
        ids = sorted(int(i) for i in (choice.assignments if choice is not None else {}) or {})
        cards = {_as_int(card.get("instance_id")): card for card in state.get("battlefield") or []}
        solver = GameAction(
            ActionType.DECLARE_ATTACKERS,
            attacker_names=[str((cards.get(i) or {}).get("name") or f"#{i}") for i in ids],
            attacker_instance_ids=ids,
            reasoning=f"combat solver: {choice.explanation}" if choice is not None else "combat solver",
        )
        probe = ActionPlan(actions=[solver], overall_strategy="the combat solver's declaration")
        if self._push_line_attack(probe, state, context, solver, source="solver"):
            plan.actions = probe.actions
            plan.overall_strategy = probe.overall_strategy
            plan.voice_advice = probe.voice_advice
            plan.fallback_reason = FALLBACK_ATTACK_PUSH
            detail = "the line search's attack over the solver's"
            plan.fallback_detail = f"{plan.fallback_detail}; {detail}" if plan.fallback_detail else detail

    def _push_line_attack(
        self,
        plan: ActionPlan,
        state: dict,
        context: dict,
        declared: GameAction | None,
        *,
        source: str = "model",
    ) -> bool:
        """Declare the line search's attack instead of one that ends worse (ledger #178); True when done.

        2026-10-19 match c0af235f T12 (15:21:41): twenty attackers (Leonardo
        27/3) against seven blockers; the board facts said holding is dead on
        T15 and attacking the only survivor, and the empty declaration
        ("Stabilize behind the token wall") stood: every combat guard only
        holds attackers back. See :func:`arenamcp.line_guard.attack_push` (never
        on lethal, all-in, an unknown-P/T creature or without a usable search).
        ``declared`` None: the plan attacks with nobody (Done / pass). Shadow by
        default (``ARENAMCP_ATTACK_PUSH``): 'shadow' logs "attack_push [shadow]:
        would attack with X (hold dead T15, attack survives ...)"; 'on' replaces
        the plan with the line's attack, which the bridge sends as it is
        (``line_push``: no losing-attack thinning, no solver override).
        """
        try:
            from arenamcp import line_guard

            if line_guard.attack_push_mode() == "off":
                return False
            from arenamcp.board_assessment import assess
            from arenamcp.combat_identity import resolve_combatants

            eligible = [int(i) for i in context.get("legal_attacker_ids") or [] if str(i).isdigit()] or [
                int(entry.get("attackerInstanceId") or 0) for entry in context.get("raw_attackers") or []
            ]
            names = list(declared.attacker_names) if declared is not None else []
            identities = list(declared.attacker_instance_ids) if declared is not None else []
            if len(identities) != len(names):
                identities = resolve_combatants(names, state, eligible, local_side=True)
            assessment = assess(state)
            result = getattr(assessment, "line_search", None)
            if assessment is None or result is None:
                return False
            verdict = line_guard.attack_push(
                result,
                identities,
                state,
                eligible=eligible,
                lethal_now=assessment.lethal_now,
                all_in=assessment.all_in,
                unknown_bodies=[u for u in assessment.unknowns if "unknown power/toughness" in u],
            )
        except Exception as error:  # the strategic layer never blocks a declaration
            logger.debug("attack push skipped: %s", error)
            return False
        if verdict is None:
            return False
        source_action = declared if declared is not None else (plan.actions[0] if plan.actions else None)
        original = _model_reasoning(plan, source_action) if source_action is not None else ""
        if not verdict.applies:
            logger.info(
                "attack_push [%s]: would attack with %s (%s) [%s planned: %s]",
                verdict.setting,
                ", ".join(verdict.attack_names),
                verdict.reason,
                source,
                original[:200] or "no reason given",
            )
            return False
        from arenamcp.narration import spoken_list, spoken_name

        names = list(verdict.attack_names)
        attack = GameAction(
            ActionType.DECLARE_ATTACKERS,
            attacker_names=names,
            attacker_instance_ids=list(verdict.attack_ids),
            attacker_targets={name: verdict.at_walkers.get(name, "Opponent") for name in names},
            reasoning=verdict.summary,
            model_reasoning=original,
            line_push=True,
        )
        logger.warning(
            "attack_push: attacking with %s (%s) [%s planned: %s]",
            ", ".join(names),
            verdict.reason,
            source,
            original[:200] or "no reason given",
        )
        who = spoken_list([spoken_name(name) for name in dict.fromkeys(names)])
        plan.actions = [attack]
        plan.fallback_reason = FALLBACK_ATTACK_PUSH
        plan.overall_strategy = (
            f"Attack with {who}: by the board math, "
            f"{'holding' if not identities else 'the planned attack'} ends {verdict.declared_text}; "
            f"this attack {verdict.attack_text}."
        )
        plan.voice_advice = f"Attacking with {who}: by the board math, holding back ends worse."
        return True

    def _check_attack_premises(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Append the board facts an attack's "tapped enemy limits crackback" premise ignores.

        2026-11-12 (Gar vs Minsc T8, recorded via the GRE bridge): the plan
        attacked our hasty 4/4 Boo at their 3-loyalty Minsc saying "their big
        Boo is tapped so crackback is limited" while their untapped Curator
        3/3 and Halfling 2/3 could double block (killing the 4/4 and leaving
        the walker standing even through trample) and their Boo untaps
        normally next turn. The typed-decision hook
        (:meth:`_correct_tapped_crackback_claim`) never sees that shape: the
        recorded request arrives with empty typed options and
        ``build_pending_decision`` returns None for every attack alias, so
        the correction rides this plan guard, which runs on every plan.

        Narration-only: the pick stands, the DECLARE_ATTACKERS action's
        reasoning — what ``_record_combat_decision`` records first — is
        corrected: a kill claim the validated verdict contradicts is
        REPLACED by its attack intent plus the verdict, otherwise the board
        facts are appended. Also states the reversal when the attack spends
        a creature committed as a blocker earlier this turn. See
        :mod:`arenamcp.attack_premises` for the solver-backed evaluation.
        """
        if str(context.get("type") or "").lower() != "declare_attackers":
            return
        declared = next((a for a in plan.actions if a.action_type == ActionType.DECLARE_ATTACKERS), None)
        self._check_false_blocker_hold(plan, state, context, declared)
        if declared is None or not declared.attacker_names:
            return
        original = _model_reasoning(plan, declared)
        if not original:
            return
        from arenamcp.attack_premises import (
            held_blocker_reconciliation,
            tapped_crackback_correction,
            validated_attack_outcome,
        )
        from arenamcp.combat_identity import resolve_combatants

        identities = list(declared.attacker_instance_ids)
        if len(identities) != len(declared.attacker_names):
            eligible = [int(i) for i in context.get("legal_attacker_ids") or [] if str(i).isdigit()] or [
                int(entry.get("attackerInstanceId") or 0) for entry in context.get("raw_attackers") or []
            ]
            try:
                identities = resolve_combatants(declared.attacker_names, state, eligible, local_side=True)
            except (KeyError, TypeError, ValueError):
                identities = []
        cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
        attackers = [cards[i] for i in identities if i in cards] or None
        shared = declared.target_names[0] if len(declared.target_names) == 1 else ""
        target = next(
            (
                declared.attacker_targets.get(name) or shared
                for name in declared.attacker_names
                if declared.attacker_targets.get(name) or shared
            ),
            "",
        )
        correction = tapped_crackback_correction(state, original, attackers=attackers, target=target)
        reconciliation = held_blocker_reconciliation(
            self._memory().this_turn(state),
            declared.attacker_names,
            outcome=validated_attack_outcome(state, attackers, target),
        )
        if not correction.text and not reconciliation:
            return
        updated = str(declared.reasoning or "")
        if correction.mode == "replace" and correction.sentence in updated:
            updated = updated.replace(correction.sentence, correction.text)
            if reconciliation and reconciliation.strip() not in updated:
                updated = f"{updated.rstrip()} {reconciliation}".strip()
        else:
            additions = " ".join(part for part in (correction.text, reconciliation) if part)
            if not additions or additions.strip() in updated:
                return  # already corrected (e.g. by the typed-decision hook) — never duplicate
            updated = f"{updated.rstrip()} {additions}".strip()
        declared.reasoning = updated
        logger.warning(
            "attack reasoning rested on a tapped-enemy premise; reasoning corrected (%s)",
            "; ".join(
                filter(
                    None,
                    (
                        correction.mode and f"mode={correction.mode}",
                        correction.text[:60],
                        reconciliation[:60],
                    ),
                )
            ),
        )

    def _check_false_blocker_hold(
        self,
        plan: ActionPlan,
        state: dict,
        context: dict,
        declared: GameAction | None,
    ) -> None:
        """Correct a declare-attackers hold reason that expects a creature to block an unblockable threat."""
        from arenamcp.attack_premises import false_blocker_hold_correction
        from arenamcp.combat_identity import resolve_combatants
        from arenamcp.combat_keywords import has_combat_keyword, is_creature_now

        eligible = [int(i) for i in context.get("legal_attacker_ids") or [] if str(i).isdigit()] or [
            int(entry.get("attackerInstanceId") or 0)
            for entry in context.get("raw_attackers") or []
            if isinstance(entry, dict)
        ]
        attacking_ids: set[int] = set()
        if declared is not None and declared.attacker_names:
            identities = list(declared.attacker_instance_ids)
            if len(identities) != len(declared.attacker_names):
                try:
                    identities = resolve_combatants(declared.attacker_names, state, eligible, local_side=True)
                except (KeyError, TypeError, ValueError):
                    identities = []
            attacking_ids = set(identities)

        local_seat = state.get("local_seat_id")
        if local_seat is None:
            local_seat = next(
                (p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")),
                None,
            )
        battlefield = state.get("battlefield") or []
        # Include all untapped creatures that will be available to block next turn:
        # held attackers, summoning-sick Main 1 plays, defenders, and vigilant attackers.
        held = [
            card
            for card in battlefield
            if isinstance(card, dict)
            and card.get("controller_seat_id") == local_seat
            and is_creature_now(card)
            and not card.get("is_tapped")
            and (card.get("instance_id") not in attacking_ids or has_combat_keyword(card, "vigilance"))
        ]
        if not held:
            return

        target_action = declared or (plan.actions[0] if plan.actions else None)
        changed = False
        if target_action is not None and target_action.reasoning:
            corr = false_blocker_hold_correction(state, target_action.reasoning, held_creatures=held)
            if corr.text and corr.sentence in target_action.reasoning:
                target_action.reasoning = target_action.reasoning.replace(corr.sentence, corr.text)
                changed = True
        if plan.overall_strategy:
            corr = false_blocker_hold_correction(state, plan.overall_strategy, held_creatures=held)
            if corr.text and corr.sentence in plan.overall_strategy:
                plan.overall_strategy = plan.overall_strategy.replace(corr.sentence, corr.text)
                changed = True
        if plan.voice_advice:
            corr = false_blocker_hold_correction(state, plan.voice_advice, held_creatures=held)
            if corr.text and corr.sentence in plan.voice_advice:
                plan.voice_advice = plan.voice_advice.replace(corr.sentence, corr.text)
                changed = True
        if changed:
            logger.warning(
                "attack hold reasoning rested on an illegal block premise; corrected to: %s",
                (plan.overall_strategy or (target_action.reasoning if target_action else ""))[:120],
            )

    def _check_attack_line(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Hold declared attackers the searched lines keep home when attacking dies sooner (ledger #152).

        2026-10-19 match 633f56bd T11 (13:59:54): both Slickshot Show-Offs
        attacked ("No untapped blockers; free 4 flying damage" — it was 2;
        "saving burn" with an empty hand) while the line search said holding
        survives (life 10, 6, 2) and attacking is dead on T16. Untapped they
        would have blocked; their next attack took 8. The crackback guard only
        looks one attack ahead (10 - 6 = 4, above its danger line).

        Runs last, on the declaration the losing-attack, free-attack and
        crackback guards leave: see :func:`arenamcp.line_guard.attack_line_guard`
        (never on lethal, all-in, a planeswalker recipient, an unknown-P/T
        creature or without a usable search). Shadow by default
        (``ARENAMCP_ATTACK_LINE_GUARD``): 'shadow' logs what it would hold;
        'on' holds it, and a declaration emptied this way is a ``guard_hold``
        (#75) the bridge does not refill.

        First the push (ledger #178, ``_push_line_attack``): a declaration
        (an empty one included) the line search's attack beats is replaced by
        that attack, and nothing after it thins it. The push only adds
        attackers; holding them back is this guard's.
        """
        if str(context.get("type") or "").lower() != "declare_attackers":
            return
        declared = next((a for a in plan.actions if a.action_type == ActionType.DECLARE_ATTACKERS), None)
        no_attack = (
            declared is None
            and bool(plan.actions)
            and all(
                a.action_type in (ActionType.CLICK_BUTTON, ActionType.PASS_PRIORITY) for a in plan.actions
            )
        )
        if (declared is not None and len(plan.actions) == 1) or no_attack:
            if self._push_line_attack(plan, state, context, declared):
                return
        if declared is None or not declared.attacker_names:
            return
        try:
            from arenamcp import line_guard
            from arenamcp.board_assessment import assess
            from arenamcp.combat_identity import resolve_combatants
            from arenamcp.combat_strategy import _walker_target_id

            if line_guard.attack_line_mode() == "off":
                return
            identities = list(declared.attacker_instance_ids)
            if len(identities) != len(declared.attacker_names):
                eligible = [int(i) for i in context.get("legal_attacker_ids") or [] if str(i).isdigit()] or [
                    int(entry.get("attackerInstanceId") or 0) for entry in context.get("raw_attackers") or []
                ]
                identities = resolve_combatants(declared.attacker_names, state, eligible, local_side=True)
            cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
            opponent = next(
                (p.get("seat_id") for p in state.get("players") or [] if not p.get("is_local")), None
            )
            shared = declared.target_names[0] if len(declared.target_names) == 1 else ""
            recipients = [declared.attacker_targets.get(name) or shared for name in declared.attacker_names]
            if any(_walker_target_id(target, cards, opponent) is not None for target in recipients if target):
                return  # an attack at a planeswalker is judged by what it does to the walker
            assessment = assess(state)
            result = getattr(assessment, "line_search", None)
            if assessment is None or result is None:
                return
            verdict = line_guard.attack_line_guard(
                result,
                identities,
                state,
                lethal_now=assessment.lethal_now,
                all_in=assessment.all_in,
                unknown_bodies=[u for u in assessment.unknowns if "unknown power/toughness" in u],
            )
        except Exception as error:  # the strategic layer never blocks a declaration
            logger.debug("attack line guard skipped: %s", error)
            return
        if verdict is None:
            return
        original = _model_reasoning(plan, declared)
        if not verdict.applies:
            logger.info(
                "attack_line_guard [%s]: would hold %s (%s) [model planned: %s]",
                verdict.setting,
                ", ".join(verdict.hold_names),
                verdict.reason,
                original[:200] or "no reason given",
            )
            return
        raw_attackers = (
            context.get("raw_attackers") or (state.get("decision_context") or {}).get("raw_attackers") or []
        )
        forced_ids = {
            int(entry.get("attackerInstanceId", entry.get("instanceId", 0)) or 0)
            for entry in raw_attackers
            if isinstance(entry, dict) and entry.get("mustAttack")
        }
        held = set(verdict.hold_ids) - forced_ids
        if not held:
            return
        pairs = list(zip(declared.attacker_names, identities, strict=True))
        keep = [(name, identity) for name, identity in pairs if identity not in held]
        logger.warning(
            "attack_line_guard: holding %s (%s) [model planned: %s]",
            ", ".join(verdict.hold_names),
            verdict.reason,
            original[:200] or "no reason given",
        )
        declared.attacker_names = [name for name, _ in keep]
        if declared.attacker_instance_ids:
            declared.attacker_instance_ids = [identity for _, identity in keep]
        declared.attacker_targets = {
            name: target
            for name, target in declared.attacker_targets.items()
            if name in declared.attacker_names
        }
        if not keep:
            declared.target_names = []
            declared.guard_hold = True
        declared.reasoning = verdict.summary
        declared.model_reasoning = declared.model_reasoning or original
        self._remember_guard_hold(
            state,
            f"attack held by guard: {', '.join(verdict.hold_names)} not attacking",
            f"line search: {verdict.reason}",
        )
        from arenamcp.narration import spoken_list, spoken_name

        who = spoken_list([spoken_name(name) for name in verdict.hold_names])
        plan.fallback_reason = "planner_attack_line_guard"
        plan.overall_strategy = (
            f"Hold back {who}: by the board math, attacking is {verdict.attack_text}, "
            f"holding {verdict.hold_text}."
        )
        plan.voice_advice = (
            f"Not attacking with {who}: by the board math, attacking is {verdict.attack_text}."
            + (f" {plan.spoken_actions()}" if keep else "")
        )

    def _ensure_mandatory_attacks(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Include every GRE ``mustAttack`` creature in a DeclareAttackers declaration.

        Creatures with mandatory attack requirements (e.g. Howlsquad Heavy's
        Goblin token with "attacks this combat if able") must be declared as
        attackers for Arena to allow ``SubmitAttackers``.
        """
        if str(context.get("type") or "").lower() != "declare_attackers":
            return
        raw_attackers = (
            context.get("raw_attackers") or (state.get("decision_context") or {}).get("raw_attackers") or []
        )
        forced_ids = [
            int(entry.get("attackerInstanceId", entry.get("instanceId", 0)) or 0)
            for entry in raw_attackers
            if isinstance(entry, dict) and entry.get("mustAttack")
        ]
        forced_ids = [iid for iid in forced_ids if iid > 0]
        if not forced_ids:
            return
        actions = plan.actions
        declared = next((a for a in actions if a.action_type == ActionType.DECLARE_ATTACKERS), None)
        no_attack = (
            declared is None
            and bool(actions)
            and all(a.action_type in (ActionType.CLICK_BUTTON, ActionType.PASS_PRIORITY) for a in actions)
        )
        if declared is None and not no_attack:
            return
        planned_ids: set[int] = set(declared.attacker_instance_ids) if declared else set()
        if declared and declared.attacker_names and not planned_ids:
            try:
                from arenamcp.combat_identity import resolve_combatants

                eligible = [int(i) for i in context.get("legal_attacker_ids") or [] if str(i).isdigit()] or [
                    int(entry.get("attackerInstanceId") or 0)
                    for entry in raw_attackers
                    if isinstance(entry, dict)
                ]
                planned_ids = set(
                    resolve_combatants(declared.attacker_names, state, eligible, local_side=True)
                )
            except Exception:
                planned_ids = set()
        cards = {_as_int(card.get("instance_id")): card for card in state.get("battlefield") or []}
        missing = [iid for iid in forced_ids if iid not in planned_ids]
        if not missing:
            return
        if declared is None:
            declared = GameAction(ActionType.DECLARE_ATTACKERS)
            plan.actions = [declared]
        declared.guard_hold = False
        bind_ids = not declared.attacker_names or bool(declared.attacker_instance_ids)
        added_names: list[str] = []
        for iid in missing:
            card = cards.get(iid) or {}
            base_name = str(card.get("name") or f"Creature {iid}")
            label = f"{base_name} [id:{iid}]" if bind_ids else base_name
            declared.attacker_names.append(label)
            if bind_ids:
                declared.attacker_instance_ids.append(iid)
            declared.attacker_targets.setdefault(label, "Opponent")
            added_names.append(base_name)
        logger.warning(
            "Mandatory-attack guard: adding mustAttack creature(s) %s %s to declaration",
            added_names,
            missing,
        )
        note = f"Mandatory attack: {', '.join(added_names)} must attack if able."
        declared.reasoning = (declared.reasoning + " " if declared.reasoning else "") + note

    def _ensure_free_attacks(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Attack with every free attacker whatever the model planned (WP13, first half).

        2026-10-08 FRA QuickDraft game 1: three declare-attackers windows were
        answered "Develop behind their unblockable clock" / "Defensive
        posture" / "Stabilize at 7 life" while the board facts said the
        attack was free; game 2 T8-T10 sent one flyer into an empty board.
        :func:`combat_strategy.free_attackers` names the largest set whose
        attackers all survive their best blocks, that gets damage through,
        and that lets no more crackback through than holding everything.
        That set is always declared: the model may add attackers (its own
        picks survive the losing-attack guard above) but never drop free
        ones. Lethal and all-in boards keep their own rules (free_attackers
        returns None for all-in; a lethal plan already attacks).
        """
        if str(context.get("type") or "").lower() != "declare_attackers":
            return
        actions = plan.actions
        declared = next((a for a in actions if a.action_type == ActionType.DECLARE_ATTACKERS), None)
        no_attack = declared is None and all(
            a.action_type in (ActionType.CLICK_BUTTON, ActionType.PASS_PRIORITY) for a in actions
        )
        if declared is None and not no_attack:
            return  # the plan does something else first; leave it alone
        from arenamcp.combat_strategy import free_attackers

        try:
            free = free_attackers(state)
        except Exception as error:  # never block a declaration on the rule's own failure
            logger.debug("free-attack rule failed: %s", error)
            return
        if free is None:
            return
        planned_ids = set(declared.attacker_instance_ids) if declared else set()
        planned_names = {name.lower() for name in (declared.attacker_names if declared else [])}
        missing = [
            (name, identity)
            for name, identity in zip(free.attacker_names, free.attacker_ids, strict=True)
            if identity not in planned_ids and name.lower() not in planned_names
        ]
        if not missing:
            return
        if declared is None:
            declared = GameAction(ActionType.DECLARE_ATTACKERS)
            plan.actions = [declared]
        # Attackers bound by name only (the model's convention) stay name-bound:
        # the bridge refuses a declaration whose ids and names disagree in length.
        bind_ids = not declared.attacker_names or bool(declared.attacker_instance_ids)
        for name, identity in missing:
            declared.attacker_names.append(name)
            if bind_ids:
                declared.attacker_instance_ids.append(identity)
            declared.attacker_targets.setdefault(name, "Opponent")
        from arenamcp.narration import spoken_list, spoken_name

        added = spoken_list([spoken_name(name) for name, _ in missing])
        logger.warning("Free attack: adding %s to the declaration — %s", added, free.explanation)
        declared.reasoning = (declared.reasoning + " " if declared.reasoning else "") + (
            f"Free attack: {free.explanation}."
        )
        plan.fallback_reason = "planner_free_attack"
        plan.overall_strategy = f"Free attack with {added}: {free.damage} damage through and nothing dies."
        plan.voice_advice = f"Attacking with {added}: {free.damage} through and nothing dies."

    def _check_block_recovery(self, plan: ActionPlan, state: dict, context: dict) -> None:
        """Price supported recovery before committing a same-outcome trade."""
        if len(plan.actions) != 1 or plan.actions[0].action_type != ActionType.DECLARE_BLOCKERS:
            return
        from arenamcp.combat_recovery import improve_block_recovery

        action = plan.actions[0]
        book = self._deck_playbook()
        forecast_state = {**state, "deck_catalog": book.catalog} if book is not None else state
        improved = improve_block_recovery(forecast_state, context, action.blocker_instance_assignments)
        if improved is None:
            return
        assignments, explanation = improved
        cards = {c.get("instance_id"): c for c in state.get("battlefield", [])}

        def label(iid):
            card = cards[iid]
            token = card.get("is_token") or "token" in str(card.get("object_kind", "")).lower()
            return f"{'*' if token else ''}{card.get('name', 'Creature')} [id:{iid}]"

        original = _model_reasoning(plan, action)
        logger.info(
            "Combat recovery comparison changed %s to %s: %s [model planned: %s]",
            action.blocker_instance_assignments,
            assignments,
            explanation,
            original[:200] or "no reason given",
        )
        action.blocker_instance_assignments = assignments
        action.blocker_assignments = {label(b): label(a) for b, a in assignments.items()}
        action.reasoning = explanation
        action.model_reasoning = action.model_reasoning or original
        blocks = "; ".join(f"{label(b)} against {label(a)}" for b, a in assignments.items())
        if explanation.startswith("Identical copy"):
            plan.fallback_reason = "planner_commander_identity"
            plan.overall_strategy = "Same combat outcome; lose the commander (recoverable from the command zone) rather than a token copy."
            plan.voice_advice = f"Blocking with {blocks}: the commander comes back from the command zone, a token copy would not."
        else:
            plan.fallback_reason = "planner_combat_recovery"
            plan.overall_strategy = (
                "Keep the same combat outcome and use affordable commander recovery to rebuild resources."
            )
            plan.voice_advice = (
                f"Blocking with {blocks} to rebuild through an affordable recast of my commander."
            )
        local = next((p for p in state.get("players", []) if p.get("is_local")), {})
        recovering = set(assignments) & set(local.get("commander_ids") or [])
        if len(recovering) == 1 and state.get("match_id") and state.get("turn", {}).get("turn_number"):
            iid = next(iter(recovering))
            self._planned_recovery = (
                state["match_id"],
                state["turn"]["turn_number"],
                cards[iid].get("grp_id"),
                iid,
            )

    _NON_INTENT_PREFIXES: tuple[str, ...] = (
        "[land-drop-first]",
        "[auto-pick]",
    )

    def _maybe_capture_turn_intent(
        self,
        plan: ActionPlan,
        game_state: dict[str, Any],
        current_turn: int,
    ) -> None:
        """Lock the first strategic plan of the turn as the turn intent."""
        if self._turn_intent:
            return
        strategy = (plan.overall_strategy or "").strip()
        if not strategy:
            return
        # Skip deterministic/auto-pick markers — they're not strategy.
        if any(strategy.startswith(p) for p in self._NON_INTENT_PREFIXES):
            return
        if not plan.actions:
            return
        first_action = plan.actions[0].action_type.value
        if first_action in ("pass_priority", "mulligan_keep", "mulligan_mull"):
            return
        # Only lock intent on our own turn — we don't make turn-level plans
        # for opponent priority windows.
        local_seat = game_state.get("local_seat_id")
        if local_seat is None:
            for player in game_state.get("players", []):
                if player.get("is_local"):
                    local_seat = player.get("seat_id")
                    break
        turn_dict = game_state.get("turn") if isinstance(game_state.get("turn"), dict) else {}
        active_player = turn_dict.get("active_player")
        if local_seat is None or active_player != local_seat:
            return
        self._turn_intent = strategy
        self._turn_memo_turn = current_turn
        logger.info(f"Turn {current_turn} intent locked: {strategy}")

    # ── Multi-step turn plan ─────────────────────────────────────────

    # Action types that count as "user-visible plays" worth showing in
    # the turn plan. Mana abilities, casting-time sub-decisions, search
    # prompts, and similar mid-spell mechanics are intentionally excluded.
    _TURN_PLAN_USER_VISIBLE_ACTIONS = frozenset(
        {
            "play_land",
            "cast_spell",
            "activate_ability",
            "declare_attackers",
            "declare_blockers",
        }
    )

    def _is_own_actions_available_window(
        self,
        game_state: dict[str, Any],
        decision_context: dict[str, Any] | None,
    ) -> bool:
        """Are we in a normal own-turn ActionsAvailable priority window?"""
        bridge_request = (game_state.get("_bridge_request_type") or "").strip()
        bridge_class = (game_state.get("_bridge_request_class") or "").strip()
        # Allow empty (test states) or ActionsAvailable-family.
        ok_requests = self._ACTIONS_AVAILABLE_PREFLIGHT_REQUESTS
        if (bridge_request and bridge_request not in ok_requests) or (
            bridge_class and bridge_class not in ok_requests
        ):
            return False
        dc_type = (decision_context or {}).get("type", "")
        if dc_type and dc_type != "actions_available":
            return False
        local_seat = game_state.get("local_seat_id")
        if local_seat is None:
            for player in game_state.get("players", []):
                if player.get("is_local"):
                    local_seat = player.get("seat_id")
                    break
        if local_seat is None:
            return False
        turn_dict = game_state.get("turn") if isinstance(game_state.get("turn"), dict) else {}
        active_player = turn_dict.get("active_player")
        return active_player == local_seat

    def _parse_turn_plan_response(
        self,
        response: str,
        current_turn: int,
    ) -> TurnPlan | None:
        """Defensively parse the JSON {"turn_plan": {"steps": [...]}} shape.

        The turn plan rides along on the first own-turn action call (R2,
        2026-07-06), so ``response`` is that merged action response.
        """
        return parse_turn_plan_response(response, current_turn, self._TURN_PLAN_USER_VISIBLE_ACTIONS)

    def advance_turn_plan(self, executed_action: GameAction) -> str:
        """Advance the active turn plan for an executed action.

        Returns:
            "advanced" — a plan step (the current one, or a later one via
                look-ahead) matched and was marked done; any stepped-over
                steps are marked "skipped".
            "neutral"  — nothing to conclude: no active plan, or the action
                isn't user-visible (pass / pay costs / sub-decisions). NOT
                divergence — 3/6 match-2 plan invalidations on 2026-07-05
                were benign passes the old boolean couldn't distinguish
                (P2-8).
            "diverged" — a user-visible action matching no remaining step;
                the caller may invalidate/replan.
        """
        plan = self._active_turn_plan
        if plan is None or plan.current_idx >= len(plan.steps):
            return "neutral"
        if executed_action is None:
            return "neutral"

        executed_type = executed_action.action_type.value
        if executed_type not in self._TURN_PLAN_USER_VISIBLE_ACTIONS:
            return "neutral"

        def _matches(step: TurnPlanStep) -> bool:
            if step.action_type != executed_type:
                return False
            # For attack/block, we don't compare card names (aggregate).
            if executed_type in ("declare_attackers", "declare_blockers"):
                return True
            executed_name = self._strip_decoration(executed_action.card_name or "").lower()
            expected_name = self._strip_decoration(step.card_name or "").lower()
            return not (expected_name and executed_name and expected_name != executed_name)

        # Current step first, then look-ahead: a later step executing early
        # (e.g. the land-drop preflight already performed step 1) marks the
        # stepped-over ones "skipped" instead of reading as divergence.
        for offset, step in enumerate(plan.steps[plan.current_idx :]):
            if _matches(step):
                for skipped in plan.steps[plan.current_idx : plan.current_idx + offset]:
                    skipped.status = "skipped"
                plan.current_idx += offset
                plan.mark_current_done()
                return "advanced"
        return "diverged"

    def note_executed(self, action: GameAction) -> None:
        """Record a VERIFIED executed action for this turn's prompts (P1-7)."""
        if action is None:
            return
        rep = (
            f"{action.action_type.value}({action.card_name})"
            if action.card_name
            else action.action_type.value
        )
        if rep not in self._turn_executed:
            self._turn_executed.append(rep)

    def has_pending_attack_intent(self) -> bool:
        """True if the active turn plan still has an un-executed attack step.

        Used by the autopilot to avoid auto-confirming an *empty* attacker
        declaration (``Done (confirm attackers)`` with nobody attacking) when
        the locked turn plan for this turn intended to swing. Without this
        guard the bridge submits ``DeclareAttackersSubmit`` with no attackers
        and the planned attack silently evaporates.
        """
        plan = self._active_turn_plan
        if plan is None:
            return False
        return any(step.action_type == "declare_attackers" and step.status != "done" for step in plan.steps)

    def invalidate_turn_plan(self, reason: str = "") -> None:
        """Drop the active turn plan and stash the reason for the UI to show."""
        plan = self._active_turn_plan
        if plan is None:
            return
        # Preserve the reason on a synthetic empty plan so the UI gets one
        # last event with the explanation before the panel hides / replans.
        logger.info(f"Turn plan invalidated: {reason or '<no reason>'}")
        plan.last_replanned_reason = reason or "diverged"
        # Clear; the next turn's first own-turn call requests a fresh one.
        self._active_turn_plan = None

    def _format_turn_plan_for_prompt(self, plan: TurnPlan) -> str:
        """Render the active turn plan as a structured prompt block."""
        remaining_lines: list[str] = []
        done_lines: list[str] = []
        for idx, step in enumerate(plan.steps):
            label = self._humanize_turn_plan_step(step)
            if step.status == "done":
                done_lines.append(f"  ✓ {label}")
            elif idx == plan.current_idx:
                remaining_lines.append(f"  → {label} (currently expected next)")
            else:
                remaining_lines.append(f"  ☐ {label}")

        sections = [f"\nTURN PLAN (turn {plan.turn_number}) — remaining:"]
        if remaining_lines:
            sections.extend(remaining_lines)
        else:
            sections.append("  (no remaining steps)")
        if done_lines:
            sections.append("Already done: " + ", ".join(line.strip() for line in done_lines))
        return "\n".join(sections)

    @staticmethod
    def _humanize_turn_plan_step(step: TurnPlanStep) -> str:
        """Render a single step as a human-readable label."""
        action = step.action_type
        name = step.card_name.strip()
        if action == "play_land":
            return f"Play Land: {name}" if name else "Play Land"
        if action == "cast_spell":
            return f"Cast {name}" if name else "Cast spell"
        if action == "activate_ability":
            return f"Activate Ability: {name}" if name else "Activate Ability"
        if action == "declare_attackers":
            return "Declare Attackers"
        if action == "declare_blockers":
            return "Declare Blockers"
        if name:
            return f"{action}: {name}"
        return action

    def get_turn_plan_payload(self) -> dict[str, Any] | None:
        """Serialize the active turn plan into a dict for the pipe event.

        Returns None when there's no active plan.
        """
        plan = self._active_turn_plan
        if plan is None:
            return None
        return {
            "turn_number": plan.turn_number,
            "steps": [
                {
                    "action_type": s.action_type,
                    "card_name": s.card_name,
                    "target_names": list(s.target_names),
                    "rationale": s.rationale,
                    "status": s.status,
                }
                for s in plan.steps
            ],
            "current_idx": plan.current_idx,
            "replanned_reason": plan.last_replanned_reason,
        }

    def sync_turn_plan_from_game_plan(self, game_state: dict[str, Any]) -> TurnPlan | None:
        """Project ``GamePlanManager.current_step`` onto ``self._active_turn_plan``."""
        step_source = getattr(self, "_plan_step_source", None)
        if not callable(step_source):
            return None
        step = step_source(game_state)
        if not isinstance(step, dict):
            if getattr(self, "_turn_plan_from_game_plan", False):
                self._active_turn_plan = None
            return None
        from arenamcp.decision_memory import _TURN_STEPS, turn_window
        from arenamcp.game_plan import _ANY_NOTE, _DONE, _NO_ATTACK, _ON_STACK, _plain, _round, _with_progress

        marked = _with_progress(step, None, game_state)
        turn_num = _round((game_state.get("turn") or {}).get("turn_number"), 0) or _round(
            marked.get("turn"), 0
        )
        steps: list[TurnPlanStep] = []
        raw_land = str(marked.get("land") or "").strip()
        if raw_land:
            land_done = raw_land.endswith(_DONE)
            land_name = raw_land[: -len(_DONE)].strip() if land_done else raw_land
            if land_name and land_name.lower() != "none":
                steps.append(
                    TurnPlanStep(
                        action_type="play_land",
                        card_name=land_name,
                        status="done" if land_done else "pending",
                    )
                )
        raw_casts = marked.get("cast") or []
        if isinstance(raw_casts, str):
            raw_casts = [p.strip() for p in re.split(r"\s*\+\s*|\s*;\s*|\s+and\s+", raw_casts) if p.strip()]
        for entry in raw_casts:
            raw_entry = str(entry or "").strip()
            if not raw_entry:
                continue
            if raw_entry.endswith(_DONE):
                status = "done"
                rationale = ""
                clean = raw_entry[: -len(_DONE)].strip()
            elif raw_entry.endswith(_ON_STACK):
                status = "current"
                rationale = "on stack (resolving)"
                clean = raw_entry[: -len(_ON_STACK)].strip()
            else:
                status = "pending"
                rationale = ""
                clean = raw_entry
            clean = _ANY_NOTE.sub("", clean).strip()
            if clean:
                steps.append(
                    TurnPlanStep(
                        action_type="cast_spell",
                        card_name=clean,
                        rationale=rationale,
                        status=status,
                    )
                )
        raw_attack = str(marked.get("attack") or "").strip()
        plain_attack = _plain(raw_attack)
        if plain_attack and plain_attack != "no" and not _NO_ATTACK.match(plain_attack):
            win = turn_window(game_state)
            past_combat = _local_turn(game_state) and win is not None and win >= _TURN_STEPS.index("main2")
            steps.append(
                TurnPlanStep(
                    action_type="declare_attackers",
                    card_name=raw_attack,
                    status="done" if past_combat else "pending",
                )
            )
        current_idx = next((idx for idx, s in enumerate(steps) if s.status == "current"), None)
        if current_idx is None:
            current_idx = next(
                (idx for idx, s in enumerate(steps) if s.status not in ("done", "skipped")),
                len(steps),
            )
            if current_idx < len(steps) and steps[current_idx].status == "pending":
                steps[current_idx].status = "current"
        projected = TurnPlan(turn_number=turn_num, steps=steps, current_idx=current_idx)
        self._active_turn_plan = projected
        self._turn_plan_from_game_plan = True
        return projected

    @staticmethod
    def _resolve_raw_actions_for_matching(
        game_state: dict[str, Any],
        legal_actions_raw: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Choose the freshest raw GRE actions for ref attachment."""
        if legal_actions_raw is not None:
            return legal_actions_raw

        bridge_request = game_state.get("_bridge_request_type")
        bridge_request_class = game_state.get("_bridge_request_class")
        bridge_actions = game_state.get("_bridge_actions")

        if (
            bridge_request
            and bridge_request not in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS
            and bridge_request_class not in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS
        ):
            return bridge_actions or []

        return bridge_actions or game_state.get("legal_actions_raw") or []

    def _attach_gre_refs(
        self,
        plan: ActionPlan,
        raw_actions: list[dict],
        game_state: dict[str, Any],
    ) -> None:
        """Attempt to match each action in the plan to a raw GRE action."""
        try:
            from arenamcp.gre_action_matcher import match_action_to_gre
        except ImportError:
            logger.debug("gre_action_matcher not available, skipping GRE ref attachment")
            return

        # Build game_objects lookup: instance_id -> object dict
        game_objects: dict[int, dict] = {}
        zones = game_state.get("zones", {})
        for zone_key in ("battlefield", "my_hand", "stack", "graveyard", "exile", "command"):
            for obj in zones.get(zone_key, []):
                if isinstance(obj, dict):
                    iid = obj.get("instance_id", 0)
                    if iid:
                        game_objects[iid] = obj

        # Build a scryfall lookup helper
        def scryfall_lookup(grp_id: int) -> str | None:
            try:
                from arenamcp import server

                info = server.get_card_info(grp_id)
                return info.get("name")
            except Exception as e:
                logger.debug(f"Scryfall lookup failed for grp_id={grp_id}: {e}")
                return None

        for action in plan.actions:
            ref = match_action_to_gre(action, raw_actions, game_objects, scryfall_lookup)
            if ref:
                action.gre_action_ref = ref
                logger.debug(f"Attached GRE ref to {action.action_type.value}: {ref.to_dict()}")
            else:
                logger.debug(f"No GRE ref found for {action.action_type.value} ({action.card_name})")

    @staticmethod
    def _normalize_action_text(text: str) -> str:
        return re.sub(r"\s*\[[^\]]+\]\s*$", "", (text or "").strip())

    def _filter_legal_actions_for_planning(
        self,
        game_state: dict[str, Any],
        legal_actions: list[str],
    ) -> list[str]:
        """Remove actions the planner must not choose."""
        if not legal_actions:
            return []

        filtered: list[str] = []
        mana_pool = None
        rules_engine_cls = None

        # When the GRE bridge is authoritative (an ActionsAvailable window),
        # MTGA only ever offers a Cast action you can actually pay for — the
        # bridge has already done castability filtering. In that case we must
        # NOT drop a "Cast X" just because our log-derived [OK] tag is missing:
        # doing so deletes castable creatures from the planner's options, which
        # is exactly how the autopilot ends up playing only a land (or nothing)
        # and discarding a full hand. Trust the bridge.
        bridge_authoritative = bool(
            (game_state.get("_bridge_request_type") or "").strip()
            or (game_state.get("_bridge_request_class") or "").strip()
        )

        for legal_action in legal_actions:
            lower = legal_action.lower()
            if lower.startswith("select target:") and "(yours)" in lower:
                if self._decision_source_is_harmful(None, game_state) is True:
                    logger.info("Withholding harmful friendly target: %s", legal_action)
                    continue
            play_match = re.match(r"(cast |activate(?: ability)?\s*:\s*|activate )(.+)", legal_action, re.I)
            if play_match:
                name = self._normalize_action_text(play_match.group(2))
                action_type = "Cast" if lower.startswith("cast ") else "Activate"
                card = find_source(game_state, {}, name)
                metadata = next(
                    (
                        entry
                        for entry in game_state.get("_bridge_actions") or []
                        if entry.get("instanceId") == card.get("instance_id")
                        and str(entry.get("actionType", "")).removeprefix("ActionType_") == action_type
                    ),
                    {},
                )
                reason = unsafe_play_reason(game_state, card, action_type, metadata)
                if reason:
                    logger.info("Withholding %s: %s", legal_action, reason)
                    continue
            if lower.startswith("cast "):
                has_ok = "[ok]" in lower

                if mana_pool is None:
                    try:
                        from arenamcp.rules_engine import RulesEngine

                        rules_engine_cls = RulesEngine
                        local_seat = next(
                            (p.get("seat_id") for p in game_state.get("players", []) if p.get("is_local")),
                            None,
                        )
                        if local_seat is not None:
                            mana_pool = RulesEngine._get_mana_pool(game_state, local_seat)
                        else:
                            mana_pool = {}
                    except Exception:
                        mana_pool = {}

                card_name = self._normalize_action_text(legal_action).replace("Cast ", "").strip()
                card_cost = ""
                card_hand_entry = None
                card_zone = ""
                # Issue #414: commanders cast from the COMMAND zone — the
                # hand-only lookup found no cost, so the payability gate
                # couldn't judge them and waved unpayable Hei Bai through
                # every single turn ("it's like it doesn't understand mana
                # cost").
                for zone in ("hand", "command"):
                    for card in game_state.get(zone, []) or []:
                        if card.get("name", "").lower() == card_name.lower():
                            card_cost = card.get("mana_cost", "")
                            card_hand_entry = card
                            card_zone = zone
                            break
                    if card_hand_entry is not None:
                        break

                # Local affordability: True/False when cost + pool are known,
                # else None (couldn't determine).
                local_affordable = None
                if card_cost and mana_pool is not None and rules_engine_cls is not None:
                    local_affordable = rules_engine_cls._can_afford(card_cost, mana_pool)

                # Commander tax is not in the printed cost. If MTGA's [OK] tag is
                # present, trust it. Otherwise, verify against our local mana pool
                # including commander tax (2 generic per previous cast) rather than
                # blindly dropping the commander.
                if card_zone == "command" and "[OK]" not in legal_action:
                    commander_casts = (
                        card_hand_entry.get("commander_casts", 0) if isinstance(card_hand_entry, dict) else 0
                    )
                    tax_cost = card_cost
                    if commander_casts > 0 and card_cost:
                        tax_cost = f"{{{commander_casts * 2}}}{card_cost}"
                    if local_affordable is False or (
                        rules_engine_cls
                        and mana_pool is not None
                        and not rules_engine_cls._can_afford(tax_cost, mana_pool)
                    ):
                        logger.info(
                            "Dropping command-zone cast %s: no autotap [OK] and local check unaffordable "
                            "(printed cost %s + tax %d)",
                            card_name,
                            card_cost or "?",
                            commander_casts * 2,
                        )
                        continue

                # X-cost spells (P3-1): allowed when the bridge is connected —
                # the plugin now enumerates the X chooser as casting-time
                # numeric entries ("X = n" → SubmitX; verified surfacing live
                # 2026-07-06 00:53 during a manual Silkguard cast), and the
                # per-turn rollback suppression bounds any residual wedge to
                # two attempts. Without the bridge the mouse path still can't
                # drive the X slider (live 2026-07-02: Silkguard resolved
                # X=0, Steelbane Hydra wedged the client) — keep dropping.
                if card_cost and "{X}" in card_cost.upper().replace(" ", ""):
                    if not game_state.get("_bridge_connected"):
                        logger.info(
                            "Dropping X-cost cast %s from autopilot (cost=%s): "
                            "no bridge to drive the X chooser",
                            card_name,
                            card_cost,
                        )
                        continue

                # Payability gate (#377). "[OK]" is appended only when MTGA
                # found an autotap solution — a real mana-payment path. WITHOUT
                # "[OK]" the bridge has no autotap solution, so a hard cast hits
                # PayCosts with nothing to pay and rolls back, retrying until
                # the rollback suppressor trips ("it tried to cast X, we didn't
                # have the mana"). Keep an un-[OK] cast only when our own mana
                # check says we can pay it; drop it when BOTH solvers agree
                # there's no mana path. When the cost is unknowable, fall back
                # to the old bridge-trusting behavior so we don't regress the
                # "autopilot plays only a land and discards its hand" bug.
                if not has_ok:
                    if local_affordable is False:
                        logger.info(
                            "Dropping unpayable cast %s (no autotap solution, "
                            "local check unaffordable, cost=%s)",
                            card_name,
                            card_cost,
                        )
                        continue
                    if local_affordable is None and not bridge_authoritative:
                        continue
                elif local_affordable is False:
                    # "[OK]" present but the local engine disagrees — trust
                    # MTGA's autotap solver (it handles hybrid / phyrexian /
                    # cost reductions / affinity the local check doesn't).
                    logger.debug(
                        "Cast %s: [OK]/autotap present but local check unaffordable — trusting bridge.",
                        card_name,
                    )

                # Block removal spells that would only have friendly targets.
                # Casting them just forces the user to either blow up their own
                # permanent or cancel — neither is worth the mana. See "Seam Rip
                # with only my own enchantment in play" self-destruct case.
                if card_hand_entry and self._removal_lacks_opponent_target(card_hand_entry, game_state):
                    logger.info(
                        "Filtering self-harming removal: %s (no legal opponent target)",
                        card_name,
                    )
                    continue

            filtered.append(legal_action)

        return filtered

    _ACTIONS_AVAILABLE_PREFLIGHT_REQUESTS: frozenset[str] = frozenset(
        {
            "",
            "ActionsAvailable",
            "ActionsAvailableRequest",
        }
    )

    def _should_force_land_drop(
        self,
        game_state: dict[str, Any],
        legal_actions: list[str],
        decision_context: dict[str, Any] | None,
    ) -> str | None:
        """Return a Play Land legal-action string if we should force it now.

        Conditions:
          - feature is enabled (land_drop_first)
          - decision is a normal priority window (ActionsAvailable / unset)
          - it's our turn
          - active player has played 0 lands this turn
          - legal land entries name one distinct land (copies allowed)
        """
        # A learned sequencing exception must reach strategic planning instead
        # of being preempted by the generic land-first shortcut.
        if self._has_deck_rule("development", "mana"):
            return None
        if not self._land_drop_first or not legal_actions:
            return None
        # A payable landfall permanent may belong before the land: the model decides.
        from arenamcp.landfall_order import landfall_cast_pending

        if landfall_cast_pending(game_state, legal_actions):
            return None

        bridge_request = (game_state.get("_bridge_request_type") or "").strip()
        bridge_class = (game_state.get("_bridge_request_class") or "").strip()
        if (
            bridge_request not in self._ACTIONS_AVAILABLE_PREFLIGHT_REQUESTS
            or bridge_class not in self._ACTIONS_AVAILABLE_PREFLIGHT_REQUESTS
        ):
            return None

        dc_type = (decision_context or {}).get("type", "")
        if dc_type and dc_type != "actions_available":
            return None

        local_seat = game_state.get("local_seat_id")
        if local_seat is None:
            for player in game_state.get("players", []):
                if player.get("is_local"):
                    local_seat = player.get("seat_id")
                    break
        if local_seat is None:
            return None

        turn = game_state.get("turn", {}) or {}
        if turn.get("active_player") != local_seat:
            return None

        # Only force the preflight land drop if 0 lands have been played this turn.
        for player in game_state.get("players", []):
            if player.get("seat_id") == local_seat or player.get("is_local"):
                if (player.get("lands_played") or 0) > 0:
                    return None

        # #303: menu order cannot choose between different colors, entry
        # conditions, or hand-only abilities (e.g. channel). Let strategic
        # planning compare distinct lands; retain the shortcut for copies.
        lands = [legal for legal in legal_actions if legal.lower().startswith("play land:")]
        names = {legal.split(":", 1)[1].strip().casefold() for legal in lands}
        if len(names) != 1:
            return None
        return lands[0]

    def _build_preflight_plan(
        self,
        legal_action: str,
        *,
        trigger: str,
        turn_number: int,
        tag: str,
        fallback_reason: str,
    ) -> ActionPlan:
        """Build a single-action ActionPlan from a legal-action string.

        ``fallback_reason`` is required, not defaulted: a preflight plan is by
        definition not a model decision, and defaulting it to "" would let a new
        preflight path pass for a model decision in logs and bug reports (WP-0.4).
        """
        plan = ActionPlan(trigger=trigger, turn_number=turn_number)
        action = self._legal_action_to_action(legal_action)
        if not action:
            return plan
        plan.actions = [action]
        plan.overall_strategy = f"[{tag}] {legal_action}"
        plan.voice_advice = self._humanize_legal_action(legal_action)
        plan.fallback_reason = fallback_reason
        return plan

    # Oracle phrases that mark a spell as removal / hurts-its-target.
    # Kept in sync with the autopilot bridge-side safety check.
    _REMOVAL_ORACLE_PHRASES = (
        "destroy target",
        "exile target",
        "counter target",
        "return target",
        "sacrifices target",
        "sacrifice target",
        "deals damage to target",
        "damage to target creature",
        "damage to any target",
    )

    def _removal_lacks_opponent_target(self, card: dict[str, Any], game_state: dict[str, Any]) -> bool:
        """Use the same removal preflight as typed options and execution fallback."""
        from arenamcp.play_safety import removal_lacks_opponent_target

        return removal_lacks_opponent_target(card, game_state)

    def _build_action_prompt(
        self,
        game_state: dict[str, Any],
        trigger: str,
        legal_actions: list[str] | None = None,
        decision_context: dict[str, Any] | None = None,
        *,
        match_subjects: Iterable[str] | None = None,
        dyn_subjects: Iterable[str] | None = None,
        include_task_rules: bool = False,
        include_match_prefix: bool = True,
    ) -> str:
        """Build the user message with formatted game context.

        Reuses the compact format from CoachEngine._format_game_context().
        """
        if match_subjects is None:
            game_state = prepare_match_context(
                game_state, compact_decision=True, compact_starting_deck=True, source_ids_complete=True
            )
        # Import and use CoachEngine's formatter for consistency. The planner
        # variant drops heavy GRE JSON dumps and trims oracle text on
        # long-resident permanents — see _format_game_context(for_planner).
        try:
            from arenamcp.coach import CoachEngine

            formatter = CoachEngine.__new__(CoachEngine)
            context = formatter._format_game_context(game_state, for_planner=True)
        except Exception as e:
            logger.warning(f"Failed to use CoachEngine formatter: {e}")
            context = self._fallback_format(game_state)

        # R1/P0-5: one list must feed both the prompt and the validator.
        # The context formatter builds its Legal: line from the raw
        # game_state, which can disagree with the filtered list this
        # planner validates against (Silkguard X-cost: the prompt said
        # "Cast Silkguard [OK]" while the validator had stripped it —
        # 6 identical propose→drop cycles on 2026-07-05). Rewrite the
        # line from the effective list and name the exclusions.
        if legal_actions is not None:
            full = list(game_state.get("legal_actions") or [])
            excluded = [a for a in full if a not in legal_actions]
            # R3: numbered menu. Mana/float activations are auto-paid by the
            # engine and were the #1 source of unmatchable proposals (6 drops
            # on 2026-07-05: "tap Talisman/Forest for mana") — keep them out
            # of the menu entirely.
            menu = [
                a
                for a in legal_actions
                if a.strip().lower() not in ("action: activate_mana", "action: floatmana")
            ]
            dec_ctx = decision_context or game_state.get("decision_context") or {}
            dec_type = str(dec_ctx.get("type") or "").lower()
            if not menu and dec_type == "discard":
                option_cards = dec_ctx.get("option_cards") or []
                if not option_cards:
                    option_cards = [c.get("name") for c in game_state.get("hand", []) if c.get("name")]
                if option_cards:
                    menu = [f"Discard {c}" for c in option_cards]
            combat_menu = any(a.strip().lower().startswith(("attack with:", "block with:")) for a in menu)
            if combat_menu:
                from arenamcp.combat_identity import attacker_identity_menu, blocker_identity_menu

                menu = blocker_identity_menu(game_state, dec_ctx, menu)
                if dec_type == "declare_attackers":
                    menu = attacker_identity_menu(game_state, dec_ctx, menu)
                # A swarm's identical tokens gathered and shown as one line each (ledger #162).
                menu = group_menu(menu)
            self._last_menu = menu
            if menu:
                menu_lines = "\n".join(
                    compress_menu(menu) if combat_menu else (f"  {i + 1}. {a}" for i, a in enumerate(menu))
                )
                if dec_type == "discard":
                    count = dec_ctx.get("count", 1)
                    eff_str = f"(pick {count} by number to discard)\n{menu_lines}"
                else:
                    eff_str = f"(pick by number)\n{menu_lines}"
            else:
                eff_str = 'NONE — say "pass priority"'
            context, n = re.subn(r"(?m)^Legal: .*$", f"Legal: {eff_str}", context, count=1)
            if n == 0:
                context = f"Legal: {eff_str}\n{context}"
            if excluded:
                context += "\nEXCLUDED (autopilot cannot execute these — do NOT propose them): " + ", ".join(
                    excluded[:6]
                )

        # Build trigger description
        dec_ctx = decision_context or game_state.get("decision_context") or {}
        from arenamcp.combat_identity import combat_identity_prompt

        context += combat_identity_prompt(game_state, dec_ctx)
        if "Commander recovery:" not in context:
            from arenamcp.commander_combat import commander_block_context

            context += "\n" + "\n".join(commander_block_context(game_state, dec_ctx))
        dec_type = str(dec_ctx.get("type") or "").lower()
        trigger_descriptions = {
            "new_turn": "Your turn started (Main Phase 1). Plan your plays.",
            "opponent_turn": "Opponent's turn. Plan responses if you have instants.",
            "combat_attackers": "Declare attackers phase. Choose which creatures attack.",
            "combat_blockers": "Opponent is attacking. Assign blockers.",
            "priority_gained": "You have priority. Respond or pass.",
            "spell_resolved": "A spell resolved. What's next?",
            "decision_required": "A game decision is pending. Make your choice.",
            "mulligan": "Mulligan decision. Keep or mulligan?",
            "land_played": "Land played. What's the next play?",
            # New triggers for expanded decision types
            "assign_damage": "Assign combat damage to blockers/attackers. Order by priority.",
            "order_combat_damage": "Order combat damage assignment. Prioritize lethal.",
            "pay_costs": "Pay costs for a spell or ability. Choose mana sources wisely.",
            "search_library": "Search your library. Pick the best card for the situation.",
            "distribute": "Distribute damage/counters among targets.",
            "numeric_input": "Choose a number (X spell, pay life, etc.).",
            "choose_starting_player": "Won the die roll. Choose to play or draw.",
            "select_replacement": "Multiple replacement effects. Choose which applies first.",
            "select_counters": "Select counters to add or remove.",
            "casting_options": "Choose alternative casting cost (Foretell, Flashback, etc.).",
            "order_triggers": "Order triggered abilities on the stack.",
        }
        if trigger == "decision_required" and dec_type == "discard":
            count = dec_ctx.get("count", 1)
            trigger_desc = f"Discard decision. Choose {count} card(s) to discard from hand."
        else:
            trigger_desc = trigger_descriptions.get(trigger, f"Trigger: {trigger}")

        parts = [
            f"TRIGGER: {trigger_desc}",
            "",
            context,
        ]
        if dec_type == "declare_attackers":
            # Ledger #152: the line search's attack-vs-hold verdict at the declaration itself.
            attack_note = self._attack_line_note(game_state)
            if attack_note:
                parts.insert(1, attack_note)

        # Persistent GAME PLAN (strategic spine): volatile per-turn plan block;
        # the stable playbook core/tail sit in prefix-cache order above/around seen_rules.
        grounded = self._grounded_plan_block(game_state)
        self._last_plan_block = grounded or ""
        if grounded:
            parts.append(grounded)
        posture_note = self._adversarial_posture_note(game_state, grounded=grounded)
        if posture_note:
            parts.append(posture_note)

        # 2026-10-11: the attack window followed a plan formed before this
        # turn's casts (a haste creature that dies at end step, a pump on
        # Titanbones) and held everything back. The window now sees what it
        # already did this turn and what only pays off by attacking.
        memory_block = self._memory().prompt_block(game_state)
        if memory_block:
            parts.append(memory_block)
        channel_zones = battlefield_channel_note(game_state)
        if channel_zones:
            parts.append(channel_zones)
        investments = turn_investments_note(game_state)
        if investments:
            parts.append(investments)
        reach = mana_reach_note(game_state, _legal_payable(game_state, legal_actions or []))
        if reach:
            parts.append(reach)

        # Locked turn intent: a single high-level plan for the whole turn,
        # captured on the first non-trivial LLM call of the turn. Subsequent
        # windows see it as TURN PLAN and are pushed to continue executing
        # against it instead of re-deriving strategy from scratch.
        current_turn = game_state.get("turn", {}).get("turn_number", 0)
        if self._turn_intent and self._turn_memo_turn == current_turn:
            parts.append(
                f"\nTURN PLAN (locked at start of turn {current_turn}):\n"
                f"  {self._turn_intent}\n"
                "Stay committed to this plan unless the board has materially "
                "changed (opponent response, lethal threat, unexpected trigger)."
            )

        # Active multi-step turn plan: the ordered list of plays we
        # committed to at the start of the turn. Show it as a status
        # checklist so the LLM can see what's done, what's next, and
        # what's still pending — and follow the plan unless something
        # material changed.
        if self._active_turn_plan is not None and self._active_turn_plan.turn_number == current_turn:
            parts.append(self._format_turn_plan_for_prompt(self._active_turn_plan))

        # Turn-consistency context: if we already planned something this turn,
        # show the LLM what we promised and what's been executed, so it stays
        # committed to the same strategy instead of re-reasoning from scratch
        # (avoids the "play Forest → then cast Giant instead of Ogre" flip).
        if self._turn_memo and self._turn_memo_turn == current_turn:
            consistency_lines = [
                "\nTURN CONSISTENCY CONTEXT:",
                f"- Earlier this turn you planned: {self._turn_memo.overall_strategy}",
            ]
            if self._turn_memo.voice_advice:
                consistency_lines.append(f'- You told the player: "{self._turn_memo.voice_advice}"')
            if self._turn_executed:
                consistency_lines.append(f"- Already executed this turn: {', '.join(self._turn_executed)}")
            consistency_lines.append(
                "- STAY COMMITTED to the strategy above unless the board has "
                "materially changed (opponent response, unexpected trigger, "
                "lethal threat). Do NOT flip-flop to a different plan just "
                "because you could."
            )
            parts.append("\n".join(consistency_lines))

        # NOTE: legal_actions, GRE request type/class, and recent-GRE context
        # are already emitted by _format_game_context(for_planner=True) above.
        # We deliberately do NOT re-append them here — duplicating those
        # blocks ~doubled the prompt size in earlier versions.
        if decision_context:
            # One compact line (ledger #182): indented, fifteen attackers' recipients were ~100 lines.
            parts.append(f"\nDecision: {json.dumps(decision_context, separators=(',', ':'), default=str)}")

        from arenamcp.combat_targets import attack_target_prompt

        targets = attack_target_prompt(game_state, dec_ctx)
        if targets:
            parts.append(targets)
            from arenamcp.combat_strategy import combat_choice

            choice = combat_choice({**game_state, "decision_context": dec_ctx})
            if choice is not None:
                parts.append("Computed recipient-aware attack: " + choice.explanation)

        # Show the guard's concrete counter-block before asking the model to
        # choose. Match 22bea7bf (2026-11-08): Boo was proposed as a trade into
        # Vaultborn Tyrant, ignoring the opponent's surviving Colossus block.
        if str(dec_ctx.get("type") or "").lower() == "declare_attackers":
            from arenamcp.combat_strategy import losing_attack_prompt

            warning = losing_attack_prompt(game_state, dec_ctx)
            if warning:
                parts.append(warning)

        parts.append("\nRespond with ONLY a JSON action plan matching the schema.")

        resolved_match_subjects = (
            deck_subjects(game_state) if match_subjects is None else frozenset(match_subjects)
        )
        resolved_dyn_subjects = (
            dynamic_subjects(
                game_state, extra_text=legal_actions or [], match_subjects=resolved_match_subjects
            )
            if dyn_subjects is None
            else frozenset(dyn_subjects)
        )
        stable_reference = str(
            game_state.get("deck_reference_stable") or game_state.get("deck_reference") or ""
        )
        candidate_rules = str(game_state.get("decision_candidate_rules") or "")
        reference_head, seen_rules = split_deck_reference(stable_reference)
        stable_strategy = self._stable_strategy_context(game_state, request_type="")
        playbook_core, playbook_tail = self._playbook_context_parts(stable_strategy, game_state, "")
        task_rules = _autopilot_task_rules(resolved_match_subjects) if include_task_rules else ""
        dynamic_rules = _dynamic_autopilot_rules(resolved_dyn_subjects) if include_task_rules else ""
        volatile_body = "\n".join(parts)
        return "\n\n".join(
            block
            for block in (
                reference_head if include_match_prefix else "",
                playbook_core if include_match_prefix else "",
                seen_rules,
                task_rules,
                playbook_tail,
                dynamic_rules,
                candidate_rules,
                volatile_body,
            )
            if block
        )

    @staticmethod
    def _attack_line_note(game_state: dict[str, Any]) -> str:
        """The line search's attack-vs-hold verdict for the declare-attackers prompt, or '' (ledger #152).

        2026-10-19 match 633f56bd T11: both Slickshot Show-Offs attacked "free"
        into a tapped-out board while the search had holding surviving (life 10,
        6, 2) and attacking dead on T16; that verdict sat only inside the
        STRATEGIC ROLE line. See :func:`arenamcp.line_guard.attack_line_note`;
        nothing with lethal on board or all in (their own facts say so).
        """
        try:
            from arenamcp.board_assessment import assess
            from arenamcp.line_guard import attack_line_note

            assessment = assess(game_state)
            if assessment is None or assessment.lethal_now or assessment.all_in:
                return ""
            return attack_line_note(getattr(assessment, "line_search", None), game_state)
        except Exception as error:  # the strategic layer never blocks a prompt
            logger.debug("attack line note skipped: %s", error)
            return ""

    def _fallback_format(self, game_state: dict[str, Any]) -> str:
        """Fallback game state formatter if CoachEngine is unavailable."""
        parts = []

        # Turn info
        turn = game_state.get("turn") if isinstance(game_state.get("turn"), dict) else {}
        parts.append(
            f"Turn {turn.get('turn_number', '?')} | "
            f"Phase: {turn.get('phase', '?')} | "
            f"Step: {turn.get('step', '')} | "
            f"Active: Seat {turn.get('active_player', '?')}"
        )

        # Players with damage tracking
        damage_taken = game_state.get("damage_taken", {})
        for p in game_state.get("players", []):
            marker = "(YOU)" if p.get("is_local") else "(OPP)"
            seat = p.get("seat_id", "?")
            life = p.get("life", p.get("life_total", "?"))
            dmg = damage_taken.get(str(seat), damage_taken.get(seat, 0))
            dmg_str = f" (taken {dmg} dmg)" if dmg else ""
            parts.append(f"Seat {seat} {marker}: Life={life}{dmg_str}")

        # Hand
        hand = game_state.get("hand", [])
        if hand:
            card_names = [c.get("name", "?") for c in hand]
            parts.append(f"Hand: {', '.join(card_names)}")

        # Battlefield with token/counter annotations
        battlefield = game_state.get("battlefield", [])
        if battlefield:
            bf_names = []
            for c in battlefield:
                name = c.get("name", "?")
                kind = c.get("object_kind", "")
                if kind == "TOKEN":
                    name = f"*{name}"
                counters = c.get("counters", {})
                if counters:
                    cparts = [f"{v}{k.replace('CounterType_', '')[:4]}" for k, v in counters.items()]
                    name += f" [{','.join(cparts)}]"
                bf_names.append(name)
            parts.append(f"Battlefield: {', '.join(bf_names)}")

        # Recent events
        recent = game_state.get("recent_events", [])
        if recent:
            event_strs = []
            for evt in recent[-5:]:
                etype = evt.get("type", "")
                if etype == "damage_dealt":
                    event_strs.append(f"{evt.get('source', '?')} dealt {evt.get('amount', 0)} damage")
                elif etype == "zone_transfer":
                    event_strs.append(f"{evt.get('card', '?')} moved zones")
                elif etype == "counter_added":
                    event_strs.append(f"+{evt.get('amount', 1)} counter on {evt.get('card', '?')}")
                elif etype == "token_created":
                    event_strs.append(f"Token created: {evt.get('card', '?')}")
                elif etype == "card_revealed":
                    event_strs.append(f"Revealed: {evt.get('card', '?')}")
                elif etype == "controller_changed":
                    event_strs.append(f"{evt.get('card', '?')} changed controller")
            if event_strs:
                parts.append(f"Recent: {'; '.join(event_strs)}")

        return "\n".join(parts)

    def _parse_response(
        self,
        response: str,
        legal_actions: list[str],
        decision_context: dict[str, Any] | None = None,
        bridge_request: str | None = None,
        game_state: dict[str, Any] | None = None,
    ) -> ActionPlan:
        """Parse LLM response into an ActionPlan."""
        return parse_action_plan_response(
            self, response, legal_actions, decision_context, bridge_request, game_state
        )

    @staticmethod
    def _bind_combat_identities(action: GameAction, state: dict, context: dict) -> None:
        from arenamcp.combat_identity import blocker_id_assignments, resolve_combatants

        if action.action_type == ActionType.DECLARE_BLOCKERS and context.get("raw_blockers"):
            action.blocker_instance_assignments = blocker_id_assignments(
                action.blocker_assignments, state, context["raw_blockers"]
            )
        if action.action_type == ActionType.DECLARE_ATTACKERS:
            identities = context.get("legal_attacker_ids") or [
                a["attackerInstanceId"] for a in context.get("raw_attackers") or []
            ]
            if identities:
                action.attacker_instance_ids = resolve_combatants(
                    action.attacker_names, state, identities, local_side=True
                )

    def _record_diagnostic(self, diag: dict[str, Any]) -> None:
        """Append a planning diagnostic entry to the ring buffer."""
        self._recent_diagnostics.append(diag)
        if len(self._recent_diagnostics) > self._DIAG_BUFFER_SIZE:
            self._recent_diagnostics.pop(0)

    def get_recent_diagnostics(self) -> list[dict[str, Any]]:
        """Return recent planning diagnostics for debug reports."""
        return list(self._recent_diagnostics)

    def _fallback_plan(self, response: str, legal_actions: list[str]) -> ActionPlan:
        """Fallback parser for non-JSON backend output.

        Works across backends that may return plain text / markdown advice.
        """
        plan = ActionPlan()
        if not legal_actions:
            logger.debug("Planner fallback: no legal actions available")
            return plan
        if any(
            entry.lower().startswith(("block with:", "attack with:", "declare attackers:"))
            for entry in legal_actions
        ):
            return plan

        # A backend error sentinel is not advice — auto-picking a real game
        # action from it submitted blind passes during the 2026-07-05 outage.
        if response and is_backend_error_text(response):
            logger.warning("Planner fallback skipped: backend error, not model output")
            return plan

        selected = self._match_legal_action_in_text(response, legal_actions)
        if not selected:
            logger.debug("Planner fallback: no text match in response, trying heuristic")
            selected = self._pick_preferred_legal_action(legal_actions)
        if not selected:
            logger.debug(f"Planner fallback: heuristic also failed, legal={legal_actions}")
            return plan

        action = self._legal_action_to_action(selected)
        if not action:
            logger.debug(f"Planner fallback: could not convert legal action {selected!r}")
            return plan

        plan.actions = [action]
        # Produce human-readable strategy AND voice advice so the TTS/overlay
        # have natural output instead of the debug "Fallback from legal action: X"
        # string. We also tag the strategy with [auto-pick] so bug reports can
        # still distinguish fallback cases, but the user-facing advice is clean.
        plan.overall_strategy = f"[auto-pick] {selected}"
        plan.voice_advice = self._humanize_legal_action(selected)
        # WP-0.4: the authoritative tag. The "[auto-pick]" prefix above stays for
        # humans reading bug reports; downstream tagging must not depend on it.
        plan.fallback_reason = FALLBACK_AUTO_PICK
        return plan

    # ------------------------------------------------------------------
    # Typed-decision planning (fable-improvements.md item 1, Phase B)
    # ------------------------------------------------------------------

    @staticmethod
    def _split_creature_list(payload: str) -> list[str]:
        """Split 'A (2/2), B (5/5)' into creature names, comma-safely.

        Card names contain commas ('Hei Bai, Forest Guardian'), so a blind
        comma split shreds them into bogus names that fail the combat
        legality subset check (#41, live 2026-07-06 — a planned attack was
        silently never submitted). (P/T) decorations mark the real
        boundaries when present; without them the payload is one name.
        """
        s = (payload or "").strip()
        if not s:
            return []
        if ")" in s:
            parts = re.split(r"\)\s*,\s*", s)
            return [(p if p.rstrip().endswith(")") else p + ")").strip() for p in parts if p.strip()]
        # Duplicate ordinals are unambiguous boundaries even when the names
        # contain commas ("Hei Bai, Forest Guardian #1, ... #2").
        boundaries = list(re.finditer(r"(#\d+)\s*,\s*", s))
        if boundaries:
            names, start = [], 0
            for boundary in boundaries:
                names.append(s[start : boundary.end(1)].strip())
                start = boundary.end()
            names.append(s[start:].strip())
            if all(re.search(r"#\d+$", name) for name in names):
                return names
        return [s]

    @staticmethod
    def _extract_first_json(text: str) -> str | None:
        """Pull the first JSON object out of a possibly prose-wrapped reply."""
        return strip_json_fences(text, extract_object=True)

    _PAY_DECLINE_INSTRUCTIONS = (
        "You decide whether to PAY an optional cost in a Magic: The "
        "Gathering Arena game (a 'you may pay ...' trigger or ability). "
        "Paying commits you to the effect that follows, including choosing "
        "targets for it. Check the mana left after payment and recent decisions: "
        "do not spend mana reserved for protection or a planned spell merely because "
        "the trigger has a beneficial effect. Pay over a reservation only when the "
        "current board makes that benefit more important, and explain the change. "
        "If the effect's targeting restriction means no "
        "opponent permanent is a legal target (so it would be forced onto "
        "your own permanents), you MUST decline. Reply ONLY with JSON: "
        '{"pay": true, "reasoning": "<one short sentence>"} — no prose '
        "before or after."
    )
    _PAY_DECLINE_SYSTEM_PROMPT = STRATEGIC_POLICY_CORE + "\n" + _PAY_DECLINE_INSTRUCTIONS

    def plan_pay_or_decline(
        self,
        source_name: str,
        oracle_text: str,
        game_state: dict[str, Any],
    ) -> bool | None:
        """One-shot pay/decline call for an out-of-band optional cost.

        Returns True (pay), False (decline), or None when the LLM path is
        unavailable or unparseable — the caller picks the conservative
        default for the effect type.
        """
        if llm_circuit_open(self._backend):
            logger.info("plan_pay_or_decline skipped: model server unavailable (circuit open)")
            return None
        game_state = prepare_match_context(
            game_state, compact_decision=True, compact_starting_deck=True, source_ids_complete=True
        )
        stable_reference = str(
            game_state.get("deck_reference_stable") or game_state.get("deck_reference") or ""
        )
        candidate_rules = str(game_state.get("decision_candidate_rules") or "")
        reference_head, seen_rules = split_deck_reference(stable_reference)
        stable_strategy = self._stable_strategy_context(game_state, request_type="PayCosts")
        playbook_core, playbook_tail = self._playbook_context_parts(stable_strategy, game_state, "PayCosts")
        grounded = self._grounded_plan_block(game_state)
        self._last_plan_block = grounded or ""
        volatile_lines = [
            f"Optional cost from: {source_name or 'unknown source'}",
            self._memory().prompt_block(game_state),
            f"Effect text: {oracle_text or 'unknown'}",
            # The amount and, for a ward tax, whose ward and what it
            # counters: without them Burst Lightning's {2} ward tax read
            # as its "{4} kicker" and was declined (2026-10-19 10:38:30).
            *pay_decision_facts(game_state),
            # Ledger #104 (12:23:49): Spell Pierce's {2} on our Burst was
            # taken for its kicker, which had been declined at the cast.
            *filter(None, [self._kicker_answered_fact(game_state)]),
            self._decision_game_context(game_state),
        ]
        if grounded:
            volatile_lines.append(grounded)
        posture_note = self._adversarial_posture_note(game_state, grounded=grounded)
        if posture_note:
            volatile_lines.append(posture_note)
        volatile_lines.extend(["", "Should you pay this optional cost?"])
        volatile_block = "\n".join(line for line in volatile_lines if line is not None)
        if "\n\n\n" in volatile_block:
            volatile_block = re.sub(r"\n{3,}", "\n\n", volatile_block)
        pay_instructions = self._PAY_DECLINE_INSTRUCTIONS
        ordered_blocks = [
            block
            for block in (
                seen_rules,
                pay_instructions,
                playbook_tail,
                candidate_rules,
                volatile_block,
            )
            if block
        ]
        user_message = "\n\n".join(ordered_blocks)
        if not reference_head and not playbook_core and not seen_rules:
            fallback_body = "\n\n".join(
                block for block in (pay_instructions, playbook_tail, candidate_rules, volatile_block) if block
            )
            user_message = with_deck_reference(fallback_body, game_state)
        system_prompt = shared_match_system_prompt(
            game_state, reference_head=reference_head, playbook_core=playbook_core
        )
        try:
            response = self._call_llm(
                system_prompt,
                user_message,
                # 256 was spent on reasoning alone (2026-10-19 12:21:07, empty
                # answer -> declined): the other decision calls get 1024+.
                1024,
                timeout_s=min(self._timeout, 8.0),
                call_class="decision.pay",
            )
        except Exception as e:
            logger.info(f"plan_pay_or_decline LLM call failed: {e}")
            return None
        json_str = self._extract_first_json(response)
        if not json_str:
            logger.info(f"plan_pay_or_decline unparseable: {(response or '')[:120]!r}")
            return None
        try:
            data = json.loads(json_str)
        except json.JSONDecodeError:
            logger.info(f"plan_pay_or_decline bad JSON: {json_str[:120]!r}")
            return None
        pay = data.get("pay")
        if isinstance(pay, bool):
            logger.info(f"plan_pay_or_decline: pay={pay} ({str(data.get('reasoning', ''))[:100]})")
            return pay
        return None

    def _kicker_answered_fact(self, game_state: dict[str, Any]) -> str:
        """A pay-prompt line when the kicker of our spell on the stack was already chosen at its cast ('' otherwise)."""
        try:
            local_seat = _local_seat(game_state)
            ours = {
                str(item.get("name") or "").strip().casefold()
                for item in game_state.get("stack") or []
                if isinstance(item, dict)
                and item.get("controller_seat_id") == local_seat
                and str(item.get("object_kind") or "").upper() != "ABILITY"
            } - {""}
            for record in reversed(self._memory().this_turn(game_state)):
                if (
                    record.request_type != "CastingTimeOptions"
                    or record.source.strip().casefold() not in ours
                ):
                    continue
                if not any("kick" in str(label).casefold() for label in record.option_labels.values()):
                    continue
                kicked = any("kick" in str(label).casefold() for label in record.chosen_labels)
                return (
                    f"The kicker of {record.source} was already answered when it was cast "
                    f"({'kicked' if kicked else 'not kicked'}): this cost is not its kicker."
                )
        except Exception as error:  # a prompt fact never blocks the decision
            logger.debug("kicker fact unavailable: %s", error)
        return ""

    _DECISION_OUTPUT_FORMAT = (
        "Choose one legal action from OPTIONS and output ONLY JSON: "
        '{"option_ids": ["<id>", ...], "reasoning": "<one short sentence>"} '
        '(e.g. {"option_ids": ["tgt:123"], "reasoning": "kills the biggest threat"}). '
        "Never pick 'cannot auto-pay' options; [OK] options are Arena-confirmed payable. "
        "Each option is payable individually now; reassess after each play. Use the deck strategy to compare plays."
    )

    # The decision rules, each tagged with the subject it needs in the game
    # (situational_rules.SUBJECTS; None: always). With every subject in play
    # the joined text is the whole prompt.
    _DECISION_SYSTEM_PARTS: tuple[tuple[str | None, str], ...] = (
        (None, _DECISION_OUTPUT_FORMAT + " "),
        *SHARED_TACTICAL_RULES_PARTS,
    )
    # Every rule: the prompt when every subject is in play.
    _DECISION_SYSTEM_PROMPT = compose_rules(_DECISION_SYSTEM_PARTS)

    @classmethod
    def _decision_system_prompt(cls, subjects: Any = SITUATIONAL_SUBJECTS) -> str:
        """The typed-decision system prompt for the rule subjects in play (all by default)."""
        # E2: the strategic policy leads, so the typed-decision and autopilot
        # plan_actions system prompts share one long cached prefix; the
        # per-prompt rule text follows. Pure reorder, no byte changes.
        return strategic_policy(subjects) + "\n" + compose_rules(cls._DECISION_SYSTEM_PARTS, subjects)

    @classmethod
    def _dynamic_decision_rules(cls, dyn_subjects: Iterable[str]) -> str:
        """Situational strategic and decision rules active dynamically beyond ``match_subjects``."""
        wanted = set(dyn_subjects)
        if not wanted:
            return ""
        parts: list[str] = []
        policy_tail = dynamic_strategic_policy(wanted)
        if policy_tail:
            parts.append(policy_tail)
        dec_tail = "".join(
            text for subject, text in cls._DECISION_SYSTEM_PARTS if subject is not None and subject in wanted
        ).strip()
        if dec_tail:
            parts.append(dec_tail)
        if not parts:
            return ""
        return "SITUATIONAL RULES:\n" + "\n".join(parts)

    def plan_decision_options(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """Choose option ids for a typed PendingDecision, remembering the choice.

        The decision and its reasoning (model, guard or fallback) go into the
        planner's decision memory, which the next typed prompt of this turn
        and the background game-plan reform both read.
        """
        self._bound_decision_evidence = None
        try:
            self._opponent_reader().observe_posture(game_state)
        except Exception as error:
            logger.debug("opponent posture observe skipped: %s", error)
        game_state = self._state_with_our_burn_marks(game_state)
        try:
            self.sync_turn_plan_from_game_plan(game_state)
        except Exception as error:  # game-plan projection must never block a decision
            logger.debug("GamePlan turn-plan projection skipped: %s", error)
        from arenamcp.public_sequence import TriggerUseMemory

        if not hasattr(self, "_public_trigger_uses"):
            self._public_trigger_uses = TriggerUseMemory()
        self._public_trigger_uses.observe(game_state)
        from arenamcp.equipment_relay import relay_cast_costs
        from arenamcp.offered_casts import bind_offered_casts

        relay_costs = relay_cast_costs(game_state)
        decision, game_state = bind_offered_casts(decision, game_state)
        game_state = {**game_state, "_equipment_relay_costs": relay_costs}
        from arenamcp.backends.proxy import trace_context
        from arenamcp.game_plan import live_decision_call

        self._land_strand_excluded = set()
        _trace_kwargs = self._trace_context_kwargs(game_state)
        with (
            live_decision_call(),
            trace_context(**_trace_kwargs),
        ):
            chosen = self._plan_decision_options(decision, game_state)
        if self._land_strand_excluded:
            from dataclasses import replace

            decision = replace(
                decision,
                options=tuple(o for o in decision.options if o.option_id not in self._land_strand_excluded),
            )
        if decision.request_type == "SelectN":
            from arenamcp.land_strand import guard_land_sacrifice

            try:
                chosen, reason = guard_land_sacrifice(
                    decision, game_state, chosen, lethal=lambda: _lethal_this_turn(game_state)
                )
            except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
                reason = ""
                logger.debug("Land sacrifice forecast unavailable (%s)", type(error).__name__)
            if reason:
                self._last_decision_reasoning = reason
                self._last_decision_option_ids = chosen
                self._last_decision_trace.update(land_strand=reason, validated_ids=chosen)
        # An unavailable correction does not erase a per-decision exclusion.
        # All later selection rewrites must see the same filtered menu.
        had_options = bool(decision.options)
        decision = self._without_rejected_outcomes(decision)
        if had_options and not decision.options:
            self._last_decision_option_ids = []
            self._last_decision_trace.update(selected_ids=[], validated_ids=[])
            return []
        from arenamcp.decision_consistency import consistent_action
        from arenamcp.removal_windows import invalid_removal_intent
        from arenamcp.stack_responses import discard_response_pass, protective_pass

        invalid_target = invalid_removal_intent(decision, game_state, chosen, self._last_decision_reasoning)
        if invalid_target:
            chosen = ["pass"]
            self._last_decision_reasoning = "Pass and reassess: " + invalid_target
            self._last_decision_option_ids = chosen
            self._last_decision_trace.update(
                target_intent_guard=invalid_target,
                selected_ids=chosen,
                reasoning=self._last_decision_reasoning,
            )
        from arenamcp.laelia_strategy import correct_pass

        consistency = consistent_action(decision, game_state, chosen, self._last_decision_reasoning)
        if consistency is None:
            consistency = correct_pass(decision, game_state, chosen, self._last_decision_reasoning)
        if consistency:
            original_ids = list(chosen)
            original_reasoning = self._last_decision_reasoning
            option_id, reason = consistency
            chosen = [option_id]
            self._last_decision_reasoning = reason
            self._last_decision_option_ids = chosen
            # A reused contradictory answer must not remain cached when this
            # turn did not ask the model (and _cache_answer therefore skips).
            self._answer_cache = None
            self._last_decision_trace.update(
                consistency_guard={
                    "original_ids": original_ids,
                    "original_reasoning": original_reasoning,
                    "with": option_id,
                    "reason": reason,
                },
                selected_ids=chosen,
                reasoning=reason,
            )
        protection = protective_pass(decision, game_state, chosen)
        if protection:
            option_id, reason = protection
            chosen = [option_id]
            self._last_decision_reasoning = reason
            self._last_decision_option_ids = chosen
            self._last_decision_trace.update(
                protection_guard={"replaced": "pass", "with": option_id, "reason": reason},
                selected_ids=chosen,
                reasoning=reason,
            )
            logger.info("Protection guard: %s", reason)
        discard_resp = discard_response_pass(decision, game_state, chosen)
        if discard_resp:
            option_id, reason = discard_resp
            chosen = [option_id]
            self._last_decision_reasoning = reason
            self._last_decision_option_ids = chosen
            self._last_decision_trace.update(
                discard_response_guard={"replaced": "pass", "with": option_id, "reason": reason},
                selected_ids=chosen,
                reasoning=reason,
            )
            logger.info("Discard response guard: %s", reason)
        trace = getattr(self, "_last_decision_trace", None)
        rejected = set(trace.get("outcome_rejected_ids") or []) if isinstance(trace, dict) else set()
        if rejected.intersection(chosen):
            chosen = ["pass"] if decision.find("pass") and decision.selection_is_valid(["pass"]) else []
            self._last_decision_option_ids = chosen
            self._last_decision_trace.update(
                selected_ids=chosen, validated_ids=chosen, outcome_exclusion_guard=True
            )
        # Bookkeeping that must survive a mid-planning request change: a
        # completed answer is exactly what an identical re-presented window
        # reuses (#226(b)). Damage reconciliation above reads confirmed events,
        # never this planned or submitted target choice (#227).
        try:
            self._cache_answer(decision, game_state, chosen, self._last_decision_reasoning)
        except Exception as error:  # the cache never blocks a decision
            logger.debug("answer cache skipped: %s", error)
        cancel_event = getattr(self, "_decision_cancel_event", None)
        if cancel_event is not None and cancel_event.is_set():
            return chosen  # superseded: the caller discards it, memory must not keep it
        reasoning = self._last_decision_reasoning
        corrected = getattr(self, "_false_lethal_memory", None)
        if corrected is not None and corrected[0] == reasoning:
            reasoning = corrected[1]  # the model's own words survive a lethal correction
        if chosen == [DECLINE_DECISION]:
            # 2026-10-19 11:13 (ledger #68): a declined target, which cancels the
            # cast, was remembered with the model's "dealing 4 cripples Trostani".
            reasoning = getattr(self, "_decline_reason", "") or "no safe choice, the request was cancelled"
        try:
            self._memory().record(
                game_state,
                decision,
                chosen,
                reasoning,
                model_unavailable=self.last_llm_failure == "unavailable",
            )
        except Exception as error:  # memory never blocks a decision
            logger.debug("decision memory skipped: %s", error)
        try:
            self._remember_cast_intent(decision, game_state, chosen, reasoning)
        except Exception as error:  # the target step's hint never blocks a decision
            logger.debug("cast intent skipped: %s", error)
        release = getattr(self, "_release_intent", None) or {}
        self._hold_fates().observe(
            decision,
            game_state,
            chosen,
            released=release.get("card", "") if chosen == [release.get("option_id")] else "",
        )
        try:
            self._record_spell_hold_outcome(decision, game_state, chosen)
        except Exception as error:  # tempo-decay bookkeeping never blocks a decision
            logger.debug("spell hold tracking skipped: %s", error)
        self._bound_decision_evidence = (
            self._decision_evidence_key(decision, game_state, chosen),
            {"reasoning": self.get_decision_reasoning(chosen), "trace": self.get_last_decision_trace()},
        )
        return chosen

    @staticmethod
    def _decision_evidence_key(decision: Any, game_state: dict, chosen: list[str]) -> tuple:
        return (
            game_state.get("match_id"),
            game_state.get("game_number"),
            (game_state.get("turn") or {}).get("turn_number"),
            decision.request_type,
            tuple(decision.request_id),
            tuple(chosen),
        )

    def get_decision_evidence(self, decision: Any, game_state: dict, chosen: list[str]) -> dict:
        """Only reasoning produced for this exact submitted request (#268).

        Deterministic declarations can bypass the typed planner entirely; its
        last trace must not be attributed to those new blocks or attacks.
        """
        bound = getattr(self, "_bound_decision_evidence", None)
        if not bound or bound[0] != self._decision_evidence_key(decision, game_state, chosen):
            return {}
        return dict(bound[1])

    def _hold_fates(self) -> Any:
        """The match's record of held burn and what became of it (``burn_timing.HoldFates``)."""
        ledger = getattr(self, "_hold_fate_ledger", None)
        if ledger is None:
            from arenamcp.burn_timing import HoldFates

            ledger = self._hold_fate_ledger = HoldFates()
        return ledger

    def _single_option_answer(
        self,
        decision: Any,
        native_sole_pass: tuple[int, int] | None = None,
        *,
        payment_selection_approved: bool = False,
    ) -> list[str] | None:
        """#226(a): one legal action left — submit it without the model.

        13% of typed decisions (2026-10-23 audit) offered exactly one legal
        option and still waited ~1.8 s of model time to name it. A window with
        a single submittable ACTION has no choice in it: the deterministic
        guards above had their chance, and every policy below (drain loop,
        sneak, burn timing) only chooses AMONG options.

        Deliberately out of scope:

        - the selection families (targets, searches, groups, casting-time
          modes) — with one candidate the interesting question is still
          cast-or-decline / find-or-fail, and the harmful-target gates are
          model-pick features;
        - SelectN unless it is a 1-of-1 payment-selection cost (non-cancellable
          or already cleared by the optional-cost gate);
        - a filtered or unbound lone ``pass`` (or decline) — the model's pass reasoning feeds the
          decision memory and the reversal check, and several guards key on
          it;
        - anything with a cancel (a decline escape is a real choice, except an
          already-approved payment selection);
        - an unpayable option, a count that cannot be 1, or a family whose
          own validation rejects the pick.
        """
        if len(decision.options) != 1:
            return None
        if decision.request_type == "SelectN":
            option = decision.options[0]
            is_payment = bool(getattr(decision, "is_payment_selection", False)) or (
                str(getattr(decision, "source_label", "") or "").lower().startswith("pay non-mana cost")
            )
            if not is_payment:
                return None
            cancel_allowed = (not decision.can_cancel) or payment_selection_approved
            if (
                not cancel_allowed
                or decision.min_select != 1
                or decision.max_select != 1
                or decision.min_weight is not None
                or option.option_id in ("pass", DECLINE_DECISION, NO_TARGETS_DECISION, SELECT_N_DECLINE)
                or (getattr(option, "meta", None) or {}).get("identity_known") is False
                or (getattr(option, "meta", None) or {}).get("repeatedSelectAllowed")
            ):
                return None
            chosen = [option.option_id]
            try:
                valid = decision.selection_is_valid(chosen) and not decision.selection_is_valid([])
            except Exception:
                return None
            if not valid:
                return None
            why = f"Only {option.label or option.option_id} is legal in this window; submitting it directly."
            self._last_decision_option_ids = chosen
            self._last_decision_reasoning = why
            self._last_decision_trace = {"policy": "single_option", "validated_ids": chosen}
            logger.info("typed-decision: %s — no LLM choice", why)
            return chosen
        if decision.request_type not in ("ActionsAvailable", "OptionalAction"):
            # Selection families (targets, searches, groups, modes) keep their
            # model call even with one candidate: cast-or-decline, fail-to-find
            # and the harmful-target gates are real content there.
            return None
        if (
            native_sole_pass is not None
            and native_sole_pass == decision.request_id
            and decision.request_type == "ActionsAvailable"
            and decision.can_pass is True
            and decision.can_cancel is False
            and decision.min_select == decision.max_select == 1
            and decision.options[0].option_id == "pass"
            and decision.selection_is_valid(["pass"])
        ):
            # The raw menu never offered a cast to hold. Preserve the normal
            # decision-memory record with the exact reason priority was yielded.
            self._last_decision_option_ids = ["pass"]
            self._last_decision_reasoning = "Arena offered only Pass in this priority window."
            self._last_decision_trace = {"policy": "native_sole_pass", "validated_ids": ["pass"]}
            return ["pass"]
        if decision.can_cancel or decision.can_pass:
            return None
        option = decision.options[0]
        if option.payable is False or option.meta.get("repeatedSelectAllowed"):
            return None
        if option.option_id in ("pass", DECLINE_DECISION, NO_TARGETS_DECISION, SELECT_N_DECLINE):
            return None
        if decision.min_select != 1 or decision.max_select < 1:
            return None
        chosen = [option.option_id]
        try:
            valid = decision.selection_is_valid(chosen) and not decision.selection_is_valid([])
        except Exception:  # uncertainty must retain the normal guarded decision path
            return None
        if not valid:
            return None
        why = f"Only {option.label or option.option_id} is legal in this window; submitting it directly."
        self._last_decision_option_ids = chosen
        self._last_decision_reasoning = why
        self._last_decision_trace = {"policy": "single_option", "validated_ids": chosen}
        logger.info("typed-decision: %s — no LLM choice", why)
        return chosen

    # How long a completed answer may serve an identical re-presented window (#226(b)).
    _ANSWER_REUSE_TTL_S = 30.0

    def _decision_cache_key(self, decision: Any) -> str:
        """What makes two typed windows the same question (ledger #226(b)).

        The request id (game-state id, msg id) is deliberately NOT part of it:
        Arena re-presents a pending request with a bumped game-state id and
        identical options ~14% of the time, and the answer already paid for is
        then discarded ("request changed during planning", ~480 s of model
        time in the 2026-10-23 audit). Option ids, labels and payability are:
        an ActionsAvailable menu's ``idx:N`` ids are positional, so the label
        must disambiguate a re-ordered or reshaped menu.
        """
        # Include all menu semantics, but not the transport request identity.
        from dataclasses import asdict

        payload = asdict(decision)
        payload.pop("request_id", None)
        return json.dumps(payload, sort_keys=True, default=str)

    def _reusable_answer(self, decision: Any, game_state: dict[str, Any]) -> list[str] | None:
        """The cached answer to an identical window re-presented this turn, or None.

        Only model answers are cached (the deterministic policies recompute
        cheaply and must track the live board), only within the same turn AND
        the same turn window — a menu re-presented in a later step is a new
        question (mana emptied, combat happened; ledger #153's reversal re-ask
        lives there) — only within ``_ANSWER_REUSE_TTL_S``, and only while the
        cached ids are still legal for this request.
        """
        entry = getattr(self, "_answer_cache", None)
        if not entry or entry.get("key") != self._decision_cache_key(decision):
            return None
        turn = (game_state.get("turn") or {}).get("turn_number")
        if entry.get("turn") != turn or time.monotonic() - entry["at"] > self._ANSWER_REUSE_TTL_S:
            return None
        if entry.get("window") != self._turn_window_of(game_state):
            return None
        if entry.get("sig") != self._reuse_state_signature(game_state, decision):
            return None
        chosen = list(entry["chosen"])
        if not chosen or not set(chosen).issubset(decision.option_ids()):
            return None
        try:
            if not decision.selection_is_valid(chosen):
                return None
        except Exception:
            return None
        self._last_decision_option_ids = chosen
        self._last_decision_reasoning = (
            f"{entry.get('reasoning') or 'Decided moments ago.'} (the same window was re-presented; "
            "the answer stands.)"
        )
        self._last_decision_trace = {"policy": "reused_answer", "validated_ids": chosen}
        logger.info("typed-decision: reusing the answer to the identical earlier window: %s", chosen)
        return chosen

    def _cache_answer(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str], reasoning: str
    ) -> None:
        """Remember a model answer for an identical re-presented window (#226(b))."""
        if not getattr(self, "_last_llm_asked", False):
            return
        if self.last_llm_failure or getattr(self, "_last_llm_cancelled", False):
            return
        if not chosen or chosen == [DECLINE_DECISION]:
            return
        self._answer_cache = {
            "key": self._decision_cache_key(decision),
            "chosen": list(chosen),
            "reasoning": str(reasoning or "")[:400],
            "turn": (game_state.get("turn") or {}).get("turn_number"),
            "window": self._turn_window_of(game_state),
            "sig": self._reuse_state_signature(game_state, decision),
            "at": time.monotonic(),
        }

    @staticmethod
    def _turn_window_of(game_state: dict[str, Any]) -> int | None:
        try:
            from arenamcp.decision_memory import turn_window

            return turn_window(game_state)
        except Exception:
            return None

    @staticmethod
    def _reuse_state_signature(game_state: dict[str, Any], decision: Any = None) -> str:
        """Exact decision-relevant snapshot, excluding transport counters only.

        Hand identities, mana, controllers, card facts and match identity must
        not collapse merely because counts and labels remain the same.
        """
        from arenamcp.equipment_relay import relay_cast_costs

        snapshot = {k: v for k, v in game_state.items() if k not in {"game_state_id", "timestamp"}}
        # Public entry adds this deterministic evidence before cache lookup.
        # Normalize an unwrapped snapshot the same way, retaining an existing
        # quote (which may predate offered-action filtering), never dropping it.
        if "_equipment_relay_costs" not in snapshot:
            snapshot["_equipment_relay_costs"] = relay_cast_costs(game_state)
        if decision is not None:
            from arenamcp.offered_casts import bind_offered_casts

            _, snapshot = bind_offered_casts(decision, snapshot)
        return json.dumps(snapshot, sort_keys=True, default=str)

    # ── #227: damage our own resolved burn left on their creatures ────────

    def _confirmed_burn(self):
        from arenamcp.confirmed_burn import ConfirmedBurn

        if not hasattr(self, "_confirmed_burn_events"):
            self._confirmed_burn_events = ConfirmedBurn()
        return self._confirmed_burn_events

    def _resolved_burn_marks(self) -> dict:
        """Last omitted marks supplied by confirmed GRE damage events, never intent."""
        return self._confirmed_burn().last_marks

    def _state_with_our_burn_marks(self, game_state: dict[str, Any]) -> dict[str, Any]:
        """Fill omitted damage from observed events; explicit public damage wins."""
        return self._confirmed_burn().reconcile(game_state)

    def recent_decisions_text(self) -> str:
        """Our latest typed decisions, one per line, for the game-plan reform prompt."""
        return self._memory().recent_actions_text()

    def decisions_for_turn(self, turn: int, state: dict[str, Any] | None = None) -> list[str]:
        """Our typed decisions during ``turn``, for the game-plan match ledger."""
        return self._memory().lines_for_turn(int(turn), state=state)

    def _memory(self) -> DecisionMemory:
        """The decision memory, created on first use (tests build planners without __init__)."""
        memory = getattr(self, "_decision_memory", None)
        if memory is None:
            memory = DecisionMemory()
            self._decision_memory = memory
        return memory

    # How long a drain-loop cast stays linked to the target request that follows it.
    _DRAIN_LOOP_LINK_S = 30.0

    def _drain_loop_pick(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """Break the opponent's infinite drain loop with no model call, or [].

        2026-10-11 turn 9 (bug_20261011_131147): Vito + Exquisite Blood drained
        us from 22 to 5 over 13 priority windows that each closed within three
        seconds. Tear Asunder was castable in all of them; the one high-effort
        model call took its full 15 s budget and timed out. A live loop kills
        on the next life change, so the answer is cast at once and its target
        request aims at the loop piece.
        """
        from arenamcp.drain_loop import loop_answer, loop_target, opponent_drain_loop

        try:
            loop = opponent_drain_loop(game_state)
            if loop is None or not loop.live:
                return []
            if decision.request_type == "ActionsAvailable":
                found = loop_answer(decision, game_state)
                if found is None:
                    return []
                option_id, card, piece = found
                self._drain_loop_answer = {
                    "source": str(card.get("name") or ""),
                    "piece": _as_int(piece.get("instance_id")),
                    "at": time.monotonic(),
                }
                why = (
                    f"Cast {card.get('name')} on {piece.get('name')}: {loop.names()} is an infinite "
                    "drain loop, and the next life change on either side chains until we are dead."
                )
            elif decision.request_type == "SelectTargets":
                source = self._drain_loop_source(decision, game_state)
                pick = loop_target(decision, game_state, source)
                if not pick or not expand_target_selection(decision, [pick]):
                    return []
                option_id = pick
                piece_name = next(
                    (p.get("name") for p in loop.pieces if f"tgt:{p.get('instance_id')}" == pick), pick
                )
                why = f"Target {piece_name} with {source.get('name')} to break {loop.names()}."
            else:
                return []
        except Exception as error:  # the guard never blocks the normal path
            logger.debug("drain-loop guard skipped: %s", error, exc_info=True)
            return []
        self._last_decision_option_ids = [option_id]
        self._last_decision_reasoning = why
        self._last_decision_trace = {"policy": "drain_loop", "validated_ids": [option_id], "reasoning": why}
        logger.warning("Drain-loop guard: %s — deterministic policy, LLM not consulted", why)
        return [option_id]

    def _drain_loop_source(self, decision: Any, game_state: dict[str, Any]) -> dict[str, Any]:
        """The removal spell whose targets are being chosen, for the drain-loop guard."""
        source_id = self._decision_source_instance(game_state)
        label = str(getattr(decision, "source_label", "") or "").strip().lower()
        recent = getattr(self, "_drain_loop_answer", None) or {}
        if recent and time.monotonic() - float(recent.get("at") or 0.0) > self._DRAIN_LOOP_LINK_S:
            recent = {}
        names = {name for name in (label, str(recent.get("source") or "").lower()) if name}
        for zone in ("stack", "hand"):
            for card in game_state.get(zone, []) or []:
                if not isinstance(card, dict) or str(card.get("object_kind") or "").upper() == "ABILITY":
                    continue
                if source_id and _as_int(card.get("instance_id")) == source_id:
                    return card
                if str(card.get("name") or "").lower() in names:
                    return card
        return {}

    def _sneak_policy(self, decision: Any, game_state: dict[str, Any]) -> tuple[Any, list[str]]:
        """Sneak without a model call (``sneak``; ledger #156, match be1a945f): a lethal Sneak cast
        in our declare-blockers step (or one half their life better than the normal cast, #179:
        policy 'sneak_margin'), the attacker its cost returns, and before combat the casts that
        would spend the mana such a Sneak needs. (decision, []) when none applies."""
        from arenamcp import sneak

        try:
            for policy, picker in (
                ("sneak_lethal", sneak.sneak_cast_pick),
                ("sneak_return", sneak.return_pick),
            ):
                picked, why = picker(decision, game_state)
                if picked and policy == "sneak_lethal" and not why.startswith("Lethal"):
                    policy = "sneak_margin"  # ledger #179: half their life more than the normal cast
                if picked:
                    self._last_decision_option_ids = picked
                    self._last_decision_reasoning = why
                    self._last_decision_trace = {"policy": policy, "validated_ids": picked, "reasoning": why}
                    logger.warning("Sneak guard: %s — deterministic policy, LLM not consulted", why)
                    return decision, picked
            held, why = sneak.hold_filter(decision, game_state)
        except Exception as error:  # the guard never blocks the normal path
            logger.debug("sneak guard skipped: %s", error, exc_info=True)
            return decision, []
        if why:
            logger.warning("Sneak guard: %s", why)
            self._sneak_notes = [f"SNEAK HOLD: {why}."]
        return held, []

    def _plan_decision_options(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """Choose option ids for a typed PendingDecision.

        Verified commander returns use the same deterministic policy as the
        legacy planner. Other choices use the LLM with mechanical validation,
        then a deterministic pick from the same option set.
        """
        self._last_decision_reasoning = ""
        self._false_lethal_memory = None
        self._decline_reason = ""
        self._held_instants = []
        self._held_notes = []
        self._sneak_notes = []
        self._land_strand_notes = []
        self._end_step_kept = []
        self._release_intent = None
        self._last_decision_option_ids = []
        self._last_decision_target_controllers = {}
        self._last_decision_unusual_targets = {}
        self._last_decision_trace = {}
        self.last_llm_failure = ""
        self._last_llm_too_slow = False
        self._last_llm_cancelled = False
        self._last_llm_asked = False
        context = game_state.get("decision_context") or {}
        raw = context.get("raw") or {}
        accept = decision.find("optional:accept")
        if decision.request_type in {"OptionalAction", "SelectN"}:
            from arenamcp.legend_rule import legend_decision

            legend = legend_decision(decision, game_state)
            if legend:
                chosen, reason = legend
                self._last_decision_option_ids = [chosen]
                self._last_decision_reasoning = reason
                self._last_decision_trace = {"policy": "legend_rule", "validated_ids": [chosen]}
                return [chosen]
        bridge_prompt_text = str(
            getattr(decision, "prompt_text", "")
            or ((accept.meta or {}).get("promptText") if accept is not None else "")
            or ""
        ).lower()
        log_context_authoritative = context.get("type") == "optional_action" and (
            not all(value > 0 for value in decision.request_id)
            or (raw.get("gameStateId"), raw.get("msgId")) == decision.request_id
        )
        prompt_card_ids = set((accept.meta or {}).get("promptCardIds") or ()) if accept is not None else set()
        local_seat = game_state.get("local_seat_id")
        prompt_card_owned_in_gy_or_exile = bool(
            prompt_card_ids
            and any(
                isinstance(c, dict)
                and c.get("instance_id") in prompt_card_ids
                and not c.get("is_token")
                and (local_seat is None or c.get("owner_seat_id") in (None, local_seat))
                for zone_key in ("graveyard", "exile")
                for c in (game_state.get(zone_key) or ())
            )
        )
        bridge_commander_return = (
            decision.request_type == "OptionalAction"
            and accept is not None
            and not log_context_authoritative
            and all(value > 0 for value in decision.request_id)
            and "move your commander to the command zone" in bridge_prompt_text
            and (not prompt_card_ids or prompt_card_owned_in_gy_or_exile)
        )
        log_commander_return = (
            decision.request_type == "OptionalAction"
            and context.get("type") == "optional_action"
            and context.get("commander_return") is True
            and accept is not None
            and all(value > 0 for value in decision.request_id)
            and (raw.get("gameStateId"), raw.get("msgId")) == decision.request_id
            and (
                not accept.meta.get("recipients")
                or set(accept.meta["recipients"]) == set(context.get("recipient_ids") or [])
            )
        )
        if (log_commander_return or bridge_commander_return) and (
            self._committed_commander_return(game_state, context) or not self._has_deck_rule("commander_zone")
        ):
            # The log parser verifies prompt 144, ZoneTransfer, and ownership,
            # and the bridge prompt_text ("Move your commander to the command
            # zone?") directly covers cases where the bridge delivers the prompt
            # before the log parser updates decision_context (2026-12-02 match
            # e29d2396: Crucias was left permanently exiled on a routine decline).
            prompt_cards = (accept.meta or {}).get("promptCards") or []
            names = (
                ", ".join(context.get("recipient_names") or prompt_cards)
                or str(getattr(decision, "source_label", "") or "")
                or "your commander"
            )
            self._last_decision_option_ids = ["optional:accept"]
            self._last_decision_reasoning = (
                f"Return {names} to the command zone to preserve access to your commander."
            )
            self._last_decision_trace = {"policy": "commander_return", "validated_ids": ["optional:accept"]}
            logger.info("typed-decision: returning %s to the command zone without an LLM choice", names)
            return ["optional:accept"]
        if decision.request_type == "OptionalAction":
            from arenamcp.optional_prompts import life_payment_decline

            declined = life_payment_decline(decision, game_state)
            if declined:
                self._last_decision_option_ids = ["optional:decline"]
                self._last_decision_reasoning = declined
                self._last_decision_trace = {
                    "policy": "low_life_payment",
                    "validated_ids": ["optional:decline"],
                }
                logger.info("typed-decision: %s — no LLM choice", declined)
                return ["optional:decline"]
            from arenamcp.optional_prompts import top_or_bottom_choice

            chosen, why = top_or_bottom_choice(decision, game_state)
            if chosen:
                self._last_decision_option_ids = [chosen]
                self._last_decision_reasoning = why
                self._last_decision_trace = {"policy": "top_or_bottom", "validated_ids": [chosen]}
                logger.info("typed-decision: %s — no LLM choice", why)
                return [chosen]
        if decision.request_type == "OptionalAction" and accept is not None:
            # An opposing ward trigger asking us to pay: we aimed at that
            # permanent on purpose, and declining counters our whole effect.
            # Every ward trigger still pending counts (ward.pending_ward_payment).
            payment = pending_ward_payment(game_state, _as_int(accept.meta.get("sourceId")))
            ward = payment.ward if payment else None
            if (
                ward is not None
                and ward_payable(ward, game_state, targeting_mana(game_state, None)) is not False
            ):
                name = payment.names
                self._last_decision_option_ids = ["optional:accept"]
                self._last_decision_reasoning = f"Pay {name}'s {ward.label} so our effect is not countered."
                self._last_decision_trace = {"policy": "ward_payment", "validated_ids": ["optional:accept"]}
                logger.info("typed-decision: paying %s for %s without an LLM choice", ward.label, name)
                return ["optional:accept"]
        if decision.request_type == "SelectN":
            from arenamcp.decisions import best_hand_creature_choice

            picked, why = best_hand_creature_choice(decision, game_state)
            if picked:
                self._last_decision_option_ids = picked
                self._last_decision_reasoning = why
                self._last_decision_trace = {"policy": "hand_creature_buff", "validated_ids": picked}
                logger.info("typed-decision: %s — no LLM choice", why)
                return picked
            # A discard / exile / bottom from our hand gives up the card we need
            # least (ledger #79: Unscrupulous Agent's exile took Shock, not the
            # second Tectonic Hazard). Unusual losses still go to the model.
            from arenamcp.decisions import hand_loss_choice

            picked, why = hand_loss_choice(decision, game_state)
            if picked:
                self._last_decision_option_ids = picked
                self._last_decision_reasoning = why
                self._last_decision_trace = {"policy": "hand_loss", "validated_ids": picked, "reasoning": why}
                logger.info("typed-decision: %s — no LLM choice", why)
                return picked
        if decision.request_type == "Mulligan" and {"mull:keep", "mull:mull"} <= decision.option_ids():
            return self._plan_mulligan(decision, game_state)
        if decision.request_type == "Group" and (
            "LondonMulligan" in str(decision.source_label or "")
            or any(o.meta.get("london_mulligan") for o in decision.options)
        ):
            bottom = self._plan_mulligan_bottom(decision, game_state)
            if bottom:
                return bottom
        if decision.request_type == "Group":
            from arenamcp.decisions import land_flood_group_choice

            flood, why = land_flood_group_choice(decision, game_state)
            if flood:
                self._last_decision_option_ids = flood
                self._last_decision_reasoning = why[:1].upper() + why[1:]
                self._last_decision_trace = {"policy": "land_flood", "validated_ids": flood, "reasoning": why}
                logger.warning(
                    "Scry/surveil guard: binning %s — deterministic policy, LLM not consulted", why
                )
                return flood
        decision = filter_play_options(decision, game_state)
        from arenamcp.land_strand import filter_land_choices

        try:
            menu, self._land_strand_notes = filter_land_choices(
                decision, game_state, lethal=lambda: _lethal_this_turn(game_state)
            )
            if menu is not decision:
                self._land_strand_excluded = decision.option_ids() - menu.option_ids()
                decision = menu
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
            logger.debug("Land forecast unavailable for this state (%s)", type(error).__name__)
        if not decision.options:
            if decision.request_type in {"Search", "SelectN"} and decision.selection_is_valid([]):
                return []
            return [DECLINE_DECISION]
        if decision.request_type == "ActionsAvailable" and decision.find("pass") is not None:
            from dataclasses import replace

            from arenamcp.play_safety import empty_team_activation

            kept = tuple(o for o in decision.options if not empty_team_activation(o, game_state))
            if len(kept) < len(decision.options):
                decision = replace(decision, options=kept)
                if decision.option_ids() == {"pass"}:
                    self._last_decision_option_ids = ["pass"]
                    self._last_decision_reasoning = "The team ability has no creatures to affect."
                    self._last_decision_trace = {"policy": "empty_team_activation", "validated_ids": ["pass"]}
                    return ["pass"]
        from arenamcp.loyalty_removal import choose_removal, postcombat_activation, reserve_postcombat_loyalty

        step_source = getattr(self, "_plan_step_source", None)
        step = step_source(game_state) if callable(step_source) else None
        decision = reserve_postcombat_loyalty(decision, game_state, step)

        removal, self._pending_loyalty_removal = choose_removal(
            decision, game_state, getattr(self, "_pending_loyalty_removal", None)
        )
        planned = postcombat_activation(decision, game_state, step) if not removal else None
        if removal or planned:
            oid, reason = removal or planned
            self._last_decision_option_ids = [oid]
            self._last_decision_reasoning = reason
            self._last_decision_trace = {
                "policy": "defensive_loyalty" if removal else "postcombat_loyalty",
                "validated_ids": [oid],
            }
            return [oid]
        from arenamcp.land_sequence import choose_land_sequence

        land_pick, self._pending_land_sequence = choose_land_sequence(
            decision,
            game_state,
            getattr(self, "_pending_land_sequence", None),
            playbook_fn=self._deck_playbook,
        )
        if land_pick:
            chosen, reason = land_pick
            self._last_decision_option_ids = [chosen]
            self._last_decision_reasoning = reason
            self._last_decision_trace = {"policy": "commander_land_sequence", "validated_ids": [chosen]}
            return [chosen]
        loop_pick = self._drain_loop_pick(decision, game_state)
        if loop_pick:
            return loop_pick
        decision, sneak_pick = self._sneak_policy(decision, game_state)
        if sneak_pick:
            return sneak_pick
        decision, held_pick = self._hold_instant_burn(decision, game_state)
        if held_pick:
            return held_pick
        decision, own_stack_pick = self._own_stack_continuation_pass(decision, game_state)
        if own_stack_pick:
            return own_stack_pick
        decision, pump_pick = self._hold_combat_pumps(decision, game_state)
        if pump_pick:
            return pump_pick
        if decision.request_type == "SelectN":
            # "As it enters, choose a color" (Room of Refuge, live 2026-10-07):
            # the colour our hand needs and our lands lack is a counting job.
            from arenamcp.color_choice import pick_color

            color = pick_color(decision, game_state)
            if color is not None and color.obvious:
                self._last_decision_option_ids = [color.option_id]
                self._last_decision_reasoning = color.reason
                self._last_decision_trace = {"policy": "color_choice", "validated_ids": [color.option_id]}
                logger.info("typed-decision: choosing %s without an LLM choice", color.reason)
                return [color.option_id]
            # "Choose a creature type" for our own payoff (Herald's Horn): our deck's main type
            # (ledger #186: "Option 1" named Angel when the model meant Rabbit).
            from arenamcp.decisions import creature_type_pick

            kind = creature_type_pick(decision, game_state)
            if kind is not None and kind.obvious:
                self._last_decision_option_ids = [kind.option_id]
                self._last_decision_reasoning = kind.reason
                self._last_decision_trace = {"policy": "creature_type", "validated_ids": [kind.option_id]}
                logger.info("typed-decision: naming %s without an LLM choice", kind.reason)
                return [kind.option_id]
        if decision.request_type == "Search" and any(
            option.meta.get("identity_known") is False for option in decision.options
        ):
            logger.info("Search has unidentified cards; declining a blind tutor choice")
            return [DECLINE_DECISION]
        if decision.request_type == "SelectN":
            from arenamcp.decisions import (
                select_n_needs_arena_default,
                select_n_without_blind_options,
            )

            if select_n_needs_arena_default(decision):
                # eedf1ae3 2026-11-09 23:26:45 (packet decision index 14):
                # after Etali's Favor's discover 3 resolved, Arena asked for at
                # least one of 85 unidentified objects ("Option 927"…) that no
                # log line and no live game state names (the capture records no
                # zone for them). The model read it as "pick one offered card
                # … continue" and chose blind (bug_20261110_070459; the request
                # recurred 07:03/07:04). Every legal answer here contains an
                # object nobody can identify, so there is no informed choice
                # to make: decline without a model call and let the typed path
                # take Arena's own default.
                logger.info("SelectN has no decidable options; declining a blind choice")
                return [DECLINE_DECISION]
            filtered = select_n_without_blind_options(decision)
            if filtered is not None and filtered.options:
                # A partly identified menu (a loot's discard whose drawn card's
                # name trailed, or a mixed offer): the model decides among the
                # options it can actually see. An unnamed option never reaches
                # it — the model previously picked "Option 8" over a named
                # alternative it could have judged.
                logger.info(
                    "SelectN: %d of %d options unidentified; deciding among the identified ones",
                    len(decision.options) - len(filtered.options),
                    len(decision.options),
                )
                decision = filtered
        single = self._single_option_answer(
            decision,
            game_state.get("_native_sole_pass_request"),
            payment_selection_approved=bool(game_state.get("_payment_selection_approved")),
        )
        if single is not None:
            return single
        reused = self._reusable_answer(decision, game_state)
        if reused is not None:
            return reused
        try:
            chosen = self._llm_decision_options(decision, game_state)
            self._correct_false_lethal_claim(game_state, decision)
            self._correct_tapped_crackback_claim(game_state, decision, chosen)
            from arenamcp.basic_land_choice import is_basic_land_choice

            if is_basic_land_choice(decision) and not decision.selection_is_valid(chosen):
                raise ValueError("Invalid basic-land selection; use a legal fallback, not a partial answer")
            valid = decision.option_ids()
            if decision.request_type == "ActionsAvailable":
                valid = {option.option_id for option in decision.options if option.payable is not False}
            if decision.request_type in {"Search", "CastingTimeOptions"}:
                # Never silently truncate, substitute the first card, or
                # narrate reasoning for a different set than we submit.
                if not decision.selection_is_valid(chosen):
                    return [DECLINE_DECISION]
                if decision.request_type == "CastingTimeOptions":
                    # 2026-10-06 G1 T14: "destroy" over "gain 4 life" at 4 life.
                    picked = chosen
                    chosen = self._apply_mode_guard(decision, game_state, chosen)
                    if chosen == picked:
                        # Ledger #142 (970d9b41 T12): "mode 1 kills Ravenhill Flock", a 1/2.
                        chosen = self._correct_mode_kill_claim(decision, game_state, chosen)
                    from arenamcp.casting_options import unaffordable_kicker_choice

                    chosen, correction = unaffordable_kicker_choice(decision, game_state, chosen)
                    if correction:
                        self._last_decision_trace["kicker_affordability"] = {
                            "model_choice": picked,
                            "selected_ids": chosen,
                            "reason": correction,
                        }
                        self._last_decision_option_ids = chosen
                        self._last_decision_reasoning = correction
                        logger.warning("Kicker affordability guard: %s", correction)
                    from arenamcp.sweep_sequence import repeat_sweep

                    if correction := repeat_sweep(decision, game_state, chosen):
                        chosen, why = correction
                        self._note_target_choice(chosen, why)
                        self._last_decision_trace["validated_ids"] = chosen
                    self._remember_chosen_x(decision, chosen)
                return chosen
            # An explicit empty answer is legal for an "up to" target request or optional SelectN.
            # Do this before filtering invalid IDs: a bogus nonempty answer must
            # still use the guarded fallback, not become an accidental decline.
            if decision.request_type == "SelectTargets" and chosen == [] and decision.selection_is_valid([]):
                self._last_decision_trace["validated_ids"] = []
                self._last_decision_trace["target_validation"] = "no_targets"
                return []
            if (
                decision.request_type == "SelectN"
                and decision.min_select == 0
                and chosen == []
                and decision.selection_is_valid([])
            ):
                self._last_decision_trace["validated_ids"] = []
                return []
            chosen = [c for c in chosen if c in valid]
            if decision.request_type == "SelectN" and SELECT_N_DECLINE in chosen:
                if chosen == [SELECT_N_DECLINE] and decision.selection_is_valid(chosen):
                    self._last_decision_trace["validated_ids"] = chosen
                    return chosen
                # Never mix "Decline" with selected item ids.
                chosen = [c for c in chosen if c != SELECT_N_DECLINE]
            if decision.request_type == "ActionsAvailable" and len(chosen) == 1:
                from arenamcp.decisions import reasoning_choice_conflict

                # 2026-10-06 G1 T8: the reasoning said "Cycling Undulating
                # Witness" but the answer was idx:1 (Tam's Resistance).
                meant = [
                    option
                    for option in reasoning_choice_conflict(decision, chosen, self._last_decision_reasoning)
                    if option in valid
                ]
                if meant:
                    logger.warning(
                        "typed-decision: reasoning describes %s but chose %s; following the reasoning (%s)",
                        meant,
                        chosen,
                        self._last_decision_reasoning[:160],
                    )
                    chosen = meant[:1]
                    self._last_decision_option_ids = chosen
            if decision.request_type == "ActionsAvailable" and len(chosen) == 1:
                chosen = self._reject_false_kill_claim(
                    decision, self._state_with_our_burn_marks(game_state), chosen
                )
            if decision.request_type == "ActionsAvailable" and len(chosen) == 1:
                chosen = self._apply_role_guard(decision, game_state, chosen)
            if decision.request_type == "ActionsAvailable" and len(chosen) == 1:
                chosen = self._apply_landfall_order(decision, game_state, chosen)
                chosen = self._apply_colored_land_over_colorless(decision, game_state, chosen)
                chosen = self._apply_fetch_for_missing_color(decision, game_state, chosen)
                chosen = self._apply_fetch_for_landfall_combat(decision, game_state, chosen)
                chosen = self._apply_land_before_cast_order(decision, game_state, chosen)
                chosen = self._sequence_sweep(decision, game_state, chosen)
            if chosen and decision.min_weight is not None:
                chosen = list(dict.fromkeys(chosen))
                if decision.selection_is_valid(chosen):
                    return chosen
                chosen = []
            if chosen and decision.request_type == "SelectTargets":
                sentinels = ([DECLINE_DECISION], [NO_TARGETS_DECISION])
                chosen = self._gate_harmful_llm_target_picks(decision, game_state, chosen)
                if chosen not in sentinels:
                    chosen = self._follow_line_over_face(decision, game_state, chosen)
                if chosen not in sentinels:
                    chosen = self._prefer_lethal_damage_target(decision, game_state, chosen)
                if chosen not in sentinels:
                    chosen = self._verify_shrink_pick(decision, game_state, chosen)
                if chosen not in sentinels:
                    chosen = self._avoid_unpayable_ward_targets(decision, game_state, chosen)
                    chosen = self._avoid_hit_reward(decision, game_state, chosen)
                self._last_decision_trace["validated_ids"] = [] if chosen in sentinels else chosen
                self._last_decision_trace["target_validation"] = (
                    "declined"
                    if chosen == [DECLINE_DECISION]
                    else "no_targets"
                    if chosen == [NO_TARGETS_DECISION]
                    else "validated"
                )
                if chosen == [DECLINE_DECISION]:
                    return chosen
                if chosen == [NO_TARGETS_DECISION]:
                    return []
                if not expand_target_selection(decision, chosen):
                    return [DECLINE_DECISION]
            if decision.request_type == "Group":
                chosen = [c for c in chosen if c in valid][: decision.max_select]
                if len(chosen) == decision.min_select and decision.selection_is_valid(chosen):
                    return chosen
                chosen = []
            if decision.request_type in ("SelectFromGroups", "SearchFromGroups"):
                # Bug #203: an answer that skips a required group (one keep per
                # type) is illegal even when the total count fits — fall back
                # to the deterministic keep rather than submitting it.
                chosen = [c for c in chosen if c in valid]
                if chosen and decision.selection_is_valid(chosen):
                    return chosen
                from arenamcp.decisions import select_from_groups_safe_default

                fallback = select_from_groups_safe_default(decision, game_state)
                if fallback is not None and decision.selection_is_valid(fallback):
                    self._last_decision_option_ids = fallback
                    self._last_decision_trace["policy"] = "select_from_groups_safe_default"
                    self._last_decision_trace["validated_ids"] = fallback
                    logger.warning(
                        "typed-decision: model answer %s not a legal per-group keep; safe default %s instead",
                        chosen,
                        fallback,
                    )
                    return fallback
                return []
            if chosen:
                limit = max(decision.min_select or 1, 1)
                limit = max(limit, min(len(chosen), decision.max_select or 1))
                return chosen[:limit]
            logger.info(
                "plan_decision_options: LLM answer had no valid ids for %s",
                decision.request_type,
            )
            self.last_llm_failure = "bad_answer"
        except Exception as e:
            if isinstance(e, SecondLookError):
                self.last_llm_failure = "set_aside"
            else:
                self.last_llm_failure = "unavailable" if is_llm_unavailable_error(e) else "bad_answer"
            # Only the spoken/logged wording: "unavailable" keeps its meaning
            # for the autopilot (no timeout escalation). Once the circuit opens,
            # report "Model unavailable" rather than "Model too slow".
            self._last_llm_cancelled = is_decision_cancelled_error(e)
            self._last_llm_too_slow = (
                not self._last_llm_cancelled
                and is_time_budget_error(e)
                and not llm_circuit_open(getattr(self, "_backend", None))
            )
            logger.info(f"plan_decision_options LLM path failed: {e}")
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["llm_failure"] = self.last_llm_failure
        if decision.request_type == "ActionsAvailable":
            effective = self._without_rejected_outcomes(decision)
            if not effective.options:
                self._last_decision_trace.update(fallback="no_uncontradicted_option", validated_ids=[])
                return []
            return self._sequence_sweep(
                effective, game_state, self._board_math_fallback(effective, game_state)
            )
        if decision.request_type == "SelectTargets":
            picked = self.targeting_fallback_choice(decision, game_state)
            if picked == [DECLINE_DECISION]:
                # Harmful targeting forced onto own permanents OR beneficial
                # targeting forced onto opponent — never let the blind pick submit it.
                return picked
            if picked == [NO_TARGETS_DECISION]:
                return []
            if picked:
                logger.info(f"plan_decision_options: controller-aware target fallback picked {picked}")
                # Provenance: a cancelled target step leaves no completed
                # decision record, so downstream readers must be able to see
                # that the deterministic fallback chose the target (2026-11-11
                # T9: the cast said "to the face", the fallback picked a
                # creature, and nothing recorded the divergence).
                if isinstance(trace, dict):
                    trace["targeting_fallback"] = picked
                self._refresh_fallback_target_reasoning(decision, game_state, picked)
                return picked
            return [DECLINE_DECISION]
        if decision.request_type == "SelectN":
            from arenamcp.color_choice import pick_color

            color = pick_color(decision, game_state)
            if color is not None:
                # Never White-by-position: the best-scoring colour, even when close.
                self._last_decision_option_ids = [color.option_id]
                self._last_decision_reasoning = color.reason
                logger.info("plan_decision_options: colour fallback picked %s", color.reason)
                return [color.option_id]
            from arenamcp.decisions import creature_type_pick

            kind = creature_type_pick(decision, game_state)
            if kind is not None:
                # Never Angel-by-position (subtype 1): our deck's main creature type.
                self._last_decision_option_ids = [kind.option_id]
                self._last_decision_reasoning = kind.reason
                logger.info("plan_decision_options: creature-type fallback picked %s", kind.reason)
                return [kind.option_id]
        if decision.request_type == "Group":
            if "LondonMulligan" in str(decision.source_label or ""):
                return []
            from arenamcp.decisions import default_group_choice

            return default_group_choice(decision, game_state)
        if decision.request_type == "CastingTimeOptions":
            return self._casting_options_fallback(decision, game_state)
        if decision.request_type in ("SelectFromGroups", "SearchFromGroups"):
            # Bug #203: never an empty answer when a group's minSelect > 0;
            # a SearchFromGroups finds something rather than failing to find.
            from arenamcp.decisions import select_from_groups_safe_default

            picked = select_from_groups_safe_default(decision, game_state)
            if picked is not None:
                self._last_decision_option_ids = picked
                self._last_decision_trace["policy"] = "select_from_groups_safe_default"
                self._last_decision_trace["validated_ids"] = picked
                return picked
            return []
        return self.deterministic_option_pick(decision)

    def _without_rejected_outcomes(self, decision: Any) -> Any:
        """Per-decision exclusions survive timeouts and every fallback rewrite."""
        from dataclasses import replace

        trace = getattr(self, "_last_decision_trace", None)
        rejected = set(trace.get("outcome_rejected_ids") or []) if isinstance(trace, dict) else set()
        if not rejected:
            return decision
        return replace(decision, options=tuple(o for o in decision.options if o.option_id not in rejected))

    def _board_math_fallback(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """The model gave no usable priority choice: the searched line's play, else land then board math.

        A Sneak set aside by its "sneak_gap" doubt (ledger #187) is not cast: pass."""
        trace = getattr(self, "_last_decision_trace", None)
        doubted = trace.get("sneak_gap") if isinstance(trace, dict) else None
        if (
            getattr(self, "last_llm_failure", "") == "set_aside"
            and isinstance(doubted, dict)
            and decision.find("pass") is not None
        ):
            gap = doubted.get("gap")
            why = f"{doubted.get('why')}, and the line search rates it {gap} below its best line"
            self._last_decision_option_ids = ["pass"]
            self._last_decision_reasoning = f"{self._fallback_lead()}; {why}."
            trace.update(fallback="sneak_gap", validated_ids=["pass"], fallback_reason=why)
            logger.warning("typed-decision fallback: %s -> ['pass']", why)
            return ["pass"]
        from dataclasses import replace

        attack_only = trace.get("attack_only") if isinstance(trace, dict) else None
        effective = decision
        if (
            getattr(self, "last_llm_failure", "") == "set_aside"
            and isinstance(attack_only, dict)
            and attack_only.get("chosen")
            and hasattr(decision, "options")
        ):
            filtered = tuple(o for o in decision.options if o.option_id != attack_only.get("chosen"))
            if filtered:
                effective = replace(decision, options=filtered)
        rejected = trace.get("outcome_rejected_ids", []) if isinstance(trace, dict) else []
        if rejected:
            filtered = tuple(o for o in effective.options if o.option_id not in rejected)
            if not filtered:
                trace.update(fallback="no_uncontradicted_option", validated_ids=[])
                return []  # do not submit the disproved unevaluated action
            effective = replace(effective, options=filtered)
        picked, why = board_math_option_pick(effective, game_state)
        source, board_pick = "board_math", picked
        line = line_fallback_option_pick(effective, game_state, picked)
        if line is not None:
            (picked, why), source = line, "line"
        if (
            picked == ["pass"]
            and why.startswith("passing: no safe payable cast from the searched line")
            and getattr(self, "last_llm_failure", "") != "set_aside"
            and _own_main_phase_with_empty_stack(game_state)
        ):
            proactive = self._proactive_fallback_pick(effective, game_state)
            if proactive is not None:
                (picked, why), source = proactive, "proactive_fallback"
        lead = self._fallback_lead()
        self._last_decision_option_ids = picked
        self._last_decision_reasoning = f"{lead}; {why}."
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace.update(fallback=source, validated_ids=picked, fallback_reason=why)
            if source == "line":
                trace["board_math_pick"] = board_pick
            if (
                getattr(self, "last_llm_failure", "") == "set_aside"
                and isinstance(attack_only, dict)
                and picked
                and picked != [attack_only.get("chosen")]
            ):
                attack_only["applied"] = list(picked)
        log_fn = logger.info if getattr(self, "_last_llm_cancelled", False) else logger.warning
        log_fn(
            "typed-decision fallback (%s): %s -> %s%s",
            lead.lower(),
            why,
            picked,
            f" [line pick; board math: {board_pick}]" if source == "line" else "",
        )
        gap = trace.get("line_gap") if isinstance(trace, dict) else None
        if (
            getattr(self, "last_llm_failure", "") == "set_aside"
            and isinstance(gap, dict)
            and gap.get("mode") == "on"
            and picked
            and picked != [gap.get("chosen")]
        ):
            # Ledger #116: the doubted low answer had no high-effort answer to replace it.
            gap["applied"] = list(picked)
            logger.warning(
                "line_gap: did replace %s with %s (%s)",
                gap.get("card"),
                _option_text(decision, picked[0]),
                why,
            )
        return picked

    def _fallback_lead(self) -> str:
        """Why a fallback answers instead of the model, for its reasoning and log line."""
        failure = getattr(self, "last_llm_failure", "")
        if failure == "unavailable" and getattr(self, "_last_llm_cancelled", False):
            return "Decision cancelled"
        if failure == "unavailable" and getattr(self, "_last_llm_too_slow", False):
            return "Model too slow"
        if failure == "unavailable":
            return "Model unavailable"
        if failure == "set_aside":
            return "The model's pick was set aside"
        return "No usable model answer"

    def _casting_options_fallback(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """The model gave no usable casting choice: finish the cast we started (ledger #121).

        Kicker when the line's target for this cast needs it and our mana
        pays it, else Done (cast normally), else the line's mode or the first
        legal one: see :func:`arenamcp.casting_options.casting_fallback_choice`.
        Declining here cancelled our own Burst Lightning on every turn of the
        2026-10-19 13:05 outage, and the self-cancel guard then withheld it.
        """
        from types import SimpleNamespace

        from arenamcp.casting_options import casting_fallback_choice, casting_spell

        name = str(casting_spell(decision, game_state).get("name") or "")
        intent = self._cast_intent_for(SimpleNamespace(source_label=name)) if name else None
        picked, why = casting_fallback_choice(
            decision,
            game_state,
            line_target=str((intent or {}).get("line_target") or ""),
            line_target_id=_as_int((intent or {}).get("line_target_id")),
        )
        if not picked:
            return [DECLINE_DECISION]
        lead = self._fallback_lead()
        self._last_decision_option_ids = picked
        self._last_decision_reasoning = f"{lead}; {why}."
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace.update(
                fallback="casting_options",
                validated_ids=picked,
                fallback_reason=why,
                llm_failure=getattr(self, "last_llm_failure", ""),
            )
        log_fn = logger.info if getattr(self, "_last_llm_cancelled", False) else logger.warning
        log_fn("typed-decision fallback (%s): %s -> %s", lead.lower(), why, picked)
        self._remember_chosen_x(decision, picked)
        return picked

    _HARD_SECOND_LOOK_CONCERNS: frozenset[str] = frozenset(
        {
            "damage_attribution",
            "unpayable_x_cast",
            "false_combat_board",
            "false_cast_premise",
            "unevaluated_outcome",
            "false_lethal",
            "attack_only",
            "sneak_gap",
            "line_gap",
            "main2_pass",
            "face_burn",
            "team_counter_activation",
            "missed_lethal_cast",
        }
    )

    def _is_valid_non_self_harm_leg1(
        self,
        decision: Any,
        game_state: dict[str, Any],
        chosen: list[str],
        data: dict[str, Any],
    ) -> bool:
        """True when a Leg-1 option list is legal, payable, and passes self-harm checks."""
        if not isinstance(chosen, list):
            return False
        if not chosen and not decision.selection_is_valid([]):
            return False
        if not decision.selection_is_valid(chosen):
            return False
        for oid in chosen:
            opt = decision.find(oid)
            if opt is None or opt.payable is False:
                return False
        if decision.request_type == "ActionsAvailable":
            from arenamcp.play_safety import unsafe_play_reason

            for oid in chosen:
                if oid == "pass":
                    continue
                opt = decision.find(oid)
                meta = (opt.meta if opt is not None else None) or {}
                action_type = str(meta.get("actionType") or "")
                action_kind = action_type.removeprefix("ActionType_")
                if action_kind in SPELL_CAST_TYPES or action_type == "ActionType_Activate":
                    card = find_source(game_state, meta)
                    if card and unsafe_play_reason(game_state, card, action_type, meta):
                        return False
        elif decision.request_type == "SelectTargets" and chosen:
            from arenamcp.self_harm_guard import lethal_friendly_damage

            acknowledgments = data.get("target_controllers") or {}
            exceptions = data.get("unusual_target_reasons") or {}
            acknowledgments = acknowledgments if isinstance(acknowledgments, dict) else {}
            exceptions = exceptions if isinstance(exceptions, dict) else {}
            unsafe = lethal_friendly_damage(
                game_state,
                self._decision_source_oracle(decision, game_state),
                chosen,
                kicked=bool(self._recorded_kick(game_state)),
                justifications={
                    oid: reason for oid, reason in exceptions.items() if acknowledgments.get(oid) == "self"
                },
            )
            if unsafe:
                return False
        return True

    def _proactive_fallback_pick(
        self, decision: Any, game_state: dict[str, Any]
    ) -> tuple[list[str], str] | None:
        """Safe proactive land or on-curve creature/planeswalker fallback on our main phase.

        Used only when the LLM genuinely failed and board-math / line_search did
        not produce a cast: avoids blindly passing away turns when we have a safe
        land drop or payable non-self-harm threat, while never forcing casts on
        the opponent's turn, with a non-empty stack, or for reactive/harmful/X spells.
        """
        if decision.request_type != "ActionsAvailable" or not _own_main_phase_with_empty_stack(game_state):
            return None
        from arenamcp.board_assessment import has_unmodelled_additional_cost, option_role
        from arenamcp.board_math_picks import (
            _creature_stat_tiebreak,
            _has_mandatory_cast_or_etb_target,
            _is_holdable_flash_creature,
            untapped_land_drop,
        )
        from arenamcp.cast_notes import unpayable_graveyard_flashback
        from arenamcp.mana import mana_cost_to_cmc
        from arenamcp.play_safety import unsafe_play_reason

        options = [option for option in decision.options if option.payable is not False]
        lands = [
            option
            for option in options
            if (option.meta or {}).get("actionType") == "ActionType_Play"
            and not self._should_hold_bluff_land(option, game_state)
        ]
        if lands:
            pick = (
                next((option for option in lands if untapped_land_drop(game_state, [option])), None)
                or lands[0]
            )
            card = find_source(game_state, pick.meta or {})
            name = str(card.get("name") or _option_text(decision, pick.option_id))
            return [pick.option_id], f"proactive fallback: playing {name} instead of passing"

        phase_norm = str((game_state.get("turn") or {}).get("phase") or "").lower().replace("_", "")
        in_main2 = "main2" in phase_norm
        candidates: list[tuple[tuple[int, int], Any, str]] = []
        for option in options:
            meta = option.meta or {}
            if option.payable is not True or meta.get("actionType") != "ActionType_Cast":
                continue
            card = find_source(game_state, meta)
            name = str(card.get("name") or "")
            cost = str(card.get("mana_cost") or "")
            if not name or "{x}" in cost.lower():
                continue
            if has_unmodelled_additional_cost(card):
                continue
            if unsafe_play_reason(game_state, card, "ActionType_Cast", meta):
                continue
            if unpayable_graveyard_flashback(game_state, card, meta) is not None:
                continue
            try:
                role = option_role(option, game_state)
            except Exception:
                role = "other"
            if role not in ("creature", "planeswalker"):
                continue
            if _is_holdable_flash_creature(card, role):
                continue
            if _has_mandatory_cast_or_etb_target(card):
                continue
            if in_main2 and self._LEAVES_AT_END_RE.search(str(card.get("oracle_text") or "")):
                continue
            cmc = mana_cost_to_cmc(cost)
            candidates.append(((cmc, _creature_stat_tiebreak(card)), option, name))
        if not candidates:
            return None
        _, best_option, best_name = max(candidates, key=lambda item: item[0])
        return [
            best_option.option_id
        ], f"proactive fallback: deploying safe threat {best_name} instead of passing"

    def _second_look(
        self,
        decision: Any,
        game_state: dict[str, Any],
        data: dict,
        chosen: list[str],
        concerns_for: Callable[[list[str], dict], list[tuple[str, str]]],
        ask: Callable[..., str],
        parse: Callable[[str], tuple[dict, list[str]]],
        message: str,
        answered_high: bool,
    ) -> tuple[dict, list[str]]:
        """Doubts about a priority pick (:meth:`_second_look_concerns`): ask once more at high effort, or set it aside.

        A low-effort pick with a concern goes back to the model at high effort
        with the concerns in front of it, and that answer stands; if that call
        fails, the board-math fallback decides (:class:`SecondLookError`), not
        the doubted pick. A pick already made at high effort stands, unless it
        rests on a false lethal claim or casts an attack-only creature the
        losing-attack guard would hold: those deterministic contradictions go
        to the board-math fallback, which follows the searched line. A high
        effort pick asserting an impossible premise about the cast itself (a
        summoning-sick creature attacking this turn, an effect from a creature
        with no entry/cast ability) is re-asked once instead; a revised answer
        still resting on the premise goes to the board-math fallback.
        """
        concerns = concerns_for(chosen, data)
        if not concerns:
            return data, chosen
        kinds = [kind for kind, _text in concerns]
        trace = self._last_decision_trace if isinstance(self._last_decision_trace, dict) else {}
        if "unevaluated_outcome" in kinds:
            trace["outcome_rejected_ids"] = list(chosen)
        if answered_high:
            hard = [
                (kind, text)
                for kind, text in concerns
                if kind in ("false_lethal", "attack_only", "damage_attribution", "false_combat_board")
            ]
            premise = [
                text
                for kind, text in concerns
                if kind
                in (
                    "false_cast_premise",
                    "unevaluated_outcome",
                    "unpayable_x_cast",
                    "missed_lethal_cast",
                    "team_counter_activation",
                )
            ]
            if not hard and not premise:
                logger.info(
                    "typed-decision: the high-effort pick %s stands despite %s", chosen, ", ".join(kinds)
                )
                return data, chosen
            trace["second_look"] = {
                "concerns": [text for _kind, text in (hard or concerns)],
                "first": chosen,
                "final": "fallback",
            }
            if hard:
                logger.warning(
                    "typed-decision: setting aside the high-effort pick %s (%s) [model: %s]",
                    chosen,
                    hard[0][1][:200],
                    str(data.get("reasoning") or "")[:160],
                )
                raise SecondLookError(f"high-effort pick {chosen} set aside: {hard[0][1][:200]}")
            # A false cast premise is a factual contradiction about the pick's
            # outcome, not a stylistic doubt: re-ask once even though the pick
            # came from the high-effort leg. Only a revised answer that no
            # longer rests on the impossible premise stands; otherwise the
            # deterministic fallback below decides.
            logger.info(
                "typed-decision: re-asking the high-effort pick %s over a false cast premise: %s",
                chosen,
                premise[0][:160],
            )
        option = decision.find(chosen[0])
        label = _option_text(decision, chosen[0]) if option is not None else chosen[0]
        logger.info(
            "typed-decision: second look at high effort for %s (%s): %s [model: %s]",
            chosen,
            ", ".join(kinds),
            " / ".join(text[:140] for _kind, text in concerns),
            str(data.get("reasoning") or "")[:160],
        )
        note = (
            f"\n\nSECOND LOOK: you chose {label}. "
            + " ".join(text for _kind, text in concerns)
            + " Choose again: the same option only with a concrete reason that answers this."
        )
        try:
            new_data, new_chosen = parse(
                ask(
                    message + note,
                    effort="high",
                    budget=self._CRITICAL_DECISION_BUDGET_S,
                    cancel_event=getattr(self, "_decision_cancel_event", None),
                )
            )
        except Exception as error:
            if (
                not (set(kinds) & self._HARD_SECOND_LOOK_CONCERNS)
                and not is_decision_cancelled_error(error)
                and self._is_valid_non_self_harm_leg1(decision, game_state, chosen, data)
            ):
                trace["second_look"] = {
                    "concerns": [text for _kind, text in concerns],
                    "first": chosen,
                    "final": chosen,
                    "fallback": "preserved_leg1",
                    "error": str(error)[:120],
                }
                logger.warning(
                    "typed-decision: second look failed (%s); preserving valid Leg-1 choice %s",
                    str(error)[:120],
                    chosen,
                )
                return data, chosen
            trace["second_look"] = {
                "concerns": [text for _kind, text in concerns],
                "first": chosen,
                "final": "fallback",
                "error": str(error)[:120],
            }
            raise SecondLookError(f"second look failed ({error}); {concerns[0][1][:160]}") from error
        # Even a different target cannot stand on the same disproven multiplier.
        from arenamcp.session_facts import damage_attribution_notes

        attribution = damage_attribution_notes(str(new_data.get("reasoning") or ""), game_state)
        if attribution:
            trace["second_look"] = {
                "concerns": [text for _kind, text in concerns],
                "first": chosen,
                "final": "fallback",
                "refuted_claims": attribution,
            }
            raise SecondLookError(f"second-look damage attribution refuted: {attribution[0]}")
        from arenamcp.damage_decisions import combat_contradiction

        if any(kind == "false_combat_board" for kind, _ in concerns) and combat_contradiction(
            game_state, new_data.get("reasoning")
        ):
            raise SecondLookError("second look still relies on a contradicted combat board")
        # A revised answer may not stand on the same impossible cast premise
        # (either pick): that is the explicit safe-unresolved path.
        from arenamcp.cast_premises import cast_premise_concerns

        lingering = cast_premise_concerns(decision, game_state, new_chosen, new_data.get("reasoning"))
        if lingering:
            trace["second_look"] = {
                "concerns": [text for _kind, text in concerns],
                "first": chosen,
                "final": "fallback",
                "refuted_claims": lingering,
            }
            raise SecondLookError(f"second look still rests on a false cast premise: {lingering[0][:160]}")
        lingering_x = self._unpayable_x_cast_concern(
            decision, game_state, new_chosen, str(new_data.get("reasoning") or "")
        )
        if lingering_x:
            trace["outcome_rejected_ids"] = list(set(trace.get("outcome_rejected_ids", [])) | set(new_chosen))
            trace["second_look"] = {
                "concerns": [text for _kind, text in concerns],
                "first": chosen,
                "final": "fallback",
                "refuted_claims": [lingering_x],
            }
            raise SecondLookError(f"second look still proposes unpayable X: {lingering_x[:160]}")
        unresolved = [
            text for kind, text in concerns_for(new_chosen, new_data) if kind == "unevaluated_outcome"
        ]
        if unresolved:
            trace["outcome_rejected_ids"] = list(set(trace.get("outcome_rejected_ids", [])) | set(new_chosen))
            raise SecondLookError(f"second-look outcome remains contradicted: {unresolved[0]}")
        if new_chosen == chosen:
            from arenamcp.game_plan import decision_claim_notes

            cast_ids = []
            cast_names = []
            for oid in new_chosen:
                opt = decision.find(oid)
                meta = (opt.meta if opt is not None else None) or {}
                if meta.get("actionType") == "ActionType_Cast":
                    source = find_source(game_state, meta)
                    cid = _as_int(source.get("instance_id"))
                    if cid:
                        cast_ids.append(cid)
                    if source.get("name"):
                        cast_names.append(str(source["name"]).casefold())
            # Only a refuted claim about the card the re-pick casts sets it aside; a wrong word about
            # another card is annotated as before (#84; review 2026-10-20).
            refuted = [
                note
                for note in decision_claim_notes(
                    str(new_data.get("reasoning") or ""), game_state, cast_ids=cast_ids
                )
                if any(name in note.casefold() for name in cast_names)
            ]
            if refuted:
                trace["second_look"] = {
                    "concerns": [text for _kind, text in concerns],
                    "first": chosen,
                    "final": "fallback",
                    "refuted_claims": list(refuted),
                }
                logger.warning(
                    "typed-decision: setting aside second-look re-pick %s (refuted: %s) [model: %s]",
                    new_chosen,
                    "; ".join(refuted)[:200],
                    str(new_data.get("reasoning") or "")[:160],
                )
                raise SecondLookError(f"second-look re-pick {new_chosen} refuted: {refuted[0][:160]}")
        trace.pop("outcome_rejected_ids", None)
        trace["second_look"] = {
            "concerns": [text for _kind, text in concerns],
            "first": chosen,
            "final": new_chosen,
        }
        logger.info("typed-decision: second look chose %s (first %s)", new_chosen, chosen)
        return new_data, new_chosen

    def _own_stack_continuation_pass(
        self, decision: Any, game_state: dict[str, Any]
    ) -> tuple[Any, list[str]]:
        """Hold reserved instant plays while only our own spell/ability resolves on the stack."""
        if (
            getattr(decision, "request_type", None) != "ActionsAvailable"
            or not getattr(decision, "can_pass", False)
            or decision.find("pass") is None
        ):
            return decision, []
        own_stack = own_stack_only(decision, game_state)
        if not own_stack:
            return decision, []
        from arenamcp.decision_memory import _TURN_STEPS, turn_window

        combat_windows = {
            _TURN_STEPS.index(step)
            for step in (
                "declareattack",
                "declareblock",
                "firststrikedamage",
                "combatdamage",
                "endcombat",
            )
        }
        window = turn_window(game_state)
        phase = str((game_state.get("turn") or {}).get("phase") or "").lower()
        own_resolving_spell = any(
            isinstance(obj, dict) and str(obj.get("object_kind") or "").upper() != "ABILITY"
            for obj in game_state.get("stack") or []
        )
        in_empty_begin_combat = window == _TURN_STEPS.index("begincombat") and own_resolving_spell
        if (
            any(
                isinstance(card, dict) and (card.get("is_attacking") or card.get("is_blocking"))
                for card in game_state.get("battlefield") or []
            )
            or (window is not None and window in combat_windows)
            or (
                not in_empty_begin_combat
                and (window == _TURN_STEPS.index("begincombat") or "combat" in phase)
            )
        ):
            return decision, []
        reach = lethal_reach(decision, game_state)
        if reach is not None:
            burn = getattr(reach, "burn", None)
            life = getattr(reach, "life", None)
            if type(burn) is not int or type(life) is not int or burn >= life:
                return decision, []
        payable = [o for o in decision.options if o.option_id != "pass" and o.payable is not False]
        if not payable:
            return decision, []
        step_source = getattr(self, "_plan_step_source", None)
        step_source_active = callable(step_source)
        plan_step = step_source(game_state) if step_source_active else None
        plan_text = self._plan_text_now(game_state)
        from arenamcp.play_safety import aura_waits_for_creature, own_stack_reserved_option

        held_ids: set[str] = set()
        held_names: list[str] = []
        reasons: list[str] = []
        for option in payable:
            card = find_source(game_state, option.meta or {})
            why = own_stack_reserved_option(
                option,
                card,
                game_state,
                plan_step=plan_step,
                plan_text=plan_text,
                step_source_active=step_source_active,
            )
            if (
                not why
                and (option.meta or {}).get("actionType") == "ActionType_Cast"
                and aura_waits_for_creature(game_state, card)
            ):
                why = "waiting for our creature to resolve before casting its Aura"
            if why:
                held_ids.add(option.option_id)
                card_name = str(card.get("name") or option.label or option.option_id)
                if card_name not in held_names:
                    held_names.append(card_name)
                reasons.append(why)
        if not held_ids:
            return decision, []
        from dataclasses import replace

        reason = "; ".join(dict.fromkeys(reasons))
        existing_held = list(getattr(self, "_held_instants", []) or [])
        self._held_instants = list(dict.fromkeys([*existing_held, *held_names]))
        notes = list(getattr(self, "_held_notes", []) or [])
        note = f"OWN-STACK TIMING: {', '.join(held_names)} held while our {own_stack} resolves ({reason})."
        if note not in notes:
            notes.append(note)
        self._held_notes = notes
        kept = tuple(o for o in decision.options if o.option_id not in held_ids)
        filtered = replace(decision, options=kept)
        if any(o.option_id == "pass" for o in kept) and all(
            o.option_id == "pass" or o.payable is False for o in kept
        ):
            self._last_decision_option_ids = ["pass"]
            self._last_decision_reasoning = f"Pass priority so our {own_stack} resolves first ({reason})."
            self._last_decision_trace = {
                "policy": "own_stack_continuation",
                "own_stack": own_stack,
                "held": sorted(held_ids),
                "reason": reason,
                "validated_ids": ["pass"],
            }
            logger.info("Own-stack continuation: passing so %s resolves (%s)", own_stack, reason)
            return filtered, ["pass"]
        return filtered, []

    def _hold_instant_burn(self, decision: Any, game_state: dict[str, Any]) -> tuple[Any, list[str]]:
        """Burn timing without the model (``burn_timing``): holds, and the release at their end step.

        Returns (the decision to ask about, a pick or []). By window:

        - our main phase: instant burn that only goes face waits for their
          end step (ledger #80, :meth:`_hold_main_phase_burn`), as does a
          sweeper sorcery that kills nothing (#136) and an instant that would
          leave the searched line's next casts unpaid while our own spell is
          on the stack (#139);
        - our upkeep and draw step: damage-only instants wait for our main
          phase, and in our combat for their end step unless they kill a
          creature that matters in this combat (#140, :meth:`_hold_for_main_phase`);
        - the opponent's end step: the held burn goes (#137,
          :meth:`_release_held_burn`), and its target step follows the
          release (:meth:`_release_target_pick`).

        Arena gives us priority at their end step for such an instant: our
        StopType_EndStep for opponents is set, and 2026-10-18 18:50:52 (match
        5d72aecb T2) and 18:59:27 (1e900e6e T3) it sent ActionsAvailableReq in
        Phase_Ending/Step_End offering the held instant.

        Every window recomputes its holds against the board WITH the damage
        our own resolved burn dealt this turn (#227): after our Lightning
        Strike resolved on their 5/4 Enigma Drake, Tectonic Hazard's "kills
        none of their creatures now" is false, and the hold must yield so the
        multi-spell plan finishes inside the same plan window.
        """
        self._hold_fates().tick(game_state)
        marked = self._state_with_our_burn_marks(game_state)
        if decision.request_type == "SelectTargets":
            return decision, self._release_target_pick(decision, marked)
        if decision.request_type == "CastingTimeOptions":
            return decision, self._release_kicker_pick(decision, marked)
        if decision.request_type != "ActionsAvailable":
            return decision, []
        from dataclasses import replace

        from arenamcp.play_safety import aura_waits_for_creature

        held = {
            option.option_id
            for option in decision.options
            if (option.meta or {}).get("actionType") == "ActionType_Cast"
            and aura_waits_for_creature(marked, find_source(marked, option.meta or {}))
        }
        if held:
            logger.info("Aura timing: waiting for our creature to resolve before casting %s", sorted(held))
            decision = replace(
                decision, options=tuple(o for o in decision.options if o.option_id not in held)
            )
            if any(o.option_id == "pass" for o in decision.options) and all(
                o.option_id == "pass" or o.payable is False for o in decision.options
            ):
                self._last_decision_option_ids = ["pass"]
                self._last_decision_reasoning = "Let our creature resolve before casting its Aura."
                self._last_decision_trace = {"policy": "aura_stack_timing", "held": sorted(held)}
                return decision, ["pass"]
        if not _local_turn(game_state):
            filtered, release_pick = self._release_held_burn(decision, marked)
            if release_pick or filtered is not decision:
                return filtered, release_pick
            return self._hold_opponent_early_burn(decision, marked)
        from arenamcp.decision_memory import _TURN_STEPS, turn_window

        window = turn_window(marked)
        if window in (_TURN_STEPS.index("main1"), _TURN_STEPS.index("main2")):
            return self._hold_main_phase_burn(decision, marked)
        if window is not None and _TURN_STEPS[window] != "end" and _TURN_STEPS[window] != "cleanup":
            return self._hold_for_main_phase(decision, marked)  # upkeep, draw, our combat
        return decision, []

    def _hold_opponent_early_burn(self, decision: Any, game_state: dict[str, Any]) -> tuple[Any, list[str]]:
        """Opponent upkeep/draw/main1 (empty board) or safe begincombat: hold damage-only instant burn."""
        try:
            from arenamcp.burn_timing import opponent_early_window_holds, plan_chip_release
            from arenamcp.decision_memory import _TURN_STEPS, burn_combo_for, burn_reach, turn_window

            held_pairs = opponent_early_window_holds(decision, game_state)
            if not held_pairs:
                return decision, []
            combo = burn_combo_for(decision, game_state)
            if combo is not None:
                held_pairs = [(o, c) for o, c in held_pairs if c.get("name") not in combo.spells]
            if not held_pairs:
                return decision, []
            released, why_chip = plan_chip_release(self._plan_text_now(game_state), held_pairs)
            if released:
                logger.info(
                    "Instant timing: not holding %s on opponent window: %s",
                    ", ".join(released),
                    why_chip,
                )
                held_pairs = [(o, c) for o, c in held_pairs if str(c.get("name") or "") not in released]
            if not held_pairs:
                return decision, []
            face = 0
            for option in decision.options:
                meta = option.meta or {}
                if option.payable is False or meta.get("actionType") != "ActionType_Cast":
                    continue
                card = find_source(game_state, meta)
                oracle = str(card.get("oracle_text") or "")
                face += each_opponent_damage(card, game_state) if card else 0
                burn = burn_reach(oracle, card, game_state) if card else None
                if burn is not None and (
                    "any target" in oracle.lower()
                    or "target opponent" in oracle.lower()
                    or "target player" in oracle.lower()
                ):
                    face += max(damage for _need, damage in burn.variants)
            life = next(
                (
                    _as_int(player.get("life_total"))
                    for player in game_state.get("players") or []
                    if not player.get("is_local") and player.get("life_total") is not None
                ),
                None,
            )
            if (
                life is None
                or face >= life
                # _lethal_this_turn() can return None on opponent's turn; burn lethal is guarded above/below.
                or _lethal_this_turn(game_state) is True
                or lethal_reach(decision, game_state) is not None
            ):
                return decision, []
            window_idx = turn_window(game_state)
            window_name = _TURN_STEPS[window_idx] if window_idx is not None else "early window"
        except Exception as error:
            logger.debug("opponent-early-burn hold skipped: %s", error)
            return decision, []
        from dataclasses import replace

        names = list(dict.fromkeys(str(c.get("name") or o.label) for o, c in held_pairs))
        held_ids = {o.option_id for o, _c in held_pairs}
        logger.info(
            "Instant timing: holding %s in opponent %s (wait for attackers or end step)",
            ", ".join(names),
            window_name,
        )
        self._hold_fates().held(game_state, names, f"opponent {window_name} early window")
        existing_instants = list(getattr(self, "_held_instants", []) or [])
        self._held_instants = list(dict.fromkeys([*existing_instants, *names]))
        existing_notes = list(getattr(self, "_held_notes", []) or [])
        note = (
            f"INSTANT TIMING: {', '.join(names)} held in opponent {window_name}: wait for declared "
            "attackers or their end step unless responding to a threat."
        )
        if note not in existing_notes:
            existing_notes.append(note)
        self._held_notes = existing_notes
        kept = tuple(o for o in decision.options if o.option_id not in held_ids)
        filtered = replace(decision, options=kept)
        if any(o.option_id == "pass" for o in kept) and all(
            o.option_id == "pass" or o.payable is False for o in kept
        ):
            self._last_decision_option_ids = ["pass"]
            self._last_decision_reasoning = (
                f"Hold {', '.join(names)} through opponent's {window_name} to preserve targeting flexibility."
            )
            self._last_decision_trace = {
                "policy": "opponent_early_window_hold",
                "validated_ids": ["pass"],
                "held": names,
            }
            return filtered, ["pass"]
        return filtered, []

    def _hold_combat_pumps(self, decision: Any, game_state: dict[str, Any]) -> tuple[Any, list[str]]:
        """Filter out pre-block mana-only self-pumps and dead +X/+0 pumps; auto-pass if only pass remains."""
        if decision.request_type != "ActionsAvailable" or decision.find("pass") is None:
            return decision, []
        from arenamcp.play_safety import dead_power_pump_activation, pre_block_pump_hold

        held_ids: set[str] = set()
        reasons: list[str] = []
        for option in decision.options:
            if option.option_id == "pass" or option.payable is False:
                continue
            card = find_source(game_state, option.meta or {})
            why = pre_block_pump_hold(option, card, game_state) or dead_power_pump_activation(
                option, card, game_state
            )
            if why:
                held_ids.add(option.option_id)
                reasons.append(why)
        if not held_ids:
            return decision, []
        from dataclasses import replace

        reason = "; ".join(dict.fromkeys(reasons))
        logger.info("Combat pump timing: holding %s (%s)", sorted(held_ids), reason)
        notes = list(getattr(self, "_held_notes", []) or [])
        note = f"COMBAT PUMP TIMING: {reason}."
        if note not in notes:
            notes.append(note)
        self._held_notes = notes
        kept = tuple(o for o in decision.options if o.option_id not in held_ids)
        filtered = replace(decision, options=kept)
        if any(o.option_id == "pass" for o in kept) and all(
            o.option_id == "pass" or o.payable is False for o in kept
        ):
            self._last_decision_option_ids = ["pass"]
            self._last_decision_reasoning = f"Pass priority ({reason})."
            self._last_decision_trace = {
                "policy": "combat_pump_timing",
                "validated_ids": ["pass"],
                "held": sorted(held_ids),
            }
            return filtered, ["pass"]
        return filtered, []

    @staticmethod
    def _unblocked_combat_pump_notes(decision: Any, game_state: dict[str, Any]) -> list[str]:
        """Volatile prompt hints for payable mana-only power pumps on unblocked attackers in DeclareBlock."""
        if getattr(decision, "request_type", None) != "ActionsAvailable" or not _local_turn(game_state):
            return []
        from arenamcp.decision_memory import _TURN_STEPS, turn_window

        if turn_window(game_state) != _TURN_STEPS.index("declareblock"):
            return []
        from arenamcp.combat_keywords import has_combat_keyword
        from arenamcp.play_safety import (
            _mana_only_activation_cost,
            _offered_ability_from_option,
            _pure_self_stat_pump_delta,
        )
        from arenamcp.sneak import unblocked_attackers

        unblocked = unblocked_attackers(game_state) or []
        if not unblocked:
            return []
        by_id = {
            _as_int(c.get("instance_id")): c for c in unblocked if _as_int(c.get("instance_id")) is not None
        }
        notes: list[str] = []
        for option in decision.options:
            meta = getattr(option, "meta", None) or {}
            if getattr(option, "payable", None) is False or meta.get("actionType") != "ActionType_Activate":
                continue
            src_id = _as_int(meta.get("instanceId"))
            source = by_id.get(src_id) if src_id is not None else None
            if source is None:
                continue
            cost, effect = _offered_ability_from_option(source, option)
            if not _mana_only_activation_cost(cost):
                continue
            delta = _pure_self_stat_pump_delta(effect, str(source.get("name") or ""))
            if delta is None or delta[0] <= 0:
                continue
            dp, dt = delta
            has_ds = has_combat_keyword(source, "double strike")
            dmg_bonus = dp * 2 if has_ds else dp
            ds_tag = " (double strike)" if has_ds else ""
            if dt > 0 and "counter" in effect.lower():
                perm = (
                    "; leaves a permanent +1/+1 counter"
                    if dt == 1
                    else f"; leaves {dt} permanent +1/+1 counters"
                )
            else:
                perm = ""
            name = source.get("name") or "Unblocked attacker"
            notes.append(
                f"COMBAT PUMP AVAILABLE: {name} is unblocked before combat damage; activating "
                f"{option.option_id} (+{dp}/+{dt}{perm}) deals +{dmg_bonus} unblocked combat damage{ds_tag} cleanly."
            )
        return notes

    _PROACTIVE_ARCHETYPE_RE = re.compile(
        r"\b(?:aggro|burn|rdw|red\s+deck\s+wins|mono-?red|prowess|auras?|tokens?|weenie|"
        r"beatdown|midrange|ramp|go-?wide|zoo|stompy|sligh|tempo\s+aggro|"
        r"role:\s*(?:aggressor|beatdown|race))\b",
        re.IGNORECASE,
    )
    _CONTROL_ARCHETYPE_RE = re.compile(
        r"\b(?:draw-?go|hard\s+control|azorius\s+control|dimir\s+control|esper\s+control|"
        r"jeskai\s+control|control\s+deck|role:\s*control)\b",
        re.IGNORECASE,
    )
    _DECK_MANA_SINK_RE = re.compile(
        r"\b(?:kicker|multikicker|offspring|spree|squad|overload|buyback|flashback|escape|"
        r"harmonize|level\s+up|monstrosity|adapt|exhaust|plot|foretell|retrace|jump-?start)\b",
        re.IGNORECASE,
    )
    _INSTANT_INTERACTION_RE = re.compile(
        r"\b(?:counter\s+target|destroy\s+target|exile\s+target|deals?\s+\d+\s+damage|"
        r"return\s+target|tap\s+target|hexproof|indestructible|protection\s+from|"
        r"phase\s+out|fight\s+target|gets?\s+[+-]\d+/[+-]\d+)\b",
        re.IGNORECASE,
    )
    _X_TOKEN_CREATE_RE = re.compile(
        r"\bcreate\s+(?:x|twice\s+x|that\s+many)\b[^.\n]*\bcreature\s+tokens?\b",
        re.IGNORECASE,
    )
    _ETB_TOKEN_PAYOFF_RE = re.compile(
        r"\bwhenever\s+(?:a|an|another|one\s+or\s+more)\s+"
        r"(?:non\w+\s+)?(?:creature|token)s?\s+(?:you\s+control\s+)?enters?\b",
        re.IGNORECASE,
    )
    _ATTACK_GO_WIDE_PAYOFF_RE = re.compile(
        r"\b(?:whenever\s+(?:you\s+attack|one\s+or\s+more\s+creatures?\s+you\s+control\s+attack|"
        r"a\s+creature\s+you\s+control\s+attacks)|"
        r"(?:other\s+)?creatures?\s+you\s+control\s+get\s+\+\d+/\+\d+)\b",
        re.IGNORECASE,
    )

    @staticmethod
    def _life_totals(game_state: dict[str, Any]) -> tuple[int | None, int | None]:
        our_life = opp_life = None
        local = _local_seat(game_state)
        for player in game_state.get("players") or []:
            if not isinstance(player, dict) or player.get("life_total") is None:
                continue
            life = _as_int(player.get("life_total"))
            if player.get("is_local") or (local is not None and player.get("seat_id") == local):
                our_life = life
            else:
                opp_life = life
        return our_life, opp_life

    def _board_power_summary(self, game_state: dict[str, Any]) -> tuple[int, int, int, int, bool]:
        """Return ``(our_creatures, our_power, opp_creatures, opp_power, opp_has_nonland)``."""
        local = _local_seat(game_state)
        if local is None:
            return 0, 0, 0, 0, False
        our_count = our_power = opp_count = opp_power = 0
        opp_has_nonland = False
        for card in game_state.get("battlefield") or []:
            if not isinstance(card, dict):
                continue
            ctrl = card.get("controller_seat_id")
            if ctrl is None:
                ctrl = card.get("owner_seat_id")
            types = card.get("card_types") or []
            type_line = str(card.get("type_line") or "").lower()
            is_land = "CardType_Land" in types or "land" in type_line
            is_cre = "CardType_Creature" in types or "creature" in type_line
            if ctrl == local:
                if is_cre:
                    our_count += 1
                    try:
                        our_power += max(0, int(float(card.get("power") or 0)))
                    except (TypeError, ValueError):
                        pass
            else:
                if not is_land:
                    opp_has_nonland = True
                if is_cre:
                    opp_count += 1
                    try:
                        opp_power += max(0, int(float(card.get("power") or 0)))
                    except (TypeError, ValueError):
                        pass
        return our_count, our_power, opp_count, opp_power, opp_has_nonland

    def _behind_on_board_or_race(self, game_state: dict[str, Any]) -> bool:
        """True when we are trailing on creature power, board presence, or life race."""
        our_count, our_power, opp_count, opp_power, _opp_nonland = self._board_power_summary(game_state)
        if opp_power > our_power or (opp_count > 0 and our_count == 0):
            return True
        our_life, opp_life = self._life_totals(game_state)
        if our_life is not None and opp_power > 0 and our_life <= opp_power + 4:
            return True
        if our_life is not None and opp_life is not None:
            if opp_power > 0 and our_life <= opp_life - 4:
                return True
            if our_life <= 10 and our_life < opp_life:
                return True
        return False

    def _has_commander_tax_exposure(self, game_state: dict[str, Any], local: Any) -> bool:
        """True in Brawl/Commander games where additional lands help pay commander tax."""
        fmt = " ".join(
            str(game_state.get(key) or "") for key in ("format_name", "event_id", "event_name")
        ).lower()
        if "brawl" in fmt or "commander" in fmt:
            return True
        for player in game_state.get("players") or []:
            if not isinstance(player, dict):
                continue
            if player.get("is_local") or player.get("seat_id") == local:
                if player.get("commander_grp_ids") or player.get("commander_instance_ids"):
                    return True
        zones = game_state.get("zones") if isinstance(game_state.get("zones"), dict) else {}
        for cmd in (*(game_state.get("command") or ()), *(zones.get("command") or ())):
            if not isinstance(cmd, dict):
                continue
            owner = cmd.get("owner_seat_id")
            if owner is None:
                owner = cmd.get("controller_seat_id")
            if owner in (None, local):
                return True
        for zone_name in ("battlefield", "graveyard", "exile"):
            for card in game_state.get(zone_name) or []:
                if not isinstance(card, dict) or not card.get("is_commander"):
                    continue
                owner = card.get("owner_seat_id")
                if owner is None:
                    owner = card.get("controller_seat_id")
                if owner in (None, local):
                    return True
        return False

    def _deck_catalog_entries(self, game_state: dict[str, Any]) -> list[tuple[dict[str, Any], int]]:
        """Best-effort list of ``(card_dict, copy_count)`` from state/playbook deck metadata."""
        catalog = game_state.get("deck_catalog")
        if not isinstance(catalog, dict) or not catalog:
            try:
                playbook = self._deck_playbook()
                raw_cat = getattr(playbook, "catalog", None) if playbook is not None else None
                if isinstance(raw_cat, dict) and raw_cat:
                    catalog = raw_cat
            except Exception:
                catalog = None
        if isinstance(catalog, dict) and catalog:
            counts: dict[int, int] = {}
            for entry in game_state.get("deck_cards") or ():
                if isinstance(entry, int):
                    counts[entry] = counts.get(entry, 0) + 1
            result: list[tuple[dict[str, Any], int]] = []
            for key, card in catalog.items():
                if not isinstance(card, dict):
                    continue
                gid = _as_int(key)
                copies = counts.get(gid, 1) if gid is not None and counts else 1
                result.append((card, max(1, copies)))
            return result
        deck_cards = game_state.get("deck_cards") or ()
        if deck_cards and all(isinstance(c, dict) for c in deck_cards):
            return [(c, 1) for c in deck_cards]
        return []

    def _should_hold_bluff_land(self, option: Any, game_state: dict[str, Any]) -> bool:
        """Narrow bluff-land hold: never hold in aggro/midrange, behind on board, Brawl, or with sinks."""
        from arenamcp.landfall_order import superfluous_bluff_land
        from arenamcp.mana import mana_cost_to_cmc

        if not superfluous_bluff_land(option, game_state):
            return False
        local = _local_seat(game_state)
        if local is None:
            return False
        if self._has_commander_tax_exposure(game_state, local):
            return False

        battlefield = [c for c in game_state.get("battlefield") or [] if isinstance(c, dict)]
        n_lands = sum(
            1
            for c in battlefield
            if (
                c.get("controller_seat_id")
                if c.get("controller_seat_id") is not None
                else c.get("owner_seat_id")
            )
            == local
            and (
                "CardType_Land" in (c.get("card_types") or [])
                or "land" in str(c.get("type_line") or "").lower()
            )
        )
        if n_lands < 6:
            return False

        our_count, our_power, opp_count, opp_power, opp_has_nonland = self._board_power_summary(game_state)
        if opp_power > our_power or (opp_count > 0 and our_count == 0):
            return False
        our_life, opp_life = self._life_totals(game_state)
        if our_life is not None and opp_life is not None and our_life < opp_life and opp_has_nonland:
            return False

        # Never hold a land when visible owned zones contain an X-spell or high-MV card.
        for zone_name in ("battlefield", "graveyard", "exile"):
            for card in game_state.get(zone_name) or []:
                if not isinstance(card, dict):
                    continue
                owner = card.get("controller_seat_id")
                if owner is None:
                    owner = card.get("owner_seat_id")
                if owner != local:
                    continue
                cost = str(card.get("mana_cost") or "")
                if "{x}" in cost.lower():
                    return False
                if cost and mana_cost_to_cmc(cost) > n_lands:
                    return False

        # Inspect deck catalog: disable bluff holds for X-spells, sinks, top-end > n_lands,
        # proactive/creature-heavy decks (>40% creatures), or decks with zero instant interaction.
        entries = self._deck_catalog_entries(game_state)
        if entries:
            nonland_copies = creature_copies = instant_interaction_copies = 0
            for card, copies in entries:
                type_line = str(card.get("type_line") or "").lower()
                is_land_only = "land" in type_line and " // " not in str(card.get("name") or "")
                if is_land_only:
                    continue
                cost = str(card.get("mana_cost") or "")
                oracle = str(card.get("oracle_text") or "")
                if "{x}" in cost.lower() or (cost and mana_cost_to_cmc(cost) > n_lands):
                    return False
                if self._DECK_MANA_SINK_RE.search(oracle):
                    return False
                nonland_copies += copies
                if "creature" in type_line:
                    creature_copies += copies
                if (
                    "instant" in type_line or "flash" in oracle.lower()
                ) and self._INSTANT_INTERACTION_RE.search(oracle):
                    instant_interaction_copies += copies
            if nonland_copies >= 6 and (
                creature_copies / nonland_copies > 0.40 or instant_interaction_copies == 0
            ):
                return False

        # Check plan / deck strategy text for proactive/aggro/midrange archetype cues.
        strategy_parts: list[str] = []
        plan_text = self._plan_text_now(game_state)
        if plan_text:
            strategy_parts.append(plan_text)
        provider = getattr(self, "_deck_strategy_fn", None)
        if callable(provider):
            try:
                strat = provider()
                if isinstance(strat, str) and strat:
                    strategy_parts.append(strat)
            except Exception:
                pass
        playbook = self._deck_playbook()
        if playbook is not None and isinstance(getattr(playbook, "data", None), dict):
            pb_plan = playbook.data.get("plan")
            if isinstance(pb_plan, str) and pb_plan:
                strategy_parts.append(pb_plan)
        archetype_text = "\n".join(strategy_parts)
        if (
            archetype_text
            and self._PROACTIVE_ARCHETYPE_RE.search(archetype_text)
            and not self._CONTROL_ARCHETYPE_RE.search(archetype_text)
        ):
            return False

        return True

    def _held_spell_turns_map(self) -> dict[tuple[Any, str], set[int]]:
        turns = getattr(self, "_held_spell_turns", None)
        if not isinstance(turns, dict):
            turns = {}
            self._held_spell_turns = turns
        return turns

    def _note_spell_held_this_turn(self, game_state: dict[str, Any], card_name: str) -> None:
        turn_num = _as_int((game_state.get("turn") or {}).get("turn_number"))
        key_name = str(card_name or "").strip().casefold()
        if turn_num is None or turn_num <= 0 or not key_name:
            return
        match_id = game_state.get("match_id")
        store = self._held_spell_turns_map()
        if match_id is not None and len(store) > 64:
            for existing_key in [k for k in store if k[0] != match_id]:
                store.pop(existing_key, None)
        store.setdefault((match_id, key_name), set()).add(turn_num)

    def _clear_spell_held_turns(self, game_state: dict[str, Any], card_name: str) -> None:
        key_name = str(card_name or "").strip().casefold()
        if not key_name:
            return
        self._held_spell_turns_map().pop((game_state.get("match_id"), key_name), None)

    def _prior_held_turn_count(self, game_state: dict[str, Any], card_name: str) -> int:
        turn_num = _as_int((game_state.get("turn") or {}).get("turn_number"))
        key_name = str(card_name or "").strip().casefold()
        if turn_num is None or turn_num <= 0 or not key_name:
            return 0
        recorded = self._held_spell_turns_map().get((game_state.get("match_id"), key_name))
        if not recorded:
            return 0
        return sum(1 for prior_turn in recorded if prior_turn < turn_num)

    def _record_spell_hold_outcome(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> None:
        """Track consecutive turns a payable spell is passed over on our main phase."""
        if getattr(
            decision, "request_type", None
        ) != "ActionsAvailable" or not _own_main_phase_with_empty_stack(game_state):
            return
        if chosen == ["pass"]:
            for option in getattr(decision, "options", ()) or ():
                meta = getattr(option, "meta", None) or {}
                if (
                    getattr(option, "payable", None) is not True
                    or meta.get("actionType") != "ActionType_Cast"
                ):
                    continue
                card = find_source(game_state, meta) or {}
                name = str(card.get("name") or "")
                if name:
                    self._note_spell_held_this_turn(game_state, name)
            return
        for oid in chosen or ():
            opt = decision.find(oid) if hasattr(decision, "find") else None
            meta = getattr(opt, "meta", None) or {}
            if meta.get("actionType") == "ActionType_Cast":
                card = find_source(game_state, meta) or {}
                name = str(card.get("name") or "")
                if name:
                    self._clear_spell_held_turns(game_state, name)

    def _tempo_decay_notes(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """Warn against hoarding payable spells across 2+ consecutive turns (or 1+ when behind)."""
        if getattr(
            decision, "request_type", None
        ) != "ActionsAvailable" or not _own_main_phase_with_empty_stack(game_state):
            return []
        behind = self._behind_on_board_or_race(game_state)
        notes: list[str] = []
        seen: set[str] = set()
        for option in getattr(decision, "options", ()) or ():
            meta = getattr(option, "meta", None) or {}
            if getattr(option, "payable", None) is not True or meta.get("actionType") != "ActionType_Cast":
                continue
            card = find_source(game_state, meta) or {}
            name = str(card.get("name") or "")
            if not name or name.casefold() in seen:
                continue
            prior = self._prior_held_turn_count(game_state, name)
            if prior >= 2 or (prior >= 1 and behind):
                seen.add(name.casefold())
                urgency = (
                    "while you are behind on board or life" if behind else "while passing away mana and tempo"
                )
                notes.append(
                    f"TEMPO DECAY: {name} ({option.option_id}) has been held across {prior} prior turn(s) "
                    f"{urgency}. Do not hoard tricks, protection, removal, or X-spells indefinitely; "
                    "cast it now for board impact, damage, or triggers unless casting it is clearly harmful."
                )
        return notes

    def _proactive_x_token_notes(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """Prompt hint when a payable X>=1 token spell triggers active board/ETB/haste payoffs."""
        if getattr(
            decision, "request_type", None
        ) != "ActionsAvailable" or not _own_main_phase_with_empty_stack(game_state):
            return []
        local = _local_seat(game_state)
        if local is None:
            return []
        turn_num = _as_int((game_state.get("turn") or {}).get("turn_number"))
        phase_norm = str((game_state.get("turn") or {}).get("phase") or "").lower().replace("_", "")
        in_main1 = "main1" in phase_norm
        our_perms = [
            c
            for c in game_state.get("battlefield") or []
            if isinstance(c, dict)
            and (
                c.get("controller_seat_id")
                if c.get("controller_seat_id") is not None
                else c.get("owner_seat_id")
            )
            == local
        ]
        etb_payoffs: list[str] = []
        attack_payoffs: list[str] = []
        sick_attackers: list[str] = []
        for perm in our_perms:
            pname = str(perm.get("name") or "")
            oracle = re.sub(r"\([^)]*\)", " ", str(perm.get("oracle_text") or ""))
            if pname and self._ETB_TOKEN_PAYOFF_RE.search(oracle):
                etb_payoffs.append(pname)
            elif pname and self._ATTACK_GO_WIDE_PAYOFF_RE.search(oracle):
                attack_payoffs.append(pname)
            types = perm.get("card_types") or []
            is_cre = "CardType_Creature" in types or "creature" in str(perm.get("type_line") or "").lower()
            if (
                in_main1
                and is_cre
                and not perm.get("is_tapped")
                and turn_num is not None
                and _as_int(perm.get("turn_entered_battlefield")) == turn_num
                and "haste" not in oracle.lower()
                and pname
            ):
                sick_attackers.append(pname)
        notes: list[str] = []
        for option in getattr(decision, "options", ()) or ():
            meta = getattr(option, "meta", None) or {}
            if getattr(option, "payable", None) is not True or meta.get("actionType") != "ActionType_Cast":
                continue
            card = find_source(game_state, meta) or {}
            cost = str(card.get("mana_cost") or "")
            if "{x}" not in cost.lower():
                continue
            oracle = re.sub(r"\([^)]*\)", " ", str(card.get("oracle_text") or ""))
            if not self._X_TOKEN_CREATE_RE.search(oracle):
                continue
            max_x = self._payable_cast_max_x(game_state, card, option)
            if max_x is None or max_x < 1:
                continue
            payoffs: list[str] = []
            payoffs.extend(dict.fromkeys(etb_payoffs))
            grants_haste = "creatures you control gain haste" in oracle.lower()
            if in_main1 and grants_haste:
                payoffs.extend(p for p in dict.fromkeys(attack_payoffs) if p not in payoffs)
                if sick_attackers:
                    payoffs.append(f"haste for {', '.join(list(dict.fromkeys(sick_attackers))[:2])}")
            elif attack_payoffs and any(
                "get +" in str(p.get("oracle_text") or "").lower() for p in our_perms
            ):
                payoffs.extend(p for p in dict.fromkeys(attack_payoffs) if p not in payoffs)
            if not payoffs:
                continue
            name = str(card.get("name") or option.label or "this X spell")
            notes.append(
                f"PROACTIVE X-TOKEN PAYOFF: {name} ({option.option_id}) is payable now for X={max_x} (>= 1) "
                f"and triggers/enables {', '.join(payoffs[:4])}. Prefer deploying it for immediate value "
                "instead of passing away turns waiting for a bigger X."
            )
        return notes

    def _hold_main_phase_burn(self, decision: Any, game_state: dict[str, Any]) -> tuple[Any, list[str]]:
        """Our main phase: burn whose cast now gains nothing comes off the menu.

        2026-10-19 11:36:01 (match 772233af T6, ledger #80): with our Fleeting
        Effigy on the stack and an empty opposing board, Lightning Strike went
        to the face at low effort ("burn only goes face"); held to their end
        step it cost nothing, and it would have killed Vadmir on T7. Taken off
        the menu when nothing is lethal this turn (the board math, their life
        within this turn's reach, or all our castable burn at their face) and
        the stack holds nothing of theirs to answer:

        - #80: a payable instant-speed burn cast that kills nothing on their
          side (:func:`decision_memory.burn_kills_nothing`, no
          :func:`decision_memory.burn_combo`), unless a cast now pumps an
          attacker this turn, their life is within reach over two turns, or we
          have more mana than the end step can spend on it
          (:func:`burn_timing.hold_overrides`). Their end step releases it
          (:meth:`_release_held_burn`).
        - #136: a sweeper sorcery that kills nothing now
          (:func:`burn_timing.sweeper_hold`; e917434f T1, Tectonic Hazard at an
          empty board), unless a cast pumps an attacker or their life is
          within reach over two turns.
        - #139: with only our own spell on the stack, an instant not in the
          searched line's first step that would leave that line's next
          (sorcery-speed) casts unpaid (:func:`burn_timing.own_stack_holds`;
          d9a33232 T4, Shock at a 3-loyalty Jace over Hired Claw).

        The prompt names the held cards (:meth:`_instant_timing_note`); when
        only a pass is left, the pass is the decision, without the model.
        """
        try:
            from arenamcp.burn_timing import (
                cast_pumped_attackers,
                chip_damage,
                hold_overrides,
                own_stack_holds,
                own_stack_line_waits,
                plan_chip_release,
                stack_is_ours_or_benign,
                sweeper_hold,
                two_turn_reach,
            )
            from arenamcp.combat_keywords import is_creature_now
            from arenamcp.decision_memory import burn_combo_for, burn_kills_nothing, burn_reach
            from arenamcp.mulligan_policy import hand_card

            if not stack_is_ours_or_benign(game_state):
                return decision, []  # theirs to answer: a response is the point of an instant
            instants: list[tuple[Any, dict]] = []
            sweepers: list[tuple[Any, dict]] = []
            bluff_lands: list[tuple[Any, dict]] = []
            wasted_removal_auras: list[tuple[Any, dict]] = []
            disposable_token_removals: list[tuple[Any, dict, list[str]]] = []
            face = 0
            _local_for_aura = _local_seat(game_state)
            _opp_bf = []
            if _local_for_aura is not None:
                for perm in game_state.get("battlefield") or []:
                    if not isinstance(perm, dict):
                        continue
                    _pctrl = perm.get("controller_seat_id")
                    if _pctrl is None:
                        _pctrl = perm.get("owner_seat_id")
                    # Treat unknown controller (None) as potentially opposing so we fail open.
                    if _pctrl != _local_for_aura:
                        _opp_bf.append(perm)
            _opp_has_nonland = any(
                "CardType_Land" not in (p.get("card_types") or [])
                and "land" not in str(p.get("type_line") or "").lower()
                for p in _opp_bf
            )
            _opp_has_creature = any(is_creature_now(p) for p in _opp_bf)
            for option in decision.options:
                meta = option.meta or {}
                if meta.get("actionType") in LAND_PLAY_ACTION_TYPES:
                    if self._should_hold_bluff_land(option, game_state):
                        card = find_source(game_state, meta) or {}
                        bluff_lands.append((option, card))
                    continue
                if option.payable is False or meta.get("actionType") != "ActionType_Cast":
                    continue
                card = find_source(game_state, meta)
                oracle = str(card.get("oracle_text") or "")
                # 2026-11-21 live Mythic bug (bug_20261121_101212): never waste an ETB-exile/destroy
                # Aura (e.g. Sheltered by Ghosts) onto an empty opposing board when it exiles nothing.
                if (
                    card
                    and "aura" in str(card.get("type_line") or "").lower()
                    and _own_main_phase_with_empty_stack(game_state)
                ):
                    _clean_o = re.sub(r"\([^)]*\)", " ", oracle).lower()
                    _m_rem = re.search(
                        r"\bwhen (?:this aura|[^\n,.]+) enters(?: the battlefield)?,?\s+(?:exile|destroy) target "
                        r"(nonland permanent|creature) an opponent controls\b",
                        _clean_o,
                    )
                    if _m_rem:
                        _need_nonland = _m_rem.group(1) == "nonland permanent"
                        if (_need_nonland and not _opp_has_nonland) or (
                            not _need_nonland and not _opp_has_creature
                        ):
                            wasted_removal_auras.append((option, card))
                if not any(o is option for o, _c in wasted_removal_auras):
                    _tok_only, _tok_names = _disposable_token_only_removal(
                        card, game_state, _opp_bf, _local_for_aura
                    )
                    if _tok_only:
                        disposable_token_removals.append((option, card, _tok_names))
                face += each_opponent_damage(card, game_state) if card else 0
                burn = burn_reach(oracle, card, game_state) if card else None
                if burn is None:
                    continue
                face += (
                    max(damage for _need, damage in burn.variants) if "any target" in oracle.lower() else 0
                )
                if card.get("type_line") and hand_card(card).instant_speed:
                    if burn_kills_nothing(oracle, game_state, castable=card):
                        instants.append((option, card))
                elif sweeper_hold(card, game_state):
                    sweepers.append((option, card))
            wait = own_stack_line_waits(game_state) if game_state.get("stack") else None
            stacked = own_stack_holds(decision, game_state, wait) if wait is not None else []
            if not (
                instants
                or sweepers
                or stacked
                or bluff_lands
                or wasted_removal_auras
                or disposable_token_removals
            ):
                return decision, []
            combo = burn_combo_for(decision, game_state)
            if combo is not None:
                instants = [(o, c) for o, c in instants if c.get("name") not in combo.spells]
                sweepers = [(o, c) for o, c in sweepers if c.get("name") not in combo.spells]
            # #228: the hold recomputes against the CURRENT plan each window — when the plan says
            # chip, it yields (f5169733 T8-T12: GamePlan T11 said "Chip with Hazard now" and the
            # frozen hold passed three turns running while Garruk escalated).
            chip_pairs = instants + sweepers
            if chip_pairs:
                released, why_chip = plan_chip_release(self._plan_text_now(game_state), chip_pairs)
                if released:
                    logger.info(
                        "Instant timing: not holding %s: %s",
                        ", ".join(released),
                        why_chip,
                    )
                    instants = [(o, c) for o, c in instants if str(c.get("name") or "") not in released]
                    sweepers = [(o, c) for o, c in sweepers if str(c.get("name") or "") not in released]
            life = next(
                (
                    _as_int(player.get("life_total"))
                    for player in game_state.get("players") or []
                    if not player.get("is_local") and player.get("life_total") is not None
                ),
                None,
            )
            if (
                life is None
                or face >= life
                or _lethal_this_turn(game_state) is not False
                or lethal_reach(decision, game_state) is not None
            ):
                if not bluff_lands:
                    return decision, []
                instants, sweepers, stacked, wasted_removal_auras, disposable_token_removals = (
                    [],
                    [],
                    [],
                    [],
                    [],
                )
            if instants:
                why = hold_overrides(decision, game_state, instants)
                if why:
                    logger.info(
                        "Instant timing: not holding %s: %s",
                        ", ".join(dict.fromkeys(str(c.get("name")) for _o, c in instants)),
                        why,
                    )
                    instants = []
            if sweepers:
                pumped = cast_pumped_attackers(game_state)
                why = (
                    f"a cast now pumps {', '.join(pumped)} for this turn's attack"
                    if pumped
                    else two_turn_reach(game_state)
                )
                if why:
                    logger.info(
                        "Sweeper timing: not holding %s: %s",
                        ", ".join(dict.fromkeys(str(c.get("name")) for _o, c in sweepers)),
                        why,
                    )
                    sweepers = []
            # Phase 1 tempo-decay: stop hoarding held spells across 3+ consecutive turns
            # (or 2+ turns while behind on board/life), and release a lifelink removal aura
            # when critically behind on life with a live creature carrier.
            behind = self._behind_on_board_or_race(game_state)
            our_life, opp_life = self._life_totals(game_state)
            our_count, _our_power, _opp_count, _opp_power, _opp_nonland = self._board_power_summary(
                game_state
            )

            def _should_decay_release(card: dict, *, allow_lifelink_emergency: bool = False) -> bool:
                name = str(card.get("name") or "")
                prior = self._prior_held_turn_count(game_state, name)
                if prior >= 2 or (prior >= 1 and behind):
                    logger.info(
                        "Tempo decay: releasing %s from hold (held across %d prior turn(s)%s)",
                        name,
                        prior,
                        ", behind on board/life" if behind else "",
                    )
                    return True
                if (
                    allow_lifelink_emergency
                    and our_count > 0
                    and our_life is not None
                    and opp_life is not None
                    and our_life <= 10
                    and our_life < opp_life
                    and "lifelink" in str(card.get("oracle_text") or "").lower()
                ):
                    logger.info(
                        "Tempo decay: releasing lifelink aura %s while behind on life (%d vs %d)",
                        name,
                        our_life,
                        opp_life,
                    )
                    return True
                return False

            if instants:
                instants = [(o, c) for o, c in instants if not _should_decay_release(c)]
            if sweepers:
                sweepers = [(o, c) for o, c in sweepers if not _should_decay_release(c)]
            if wasted_removal_auras:
                wasted_removal_auras = [
                    (o, c)
                    for o, c in wasted_removal_auras
                    if not _should_decay_release(c, allow_lifelink_emergency=True)
                ]
            if disposable_token_removals:
                disposable_token_removals = [
                    (o, c, t) for o, c, t in disposable_token_removals if not _should_decay_release(c)
                ]
            for _o, _c in (*instants, *sweepers, *wasted_removal_auras):
                self._note_spell_held_this_turn(game_state, str(_c.get("name") or ""))
            for _o, _c, _t in disposable_token_removals:
                self._note_spell_held_this_turn(game_state, str(_c.get("name") or ""))
        except Exception as error:  # the hold never blocks a decision
            logger.debug("instant-timing hold skipped: %s", error)
            return decision, []
        from dataclasses import replace

        def names_of(pairs: list[tuple[Any, dict]]) -> list[str]:
            return list(dict.fromkeys(str(card.get("name") or option.label) for option, card in pairs))

        instant_ids = {option.option_id for option, _card in instants}
        stacked = [(o, c) for o, c in stacked if o.option_id not in instant_ids]
        held_ids = (
            instant_ids
            | {o.option_id for o, _c in sweepers}
            | {o.option_id for o, _c in stacked}
            | {o.option_id for o, _c in bluff_lands}
            | {o.option_id for o, _c in wasted_removal_auras}
            | {o.option_id for o, _c, _t in disposable_token_removals}
        )
        if not held_ids:
            return decision, []
        reasons: list[str] = []
        notes: list[str] = []
        if disposable_token_removals:
            names = list(
                dict.fromkeys(str(c.get("name") or o.label) for o, c, _t in disposable_token_removals)
            )
            toks = list(dict.fromkeys(t for _o, _c, ts in disposable_token_removals for t in ts))
            tok_summary = ", ".join(toks[:3])
            logger.info(
                "Disposable-token removal hold: holding %s (only legal opposing targets are small disposable tokens: %s)",
                ", ".join(names),
                tok_summary,
            )
            reasons.append(
                f"Holding {', '.join(names)}: the only legal opposing targets are small disposable tokens "
                f"({tok_summary}) and we have no attack or enchantment-trigger payoff now; save removal for a real threat."
            )
            notes.append(
                f"DISPOSABLE TOKEN REMOVAL HOLD: {', '.join(names)} is held this window because the only legal "
                f"opposing targets are small disposable tokens ({tok_summary}) and there is no attack or Eerie payoff now; "
                "save removal for a real threat."
            )
        if wasted_removal_auras:
            names = names_of(wasted_removal_auras)
            logger.info(
                "Removal-Aura timing: holding %s (opponent controls no legal nonland/creature permanent to exile/destroy)",
                ", ".join(names),
            )
            reasons.append(
                f"Holding {', '.join(names)}: its ETB removal has no opposing permanent to exile or destroy; "
                "save it for an opposing threat."
            )
            notes.append(
                f"REMOVAL AURA HOLD: {', '.join(names)} is held this window because the opponent controls "
                "no permanent for its ETB exile/destroy trigger; save it for an opposing threat."
            )
        if bluff_lands:
            names = names_of(bluff_lands)
            logger.info(
                "Bluff land timing: holding %s in hand (>= 6 lands on board, sole card in hand, no mana/landfall need)",
                ", ".join(names),
            )
            reasons.append(
                f"Holding {', '.join(names)} in hand as a bluff: we already have 6+ lands and no "
                "landfall, color, or mana-sink need."
            )
            notes.append(
                f"BLUFF LAND: {', '.join(names)} is held in hand as a bluff (6+ lands on board, sole "
                "card in hand, no color, landfall, or mana-sink need)."
            )
        if instants:
            names = names_of(instants)
            logger.info(
                "Instant timing: holding %s for the opponent's end step (face damage only now, not lethal, "
                "no attacker of ours pumped by a cast, no mana to spare)",
                ", ".join(names),
            )
            self._hold_fates().held(game_state, names, "face damage only in our main phase")
            reasons.append(
                f"Holding {', '.join(names)}: instant burn that only goes face now; cast it at the "
                "opponent's end step or in response to their creature or trigger."
            )
            notes.append(
                f"INSTANT TIMING: {', '.join(names)} are held this window: instant burn that only goes face now "
                "(it kills nothing on their side, nothing is lethal, no attacker of ours is pumped by a cast). "
                "It is cast at the opponent's end step or in response to their creature or trigger; Arena gives "
                "us priority then."
            )
        if sweepers:
            names = names_of(sweepers)
            chip = sum(chip_damage(card, game_state) for _option, card in sweepers)
            chip_text = f" One cast still chips for {chip}." if chip else ""
            logger.info(
                "Sweeper timing: holding %s (kills none of their creatures now, pumps no attacker, their life "
                "out of reach%s)",
                ", ".join(names),
                f"; it would chip for {chip} a cast" if chip else "",
            )
            reasons.append(
                f"Holding {', '.join(names)}: it kills none of their creatures now and pumps nothing; it waits "
                f"for creatures it kills.{chip_text}"
            )
            notes.append(
                f"SWEEPER TIMING: {', '.join(names)} are held this window: damage to each of their creatures "
                f"that kills none now, with no attacker of ours to pump; it waits for creatures it kills."
                f"{chip_text}"
            )
        if stacked and wait is not None:
            names = names_of(stacked)
            pending, plays = ", ".join(wait.pending), ", ".join(wait.casts)
            logger.info(
                "Stack timing: holding %s until our %s resolves: the searched line casts %s next (%d mana), "
                "which it would leave unpaid",
                ", ".join(names),
                pending,
                plays,
                wait.need,
            )
            reasons.append(
                f"Holding {', '.join(names)}: once our {pending} resolves, the searched line casts {plays}, "
                "which it would leave unpaid."
            )
            notes.append(
                f"STACK TIMING: {', '.join(names)} are held while our {pending} is on the stack: the best line "
                f"casts {plays} next, and they would leave it unpaid. Passing lets {pending} resolve."
            )
        new_instants = names_of(instants) + names_of(sweepers) + names_of(stacked)
        existing_instants = list(getattr(self, "_held_instants", []) or [])
        self._held_instants = list(dict.fromkeys([*existing_instants, *new_instants]))
        existing_notes = list(getattr(self, "_held_notes", []) or [])
        self._held_notes = list(dict.fromkeys([*existing_notes, *notes]))
        kept = tuple(option for option in decision.options if option.option_id not in held_ids)
        filtered = replace(decision, options=kept)
        if any(option.option_id == "pass" for option in kept) and all(
            option.option_id == "pass" or option.payable is False for option in kept
        ):
            why = " ".join(reasons)
            self._last_decision_option_ids = ["pass"]
            self._last_decision_reasoning = why
            self._last_decision_trace = {
                "policy": "instant_timing",
                "validated_ids": ["pass"],
                "held": list(self._held_instants),
            }
            return filtered, ["pass"]
        return filtered, []

    def _hold_for_main_phase(self, decision: Any, game_state: dict[str, Any]) -> tuple[Any, list[str]]:
        """Our turn outside the main phases: damage-only instants wait (ledger #140).

        - Upkeep and draw step (:func:`burn_timing.upkeep_holds`; d9a33232 T6:
          Shock in our upkeep took the mana Hired Claw needed and missed
          Slickshot Show-Off's +2/+0): for our main phase.
        - Our combat (:func:`burn_timing.combat_holds`; 633f56bd T7: Lightning
          Strike to the face in our declare-blockers step, tagged "-7 vs
          best"): for their end step, unless it kills a creature that matters
          in this combat (a blocker; before blocks, one that could block).

        Nothing of theirs is on the stack, and it is not lethal: their face
        within this burn (and in combat our attackers with its cast pumps), or
        the board math's turn. With only a pass left, the pass is the
        decision, without the model.
        """
        try:
            from arenamcp.burn_timing import (
                combat_face_reach,
                combat_holds,
                face_damage,
                their_life,
                upkeep_holds,
            )
            from arenamcp.decision_memory import _TURN_STEPS, turn_window

            window = turn_window(game_state)
            in_combat = window is not None and _TURN_STEPS[window] not in ("upkeep", "draw")
            holds = combat_holds(decision, game_state) if in_combat else upkeep_holds(decision, game_state)
            if not holds:
                return decision, []
            # #228: the hold recomputes against the CURRENT plan each window — when the plan says
            # chip, it yields here too (the main-phase hold does; same frozen-rationale family).
            from arenamcp.burn_timing import plan_chip_release

            released, why_chip = plan_chip_release(self._plan_text_now(game_state), holds)
            if released:
                logger.info("Instant timing: not holding %s: %s", ", ".join(released), why_chip)
                holds = [(o, c) for o, c in holds if str(c.get("name") or "") not in released]
                if not holds:
                    return decision, []
            life = their_life(game_state)
            face = (
                combat_face_reach(game_state, holds)
                if in_combat
                else sum(face_damage(card) for _option, card in holds)
            )
            if life is None or face >= life or _lethal_this_turn(game_state) is not False:
                return decision, []
        except Exception as error:  # the hold never blocks a decision
            logger.debug("upkeep/combat hold skipped: %s", error)
            return decision, []
        from dataclasses import replace

        held_ids = {option.option_id for option, _card in holds}
        names = list(dict.fromkeys(str(card.get("name") or option.label) for option, card in holds))
        existing_instants = list(getattr(self, "_held_instants", []) or [])
        self._held_instants = list(dict.fromkeys([*existing_instants, *names]))
        existing_notes = list(getattr(self, "_held_notes", []) or [])
        if in_combat:
            self._hold_fates().held(game_state, names, "kills nothing in our combat")
            combat_note = (
                f"COMBAT: {', '.join(names)} are held this window: they kill no creature that matters in this "
                "combat and nothing is lethal; they are cast at the opponent's end step or in response to "
                "their creature or trigger."
            )
            if combat_note not in existing_notes:
                existing_notes.append(combat_note)
            self._held_notes = existing_notes
            logger.info(
                "Instant timing: holding %s for the opponent's end step (our combat: kills no blocker, not "
                "lethal)",
                ", ".join(names),
            )
            why = (
                f"Holding {', '.join(names)}: it kills no creature that matters in this combat and nothing is "
                "lethal; it goes at the opponent's end step or in response to their creature or trigger."
            )
            policy = "combat_hold"
        else:
            upkeep_note = (
                f"UPKEEP: {', '.join(names)} are held for our main phase: nothing of theirs is on the stack to "
                "answer, and there they do the same after the land drop and our creatures."
            )
            if upkeep_note not in existing_notes:
                existing_notes.append(upkeep_note)
            self._held_notes = existing_notes
            logger.info(
                "Instant timing: holding %s for our main phase (our upkeep/draw step)", ", ".join(names)
            )
            why = (
                f"Holding {', '.join(names)} for our main phase: nothing of theirs is on the stack, and cast "
                "there it does the same after the land drop and our creatures."
            )
            policy = "upkeep_hold"
        kept = tuple(option for option in decision.options if option.option_id not in held_ids)
        filtered = replace(decision, options=kept)
        if any(option.option_id == "pass" for option in kept) and all(
            option.option_id == "pass" or option.payable is False for option in kept
        ):
            self._last_decision_option_ids = ["pass"]
            self._last_decision_reasoning = why
            self._last_decision_trace = {"policy": policy, "validated_ids": ["pass"], "held": names}
            return filtered, ["pass"]
        return filtered, []

    def _release_held_burn(self, decision: Any, game_state: dict[str, Any]) -> tuple[Any, list[str]]:
        """The opponent's end step: cast held burn with the mana that untaps unused (ledger #137).

        :func:`burn_timing.end_step_release`. b720163's #80 hold never got its
        release: five opponent end-step windows offered a held instant and all
        five passed (56fc394b T7/T9/T11 with the model down: "outside our main
        phase only a land drop or a pass is safe"; 59064e41 T2, the model:
        "hold it as removal"). One cast per window, without the model; its
        target step follows (:meth:`_release_target_pick`). Burn the policy
        keeps comes off the menu; with only a pass left, the pass is the
        decision.
        """
        try:
            from arenamcp.burn_timing import end_step_release

            plan = end_step_release(decision, game_state)
        except Exception as error:  # the release never blocks a decision
            logger.debug("end-step release skipped: %s", error)
            return decision, []
        if plan is None:
            return decision, []
        ledger = self._hold_fates()
        kept_text = "; ".join(f"{name} ({why})" for _oid, name, why in plan.kept)
        for _oid, name, why in plan.kept:
            ledger.kept(name, why)
        if plan.pick is not None:
            pick = plan.pick
            where = "their face" if pick.target == "opponent" else pick.target
            self._release_intent = {
                "option_id": pick.option_id,
                "card": pick.name,
                "line_target": pick.target,
                "line_target_id": pick.target_id,
                "kick": bool(pick.kick),
            }
            self._last_decision_option_ids = [pick.option_id]
            self._last_decision_reasoning = f"End-step release: {pick.name} at {where}: {pick.why}."
            self._last_decision_trace = {
                "policy": "end_step_release",
                "validated_ids": [pick.option_id],
                "card": pick.name,
                "target": pick.target,
                "kept": [name for _oid, name, _why in plan.kept],
            }
            logger.info(
                "End-step release: casting %s at %s (%s)%s",
                pick.name,
                where,
                pick.why,
                f"; keeping {kept_text}" if kept_text else "",
            )
            return decision, [pick.option_id]
        if not plan.kept:
            return decision, []
        from dataclasses import replace

        kept_ids = {oid for oid, _name, _why in plan.kept}
        self._end_step_kept = [(name, why) for _oid, name, why in plan.kept]
        logger.info("End-step release: keeping %s", kept_text)
        options = tuple(option for option in decision.options if option.option_id not in kept_ids)
        filtered = replace(decision, options=options)
        if any(option.option_id == "pass" for option in options) and all(
            option.option_id == "pass" or option.payable is False for option in options
        ):
            self._last_decision_option_ids = ["pass"]
            self._last_decision_reasoning = f"Keeping {kept_text} for our turn."
            self._last_decision_trace = {
                "policy": "end_step_release",
                "validated_ids": ["pass"],
                "kept": [name for _oid, name, _why in plan.kept],
            }
            return filtered, ["pass"]
        return filtered, []

    def _release_target_pick(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """The target step of an end-step release: the release's own target, without the model, or []."""
        intent = self._cast_intent_for(decision)
        if not intent or intent.get("policy") != "end_step_release":
            return []
        wanted = self._line_target_option(decision, game_state, intent)
        if not wanted:
            return []
        where = "their face" if intent["line_target"] == "opponent" else intent["line_target"]
        self._last_decision_option_ids = [wanted]
        self._last_decision_reasoning = f"End-step release: {intent['card']} at {where}."
        self._last_decision_trace = {
            "policy": "end_step_release",
            "validated_ids": [wanted],
            "card": intent["card"],
            "target": intent["line_target"],
        }
        logger.info("End-step release: %s at %s (%s)", intent["card"], where, wanted)
        return [wanted]

    def _release_kicker_pick(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """The kicker step of an end-step release: pay the kicker when the release chose kicked lethal."""
        intent = self._cast_intent_for(decision)
        if intent is None:
            raw = getattr(self, "_cast_intent", None)
            if raw and time.monotonic() - raw["at"] <= self._CAST_INTENT_TTL_S:
                from arenamcp.casting_options import casting_spell

                spell_name = str(casting_spell(decision, game_state).get("name") or "").strip().casefold()
                if spell_name and spell_name == str(raw.get("card") or "").casefold():
                    intent = raw
        if not intent or intent.get("policy") != "end_step_release" or not intent.get("kick"):
            return []
        for option in getattr(decision, "options", ()) or ():
            if (
                (option.meta or {}).get("choiceKind") == "kicker"
                and option.payable is not False
                and decision.selection_is_valid([option.option_id])
            ):
                self._last_decision_option_ids = [option.option_id]
                self._last_decision_reasoning = (
                    f"End-step release: kicking {intent['card']} for lethal face damage."
                )
                self._last_decision_trace = {
                    "policy": "end_step_release",
                    "validated_ids": [option.option_id],
                    "card": intent["card"],
                    "kick": True,
                }
                logger.info("End-step release: kicking %s (%s)", intent["card"], option.option_id)
                return [option.option_id]
        return []

    def _instant_timing_note(self, decision: Any, game_state: dict[str, Any]) -> str:
        """The typed prompt's word on burn timing, or ''.

        On our turn: the casts :meth:`_hold_instant_burn` took off the menu and
        why (ledger #80, #136, #139, #140). At the opponent's end step: the
        burn the release keeps for our turn and why (#137), else that it is
        the last window for that mana.
        """
        notes = list(getattr(self, "_sneak_notes", []) or []) + list(getattr(self, "_held_notes", []) or [])
        if notes:
            return " ".join(notes)
        held = list(getattr(self, "_held_instants", []) or [])
        if held:
            return (
                f"INSTANT TIMING: {', '.join(held)} are held this window: instant burn that only goes face now "
                "(it kills nothing on their side, nothing is lethal, no attacker of ours is pumped by a cast). "
                "It is cast at the opponent's end step or in response to their creature or trigger; Arena gives "
                "us priority then."
            )
        if decision.request_type != "ActionsAvailable" or _local_turn(game_state):
            return ""
        from arenamcp.decision_memory import _TURN_STEPS, turn_window

        if turn_window(game_state) != _TURN_STEPS.index("end") or game_state.get("stack"):
            return ""
        kept = list(getattr(self, "_end_step_kept", []) or [])
        if kept:
            return (
                "OPPONENT'S END STEP: keeping "
                + "; ".join(f"{name} ({why})" for name, why in kept)
                + (" for our turn; they are off this menu.")
            )
        if not any(
            option.payable is not False and (option.meta or {}).get("actionType") == "ActionType_Cast"
            for option in decision.options
        ):
            return ""
        return (
            "OPPONENT'S END STEP: the last window before we untap; mana left unused now is wasted, so instant "
            "burn held for this moment can go now (at a creature it kills, else their face)."
        )

    def _require_outcome_reask(self, *, yielded, deadline):

        if self._separate_strategy_active() or not yielded or llm_degraded(getattr(self, "_backend", None)):
            raise SecondLookError("outcome correction unavailable: server busy/degraded")
        if deadline - time.monotonic() < 6.0:
            raise SecondLookError("outcome correction unavailable: insufficient clock")

    def _unevaluated_claim_concerns(self, decision, state, chosen, reasoning, unmodelled):
        """A3: factual outcome contradictions on an explicitly unevaluated action."""
        from arenamcp.game_plan import decision_claim_notes

        if decision.request_type != "ActionsAvailable" or len(chosen or []) != 1:
            return []
        option = decision.find(chosen[0])
        meta = (option.meta if option is not None else None) or {}
        if chosen[0] not in unmodelled or meta.get("actionType") not in (
            "ActionType_Cast",
            "ActionType_Activate",
        ):
            return []
        source = find_source(state, meta)
        name = str(source.get("name") or "")
        if not name:
            return []
        # The choice supplies the subject when rationale begins "pings ...",
        # rather than repeating the selected card's name.
        text = str(reasoning or "")
        if name.casefold() not in text.casefold():
            text = name + " " + text
        cast_ids = [source.get("instance_id")] if meta.get("actionType") == "ActionType_Cast" else []
        notes = decision_claim_notes(text, state, cast_ids=cast_ids)
        from arenamcp.outcome_claims import record_outcome_notes

        notes.extend(record_outcome_notes(source, meta, state, reasoning))
        # A narrow anonymous-body claim, not a generic occurrence of "block":
        # selected cast "leaves a ... body that blocks the flyer". Existing
        # keyword truth accounts for grants and abstains on unknown rules.
        from arenamcp.claim_language import conditional_claim, negated_claim
        from arenamcp.game_plan import _keyword_truth

        claim = re.search(r"\bleaves (?:a|an) [^.?!;]*?\bbody that blocks the flyer\b", text, re.IGNORECASE)
        if (
            claim
            and cast_ids
            and not re.search(r"\b(?:if|unless|once|after|when|would|could|might)\b", text, re.IGNORECASE)
            and not conditional_claim(text, 0, claim.end())
            and not negated_claim(text, 0, claim.end())
        ):
            board = list(state.get("battlefield") or [])
            local = state.get("local_seat_id")
            opponents = [
                c
                for c in board
                if c.get("controller_seat_id") != local and _keyword_truth([c], "flying", board) is True
            ]
            if opponents and all(_keyword_truth([source], k, board) is False for k in ("flying", "reach")):
                notes.append(
                    f"{name} has neither flying nor reach and cannot supply the claimed blocker for a flyer."
                )
        return [
            ("unevaluated_outcome", note)
            for note in notes
            # The dedicated cast-premise check owns summoning-sickness
            # rejection, including its defensive/negated/conditional cases.
            if "summoning sick" not in note.casefold()
        ]

    def _second_look_concerns(
        self,
        decision: Any,
        game_state: dict[str, Any],
        chosen: list[str],
        reasoning: str,
        line_source: Any = None,
        line_tags: dict[str, str] | None = None,
    ) -> list[tuple[str, str]]:
        """Deterministic reasons to doubt a priority pick on our turn: (kind, sentence for the prompt).

        - "false_lethal" (ledger #57): the pick rests on a claim that we win
          this turn and the board math finds no lethal;
        - "face_burn" (ledger #59, #77): burn that only goes face, with no
          lethal, that the line search rates below its best line or not at all;
        - "attack_only" (ledger #37): a haste creature that leaves at end step,
          cast before combat, whose attack the losing-attack guard would hold;
        - "line_gap" (ledger #116): any cast the line search rates
          ``LINE_GUARD_MARGIN`` or more below its best line, with no lethal and
          that line playable now (not repeated when "face_burn" already cites it).
        - "sneak_gap" (ledger #187): a Sneak cast in our declare-blockers step
          that is not lethal, tagged ``LINE_GUARD_MARGIN`` or more below the best
          line; without a high-effort answer the fallback passes.
        """
        # A false damage multiplier changes target/play evaluation, not just
        # wording. Reconsider it before accepting either the cast or its target.
        from arenamcp.session_facts import damage_attribution_notes

        attribution = damage_attribution_notes(reasoning, game_state)
        if attribution and chosen and decision.request_type in {"ActionsAvailable", "SelectTargets"}:
            return [
                (
                    "damage_attribution",
                    " ".join(attribution)
                    + " Re-evaluate the play and target without attributing extra damage to this effect.",
                )
            ]
        if unpayable_x := self._unpayable_x_cast_concern(decision, game_state, chosen, reasoning):
            return [("unpayable_x_cast", unpayable_x)]
        if (
            decision.request_type != "ActionsAvailable"
            or len(chosen or []) != 1
            or not _local_turn(game_state)
        ):
            return []
        from arenamcp.damage_decisions import combat_contradiction

        if note := combat_contradiction(game_state, reasoning):
            return [("false_combat_board", note)]
        found: list[tuple[str, str]] = []
        from arenamcp.cast_payoffs import cast_payoff_concern
        from arenamcp.equipment_opportunities import equipment_pass_concern

        payoff_concern = cast_payoff_concern(decision, game_state, chosen, reasoning)
        if payoff_concern:
            found.append(("cast_payoff", payoff_concern))
        equipment_concern = equipment_pass_concern(decision, game_state, chosen, reasoning)
        if equipment_concern:
            found.append(("equipment_haste", equipment_concern))
        # Impossible premises about the cast itself (summoning-sick attack now,
        # an effect from a creature with no entry/cast ability): re-evaluate
        # the pick instead of only annotating rationale afterwards.
        from arenamcp.cast_premises import cast_premise_concerns

        for text in cast_premise_concerns(decision, game_state, chosen, reasoning):
            found.append(("false_cast_premise", text))
        for kind, check in (
            ("false_lethal", self._false_lethal_concern),
            ("face_burn", self._face_burn_concern),
            ("attack_only", self._attack_only_cast_concern),
            ("wasted_flashback", self._wasted_flashback_concern),
            ("line_gap", self._line_gap_concern),
            ("main2_pass", self._main2_pass_concern),
            ("team_counter_activation", self._team_counter_activation_pass_concern),
            ("missed_lethal_cast", self._missed_lethal_cast_concern),
            ("sneak_gap", self._sneak_gap_concern),
        ):
            if kind == "line_gap" and any(seen == "face_burn" for seen, _text in found):
                continue
            try:
                text = check(
                    decision, game_state, str(chosen[0]), str(reasoning or ""), line_source, line_tags or {}
                )
            except Exception as error:  # a check never blocks a decision
                logger.debug("second-look check %s failed: %s", kind, error)
                text = ""
            if text:
                found.append((kind, text))
        return found

    def _false_lethal_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        option_id: str,
        reasoning: str,
        _source: Any,
        _tags: dict,
    ) -> str:
        """The pick's reason is a "we win this turn" claim the board math contradicts (ledger #57)."""
        if game_state.get("stack"):
            return ""  # unresolved effects are not a proven nonlethal board (#323)
        claims = self._lethal_claims(reasoning)
        if not claims or _lethal_this_turn(game_state) is not False:
            return ""
        option = decision.find(option_id)
        if option is None:
            return ""
        if option_id == "pass":
            names = [r"\bpass(?:es|ing)?\b", r"\battack", r"\bswing"]
        else:
            name = str(find_source(game_state, option.meta or {}).get("name") or "")
            name = name or re.sub(
                r"^(?:cast|activate(?: ability)?:?|play land:)\s*",
                "",
                option.label.split(" [")[0],
                flags=re.I,
            )
            words = [w for w in re.findall(r"[a-z0-9']+", name.casefold().split(",")[0]) if len(w) >= 4]
            names = [re.escape(name.casefold())] + [rf"\b{re.escape(w)}\b" for w in words]
        claim = next((c for c in claims if any(re.search(p, c, re.I) for p in names)), None)
        if claim is None and len(re.split(r"(?<=[.!?])\s+", reasoning.strip())) == 1:
            claim = claims[0]  # the whole reason is the claim
        if claim is None:
            return ""
        life = next(
            (p.get("life_total") for p in game_state.get("players") or [] if not p.get("is_local")), None
        )
        return (
            f'Your reasoning says "{claim.strip()[:160]}", but the board math finds no lethal this turn'
            + (f" (they are at {life})" if life is not None else "")
            + ". Do not count on winning this turn."
        )

    def _face_burn_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        option_id: str,
        _reasoning: str,
        source: Any,
        tags: dict,
    ) -> str:
        """Burn cast now only for face damage, no lethal, and not the line search's best (ledger #59, #77).

        2026-10-19 10:54:08 (match 15e0eb20 T1): Shock at the face at low
        effort while tagged "[LINE: -3 vs best]" (also a51dea64 T1, 7efad315 T6).
        11:30:12 (abde2a07 T6, #77): Tectonic Hazard into an empty board
        ("zero downside") with no tag at all; held to T10 it killed their only
        reach creature. A burn kill (alone or with other burn), a cast now that
        pumps an attacker this turn, their life within reach over two turns,
        an instant cast now with mana the end step cannot spend
        (``burn_timing.hold_overrides``) or lethal clears it, and so does a
        "best"/"~best" tag, unless the best line beats holding the spell only
        by the spell's own face damage (ledger #136, 13:18:48 e917434f T1:
        Tectonic Hazard tagged "[LINE best]", tied with Burst Lightning at the
        face, went face into an empty board).
        """
        from arenamcp.decision_memory import (
            _TURN_STEPS,
            _theirs,
            _types,
            burn_combo_for,
            burn_kills_nothing,
            burn_reach,
            turn_window,
        )

        option = decision.find(option_id)
        meta = (option.meta if option is not None else None) or {}
        if meta.get("actionType") != "ActionType_Cast" or option.payable is False:
            return ""
        if turn_window(game_state) not in (_TURN_STEPS.index("main1"), _TURN_STEPS.index("main2")):
            return ""
        from arenamcp.burn_timing import (
            face_damage,
            hold_overrides,
            instant_speed,
            line_gain_is_face_only,
        )

        card = find_source(game_state, meta)
        oracle = str(card.get("oracle_text") or "")
        burn = burn_reach(oracle, card, game_state) if card else None
        if burn is None or not burn.creatures or not burn_kills_nothing(oracle, game_state, castable=card):
            return ""
        name = str(card.get("name") or option.label)
        combo = burn_combo_for(decision, game_state)
        if combo is not None and name in combo.spells:
            return ""
        if instant_speed(card):
            if hold_overrides(decision, game_state, [(option, card)]):
                return ""  # a pump now, reach over two turns, or mana the end step cannot spend
        elif hold_overrides(decision, game_state, []):
            return ""
        tag = str(tags.get(option_id) or "")
        face_only = False
        if tag.startswith("[LINE best") or tag.startswith("[LINE: ~best"):
            face_only = line_gain_is_face_only(source, face_damage(card))
            if not face_only:
                return ""
        life = next(
            (_as_int(p.get("life_total")) for p in game_state.get("players") or [] if not p.get("is_local")),
            None,
        )
        most = max(damage for _need, damage in burn.variants)
        if life is None or life <= most or _lethal_this_turn(game_state) is not False:
            return ""
        if lethal_reach(decision, game_state) is not None:
            return ""  # a window within lethal reach waits for high effort anyway (ledger #100)
        empty = not any("creature" in _types(c) for c in _theirs(game_state))
        now = (
            "it hits no creature now (their board is empty)"
            if empty
            else "it kills nothing on their side now"
        )
        gap = re.match(r"\[LINE: -(\d+) vs best", tag)
        best = getattr(getattr(source, "best", None), "summary", None)
        best_text = f" ({best()[:90]})" if callable(best) else ""
        rating = (
            f"the line search rates it {gap.group(1)} below its best line{best_text}"
            if gap
            else f"the line search rates it best only by its own {face_damage(card)} face damage over holding it"
            if face_only
            else "the line search does not rate it above holding it"
        )
        return (
            f"{name} only does face damage now: {now}, nothing is lethal this turn, and {rating}. "
            "Held, it can kill a creature they play later; cast it now only if you can name what that gains."
        )

    @staticmethod
    def _instant_for_sorcery_kill(
        decision: Any, game_state: dict[str, Any], ids: list[str], line_source: Any
    ) -> str:
        """The pick spends an instant on a kill the best line makes with a sorcery: why, or ''.

        2026-10-19 12:54:10 (match 17a32d51 T5, ledger #124): the best line was
        "Iroh's Demonstration (on Emberheart Challenger)"; the low-effort answer
        cast Shock at it and was taken 3 s later. The same kill at sorcery
        speed keeps the instant for their turn. Only a cast the line's T step
        does not make, of an instant-speed card whose effect kills that
        sorcery's creature target (:func:`play_safety.claim_kill_reach`).
        """
        from arenamcp.mulligan_policy import hand_card
        from arenamcp.play_safety import claim_kill_reach, kill_verdict

        if getattr(decision, "request_type", "") != "ActionsAvailable" or len(ids or []) != 1:
            return ""
        best = getattr(line_source, "best", None)
        step = best.steps[0] if best is not None and getattr(best, "steps", None) else None
        if step is None or not step.targets:
            return ""
        option = decision.find(ids[0])
        meta = (option.meta if option is not None else None) or {}
        if meta.get("actionType") != "ActionType_Cast":
            return ""
        card = find_source(game_state, meta)
        name = str(card.get("name") or "")
        if not name or name in step.casts or not card.get("type_line") or not hand_card(card).instant_speed:
            return ""
        reach = claim_kill_reach(card, game_state, activation=False)
        if reach is None:
            return ""
        plays = step.plays[1] if len(step.plays) == 3 else ()
        target_ids = {
            body.get("name"): body.get("instance_id") for _var, body in plays if isinstance(body, dict)
        }
        hand = {str(c.get("name") or ""): c for c in game_state.get("hand") or [] if isinstance(c, dict)}
        theirs = [
            c
            for c in game_state.get("battlefield") or []
            if isinstance(c, dict)
            and _controller_seat(c) not in (None, _local_seat(game_state))
            and "creature" in str(c.get("type_line") or "").lower()
        ]
        for spell_name, target in step.targets:
            spell = hand.get(spell_name)
            if spell is None or target == "opponent" or hand_card(spell).instant_speed:
                continue
            wanted = target_ids.get(target)
            victim = next((c for c in theirs if c.get("instance_id") == wanted), None) or next(
                (c for c in theirs if c.get("name") == target), None
            )
            if victim is not None and kill_verdict(reach, victim) is True:
                return f"{name} kills {target}, which the best line kills with {spell_name} at sorcery speed"
        return ""

    def _line_gap_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        option_id: str,
        _reasoning: str,
        source: Any,
        tags: dict,
    ) -> str:
        """A cast the line search rates ``LINE_GUARD_MARGIN`` or more below its best line (ledger #116).

        2026-10-19 12:49:36 (match 2c67eed8 T8): Iroh's Demonstration on a
        Dazzling Angel was tagged "[LINE: -8 vs best]"; the best line was
        "Mountain + Giant Cindermaw; then Mountain + Iroh's Demonstration",
        which kept Iroh's for the Herald of Faith that later dealt 8. The low
        answer took 9.9 s, the high one never came, and the low pick stood:
        outside survival mode no guard reads a value gap. Our main phase, a
        payable cast with that tag, no lethal this turn or within reach (the
        search missed such a kill before, ledger #100), and a best line that
        casts this turn, its spells offered, starting with the board-math
        fallback's own pick (its land, or a cast Arena confirms). With
        ``ARENAMCP_LINE_GAP`` 'shadow' it only logs what it would replace.
        """
        from arenamcp.decision_memory import _TURN_STEPS, turn_window
        from arenamcp.line_guard import LINE_GUARD_MARGIN, line_gap_mode
        from arenamcp.line_search import action_key

        setting = line_gap_mode()
        gap = re.match(r"\[LINE: -(\d+) vs best", str(tags.get(option_id) or ""))
        if setting == "off" or not gap or int(gap.group(1)) < LINE_GUARD_MARGIN:
            return ""
        option = decision.find(option_id)
        meta = (option.meta if option is not None else None) or {}
        if meta.get("actionType") != "ActionType_Cast" or option.payable is False:
            return ""
        if turn_window(game_state) not in (_TURN_STEPS.index("main1"), _TURN_STEPS.index("main2")):
            return ""
        best = getattr(source, "best", None)
        step = best.steps[0] if best is not None and getattr(best, "steps", None) else None
        if step is None or not step.casts or getattr(source, "posture", "") == "lethal":
            return ""
        offered = {
            str(find_source(game_state, o.meta or {}).get("name") or "")
            for o in decision.options
            if (o.meta or {}).get("actionType") == "ActionType_Cast" and o.payable is not False
        }
        if any(name not in offered for name in step.casts):
            return ""
        if _lethal_this_turn(game_state) is not False or lethal_reach(decision, game_state) is not None:
            return ""
        picked, _why = board_math_option_pick(decision, game_state)
        line = line_fallback_option_pick(decision, game_state, picked)
        if line is not None:
            picked = line[0]
        replacement = decision.find(picked[0]) if len(picked) == 1 else None
        if replacement is None or replacement.option_id in (option_id, "pass"):
            return ""
        kind = (replacement.meta or {}).get("actionType")
        if kind not in LAND_PLAY_ACTION_TYPES and replacement.payable is not True:
            return ""
        if action_key(replacement, game_state) not in best.first_actions:
            return ""
        name = str(find_source(game_state, meta).get("name") or _option_text(decision, option_id))
        instead = _option_text(decision, replacement.option_id)
        summary = best.summary(90)
        logged = (tuple(getattr(decision, "request_id", ()) or ()), option_id, setting)
        if getattr(self, "_line_gap_logged", None) != logged:
            self._line_gap_logged = logged
            if setting == "on":
                logger.info(
                    "line_gap: %s is %s below the best line (%s); high effort decides, else %s replaces it",
                    name,
                    gap.group(1),
                    summary,
                    instead,
                )
            else:
                logger.info(
                    "line_gap [shadow]: would replace %s with %s (%s below the best line: %s)",
                    name,
                    instead,
                    gap.group(1),
                    summary,
                )
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["line_gap"] = {
                "chosen": option_id,
                "card": name,
                "gap": int(gap.group(1)),
                "replacement": replacement.option_id,
                "with": instead,
                "mode": setting,
            }
        if setting != "on":
            return ""
        return (
            f"The line search rates {name} {gap.group(1)} below its best line ({summary}), and nothing is "
            f"lethal this turn. Play the best line ({instead} first) unless you can name what casting {name} "
            "now gains that the search misses."
        )

    def _main2_pass_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        option_id: str,
        _reasoning: str,
        source: Any,
        tags: dict,
    ) -> str:
        """Passing in our Main 2 with open mana, no instant-speed play, and a stronger proactive cast.

        BUG-DD051956 (2026-12-03, T3 Main 2): after casting Ethereal Armor with 1 of 2 Plains,
        the low-effort model passed with 1 Plains open and a second Optimistic Scavenger ({W})
        in hand (all hand cards sorcery-speed, opponent on 1 tapped land), even though the line
        search rated casting Scavenger best and passing -4 below best (opponent at 3 vs 7).
        """
        from arenamcp.board_assessment import has_unmodelled_additional_cost
        from arenamcp.burn_timing import instant_speed
        from arenamcp.combat_keywords import is_creature_now
        from arenamcp.decision_memory import _TURN_STEPS, turn_window
        from arenamcp.line_guard import line_gap_mode, unmodelled_cast
        from arenamcp.line_search import action_key
        from arenamcp.play_safety import unsafe_play_reason

        if line_gap_mode() != "on" or option_id != "pass" or game_state.get("stack"):
            return ""
        if turn_window(game_state) != _TURN_STEPS.index("main2"):
            return ""
        pass_tag = str(tags.get("pass") or "")
        gap_match = re.match(r"\[LINE: -(\d+) vs best", pass_tag)
        pass_dead = "dead T" in pass_tag
        if not pass_dead and (not gap_match or int(gap_match.group(1)) < 3):
            return ""
        best = getattr(source, "best", None)
        step = best.steps[0] if best is not None and getattr(best, "steps", None) else None
        if step is None or not step.casts or getattr(source, "posture", "") == "lethal":
            return ""
        if _lethal_this_turn(game_state) is not False or lethal_reach(decision, game_state) is not None:
            return ""

        def _card_has_instant_speed(card: dict[str, Any]) -> bool:
            if instant_speed(card):
                return True
            for face in card.get("related_faces") or ():
                if isinstance(face, dict) and instant_speed(face):
                    return True
            return False

        # Do not force tapping out when we have an instant-speed spell/ability to hold mana for
        # (hand, related Adventure/Omen faces, graveyard flashback/jump-start, exile, or offered casts).
        local_seat = _local_seat(game_state)
        for card in game_state.get("hand") or []:
            if not isinstance(card, dict):
                continue
            oracle_low = str(card.get("oracle_text") or "").lower()
            if _card_has_instant_speed(card) or re.search(r"\b(?:cycling|channel)\b", oracle_low):
                return ""
        for card in game_state.get("graveyard") or []:
            if not isinstance(card, dict) or card.get("owner_seat_id", local_seat) != local_seat:
                continue
            oracle_low = str(card.get("oracle_text") or "").lower()
            if _card_has_instant_speed(card) and re.search(r"\b(?:flashback|jump-start)\b", oracle_low):
                return ""
        for card in game_state.get("exile") or []:
            if not isinstance(card, dict) or card.get("owner_seat_id", local_seat) != local_seat:
                continue
            # Only foretold / face-down exiled cards can be held for opponent's turn without
            # already appearing in decision.options; permanently exiled instants must not disable this.
            if card.get("is_face_down") or (
                _card_has_instant_speed(card)
                and re.search(r"\bforetell\b", str(card.get("oracle_text") or "").lower())
            ):
                return ""
        for opt in decision.options:
            ometa = opt.meta or {}
            act_type = str(ometa.get("actionType") or "")
            act_kind = act_type.removeprefix("ActionType_")
            if opt.payable is not False and act_kind in ("Activate", "TurnFaceUp"):
                return ""
            if opt.payable is not False and act_kind in SPELL_CAST_TYPES:
                src = find_source(game_state, ometa)
                if src and _card_has_instant_speed(src):
                    return ""

        our_creatures = 0
        opp_lands = 0
        for perm in game_state.get("battlefield") or []:
            if not isinstance(perm, dict):
                continue
            ctrl = _controller_seat(perm)
            types_low = str(perm.get("type_line") or "").lower()
            if ctrl == local_seat:
                if perm.get("is_face_down"):
                    return ""
                if is_creature_now(perm) and not perm.get("is_phased_out"):
                    our_creatures += 1
                if "land" not in types_low and "treasure" not in types_low:
                    oracle_low = str(perm.get("oracle_text") or "").lower()
                    # Check each activated-ability line for a non-mana instant-speed mana sink
                    # (Clue, Food, activated draw/pump), excluding pure "{T}: Add {...}" mana dorks/rocks.
                    for line in oracle_low.splitlines():
                        if ":" not in line or "only as a sorcery" in line:
                            continue
                        cost_part, effect_part = line.split(":", 1)
                        if "{" not in cost_part:
                            continue
                        if re.match(
                            r"^\s*add\s+(?:\{|one\s+mana|two\s+mana|three\s+mana)", effect_part.strip()
                        ):
                            continue
                        return ""
            elif ctrl is not None and "land" in types_low:
                opp_lands += 1
        # Respect holding back a spare creature against a realistic board wipe (opponent at 4+ lands
        # while we already have 2+ creatures on board).
        if opp_lands >= 4 and our_creatures >= 2:
            return ""

        offered_casts = {
            str(find_source(game_state, o.meta or {}).get("name") or "")
            for o in decision.options
            if (o.meta or {}).get("actionType") == "ActionType_Cast" and o.payable is not False
        }
        if any(name not in offered_casts for name in step.casts):
            return ""

        # Verify the deterministic fallback aligns with best.first_actions (so setting aside pass
        # on second-look timeout never falls back to pass or an unrelated option).
        picked, _why = board_math_option_pick(decision, game_state)
        line_pick = line_fallback_option_pick(decision, game_state, picked)
        if line_pick is not None:
            picked = line_pick[0]
        fallback_opt = decision.find(picked[0]) if len(picked) == 1 else None
        if (
            fallback_opt is None
            or fallback_opt.option_id == "pass"
            or fallback_opt.payable is not True
            or action_key(fallback_opt, game_state) not in best.first_actions
        ):
            return ""

        # Find a currently payable, safe, proactive sorcery-speed permanent cast in best.first_actions.
        proactive_types = ("creature", "enchantment", "artifact", "planeswalker", "battle")
        best_opt = None
        best_name = ""
        for opt in decision.options:
            ometa = opt.meta or {}
            if ometa.get("actionType") != "ActionType_Cast" or opt.payable is not True:
                continue
            if action_key(opt, game_state) not in best.first_actions:
                continue
            card = find_source(game_state, ometa)
            if not card or _card_has_instant_speed(card):
                continue
            types_low = str(card.get("type_line") or "").lower()
            if not any(t in types_low for t in proactive_types):
                continue
            if (
                "{x}" in str(card.get("mana_cost") or "").lower()
                or self._LEAVES_AT_END_RE.search(str(card.get("oracle_text") or ""))
                or has_unmodelled_additional_cost(card)
                or unmodelled_cast(source, opt, game_state)
                or unsafe_play_reason(game_state, card, "ActionType_Cast", ometa)
            ):
                continue
            best_opt = opt
            best_name = str(card.get("name") or _option_text(decision, opt.option_id))
            break
        if best_opt is None:
            return ""

        gap_note = f"{gap_match.group(1)} points below" if gap_match else "strictly worse than"
        summary = best.summary(90)
        return (
            f"You are in your second main phase with mana open and no instant-speed play to hold up; "
            f"passing is {gap_note} the best line ({summary}), which casts {best_name} now. "
            f"Deploying an additional threat does not lose to a single-target removal spell — "
            f"cast {best_name} unless you have a concrete reason (such as a live board wipe) to hold it."
        )

    def _team_counter_activation_pass_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        option_id: str,
        _reasoning: str,
        _source: Any,
        _tags: dict,
    ) -> str:
        """Passing on our turn with open mana, no instant-speed play, and a pure team +1/+1 counter activation.

        BUG-114FA0AF (2026-12-03, T24): with 0 cards in hand, 7 open mana, a chump-blocked 19/17
        Optimistic Scavenger, and an unmodified 2/2 Skyward Spider, passing left Abandoned Air Temple
        unactivated instead of putting +1/+1 counters on the team (and modifying Skyward Spider for flying).
        """
        if option_id != "pass":
            return ""
        from arenamcp.board_math_picks import pure_team_counter_activation

        found = pure_team_counter_activation(decision, game_state)
        if found is None:
            return ""
        opt, why = found
        label = _option_text(decision, opt.option_id)
        return (
            f"You have mana open and no instant-speed play to hold up, and {label} ({opt.option_id}) "
            f"is available ({why}). Activate it instead of passing unless there is a concrete reason "
            "not to buff your creatures now."
        )

    def _missed_lethal_cast_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        option_id: str,
        _reasoning: str,
        source: Any,
        _tags: dict,
    ) -> str:
        """Passing on our turn when board math finds immediate non-combat lethal via an offered cast.

        BUG-0BB15DA6 (2026-12-03, T16 end step): with Volcanic Geyser ({X}{R}{R}) in hand and 80+
        mana open against an opponent at 20 life, Autopilot passed instead of casting Volcanic Geyser
        for lethal.
        """
        from arenamcp.play_safety import unsafe_play_reason

        if (
            option_id != "pass"
            or game_state.get("stack")
            or source is None
            or not _local_turn(game_state)
            or not getattr(getattr(source, "model", None), "our_turn", False)
        ):
            return ""
        best = getattr(source, "best", None)
        if best is None or getattr(best, "win_at", None) != 1 or getattr(source, "posture", "") != "lethal":
            return ""
        steps = getattr(best, "steps", None) or ()
        if not steps:
            return ""
        step = steps[0]
        if not getattr(step, "casts", None) or getattr(step, "attack", None):
            return ""
        options = list(getattr(decision, "options", ()) or ())
        if getattr(step, "land", "") and any(
            (o.meta or {}).get("actionType") == "ActionType_Play" and o.payable is not False for o in options
        ):
            return ""
        matching: list[tuple[Any, str]] = []
        for opt in options:
            meta = opt.meta or {}
            if meta.get("actionType") != "ActionType_Cast" or opt.payable is not True:
                continue
            card = find_source(game_state, meta)
            name = str(card.get("name") or "")
            if (
                name
                and name in step.casts
                and not unsafe_play_reason(game_state, card, "ActionType_Cast", meta)
            ):
                matching.append((opt, name))
        if not matching:
            return ""
        opt, name = matching[0]
        summary = best.summary(90)
        return (
            f"The board math finds immediate lethal this turn by casting {name} ({opt.option_id}) "
            f"({summary}). Cast {name} to win now instead of passing."
        )

    def _sneak_gap_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        option_id: str,
        _reasoning: str,
        source: Any,
        tags: dict,
    ) -> str:
        """A non-lethal Sneak the line search rates ``LINE_GUARD_MARGIN`` or more below its best line
        (ledger #187, match 9a6ea9be T8: 4 of their 27 for {W}, "[LINE: -13 vs best ...]", taken at low
        effort; Leonardo died to removal and each later cast cost {2} more). The opposite of #179's
        hold, which casts a Sneak far better than the normal cast without asking."""
        from arenamcp import sneak
        from arenamcp.line_guard import LINE_GUARD_MARGIN

        tag = str(tags.get(option_id) or "")
        gap, why = sneak.sneak_gap(decision, game_state, option_id, tag, LINE_GUARD_MARGIN)
        if not gap:
            return ""
        best = getattr(source, "best", None)
        summary = best.summary(90) if best is not None else "the best line"
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["sneak_gap"] = {"chosen": option_id, "gap": gap, "why": why}
        logger.info("sneak_gap: %s; %s below the best line (%s)", why, gap, summary)
        return (
            f"{why}, and the line search rates it {gap} below its best line ({summary}). Pass unless "
            "you can name what Sneaking now gains that the search misses: Leonardo comes in for this "
            "attack, the returned creature is recast, and each later cast of a commander costs {2} more."
        )

    _LEAVES_AT_END_RE = re.compile(
        r"at the beginning of (?:your|the next) end step,? (?:return (?:this creature|it|~)[^.]*hand"
        r"|sacrifice (?:this creature|it|~)|exile (?:this creature|it|~))"
        r"|at end of turn,? (?:sacrifice|exile|return)",
        re.IGNORECASE,
    )

    def _attack_only_cast_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        option_id: str,
        reasoning: str,
        _source: Any,
        _tags: dict,
    ) -> str:
        """A pre-combat haste creature that leaves at end step, whose attack the losing-attack guard holds (#37).

        2026-10-19 10:03:10 and 10:04:21 (match 6175f002 T8, T10): Fleeting
        Effigy was cast "before combat" for an attack; the losing-attack guard
        then held it (Guiding Hydra 3/2, then Momo 5/5 would block and kill it)
        and it went back to hand at end step: the mana bought nothing. The
        guard (``combat_strategy.losing_attackers``) runs on the board with the
        creature added, untapped and hasty, before it is cast.
        """
        from arenamcp.decision_memory import _TURN_STEPS, turn_window
        from arenamcp.rules_engine import card_has_haste

        if turn_window(game_state) != _TURN_STEPS.index("main1"):
            return ""
        option = decision.find(option_id)
        meta = (option.meta if option is not None else None) or {}
        if meta.get("actionType") != "ActionType_Cast":
            return ""
        card = find_source(game_state, meta)
        types = (
            f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or [])}".lower()
        )
        if not card or "creature" not in types or not card_has_haste(card):
            return ""
        if not self._LEAVES_AT_END_RE.search(str(card.get("oracle_text") or "")):
            return ""
        local = _local_seat(game_state)
        iid = _as_int(card.get("instance_id"))
        if local is None or not iid or not isinstance(card.get("power"), int):
            return ""
        turn = _as_int((game_state.get("turn") or {}).get("turn_number"))
        body = {
            **card,
            "controller_seat_id": local,
            "owner_seat_id": card.get("owner_seat_id") or local,
            "is_tapped": False,
            "turn_entered_battlefield": turn,
            "summoning_sickness": False,
        }
        board = {
            **game_state,
            "battlefield": [*(game_state.get("battlefield") or []), body],
            "hand": [c for c in game_state.get("hand") or [] if _as_int(c.get("instance_id")) != iid],
        }
        from arenamcp.combat_strategy import losing_attackers

        losing = losing_attackers(board, [iid], strategy_text=reasoning)
        if iid not in losing:
            return ""
        name = str(card.get("name") or option.label)
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["attack_only"] = {"chosen": option_id, "card": name, "why": losing[iid]}
        return (
            f"{name} only matters if it attacks this turn (it leaves at end step), but it would not attack: "
            f"{losing[iid]}. The losing-attack guard holds that attack, so casting it now buys nothing."
        )

    def _wasted_flashback_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        option_id: str,
        reasoning: str,
        _source: Any,
        _tags: dict,
    ) -> str:
        """A cast whose 'until end of turn' graveyard flashback trigger has no payable target this turn
        (2026-10-21 T9: Snapcaster Mage cast with our last 2 mana targeting Cryptic Command {1}{U}{U}{U}
        in the graveyard; the flashback expired at end of turn with 0 mana left)."""
        option = decision.find(option_id)
        meta = (option.meta if option is not None else None) or {}
        if meta.get("actionType") != "ActionType_Cast" or option.payable is False:
            return ""
        if _lethal_this_turn(game_state) is True:
            return ""
        card = find_source(game_state, meta)
        info = unpayable_graveyard_flashback(game_state, card, meta)
        if info is None:
            return ""
        lower = str(reasoning or "").lower()
        mentions_gy = (
            "flashback" in lower
            or "graveyard" in lower
            or any(t_name.lower() in lower for t_name, _c, _m in info.get("targets") or () if t_name)
        )
        has_flash = "flash" in re.sub(r"\([^()]*\)", "", str(card.get("oracle_text") or "")).lower()
        if not mentions_gy and not has_flash:
            return ""
        name = info["card_name"]
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["wasted_flashback"] = {"chosen": option_id, "card": name, "reason": info["reason"]}
        if info["reason"] == "empty_graveyard":
            return (
                f"{name}'s flashback trigger has no {info['kind']} card in your graveyard to target. "
                f"Hold {name} unless you need the body right now for a concrete board reason."
            )
        targets_desc = ", ".join(f"{n} ({c})" if c else n for n, c, _cmc in info["targets"][:3])
        return (
            f"{name} grants flashback only until end of turn, and casting it now leaves {info['mana_after']} "
            f"mana — not enough to cast {targets_desc} this turn (the flashback expires at end of turn and "
            f"does not carry over to future turns). Hold {name} until you have mana to cast both in the same "
            "turn, unless you need the body right now without any flashback."
        )

    def _apply_role_guard(self, decision: Any, game_state: dict[str, Any], chosen: list[str]) -> list[str]:
        """Behind on board: replace a card-draw/rock/cycling pick with a survival play.

        Deterministic and narrow (see :func:`arenamcp.board_assessment.role_guard`):
        only in survival mode, never with lethal on board, never over a land,
        creature, removal, counter or pass, and only when the alternative lowers
        the projected life loss over the next two opponent attacks. When it
        keeps the pick, the line guard (:meth:`_apply_line_guard`) looks next.
        """
        try:
            from arenamcp.board_assessment import assess, role_guard

            assessment = assess(game_state)
            verdict = role_guard(assessment, decision, chosen[0], game_state)
        except Exception as error:
            logger.debug("role guard skipped: %s", error)
            return chosen
        if verdict is None or verdict.option_id == chosen[0]:
            return self._apply_line_guard(decision, game_state, chosen, assessment)
        replaced = decision.find(chosen[0])
        logger.warning(
            "%s [model chose %s: %s]",
            verdict.reason,
            replaced.label if replaced else chosen[0],
            (self._last_decision_reasoning or "")[:160],
        )
        self._last_decision_reasoning = verdict.summary or verdict.reason.removeprefix("Role guard: ")
        self._last_decision_option_ids = [verdict.option_id]
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["role_guard"] = {"replaced": chosen[0], "with": verdict.option_id, "reason": verdict.reason}
        return [verdict.option_id]

    def _apply_landfall_order(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> list[str]:
        """The model picked the land drop: cast this turn's planned landfall permanent first.

        See :mod:`arenamcp.landfall_order` (2026-10-12 T11: Ba Sing Se, then
        Evolution Sage, lost the proliferate and its Terrasymbiosis draw).
        """
        try:
            plan_block = self._grounded_plan_block(game_state, with_lines=False)
        except Exception as error:  # the model's reasoning still names its intent
            logger.debug("landfall order: no plan block: %s", error)
            plan_block = ""
        try:
            from arenamcp.landfall_order import landfall_first

            verdict = landfall_first(
                decision,
                game_state,
                chosen[0],
                reasoning=self._last_decision_reasoning or "",
                plan_block=plan_block,
            )
        except Exception as error:  # the guard never blocks the normal path
            logger.debug("landfall order skipped: %s", error)
            return chosen
        if verdict is None:
            return chosen
        logger.warning(
            "Landfall order: %s [model chose %s: %s]",
            verdict.reason,
            verdict.land_name,
            (self._last_decision_reasoning or "")[:160],
        )
        self._last_decision_reasoning = verdict.reason
        self._last_decision_option_ids = [verdict.option_id]
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["landfall_order"] = {
                "replaced": chosen[0],
                "with": verdict.option_id,
                "reason": verdict.reason,
            }
        return [verdict.option_id]

    def _apply_colored_land_over_colorless(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> list[str]:
        """Play a colored land or basic fetchland before a colorless utility land early when missing colors."""
        try:
            from arenamcp.landfall_order import colored_land_over_colorless

            verdict = colored_land_over_colorless(decision, game_state, chosen[0])
        except Exception as error:
            logger.debug("colored land guard skipped: %s", error)
            return chosen
        if verdict is None:
            return chosen
        logger.warning(
            "Colored land order: %s [model chose %s: %s]",
            verdict.reason,
            verdict.picked_land,
            (getattr(self, "_last_decision_reasoning", "") or "")[:160],
        )
        self._last_decision_reasoning = verdict.reason
        self._last_decision_option_ids = [verdict.option_id]
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["colored_land_guard"] = {
                "replaced": chosen[0],
                "with": verdict.option_id,
                "reason": verdict.reason,
            }
        return [verdict.option_id]

    def _apply_fetch_for_missing_color(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> list[str]:
        """Crack a free basic-land fetchland instead of passing with 0 sources of a needed color."""
        try:
            from arenamcp.landfall_order import fetch_for_missing_color

            verdict = fetch_for_missing_color(decision, game_state, chosen[0])
        except Exception as error:
            logger.debug("fetchland guard skipped: %s", error)
            return chosen
        if verdict is None:
            return chosen
        logger.warning(
            "Fetchland guard: %s [model chose pass: %s]",
            verdict.reason,
            (getattr(self, "_last_decision_reasoning", "") or "")[:160],
        )
        self._last_decision_reasoning = verdict.reason
        self._last_decision_option_ids = [verdict.option_id]
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["fetchland_guard"] = {
                "replaced": chosen[0],
                "with": verdict.option_id,
                "reason": verdict.reason,
            }
        return [verdict.option_id]

    def _apply_fetch_for_landfall_combat(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> list[str]:
        """Crack a free basic-land fetchland before combat damage to pump/double a Landfall attacker."""
        try:
            from arenamcp.landfall_order import fetch_for_landfall_combat

            verdict = fetch_for_landfall_combat(decision, game_state, chosen[0])
        except Exception as error:
            logger.debug("landfall fetch guard skipped: %s", error)
            return chosen
        if verdict is None:
            return chosen
        logger.warning(
            "Landfall fetch guard: %s [model chose pass: %s]",
            verdict.reason,
            (getattr(self, "_last_decision_reasoning", "") or "")[:160],
        )
        self._last_decision_reasoning = verdict.reason
        self._last_decision_option_ids = [verdict.option_id]
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["landfall_fetch_guard"] = {
                "replaced": chosen[0],
                "with": verdict.option_id,
                "reason": verdict.reason,
            }
        return [verdict.option_id]

    def _apply_land_before_cast_order(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> list[str]:
        """Play a unique plain untapped land before a cast when opponent holds open mana."""
        land_drop_first = getattr(self, "_land_drop_first", True)
        if not land_drop_first or self._has_deck_rule("development", "mana"):
            return chosen
        try:
            from arenamcp.landfall_order import land_before_cast_order

            verdict = land_before_cast_order(
                decision,
                game_state,
                chosen[0],
                land_drop_first=land_drop_first,
            )
        except Exception as error:  # the guard never blocks the normal path
            logger.debug("land before cast order skipped: %s", error)
            return chosen
        if verdict is None:
            return chosen
        logger.warning(
            "Land before cast order: %s [model chose %s: %s]",
            verdict.reason,
            verdict.cast_name,
            (getattr(self, "_last_decision_reasoning", "") or "")[:160],
        )
        self._last_decision_reasoning = verdict.reason
        self._last_decision_option_ids = [verdict.option_id]
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["land_before_cast"] = {
                "replaced": chosen[0],
                "with": verdict.option_id,
                "reason": verdict.reason,
            }
        return [verdict.option_id]

    def _apply_line_guard(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str], assessment: Any
    ) -> list[str]:
        """The searched lines show the pick strictly worse than the best line: log it, or replace it.

        See :func:`arenamcp.line_guard.line_guard`: never with lethal on board,
        inside a winning line, on a pass, on their turn, with a stack, with an
        unknown-P/T creature, on a cast whose effect the search does not model
        (``line_guard.unmodelled_cast``; the decision trace's 'lines' entry
        names those casts) or without a usable search. Shadow by default
        (ARENAMCP_LINE_GUARD): the replacement is only logged and traced;
        'on' replaces the pick the way the role guard does.
        """
        result = getattr(assessment, "line_search", None)
        if assessment is None or result is None:
            return chosen  # no search, or ARENAMCP_LINE_SEARCH=0
        try:
            from arenamcp import line_guard

            verdict = line_guard.line_guard(
                result,
                decision,
                chosen[0],
                game_state,
                survival_mode=assessment.survival_mode,
                lethal_now=assessment.lethal_now,
                our_turn=assessment.our_turn,
                unknown_bodies=[u for u in assessment.unknowns if "unknown power/toughness" in u],
            )
        except Exception as error:
            logger.debug("line guard skipped: %s", error)
            return chosen
        payable = {option.option_id for option in decision.options if option.payable is not False}
        if verdict is None or verdict.option_id == chosen[0] or verdict.option_id not in payable:
            return chosen
        return self._guard_outcome(decision, chosen, verdict, applies=verdict.applies)

    def _apply_mode_guard(self, decision: Any, game_state: dict[str, Any], chosen: list[str]) -> list[str]:
        """A 'choose one' mode that dies sooner than another mode: log it, or replace it.

        See :func:`arenamcp.line_guard.mode_guard` (2026-10-06 G1 T14: Archive
        Arbiter's destroy mode at 4 life instead of gaining 4). Shadow by
        default (ARENAMCP_MODE_GUARD); 'on' applies only a non-contingent
        verdict that ``selection_is_valid`` accepts. Never with lethal on board
        (or when the board can't be assessed); ARENAMCP_LINE_SEARCH=0 turns it
        off. CastingTimeOptions only: Search choices are never changed.
        """
        if decision.request_type != "CastingTimeOptions":
            return chosen
        try:
            from arenamcp import line_guard
            from arenamcp.board_assessment import _line_search_enabled, assess

            if line_guard.guard_mode("mode") == "off" or not _line_search_enabled():
                return chosen
            if not any((option.meta or {}).get("choiceKind") == "modal" for option in decision.options):
                return chosen
            assessment = assess(game_state)
            if assessment is None:
                return chosen  # lethal unknown: never steer
            verdict = line_guard.mode_guard(
                None, decision, chosen, game_state, lethal_now=assessment.lethal_now
            )
            if verdict is None or verdict.option_id in chosen:
                return chosen
            # Review 2026-10-07: an unmodelled ('other') mode is worth 0 to the search,
            # so a verdict for or against it is contingent too: the chosen 'create a
            # 4/4 token' mode was replaced by 'gain 3 life', which died two turns sooner.
            comparison = line_guard.mode_comparison(game_state, decision)
            notes = [
                f"'{_option_text(decision, option_id)}' ({role}) not modelled"
                for option_id, role in ((chosen[0], "chosen"), (verdict.option_id, "replacement"))
                if comparison is not None and comparison.modes.get(option_id) == "other"
            ]
            if notes:
                verdict.contingent = [*verdict.contingent, *notes]
                verdict.reason += f" [contingent: {'; '.join(notes)}]"
        except Exception as error:
            logger.debug("mode guard skipped: %s", error)
            return chosen
        applies = bool(
            verdict.applies and not verdict.contingent and decision.selection_is_valid([verdict.option_id])
        )
        return self._guard_outcome(decision, chosen, verdict, applies=applies)

    def _correct_mode_kill_claim(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> list[str]:
        """A mode pick whose reasoning claims a kill only another mode makes: take that mode.

        Ledger #142 (2026-10-19 match 970d9b41 T12, 13:33:55): Iroh's
        Demonstration, "Mode 1 kills Ravenhill Flock, the only blocker ...;
        mode 2's 4 damage is wasted on a 1-toughness bird". The Flock was a
        1/2: the 1 damage to each creature killed nothing, mode 2 (tagged
        'LINE best') would have, and the Flock dealt 23 of the 29 damage we
        took. A correctness check, not a judgment guard, so it is always on
        (no env switch, no line search needed): see
        :func:`arenamcp.mode_claims.mode_kill_check`. Without another mode that
        kills every claimed creature, or when the pick sweeps away something
        that mode would not, the pick stands and only its words are corrected
        (as ledger #86 does for casts). The model's own words stay in the trace.
        """
        if decision.request_type != "CastingTimeOptions" or len(chosen) != 1:
            return chosen
        try:
            from arenamcp.mode_claims import mode_kill_check
            from arenamcp.play_safety import strip_kill_claims

            check = mode_kill_check(game_state, decision, chosen, self._last_decision_reasoning)
        except Exception as error:  # a check never blocks a decision
            logger.debug("mode kill claim check skipped: %s", error)
            return chosen
        if check is None:
            return chosen
        said = self._last_decision_reasoning
        missed = ", ".join(check.missed)
        record = {**check.as_trace(), "model_reasoning": said, "applied": check.applies}
        if isinstance(getattr(self, "_last_decision_trace", None), dict):
            self._last_decision_trace["mode_kill_claim"] = record
        if not check.applies:
            extra = ", ".join(check.extra)
            why = (
                f"{check.replacement_mode} kills it, but {check.chosen_mode} also kills {extra}"
                if check.replacement
                else "no other mode kills it"
            )
            logger.warning(
                "mode pick kept: %s claims kill %s; %s [model said: %s]",
                check.chosen_mode,
                missed,
                why,
                said[:160],
            )
            victims = [
                card
                for card in game_state.get("battlefield") or []
                if isinstance(card, dict) and _as_int(card.get("instance_id")) in check.missed_ids
            ]
            kept = strip_kill_claims(said, victims)
            correction = f"Board math: {check.chosen_mode} does not kill {missed}; {why}."
            self._last_decision_reasoning = f"{kept} {correction}".strip()
            return chosen
        logger.warning(
            "mode pick corrected: %s claims kill %s; %s kills it [model said: %s]",
            check.chosen_mode,
            missed,
            check.replacement_mode,
            said[:160],
        )
        replacement = check.replacement_mode[:1].upper() + check.replacement_mode[1:]
        claimed = ", ".join(check.claimed)
        self._last_decision_reasoning = f"{replacement} kills {claimed}; {check.chosen_mode} does not."
        self._last_decision_option_ids = [check.replacement]
        return [check.replacement]

    def _guard_outcome(self, decision: Any, chosen: list[str], verdict: Any, *, applies: bool) -> list[str]:
        """Trace and log a line/mode guard verdict; replace the pick only when it applies."""
        kind = "Mode guard" if verdict.kind == "mode" else "Line guard"
        old, new = _option_text(decision, chosen[0]), _option_text(decision, verdict.option_id)
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace[f"{verdict.kind}_guard"] = {**verdict.as_trace(), "applied": applies}
        if not applies:
            setting = "shadow"
            if verdict.setting == "on":
                setting = "on, contingent: not applied" if verdict.contingent else "on, not applied"
            logger.info(
                "%s (%s): would replace %s with %s — %s",
                kind,
                setting,
                old,
                new,
                verdict.reason.removeprefix(f"{kind}: "),
            )
            return chosen
        logger.warning(
            "%s [model chose %s: %s]", verdict.reason, old, (self._last_decision_reasoning or "")[:160]
        )
        self._last_decision_reasoning = verdict.summary or verdict.reason.removeprefix(f"{kind}: ")
        self._last_decision_option_ids = [verdict.option_id]
        return [verdict.option_id]

    @staticmethod
    def _line_prompt_context(decision: Any, state: dict[str, Any]) -> tuple[Any, str, dict[str, str]]:
        """What the per-decision prompt shows from the line search: (tag source, line, unmodelled).

        ActionsAvailable on our turn: the board's line search, its 'LINES'
        summary, and the casts whose effect the search drops (option id ->
        "card (why)", see :func:`_unmodelled_options`), which the LINES line
        names. A modal CastingTimeOptions menu: the per-mode
        comparison (shared with the mode guard) and its 'MODES' line.
        Otherwise, with ARENAMCP_LINE_SEARCH=0, or on any error: (None, '', {}).
        """
        try:
            from arenamcp import line_guard

            if decision.request_type == "ActionsAvailable":
                from arenamcp.board_assessment import assess
                from arenamcp.offered_casts import bind_offered_casts

                decision, state = bind_offered_casts(decision, state)
                assessment = assess(state)
                result = getattr(assessment, "line_search", None)
                if assessment is None or result is None or not assessment.our_turn:
                    return None, "", {}
                text = line_guard.lines_summary(
                    result, unmodelled=assessment.unmodelled, pending=assessment.pending
                )
                unmodelled = _unmodelled_options(result, decision, state)
                if text and unmodelled:
                    # The 'best' line is the best of what the search can value. The note comes on
                    # top of the full line: this is the prompt's only LINES copy, alternatives kept.
                    note = " | not modelled, judge these yourself: " + "; ".join(unmodelled.values())
                    text += note if len(note) <= 110 else note[:109] + "…"
                return result, text, unmodelled
            if decision.request_type == "CastingTimeOptions":
                comparison = line_guard.mode_comparison(state, decision)
                return comparison, _modes_line(comparison, decision), {}
        except Exception as error:  # the strategic layer never blocks a decision
            logger.debug("line prompt context skipped: %s", error)
        return None, "", {}

    @staticmethod
    def _line_tag(source: Any, option: Any, state: dict[str, Any], unmodelled: dict[str, str]) -> str:
        """One option's '[LINE ...]' tag (at most 60 characters), or '' on any error.

        A cast the search can't value is tagged as such instead of with its
        undervalued line, and no option is called 'best' while one is (or,
        on a modal menu, while any mode is unmodelled).
        """
        try:
            from arenamcp.line_guard import option_note
            from arenamcp.line_search import ModeComparison

            if option.option_id in unmodelled:
                return "[LINE: effect not modelled]"
            tag = option_note(source, option, state)
            uncertain = bool(unmodelled) or (
                isinstance(source, ModeComparison) and "other" in source.modes.values()
            )
            return tag.replace("[LINE best: ", "[LINE: ", 1) if uncertain else tag
        except Exception as error:  # the strategic layer never blocks a decision
            logger.debug("line tag skipped: %s", error)
            return ""

    def _mulligans_taken(self, game_state: dict[str, Any]) -> int | None:
        """Mulligans already taken this game: the GRE count, else the ones we submitted.

        The macOS bridge snapshot carries the player's MulliganCount; the log
        state does not, so fall back to what this planner chose this game.
        """
        from arenamcp.mulligan_policy import mulligans_from_state

        known = mulligans_from_state(game_state)
        if known is not None:
            return known
        track = getattr(self, "_mulligan_track", None)
        if track and track[0] == (game_state.get("match_id") or ""):
            return track[1]
        return None

    def _note_mulligan(self, game_state: dict[str, Any], option: str, taken: int | None) -> None:
        match = game_state.get("match_id") or ""
        self._mulligan_track = (match, (taken or 0) + 1) if option == "mull:mull" else (match, 0)

    def _plan_mulligan(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """Keep or mulligan: a deterministic policy for clear hands, else the LLM.

        2026-10-06 (match 3da54de9) both games started on five cards: the LLM,
        with no mulligan policy, count, or per-card costs, mulliganed two
        clear six-card keeps. See arenamcp.mulligan_policy.
        """
        from arenamcp import mulligan_policy

        # Windows f4741c8e: the live mulligan request arrived before the hand.
        # Asking the model on an empty snapshot made it redraw unseen cards
        # based only on the cached deck plan. London always presents seven;
        # yield until the hand update retriggers this same request.
        hand = game_state.get("hand") or []
        if len(hand) != 7 or any(not isinstance(card, dict) for card in hand):
            logger.info("Mulligan: waiting for the complete seven-card hand")
            self._last_decision_option_ids = []
            self._last_decision_reasoning = "Waiting for the complete opening hand."
            self._last_decision_trace = {"policy": "mulligan_wait_for_hand", "validated_ids": []}
            return []

        taken = self._mulligans_taken(game_state)
        state = {**game_state, "_mulligans_taken": taken} if taken is not None else game_state
        situation = mulligan_policy.situation(state)
        verdict = mulligan_policy.mulligan_verdict(situation)
        if verdict is not None:
            choice, reason = verdict
            option = "mull:keep" if choice == "keep" else "mull:mull"
            self._last_decision_option_ids = [option]
            self._last_decision_reasoning = reason[:1].upper() + reason[1:] + "."
            self._last_decision_trace = {
                "policy": "mulligan_guard",
                "mulligans_taken": taken,
                "validated_ids": [option],
                "reasoning": reason,
            }
            logger.warning(
                "Mulligan guard: %s (mulligans taken: %s): %s — deterministic policy, LLM not consulted",
                choice.upper(),
                "unknown" if taken is None else taken,
                reason,
            )
            self._note_mulligan(game_state, option, taken)
            return [option]
        chosen: list[str] = []
        try:
            answer = self._llm_decision_options(decision, state)
            chosen = [c for c in answer if c in decision.option_ids()][:1]
        except Exception as error:
            self.last_llm_failure = "unavailable" if is_llm_unavailable_error(error) else "bad_answer"
            logger.info("mulligan LLM path failed: %s", error)
        if not chosen:
            fb_choice, fb_reason = mulligan_policy.mulligan_fallback_choice(situation)
            fb_option = "mull:mull" if fb_choice == "mulligan" else "mull:keep"
            if fb_option in decision.option_ids():
                chosen = [fb_option]
                self._last_decision_option_ids = chosen
                self._last_decision_reasoning = fb_reason[:1].upper() + fb_reason[1:] + "."
                self._last_decision_trace = {
                    "policy": "mulligan_fallback",
                    "mulligans_taken": taken,
                    "validated_ids": chosen,
                    "reasoning": fb_reason,
                }
            else:
                chosen = self.deterministic_option_pick(decision)
        self._note_mulligan(game_state, chosen[0], taken)
        return chosen

    def _plan_mulligan_bottom(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """London-mulligan bottoming: the LLM's pick unless it is clearly worse than the land/curve pick.

        Clearly worse: a score more than 1.0 below the suggestion's, fewer
        than two kept lands (when there were two), or a bottomed spell that
        is strictly better than one it keeps (``mulligan_policy.dominated_bottom``;
        2026-10-19 08:47, match 7efad315: Burst Lightning bottomed, Shock kept).
        """
        from arenamcp import mulligan_policy

        ids = [int(option.meta.get("instance_id") or 0) for option in decision.options]
        count = int(decision.min_select or 0)
        if count != decision.max_select:
            return []
        offered_names = {o.meta.get("instance_id"): o.meta.get("card_name") for o in decision.options}
        protected = mulligan_policy.laelia_bottom_choice(game_state, ids, count, offered_names)
        if protected:
            chosen_ids = [f"grp:{iid}" for iid in protected]
            self._last_decision_option_ids = chosen_ids
            self._last_decision_reasoning = "Bottom spare Mountains to keep the exile enabler for Laelia."
            self._last_decision_trace = {"policy": "mulligan_bottom", "validated_ids": chosen_ids}
            logger.info("Laelia mulligan bottom: %s (%s)", self._last_decision_reasoning, chosen_ids)
            return chosen_ids
        suggested = mulligan_policy.bottom_choice(game_state, ids, count)
        if not suggested:
            return []
        suggested_ids = [f"grp:{identity}" for identity in suggested]
        chosen: list[str] = []
        try:
            answer = self._llm_decision_options(decision, game_state)
            chosen = list(dict.fromkeys(c for c in answer if c in decision.option_ids()))
        except Exception as error:
            logger.info("mulligan bottom LLM path failed: %s", error)
        if len(chosen) == count:
            picked = [int(c[4:]) for c in chosen]
            score = mulligan_policy.kept_score(game_state, ids, picked)
            best = mulligan_policy.kept_score(game_state, ids, suggested)
            lands = mulligan_policy.kept_land_count(game_state, ids, picked)
            total = mulligan_policy.kept_land_count(game_state, ids, [])
            needed = min(total, 2)
            dominated = mulligan_policy.dominated_bottom(game_state, ids, picked)
            if (
                score is not None
                and best is not None
                and best - score <= 1.0
                and lands >= needed
                and dominated is None
            ):
                return chosen
            logger.warning(
                "Mulligan bottom guard: model bottomed %s (keeps %d land(s), score %.1f%s); bottoming %s "
                "instead (score %.1f)",
                mulligan_policy.card_names(game_state, picked),
                lands,
                score if score is not None else float("nan"),
                f"; {dominated[0]} is strictly better than the kept {dominated[1]}" if dominated else "",
                mulligan_policy.card_names(game_state, suggested),
                best if best is not None else float("nan"),
            )
        reason = (
            f"Bottom {mulligan_policy.card_names(game_state, suggested)}: keep lands toward two or three, "
            "the cheapest castable plays, and instant-speed removal before burn that only hits players."
        )
        self._last_decision_option_ids = suggested_ids
        self._last_decision_reasoning = reason
        self._last_decision_trace = {"policy": "mulligan_bottom", "validated_ids": suggested_ids}
        return suggested_ids

    def get_decision_reasoning(self, option_ids: list[str]) -> str:
        """Return the model's reason only for the options it actually selected."""
        if option_ids == getattr(self, "_last_decision_option_ids", None):
            return getattr(self, "_last_decision_reasoning", "")
        return ""

    def _decision_source_is_harmful(self, decision: Any, game_state: dict[str, Any]) -> bool | None:
        return target_effect_is_harmful(self._decision_source_oracle(decision, game_state))

    def _decision_source_oracle(self, decision: Any, game_state: dict[str, Any]) -> str:
        """Classify the targeting decision's source spell as harmful.

        Source resolution: decision source_label matched on the stack/hand/command,
        else top of stack. Unknown or mixed effects return None, not beneficial.
        """
        stack = game_state.get("stack", []) or []
        source_label = str(getattr(decision, "source_label", "") or "").strip().lower()
        picked_entry = None
        # The request's own source instance is exact. Name/top-of-stack
        # guesses break when triggers share the stack: Seam Rip's exile
        # trigger was classified from Optimistic Scavenger's +1/+1 trigger
        # sitting on top, declining the correct enemy target (2026-09-24).
        source_id = self._decision_source_instance(game_state)
        if source_id:
            for zone in ("stack", "battlefield", "command"):
                picked_entry = next(
                    (
                        entry
                        for entry in game_state.get(zone, []) or []
                        if isinstance(entry, dict) and _as_int(entry.get("instance_id")) == source_id
                    ),
                    None,
                )
                if picked_entry is not None:
                    break
        if picked_entry is None and source_label and not source_id:
            for zone in ("stack", "hand", "command", "battlefield"):
                for entry in game_state.get(zone, []) or []:
                    if str(entry.get("name") or "").strip().lower() == source_label:
                        picked_entry = entry
                        break
                if picked_entry is not None:
                    break
        if picked_entry is None and stack and not source_id:
            from arenamcp.stack_order import stack_top

            picked_entry = stack_top(game_state)
        context = game_state.get("decision_context") or {}
        context_source = _as_int(context.get("source_id") or context.get("sourceId"))
        context_matches = not source_id or source_id == context_source
        parent_id = _as_int((picked_entry or {}).get("parent_instance_id"))
        parent = self._target_objects(game_state).get(parent_id, {})
        oracle = str(
            (
                (context.get("source_oracle_text") or context.get("source_card_oracle_text"))
                if context_matches
                else ""
            )
            or (picked_entry or {}).get("oracle_text")
            or parent.get("oracle_text")
            or ""
        )
        parent_oracle = str(
            (context.get("source_card_oracle_text") if context_matches else "")
            or parent.get("oracle_text")
            or ((picked_entry or {}).get("source_card") or {}).get("oracle_text")
            or ""
        )
        # The request names the ability doing the targeting: for a modal
        # spell that is the chosen mode. 2026-10-06 18:56 (bug_20261006_185803):
        # Stingerquill Charm's mode 1 "deals 3 damage to any target" was read
        # with its deathtouch mode as one text, and the 3 damage went to our own
        # Yuriko. The whole card text stays the answer when the targeting
        # ability is unknown or says nothing either way ("Enchant creature").
        modes = "\n".join(
            text
            for text in (
                _ability_rules_text(aid) for aid in self._targeting_ability_ids(game_state, context_matches)
            )
            if text
        )
        if modes and target_effect_has_polarity(source_effect_text(modes, parent_oracle)):
            return source_effect_text(modes, parent_oracle).lower()
        aura = enchant_effect_text(modes, oracle or parent_oracle) if modes else ""
        if aura and target_effect_has_polarity(aura):
            return aura.lower()
        return source_effect_text(oracle, parent_oracle).lower()

    @staticmethod
    def _targeting_ability_ids(game_state: dict[str, Any], context_matches: bool) -> list[int]:
        """targetingAbilityGrpId of each target slot, from the bridge payload and this request's log context."""
        payload = game_state.get("_bridge_request_payload") or {}
        sources = [payload.get("targetSelections"), payload.get("target_selections")]
        if context_matches:
            context = game_state.get("decision_context") or {}
            sources += [(context.get("raw") or {}).get("targets"), context.get("targets")]
        ids: list[int] = []
        for selections in sources:
            for selection in selections if isinstance(selections, list) else []:
                ability_id = (
                    _as_int(selection.get("targetingAbilityGrpId")) if isinstance(selection, dict) else 0
                )
                if ability_id and ability_id not in ids:
                    ids.append(ability_id)
        return ids

    @staticmethod
    def _decision_source_instance(game_state: dict[str, Any]) -> int:
        """Instance id of the pending request's source (bridge payload or log context)."""
        for container in (game_state.get("_bridge_request_payload"), game_state.get("decision_context")):
            if isinstance(container, dict):
                value = _as_int(container.get("sourceId") or container.get("source_id"))
                if value:
                    return value
        return 0

    def _battlefield_controllers(
        self, game_state: dict[str, Any]
    ) -> tuple[int | None, dict[int, int | None]]:
        """(local_seat, {instance_id: controller_seat}) for target labeling."""
        local_seat = game_state.get("local_seat_id")
        if local_seat is None:
            for p in game_state.get("players", []) or []:
                if p.get("is_local"):
                    local_seat = p.get("seat_id")
                    break
        zones = game_state.get("zones") or {}
        controllers: dict[int, int | None] = {}
        for zone in ("battlefield", "stack", "graveyard", "exile", "command", "hand"):
            cards = game_state.get(zone, zones.get(zone, [])) or []
            public_control_only = zone in ("battlefield", "stack")
            for c in cards:
                if not isinstance(c, dict):
                    continue
                iid = _as_int(c.get("instance_id"))
                if not iid or iid in controllers:
                    continue
                # Ownership does not establish current control of a stolen
                # permanent on the battlefield or spell on the stack. Unknown
                # control must remain unknown there; graveyard/exile/command/hand
                # cards have an owner seat rather than a battlefield controller.
                ctrl = _as_int(c.get("controller_seat_id")) or None
                if ctrl is None and not public_control_only:
                    ctrl = _as_int(c.get("owner_seat_id")) or None
                controllers[iid] = ctrl
        for player in game_state.get("players", []) or []:
            seat = _as_int(player.get("seat_id"))
            if seat:
                controllers[seat] = seat
        return local_seat, controllers

    def _target_highlights(self, decision: Any, game_state: dict[str, Any]) -> dict[int, str]:
        """Arena's good/bad verdict per candidate ({instance_id: "Hot"|"Cold"|...}).

        From the bridge's candidates when it reports them, else (log-first)
        from Player.log's SelectTargetsReq for this same request: the same
        source and the same selectable candidates. Empty when neither is known.
        """
        candidates = {
            int(o.option_id[4:])
            for o in decision.options
            if str(o.option_id).startswith("tgt:") and str(o.option_id)[4:].isdigit()
        }
        hints = {
            int(o.option_id[4:]): target_highlight(o.meta.get("highlight"))
            for o in decision.options
            if str(o.option_id).startswith("tgt:") and str(o.option_id)[4:].isdigit()
        }
        hints = {iid: hint for iid, hint in hints.items() if hint}
        if hints:
            return hints
        context = game_state.get("decision_context") or {}
        if context.get("type") not in (None, "target_selection"):
            return {}
        payload = game_state.get("_bridge_request_payload") or {}
        bridge_source = _as_int(payload.get("sourceId") or payload.get("source_id"))
        log_source = _as_int(context.get("source_id"))
        if bridge_source and log_source and bridge_source != log_source:
            return {}
        selections = context.get("targets") or (context.get("raw") or {}).get("targets") or []
        selectable: set[int] = set()
        for selection in selections if isinstance(selections, list) else []:
            for target in (selection or {}).get("targets") or []:
                if not isinstance(target, dict):
                    continue
                if target.get("legalAction", "SelectAction_Select") not in (
                    "SelectAction_Select",
                    "Select",
                    1,
                ):
                    continue
                iid = _as_int(target.get("targetInstanceId"))
                if not iid:
                    continue
                selectable.add(iid)
                hint = target_highlight(target.get("highlight"))
                if hint:
                    hints[iid] = hint
        return hints if selectable == candidates else {}

    @staticmethod
    def _slot_candidates(decision: Any, instance_id: int) -> list[int]:
        """The candidates of the target slot offering ``instance_id`` (all targets without slots)."""
        for slot in getattr(decision, "slots", ()) or ():
            if instance_id in slot.candidate_ids:
                return list(slot.candidate_ids)
        return [
            int(o.option_id[4:])
            for o in decision.options
            if str(o.option_id).startswith("tgt:") and str(o.option_id)[4:].isdigit()
        ]

    @staticmethod
    def _target_objects(game_state: dict[str, Any]) -> dict[int, dict]:
        objects = {}
        zones = game_state.get("zones") or {}
        for zone in ("battlefield", "stack", "graveyard", "exile", "command", "hand"):
            cards = game_state.get(zone, zones.get(zone, [])) or []
            for card in cards:
                if isinstance(card, dict) and (iid := _as_int(card.get("instance_id"))):
                    objects.setdefault(iid, card)
        return objects

    def get_last_decision_trace(self) -> dict:
        """Bounded targeting facts, not a full prompt or backend configuration."""
        return dict(getattr(self, "_last_decision_trace", {}))

    # How long a chosen X answers the same spell's later target request.
    _CHOSEN_X_TTL_S = 60.0
    _EXPLICIT_X_VALUE_RE = re.compile(r"(?<![<>=!])\bX\s*=\s*(\d+)\b", re.IGNORECASE)

    _POST_X_DISMISSAL_RE = re.compile(
        r"^\s*(?:is|are)\s+(?:not\s+(?:payable|affordable|offered|available)|"
        r"unpayable|unaffordable|impossible)\b"
        r"|^\s*(?:isn't|aren't)\s+(?:payable|affordable|offered|available)\b"
        r"|^\s*(?:can(?:not|'t))\s+be\s+paid\b",
        re.IGNORECASE,
    )
    _CONTRASTIVE_X_RE = re.compile(
        r"(?:instead\s+of|rather\s+than)\s*$",
        re.IGNORECASE,
    )

    @classmethod
    def _positive_claimed_x_values(cls, reasoning: str) -> list[int]:
        """Explicit ``X=<N>`` values positively claimed in ``reasoning``."""
        if not isinstance(reasoning, str) or not reasoning.strip():
            return []
        from arenamcp.claim_language import conditional_claim, negated_claim

        low = reasoning.lower()
        values: list[int] = []
        for match in cls._EXPLICIT_X_VALUE_RE.finditer(low):
            start, end = match.span()
            clause_start = 0
            for sep in re.finditer(r"[.!?;|\n]", low[:start]):
                clause_start = sep.end()
            if (
                negated_claim(low, clause_start, end)
                or conditional_claim(low, start, end)
                or cls._CONTRASTIVE_X_RE.search(low[clause_start:start])
            ):
                continue
            after = re.split(r"[.!?;|\n]|\b(?:but|however|yet)\b", low[end:], maxsplit=1)[0]
            if cls._POST_X_DISMISSAL_RE.match(after):
                continue
            values.append(int(match.group(1)))
        return values

    @staticmethod
    def _payable_cast_max_x(game_state: dict[str, Any], card: dict[str, Any], option: Any) -> int | None:
        """Return ``affordable_x(game_state, card)`` when the board snapshot supports the base cost."""
        max_x = affordable_x(game_state, card)
        if max_x is None:
            return None
        if option is not None and getattr(option, "payable", None) is True:
            from arenamcp.rules_engine import RulesEngine

            total = exact_mana_total(game_state)
            base_cmc = RulesEngine._parse_cmc(str(card.get("mana_cost") or ""))
            if total is None or total < base_cmc:
                return None
        return max_x

    def _unpayable_x_cast_concern(
        self,
        decision: Any,
        game_state: dict[str, Any],
        chosen: list[str],
        reasoning: str,
    ) -> str:
        """Challenge an ``ActionsAvailable`` X-spell cast whose reasoning claims an unaffordable X."""
        if getattr(decision, "request_type", None) != "ActionsAvailable" or len(chosen or []) != 1:
            return ""
        from arenamcp.decisions import reasoning_choice_conflict

        if reasoning_choice_conflict(decision, chosen, reasoning):
            return ""
        option = decision.find(chosen[0])
        meta = (option.meta if option is not None else None) or {}
        action_kind = str(meta.get("actionType") or "").removeprefix("ActionType_")
        if action_kind not in SPELL_CAST_TYPES:
            return ""
        card = find_source(game_state, meta)
        if not card or "{X}" not in str(card.get("mana_cost") or "").upper():
            return ""
        max_x = self._payable_cast_max_x(game_state, card, option)
        if max_x is None:
            return ""
        claimed = [v for v in self._positive_claimed_x_values(reasoning) if v > max_x]
        if not claimed:
            return ""
        name = str(card.get("name") or option.label or "this X spell")
        cost = str(card.get("mana_cost") or "")
        extra = " At X=0, X-scaled effects produce 0." if max_x == 0 else ""
        return (
            f"Your reasoning assumes X={max(claimed)} for {name} ({cost}), "
            f"but current exact mana only pays up to X={max_x}.{extra} "
            f"Re-evaluate whether casting {name} at X={max_x} is still better than passing or another play."
        )

    @classmethod
    def _align_numeric_x_choice(
        cls,
        decision: Any,
        data: dict[str, Any],
        chosen: list[str],
        trace: dict[str, Any],
    ) -> list[str]:
        """Align a numeric X pick with the reasoning when it names one different X=<N>."""
        if getattr(decision, "request_type", None) != "CastingTimeOptions" or len(chosen) != 1:
            return chosen
        picked = decision.find(chosen[0])
        meta = (picked.meta or {}) if picked is not None else {}
        current = meta.get("numericValue")
        if meta.get("choiceKind") != "numeric_input" or type(current) is not int:
            return chosen
        reasoning = data.get("reasoning")
        if not isinstance(reasoning, str) or not reasoning.strip():
            return chosen
        mentioned = set(cls._positive_claimed_x_values(reasoning))
        if current in mentioned or len(mentioned) != 1:
            return chosen
        target_x = next(iter(mentioned))
        for option in decision.options:
            opt_meta = option.meta or {}
            if (
                opt_meta.get("choiceKind") == "numeric_input"
                and opt_meta.get("numericValue") == target_x
                and option.payable is not False
                and decision.selection_is_valid([option.option_id])
            ):
                logger.warning(
                    "CastingTimeOptions X-value mismatch: reasoning specifies X=%d, overriding %s (X=%d) -> %s",
                    target_x,
                    chosen[0],
                    current,
                    option.option_id,
                )
                trace["x_value_repaired"] = {"from": current, "to": target_x}
                return [option.option_id]
        if current == 0 and target_x > 0 and getattr(decision, "can_cancel", False):
            logger.warning(
                "CastingTimeOptions X-value mismatch: reasoning demands unaffordable X=%d while X=0 was picked; declining cast",
                target_x,
            )
            trace["x_value_declined"] = {"picked": current, "wanted": target_x}
            return [DECLINE_DECISION]
        return chosen

    def _remember_chosen_x(self, decision: Any, chosen: list[str]) -> None:
        """Keep the X picked while casting so the spell's target check can read its damage."""
        for option in decision.options:
            meta = option.meta or {}
            if (
                option.option_id in chosen
                and meta.get("choiceKind") == "numeric_input"
                and "numericValue" in meta
            ):
                self._chosen_x = (
                    _as_int(meta.get("sourceId")),
                    str(getattr(decision, "source_label", "") or "").strip().lower(),
                    int(meta["numericValue"]),
                    time.monotonic(),
                )
                return

    def _chosen_x_for(self, decision: Any, game_state: dict[str, Any]) -> int | None:
        """The X chosen for this targeting request's spell, if it was chosen just now."""
        remembered = getattr(self, "_chosen_x", None)
        if not remembered or time.monotonic() - remembered[3] > self._CHOSEN_X_TTL_S:
            return None
        source_id, source_label, value, _at = remembered
        current_id = self._decision_source_instance(game_state)
        if source_id and current_id:
            return value if source_id == current_id else None
        label = str(getattr(decision, "source_label", "") or "").strip().lower()
        return value if source_label and label == source_label else None

    def _decline_no_kill_spell(self, game_state: dict[str, Any], name: Any, effect: str) -> bool:
        """Whether a spell whose ``effect`` kills no legal opposing target is given back now.

        Declining the target cancels the whole cast. Never while the cast
        itself is the value — a prowess / "whenever you cast a noncreature
        spell" creature about to attack (2026-10-19 match 115944ce T8, #65:
        Iroh's Demonstration was given back with two Slickshot Show-Offs and a
        prowess Emberheart waiting to attack an empty board). Otherwise at most
        once per spell per turn: the cast step recasts what was declined
        (#61, the 11:13 loop), and the second time the pick stands.
        """
        from arenamcp.cast_triggers import cast_trigger_attackers

        pumped = cast_trigger_attackers(game_state)
        if pumped:
            logger.warning(
                "Keeping the pick: %s kills no legal opposing target (picked %s), but casting it "
                "pumps %s for this combat",
                effect,
                name,
                ", ".join(str(card.get("name")) for card in pumped),
            )
            return False
        turn = ((game_state.get("turn") or {}).get("turn_number")) or 0
        key = (turn, self._decision_source_instance(game_state) or str(name))
        declined = self.__dict__.setdefault("_kept_spell_declines", set())
        if key in declined:
            logger.warning(
                "Keeping the pick: %s kills no legal opposing target (picked %s), "
                "but this spell was already declined this turn",
                effect,
                name,
            )
            return False
        declined.add(key)
        logger.warning("Keeping the spell: %s kills no legal opposing target (picked %s)", effect, name)
        return True

    def _planned_follow_up_kills(
        self,
        decision: Any,
        game_state: dict[str, Any],
        card: dict[str, Any] | None,
        damage: int,
        *,
        is_shrink: bool = False,
    ) -> bool:
        """More burn in hand finishes this target: burn the reasoning names, or a burn combo.

        2026-10-19 12:31:22 (ledger #103): "Mode 2 puts 4 damage on a Hearth
        Elemental so Lightning Strike finishes it" — 4 + 3 kills the 4/5, but
        the 4 alone does not, so the target was declined, the cast cancelled,
        and the Strike then went at an undamaged Elemental. A two-spell kill is
        a kill, as in _reject_false_kill_claim. 12:29:01 (ledger #110): the
        reasoning named no follow-up, but Tectonic Hazard (1 to each of their
        creatures) was castable for the mana left: the combo
        (:func:`decision_memory.stack_burn_combo_on`) on this target counts too.
        """
        from arenamcp.decision_memory import stack_burn_combo_on
        from arenamcp.play_safety import damage_would_kill, named_burn_damage

        if card is None:
            return False
        played = {
            "name": str(getattr(decision, "source_label", "") or ""),
            "instance_id": self._decision_source_instance(game_state),
        }
        reasoning = str(getattr(self, "_last_decision_reasoning", "") or "")
        follow_up = named_burn_damage(reasoning, game_state, played)
        if follow_up > 0 and damage_would_kill(card, damage + follow_up):
            if not is_shrink or self._named_shrink_follow_up_castable(game_state, played, reasoning):
                logger.info(
                    "Keeping the target: %d %s plus %d from the burn the reasoning names kills %s",
                    damage,
                    "shrink" if is_shrink else "damage",
                    follow_up,
                    card.get("name"),
                )
                return True
        combo = stack_burn_combo_on(
            game_state,
            _as_int(card.get("instance_id")),
            source_id=played["instance_id"],
            source_name=played["name"],
            damage=damage,
            allow_shrink=is_shrink,
        )
        if combo is None:
            return False
        logger.info("Keeping the target: burn combo %s", combo.text())
        return True

    def _named_shrink_follow_up_castable(
        self, game_state: dict[str, Any], played: dict[str, Any], reasoning: str
    ) -> bool:
        """Verify named burn in hand is castable now and affordable when lands/mana are modeled."""
        from arenamcp.decision_memory import _TURN_STEPS, _cmc, _types, mana_available, turn_window
        from arenamcp.play_safety import damage_effect

        local_seat = _local_seat(game_state)
        turn = game_state.get("turn") or {}
        active = turn.get("active_player")
        sorcery_ok = turn_window(game_state) in (_TURN_STEPS.index("main1"), _TURN_STEPS.index("main2")) and (
            active is None or local_seat is None or active == local_seat
        )
        text = f" {' '.join(re.findall(r'''[a-z0-9']+''', reasoning.lower()))} "
        own_words = set(re.findall(r"[a-z0-9']+", str(played.get("name") or "").lower()))
        named_cards: list[dict[str, Any]] = []
        for hand_card in game_state.get("hand") or []:
            if not isinstance(hand_card, dict) or hand_card.get("instance_id") == played.get("instance_id"):
                continue
            words = re.findall(r"[a-z0-9']+", str(hand_card.get("name") or "").lower())
            if not words or set(words) == own_words:
                continue
            distinct = [w for w in words if len(w) >= 4 and w not in own_words]
            if not (f" {' '.join(words)} " in text or any(f" {w} " in text for w in distinct)):
                continue
            parsed = damage_effect(hand_card, game_state)
            if not parsed or parsed[1] == "each":
                continue
            types = _types(hand_card)
            if "instant" not in types and not ("sorcery" in types and sorcery_ok):
                continue
            named_cards.append(hand_card)
        if not named_cards:
            return False
        has_mana_model = any(
            c.get("controller_seat_id") == local_seat and "land" in _types(c)
            for c in game_state.get("battlefield") or []
        ) or any(
            isinstance(p, dict) and p.get("seat_id") == local_seat and p.get("mana_pool")
            for p in game_state.get("players") or []
        )
        if not has_mana_model:
            return True
        stack_card = next(
            (
                s
                for s in game_state.get("stack") or []
                if isinstance(s, dict) and s.get("instance_id") == played.get("instance_id")
            ),
            None,
        )
        stack_cmc = _cmc(stack_card.get("mana_cost")) if stack_card is not None else 0
        have = mana_available(game_state)
        return any(stack_cmc + _cmc(c.get("mana_cost")) <= have for c in named_cards)

    def _prefer_lethal_damage_target(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str], *, fallback: bool = False
    ) -> list[str]:
        """Point fixed-damage removal at a creature it kills, or keep the spell.

        2026-10-05: Wrath of the Bloodmane (4 damage) was aimed at a 5/5 while
        a 1/2 it would kill was also attacking; the 5/5's damage was lethal.
        "Any target" burn goes to :meth:`_aim_any_target_damage` (``fallback``:
        the pick is ours, not the model's).
        """
        from arenamcp.combat_keywords import is_creature_now
        from arenamcp.play_safety import (
            damage_effect,
            damage_would_kill,
            fixed_damage_removal,
            our_stack_damage,
            x_damage_removal,
        )

        source = {"oracle_text": self._decision_source_oracle(decision, game_state)}
        parsed = fixed_damage_removal(source)
        if parsed is None:
            x = self._chosen_x_for(decision, game_state)
            parsed = x_damage_removal(source, x) if x is not None else None
        targets = [oid for oid in chosen if str(oid).startswith("tgt:")]
        if parsed is None and len(targets) == 1:
            # Kicked or not is unknown here: the larger damage decides whether
            # the pick can die, only the unkicked one where else it kills.
            most, least = damage_effect(source), damage_effect(source, kicked=False)
            if most is not None and least is not None and most[1] == "any":
                return self._aim_any_target_damage(
                    decision, game_state, chosen, most[0], least[0], fallback=fallback
                )
        if not parsed or len(targets) != 1:
            return chosen
        damage = parsed[0]
        cards = {card.get("instance_id"): card for card in game_state.get("battlefield", []) or []}
        from arenamcp.cast_growth_risk import before_targeting_cast

        cards = {
            iid: before_targeting_cast(game_state, self._decision_source_instance(game_state), card)
            for iid, card in cards.items()
        }
        local_seat, controllers = self._battlefield_controllers(game_state)

        projection = our_stack_damage(game_state, exclude=self._decision_source_instance(game_state))
        # A partial pending hit can complete this kill; an already doomed
        # creature is not a reason to spend another spell on it (#122/#335).
        pending = {
            iid: amount for iid, amount in projection.by_target.items() if iid not in projection.doomed
        }

        def killable(iid: int) -> bool | None:
            card = cards.get(iid)
            if card is None or controllers.get(iid) == local_seat:
                return None
            if "planeswalker" in str(card.get("type_line") or "").lower():
                # #130: a walker the damage doesn't finish keeps a pick but is no kill to retarget to.
                remaining = _walker_loyalty(card)
                return True if remaining is None or damage >= remaining else None
            if not is_creature_now(card):
                return None
            return damage_would_kill(card, damage + pending.get(iid, 0))

        picked = int(str(targets[0])[4:])
        if killable(picked) is not False:
            return chosen
        if not fallback and self._planned_follow_up_kills(decision, game_state, cards.get(picked), damage):
            return chosen
        alternatives = []
        for option in decision.options:
            oid = str(option.option_id)
            if oid.startswith("tgt:") and oid != targets[0] and killable(int(oid[4:])) is True:
                card = cards[int(oid[4:])]
                alternatives.append(
                    (card.get("power") or 0, card.get("toughness") or 0, oid, card.get("name"))
                )
        name = cards.get(picked, {}).get("name", picked)
        if not alternatives:
            # 2026-10-19 11:13: declining here cancels the cast, but the cast
            # step never learns why and recasts the same spell: Iroh's
            # Demonstration (mode "4 damage to target creature") at a 7/7
            # Trostani looped cast -> decline every ~6 s until Arena's turn
            # timer ran out. Decline a given spell once per turn; the second
            # time the model's pick stands (_decline_no_kill_spell).
            if not self._decline_no_kill_spell(game_state, name, f"{damage} damage"):
                return chosen
            self._decline_reason = (
                f"{damage} damage kills no legal opposing target ({name}); spell kept in hand"
            )
            return [DECLINE_DECISION]
        best = max(alternatives)
        logger.warning("Retargeting: %d damage does not kill %s; %s dies instead", damage, name, best[3])
        return [best[2]]

    def _aim_any_target_damage(
        self,
        decision: Any,
        game_state: dict[str, Any],
        chosen: list[str],
        damage: int,
        sure_damage: int,
        *,
        fallback: bool,
    ) -> list[str]:
        """Aim "any target" burn away from a creature it cannot kill: at one it kills, else their face.

        2026-10-19 09:34:23 (match 92c09c7a T10, model down): the power-sorted
        fallback aimed Lightning Strike's 3 damage at a tapped 7/8 Sazh's
        Chocobo, while the searched line had it at the opponent (11 life).
        10:13:47 (match 1e4ccb0c): the model aimed Shock at a 3/4 Battlesong
        Berserker ("killing the 3/4 Berserker clears the only blocker") after
        casting it "to face", with the line's Shock on the opponent.

        A pick that stays: a creature the damage may kill (``damage``, the
        kicked amount when unknown), one in combat or already damaged, the
        searched line's own target for this cast, or (model picks) a creature
        that the damage kills together with other burn the reasoning names.
        Otherwise the line's target for this cast, else the creature with the
        most power that ``sure_damage`` kills, else the opponent's face. Our
        own pick also goes face when that damage is lethal.
        """
        from arenamcp.combat_keywords import is_creature_now
        from arenamcp.play_safety import damage_would_kill, named_burn_damage, our_stack_damage

        targets = [oid for oid in chosen if str(oid).startswith("tgt:")]
        if len(targets) != 1:
            return chosen
        picked = _as_int(targets[0][4:])
        cards = {_as_int(card.get("instance_id")): card for card in game_state.get("battlefield", []) or []}
        from arenamcp.cast_growth_risk import before_targeting_cast

        cards = {
            iid: before_targeting_cast(game_state, self._decision_source_instance(game_state), card)
            for iid, card in cards.items()
        }
        local_seat, controllers = self._battlefield_controllers(game_state)
        face = self._opponent_face_option(decision, game_state)
        source = str(getattr(decision, "source_label", "") or "") or "the burn"
        if fallback and face and targets[0] != face:
            life = next(
                (
                    _as_int(player.get("life_total"))
                    for player in game_state.get("players", []) or []
                    if f"tgt:{_as_int(player.get('seat_id'))}" == face
                ),
                None,
            )
            if life is not None and 0 < life <= sure_damage:
                reason = f"{source}'s {sure_damage} damage to the opponent's face is lethal ({life} life)."
                logger.warning("Retargeting: %s", reason)
                self._note_target_choice([face], reason)
                return [face]
        card = cards.get(picked)
        projection = our_stack_damage(game_state, exclude=self._decision_source_instance(game_state))
        # A partial pending hit can complete this kill; an already doomed
        # creature is not a reason to spend another spell on it (#122/#335).
        pending = {
            iid: amount for iid, amount in projection.by_target.items() if iid not in projection.doomed
        }
        if (
            card is None
            or controllers.get(picked) in (None, local_seat)
            or not is_creature_now(card)
            or damage_would_kill(card, damage + pending.get(picked, 0)) is not False
        ):
            return chosen
        intent = self._cast_intent_for(decision)
        line_option = self._line_target_option(decision, game_state, intent) if intent else ""
        if line_option == targets[0]:
            return chosen  # the searched line aims it there (a two-spell kill, say)
        name = card.get("name") or picked
        if not fallback:
            bonus = named_burn_damage(
                self._last_decision_reasoning,
                game_state,
                {"name": source, "instance_id": self._decision_source_instance(game_state)},
            )
            if bonus and damage_would_kill(card, damage + bonus) is not False:
                return chosen
        if line_option:
            reason = f"{source}'s {damage} damage does not kill {name}; the searched line aims it elsewhere."
            logger.warning("Retargeting: %s %s instead of %s", reason, line_option, chosen)
            self._note_target_choice([line_option], reason)
            return [line_option]
        alternatives = []
        for option in decision.options:
            oid = str(option.option_id)
            iid = _as_int(oid[4:]) if oid.startswith("tgt:") else 0
            other = cards.get(iid)
            if other is None or iid == picked or controllers.get(iid) in (None, local_seat):
                continue
            type_line = str(other.get("type_line") or "").lower()
            if "planeswalker" in type_line:
                # #130: "dies instead" only for a walker the damage finishes.
                remaining = _walker_loyalty(other)
                if remaining is None or sure_damage >= remaining:
                    alternatives.append((0, 0, oid, other.get("name")))
            elif (
                is_creature_now(other)
                and damage_would_kill(other, sure_damage + pending.get(iid, 0)) is True
                # A vanilla 0-power body is no better use than their face.
                and ((_as_int(other.get("power")) or 0) > 0 or str(other.get("oracle_text") or "").strip())
            ):
                power, toughness = _as_int(other.get("power")), _as_int(other.get("toughness"))
                alternatives.append((power, toughness, oid, other.get("name")))
        best = max(alternatives) if alternatives else None
        if best is not None and expand_target_selection(decision, [best[2]]):
            reason = f"{source}'s {damage} damage does not kill {name}; {best[3] or best[2]} dies instead."
            logger.warning("Retargeting: %s", reason)
            self._note_target_choice([best[2]], reason)
            return [best[2]]
        if face and expand_target_selection(decision, [face]):
            reason = (
                f"{source}'s {damage} damage does not kill {name} and kills none of their creatures; "
                "to the opponent's face."
            )
            logger.warning("Retargeting: %s", reason)
            self._note_target_choice([face], reason)
            return [face]
        return chosen

    def _opponent_face_option(self, decision: Any, game_state: dict[str, Any]) -> str:
        """The target option that is the opponent player ("tgt:<seat>"), or ''."""
        local_seat, _controllers = self._battlefield_controllers(game_state)
        seats = {
            _as_int(player.get("seat_id"))
            for player in game_state.get("players", []) or []
            if isinstance(player, dict) and _as_int(player.get("seat_id"))
        }
        for option in decision.options:
            oid = str(option.option_id)
            if oid.startswith("tgt:") and _as_int(oid[4:]) in seats - {local_seat}:
                return oid
        return ""

    def _opposing_creatures(self, game_state: dict[str, Any]) -> list[dict[str, Any]]:
        local_seat, controllers = self._battlefield_controllers(game_state)
        return [
            card
            for card in game_state.get("battlefield", []) or []
            if local_seat is not None
            and controllers.get(_as_int(card.get("instance_id"))) not in (None, local_seat)
            and "creature" in str(card.get("type_line") or "").lower()
        ]

    # A sentence claiming the kill is now: "exactly lethal", "lethal this turn",
    # "lethal now"; never "lethal next turn", "lethal on T27", "toward lethal".
    # 2026-10-19: "lethal" and "this turn"/"now" must share one clause, and
    # "lethal" must not modify another noun. Six of ten corrections that day
    # were not claims: "the T12 lethal line", "We're dead to their lethal
    # crackback", "advancing the lethal race", "the lethal-on-T10 line" and
    # (match 41753907 T13) "Dawnwing Marshal alone is lethal next attack" —
    # the opponent's lethal, which wiped the Lightning Strike's "to the face".
    _LETHAL_WORD = (
        r"(?<!not )(?<!n't )(?<!no )(?<![-‑])\blethal\b"
        r"(?![-‑]|\s+(?:line|race|crackback|clock|setup|set-up|plan|path|threat|range|pressure)\b)"
    )
    _CLAUSE_GAP = r"(?:(?!\b(?:so|because|since|while|but|whereas)\b)[^.!?;:,—–])*?"
    _NOW_WORD = r"\b(?:this turn|this combat|right now|now|immediately|outright)\b"
    # 2026-10-19 10:56:13 (match 15e0eb20 T9, ledger #57): "Lightning Strike to
    # face puts opponent at 2, letting Emberheart Challenger's attack close the
    # game this turn" — no "lethal" in it, so no check, while an untapped 4/4
    # Gwenom blocked the only attacker. Ending the game counts like "lethal";
    # "ends the game" / "should close the game" claim it for now on their own.
    _GAME_END = (
        r"\b(?:clos(?:e|es|ing)|end(?:s|ing)?|win(?:s|ning)?|finish(?:es|ing)?|seal(?:s|ing)?)\s+"
        r"(?:out\s+)?(?:the\s+)?(?:game|match)\b|\bgame\s+over\b"
        r"|\bfinish(?:es|ing)?\s+(?:them|the opponent)(?:\s+off)?\b"
    )
    _GAME_ENDS_NOW = (
        r"\b(?:ends|wins|closes|finishes|seals)\s+(?:out\s+)?(?:the\s+)?(?:game|match)\b"
        r"|\b(?:should|will)\s+(?:close|end|win|finish|seal)\s+(?:out\s+)?(?:the\s+)?(?:game|match)\b"
        r"|\bgame\s+over\b|\bfinish(?:es)?\s+(?:them|the opponent)\s+off\b"
    )
    _LETHAL_NOW = re.compile(
        # 2026-11-11 T9 (match fe9d1f07): "gives 10 damage — exact lethal on
        # their 7 life even if Dazzling Angel chumps Slickshot" — the adjective
        # form slipped every pattern, so the false claim was never checked.
        rf"(?<!not )\b(?:exact|exactly|precisely)\s+lethal\b"
        rf"|{_LETHAL_WORD}{_CLAUSE_GAP}{_NOW_WORD}|{_NOW_WORD}{_CLAUSE_GAP}{_LETHAL_WORD}"
        rf"|(?:{_GAME_END}){_CLAUSE_GAP}{_NOW_WORD}|{_NOW_WORD}{_CLAUSE_GAP}(?:{_GAME_END})|{_GAME_ENDS_NOW}",
        re.I,
    )
    _LETHAL_LATER = re.compile(
        r"\b(?:next turn|following turn|on T\+?\d|T\+\d|T\d+|in \d|toward|towards|set(?:s|ting)? up|threaten|"
        r"fast(?:er|est)|sooner|quick(?:er|est)|eventually|"
        r"clock|if (?:they|the opponent)|unless|would be lethal|next (?:attack|combat|swing)|"
        # The opponent's lethal, not ours.
        r"their (?:next )?(?:turn|attack|combat|swing)|their (?:\w+ )?lethal|opponent'?s (?:\w+ )?lethal|"
        r"(?:they|the opponent) (?:has|have|had|threatens?|presents?|represents?) lethal|"
        r"lethal (?:to|against|on|at) (?:us|me)|crack ?back|swing back|dead to|we(?:'re| are) dead|we die|"
        r"kills? us)\b",
        re.I,
    )
    # DecisionMemory keeps a decision's first 40 reasoning words.
    _MEMORY_REASONING_WORDS = 40

    @classmethod
    def _lethal_claims(cls, text: str) -> list[str]:
        """The sentences of ``text`` that claim we kill them this turn (``_LETHAL_NOW``, not ``_LETHAL_LATER``)."""
        return [
            sentence
            for sentence in re.split(r"(?<=[.!?])\s+", str(text or ""))
            if cls._LETHAL_NOW.search(sentence) and not cls._LETHAL_LATER.search(sentence)
        ]

    def _correct_tapped_crackback_claim(
        self, game_state: dict[str, Any], decision: Any, chosen: list[str]
    ) -> None:
        """Append the board facts an attack's "tapped enemy limits crackback" premise ignores.

        2026-11-12 (Gar vs Minsc T8): the plan attacked our hasty 4/4 Boo at
        their 3-loyalty Minsc saying "their big Boo is tapped so crackback is
        limited" while their untapped Curator 3/3 and Halfling 2/3 could
        double block and their Boo untaps normally next turn. Narration-only:
        the pick stands, the reasoning is corrected — a kill
        claim the validated verdict contradicts is REPLACED by its attack
        intent plus the verdict, otherwise the board facts are appended —
        and the trace records the premise. Also states the reversal when
        the attack spends a creature a guard held back earlier this turn.
        """
        if getattr(decision, "request_type", "") != "DeclareAttackers":
            return
        reasoning = self._last_decision_reasoning
        if not reasoning:
            return
        from arenamcp.attack_premises import (
            false_blocker_hold_correction,
            held_blocker_reconciliation,
            tapped_crackback_correction,
            validated_attack_outcome,
        )

        attacker_names = [str(label).split(" [id:")[0].strip() for label in chosen or []]
        # Names collide across sides (their Boo vs our Boo): prefer our own
        # permanent when resolving an attacker by name.
        local_seat = game_state.get("local_seat_id")
        if local_seat is None:
            local_seat = next(
                (p.get("seat_id") for p in game_state.get("players") or [] if p.get("is_local")),
                None,
            )
        cards_by_name: dict[str, dict[str, Any]] = {}
        for card in game_state.get("battlefield") or []:
            name = str(card.get("name") or "")
            if not name:
                continue
            ours = card.get("controller_seat_id") == local_seat
            if name not in cards_by_name or (
                ours and cards_by_name[name].get("controller_seat_id") != local_seat
            ):
                cards_by_name[name] = card
        from arenamcp.combat_keywords import has_combat_keyword, is_creature_now

        attacker_cards = [cards_by_name[name] for name in attacker_names if name in cards_by_name] or None
        attacker_ids = {card.get("instance_id") for card in attacker_cards or []}
        held_creatures = [
            card
            for card in game_state.get("battlefield") or []
            if isinstance(card, dict)
            and card.get("controller_seat_id") == local_seat
            and is_creature_now(card)
            and not card.get("is_tapped")
            and (card.get("instance_id") not in attacker_ids or has_combat_keyword(card, "vigilance"))
        ]
        if held_creatures:
            hold_corr = false_blocker_hold_correction(game_state, reasoning, held_creatures=held_creatures)
            if hold_corr.text and hold_corr.sentence in reasoning:
                reasoning = reasoning.replace(hold_corr.sentence, hold_corr.text)
                self._last_decision_reasoning = reasoning
                if isinstance(self._last_decision_trace, dict):
                    self._last_decision_trace["false_blocker_hold_claim"] = {
                        "mode": hold_corr.mode,
                        "premise": hold_corr.sentence,
                        "correction": hold_corr.text,
                    }
                logger.warning(
                    "attack hold reasoning rested on an illegal block premise; corrected to: %s",
                    hold_corr.text[:120],
                )
        target = next(
            (
                str(value)
                for attr in ("target_name", "target", "defender_name")
                for value in [getattr(decision, attr, "") or ""]
                if value
            ),
            "",
        )
        correction = tapped_crackback_correction(
            game_state, reasoning, attackers=attacker_cards, target=target
        )
        reconciliation = ""
        if attacker_names:
            reconciliation = held_blocker_reconciliation(
                self._memory().this_turn(game_state),
                attacker_names,
                outcome=validated_attack_outcome(game_state, attacker_cards, target),
            )
        if not correction.text and not reconciliation:
            return
        updated = str(reasoning)
        if correction.mode == "replace" and correction.sentence in updated:
            updated = updated.replace(correction.sentence, correction.text)
            if reconciliation and reconciliation.strip() not in updated:
                updated = f"{updated.rstrip()} {reconciliation}".strip()
        else:
            additions = " ".join(part for part in (correction.text, reconciliation) if part)
            updated = f"{updated.rstrip()} {additions}".strip()
        self._last_decision_reasoning = updated
        if isinstance(self._last_decision_trace, dict):
            self._last_decision_trace["tapped_crackback_claim"] = {
                "mode": correction.mode,
                "premise": correction.sentence,
                "correction": correction.text,
                "reconciliation": reconciliation,
            }
        logger.warning(
            "attack reasoning rested on a tapped-enemy premise; reasoning corrected (%s)",
            "; ".join(
                filter(
                    None,
                    (
                        correction.mode and f"mode={correction.mode}",
                        correction.text[:60],
                        reconciliation[:60],
                    ),
                )
            ),
        )

    def _correct_false_lethal_claim(self, game_state: dict[str, Any], decision: Any = None) -> None:
        """Strip a "lethal this turn" claim the deterministic board facts contradict.

        2026-10-09 08:05:01 (bug_20261009_080525): "putting the +1/+1 counter on
        Marwyn, the Preserver makes total attacking power 6, exactly lethal
        against their 6 life this turn" — Marwyn, the Clearcutter was tapped
        (it had just looted), so 4 power attacked into 6 life. The board facts
        (``BoardAssessment.lethal_now``, the lethal posture, a line winning on T)
        decide; the pick stands, the narration loses the false sentence and
        says what the math found, and the trace records the claim. Only a
        claim that WE kill them THIS turn counts (``_LETHAL_NOW`` without
        ``_LETHAL_LATER``); the decision memory keeps the original reasoning.
        """
        # Target-selection and mode decisions mid-cast: the spell's targets
        # are not chosen yet, so the board facts cannot score the cast.
        if getattr(decision, "request_type", "") in {"CastingTimeOptions", "SelectTargets"}:
            return
        reasoning = self._last_decision_reasoning
        if not reasoning:
            return
        sentences = re.split(r"(?<=[.!?])\s+", reasoning)
        claims = self._lethal_claims(reasoning)
        if not claims:
            return
        try:
            from arenamcp import board_assessment

            facts = board_assessment.assess(game_state)
        except Exception:  # the strategic layer never blocks a decision
            return
        if facts is None:
            return
        # A pending cast has already left hand; its mode/targets may not yet
        # be represented by board search. Absence of a winning line here is
        # not evidence of nonlethal damage (#323, kicked Burst at two life).
        # The assessment qualifies itself: while it flags our own stack
        # objects or castable cards it cannot value (``pending`` /
        # ``unmodelled``), or when the line search did not run cleanly, the
        # facts stay silent. When it accounts for the whole stack (2026-11-11
        # T9: Hired Claw resolving while Lightning Strike was decided —
        # pending empty), its facts stand.
        if game_state.get("stack"):
            pending = getattr(facts, "pending", None)
            unmodelled = getattr(facts, "unmodelled", None)
            line_search = getattr(facts, "line_search", None)
            if (
                line_search is None
                or getattr(line_search, "truncated", False)
                or pending is None
                or unmodelled is None
                or pending
                or unmodelled
            ):
                return
        best = facts.lines[0] if getattr(facts, "lines", None) else None
        if facts.lethal_now or facts.posture == "lethal" or (best is not None and best.win_at == 1):
            return
        when = f"; the best line is lethal on T{best.win_turn}" if best is not None and best.win_turn else ""
        correction = f"Board math: not lethal this turn (they are at {facts.opp_life}{when})."
        kept = [sentence for sentence in sentences if sentence not in claims]
        self._last_decision_reasoning = " ".join(kept + [correction]).strip()
        # The decision memory keeps what the model meant (its target, its
        # sequencing) with the correction after it: 2026-10-19 T13 the memory
        # held only "Board math: not lethal…", and the target step that read it
        # sent Lightning Strike into a 5/5 instead of "to the face".
        budget = max(0, self._MEMORY_REASONING_WORDS - len(correction.split()))
        self._false_lethal_memory = (
            self._last_decision_reasoning,
            " ".join(reasoning.split()[:budget] + [correction]),
        )
        if isinstance(self._last_decision_trace, dict):
            self._last_decision_trace["false_lethal_claim"] = claims
        logger.warning(
            "typed-decision: the reasoning claims lethal this turn but the board math does not (%s); "
            "narrating the math instead: %s",
            " / ".join(claim[:120] for claim in claims),
            correction,
        )

    def _reject_false_kill_claim(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> list[str]:
        """Drop a lone shrink/burn play whose reasoning claims a kill the effect cannot make.

        2026-10-07 18:33:29 (bug_20261007_183358): "Discarding uncastable
        Proft for {B} kills Hallway Heckler" — -3/-1 leaves a 2/3 at -1/2.
        The deterministic verdict wins: the empty answer falls through to
        the board-math fallback, which never picks an activation.

        Burn at "any target" and at "each creature" counts too (2026-10-19
        09:01:42, match 41753907 T5: Tectonic Hazard's 1 damage "kills their
        only creature", a 2/2 Dawnwing Marshal). Other burn in hand that the
        reasoning names adds its damage: a two-spell kill is no false claim.
        """
        from arenamcp.play_safety import (
            claim_kill_reach,
            claimed_kills,
            kill_verdict,
            named_burn_damage,
            strip_kill_claims,
        )

        option = decision.find(chosen[0])
        meta = (option.meta if option is not None else None) or {}
        action_type = str(meta.get("actionType") or "").removeprefix("ActionType_").lower()
        if action_type not in ("cast", "activate"):
            return chosen
        card = find_source(game_state, meta)
        reach = claim_kill_reach(card, game_state, activation=action_type == "activate", metadata=meta)
        if reach is None:
            return chosen
        if reach[0] == "damage":
            reach = ("damage", reach[1] + named_burn_damage(self._last_decision_reasoning, game_state, card))
        victims = claimed_kills(self._last_decision_reasoning, self._opposing_creatures(game_state))
        survivors = [victim for victim in victims if kill_verdict(reach, victim) is False]
        if not survivors:
            return chosen
        names = ", ".join(f"{v.get('name')} ({v.get('power')}/{v.get('toughness')})" for v in survivors)
        effect = f"-X/-{reach[1]}" if reach[0] == "shrink" else f"{reach[1]} damage"
        spell = card.get("name") or chosen[0]
        if isinstance(self._last_decision_trace, dict):
            self._last_decision_trace["false_kill_claim"] = [v.get("name") for v in survivors]
        # Ledger #86 (12:08:20): Hazard "kills" a 2/2, but its pump/prowess value was real and
        # the greedy schedule cast it anyway. Only the claim is wrong: keep the pick, fix the words.
        line = line_casts_option(decision, game_state, chosen[0], self._last_decision_reasoning)
        if line:
            logger.warning(
                "typed-decision: the reasoning claims %s %s but %s of %s cannot kill it; keeping %s, %s (%s)",
                "kills" if len(survivors) == 1 else "kill",
                names,
                effect,
                spell,
                chosen[0],
                line,
                self._last_decision_reasoning[:160],
            )
            correction = f"Board math: {effect} from {spell} does not kill {names}; {line}."
            kept = strip_kill_claims(self._last_decision_reasoning, survivors)
            self._last_decision_reasoning = f"{kept} {correction}".strip()
            if isinstance(self._last_decision_trace, dict):
                self._last_decision_trace["false_kill_kept"] = line
            return chosen
        logger.warning(
            "typed-decision: the reasoning claims %s %s but %s of %s cannot kill it; not playing %s (%s)",
            "kills" if len(survivors) == 1 else "kill",
            names,
            effect,
            spell,
            chosen[0],
            self._last_decision_reasoning[:160],
        )
        return []

    def _verify_shrink_pick(self, decision: Any, game_state: dict[str, Any], chosen: list[str]) -> list[str]:
        """Hold a model's -N/-N target to the kill check when it claims a kill or no combat can use a survivor.

        2026-10-07 18:33:31: Proft's -3/-1 was aimed at the 6/4 Apex Witchstalker
        "to remove the biggest crackback threat" in our main phase; it wore off
        at our end step. Their turn, or our combat under way, keeps the pick.
        """
        from arenamcp.play_safety import claimed_kills, shrink_has_use_without_kill

        if not any(str(oid).startswith("tgt:") for oid in chosen):
            return chosen
        claims = claimed_kills(self._last_decision_reasoning, self._opposing_creatures(game_state))
        if not claims and shrink_has_use_without_kill(game_state):
            return chosen
        verdict = self._prefer_lethal_shrink_target(decision, game_state, chosen, fallback=False)
        if verdict != chosen:
            logger.warning(
                "typed-decision: %s; overriding the model's %s (%s)",
                "its claimed kill is not borne out by the board"
                if claims
                else "a -N/-N survivor on our turn outside combat recovers before their attack",
                chosen,
                self._last_decision_reasoning[:160],
            )
        return verdict

    def _sequence_sweep(self, decision, state, chosen):
        from arenamcp.sweep_sequence import before_selected_sweep

        pick = before_selected_sweep(decision, state, chosen, self._last_decision_reasoning)
        if pick:
            oid, line = pick
            key = state.get("match_id"), (state.get("turn") or {}).get("turn_number")
            if all(key):
                self._pending_loyalty_removal = key, decision.request_id[0], line
                self._note_target_choice([oid], line.reason)
                self._last_decision_trace["validated_ids"] = [oid]
                return [oid]
        return chosen

    def _avoid_hit_reward(self, decision, state, chosen):
        from arenamcp.damage_decisions import safer_damage_target

        intent = self._cast_intent_for(decision) or self._entry_intent(decision, state)
        stated = (intent or {}).get("stated_damage_target")
        desired = f"tgt:{stated}" if stated and decision.find(f"tgt:{stated}") else None
        if not desired and intent:
            desired = self._line_target_option(decision, state, intent)
        pick = safer_damage_target(
            decision, state, chosen, self._decision_source_oracle(decision, state), desired
        )
        if pick:
            chosen, reason = pick
            self._note_target_choice(chosen, reason)
            trace = getattr(self, "_last_decision_trace", None)
            if isinstance(trace, dict):
                trace["validated_ids"] = chosen
        return chosen

    def targeting_fallback_choice(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """The model gave no usable target: the controller-aware pick, aimed so removal kills.

        :meth:`_targeting_fallback_pick` sorts opposing targets by power, but
        the board-math fallback casts removal only because it kills something
        (board_assessment ``_kills``). 2026-10-07 review, model down: 2 damage
        was cast for the 2/2 it kills, then aimed at a 6/6. Fixed damage and
        -N/-N go to a creature they kill, else the spell is kept (declined);
        then unpayable ward is avoided, as for model picks. Returns the same
        sentinels as the pick ([DECLINE_DECISION], [NO_TARGETS_DECISION]).
        A cast the board-math fallback chose keeps its searched line's target
        (:meth:`_follow_line_target`); "any target" burn that kills nothing
        goes face (:meth:`_aim_any_target_damage`).
        """
        sentinels = ([DECLINE_DECISION], [NO_TARGETS_DECISION])
        picked = self._targeting_fallback_pick(decision, game_state)
        if not picked or picked in sentinels:
            return picked
        picked = self._follow_line_target(decision, game_state, picked)
        picked = self._prefer_lethal_damage_target(decision, game_state, picked, fallback=True)
        if picked not in sentinels:
            picked = self._prefer_lethal_shrink_target(decision, game_state, picked, fallback=True)
        if picked and picked not in sentinels:
            picked = self._avoid_unpayable_ward_targets(decision, game_state, picked)
            picked = self._avoid_hit_reward(decision, game_state, picked)
        return picked

    # How long a cast stays linked to the target request that follows it.
    _CAST_INTENT_TTL_S = 60.0

    def _remember_cast_intent(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str], reasoning: str
    ) -> None:
        """What a cast chosen in this priority window was for, for the target request that follows.

        The reasoning that chose it (model or fallback) and the searched best
        line's target for that card ("opponent" or a creature). 2026-10-19
        09:34:14 (match 92c09c7a T10, model down): the line was "Lightning
        Strike (on opponent) … opponent at 6"; the target fallback, sorting by
        power, aimed it at a tapped 7/8. 10:13:45 (match 1e4ccb0c): "Shock to
        face advances the burn race" and the line "Shock (on opponent)", then
        the target step's model picked a 3/4 Battlesong Berserker the 2 damage
        could not kill. Any other priority choice clears it. A kicker choice
        (CastingTimeOptions) is kept for its spell (:meth:`_recorded_kick`).
        Activations carry a separate source-bound purpose into their nested
        menus; they never borrow the cast's searched damage target.
        """
        from arenamcp.activation_intent import observe_activation

        self._activation_intent = observe_activation(
            getattr(self, "_activation_intent", None), decision, game_state, chosen, reasoning
        )
        if decision.request_type == "CastingTimeOptions":
            self._remember_kicker_choice(decision, game_state, chosen)
            return
        if decision.request_type != "ActionsAvailable":
            return
        self._cast_intent = None
        option = decision.find(chosen[0]) if len(chosen or []) == 1 else None
        meta = (option.meta if option is not None else None) or {}
        if meta.get("actionType") != "ActionType_Cast":
            return
        name = str(find_source(game_state, meta).get("name") or "")
        release = getattr(self, "_release_intent", None)
        if release and release.get("option_id") == chosen[0]:
            # The end-step release chose the target with the cast (ledger #137).
            self._cast_intent = {
                "card": name or release["card"],
                "said": " ".join(str(reasoning or "").split()[: self._MEMORY_REASONING_WORDS]),
                "line_target": release["line_target"],
                "line_target_id": release["line_target_id"],
                "kick": bool(release.get("kick")),
                "at": time.monotonic(),
                "policy": "end_step_release",
            }
            return
        if not name:
            return
        from arenamcp.damage_decisions import named_damage_recipient

        target, target_id = self._searched_line_target(game_state, name)
        self._cast_intent = {
            "stated_damage_target": named_damage_recipient(game_state, reasoning),
            "window": (
                game_state.get("match_id"),
                game_state.get("game_number"),
                (game_state.get("turn") or {}).get("turn_number"),
            ),
            "grp_id": meta.get("grpId"),
            "gsid": decision.request_id[0],
            "card": name,
            "said": " ".join(str(reasoning or "").split()[: self._MEMORY_REASONING_WORDS]),
            "line_target": target,
            "line_target_id": target_id,
            "at": time.monotonic(),
        }

    @staticmethod
    def _searched_line_target(game_state: dict[str, Any], name: str) -> tuple[str, int]:
        """The searched best line's target for ``name`` this turn: ("opponent" or a creature's
        name, that creature's instance id or 0), or ("", 0).

        The id is the one this cast aims at in the line (its plays, in cast
        order like ``step.casts``); only without that record, the first body
        of that name. 2026-10-19 12:31:40 (ledger #111): two Hearth Elementals,
        the line's Iroh's Demonstration aimed at the one Strike had damaged.
        """
        try:
            from arenamcp.board_assessment import assess

            result = getattr(assess(game_state), "line_search", None)
            best = getattr(result, "best", None)
            step = best.steps[0] if best is not None and best.steps else None
            target = str(dict(step.targets).get(name) or "") if step is not None else ""
            if not target or target == "opponent":
                return target, 0
            plays = step.plays[1] if len(step.plays) == 3 else ()
            casts = tuple(getattr(step, "casts", ()) or ())
            bodies = [body for variant, body in plays if getattr(variant, "kind", "") != "cycle"]
            exact = (
                [
                    _as_int(body.get("instance_id"))
                    for cast, body in zip(casts, bodies, strict=True)
                    if cast == name and isinstance(body, dict) and body.get("name") == target
                ]
                if casts and len(bodies) == len(casts)
                else []
            )
            target_id = (
                exact[-1]
                if exact
                else next(
                    (
                        _as_int(body.get("instance_id"))
                        for _variant, body in plays
                        if isinstance(body, dict) and body.get("name") == target
                    ),
                    0,
                )
            )
            return target, target_id
        except Exception as error:  # the strategic layer never blocks a decision
            logger.debug("line target not read: %s", error)
            return "", 0

    @staticmethod
    def _searched_line_mode(game_state: dict[str, Any], name: str) -> str:
        """The mode the searched best line casts ``name`` with this turn, as the line search names
        it ('deals 4 damage to target creature'), or "" (no such cast, or no mode: ledger #144)."""
        try:
            from arenamcp.board_assessment import assess

            result = getattr(assess(game_state), "line_search", None)
            best = getattr(result, "best", None)
            step = best.steps[0] if best is not None and best.steps else None
            return str(dict(step.modes).get(name) or "") if step is not None else ""
        except Exception as error:  # the strategic layer never blocks a decision
            logger.debug("line mode not read: %s", error)
            return ""

    def _line_target_agreement(self, decision: Any, game_state: dict[str, Any], chosen: list[str]) -> str:
        """Why a target answer is the searched line's own target for this cast, or "" (ledger #118).

        2026-10-19 12:48:55 (match 2c67eed8 T6): the line was "Burst Lightning
        (on Helpful Hunter)"; the low answer picked Helpful Hunter at 2.1 s and
        the hedge waited 3 s more for a high answer that never came. The line's
        target is the one :meth:`_searched_line_target` gave when the cast was
        chosen (:meth:`_remember_cast_intent`); without that, its answer for the
        source card now. A single offered target only.
        """
        chosen = [str(option_id) for option_id in chosen or []]
        if decision.request_type != "SelectTargets" or len(chosen) != 1:
            return ""
        intent = self._cast_intent_for(decision)
        if intent is None:
            card = str(getattr(decision, "source_label", "") or "").strip()
            target, target_id = self._searched_line_target(game_state, card) if card else ("", 0)
            intent = {"card": card, "line_target": target, "line_target_id": target_id}
        target = str(intent.get("line_target") or "")
        if not target:
            return ""
        wanted = self._line_target_option(decision, game_state, intent)
        if not wanted or chosen != [wanted]:
            return ""
        where = "the opponent" if target == "opponent" else target
        return f"the searched line aims {intent['card']} at {where}"

    def _cast_intent_for(self, decision: Any) -> dict[str, Any] | None:
        """The remembered intent of the cast whose targets ``decision`` chooses, or None."""
        intent = getattr(self, "_cast_intent", None)
        if not intent or time.monotonic() - intent["at"] > self._CAST_INTENT_TTL_S:
            return None
        label = str(getattr(decision, "source_label", "") or "").strip().casefold()
        return intent if label and label == intent["card"].casefold() else None

    def _line_target_option(self, decision: Any, game_state: dict[str, Any], intent: dict[str, Any]) -> str:
        """The offered target option the remembered line aims this cast at, or ''."""
        target = intent.get("line_target") or ""
        if target == "opponent":
            wanted = self._opponent_face_option(decision, game_state)
        elif target:
            local_seat, controllers = self._battlefield_controllers(game_state)
            battlefield = game_state.get("battlefield", []) or []
            by_id = {_as_int(card.get("instance_id")): card for card in battlefield}
            named = [
                str(option.option_id)
                for option in decision.options
                if str(option.option_id).startswith("tgt:")
                and controllers.get(_as_int(str(option.option_id)[4:])) not in (None, local_seat)
                and (by_id.get(_as_int(str(option.option_id)[4:])) or {}).get("name") == target
            ]
            exact = f"tgt:{intent.get('line_target_id') or 0}"
            wanted = exact if exact in named else (named[0] if named else "")
        else:
            wanted = ""
        return wanted if wanted and expand_target_selection(decision, [wanted]) else ""

    def _follow_line_target(self, decision: Any, game_state: dict[str, Any], picked: list[str]) -> list[str]:
        """The fallback's target for a cast chosen this window: the searched line's own, when offered."""
        intent = self._cast_intent_for(decision)
        wanted = self._line_target_option(decision, game_state, intent) if intent else ""
        if not wanted:
            return picked
        target = intent["line_target"]
        where = "the opponent's face" if target == "opponent" else target
        reason = f"The board-math line aims {intent['card']} at {where}."
        if [wanted] != picked:
            logger.warning("Targeting fallback: %s %s instead of %s", reason, wanted, picked)
        self._note_target_choice([wanted], reason)
        return [wanted]

    def _face_reach_this_turn(self, decision: Any, game_state: dict[str, Any], damage: int) -> int:
        """An optimistic bound on face damage this turn: this spell, the burn in hand the
        reasoning names, and (before combat on our turn) our creatures able to attack plus
        their attack pings. Blockers are ignored: it only stops a redirect away from face."""
        played = str(getattr(decision, "source_label", "") or "").lower()
        played_id = self._decision_source_instance(game_state)
        reasoning = " ".join(
            re.findall(r"[a-z0-9']+", str(getattr(self, "_last_decision_reasoning", "") or "").lower())
        )
        total = int(damage)
        for card in game_state.get("hand", []) or []:
            if not isinstance(card, dict) or card.get("instance_id") == played_id:
                continue
            name = str(card.get("name") or "").lower()
            words = [w for w in re.findall(r"[a-z0-9']+", name) if len(w) >= 4 and w not in played]
            if (
                not name
                or name == played
                or not (name in reasoning or any(f" {w} " in f" {reasoning} " for w in words))
            ):
                continue
            total += face_burn_damage(card, game_state)
        turn = game_state.get("turn") or {}
        local = game_state.get("local_seat_id") or next(
            (
                p.get("seat_id")
                for p in game_state.get("players") or []
                if isinstance(p, dict) and p.get("is_local")
            ),
            None,
        )
        phase = str(turn.get("phase") or "")
        if (
            local is None
            or turn.get("active_player") != local
            or "Combat" in phase
            or phase.endswith("Main2")
        ):
            return total
        number = _as_int(turn.get("turn_number")) or 0
        for card in game_state.get("battlefield", []) or []:
            if not isinstance(card, dict) or card.get("controller_seat_id") != local:
                continue
            if "creature" not in str(card.get("type_line") or "").lower() or card.get("is_tapped"):
                continue
            text = str(card.get("oracle_text") or "").lower()
            entered = _as_int(card.get("turn_entered_battlefield"))
            if entered is not None and entered >= number and "haste" not in text:
                continue
            total += max(0, _as_int(card.get("power")) or 0)
            total += attack_trigger_damage(card, game_state)
        return total

    def _follow_line_over_face(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> list[str]:
        """A model pick of the opponent's face for burn the searched line aims at a creature: the line's.

        2026-10-19 10:55:43 (match 15e0eb20 T7, ledger #56): the line was
        "Lightning Strike (on Nullpriest of Oblivion), attack ..."; the cast
        step's low answer said "pointing Lightning Strike at face", and the
        target step's high answer kept it ("Consistent with my earlier
        decision"). Strike went face (10 -> 7) and the lifelinking 2/1 stayed.
        Only "any target" damage, only the line's own target for this cast
        (:meth:`_remember_cast_intent`) while it is offered, and only when the
        face damage is not lethal and the board math finds no lethal this turn.
        """
        face = self._opponent_face_option(decision, game_state)
        if not face or chosen != [face]:
            return chosen
        intent = self._cast_intent_for(decision)
        if not intent or intent.get("line_target") in ("", "opponent", None):
            return chosen
        line_option = self._line_target_option(decision, game_state, intent)
        if not line_option or line_option == face:
            return chosen
        from arenamcp.play_safety import damage_effect

        # The kicker as chosen for this spell (ledger #125: "4 damage" for an unkicked Burst
        # Lightning); unknown, the kicked amount, so a face shot that may be lethal stays.
        kicked = self._recorded_kick(game_state)
        parsed = damage_effect(
            {"oracle_text": self._decision_source_oracle(decision, game_state)},
            kicked=True if kicked is None else kicked,
        )
        if parsed is None or parsed[1] != "any":
            return chosen
        life = next(
            (
                _as_int(player.get("life_total"))
                for player in game_state.get("players", []) or []
                if f"tgt:{_as_int(player.get('seat_id'))}" == face and player.get("life_total") is not None
            ),
            None,
        )
        if life is None or life <= parsed[0] or _lethal_this_turn(game_state) is not False:
            return chosen
        reach = self._face_reach_this_turn(decision, game_state, parsed[0])
        if reach >= life:
            # Ledger #145 (2026-10-19 13:54:11): opponent at 7, the model's line was Burst
            # Lightning face (7->5), Boltwave (->2), then the attack and Hired Claw's ping. This
            # spell alone is not lethal, but the turn may be: a burn deck keeps it face.
            logger.info(
                "Keeping the face pick: up to %d damage this turn (this spell, named burn, attackers) vs %d life",
                reach,
                life,
            )
            return chosen
        # #126 (2026-10-19 13:14:15): the line wanted Burst Lightning on a 1/1 Callous Inspector; the
        # model went face because the kill "only feeds its death trigger and gives a Clue". The line
        # search does not model death triggers: when the target has one that pays its controller,
        # the model's face pick stands.
        from arenamcp.play_safety import death_trigger_benefit

        line_card = next(
            (
                card
                for card in game_state.get("battlefield", []) or []
                if f"tgt:{_as_int(card.get('instance_id'))}" == line_option
            ),
            {},
        )
        trigger = death_trigger_benefit(line_card)
        if trigger:
            said = self._last_decision_reasoning or ""
            cited = bool(re.search(r"\bdeath\b|\bdies\b|\bclue\b|\btoken\b", said, re.I))
            logger.warning(
                "Not retargeting: the searched line aims %s at %s, but its death trigger (%s) gives its "
                "controller something the line search does not model; keeping %s%s [model: %s]",
                intent["card"],
                intent["line_target"],
                trigger[:120],
                chosen,
                " (the model cited it)" if cited else "",
                said[:160],
            )
            trace = getattr(self, "_last_decision_trace", None)
            if isinstance(trace, dict):
                trace["line_over_face_deferred"] = {
                    "model": chosen,
                    "line": line_option,
                    "card": intent["card"],
                    "death_trigger": trigger[:200],
                    "model_cited": cited,
                }
            return chosen
        reason = (
            f"The searched line aims {intent['card']} at {intent['line_target']}; {parsed[0]} damage to the "
            f"opponent's face is not lethal (they are at {life})."
        )
        logger.warning(
            "Retargeting: %s %s instead of %s [model: %s]",
            reason,
            line_option,
            chosen,
            (self._last_decision_reasoning or "")[:160],
        )
        self._note_target_choice([line_option], reason)
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["line_over_face"] = {"model": chosen, "line": line_option, "card": intent["card"]}
        return [line_option]

    def _entry_intent(self, decision, state):
        # A permanent entering changes instance IDs. Bind its triggered ability
        # to the actual parent, same turn, recent cast, and a newly entered body.
        from arenamcp.mana import get_local_seat_id

        intent = getattr(self, "_cast_intent", None)
        ctx = state.get("decision_context") or {}
        turn = (state.get("turn") or {}).get("turn_number")
        if (
            not intent
            or not intent.get("grp_id")
            or not state.get("match_id")
            or not turn
            or intent.get("window") != (state["match_id"], state.get("game_number"), turn)
            or time.monotonic() - intent["at"] > self._CAST_INTENT_TTL_S
            or not 0 < decision.request_id[0] - intent["gsid"] <= 12
            or "enters" not in str(ctx.get("source_oracle_text") or "").lower()
        ):
            return None
        parents = [
            c
            for c in state.get("battlefield") or []
            if c.get("grp_id") == intent["grp_id"]
            and c.get("controller_seat_id") == get_local_seat_id(state)
            and c.get("turn_entered_battlefield") == turn
        ]
        if (
            len(parents) == 1
            and parents[0].get("instance_id") == ctx.get("source_parent_instance_id")
            and decision.source_label == parents[0].get("name", "") + " ability"
        ):
            return intent
        return None

    def _cast_intent_note(self, decision: Any, game_state: dict[str, Any]) -> str:
        """The SelectTargets prompt's reminder of why this spell was cast and where the line aims it."""
        intent = self._cast_intent_for(decision) or self._entry_intent(decision, game_state)
        if intent is None:
            return ""
        parts = [f"CAST INTENT: this window you cast {intent['card']}"]
        if intent["said"]:
            parts[0] += f' saying: "{intent["said"]}"'
        if intent["line_target"]:
            where = "the opponent's face" if intent["line_target"] == "opponent" else intent["line_target"]
            parts.append(f"The best searched line aims {intent['card']} at {where}.")
        from arenamcp.play_safety import damage_effect, damage_would_kill

        source = {"oracle_text": self._decision_source_oracle(decision, game_state)}
        parsed = damage_effect(source, kicked=bool(self._recorded_kick(game_state)))
        if parsed is not None and parsed[1] == "any":
            dying = [
                str(card.get("name") or card.get("instance_id"))
                for card in self._opposing_creatures(game_state)
                if damage_would_kill(card, parsed[0]) is not False
            ]
            parts.append(
                f"{parsed[0]} damage can kill: {', '.join(dying)}."
                if dying
                else f"{parsed[0]} damage kills none of their creatures: a creature target that "
                "survives wastes the card, so aim at the opponent unless a creature is part of a stated plan."
            )
        parts.append("Target what that intent said unless the board changed since.")
        return " ".join(parts)

    def _remember_kicker_choice(self, decision: Any, game_state: dict[str, Any], chosen: list[str]) -> None:
        """Whether the spell a CastingTimeOptions menu with a Kicker option belongs to was kicked."""
        kicker = [o for o in decision.options if (o.meta or {}).get("choiceKind") == "kicker"]
        if not kicker:
            return
        source = _as_int(kicker[0].meta.get("sourceId")) or self._decision_source_instance(game_state)
        if source:
            kicked = any(o.option_id in (chosen or []) for o in kicker)
            self._cast_kicked = (game_state.get("match_id"), source, kicked)

    def _recorded_kick(self, game_state: dict[str, Any]) -> bool | None:
        """Whether the pending request's source spell was kicked, as this planner chose it; None unknown.

        2026-10-19 12:53:43 (match 17a32d51 T3, ledger #125): Burst Lightning
        cast with "Done" (no kicker) was "4 damage" to the #56 redirect, which
        reads the kicked amount when it cannot tell.
        """
        recorded = getattr(self, "_cast_kicked", None)
        source = self._decision_source_instance(game_state)
        if not recorded or not source or recorded[:2] != (game_state.get("match_id"), source):
            return None
        return recorded[2]

    def _prefer_lethal_shrink_target(
        self,
        decision: Any,
        game_state: dict[str, Any],
        chosen: list[str],
        *,
        fallback: bool = False,
    ) -> list[str]:
        """Point -N/-N removal at a creature it kills, or keep the spell (fallback picks).

        Model picks keep their -N/-N target: shrinking a blocker or attacker
        that survives can still win a combat the model reasoned about, or a
        follow-up burn spell in hand can finish the weakened target.
        """
        from arenamcp.board_assessment import removal_reach

        oracle = self._decision_source_oracle(decision, game_state)
        reach = removal_reach({"oracle_text": oracle}) if oracle else None
        targets = [oid for oid in chosen if str(oid).startswith("tgt:")]
        if not reach or reach[0] != "shrink" or not reach[1] or len(targets) != 1:
            return chosen
        amount = int(reach[1])
        kicked_match = re.search(
            r"if this spell was kicked[^.]*gets?\s+[-−–](?:\d+|x)/[-−–](\d+)",
            oracle,
            re.IGNORECASE,
        )
        if kicked_match:
            try:
                source_name = str(getattr(decision, "source_label", "") or "").strip().casefold()
                for record in reversed(self._memory().this_turn(game_state)):
                    if record.request_type != "CastingTimeOptions":
                        continue
                    rec_source = str(getattr(record, "source", "") or "").strip().casefold()
                    if source_name and rec_source and rec_source != source_name:
                        continue
                    if not any("kick" in str(lbl).casefold() for lbl in record.option_labels.values()):
                        continue
                    if any("kick" in str(lbl).casefold() for lbl in record.chosen_labels):
                        amount = max(amount, int(kicked_match.group(1)))
                    break
            except Exception:
                pass
        cards = {card.get("instance_id"): card for card in game_state.get("battlefield", []) or []}
        local_seat, controllers = self._battlefield_controllers(game_state)

        def killable(iid: int) -> bool | None:
            card = cards.get(iid)
            if card is None or controllers.get(iid) == local_seat:
                return None
            if "creature" not in str(card.get("type_line") or "").lower():
                return None
            toughness = card.get("toughness")
            if type(toughness) is not int:
                return None
            if toughness <= amount:
                return True
            if card.get("damaged_this_turn") or card.get("is_attacking") or card.get("is_blocking"):
                return None
            return False

        try:
            picked = int(str(targets[0])[4:])
        except ValueError:
            return chosen
        if killable(picked) is not False:
            return chosen
        if not fallback and self._planned_follow_up_kills(
            decision, game_state, cards.get(picked), amount, is_shrink=True
        ):
            return chosen
        alternatives = []
        for option in decision.options:
            oid = str(option.option_id)
            if not oid.startswith("tgt:") or oid == targets[0]:
                continue
            try:
                iid = int(oid[4:])
            except ValueError:
                continue
            if killable(iid) is True:
                card = cards[iid]
                alternatives.append(
                    (card.get("power") or 0, card.get("toughness") or 0, oid, card.get("name"))
                )
        name = cards.get(picked, {}).get("name", picked)
        if not alternatives:
            # 2026-10-19 (#61): the same cast -> decline -> recast loop as
            # 4 damage at a 7/7 (_prefer_lethal_damage_target): decline once
            # per turn, never while the cast pumps an attacker.
            if not self._decline_no_kill_spell(game_state, name, f"-{amount}/-{amount}"):
                return chosen
            return [DECLINE_DECISION]
        best = max(alternatives)
        logger.warning(
            "Retargeting: -%d/-%d does not kill %s; %s dies instead", amount, amount, name, best[3]
        )
        return [best[2]]

    def _gate_harmful_llm_target_picks(
        self,
        decision: Any,
        game_state: dict[str, Any],
        chosen: list[str],
    ) -> list[str]:
        """Override mis-targeted LLM picks (harmful spells on own board or beneficial on enemy).

        Arena's own highlight settles a pick first: a target it marks good
        (Hot) stands, one it marks bad (Cold, or a Role that would replace
        our existing Role) moves to a better candidate unless the model
        justified it. When neither Arena nor the rules text says whether the
        effect helps or hurts, the model's pick stands if the text is
        consistent with it (see _unclassified_pick_reason): 2026-10-18 the
        model's correct Spellbook Vendor, Grand Evolution and Badgermole Cub
        picks were refused only because the answer omitted target_controllers.
        """
        is_harmful = self._decision_source_is_harmful(decision, game_state)
        oracle = self._decision_source_oracle(decision, game_state)
        hints = self._target_highlights(decision, game_state)
        picked_ids = [
            int(str(oid)[4:]) for oid in chosen if str(oid).startswith("tgt:") and str(oid)[4:].isdigit()
        ]
        arena_approves = bool(picked_ids) and all(hints.get(iid) == GOOD_TARGET for iid in picked_ids)
        if not oracle and not arena_approves:
            logger.warning("Declining targets: effect source is unresolved")
            return [DECLINE_DECISION]
        local_seat, controllers = self._battlefield_controllers(game_state)
        if local_seat is None:
            logger.warning("Declining targets: local seat is unknown")
            return [DECLINE_DECISION]
        picked_own = False
        picked_opp = False
        intent = getattr(self, "_last_decision_target_controllers", {})
        exceptions = getattr(self, "_last_decision_unusual_targets", {})
        from arenamcp.self_harm_guard import lethal_friendly_damage

        unsafe = lethal_friendly_damage(
            game_state,
            oracle,
            [option.option_id for option in getattr(decision, "options", ())] or chosen,
            kicked=bool(self._recorded_kick(game_state)),
            justifications={oid: why for oid, why in exceptions.items() if intent.get(oid) == "self"},
        )
        blocked = [oid for oid in chosen if oid in unsafe]
        if blocked:
            trace = getattr(self, "_last_decision_trace", None)
            if isinstance(trace, dict):
                trace["self_harm_guard"] = {oid: unsafe[oid] for oid in blocked}
            logger.warning("Self-harm guard rejected %s", {oid: unsafe[oid] for oid in blocked})
            return self._move_off_bad_targets(
                decision,
                game_state,
                chosen,
                blocked,
                {**hints, **{int(oid[4:]): "Cold" for oid in unsafe}},
            )
        intentional_own = intentional_opp = True
        arena_bad: list[str] = []
        source_card = find_source(game_state, {"instanceId": self._decision_source_instance(game_state)})
        for oid in chosen:
            if not str(oid).startswith("tgt:"):
                continue
            try:
                iid = int(str(oid)[4:])
            except ValueError:
                continue
            ctrl = controllers.get(iid)
            if (
                ctrl is None
                and self._targets_only_own_graveyard(oracle)
                and not self._is_public_permanent(game_state, iid)
            ):
                # 2026-11-20 Wary Zone Guard: Player.log summarized the fetch
                # land's sacrifice, so the land in our graveyard never reached
                # our state. The source can only target cards in our own
                # graveyard, so every candidate Arena offers is ours.
                logger.info("Target %s is outside known zones; source only targets our graveyard", oid)
                ctrl = local_seat
            if ctrl is None:
                logger.warning("Declining target %s: current controller is unknown", oid)
                return [DECLINE_DECISION]
            expected = "self" if ctrl == local_seat else "opponent"
            acknowledged = intent.get(oid)
            if acknowledged is not None and acknowledged != expected:
                logger.warning(
                    "Declining target %s: intended controller %r disagrees with seat %s",
                    oid,
                    acknowledged,
                    ctrl,
                )
                return [DECLINE_DECISION]
            justification = exceptions.get(oid)
            justified = (
                acknowledged == expected and isinstance(justification, str) and bool(justification.strip())
            )
            if acknowledged == expected and self._is_graveyard_exile_target(
                game_state, iid, oracle, card=source_card or None
            ):
                # Oct 24 Veteran Survivor: Arena marks our graveyard Cold even
                # when exiling it advances Survival. This is resource selection,
                # not removal of our board. Keep the explicit controller-aware
                # choice; a separate unusual_targets field is not needed merely
                # because the consumed graveyard card belongs to us.
                continue
            if ctrl != local_seat and effect_mentions_blink(oracle) and not justified:
                # Blink may remove a token or a current attacker, but can also
                # reset an opposing ETB/Saga. Never silently replace that plan
                # with an arbitrary friendly permanent (Fenrir -> Signet).
                self._decline_reason = (
                    "Opponent blink needs explicit controller and unusual-target justification; "
                    "returning during our turn does not prevent its next-turn attack"
                )
                logger.warning("Declining opponent blink %s: %s", oid, self._decline_reason)
                return [DECLINE_DECISION]
            hint = hints.get(iid, "")
            # A Cold hint describes the target, not the payoff to the caster.
            # Preserve a deliberate pick for a real entry payoff when every
            # candidate is opposing. Never infer that payoff from a future permanent.
            if ctrl != local_seat and not justified:
                aura = next(
                    (
                        c
                        for c in game_state.get("stack") or []
                        if c.get("instance_id") == self._decision_source_instance(game_state)
                        and c.get("object_kind") != "ABILITY"
                    ),
                    {},
                )
                if aura_entry_payoff(aura) and all(
                    controllers.get(i) == ctrl for i in self._slot_candidates(decision, iid)
                ):
                    continue
            if highlight_is_bad(hint) and not justified:
                arena_bad.append(oid)
                continue
            if hint == GOOD_TARGET:
                continue  # Arena's verdict outranks our reading of the text.
            if is_harmful is None and acknowledged != expected:
                why = self._unclassified_pick_reason(decision, iid, ctrl == local_seat, controllers, oracle)
                if not why:
                    logger.warning(
                        "Declining unclassified target %s: the effect's polarity is unknown and its text "
                        "could %s %s permanent",
                        oid,
                        "hurt" if ctrl == local_seat else "help",
                        "our own" if ctrl == local_seat else "the opponent's",
                    )
                    trace = getattr(self, "_last_decision_trace", None)
                    if isinstance(trace, dict):
                        trace["ambiguous_target_pick"] = list(chosen)
                    return [DECLINE_DECISION]
                logger.info("Keeping unclassified target %s: %s", oid, why)
                continue
            if ctrl == local_seat:
                picked_own = True
                intentional_own = intentional_own and justified
            elif ctrl is not None:
                picked_opp = True
                intentional_opp = intentional_opp and justified

        if arena_bad:
            return self._move_off_bad_targets(decision, game_state, chosen, arena_bad, hints)

        if is_harmful and picked_own and not intentional_own:
            override = self._targeting_fallback_pick(decision, game_state)
            if override:
                logger.warning(f"Overriding harmful LLM target pick {chosen} (own permanent) with {override}")
                return override

        if is_harmful is False and picked_opp and not intentional_opp:
            if effect_mentions_harm(self._decision_source_oracle(decision, game_state)):
                # Moving a pick onto our own board needs an unambiguous
                # benefit; damage/removal wording anywhere means it isn't.
                logger.warning(
                    "Keeping LLM target pick %s (opponent permanent): the effect is not cleanly "
                    "beneficial, so it is not moved onto our own permanent",
                    chosen,
                )
                return chosen
            override = self._targeting_fallback_pick(decision, game_state)
            if override:
                logger.warning(
                    f"Overriding beneficial LLM target pick {chosen} (opponent permanent) with {override}"
                )
                return override

        return chosen

    @staticmethod
    def _targets_only_own_graveyard(oracle: str) -> bool:
        """True when every target in the source text is a card in our graveyard."""
        text = re.sub(r"<[^>]+>", "", str(oracle or "")).lower()
        clauses = re.findall(r"\btargets?\b.*?(?=\btargets?\b|[.;\n]|$)", text)
        return bool(clauses) and all(re.search(r"\b(?:from|in) your graveyard\b", c) for c in clauses)

    @staticmethod
    def _is_public_permanent(game_state: dict[str, Any], instance_id: int) -> bool:
        zones = game_state.get("zones") or {}
        return any(
            isinstance(c, dict) and _as_int(c.get("instance_id")) == instance_id
            for zone in ("battlefield", "stack")
            for c in game_state.get(zone, zones.get(zone, [])) or []
        )

    @staticmethod
    def _is_graveyard_exile_target(
        game_state: dict[str, Any],
        instance_id: int,
        oracle: str,
        *,
        card: dict[str, Any] | None = None,
    ) -> bool:
        """Known graveyard resource selection, not battlefield self-removal."""
        zones = game_state.get("zones") or {}
        graveyard = game_state.get("graveyard", zones.get("graveyard", [])) or []
        if not any(isinstance(c, dict) and _as_int(c.get("instance_id")) == instance_id for c in graveyard):
            return False
        # Do not let stale duplicate zone data exempt a live permanent.
        if any(
            isinstance(c, dict) and _as_int(c.get("instance_id")) == instance_id
            for c in game_state.get("battlefield", zones.get("battlefield", [])) or []
        ):
            return False
        return exiles_graveyard_card(card, oracle, game_state)

    @staticmethod
    def _unclassified_pick_reason(
        decision: Any,
        instance_id: int,
        own: bool,
        controllers: dict[int, int | None],
        oracle: str,
    ) -> str:
        """Why the model's pick is consistent with an effect of unknown polarity ("" when it is not).

        Our own permanent is fine when nothing in the text can hurt it, or
        when the card itself aims at a permanent we control and the slot
        offers nothing else (Smell Fear: "target creature you control fights
        ..."). An opponent's permanent is fine when nothing in the text can
        help it. Text that could do either stays a decline.
        """
        slot = ActionPlanner._slot_candidates(decision, instance_id)
        sides = [controllers.get(candidate) for candidate in slot]
        own_side = controllers.get(instance_id)
        forced = bool(slot) and all(side is not None and side == own_side for side in sides)
        if own:
            if not effect_mentions_harm(oracle):
                return "nothing in the effect can hurt our own permanent"
            if forced and names_a_target_you_control(oracle):
                return "the card aims this target at a permanent we control"
            return ""
        # Mixed pump/bite effects help our first target and damage the
        # opponent-only second slot. Do not attribute the friendly buff to
        # that opponent merely because both clauses share a spell.
        sentences = re.split(r"[.\n]", oracle.replace("’", "'"))
        if (
            forced
            and any(
                re.search(
                    r"\bdeals? damage equal to its power to target creature you (?:don't|do not) control\b",
                    sentence,
                    re.IGNORECASE,
                )
                for sentence in sentences
            )
            and all(
                not effect_mentions_benefit(sentence) or names_a_target_you_control(sentence)
                for sentence in sentences
            )
        ):
            return "the opponent-only target receives damage; the benefit targets our creature"
        if not effect_mentions_benefit(oracle):
            return "nothing in the effect can help the opponent's permanent"
        return ""

    def _move_off_bad_targets(
        self,
        decision: Any,
        game_state: dict[str, Any],
        chosen: list[str],
        bad: list[str],
        hints: dict[int, str],
    ) -> list[str]:
        """Replace picks Arena marks bad with the best candidate it does not, in the same slot.

        2026-10-18 20:48:38 and 20:49:09: Spellbook Vendor's Sorcerer Role went
        to Spellbook Vendor itself twice, though Arena marked it ReplaceRole
        (it already wore our Sorcerer Role, so the new one only replaced it);
        the user put the Role on Veteran Survivor instead.
        """
        local_seat, controllers = self._battlefield_controllers(game_state)
        is_harmful = self._decision_source_is_harmful(decision, game_state)
        oracle = self._decision_source_oracle(decision, game_state)
        powers = {
            _as_int(card.get("instance_id")): _as_int(card.get("power"))
            for card in game_state.get("battlefield", []) or []
            if isinstance(card, dict)
        }
        kept = [oid for oid in chosen if oid not in bad]
        for oid in bad:
            iid = int(str(oid)[4:])
            own = controllers.get(iid) == local_seat
            alternatives = []
            for candidate in self._slot_candidates(decision, iid):
                cid = f"tgt:{candidate}"
                if cid in chosen or cid in kept or highlight_is_bad(hints.get(candidate)):
                    continue
                ctrl = controllers.get(candidate)
                if ctrl is None:
                    continue
                if is_harmful is True and ctrl == local_seat and hints.get(candidate) != GOOD_TARGET:
                    continue
                if is_harmful is False and ctrl != local_seat and hints.get(candidate) != GOOD_TARGET:
                    continue
                if (
                    is_harmful is None
                    and hints.get(candidate) != GOOD_TARGET
                    and not self._unclassified_pick_reason(
                        decision, candidate, ctrl == local_seat, controllers, oracle
                    )
                ):
                    continue
                alternatives.append(
                    (
                        hints.get(candidate) == GOOD_TARGET,
                        (ctrl == local_seat) == own,
                        powers.get(candidate, 0),
                        cid,
                    )
                )
            if alternatives:
                kept.append(max(alternatives)[3])
            elif hints.get(iid) == "ReplaceRole":
                # A fresh Role on the same creature gains nothing but loses
                # nothing either; with no other candidate it beats stalling.
                kept.append(oid)
        names = {
            f"tgt:{iid}": card.get("name") or iid for iid, card in self._target_objects(game_state).items()
        }
        moved = ", ".join(f"{names.get(oid, oid)} ({hints.get(int(str(oid)[4:]))})" for oid in bad)
        if kept and expand_target_selection(decision, kept):
            logger.warning("Retargeting: Arena marks %s a bad target; choosing %s instead", moved, kept)
            self._note_target_choice(
                kept,
                f"Arena marks {moved} a poor target, so "
                + ", ".join(str(names.get(oid, oid)) for oid in kept)
                + " gets it instead.",
            )
            return kept
        choice = self._no_targets_or_decline(decision) if not kept else [DECLINE_DECISION]
        logger.warning("Arena marks %s a bad target and no better candidate exists: %s", moved, choice)
        if choice == [NO_TARGETS_DECISION]:
            self._note_target_choice([], f"Arena marks {moved} a poor target; choosing none.")
        return choice

    def _targeting_fallback_pick(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        """Controller-aware fallback for SelectTargets when the LLM failed.

        When the source spell is harmful, prefer the opponent's biggest threat.
        When it is beneficial (e.g. Feather of Flight), prefer our own biggest creature
        and NEVER buff the opponent's creatures.
        """
        candidates: list[int] = []
        for o in decision.options:
            if o.option_id.startswith("tgt:"):
                try:
                    candidates.append(int(o.option_id[4:]))
                except ValueError:
                    continue
        if not candidates:
            return []

        local_seat, controllers = self._battlefield_controllers(game_state)
        if local_seat is None:
            return []

        battlefield: dict[int, dict[str, Any]] = {}
        for card in game_state.get("battlefield", []) or []:
            try:
                iid = int(card.get("instance_id") or 0)
            except (TypeError, ValueError):
                continue
            if iid:
                battlefield[iid] = card

        def _power(iid: int) -> int:
            try:
                return int(battlefield.get(iid, {}).get("power") or 0)
            except (TypeError, ValueError):
                return 0

        # Arena's verdict first: the targets it marks good (Hot) are the good
        # ones for this effect, whichever side they are on; never one it
        # marks bad (Cold / ReplaceRole) while another candidate is not.
        hints = self._target_highlights(decision, game_state)
        good = [
            iid for iid in candidates if hints.get(iid) == GOOD_TARGET and controllers.get(iid) is not None
        ]
        harmful_opt = self._decision_source_is_harmful(decision, game_state)
        if not good and harmful_opt is None:
            return self._unclassified_fallback_pick(
                decision, game_state, candidates, controllers, hints, _power
            )
        harmful = harmful_opt
        if any(not highlight_is_bad(hints.get(iid)) for iid in candidates):
            candidates = [iid for iid in candidates if not highlight_is_bad(hints.get(iid))]

        own = [iid for iid in candidates if controllers.get(iid) == local_seat]
        theirs = [iid for iid in candidates if controllers.get(iid) not in (None, local_seat)]

        if good:
            doomed = self._unpayable_ward_targets(decision, game_state)
            pool = sorted(good, key=lambda iid: (f"tgt:{iid}" in doomed, -_power(iid)))
        elif harmful:
            if not theirs and own:
                choice = self._no_targets_or_decline(decision)
                logger.warning(
                    "Targeting fallback: harmful source with only own permanents as candidates — %s",
                    "choosing no (more) targets"
                    if choice == [NO_TARGETS_DECISION]
                    else "declining instead of sacrificing one",
                )
                if choice == [NO_TARGETS_DECISION]:
                    self._note_target_choice([], "Only our own permanents are left to target; choosing none.")
                return choice
            # Prefer targets whose ward we can pay (or that have none).
            doomed = self._unpayable_ward_targets(decision, game_state)
            pool = sorted(theirs, key=lambda iid: (f"tgt:{iid}" in doomed, -_power(iid)))
        else:
            if not own and theirs:
                logger.warning(
                    "Targeting fallback: beneficial source with only opponent "
                    "permanents as candidates — declining to avoid buffing enemy"
                )
                return [DECLINE_DECISION]
            if own and effect_mentions_harm(self._decision_source_oracle(decision, game_state)):
                logger.warning(
                    "Targeting fallback: the effect is not cleanly beneficial — not aiming it at our own permanent blind"
                )
                return []
            pool = sorted(own, key=_power, reverse=True)
        if not pool:
            return []
        n = max(1, int(decision.min_select or 1))
        picked = [f"tgt:{iid}" for iid in pool[:n]]
        return picked if expand_target_selection(decision, picked) else [DECLINE_DECISION]

    def _unclassified_fallback_pick(
        self,
        decision: Any,
        game_state: dict[str, Any],
        candidates: list[int],
        controllers: dict[int, int | None],
        hints: dict[int, str],
        power: Any,
    ) -> list[str]:
        """Blind pick for an effect neither Arena nor its text classifies ([] when unsafe).

        Each required slot takes its biggest candidate when the slot offers
        one side only and the text is consistent with that side
        (_unclassified_pick_reason); optional slots stay empty. Anything
        else is left to the player.
        """
        oracle = self._decision_source_oracle(decision, game_state)
        if not oracle:
            return []
        local_seat = self._battlefield_controllers(game_state)[0]
        slots = list(getattr(decision, "slots", ()) or ())
        if not slots:
            slots = [None]
        picked: list[str] = []
        for slot in slots:
            needs = max(1, int(decision.min_select or 1)) if slot is None else slot.needs
            if needs <= 0:
                continue
            ids = list(slot.candidate_ids) if slot is not None else list(candidates)
            usable = [
                iid
                for iid in ids
                if not highlight_is_bad(hints.get(iid)) and controllers.get(iid) is not None
            ]
            sides = {controllers.get(iid) == local_seat for iid in usable}
            if len(sides) != 1 or any(controllers.get(iid) is None for iid in ids):
                return []
            pool = sorted(usable, key=power, reverse=True)[:needs]
            if len(pool) < needs or any(
                not self._unclassified_pick_reason(
                    decision, iid, controllers.get(iid) == local_seat, controllers, oracle
                )
                for iid in pool
            ):
                return []
            picked.extend(f"tgt:{iid}" for iid in pool)
        if not picked:
            return self._no_targets_or_decline(decision) if decision.selection_is_valid([]) else []
        logger.info("Targeting fallback: unclassified effect, one-sided candidates — picking %s", picked)
        return picked if expand_target_selection(decision, picked) else []

    @staticmethod
    def _no_targets_or_decline(decision: Any) -> list[str]:
        """Answer an optional SelectTargets with no (more) targets, else decline.

        A cancellable request with nothing selected yet is a cast or activation
        in progress: cancelling keeps the card and the mana. Triggers cannot be
        cancelled (Seasoned Cryomancer's stun, AllowCancel_No), and a request
        that already holds a target only needs its selection committed — what
        the user did by hand at 17:48:41 on 2026-10-06.
        """
        if not decision.selection_is_valid([]):
            return [DECLINE_DECISION]
        if decision.can_cancel and not any(slot.selected for slot in decision.slots):
            return [DECLINE_DECISION]
        return [NO_TARGETS_DECISION]

    def _note_target_choice(self, option_ids: list[str], reason: str) -> None:
        """Narrate a deterministic target override instead of the model's stale reason."""
        self._last_decision_option_ids = option_ids
        self._last_decision_reasoning = reason
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["target_override"] = reason

    def _refresh_fallback_target_reasoning(
        self, decision: Any, game_state: dict[str, Any], picked: list[str]
    ) -> None:
        """Record the fallback's target as an unconfirmed proposal for later reasoning.

        A cancelled target step leaves no completed decision record; without
        any record the attack step inherits a plan nobody played (2026-11-11
        T9: the cast said "Strike to the face", the fallback aimed at a
        creature, and nothing recorded the divergence). But the fallback pick
        is only a proposal — this planner call may be discarded before any
        bridge submission (cancelled backend, request change), so the record
        must never state a resolved effect. It is stored as proposed /
        unconfirmed intent, and a later cancellation of the same source marks
        it cancelled — no effect.
        """
        cancel_event = getattr(self, "_decision_cancel_event", None)
        if cancel_event is not None and cancel_event.is_set():
            return  # superseded: the caller discards it, memory must not keep it
        by_id = {str(option.option_id): option for option in decision.options}
        names: list[str] = []
        for option_id in picked:
            label = str(getattr(by_id.get(str(option_id)), "label", "") or "")
            if label and label not in names:
                names.append(label)
        if not names:
            return
        spell = str(getattr(decision, "source_label", "") or "").strip() or "the spell"
        reasoning = (
            f"Proposed (unconfirmed): {spell} aimed at {' and '.join(names)}; no submission confirmed."
        )
        try:
            self._memory().record(
                game_state,
                decision,
                picked,
                reasoning,
                model_unavailable=getattr(self, "last_llm_failure", "") == "unavailable",
                outcome=PROPOSED,
            )
        except Exception as error:  # memory never blocks a decision
            logger.debug("decision memory skipped: %s", error)
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["target_refresh"] = reasoning
        logger.warning("typed-decision: fallback target proposal (unconfirmed): %s", reasoning)

    def _unpayable_ward_targets(self, decision: Any, game_state: dict[str, Any]) -> dict[str, str]:
        """Opposing target options whose ward we cannot pay, mapped to why.

        Mana is what stays untapped once the source is paid for: a spell is
        targeted before its cost is paid, a trigger's cost is already paid.
        """
        try:
            return self._find_unpayable_ward_targets(decision, game_state)
        except Exception as error:  # ward awareness must never break targeting
            logger.debug("ward check skipped: %s", error)
            return {}

    def _find_unpayable_ward_targets(self, decision: Any, game_state: dict[str, Any]) -> dict[str, str]:
        local_seat, controllers = self._battlefield_controllers(game_state)
        if local_seat is None:
            return {}
        battlefield = {
            _as_int(card.get("instance_id")): card
            for card in game_state.get("battlefield", []) or []
            if isinstance(card, dict)
        }
        source = self._target_objects(game_state).get(self._decision_source_instance(game_state))
        mana = targeting_mana(game_state, source)
        doomed: dict[str, str] = {}
        for option in decision.options:
            iid = _as_int(str(option.option_id)[4:]) if str(option.option_id).startswith("tgt:") else 0
            card = battlefield.get(iid)
            if card is None or controllers.get(iid) in (None, local_seat):
                continue
            ward = ward_of(card)
            if ward is not None and ward_payable(ward, game_state, mana, local_seat) is False:
                mana_text = f" with {mana} mana available" if ward.mana is not None else ""
                doomed[option.option_id] = f"{card.get('name') or iid} has {ward.label}{mana_text}"
        return doomed

    def _avoid_unpayable_ward_targets(
        self, decision: Any, game_state: dict[str, Any], chosen: list[str]
    ) -> list[str]:
        """Never aim at a permanent whose ward we cannot pay; ward counters the whole effect.

        2026-10-06 17:48 (bug_20261006_174855): Seasoned Cryomancer's stun went
        at Unflinching Hortimancer (Ward {1}) with every land tapped, so the
        ward trigger countered it. Prefer another legal enemy target; with none
        left, answer an optional request with no targets (or cancel a cast in
        progress). A required target keeps the existing choice.
        """
        doomed = self._unpayable_ward_targets(decision, game_state)
        dropped = [oid for oid in chosen if oid in doomed]
        if not dropped:
            return chosen
        kept = [oid for oid in chosen if oid not in doomed]
        if self._decision_source_is_harmful(decision, game_state) is True:
            local_seat, controllers = self._battlefield_controllers(game_state)
            power = {
                _as_int(card.get("instance_id")): _as_int(card.get("power"))
                for card in game_state.get("battlefield", []) or []
                if isinstance(card, dict)
            }
            spare = [
                option.option_id
                for option in decision.options
                if str(option.option_id).startswith("tgt:")
                and option.option_id not in chosen
                and option.option_id not in doomed
                and controllers.get(_as_int(option.option_id[4:])) not in (None, local_seat)
            ]
            spare.sort(key=lambda oid: power.get(_as_int(oid[4:]), 0), reverse=True)
            kept += spare[: len(dropped)]
        why = "; ".join(doomed[oid] for oid in dropped)
        reason = f"{why}, which would counter the whole effect."
        if kept and expand_target_selection(decision, kept):
            logger.warning("Ward: %s — targeting %s instead of %s", why, kept, chosen)
            self._note_target_choice(kept, reason)
            return kept
        if not kept and decision.selection_is_valid([]):
            answer = self._no_targets_or_decline(decision)
            logger.warning(
                "Ward: %s — %s instead of %s",
                why,
                "choosing no targets" if answer == [NO_TARGETS_DECISION] else "cancelling",
                chosen,
            )
            if answer == [NO_TARGETS_DECISION]:
                self._note_target_choice([], reason)
            return answer
        logger.info("Ward: %s, but the target is required; keeping %s", why, chosen)
        return chosen

    _DECISION_MAX_TOKENS = 2048
    # Budget for a critical typed decision (removal, spending a plan card):
    # high reasoning effort needs room to think; Arena's priority timer allows it.
    _CRITICAL_DECISION_BUDGET_S = 15.0
    # A hedge leg still running this long past its budget is abandoned.
    _HEDGE_GRACE_S = 2.0
    # Legacy tuning hook, no longer consulted. A usable answer never waits
    # for a second opinion, even when the opponent is within lethal reach.
    _HIGH_AFTER_LOW_S = 0.0
    # A DOUBTED low answer used to wait out the whole high budget (15 s + 2 s
    # grace) and was then set aside to the board-math fallback anyway — the
    # 20:23/20:41 stalls of ledger #222 burned exactly that on windows whose
    # deterministic answer was computable at once. The high leg now gets this
    # much longer after the low one; past it the second look hands over at
    # once. High answers land p50 ~9.5 s when they finish at all, so a high
    # arriving more than 6 s after its low rarely lands inside Arena's
    # patience either.
    _DOUBT_AFTER_LOW_S = 6.0

    def _hedged_decision(
        self,
        ask: Callable[..., str],
        parse: Callable[[str], tuple[dict, list[str]]],
        message: str,
        normal_budget: float,
        low_agrees: Callable[[list[str], dict], str] | None = None,
        low_doubt: Callable[[list[str], dict], str] | None = None,
        patient: bool = False,
        high_budget: float | None = None,
    ) -> tuple[dict, list[str]]:
        """A critical decision: the high-effort call and the normal low-effort one, at once.

        2026-10-18 14:31-14:33 (shared-GPU load): 4 of 5 high-effort calls ran
        out their 15 s with no content and board math played the turn's key
        spells, while low-effort calls in the same window finished in ~6 s
        (p50 2.5 s; high p50 9.5 s when it finishes). The first usable answer
        wins; a failed or specifically doubted answer leaves the other leg a
        chance. The loser is cancelled (its socket
        shut down). The autopilot's request-changed cancel event stops both legs.

        A usable low answer returns immediately, including within lethal reach.
        ``low_agrees`` can confirm the board-math line's own play or target.
        Two independent ways to the same play leave the high leg nothing to add. A low answer that
        ``low_doubt`` questions (face burn the line search rates below its best
        line, a false lethal claim: :meth:`_second_look_concerns`) waits for
        the high leg for the bounded doubt allowance instead, and without a high answer the
        decision fails over to the caller's board-math fallback
        (:class:`SecondLookError`) rather than firing it. ``patient`` is retained
        for diagnostic compatibility; it never extends a wait. Lethal proximity
        alone is not evidence that a completed answer needs another opinion.
        """
        outer = getattr(self, "_decision_cancel_event", None)
        # Cancellation can preserve a completed leg before the normal
        # winner path runs; its diagnostics must already be initialized.
        trace = getattr(self, "_last_decision_trace", None)
        legs = {
            "high": ("high", high_budget or self._CRITICAL_DECISION_BUDGET_S),
            "low": (None, normal_budget),
        }
        cancels = {leg: threading.Event() for leg in legs}
        results: dict[str, tuple[str, Any, float]] = {}
        changed = threading.Condition()
        started = time.monotonic()

        def run(leg: str) -> None:
            effort, budget = legs[leg]
            try:
                outcome = ("ok", parse(ask(message, effort=effort, budget=budget, cancel_event=cancels[leg])))
            except Exception as error:  # reported to the waiter below
                outcome = ("error", error)
            with changed:
                results[leg] = (*outcome, (time.monotonic() - started) * 1000.0)
                changed.notify_all()

        for leg in legs:
            threading.Thread(target=run, args=(leg,), daemon=True, name=f"decision-hedge-{leg}").start()

        def ok(leg: str) -> bool:
            return leg in results and results[leg][0] == "ok"

        def wait_until(deadline: float, done: Callable[[], bool]) -> None:
            with changed:
                while not done():
                    if outer is not None and outer.is_set():
                        for event in cancels.values():
                            self._mark_and_set_cancel(event, "request_changed")
                        # Ledger #226(b): a leg that already finished holds a
                        # valid answer to THIS window — the request changed
                        # underneath it, not the options. Return it (the
                        # caller's superseded path decides) instead of
                        # discarding a completed model call.
                        ready = "high" if ok("high") else "low" if ok("low") else None
                        if ready is not None:
                            if isinstance(trace, dict):
                                trace["hedge"] = {
                                    "winner": ready,
                                    "why": "request changed with the answer already ready",
                                }
                            return
                        raise LLMUnavailableError("decision cancelled: the request changed")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    changed.wait(min(0.05, remaining))

        high_deadline = started + legs["high"][1] + self._HEDGE_GRACE_S
        # The first valid answer, or the high leg finishing (or out of time).
        wait_until(high_deadline, lambda: ok("high") or ok("low") or "high" in results)
        agreed = doubt = ""
        if ok("low") and not ok("high"):
            low_data, low_ids = results["low"][1]
            high_pending = "high" not in results
            if low_agrees is not None and high_pending:
                try:
                    agreed = low_agrees(low_ids, low_data) or ""
                except Exception as error:  # never block a decision on the check
                    logger.debug("hedge agreement check failed: %s", error)
            if not agreed and low_doubt is not None:
                try:
                    doubt = low_doubt(low_ids, low_data) or ""
                except Exception as error:  # never block a decision on the check
                    logger.debug("hedge doubt check failed: %s", error)
            if doubt and high_pending:
                logger.info(
                    "typed-decision hedge: the low answer %s waits for high effort (%s)", low_ids, doubt
                )
                # Ledger #222: bounded, not the whole high budget — past this
                # the second look hands over to the board-math fallback at
                # once instead of stalling the window and discarding anyway.
                doubt_deadline = min(high_deadline, time.monotonic() + self._DOUBT_AFTER_LOW_S)
                wait_until(doubt_deadline, lambda: "high" in results)
            elif not doubt:
                self._mark_and_set_cancel(cancels["high"], "hedge_loser")
                why = (
                    f"high not awaited: the low answer is the board-math play, {agreed}"
                    if agreed
                    else "usable low answer; high not waited for"
                )
                logger.info("typed-decision hedge: low won in %.0f ms (%s)", results["low"][2], why)
                if isinstance(trace, dict):
                    trace["hedge"] = {
                        "winner": "low",
                        "low_ms": round(results["low"][2]),
                        "wait_after_low_ms": 0,
                        "patient": patient,
                        "why": why[:160],
                    }
                return low_data, low_ids
        if ok("high"):
            self._mark_and_set_cancel(cancels["low"], "hedge_loser")
            high, low = results["high"], results.get("low")
            if low is not None and low[0] == "ok":
                same = low[1][1] == high[1][1]
                note = f" (low: {'the same' if same else low[1][1]} at {low[2]:.0f} ms)"
            else:
                note = ""
            logger.info("typed-decision hedge: high won in %.0f ms%s", high[2], note)
            if isinstance(trace, dict):
                trace["hedge"] = {
                    "winner": "high",
                    "high_ms": round(high[2]),
                    "patient": patient,
                }
                if low is not None and low[0] == "ok":
                    trace["hedge"].update(
                        low_ms=round(low[2]),
                        same_choice=low[1][1] == high[1][1],
                        wait_after_low_ms=round(max(0.0, high[2] - low[2])),
                    )
            return high[1]
        self._mark_and_set_cancel(
            cancels["high"],
            "request_changed" if (outer is not None and outer.is_set()) else "timeout",
        )
        if not ok("low"):
            wait_until(started + legs["low"][1] + self._HEDGE_GRACE_S, lambda: "low" in results)
        high, low = results.get("high"), results.get("low")
        if doubt and low is not None and low[0] == "ok":
            if outer is not None and outer.is_set():
                # The request changed mid-hedge: hand the completed answer up
                # (the caller's superseded path owns it) instead of failing
                # over to a fallback for a window that is already gone.
                logger.info(
                    "typed-decision hedge: request changed; the doubted low answer %s stands", low[1][1]
                )
                if isinstance(trace, dict):
                    trace["hedge"] = {
                        "winner": "low",
                        "low_ms": round(low[2]),
                        "why": "request changed; the doubted low answer stands",
                    }
                return low[1]
            why = f"high: {high[1]}" if high is not None else "high: no answer in time"
            logger.info("typed-decision hedge: low answer %s set aside (%s; %s)", low[1][1], doubt, why)
            if isinstance(trace, dict):
                trace["hedge"] = {
                    "winner": "none",
                    "low_ms": round(low[2]),
                    "why": f"set aside: {doubt}"[:160],
                }
            raise SecondLookError(f"low answer set aside ({doubt}); {why}")
        if low is not None and low[0] == "ok":
            if high is not None:
                why = f"high: {high[1]}"
            elif agreed:
                why = f"high not awaited: the low answer is the board-math play, {agreed}"
            elif time.monotonic() < high_deadline:
                waited = time.monotonic() - started - low[2] / 1000.0
                why = f"high: no answer {waited:.1f} s after it, not waited for"
            else:
                why = "high: no answer in time"
            logger.info("typed-decision hedge: low won in %.0f ms (%s)", low[2], why)
            if isinstance(trace, dict):
                trace["hedge"] = {"winner": "low", "low_ms": round(low[2]), "why": why[:160]}
            return low[1]
        self._mark_and_set_cancel(
            cancels["low"],
            "request_changed" if (outer is not None and outer.is_set()) else "timeout",
        )
        errors = [r[1] for r in (high, low) if r is not None and r[0] == "error"]
        slow = next((e for e in errors if is_time_budget_error(e)), None)
        if slow is not None or len(errors) < 2:
            raise slow if slow is not None else TimeoutError("decision hedge: no answer in time")
        raise errors[0]

    def _llm_decision_options(self, decision: Any, game_state: dict[str, Any]) -> list[str]:
        # Direct callers deliberately request model reasoning and its semantic
        # safeguards. Forced action handling belongs to the public filtered path.
        from arenamcp.decision_clock import model_deadline as arena_model_deadline

        # Include prompt/search preparation in the Arena deadline, including
        # snapshots whose live bridge timers carry no wall-clock timestamp.
        arena_deadline = arena_model_deadline(game_state)
        if arena_deadline is not None and arena_deadline <= time.monotonic():
            raise concurrent.futures.TimeoutError("Arena clock reserved for safe default")
        # Circuit open: fail before formatting a 25k-character prompt, so the
        # caller's deterministic pick lands at once instead of after 12 s.
        if llm_circuit_open(getattr(self, "_backend", None)):
            raise LLMUnavailableError("model server unavailable (circuit open)")
        self._last_llm_asked = True
        # Tags and LINES read the snapshot the guards assess (one search, cached).
        line_state = self._with_live_synergies(game_state)
        line_source, lines_text, unmodelled = self._line_prompt_context(decision, line_state)
        from arenamcp.line_guard import guard_mode, planner_certain_pick

        certainty_mode = guard_mode("planner_certain")
        certain = (
            planner_certain_pick(line_source, decision, line_state)
            if certainty_mode != "off" and not unmodelled
            else None
        )
        if certain is not None and certainty_mode == "on":
            self._last_llm_asked = False
            self._last_decision_option_ids = [certain]
            self._last_decision_reasoning = (
                "Every offered action was evaluated; one surviving line clearly leads."
            )
            self._last_decision_trace = {"policy": "planner_certain", "validated_ids": [certain]}
            return [certain]
        tag_state = line_state
        target_hints = (
            self._target_highlights(decision, game_state) if decision.request_type == "SelectTargets" else {}
        )
        line_tags: dict[str, str] = {}
        # A search/tutor offers library cards: their rules are quoted for this
        # call, and the remaining inventory is listed with them.
        offered_prints, all_bound = _option_prints(decision, game_state)
        game_state = prepare_match_context(
            game_state,
            reveal=offered_prints,
            library=True if decision.request_type in ("Search", "SearchFromGroups") else None,
            compact_decision=True,
            source_ids_complete=all_bound,
        )
        game_state["_option_grp_ids"] = sorted(
            {gid for gid in offered_prints if type(gid) is int and gid > 4}
        )
        # #224: the call-to-call STABLE strategy text (deck strategy, playbook
        # decision rules) leads the message, right after the deck reference, so
        # vLLM's prefix cache matches through it; the per-turn plan facts stay
        # in the volatile tail below.
        source_label = str(getattr(decision, "source_label", "") or "")
        window_request_type = (
            f"{decision.request_type} {source_label}".strip()
            if "mulligan" in source_label.lower()
            else decision.request_type
        )
        stable_strategy = self._stable_strategy_context(game_state, request_type=window_request_type)
        lines = [
            f"PENDING DECISION: {decision.request_type}"
            + (f" (source: {decision.source_label})" if decision.source_label else ""),
            f"Choose at least {decision.min_select} and at most {decision.max_select} option(s).",
            "OPTIONS:",
        ]
        from arenamcp.commander_combat import commander_sacrifice_context
        from arenamcp.tactical_timing import timing_notes

        lines.extend(commander_sacrifice_context(game_state, decision))
        lines.extend(timing_notes(decision, game_state))
        from arenamcp.land_intent import land_payment_notes
        from arenamcp.landfall_order import bluff_land_notes, landfall_fetch_notes, superfluous_bluff_land

        lines.extend(land_payment_notes(decision, game_state))
        lines.extend(landfall_fetch_notes(decision, game_state))
        if any(self._should_hold_bluff_land(o, game_state) for o in decision.options):
            lines.extend(bluff_land_notes(decision, game_state))
        suppress_pass_bluff_tag = any(
            o.payable is not False
            and (o.meta or {}).get("actionType") == "ActionType_Play"
            and superfluous_bluff_land(o, game_state)
            and not self._should_hold_bluff_land(o, game_state)
            for o in decision.options
        )
        lines.extend(getattr(self, "_land_strand_notes", ()))
        from arenamcp.sequence_value import sequence_value_notes, sequence_values

        trigger_memory = getattr(self, "_public_trigger_uses", None)
        trigger_uses = trigger_memory.observe(game_state) if trigger_memory is not None else frozenset()
        public_outcomes = sequence_values(decision, game_state, used_draw_triggers=trigger_uses)
        lines.extend(sequence_value_notes(public_outcomes))
        from arenamcp.fight_outcomes import fight_outcomes

        lines.extend(outcome.reason for outcome in fight_outcomes(decision, game_state))
        if any(o.meta.get("choiceKind") == "selection" for o in decision.options):
            lines.append(
                "CASTING-COST SELECTION: choose only among these offered battlefield creatures, "
                "not the later library-search target. For Harmonize, tapping a creature reduces "
                "generic mana by its power, never the colored requirement. Compare the discount "
                "against that creature's mana ability, blocking and attack value. Don't count a "
                "creature both as tapped for this discount and available to tap for mana. "
                "Choose no creature only if paying without the discount is preferable and affordable."
            )
        if decision.min_weight is not None:
            lines.insert(
                2,
                f"Required total contribution: {decision.min_weight} to {decision.max_weight}. "
                "Sum the selected options' contributions, not their count. "
                "For crew, tap creatures totaling the required power; preserve useful attackers/blockers. "
                "Summoning-sick creatures may crew. Crewing does not let a newly entered Vehicle attack.",
            )
        if decision.request_type in ("SelectFromGroups", "SearchFromGroups"):
            # Bug #203: the generic min/max line alone had the model keep one
            # permanent from a single group of an edict and leave the other
            # group (its own minSelect 1) unanswered.
            from arenamcp.decisions import select_from_groups_note

            group_note = select_from_groups_note(decision)
            if group_note:
                lines.insert(1, group_note)
        for slot in decision.slots:
            lines.insert(
                -1,
                f"Target slot {slot.target_idx}: choose {slot.needs} to "
                f"{max(0, slot.max_targets - slot.selected)} additional targets from "
                + ", ".join(f"tgt:{instance_id}" for instance_id in slot.candidate_ids),
            )
        # #38: without controller labels the model cannot tell its own
        # permanents from the opponent's in a target list (live 2026-07-06:
        # it aimed Utter Insignificance at the user's own Nessian Wanderer).
        local_seat, controllers = self._battlefield_controllers(game_state)
        target_objects = self._target_objects(game_state)
        target_trace = []
        from arenamcp.combat_keywords import is_creature_now
        from arenamcp.play_safety import our_stack_damage

        pending_target_damage = (
            our_stack_damage(game_state, exclude=self._decision_source_instance(game_state)).by_target
            if decision.request_type == "SelectTargets"
            else {}
        )
        if decision.request_type in ("SelectN", "Search"):
            # Arena's prompt text, the card asking with its rules, and a hand
            # loss framed as one (ledger #79: an exile read as a cast).
            from arenamcp.decisions import select_n_note

            selection_note = select_n_note(decision, game_state)
            if selection_note:
                lines.insert(1, selection_note)
        if decision.request_type == "SelectTargets":
            lines.insert(1, f"YOU ARE SEAT {local_seat}; control determines YOURS/opponent, not ownership.")
            lines.append(
                "TARGET AVAILABILITY: Arena's listed target IDs are legal candidates even when their "
                "names or zones are missing from the snapshot. Do not infer that a graveyard is empty "
                "or that no legal target exists from an incomplete zone list. Choose only listed IDs; "
                "option_ids: [] is allowed only when this request permits zero remaining targets."
            )
            lines.insert(
                2,
                "SOURCE EFFECT: "
                + (self._decision_source_oracle(decision, game_state) or "unknown")
                + power_only_note(self._decision_source_oracle(decision, game_state)),
            )
            from arenamcp.activation_damage import target_activation_damage

            activation_damage = target_activation_damage(
                game_state,
                self._decision_source_instance(game_state),
                self._decision_source_oracle(decision, game_state),
            )
            if activation_damage is not None:
                lines.append(
                    f"ACTIVATION DAMAGE: {activation_damage[0]} damage with the current creature count after "
                    "its cost, including any source sacrifice. Responses can change that count before resolution."
                )
            if effect_mentions_blink(self._decision_source_oracle(decision, game_state)):
                lines.append(
                    "BLINK TIMING: Immediate exile-and-return during your turn does not prevent "
                    "that creature attacking on its controller's next turn. Blinking a current "
                    "attacker removes it from combat; an exiled token cannot return. Check ETB "
                    "and Saga resets before helping the opponent. An opponent blink requires "
                    "target_controllers and unusual_target_reasons with a concrete benefit."
                )
            lines.append(
                "For each selected target also return target_controllers keyed by option_id, "
                "with value self or opponent matching its CURRENT controller below. "
                "For deliberately harming your own target or benefiting an opponent, include "
                "unusual_target_reasons keyed by that same option_id explaining the concrete benefit. "
                "Do not call your own creature an opponent's threat. Unknown control is not permission "
                "to infer a side from the card name or deck reference."
            )
        if decision.request_type == "OptionalAction":
            from arenamcp.optional_prompts import prompt_note

            lines.insert(1, prompt_note(decision, game_state))
        if decision.request_type == "SelectN":
            from arenamcp.legend_rule import keep_note as legend_keep_note

            legend_note = legend_keep_note(game_state, decision)
            if legend_note:
                lines.insert(1, legend_note)
            # #313: two triggers from the same source can share a name but
            # have different effects. Retain exact offered ability text.
            offered_ids = {option.option_id for option in decision.options}
            ability_facts = [
                {
                    "option_id": f"sel:{ability.get('instance_id')}",
                    "name": ability.get("name", ""),
                    "ability_text": ability.get("oracle_text", ""),
                }
                for ability in game_state.get("pending_selection_objects", []) or []
                if ability.get("object_kind") == "ABILITY"
                and f"sel:{ability.get('instance_id')}" in offered_ids
            ]
            if ability_facts:
                lines.append("OFFERED TRIGGER FACTS: " + json.dumps(ability_facts, ensure_ascii=False))
        from arenamcp.laelia_strategy import priority_note

        if note := priority_note(decision, game_state):
            lines.append(note)
        commander_ids = {
            card.get("instance_id")
            for card in game_state.get("command", []) or []
            if local_seat is not None and card.get("owner_seat_id") == local_seat
        }
        land_drop = decision.request_type == "ActionsAvailable" and untapped_land_drop(
            game_state, decision.options
        )
        battlefield_by_id = {
            _as_int(card.get("instance_id")): card for card in game_state.get("battlefield", []) or []
        }
        ward_mana = None
        if decision.request_type == "SelectTargets":
            ward_mana = targeting_mana(
                game_state, target_objects.get(self._decision_source_instance(game_state))
            )
        warded_targets = False
        shared_payment_note = sum(o.payable is True for o in decision.options) > 1
        if shared_payment_note:
            lines.insert(
                lines.index("OPTIONS:"),
                "Arena's payable tags override estimates from visible lands or commander tax.",
            )
        for o in decision.options:
            note = ""
            label = o.label
            if o.payable is False:
                note = "  [cannot auto-pay — do not pick]"
            elif o.payable is True:
                note = "  [Arena confirms payable now]"
                if not shared_payment_note:
                    note += " (overrides estimates from visible lands or commander tax)"
            if line_source is not None and o.payable is not False:
                if not (suppress_pass_bluff_tag and o.option_id == "pass"):
                    tag = self._line_tag(line_source, o, tag_state, unmodelled)
                    if tag:
                        note += f"  {tag}"
                        line_tags[o.option_id] = tag
            if o.meta.get("actionType") == "ActionType_Cast" and o.meta.get("instanceId") in commander_ids:
                note += "  [YOUR COMMANDER — command zone]"
            if "weight" in o.meta:
                note += f"  [contribution: {o.meta['weight']}]"
            action_kind = (o.meta.get("actionType") or "").removeprefix("ActionType_")
            if o.payable is not False and (action_kind in SPELL_CAST_TYPES or action_kind == "Activate"):
                note += creature_payment_note(o.meta.get("autoTapActions"), battlefield_by_id, local_seat)
            if o.meta.get("actionType") in LAND_PLAY_ACTION_TYPES:
                note += channel_land_note(find_source(game_state, o.meta) or {})
            source_card = (
                find_source(game_state, o.meta) or {}
                if o.meta.get("actionType") == "ActionType_Cast" or action_kind in SPELL_CAST_TYPES
                else {}
            )
            if (
                source_card
                and o.payable is not False
                and "{X}" in str(source_card.get("mana_cost") or "").upper()
            ):
                max_x = self._payable_cast_max_x(game_state, source_card, o)
                if max_x == 0:
                    note += (
                        "  [X spell: max affordable X=0 right now — X-scaled effects produce 0; "
                        "cast only if a non-X effect or cast trigger is worth it]"
                    )
                elif max_x is not None:
                    note += f"  [X spell: max affordable X={max_x} right now]"
            if o.meta.get("actionType") == "ActionType_Cast":
                from arenamcp.legend_rule import cast_note as legend_cast_note

                if payoff := aura_entry_payoff(source_card):
                    offered = [
                        str(target_objects.get(i, {}).get("name") or f"object {i}")
                        for i in offered_target_ids(o.meta)
                    ]
                    if offered:
                        note += f" [Arena enchant candidates: {', '.join(offered)}. On entry you {payoff.removeprefix('you ')}; weigh the effect on the host.]"
                from arenamcp.entry_damage import entry_damage_note

                note += entry_damage_note(source_card, game_state)
                note += legend_cast_note(game_state, source_card)
                note += combat_cast_note(game_state, source_card)
                note += trick_timing_note(game_state, source_card)
                note += graveyard_flashback_note(game_state, source_card, o.meta)
                note += linked_cast_note(game_state, o.meta)
                note += ward_cast_note(game_state, o.meta, land_drop=land_drop)
                note += power_only_note(source_card.get("oracle_text"))
                note += shrink_note(game_state, source_card, activation=False)
            if decision.request_type == "CastingTimeOptions":
                note += power_only_note(label)
                note += loot_mode_note(label, game_state)
            if o.meta.get("actionType") == "ActionType_Activate":
                source = find_source(game_state, o.meta)
                note += shrink_note(game_state, source, activation=True, metadata=o.meta)
                activate_facts: dict[str, Any] = {
                    "manaCost": o.meta.get("manaCost"),
                    "source_tapped": source.get("is_tapped"),
                    "turn_entered_battlefield": source.get("turn_entered_battlefield"),
                    "current_card_types": source.get("card_types"),
                    "payment_taps_source": any(
                        payment.get("instanceId") == source.get("instance_id")
                        for payment in o.meta.get("autoTapActions") or []
                    ),
                }
                _turn = game_state.get("turn") or {}
                _phase = str(_turn.get("phase") or "").lower()
                _step = str(_turn.get("step") or "").lower()
                _is_creature = bool(source) and (
                    "CardType_Creature" in (source.get("card_types") or [])
                    or "creature" in str(source.get("type_line") or "").lower()
                )
                if _is_creature and ("combat" in _phase or "combat" in _step or "declare" in _step):
                    is_atk = bool(source.get("is_attacking"))
                    is_blk = bool(source.get("is_blocking"))
                    blocked_by = source.get("blocked_by") or []
                    post_blocks = any(
                        tok in _step
                        for tok in ("declareblock", "combatdamage", "firststrikedamage", "endcombat")
                    )
                    activate_facts["is_attacking"] = is_atk
                    if is_atk:
                        if post_blocks:
                            activate_facts["unblocked_attacker"] = not bool(blocked_by)
                            note += "  [UNBLOCKED ATTACKER]" if not blocked_by else "  [BLOCKED ATTACKER]"
                        else:
                            note += "  [ATTACKING]"
                    elif is_blk:
                        activate_facts["is_blocking"] = True
                        note += "  [BLOCKER]"
                    else:
                        note += "  [NOT ATTACKING]"
                note += " " + json.dumps(activate_facts)
            if decision.request_type in {"CastingTimeOptions", "OptionalAction", "Search"}:
                note += " " + json.dumps(o.meta, ensure_ascii=False)
            side = ""
            if o.option_id.startswith("tgt:"):
                try:
                    ctrl = controllers.get(int(o.option_id[4:]))
                except ValueError:
                    ctrl = None
                if ctrl is not None and local_seat is not None:
                    side = " (YOURS)" if ctrl == local_seat else " (opponent's)"
                else:
                    side = " (CURRENT CONTROLLER UNKNOWN)"
                card = target_objects.get(int(o.option_id[4:]), {})
                label = card.get("name") or label
                facts = {
                    "option_id": o.option_id,
                    "name": label,
                    "controller_seat_id": ctrl,
                    "owner_seat_id": card.get("owner_seat_id"),
                }
                # 2026-10-19 08:08:10: two "Virulent Emissary" targets, one tapped
                # from attacking; the strike "clearing the ground blocker" hit it.
                if _as_int(o.option_id[4:]) in battlefield_by_id and is_creature_now(card):
                    from arenamcp.play_safety import creature_state_facts

                    facts.update(creature_state_facts(card, mine=ctrl is not None and ctrl == local_seat))
                    from arenamcp.damage_decisions import hit_reward

                    if reward := hit_reward(card):
                        facts["when_dealt_damage_even_if_lethal"] = reward
                    pending_damage = pending_target_damage.get(card.get("instance_id"), 0)
                    if pending_damage:
                        facts["pending_damage_if_resolves"] = pending_damage
                        remaining = facts.get("dies_to_damage")
                        if type(remaining) is int:
                            facts["additional_damage_after_pending"] = max(0, remaining - pending_damage)
                # #130 (2026-10-19, match 3e545401): Ajani Resolute at loyalty 1 was a bare name.
                if _as_int(o.option_id[4:]) in battlefield_by_id and (
                    "planeswalker" in str(card.get("type_line") or "").lower()
                    or "CardType_Planeswalker" in (card.get("card_types") or [])
                ):
                    from arenamcp.play_safety import planeswalker_state_facts

                    facts.update(planeswalker_state_facts(card))
                arena_mark = _ARENA_TARGET_MARKS.get(target_hints.get(_as_int(o.option_id[4:]), ""))
                if arena_mark:
                    facts["arena_marks"] = arena_mark
                ward = ward_of(card) if _as_int(o.option_id[4:]) in battlefield_by_id else None
                if ward is not None and ctrl not in (None, local_seat) and ward_mana is not None:
                    warded_targets = True
                    facts["ward"] = ward.label
                    facts["ward_payable_now"] = ward_payable(ward, game_state, ward_mana, local_seat)
                target_trace.append(facts)
                note += " " + json.dumps(
                    {key: value for key, value in facts.items() if key not in {"option_id", "name"}}
                )
            lines.append(f"- {o.option_id}: {label}{side}{note}")
        if warded_targets:
            lines.insert(
                lines.index("OPTIONS:"),
                "WARD: targeting an opponent's permanent that has ward counters this WHOLE spell or "
                f"ability (every target) unless you pay the ward cost. Mana available to pay it: {ward_mana}. "
                "Do not pick a target marked ward_payable_now=false.",
            )
        if lines_text:
            # Next to the menu: the strategy block comes after ~20k characters of game state.
            lines.insert(lines.index("OPTIONS:"), lines_text)
        # Burn that kills together what no one spell kills (ledger #64), and
        # instant burn held for the opponent's end step (ledger #80).
        # And their life within our reach this turn (ledger #100).
        reach = lethal_reach(decision, tag_state)
        reach_note = (
            f"LETHAL REACH: {reach.text()}. Look for the kill before anything else: burn to their face, and "
            "cast noncreature spells before combat when they pump our attackers."
            if reach is not None
            else ""
        )
        for note in (
            reach_note,
            burn_combo_note(decision, tag_state),
            self._instant_timing_note(decision, tag_state),
        ):
            if note:
                lines.insert(lines.index("OPTIONS:"), note)
        from arenamcp.activation_intent import activation_intent_note
        from arenamcp.cast_payoffs import cast_payoff_note
        from arenamcp.equipment_opportunities import equipment_opportunity_note

        payoff_note = cast_payoff_note(decision, game_state)
        if payoff_note:
            lines.insert(lines.index("OPTIONS:"), payoff_note)
        equipment_note = equipment_opportunity_note(decision, game_state)
        if equipment_note:
            lines.insert(lines.index("OPTIONS:"), equipment_note)

        activation_note = activation_intent_note(
            getattr(self, "_activation_intent", None), decision, game_state
        )
        if activation_note:
            lines.insert(lines.index("OPTIONS:"), activation_note)
        for pump_hint in self._unblocked_combat_pump_notes(decision, game_state):
            lines.insert(lines.index("OPTIONS:"), pump_hint)
        for decay_note in self._tempo_decay_notes(decision, game_state):
            lines.insert(lines.index("OPTIONS:"), decay_note)
        for x_note in self._proactive_x_token_notes(decision, game_state):
            lines.insert(lines.index("OPTIONS:"), x_note)
        if decision.request_type == "SelectTargets":
            # The cast step's reason and the line's target (2026-10-19 10:13:47, match 1e4ccb0c).
            intent_note = self._cast_intent_note(decision, game_state)
            if intent_note:
                lines.insert(lines.index("OPTIONS:"), intent_note)
        from arenamcp.stack_protection import protection_prompt_note

        if (
            decision.request_type == "ActionsAvailable"
            and decision.can_pass
            and own_stack_only(decision, game_state)
        ):
            from arenamcp.opening_fetches import FETCH

            top = game_state["stack"][0]
            if str(top.get("object_kind") or "").upper() == "ABILITY" and FETCH.fullmatch(
                str(top.get("oracle_text") or "").strip()
            ):
                lines.append(
                    f"{top.get('name') or 'Your land search'} is on the stack. Passing lets the search "
                    "resolve if the opponent also passes. Reassess payable spells after choosing the land. "
                    "Spending mana on a flash spell now can cost you a main-phase play."
                )
        protection_note = protection_prompt_note(decision, game_state)
        if protection_note:
            lines.append("STACK PROTECTION FACTS: " + protection_note)
        if decision.request_type == "CastingTimeOptions":
            from arenamcp.mode_claims import one_way_mode_note

            mode_fact = one_way_mode_note(decision)
            if mode_fact:
                lines.append("MODE RULES: " + mode_fact)
            lines.append(
                "Choose all required modes together from the SAME childIndex. "
                "Honor that child's min/max counts; do not mix modes with Done or another child."
            )
        if decision.request_type == "Mulligan":
            from arenamcp.mulligan_policy import MULLIGAN_POLICY

            # The hand facts (count, resulting size, play/draw, per-card
            # castability) come from the GAME STATE mulligan section below.
            lines.append(MULLIGAN_POLICY)
        elif decision.request_type == "Group" and (
            "LondonMulligan" in str(decision.source_label or "")
            or any(o.meta.get("london_mulligan") for o in decision.options)
        ):
            from arenamcp import mulligan_policy

            ids = [int(o.meta.get("instance_id") or 0) for o in decision.options]
            suggested = mulligan_policy.bottom_choice(game_state, ids, decision.min_select)
            lines.append(
                f"LONDON MULLIGAN BOTTOM: the option_ids you choose go to the BOTTOM of your library; you keep "
                f"{len(ids) - decision.min_select}. Keep lands toward 2-3 (3 when keeping 6), cheap castable "
                "plays and bombs; bottom expensive, uncastable, or redundant cards. Between cards of equal "
                "cost, cheap instant-speed removal beats burn that only hits players, and a card that does "
                "everything another does (and more) is never the one to bottom."
            )
            lines.extend(
                mulligan_policy.describe(game_state, decision.min_select, playbook_fn=self._deck_playbook)[1:]
            )
            if suggested:
                lines.append(
                    "Land/curve suggestion: bottom " + mulligan_policy.card_names(game_state, suggested) + "."
                )
        lines.append("")
        lines.append("GAME STATE:")
        context_state = game_state
        if decision.request_type == "ActionsAvailable":
            context_state = {
                **game_state,
                "_bridge_request_type": "ActionsAvailable",
                "_bridge_request_class": "ActionsAvailableRequest",
                "_bridge_can_pass": decision.can_pass,
                "_bridge_actions": [
                    {**option.meta, "hasAutoTap": option.payable is True}
                    if option.meta
                    else {"actionType": "ActionType_Pass"}
                    for option in decision.options
                    if option.meta or option.option_id == "pass"
                ],
            }
        # 2026-10-11 turn 10: "Cast Emrakul" without [OK] read as unavailable while
        # the land drop, the Cub cast first and the Hobbit taps reached its cost.
        reach = mana_reach_note(
            game_state,
            {
                o.meta.get("instanceId"): o.payable
                for o in decision.options
                if o.meta and o.meta.get("actionType") == "ActionType_Cast"
            },
        )
        if reach:
            lines.append(reach)
        lines.append(self._decision_game_context(context_state, options_listed=True))
        channel_zones = battlefield_channel_note(game_state)
        if channel_zones:
            lines.append(channel_zones)
        # The LINES line is shown once, above OPTIONS: not again in the plan block.
        grounded = self._grounded_plan_block(game_state, with_lines=not lines_text.startswith("LINES"))
        self._last_plan_block = grounded or ""
        if grounded:
            lines.append(grounded)
        posture_note = self._adversarial_posture_note(game_state, grounded=grounded)
        if posture_note:
            lines.append(posture_note)
        aggression = self._limited_aggression_note(game_state)
        if aggression:
            lines.append(aggression)
        memory_block = self._memory().prompt_block(game_state)
        if memory_block:
            lines.append("")
            lines.append(memory_block)
        # Prefix-cache order (E2): the stable part leads, ordered from most
        # shared to least (Do4's ladder) — the deck list and commanders are
        # identical for every call of the match, the playbook core (plan and
        # commander policies) is fixed per deck, the RULES section grows per
        # match as cards are seen, the playbook's live figures and
        # window-selected rules change with casts and window kinds, the
        # candidate rules quote this window's options, and the board and
        # options change call to call. Because the playbook core now sits
        # between the deck-list head and the RULES section, drawing a new
        # card mid-match no longer invalidates the strategy prefix; and
        # because the playbook's variable lines sit behind that section, a
        # growing commander tax or a different window kind no longer erases
        # it either. Blocks keep their exact bytes; only their order changes.
        match_subjects = deck_subjects(game_state)
        dyn_subjects = dynamic_subjects(game_state, decision, match_subjects=match_subjects)
        decision_output_format = "DECISION OUTPUT FORMAT:\n" + self._DECISION_OUTPUT_FORMAT
        dynamic_rules = self._dynamic_decision_rules(dyn_subjects)
        stable_reference = str(
            game_state.get("deck_reference_stable") or game_state.get("deck_reference") or ""
        )
        candidate_rules = str(game_state.get("decision_candidate_rules") or "")
        reference_head, seen_rules = split_deck_reference(stable_reference)
        playbook_core, playbook_tail = self._playbook_context_parts(
            stable_strategy, game_state, window_request_type
        )
        user_message = "\n\n".join(
            block
            for block in (
                seen_rules,
                decision_output_format,
                playbook_tail,
                dynamic_rules,
                candidate_rules,
                "\n".join(lines),
            )
            if block
        )
        # Removal, spending a plan card, or targeting a removal effect: the
        # model thinks at high effort with a longer budget. Routine priority
        # windows stay at low effort within the short budget.
        passed_over: list[str] = []
        critical = critical_decision(
            decision, game_state, getattr(self, "_game_plan", ""), skipped=passed_over
        )
        from arenamcp.selective_thinking import (
            PivotalCallBudget,
            pivotal_enabled,
            pivotal_evidence,
            selection_reason,
        )
        from arenamcp.selective_thinking import enabled as selective_enabled

        explicit_e4 = self._explicit_pivotal_env() in {"1", "true", "yes", "on"}
        separate_active = self._separate_strategy_active()
        selective_requested = not explicit_e4 and selective_enabled(getattr(self._backend, "model", None))
        e4_enabled = (
            pivotal_enabled(self.pivotal_thinking) and not separate_active and not selective_requested
        )
        e4_reasons = ()
        non_trivial_cap: int | None = None
        if e4_enabled:
            from arenamcp.board_assessment import assess
            from arenamcp.landfall_order import landfall_fetch_notes

            ev_reasons = pivotal_evidence(
                decision,
                tag_state,
                assessment=assess(tag_state),
                search=line_source,
                target_hints=target_hints,
                unmodelled=unmodelled,
            )
            lf_fetch = landfall_fetch_notes(decision, tag_state)
            extra_reasons: list[str] = []
            if lf_fetch:
                extra_reasons.append("landfall fetchland trigger available")
            e4_reasons = tuple(
                dict.fromkeys((*([critical] if critical else ()), *ev_reasons, *extra_reasons))
            )
            # Keep bounded thinking ON (96 tokens, ~1.2s on Dual TP=2 + MTP) for
            # every non-trivial own-turn choice (2+ distinct non-pass playable options,
            # or non-trivial targeting/modal/search/optional prompts) so Gemma-4-31B
            # never plays real main-phase sequencing blind at rtok=0. Trivial pass-only
            # or single-option windows remain thinking=OFF.
            if not e4_reasons and not _is_opponent_turn(game_state, local_seat):
                non_pass_playable = [
                    o
                    for o in decision.options
                    if o.option_id != "pass"
                    and (o.meta or {}).get("actionType") != "ActionType_Pass"
                    and o.payable is not False
                ]
                is_non_trivial_choice = (
                    decision.request_type == "ActionsAvailable" and len(non_pass_playable) >= 2
                ) or (
                    decision.request_type in {"SelectTargets", "OptionalAction", "Search", "SelectN"}
                    and len(decision.options) >= 2
                )
                if is_non_trivial_choice:
                    e4_reasons = ("non-trivial own-turn choice",)
                    non_trivial_cap = 96
            critical = "; ".join(e4_reasons)
        selective_reason = selection_reason(decision, game_state, critical) if selective_requested else ""
        if separate_active:
            critical = ""
        # On the opponent's turn the windows close fast (2026-10-11 turn 9: 13
        # windows each answered within 3 s while one high-effort call ran its
        # full 15 s and timed out), so every decision there runs at low effort.
        opponent_turn = _is_opponent_turn(game_state, local_seat)
        if opponent_turn:
            selective_reason = ""
        own_stack = ""
        if decision.request_type == "ActionsAvailable":
            own_stack = own_stack_only(decision, game_state)
            if own_stack:
                selective_reason = ""
        opponent_turn_bounded_cap: int | None = None
        if critical and opponent_turn:
            # Keep bounded thinking ON (<=128 tokens, ~1.5s on TP=2) for live lethal
            # or dead-soon spots when we actually have a non-pass option (2026-12-02
            # match 905effb6: stripping thinking on lethal opponent-turn windows led to
            # repeated Authority of the Consuls hallucinations).
            urgent_opp = (
                e4_enabled
                and any("lethal" in r.lower() or "dead-soon" in r.lower() for r in e4_reasons)
                and any(
                    (o.meta or {}).get("actionType") != "ActionType_Pass" and o.payable is not False
                    for o in decision.options
                )
            )
            if urgent_opp:
                from arenamcp.selective_thinking import pivotal_thinking_token_budget

                opponent_turn_bounded_cap = min(pivotal_thinking_token_budget() or 128, 128)
                logger.info(
                    "typed-decision: bounded opponent-turn thinking (%s; cap=%dt)",
                    critical,
                    opponent_turn_bounded_cap,
                )
            else:
                logger.info(
                    "typed-decision: %s, opponent-turn short budget — %s",
                    critical,
                    "routine effort" if e4_enabled else "low effort",
                )
                critical = ""
                e4_reasons = ()
        elif critical and own_stack:
            # Nothing of theirs to answer: passing resolves it (2026-10-19 09:03:36).
            logger.info(
                "typed-decision: %s, only our own %s is on the stack — %s",
                critical,
                own_stack,
                "routine effort" if e4_enabled else "low effort",
            )
            critical = ""
            e4_reasons = ()
            non_trivial_cap = None
        elif critical:
            logger.info("typed-decision: high reasoning effort (%s)", critical)
        elif passed_over and not opponent_turn:
            logger.info("typed-decision: low effort, burn only goes face (%s)", "; ".join(passed_over))
        self._last_decision_trace = {
            "planning_mode": "separate_strategy" if separate_active else "existing",
            "request_type": decision.request_type,
            "request_id": list(decision.request_id),
            "source": decision.source_label,
            "source_instance_id": self._decision_source_instance(game_state),
            "source_oracle_text": self._decision_source_oracle(decision, game_state)[:1200]
            if decision.request_type == "SelectTargets"
            else "",
            "local_seat_id": local_seat,
            "targets": target_trace[:80],
        }
        if activation_note:
            self._last_decision_trace["activation_intent"] = activation_note
        if public_outcomes:
            self._last_decision_trace["public_sequence_values"] = [v.record() for v in public_outcomes]
        if lines_text or line_tags:
            self._last_decision_trace["lines"] = {"summary": lines_text, "tags": line_tags}
            if unmodelled:
                self._last_decision_trace["lines"]["unmodelled"] = dict(unmodelled)
        plan_block = getattr(self, "_last_plan_block", "")
        if plan_block:
            # Capped: every decision of a match carries it into packets and bug
            # reports (review 2026-10-20). #199(e): the same block rode on EVERY
            # decision's trace; store it in full only when it changed since the
            # last stored copy (per match), else a one-line marker.
            limit = 2000
            key = (game_state.get("match_id"), plan_block)
            if getattr(self, "_stored_plan_block_key", None) == key:
                self._last_decision_trace["plan_block"] = f"unchanged ({len(plan_block)} chars)"
            else:
                self._stored_plan_block_key = key
                self._last_decision_trace["plan_block"] = (
                    plan_block if len(plan_block) <= limit else plan_block[:limit] + " …[truncated]"
                )
        if getattr(self, "_held_instants", None):
            self._last_decision_trace["held_instants"] = list(self._held_instants)

        # Tighter than the general planning timeout: typed decisions
        # (mulligan, targeting, selection) sit inside short MTGA action
        # windows, and the deterministic fallback needs time to submit
        # before the window closes (2026-07-01: mulligan window expired
        # while the LLM call was still blocked).
        # 512 tokens left no room for the answer: glm-5.3-flash spent all
        # 512 on reasoning (finish_reason=length, 7x on 2026-10-04) and the
        # autopilot passed its turn 12 with Tooth and Nail castable. The
        # time budget above, not the token cap, bounds latency.
        _local = _local_seat(game_state)
        stack_active = any(
            isinstance(entry, dict) and _controller_seat(entry) not in (None, _local)
            for entry in (game_state.get("stack") or ())
        )
        call_class = (
            "decision.mulligan"
            if decision.request_type == "Mulligan" or "LondonMulligan" in str(decision.source_label or "")
            else "decision.typed"
        )
        # NN1: system_prompt stays 100% match-immutable (shared across decision.*
        # and background.game_plan), carrying DECK REFERENCE + playbook_core right
        # up to the request_boundaries KV checkpoint; dynamic subjects ride late in user_message.
        system_prompt = shared_match_system_prompt(
            game_state, reference_head=reference_head, playbook_core=playbook_core
        )

        def ask(
            message: str, *, effort: str | None, budget: float, cancel_event: threading.Event | None = None
        ) -> str:
            from arenamcp.game_plan import critical_decision_call

            if e4_budget is not None:
                effort, admitted_budget = e4_budget.admit(
                    now=time.monotonic(),
                    degraded=llm_degraded(getattr(self, "_backend", None)),
                    plan_in_flight=not self._yield_background(),
                    correction=e4_budget.calls > 0 and effort == "high",
                )
                effort = "high" if effort == "high" else None
                budget = min(budget, admitted_budget)
                self._last_decision_trace["pivotal_thinking"].update(
                    calls=e4_budget.calls,
                    high_calls=e4_budget.high_calls,
                    category="pivotal" if e4_budget.reasons or e4_budget.high_calls else "routine",
                )
            thinking_leg = bool(selective_reason and effort == "selective")
            if separate_active:
                effort = "low"

            # A high-effort decision holds new game-plan reforms back: vLLM
            # runs several sequences at once, so the reform's priority only
            # orders the queue, it does not stop the two sharing the GPU.
            if effort == "high" and not yielded:
                # Second looks and reversal checks must honor the same load
                # signal as the initial hedge. Keep the correction, but do not
                # add high-effort reasoning alongside the background reform.
                logger.info("typed-decision: correction uses low effort while game-plan reform is in flight")
                effort = None
            call_token_budget = e4_budget.token_budget_for(effort) if e4_budget is not None else None
            remaining = min(budget, decision_deadline - time.monotonic())
            if remaining <= 0:
                raise concurrent.futures.TimeoutError("typed decision budget exhausted")
            # Reversal checks and second looks share the first call's deadline.
            # A legacy backend that ignores request_timeout_s must not hold the
            # coaching loop until the watchdog fires either.
            outer = getattr(self, "_decision_cancel_event", None)
            request_cancel = (
                cancel_event if cancel_event is not None and cancel_event is not outer else threading.Event()
            )
            prior_metrics = getattr(self._backend, "last_request_metrics", None)
            try:
                with critical_decision_call(effort == "high" or thinking_leg):
                    answer = self._bounded_call(
                        lambda: self._call_llm(
                            system_prompt,
                            message,
                            self._DECISION_MAX_TOKENS,
                            timeout_s=remaining,
                            call_class=call_class,
                            first_token_timeout_s=first_token_s,
                            reasoning_effort=effort,
                            cancel_event=request_cancel,
                            yield_background=False,
                            selective_thinking=thinking_leg,
                            thinking_token_budget=call_token_budget,
                            stack_active=stack_active,
                            pivotal=bool(effort == "high" or (e4_budget is not None and e4_budget.reasons)),
                            remaining_clock_s=remaining,
                        ),
                        timeout_s=remaining,
                    )
                if e4_budget is not None:
                    metrics = getattr(self._backend, "last_request_metrics", None)
                    usage = (
                        metrics.get("reasoning_tokens")
                        if isinstance(metrics, dict) and metrics is not prior_metrics
                        else None
                    )
                    logger.info(
                        "E4 call metrics: %s",
                        json.dumps(
                            {
                                "category": "pivotal"
                                if e4_budget.reasons or e4_budget.high_calls
                                else "routine",
                                "reasoning_tokens": usage,
                                "effort": effort or "low",
                                "thinking_token_budget": call_token_budget,
                            },
                            sort_keys=True,
                        ),
                    )
                    self._last_decision_trace["pivotal_thinking"].setdefault("call_usage", []).append(
                        {
                            "effort": effort or "low",
                            "reasoning_tokens": usage,
                            "thinking_token_budget": call_token_budget,
                        }
                    )
                return answer
            except Exception as err:
                if outer is not None and outer.is_set():
                    src = getattr(outer, "_cancel_source", None)
                    self._mark_and_set_cancel(
                        request_cancel, src if isinstance(src, str) and src else "request_changed"
                    )
                elif isinstance(err, concurrent.futures.TimeoutError) or is_time_budget_error(err):
                    self._mark_and_set_cancel(request_cancel, "timeout")
                else:
                    request_cancel.set()
                raise
            finally:
                if outer is not None and outer.is_set():
                    src = getattr(outer, "_cancel_source", None)
                    self._mark_and_set_cancel(
                        request_cancel, src if isinstance(src, str) and src else "request_changed"
                    )

        def parse(response: str) -> tuple[dict, list[str]]:
            # P1-1: models prose-prefix the JSON despite "reply ONLY with JSON"
            # (0/5 typed-decision parses on 2026-07-05, one reply in Chinese) —
            # extract the first JSON object instead of parsing the whole string,
            # and log a preview when even that fails so the failure is
            # diagnosable from the log.
            json_str = self._extract_first_json(response)
            if not json_str:
                logger.info(f"typed-decision: no JSON object in response: {(response or '')[:160]!r}")
                raise ValueError("typed-decision response contained no JSON object")
            try:
                data = json.loads(json_str)
            except json.JSONDecodeError:
                logger.info(f"typed-decision: bad JSON: {json_str[:160]!r}")
                raise
            if not isinstance(data.get("option_ids"), list):
                raise ValueError("typed-decision response must contain an option_ids list")
            ids = data["option_ids"]
            if any(type(option_id) not in (str, int) for option_id in ids):
                raise ValueError("typed-decision option_ids must contain only ids")
            ids = [str(option_id) for option_id in ids]
            if decision.request_type in {"ActionsAvailable", "CastingTimeOptions"}:
                # 2026-10-29: valid answers 4 / "3" lost their idx: prefix,
                # so the executor fell back despite a usable model choice.
                # Ledger #121 recurrence (2026-10-31): Iroh's bare "1" also
                # means idx:1; rejecting it cancelled the intended Mode 2.
                # Repair only an exact advertised index, never a menu position,
                # child/mode number, X value, target instance, or missing ID.
                # Existing literal IDs keep their meaning; validation below
                # still enforces modal counts and membership in one child.
                available = decision.option_ids()
                ids = [
                    f"idx:{oid}"
                    if oid not in available and oid.isdecimal() and f"idx:{oid}" in available
                    else oid
                    for oid in ids
                ]
            return data, ids

        # Ledger #182 (15:48:58): a 38K-character prompt got no first token from either leg within
        # 8.0 s. A big prompt's first token may come later, and each leg keeps its answer time.
        first_token_s = first_token_budget(
            self._FIRST_TOKEN_TIMEOUT_S, len(system_prompt) + len(user_message)
        )
        normal_budget = self._sized_budget(min(self._timeout, 12.0), first_token_s)
        if first_token_s > self._FIRST_TOKEN_TIMEOUT_S:
            logger.info(
                "typed-decision: big prompt (%d chars): first token within %.1f s, budget %.1f s",
                len(system_prompt) + len(user_message), first_token_s, normal_budget,
            )  # fmt: skip
        yielded = self._yield_background()
        selective_skip = ""
        if selective_reason and llm_degraded(getattr(self, "_backend", None)):
            selective_skip = "server degraded"
        elif selective_reason and not yielded:
            selective_skip = "game-plan reform in flight"
        if selective_skip:
            selective_reason = ""
            self._last_decision_trace["selective_thinking"] = {"admitted": False, "skipped": selective_skip}
        if critical and llm_degraded(getattr(self, "_backend", None)):
            # 2026-10-19 09:34:06-09:34:23: during the vLLM hang each critical
            # decision sent both legs into the hung server (6 requests before
            # the circuit opened). While the last calls got no token, one
            # low-effort call answers or fails as fast as two would.
            logger.info("typed-decision: model server degraded; one low-effort call, no high-effort leg")
            trace = getattr(self, "_last_decision_trace", None)
            if isinstance(trace, dict):
                trace["hedge"] = {"winner": "low", "why": "high not sent: server degraded"}
            critical = ""
        elif critical and not yielded:
            # 2026-10-21 (bug_20261021_165042): when a high-effort game-plan reform
            # refuses to yield (because the current plan predates a new threat),
            # sending both low and high decision legs on top of it queues 3 heavy
            # requests at once, pushing TTFT past the 8.0 s FirstTokenTimeout.
            logger.info(
                "typed-decision: game-plan reform running alongside; one low-effort call, no high-effort leg"
            )
            trace = getattr(self, "_last_decision_trace", None)
            if isinstance(trace, dict):
                trace["hedge"] = {"winner": "low", "why": "high not sent: game-plan reform in flight"}
            critical = ""

        def reasoning_of(data: dict) -> str:
            return data.get("reasoning") if isinstance(data.get("reasoning"), str) else ""

        def concerns_for(ids: list[str], data: dict) -> list[tuple[str, str]]:
            found = self._second_look_concerns(
                decision, tag_state, ids, reasoning_of(data), line_source, line_tags
            )
            found.extend(
                self._unevaluated_claim_concerns(decision, tag_state, ids, reasoning_of(data), unmodelled)
            )
            return found

        decision_deadline = time.monotonic() + (
            self._sized_budget(self._CRITICAL_DECISION_BUDGET_S, first_token_s)
            if critical and not selective_requested
            else normal_budget
        )
        if arena_deadline is not None:
            decision_deadline = min(decision_deadline, arena_deadline)
        remaining_budget = decision_deadline - time.monotonic()
        if remaining_budget <= 0:
            raise concurrent.futures.TimeoutError("Arena clock reserved for safe default")
        normal_budget = min(normal_budget, remaining_budget)
        e4_token_budget = (
            opponent_turn_bounded_cap if opponent_turn_bounded_cap is not None else non_trivial_cap
        )
        e4_budget = (
            PivotalCallBudget(
                deadline=decision_deadline,
                normal_seconds=normal_budget,
                pivotal_seconds=max(normal_budget, remaining_budget),
                reasons=e4_reasons,
                thinking_token_budget=e4_token_budget,
            )
            if e4_enabled
            else None
        )
        if e4_budget is not None:
            self._last_decision_trace["pivotal_thinking"] = {
                "reasons": list(e4_reasons),
                "category": "pivotal" if e4_reasons else "routine",
                "calls": 0,
                "high_calls": 0,
            }
        answered_high = False
        if e4_budget is not None:
            data, chosen = parse(
                ask(user_message, effort="high" if critical else None, budget=remaining_budget)
            )
            answered_high = bool(e4_budget.high_calls)
        elif selective_reason and remaining_budget >= 6.0:
            import hashlib

            from arenamcp.selective_thinking import race
            from arenamcp.self_harm_guard import false_power_survival_claim, lethal_friendly_damage

            experiment_trace = {
                "reason": selective_reason,
                "prompt_sha256": hashlib.sha256((system_prompt + "\0" + user_message).encode()).hexdigest(),
            }
            self._last_decision_trace["selective_thinking"] = experiment_trace

            def validated_parse(response):
                answer, ids = parse(response)
                if not decision.selection_is_valid(ids):
                    raise ValueError("selection not legal for this decision")
                contradiction = false_power_survival_claim(game_state, answer.get("reasoning", ""))
                if contradiction:
                    raise ValueError(contradiction)
                if decision.request_type == "SelectTargets":
                    acknowledgments = answer.get("target_controllers") or {}
                    exceptions = answer.get("unusual_target_reasons") or {}
                    exceptions = exceptions if isinstance(exceptions, dict) else {}
                    acknowledgments = acknowledgments if isinstance(acknowledgments, dict) else {}
                    unsafe = lethal_friendly_damage(
                        game_state,
                        self._decision_source_oracle(decision, game_state),
                        ids,
                        kicked=bool(self._recorded_kick(game_state)),
                        justifications={
                            oid: reason
                            for oid, reason in exceptions.items()
                            if acknowledgments.get(oid) == "self"
                        },
                    )
                    if unsafe:
                        raise ValueError("; ".join(unsafe.values()))
                return answer, ids

            try:
                data, chosen = race(
                    ask,
                    validated_parse,
                    user_message,
                    deadline=decision_deadline,
                    trace=experiment_trace,
                    cancel_event=getattr(self, "_decision_cancel_event", None),
                )
            finally:
                logger.info("Selective thinking decision: %s", experiment_trace)
            answered_high = experiment_trace.get("selected_leg") == "thinking"
        elif critical and not selective_requested:
            low_agrees = None
            if decision.request_type == "ActionsAvailable" and line_source is not None and not unmodelled:
                # The searched line valued every option: its own play needs no second opinion.
                def low_agrees(ids: list[str], data: dict) -> str:
                    return board_math_agreement(decision, tag_state, ids, reasoning_of(data))

            elif decision.request_type == "SelectTargets":
                # The searched line's own target for this cast needs none either (ledger #118).
                def low_agrees(ids: list[str], data: dict) -> str:
                    return self._line_target_agreement(decision, tag_state, ids)

            def low_doubt(ids: list[str], data: dict) -> str:
                kinds = [kind for kind, _text in concerns_for(ids, data)]
                instead = self._instant_for_sorcery_kill(decision, tag_state, ids, line_source)
                return "; ".join(kinds + ([f"instant_for_sorcery_kill: {instead}"] if instead else []))

            data, chosen = self._hedged_decision(
                ask,
                parse,
                user_message,
                normal_budget,
                low_agrees,
                low_doubt,
                patient=critical.startswith("within lethal reach"),
                high_budget=min(
                    self._sized_budget(self._CRITICAL_DECISION_BUDGET_S, first_token_s), remaining_budget
                ),
            )
            answered_high = (self._last_decision_trace.get("hedge") or {}).get("winner") == "high"
        else:
            data, chosen = parse(ask(user_message, effort=None, budget=normal_budget))
        if e4_budget is not None and not e4_budget.high_calls and set(chosen) & set(unmodelled):
            reason = "preferred option is unevaluated"
            e4_budget.reasons = (*e4_budget.reasons, reason)
            self._last_decision_trace["pivotal_thinking"].update(
                category="pivotal", reasons=list(e4_budget.reasons)
            )
            preferred = list(chosen)
            try:
                reconsider = (
                    "\n\nPIVOTAL UNEVALUATED CHOICE: Your preferred action was not evaluated by the planner. "
                    "Reconsider its actual effects and alternatives before selecting; do not assume an unsupported outcome."
                )
                # Promotion and A3 correction share the one high call. Do not hide
                # an already-grounded contradiction behind generic uncertainty.
                concerns = concerns_for(chosen, data)
                if concerns:
                    reconsider += (
                        "\n\nSECOND LOOK: "
                        + " ".join(text for _kind, text in concerns)
                        + " Choose again: the same option only with a concrete reason that answers this."
                    )
            except Exception:
                rejected = set(self._last_decision_trace.get("outcome_rejected_ids") or [])
                self._last_decision_trace["outcome_rejected_ids"] = sorted(rejected | set(preferred))
                raise
            preserved_leg1 = False
            try:
                promoted_data, promoted_chosen = parse(
                    ask(
                        user_message + reconsider,
                        effort="high",
                        budget=max(0, decision_deadline - time.monotonic()),
                    )
                )
                if (
                    not concerns
                    and not decision.selection_is_valid(promoted_chosen)
                    and self._is_valid_non_self_harm_leg1(decision, game_state, preferred, data)
                ):
                    preserved_leg1 = True
                    self._last_decision_trace["pivotal_thinking"].update(
                        promotion_fallback="preserved_leg1",
                        promotion_error="invalid promoted selection",
                    )
                    logger.warning(
                        "typed-decision: E4 promotion returned invalid selection %s; preserving valid Leg-1 %s",
                        promoted_chosen,
                        preferred,
                    )
                else:
                    data, chosen = promoted_data, promoted_chosen
            except Exception as error:
                if (
                    not concerns
                    and not is_decision_cancelled_error(error)
                    and self._is_valid_non_self_harm_leg1(decision, game_state, preferred, data)
                ):
                    preserved_leg1 = True
                    self._last_decision_trace["pivotal_thinking"].update(
                        promotion_fallback="preserved_leg1",
                        promotion_error=str(error)[:160],
                    )
                    logger.warning(
                        "typed-decision: E4 promotion call failed (%s); preserving valid Leg-1 choice %s",
                        str(error)[:160],
                        preferred,
                    )
                else:
                    rejected = set(self._last_decision_trace.get("outcome_rejected_ids") or [])
                    self._last_decision_trace["outcome_rejected_ids"] = sorted(rejected | set(preferred))
                    raise
            answered_high = bool(e4_budget.high_calls) and not preserved_leg1
        self._note_llm_cache_metrics()
        reversed_record = self._memory().reversal(game_state, decision, chosen)
        followed = self._memory().stated_plan_followed(reversed_record, game_state, decision, chosen)
        if followed:
            logger.info(
                "typed-decision: %s carries out the plan an earlier pass stated (%r in: %s); no reversal check",
                chosen,
                followed,
                reversed_record.reasoning[:120],
            )
            self._last_decision_trace["reversal_check"] = {
                "earlier": reversed_record.reasoning,
                "skipped": f"carries out the plan the pass stated ({followed})",
            }
            reversed_record = None
        if reversed_record is not None:
            # The model is taking an action it passed on moments ago with the
            # board unchanged: one more call, at high effort, with the
            # contradiction in front of it. Its second answer stands.
            logger.info(
                "typed-decision: %s reverses an earlier pass this turn (%s); asking again at high effort",
                chosen,
                reversed_record.reasoning[:120],
            )
            check = (
                "\n\nREVERSAL CHECK: earlier this turn, on this same board, you PASSED with this action "
                f'available, saying: "{reversed_record.reasoning}". Nothing on the board has changed '
                "since. Either keep passing, or choose the action only if you can state what is "
                "different now (for example mana that was not available then). Mana is never saved "
                "for later: unused mana empties at the end of each step, and our lands untap at our "
                "next turn whether or not they were used now (ledger #153)."
            )
            try:
                data, chosen = parse(
                    ask(
                        user_message + check,
                        effort=None if opponent_turn else "high",
                        budget=min(self._timeout, 12.0)
                        if opponent_turn
                        else self._CRITICAL_DECISION_BUDGET_S,
                    )
                )
                self._last_decision_trace["reversal_check"] = {
                    "earlier": reversed_record.reasoning,
                    "final": chosen,
                }
                answered_high = answered_high or not opponent_turn
            except Exception as error:
                data, chosen = self._reversal_check_failed(
                    decision, tag_state, data, chosen, line_tags, reversed_record, error
                )

        def outcome_ask(message, **kwargs):
            # A3: never downgrade a required high-effort outcome correction into
            # another speculative low-effort call under contention.
            if any(kind == "unevaluated_outcome" for kind, _ in concerns_for(chosen, data)):
                self._require_outcome_reask(yielded=yielded, deadline=decision_deadline)
            return ask(message, **kwargs)

        data, chosen = self._second_look(
            decision, tag_state, data, chosen, concerns_for, outcome_ask, parse, user_message, answered_high
        )
        data, chosen = self._repair_invalid_transform_hold(
            decision, tag_state, data, chosen, ask, parse, user_message
        )
        data, chosen = self._repair_land_claim(decision, tag_state, data, chosen, ask, parse, user_message)
        data, chosen = self._recheck_action_claim(decision, tag_state, data, chosen, ask, parse, user_message)
        data, chosen = self._repair_blink_claim(decision, tag_state, data, chosen, ask, parse, user_message)
        data, chosen = self._recheck_public_sequence(
            decision, tag_state, data, chosen, ask, parse, user_message
        )
        data, chosen = self._recheck_damage_facts(decision, tag_state, data, chosen, ask, parse, user_message)
        data, chosen = self._recheck_resource_claim(
            decision, tag_state, data, chosen, ask, parse, user_message
        )
        from arenamcp.commander_choice import review_commander_decline

        data, chosen = review_commander_decline(
            decision, game_state, data, chosen, ask, parse, user_message, self._last_decision_trace
        )
        from arenamcp.stack_protection import review_hexproof_pass_claim, review_protection_claim

        data, chosen = review_protection_claim(
            decision, game_state, data, chosen, ask, parse, user_message, self._last_decision_trace
        )
        data, chosen = review_hexproof_pass_claim(
            decision, game_state, data, chosen, ask, parse, user_message, self._last_decision_trace
        )
        from arenamcp.cast_payoffs import correct_cast_payoff_claim

        data = correct_cast_payoff_claim(decision, game_state, chosen, data, self._last_decision_trace)
        from arenamcp.equipment_opportunities import correct_equipment_payoff_claim

        data = correct_equipment_payoff_claim(decision, game_state, chosen, data, self._last_decision_trace)
        chosen = self._align_numeric_x_choice(decision, data, chosen, self._last_decision_trace)
        reason = data.get("reasoning")
        self._last_decision_target_controllers = (
            data.get("target_controllers") if isinstance(data.get("target_controllers"), dict) else {}
        )
        self._last_decision_unusual_targets = (
            data.get("unusual_target_reasons") if isinstance(data.get("unusual_target_reasons"), dict) else {}
        )
        self._last_decision_reasoning = " ".join(reason.split()[:50]) if isinstance(reason, str) else ""
        self._note_false_claims(game_state, decision, chosen)
        self._last_decision_option_ids = chosen
        self._last_decision_trace.update(
            selected_ids=chosen,
            reasoning=self._last_decision_reasoning,
            target_controllers=self._last_decision_target_controllers,
        )
        if certain is not None:
            observation = {
                "proposed": [certain],
                "model": list(chosen),
                "agreement": chosen == [certain],
                "mode": certainty_mode,
                "decision_type": decision.request_type,
            }
            self._last_decision_trace["planner_certain"] = observation
            logger.info("planner-certain shadow: %s", json.dumps(observation, sort_keys=True))
        elif certainty_mode == "shadow" and decision.request_type == "ActionsAvailable":
            # Persist actual observed coverage even when the guard abstains.
            # Only proposals with a later model choice can count toward agreement.
            self._last_decision_trace["planner_certain"] = {
                "mode": "shadow",
                "decision_type": decision.request_type,
                "abstention": "unmodelled_options" if unmodelled else "certainty_conditions_unmet",
            }
        logger.info(
            "typed-decision choice %s: %s", chosen, self._last_decision_reasoning or "reason not supplied"
        )
        return chosen

    def _recheck_resource_claim(self, decision, state, data, chosen, ask, parse, message):
        """Price an explicit pre-development removal/ward promise before accepting it."""
        from arenamcp.resource_intent import removal_reservation_conflict

        conflict = removal_reservation_conflict(decision, state, chosen, data.get("reasoning", ""))
        if not conflict:
            return data, chosen
        repair = {"first": chosen, "evidence": conflict}
        try:
            revised, picks = parse(
                ask(
                    message + "\n\nRESOURCE RESERVATION RECHECK: " + conflict,
                    effort="high",
                    budget=min(self._timeout, 12.0),
                    cancel_event=getattr(self, "_decision_cancel_event", None),
                )
            )
            if not removal_reservation_conflict(decision, state, picks, revised.get("reasoning", "")):
                repair["final"] = picks
                self._last_decision_trace["resource_reservation_recheck"] = repair
                return revised, picks
        except Exception as error:
            repair["error"] = str(error)[:120]
        repair["fallback"] = "current_board"
        self._last_decision_trace["resource_reservation_recheck"] = repair
        raise SecondLookError("Removal/ward resource promise refuted: " + conflict)

    def _recheck_damage_facts(self, decision, state, data, chosen, ask, parse, message):
        """Reconsider a disproved damage/death premise; unresolved errors use current-board fallback."""
        from arenamcp.fight_outcomes import fight_claim_concerns
        from arenamcp.postresolution_claims import false_activation_target_kills, surviving_damage_targets

        def concerns(picks, answer):
            reason = answer.get("reasoning", "")
            fights = fight_claim_concerns(decision, state, picks, reason)
            if decision.request_type == "ActionsAvailable":
                from arenamcp.entry_damage import entry_kill_concerns

                return (
                    fights
                    + surviving_damage_targets(state, reason)
                    + entry_kill_concerns(decision, state, picks, reason)
                )
            return fights + false_activation_target_kills(
                decision,
                state,
                picks,
                reason,
                self._decision_source_instance(state),
                self._decision_source_oracle(decision, state),
            )

        facts = concerns(chosen, data)
        if not facts:
            return data, chosen
        repair = {"first": chosen, "evidence": list(facts)}
        try:
            revised, picks = parse(
                ask(
                    message
                    + "\n\nDAMAGE FACT RECHECK: "
                    + " ".join(facts)
                    + " Re-evaluate the remaining interaction and defensive plan using the actual surviving board.",
                    effort="high",
                    budget=min(self._timeout, 12.0),
                    cancel_event=getattr(self, "_decision_cancel_event", None),
                )
            )
            if not concerns(picks, revised):
                repair["final"] = picks
                self._last_decision_trace["damage_fact_recheck"] = repair
                return revised, picks
        except Exception as error:
            repair["error"] = str(error)[:120]
        repair["fallback"] = "current_board"
        self._last_decision_trace["damage_fact_recheck"] = repair
        raise SecondLookError("Damage/death premise refuted: " + " ".join(facts))

    def _recheck_public_sequence(self, decision, state, data, chosen, ask, parse, message):
        """Compare visible responses/trigger costs once without choosing a universal target."""
        from arenamcp.public_sequence import public_sequence_concerns

        memory = getattr(self, "_public_trigger_uses", None)
        used = memory.observe(state) if memory is not None else frozenset()

        def concerns(picks, answer):
            return public_sequence_concerns(
                decision,
                state,
                picks,
                answer.get("reasoning", ""),
                used_draw_triggers=used,
            )

        facts = concerns(chosen, data)
        if not facts:
            return data, chosen
        repair = {"first": chosen, "evidence": list(facts)}
        try:
            revised, picks = parse(
                ask(
                    message
                    + "\n\nPUBLIC SEQUENCE RECHECK: "
                    + " ".join(facts)
                    + " Explicitly compare these public costs before committing; an acknowledged tradeoff may keep this play.",
                    effort="high",
                    budget=min(self._timeout, 12.0),
                    cancel_event=getattr(self, "_decision_cancel_event", None),
                )
            )
            if not concerns(picks, revised):
                repair["final"] = picks
                self._last_decision_trace["public_sequence_recheck"] = repair
                return revised, picks
        except Exception as error:
            repair["error"] = str(error)[:120]
        # Public response availability is a risk, not proof that this cast is
        # worse. Keep that choice if no supported comparison arrived, but do
        # not preserve a guaranteed-kill/draw claim as a fact in decision memory.
        repair.update(final=chosen, unresolved=True)
        self._last_decision_trace["public_sequence_recheck"] = repair
        label = decision.find(chosen[0]).label if chosen else "the selected play"
        return {
            "option_ids": chosen,
            "reasoning": f"Proceed with {label}; sequence comparison remains unresolved. " + " ".join(facts),
        }, chosen

    def _repair_blink_claim(self, decision, state, data, chosen, ask, parse, message):
        """Resolve a named blink's identity/entry contradiction before committing it."""
        from arenamcp.blink_intent import blink_intent_issue

        mismatch = blink_intent_issue(decision, state, chosen, data.get("reasoning", ""))
        if mismatch is None:
            return data, chosen
        repair = {"first": chosen, "evidence": mismatch.reason}
        try:
            revised, picks = parse(
                ask(
                    message + "\n\nBLINK IDENTITY RECHECK: " + mismatch.reason,
                    effort="high",
                    budget=min(self._timeout, 12.0),
                    cancel_event=getattr(self, "_decision_cancel_event", None),
                )
            )
            if blink_intent_issue(decision, state, picks, revised.get("reasoning", "")) is None:
                repair["final"] = picks
                self._last_decision_trace["blink_identity_recheck"] = repair
                return revised, picks
        except Exception as error:
            repair["error"] = str(error)[:120]
        picks = ["pass"] if decision.find("pass") is not None else chosen
        repair.update(final=picks, fallback=True)
        self._last_decision_trace["blink_identity_recheck"] = repair
        return {"option_ids": picks, "reasoning": "Pass and reassess: " + mismatch.reason}, picks

    def _recheck_action_claim(self, decision, state, data, chosen, ask, parse, message):
        """Reconcile an explicit action/rationale mismatch before caching or remembering it."""
        from arenamcp.decision_claims import action_claim_mismatch

        mismatch = action_claim_mismatch(decision, state, chosen, data.get("reasoning", ""))
        if mismatch is None:
            return data, chosen
        check = {
            "original_ids": list(chosen),
            "original_reasoning": data.get("reasoning"),
            "facts": mismatch.reason,
        }
        self._last_decision_trace["action_claim_check"] = check
        try:
            revised, picks = parse(
                ask(
                    message + "\n\nACTION IDENTITY/INTENT CHECK: " + mismatch.reason,
                    effort="high",
                    budget=min(self._timeout, 12.0),
                    cancel_event=getattr(self, "_decision_cancel_event", None),
                )
            )
            if not decision.selection_is_valid(picks):
                raise ValueError("action recheck did not select a legal offered choice")
            if action_claim_mismatch(decision, state, picks, revised.get("reasoning", "")) is not None:
                raise ValueError("revised reason still contradicts the selected action")
            check.update(final_ids=list(picks), final_reasoning=revised.get("reasoning"))
            return revised, picks
        except Exception as error:
            check["error"] = str(error)[:160]
        if mismatch.land_fact:
            # Preserve the offered land, but do not propagate a fictitious
            # commander cast into the answer cache, memory, or later plan.
            check.update(final_ids=list(chosen), fallback="land_identity", final_reasoning=mismatch.land_fact)
            return {"option_ids": chosen, "reasoning": mismatch.land_fact}, chosen
        check["fallback"] = "current_board"
        raise SecondLookError("Cast/hold rationale unresolved: " + mismatch.reason)

    def _repair_land_claim(self, decision, state, data, chosen, ask, parse, message):
        """Recheck false entry/payment claims without forcing every untapped land."""
        from arenamcp.land_intent import land_claim_mismatch

        mismatch = land_claim_mismatch(decision, state, chosen, data.get("reasoning", ""))
        if mismatch is None:
            return data, chosen
        repair = {"first": chosen, "evidence": mismatch.reason}
        try:
            revised, picks = parse(
                ask(
                    message + "\n\nLAND PAYMENT RECHECK: " + mismatch.reason,
                    effort="high",
                    budget=min(self._timeout, 12.0),
                    cancel_event=getattr(self, "_decision_cancel_event", None),
                )
            )
            if land_claim_mismatch(decision, state, picks, revised.get("reasoning", "")) is None:
                repair["final"] = picks
                self._last_decision_trace["land_payment_recheck"] = repair
                return revised, picks
        except Exception as error:
            repair["error"] = str(error)[:120]
        # Preserve the explicitly stated plan with a verified offered land.
        # If none satisfies it, do not silently execute the disproved plan.
        fallback = next(iter(mismatch.alternatives), None)
        if fallback is None:
            repair["fallback"] = "current_board"
            self._last_decision_trace["land_payment_recheck"] = repair
            # The chosen land itself may still be right (G02 T5 Plains). A
            # false promise about its follow-up is not a reason to skip it.
            raise SecondLookError("Land payment premise refuted: " + mismatch.reason)
        picks = [fallback]
        reason = (
            f"{decision.find(fallback).label}: this offered land satisfies the stated entry/payment plan. "
            + mismatch.reason
        )
        repair.update(final=picks, fallback=True)
        self._last_decision_trace["land_payment_recheck"] = repair
        return {"option_ids": picks, "reasoning": reason}, picks

    def _repair_invalid_transform_hold(self, decision, state, data, chosen, ask, parse, message):
        """Reconsider a proven impossible future answer once, then take its current window.

        Only an explicit contradictory hold-for-craft rationale qualifies; ordinary
        holds, incomplete rules, unaffordable ward and immediate combat wins stand.
        """
        from arenamcp.removal_windows import invalid_transform_hold

        window = invalid_transform_hold(decision, state, chosen, data.get("reasoning", ""))
        if window is None or _lethal_this_turn(state) is True:
            return data, chosen
        repair = {"first": chosen, "target_id": window.target_id, "evidence": window.reason}
        try:
            revised, picks = parse(
                ask(
                    message + "\n\nREMOVAL WINDOW RECHECK: " + window.reason,
                    effort="high",
                    budget=min(self._timeout, 12.0),
                    cancel_event=getattr(self, "_decision_cancel_event", None),
                )
            )
            if invalid_transform_hold(decision, state, picks, revised.get("reasoning", "")) is None:
                repair["final"] = picks
                self._last_decision_trace["removal_window_recheck"] = repair
                return revised, picks
        except Exception as error:
            repair["error"] = str(error)[:120]
        # The recheck did not supply a valid reason to surrender the current
        # answer. This is a conditional intent repair, not a removal-first rule.
        picks = [window.option_id]
        repair["final"] = picks
        repair["fallback"] = True
        self._last_decision_trace["removal_window_recheck"] = repair
        return {
            "option_ids": picks,
            "reasoning": (
                f"Cast {window.source} targeting {window.target} #{window.target_id} now; "
                f"holding it for {window.face} would lose this targeted answer to protection."
            ),
        }, picks

    def _reversal_check_failed(
        self,
        decision: Any,
        game_state: dict[str, Any],
        data: dict,
        chosen: list[str],
        line_tags: dict[str, str],
        record: Any,
        error: Exception,
    ) -> tuple[dict, list[str]]:
        """The reversal re-check got no answer: keep the earlier pass unless the reversing pick is line-best or lethal.

        Ledger #151 (2026-10-19 match 633f56bd T7, 13:58:48 -> 13:59:03): in our
        declare-blockers step the low answer cast Lightning Strike at the face
        (tagged "[LINE: -7 vs best ...]"), reversing the Main 1 pass ("keep
        Lightning Strike as instant-speed interaction"). The high-effort
        re-check ran out its 15 s budget beside a 3,162-token game-plan reform,
        and the reversing cast stood unexamined. The re-check exists because
        the reversal is doubtful, so without its answer the earlier pass stands,
        unless the line search rates the pick best ('[LINE best' / '[LINE:
        ~best', within its tolerance) or the board math has lethal this turn.
        """
        option_id = str(chosen[0]) if chosen else ""
        tag = str((line_tags or {}).get(option_id) or "")
        stands = ""
        if tag.startswith(("[LINE best", "[LINE: ~best")):
            stands = f"the line search rates it best {tag}"
        elif _lethal_this_turn(game_state) is True:
            stands = "the board math has lethal this turn"
        elif decision.find("pass") is None:
            stands = "no pass on the menu"
        trace = getattr(self, "_last_decision_trace", None)
        check = {"earlier": record.reasoning, "failed": str(error)[:200]}
        if stands:
            logger.info(
                "typed-decision: reversal re-check failed (%s); keeping the first answer (%s)", error, stands
            )
            if isinstance(trace, dict):
                trace["reversal_check"] = {**check, "final": list(chosen), "kept": f"first answer: {stands}"}
            return data, chosen
        label = _option_text(decision, option_id)
        logger.warning(
            "typed-decision: reversal re-check failed (%s); keeping the earlier pass, not %s %s "
            "(neither the line's best nor lethal) [model: %s]",
            error,
            label,
            tag or "(no line tag)",
            str(data.get("reasoning") or "")[:160],
        )
        if isinstance(trace, dict):
            trace["reversal_check"] = {
                **check,
                "final": ["pass"],
                "kept": "earlier pass",
                "set_aside": list(chosen),
            }
        reasoning = " ".join(str(record.reasoning or "").split())
        return {
            "option_ids": ["pass"],
            "reasoning": f"Keeping the earlier pass this turn: {reasoning}"
            if reasoning
            else "Keeping the earlier pass this turn.",
        }, ["pass"]

    def _note_false_claims(self, game_state: dict[str, Any], decision: Any, chosen: list[str]) -> None:
        """Replace reasoning's contradicted claims with facts (ledger #84/#321; no model call).

        2026-10-19: "Casting Giant Cindermaw gives haste trample pressure" (it has
        no haste), Fleeting Effigy "grows Slickshot via the noncreature-spell
        trigger" (a creature spell), a summoning-sick Hired Claw's ping. The
        pick stands; the stored reasoning, which later prompts quote, carries
        the facts, and the log says what was wrong.
        """
        try:
            from arenamcp.game_plan import decision_claim_notes
            from arenamcp.mode_claims import correct_cast_mode_reasoning, correct_mode_reasoning
            from arenamcp.selection_claims import correct_return_claims
            from arenamcp.stack_protection import correct_protection_claims
            from arenamcp.tutor_claims import correct_cast_tutor_blockers, correct_tutor_claims

            cast_ids = [
                option.meta.get("instanceId")
                for option in decision.options
                if option.option_id in chosen and (option.meta or {}).get("actionType") == "ActionType_Cast"
            ]
            protection_reasoning, protection_notes = correct_protection_claims(
                self._last_decision_reasoning, decision, game_state, chosen
            )
            selection_reasoning, selection_notes = correct_return_claims(
                protection_reasoning, decision, chosen
            )
            tutor_reasoning, tutor_notes = correct_tutor_claims(
                selection_reasoning, game_state, decision, chosen
            )
            blocker_reasoning, blocker_notes = correct_cast_tutor_blockers(
                tutor_reasoning, game_state, decision, chosen
            )
            cast_reasoning, cast_notes = correct_cast_mode_reasoning(
                blocker_reasoning, game_state, decision, chosen
            )
            mode_reasoning, mode_notes = correct_mode_reasoning(cast_reasoning, decision)
            notes = decision_claim_notes(self._last_decision_reasoning, game_state, cast_ids=cast_ids)
            notes.extend(selection_notes)
            notes.extend(protection_notes)
            notes.extend(mode_notes)
            notes.extend(cast_notes)
            notes.extend(tutor_notes)
            notes.extend(blocker_notes)
        except Exception as error:  # never cost the decision
            logger.debug("typed-decision claim check failed: %s", error)
            return
        if not notes:
            return
        logger.warning(
            "typed-decision reasoning contradicts the board (%s): %s",
            "; ".join(notes),
            self._last_decision_reasoning,
        )
        from arenamcp.game_plan import corrected_decision_reasoning

        original = self._last_decision_reasoning
        self._last_decision_reasoning = corrected_decision_reasoning(
            mode_reasoning, game_state, cast_ids=cast_ids
        )
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict) and original != self._last_decision_reasoning:
            trace["uncorrected_reasoning"] = original
        trace = getattr(self, "_last_decision_trace", None)
        if isinstance(trace, dict):
            trace["false_claims"] = list(notes)

    # The game view's restatement of the request and its menu. A typed prompt
    # names the request and lists every option (with its id and payability)
    # above the game state: 2026-10-18 the menu was sent twice, with a
    # "15 legal actions" count that included the mana abilities.
    _RESTATED_REQUEST_LINES = ("Legal: ", "GRE_Request: ", "GRE_RequestClass: ", "!!! YOUR PRIORITY")

    def _decision_game_context(self, game_state: dict[str, Any], *, options_listed: bool = False) -> str:
        """The planner's full board view (card text, mana, combat math).

        Typed decisions — every bridge priority window since Phase E — used
        the names-only fallback formatter. 2026-09-24 the model passed turns 7
        and 9 stuck on three lands with Archdruid's Charm castable: it could
        not see that the charm fetches a land. ``options_listed``: the prompt
        lists the request's options itself, so the view's own menu lines
        (Legal:, GRE_Request:, the priority banner) are left out.
        """
        from arenamcp.plan_phase import phase_decision_note

        timing = phase_decision_note(game_state)
        try:
            from arenamcp.coach import CoachEngine

            formatter = CoachEngine.__new__(CoachEngine)
            context = formatter._format_game_context(game_state, for_planner=True)
            if context and context.strip():
                if options_listed:
                    context = "\n".join(
                        line
                        for line in context.split("\n")
                        if not line.startswith(self._RESTATED_REQUEST_LINES)
                    )
                return f"{timing}\n{context}" if timing else context
        except Exception as e:
            logger.warning(f"typed-decision context formatter failed: {e}")
        context = self._fallback_format(game_state)
        return f"{timing}\n{context}" if timing else context

    @staticmethod
    def deterministic_option_pick(decision: Any) -> list[str]:
        """Mechanical fallback: pick from the option set, never outside it."""
        opts = list(decision.options)
        if not opts:
            return []
        if decision.request_type == "ActionsAvailable":
            opts = [option for option in opts if option.payable is not False]
            if not opts:
                return []
            for o in opts:
                if (o.meta or {}).get("actionType") == "ActionType_Play":
                    return [o.option_id]
            for o in opts:
                if o.option_id == "pass":
                    return [o.option_id]
            return [opts[0].option_id]
        if decision.request_type == "Mulligan":
            return ["mull:keep"]
        if decision.request_type == "CastingTimeOptions":
            # Done, else the first legal mode: never a cancel of our own cast (ledger #121).
            from arenamcp.casting_options import casting_fallback_choice

            return casting_fallback_choice(decision, {})[0] or [DECLINE_DECISION]
        if decision.request_type in {"OptionalAction", "Search"}:
            return [DECLINE_DECISION]
        if decision.min_weight is not None:
            from itertools import combinations, islice

            candidates = (
                list(selection)
                for count in range(max(1, decision.min_select), min(len(opts), decision.max_select) + 1)
                for selection in combinations([option.option_id for option in opts], count)
            )
            for selection in islice(candidates, 10000):
                if decision.selection_is_valid(selection):
                    return selection
            return []
        if decision.request_type == "SelectN":
            if any(o.option_id == SELECT_N_DECLINE for o in opts):
                return [SELECT_N_DECLINE]
            if int(decision.min_select or 0) == 0 and decision.selection_is_valid([]):
                return []
        n = max(1, int(decision.min_select or 1))
        return [o.option_id for o in opts[:n]]
