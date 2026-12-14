"""Selective Hybrid Routing Leverage Scorer & Verifier-First Arbiter (Audit R1-#6 / §3.6–§3.7).

Estimates expected recoverable regret for each decision state using a
normalized 6-component leverage score::

    L(s) = 0.25 * U_action
         + 0.20 * D_policy
         + 0.20 * S_combat_stack
         + 0.15 * R_irreversibility
         + 0.10 * U_mechanics
         + 0.10 * P_equity_swing

Routes decisions across tiers:
- ``T0``: Deterministic resolution (forced action; excluded from denominator)
- ``T1``: Local fast policy + structured candidates (~70–80% of meaningful spots)
- ``T2``: Local bounded reasoning or alternative local candidate (~10–15%)
- ``T3``: Parallel-hedged stronger model / local Best-of-N (~10–15% top leverage)

Design invariants (§3.6–§3.7):
1. Escalation NEVER extends the decision deadline: external budget is capped at
   ``min(hard_external_cutoff_ms, remaining_clock_ms - reserve_clock_ms)``.
2. An unsupported mechanical state is explicitly flagged and NEVER blindly
   entrusted to an external model as a rules engine.
3. If an external model contradicts a verified mechanical constraint, the
   verifier / validated local candidate wins unconditionally.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

LEVERAGE_WEIGHTS: dict[str, float] = {
    "u_action": 0.25,
    "d_policy": 0.20,
    "s_combat_stack": 0.20,
    "r_irreversibility": 0.15,
    "u_mechanics": 0.10,
    "p_equity_swing": 0.10,
}


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True)
class RoutingFeatureVector:
    """Normalized routing features and mandatory escalation flags for one decision."""

    u_action: float = 0.0  # ambiguity between plausible top candidates
    d_policy: float = 0.0  # disagreement between independent policy sources
    s_combat_stack: float = 0.0  # tactical combat / stack complexity
    r_irreversibility: float = 0.0  # cost of committing (e.g. spending last removal/mulligan)
    u_mechanics: float = 0.0  # uncertain or rare card interactions
    p_equity_swing: float = 0.0  # estimated match-equity stakes

    # Tier-0 forced-action marker (excluded from meaningful decision denominator)
    is_forced_action: bool = False

    # Mandatory high-priority escalation triggers (§3.6)
    ambiguous_mulligan: bool = False
    close_combat_survival: bool = False
    multiple_lethal_lines: bool = False
    stack_ordering_matters: bool = False
    last_removal_or_protection_disagreement: bool = False
    midgame_role_pivot: bool = False
    search_model_disagreement: bool = False
    unusual_grounded_interaction: bool = False
    high_stakes_draft_pick: bool = False

    # Explicit marker for unsupported mechanics (must NOT treat external model as rules oracle)
    unsupported_mechanical_state: bool = False

    def normalized(self) -> RoutingFeatureVector:
        return RoutingFeatureVector(
            u_action=_clamp01(self.u_action),
            d_policy=_clamp01(self.d_policy),
            s_combat_stack=_clamp01(self.s_combat_stack),
            r_irreversibility=_clamp01(self.r_irreversibility),
            u_mechanics=_clamp01(self.u_mechanics),
            p_equity_swing=_clamp01(self.p_equity_swing),
            is_forced_action=self.is_forced_action,
            ambiguous_mulligan=self.ambiguous_mulligan,
            close_combat_survival=self.close_combat_survival,
            multiple_lethal_lines=self.multiple_lethal_lines,
            stack_ordering_matters=self.stack_ordering_matters,
            last_removal_or_protection_disagreement=self.last_removal_or_protection_disagreement,
            midgame_role_pivot=self.midgame_role_pivot,
            search_model_disagreement=self.search_model_disagreement,
            unusual_grounded_interaction=self.unusual_grounded_interaction,
            high_stakes_draft_pick=self.high_stakes_draft_pick,
            unsupported_mechanical_state=self.unsupported_mechanical_state,
        )

    def mandatory_reasons(self) -> tuple[str, ...]:
        reasons: list[str] = []
        if self.ambiguous_mulligan:
            reasons.append("ambiguous_mulligan_near_threshold")
        if self.close_combat_survival:
            reasons.append("close_combat_survival_outcomes")
        if self.multiple_lethal_lines:
            reasons.append("multiple_plausible_lethal_lines")
        if self.stack_ordering_matters:
            reasons.append("stack_interaction_ordering_matters")
        if self.last_removal_or_protection_disagreement:
            reasons.append("last_removal_or_protection_disagreement")
        if self.midgame_role_pivot:
            reasons.append("turn6_plus_strategic_role_pivot")
        if self.search_model_disagreement:
            reasons.append("search_vs_model_disagreement")
        if self.unusual_grounded_interaction:
            reasons.append("unusual_grounded_card_interaction")
        if self.high_stakes_draft_pick:
            reasons.append("high_stakes_draft_choice")
        return tuple(reasons)


@dataclass(frozen=True)
class RoutingThresholds:
    """Latency budgets and leverage thresholds for tiered selective hybrid routing."""

    t2_threshold: float = 0.42
    t3_threshold: float = 0.60
    reserve_clock_ms: float = 1200.0
    min_t2_budget_ms: float = 1500.0
    min_t3_budget_ms: float = 3500.0
    hard_external_cutoff_ms: float = 7000.0
    escalate_unsupported_mechanics: bool = False


@dataclass(frozen=True)
class RoutingDecision:
    """Tier assignment, leverage breakdown, and parallel-hedged latency budget."""

    tier: str  # "T0" | "T1" | "T2" | "T3"
    leverage_score: float
    component_contributions: dict[str, float]
    mandatory_reasons: tuple[str, ...] = ()
    hedged_budget_ms: float = 0.0
    escalate_external: bool = False
    unsupported_mechanics_warning: bool = False
    downgraded_for_clock: bool = False
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["mandatory_reasons"] = list(self.mandatory_reasons)
        return d


def score_decision_leverage(features: RoutingFeatureVector) -> tuple[float, dict[str, float]]:
    """Compute Audit §3.6 normalized leverage score ``L(s) in [0, 1]`` and per-term contributions."""
    nf = features.normalized()
    contribs = {
        "u_action": round(LEVERAGE_WEIGHTS["u_action"] * nf.u_action, 5),
        "d_policy": round(LEVERAGE_WEIGHTS["d_policy"] * nf.d_policy, 5),
        "s_combat_stack": round(LEVERAGE_WEIGHTS["s_combat_stack"] * nf.s_combat_stack, 5),
        "r_irreversibility": round(LEVERAGE_WEIGHTS["r_irreversibility"] * nf.r_irreversibility, 5),
        "u_mechanics": round(LEVERAGE_WEIGHTS["u_mechanics"] * nf.u_mechanics, 5),
        "p_equity_swing": round(LEVERAGE_WEIGHTS["p_equity_swing"] * nf.p_equity_swing, 5),
    }
    total = round(_clamp01(sum(contribs.values())), 5)
    return total, contribs


def calibrate_t3_threshold(
    leverage_scores: list[float],
    *,
    target_escalation_rate: float = 0.125,
    floor: float = 0.45,
    ceiling: float = 0.90,
) -> float:
    """Calibrate ``t3_threshold`` so approximately ``target_escalation_rate`` of eligible decisions escalate."""
    clean = sorted(_clamp01(s) for s in leverage_scores if math.isfinite(s))
    if not clean:
        return 0.60
    rate = max(0.01, min(0.50, float(target_escalation_rate)))
    idx = max(0, min(len(clean) - 1, int(math.floor((1.0 - rate) * len(clean)))))
    return round(max(floor, min(ceiling, clean[idx])), 4)


def route_decision(
    features: RoutingFeatureVector,
    *,
    remaining_clock_ms: float = 10000.0,
    thresholds: RoutingThresholds | None = None,
) -> RoutingDecision:
    """Assign a decision to ``T0`` / ``T1`` / ``T2`` / ``T3`` with deadline-aware hedging budget."""
    th = thresholds or RoutingThresholds()
    nf = features.normalized()
    score, contribs = score_decision_leverage(nf)
    mandatory = nf.mandatory_reasons()

    if nf.is_forced_action:
        return RoutingDecision(
            tier="T0",
            leverage_score=0.0,
            component_contributions={k: 0.0 for k in contribs},
            mandatory_reasons=(),
            hedged_budget_ms=0.0,
            escalate_external=False,
            unsupported_mechanics_warning=nf.unsupported_mechanical_state,
            rationale="forced_deterministic_action",
        )

    avail_ms = max(0.0, float(remaining_clock_ms) - max(0.0, float(th.reserve_clock_ms)))
    hedged_budget = min(float(th.hard_external_cutoff_ms), avail_ms)

    wants_t3 = bool(mandatory) or (score >= th.t3_threshold)
    wants_t2 = (not wants_t3) and (score >= th.t2_threshold)

    # Unsupported mechanics warning: do not blindly escalate as if external model were a rules oracle
    if nf.unsupported_mechanical_state and not th.escalate_unsupported_mechanics and not mandatory:
        wants_t3 = False
        wants_t2 = score >= th.t2_threshold

    downgraded = False
    if wants_t3:
        if avail_ms >= th.min_t3_budget_ms:
            return RoutingDecision(
                tier="T3",
                leverage_score=score,
                component_contributions=contribs,
                mandatory_reasons=mandatory,
                hedged_budget_ms=round(hedged_budget, 1),
                escalate_external=True,
                unsupported_mechanics_warning=nf.unsupported_mechanical_state,
                rationale=(
                    f"mandatory_escalation({','.join(mandatory)})"
                    if mandatory
                    else f"leverage_score({score:.3f})>=t3({th.t3_threshold:.3f})"
                ),
            )
        downgraded = True
        if avail_ms >= th.min_t2_budget_ms:
            return RoutingDecision(
                tier="T2",
                leverage_score=score,
                component_contributions=contribs,
                mandatory_reasons=mandatory,
                hedged_budget_ms=round(avail_ms, 1),
                escalate_external=False,
                unsupported_mechanics_warning=nf.unsupported_mechanical_state,
                downgraded_for_clock=True,
                rationale="t3_downgraded_to_t2_insufficient_clock",
            )
        return RoutingDecision(
            tier="T1",
            leverage_score=score,
            component_contributions=contribs,
            mandatory_reasons=mandatory,
            hedged_budget_ms=round(avail_ms, 1),
            escalate_external=False,
            unsupported_mechanics_warning=nf.unsupported_mechanical_state,
            downgraded_for_clock=True,
            rationale="t3_downgraded_to_t1_tight_clock",
        )

    if wants_t2:
        if avail_ms >= th.min_t2_budget_ms:
            return RoutingDecision(
                tier="T2",
                leverage_score=score,
                component_contributions=contribs,
                mandatory_reasons=(),
                hedged_budget_ms=round(avail_ms, 1),
                escalate_external=False,
                unsupported_mechanics_warning=nf.unsupported_mechanical_state,
                rationale=f"leverage_score({score:.3f})>=t2({th.t2_threshold:.3f})",
            )
        return RoutingDecision(
            tier="T1",
            leverage_score=score,
            component_contributions=contribs,
            mandatory_reasons=(),
            hedged_budget_ms=round(avail_ms, 1),
            escalate_external=False,
            unsupported_mechanics_warning=nf.unsupported_mechanical_state,
            downgraded_for_clock=True,
            rationale="t2_downgraded_to_t1_tight_clock",
        )

    return RoutingDecision(
        tier="T1",
        leverage_score=score,
        component_contributions=contribs,
        mandatory_reasons=(),
        hedged_budget_ms=round(avail_ms, 1),
        escalate_external=False,
        unsupported_mechanics_warning=nf.unsupported_mechanical_state,
        downgraded_for_clock=downgraded,
        rationale="routine_local_fast_policy",
    )


def extract_routing_features_from_state(
    *,
    legal_option_count: int,
    candidate_scores: dict[str, float] | None = None,
    policy_proposals: dict[str, str] | None = None,
    phase: str = "",
    turn_number: int = 1,
    stack_size: int = 0,
    attackers_or_blockers_count: int = 0,
    hero_life: float = 20.0,
    opp_life: float = 20.0,
    mechanical_coverage: float = 1.0,
    is_mulligan: bool = False,
    mulligan_ev_margin: float | None = None,
    close_combat_survival: bool = False,
    multiple_lethal_lines: bool = False,
    last_removal_or_protection_disagreement: bool = False,
    role_changed: bool = False,
) -> RoutingFeatureVector:
    """Derive a ``RoutingFeatureVector`` from structured decision-time signals."""
    if legal_option_count <= 1:
        return RoutingFeatureVector(is_forced_action=True)

    # U_action: ambiguity between top-2 candidate scores (closer scores => higher ambiguity)
    u_action = 0.0
    scores = sorted((float(v) for v in (candidate_scores or {}).values() if math.isfinite(v)), reverse=True)
    if len(scores) >= 2:
        gap = max(0.0, scores[0] - scores[1])
        u_action = _clamp01(1.0 - (gap / 0.15))
    elif legal_option_count >= 3:
        u_action = min(0.6, 0.15 * (legal_option_count - 1))

    # D_policy: fraction of independent policy sources disagreeing with majority
    d_policy = 0.0
    search_disagree = False
    if policy_proposals and len(policy_proposals) >= 2:
        vals = [v for v in policy_proposals.values() if v]
        if len(vals) >= 2:
            distinct = len(set(vals))
            d_policy = _clamp01((distinct - 1) / (len(vals) - 1))
            if (
                "search" in policy_proposals
                and "local_model" in policy_proposals
                and policy_proposals["search"] != policy_proposals["local_model"]
            ):
                search_disagree = True

    # S_combat_stack: combat/stack tactical density
    low_phase = str(phase or "").lower()
    in_combat = "combat" in low_phase or "attack" in low_phase or "block" in low_phase
    s_combat_stack = _clamp01(
        (0.35 if in_combat else 0.0)
        + min(0.40, 0.10 * max(0, attackers_or_blockers_count))
        + min(0.45, 0.22 * max(0, stack_size))
    )

    # R_irreversibility: mulligans, stack interaction, lethal windows, or last-removal spending
    r_irrev = 0.20
    if is_mulligan:
        r_irrev = 0.85
    elif last_removal_or_protection_disagreement or multiple_lethal_lines or close_combat_survival:
        r_irrev = 0.80
    elif stack_size > 0 or in_combat:
        r_irrev = 0.55

    # U_mechanics: inverse of verified mechanical coverage
    u_mech = _clamp01(1.0 - float(mechanical_coverage))
    unsupported = mechanical_coverage < 0.75

    # P_equity_swing: higher stakes when life is low, spread between best/worst option is wide, or late game
    low_life_pressure = _clamp01((10.0 - min(hero_life, opp_life)) / 10.0)
    score_spread = _clamp01((scores[0] - scores[-1]) / 0.30) if len(scores) >= 2 else 0.25
    p_swing = _clamp01(0.50 * low_life_pressure + 0.50 * score_spread)

    ambiguous_mull = bool(is_mulligan and mulligan_ev_margin is not None and abs(mulligan_ev_margin) <= 0.035)
    stack_ordering = stack_size >= 2
    midgame_pivot = bool(turn_number >= 6 and role_changed)

    return RoutingFeatureVector(
        u_action=u_action,
        d_policy=d_policy,
        s_combat_stack=s_combat_stack,
        r_irreversibility=r_irrev,
        u_mechanics=u_mech,
        p_equity_swing=p_swing,
        is_forced_action=False,
        ambiguous_mulligan=ambiguous_mull,
        close_combat_survival=close_combat_survival,
        multiple_lethal_lines=multiple_lethal_lines,
        stack_ordering_matters=stack_ordering,
        last_removal_or_protection_disagreement=last_removal_or_protection_disagreement,
        midgame_role_pivot=midgame_pivot,
        search_model_disagreement=search_disagree,
        unusual_grounded_interaction=(not unsupported and u_mech >= 0.15 and stack_size > 0),
        unsupported_mechanical_state=unsupported,
    )


@dataclass(frozen=True)
class ArbitratedSelection:
    """Result of parallel-hedged local-vs-external arbitration (§3.7)."""

    selected_action: str
    source: str  # "local" | "external" | "verifier_override"
    external_used: bool
    external_missed_deadline: bool
    external_violated_verifier: bool
    reason: str
    details: dict[str, Any] = field(default_factory=dict)


def _enforce_local_verifier(
    local_action: str,
    *,
    legal_actions: set[str] | None,
    forbidden: set[str],
    mandatory: set[str],
) -> tuple[str, str]:
    """Validate *local_action* against mandatory, forbidden, and legal action constraints."""
    chosen = local_action
    src = "local"
    if mandatory:
        allowed_mandatory = sorted(
            a for a in mandatory if a not in forbidden and (legal_actions is None or a in legal_actions)
        )
        if (
            chosen not in mandatory
            or chosen in forbidden
            or (legal_actions is not None and chosen not in legal_actions)
        ):
            if allowed_mandatory:
                return allowed_mandatory[0], "verifier_override"
            return sorted(mandatory)[0], "verifier_override"
        return chosen, src

    is_illegal = legal_actions is not None and chosen not in legal_actions
    is_forbidden = chosen in forbidden
    if (is_illegal or is_forbidden) and legal_actions:
        safe = sorted(a for a in legal_actions if a not in forbidden)
        if safe:
            return safe[0], "verifier_override"
    return chosen, src


def arbitrate_hedged_candidates(
    *,
    local_action: str,
    external_action: str | None,
    external_elapsed_ms: float | None,
    hedged_budget_ms: float,
    legal_actions: set[str] | None = None,
    verified_forbidden_actions: set[str] | None = None,
    verified_mandatory_actions: set[str] | None = None,
) -> ArbitratedSelection:
    """Deadline-aware, verifier-first arbitration between local and external answers (§3.7).

    Invariant: if the external model arrives late, proposes an illegal option, or
    contradicts a verified mechanical constraint (forbidden lethal-block trap or
    mandatory survival/lethal line), the verified/local candidate wins and never
    returns a verified-forbidden or illegal action when a safe legal option exists.
    """
    forbidden = verified_forbidden_actions or set()
    mandatory = verified_mandatory_actions or set()

    # Check if external missed deadline or failed to respond
    if external_action is None or external_elapsed_ms is None or external_elapsed_ms > hedged_budget_ms:
        chosen, src = _enforce_local_verifier(
            local_action,
            legal_actions=legal_actions,
            forbidden=forbidden,
            mandatory=mandatory,
        )
        return ArbitratedSelection(
            selected_action=chosen,
            source=src,
            external_used=False,
            external_missed_deadline=True,
            external_violated_verifier=False,
            reason="external_missed_deadline_or_absent",
        )

    # Enforce legality & verified mechanical constraints on external answer
    ext_illegal = legal_actions is not None and external_action not in legal_actions
    ext_forbidden = external_action in forbidden
    ext_misses_mandatory = bool(mandatory and external_action not in mandatory)
    if ext_illegal or ext_forbidden or ext_misses_mandatory:
        chosen, src = _enforce_local_verifier(
            local_action,
            legal_actions=legal_actions,
            forbidden=forbidden,
            mandatory=mandatory,
        )
        return ArbitratedSelection(
            selected_action=chosen,
            source=src,
            external_used=False,
            external_missed_deadline=False,
            external_violated_verifier=True,
            reason="external_contradicted_verified_constraint",
            details={
                "external_action": external_action,
                "ext_illegal": ext_illegal,
                "ext_forbidden": ext_forbidden,
                "ext_misses_mandatory": ext_misses_mandatory,
            },
        )

    return ArbitratedSelection(
        selected_action=external_action,
        source="external",
        external_used=True,
        external_missed_deadline=False,
        external_violated_verifier=False,
        reason="external_validated_within_budget",
    )
