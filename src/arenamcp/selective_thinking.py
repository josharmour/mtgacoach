"""Default-off DeepSeek tactical experiment; one bounded thinker per process."""

from __future__ import annotations

import concurrent.futures
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

_THINKER = threading.BoundedSemaphore(1)
POLICY = "deepseek-effort1-cap256-v1"
DEFAULT_PIVOTAL_THINKING_BUDGET = 256
EXTREME_PIVOTAL_THINKING_BUDGET = 384
TIGHT_SLACK_FAST_THRESHOLD_S = 4.0
PIVOTAL_B256_SLACK_THRESHOLD_S = 7.0
EXTREME_B384_SLACK_THRESHOLD_S = 10.0
_MIN_PIVOTAL_THINKING_BUDGET = 32
_MAX_PIVOTAL_THINKING_BUDGET = 1024


def pivotal_thinking_token_budget() -> int:
    """Explicit thinking-token cap for live E4 pivotal calls (0 disables the cap)."""
    raw = os.environ.get("ARENAMCP_PIVOTAL_THINKING_BUDGET")
    if raw is None or raw.strip() == "":
        return DEFAULT_PIVOTAL_THINKING_BUDGET
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning(
            "[SETTINGS] Invalid ARENAMCP_PIVOTAL_THINKING_BUDGET=%r; using %d",
            raw,
            DEFAULT_PIVOTAL_THINKING_BUDGET,
        )
        return DEFAULT_PIVOTAL_THINKING_BUDGET
    if value == 0:
        return 0
    if value < 0:
        logger.warning(
            "[SETTINGS] Negative ARENAMCP_PIVOTAL_THINKING_BUDGET=%r; using %d",
            raw,
            DEFAULT_PIVOTAL_THINKING_BUDGET,
        )
        return DEFAULT_PIVOTAL_THINKING_BUDGET
    clamped = max(_MIN_PIVOTAL_THINKING_BUDGET, min(_MAX_PIVOTAL_THINKING_BUDGET, value))
    if clamped != value:
        logger.warning(
            "[SETTINGS] Clamped ARENAMCP_PIVOTAL_THINKING_BUDGET=%d to [%d, %d] -> %d",
            value,
            _MIN_PIVOTAL_THINKING_BUDGET,
            _MAX_PIVOTAL_THINKING_BUDGET,
            clamped,
        )
    return clamped


def enabled(model):
    """Whether the selective-thinking experiment may run for this model.

    Follows the model family, not the alias string: the proxy passes either
    the served model name or, before the first response, the configured alias.
    """
    from arenamcp.model_call_settings import (
        SELECTIVE_FAMILIES,
        family_from_alias,
        family_from_served,
    )

    return (
        os.environ.get("ARENAMCP_SELECTIVE_THINKING", "").lower() in {"1", "true"}
        and isinstance(model, str)
        and (family_from_served(model) or family_from_alias(model)) in SELECTIVE_FAMILIES
    )


def selection_reason(decision, state, critical):
    """Only consequential typed choices; no menus, mulligans, or routine passing."""
    if decision.request_type not in {"ActionsAvailable", "SelectTargets"}:
        return ""
    if critical:
        return str(critical)
    local = state.get("local_seat_id")
    if local is None:
        return ""
    hostile = any(
        c.get("controller_seat_id") not in (None, local) and c.get("targeting")
        for c in state.get("stack", []) or []
    )
    can_respond = decision.request_type == "SelectTargets" or any(
        (o.meta or {}).get("actionType") in {"ActionType_Cast", "ActionType_Activate"}
        and o.payable is not False
        for o in decision.options
    )
    return "response to a targeted opposing spell/ability" if hostile and can_respond else ""


def race(ask, parse, message, *, deadline, trace, cancel_event=None):
    """First validated answer wins; rejected fast answers leave the thinker a chance.

    Both workers get the SAME absolute deadline. Never join a stalled backend.
    Keep the admission slot until its worker exits, even after cancellation.
    The caller owns board/factual validation in parse, identically for both legs.
    """
    if deadline <= time.monotonic():
        raise TimeoutError("selective decision deadline expired")
    if cancel_event is not None and cancel_event.is_set():
        raise concurrent.futures.CancelledError("decision superseded")
    admission = _THINKER
    if not admission.acquire(blocking=False):
        trace.update(admitted=False, skipped="another thinker is still active", selected_leg="fast")
        return parse(ask(message, effort=None, budget=max(0, deadline - time.monotonic())))
    trace.update(
        policy=POLICY, admitted=True, deadline_monotonic=deadline, effort=1, thinking_token_budget=256
    )
    started = time.monotonic()
    condition = threading.Condition()
    results = {}
    cancels = {leg: threading.Event() for leg in ("fast", "thinking")}

    def run(leg):
        try:
            remaining = deadline - time.monotonic()
            if (
                remaining <= 0
                or cancels[leg].is_set()
                or (cancel_event is not None and cancel_event.is_set())
            ):
                raise concurrent.futures.CancelledError("decision expired or superseded")
            value = parse(
                ask(
                    message,
                    effort="selective" if leg == "thinking" else None,
                    budget=remaining,
                    cancel_event=cancels[leg],
                )
            )
            outcome = (True, value)
        except Exception as exc:
            outcome = (False, exc)
        finally:
            if leg == "thinking":
                admission.release()
        with condition:
            results[leg] = (*outcome, time.monotonic())
            condition.notify_all()

    for leg in ("thinking", "fast"):
        threading.Thread(target=run, args=(leg,), daemon=True, name=f"selective-{leg}").start()
    winner = None
    try:
        with condition:
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    raise concurrent.futures.CancelledError("decision superseded")
                ready = [
                    (result[2], leg) for leg, result in results.items() if result[0] and result[2] <= deadline
                ]
                if ready:
                    winner = min(ready)[1]
                    break
                if len(results) == 2:
                    raise ValueError("both selective decision answers rejected")
                condition.wait(min(0.02, max(0, deadline - time.monotonic())))
            if winner is None:
                raise TimeoutError("selective decision deadline exhausted")
            return results[winner][1]
    finally:
        for leg, event in cancels.items():
            if leg != winner:
                if getattr(event, "_cancel_source", None) is None:
                    event._cancel_source = (
                        "request_changed"
                        if (cancel_event is not None and cancel_event.is_set())
                        else ("hedge_loser" if winner is not None else "timeout")
                    )
                event.set()
        with condition:
            trace["selected_leg"] = winner
            trace["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
            trace["legs"] = {
                leg: {
                    "status": "valid" if r[0] else "rejected",
                    "elapsed_ms": round((r[2] - started) * 1000, 1),
                    "option_ids": r[1][1] if r[0] else None,
                    "error": None if r[0] else str(r[1])[:200],
                    "cancel_requested": cancels[leg].is_set(),
                }
                if (r := results.get(leg)) is not None
                else {"status": "pending", "cancel_requested": cancels[leg].is_set()}
                for leg in cancels
            }
            fast = results.get("fast")
            trace["changed_action"] = (
                results[winner][1][1] != fast[1][1] if winner == "thinking" and fast and fast[0] else None
            )
            trace["replaced_rejected_fast"] = bool(winner == "thinking" and fast and not fast[0])


# E4 source preparation. Not wired to runtime until the signal adapter and
# independent integration tests are reviewed; E1's real-evidence gate still holds.
def pivotal_reasons(
    *,
    lethal=False,
    dead_soon=False,
    worthwhile_response_targets=0,
    unresolved_mulligan=False,
    commander_or_engine_cast=False,
    close_combat=False,
    preferred_option_unevaluated=False,
    unmodelled_opponent_attack_trigger=False,
):
    """Classify already-established facts, without inventing evaluations.

    The adapter must supply worthwhile legal targets (not raw battlefield size),
    an actually preferred unevaluated option (not merely any unknown option),
    and the combat solver's closeness evidence. Missing facts stay missing.
    This classifier does not infer rules or inspect a card's display name.
    """
    reasons = []
    if lethal:
        reasons.append("lethal opportunity or threat")
    if dead_soon:
        reasons.append("dead-soon warning")
    if worthwhile_response_targets > 1:
        reasons.append("multiple worthwhile removal/counterspell targets")
    if unresolved_mulligan:
        reasons.append("mulligan not settled by the fixed rule")
    if commander_or_engine_cast:
        reasons.append("commander or engine cast")
    if close_combat:
        reasons.append("combat solver rates the choice close")
    if preferred_option_unevaluated:
        reasons.append("preferred option is unevaluated")
    if unmodelled_opponent_attack_trigger:
        reasons.append("opponent has unmodeled attack trigger")
    return tuple(reasons)


class PivotalCallBudget:
    """One high call, one shared safe-default deadline, no concurrent hedge.

    This admission object never starts work itself. It preserves correction
    opportunities at low effort after the high call; denied corrections must
    use the caller's established safe fallback rather than accepting a refuted
    action. Load is supplied afresh at each request, not cached at admission.
    """

    def __init__(
        self,
        *,
        deadline,
        normal_seconds,
        pivotal_seconds,
        reasons=(),
        thinking_token_budget: int | None = None,
    ):
        import math

        values = (deadline, normal_seconds, pivotal_seconds)
        if any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values
        ):
            raise ValueError("finite numeric budgets required")
        if normal_seconds <= 0 or pivotal_seconds < normal_seconds:
            raise ValueError("pivotal budget must cover the positive normal budget")
        if thinking_token_budget is None:
            resolved_token_budget = pivotal_thinking_token_budget()
        elif (
            isinstance(thinking_token_budget, bool)
            or not isinstance(thinking_token_budget, int)
            or thinking_token_budget < 0
        ):
            raise ValueError("non-negative integer thinking_token_budget required")
        else:
            resolved_token_budget = thinking_token_budget
        self.deadline = deadline
        self.normal_seconds = normal_seconds
        self.pivotal_seconds = pivotal_seconds
        self.reasons = tuple(reasons)
        self.thinking_token_budget = resolved_token_budget
        self.high_calls = 0
        self.calls = 0

    def token_budget_for(self, effort: str | None) -> int | None:
        """Return the bounded thinking-token budget for an admitted effort level."""
        if effort == "high" and self.thinking_token_budget > 0:
            return self.thinking_token_budget
        return None

    def admit(self, *, now, degraded=False, plan_in_flight=False, correction=False):
        """Return (effort, seconds), or raise before an unsafe/extra call.

        ``deadline`` already reserves Arena safe-default time. Neither initial
        thinking nor a later correction extends it. A post-answer contradiction
        may promote a previously routine decision, but still gets at most one
        high call. Degraded/in-flight work permits one low call, never extras.
        """
        import math

        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
            raise ValueError("finite monotonic time required")
        remaining = self.deadline - now
        if remaining <= 0:
            raise TimeoutError("Arena clock reserved for safe default")
        busy = bool(degraded or plan_in_flight)
        if busy and self.calls:
            raise TimeoutError("no additional call while server or plan is busy")
        high = bool((self.reasons or correction) and not busy and not self.high_calls)
        self.calls += 1
        self.high_calls += int(high)
        return (
            "high" if high else "low",
            min(remaining, self.pivotal_seconds if high else self.normal_seconds),
        )


def pivotal_enabled(default: bool = False) -> bool:
    """Whether E4 pivotal thinking is active; env ARENAMCP_PIVOTAL_THINKING overrides ``default``."""
    raw = os.environ.get("ARENAMCP_PIVOTAL_THINKING")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return bool(default)


def pivotal_evidence(
    decision, state, *, assessment=None, search=None, target_hints=None, preferred_ids=(), unmodelled=()
):
    """Adapt existing evidence without counting unknowns as good choices.

    `preferred_ids` must come from a real prior selector; an arbitrary first
    option is never used. The engine signal reads already-annotated facts only.
    No resolver, disk lookup, model request or extra search occurs here.
    """
    from arenamcp.board_assessment import _source_card, card_role, engine_role

    local = state.get("local_seat_id")
    options = [o for o in decision.options if o.payable is not False]
    playable = {o.option_id for o in options}
    commanders = set(state.get("commander_grp_ids") or [])
    for player in state.get("players") or []:
        if player.get("seat_id") == local:
            commanders.update(player.get("commander_grp_ids") or [])
    opponent = next(
        (p.get("seat_id") for p in state.get("players") or [] if p.get("seat_id") not in (None, local)), None
    )
    commander_or_engine = False
    for option in options:
        if (option.meta or {}).get("actionType") != "ActionType_Cast":
            continue
        card, zone = _source_card(state, option.meta)
        owned = local is not None and card.get("controller_seat_id", card.get("owner_seat_id")) == local
        commander_or_engine |= bool(
            owned
            and (
                zone == "command"
                or card.get("grp_id") in commanders
                or engine_role(card) > 0
                or recognised_engine_cast(card, local, opponent)
            )
        )
    worthwhile = 0
    if decision.request_type == "SelectTargets":
        source = next(
            (c for c in state.get("stack") or [] if c.get("instance_id") == decision.source_instance_id), None
        )
        if source and card_role(source) in {"removal", "bounce", "counter"}:
            worthwhile = sum(
                1
                for o in options
                if str(o.option_id).startswith("tgt:")
                and str(o.option_id)[4:].isdigit()
                and (target_hints or {}).get(int(o.option_id[4:])) == "Hot"
            )
    close = False
    if (
        decision.request_type in {"DeclareAttackers", "DeclareBlockers"}
        and search is not None
        and not search.truncated
        and not search.unsupported
        and not search.choice_caveats
    ):
        lines = sorted(
            (line for line in search.lines if line.complete and not line.unsupported),
            key=lambda line: line.ranked,
            reverse=True,
        )
        if decision.request_type in {"DeclareAttackers", "DeclareBlockers"} and len(lines) >= 2:
            close = (
                lines[0].ranked[:2] == lines[1].ranked[:2]
                and abs(lines[0].ranked[2] - lines[1].ranked[2]) < 5
            )
    return pivotal_reasons(
        lethal=bool(
            assessment
            and (assessment.lethal_now or assessment.lethal_next_turn or assessment.opp_lethal_on_board)
        ),
        dead_soon=bool(assessment and assessment.dead_in is not None and assessment.dead_in <= 1),
        worthwhile_response_targets=worthwhile,
        unresolved_mulligan=decision.request_type == "Mulligan"
        or (decision.request_type == "Group" and "LondonMulligan" in str(decision.source_label or "")),
        commander_or_engine_cast=commander_or_engine,
        close_combat=close,
        preferred_option_unevaluated=bool(set(preferred_ids) & playable & set(unmodelled)),
        unmodelled_opponent_attack_trigger=bool(
            decision.request_type in {"DeclareAttackers", "DeclareBlockers"}
            and getattr(assessment, "opponent_clock_unmodelled", None)
        ),
    )


def unmodelled_attack_trigger_reason(assessment) -> str:
    """When opponent has unmodeled attack triggers/keywords, return a pivotal reason string."""
    items = getattr(assessment, "opponent_clock_unmodelled", None) or ()
    if not items:
        return ""
    return f"opponent has unmodeled attack trigger(s): {', '.join(items[:3])}"


def close_combat_reason(search):
    """A small value gap between distinct combat choices on the same deployment."""
    if search is None or search.truncated or search.unsupported or search.choice_caveats:
        return ""
    lines = sorted(
        (line for line in search.lines if line.complete and not line.unsupported and line.steps),
        key=lambda line: line.ranked,
        reverse=True,
    )
    if len(lines) < 2:
        return ""
    best = lines[0]
    for other in lines[1:]:
        a, b = best.steps[0], other.steps[0]
        if (a.land, a.casts, a.targets) != (b.land, b.casts, b.targets):
            continue
        different = a.attack != b.attack or (best.block and other.block and best.block != other.block)
        if different and best.ranked[:2] == other.ranked[:2] and 0 <= best.ranked[2] - other.ranked[2] < 5:
            return "complete combat alternatives have a value gap below 5"
    return ""


def recognised_engine_cast(card, local, opponent):
    """Use the existing engine parser on a copy; never add the card to live state."""
    if local is None or opponent is None:
        return False
    from arenamcp.board_assessment import engine_role
    from arenamcp.board_model import annotate_engines, engines_of

    candidate = dict(card)
    # TheirEngines models the side passed as opponent. Swap perspective to
    # inspect this known owned cast's intrinsic engine, without simulation.
    engine = engines_of([candidate], opponent, local)
    if engine is None:
        return False
    body = {"_card": candidate}
    annotate_engines([body], engine)
    return engine_role(body) > 0 or bool(engine.names)


def sanitize_removal_critical_reason(
    critical: str,
    decision: Any,
    state: dict[str, Any] | None,
    *,
    skipped: list[str] | None = None,
) -> str:
    """Suppress false ``removal available: ...`` escalation when zero legal opponent targets exist.

    An ETB/targeted removal spell with a strict MV or type restriction (such as
    Seam Rip's MV<=2 nonland permanent exile) may remain castable for non-removal
    synergies (e.g. constellation/eerie) even when the opponent controls zero
    legal targets satisfying its restriction. It must NOT be flagged as active
    playable removal or trigger pivotal removal thinking escalation.
    """
    if (
        not critical
        or not isinstance(critical, str)
        or not critical.startswith("removal available:")
        or decision is None
        or not isinstance(state, dict)
        or str(getattr(decision, "request_type", "") or "") != "ActionsAvailable"
    ):
        return str(critical or "")

    named_label = critical.split(":", 1)[1].strip()
    if "+" in named_label:
        return critical

    from arenamcp.decision_memory import (
        _REMOVAL_RE,
        _removal_has_target,
        _source_card,
        burn_combo_for,
        burn_kills_nothing,
    )
    from arenamcp.play_safety import removal_has_legal_opponent_target

    matched_invalid = False
    other_valid_label = ""
    has_burn = False
    for option in getattr(decision, "options", ()) or ():
        if getattr(option, "payable", None) is False:
            continue
        meta = getattr(option, "meta", {}) or {}
        action = str(meta.get("actionType") or "")
        if action not in ("ActionType_Cast", "ActionType_Activate"):
            continue
        card = _source_card(option, state)
        oracle = str(card.get("oracle_text") or "")
        if not oracle or not _REMOVAL_RE.search(oracle):
            continue
        is_act = action == "ActionType_Activate"
        opt_name = str(card.get("name") or getattr(option, "label", "") or "").strip()
        is_named = bool(
            named_label
            and (
                opt_name.casefold() == named_label.casefold()
                or str(getattr(option, "label", "") or "").strip().casefold() == named_label.casefold()
            )
        )
        has_legal_target = _removal_has_target(oracle, state) and removal_has_legal_opponent_target(
            card, state, activation=is_act
        )
        if not has_legal_target:
            if is_named:
                matched_invalid = True
                if skipped is not None:
                    skipped.append(
                        f"{opt_name or named_label} has no legal opponent target satisfying its restriction"
                    )
            continue
        if burn_kills_nothing(oracle, state, castable=card):
            has_burn = True
            continue
        if is_named:
            return critical
        if not other_valid_label:
            other_valid_label = opt_name or str(getattr(option, "label", "") or "")

    if not matched_invalid:
        return critical
    if other_valid_label:
        return f"removal available: {other_valid_label}"
    if has_burn:
        combo = burn_combo_for(decision, state)
        if combo is not None:
            return f"removal available: {combo.short()}"
    return ""


# --- Expected-Decision-Value Router (A5) -----------------------------------

ROUTE_DETERMINISTIC_FORCED = "deterministic_forced"
ROUTE_DETERMINISTIC_LETHAL = "deterministic_lethal"
ROUTE_LOW_TIME_FALLBACK = "low_time_fallback"
ROUTE_ROUTINE_MODEL = "routine_model"
ROUTE_BOUNDED_THINKING = "bounded_thinking"
ROUTE_PIVOTAL_THINKING = "pivotal_thinking"

_SELECTION_ONLY_REQUESTS = frozenset(
    {"SelectTargets", "SelectN", "Search", "Group", "Mulligan", "CastingTimeOptions"}
)


@dataclass(frozen=True)
class DecisionValueSignals:
    """Observable signals used to estimate the expected value of additional analysis."""

    request_type: str
    legal_option_count: int
    non_pass_playable_count: int
    can_pass: bool = False
    can_cancel: bool = False
    min_select: int = 1
    max_select: int = 1
    search_completed: bool = False
    search_score_margin: float | None = None
    has_unmodeled_effects: bool = False
    immediate_loss_risk: bool = False
    verified_immediate_lethal: bool = False
    deterministic_lethal_ids: tuple[str, ...] = ()
    forced_option_ids: tuple[str, ...] = ()
    follow_up_prompts_expected: int = 0
    cached_exact_plan_available: bool = False
    pivotal_reasons: tuple[str, ...] = ()
    remaining_deadline_s: float | None = None
    opponent_turn: bool = False
    has_non_trivial_choice: bool = False


@dataclass(frozen=True)
class ExecutableCallPlan:
    """Authoritative execution plan produced by the EV router for the planner."""

    route: str
    use_model: bool
    effort: str | None
    thinking_token_budget: int | None
    deterministic_option_ids: tuple[str, ...] = ()
    use_deterministic_fallback: bool = False
    use_pivotal_budget: bool = False
    reasons: tuple[str, ...] = ()
    expected_value_score: float = 0.0
    inference_slack_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "use_model": self.use_model,
            "effort": self.effort,
            "thinking_token_budget": self.thinking_token_budget,
            "deterministic_option_ids": list(self.deterministic_option_ids),
            "use_deterministic_fallback": self.use_deterministic_fallback,
            "use_pivotal_budget": self.use_pivotal_budget,
            "reasons": list(self.reasons),
            "expected_value_score": round(float(self.expected_value_score), 3),
            "inference_slack_s": (
                round(float(self.inference_slack_s), 3) if self.inference_slack_s is not None else None
            ),
        }


@dataclass(frozen=True)
class DecisionRoute:
    """Structured routing verdict allocating compute proportionally to expected decision value."""

    route: str
    expected_value_score: float
    use_model: bool
    effort: str | None
    thinking_token_budget: int | None
    deterministic_option_ids: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    narration_decoupled: bool = True

    def to_call_plan(self, *, inference_slack_s: float | None = None) -> ExecutableCallPlan:
        """Build the authoritative executable call plan consumed by the planner."""
        is_fallback = (not self.use_model) and not self.deterministic_option_ids
        is_thinking_route = self.use_model and self.route in {
            ROUTE_PIVOTAL_THINKING,
            ROUTE_BOUNDED_THINKING,
        }
        exec_effort = "high" if is_thinking_route else None
        exec_budget = self.thinking_token_budget if is_thinking_route else None
        return ExecutableCallPlan(
            route=self.route,
            use_model=self.use_model,
            effort=exec_effort,
            thinking_token_budget=exec_budget,
            deterministic_option_ids=self.deterministic_option_ids,
            use_deterministic_fallback=is_fallback,
            use_pivotal_budget=is_thinking_route,
            reasons=self.reasons,
            expected_value_score=self.expected_value_score,
            inference_slack_s=inference_slack_s,
        )

    def to_trace(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "route_requested": self.route,
            "route_selected": self.route,
            "route_executed": self.route,
            "route_override_reason": "",
            "expected_value_score": round(float(self.expected_value_score), 3),
            "use_model": self.use_model,
            "effort": self.effort,
            "thinking_token_budget": self.thinking_token_budget,
            "thinking_tokens_requested": self.thinking_token_budget,
            "thinking_tokens_effective": self.thinking_token_budget,
            "deterministic_option_ids": list(self.deterministic_option_ids),
            "reasons": list(self.reasons),
            "narration_decoupled": self.narration_decoupled,
        }


@dataclass(frozen=True)
class TacticalDecisionFact:
    """Presentation-independent verified tactical selection for downstream narration layers."""

    request_type: str
    request_id: tuple[int, ...]
    option_ids: tuple[str, ...]
    route: str
    expected_value_score: float
    reasoning_summary: str
    guard_outcomes: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    presentation_independent: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_type": self.request_type,
            "request_id": list(self.request_id),
            "option_ids": list(self.option_ids),
            "route": self.route,
            "expected_value_score": round(float(self.expected_value_score), 3),
            "reasoning_summary": self.reasoning_summary,
            "guard_outcomes": [dict(g) for g in self.guard_outcomes],
            "presentation_independent": self.presentation_independent,
        }


def extract_search_margin(search: Any) -> tuple[bool, float | None]:
    """Return (search_completed, best_minus_second_margin) from a tactical search result."""
    if search is None:
        return False, None
    completed = bool(
        not getattr(search, "truncated", False)
        and not getattr(search, "unsupported", False)
        and not getattr(search, "choice_caveats", False)
    )
    raw_lines = getattr(search, "lines", None) or ()
    lines = sorted(
        (
            line
            for line in raw_lines
            if getattr(line, "complete", False)
            and not getattr(line, "unsupported", False)
            and getattr(line, "ranked", None) is not None
        ),
        key=lambda line: line.ranked,
        reverse=True,
    )
    if len(lines) < 2:
        return completed, None
    best, second = lines[0].ranked, lines[1].ranked
    if best[:2] != second[:2]:
        return completed, 100.0
    try:
        margin = float(best[2] - second[2])
    except (IndexError, TypeError, ValueError):
        return completed, None
    return completed, max(0.0, margin)


def estimate_follow_up_prompts(decision: Any, game_state: dict[str, Any] | None = None) -> int:
    """Estimate how many follow-up prompts (targeting, modal, payment) casting an option may trigger."""
    request_type = getattr(decision, "request_type", "")
    if request_type != "ActionsAvailable":
        return 0
    expected = 0
    for option in getattr(decision, "options", ()) or ():
        if getattr(option, "payable", None) is False:
            continue
        meta = getattr(option, "meta", None) or {}
        action_type = str(meta.get("actionType") or "").removeprefix("ActionType_")
        if action_type in {"Cast", "CastLeft", "CastRight", "CastAdventure", "Activate"}:
            label = str(getattr(option, "label", "") or "").lower()
            if any(tok in label for tok in ("choose", "modal", "kicker", "spree", "x=", "target")):
                expected = max(expected, 2)
            else:
                expected = max(expected, 1)
    return expected


def expected_decision_value(signals: DecisionValueSignals) -> float:
    """Score expected value of additional model/thinking analysis in [0.0, 1.0]."""
    score = 0.0
    if signals.pivotal_reasons:
        score += 0.35 + min(0.20, 0.10 * (len(signals.pivotal_reasons) - 1))
    if signals.immediate_loss_risk:
        score += 0.30
    if signals.has_unmodeled_effects:
        score += 0.20
    if signals.has_non_trivial_choice:
        score += 0.25
    if signals.search_score_margin is not None:
        if signals.search_score_margin < 5.0:
            score += 0.20
        elif signals.search_score_margin < 12.0:
            score += 0.10
        elif (
            signals.search_completed
            and not signals.has_unmodeled_effects
            and signals.search_score_margin >= 25.0
        ):
            score -= 0.15
    elif not signals.search_completed and signals.non_pass_playable_count >= 2:
        score += 0.10
    if signals.follow_up_prompts_expected >= 1:
        score += min(0.12, 0.06 * signals.follow_up_prompts_expected)
    if signals.cached_exact_plan_available:
        score -= 0.10
    return round(max(0.0, min(1.0, score)), 3)


def allocate_thinking_token_budget(
    ev_score: float,
    *,
    base_budget: int | None = None,
    remaining_deadline_s: float | None = None,
    opponent_turn: bool = False,
    min_floor: int = 128,
    extreme_pivotal: bool = False,
) -> int:
    """Allocate a positive bounded thinking-token cap proportional to EV and live inference slack.

    Follows the deadline-aware thinking-budget schedule:
    - Retires broad ``384t`` default in favor of ``DEFAULT_PIVOTAL_THINKING_BUDGET = 256``.
    - Tight slack (``< 7s``): tightens to ``128t`` (never disables pivotal thinking).
    - Moderate-comfortable slack (``7s <= slack < 10s``): selective ``256t`` (never ``384t``).
    - Large slack (``>= 10s`` or unset): ``256t`` default; ``384t`` ONLY for extreme
      pivotal leverage on our own turn (when not capped lower by caller/env).
    Never returns 0 unless ``base_budget == 0`` (or env explicitly sets ``0``).
    """
    explicit_env_raw = os.environ.get("ARENAMCP_PIVOTAL_THINKING_BUDGET")
    has_explicit_env = bool(explicit_env_raw is not None and explicit_env_raw.strip() != "")
    resolved_base = pivotal_thinking_token_budget() if base_budget is None else int(base_budget)
    if resolved_base == 0:
        return 0
    resolved_base = max(_MIN_PIVOTAL_THINKING_BUDGET, resolved_base)
    floor = min(resolved_base, max(_MIN_PIVOTAL_THINKING_BUDGET, int(min_floor)))

    large_slack = remaining_deadline_s is None or remaining_deadline_s >= EXTREME_B384_SLACK_THRESHOLD_S
    extreme_eligible = (not opponent_turn) and large_slack and (extreme_pivotal or ev_score >= 0.85)
    if base_budget is not None or has_explicit_env:
        extreme_cap = resolved_base
    else:
        extreme_cap = EXTREME_PIVOTAL_THINKING_BUDGET

    if remaining_deadline_s is not None and remaining_deadline_s < PIVOTAL_B256_SLACK_THRESHOLD_S:
        allocated = min(resolved_base, 128)
    elif remaining_deadline_s is not None and remaining_deadline_s < EXTREME_B384_SLACK_THRESHOLD_S:
        allocated = min(resolved_base, DEFAULT_PIVOTAL_THINKING_BUDGET)
    elif extreme_eligible:
        allocated = min(extreme_cap, EXTREME_PIVOTAL_THINKING_BUDGET)
    elif ev_score >= 0.40:
        allocated = min(resolved_base, DEFAULT_PIVOTAL_THINKING_BUDGET)
    else:
        allocated = min(resolved_base, max(floor, 192))

    if opponent_turn:
        allocated = min(allocated, DEFAULT_PIVOTAL_THINKING_BUDGET)

    return max(min(resolved_base, floor), allocated)


def route_decision_by_expected_value(
    decision: Any,
    signals: DecisionValueSignals,
    *,
    base_thinking_budget: int | None = None,
    low_time_threshold_s: float = 0.75,
) -> DecisionRoute:
    """Route a typed decision by expected decision value and live inference slack.

    Priority order:
    1. Verified forced single-action choices (caller-provided ``forced_option_ids`` or
       unambiguous single non-pass, non-cancel legal action outside selection families).
    2. Verified immediate lethal with deterministic option IDs.
    3. Low-time cutoff -> bounded deterministic fallback.
    4. Pivotal / immediate-loss-risk choices -> high effort with EV+slack-scaled budget
       (tight ``<4s`` non-urgent -> fast mode; ``4-7s`` -> tightened 128t; ``7-10s`` ->
       selective 256t; ``>=10s`` + extreme pivotal leverage -> 384t).
    5. Non-trivial / close-margin / unmodeled choices -> bounded thinking (or fast mode
       under tight slack ``<4-7s`` when no close margin / unmodeled effect demands thinking).
    6. Routine low-ambiguity choices -> fast routine model path.
    """
    ev = expected_decision_value(signals)
    slack = signals.remaining_deadline_s

    # 1. Forced deterministic choices (zero LLM spend).
    if signals.forced_option_ids:
        return DecisionRoute(
            route=ROUTE_DETERMINISTIC_FORCED,
            expected_value_score=0.0,
            use_model=False,
            effort=None,
            thinking_token_budget=None,
            deterministic_option_ids=tuple(signals.forced_option_ids),
            reasons=("single forced legal option",),
        )
    if (
        signals.request_type not in _SELECTION_ONLY_REQUESTS
        and not signals.can_cancel
        and not signals.can_pass
        and signals.legal_option_count == 1
        and signals.min_select == 1
        and signals.max_select == 1
        and decision is not None
        and len(getattr(decision, "options", ()) or ()) == 1
    ):
        only_opt = decision.options[0]
        if getattr(only_opt, "payable", None) is not False and only_opt.option_id != "pass":
            return DecisionRoute(
                route=ROUTE_DETERMINISTIC_FORCED,
                expected_value_score=0.0,
                use_model=False,
                effort=None,
                thinking_token_budget=None,
                deterministic_option_ids=(only_opt.option_id,),
                reasons=("single non-pass legal action",),
            )

    # 2. Verified immediate lethal with explicit deterministic action IDs.
    if signals.verified_immediate_lethal and signals.deterministic_lethal_ids:
        return DecisionRoute(
            route=ROUTE_DETERMINISTIC_LETHAL,
            expected_value_score=1.0,
            use_model=False,
            effort=None,
            thinking_token_budget=None,
            deterministic_option_ids=tuple(signals.deterministic_lethal_ids),
            reasons=("verified immediate lethal",),
        )

    # 3. Low-time cutoff -> bounded deterministic fallback.
    if slack is not None and slack <= low_time_threshold_s:
        return DecisionRoute(
            route=ROUTE_LOW_TIME_FALLBACK,
            expected_value_score=ev,
            use_model=False,
            effort=None,
            thinking_token_budget=None,
            reasons=(f"remaining deadline {slack:.2f}s <= {low_time_threshold_s:.2f}s",),
        )

    # 4. Pivotal / high-EV / immediate-loss-risk spots.
    if signals.pivotal_reasons or signals.immediate_loss_risk or ev >= 0.60:
        if slack is not None and slack < TIGHT_SLACK_FAST_THRESHOLD_S and not signals.immediate_loss_risk:
            return DecisionRoute(
                route=ROUTE_ROUTINE_MODEL,
                expected_value_score=ev,
                use_model=True,
                effort="low",
                thinking_token_budget=None,
                reasons=(
                    f"tight inference slack ({slack:.2f}s < {TIGHT_SLACK_FAST_THRESHOLD_S:.0f}s): fast mode",
                ),
            )
        extreme_pivotal = (not signals.opponent_turn) and (
            ev >= 0.85 or (signals.immediate_loss_risk and len(signals.pivotal_reasons) >= 2)
        )
        budget = allocate_thinking_token_budget(
            ev,
            base_budget=base_thinking_budget,
            remaining_deadline_s=slack,
            opponent_turn=signals.opponent_turn,
            extreme_pivotal=extreme_pivotal,
        )
        reasons = list(signals.pivotal_reasons)
        if signals.immediate_loss_risk and not any(
            "lethal" in r.lower() or "dead" in r.lower() for r in reasons
        ):
            reasons.append("immediate loss risk")
        if not reasons:
            reasons.append(f"high expected decision value ({ev:.2f})")
        return DecisionRoute(
            route=ROUTE_PIVOTAL_THINKING,
            expected_value_score=ev,
            use_model=True,
            effort="high",
            thinking_token_budget=budget,
            reasons=tuple(dict.fromkeys(reasons)),
        )

    # 5. Non-trivial / close-search / unmodeled-effect choices.
    # Only promote on close search margin when there are multiple playable non-pass
    # alternatives; a routine 1-spell vs pass window preserves its 1-call high-effort
    # budget for second-look corrections instead of burning it on Leg 1.
    close_margin = (
        signals.search_score_margin is not None
        and signals.search_score_margin < 5.0
        and signals.non_pass_playable_count >= 2
    )
    if signals.has_non_trivial_choice or signals.has_unmodeled_effects or close_margin:
        if slack is not None and slack < TIGHT_SLACK_FAST_THRESHOLD_S:
            return DecisionRoute(
                route=ROUTE_ROUTINE_MODEL,
                expected_value_score=ev,
                use_model=True,
                effort="low",
                thinking_token_budget=None,
                reasons=(
                    f"tight inference slack ({slack:.2f}s < {TIGHT_SLACK_FAST_THRESHOLD_S:.0f}s): fast mode",
                ),
            )
        if (
            slack is not None
            and slack < PIVOTAL_B256_SLACK_THRESHOLD_S
            and not close_margin
            and not signals.has_unmodeled_effects
        ):
            return DecisionRoute(
                route=ROUTE_ROUTINE_MODEL,
                expected_value_score=ev,
                use_model=True,
                effort="low",
                thinking_token_budget=None,
                reasons=(
                    f"moderate-tight inference slack ({slack:.2f}s < {PIVOTAL_B256_SLACK_THRESHOLD_S:.0f}s): fast mode default",
                ),
            )
        bounded_base = (
            min(base_thinking_budget, DEFAULT_PIVOTAL_THINKING_BUDGET)
            if (base_thinking_budget is not None and base_thinking_budget > 0)
            else DEFAULT_PIVOTAL_THINKING_BUDGET
        )
        budget = allocate_thinking_token_budget(
            ev,
            base_budget=bounded_base,
            remaining_deadline_s=slack,
            opponent_turn=signals.opponent_turn,
            extreme_pivotal=False,
        )
        reasons = []
        if signals.has_non_trivial_choice:
            reasons.append("non-trivial choice")
        if signals.has_unmodeled_effects:
            reasons.append("unmodeled effects present")
        if close_margin:
            reasons.append(f"close search margin ({signals.search_score_margin:.1f})")
        return DecisionRoute(
            route=ROUTE_BOUNDED_THINKING,
            expected_value_score=ev,
            use_model=True,
            effort="high",
            thinking_token_budget=budget,
            reasons=tuple(reasons),
        )

    # 6. Genuinely routine model decision (fast mode).
    return DecisionRoute(
        route=ROUTE_ROUTINE_MODEL,
        expected_value_score=ev,
        use_model=True,
        effort="low",
        thinking_token_budget=None,
        reasons=("routine low-ambiguity decision",),
    )
