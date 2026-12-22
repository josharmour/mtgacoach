"""Persistent, adaptive GAME PLAN layer for live coaching.

The :class:`GamePlan` is the *strategic spine* that sits between the static deck
archetype summary (``coach._deck_strategy``) and the per-decision tactical
executor (the tactical advisor). It names 1-2 win
conditions and the concrete path to each, plus the current threat assessment and
"what to develop next", and is then threaded into every tactical decision so the
coach *develop toward a win* instead of reacting one snapshot at a
time.

Cadence is deliberately slow: a plan is (re)formed only on **material** changes
with a cooldown and one background call at a time. Tactical decisions keep
using the existing plan and current state while it refreshes.

the coaching session can share one :class:`GamePlanManager`, preserving the
same strategy across modes without competing background model requests.

Grounding (2026-10-06): plans used to be free-form ("Empty-library Fblthp win"
with 25 cards in the library, "ramp via Murmuring Volume" while dying). Every
plan is now formed from :mod:`arenamcp.board_assessment` facts (clocks, race,
role, lethal flags, mana budget per turn), must name a role and a mana-legal
T/T+1/T+2 turn plan, and is validated against those facts before use:
unrealistic win conditions are dropped, a role that contradicts a lethal or
dead-in-two assessment is replaced, and unaffordable or not-in-hand casts are
trimmed. Per-decision prompts lead with the freshly recomputed ROLE, this
turn's step and the facts (:meth:`GamePlanManager.strategy_block`).

Lines (2026-10-07, multi-turn planning WP9): the plan call sees the line
search's CANDIDATE LINES, and the validated turn plan is replayed through the
search (``line_search.evaluate_plan``): each turn's mana comes from the plan's
own land drops (a land that enters tapped pays from the next turn), and a plan
whose line dies sooner than the best line has its T step replaced by the best
one while we are surviving, but only with line evaluation: the guards
ship in shadow mode, which logs the replacement as an issue. The opponent's
instant-speed interaction risk
(``opponent_tricks``, advisory) is one more fact line, without card names.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import os
import re
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from arenamcp.backend_health import is_backend_error_text
from arenamcp.cost_reduction import _reduction_for, _spell_colors, _static_reducers
from arenamcp.loyalty_timing import (
    LOYALTY_TIMING,
    additional_activation,
    conflicting_loyalty_sequence,
    strip_conflicting_activation,
    walkers_in,
)
from arenamcp.match_context import STRATEGIC_POLICY_CORE
from arenamcp.opponent_read import OpponentRead
from arenamcp.plan_ledger import PlanLedger

logger = logging.getLogger(__name__)


# ----- LLM call discipline ----------------------------------------------------
#
# Shared by the game plan, the deck playbook (coach.py) and the win-in-N worker
# (standalone.py). Evidence, 2026-10-06 session log: about half of the one
# shared vLLM server's slot time went to background calls (139 game-plan calls
# in 1.8 h, 19 deck-playbook runs for 4-5 decks, 31 win-in-N calls of which
# none was ever read), and decision calls overlapping one of them ran p50
# 3.1 s instead of 1.8 s. Background strategy therefore runs one call at a
# time, labelled and deprioritised, and never while the model server's
# circuit breaker is open.

# vLLM priority scheduling: lower runs sooner, default 0. Background strategy
# yields to decisions and to the user's other clients (Hermes) on the server.
BACKGROUND_PRIORITY = 10


def accepted_call_kwargs(backend: Any, **optional: Any) -> dict[str, Any]:
    """The ``optional`` keyword arguments that ``backend.complete`` accepts.

    ``call_class``, ``priority`` and ``cancel_event`` are newer ProxyBackend
    keywords; an older or test backend would raise TypeError, and every
    caller's TypeError fallback then drops ALL keywords (budget, effort,
    schema). ``None`` values are never passed.
    """
    wanted = {key: value for key, value in optional.items() if value is not None}
    complete = getattr(backend, "complete", None)
    if not wanted or complete is None:
        return {}
    try:
        params = inspect.signature(complete).parameters
    except (TypeError, ValueError):
        return {}
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return wanted
    return {key: value for key, value in wanted.items() if key in params}


def _backend_flag(backend: Any, name: str) -> bool | None:
    """Call a boolean backend method if its class defines one; None otherwise.

    Looked up on the class so a ``Mock`` backend (whose attributes all exist
    and return truthy mocks) never reads as "breaker open".
    """
    if backend is None or getattr(type(backend), name, None) is None:
        return None
    try:
        value = getattr(backend, name)()
    except Exception as error:
        logger.debug("backend %s() failed: %s", name, error)
        return None
    return value if isinstance(value, bool) else None


def llm_available(backend: Any) -> bool:
    """False only while the model server's circuit breaker is open."""
    flag = _backend_flag(backend, "available")
    return True if flag is None else flag


def background_llm_allowed(backend: Any) -> bool:
    """Whether background strategy may call the model now.

    Stricter than :func:`llm_available`: the breaker reports background work
    blocked after a few fresh failures, before it opens for everyone.
    """
    blocked = _backend_flag(backend, "background_blocked")
    if blocked is not None:
        return not blocked
    return llm_available(backend)


def circuit_snapshot(backend: Any) -> dict[str, Any]:
    """The backend's breaker snapshot (``{}`` when it has none)."""
    if backend is None or getattr(type(backend), "circuit_snapshot", None) is None:
        return {}
    try:
        snapshot = backend.circuit_snapshot()
    except Exception as error:
        logger.debug("circuit snapshot failed: %s", error)
        return {}
    return dict(snapshot) if isinstance(snapshot, dict) else {}


def is_unavailable_text(text: Any) -> bool:
    """True for the proxy's skip sentinel: nothing was asked, the server is down.

    "[BACKEND ERROR] model server unavailable (circuit open; retry in Ns)",
    or "(backend down; background call skipped)" for background work.
    """
    lowered = str(text).lower()
    return is_backend_error_text(text) and (
        "model server unavailable" in lowered or "circuit open" in lowered
    )


def is_skipped_call_text(text: Any) -> bool:
    """A skip or a client-side cancellation (superseded/dropped), never a server failure."""
    return is_unavailable_text(text) or (
        is_backend_error_text(text) and "request cancelled" in str(text).lower()
    )


@dataclass
class _OpeningTiming:
    """Time from a quiet opening or first admission. Never include IDs, cards or text."""

    on_play: bool
    origin: str = "quiet"
    started_ns: int = field(default_factory=time.monotonic_ns)
    marks: dict[str, int] = field(default_factory=dict)
    result: str = "pending"

    def mark(self, stage: str) -> None:
        self.marks.setdefault(stage, (time.monotonic_ns() - self.started_ns) // 1_000_000)

    def close_shadow_window(self) -> None:
        if "shadow_quiet_ms" in self.marks and "shadow_closed_ms" not in self.marks:
            self.mark("shadow_closed_ms")

    def snapshot(self) -> dict:
        return {
            "origin": self.origin,
            "on_play": self.on_play,
            **self.marks.copy(),
            "first_result": self.result,
            "prompt_ms": (time.monotonic_ns() - self.started_ns) // 1_000_000,
        }


class StrategicLane:
    """At most one background strategic model job in flight, process-wide.

    Jobs: the game plan, the deck playbook and the win-in-N worker. The coach,
    re-initialised coaches each build their own backend and
    manager, so this cannot live on an instance. Acquiring returns a token
    that only its owner can release; a holder older than ``MAX_HOLD_S`` is
    presumed leaked and may be replaced.
    """

    MAX_HOLD_S = 300.0

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._token: object | None = None
        self._job = ""
        self._since = 0.0
        self._reserved_job = ""
        self._reserved_until = 0.0
        self._deck_handoff: _OpeningTiming | None = None

    def reserve_next(self, job: str, seconds: float, *, opening: _OpeningTiming | None = None) -> None:
        """Bounded handoff: the cancelled owner must still release its own token."""
        with self._cond:
            # Reservation signals cancellation intent. Only the current deck
            # owner's matching release confirms the client lane became free.
            if opening is not None:
                opening.mark("deck_cancel_requested_ms")
                if self._job == "deck_playbook":
                    self._deck_handoff = opening
            self._reserved_job = job
            self._reserved_until = time.monotonic() + max(0.0, seconds)
            self._cond.notify_all()

    def _available_locked(self, job: str) -> bool:
        reserved = self._reserved_job and time.monotonic() < self._reserved_until
        return self._free_locked() and (not reserved or self._reserved_job == job)

    @property
    def holder(self) -> str | None:
        with self._cond:
            return self._job if self._token is not None else None

    def _free_locked(self) -> bool:
        if self._token is None:
            return True
        if time.monotonic() - self._since > self.MAX_HOLD_S:
            logger.warning(
                "Strategic lane: %s held for over %.0fs; presuming it leaked", self._job, self.MAX_HOLD_S
            )
            return True
        return False

    def _take_locked(self, job: str) -> object:
        token = object()
        self._deck_handoff = None  # a presumed leak is not a release
        self._token, self._job, self._since = token, job, time.monotonic()
        if self._reserved_job == job or self._since >= self._reserved_until:
            self._reserved_job, self._reserved_until = "", 0.0
        return token

    def try_acquire(self, job: str) -> object | None:
        """Take the lane now, or return None when another job holds it."""
        with self._cond:
            return self._take_locked(job) if self._available_locked(job) else None

    def acquire(self, job: str, timeout: float, *, abort: Callable[[], bool] | None = None) -> object | None:
        """Wait up to ``timeout`` seconds for the lane (None on timeout or abort)."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while not self._available_locked(job):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or (abort is not None and abort()):
                    return None
                self._cond.wait(min(remaining, 1.0))
            return self._take_locked(job)

    def release(self, token: object | None) -> None:
        with self._cond:
            if token is not None and token is self._token:
                if self._deck_handoff is not None:
                    self._deck_handoff.mark("deck_lane_released_ms")
                    self._deck_handoff = None
                self._token, self._job = None, ""
                self._cond.notify_all()

    def wait_idle(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds until no job holds the lane."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._token is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(min(remaining, 0.25))
            return True


STRATEGIC_LANE = StrategicLane()


# Strong, compact instruction. The model returns STRICT JSON so we can render a
# stable prompt block for the planner and a one-line intro for spoken advice.
GAME_PLAN_INSTRUCTIONS = (
    """You are a Magic: The Gathering strategic planner forming a PERSISTENT GAME PLAN.
Given the current board, hand, mana, life totals, the deterministic BOARD FACTS and the Oracle-grounded deck playbook, decide WHO IS THE BEATDOWN, how this game is won, and what to do on each of our next three turns, like a strong human player looking 2-3 turns ahead.

BOARD FACTS are computed from the live board (clocks through best blocks, race, lethal flags, mana budget per turn). Treat them as hard facts:
- ROLE must equal the ASSESSED ROLE unless role_reason names a concrete board fact the assessment missed. If the facts say OPPONENT HAS LETHAL ON BOARD or DEAD IN 2, the role is defender or control/stabilize unless we have lethal first, or the assessed role is race because only attacking survives (or none of ours can block their lethal attack): then the role is race and T attacks as that line does.
- The turn plan covers T (this turn if it is ours, else our next turn), T+1 and T+2 (our following turns). Each turn's "cast" list may name ONLY cards in our hand now (or castable from our graveyard), each card at most once, and their combined mana value must fit that turn's MANA BUDGET with the colours available. A card we hope to draw goes in "hold" as "if drawn: <name>", never in "cast".
- When BOARD FACTS lists CANDIDATE LINES (a deterministic 2-turn search), build "turns" from one of them and keep its attack/hold posture unless you name a concrete card or combat reason.
- As defender/control, prioritise creatures that block and removal on attackers over card draw, mana rocks or cycling until the clock is under control. As aggressor, maximise damage; spend removal on blockers.
- Win conditions must be realistic for the CURRENT state: no empty-library/alternate wins while the library is large, and no combo whose pieces are not in hand or on the battlefield (label a needed draw explicitly). A win route through a card in our graveyard is only real when it can actually come back — its own rules text recurs it (retrace, flashback, embalm, eternalize, escape, ...) or the plan names the recursion line; a card only in exile is out of the game.
Use the deck list and remaining library to identify realistic engines, outs and backup plans; cards in the library are possibilities, not cards in hand or guaranteed draws. Rules are quoted for the cards seen this game and for the playbook's key cards; a library card listed by name only has no quoted rules, so do not invent abilities for it. Preserve the prior plan when still sound, and adapt when its assumptions change.
Removal and tutoring are conditional decisions: compare the current threat, timing, mana and opportunity cost. Hold interaction when that protects the winning line; remove a threat when it prevents loss or unlocks progress. A tutor should find the currently useful legal card still in the library, with a feasible follow-up, rather than repeat an old preferred target.
"""
    + LOYALTY_TIMING
    + """ For each turn using loyalty, list every planned activation in loyalty_activations, e.g. [{"source":"walker name","cost":1}]. Describe its purpose in hold.
When an ability can spend an attacker, compare using it now with attacking first and activating after combat.
Name the attacker in attack. For a postcombat loyalty sacrifice, add postcombat_sacrifice to that turn with the exact walker and attacker names and signed loyalty cost, e.g. {"source":"walker name","attacker":"creature name","cost":-2}. Omit this field for other lines. Compare removing a visible mana engine with pumping, using the actual combat forecast.
Use the playbook's conditional decision rules, not just its archetype or finishers. Evaluate commander deployment/recovery from its actual rules and current tax. Do not treat a desirable library card as an available plan.
The MATCH LEDGER (when present) is the record of this match: each turn's planned step, what we actually did, and how life and board moved. Learn from it: keep the prior plan's win condition while the ledger shows progress toward it; change it when the ledger shows it failing (two of our turns without damage or board gain while pursuing it, a planned cast repeatedly not made, a large life loss). Carry forward the prior plan's lessons that still hold and add new ones from the ledger; a lesson is a short observation about this match, not a general principle.
Keep internal reasoning concise and concrete (verify exact hand/board cards, clocks, and win path), then emit ONE minified single-line JSON object promptly (no prose, no markdown, no pretty-print whitespace, <=160 visible JSON tokens).
OMIT empty/default keys: omit unused land/cast/attack/hold inside turns; omit role_reason when role equals the assessed role; omit lessons unless prior lessons or MATCH LEDGER provide a concrete match insight; omit active_mechanisms, resource_priorities, and assumptions unless a specific non-obvious playbook constraint applies (max 1 item, <=8 words each).
Required keys (minified single-line JSON):
{"role":"aggressor|defender|race|control/stabilize|undetermined","turns":[{"turn":"T","land":"<if played>","cast":["<exact hand card>"],"attack":"<attackers or none>","hold":"<=8 words"},{"turn":"T+1"},{"turn":"T+2"}],"win_conditions":["<=7 words"],"path":"<=14 words turn shorthand","threat":"<=8 words","develop_next":"<=7 words","switch_if":["<=9 words"]}
Optional keys only when needed: "role_reason":"<=12 words" (only when role differs from assessed role), "lessons":["<=8 words"] (from prior lessons or MATCH LEDGER), "active_mechanisms":["<playbook mechanism ID>"], "resource_priorities":["<=8 words"], "assumptions":["<=8 words"]."""
)
GAME_PLAN_PROMPT = STRATEGIC_POLICY_CORE + "\n" + GAME_PLAN_INSTRUCTIONS


# A short update uses the same validated GamePlan fields as a full strategic review.
LIVE_PLAN_INSTRUCTIONS = (
    """Choose the line from the supplied deck playbook that fits this match.
Use BOARD FACTS, the current hand, the mana available and the prior plan. Keep a sound line.
Give one win condition, our next play or hold, and the specific opposing play or draw that
would change it. Follow a feasible candidate line when one is supplied. Cast only cards
available from hand, graveyard or command zone at their actual cost. Treat draws as conditional.
"""
    + LOYALTY_TIMING
    + """ List each planned loyalty use in that turn's loyalty_activations, e.g. [{"source":"walker name","cost":1}], and describe it in hold.
Return ONLY ONE minified single-line JSON object (no markdown, <=110 visible JSON tokens), using crisp short phrases. T is our next actionable turn and T+1 is our following turn. For a planned postcombat loyalty sacrifice, name the attacker in attack and add postcombat_sacrifice to the turn: {"source":"walker name","attacker":"creature name","cost":-2}. Omit it for other plays.
Compare disrupting visible mana engines with attacking. If the combat forecast holds, explain what changes that forecast before relying on attack damage.
Use exact card names and OMIT unused land/cast/attack/hold keys inside turns:
{"role":"assessed role","win_conditions":["<=7 words"],"path":"<=12 words","develop_next":"<=7 words","turns":[{"turn":"T","land":"<if played>","cast":["<card>"],"attack":"<attackers or none>","hold":"<=8 words"},{"turn":"T+1"}],"switch_if":["<=9 words"]}"""
)
LIVE_PLAN_PROMPT = STRATEGIC_POLICY_CORE + "\n" + LIVE_PLAN_INSTRUCTIONS


# The assessed race reasons that attacking is what survives (``board_assessment._role``, ledger #161).
_RACE_TO_SURVIVE = re.compile(
    r"\bonly attacking survives\b|\battacking survives\b|\bnone of ours can block it\b"
)


@dataclass
class GamePlan:
    """A persistent strategic plan for the current game."""

    win_conditions: list[str] = field(default_factory=list)
    path: str = ""
    threat: str = ""
    develop_next: str = ""
    turn_formed: int = 0
    raw: str = ""
    active_mechanisms: list[str] = field(default_factory=list)
    resource_priorities: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    # Grounded fields (board_assessment): role, the validated T/T+1/T+2 steps
    # (absolute turn numbers), when to switch, and what validation repaired.
    role: str = ""
    role_reason: str = ""
    turn_plan: list[dict] = field(default_factory=list)
    switch_if: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    facts: dict = field(default_factory=dict)
    # What has worked and not worked so far this match (carried across reforms
    # and refreshed from the match ledger; see plan_ledger.py).
    lessons: list[str] = field(default_factory=list)
    # Reasoning effort the plan was formed with ("low" for a quick first plan
    # that a high-effort reform then deepens at the next quiet moment).
    effort: str = ""
    # The opposing board the plan was written from (board_basis): creatures with
    # power/toughness and threat keywords, noncreature permanents, their life.
    # Prompts flag the plan's lines once that board has changed.
    basis: dict = field(default_factory=dict)
    # Programmatic upkeep log (E5): one entry per code-applied change, e.g.
    # "T7: role defender <- aggressor (opponent's clock)". Rendered into the
    # planner block so decisions see how the plan evolved; never rewritten by
    # the model.
    updates: list[str] = field(default_factory=list)
    # Route cards backing the win conditions (E5): names visible when the plan
    # was validated. When every one of them has left our visible zones, the win
    # route is gone and the plan is reformed ("win route lost").
    route_cards: list[str] = field(default_factory=list)
    # Structured upkeep state (E5a), recomputed by code on every observation —
    # never written by the model. route_state tracks the live win route
    # (status + where each route card sits); engines tracks which plan-
    # committed pieces are in play or lost; next_steps carries the upcoming
    # turn-plan steps.
    route_state: dict = field(default_factory=dict)
    engines: dict = field(default_factory=dict)
    next_steps: list[str] = field(default_factory=list)
    live_synergies: list[dict] = field(default_factory=list)
    one_step_synergies: list[dict] = field(default_factory=list)
    active_switches: list[dict] = field(default_factory=list)
    applied_directives: list[dict] = field(default_factory=list)
    # A late first answer can supply an objective, never a current turn line.
    objective_only: bool = False

    def is_empty(self) -> bool:
        return not (self.win_conditions or self.path or self.develop_next or self.turn_plan)

    def step_for(self, turn: int) -> dict | None:
        return next((step for step in self.turn_plan if step.get("turn") == turn), None)

    def as_planner_block(self, *, with_role_and_turns: bool = True, state: dict | None = None) -> str:
        """Multi-line block injected into the ActionPlanner per-decision prompt.

        ``with_role_and_turns=False`` omits the role and turn-plan lines when
        :func:`compose_strategy_block` has already rendered them up front.
        """
        wins = "; ".join(w for w in self.win_conditions if w) or "(undetermined)"
        if self.objective_only:
            return (
                f"\nEarlier objective from turn {self.turn_formed} (unverified): {wins}. "
                "Recheck viability against the current board. Choose a fresh line."
            )
        lines = [f"\nGAME PLAN (formed turn {self.turn_formed} — your strategic spine for this game):"]
        if self.role and with_role_and_turns:
            reason = f" — {self.role_reason}" if self.role_reason else ""
            lines.append(f"  Role: {self.role.upper()}{reason}")
        if self.turn_plan and with_role_and_turns:
            steps = (
                [_with_progress(step, None, state) for step in self.turn_plan]
                if isinstance(state, dict)
                else self.turn_plan
            )
            lines.append(
                "  Turn plan: " + " | ".join(f"T{step['turn']}: {step_text(step)}" for step in steps)
            )
        lines.append(f"  Win condition(s): {wins}")
        if self.route_state:
            status = str(self.route_state.get("status") or "unknown")
            pieces = self.route_state.get("pieces") or {}
            detail = ", ".join(f"{name} ({zone})" for name, zone in pieces.items())
            lines.append(f"  Live route: {status}" + (f" — {detail}" if detail else ""))
        if self.engines:
            in_play = [str(name) for name in self.engines.get("in_play") or []]
            lost = [str(name) for name in self.engines.get("lost") or []]
            if in_play:
                lines.append("  Engines in play: " + ", ".join(in_play))
            if lost:
                lines.append("  Engines lost: " + ", ".join(lost))
        if self.next_steps:
            lines.append("  Next steps: " + " | ".join(str(step) for step in self.next_steps[:3]))
        if self.path:
            lines.append(f"  Path to win: {self.path}")
        if self.switch_if:
            lines.append("  Switch if: " + "; ".join(self.switch_if))
        if self.threat:
            lines.append(f"  Biggest threat: {self.threat}")
        if self.develop_next:
            lines.append(f"  Develop next: {self.develop_next}")
        lines.extend(f"  Active mechanism: {item}" for item in self.active_mechanisms)
        lines.extend(f"  Resource priority: {item}" for item in self.resource_priorities)
        lines.extend(f"  Recheck assumption: {item}" for item in self.assumptions)
        lines.extend(f"  Lesson so far: {item}" for item in self.lessons)
        lines.extend(f"  Plan update: {item}" for item in self.updates[-4:])
        if self.live_synergies:
            lines.append(
                "  Live synergies: "
                + "; ".join(
                    f"{' + '.join(s.get('names') or ())} ({s.get('outcome', '')})"
                    for s in self.live_synergies[:4]
                )
            )
        if self.one_step_synergies:
            step_parts = []
            for s in self.one_step_synergies[:4]:
                missing_names = s.get("missing_names") or ()
                if missing_names:
                    copies = int(s.get("copies_in_library") or 0)
                    lib_note = f" ({copies} in library)" if copies > 0 else ""
                    detail = f"missing: {', '.join(missing_names)}{lib_note}"
                elif int(s.get("mana_shortfall") or 0) > 0:
                    detail = f"needs: +{int(s['mana_shortfall'])} mana"
                elif int(s.get("turn_wait") or 0) > 0:
                    detail = f"wait: {int(s['turn_wait'])} turn(s)"
                else:
                    detail = "missing: 0 mana"
                step_parts.append(f"{' + '.join(s.get('names') or ())} [{detail}]")
            lines.append("  One step away: " + "; ".join(step_parts))
        if self.active_switches:
            switch_strs: list[str] = []
            for sw in self.active_switches[:3]:
                entry = f"{sw.get('threat_class', '')}: {sw.get('rule', '')}"
                bits: list[str] = []
                for key_name, label in (
                    ("prioritize_names", "Prioritize"),
                    ("hold_up_names", "Hold up"),
                    ("trim_or_delay_names", "Delay"),
                ):
                    names = [str(n) for n in (sw.get(key_name) or ()) if str(n).strip()]
                    if names:
                        bits.append(f"{label}: {', '.join(names[:4])}")
                if bits:
                    entry += f" [{' | '.join(bits)}]"
                switch_strs.append(entry)
            lines.append("  Active matchup switch: " + "; ".join(switch_strs))
        lines.append(
            "  Develop toward this win, but treat the plan as conditional guidance. "
            "The current board, stack, legal choices and immediate survival/lethal "
            "override an older line. Re-evaluate removal targets and tutor choices "
            "now; do not spend interaction or tutor just because it is available. "
            "Holding mana or passing is correct when it protects the stronger line."
        )
        return "\n".join(lines)

    def render(self, *, with_role_and_turns: bool = True, state: dict | None = None) -> str:
        """Render the plan block including live/1-step synergies (alias for :meth:`as_planner_block`)."""
        return self.as_planner_block(with_role_and_turns=with_role_and_turns, state=state)

    def as_coach_intro(self) -> str:
        """One-line plan framing prepended to spoken coach advice."""
        if self.objective_only:
            return ""
        primary = next((w for w in self.win_conditions if w), "")
        bits = []
        if self.path:
            bits.append(self.path)
        elif primary:
            bits.append(primary)
        if primary and self.path:
            bits.append(f"win: {primary}")
        return "Plan: " + "; ".join(b for b in bits if b) if bits else ""

    def as_payload(self) -> dict[str, Any]:
        """JSON-safe structured form for UI emission (desktop strategy card)."""
        return {
            "win_conditions": [w for w in self.win_conditions if w],
            "path": self.path,
            "threat": self.threat,
            "develop_next": self.develop_next,
            "turn_formed": self.turn_formed,
            "active_mechanisms": self.active_mechanisms,
            "resource_priorities": self.resource_priorities,
            "assumptions": self.assumptions,
            "role": self.role,
            "role_reason": self.role_reason,
            "turn_plan": [dict(step) for step in self.turn_plan],
            "switch_if": list(self.switch_if),
            "issues": list(self.issues),
            "lessons": list(self.lessons),
            "updates": list(self.updates),
            "route_cards": list(self.route_cards),
            "route_state": dict(self.route_state),
            "engines": dict(self.engines),
            "next_steps": list(self.next_steps),
            "live_synergies": [dict(item) for item in self.live_synergies],
            "one_step_synergies": [dict(item) for item in self.one_step_synergies],
            "active_switches": [dict(item) for item in self.active_switches],
            "applied_directives": [dict(item) for item in self.applied_directives],
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize the plan including synergies (alias for :meth:`as_payload`)."""
        return self.as_payload()


def step_text(step: dict) -> str:
    """'play Island; cast Undulating Witness; attack: none; hold: UU for Countersculpt'."""
    bits = []
    if step.get("land"):
        bits.append(f"play {step['land']}")
    casts = [c for c in step.get("cast") or [] if c]
    bits.append("cast " + " + ".join(casts) if casts else "no cast")
    attack = str(step.get("attack") or "").strip()
    if attack:
        bits.append(f"attack: {attack}")
    hold = str(step.get("hold") or "").strip()
    if hold:
        bits.append(f"hold: {hold}")
    return "; ".join(bits)


# --- validation against board facts -------------------------------------------

# Our-library alternate wins ("win when the trigger resolves with an empty
# library", "mill-out", "draw out the deck"). Opponent-library mill is a
# different plan and is not rejected here.
_LIBRARY_WIN = re.compile(
    r"empty[- ]library|library (?:is |to |at )?(?:zero|0|empty)|\bmill[- ]?out\b|library[- ]out"
    r"|deck(?:s|ing)? (?:my|our)sel(?:f|ves)|draw (?:out )?(?:our|my) (?:whole |entire )?(?:deck|library)"
    r"|(?:my|our) library (?:runs|is) out|deplet\w* (?:our |my |the )?library|empty (?:our|my|the) library"
    r"|mill (?:ourselves|myself|our library|my library)",
    re.IGNORECASE,
)
_OPPONENT_LIBRARY = re.compile(
    r"\b(?:opponent|opp|their)(?:'s)? (?:library|deck)\b|\bmill (?:the )?(?:opponent|them)\b", re.I
)
_DRAW_LABEL = re.compile(
    r"\bif drawn\b|\bdraw(?:s|ing)? into\b|\bdrawn\b|\btop-?deck|\bdig\b|\bfind\b|\btutor|\bsearch|\bredraw"
    r"|\bseek(?:s|ing)?\b|\bcascade\b|\bdiscover\b",
    re.I,
)
_LIBRARY_FINDER_ORACLE = re.compile(
    r"\bseek (?:a|an|two|three)\b(?![^.,;\n]*\b(?:basic\s+)?(?:land|plains|island|swamp|mountain|forest|gate|desert)\b)"
    r"|\bsearch your library for (?:a|an|up to \w+) (?:nonland |creature |artifact |enchantment |instant |sorcery |planeswalker |legendary )?card\b"
    r"|\bcascade\b|\bdiscover \d+\b",
    re.I,
)
_REPEATABLE_FINDER_LINE = re.compile(
    r":|\bat the beginning of\b|\bwhenever\b|\bwhen [^.:\n]*\bdies\b",
    re.I,
)
_SPENT_ETB_OR_CAST_LINE = re.compile(r"\bwhen [^.:\n]*\benters\b|\bcascade\b", re.I)


def _has_accessible_library_finder(state: dict) -> bool:
    """True when a commander or repeatable permanent we control can seek/tutor nonland cards from the library."""
    local = _local_seat(state)
    # 1. Our commanders in the command zone (cast, ETB, or repeatable finders are all live).
    for cmd in _our_commanders(state):
        card = getattr(cmd, "card", None)
        if not isinstance(card, dict):
            continue
        if "land" in str(card.get("type_line") or "").lower():
            continue
        if _LIBRARY_FINDER_ORACLE.search(str(card.get("oracle_text") or "")):
            return True

    # 2. Repeatable/activatable nonland finders we control on the battlefield (ignore spent ETB/cascade).
    for card in state.get("battlefield") or ():
        if not isinstance(card, dict) or card.get("is_phased_out"):
            continue
        owner = card.get("controller_seat_id")
        if owner is None:
            owner = card.get("owner_seat_id")
        if local is not None and owner != local:
            continue
        if "land" in str(card.get("type_line") or "").lower():
            continue
        oracle = str(card.get("oracle_text") or "")
        if not _LIBRARY_FINDER_ORACLE.search(oracle):
            continue
        for line in oracle.splitlines():
            if not _LIBRARY_FINDER_ORACLE.search(line):
                continue
            if _REPEATABLE_FINDER_LINE.search(line) and not _SPENT_ETB_OR_CAST_LINE.search(line):
                return True
    return False


_COMBO_DIG_FRAMING_RE = re.compile(
    r"\b(?:storm|wish|dig|draw|impulse|exile|chain|ritual|combo|tutor|recycle|flashback)\b",
    re.I,
)
_WISH_ACCESS_RE = re.compile(r"\boutside the game\b", re.I)
_COMBO_DIG_RE = re.compile(
    r"\bstorm\b"
    r"|\bexile the top\b.*?\bof your library\b.*?\byou may (?:play|cast)\b"
    r"|\bexile all the cards from your hand\b.*?\bdraw that many\b"
    r"|\bsearch your library\b(?![^.\n]*\bfor (?:a |an |up to \w+ )?(?:basic )?land cards?\b)",
    re.I | re.DOTALL,
)
_COMBO_MANA_ENGINE_RE = re.compile(
    r"\bspells (?:you cast )?cost\b.*?\bless to cast\b"
    r"|\bwhenever you cast\b.*?\badd \{",
    re.I | re.DOTALL,
)
_RITUAL_MANA_RE = re.compile(
    r"\badd (?:(?:\{[^}]+\}){2,}|\{[^}]+\} for each|(?:two|three|four|five|six|seven) mana)\b",
    re.I,
)
_GRAVEYARD_FLASHBACK_ENABLER_RE = re.compile(
    r"\bgains? flashback\b|\bmay (?:play|cast) [^.\n]* from your graveyard\b",
    re.I,
)


def _card_oracle_text(card: dict, catalog: dict | None = None, *, include_faces: bool = True) -> str:
    """Return clean rules text for a card, optionally including MDFC faces and catalog fallback."""
    parts: list[str] = []
    raw = str(card.get("oracle_text") or card.get("rules_text") or "")
    if raw:
        parts.append(raw)
    if include_faces:
        for face in card.get("card_faces") or ():
            if isinstance(face, dict):
                face_text = str(face.get("oracle_text") or face.get("rules_text") or "")
                if face_text and face_text not in parts:
                    parts.append(face_text)
    if not parts and isinstance(catalog, dict):
        gid = card.get("grp_id") or card.get("base_grp_id")
        entry = catalog.get(gid) or catalog.get(str(gid))
        if isinstance(entry, dict):
            return _card_oracle_text(entry, include_faces=include_faces)
    return re.sub(r"<[^>]*>", "", "\n".join(parts))


def _non_spent_oracle(oracle: str) -> str:
    """Drop one-shot ETB/cast lines that have already resolved on the battlefield."""
    return "\n".join(line for line in oracle.splitlines() if not _SPENT_ETB_OR_CAST_LINE.search(line))


def _has_combo_velocity_or_wish(state: dict) -> bool:
    """True when accessible cards provide Wish/sideboard access or Storm/combo dig + mana engine."""
    catalog = state.get("deck_catalog") if isinstance(state.get("deck_catalog"), dict) else {}
    board_cards = [c for c in _plan_zone_cards(state, "battlefield") if not c.get("is_phased_out")]
    castable_cards = [c for zone in ("command", "hand", "exile") for c in _plan_zone_cards(state, zone)]
    stack_cards = list(_plan_zone_cards(state, "stack"))
    graveyard_enabler = any(
        _GRAVEYARD_FLASHBACK_ENABLER_RE.search(_card_oracle_text(c, catalog, include_faces=False))
        for c in (*board_cards, *stack_cards)
    ) or any(_GRAVEYARD_FLASHBACK_ENABLER_RE.search(_card_oracle_text(c, catalog)) for c in castable_cards)
    for gy_card in _plan_zone_cards(state, "graveyard"):
        gy_oracle = _card_oracle_text(gy_card, catalog)
        if graveyard_enabler or re.search(r"\bflashback\b", gy_oracle, re.I):
            castable_cards.append(gy_card)

    has_dig = False
    has_engine = False

    for card in castable_cards:
        oracle = _card_oracle_text(card, catalog)
        if _WISH_ACCESS_RE.search(oracle):
            return True
        if _COMBO_DIG_RE.search(oracle):
            has_dig = True
        type_line = str(card.get("type_line") or "").lower()
        is_spell = "land" not in type_line and (
            "instant" in type_line or "sorcery" in type_line or not _REPEATABLE_FINDER_LINE.search(oracle)
        )
        if _COMBO_MANA_ENGINE_RE.search(oracle) or (
            is_spell and _RITUAL_MANA_RE.search(oracle) and "{t}:" not in oracle.lower()
        ):
            has_engine = True

    for card in board_cards:
        type_line = str(card.get("type_line") or "").lower()
        if "land" in type_line:
            continue
        oracle = _card_oracle_text(card, catalog, include_faces=False)
        live_oracle = _non_spent_oracle(oracle)
        if _WISH_ACCESS_RE.search(live_oracle):
            return True
        if _COMBO_DIG_RE.search(live_oracle):
            has_dig = True
        if _COMBO_MANA_ENGINE_RE.search(oracle):
            has_engine = True

    return has_dig and has_engine


# A library this small can realistically run out within the plan's horizon.
_SMALL_LIBRARY = 5


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _card_names(cards: list) -> dict[str, dict]:
    """Lookup of a card by full name and by the part before a comma."""
    names: dict[str, dict] = {}
    for card in cards or []:
        if not isinstance(card, dict) or not card.get("name"):
            continue
        full = _plain(card["name"])
        names.setdefault(full, card)
        short = _plain(str(card["name"]).split(",")[0])
        if len(short) >= 4:
            names.setdefault(short, card)
    return names


def _our_commanders(state: dict) -> list:
    """Our commanders in the command zone, priced now (``board_model.our_commanders``); [] outside
    commander games."""
    if not state.get("command"):
        return []
    from arenamcp.board_model import our_commanders

    return our_commanders(state)


def _castable_cards(state: dict) -> list[dict]:
    """The cards a plan may cast besides flashback: our hand, then our commanders in the command
    zone (cast like hand cards)."""
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    return hand + [c.card for c in _our_commanders(state)]


def _mentions(text: str, name: str) -> bool:
    return bool(name) and re.search(rf"(?:^| ){re.escape(name)}(?: |$)", _plain(text)) is not None


def _library_only_names(state: dict) -> set[str]:
    """Our deck cards not visible in hand/battlefield/graveyard/exile/stack (so in the library)."""
    catalog = state.get("deck_catalog") if isinstance(state.get("deck_catalog"), dict) else {}
    local = state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players") or [] if isinstance(p, dict) and p.get("is_local")),
        None,
    )
    visible = set()
    for zone in ("hand", "battlefield", "graveyard", "exile", "stack", "command"):
        for card in state.get(zone) or []:
            if isinstance(card, dict) and card.get("owner_seat_id", local) == local and card.get("name"):
                visible.add(_plain(card["name"]))
                visible.add(_plain(str(card["name"]).split(",")[0]))
    names = set()
    for info in catalog.values():
        name = info.get("name") if isinstance(info, dict) else None
        if not name or "land" in str(info.get("type_line") or "").lower():
            continue
        full, short = _plain(name), _plain(str(name).split(",")[0])
        if full not in visible and short not in visible:
            names.add(full)
            if len(short) >= 4:
                names.add(short)
    return names


def _flashback_cost(card: dict) -> str | None:
    text = str(card.get("oracle_text") or "")
    match = re.search(r"flashback\s*[\u2014\-—:]?\s*((?:\{[^}]*\})+)", text, re.I)
    return match.group(1) if match else None


# --- programmatic plan upkeep (E5) --------------------------------------------
#
# The plan is kept for the whole match and updated by code between reforms.
# Two checks decide whether the written strategy is still executable without a
# new model call; both are grounded in real logged games (see
# tests/test_game_plan_upkeep_20261112.py).


def _plan_zone_cards(state: dict, zone: str):
    """Arena shares public zones across players. Control governs the board and ownership governs other zones."""
    seat = _local_seat(state)
    for card in state.get(zone) or []:
        if not isinstance(card, dict):
            continue
        owner = card.get("owner_seat_id")
        side = (card.get("controller_seat_id") or owner) if zone == "battlefield" else owner
        if side is None or seat is None or str(side) == str(seat):
            yield card


def _zone_names(state: dict, zones: tuple[str, ...]) -> set[str]:
    return {
        str(card["name"]).strip().lower()
        for zone in zones
        for card in _plan_zone_cards(state, zone)
        if card.get("name")
    }


def _visible_card_names(state: dict) -> set[str]:
    return _zone_names(state, ("hand", "battlefield", "graveyard", "exile", "command"))


def _piece_zone(name: str, state: dict) -> str:
    for zone in ("battlefield", "hand", "command", "graveyard", "exile"):
        if _zone_card(name, state, zone) is not None:
            return zone
    return "gone"


def _zone_card(name: str, state: dict, zone: str) -> dict | None:
    if not name or not isinstance(state, dict):
        return None
    wanted = name.strip().lower()
    return next(
        (c for c in _plan_zone_cards(state, zone) if str(c.get("name") or "").strip().lower() == wanted), None
    )


def _actionable_card_names(state: dict) -> set[str]:
    return _zone_names(state, ("hand", "battlefield", "command"))


def _battlefield_names(state: dict) -> set[str]:
    return _zone_names(state, ("battlefield",))


# Evaluate a single, positive board predicate. Free-form plans can also name
# conditions outside this vocabulary; those continue to inform tactical prompts.
_COMPARISONS = {
    "at most": "<=",
    "no more than": "<=",
    "at or below": "<=",
    "at or under": "<=",
    "<=": "<=",
    "≤": "<=",
    "at least": ">=",
    "no less than": ">=",
    "at or above": ">=",
    "at or over": ">=",
    ">=": ">=",
    "≥": ">=",
    "below": "<",
    "under": "<",
    "less than": "<",
    "fewer than": "<",
    "<": "<",
    "above": ">",
    "over": ">",
    "more than": ">",
    "greater than": ">",
    "exceeds": ">",
    ">": ">",
}
_COMPARISON = "|".join(map(re.escape, sorted(_COMPARISONS, key=len, reverse=True)))
_LIFE_SWITCH = re.compile(
    rf"(our|my|opponent(?:'s)?|their)\s+(?:(life|health)(?: total)?\s+(?:is\s+)?)?"
    rf"({_COMPARISON})\s*(\d+)(?:\s+(life|health))?"
)
_POWER_SWITCH = re.compile(
    rf"(?:the )?(?:opponent|they) (?:has|have|controls?) (?:a |an )?(?:creature (?:with|of) )?"
    rf"(?:({_COMPARISON})\s+)?(\d+)[ -]power(?: creature)?"
)


def _threshold_holds(value: Any, cue: str, threshold: str) -> bool:
    try:
        n, limit = int(value), int(threshold)
    except (TypeError, ValueError):
        return False
    return {"<=": n <= limit, ">=": n >= limit, "<": n < limit, ">": n > limit}[_COMPARISONS[cue]]


def switch_if_satisfied(plan: GamePlan, state: dict, basis: dict | None = None) -> list[str]:
    """Match supported conditions against the current players and public board."""
    if not plan.switch_if or not state:
        return []
    local = _local_seat(state)
    if local is None:
        return []
    life = {}
    for player in state.get("players") or []:
        if isinstance(player, dict) and player.get("seat_id") is not None:
            life[str(player["seat_id"]) == str(local)] = player.get("life_total", player.get("life"))
    opposing = [
        card
        for card in state.get("battlefield") or []
        if isinstance(card, dict)
        and (side := card.get("controller_seat_id") or card.get("owner_seat_id")) is not None
        and str(side) != str(local)
    ]
    their_names = {str(card.get("name") or "").lower() for card in opposing}
    actionable = _actionable_card_names(state)
    grave = _zone_names(state, ("graveyard",))
    exile = _zone_names(state, ("exile",))
    satisfied = []
    for clause in plan.switch_if:
        condition, _, action = clause.partition("->")
        condition = condition.lower().strip().removeprefix("if ").removeprefix("the ").replace("’", "'")
        if match := _LIFE_SWITCH.fullmatch(condition):
            subject, life_before, cue, limit, life_after = match.groups()
            holds = bool(life_before or life_after) and _threshold_holds(
                life.get(subject in {"our", "my"}), cue, limit
            )
        elif match := _POWER_SWITCH.fullmatch(condition):
            cue, limit = match.groups()
            holds = any(
                _is_creature_card(card) and _threshold_holds(card.get("power"), cue or "at least", limit)
                for card in opposing
            )
        elif match := re.fullmatch(r"(?:opponent|they) (?:controls?|has|have) (.+)", condition):
            holds = match[1] in their_names
        elif match := re.fullmatch(r"(?:we control|i control) (.+)", condition):
            holds = match[1] in _battlefield_names(state)
        elif match := re.fullmatch(
            r"(.+?) (?:is |was )?(destroyed|sacrificed|discarded|milled|countered|exiled)", condition
        ):
            name, event = match.groups()
            # The relevant loss for the plan is that this piece is no longer
            # available. An unplayed or unknown card supplies no such evidence.
            holds = (
                name in (exile if event == "exiled" else grave)
                and name not in actionable
                and name not in their_names
            )
        else:
            continue
        # A sentence-initial imperative is prose. Preserve capitalization
        # of the actual card name (including a verb that is itself a card).
        action = action.strip()
        if action.split(" ", 1)[0].lower() in {
            "attack",
            "block",
            "cast",
            "play",
            "hold",
            "protect",
            "shift",
            "switch",
            "use",
            "sacrifice",
            "activate",
            "save",
            "prioritize",
            "race",
            "defend",
        }:
            action = action.partition(" ")[2]
        if holds and all(
            name.group().strip().lower() in actionable
            for name in re.finditer(
                r"[A-Z][a-zA-Z'’-]+(?:\s+(?:(?:of|the|and|in|to|for|at)\s+)*[A-Z][a-zA-Z'’-]+)*", action
            )
        ):
            satisfied.append(clause)
    return satisfied


def switch_if_triggered(plan: GamePlan, state: dict, basis: dict | None = None) -> str:
    """Return the first ``switch_if`` clause the live board satisfies, else ""."""
    for clause in switch_if_satisfied(plan, state, basis=basis):
        return clause
    return ""


def _cast_total(casts: Any) -> int:
    """Total casts from a strategic-key cast entry.

    ``_strategic_key`` stores cast counts as ``(group-id, count)`` pairs;
    older callers passed flat integer counts. Sum the counts either way.
    """
    if not casts:
        return 0
    first = casts[0]
    if isinstance(first, (tuple, list)):
        return sum(int(count) for _, count in casts)
    return sum(int(count) for count in casts)


def _role_word(value: Any) -> str:
    """A valid board role word, or "" when the assessment is missing/invalid.

    A failed board assessment must never surface as a literal "none" role and
    overwrite a valid one.
    """
    role = str(value if isinstance(value, str) else "").strip().lower()
    from arenamcp.board_assessment import ROLES

    return role if role in ROLES else ""


def win_route_lost(plan: GamePlan, state: dict) -> bool:
    """True when no route card backing the win conditions is reachable.

    Grounded in 2026-11-10 00651f77: the plan kept "win with Etali's Favor"
    for six turns after the Favor had been exiled. A card only in exile is
    inaccessible (no standard way back), so it no longer keeps the route
    alive. A card in the graveyard keeps the route only when it can actually
    come back — its own rules text carries a recursion mechanic (retrace,
    flashback, embalm, ...) or the plan itself states a recursion line — not
    merely because "graveyard recursion is standard".
    """
    routes = [name for name in (plan.route_cards or []) if name]
    if not routes or not isinstance(state, dict) or not state:
        return False
    for route in routes:
        zone = _piece_zone(route, state)
        if zone in ("battlefield", "hand", "command"):
            return False
        if zone == "graveyard" and _graveyard_recursion_usable(
            plan, _zone_card(route, state, "graveyard"), name=route
        ):
            return False
    return True


# Mechanics that bring a specific card back out of our graveyard (generic
# rules-text anchors, not card names). Deliberately excludes mechanics that
# only LOOK like recursion but exile the card as part of their effect —
# scavenge and haunt move the card to exile and never return it, so they are
# not evidence the route can come back.
_GRAVEYARD_RECURSION_KEYWORDS = (
    "retrace",
    "flashback",
    "embalm",
    "eternalize",
    "escape",
    "jump-start",
    "undying",
    "persist",
)

# A plan line that NEGATES recursion ("Recursion is unavailable", "no way to
# recur it", "its recursion is not available") must not be read as promising
# it. Both directions are covered: a negation cue before the recursion word,
# and a recursion word followed by an availability/loss verdict — including
# the "is not available" word order, which the plain adjective list misses.
# Inflections are covered so "it never returns" is a negation too.
# Any recursion mention (verbs and the noun "recursion"), for negation checks.
_PLAN_RECURSION_WORD = r"(?:recur(?:s|red|ring)?|recursions?|retrace(?:s|d|ing)?|return(?:s|ed|ing)?)"
# Action verbs only: a noun phrase like "recursion of Etali's Favor" states a
# topic, not an action binding the card as its object.
_PLAN_RECURSION_ACTION_VERB = r"(?:recur(?:s|red|ring)?|retrace(?:s|d|ing)?|return(?:s|ed|ing)?)"
_PLAN_RECURSION_NEGATED = re.compile(
    r"\b(?:no|not|never|cannot|can't|can\u2019t|without|unavailable|unusable|impossible)\b"
    r"[^.;]{0,30}\b" + _PLAN_RECURSION_WORD + r"\b"
    r"|\b" + _PLAN_RECURSION_WORD + r"\b[^.;]{0,30}\b"
    r"(?:unavailable|unusable|impossible|gone|lost)\b"
    r"|\b" + _PLAN_RECURSION_WORD + r"\b[^.;]{0,40}\b(?:is|are)\s+not\b"
    r"|\b" + _PLAN_RECURSION_WORD + r"\b[^.;]{0,40}\b(?:no|not)\s+"
    r"(?:longer\s+)?(?:available|usable|possible)\b"
)

# Supported connectors inside a positive recursion binding. These are the
# ONLY words allowed between the recursion verb and the card name (object
# form) or between the card name and its return predicate (subject form);
# anything else — purpose infinitives ("to replace"), adverbs ("never"),
# prepositional detours — leaves the clause unmatched, and unmatched or
# ambiguous clauses stay lost/unknown instead of being revived by loose text.
_PLAN_BIND_DETERMINER = r"(?:the|a|an|my|your|our)"
_PLAN_BIND_AUXILIARY = r"(?:will|shall)"

# Evidence is judged per actual clause: a plan part may hold several
# sentences, and a name in one sentence plus a recursion word in the next is
# NOT evidence ("Etali's Favor is lost. Recur World Breaker instead.").
_PLAN_CLAUSE_SPLIT = re.compile(r"[.;!?]+|\n+")

# A contrastive tail DETACHES a name from the action: in "Recur World Breaker
# instead of Etali's Favor" the Favor is what was rejected, not the target of
# "recur". Everything AFTER a contrast marker is the rejected alternative, so
# only the text BEFORE the first marker can carry a positive commitment —
# verb and card must bind inside that leading segment. Anything that binds
# neither way stays lost/unknown — ambiguity is never resolved by growing a
# negation blacklist.
_PLAN_CONTRAST_SPLIT = re.compile(
    r"\b(?:instead of|rather than|in place of|versus|vs\.)\b"
    r"|,\s*(?:but\s+)?not\b"
)


def _plan_promises_this_recursion(plan: GamePlan, name: str) -> bool:
    """Card-specific plan evidence that ``name`` comes back from the graveyard.

    Narrow positive action grammar: one actual clause (sentence) of the plan
    must bind a recursion action to THIS card — either a recursion verb takes
    the card as its immediate object ("recur Etali's Favor", "return Etali's
    Favor from the graveyard") or the card is the subject coming back
    ("Etali's Favor returns from the graveyard"). Between the verb and the
    card only supported determiners may stand; between the card and its
    return predicate only supported auxiliaries may stand. Co-occurrence
    alone is not evidence: a recursion word elsewhere in the clause (even
    about another card), a contrastive tail ("...instead of Etali's Favor"),
    a purpose infinitive ("Recur World Breaker to replace Etali's Favor"), a
    non-returning subject ("Etali's Favor never comes back"), or a negated
    mention ("Recursion is unavailable") does not revive the route. When no
    clause binds, the route stays lost/unknown rather than being revived by
    loose text.
    """
    if not name:
        return False
    wanted = name.strip().lower().replace("\u2019", "'")
    escaped = re.escape(wanted)
    verb_takes_card = re.compile(
        r"\b" + _PLAN_RECURSION_ACTION_VERB + r"\b"
        r"(?:\s+" + _PLAN_BIND_DETERMINER + r")*\s+" + escaped
    )
    card_comes_back = re.compile(
        escaped + r"(?:(?:\s+" + _PLAN_BIND_AUXILIARY + r")*\s+"
        r"(?:returns?|(?:comes?|gets?|is)\s+back|is\s+recurred))\b"
    )
    for part in [*plan.win_conditions, plan.path, plan.develop_next, *plan.active_mechanisms]:
        for raw in _PLAN_CLAUSE_SPLIT.split(str(part or "")):
            clause = raw.lower().replace("\u2019", "'")
            if wanted not in clause:
                continue
            for segment in _PLAN_CONTRAST_SPLIT.split(clause)[:1]:
                if wanted not in segment:
                    continue
                if _PLAN_RECURSION_NEGATED.search(segment):
                    continue
                if verb_takes_card.search(segment) or card_comes_back.search(segment):
                    return True
    return False


def _graveyard_recursion_usable(plan: GamePlan, card: dict | None, name: str = "") -> bool:
    """True when a route card sitting in our graveyard can realistically come back.

    Currently usable, card-specific evidence only: the card's own rules text
    carries a self-return mechanic (retrace, flashback, embalm, ...), or the
    plan itself names THIS card in a recursion line. Negated lines
    ("Recursion is unavailable"), unrelated recursion mentions, and
    exiling-only effects (scavenge, haunt) do not keep the route alive.
    """
    text = ""
    if isinstance(card, dict):
        text = str(card.get("oracle_text") or card.get("rules_text") or "").lower()
        if not name:
            name = str(card.get("name") or "")
    if any(keyword in text for keyword in _GRAVEYARD_RECURSION_KEYWORDS):
        return True
    if re.search(r"returns?\b.{0,60}\bfrom\b.{0,30}\bgraveyard\b.{0,40}\bto\b", text):
        return True
    return _plan_promises_this_recursion(plan, name)


def _route_cards_from_state(plan: GamePlan, state: dict) -> list[str]:
    """Names from the win conditions/path that are visible right now.

    Anchors each visible card name against the plan text with word boundaries
    instead of scanning greedy n-gram chunks — chunking misaligned word
    boundaries on real win-condition prose ("...trample from Etali's Favor
    (87300)...") and never produced "etali's favor" as a candidate.
    """
    visible = _visible_card_names(state)
    if not visible:
        return []
    text = (
        "; ".join(str(part) for part in [*plan.win_conditions, plan.path] if part)
        .lower()
        .replace("\u2019", "'")
    )
    routes: list[str] = []
    for name in sorted(visible):
        if len(name) < 3 or name in _ROUTE_STOPWORDS:
            continue
        pattern = r"(?<![a-z0-9])" + re.escape(name.replace("\u2019", "'")) + r"(?:'s)?(?![a-z0-9])"
        if re.search(pattern, text):
            routes.append(name)
    routes.sort(key=text.find)
    return routes


def compute_upkeep(plan: GamePlan, state: dict) -> dict[str, Any]:
    """The structured upkeep snapshot (E5a), recomputed from the live board.

    Returns ``{"route_state": ..., "engines": ..., "next_steps": ...}``:
    where each route card sits and whether the win route is still live, which
    plan-committed engine pieces are in play or lost, and the upcoming
    turn-plan steps. Code-owned — never written by the model — and honest on
    malformed states (empty/unknown rather than guessed).
    """
    turn = 0
    if isinstance(state, dict):
        turn_info = state.get("turn")
        if isinstance(turn_info, dict):
            try:
                turn = int(turn_info.get("turn_number") or 0)
            except (TypeError, ValueError):
                turn = 0
    pieces: dict[str, str] = {}
    for route in plan.route_cards:
        name = str(route).strip().lower()
        if name:
            pieces[name] = _piece_zone(name, state)
    status = "unknown"
    if pieces:
        status = "lost" if win_route_lost(plan, state) else "live"
    engines_in_play: list[str] = []
    engines_lost: list[str] = []
    for name in _plan_engine_names(plan):
        zone = _piece_zone(name, state)
        if zone == "battlefield":
            engines_in_play.append(name)
        elif zone in ("gone", "exile", "graveyard"):
            # Not contributing right now: destroyed (gone), exiled, or sitting
            # in the graveyard awaiting recursion.
            engines_lost.append(f"{name} ({zone})")
    next_steps: list[str] = []
    for step in plan.turn_plan:
        step_turn = int(step.get("turn") or 0)
        if step_turn and step_turn >= max(turn, 1):
            next_steps.append(f"T{step_turn}: {_annotated_next_step(plan, step, state)}")
        if len(next_steps) >= 3:
            break
    return {
        "route_state": {"status": status, "pieces": pieces, "checked_turn": turn},
        "engines": {"in_play": engines_in_play, "lost": engines_lost},
        "next_steps": next_steps,
    }


def _annotated_next_step(plan: GamePlan, step: dict, state: dict) -> str:
    """Step text plus an honest availability note for the cards it names.

    A step whose card is not actually playable right now is not presented as
    an unconditional instruction: a piece already on the battlefield is marked
    done, an unreachable one (exile / graveyard without usable recursion /
    nowhere visible) is marked unavailable. Nothing is invented — the plan's
    own step text is kept, only its current status is disclosed.
    """
    base = step_text(step)
    names = [str(cast).strip().lower() for cast in (step.get("cast") or []) if str(cast).strip()]
    if not names:
        return base
    notes: list[str] = []
    for name in names:
        zone = _piece_zone(name, state)
        if zone in ("hand", "command"):
            continue
        if zone == "battlefield":
            notes.append(f"{name} already in play")
        elif zone == "graveyard":
            if _graveyard_recursion_usable(plan, _zone_card(name, state, "graveyard"), name=name):
                notes.append(f"{name} in graveyard (needs recursion)")
            else:
                notes.append(f"{name} unavailable (graveyard)")
        elif zone == "exile":
            notes.append(f"{name} unavailable (exile)")
        else:
            notes.append(f"{name} not in a playable zone")
    if not notes:
        return base
    return f"{base} ({'; '.join(notes)})"


def _plan_engine_names(plan: GamePlan) -> list[str]:
    """Cards the plan committed to using: route cards plus upcoming planned casts."""
    names: list[str] = []
    for route in plan.route_cards:
        name = str(route).strip().lower()
        if name and name not in names:
            names.append(name)
    for step in plan.turn_plan:
        for cast in step.get("cast") or []:
            name = str(cast).strip().lower()
            if name and name not in names:
                names.append(name)
    return names


_ROUTE_STOPWORDS = frozenset(
    {
        "win",
        "with",
        "the",
        "and",
        "then",
        "when",
        "while",
        "attack",
        "cast",
        "play",
        "hold",
        "keep",
        "opponent",
        "opponents",
        "their",
        "they",
        "have",
        "has",
        "life",
        "damage",
        "turn",
        "turns",
        "next",
        "this",
        "that",
        "from",
        "into",
        "over",
        "under",
        "until",
        "before",
        "after",
        "each",
        "every",
        "more",
        "than",
        "our",
        "your",
        "you",
        "for",
        "out",
        "off",
        "all",
        "both",
        "two",
        "three",
    }
)


def validate_plan(plan: GamePlan, assessment: Any, state: dict) -> GamePlan:
    """Repair ``plan`` in place against the board facts; record what changed in ``plan.issues``.

    * role: unknown roles take the assessed role; aggressor is rejected while
      the opponent has lethal / we are dead in two (unless we have lethal, or
      the assessed role is aggressor too, e.g. for a searched lethal line);
      lethal-now forces aggressor; any other disagreement needs a reason.
    * win conditions: our-library alternate wins are dropped while the library
      has more than a handful of cards; wins naming a card that is still in the
      library are dropped unless labelled as a draw. If none survive, a
      grounded win condition from the assessment replaces them.
    * turn plan: casts must be in hand (or flashback-able from our graveyard, or
      our commander in the command zone at its cost now, tax included), used
      once, and fit that turn's mana budget and colours; a library card is
      moved to "hold: if drawn: X"; the most expensive excess is trimmed. With
      the line search, each turn's budget follows the plan's own land drops.
      A creature cast that turn (without haste) is dropped from its attack.
    * line check: the turn plan replayed through the line search is compared
      with the best line; a cast's note picks its mode and target ("Archive
      Arbiter (choose: gain 4 life)", "Shock (on Cadet)"). Dying sooner (or
      winning later) is an issue; while surviving is the priority, the T step
      is replaced by the best line's only with line evaluation (shadow,
      the default, only notes what it would replace), never against the
      +2/+0 trick proxy or for a modal choice of a card with an unmodelled
      mode. A value gap of ``PLAN_LINE_GAP`` in the same outcome is noted. A
      plan casting a card whose effect the search does not model, or noting a
      mode it does not model (:func:`unmodelled_effect`), is not judged.
    * claims: "X has <keyword>", "X can't block" and "Y is unblockable" about
      creatures on the battlefield (or in our hand) are checked against their
      keywords and blocking rules; a false one is rewritten in place
      (:func:`_check_keyword_claims`). "<burn> kills <their creature>" is
      checked against the damage that burn (with the other burn the same step
      casts) deals it and the damage that kills it; a false one is annotated
      (:func:`_check_kill_claims`).
    * mana holds: holding mana with nothing to spend it on at instant speed,
      or "banking" it, is replaced by "spend spare mana this turn"
      (:func:`_check_mana_holds`).
    """
    from arenamcp.board_assessment import ROLE_AGGRESSOR, ROLE_CONTROL, ROLE_DEFENDER, ROLE_RACE, ROLES

    issues: list[str] = []
    _check_loyalty_timing(plan, state, issues)
    if assessment is None:
        if plan.turn_plan:
            issues.append("turn plan dropped: no board facts to check it against")
        plan.turn_plan = []
        plan.issues = issues
        return plan

    # --- role -----------------------------------------------------------------
    role = (plan.role or "").strip().lower()
    aliases = {
        "control": ROLE_CONTROL,
        "stabilize": ROLE_CONTROL,
        "beatdown": ROLE_AGGRESSOR,
        "defense": ROLE_DEFENDER,
    }
    role = aliases.get(role, role)
    in_danger = (
        assessment.opp_lethal_on_board
        or (assessment.dead_in is not None and assessment.dead_in <= 2)
        or (
            assessment.race == "behind" and assessment.their_clock is not None and assessment.their_clock <= 2
        )
    )
    if role not in ROLES:
        if role:
            issues.append(f"role '{plan.role}' is not a known role; using the assessed {assessment.role}")
        role = assessment.role
    elif assessment.lethal_now and role != ROLE_AGGRESSOR:
        issues.append(f"role {role} rejected: we have lethal on board now")
        role = ROLE_AGGRESSOR
    elif getattr(assessment, "all_in", False) and role != ROLE_AGGRESSOR:
        issues.append(f"role {role} rejected: no defensive line survives their next attack (all-in)")
        role = ROLE_AGGRESSOR
    elif (
        in_danger
        and role == ROLE_AGGRESSOR
        and assessment.role != ROLE_AGGRESSOR  # e.g. a LETHAL LINE: the facts agree
        and not assessment.lethal_next_turn
        and not getattr(assessment, "all_in", False)
    ):
        issues.append(f"role aggressor rejected: {'; '.join(assessment.flags) or assessment.role_reason}")
        role = assessment.role
    elif (
        role in (ROLE_DEFENDER, ROLE_CONTROL)
        and assessment.role == ROLE_RACE
        and _RACE_TO_SURVIVE.search(assessment.role_reason or "")
    ):
        # Ledger #161 (c0af235f T12): "control/stabilize" while only the attacking line survived;
        # the declaration echoed it ("Stabilize behind the token wall") and held.
        issues.append(f"role {role} rejected: {assessment.role_reason.split(':')[0]}")
        role = assessment.role
    elif role != assessment.role and len((plan.role_reason or "").split()) < 3:
        issues.append(f"role {role} differs from the assessed {assessment.role} without a concrete reason")
        role = assessment.role
    if role == assessment.role and not plan.role_reason:
        plan.role_reason = assessment.role_reason
    plan.role = role

    # --- win conditions -------------------------------------------------------
    from arenamcp.plan_dependencies import library_dependencies

    library = assessment.library_count
    library_only = _library_only_names(state)
    can_seek_library = _has_accessible_library_finder(state)
    has_combo_velocity = _has_combo_velocity_or_wish(state)
    path_frames_combo = bool(plan.path and _COMBO_DIG_FRAMING_RE.search(plan.path))
    kept: list[str] = []
    for win in plan.win_conditions:
        if _LIBRARY_WIN.search(win) and not _OPPONENT_LIBRARY.search(win):
            if library is not None and library > _SMALL_LIBRARY:
                issues.append(f"win condition '{win}' rejected: our library still has {library} cards")
                continue
        needed = library_dependencies(win, state, library_only, win_condition=True)
        combo_dig_ok = has_combo_velocity and bool(_COMBO_DIG_FRAMING_RE.search(win) or path_frames_combo)
        if needed and not _DRAW_LABEL.search(win) and not can_seek_library and not combo_dig_ok:
            issues.append(f"win condition '{win}' rejected: needs {', '.join(needed)} (still in the library)")
            continue
        kept.append(win)
    if not kept:
        kept = [_grounded_win(assessment, state)]
        issues.append(f"win condition replaced from board facts: {kept[0]}")
    plan.win_conditions = kept[:2]
    if plan.path and _LIBRARY_WIN.search(plan.path) and library is not None and library > _SMALL_LIBRARY:
        issues.append(f"path rejected (library-out plan with {library} cards left): {plan.path}")
        plan.path = ""

    # --- turn plan ------------------------------------------------------------
    plan.turn_plan = _validate_turns(plan.turn_plan, assessment, state, issues)
    _check_library_dependencies(plan, library_only, issues, state)
    _check_dropped_cast_dependencies(plan, state, issues)
    _check_keyword_claims(plan, assessment, state, issues)
    _check_kill_claims(plan, assessment, state, issues)
    _check_leaver_blocks(plan, state, issues)
    _strip_unmet_modified_plan_attacks(plan, state, issues)
    _check_plan_line(plan, assessment, state, issues)
    _check_mana_holds(plan, assessment, state, issues)
    # E5: remember which visible cards back the win route so later turns can
    # tell (without a model call) when the route has left our zones.
    try:
        plan.route_cards = _route_cards_from_state(plan, state)
    except Exception as error:  # bookkeeping must never discard the plan
        logger.debug("route-card bookkeeping failed: %s", error)
    plan.issues = issues
    return plan


def _check_loyalty_timing(plan: GamePlan, state: dict, issues: list[str]) -> None:
    local = _local_seat(state)
    board = [
        c
        for c in state.get("battlefield") or []
        if not c.get("is_phased_out") and (c.get("controller_seat_id") or c.get("owner_seat_id")) == local
    ]
    walkers = walkers_in(
        [
            *board,
            *[c for c in state.get("command") or [] if c.get("owner_seat_id") == local],
            *(state.get("hand") or []),
        ]
    )
    if not walkers or additional_activation(board):
        return
    fallback = "Choose one available loyalty ability this turn. Reassess the other on a later turn."
    for attr in ("path", "develop_next", "role_reason", "threat"):
        value = getattr(plan, attr)
        if not conflicting_loyalty_sequence(value, walkers):
            continue
        stripped, changed = strip_conflicting_activation(value, walkers)
        if changed and stripped.strip():
            # Keep the plan's own strategy; drop only the repeated activation.
            setattr(plan, attr, stripped)
            issues.append(f"{attr}: rewrote same-turn loyalty sequence.")
        elif changed:
            # The text was nothing but the offending clause.
            setattr(plan, attr, fallback)
            issues.append(f"{attr}: corrected same-turn loyalty sequence.")
        else:
            # No safe clause boundary: keep the model's path and report it.
            issues.append(f"{attr}: kept same-turn loyalty sequence; could not isolate the clause.")
    for attr in (
        "win_conditions",
        "active_mechanisms",
        "resource_priorities",
        "assumptions",
        "switch_if",
        "lessons",
    ):
        values = getattr(plan, attr)
        checked = []
        removed = False
        kept = False
        for value in values:
            if not conflicting_loyalty_sequence(value, walkers):
                checked.append(value)
                continue
            stripped, changed = strip_conflicting_activation(value, walkers)
            if changed and stripped.strip():
                checked.append(stripped)
                removed = True
            elif changed:
                # The entry was nothing but the offending clause.
                removed = True
            else:
                checked.append(value)
                kept = True
        if removed:
            setattr(plan, attr, checked)
            issues.append(f"{attr}: removed same-turn loyalty sequence.")
        if kept:
            issues.append(f"{attr}: kept same-turn loyalty sequence; could not isolate the clause.")
    # Cards in hand and the command zone identify forecast sources, but do not
    # give a permanent already on the battlefield another activation.
    on_board = Counter(w["name"].casefold() for w in walkers_in(board) if w.get("name"))
    known = {w["name"].casefold(): max(1, on_board[w["name"].casefold()]) for w in walkers if w.get("name")}
    for index, step in enumerate(plan.turn_plan):
        if not isinstance(step, dict):
            continue
        instruction = " ".join(str(step.get(k) or "") for k in ("attack", "hold"))
        intent = step.get("postcombat_sacrifice")
        # Generated turns can express activations explicitly. Count each permanent separately;
        # the postcombat intent describes the same minus when it is already in this list.
        activations = step.get("loyalty_activations")
        uses = (
            [
                (str(a.get("source", "")).strip().casefold(), a.get("cost"))
                for a in activations
                if isinstance(a, dict) and type(a.get("cost")) is int
            ]
            if isinstance(activations, list)
            else []
        )
        if isinstance(intent, dict) and type(intent.get("cost")) is int:
            # The structured minus may be absent from the prose, or describe the very same activation.
            if str(intent["cost"]) not in instruction.replace("−", "-"):
                instruction += f" then {intent.get('source', '')} [{intent['cost']}]"
            postcombat = (str(intent.get("source", "")).strip().casefold(), intent["cost"])
            if postcombat not in uses:
                uses.append(postcombat)
        double_use = any(
            n > known[name] for name, n in Counter(name for name, _cost in uses).items() if name in known
        )
        if not double_use and not conflicting_loyalty_sequence(instruction, walkers, turn_step=True):
            continue
        # Later steps can spend cards supposedly drawn or attack with bodies already spent.
        # Keep the independent mana/cast checks, but rebuild the combat line from the board.
        step.update(hold=fallback, attack="")
        step.pop("postcombat_sacrifice", None)
        step.pop("loyalty_activations", None)
        del plan.turn_plan[index + 1 :]
        issues.append(f"{step.get('turn', 'T')}: removed a second loyalty activation and dependent forecast.")
        break


def _check_dropped_cast_dependencies(plan: GamePlan, state: dict, issues: list[str]) -> None:
    """Do not retain unconditional prose/attacks around casts removed for mana.

    Leave conditional future draws and existing same-name bodies alone. This
    is the deterministic fallback when a whole-plan repair cannot run.
    """
    removed: dict[str, set[str]] = {}
    for issue in list(issues):
        match = re.match(r"(T(?:\+\d)?): dropped (.+?) — not mana-legal", issue)
        if match:
            name = match[2].split(" (")[0]
            removed.setdefault(match[1], set()).update((_plain(name), _plain(name.split(",")[0])))
    if not removed:
        return
    board = _card_names(
        [
            card
            for card in state.get("battlefield") or []
            if isinstance(card, dict)
            and (card.get("controller_seat_id") or card.get("owner_seat_id")) == _local_seat(state)
        ]
    )
    planned = " ".join(name for step in plan.turn_plan for name in step.get("cast") or [])
    unavailable = {
        name
        for names in removed.values()
        for name in names
        if name not in board and not _mentions(planned, name)
    }

    def checked(text: str, names: set[str], where: str) -> str:
        if any(_mentions(text, name) for name in names) and not (
            _DRAW_LABEL.search(text) or re.search(r"\b(?:if|when|until|wait)\b", text, re.I)
        ):
            issues.append(f"{where} removed after mana-illegal cast: {text}")
            return ""
        return text

    for attr in ("path", "develop_next"):
        setattr(plan, attr, checked(getattr(plan, attr), unavailable, attr))
    plan.resource_priorities = [
        value
        for item in plan.resource_priorities
        if (value := checked(item, unavailable, "resource priority"))
    ]
    for step in plan.turn_plan:
        names = removed.get(step.get("label"), set()) - board.keys()
        for attr in ("attack", "hold"):
            step[attr] = checked(str(step.get(attr) or ""), names, f"{step.get('label')} {attr}")


def _check_library_dependencies(
    plan: GamePlan, library_only: set[str], issues: list[str], state: dict
) -> None:
    """A rejected undrawn win must not survive as an unconditional instruction.

    #240/#272/#287: dropping "Akroma's Will" from wins still left "preserve
    Leonardo as Will enabler" in the path/holds. Keep explicit draw/tutor
    conditions and historical/threat descriptions; remove unsupported orders.
    """
    from arenamcp.plan_dependencies import library_dependencies

    has_combo_velocity = _has_combo_velocity_or_wish(state)

    held = Counter(
        _plain(c["name"]) for c in state.get("hand") or [] if isinstance(c, dict) and c.get("name")
    )

    def checked(text: str, where: str) -> str:
        # Remove false draw prerequisites, not the condition itself: simply
        # deleting "if drawn" would turn a conditional play into an order.
        if "if drawn" in text.lower():
            for name, count in held.items():
                if count <= 0 or not name or _mentions(text, f"another {name}"):
                    continue
                if _mentions(text, f"{name} if drawn") or _plain(text) == f"if drawn {name}":
                    issues.append(f"{where}: removed draw condition for {name} already in hand")
                    return ""
        needed = library_dependencies(text, state, library_only)
        explicitly_unavailable = re.search(
            r"\b(?:not in hand|still in (?:the )?library|unavailable|not applicable)\b|"
            r"\b(?:do not|don't) (?:wait|rely|plan|hold|save)\b",
            text,
            re.I,
        )
        combo_path_allowed = (
            where == "path" and has_combo_velocity and bool(_COMBO_DIG_FRAMING_RE.search(text))
        )
        if needed and not _DRAW_LABEL.search(text) and not explicitly_unavailable and not combo_path_allowed:
            issues.append(f"{where} rejected: needs {', '.join(needed)} (still in the library): {text}")
            return ""
        return text

    for attr in ("path", "develop_next"):
        setattr(plan, attr, checked(getattr(plan, attr), attr))
    for attr in ("resource_priorities", "active_mechanisms"):
        setattr(plan, attr, [value for item in getattr(plan, attr) if (value := checked(item, attr))])
    for step in plan.turn_plan:
        # A later turn may legitimately need another copy after this cast.
        for name in [step.get("land"), *_cast_names(step.get("cast"))]:
            held[_plain(name)] -= 1
        for key in ("attack", "hold"):
            # A generated "if drawn" hold must not shield a separate,
            # unconditional hold instruction in the same step.
            step[key] = "; ".join(
                value
                for item in str(step.get(key) or "").split(";")
                if (value := checked(item.strip(), f"{step.get('label', 'T')} {key}"))
            )


def _plan_availability_block(state: dict, prior: GamePlan | None) -> str:
    names = _library_only_names(state)
    # The validator also knows short legendary names; list each card only once.
    names = {name for name in names if not any(other.startswith(name + " ") for other in names)}
    lines = [
        "\nPLAN AVAILABILITY (current snapshot):",
        "Deck cards not seen outside the library: " + (", ".join(sorted(names)) or "none identified") + ".",
        "These are conditional draw/tutor outs only. Do not base the path, next development, "
        "resource reservations or holds on obtaining them. Use the available cards and each turn's "
        "mana budget, including coloured pips and combined costs; castable alone does not mean "
        "castable together.",
    ]
    if prior and prior.issues:
        lines.append(
            "PREVIOUS VALIDATION: Recheck against the current snapshot; these are not permanent bans."
        )
        lines.extend("  " + issue[:300] for issue in prior.issues[:8])
    return "\n".join(lines) + "\n"


def _grounded_win(assessment: Any, state: dict) -> str:
    from arenamcp.board_assessment import ROLE_AGGRESSOR, ROLE_RACE

    # Ledger #221: an opposing mill clock that beats our damage clock is the
    # win condition to answer first — name removing it, not chipping faces.
    decking_turns = getattr(assessment, "decking_turns", None)
    if decking_turns is not None and (assessment.our_clock is None or decking_turns <= assessment.our_clock):
        engines = getattr(assessment, "mill_engines", []) or []
        engine = ", ".join(engines[:2]) or "their mill engine"
        return f"Remove {engine} (decks us in ~{decking_turns}), then win with creature damage"
    local = state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players") or [] if isinstance(p, dict) and p.get("is_local")),
        None,
    )
    ours = sorted(
        (
            c
            for c in state.get("battlefield") or []
            if isinstance(c, dict)
            and (c.get("controller_seat_id") or c.get("owner_seat_id")) == local
            and "creature" in f"{c.get('type_line') or ''} {c.get('card_types') or ''}".lower()
        ),
        key=lambda c: -(c.get("power") or 0),
    )
    if assessment.role in (ROLE_AGGRESSOR, ROLE_RACE) and ours:
        names = " + ".join(str(c.get("name")) for c in ours[:2])
        return f"Combat damage with {names} (our clock {assessment.our_clock or '—'})"
    deploy = next((step.casts for step in assessment.lookahead if step.casts), [])
    if deploy:
        return f"Stabilize behind {deploy[0]}, then win with our biggest creatures"
    return "Stabilize the board, then win with creature damage"


def _turn_index(value: Any, k: int) -> int:
    text = str(value or "").strip().upper().replace(" ", "")
    if text in ("T", "T+0"):
        return 0
    match = re.fullmatch(r"T\+(\d)", text)
    return int(match.group(1)) if match else k


def postcombat_sacrifice_step(raw, attack):
    """Keep a structured timing intent only when the validated attack still includes its subject."""
    intent = raw.get("postcombat_sacrifice")
    if not isinstance(intent, dict):
        return {}
    source, attacker, cost = (intent.get(key) for key in ("source", "attacker", "cost"))
    if not isinstance(source, str) or not isinstance(attacker, str) or type(cost) is not int or cost >= 0:
        return {}
    if not source.strip() or not attacker.strip() or _NO_ATTACK.match(_plain(attack)):
        return {}
    if not re.search(r"(?<!\w)" + re.escape(attacker.strip()) + r"(?!\w)", attack, re.I):
        return {}
    return {"postcombat_sacrifice": {"source": source.strip(), "attacker": attacker.strip(), "cost": cost}}


def _indexed_plan_turns(steps: list) -> dict[int, dict]:
    """Resolve each label once, in the same order for costing and publication."""
    from arenamcp.line_search_moves import LABELS

    planned: dict[int, dict] = {}
    for k, raw in enumerate(steps[: len(LABELS)]):
        if not isinstance(raw, dict):
            continue
        label = str(raw.get("label") or "").replace(" ", "").upper()
        index = LABELS.index(label) if label in LABELS else _turn_index(raw.get("turn"), k)
        if 0 <= index < len(LABELS):
            planned.setdefault(index, raw)
    return dict(sorted(planned.items()))


def _reprice_land_schedule(assessment: Any, state: dict, drops: dict[str, str]) -> dict[str, list[str]]:
    """Rebuild base mana when the projection spent a different land than this line.

    The projection may have changed the colors of existing lands. Subtracting
    one arbitrary source would keep those colors or charge a tapped drop twice.
    """
    from arenamcp.board_assessment import _enters_tapped
    from arenamcp.board_model import build_board_model
    from arenamcp.land_mana import mana_source, refresh_sources

    model = getattr(getattr(assessment, "line_search", None), "model", None) or build_board_model(state)
    if model is None:
        return {label: [] for label in drops}
    board = list(model.our_permanents)
    left = list(model.hand_lands)
    played = []
    budgets = {}
    for index, budget in enumerate(assessment.lookahead):
        base = model.sources_now if index == 0 and model.our_turn else model.sources_all
        name = drops.get(budget.label)
        card = next((c for c in left if name and c.get("name") == name), None)
        sources = [*base, *played]
        if card is not None:
            left.remove(card)
            tapped = _enters_tapped(card, board)
            board.append(card)
            source = mana_source(card, board)
            played.append(source)
            if not tapped:
                sources.append(source)
        budgets[budget.label] = ["".join(sorted(s.produces)) for s in refresh_sources(sources, board)]
    return budgets


def _validate_turns(raw_turns: list, assessment: Any, state: dict, issues: list[str]) -> list[dict]:
    from arenamcp.board_assessment import NON_BOARD_ROLES, card_role
    from arenamcp.combat_keywords import attachments_by_host, has_combat_keyword
    from arenamcp.legend_rule import resolve_legends
    from arenamcp.line_search import (
        _cast_entry,
        _creature_sweeper_effects,
        _our_creature_mana_sources,
        _simple_creature_output,
        _subtract_source_colors,
        _swept_creature_ids,
    )
    from arenamcp.mulligan_policy import _pip_matching, hand_card

    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    hand_names = _card_names(hand)
    # The hand renderer labels duplicate cards "Name #1", "Name #2", ...
    # Resolve only exact land labels before pricing the line and publishing
    # the drop. Otherwise a filler land can pay for casts but disappear on
    # the displayed step. Literal card names always take precedence.
    if any(isinstance(row, dict) and " #" in str(row.get("land", "")) for row in raw_turns):
        copies = Counter(str(c["name"]) for c in hand if c.get("name"))
        aliases = {}
        for name, count in copies.items():
            if count < 2 or not all(_is_hand_land(c) for c in hand if c.get("name") == name):
                continue
            for ordinal in range(1, count + 1):
                label = f"{name} #{ordinal}"
                if _plain(label) not in hand_names:
                    aliases[label] = name
        raw_turns = [
            {**row, "land": aliases[label]}
            if isinstance(row, dict) and (label := str(row.get("land") or "").strip()) in aliases
            else row
            for row in raw_turns
        ]
    # Our commanders in the command zone are cast like hand cards, at their cost now (tax included).
    commanders = _our_commanders(state)
    command_names = _card_names([c.card for c in commanders])
    command_costs = {id(c.card): c.cost for c in commanders}
    command_blocks = {id(c.card): c.blocked_by for c in commanders}
    local = state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players") or [] if isinstance(p, dict) and p.get("is_local")),
        None,
    )
    graveyard = [
        c
        for c in state.get("graveyard") or []
        if isinstance(c, dict) and c.get("owner_seat_id", local) == local and _flashback_cost(c)
    ]
    grave_names = _card_names(graveyard)
    library_only = _library_only_names(state)
    # The plan replayed through the line search: each planned turn's sources
    # from the plan's own land drops (a land that enters tapped pays from the
    # next turn), and the lands it can't play. Without it, the board math's.
    # Leave sweeper creature-mana subtraction to the post-trim loop below so
    # dropped sweepers never remove mana and surviving ones are not subtracted twice.
    replay_steps = _plan_eval_steps(raw_turns, assessment, state, keep_land_turns=True, fill_omissions=True)
    replay = _evaluate_plan_line(replay_steps, assessment, state, prepared=True, apply_sweeps=False)
    planned_sources = {b["label"]: list(b["source_colors"]) for b in (replay.budgets if replay else [])}
    unplayable_lands = {
        issue.split(":", 1)[0]
        for issue in (replay.issues if replay else [])
        if re.match(r"T(?:\+\d)?: land .* is not playable", issue)
    }
    drops = {
        row["label"]: row["land"] if row["label"] not in unplayable_lands else "" for row in replay_steps
    }
    if drops.keys() - planned_sources.keys() and any(
        drops.get(b.label, "") != getattr(b, "land", "") for b in assessment.lookahead
    ):
        # No search, or a search that terminated before the last scheduled turn.
        for label, colors in _reprice_land_schedule(assessment, state, drops).items():
            planned_sources.setdefault(label, colors)
    land_names = [_plain(c["name"]) for c in hand if c.get("name") and _is_hand_land(c)]
    played_hand_lands = 0
    creature_names = _our_creature_names(state)
    # Back in hand after each of our turns (Fleeting Effigy): cast again on a later turn.
    leavers = _end_step_leavers(state)
    used: set[int] = set()
    rocks: list[SimpleNamespace] = []
    discarded_hand_lands = 0
    our_life = _our_life(assessment, state)
    opp_hand = _opp_hand_size(assessment, state)
    bf_artifacts = sum(
        1
        for card in state.get("battlefield") or []
        if isinstance(card, dict)
        and not card.get("is_phased_out")
        and (card.get("controller_seat_id") or card.get("owner_seat_id")) == local
        and "artifact"
        in f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or ())}".lower()
    )
    battlefield_cards = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
    battlefield_cards = resolve_legends(battlefield_cards, battlefield=battlefield_cards)
    our_battlefield = [
        card
        for card in battlefield_cards
        if (card.get("controller_seat_id") or card.get("owner_seat_id")) == local
    ]
    plan_turn = _round(getattr(assessment, "turn", 0))
    our_turn = bool(getattr(assessment, "our_turn", False))
    creature_mana = _our_creature_mana_sources(
        our_battlefield,
        plan_turn,
        battlefield=battlefield_cards,
    )
    # Keep card identity across turns. Two copies of one creature can have
    # different protection or enter on opposite sides of a wipe.
    projected = list(our_battlefield)
    attachments = attachments_by_host(battlefield_cards)
    swept: set[int] = set()
    swept_names: set[str] = set()
    new_mana_creatures = []
    steps: list[dict] = []
    for index, raw in _indexed_plan_turns(raw_turns).items():
        if index >= len(assessment.lookahead):
            continue
        budget = assessment.lookahead[index]
        label = budget.label
        if drops.get(label):
            if played_hand_lands + discarded_hand_lands >= len(land_names):
                # Earlier mana production (e.g. Mox Diamond) consumed the last
                # copy. This and later turns cannot also play that land.
                for future in assessment.lookahead[index:]:
                    drops[future.label] = ""
                planned_sources = _reprice_land_schedule(assessment, state, drops)
            else:
                played_hand_lands += 1
        source_colors = list(planned_sources.get(label, budget.source_colors))
        dropped_creature_mana = [produces for card, produces, _att_ind in creature_mana if id(card) in swept]
        if dropped_creature_mana:
            source_colors = _subtract_source_colors(source_colors, dropped_creature_mana)
        sources = [SimpleNamespace(produces=frozenset(colors)) for colors in source_colors] + list(rocks)
        sources.extend(SimpleNamespace(produces=colors) for _, colors, _ in new_mana_creatures)
        reserved_hand_lands = played_hand_lands + discarded_hand_lands

        def swept_by(name, card, board, check_phased=index == 0 and our_turn):
            _base_name, mode, _aim = _cast_entry(name, {_plain(card.get("name"))})
            return _swept_creature_ids(card, mode, board, attachments, check_phased=check_phased)

        modes = raw.get("modes") if isinstance(raw.get("modes"), dict) else {}
        casts_raw = raw.get("cast") or []
        if isinstance(casts_raw, str):
            casts_raw = [part.strip() for part in re.split(r",|\+| and ", casts_raw) if part.strip()]
        holds = [str(raw.get("hold") or "").strip()] if str(raw.get("hold") or "").strip() else []
        # (as stored: the card's name plus any note, mana value, pips, card)
        pending: list[tuple[str, int, tuple, dict]] = []
        this_turn: set[int] = set()
        for name in casts_raw:
            # "Archive Arbiter (gain 4 life)" from CANDIDATE LINES, the line check's own
            # "X (choose: …)" / "X (on Y)" and "landcycle X" name the card in hand.
            base, note, cycle = _cast_parts(
                str(name),
                lambda n: (
                    _named_card(n, hand_names) or _named_card(n, grave_names) or _named_card(n, command_names)
                ),
            )
            card = _named_card(base, hand_names)
            cost_text = None
            if card is None and not cycle:
                card = _named_card(base, grave_names)
                cost_text = _flashback_cost(card) if card else None
            if card is None and not cycle:
                card = _named_card(base, command_names)
                cost_text = command_costs.get(id(card)) if card else None
                if card is not None:
                    blocked = next(
                        (
                            issue
                            for issue in (replay.issues if replay else [])
                            if issue.startswith(f"{label}: {card.get('name')} cannot cast from command")
                        ),
                        None,
                    )
                    if not blocked and index == 0 and command_blocks.get(id(card)):
                        blocked = (
                            f"{label}: {card.get('name')} cannot cast from command while "
                            + ", ".join(command_blocks[id(card)])
                            + " restricts casting outside the hand"
                        )
                    if blocked:
                        issues.append(blocked)
                        continue
                if card is not None and not cost_text:
                    issues.append(
                        f"{label}: cost of {card.get('name')} unknown — not checked against the mana"
                    )
            if card is None:
                if _plain(base) in library_only or _plain(base.split(",")[0]) in library_only:
                    holds.append(f"if drawn: {base}")
                    issues.append(f"{label}: {base} is not in hand (library) — kept only as 'if drawn'")
                else:
                    issues.append(f"{label}: dropped {name} (not in hand or castable from the graveyard)")
                continue
            identity = id(card)
            if identity in used or identity in this_turn:
                # Another copy of the same card (ledger #164, 2026-10-19 14:46-14:48: five
                # Hare Apparents in hand, every plan turn after the first said "no cast"):
                # the name lookup keeps only the first copy, so look for an unused twin.
                twin = next(
                    (
                        other
                        for other in list(hand or []) + list(graveyard or [])
                        if isinstance(other, dict)
                        and other is not card
                        and _plain(other.get("name")) == _plain(card.get("name"))
                        and id(other) not in used
                        and id(other) not in this_turn
                    ),
                    None,
                )
                if twin is None:
                    when = "this turn" if identity in this_turn else "earlier in the plan"
                    issues.append(f"{label}: dropped {card.get('name')} (already cast {when})")
                    continue
                card, identity = twin, id(twin)
            this_turn.add(identity)
            info = hand_card(dict(card, mana_cost=cost_text or card.get("mana_cost") or ""))
            if modes and not note and "•" in str(card.get("oracle_text") or ""):
                # Preserve a structured sweep selection through subsequent
                # validation and the line replay, which read the cast note.
                mode = next(
                    (str(m) for mk, m in modes.items() if _plain(mk) == _plain(card.get("name"))),
                    "",
                )
                if mode and _creature_sweeper_effects(card, mode):
                    # Only publish an actual choice printed on the card.
                    bullets = str(card["oracle_text"]).split("•")[1:]
                    matches = [
                        part.strip()
                        for part in bullets
                        if _plain(mode)
                        and (_plain(mode).startswith(_plain(part)) or _plain(part).startswith(_plain(mode)))
                    ]
                    if len(matches) == 1:
                        note = f"choose: {matches[0]}"
            stored = str(card.get("name")) + (f" ({note})" if note else "")
            if cycle:
                if info.landcycling is None:
                    issues.append(f"{label}: dropped {name} ({card.get('name')} has no landcycling)")
                    continue
                pending.append((f"landcycle {card.get('name')}", info.landcycling, (), card))
                continue
            pending.append((stored, info.mana_value, info.pips, card))
        # Trim until the turn is mana-legal: when defending, card draw / rocks /
        # selection go first; otherwise (and then) the most expensive cast.
        survival = bool(getattr(assessment, "survival_mode", False))
        colors = "".join(sorted(set("".join(source_colors)) - {"C"}))
        dropped = False
        chosen: list[tuple[str, int, tuple, dict]] = []
        while pending:
            chosen = _price_plan_casts(pending, projected, swept_by)
            total = sum(c[1] for c in chosen)
            pips = tuple(p for c in chosen for p in c[2])
            if total <= len(sources) and _pip_matching(pips, sources):
                break
            bonus = _same_turn_bonus_sources(
                chosen,
                sources,
                our_life=our_life,
                opp_hand=opp_hand,
                battlefield_artifacts=bf_artifacts,
                hand_cards=hand,
                reserved_hand_lands=reserved_hand_lands,
            )
            if bonus:
                effective = sources + [SimpleNamespace(produces=frozenset(s)) for s in bonus]
                if (
                    total <= len(effective)
                    and _pip_matching(pips, effective)
                    and _resolve_same_turn_fast_mana(
                        chosen,
                        sources,
                        our_life=our_life,
                        opp_hand=opp_hand,
                        battlefield_artifacts=bf_artifacts,
                        hand_cards=hand,
                        reserved_hand_lands=reserved_hand_lands,
                    )[0]
                ):
                    break
            drop = max(
                chosen,
                key=lambda c: (survival and card_role(c[3]) in NON_BOARD_ROLES, c[1]),
            )
            pos = chosen.index(drop)
            pending.pop(pos)
            chosen.pop(pos)
            dropped = True
            budget_n = len(sources) + len(bonus)
            effective_colors = (
                "".join(sorted((set("".join(source_colors)) | {c for s in bonus for c in s}) - {"C"}))
                if bonus
                else colors
            )
            issues.append(
                f"{label}: dropped {drop[0]} — not mana-legal (plan needs {total} mana, "
                f"budget {budget_n}{f' {effective_colors}' if effective_colors else ''})"
            )
        if dropped and not chosen:
            # Trimming emptied the turn: use the board-math deployment instead
            # when it is still unused and affordable after this plan's earlier turns.
            fill = []
            for name in budget.casts:
                card = hand_names.get(_plain(name)) or command_names.get(_plain(name))
                if card is not None and id(card) not in used:
                    cost = command_costs.get(id(card))
                    info = hand_card(card if cost is None else dict(card, mana_cost=cost))
                    fill.append((str(card.get("name")), info.mana_value, info.pips, card))
            fill = _price_plan_casts(fill, projected, swept_by)
            total = sum(c[1] for c in fill)
            if (
                fill
                and total <= len(sources)
                and _pip_matching(tuple(p for c in fill for p in c[2]), sources)
            ):
                chosen = fill
                holds.append("board-math deployment")
                issues.append(
                    f"{label}: filled with the board-math deployment: {', '.join(c[0] for c in fill)}"
                )
        attack = raw.get("attack")
        if isinstance(attack, list):
            attack = ", ".join(name for name in attack if isinstance(name, str))
        attack = str(attack or "").strip()[:80]
        attack_state = {**state, "battlefield": projected} if swept else state
        ready = _ready_attacker_names(attack_state, assessment, index)
        haste_for_all = _our_global_haste(attack_state)
        if swept_names and attack and (named := _explicit_attackers(attack, creature_names)):
            remaining = Counter(c.get("name") for c in projected if _is_creature_card(c))
            for name, _, _, card in chosen:
                if not name.startswith("landcycle ") and (haste_for_all or has_combat_keyword(card, "haste")):
                    remaining[card.get("name")] += 1
            kept = []
            for name in named:
                if name in swept_names and remaining[name] <= 0:
                    issues.append(f"{label}: {name} can't attack after the earlier board wipe")
                else:
                    kept.append(name)
                    remaining[name] -= 1
            if kept != named:
                attack = ", ".join(kept) or "none"
        if attack and leavers:
            attack = _leaver_attacks(attack, chosen, sources, leavers, ready, creature_names, label, issues)
        # A creature cast this turn can't attack this turn (unless it has haste), but
        # a copy of it already on our battlefield that can attack then still may.
        sick = [
            str(card.get("name"))
            for name, _mv, _pips, card in chosen
            if not name.startswith("landcycle ")
            and "creature" in str(card.get("type_line") or "").lower()
            and not haste_for_all
            and not has_combat_keyword(card, "haste")
            and str(card.get("name")) not in ready
        ]
        if sick and attack:
            attack = _without_sick_attackers(attack, sick, creature_names, label, issues)
        if attack and chosen and (creature_mana or new_mana_creatures):
            active = [
                (card, colors, ind)
                for card, colors, ind in creature_mana
                if id(card) not in swept and card.get("name") in ready and _simple_creature_output(card)
            ]
            attack = _reserve_mana_attackers(
                attack, creature_names, active + new_mana_creatures, chosen, sources, label, issues
            )
        for position, (name, _mv, _pips, card) in enumerate(chosen):
            if str(card.get("name")) not in leavers:
                used.add(id(card))
            text = str(card.get("oracle_text") or "").lower()
            type_line = str(card.get("type_line") or "").lower()
            sacrifices_for_mana = bool(re.search(r"\{o?t\}[^:\n]*\bsacrifice\b[^:\n]*:\s*add\b", text))
            if (
                not name.startswith("landcycle ")
                and "creature" not in type_line
                and not sacrifices_for_mana
                and re.search(r"\{o?t\}[^:]*:\s*add\b", text)
            ):
                rocks.append(SimpleNamespace(produces=frozenset("WUBRGC")))
            if not name.startswith("landcycle ") and "artifact" in type_line and not sacrifices_for_mana:
                bf_artifacts += 1
            if not name.startswith("landcycle ") and "discard a land card" in _normalize_mana_oracle(text):
                discarded_hand_lands += 1
            if not name.startswith("landcycle "):
                removed = swept_by(name, card, projected)
                if removed:
                    if attack and position + 1 < len(chosen):
                        attack = _one_combat_window(
                            attack,
                            creature_names,
                            projected,
                            removed,
                            chosen[position + 1 :],
                            local,
                            label,
                            issues,
                        )
                    swept.update(removed)
                    swept_names.update(c["name"] for c in projected if id(c) in removed and c.get("name"))
                    projected = [c for c in projected if id(c) not in removed]
                    new_mana_creatures = [item for item in new_mana_creatures if id(item[0]) not in removed]
                if "instant" not in type_line and "sorcery" not in type_line:
                    projected.append(card)
            if not name.startswith("landcycle ") and (colors := _simple_creature_output(card)):
                new_mana_creatures.append((card, colors, False))
        requested = str(raw.get("land") or "").strip()
        land = drops.get(label, "")
        if requested and not land:
            if _plain(requested) not in land_names:
                if _plain(requested) in hand_names:
                    issues.append(f"{label}: {requested} is not a land in hand")
                else:
                    issues.append(f"{label}: land {requested} is not in hand")
            else:
                issues.append(
                    f"{label}: land {requested} can't be played then (no land drop left, or played earlier)"
                )
        steps.append(
            {
                "turn": budget.turn,
                "label": label,
                "land": land,
                "cast": [c[0] for c in chosen],
                "attack": attack,
                "hold": "; ".join(holds)[:120],
                **postcombat_sacrifice_step(raw, attack),
                "mana": len(sources),
            }
        )
    return steps


_ALL_WUBRG = frozenset("WUBRG")
_ENTERS_TAPPED_RE = re.compile(r"\benters(?:\s+the\s+battlefield)?\s+tapped\b")
_CHANNEL_LIFE_TO_C_RE = re.compile(
    r"\bpay\s+1\s+life\b[^:\n]*?(?:\.\s*if you do,\s*|\s*:\s*|\s*,\s*)add\s+\{c\}(?!\s*\{)"
)
_RITUAL_EXTRA_COST_RE = re.compile(
    r"\bas an additional cost\b[^.\n]*\b(?:sacrifice|discard|exile|tap|return|blight|behold)\b"
    r"|\bsacrifice (?:a|an|one or more|any number of|x|\d+)\b"
    r"|\bdiscard (?:a|an|your hand|\d+)\b"
    r"|\bexile (?:a|an|\d+)\b[^.\n]*\bfrom (?:your hand|the battlefield|your graveyard)\b"
    r"|\bcan cast only one\b|\bonly one more spell\b"
)
_RITUAL_DIRECT_MANA_RE = re.compile(r"^add\s+((?:\{[wubrgc]\})+)(?:\s*[.,]|$)")
_RITUAL_ANY_TWO_RE = re.compile(r"^add\s+two\s+mana\s+in\s+any\s+combination\s+of\s+colors(?:\s*[.,]|$)")
_JESKAS_WILL_RE = re.compile(
    r"\badd\s+\{([wubrgc])\}\s+for\s+each\s+card\s+in\s+target\s+opponent(?:'s|s')\s+hand\b"
)
_ARTIFACT_THREE_ONE_COLOR_RE = re.compile(r"\badd\s+three\s+mana\s+of\s+any\s+one\s+color(?:\s*[.,]|$)")
_ARTIFACT_TWO_ONE_COLOR_RE = re.compile(r"\badd\s+two\s+mana\s+of\s+any\s+one\s+color(?:\s*[.,]|$)")
_ARTIFACT_ONE_ANY_COLOR_RE = re.compile(r"\badd\s+one\s+mana\s+of\s+any\s+color(?:\s*[.,]|$)")
_CHROME_MOX_ABILITY_RE = re.compile(r"\badd\s+one\s+mana\s+of\s+any\s+of\s+the\s+exiled\s+card'?s\s+colors\b")
_ARTIFACT_OR_MANA_RE = re.compile(r"\badd\s+(\{[wubrgc]\}(?:\s*(?:,|or)\s*\{[wubrgc]\})+)(?:\s*[.,]|$)")
_ARTIFACT_SEQ_MANA_RE = re.compile(r"\badd\s+((?:\{[wubrgc]\})+)(?:\s*[.,]|$)")
_MANA_SYMBOL_RE = re.compile(r"\{([wubrgc])\}")
_DAMAGE_TO_YOU_RE = re.compile(r"\bdeals?\s+(\d+)\s+damage\s+to\s+you\b")
_PAY_LIFE_RE = re.compile(r"\bpay\s+(\d+)\s+life\b")
_SELF_SAC_ARTIFACT_RE = re.compile(r"\bsacrifice\s+(?:this\s+artifact|this\s+permanent|it|~)\b")


@dataclass(frozen=True)
class _FastManaProduction:
    """Rules-grounded same-turn mana produced by a single cast spell."""

    sources: tuple[frozenset[str], ...] = ()
    same_color_count: int = 0
    uses_life: bool = False
    requires_metalcraft: bool = False
    is_artifact: bool = False
    discards_land: bool = False


def _our_life(assessment: Any, state: dict) -> int:
    life = getattr(assessment, "our_life", None)
    if isinstance(life, (int, float)) and not isinstance(life, bool):
        return int(life)
    local = _local_seat(state)
    for player in state.get("players") or []:
        if isinstance(player, dict) and (
            player.get("is_local") or (local is not None and str(player.get("seat_id")) == str(local))
        ):
            raw = player.get("life_total", player.get("life"))
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                return int(raw)
    return 20


def _opp_hand_size(assessment: Any, state: dict) -> int | None:
    count = getattr(assessment, "their_hand", None)
    if isinstance(count, int) and not isinstance(count, bool):
        return max(0, count)
    local = _local_seat(state)
    for player in state.get("players") or []:
        if (
            isinstance(player, dict)
            and not player.get("is_local")
            and (local is None or str(player.get("seat_id")) != str(local))
        ):
            raw = player.get("hand_size")
            if isinstance(raw, int) and not isinstance(raw, bool):
                return max(0, raw)
    return None


def _normalize_mana_oracle(raw: str) -> str:
    """Strip HTML/reminder text and unpack Arena ``{o...}`` symbols before lowercasing."""
    text = re.sub(r"<[^>]*>", "", str(raw or ""))

    def _unpack(match: re.Match[str]) -> str:
        group = match.group(1)
        if "o" in group:
            tokens = [tok.strip().strip("()") for tok in group.split("o") if tok.strip().strip("()")]
            if tokens:
                return "".join(f"{{{tok}}}" for tok in tokens)
        return f"{{{group}}}"

    text = re.sub(r"\{([^}]*)\}", _unpack, text)
    text = re.sub(r"\([^)]*\)", "", text)
    return text.lower()


def _source_colors(src: Any) -> frozenset[str]:
    if getattr(src, "fetches_basic", False):
        return _ALL_WUBRG
    if hasattr(src, "produces"):
        return frozenset(src.produces)
    if isinstance(src, str):
        return frozenset(src.upper())
    return frozenset(src)


def _chrome_mox_imprint_colors(hand_cards: list[dict], chosen_ids: set[int]) -> frozenset[str]:
    from arenamcp.mulligan_policy import _pips

    colors: set[str] = set()
    for card in hand_cards:
        if not isinstance(card, dict) or id(card) in chosen_ids:
            continue
        types = (
            f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or ())}".lower()
        )
        if "land" in types or "artifact" in types:
            continue
        pips = _pips(str(card.get("mana_cost") or ""))
        colors.update(_spell_colors(card, pips))
    return frozenset(colors)


def _cost_sacrifice_is_self_only(cost_part: str, card_name: str) -> bool:
    if "sacrifice" not in cost_part:
        return True
    if re.search(r"\b(?:sacrifice\s+(?:a|an|another)|and\s+(?:a|an|another))\b", cost_part):
        return False
    if _SELF_SAC_ARTIFACT_RE.search(cost_part):
        return True
    name = card_name.strip().lower()
    if name and re.search(rf"\bsacrifice\s+{re.escape(name)}\b", cost_part):
        return True
    short = name.split(",", 1)[0].strip()
    return bool(short and len(short) >= 3 and re.search(rf"\bsacrifice\s+{re.escape(short)}\b", cost_part))


def _extract_fast_mana(
    stored_name: str,
    mv: int,
    card: dict,
    *,
    our_life: int,
    opp_hand: int | None = None,
    hand_cards: list[dict] | None = None,
    chosen_ids: set[int] | None = None,
    reserved_hand_lands: int = 0,
) -> _FastManaProduction | None:
    """Rules-based same-turn mana production for fast-mana spells (Channel, rituals, untapped rocks)."""
    if not isinstance(card, dict) or stored_name.lower().startswith("landcycle "):
        return None
    types = f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or ())}".lower()
    if "land" in types or "creature" in types:
        return None
    text = _normalize_mana_oracle(card.get("oracle_text") or "")
    if not text.strip():
        return None

    # (a) Life-to-colorless mana (Channel): keep a 1-life safety floor.
    for ln in text.splitlines():
        if (
            "{t}" not in ln
            and "sacrifice" not in ln
            and "once each turn" not in ln
            and "once per turn" not in ln
            and "spend this mana only" not in ln
            and _CHANNEL_LIFE_TO_C_RE.search(ln)
        ):
            life_mana = max(0, int(our_life) - 1)
            if life_mana <= 0:
                return None
            return _FastManaProduction(sources=(frozenset({"C"}),) * life_mana, uses_life=True)

    # (b) Rituals (instants / sorceries with unconditional mana bursts).
    if "instant" in types or "sorcery" in types:
        if _RITUAL_EXTRA_COST_RE.search(text):
            return None
        ritual_sources: list[frozenset[str]] = []
        for raw_sent in re.split(r"\n|(?<=\.)\s+", text):
            sent = raw_sent.strip()
            if not sent or "spend this mana only" in sent:
                continue
            jw = _JESKAS_WILL_RE.search(sent)
            if jw:
                if opp_hand is not None and opp_hand > 0:
                    ritual_sources.extend(frozenset({jw.group(1).upper()}) for _ in range(opp_hand))
                continue
            head = re.sub(r"^[•\-\*]\s*", "", sent.split(", then ", 1)[0].strip())
            if any(
                tok in head
                for tok in (
                    "if ",
                    "when ",
                    "whenever ",
                    "unless ",
                    "instead",
                    "at the beginning",
                    "for each",
                    "equal to",
                )
            ):
                continue
            direct = _RITUAL_DIRECT_MANA_RE.match(head)
            if direct:
                ritual_sources.extend(
                    frozenset({sym.upper()}) for sym in _MANA_SYMBOL_RE.findall(direct.group(1))
                )
            elif _RITUAL_ANY_TWO_RE.match(head):
                ritual_sources.extend((_ALL_WUBRG, _ALL_WUBRG))
        return _FastManaProduction(sources=tuple(ritual_sources)) if ritual_sources else None

    # (c) 0-2 mana untapped fast-mana artifacts with a zero-mana {T} ability.
    if "artifact" in types:
        from arenamcp.mulligan_policy import _mana_value

        mana_cost = str(card.get("mana_cost") or "").strip()
        if not mana_cost and re.search(r"\bsuspend\b", text):
            return None
        printed_mv = _mana_value(mana_cost) if mana_cost else mv
        if printed_mv > 2 or _ENTERS_TAPPED_RE.search(text):
            return None
        discards_land = "discard a land card" in text
        if discards_land and hand_cards is not None:
            spare_lands = sum(
                1
                for c in hand_cards
                if isinstance(c, dict)
                and id(c) not in (chosen_ids or set())
                and "land"
                in f"{c.get('type_line') or ''} {' '.join(str(t) for t in c.get('card_types') or ())}".lower()
            ) - max(0, reserved_hand_lands)
            if spare_lands <= 0:
                return None

        best_prod: _FastManaProduction | None = None
        best_count = 0
        uncond_single: set[str] = set()
        metalcraft_single: set[str] = set()
        card_name = str(card.get("name") or "")
        for raw_ln in text.splitlines():
            ln = raw_ln.strip()
            if ":" not in ln:
                continue
            cost_part, effect_part = ln.split(":", 1)
            needs_metalcraft = bool(
                re.search(r"\bmetalcraft\b", cost_part)
                or re.search(r"\bactivate only if you control three or more artifacts\b", effect_part)
            )
            cost_clean = re.sub(r"^[^—]*—\s*", "", cost_part).strip()
            if re.findall(r"\{[^}]+\}", cost_clean) != ["{t}"]:
                continue
            if any(bad in cost_clean for bad in ("discard", "tap ", "remove ", "exile ")):
                continue
            if not _cost_sacrifice_is_self_only(cost_clean, card_name):
                continue
            pay_m = _PAY_LIFE_RE.search(cost_clean)
            if pay_m and int(pay_m.group(1)) >= our_life:
                continue
            if any(
                bad in effect_part
                for bad in (
                    "spend this mana only",
                    "for each",
                    "could produce",
                    "among ",
                    "in your commander",
                )
            ):
                continue
            if "activate only if" in effect_part and not needs_metalcraft:
                continue
            dmg_m = _DAMAGE_TO_YOU_RE.search(effect_part)
            if dmg_m and int(dmg_m.group(1)) >= our_life:
                continue

            if _ARTIFACT_THREE_ONE_COLOR_RE.search(effect_part):
                if best_count < 3:
                    best_count = 3
                    best_prod = _FastManaProduction(
                        same_color_count=3,
                        requires_metalcraft=needs_metalcraft,
                        is_artifact=True,
                    )
            elif _ARTIFACT_TWO_ONE_COLOR_RE.search(effect_part):
                if best_count < 2:
                    best_count = 2
                    best_prod = _FastManaProduction(
                        same_color_count=2,
                        requires_metalcraft=needs_metalcraft,
                        is_artifact=True,
                    )
            elif _ARTIFACT_ONE_ANY_COLOR_RE.search(effect_part):
                (metalcraft_single if needs_metalcraft else uncond_single).update(_ALL_WUBRG)
            elif _CHROME_MOX_ABILITY_RE.search(effect_part):
                imprint = (
                    _ALL_WUBRG
                    if hand_cards is None
                    else _chrome_mox_imprint_colors(hand_cards, chosen_ids or set())
                )
                if imprint:
                    (metalcraft_single if needs_metalcraft else uncond_single).update(imprint)
            else:
                or_m = _ARTIFACT_OR_MANA_RE.search(effect_part)
                if or_m:
                    cols = {sym.upper() for sym in _MANA_SYMBOL_RE.findall(or_m.group(1))}
                    if cols:
                        (metalcraft_single if needs_metalcraft else uncond_single).update(cols)
                    continue
                seq_m = _ARTIFACT_SEQ_MANA_RE.search(effect_part)
                if seq_m:
                    syms = [sym.upper() for sym in _MANA_SYMBOL_RE.findall(seq_m.group(1))]
                    if len(syms) == 1:
                        (metalcraft_single if needs_metalcraft else uncond_single).add(syms[0])
                    elif len(syms) > best_count:
                        best_count = len(syms)
                        best_prod = _FastManaProduction(
                            sources=tuple(frozenset({s}) for s in syms),
                            requires_metalcraft=needs_metalcraft,
                            is_artifact=True,
                        )

        if best_prod is not None:
            return replace(best_prod, discards_land=discards_land) if discards_land else best_prod
        if uncond_single:
            return _FastManaProduction(
                sources=(frozenset(uncond_single),),
                is_artifact=True,
                discards_land=discards_land,
            )
        if metalcraft_single:
            return _FastManaProduction(
                sources=(frozenset(metalcraft_single),),
                requires_metalcraft=True,
                is_artifact=True,
                discards_land=discards_land,
            )
    return None


def _bipartite_causal_match(
    demands: list[tuple[int, frozenset[str] | None]],
    sources: list[tuple[int, frozenset[str]]],
) -> bool:
    """True when every ``(stage, allowed_colors)`` demand matches a distinct
    ``(born_stage, colors)`` source with ``born_stage < stage``.

    ``allowed_colors is None`` denotes a generic mana demand payable by any source.
    """
    if not demands:
        return True
    if len(demands) > len(sources):
        return False
    ordered = sorted(
        demands,
        key=lambda d: (d[1] is None, len(d[1]) if d[1] is not None else 99, d[0]),
    )
    match_source = [-1] * len(sources)

    def augment(d_idx: int, seen: list[bool]) -> bool:
        stage, allowed = ordered[d_idx]
        for s_idx, (born, colors) in enumerate(sources):
            if born >= stage or seen[s_idx]:
                continue
            if allowed is not None and not (allowed & colors):
                continue
            seen[s_idx] = True
            if match_source[s_idx] == -1 or augment(match_source[s_idx], seen):
                match_source[s_idx] = d_idx
                return True
        return False

    return all(augment(d_idx, [False] * len(sources)) for d_idx in range(len(ordered)))


def _spell_stage_demands(
    mv: int, pips: tuple[frozenset[str], ...], stage: int
) -> list[tuple[int, frozenset[str] | None]]:
    demands: list[tuple[int, frozenset[str] | None]] = [(stage, frozenset(pip)) for pip in pips]
    generic = max(0, mv - len(pips))
    demands.extend((stage, None) for _ in range(generic))
    return demands


def _resolve_same_turn_fast_mana(
    chosen: list[tuple[str, int, tuple, dict]],
    base_sources: list[Any],
    *,
    our_life: int,
    opp_hand: int | None = None,
    battlefield_artifacts: int = 0,
    hand_cards: list[dict] | None = None,
    reserved_hand_lands: int = 0,
) -> tuple[bool, list[set[str]]]:
    """Check causal mana legality of ``chosen`` with same-turn fast mana.

    Returns ``(is_legal, bonus_sources)``. Every credited fast-mana spell must
    be paid strictly from sources available *before* it resolves, and single-color
    bursts like Black Lotus commit to one chosen color across all produced mana.
    """
    base_cols = [_source_colors(s) for s in base_sources]
    base_tagged = [(0, col) for col in base_cols]
    total_mv = sum(c[1] for c in chosen)
    chosen_ids = {id(c[3]) for c in chosen if isinstance(c[3], dict)}

    producers: list[tuple[int, _FastManaProduction]] = []
    for idx, (stored, mv, _pips, card) in enumerate(chosen):
        prod = _extract_fast_mana(
            stored,
            mv,
            card,
            our_life=our_life,
            opp_hand=opp_hand,
            hand_cards=hand_cards,
            chosen_ids=chosen_ids,
            reserved_hand_lands=reserved_hand_lands,
        )
        if prod is not None:
            producers.append((idx, prod))

    if not producers:
        all_pips = [(1, frozenset(p)) for c in chosen for p in c[2]]
        legal = total_mv <= len(base_cols) and _bipartite_causal_match(all_pips, base_tagged)
        return legal, []

    initial_spare_lands: int | None = None
    if hand_cards is not None:
        hand_land_count = sum(
            1
            for c in hand_cards
            if isinstance(c, dict)
            and id(c) not in chosen_ids
            and "land"
            in f"{c.get('type_line') or ''} {' '.join(str(t) for t in c.get('card_types') or ())}".lower()
        )
        initial_spare_lands = max(0, hand_land_count - max(0, reserved_hand_lands))

    producer_indices = {idx for idx, _ in producers}
    extra_free_artifacts = sum(
        1
        for idx, (_stored, mv, pips, card) in enumerate(chosen)
        if idx not in producer_indices
        and mv == 0
        and not pips
        and isinstance(card, dict)
        and "artifact"
        in f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or ())}".lower()
        and "land"
        not in f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or ())}".lower()
    )
    needed_colors = sorted({col for c in chosen for pip in c[2] for col in pip if col in "WUBRG"})
    lotus_choices = tuple(needed_colors) if needed_colors else ("W",)

    # Prefer zero-cost and colored-mana producers first so greedy/early branches succeed fast.
    producers.sort(
        key=lambda item: (
            chosen[item[0]][1] > 0,
            not any(bool(s & _ALL_WUBRG) for s in item[1].sources) and item[1].same_color_count == 0,
            chosen[item[0]][1],
            -(len(item[1].sources) or item[1].same_color_count),
        )
    )

    best_bonus: list[set[str]] = []
    nodes_left = 128

    def search(
        credited: frozenset[int],
        stage: int,
        demands: list[tuple[int, frozenset[str] | None]],
        avail: list[tuple[int, frozenset[str]]],
        prefix_mv: int,
        life_used: bool,
        artifacts: int,
        spare_lands: int | None,
        bonus: list[set[str]],
    ) -> list[set[str]] | None:
        nonlocal best_bonus, nodes_left
        if len(bonus) > len(best_bonus):
            best_bonus = list(bonus)

        # Test whether all remaining spells in chosen fit after the current producer chain.
        if total_mv <= len(avail):
            rest_demands = [
                (stage + 1, frozenset(pip))
                for idx, c in enumerate(chosen)
                if idx not in credited
                for pip in c[2]
            ]
            if _bipartite_causal_match(demands + rest_demands, avail):
                return list(bonus)

        if nodes_left <= 0:
            return None
        nodes_left -= 1

        next_stage = stage + 1
        affordable: list[tuple[int, _FastManaProduction, list[tuple[int, frozenset[str] | None]], int]] = []
        for p_idx, prod in producers:
            if p_idx in credited:
                continue
            if prod.uses_life and life_used:
                continue
            if prod.discards_land and spare_lands is not None and spare_lands <= 0:
                continue
            if prod.requires_metalcraft and (artifacts + (1 if prod.is_artifact else 0)) < 3:
                continue
            _stored, mv, pips, _card = chosen[p_idx]
            next_prefix_mv = prefix_mv + mv
            if next_prefix_mv > len(avail):
                continue
            next_demands = demands + _spell_stage_demands(mv, pips, next_stage)
            if not _bipartite_causal_match(next_demands, avail):
                continue
            # Zero-cost, zero-pip, fixed-output producers strictly dominate casting later.
            if (
                mv == 0
                and not pips
                and prod.same_color_count == 0
                and not prod.uses_life
                and not prod.discards_land
            ):
                return search(
                    credited | {p_idx},
                    next_stage,
                    next_demands,
                    avail + [(next_stage, s) for s in prod.sources],
                    next_prefix_mv,
                    life_used,
                    artifacts + (1 if prod.is_artifact else 0),
                    spare_lands,
                    bonus + [set(s) for s in prod.sources],
                )
            affordable.append((p_idx, prod, next_demands, next_prefix_mv))

        for p_idx, prod, next_demands, next_prefix_mv in affordable:
            next_credited = credited | {p_idx}
            next_life = life_used or prod.uses_life
            next_artifacts = artifacts + (1 if prod.is_artifact else 0)
            next_spare_lands = (
                spare_lands - 1 if (prod.discards_land and spare_lands is not None) else spare_lands
            )
            if prod.same_color_count > 0:
                for col in lotus_choices:
                    out = (frozenset({col}),) * prod.same_color_count
                    found = search(
                        next_credited,
                        next_stage,
                        next_demands,
                        avail + [(next_stage, s) for s in out],
                        next_prefix_mv,
                        next_life,
                        next_artifacts,
                        next_spare_lands,
                        bonus + [set(s) for s in out],
                    )
                    if found is not None:
                        return found
            else:
                found = search(
                    next_credited,
                    next_stage,
                    next_demands,
                    avail + [(next_stage, s) for s in prod.sources],
                    next_prefix_mv,
                    next_life,
                    next_artifacts,
                    next_spare_lands,
                    bonus + [set(s) for s in prod.sources],
                )
                if found is not None:
                    return found
        return None

    solved = search(
        frozenset(),
        0,
        [],
        base_tagged,
        0,
        False,
        battlefield_artifacts + extra_free_artifacts,
        initial_spare_lands,
        [],
    )
    if solved is not None:
        return True, solved
    return False, best_bonus


def _same_turn_bonus_sources(
    chosen: list[tuple[str, int, tuple, dict]],
    base_sources: list[Any],
    *,
    our_life: int,
    opp_hand: int | None = None,
    battlefield_artifacts: int = 0,
    hand_cards: list[dict] | None = None,
    reserved_hand_lands: int = 0,
) -> list[set[str]]:
    """Same-turn bonus mana sources produced by affordable fast-mana spells in ``chosen``.

    Credits Channel (life -> ``{C}``, capped at ``our_life - 1``), unconditional
    rituals (Dark Ritual, Cabal Ritual, Seething Song, Pyretic/Desperate Ritual,
    Rite of Flame, Jeska's Will with known opponent hand), and 0-2 mana untapped
    fast-mana artifacts (Black Lotus, Lotus Petal, Moxen, Chrome Mox, Mox Opal
    with metalcraft, Sol Ring, Mana Crypt, Mana Vault, Grim Monolith) — only
    when each producer's own cost and pips are payable from prior sources.
    """
    _legal, bonus = _resolve_same_turn_fast_mana(
        chosen,
        base_sources,
        our_life=our_life,
        opp_hand=opp_hand,
        battlefield_artifacts=battlefield_artifacts,
        hand_cards=hand_cards,
        reserved_hand_lands=reserved_hand_lands,
    )
    return bonus


def _fast_mana_step_labels(turn_plan: list[dict], assessment: Any, state: dict) -> set[str]:
    """Turn labels in ``turn_plan`` that include a same-turn fast-mana producer."""
    from arenamcp.mulligan_policy import hand_card

    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    hand_names = _card_names(_castable_cards(state))
    our_life = _our_life(assessment, state)
    opp_hand = _opp_hand_size(assessment, state)
    replay_steps = _plan_eval_steps(turn_plan, assessment, state, keep_land_turns=True)
    replay_lands: dict[str, int] = {}
    running_lands = 0
    for r_step in replay_steps:
        r_label = str(r_step.get("label") or "")
        if r_step.get("land"):
            running_lands += 1
        replay_lands[r_label] = running_lands
    labels: set[str] = set()
    for step in turn_plan:
        if not isinstance(step, dict):
            continue
        label = str(step.get("label") or "")
        casts = step.get("cast") or []
        if not label or not casts:
            continue
        resolved: list[tuple[str, int, dict]] = []
        for entry in casts:
            base, _note, cycle = _cast_parts(str(entry), lambda n: _named_card(n, hand_names))
            card = None if cycle else _named_card(base, hand_names)
            if card is not None:
                resolved.append((str(entry), hand_card(card).mana_value, card))
        chosen_ids = {id(card) for _, _, card in resolved}
        reserved_lands = replay_lands.get(label, 0)
        for stored, mv, card in resolved:
            if (
                _extract_fast_mana(
                    stored,
                    mv,
                    card,
                    our_life=our_life,
                    opp_hand=opp_hand,
                    hand_cards=hand,
                    chosen_ids=chosen_ids,
                    reserved_hand_lands=reserved_lands,
                )
                is not None
            ):
                labels.add(label)
                break
    return labels


# --- the plan's line (line_search) -------------------------------------------------

# Same outcome and timing as the best line, but this much lower in value: noted.
PLAN_LINE_GAP = 5.0

_NO_ATTACK = re.compile(r"^(?:none|no attacks?|nobody|no one|nothing|hold|don t attack|do not attack)\b")
_ALL_ATTACK = re.compile(r"\b(?:all|everything|everyone|all in)\b")
_NAME_STOPWORDS = frozenset({"the", "of", "and", "with", "from", "into", "attack", "none", "hold", "token"})
# A cast name's trailing note: the line check writes "Archive Arbiter (choose: gain 4 life)"
# and "X (on Y)", CANDIDATE LINES "Archive Arbiter (gain 4 life)".
_ANY_NOTE = re.compile(r"\s*\(([^()]*)\)\s*$")


def unmodelled_effect(card: dict | None, result: Any = None) -> str:
    """What casting ``card`` does that the line search does not model; '' when it models it all.

    The one check the search, the guards and the board facts share
    (``line_search_moves.unmodelled_effect``): tokens it can't read, a
    creature's other triggered ability, modes that are all unmodelled, a pump,
    an aura or planeswalker, and (with ``result``, the board's
    ``LineSearchResult``) player damage it has no face variant for. A line
    starting with such a cast undervalues it, so the plan's line check does
    not judge a plan that casts it. '' on any error (treated as modelled).
    """
    try:
        from arenamcp.line_search_moves import unmodelled_effect as canonical

        return canonical(card, result)
    except Exception:
        logger.debug("unmodelled-effect check failed", exc_info=True)
        return ""


def _local_seat(state: dict) -> Any:
    return state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players") or [] if isinstance(p, dict) and p.get("is_local")),
        None,
    )


# 2026-10-19 match 10a78106: Fleeting Effigy ("At the beginning of your end step,
# return this creature to its owner's hand") was planned as a permanent. The
# validator dropped its recasts six times as "already cast earlier in the plan",
# the T3 step attacked with it without recasting it (3 mana of casts on 2
# lands), and the T9-T13 holds kept {2}{R} "to pump-block Bristly Bill in their
# combat" while it was back in our hand; the 10:32:09 and 10:33:28 decisions
# repeated the premise. Such a creature is a hand card every turn: it may be
# recast, it attacks only on a turn it is cast, and it never blocks.
_LEAVES_AT_END = re.compile(
    r"at the beginning of (?:your|the|the next) end step, (?:return|sacrifice|exile) (?:this|it|~)"
)


def _leaves_at_end(card: dict | None) -> bool:
    """The permanent returns to hand (or is sacrificed/exiled) at the beginning of our end step."""
    if not isinstance(card, dict):
        return False
    from arenamcp.combat_strategy import _rules_text

    return bool(_LEAVES_AT_END.search(_rules_text(card)))


def _end_step_leavers(state: dict) -> dict[str, dict]:
    """Our creature cards (battlefield, hand) that leave at our end step, by name."""
    local = _local_seat(state)
    found: dict[str, dict] = {}
    for zone in ("hand", "battlefield"):
        for card in state.get(zone) or []:
            if not isinstance(card, dict) or not card.get("name") or not _is_creature_card(card):
                continue
            if (
                zone == "battlefield"
                and (card.get("controller_seat_id") or card.get("owner_seat_id")) != local
            ):
                continue
            if _leaves_at_end(card):
                found.setdefault(str(card["name"]), card)
    return found


def _is_creature_card(card: dict) -> bool:
    return "creature" in f"{card.get('type_line') or ''} {card.get('card_types') or ''}".lower()


def _our_creature_names(state: dict) -> list[str]:
    """Our creatures on the battlefield and the creature cards in our hand and command zone, by name."""
    local = _local_seat(state)
    names: list[str] = []
    zones = {"battlefield": state.get("battlefield"), "hand": state.get("hand")}
    if state.get("command"):
        zones["command"] = [c.card for c in _our_commanders(state)]
    for zone, cards in zones.items():
        for card in cards or []:
            if not isinstance(card, dict) or not card.get("name") or not _is_creature_card(card):
                continue
            if (
                zone == "battlefield"
                and (card.get("controller_seat_id") or card.get("owner_seat_id")) != local
            ):
                continue
            if card["name"] not in names:
                names.append(str(card["name"]))
    return names


def _our_global_haste(state: dict) -> bool:
    """A permanent of ours gives our creatures haste."""
    from arenamcp.board_assessment import _side_rules

    try:
        battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
        return bool(_side_rules(battlefield, _local_seat(state)).get("haste"))
    except Exception:
        return False


def _price_plan_casts(casts: list, projected: list[dict], swept_by) -> list:
    """Price in order, starting from unmodified costs on every trim attempt.

    A creature can discount a wipe, but not the next spell if it dies. If
    trimming drops the wipe, restore that discount. As before, newly cast
    reducers are budgeted from the following turn (#170).
    """
    from arenamcp.cost_reduction import reduced_mana_value

    reducers = _static_reducers(projected)
    if not reducers:
        return list(casts)
    priced = []
    for name, mv, pips, card in casts:
        if not name.startswith("landcycle "):
            mv = reduced_mana_value(mv, len(pips), _reduction_for(card, pips, reducers))
            if reducers and (removed := swept_by(name, card, projected)):
                projected = [c for c in projected if id(c) not in removed]
                reducers = _static_reducers(projected)
        priced.append((name, mv, pips, card))
    return priced


def _named_creatures(text: str, candidates: list[str]) -> list[str]:
    """The candidates ``text`` names: in full, by the part before a comma, or by a word no other has.

    "attack Arbiter (opp tapped)" names Archive Arbiter (session log
    2026-10-06 15:44:49).
    """
    words = Counter(word for name in candidates for word in set(_plain(name).split()))
    found = []
    for name in candidates:
        full, short = _plain(name), _plain(str(name).split(",")[0])
        keys = {full} | ({short} if len(short) >= 4 else set())
        keys |= {w for w in full.split() if len(w) >= 4 and words[w] == 1 and w not in _NAME_STOPWORDS}
        if any(_mentions(text, key) for key in keys):
            found.append(name)
    return found


def _explicit_attackers(attack: str, creatures: list[str]) -> list[str]:
    # Rewrite explicit attacker lists only. A mention in prose can be a
    # blocker, a condition, or the creature deliberately held back for mana.
    # Keep normalized spellings for simple lists (e.g. Arena apostrophes).
    # A comma or "and" may also be part of a card's full name.
    by_name = {_plain(name): name for name in creatures}
    parts = re.split(r"\s*(?:,|\+|\band\b)\s*", attack, flags=re.I)
    if all(_plain(part) in by_name for part in parts):
        return [by_name[_plain(part)] for part in parts]
    names = sorted((name for name in creatures if name), key=len, reverse=True)
    remaining = attack.strip()
    found = []
    while remaining:
        for name in names:
            if remaining[: len(name)].casefold() != name.casefold():
                continue
            rest = remaining[len(name) :]
            if not rest:
                return [*found, name]
            if separator := re.match(r"\s*(?:,|\+|\band\b)\s*", rest, re.I):
                found.append(name)
                remaining = rest[separator.end() :]
                break
        else:
            return []
    return []


def _one_combat_window(attack, creatures, board, removed, later, local, label, issues):
    """A named attacker entering only after a wipe rules out attacking before it."""
    from arenamcp.combat_keywords import has_combat_keyword

    named = _explicit_attackers(attack, creatures)
    if not named:
        return attack
    before = {c.get("name") for c in board if _is_creature_card(c)}
    survivors = [c for c in board if id(c) not in removed]
    haste = _our_global_haste({"battlefield": survivors, "local_seat_id": local})
    entrants = [c for name, _, _, c in later if not name.startswith("landcycle ") and _is_creature_card(c)]
    hasty = Counter(c.get("name") for c in entrants if haste or has_combat_keyword(c, "haste"))
    after_only = {c.get("name") for c in entrants} - before
    after = any(name in after_only and hasty[name] for name in named)
    remaining = Counter(c.get("name") for c in survivors if _is_creature_card(c)) + hasty
    kept = []
    for name in named:
        if name in after_only and remaining[name] <= 0:
            issues.append(f"{label}: {name} cannot attack without haste after the wipe")
        elif after and name in before and remaining[name] <= 0:
            issues.append(f"{label}: {name} cannot attack alongside a creature cast after the wipe")
        else:
            kept.append(name)
            remaining[name] -= 1
    return (", ".join(kept) or "none") if kept != named else attack


def _reserve_mana_attackers(
    attack: str,
    creatures: list[str],
    producers: list[tuple[dict, frozenset[str], bool]],
    chosen: list[tuple[str, int, tuple, dict]],
    sources: list,
    label: str,
    issues: list[str],
) -> str:
    """Keep a named attacker only if the cast line still works without tapping it.

    Resolve one source per named creature. Restrict the check to simple tap
    abilities. A vigilant attacker can still pay after combat.
    """
    from arenamcp.combat_keywords import has_combat_keyword
    from arenamcp.line_search import _subtract_mana_sources
    from arenamcp.mulligan_policy import _pip_matching

    if not producers or _NO_ATTACK.match(_plain(attack)):
        return attack
    named = _explicit_attackers(attack, creatures)
    if not named:
        return attack
    total = sum(c[1] for c in chosen)
    pips = tuple(p for c in chosen for p in c[2])
    reserved = set()
    unchecked = set(named)
    for card, colors, _ in producers:
        name = card.get("name")
        if name not in unchecked or has_combat_keyword(card, "vigilance"):
            continue
        unchecked.remove(name)
        remaining = _subtract_mana_sources(sources, [colors])
        if total <= len(remaining) and _pip_matching(pips, remaining):
            sources = remaining
        else:
            reserved.add(name)
            issues.append(f"{label}: reserved {name} for mana instead of attacking")
    if reserved:
        return ", ".join(name for name in named if name not in reserved) or "none"
    return attack


def _without_sick_attackers(
    attack: str, sick: list[str], creatures: list[str], label: str, issues: list[str]
) -> str:
    """``attack`` without a creature cast that turn: the other creatures it names, else ''."""
    plain = _plain(attack)
    if not plain or _NO_ATTACK.match(plain) or _ALL_ATTACK.search(plain):
        return attack  # "everything": a creature that can't attack yet simply doesn't
    candidates = list(dict.fromkeys([*creatures, *sick]))
    named = _explicit_attackers(attack, candidates) or _named_creatures(attack, candidates)
    cast_now = [name for name in named if name in sick]
    if not cast_now:
        return attack
    for name in cast_now:
        issues.append(f"{label}: {name} can't attack the turn it is cast")
    return ", ".join(name for name in named if name not in sick)


def _leaver_attacks(
    attack: str,
    chosen: list[tuple[str, int, tuple, dict]],
    sources: list,
    leavers: dict[str, dict],
    ready: set[str],
    creatures: list[str],
    label: str,
    issues: list[str],
) -> str:
    """``attack`` once each end-step leaver it names is cast this turn: added to ``chosen``
    when the turn's mana pays for it (and it has haste), else taken out of the attack.

    10a78106 T3: "cast Boltwave + Hired Claw; attack: Fleeting Effigy" on 2
    lands. Effigy had gone back to hand at our previous end step, so the
    attack needed a third mana. A leaver already on the battlefield now and
    ready (cast earlier this turn) attacks as it is.
    """
    from arenamcp.combat_keywords import has_combat_keyword
    from arenamcp.mulligan_policy import _pip_matching, hand_card

    plain = _plain(attack)
    if not plain or _NO_ATTACK.match(plain) or _ALL_ATTACK.search(plain):
        return attack
    named = _explicit_attackers(attack, creatures) or _named_creatures(attack, creatures)
    cast_here = {_plain(c[3].get("name")) for c in chosen if not c[0].startswith("landcycle ")}
    out = []
    for name in named:
        card = leavers.get(name)
        if card is None or _plain(name) in cast_here or name in ready:
            continue
        info = hand_card(card)
        spent = sum(c[1] for c in chosen)
        fits = spent + info.mana_value <= len(sources) and _pip_matching(
            tuple(p for c in chosen for p in c[2]) + info.pips, sources
        )
        if fits and has_combat_keyword(card, "haste"):
            chosen.append((str(card["name"]), info.mana_value, info.pips, card))
            issues.append(f"{label}: casts {name} to attack with it (it returns to our hand at our end step)")
            continue
        out.append(name)
        why = (
            f"recasting it needs {info.mana_value} more mana ({spent} of {len(sources)} already planned)"
            if not fits
            else "it can't attack the turn it is recast"
        )
        issues.append(f"{label}: {name} can't attack: it returns to our hand at our end step and {why}")
    if not out:
        return attack
    return ", ".join(name for name in named if name not in out)


def _strip_unmet_modified_plan_attacks(plan: GamePlan, state: dict, issues: list[str]) -> None:
    """Strip planned attacks with unmodified creatures whose evasion condition is unmet and fatal."""
    from arenamcp.combat_keywords import unmet_modified_flag
    from arenamcp.combat_strategy import losing_attackers

    battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
    local = _local_seat(state)
    unmet_creatures: dict[str, tuple[int, str]] = {}
    for card in battlefield:
        if (card.get("controller_seat_id") or card.get("owner_seat_id")) != local:
            continue
        if not _is_creature_card(card) or not card.get("name") or card.get("instance_id") is None:
            continue
        flag = unmet_modified_flag(card, battlefield=battlefield)
        if flag:
            unmet_creatures[str(card["name"])] = (int(card["instance_id"]), flag)
    if not unmet_creatures:
        return

    plan_text = " ".join([*(plan.win_conditions or []), plan.path or "", plan.role_reason or ""]).strip()
    losing_by_name: dict[str, str] = {}
    for name, (inst_id, _flag) in unmet_creatures.items():
        losing = losing_attackers(state, [inst_id], strategy_text=plan_text)
        if inst_id in losing:
            losing_by_name[name] = losing[inst_id]
    if not losing_by_name:
        return

    creatures = _our_creature_names(state)
    for step in plan.turn_plan:
        if step.get("cast"):
            break
        attack = str(step.get("attack") or "").strip()
        plain = _plain(attack)
        if not plain or _NO_ATTACK.match(plain):
            continue
        named = list(creatures) if _ALL_ATTACK.search(plain) else _named_creatures(attack, creatures)
        dropped = [name for name in named if name in losing_by_name]
        if not dropped:
            continue
        kept = [name for name in named if name not in losing_by_name]
        step["attack"] = ", ".join(kept)
        for name in dropped:
            issues.append(f"{step.get('label')}: held back {name} ({losing_by_name[name]})")


# --- keyword and blocking claims ---------------------------------------------------
#
# 2026-10-19 match a74bbc90: the T8 plan said "attack: Slickshot Show-Off
# (flying; their only blocker Moseo has shadow and cannot block", the T10 one
# "Slickshot Show-Off (flying, unblockable - only flyer Moseo has shadow)".
# Moseo, Vein's New Dean has flying and no shadow, and blocks Slickshot. Nothing
# checked the claim: every decision prompt carried it and the next reform
# repeated it. A claim about a creature on the battlefield (or in our hand) is
# now checked against its keywords and blocking rules and, when false, rewritten
# in place: "Moseo has no shadow [checked] and CAN block [checked]".

_CLAIM_KEYWORDS = (
    "flying", "reach", "menace", "trample", "deathtouch", "lifelink", "first strike", "double strike",
    "vigilance", "haste", "hexproof", "indestructible", "defender", "shadow", "fear", "intimidate",
    "skulk", "horsemanship",
)  # fmt: skip
_CLAIM_KW = "|".join(re.escape(k) for k in sorted(_CLAIM_KEYWORDS, key=len, reverse=True))
# "Moseo has shadow", "Moseo (2/1) still has no flying": the verb right after the name.
_HAS_CLAIM = re.compile(
    r"^\s*(?:\([^()]*\)\s*)?,?\s*(?:still |now |also |already |only )?(?:has|have|gains?|gained)\s+"
    rf"(?P<neg>no\s+)?(?P<kw>{_CLAIM_KW})\b"
)
# "Slickshot Show-Off (flying, unblockable": a keyword list right after the name.
_PAREN_LIST = re.compile(r"^\s*\((?P<items>[^;()|]*)")
_CANT_BLOCK_CLAIM = re.compile(r"\b(?:can't|cannot|can not|won't|unable to)\s+block\b")
_UNBLOCKABLE_CLAIM = re.compile(r"\b(?:unblockable|can't be blocked|cannot be blocked|can not be blocked)\b")
# A blocking claim under a condition ("once tapped", "if we kill it") or credited to an
# effect ("unblockable under Tetsuko", "use Passage to make X unblockable") is not a
# board fact this check can see. (Summoning sickness is not a condition: a creature that
# just arrived still blocks.) In 2,611 logged plans, every other "unblockable" was such a
# grant; only the flying claims are checked.
_CLAIM_CONDITION = re.compile(
    r"\b(?:if|unless|once|after|when|whenever|until|while|tapped|taps?|dies|dead|killed|kills?|removed?"
    r"|bounced?|exiled?|verified|probably|likely|maybe|might|this turn|via|under|with|using|through"
    r"|thanks|because|from|by|pumped?|equipped|enchanted)\b"
)
_CLAIM_CAUSE = re.compile(
    r"\b(?:make|makes|making|made|render|renders|let|lets|give|gives|turn|turns)\b[^;.|]*$"
)
# "Moseo attacks and we cannot block": the claim is about someone else ("it" is Moseo).
_OTHER_SUBJECT = re.compile(r"\b(?:we|you|i|our|they|their|he|she|us|them|which|that|who)\b")
_CLAIM_WINDOW = 60
_CLAIM_NAME_STOPWORDS = _NAME_STOPWORDS | {"show", "off", "new", "old", "big", "little", "lord", "lady"}


def _claim_keys(cards: list[dict]) -> list[tuple[str, str]]:
    """(lower-case text key, creature name): full names, the part before a comma, unique words."""
    names = list(dict.fromkeys(str(c.get("name")) for c in cards if c.get("name")))
    words = Counter(word for name in names for word in set(_plain(name).split()))
    keys: list[tuple[str, str]] = []
    for name in names:
        lowered = name.lower().replace("’", "'")
        keys.append((lowered, name))
        short = lowered.split(",")[0].strip()
        if len(short) >= 4 and short != lowered:
            keys.append((short, name))
        for word in _plain(name).split():
            if len(word) >= 4 and words[word] == 1 and word not in _CLAIM_NAME_STOPWORDS:
                keys.append((word, name))
    return keys


def _name_spans(text: str, keys: list[tuple[str, str]]) -> list[tuple[int, int, str]]:
    """Non-overlapping (start, end, creature name) occurrences in ``text``, longest key first."""
    found: list[tuple[int, int, str]] = []
    for key, name in sorted(keys, key=lambda item: -len(item[0])):
        for match in re.finditer(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", text):
            if not any(match.start() < end and start < match.end() for start, end, _ in found):
                found.append((match.start(), match.end(), name))
    return sorted(found)


def _keyword_truth(cards: list[dict], keyword: str, battlefield: list[dict]) -> bool | None:
    """Whether a creature with this name has ``keyword`` (None: its rules are unknown, or a
    permanent on the battlefield may grant it)."""
    from arenamcp.combat_keywords import (
        _KEYWORDS,
        ability_removed,
        has_combat_keyword,
        printed_abilities_suppressed,
    )
    from arenamcp.combat_strategy import _rules_text

    kw_lower = keyword.lower()
    known = False
    for card in cards:
        if card.get("is_phased_out"):
            return None  # phased-out permanents are treated as absent; abstain from rewriting claims
        listed = [str(k).lower() for k in card.get("keywords") or ()]
        suppressed = ability_removed(card, kw_lower)
        granted = str(card.get("granted_abilities") or "").lower()
        if card.get("face_down"):
            known = True
            if kw_lower in listed or (not suppressed and kw_lower in granted):
                return True
            continue
        known = known or bool(card.get("oracle_text") or listed or suppressed)
        if kw_lower in _KEYWORDS:
            if has_combat_keyword(card, kw_lower):
                return True
        else:
            if kw_lower in listed:
                return True
            if not suppressed and re.search(rf"(?m)^\s*{re.escape(kw_lower)}\b", _rules_text(card)):
                return True
        if not suppressed and kw_lower in granted:
            return True
    if not known:
        return None
    grant = re.compile(rf"\b(?:have|has|gains?)\b[^.\n]*\b{re.escape(kw_lower)}\b")
    if any(
        not printed_abilities_suppressed(source)
        and not source.get("face_down")
        and not source.get("is_phased_out")
        and grant.search(_rules_text(source))
        for source in battlefield
    ):
        return None  # "creatures you control have flying", an Aura: the snapshot may not show it
    return False


def _block_restricted(blocker: dict, battlefield: list[dict]) -> bool | None:
    """True when ``blocker`` can't block (phased out, its own text or an attached Aura), None when another
    permanent may stop it ("creatures can't block this turn"), else False."""
    from arenamcp.combat_keywords import printed_abilities_suppressed
    from arenamcp.combat_strategy import _CANT_BLOCK, _rules_text

    if blocker.get("is_phased_out"):
        return True
    if (
        not printed_abilities_suppressed(blocker)
        and not blocker.get("face_down")
        and _CANT_BLOCK.search(_rules_text(blocker))
    ):
        return True
    identity = blocker.get("instance_id")
    for source in battlefield:
        if (
            source is blocker
            or source.get("is_phased_out")
            or source.get("face_down")
            or printed_abilities_suppressed(source)
        ):
            continue
        text = _rules_text(source)
        attached = source.get("attached_to_id") or source.get("parent_instance_id")
        if identity is not None and attached == identity and _CANT_BLOCK.search(text):
            return True
        if re.search(r"\b(?:creatures|(?:target|each|that) creature)\b[^.\n]*\bcan't block\b", text):
            return None  # not "this creature can't block": another creature's own text
    return False


def _positive_blocker_corrections(
    text: str, ours: list[dict], theirs: list[dict], battlefield: list[dict]
) -> tuple[str, list[str]]:
    """#138: a named ground creature is not the blocker removed for a named flier.

    Check the explicit blocker/attacker relationship, not every occurrence of
    "blocker" or "attacks freely". Removal can legitimately open an attack;
    this checks the alleged blocker's abilities before removal. Missing rules,
    possible grants, mixed same-name abilities and conditional claims abstain.
    """
    keys = _claim_keys([*ours, *theirs])
    kept, notes = [], []
    for sentence in re.split(r"(?<=[.!?;])\s+", text):
        lowered = sentence.lower().replace("’", "'")
        if re.search(r"\b(?:if|unless|once|after|when|would|could|might|not|never|cannot|can't)\b", lowered):
            kept.append(sentence)
            continue
        spans = _name_spans(lowered, keys)
        facts = []
        for index, (start, end, name) in enumerate(spans[:-1]):
            target_start, target_end, target_name = spans[index + 1]
            blockers = [c for c in theirs if c.get("name") == name]
            attackers = [c for c in ours if c.get("name") == target_name]
            if not blockers or not attackers:
                continue
            between = lowered[end:target_start]
            # "Pyromancer blocker so Slickshot attacks...", "Pyromancer is a
            # blocker for Slickshot", or "blocker (Scapegoat) so ... Slickshot".
            removal_pump = re.match(
                r"^\s*:\s*it removes (?:(?:a|the|their|only|future)\s+)*blocker,\s*grows\s*$", between
            ) and re.search(r"\bunblocked\b[^.!?]*\battack\b", lowered[target_end:])
            named_blocker = (
                removal_pump
                or re.match(r"^\s*(?:is\s+)?(?:(?:a|the|their|only|future)\s+)*blocker\b", between)
                or re.search(r"\bblocker\s*\($", lowered[:start])
            )
            attack_link = (
                removal_pump
                or re.search(r"\b(?:for|against)\s*$", between)
                or (re.search(r"\bso\b", between) and re.match(r"\s+attacks?\b", lowered[target_end:]))
            )
            if not named_blocker or not attack_link:
                continue
            if any(c.get("face_down") or c.get("is_phased_out") for c in [*blockers, *attackers]):
                continue
            if (
                all(_keyword_truth([a], "flying", battlefield) is True for a in attackers)
                and all(_keyword_truth([b], "flying", battlefield) is False for b in blockers)
                and all(_keyword_truth([b], "reach", battlefield) is False for b in blockers)
            ):
                facts.append(f"{name} cannot block {target_name}: {name} has no flying or reach")
        if facts:
            notes.extend(facts)
            kept.append("Rules correction: " + "; ".join(dict.fromkeys(facts)) + ".")
        else:
            kept.append(sentence)
    return (" ".join(kept) if notes else text), list(dict.fromkeys(notes))


def _claim_corrections(
    text: str,
    *,
    ours: list[dict],
    theirs: list[dict],
    hand: list[dict],
    battlefield: list[dict],
    our_turn: bool,
) -> tuple[str, list[str]]:
    """``text`` with its false creature claims rewritten, and what was corrected."""
    from arenamcp.claim_language import conditional_claim
    from arenamcp.combat_keywords import annotate_cant_be_blocked, has_combat_keyword
    from arenamcp.combat_solver import _can_block

    text, positive_notes = _positive_blocker_corrections(text, ours, theirs, battlefield)
    lowered = text.lower().replace("’", "'")
    creatures = [*ours, *theirs, *hand]
    spans = _name_spans(lowered, _claim_keys(creatures)) if len(lowered) == len(text) else []
    if not spans:
        return text, positive_notes
    by_name: dict[str, list[dict]] = {}
    for card in creatures:
        by_name.setdefault(str(card.get("name")), []).append(card)
    our_names = {str(c.get("name")) for c in [*ours, *hand]}
    their_names = {str(c.get("name")) for c in theirs}
    marked = [dict(card) for card in battlefield]
    annotate_cant_be_blocked(marked)
    unblockable = {str(c.get("name")) for c in marked if c.get("cant_be_blocked")}
    attackers = [name for _start, _end, name in spans if name in our_names]
    edits: list[tuple[int, int, str]] = []
    notes: list[str] = list(positive_notes)
    for index, (start, end, name) in enumerate(spans):
        stop = spans[index + 1][0] if index + 1 < len(spans) else len(lowered)
        window = lowered[end : min(stop, end + _CLAIM_WINDOW)]
        window = re.split(r"[;.|\n]", window)[0]
        caused = bool(_CLAIM_CAUSE.search(lowered[max(0, start - 30) : start]))
        cards = by_name.get(name, [])
        # keywords: "has (no) X", or the first items of a "(flying, haste" list
        claims: list[tuple[int, int, str, bool]] = []
        has = _HAS_CLAIM.search(window)
        if has:
            claims.append((has.start("kw") - (len(has.group("neg")) if has.group("neg") else 0),
                           has.end("kw"), has.group("kw"), not has.group("neg")))  # fmt: skip
        listing = _PAREN_LIST.match(window)
        if listing:
            offset = listing.start("items")
            for item in re.finditer(r"[^,]+", listing.group("items")):
                word = item.group(0).strip()
                if word not in _CLAIM_KEYWORDS:
                    break
                begin = offset + item.start() + item.group(0).index(word)
                claims.append((begin, begin + len(word), word, True))
        for begin, finish, keyword, positive in claims:
            qualifier_end = end + finish
            if listing and listing.start("items") <= begin < listing.end("items"):
                qualifier_end = end + listing.end()
                if lowered[qualifier_end : qualifier_end + 1] == ")":
                    qualifier_end += 1
            if conditional_claim(lowered, start, qualifier_end):
                continue
            truth = _keyword_truth(cards, keyword, battlefield)
            if truth is None or truth == positive:
                continue
            fact = f"has no {keyword}" if positive else f"HAS {keyword}"
            have = [kw for kw in _CLAIM_KEYWORDS if _keyword_truth(cards, kw, []) and kw != keyword]
            notes.append(f"{name} {fact}" + (f" (it has {', '.join(have)})" if have else ""))
            edits.append((end + begin, end + finish, f"{'no ' if positive else ''}{keyword} [checked]"))
        conditional = caused or bool(_CLAIM_CONDITION.search(window))
        cant = _CANT_BLOCK_CLAIM.search(window)
        if cant and _OTHER_SUBJECT.search(window[: cant.start()]):
            cant = None
        if cant and not conditional and name in their_names:
            blockers = [c for c in theirs if str(c.get("name")) == name]
            restricted = [_block_restricted(c, battlefield) for c in blockers]
            hitters = [c for c in [*ours, *hand] if str(c.get("name")) in attackers and _is_creature_card(c)]
            if (
                blockers
                and hitters
                and not any(c.get("is_tapped") for c in blockers)
                and all(flag is False for flag in restricted)
                and not any(has_combat_keyword(c, "menace") for c in hitters)
            ):
                blocked = sorted({str(a.get("name")) for a in hitters for b in blockers if _can_block(a, b)})
                if blocked:
                    notes.append(f"{name} can block {', '.join(blocked)}")
                    edits.append((end + cant.start(), end + cant.end(), "CAN block [checked]"))
        free = _UNBLOCKABLE_CLAIM.search(window)
        if free and _OTHER_SUBJECT.search(window[: free.start()]):
            free = None
        if free and not conditional and name in our_names and name not in unblockable:
            attacker = next((c for c in [*ours, *hand] if str(c.get("name")) == name), None)
            eligible = [
                b
                for b in theirs
                if not (our_turn and b.get("is_tapped")) and _block_restricted(b, battlefield) is False
            ]
            known = all(_block_restricted(b, battlefield) is not None for b in theirs)
            flying = attacker is not None and has_combat_keyword(attacker, "flying")
            can = [b for b in eligible if flying and _can_block(attacker, b)]
            needed = 2 if attacker is not None and has_combat_keyword(attacker, "menace") else 1
            if known and flying and len(can) >= needed:
                names = ", ".join(dict.fromkeys(str(b.get("name")) for b in can))
                notes.append(f"{name} can be blocked by {names}")
                edits.append((end + free.start(), end + free.end(), f"can be blocked by {names} [checked]"))
    for begin, finish, replacement in sorted(edits, reverse=True):
        text = text[:begin] + replacement + text[finish:]
    return text, notes


def _check_keyword_claims(plan: GamePlan, assessment: Any, state: dict, issues: list[str]) -> None:
    """Rewrite false keyword / blocking claims in the plan's text (see the comment above)."""
    try:
        local = _local_seat(state)
        battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
        on_board = [c for c in battlefield if _is_creature_card(c) and c.get("name")]
        ours = [c for c in on_board if (c.get("controller_seat_id") or c.get("owner_seat_id")) == local]
        theirs = [c for c in on_board if (c.get("controller_seat_id") or c.get("owner_seat_id")) != local]
        hand = [c for c in _castable_cards(state) if _is_creature_card(c) and c.get("name")]
        context = {
            "ours": ours,
            "theirs": theirs,
            "hand": hand,
            "battlefield": battlefield,
            "our_turn": bool(getattr(assessment, "our_turn", False)),
        }

        def fixed(value: str, where: str) -> str:
            if not value:
                return value
            text, notes = _claim_corrections(value, **context)
            issues.extend(f"{where}: plan claim corrected: {note}" for note in notes)
            return text

        for attr in ("path", "threat", "develop_next", "role_reason"):
            setattr(plan, attr, fixed(getattr(plan, attr), attr))
        for attr in (
            "win_conditions",
            "switch_if",
            "assumptions",
            "resource_priorities",
            "active_mechanisms",
        ):
            setattr(plan, attr, [fixed(item, attr) for item in getattr(plan, attr)])
        for step in plan.turn_plan:
            for key in ("attack", "hold"):
                step[key] = fixed(str(step.get(key) or ""), str(step.get("label") or "T"))
    except Exception as error:  # a claim check must never cost the plan
        logger.debug("plan claim check failed: %s", error, exc_info=True)


# --- kill claims -------------------------------------------------------------------
#
# 2026-10-19 match 115944ce (11:14:41): the T8 plan's path said "T8 Iroh's kills
# Trostani" — Iroh's Demonstration deals 4 to one creature and Trostani, Three
# Whispers was a 7/7. Every decision prompt carried the claim; Iroh's was cast at
# Trostani again and again, and at 11:15:07 the model read "dies_to_damage 7"
# and still followed the plan ("the plan confirms 4 damage removes the only
# clock"). A claim that our named burn kills a named opposing creature is now
# checked against the damage that burn can deal it — together with the other
# burn the same plan step casts, so a combined kill (Shock + Iroh's) stands —
# and the damage that kills it now; a false one is annotated in place.

_KILL_VERB = re.compile(r"\bkill(?:s|ing)?\b")
# Combat or earlier damage may add to the burn: such a claim is not judged.
_KILL_UNJUDGED = re.compile(
    r"\b(?:attack\w*|block\w*|combat|trades?|trading|fights?|deathtouch|first strike|double strike|swing\w*"
    r"|marked|damaged|wounded|already|prior|again|second|third|twice|ping\w*|if drawn|drawn)\b"
)
_KILL_NEGATED = re.compile(r"(?:\bnot|n't|\bnever|\bno longer|\bfails? to|\bunable to)\s+(?:\w+\s+){0,2}$")
# The object of the kill verb: the creature named next ("kills the tapped Trostani").
_KILL_OBJECT_GAP = re.compile(
    r"^\s*(?:off\s+)?(?:(?:the|their|its|a|an|tapped|untapped|big|anthemed|only)\s+)*$"
)
_KICKED_DAMAGE = re.compile(r"\b(?:this spell|it) was kicked\b[^.\n]*\bdeals (\d+) damage\b")
# Name words that are ordinary plan words ("kills three 1/1s" is not Trostani, Three Whispers).
_KILL_KEY_STOPWORDS = frozenset(
    {"one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "them", "they", "their"}
)
_TURN_LABEL = re.compile(r"\bT(?:\+(?P<plus>\d)|(?P<abs>\d+))?\b")


def _claim_burn(card: dict, body: dict) -> int | None:
    """Damage (or toughness loss) ``card``'s cast text can deal ``body``; None when not plain burn.

    Kicked damage counts (the larger reach never calls a kill false); ward is
    ignored (it can be paid). X damage, destroy, fight and bounce are not
    judged.
    """
    from arenamcp.board_assessment import _cast_text, burn_damage, removal_reach

    type_line = str(card.get("type_line") or "").lower()
    if "instant" not in type_line and "sorcery" not in type_line:
        return None
    reach = removal_reach(card)
    text = _cast_text(card)
    if reach is None or reach[0] not in ("damage", "shrink") or re.search(r"\bx damage\b|[-−–]x/", text):
        return None
    if reach[0] == "shrink":
        return int(reach[1] or 0)
    damage = burn_damage(card, body, ward_mana=99)
    kicked = _KICKED_DAMAGE.search(text)
    if damage and kicked:
        damage = max(damage, int(kicked.group(1)))
    return damage


def _kill_corrections(
    text: str,
    *,
    spells: list[dict],
    ours: list[dict],
    theirs: list[dict],
    step_casts: Callable[[str], list[str]],
) -> tuple[str, list[str]]:
    """``text`` with its false "<burn> kills <their creature>" claims annotated, and what was found."""
    from arenamcp.play_safety import lethal_damage

    lowered = text.lower().replace("’", "'")
    if len(lowered) != len(text) or not _KILL_VERB.search(lowered):
        return text, []
    cards = [*spells, *ours, *theirs]
    keys = [(key, name) for key, name in _claim_keys(cards) if key not in _KILL_KEY_STOPWORDS]
    spans = _name_spans(lowered, keys)
    if not spans:
        return text, []
    spell_names = {str(c.get("name")) for c in spells}
    our_names = {str(c.get("name")) for c in ours} - spell_names
    their_names = {str(c.get("name")) for c in theirs} - spell_names - our_names
    copies = Counter(str(c.get("name")) for c in spells)
    by_name = {str(c.get("name")): c for c in spells}
    edits: list[tuple[int, str]] = []
    notes: list[str] = []
    bounds = [0, *[m.end() for m in re.finditer(r"[;.|\n]", lowered)], len(lowered) + 1]
    for begin, finish in zip(bounds, bounds[1:], strict=False):
        clause = lowered[begin:finish]
        named = [(s - begin, e - begin, n) for s, e, n in spans if begin <= s and e <= finish]
        if _KILL_UNJUDGED.search(clause) or any(n in our_names for _s, _e, n in named):
            continue
        for verb in _KILL_VERB.finditer(clause):
            if _KILL_NEGATED.search(clause[: verb.start()]):
                continue
            target = next(
                (
                    (s, e, n)
                    for s, e, n in named
                    if s >= verb.end() and _KILL_OBJECT_GAP.match(clause[verb.end() : s])
                ),
                None,
            )
            used = Counter(n for _s, _e, n in named if n in spell_names)
            if target is None or target[2] not in their_names or not used:
                continue
            # Copies of one name: the easiest to kill decides.
            known = [
                (dies, body)
                for body in theirs
                if str(body.get("name")) == target[2] and (dies := lethal_damage(body)) is not None
            ]
            if not known:
                continue
            dies_to, body = min(known, key=lambda item: item[0])
            toughness = body.get("modified_toughness")
            toughness = toughness if type(toughness) is int else body.get("toughness")
            # Other burn the plan step casts counts toward a combined kill.
            # The turn named last before the verb ("T7 Shock face -> T8 Iroh's kills ...").
            labels = list(_TURN_LABEL.finditer(text[begin : begin + verb.start()]))
            label = labels[-1].group(0) if labels else ""
            cast = Counter(name for name in step_casts(label) if name in spell_names)
            for name, count in cast.items():
                used[name] = max(used[name], count)
            pieces = {}
            for name, count in used.items():
                damage = _claim_burn(by_name[name], {**body, "toughness": toughness})
                if damage is None:
                    pieces = None
                    break
                pieces[name] = damage * min(count, copies[name])
            if pieces is None or sum(pieces.values()) >= dies_to:
                continue
            total = sum(pieces.values())
            if len(pieces) == 1:
                burn = f"{next(iter(pieces))} deals {total}"
            else:
                burn = " + ".join(f"{name} {damage}" for name, damage in pieces.items()) + f" deal {total}"
            fact = f"{burn}; {target[2]} dies to {dies_to}"
            notes.append(f"no kill: {fact}")
            edits.append((begin + target[1], f" [checked: NOT a kill — {fact}]"))
            break
    for at, insert in sorted(edits, reverse=True):
        text = text[:at] + insert + text[at:]
    return text, notes


# --- claims in a decision's reasoning (ledger #84) -------------------------------------
#
# 2026-10-19: the per-decision reasoning states abilities the cards don't have.
# 11:23:15 / 11:23:50 (match b2a6f83a): "Casting Giant Cindermaw gives haste trample
# pressure", "two hasty trampling attackers" (Cindermaw has no haste). 11:40:47 (match
# a358cce5 T9): "Casting Fleeting Effigy ... grows Slickshot via the noncreature-spell
# trigger" (Effigy is a creature spell). a358cce5 T11: a Hired Claw ping expected from a
# summoning-sick Claw. The plan's keyword check (#23) now also reads decision
# reasoning, with three more claims: "hasty X" / "X gives haste", a noncreature-spell
# or prowess trigger from casting a creature, and a summoning-sick creature attacking,
# pinging or tapping this turn.

_NONCREATURE_TRIGGER = re.compile(r"\bnon-?creature[- ]spell\b|\bprowess\b|\bspell trigger\b")
# The cast doing it (ledger #108): "grows Slickshot via the noncreature-spell trigger" is a
# claim; "the hasty attacker with Prowess/Valiant upside" or "a hasty prowess engine" names
# the card's own ability. A verb describing every later spell ("grows with each burn spell")
# is that ability too.
_CAST_TRIGGER_VERB = re.compile(r"\b(?:trigger(?:s|ed|ing)?|grow(?:s|ing|n)?|pump(?:s|ed|ing)?)\b")
_EVERY_SPELL = re.compile(r"\b(?:each|every|whenever|later|future)\b")
_ATTACK_CLAIM = re.compile(
    r"\b(?:attack(?:s|ing)?|swing(?:s|ing)?|ping(?:s|ing)?|tap(?:s|ping)? (?:it|~)"
    r"|attack trigger)\b"
)
# Not this turn, or not a claim: "next turn", "later", "can't attack", "T13".
_NOT_NOW = re.compile(
    r"\b(?:next|later|future|following|eventually|can't|cannot|won't|not|no|until|after this turn)\b"
    r"|\blacks? haste\b|\bt\d+\b|\bturn \d+\b"
)
_CLAUSE_END = re.compile(r"[;.|\n]|\bthen\b|\bwhile\b|\band then\b")
# The card's own ability described, not a this-turn claim (ledger #117, 2026-10-19 12:52:10:
# "the free-value Hired Claw — its attack ping chips for 1" on a Claw cast that turn; also
# "develops a recurring ping attacker", "starts its ping/pump engine"). The window after a
# card's name starts right after it, so "Hired Claw's ping" leads with "'s".
_POSSESSIVE_LEAD = re.compile(r"(?:\bits|^'s)\s+(?:[a-z/+-]+\s+)?$")
_GENERIC_LEAD = re.compile(r"\b(?:recurring|repeatable|repeated|ongoing|future|steady)\s+(?:[a-z/+-]+\s+)?$")
_GENERIC_TAIL = re.compile(r"[a-z/+-]*\s*(?:engine|attacker|threat|source)\b")
_THIS_TURN = re.compile(r"\bthis (?:turn|combat)\b|\bimmediately\b|\bright (?:now|away)\b")


def _describes_card(window: str, claim: re.Match) -> bool:
    """The claim word only describes the card ("its attack ping", "a recurring ping attacker")."""
    lead, tail = window[: claim.start()], window[claim.end() :]
    return bool(_POSSESSIVE_LEAD.search(lead) or _GENERIC_LEAD.search(lead) or _GENERIC_TAIL.match(tail))


def _summoning_sick(card: dict, turn: int, global_haste: bool) -> bool:
    from arenamcp.combat_keywords import has_combat_keyword

    entered = card.get("turn_entered_battlefield")
    return (
        _is_creature_card(card)
        and isinstance(entered, int)
        and entered >= turn > 0
        and not global_haste
        and not has_combat_keyword(card, "haste")
    )


def decision_claim_notes(text: str, state: dict | None, *, cast_ids: Any = ()) -> list[str]:
    """False claims about our and their cards in a decision's reasoning, as short facts.

    ``cast_ids``: instance ids of the cards the chosen option casts (a creature
    cast now is summoning sick, and its cast triggers no noncreature-spell
    ability). Each fact is a board fact, e.g. "Giant Cindermaw has no haste".
    [] when nothing is contradicted or the board is unknown; never raises.
    """
    try:
        return _decision_claim_notes(str(text or ""), state, set(cast_ids or ()))
    except Exception as error:  # a claim check must never cost the decision
        logger.debug("decision claim check failed: %s", error, exc_info=True)
        return []


def _decision_claim_notes(text: str, state: dict | None, cast_ids: set) -> list[str]:
    if not text or not isinstance(state, dict):
        return []
    local = _local_seat(state)
    if local is None:
        return []
    battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
    on_board = [c for c in battlefield if _is_creature_card(c) and c.get("name")]
    ours = [c for c in on_board if (c.get("controller_seat_id") or c.get("owner_seat_id")) == local]
    theirs = [c for c in on_board if (c.get("controller_seat_id") or c.get("owner_seat_id")) != local]
    hand = [c for c in _castable_cards(state) if c.get("name")]
    turn_info = state.get("turn") or {}
    turn = _round(turn_info.get("turn_number"))
    our_turn = turn_info.get("active_player") == local
    from arenamcp.plan_phase import phase_claim_notes
    from arenamcp.session_facts import claim_notes

    notes: list[str] = claim_notes(text, state) + phase_claim_notes(text, state)

    # Keyword and blocking claims, as in the plan (#23).
    _corrected, found = _claim_corrections(
        text,
        ours=ours,
        theirs=theirs,
        hand=[c for c in hand if _is_creature_card(c)],
        battlefield=battlefield,
        our_turn=our_turn,
    )
    notes.extend(found)

    lowered = text.lower().replace("’", "'")
    if len(lowered) != len(text):
        return notes
    from arenamcp.equipment_opportunities import planned_haste_names

    creatures = [*ours, *theirs, *[c for c in hand if _is_creature_card(c)]]
    spans = _name_spans(lowered, _claim_keys([*creatures, *hand]))
    by_name: dict[str, list[dict]] = {}
    for card in [*creatures, *hand]:
        by_name.setdefault(str(card.get("name")), []).append(card)

    def window(index: int) -> str:
        """From after this name to the next name or the end of its clause."""
        end = spans[index][1]
        stop = spans[index + 1][0] if index + 1 < len(spans) else len(lowered)
        part = lowered[end:stop]
        cut = _CLAUSE_END.search(part)
        return part[: cut.start()] if cut else part

    # "hasty X", "X gives haste": X a creature without haste (no grant on the board).
    for index, (start, _end, name) in enumerate(spans):
        cards = [c for c in by_name.get(name, []) if _is_creature_card(c)]
        if not cards:
            continue
        before = lowered[max(0, start - 12) : start]
        # Close by and in the same phrase: "gives haste", "two hasty trampling attackers".
        near = window(index)[:30].split(",")[0]
        # Require a property/deployment predicate, not any nearby mention:
        # "Claw lacks haste", "Claw digs toward hasty creatures", or a removal
        # target followed by "and pumps it to a hasty flier" are not haste claims.
        claimed = re.search(r"\bhasty(?:-ish)?\s+(?:the\s+)?$", before) or re.match(
            r"^\s*(?:\([^()]*\)\s*)?(?:[,—–-]\s*)?"
            r"(?:is|has|gains?|gives?|adds?|adding|provides?|becomes?)\b"
            r"(?:(?!\b(?:no|not|without|lacks?|loses?|needs?|gives?)\b)[^.;]){0,28}"
            r"\bhast(?:e|y)(?:-ish)?\b",
            near,
        )
        if (
            claimed
            and name not in planned_haste_names(text, state, cast_ids, at=start)
            and _keyword_truth(cards, "haste", battlefield) is False
        ):
            fact = f"{name} has no haste"
            if fact not in notes and not any(n.startswith(f"{name} has no haste") for n in notes):
                notes.append(fact)

    # A creature cast now: no noncreature-spell trigger, and summoning sick.
    cast = [c for c in hand if c.get("instance_id") in cast_ids]
    from arenamcp.cast_notes import unpayable_graveyard_flashback

    for card in cast:
        info = unpayable_graveyard_flashback(state, card)
        if info is None:
            continue
        name = str(card.get("name") or info["card_name"])
        target_names = [t_name.lower() for t_name, _c, _m in info.get("targets") or () if t_name]
        for sentence in re.split(r"[;.\n]", lowered):
            if not ("flashback" in sentence or (target_names and any(t in sentence for t in target_names))):
                continue
            if re.search(
                r"\b(?:no|not|without|can't|cannot|unable to|expires?|wastes?|0 mana|zero mana)\b",
                sentence,
            ):
                continue
            if info["reason"] == "empty_graveyard":
                fact = f"{name}'s flashback trigger has no {info['kind']} card in your graveyard to target"
            else:
                targets_desc = ", ".join(f"{n} ({c})" if c else n for n, c, _cmc in info["targets"][:3])
                fact = (
                    f"{name} grants flashback only until end of turn and leaves {info['mana_after']} mana: "
                    f"{targets_desc} cannot be cast this turn and the flashback does not carry over"
                )
            if fact not in notes:
                notes.append(fact)
    for card in cast:
        name = str(card.get("name"))
        if not _is_creature_card(card):
            continue
        # A single selected creature supplies the subject of an unnamed cast
        # description (#321: "Curve out with the cheapest hasty attacker").
        if (
            len(cast) == 1
            and not spans
            and re.match(
                r"^(?:curve out with|cast|deploy|play)\s+(?:(?:the|a|an)\s+)?"
                r"(?:(?:cheapest|another|second|third)\s+)?hasty(?:-ish)?\s+(?:attacker|creature|body)\b",
                lowered,
            )
            and _keyword_truth([card], "haste", battlefield) is False
        ):
            notes.append(f"{name} has no haste")
        for sentence in re.split(r"[;.\n]", lowered):
            keys = {key for key, owner in _claim_keys([card]) if owner == name}
            if not any(re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", sentence) for key in keys):
                continue
            other_spells = [
                c
                for c in hand
                if not _is_creature_card(c)
                and c.get("instance_id") not in cast_ids
                and _named_creatures(sentence, [str(c.get("name"))])
            ]
            # "burn triggers", "a growing threat", and "prowess growth" are
            # nouns/descriptions. Require an asserted cast effect on an ability
            # or another named creature, rather than an arbitrary nearby verb.
            trigger_targets = [key for key, owner in _claim_keys(creatures) if owner != name]
            target_pattern = "|".join(re.escape(key) for key in trigger_targets)
            cast_trigger = False
            for verb in _CAST_TRIGGER_VERB.finditer(sentence):
                tail = sentence[verb.end() :]
                if _EVERY_SPELL.search(tail[:30]):
                    continue
                if re.match(
                    r"\s+(?:(?:the|its|their|a)\s+)?(?:non-?creature|prowess|spell trigger)\b", tail
                ) or (target_pattern and re.match(rf"\s+(?:{target_pattern})(?![a-z0-9])", tail)):
                    cast_trigger = True
            if _NONCREATURE_TRIGGER.search(sentence) and cast_trigger and not other_spells:
                fact = (
                    f"{name} is a creature spell: casting it triggers no noncreature-spell ability (prowess)"
                )
                if fact not in notes:
                    notes.append(fact)

    # A summoning-sick creature of ours (or one cast now) attacking, pinging or tapping this turn.
    phase = str(turn_info.get("phase") or "")
    step = str(turn_info.get("step") or "")
    before_attacks = our_turn and (
        phase in ("Phase_Beginning", "Phase_Main1", "Beginning", "Main1")
        or (phase in ("Phase_Combat", "Combat") and step in ("", "Step_BeginCombat", "Step_DeclareAttack"))
    )
    if before_attacks:
        global_haste = _our_global_haste(state)
        sick = {str(c.get("name")) for c in ours if _summoning_sick(c, turn, global_haste)} | {
            str(c.get("name"))
            for c in cast
            if _is_creature_card(c)
            and not global_haste
            and _keyword_truth([c], "haste", battlefield) is False
        }
        able = {str(c.get("name")) for c in ours if not _summoning_sick(c, turn, global_haste)}
        for index, (start, _end, name) in enumerate(spans):
            if (
                name not in sick
                or name in able
                or name in planned_haste_names(text, state, cast_ids, at=start)
            ):
                continue
            after = window(index)
            before = lowered[max(0, start - 40) : start]
            before = before[_last_clause_start(before) :]
            # A description counts as a claim when its own clause says this turn.
            this_turn = bool(_THIS_TURN.search(after))
            claim = (
                next(
                    (
                        match
                        for match in _ATTACK_CLAIM.finditer(after)
                        if (this_turn or not _describes_card(after, match))
                        and not (
                            match.group().startswith("tap")
                            and re.match(r"\s+to\s+(?:crew|saddle)\b", after[match.end() :])
                        )
                        # "Kogla's bounce weakens my attack" describes an effect on
                        # another attack, not this creature attacking while sick.
                        and not re.search(r"\b(?:my|our|your|their)(?: own)?\s+$", after[: match.start()])
                    ),
                    None,
                )
                or re.search(r"\battack(?:s|ing)? with\s+(?:the\s+)?$", before)
            )
            if claim and not _NOT_NOW.search(after) and not _NOT_NOW.search(before):
                fact = f"{name} is summoning sick: it can't attack or activate its own {{T}}/{{Q}} abilities this turn"
                if fact not in notes:
                    notes.append(fact)
    return notes


def corrected_decision_reasoning(text: str, state: dict, *, cast_ids: Any = ()) -> str:
    """Remove contradicted sentences instead of repeating them beside a correction.

    Sentence-local checking preserves independent intent (e.g. a chosen target)
    while keeping rejected claims out of narration and subsequent decision memory.
    """
    sentences = re.split(r"(?<=[.!?])\s+", str(text or ""))
    kept, facts = [], []
    for sentence in sentences:
        notes = decision_claim_notes(sentence, state, cast_ids=cast_ids)
        if notes:
            facts.extend(notes)
        else:
            kept.append(sentence)
    if facts:
        kept.append("Rules correction: " + "; ".join(dict.fromkeys(facts)) + ".")
    return " ".join(kept)


def _last_clause_start(text: str) -> int:
    ends = list(_CLAUSE_END.finditer(text))
    return ends[-1].end() if ends else 0


def _check_kill_claims(plan: GamePlan, assessment: Any, state: dict, issues: list[str]) -> None:
    """Annotate false kill claims in the plan's text (see the comment above)."""
    try:
        local = _local_seat(state)
        battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
        on_board = [c for c in battlefield if _is_creature_card(c) and c.get("name")]
        ours = [c for c in on_board if (c.get("controller_seat_id") or c.get("owner_seat_id")) == local]
        theirs = [c for c in on_board if (c.get("controller_seat_id") or c.get("owner_seat_id")) != local]
        castable = [c for c in _castable_cards(state) if c.get("name")]
        spells = [
            c
            for c in castable
            if not _is_creature_card(c) and "land" not in str(c.get("type_line") or "").lower()
        ]
        # Our creatures, in hand too: a clause naming one may count its combat or trigger.
        ours = ours + [c for c in castable if _is_creature_card(c)]
        if not theirs or not spells:
            return
        steps = {str(s.get("label") or ""): s for s in plan.turn_plan}
        by_turn = {f"T{s.get('turn')}": s for s in plan.turn_plan}

        def casts_of(step: dict | None) -> list[str]:
            return _cast_names(step.get("cast")) if step else []

        def fixed(value: str, where: str, step: dict | None = None) -> str:
            if not value:
                return value

            def step_casts(label: str) -> list[str]:
                return casts_of(step if step is not None else by_turn.get(label) or steps.get(label))

            text, notes = _kill_corrections(
                value, spells=spells, ours=ours, theirs=theirs, step_casts=step_casts
            )
            issues.extend(f"{where}: plan claim corrected: {note}" for note in notes)
            return text

        for attr in ("path", "threat", "develop_next", "role_reason"):
            setattr(plan, attr, fixed(getattr(plan, attr), attr))
        for attr in ("win_conditions", "switch_if", "assumptions", "resource_priorities"):
            setattr(plan, attr, [fixed(item, attr) for item in getattr(plan, attr)])
        for step in plan.turn_plan:
            for key in ("attack", "hold"):
                step[key] = fixed(str(step.get(key) or ""), str(step.get("label") or "T"), step)
    except Exception as error:  # a claim check must never cost the plan
        logger.debug("plan kill-claim check failed: %s", error, exc_info=True)


# A plan clause about their turn: blocks, their combat (10a78106 T9: "{2}{R} reserved to
# pump-block/trade Bristly Bill in their combat" with Fleeting Effigy).
_THEIR_TURN_USE = re.compile(
    r"\b(?:block(?:s|ed|ing|ers?)?|pump-block\w*|their (?:turn|combat|attacks?|end step)|through their"
    r"|on defen[cs]e|opponent's turn)\b",
    re.I,
)


def _check_leaver_blocks(plan: GamePlan, state: dict, issues: list[str]) -> None:
    """Plan clauses that use an end-step leaver on their turn (it is back in our hand by then).

    A hold clause doing so is dropped (the mana check then says what to spend
    it on); elsewhere the clause is annotated. Our own attacks are judged in
    :func:`_validate_turns`.
    """
    try:
        leavers = list(_end_step_leavers(state))
        if not leavers:
            return

        def check(value: str, where: str, *, drop: bool) -> str:
            if not value:
                return value
            out, changed = [], False
            for clause in value.split(";"):
                named = _named_creatures(clause, leavers)  # "pumps Effigy" names Fleeting Effigy
                if not named or not _THEIR_TURN_USE.search(clause) or "[checked:" in clause:
                    out.append(clause)
                    continue
                changed = True
                fact = f"{' and '.join(named)} return{'s' if len(named) == 1 else ''} to our hand at our end step"
                issues.append(f"{where}: {'dropped' if drop else 'flagged'} '{clause.strip()}' ({fact})")
                if drop:
                    continue
                out.append(f"{clause.rstrip()} [checked: {fact}; it can't block on their turn]")
            if not changed:
                return value
            if drop:
                note = f"{', '.join(leavers)} can't block on their turn [checked: back in our hand at our end step]"
                out = [c for c in out if c.strip()] + [f" {note}"]
            return ";".join(out).strip()

        for attr in ("path", "threat", "develop_next", "role_reason"):
            setattr(plan, attr, check(getattr(plan, attr), attr, drop=False))
        for attr in (
            "win_conditions",
            "switch_if",
            "assumptions",
            "resource_priorities",
            "active_mechanisms",
        ):
            setattr(plan, attr, [check(item, attr, drop=False) for item in getattr(plan, attr)])
        for step in plan.turn_plan:
            label = str(step.get("label") or "T")
            step["attack"] = check(str(step.get("attack") or ""), label, drop=False)
            step["hold"] = check(str(step.get("hold") or ""), label, drop=True)
    except Exception as error:  # a plan check must never cost the plan
        logger.debug("plan end-step check failed: %s", error, exc_info=True)


# --- mana holds ------------------------------------------------------------------------
#
# 2026-10-19 match 92c09c7a: the T8 step said "hold: {R}{R} spare - no instants
# in hand", T10 "{R}{R} spare - bank toward kicked Burst Lightning if drawn".
# With that hold in its prompt the model twice passed on Hired Claw's {1}{R}
# counter ("banking {1}{R} preserves flexibility for a drawn burn spell",
# 09:33:24 and 09:33:27): 2 mana wasted. Mana empties at the end of each step
# and phase, and nothing in hand could use it. A mana hold now needs an
# instant-speed use (an instant or flash card in hand, cycling, an unrestricted
# activated ability of a permanent that is still there on their turn) that the
# spare mana pays for, or must name what it is for ("{1}{R} for Hired Claw's
# counter"); a hold for a card "if drawn" counts only while that draw is still
# ahead. "Banking" mana never does, unless it is stored (a Treasure).

_MANA_SYMBOL = re.compile(r"\{[^}]*\}")
_MANA_CONTEXT = re.compile(
    r"\bmana\b|\b(?:white|blue|black|red|green|colorless)\s+(?:open|up|untapped)\b", re.I
)
_MANA_HOLD = re.compile(
    r"\b(?:spare|leftover|unused|idle|open|untapped|up|bank|banks|banked|banking|reserved?|floating|float)\b",
    re.I,
)
_MANA_BANK = re.compile(r"\bbank(?:s|ed|ing)?\b|\bsave (?:up )?mana\b|\bcarry (?:it )?over\b", re.I)
# Mana that can be stored across turns (a Treasure, mana counters): "bank" may be real.
_STORED_MANA = re.compile(r"\b(?:treasures?|tokens?|food|counters?|stor(?:e|ed|age))\b", re.I)
_SACRIFICE_FOR_MANA = re.compile(r"\bsacrifice\b[^:\n]*:\s*add\b")
# "no spare mana this turn", "nothing to hold": a statement, not a hold.
_NO_HOLD = re.compile(r"^\s*(?:no|nothing|zero|0)\b", re.I)
_DRAWN_CARD = re.compile(r"\bif drawn\b|\bdrawn\b|\btop-?deck|\bdraw(?:s)? into\b", re.I)
_ABILITY_LINE = re.compile(r"^(?P<cost>[^:\n]*\{[^}]*\}[^:\n]*):\s*(?P<effect>.+)$")
_RESTRICTED_ABILITY = re.compile(r"\bactivate only (?:as a sorcery|during your turn|if)\b")
_SPEND_NOTE = "spend spare mana this turn{sinks}: unused mana empties at the end of each step and phase"


def _mana_abilities(card: dict) -> list[tuple[int, bool]]:
    """(mana cost, worth holding mana for) of each activated non-mana ability with a mana cost."""
    from arenamcp.combat_strategy import _rules_text
    from arenamcp.mulligan_policy import _mana_value

    text = _rules_text(card)
    stays = not _LEAVES_AT_END.search(text)
    found = []
    for line in text.splitlines():
        match = _ABILITY_LINE.match(line.strip())
        if not match:
            continue
        cost, effect = match.group("cost"), match.group("effect")
        symbols = [s for s in _MANA_SYMBOL.findall(cost) if s.strip("{}").strip("o") not in ("t", "q")]
        if (
            not symbols
            or re.search(r"\badd\b", effect)
            or re.search(r"\bfrom your (?:graveyard|hand)\b", cost)
        ):
            continue
        if re.search(r"\b(?:equip|loyalty)\b", cost):
            continue
        found.append((_mana_value(cost), stays and not _RESTRICTED_ABILITY.search(effect)))
    return found


def _check_mana_holds(plan: GamePlan, assessment: Any, state: dict, issues: list[str]) -> None:
    """Replace a step's mana hold that nothing can spend at instant speed (see the comment above)."""
    try:
        from arenamcp.combat_strategy import _rules_text
        from arenamcp.mulligan_policy import _mana_value, hand_card

        local = _local_seat(state)
        hand = [c for c in state.get("hand") or [] if isinstance(c, dict) and c.get("name")]
        hand_names = _card_names(_castable_cards(state))
        permanents = [
            c
            for c in state.get("battlefield") or []
            if isinstance(c, dict) and (c.get("controller_seat_id") or c.get("owner_seat_id")) == local
        ]
        flashback = [
            c
            for c in state.get("graveyard") or []
            if isinstance(c, dict)
            and c.get("owner_seat_id", local) == local
            and _flashback_cost(c)
            and hand_card(c).instant_speed
        ]
        now_turn = _round(getattr(assessment, "turn", 0))
        our_turn = bool(getattr(assessment, "our_turn", False))
        stored = any(_SACRIFICE_FOR_MANA.search(_rules_text(c)) for c in permanents)
        cast_so_far: Counter[str] = Counter()
        for step in plan.turn_plan:
            spent, entered = 0, []
            for entry in step.get("cast") or []:
                text = str(entry)
                cycle = text.lower().startswith("landcycle ")
                card = _named_card(_ANY_NOTE.sub("", text.removeprefix("landcycle ")), hand_names)
                if card is None:
                    continue
                info = hand_card(card)
                spent += (info.landcycling or 0) if cycle else info.mana_value
                cast_so_far[_plain(card.get("name"))] += 1
                if not cycle and not info.instant_speed:
                    entered.append(card)
            hold = str(step.get("hold") or "")
            if not hold:
                continue
            spare = _round(step.get("mana"), 0) - spent
            left = Counter(cast_so_far)
            uses: list[str] = []
            still_in_hand: list[dict] = []
            for card in hand:
                key = _plain(card.get("name"))
                if left[key] > 0:
                    left[key] -= 1
                    continue
                still_in_hand.append(card)
                info = hand_card(card)
                cycling = re.search(
                    r"\b(?:\w*cycling|channel)\b\s*(?:[—\-—]\s*)?((?:\{[^}]*\})+)", _rules_text(card)
                )
                if (info.instant_speed and not info.is_land and info.mana_value <= spare) or (
                    cycling and _mana_value(cycling.group(1)) <= spare
                ):
                    uses.append(str(card.get("name")))
            uses += [str(c.get("name")) for c in flashback if _mana_value(_flashback_cost(c) or "") <= spare]
            sinks: list[str] = []
            for card in [*permanents, *entered]:
                for cost, reactive in _mana_abilities(card):
                    if cost <= spare and str(card.get("name")) not in sinks:
                        sinks.append(str(card.get("name")))
                    if reactive and cost <= spare:
                        uses.append(str(card.get("name")))
            # A clause naming what the mana is for ("reserve {6}{U}{B} for Recursive
            # Recruitment flashback") plans to spend it: kept.
            spendable = [
                str(c.get("name")) for c in [*still_in_hand, *flashback] if not hand_card(c).is_land
            ] + sinks
            draw_ahead = not (our_turn and step.get("turn") == now_turn)
            kept, dropped = [], []
            for clause in [part.strip() for part in hold.split(";") if part.strip()]:
                mana_hold = bool(
                    (_MANA_SYMBOL.search(clause) or _MANA_CONTEXT.search(clause))
                    and _MANA_HOLD.search(clause)
                    and not _NO_HOLD.match(clause)
                )
                waits_for_draw = draw_ahead and bool(_DRAWN_CARD.search(clause))
                names_use = any(_plan_mentions(name, clause.casefold()) for name in spendable)
                banks = bool(_MANA_BANK.search(clause)) and not (stored or _STORED_MANA.search(clause))
                if mana_hold and (banks or not (uses or waits_for_draw or names_use)):
                    dropped.append(clause)
                else:
                    kept.append(clause)
            if not dropped:
                continue
            listed = f" ({', '.join(sinks[:2])})" if sinks else ""
            if spare > 0:
                kept.append(_SPEND_NOTE.format(sinks=listed))
            step["hold"] = "; ".join(kept)
            why = (
                "mana can't be banked"
                if any(_MANA_BANK.search(c) and not (stored or _STORED_MANA.search(c)) for c in dropped)
                else "nothing in hand or on the board uses it at instant speed"
            )
            issues.append(
                f"{step.get('label')}: dropped the mana hold '{'; '.join(dropped)}' ({why}; "
                "unused mana empties at the end of each step and phase)"
            )
    except Exception as error:  # a hold check must never cost the plan
        logger.debug("plan mana-hold check failed: %s", error, exc_info=True)


def _cast_entries(value: Any) -> list[str]:
    """A step's cast list as entries, notes kept ("X (gain 4 life)"), without landcycling."""
    if isinstance(value, str):
        parts = [part.strip() for part in re.split(r",|\+| and ", value) if part.strip()]
    else:
        parts = [str(part).strip() for part in value or [] if str(part).strip()]
    return [part for part in parts if not part.lower().startswith("landcycle ")]


def _cast_names(value: Any) -> list[str]:
    """A step's cast list as card names: split, without notes ("X (gain 4 life)") and landcycling."""
    return [_ANY_NOTE.sub("", part) for part in _cast_entries(value)]


def _named_card(name: str, names: dict[str, dict]) -> dict | None:
    """The card ``name`` names in a ``_card_names`` lookup (full name, or the part before a comma)."""
    return names.get(_plain(name)) or names.get(_plain(str(name).split(",")[0]))


def _cast_parts(entry: str, known: Callable[[str], Any]) -> tuple[str, str, bool]:
    """(card name, trailing note, landcycled) of one plan cast entry.

    "Archive Arbiter (gain 4 life)" (CANDIDATE LINES), "Archive Arbiter
    (choose: gain 4 life)" / "X (on Y)" (the line check) and "landcycle X" all
    name a card: the note is split off when the name without it is ``known``
    (a card in hand or the graveyard) and the full text is not.
    """
    text = str(entry or "").strip()
    cycle = text.lower().startswith("landcycle ")
    if cycle:
        text = text[len("landcycle ") :].strip()
    if known(text):
        return text, "", cycle
    match = _ANY_NOTE.search(text)
    if match is None:
        return text, "", cycle
    return text[: match.start()].strip(), match.group(1).strip(), cycle


def _ready_attacker_names(state: dict, assessment: Any, index: int) -> set[str]:
    """Names of our creatures on the battlefield now that can attack on the plan's turn ``index``.

    At T on our own turn: untapped and not summoning-sick (it entered before
    this turn, or has haste). On a later turn, or at T when T is our next turn,
    every creature of ours that is on the battlefield now, except one that
    leaves at our end step (it is back in hand by then).
    """
    from arenamcp.combat_keywords import has_combat_keyword

    local = _local_seat(state)
    turn = _round(getattr(assessment, "turn", None), -1)
    now = index == 0 and bool(getattr(assessment, "our_turn", False))
    haste_for_all = _our_global_haste(state) if now else False
    names: set[str] = set()
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict) or not card.get("name") or not _is_creature_card(card):
            continue
        if (card.get("controller_seat_id") or card.get("owner_seat_id")) != local:
            continue
        if now:
            entered = _round(card.get("turn_entered_battlefield"), -1)
            sick = entered >= 0 and entered >= turn
            if card.get("is_tapped") or (
                sick and not haste_for_all and not has_combat_keyword(card, "haste")
            ):
                continue
        elif _leaves_at_end(card):
            continue
        names.add(str(card["name"]))
    return names


def _is_hand_land(card: dict) -> bool:
    types = f"{card.get('type_line') or ''} {card.get('card_types') or ''}".lower()
    return "land" in types and "creature" not in types


def _plan_eval_steps(
    steps: list, assessment: Any, state: dict, *, keep_land_turns: bool = False, fill_omissions: bool = False
) -> list[dict]:
    """The plan's turns as ``line_search.evaluate_plan`` reads them.

    Labels T/T+1/T+2, card names as in hand with their notes kept ("Archive
    Arbiter (choose: gain 4 life)", "Shock (on Cadet)": the replay casts that
    mode and target), attackers by full name (tokens in the plan's words, the
    replay names its tokens the same way: "Elemental token"). Fill a truly
    omitted drop once, when pricing the raw plan. An explicitly bad request
    never buys mana. A validated blank must stay blank on subsequent replays.
    Keep every declared turn for budgeting so a greedy blank turn cannot
    consume a land or cast reserved for a later turn. The advisory comparison
    leaves only trailing future turns without casts to the search.
    """
    from arenamcp.board_assessment import _enters_tapped
    from arenamcp.line_search_moves import LABELS

    hand = [c for c in state.get("hand") or [] if isinstance(c, dict) and c.get("name")]
    hand_names = _card_names(_castable_cards(state))
    lands_left = [c for c in hand if _is_hand_land(c)]
    seat = _local_seat(state)
    board = (
        [
            c
            for c in state.get("battlefield") or []
            if (c.get("controller_seat_id") or c.get("owner_seat_id")) == seat
        ]
        if seat is not None and isinstance(state.get("battlefield"), list)
        else None
    )
    creatures = _our_creature_names(state)
    lookahead = list(getattr(assessment, "lookahead", None) or [])
    planned = _indexed_plan_turns(steps)
    out = []
    for index, raw in planned.items():
        # A greedy simulator would spend later cards in an unmentioned gap.
        while len(out) < index:
            out.append({"label": LABELS[len(out)], "land": "", "cast": [], "attack": "none"})
        land = str(raw.get("land") or "").strip()
        can_drop = index > 0 or bool(lookahead and getattr(lookahead[0], "land", ""))
        taken = (
            next((c for c in lands_left if _plain(c["name"]) == _plain(land)), None)
            if land and can_drop
            else None
        )
        # A filler drop never takes a copy a later planned turn names for itself.
        reserved = Counter(_plain(planned[k].get("land")) for k in planned if k > index)
        free = []
        for c in lands_left:
            if reserved[_plain(c["name"])] > 0:
                reserved[_plain(c["name"])] -= 1
            else:
                free.append(c)
        if fill_omissions and not land and free and can_drop:
            preferred = _plain(lookahead[index].land) if index < len(lookahead) else ""
            taken = next((c for c in free if _plain(c["name"]) == preferred), None) or min(
                free, key=lambda c: (_enters_tapped(c, board), lands_left.index(c))
            )
        land = str(taken["name"]) if taken is not None else ""
        if taken is not None:
            lands_left.remove(taken)
        casts = []
        for entry in _cast_entries(raw.get("cast")):
            name, note, _cycle = _cast_parts(entry, lambda n: _named_card(n, hand_names))
            card = _named_card(name, hand_names)
            name = str(card["name"]) if card else name
            casts.append(f"{name} ({note})" if note else name)
        plain = _plain(raw.get("attack"))
        if not plain or _NO_ATTACK.match(plain):
            attack = "none"
        elif _ALL_ATTACK.search(plain):
            attack = "all"
        else:
            raw_attack = str(raw.get("attack"))
            named = _explicit_attackers(raw_attack, creatures) or _named_creatures(raw_attack, creatures)
            if "token" in plain:
                # Tokens the plan's casts make exist only in the replay ("attack with Elemental
                # token, Elemental token" from CANDIDATE LINES): it matches them by name there.
                named.append(str(raw.get("attack")))
            attack = ", ".join(named) or "none"
        if board is not None and taken is not None:
            board.append(taken)
        out.append({"label": LABELS[index], "land": land, "cast": casts, "attack": attack})
    if not keep_land_turns:
        while len(out) > 1 and not out[-1]["cast"]:
            out.pop()
    return out


def _evaluate_plan_line(
    steps: list,
    assessment: Any,
    state: dict,
    *,
    prepared: bool = False,
    apply_sweeps: bool = True,
) -> Any:
    """``line_search.evaluate_plan`` for these steps, or None (no usable search, or it failed)."""
    result = getattr(assessment, "line_search", None)
    if result is None or getattr(result, "truncated", True) or getattr(result, "dead_now", False):
        return None
    try:
        from arenamcp import line_search

        replay = steps if prepared else _plan_eval_steps(steps, assessment, state)
        if apply_sweeps:
            evaluation = line_search.evaluate_plan(result, replay, state)
        else:
            try:
                evaluation = line_search.evaluate_plan(result, replay, state, apply_sweeps=False)
            except TypeError:
                evaluation = line_search.evaluate_plan(result, replay, state)
    except Exception as error:  # the line check is advisory: never break plan validation
        logger.debug("plan line evaluation failed: %s", error, exc_info=True)
        return None
    return evaluation if evaluation.line is not None else None


def _check_plan_line(plan: GamePlan, assessment: Any, state: dict, issues: list[str]) -> None:
    """Compare the validated plan's line with the search's best line (see :func:`validate_plan`)."""
    if not plan.turn_plan:
        return
    evaluation = _evaluate_plan_line(plan.turn_plan, assessment, state)
    result = getattr(assessment, "line_search", None)
    best = getattr(result, "best", None)
    if evaluation is None or best is None:
        return
    try:
        from arenamcp.board_assessment import _leaf_race
        from arenamcp.line_search_moves import ALIVE

        line = evaluation.line
        fast_mana_labels = _fast_mana_step_labels(plan.turn_plan, assessment, state)
        fast_mana_unpayable: list[str] = []
        # Keep concrete payment failures even if the strategic comparison is
        # incomplete. A spell-only budget can falsely promise removal + ward.
        for issue in evaluation.issues:
            if issue in issues:
                continue
            step_label = issue.split(":", 1)[0]
            if (
                step_label in fast_mana_labels
                and " is unpayable with this line's " in issue
                and "ward mana" not in issue
            ):
                fast_mana_unpayable.append(f"{step_label}: same-turn fast mana")
                continue
            issues.append(issue)
        skipped = _unchecked_plan(plan, evaluation, result, state)
        if fast_mana_unpayable:
            extra = "; ".join(dict.fromkeys(fast_mana_unpayable))
            skipped = f"{skipped}; {extra}" if skipped else extra
        if skipped:
            # The replay would undervalue the plan: no verdict either way.
            issues.append(f"line check skipped, the search can't value: {skipped}")
            return
        # The best line's value carries the race term on its leaf; so must the plan's.
        race = _leaf_race(result, line) if line.cls == ALIVE else None
        value = line.v + (race or 0.0)
        if (line.cls, line.timing) < (best.cls, best.timing):
            outcome = f"dies T{line.dead_turn}" if line.outcome == "dead" else line.outcome_text()
            text = f"plan line {outcome}; best line {best.summary()}"
            later: list[str] = []
            if assessment.survival_mode:
                text += _t_step_override(plan, assessment, state, line, best, later)
            issues.append(text)
            issues.extend(later)
        elif (line.cls, line.timing) == (best.cls, best.timing) and best.v - value >= PLAN_LINE_GAP:
            issues.append(
                f"plan line {line.outcome_text()} trails the best line by {best.v - value:.1f} in value: "
                f"{best.summary()}"
            )
    except Exception as error:
        logger.debug("plan line check failed: %s", error, exc_info=True)


def _unchecked_plan(plan: GamePlan, evaluation: Any, result: Any, state: dict) -> str:
    """The planned casts the replay can't value, '; '-joined ('' when the line can be judged).

    The replay (``line_search.evaluate_plan``) casts each noted mode and
    lists the casts whose effect, or noted mode, it does not model
    (``PlanEvaluation.unmodelled``: "T: Elemental Surge (its tokens)",
    "T: Archive Arbiter (choose: destroy …): mode not modelled"): the plan's
    line looks worse than it is. A hand card it could not cast at all (an X
    burn spell) is checked with :func:`unmodelled_effect` too.
    """
    found = [str(entry) for entry in getattr(evaluation, "unmodelled", None) or []]
    hand = _card_names(_castable_cards(state))
    for step in plan.turn_plan:
        for entry in step.get("cast") or []:
            name, _note, cycle = _cast_parts(str(entry), lambda n: _named_card(n, hand))
            card = None if cycle else _named_card(name, hand)
            why = unmodelled_effect(card, result) if card is not None else ""
            text = f"{step.get('label')}: {card.get('name')} ({why})" if why else ""
            if text and not any(item.startswith(text) for item in found):
                found.append(text)
    return "; ".join(found)


def _t_step_override(
    plan: GamePlan, assessment: Any, state: dict, line: Any, best: Any, issues: list[str]
) -> str:
    """The line check's T-step override, as the issue's suffix; it changes the plan only when on.

    It is the line guard at plan time and follows line evaluation
    (shadow by default: the rewritten T step reaches every per-decision
    prompt as 'THIS TURN …', so it waits for the user's review of the shadow
    logs like the guard does). 'off': no override; 'shadow': ' — Line guard
    (shadow): would replace T with …' and the plan is untouched; 'on': the T
    step is replaced. Never when the override would not survive the guards'
    own rules: worse under the +2/+0 trick proxy, or a modal choice of a card
    with a mode the search can't value (the mode guard never applies those).
    """
    from arenamcp.coaching_hooks import get_plan_guard_hook

    hook = get_plan_guard_hook()
    if hook is None:
        return ""
    return hook(plan, assessment, state, line, best, issues, _override_blocker, _replace_t_step)


def _override_blocker(result: Any, line: Any, best: Any, state: dict) -> str:
    """Why the best line's T step must not replace the plan's, or ''."""
    from arenamcp.line_search import proxy_outcome
    from arenamcp.line_search_moves import bullets, classify

    step = best.steps[0] if best.steps else None
    hand = _card_names(_castable_cards(state))
    for name, _mode in getattr(step, "modes", ()) or ():
        card = _named_card(name, hand) or {}
        modes = bullets(str(card.get("oracle_text") or ""))
        if any(classify(str(name), mode)[0] == "other" for mode in modes):
            return f"{name}'s other mode is not modelled"
    trick_best, trick_plan = proxy_outcome(result, best), proxy_outcome(result, line)
    if trick_best is None or trick_plan is None:
        return "no +2/+0 trick replay"
    if (trick_best.cls, trick_best.timing) < (trick_plan.cls, trick_plan.timing):
        return f"+2/+0 trick: {trick_best.outcome_text()} vs {trick_plan.outcome_text()}"
    return ""


def _replace_t_step(
    plan: GamePlan, assessment: Any, state: dict, line: Any, best: Any, issues: list[str]
) -> str:
    """Put the best line's T step (land, casts and modes, attack) into the plan's T step.

    Returns the T step's text, or '' when there is nothing to replace (no T
    step, or the plan already plays it). Later turns lose casts and lands the
    new T step now uses.
    """
    step = plan.step_for(assessment.plan_turn)
    if step is None or not best.steps or not line.steps:
        return ""
    new, old = best.steps[0], line.steps[0]
    if new.turn != step.get("turn") or new.sig[1:] == old.sig[1:]:
        return ""
    displaced = [name for name in _cast_names(step.get("cast")) if name not in new.casts]
    modes, targets = dict(new.modes), dict(new.targets)

    def noted(name: str) -> str:
        notes = [f"choose: {modes[name]}"] if modes.get(name) else []
        notes += [f"on {targets[name]}"] if targets.get(name) else []
        return f"{name} ({', '.join(notes)})" if notes else name

    step["land"] = new.land
    step["cast"] = [noted(name) for name in new.casts] + [f"landcycle {name}" for name in new.cycles]
    step["attack"] = ", ".join(new.attack) or "none"
    if not postcombat_sacrifice_step(step, step["attack"]):
        step.pop("postcombat_sacrifice", None)
    # The old hold planned around the old casts ("UU for Countersculpt" next to a 6-drop
    # that taps 6 of 7): the best line's own held instants, if any.
    step["hold"] = ", ".join(new.held)[:120]
    step["mana"] = new.mana
    # Each hand card (and commander) once across the plan: later turns lose what T now uses.
    # A creature that returns at our end step is a hand card again (Fleeting Effigy).
    in_hand = Counter(_plain(c.get("name")) for c in _castable_cards(state))
    left = in_hand - Counter(_plain(name) for name in [*new.casts, *new.cycles, new.land] if name)
    returning = {_plain(name) for name in _end_step_leavers(state)}
    for later in [s for s in plan.turn_plan if s.get("turn", 0) > step["turn"]]:
        kept = []
        for entry in later.get("cast") or []:
            name = _plain(_ANY_NOTE.sub("", str(entry)).removeprefix("landcycle "))
            if not in_hand[name] or name in returning:  # from the graveyard, or back in hand
                kept.append(entry)
            elif left[name] > 0:
                left[name] -= 1
                kept.append(entry)
            else:
                issues.append(
                    f"{later.get('label')}: dropped {entry} (the line check casts it on T{step['turn']})"
                )
        later["cast"] = kept
        land = _plain(later.get("land"))
        if land and in_hand[land]:
            if left[land] > 0:
                left[land] -= 1
            else:
                issues.append(
                    f"{later.get('label')}: dropped land {later['land']} (played on T{step['turn']})"
                )
                later["land"] = ""
    _move_displaced(plan, best, displaced, state, issues)
    return new.text()


def _move_displaced(plan: GamePlan, best: Any, displaced: list[str], state: dict, issues: list[str]) -> None:
    """The old T casts the best line plays on T+1 move to the plan's T+1 step, when its mana allows."""
    from arenamcp.mulligan_policy import hand_card

    if len(best.steps) < 2 or not displaced:
        return
    nxt = best.steps[1]
    step = next((s for s in plan.turn_plan if s.get("turn") == nxt.turn), None)
    if step is None:
        return
    commanders = _our_commanders(state)
    hand = _card_names(
        [c for c in state.get("hand") or [] if isinstance(c, dict)] + [c.card for c in commanders]
    )
    taxed = {id(c.card): c.cost for c in commanders if c.cost}
    planned = Counter(_plain(name) for s in plan.turn_plan for name in _cast_names(s.get("cast")))

    def cost(name: str) -> int:
        card = _named_card(name, hand)
        if card is not None and id(card) in taxed:
            return hand_card(dict(card, mana_cost=taxed[id(card)])).mana_value
        return hand_card(card).mana_value if card else 0

    for name in displaced:
        if name not in nxt.casts or planned[_plain(name)] or _named_card(name, hand) is None:
            continue
        casts = list(step.get("cast") or [])
        if sum(cost(c) for c in _cast_names(casts)) + cost(name) > _round(step.get("mana"), 0):
            continue
        step["cast"] = [*casts, name]
        planned[_plain(name)] += 1
        issues.append(f"{step.get('label')}: casts {name} (the best line plays it then)")


# --- render-time progress -------------------------------------------------------------

_DONE = " ✓"
_ON_STACK = " ⏳ on stack (resolving)"

_GRAVEYARD_CAST_ORACLE = re.compile(
    r"\b(?:flashback|escape|jump-start|retrace|disturb|harmonize|aftermath)\b"
    r"|\bcast (?:this card|it|~) from your graveyard\b",
    re.I,
)


def _cast_name_keys(raw_name: Any) -> set[str]:
    text = str(raw_name or "").strip()
    if not text:
        return set()
    keys = {_plain(text)}
    if "//" in text:
        keys.update(_plain(face) for face in text.split("//"))
    return {k for k in keys if k}


def _with_progress(step: dict, assessment: Any, state: dict | None) -> dict:
    """``step`` with what is already done (✓) or resolving on stack (⏳) marked."""
    if not isinstance(state, dict):
        return step
    local = _local_seat(state)
    if assessment is not None:
        our_turn = bool(assessment.our_turn)
        turn = assessment.turn
    else:
        turn_info = state.get("turn") or {}
        our_turn = local is not None and turn_info.get("active_player") == local
        turn = _round(turn_info.get("turn_number"), -1)
    if not our_turn or step.get("turn") != turn:
        return step
    lands_played = next(
        (
            _round(p.get("lands_played"))
            for p in state.get("players") or []
            if isinstance(p, dict) and (p.get("seat_id") == local or p.get("is_local"))
        ),
        0,
    )

    def _consume_key_match(pool: list[set[str]], target_keys: set[str]) -> bool:
        for idx, keys in enumerate(pool):
            if keys & target_keys:
                pool.pop(idx)
                return True
        return False

    entered_lands: Counter[str] = Counter()
    entered_pool: list[set[str]] = []
    for card in state.get("battlefield") or []:
        if (
            not isinstance(card, dict)
            or (card.get("controller_seat_id") or card.get("owner_seat_id")) != local
        ):
            continue
        if _round(card.get("turn_entered_battlefield"), -1) != turn:
            continue
        if _is_hand_land(card):
            entered_lands[_plain(card.get("name"))] += 1
        else:
            keys = _cast_name_keys(card.get("name"))
            if keys:
                entered_pool.append(keys)
    stack_pool: list[set[str]] = []
    for item in state.get("stack") or []:
        if (
            not isinstance(item, dict)
            or (item.get("controller_seat_id") or item.get("owner_seat_id")) != local
            or str(item.get("object_kind") or "").upper() == "ABILITY"
            or item.get("countered")
        ):
            continue
        keys = _cast_name_keys(item.get("name"))
        if keys:
            stack_pool.append(keys)
    marked = dict(step)
    land = str(step.get("land") or "")
    if land and lands_played > 0 and entered_lands[_plain(land)] > 0:
        marked["land"] = land + _DONE
    casts = []
    for entry in step.get("cast") or []:
        entry_keys = _cast_name_keys(_ANY_NOTE.sub("", str(entry)))
        if entry_keys and _consume_key_match(entered_pool, entry_keys):
            entry = f"{entry}{_DONE}"
        elif entry_keys and _consume_key_match(stack_pool, entry_keys):
            entry = f"{entry}{_ON_STACK}"
        casts.append(entry)
    marked["cast"] = casts
    # A successful optional payment can consume the last reserved source
    # without changing this turn's strategic plan. Render against confirmed
    # current mana once the step's planned land/casts are complete; never
    # erase the saved plan or treat a submitted payment as already resolved.
    pending_land = marked.get("land") and not str(marked["land"]).endswith(_DONE)
    if not pending_land and all(str(entry).endswith(_DONE) for entry in casts) and not state.get("stack"):
        from arenamcp.resource_hold import current_mana_hold

        marked["hold"] = current_mana_hold(str(marked.get("hold") or ""), state)
    return marked


def _plan_mentions(name: str, text: str) -> bool:
    if not name or not text:
        return False
    full = name.casefold()
    if full in text:
        return True
    short = full.split(",")[0].strip()
    return len(short) > 3 and re.search(rf"\b{re.escape(short)}\b", text) is not None


def plan_card_losses(plan: GamePlan | None, state: dict | None) -> str:
    """Cards the plan names that are now in our graveyard or exile, with no copy still available.

    2026-10-10 FRA game 1: Proft was discarded on turn 5 and the plan kept
    naming "Proft at threshold as closer" for three more turns. The reform
    only runs every turn or two, so every decision prompt gets this line
    deterministically; "" when nothing named is gone.
    """
    if plan is None or plan.is_empty() or not isinstance(state, dict):
        return ""
    text = " ".join(
        [
            *plan.win_conditions,
            plan.path,
            plan.develop_next,
            *plan.active_mechanisms,
            *plan.resource_priorities,
        ]
        + [step_text(step) for step in plan.turn_plan]
    ).casefold()
    if not text.strip():
        return ""
    local = state.get("local_seat_id")
    if local is None:
        for player in state.get("players") or []:
            if player.get("is_local"):
                local = player.get("seat_id")
    available = {
        str(card.get("name") or "").casefold()
        for zone in ("hand", "battlefield", "command", "stack")
        for card in state.get(zone) or []
    }
    gone: dict[str, str] = {}
    for zone in ("graveyard", "exile"):
        for card in state.get(zone) or []:
            owner = card.get("owner_seat_id")
            if local is not None and owner is not None and owner != local:
                continue
            name = str(card.get("name") or "")
            if not name or name.casefold() in available or name in gone:
                continue
            if _plan_mentions(name, text):
                gone[name] = "graveyard" if zone == "graveyard" else "exile"
    if not gone:
        return ""
    listed = "; ".join(f"{name} (in our {zone})" for name, zone in gone.items())
    return (
        f"  PLAN CARDS NO LONGER AVAILABLE: {listed}. The plan was written before this. "
        "Do not plan to cast or hold them; a win condition built on them needs a recursion "
        "effect that is actually in hand, or a different route."
    )


# --- the board a plan was written from -----------------------------------------------
#
# 2026-10-19 match 41753907: the plan formed at 09:02:21 (from the 09:02:08
# board) said "T7: Effigy+Strike face, swing 4 unblocked -> opponent at -1;
# done". At 09:02:23 Unflinching Courage made Dawnwing Marshal a 4/4 flying,
# trample, lifelink attacker; the reform started for it yielded to our first T7
# decision 3 s later, and all of T7 ran on the old plan. Match f9e0ec3b: the T10
# plan was requested at 09:18:55, Lyra Dawnbringer resolved at 09:19:08, and the
# plan installed at 09:19:29 still said "attack: Emberheart Challenger, Hired Claw
# ... kill the flying blocker pre-combat", which reached the attack prompt. A
# plan now keeps the opposing board it was written from: prompts flag its lines
# once that board has changed, and a new threat re-plans (GamePlanManager:
# bounded, on the opponent's turn only).

# Keywords that change what an opposing creature does to our attacks or the race.
_THREAT_KEYWORDS = (
    "flying", "reach", "menace", "trample", "first strike", "double strike", "deathtouch", "lifelink",
    "hexproof", "indestructible",
)  # fmt: skip
# A small creature with one of these still stops, or kills, an attacker.
_STOPPER_KEYWORDS = frozenset({"deathtouch", "first strike", "double strike"})
# This much opposing life gained since the plan puts its damage counts off.
_LIFE_GAIN_STALE = 3


_MANA_ONLY_ORACLE_STOP = (
    "damage",
    "destroy",
    "exile",
    "counter",
    "token",
    "search",
    "discard",
    "sacrifice a ",
    "sacrifice an ",
    "sacrifice another",
    "whenever you sacrifice",
    "+1/+1",
    "-1/-1",
    "whenever",
    "at the beginning",
    "can't",
    "cannot",
    "cost",
    "each opponent",
    "you win",
    "lose ",
    "gain life",
    "draw two",
    "scry",
    "surveil",
    "mill",
)


def _is_pure_mana_source(card: dict) -> bool:
    """True when non-empty oracle text describes mana production/filtering only."""
    raw = str(card.get("oracle_text") or "").strip()
    if not raw:
        return False
    cleaned = re.sub(r"<[^>]+>", "", raw)
    cleaned = re.sub(r"\{o([^}]+)\}", r"{\1}", cleaned)
    cleaned = re.sub(r"\([^)]*\)", "", cleaned).lower()
    if any(word in cleaned for word in _MANA_ONLY_ORACLE_STOP):
        return False
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        return False
    for ln in lines:
        if (
            re.search(r"\bthis (?:artifact|enchantment|permanent) enters tapped\b", ln)
            or ("as this " in ln and "choose" in ln)
            or (("{t}" in ln or re.search(r"sacrifice this [a-z ]+:\s*add\b", ln)) and "add " in ln)
            or re.search(r"sacrifice this [a-z ]+:\s*draw a card", ln)
            or "you may spend mana as though it were mana of any" in ln
            or ("lands you control have" in ln and "add " in ln)
        ):
            continue
        return False
    return True


def _is_engine(card: dict) -> bool:
    """A noncreature, nonland, nontoken artifact, enchantment, planeswalker or battle."""
    if card.get("is_token") or "token" in str(card.get("object_kind") or "").lower():
        return False
    types = " ".join(
        [str(t) for t in card.get("card_types") or []] + [str(card.get("type_line") or "")]
    ).lower()
    if "creature" in types or "land" in types:
        return False
    if not any(kind in types for kind in ("artifact", "enchantment", "planeswalker", "battle")):
        return False
    if "planeswalker" not in types and "battle" not in types and _is_pure_mana_source(card):
        return False
    return True


def _lethal_flag_appeared(old_key: tuple | None, new_key: tuple | None) -> bool:
    """True when our_lethal/opp_lethal turns True, or dead_soon appears without lethal already active."""
    old_facts = old_key[0] if isinstance(old_key, tuple) and old_key else None
    new_facts = new_key[0] if isinstance(new_key, tuple) and new_key else None
    if not isinstance(old_facts, tuple) or not isinstance(new_facts, tuple):
        return True
    old_flags = old_facts[1:]
    new_flags = new_facts[1:]
    if len(old_flags) < 3 or len(new_flags) < 3:
        return any(bool(n) and not bool(w) for w, n in zip(old_flags, new_flags, strict=False))
    our_old, opp_old, dead_old = bool(old_flags[0]), bool(old_flags[1]), bool(old_flags[2])
    our_new, opp_new, dead_new = bool(new_flags[0]), bool(new_flags[1]), bool(new_flags[2])
    if (our_new and not our_old) or (opp_new and not opp_old):
        return True
    if dead_new and not dead_old and not (our_old or opp_old or our_new or opp_new):
        return True
    return False


def board_basis(state: dict | None) -> dict:
    """The opposing board a plan is written from ({} when our seat is unknown).

    ``creatures``: id, name, power/toughness, the threat keywords it has now
    and whether it is modified (counters or an attached Aura/Equipment, so a
    size change is lasting, not a combat trick); ``engines``: noncreature
    permanents (as the cadence's "new opposing permanent"); ``opp_life``;
    ``our_power``: the power of our biggest creature; ``ours``: our creatures
    (id, name) and ``our_hand``: the creature cards in our hand, for
    :func:`plan_attackers_gone`.
    """
    if not isinstance(state, dict):
        return {}
    local = _local_seat(state)
    if local is None:
        return {}
    from arenamcp.board_model import engine_facts
    from arenamcp.combat_keywords import has_combat_keyword, is_creature_modified

    battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
    from arenamcp.loyalty_removal import mana_engine

    efacts = engine_facts(state)
    creatures, engines, ours = [], [], []
    our_power = 0
    for card in battlefield:
        controller = card.get("controller_seat_id") or card.get("owner_seat_id")
        if controller == local and _is_creature_card(card):
            our_power = max(our_power, _round(card.get("power")))
            ours.append({"id": str(card.get("instance_id") or ""), "name": str(card.get("name") or "?")})
        if controller is None or controller == local:
            continue
        identity = str(card.get("instance_id") or card.get("name") or "")
        if _is_creature_card(card):
            power, toughness = _round(card.get("power"), -99), _round(card.get("toughness"), -99)
            if power == -99 or toughness == -99:
                continue
            entry: dict[str, Any] = {
                "id": identity,
                "name": str(card.get("name") or "?"),
                "power": power,
                "toughness": toughness,
                "keywords": [kw for kw in _THREAT_KEYWORDS if has_combat_keyword(card, kw)],
                "modified": is_creature_modified(card, battlefield=battlefield),
            }
            if _round(card.get("instance_id"), -1) in efacts or len(mana_engine(card, battlefield)) >= 2:
                entry["engine"] = True
            creatures.append(entry)
        elif _is_engine(card):
            engines.append({"id": identity, "name": str(card.get("name") or "?")})
    life = next(
        (
            _round(p.get("life_total"), -99)
            for p in state.get("players") or []
            if isinstance(p, dict) and not p.get("is_local") and p.get("seat_id") != local
        ),
        -99,
    )
    return {
        "turn": _round((state.get("turn") or {}).get("turn_number")),
        "opp_life": None if life == -99 else life,
        "creatures": creatures,
        "engines": engines,
        "our_power": our_power,
        "ours": ours,
        "our_hand": sorted(
            {
                str(c.get("name"))
                for c in state.get("hand") or []
                if isinstance(c, dict) and c.get("name") and _is_creature_card(c)
            }
        ),
    }


def _with_keywords(keywords: list) -> str:
    return f" {', '.join(keywords)}" if keywords else ""


def board_changes(old: dict | None, new: dict | None, *, threats_only: bool = False) -> list[str]:
    """What changed on the opponent's side from board basis ``old`` to ``new``, most important first.

    Threats (``threats_only``): a new creature with a threat keyword (power 2
    or more, or deathtouch / first strike), an engine-role creature, or with
    power 4 or more, or at least our biggest creature's (2 or more); a creature
    that gained a threat keyword, or that grew by 2 and is modified; a new
    noncreature permanent.
    Otherwise also any new creature, any growth, and the opponent gaining
    ``_LIFE_GAIN_STALE`` life or more. Creatures that left or shrank are not
    changes (our own removal, mostly). [] when either side is unknown.
    """
    if not old or not new or "creatures" not in old or "creatures" not in new:
        return []
    before = {str(c.get("id")): c for c in old.get("creatures") or [] if isinstance(c, dict)}
    biggest = max(2, _round(new.get("our_power")))
    threats: list[str] = []
    minor: list[str] = []
    for card in new.get("creatures") or []:
        if not isinstance(card, dict):
            continue
        power, toughness = _round(card.get("power")), _round(card.get("toughness"))
        keywords = list(card.get("keywords") or [])
        was = before.get(str(card.get("id")))
        if was is None:
            threat = (
                bool(card.get("engine"))
                or (bool(keywords) and (power >= 2 or bool(_STOPPER_KEYWORDS & set(keywords))))
                or power >= 4
                or power >= biggest
            )
            text = f"{card.get('name')} {power}/{toughness}{_with_keywords(keywords)} entered"
            (threats if threat else minor).append(text)
            continue
        old_keywords = list(was.get("keywords") or [])
        gained = [kw for kw in keywords if kw not in old_keywords]
        grew = (power - _round(was.get("power")), toughness - _round(was.get("toughness")))
        threat = bool(gained) or (bool(card.get("modified")) and max(grew) >= 2)
        if threat or max(grew) > 0:
            text = (
                f"{card.get('name')} is now {power}/{toughness}{_with_keywords(keywords)} "
                f"(was {was.get('power')}/{was.get('toughness')}{_with_keywords(old_keywords)})"
            )
            (threats if threat else minor).append(text)
    old_engines = {str(e.get("id")) for e in old.get("engines") or [] if isinstance(e, dict)}
    for engine in new.get("engines") or []:
        if isinstance(engine, dict) and str(engine.get("id")) not in old_engines:
            threats.append(f"{engine.get('name')} entered")
    if threats_only:
        return threats
    before_life, after_life = old.get("opp_life"), new.get("opp_life")
    if (
        isinstance(before_life, int)
        and isinstance(after_life, int)
        and after_life - before_life >= _LIFE_GAIN_STALE
    ):
        minor.append(f"the opponent gained {after_life - before_life} life ({before_life} -> {after_life})")
    return threats + minor


def plan_attackers_gone(
    plan: GamePlan | None, state: dict | None = None, *, basis: dict | None = None
) -> list[str]:
    """Our creatures the plan's attacks still name that have left our battlefield since it was formed.

    2026-10-19 match c8ea2b6c (ledger #92): the T12 plan (formed on turn 11)
    attacked with Giant Cindermaw, our only creature; Elspeth, Storm Slayer
    destroyed it later that turn and T12 ran on the plan anyway. Names from
    the plan's board (``basis["ours"]``) mentioned in a remaining step's
    attack, not on our battlefield now (``basis`` or ``state``) and not in our
    hand to be cast again (Fleeting Effigy returns there every end step).
    """
    if plan is None or plan.is_empty() or not isinstance(plan.basis, dict):
        return []
    then = list(
        dict.fromkeys(str(c.get("name")) for c in plan.basis.get("ours") or [] if isinstance(c, dict))
    )
    now_basis = basis if basis is not None else board_basis(state)
    if not then or not now_basis or "ours" not in now_basis:
        return []
    present = {str(c.get("name")) for c in now_basis.get("ours") or [] if isinstance(c, dict)}
    present |= {str(name) for name in now_basis.get("our_hand") or []}
    turn = _round(now_basis.get("turn"))
    gone: list[str] = []
    for step in plan.turn_plan:
        if _round(step.get("turn")) < turn:
            continue
        for name in _named_creatures(str(step.get("attack") or ""), then):
            if name not in present and name not in gone:
                gone.append(name)
    return gone


def _state_zone_list(state: dict, key: str, zones_key: str | None = None) -> list[dict]:
    raw = state.get(key) if key in state else (state.get("zones") or {}).get(zones_key or key)
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [c for c in raw if isinstance(c, dict)]
    return []


def _offered_cast_instance_ids(state: dict) -> set[int]:
    from arenamcp.coaching_hooks import live_actions_or_none

    ids: set[int] = set()
    buckets = [live_actions_or_none(state), state.get("legal_actions_raw"), state.get("legal_actions")]
    for bucket in buckets:
        for action in bucket or []:
            if not isinstance(action, dict):
                continue
            if action.get("_decision_payable") is False:
                continue
            act = str(action.get("actionType") or action.get("action_type") or "").removeprefix("ActionType_")
            if act.lower() not in ("cast", "castleft", "castright"):
                continue
            iid = (
                action.get("instanceId")
                if action.get("instanceId") is not None
                else action.get("instance_id")
            )
            if iid is not None:
                try:
                    ids.add(int(iid))
                except (TypeError, ValueError):
                    pass
    return ids


def _has_playable_flag(card: dict) -> bool:
    return any(
        bool(card.get(flag)) for flag in ("playable", "is_playable", "can_cast", "may_cast", "may_play")
    )


def _available_cast_pool(state: dict) -> list[tuple[set[str], str]]:
    """Available physical copies across hand, command zone, playable graveyard/exile, and companion."""
    from arenamcp.cast_zones import zone_blockers

    local = _local_seat(state)
    battlefield = _state_zone_list(state, "battlefield")
    offered_ids = _offered_cast_instance_ids(state)
    pool: list[tuple[set[str], str]] = []

    def _add(card: dict) -> None:
        name = str(card.get("name") or "").strip()
        if not name:
            return
        keys = _cast_name_keys(name)
        short = _plain(name.split(",")[0]) if "," in name else ""
        if len(short) < 4:
            short = ""
        if keys:
            pool.append((keys, short))

    def _ours(card: dict) -> bool:
        owner = card.get("owner_seat_id")
        return local is None or owner is None or owner == local

    # 1. Hand
    for card in _state_zone_list(state, "hand", "my_hand"):
        if _ours(card):
            _add(card)

    # 2. Command zone (our unblocked commanders)
    for cmd in _our_commanders(state):
        if not cmd.blocked_by:
            _add(cmd.card)

    # 3. Playable graveyard (flashback/escape/jump-start/retrace/etc., offered casts, or playable flag)
    if not zone_blockers(battlefield, local, "graveyard"):
        for card in _state_zone_list(state, "graveyard"):
            if not _ours(card):
                continue
            iid = card.get("instance_id")
            in_offered = iid is not None and _round(iid, -1) in offered_ids
            rules_text = (
                f"{card.get('oracle_text') or ''} {' '.join(str(k) for k in (card.get('keywords') or ()))}"
            )
            if (
                in_offered
                or _has_playable_flag(card)
                or _flashback_cost(card)
                or _GRAVEYARD_CAST_ORACLE.search(rules_text)
            ):
                _add(card)

    # 4. Playable exile (free exile offers, offered cast actions, or explicit playable flags)
    if not zone_blockers(battlefield, local, "exile"):
        free_exile_ids: set[int] = set()
        try:
            from arenamcp.offered_casts import free_exile_casts

            free_exile_ids = {
                _round(c.get("instance_id"), -1)
                for c, _, _ in free_exile_casts(state)
                if c.get("instance_id") is not None
            }
        except Exception:
            free_exile_ids = set()
        seen_exile_ids: set[int] = set()
        for card in _state_zone_list(state, "exile"):
            if not _ours(card):
                continue
            iid = card.get("instance_id")
            iid_int = _round(iid, -1) if iid is not None else -1
            if (iid_int >= 0 and (iid_int in free_exile_ids or iid_int in offered_ids)) or _has_playable_flag(
                card
            ):
                if iid_int >= 0:
                    seen_exile_ids.add(iid_int)
                _add(card)
        for card in _state_zone_list(state, "playable_exile"):
            if not _ours(card):
                continue
            iid = card.get("instance_id")
            iid_int = _round(iid, -1) if iid is not None else -1
            if iid_int >= 0 and iid_int in seen_exile_ids:
                continue
            _add(card)

    # 5. Companion zone
    seen_companion_ids: set[int] = set()
    for key in ("companion", "companions"):
        for card in _state_zone_list(state, key):
            if not _ours(card):
                continue
            if (
                card.get("used")
                or card.get("spent")
                or card.get("playable") is False
                or card.get("can_cast") is False
            ):
                continue
            iid = card.get("instance_id")
            iid_int = _round(iid, -1) if iid is not None else -1
            if iid_int >= 0:
                if iid_int in seen_companion_ids:
                    continue
                seen_companion_ids.add(iid_int)
            _add(card)

    return pool


def _consume_available_cast(pool: list[tuple[set[str], str]], name: str) -> bool:
    keys = _cast_name_keys(name)
    if not keys:
        return False
    for idx, (card_keys, _short) in enumerate(pool):
        if card_keys & keys:
            pool.pop(idx)
            return True
    if "," not in name:
        plain = _plain(name)
        for idx, (_card_keys, short) in enumerate(pool):
            if short and short == plain:
                pool.pop(idx)
                return True
    return False


def _clean_cast_name(entry: Any) -> str:
    clean = _ANY_NOTE.sub("", str(entry or "")).strip()
    if clean.lower().startswith("landcycle "):
        clean = clean[len("landcycle ") :].strip()
    return clean


def _resolve_step_casts(step: dict, assessment: Any, state: dict | None) -> tuple[dict, list[str]]:
    """Mark progress on ``step`` and strip remaining casts no longer in playable zones."""
    marked = _with_progress(step, assessment, state)
    if not isinstance(state, dict):
        return marked, []
    raw_casts = marked.get("cast") or []
    if not raw_casts:
        return marked, []
    pool = _available_cast_pool(state)
    kept: list[str] = []
    gone: list[str] = []
    for entry in raw_casts:
        text = str(entry)
        if text.endswith(_DONE) or text.endswith(_ON_STACK):
            kept.append(text)
            continue
        clean = _clean_cast_name(text)
        if not clean or _consume_available_cast(pool, clean):
            kept.append(text)
        else:
            gone.append(clean)
    if not gone:
        return marked, []
    resolved = dict(marked)
    resolved["cast"] = kept
    return resolved, gone


def _format_cast_counts(casts: list[str]) -> str:
    counts = Counter(casts)
    parts = [f"{n}x {name}" if n > 1 else name for name, n in counts.items()]
    return ", ".join(parts)


def _plan_cast_gone_note(casts_gone: list[str]) -> str:
    """Prompt line warning that planned casts on THIS TURN are no longer available."""
    if not casts_gone:
        return ""
    verb = "is" if len(casts_gone) == 1 else "are"
    return (
        f"  PLAN CAST GONE: {_format_cast_counts(casts_gone)} (in this turn's planned casts) {verb} "
        "no longer in hand or playable zones. Do not pass or hold mana for missing casts; "
        "plan from the board facts above."
    )


def plan_casts_gone(plan: GamePlan | None, state: dict | None = None, *, assessment: Any = None) -> list[str]:
    """Planned casts in the current turn's step that are no longer castable from any playable zone.

    Cards already cast this turn (marked ✓ or ⏳ by :func:`_with_progress`) are excluded.
    Returns one entry per missing cast copy so multi-copy losses are tracked accurately.
    """
    if plan is None or plan.is_empty() or not isinstance(state, dict):
        return []
    if assessment is not None:
        plan_turn = assessment.plan_turn
    else:
        turn_info = state.get("turn") or {}
        turn_num = _round(turn_info.get("turn_number"), -1)
        if turn_num < 0:
            return []
        local = _local_seat(state)
        active = turn_info.get("active_player")
        our_turn = local is not None and active == local
        plan_turn = turn_num if (our_turn or active is None) else turn_num + 1
    step = plan.step_for(plan_turn)
    if step is None:
        return []
    _, gone = _resolve_step_casts(step, assessment, state)
    return gone


def plan_removal_target_predates_threat(plan: GamePlan | None, board: dict | None, turn: int) -> bool:
    """True when ``plan``'s step for ``turn`` names an opposing creature from ``plan.basis`` as a
    removal target and a new opposing threat has entered since (#134, match 16ed84d0 T7)."""
    if plan is None or plan.is_empty() or not isinstance(plan.basis, dict) or not board:
        return False
    step = plan.step_for(turn)
    if step is None:
        return False
    old_creatures = [
        str(c.get("name") or "")
        for c in plan.basis.get("creatures") or []
        if isinstance(c, dict) and c.get("name")
    ]
    if not old_creatures:
        return False
    # Only the step's casts aimed at a creature ("Lightning Strike (on Spinner of Souls)"): the plan's
    # path and holds name opposing creatures in passing, and a reform on our turn costs latency
    # (review 2026-10-20).
    text = " ".join(
        target for cast in step.get("cast") or [] for target in re.findall(r"\(on ([^)]*)\)", str(cast))
    ).casefold()
    if not text or not any(_plan_mentions(name, text) for name in old_creatures):
        return False
    return bool(board_changes(plan.basis, board, threats_only=True))


def plan_board_changes(plan: GamePlan | None, state: dict | None, *, threats_only: bool = False) -> list[str]:
    """:func:`board_changes` from the board ``plan`` was written from to ``state``'s ([] when unknown)."""
    if plan is None or not plan.basis or not isinstance(state, dict):
        return []
    try:
        return board_changes(plan.basis, board_basis(state), threats_only=threats_only)
    except Exception as error:  # advisory: never break a prompt
        logger.debug("plan board comparison failed: %s", error)
        return []


def plan_board_note(plan: GamePlan, changes: list[str]) -> str:
    """The prompt line for a plan written before ``changes`` ('' without changes)."""
    if not changes:
        return ""
    return (
        f"  PLAN PREDATES THE OPPONENT'S BOARD (game plan turn {plan.turn_formed}): {'; '.join(changes)}. "
        "Its attacks, blocks, removal targets and damage counts assumed the old board; the facts above "
        "are current. Re-check the plan's lines against them before following it."
    )


def plan_refresh_note(plan: GamePlan | None, failed: tuple[int, str] | None) -> str:
    """The prompt line for a plan kept after its re-plan failed ('' otherwise).

    ``failed`` is (turn of the failed reform, why) from
    :class:`GamePlanManager`; the line names the plan's own turn.
    """
    if plan is None or plan.is_empty() or not failed:
        return ""
    turn, why = failed
    return (
        f"  PLAN NOT REFRESHED: the re-plan on turn {turn} failed ({why}), so this game plan is still the one "
        f"formed on turn {plan.turn_formed}. Treat its lines as stale: where the current board facts disagree "
        "with it, follow the facts."
    )


def removal_board_changed(plan, state):
    if plan is None or not isinstance(state, dict) or "battlefield" not in state:
        return False
    required = {iid for step in plan.turn_plan for iid in step.get("removal_participants", [])}
    if not required:
        return False
    from arenamcp.loyalty_removal import removal_terms_changed

    present = {
        card.get("instance_id"): card for card in state["battlefield"] if not card.get("is_phased_out")
    }
    return not required <= present.keys() or any(
        removal_terms_changed(step, present, state) for step in plan.turn_plan
    )


def compose_strategy_block(
    assessment: Any,
    plan: GamePlan | None,
    *,
    extra_facts: str = "",
    state: dict | None = None,
    with_lines: bool = True,
    refresh_failed: tuple[int, str] | None = None,
) -> str:
    """ROLE + this turn + facts (fresh) followed by the game plan's spine.

    The assessment is recomputed from the decision's own snapshot, so the role,
    clocks and lethal flags are current even when the plan was formed earlier
    in the turn. A validated plan step for this turn replaces the board-math
    deployment suggestion; with ``state``, what this turn already did is marked
    ✓ (the land played, permanents cast). ``extra_facts`` (indented fact
    lines, e.g. OPP INTERACTION) go with the facts, before the priority line.
    ``with_lines=False`` leaves out the search's '  LINES ...' line, for a
    prompt that already shows it (a typed decision, above its options).
    With ``state``, a plan written before the opponent's board changed says
    so on its step and in a PLAN PREDATES line (:func:`plan_board_changes`).
    ``refresh_failed`` (turn, why): the plan was kept after a failed re-plan;
    its step and a PLAN NOT REFRESHED line say so (:func:`plan_refresh_note`).
    """
    if removal_board_changed(plan, state):
        plan = None  # Stop presenting the old line as current while its replacement is being prepared.
    extra = extra_facts.rstrip()
    refresh = plan_refresh_note(plan, refresh_failed)
    if assessment is None:
        casts_gone = plan_casts_gone(plan, state) if (plan is not None and state is not None) else []
        block = plan.as_planner_block(state=state).strip() if plan else ""
        if block and refresh:
            block += "\n" + refresh
        if block and casts_gone:
            block += "\n" + _plan_cast_gone_note(casts_gone)
        return f"{block}\n{extra}" if block and extra else block or extra.strip()
    this_turn = next_turns = None
    role_note = ""
    changes = plan_board_changes(plan, state) if plan is not None and not plan.is_empty() else []
    now_basis = board_basis(state) if state is not None else {}
    gone = plan_attackers_gone(plan, state, basis=now_basis) if state is not None else []
    board_wiped = bool(
        plan is not None
        and not plan.is_empty()
        and isinstance(plan.basis, dict)
        and (plan.basis.get("ours") or [])
        and "ours" in now_basis
        and not now_basis.get("ours")
        and getattr(assessment, "role", "") in ("defender", "control/stabilize")
    )
    casts_gone: list[str] = []
    if plan is not None and not plan.is_empty():
        step = plan.step_for(assessment.plan_turn)
        if step is not None:
            resolved_step, casts_gone = _resolve_step_casts(step, assessment, state)
            tag = f"game plan T{plan.turn_formed}"
            if refresh:
                tag += f", not refreshed (re-plan on turn {refresh_failed[0]} failed)"
            if gone:
                tag += f", {' and '.join(gone)} left the battlefield: its attacks are void"
            if board_wiped:
                tag += ", our board was wiped since this plan was written: re-evaluate casts and prioritize blockers/stabilizing"
            if casts_gone:
                tag += f", {_format_cast_counts(casts_gone)} no longer castable: removed"
            if changes:
                tag += ", written before the opponent's board changed: re-check its attacks"
            this_turn = f"{step_text(resolved_step)} [{tag}]"
        later = [s for s in plan.turn_plan if s.get("turn", 0) > assessment.plan_turn]
        if later:
            next_turns = " | ".join(f"T{s['turn']}: {step_text(s)}" for s in later)
        if plan.role and plan.role != assessment.role:
            role_note = (
                f" [game plan (turn {plan.turn_formed}) said {plan.role.upper()}; "
                "these board facts are newer — follow them]"
            )
    block = assessment.prompt_block(
        this_turn=this_turn, next_turns=next_turns, role_note=role_note, with_lines=with_lines
    )
    from arenamcp.session_facts import rules_block

    block += rules_block(state)
    if extra:
        at = block.find("\n  Priority:")
        block = f"{block[:at]}\n{extra}{block[at:]}" if at >= 0 else f"{block}\n{extra}"
    if plan is not None and not plan.is_empty():
        block += "\n" + plan.as_planner_block(with_role_and_turns=False)
        if changes:
            block += "\n" + plan_board_note(plan, changes)
        if refresh:
            block += "\n" + refresh
        if gone:
            block += (
                f"\n  PLAN ATTACKER GONE: {', '.join(gone)} (in the game plan's attacks) is no longer on our "
                "battlefield. Every plan line that attacks with it is void; plan from the board facts above."
            )
        if board_wiped:
            block += (
                "\n  PLAN BOARD WIPED: our creatures were wiped since this plan was formed "
                "(0 creatures on our battlefield now); re-evaluate casts and prioritize deploying blockers to stabilize."
            )
        if casts_gone:
            block += "\n" + _plan_cast_gone_note(casts_gone)
        losses = plan_card_losses(plan, state)
        if losses:
            block += "\n" + losses
    return block


def grounded_facts_block(game_state: dict | None, *, with_lines: bool = True) -> str:
    """Fresh board facts (no game plan) for prompts without a plan manager.

    ``with_lines=False``: without the search's '  LINES ...' line (see
    :func:`compose_strategy_block`).
    """
    try:
        from arenamcp.board_assessment import assess

        assessment = assess(game_state) if isinstance(game_state, dict) else None
    except Exception as error:  # never break a prompt on the strategic layer
        logger.debug("board assessment unavailable: %s", error)
        return ""
    from arenamcp.session_facts import rules_block

    return (assessment.prompt_block(with_lines=with_lines) + rules_block(game_state)) if assessment else ""


# --- opponent interaction (opponent_tricks, advisory) -------------------------------------
#
# Kept out of BoardAssessment: the assessment cache key has no mana pools and
# no trick-table state, so a risk cached there would go stale (critique D4).

_TRICK_CACHE: OrderedDict[tuple, Any] = OrderedDict()
_TRICK_CACHE_LOCK = threading.Lock()
_TRICK_CACHE_SIZE = 16


def _trick_key(state: dict, table: Any) -> tuple:
    """The assessment signature plus what else the estimate reads, and the table it used."""
    from arenamcp.board_assessment import _signature

    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    pools = tuple(
        (str(p.get("seat_id")), json.dumps(p.get("mana_pool") or {}, sort_keys=True, default=str))
        for p in state.get("players") or []
        if isinstance(p, dict)
    )
    return (
        _signature(state),
        (str(table.set_code), table.version, table.built_at, id(table)),
        pools,
        json.dumps(state.get("revealed_cards") or [], sort_keys=True, default=str),
        zones.get("opponent_library_count"),
        tuple(str(c.get("instance_id")) for c in state.get("stack") or [] if isinstance(c, dict)),
        str(state.get("event_id") or state.get("format_name") or ""),
    )


def opponent_interaction(state: dict | None, service: Any) -> Any:
    """``opponent_tricks.trick_risk`` for ``state`` with ``service``'s in-memory table, or None.

    Never touches disk or network (the table is loaded by ``ensure`` off the
    decision path); None when there is no table for the match's set yet.
    """
    if not isinstance(state, dict) or service is None:
        return None
    try:
        from arenamcp.opponent_tricks import trick_risk

        table = service.get_for_state(state)
        if table is None:
            return None
        key = _trick_key(state, table)
        with _TRICK_CACHE_LOCK:
            cached = _TRICK_CACHE.get(key)
            if cached is not None:
                _TRICK_CACHE.move_to_end(key)
                return cached
        risk = trick_risk(state, table)
        with _TRICK_CACHE_LOCK:
            _TRICK_CACHE[key] = risk
            while len(_TRICK_CACHE) > _TRICK_CACHE_SIZE:
                _TRICK_CACHE.popitem(last=False)
        return risk
    except Exception as error:  # advisory: never break a prompt or the UI
        logger.debug("opponent interaction risk unavailable: %s", error)
        return None


def _line_telemetry(assessment: Any) -> str:
    """' | line: <best> (nodes=N, X ms[, bounded][, truncated])[ | greedy dead_in=X]' for the log."""
    result = getattr(assessment, "line_search", None)
    if result is None:
        return ""
    try:
        stats = dict(getattr(assessment, "search_stats", None) or result.stats())
        flags = "".join(f", {flag}" for flag in ("bounded", "truncated") if stats.get(flag))
        text = (
            f" | line: {result.best.summary()} "
            f"(nodes={stats.get('nodes')}, {float(stats.get('ms') or 0.0):.1f} ms{flags})"
        )
        greedy = getattr(assessment, "dead_in_greedy", None)
        if greedy != assessment.dead_in:
            text += f" | greedy dead_in={'none' if greedy is None else greedy}"
        return text
    except Exception as error:
        logger.debug("line telemetry unavailable: %s", error)
        return ""


def _round(x: Any, default: int = 0) -> int:
    try:
        return int(x)
    except (TypeError, ValueError):
        return default


_CRITICAL_LOCK = threading.Lock()
_critical_inflight = 0
_live_decision_inflight = 0


_PLAN_KEYS = frozenset(
    {"win_conditions", "win_condition", "path", "turns", "turn_plan", "develop_next", "role", "threat"}
)
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
# Where an object can start: '{' and a quoted key (skips "{1}{R}" and bare '{' lines).
_OBJECT_START = re.compile(r'\{\s*"')
# An object whose first key is a plan key: the only ones worth repairing. The
# second form is written with escaped quotes ({\"role\": \"race\", ...}).
_PLAN_START = re.compile(r'\{\s*"(?:' + "|".join(sorted(_PLAN_KEYS)) + r')"')
_ESCAPED_PLAN_START = re.compile(r'\{\s*\\"(?:' + "|".join(sorted(_PLAN_KEYS)) + r')\\"')
# Bound on object starts tried when the answer wraps the JSON in prose.
_MAX_JSON_STARTS = 128
# Bound on syntax repairs per candidate object.
_MAX_JSON_REPAIRS = 12
_KEY_NAME = re.compile(r"[A-Za-z_]\w*")
# The keys GamePlan.is_empty() reads: an object with none of them is a draft ({"role": ...}).
_PLAN_CONTENT_KEYS = ("win_conditions", "win_condition", "path", "turns", "turn_plan", "develop_next")


def _has_plan_content(data: dict) -> bool:
    return any(data.get(key) for key in _PLAN_CONTENT_KEYS)


def _string_open(text: str, close: int) -> int | None:
    """Index of the quote that opens the JSON string closed at ``close`` (None if unbalanced)."""
    i = close
    while True:
        i = text.rfind('"', 0, i)
        if i == -1:
            return None
        slashes = i - len(text[:i].rstrip("\\"))
        if slashes % 2 == 0:
            return i


def _repair_at(text: str, error: json.JSONDecodeError) -> str | None:
    """``text`` with the syntax slip at ``error.pos`` fixed, or None when it is not one we fix.

    The slips GLM made in the 2026-10-18/19 plan answers (Langfuse; issue #114):
    a bare string member (``"hold": "x", ""}``), a key missing its opening
    quote (``resource_priorities": [``), a key name with no value
    (``resource_priorities,``) and trailing commas. Anything else (an
    unquoted value, prose inside the object, a cut-off answer) stays unusable.
    """
    pos, msg = error.pos, error.msg
    if msg.startswith("Illegal trailing comma"):  # Python 3.13+: pos is the comma
        return text[:pos] + text[pos + 1 :]
    head = text[:pos].rstrip()
    if text.startswith(("}", "]"), pos) and head.endswith(","):  # a trailing comma (3.12-)
        return head[:-1] + text[len(head) :]
    if msg.startswith("Expecting property name"):
        name = _KEY_NAME.match(text, pos)
        if name is None:
            return None
        if text.startswith('"', name.end()):  # half-quoted key
            return text[:pos] + '"' + text[pos:]
        rest = text[name.end() :].lstrip()
        rest_at = len(text) - len(rest)
        if rest.startswith(":"):  # unquoted key
            return text[:pos] + '"' + name.group() + '"' + text[name.end() :]
        if rest.startswith(","):  # a key name with no value: drop it and its comma
            return text[:pos] + text[rest_at + 1 :]
        if rest.startswith("}"):
            return text[:pos] + text[rest_at:]
        return None
    list_item_start = None
    if msg.startswith("Expecting value") and text[:pos].rstrip().endswith(("[", ",")):
        list_item_start = pos
    elif msg.startswith("Expecting ',' delimiter"):
        num_prefix = re.search(r"(?<=[\[,])\s*(-?\d+(?:\.\d+)?)\s*$", text[:pos])
        if num_prefix is not None:
            list_item_start = num_prefix.start(1)
    if list_item_start is not None:
        pos = list_item_start
        # An unquoted list item (2026-10-19 16:21:40: '"assumptions": [ "...",
        # no instant trick or fog disrupts the committed T13 swing, Thalia blocks
        # at most one attacker ]'): quote up to the closing bracket or end of line.
        if pos >= len(text) or text.startswith(("{", "[", "]", "}", '"', ":"), pos):
            return None
        eol = text.find("\n", pos)
        eol = len(text) if eol == -1 else eol
        close_bracket = text.find("]", pos)
        # If the unquoted list item wraps across a newline before the closing ']',
        # scan up to the closing ']' (unless the first line already ends with a comma).
        if close_bracket != -1 and close_bracket > eol and not text[pos:eol].rstrip().endswith(","):
            between = text[pos:close_bracket]
            if '"' not in between and "{" not in between and "}" not in between:
                eol = close_bracket
        line = text[pos:eol]
        cut = len(line)
        for stop in ("]", "}"):
            at = line.find(stop)
            if at != -1:
                cut = min(cut, at)
        body = " ".join(line[:cut].split()).rstrip()
        comma = body.endswith(",")
        body = body[:-1].rstrip() if comma else body
        if not body:
            return None
        return text[:pos] + json.dumps(body) + ("," if comma else "") + line[cut:] + text[eol:]
    if msg.startswith("Expecting ':' delimiter"):
        # A bare string where a key belongs: drop it and the comma before it.
        close = len(head) - 1
        opening = _string_open(text, close) if close >= 0 and text[close] == '"' else None
        before = text[:opening].rstrip() if opening is not None else ""
        if before.endswith(","):
            return before[:-1] + text[close + 1 :]
    return None


def _salvage_truncated_plan(text: str) -> tuple[dict, str] | None:
    """Salvage a truncated JSON plan object that already contains usable core fields (#214)."""
    if not text.lstrip().startswith("{"):
        return None
    if '"turns"' not in text and not ('"win_conditions"' in text and '"path"' in text):
        return None
    in_string = False
    escape = False
    stack: list[str] = []
    safe_points: list[tuple[int, tuple[str, ...]]] = []
    for idx, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]"):
            if not stack or stack[-1] != ch:
                return None
            stack.pop()
            if not stack:
                break
            safe_points.append((idx + 1, tuple(stack)))
        elif ch == "," and stack:
            safe_points.append((idx, tuple(stack)))
    if not stack:
        return None
    for cut, closers in reversed(safe_points):
        candidate = text[:cut].rstrip().rstrip(",") + "".join(reversed(closers))
        try:
            data = json.loads(_TRAILING_COMMA.sub(r"\1", candidate))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and _PLAN_KEYS.intersection(data) and _has_plan_content(data):
            return data, candidate
    return None


def _repaired_object(text: str) -> tuple[dict, str] | None:
    """The object at the start of ``text`` after up to ``_MAX_JSON_REPAIRS`` syntax repairs."""
    decoder = json.JSONDecoder()
    current = text
    for _ in range(_MAX_JSON_REPAIRS + 1):
        try:
            data, size = decoder.raw_decode(current)
        except json.JSONDecodeError as error:
            repaired = _repair_at(current, error)
            if repaired is None or repaired == current:
                break
            current = repaired
            continue
        return (data, current[:size]) if isinstance(data, dict) else None
    return _salvage_truncated_plan(text) if current == text else None


def _plan_object(text: str) -> tuple[dict, str] | None:
    """The plan's JSON object in a model answer, and its source text (None without one).

    The outermost '{...}' is tried first, as before. Failing that (prose
    around the JSON with mana symbols like "{1}{R}", a second object after it,
    trailing commas before a newline), each object start is decoded in turn and
    the first object with a plan key wins, so a turn step nested in a broken
    outer object is never mistaken for the plan. The whole answer is searched:
    GLM often abandons a broken fenced draft and writes the plan again below
    it ("Wait — I need to output valid JSON", issue #114). Only when no object
    decodes is a plan-shaped object repaired (``_repair_at``).
    """
    start, end = text.find("{"), text.rfind("}")
    if start == -1:
        return None
    if end > start:
        blob = text[start : end + 1]
        for candidate in (blob, _TRAILING_COMMA.sub(r"\1", blob)):
            try:
                data = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return data, blob
            break
    decoder = json.JSONDecoder()
    starts = [match.start() for match in _OBJECT_START.finditer(text, start)][:_MAX_JSON_STARTS]
    # A draft with a plan key but no plan in it ({"role": "race"}) is the
    # answer only when nothing better follows.
    fallback = None
    for start in starts:
        tail = text[start:]
        for candidate in (tail, _TRAILING_COMMA.sub(r"\1", tail)):
            try:
                data, size = decoder.raw_decode(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and _PLAN_KEYS.intersection(data):
                if _has_plan_content(data):
                    return data, candidate[:size]
                fallback = fallback or (data, candidate[:size])
            break
    tails = [text[start:] for start in starts if _PLAN_START.match(text, start)]
    tails += [
        text[match.start() :].replace('\\"', '"') for match in _ESCAPED_PLAN_START.finditer(text, start)
    ][:_MAX_JSON_STARTS]
    for tail in tails:
        found = _repaired_object(tail)
        if found is not None and _has_plan_content(found[0]):
            return found
    return fallback


# Full text of the newest unusable game-plan answers (the log keeps 300
# characters; #114 could only be diagnosed from the gateway's trace store).
UNUSABLE_PLAN_DIR = Path.home() / ".arenamcp" / "debug"
UNUSABLE_PLAN_KEEP = 20
_UNUSABLE_PLAN_PREFIX = "game_plan_unusable_"


def save_unusable_answer(text: str, *, turn_num: int, effort: str, match_id: str = "") -> Path | None:
    """Write an unusable plan answer in full under ``UNUSABLE_PLAN_DIR``, keeping the newest 20.

    Returns the file, or None when it could not be written (never raises).
    """
    now = time.time()
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now)) + f"_{int(now * 1000) % 1000:03d}"
    try:
        UNUSABLE_PLAN_DIR.mkdir(parents=True, exist_ok=True)
        path = UNUSABLE_PLAN_DIR / f"{_UNUSABLE_PLAN_PREFIX}{stamp}.txt"
        match_part = f"match {match_id}, " if match_id else ""
        header = (
            f"# game-plan answer with no usable plan: {match_part}turn {turn_num}, {effort} effort, "
            f"{len(text)} chars, {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}\n"
        )
        path.write_text(header + text, encoding="utf-8")
        for stale in sorted(UNUSABLE_PLAN_DIR.glob(f"{_UNUSABLE_PLAN_PREFIX}*.txt"))[:-UNUSABLE_PLAN_KEEP]:
            stale.unlink(missing_ok=True)
        return path
    except OSError as error:
        logger.debug("could not save the unusable game-plan answer: %s", error)
        return None


@contextlib.contextmanager
def critical_decision_call(active: bool = True):
    """Mark a high-effort decision call in flight; no new game-plan reform starts meanwhile."""
    global _critical_inflight
    if not active:
        yield
        return
    with _CRITICAL_LOCK:
        _critical_inflight += 1
    try:
        yield
    finally:
        with _CRITICAL_LOCK:
            _critical_inflight -= 1


def critical_decision_call_inflight() -> bool:
    with _CRITICAL_LOCK:
        return _critical_inflight > 0


@contextlib.contextmanager
def live_decision_call(active: bool = True):
    """Mark any live tactical decision in flight; no new background game-plan reform starts meanwhile."""
    global _live_decision_inflight
    if not active:
        yield
        return
    with _CRITICAL_LOCK:
        _live_decision_inflight += 1
    try:
        yield
    finally:
        with _CRITICAL_LOCK:
            _live_decision_inflight -= 1


def live_decision_inflight() -> bool:
    with _CRITICAL_LOCK:
        return _live_decision_inflight > 0


def _decision_pending(game_state: dict[str, Any]) -> bool:
    """A decision is waiting on us in this snapshot."""
    from arenamcp.coaching_hooks import live_request_info

    live_req = live_request_info(game_state)
    return bool(
        game_state.get("pending_decision") or live_req.get("request_type") or live_req.get("request_class")
    )


def _opening_hand_pending(state: dict[str, Any]) -> bool:
    """A keep or bottom proposal is not evidence of the hand we will play."""
    from arenamcp.coaching_hooks import live_request_info

    request = live_request_info(state)
    context = state.get("decision_context") or {}
    payload = request.get("request_payload") or {}
    kinds = [state.get("pending_decision"), request.get("request_type"), request.get("request_class")]
    contexts = []
    if isinstance(payload, dict):
        contexts.extend((payload.get("context"), payload.get("group_context")))
    if isinstance(context, dict):
        kinds.extend((context.get("type"), context.get("request_type")))
        contexts.extend((context.get("context"), context.get("group_context")))
    # A Group without context can still be the hand/bottom split. Wait
    # for its result rather than inferring a keep from the offered cards.
    if not any(contexts) and any(
        str(kind).lower() in ("group", "groupreq", "grouprequest") for kind in kinds
    ):
        return True
    return request.get("in_intermission", False) or any(
        "mulligan" in str(field).lower() or "bottom" in str(field).lower()
        for field in kinds + contexts
        if field
    )


def _settled_opening(state: dict[str, Any]) -> bool:
    """Only expedite a quiet, identified first turn with an observed, complete hand."""
    hand = state.get("hand")
    return bool(
        state.get("match_id")
        and _round(state.get("local_seat_id")) in (1, 2)
        and _round((state.get("turn") or {}).get("active_player")) in (1, 2)
        and isinstance(hand, list)
        and hand
        and state.get("hand_complete") is True
        and state.get("hand_count") == len(hand)
        and _round(state.get("_log_summarized_at_gsid"), -1) < 0
        and not _decision_pending(state)
    )


class _EarlyOpeningRefresh(threading.Event):
    """Cancellation token for one experimental call. No immediate resume or repair calls."""


class GamePlanManager:
    """Owns the current :class:`GamePlan` and decides when to (re)form it.

    Cadence (2026-10-06: 139 plan calls in 1.8 h, 16 turns with 2-4 calls,
    because hand/graveyard/exile identities changed after nearly every action):
    plan our coming turn once during the opponent's turn, and re-form during a
    turn only when the board math flips the role or a lethal flag, the
    commander zone changes, the opponent adds a threat the plan was not
    written from (once per turn), the plan stalls, or no plan exists for this
    turn. Routine reforms wait for a moment with no decision pending, and
    mid-turn triggers (resumed after a decision, role flip) wait
    for the opponent's turn — except a genuine lethal flip, which replans the
    current turn at once (#223: waiting could cost the game).
    E5b: there is no time-based refresh at all — a plan whose board facts are
    unchanged is kept indefinitely; only a condition the plan itself named
    (``switch_if``, on its unsatisfied -> satisfied transition), a lost win
    route, a broken planned step, or one of the board-math flips above costs a
    call.
    Background requests are rate-limited, one at a time process-wide
    (:data:`STRATEGIC_LANE`), and a request for a turn that has already passed
    is cancelled and its plan discarded.
    """

    _REFRESH_INTERVAL_S = 15.0

    # After this many consecutive stalls on plan-advancing plays, force a
    # reform and tell the model its current line is unexecutable so it picks a
    # different one (fixes the write-only plan that re-emitted "Cast Rush of
    # Dread" for five turns while the executor never landed it).
    _STALL_REFORM_THRESHOLD = 3

    # Reform reasons that can wait until no decision is pending, so the plan
    # call does not share the server with the decision call it would delay.
    _ROUTINE_REASONS = frozenset(
        {
            "late plan refresh",
            "deck playbook changed",
            "new opposing permanent",
            "new opposing threat",
            "resumed after a decision",
            "switch_if met",
            "win route lost",
        }
    )
    # The reforms that may start during our own turn: without any plan, one is
    # worth more than one faster decision (2026-10-10 Brawl game); nor is a plan
    # whose attacker has died one (ledger #92).
    _OUR_TURN_REASONS = frozenset(
        {"first plan", "planned attacker gone", "removal board changed", "win route lost", "switch_if met"}
    )
    # A board-math role change between these two alone, with the lethal and
    # dead-soon flags unchanged, is noise (2026-10-07 replay: turn 6 went
    # aggressor -> race -> defender and turn 7 defender -> race on ordinary
    # snapshots; 38% of plan calls were such flips).
    _ROLE_NOISE = frozenset({"race", "defender"})

    # The strategic call runs in the background, at most once per turn side,
    # with a larger token/time budget than per-decision calls (12 s, 2048
    # tokens): 3000 tokens, 75 s, at HIGH reasoning effort.
    # 2026-10-06 17:45: unrestricted thinking on a ~34k-char prompt ran past 45 s
    # ("LLM streaming time budget exhausted") on the then single-lane gateway,
    # so the plan ran at low effort. 2026-10-10: the server has four slots and
    # priority scheduling, the per-decision calls stay at low effort, and the
    # prior plan keeps serving decisions while a slow reform runs, so this is
    # the one call that gets to think. Watch background.game_plan metrics
    # (reasoning_tokens, total_ms, status) after the change.
    # 2026-12-02: Gemma-4-31B's enable_thinking=True is binary ON/OFF (no native
    # low token cap), so mid-game boards regularly spend 2,000-3,500 tokens
    # reasoning before emitting ~350 JSON tokens. 2800 clipped 11/96 live calls
    # at finish_reason=length (0 chars); 5000 prevents truncation cleanly.
    _PLAN_MAX_TOKENS = 5000
    _PLAN_TIMEOUT_S = 75.0
    _PLAN_REASONING_EFFORT = "high"
    # #141/#223, 650ae555: even hosted "low" spent 45s reasoning without
    # producing a first plan. Seed the same validated schema without hidden
    # reasoning, then let normal opponent-turn refreshes think more deeply.
    _INITIAL_HOSTED_PLAN_TIMEOUT_S = 20.0
    # Some current engines still emit reasoning despite thinking=False. A
    # 512-token cap then left no final JSON (2026-11-08 Mac streak). Keep the
    # wall-clock bound, but leave room for reasoning plus the compact answer.
    _COMPACT_PLAN_MAX_TOKENS = 2048
    # Background plans are replaceable. Do not spend 18 of their 20 seconds
    # waiting behind another class, then launch a doomed 1.6-second repair.
    _PLAN_LANE_WAIT_S = 0.25
    _LANE_DEFERRED = "call deferred (background lane busy)"
    _DEFERRED_RETRY_S = 2.0
    _JSON_RETRY_MIN_RUN_S = 5.0
    # A reform younger than this yields to a decision call; an older one finishes.
    _YIELD_GRACE_S = 4.0
    # With no plan at all, a reform outlives its turn up to this long before it
    # is superseded (a normal first plan on a big Brawl prompt takes ~35 s).
    _FIRST_PLAN_PATIENCE_S = 45.0
    # In-flight reforms cancelled for an opposing threat, per turn (see
    # _supersede_for_threat_locked; the later ones only re-aim a fresh call).
    _MAX_THREAT_SUPERSEDES = 3

    def set_recent_actions_source(self, source: Callable[[], str] | None) -> None:
        """Where the reform reads what we did since the last plan (ActionPlanner.recent_decisions_text)."""
        self._recent_actions_source = source

    def set_playbook_source(self, source: Callable[[], Any] | None) -> None:
        """Where the reform reads the DeckPlaybook object (to render it without the rules the deck reference quotes)."""
        self._playbook_source = source

    def _seed_text(self, game_state: dict[str, Any]) -> str | None:
        """The playbook text for this reform: rendered without the rules already in the deck reference."""
        source = getattr(self, "_playbook_source", None)
        if callable(source):
            try:
                playbook = source()
                if playbook is not None and hasattr(playbook, "render"):
                    quoted = game_state.get("deck_rules_grp_ids") or ()
                    from arenamcp.deck_strategy import DeckPlaybook

                    if type(playbook) is DeckPlaybook:
                        return playbook.render(state=game_state, omit_oracle_for=quoted).strip() or None
                    return str(playbook.render(omit_oracle_for=quoted)).strip() or None
            except Exception as error:  # the seed string stands in
                logger.debug("playbook source failed: %s", error)
        if self._seed:  # a cached playbook beats the freshly computed profile
            return self._seed
        profile_seed = ""
        try:
            from arenamcp.deck_profile import profile_seed_for_state

            profile_seed = profile_seed_for_state(game_state)
        except Exception as error:  # the static seed stands in
            logger.debug("deck profile seed failed: %s", error)
        if profile_seed:
            return profile_seed
        return self._seed

    def _seed_parts(self, seed: str | None, game_state: dict[str, Any]) -> tuple[str, str]:
        """Split a playbook seed into (invariant core block, variable mechanism tail)."""
        if not seed:
            return "", ""
        source = getattr(self, "_playbook_source", None)
        if callable(source):
            try:
                from arenamcp.deck_strategy import DeckPlaybook

                book = source()
                if type(book) is DeckPlaybook:
                    quoted = game_state.get("deck_rules_grp_ids") or ()
                    fields, core = DeckPlaybook._render_lines(book, state=game_state, omit_oracle_for=quoted)
                    if (
                        type(fields) is list
                        and all(type(field) is str for field in fields)
                        and type(core) is set
                        and all(type(index) is int and 0 <= index < len(fields) for index in core)
                        and "\n".join(fields).strip() == seed.strip()
                    ):
                        core_text = "\n".join(field for index, field in enumerate(fields) if index in core)
                        tail_text = "\n".join(
                            field for index, field in enumerate(fields) if index not in core
                        )
                        return (
                            f"DECK PLAYBOOK / STRATEGY:\n{core_text}\n" if core_text else "",
                            tail_text,
                        )
            except Exception as error:
                logger.debug("playbook seed partition skipped: %s", error)
        return f"DECK PLAYBOOK / STRATEGY:\n{seed}\n", ""

    def _has_dedicated_strategic_hardware(self) -> bool:
        from arenamcp.match_context import dedicated_strategy_hardware

        return dedicated_strategy_hardware(self.separate_strategy_planning)

    def _hosted_shared_strategic_lane(self) -> bool:
        """True when hosted routing separates strategic/tactical aliases on a shared GPU."""
        force_preempt = os.environ.get("ARENAMCP_PREEMPT_GAME_PLAN", "").strip().lower()
        if force_preempt in ("1", "true", "yes", "on"):
            return False
        backend = getattr(self, "_backend", None)
        if backend is None:
            return False
        # Inspect the backend's class before calling _route_model_for_call_class so
        # unittest.mock.Mock backends do not record spurious mock_calls on typed fast paths.
        if callable(getattr(type(backend), "_route_model_for_call_class", None)):
            strategic_model = str(backend._route_model_for_call_class(self._CALL_CLASS) or "").strip().lower()
            tactical_model = str(backend._route_model_for_call_class("decision.plan") or "").strip().lower()
        else:
            raw_model = getattr(backend, "model", None)
            strategic_model = raw_model.strip().lower() if isinstance(raw_model, str) else ""
            tactical_model = strategic_model
        if not strategic_model:
            return False
        if strategic_model != tactical_model:
            return True
        return strategic_model in ("current", "current-strategic", "current-mtga-strategic")

    def _isolated_strategic_lane(self) -> bool:
        """True when background strategy should NOT be unconditionally preempted on decision start.

        Returns True for explicitly isolated strategic hardware (``separate_strategy_planning``
        or ``ARENAMCP_ISOLATED_STRATEGIC_GPU=1``) and for hosted shared-GPU aliases when no
        plan exists yet (protecting Turn 1-3 initial plan formation). Redundant mid-match
        reforms on shared hosted GPUs yield cleanly to live decisions in
        :meth:`yield_for_decision` / :meth:`cancel_in_flight_for_decision`.
        """
        if self._has_dedicated_strategic_hardware():
            return True
        if self._hosted_shared_strategic_lane():
            return self._plan is None
        return False

    def yield_for_decision(self) -> bool:
        """Cancel an in-flight reform so a per-decision call has the server to itself.

        The reform is re-requested at the next quiet moment ("resumed after a
        decision"), from the newer board. 2026-10-10 15:28: a 23 s high-effort
        reform overlapped the declare-blockers call, which then ran out its
        15 s budget and fell back to the safe-default blocks.

        Returns True when no reform is running alongside the decision (none was
        in flight, or the in-flight reform yielded), and False when an in-flight
        reform keeps running alongside the decision call.
        """
        with self._lock:
            if not self._inflight or self._inflight_cancel is None or self._inflight_cancel.is_set():
                return True
            if self._has_dedicated_strategic_hardware():
                return False  # Dedicated strategic hardware runs alongside live decisions.
            if isinstance(self._inflight_cancel, _EarlyOpeningRefresh):
                # Speculative work must never displace high-effort tactics.
                self._yield_locked("Early opening refresh yielded to a decision")
                return True
            # 2026-10-10 Brawl game: decisions came every few seconds on our turn
            # and every reform was cancelled before finishing (no plan by turn
            # 10). The first plan of a game is never cancelled: a plan is worth
            # more than one faster decision. With a plan in hand, a reform that
            # has already run a while is left to finish; only a fresh one steps
            # aside.
            if self._plan is None:
                logger.info("Game plan reform keeps running alongside a decision call: no plan exists yet")
                return False
            # 2026-10-19 match 41753907: the reform started at 09:02:24 for
            # Unflinching Courage (Dawnwing Marshal now 4/4 flying, trample,
            # lifelink) yielded to our first T7 decision 3 s later; the resume
            # waited for the opponent's turn, so T7 ran on a plan that said
            # "swing 4 unblocked". A reform whose snapshot has a threat the
            # current plan was not written from replaces a stale plan: it runs on.
            newer = board_changes(self._plan.basis, getattr(self, "_inflight_basis", None), threats_only=True)
            gone = plan_attackers_gone(self._plan, basis=getattr(self, "_inflight_basis", None) or None)
            if gone:
                newer = [*newer, f"{' and '.join(gone)} left our battlefield"]
            if newer:
                logger.info(
                    "Game plan reform keeps running alongside a decision call: the current plan predates %s",
                    "; ".join(newer),
                )
                return False
            started = getattr(self, "_inflight_started_at", None)
            running = time.monotonic() - float(started) if started else 0.0
            if running > self._YIELD_GRACE_S:
                logger.info("Game plan reform keeps running (%.0fs in) alongside a decision call", running)
                return False
            self._yield_locked(
                "Game plan reform yields to a decision call; it will be re-requested afterwards"
            )
            return True

    def _yield_locked(self, message: str) -> None:
        early_refresh = isinstance(self._inflight_cancel, _EarlyOpeningRefresh)
        logger.info("Early opening refresh yielded to a decision" if early_refresh else message)
        self._plan_cancels += 1
        self._plan_outcome = "yielded to a decision"
        self._abandon_inflight_locked("live_decision")
        # A yielded early call consumes the sole exception. Keep its cooldown.
        if not early_refresh:
            if self._plan is not None:
                self._resume_after_yield = True
            self._last_attempt_at = None

    def cancel_in_flight_for_decision(self) -> bool:
        """Preempt any in-flight background reform when a live decision begins.

        Unlike :meth:`yield_for_decision` (which lets initial, threat, or older
        reforms keep sharing the server), this unconditionally cancels active
        background game-plan work on single-slot backends (or when
        ``ARENAMCP_PREEMPT_GAME_PLAN=1``). On unified shared-GPU hosted aliases,
        initial plan formation (``self._plan is None``) is preserved while
        redundant mid-match refreshes yield cleanly to live decisions.
        """
        with self._lock:
            if not self._inflight or self._inflight_cancel is None or self._inflight_cancel.is_set():
                return True
            if self._has_dedicated_strategic_hardware():
                return False
            if isinstance(self._inflight_cancel, _EarlyOpeningRefresh):
                # Speculative work must never displace high-effort tactics.
                self._yield_locked("Early opening refresh yielded to a decision")
                return True
            if self._hosted_shared_strategic_lane() and self._plan is None:
                return False
            if self._hosted_shared_strategic_lane() and self._plan is not None:
                # Preserve threat-driven or nearly-complete reforms on hosted GPUs;
                # yield fresh redundant mid-match refreshes so tactical latency stays low.
                newer = board_changes(
                    self._plan.basis, getattr(self, "_inflight_basis", None), threats_only=True
                )
                gone = plan_attackers_gone(self._plan, basis=getattr(self, "_inflight_basis", None) or None)
                if gone:
                    newer = [*newer, f"{' and '.join(gone)} left our battlefield"]
                if newer:
                    return False
                started = getattr(self, "_inflight_started_at", None)
                running = time.monotonic() - float(started) if started else 0.0
                if running > self._YIELD_GRACE_S:
                    return False
            self._yield_locked("Game plan reform preempted by live decision; it will resume afterwards")
            return True

    def set_turn_decisions_source(self, source: Callable[[int], list[str]] | None) -> None:
        """Where the ledger reads one turn's decisions (ActionPlanner.decisions_for_turn)."""
        self._turn_decisions_source = source

    def ledger_payload(self) -> dict[str, Any]:
        """The ledger for bug reports: the rendered block plus per-turn entries."""
        return {
            "block": self._ledger.prompt_block(),
            "lessons": self._ledger.lessons(),
            "turns": [
                {
                    "turn": e.turn,
                    "ours": e.ours,
                    "role": e.role,
                    "plan_formed": e.plan_formed,
                    "planned": e.planned,
                    "upkeep": e.upkeep,
                    "did": list(e.did),
                    "start": dict(e.start),
                    "end": dict(e.end),
                }
                for e in self._ledger.entries
            ],
        }

    @staticmethod
    def _is_mid_turn_start(game_state: dict[str, Any], turn: int) -> bool:
        """True when ``turn`` is first observed after a mid-turn reload (combat/post-combat or turn plays already made)."""
        if turn <= 1 or not isinstance(game_state, dict):
            return False
        turn_info = game_state.get("turn") or {}
        phase = str(turn_info.get("phase") or "")
        step = str(turn_info.get("step") or "")
        if phase in ("Phase_Combat", "Combat", "Phase_Main2", "Main2", "Phase_Ending", "Ending"):
            return True
        if step in (
            "Step_BeginCombat",
            "Step_DeclareAttack",
            "Step_DeclareBlock",
            "Step_CombatDamage",
            "Step_EndCombat",
            "Step_End",
            "Step_Cleanup",
            "BeginCombat",
            "DeclareAttack",
            "DeclareBlock",
            "CombatDamage",
            "EndCombat",
            "End",
        ):
            return True
        if int(turn_info.get("lands_played_this_turn") or turn_info.get("land_played_this_turn") or 0) > 0:
            return True
        if any(
            isinstance(a, dict) and int(a.get("turn") or 0) == turn
            for a in (game_state.get("action_history") or [])
        ):
            return True
        if any(
            isinstance(d, dict) and int(d.get("turn") or 0) == turn
            for d in (game_state.get("damage_events") or [])
        ):
            return True
        active = turn_info.get("active_player")
        if active is not None and any(
            isinstance(c, dict)
            and c.get("controller_seat_id") == active
            and (c.get("is_attacking") or c.get("is_tapped"))
            for c in (game_state.get("battlefield") or [])
        ):
            return True
        return False

    def _ledger_turn_started(self, game_state: dict[str, Any], turn: int) -> None:
        """Close the previous turn and open ``turn`` in the ledger (caller holds the lock; never raises)."""
        try:
            from arenamcp.board_assessment import assess
            from arenamcp.plan_ledger import snapshot_from_assessment

            assessment = assess(game_state)
            mid_turn = not self._ledger.entries and self._is_mid_turn_start(game_state, turn)
            source = self._turn_decisions_source
            decisions_cb = None
            if callable(source):

                def decisions_cb(closed_turn: int) -> list[str]:
                    try:
                        return list(source(closed_turn, game_state) or [])
                    except TypeError:
                        return list(source(closed_turn) or [])

            self._ledger.turn_started(
                turn,
                ours=bool(getattr(assessment, "our_turn", self._our_turn(game_state))),
                snapshot=snapshot_from_assessment(assessment),
                role=str(getattr(assessment, "role", "") or ""),
                plan=self._plan,
                upkeep=self._upkeep_ledger_note(),
                decisions_for_turn=decisions_cb,
                mid_turn=mid_turn,
            )
        except Exception as error:
            logger.debug("match ledger skipped for turn %s: %s", turn, error)

    def _upkeep_ledger_note(self) -> str:
        """One-line structured-upkeep summary for the ledger entry (never raises).

        Rendered from the code-owned upkeep snapshot — live route status and
        piece zones, lost engine pieces, upcoming steps — so the per-turn
        ledger shows what the plan still had to work with when the turn began.
        """
        try:
            plan = self._plan
            if plan is None:
                return ""
            bits: list[str] = []
            route_state = plan.route_state or {}
            status = str(route_state.get("status") or "")
            pieces = route_state.get("pieces") or {}
            if status:
                detail = ", ".join(f"{name} {zone}" for name, zone in pieces.items())
                bits.append(f"route {status}" + (f" ({detail})" if detail else ""))
            engines = plan.engines or {}
            lost = [str(name) for name in engines.get("lost") or []]
            if lost:
                bits.append("engines lost: " + ", ".join(lost))
            steps = [str(step) for step in (plan.next_steps or [])[:2]]
            if steps:
                bits.append("next: " + " | ".join(steps))
            return "; ".join(bits)
        except Exception as error:
            logger.debug("upkeep ledger note skipped: %s", error)
            return ""

    _CALL_CLASS = "background.game_plan"

    def __init__(
        self, backend: Any, timeout: float | None = None, *, separate_strategy_planning: bool = False
    ):
        self._backend = backend
        self.separate_strategy_planning = separate_strategy_planning
        self._timeout = self._PLAN_TIMEOUT_S if timeout is None else timeout
        self._plan: GamePlan | None = None
        self._seed: str | None = None  # deck archetype summary, if available
        self._last_sig: tuple | None = None
        self._last_reform_turn: int = -1
        # Execution-feedback: stalls since the last reform + the last thing that
        # couldn't be executed, so the next reform avoids the stuck line.
        self._stall_count: int = 0
        self._stall_hint: str = ""
        self._lock = threading.RLock()
        self._generation = 0
        self._match_id: str | None = None
        # Keep the last confirmed exit across resets. The final board can be
        # read again during navigation, or arrive after the next game starts.
        self._finished_game: tuple[str, int | None] | None = None
        self._game_number = 0
        self._opening_timing: _OpeningTiming | None = None
        self._expired_opening: tuple[str, int, int, int] | None = None
        self.opening_window_current: Callable[[dict[str, Any]], bool] | None = None
        self._observed_turn = 0
        # The match ledger (plan_ledger.py): per-turn plan step, decisions and
        # board swing, fed to every reform. Decisions come from the planner
        # through set_turn_decisions_source.
        self._ledger = PlanLedger()
        self._opponent_read = OpponentRead()
        self._turn_decisions_source: Callable[[int], list[str]] | None = None
        # Plan status for the sidebar and the log: what the last reform attempt
        # did ("ok", "yielded to a decision", "superseded", "no usable plan",
        # "call failed", "arrived late"), how many attempts and cancels this
        # game, and the turn the missing-plan warning was last logged for.
        self._plan_outcome = ""
        self._plan_attempts = 0
        self._plan_cancels = 0
        self._no_plan_warned_turn = 0
        # Why the last _reform returned no plan ("" when cancelled or ok), and,
        # while a plan is kept after a failed reform, (turn of the failure,
        # why): decision prompts then flag the kept plan as not refreshed.
        self._reform_failure = ""
        self._refresh_failed: tuple[int, str] | None = None
        self._last_seed: str | None = None
        self._inflight = False
        self._last_attempt_at: float | None = None
        # Board-math role/lethal flags and commander zone at the last reform
        # (see _strategic_key); a change re-forms the plan mid-turn.
        self._inflight_key = None
        self._reload_lethal_unchecked = False
        self._last_lethal_attempt = None
        self._last_key: tuple | None = None
        # The in-flight background reform: its cancel event, its strategic-lane
        # token and the turn its plan is for ("T"). Cancelled once that turn
        # has passed.
        self._inflight_cancel: threading.Event | None = None
        self._inflight_lane: object | None = None
        self._inflight_plan_turn = 0
        # The opposing board (board_basis) in the in-flight reform's snapshot and
        # at the last observe. A threat the in-flight snapshot lacks supersedes
        # it on the opponent's turn; one it has that the current plan lacks keeps
        # it running alongside decisions. One threat-driven reform per turn (a
        # fresh one may be re-aimed at a burst: (turn, supersedes that turn)).
        self._inflight_basis: dict = {}
        self._live_basis: dict = {}
        self._threat_turn = 0
        self._threat_superseded_turn = 0
        self._threat_supersedes: tuple[int, int] = (0, 0)
        self._consecutive_supersedes = 0
        self._consecutive_failures = 0
        # The opponent-trick table service (None: TrickTableService.shared();
        # tests inject their own) and its telemetry: the last 'Trick risk'
        # line's (match, turn, step), that turn's predicted p_any, and the
        # stack/graveyard ids at the last observe, for 'Trick observed'.
        self.trick_service: Any = None
        self._trick_logged: tuple | None = None
        self._trick_predicted: tuple | None = None
        self._trick_seen: tuple | None = None
        # E5b: switch_if persistence. ``_switch_active`` holds the clauses that
        # were satisfied at the last check; ``_switch_pending`` holds satisfied
        # clauses that have not yet caused a reform. A clause fires on its
        # unsatisfied -> satisfied transition only, so a condition that stays
        # true never repeats the model call it already caused.
        self._switch_active: set[str] = set()
        self._switch_pending: set[str] = set()
        self._last_dead_soon_turn: int = -99
        self._suppressed_threat_turn: int = -99
        # Precise change text carried into the update request ("" = fresh plan).
        self._reform_change_detail = ""

    # ----- lifecycle -------------------------------------------------------
    def reset(self) -> None:
        """Clear all per-game state (call at the start of a new match)."""
        with self._lock:
            self._abandon_inflight_locked("match_reset")
            self._generation += 1
            self._inflight_key = None
            self._reload_lethal_unchecked = False
            self._last_lethal_attempt = None
            self._last_key = None
            self._plan = None
            self._seed = None
            self._last_seed = None
            self._last_sig = None
            self._upkeep_key = None
            self._last_reform_turn = -1
            self._last_dead_soon_turn = -99
            self._suppressed_threat_turn = -99
            self._stall_count = 0
            self._stall_hint = ""
            self._match_id = None
            self._game_number = 0
            self._opening_timing = None
            self._expired_opening = None
            self._observed_turn = 0
            self._ledger.reset()
            self._opponent_read = OpponentRead()
            self._plan_outcome = ""
            self._plan_attempts = 0
            self._plan_cancels = 0
            self._no_plan_warned_turn = 0
            self._refresh_failed = None
            self._last_attempt_at = None
            self._inflight_basis = {}
            self._live_basis = {}
            self._threat_turn = 0
            self._threat_superseded_turn = 0
            self._threat_supersedes = (0, 0)
            self._consecutive_supersedes = 0
            self._consecutive_failures = 0
            self._switch_active = set()
            self._switch_pending = set()
            self._reform_change_detail = ""
            self._trick_logged = None
            self._trick_predicted = None
            self._trick_seen = None

    def close_opening_observation(self) -> None:
        """Record a busy snapshot even when normal planning skips that poll."""
        with self._lock:
            if self._opening_timing is not None:
                self._opening_timing.close_shadow_window()

    def finish_game(self, match_id: str | None, game_number: int | None, *, confirmed: bool = True) -> None:
        """Cancel only this game's work. A completed room covers the whole match."""
        if not match_id:
            return
        if game_number is not None:
            game_number = _round(game_number) or 1
        with self._lock:
            if self._match_id and match_id != self._match_id:
                return
            if game_number and self._game_number and game_number != self._game_number:
                return
            if not confirmed:
                # A single terminal poll may be transient. Retain the opening
                # evidence and let a later live poll resume normal cadence.
                self.close_opening_observation()
                self._abandon_inflight_locked("match_reset")
                return
            if self._finished_game and self._finished_game[0] == match_id:
                previous = self._finished_game[1]
                if previous is None or (game_number and game_number <= previous):
                    return
            self._finished_game = (match_id, game_number)
            self.reset()

    def observe(self, game_state: dict[str, Any]) -> bool:
        """Invalidate old-match plans and return False for a finished game.

        Also starts loading the match's opponent-trick table (non-blocking)
        and writes the trick telemetry (:meth:`_observe_tricks`).
        """
        match_id = game_state.get("match_id")
        game_number = _round(game_state.get("game_number"))
        turn = _round((game_state.get("turn") or {}).get("turn_number"))
        with self._lock:
            if game_state.get("game_over") or game_state.get("match_ended"):
                self.finish_game(match_id, game_number or 1, confirmed=False)
                return False
            if self._finished_game and self._finished_game[0] == match_id:
                ended = self._finished_game[1]
                if ended is None or game_number <= ended:
                    return False
            if (
                (match_id and self._match_id and match_id != self._match_id)
                or (game_number and self._game_number and game_number != self._game_number)
                or 0 < turn < self._observed_turn
            ):
                self.reset()
            timing = self._opening_timing
            if (
                timing is not None
                and "shadow_quiet_ms" in timing.marks
                and "shadow_closed_ms" not in timing.marks
                and not self._quiet_opening_window(game_state)
            ):
                timing.close_shadow_window()
            pending = self._inflight_cancel
            if isinstance(pending, _EarlyOpeningRefresh) and not self._quiet_opening_window(game_state):
                # Quiet time is over, even if context is still being built.
                # Discard late replies and retain the ordinary cooldown.
                self._plan_cancels += 1
                self._plan_outcome = "opening window closed"
                self._abandon_inflight_locked("opening_window_closed")
            if match_id:
                self._match_id = match_id
            if game_number:
                self._game_number = game_number
            if (
                turn == 1
                and self._opening_timing is None
                and not self._plan_attempts
                and self._plan is None
                and not game_state.get("game_over")
                and not game_state.get("stack")
                and _settled_opening(game_state)
                and not _opening_hand_pending(game_state)
            ):
                self._opening_timing = _OpeningTiming(self._our_turn(game_state))
            if turn > self._observed_turn:
                # Refresh the structured upkeep snapshot BEFORE the ledger
                # captures it: a new turn's entry must describe the board as it
                # stands now (e.g. an engine destroyed since the last
                # observation), not the stale snapshot from the previous turn.
                try:
                    self._refresh_upkeep_state_locked(game_state)
                except Exception as error:  # pragma: no cover - defensive
                    logger.debug("plan upkeep refresh before ledger skipped: %s", error)
                self._ledger_turn_started(game_state, turn)
            self._observed_turn = max(turn, self._observed_turn)
            try:
                self._live_basis = board_basis(game_state)
            except Exception as error:  # the board comparison is advisory
                logger.debug("board basis unavailable: %s", error)
            # E5: keep one plan per match — mutate it in code instead of
            # reforming. Role flips and commander events are folded into the
            # kept plan here; only substantive changes reach _should_reform.
            try:
                self._plan_upkeep_locked(game_state)
            except Exception as error:  # upkeep is advisory, never fatal
                logger.debug("game plan upkeep skipped: %s", error)
            try:
                self._opponent_read.observe_posture(game_state)
            except Exception as error:  # posture tracking is advisory
                logger.debug("opponent posture observe skipped: %s", error)
            self._observe_tricks(game_state, turn)
            return True

    def _plan_upkeep_locked(self, game_state: dict) -> None:
        """Fold role flips and commander events into the kept plan (E5).

        Caller holds the lock; advisory only, never raises. Runs on every
        observe(): each change is recorded once, against the last key seen,
        and the plan itself is mutated — no reform, no model call.
        """
        if self._plan is None or self._plan.is_empty():
            return
        # Structured upkeep (E5a): recompute the live route / engine /
        # next-step snapshot from the real board on every observation —
        # code-owned, never written by the model.
        self._refresh_upkeep_state_locked(game_state)
        key = self._strategic_key(game_state)
        seen = getattr(self, "_upkeep_key", None)
        self._upkeep_key = key
        if key is None or seen is None or seen == key or len(seen) < 3 or len(key) < 3:
            return
        turn = _round((game_state.get("turn") or {}).get("turn_number"))
        # Commander zone / recast: keep the strategy, log the event.
        # Strategic-key layout: (facts, command-zone identities, cast counts,
        # opposing engines) — see _strategic_key. When the fold lands, advance
        # the reform baseline to the folded key: that is what suppresses the
        # commander-change reform in _should_reform. A failed fold leaves the
        # baseline untouched, so the change surfaces as a reform instead of
        # vanishing silently (E5b).
        if self._record_commander_update((seen[1], seen[2]), (key[1], key[2]), turn):
            # Advance only the COMMANDER components of the reform baseline.
            # Overwriting the whole key here masked a lethal/role/engine fact
            # that changed in the same observation: lethal+tax kept the old
            # plan with one call while lethal alone correctly re-planned.
            last = self._last_key
            if last is not None:
                self._last_key = (
                    last[0],
                    key[1],
                    key[2],
                    last[3] if len(last) > 3 else frozenset(),
                )
        # Role flip: update the kept plan's role in place. The entry records
        # the flip as the assessment saw it (previous key role -> new), since
        # validation may have left plan.role on a coarser value. A missing or
        # failed assessment yields no role at all — never a literal "none"
        # that would overwrite a valid role.
        old_role = _role_word(seen[0][0] if isinstance(seen[0], tuple) else seen[0])
        new_role = _role_word(key[0][0] if isinstance(key[0], tuple) else key[0])
        if new_role and new_role != old_role:
            self._apply_role_update(new_role, "board assessment", turn, old_role=old_role)

    def _update_plan_synergies_locked(self, plan: GamePlan, game_state: dict) -> None:
        """Compute live/1-step synergies and active matchup switches deterministically from study/board."""
        source = getattr(self, "_playbook_source", None)
        if not callable(source) or not isinstance(game_state, dict):
            return
        try:
            book = source()
        except Exception:
            return
        if book is None or not isinstance(getattr(book, "data", None), dict):
            plan.live_synergies = []
            plan.one_step_synergies = []
            plan.active_switches = []
            plan.applied_directives = []
            return
        try:
            from arenamcp.synergy_tracker import entries_from_playbook, evaluate_synergies

            selected = None
            active_fn = getattr(book, "active_user_directives", None)
            if callable(active_fn):
                stable_dirs, triggered_dirs = active_fn(game_state)
                selected = stable_dirs + triggered_dirs
                plan.applied_directives = [
                    {"id": str(d.get("id") or ""), "title": str(d.get("title") or "")}
                    for d in selected
                    if isinstance(d, dict) and d.get("title")
                ]
            else:
                plan.applied_directives = []

            entries = entries_from_playbook(
                book, deck_cards=game_state.get("deck_cards") or (), state=game_state, directives=selected
            )
            if entries:
                snap = evaluate_synergies(entries, game_state, catalog=getattr(book, "catalog", None))
                plan.live_synergies = [dict(x) for x in snap.live]
                plan.one_step_synergies = [dict(x) for x in snap.one_step_away]
            else:
                plan.live_synergies = []
                plan.one_step_synergies = []
            chapters = book.data.get("study_chapters")
            switches = chapters.get("switches") if isinstance(chapters, dict) else None
            if isinstance(switches, dict):
                from arenamcp.opponent_read import match_deck_switches

                active = set(game_state.get("active_threat_classes") or ())
                active.update(self._opponent_read.active_matchup_classes(game_state))
                ctx_text = " ".join(filter(None, [plan.threat, plan.role_reason, *plan.lessons]))
                matched = match_deck_switches(switches, game_state, active, context_text=ctx_text)
                resolve_names = getattr(book, "resolve_switch_card_names", None)
                active_list: list[dict] = []
                for tc in matched:
                    sw = switches.get(tc)
                    if not isinstance(sw, dict):
                        continue
                    row = {"threat_class": tc, **sw}
                    if callable(resolve_names):
                        row["prioritize_names"] = resolve_names(sw.get("prioritize"))
                        row["hold_up_names"] = resolve_names(sw.get("hold_up"))
                        row["trim_or_delay_names"] = resolve_names(sw.get("trim_or_delay"))
                    active_list.append(row)
                plan.active_switches = active_list
            else:
                plan.active_switches = []
        except Exception as error:
            logger.debug("plan synergy update skipped: %s", error)

    def _refresh_upkeep_state_locked(self, game_state: dict) -> None:
        """Recompute the structured upkeep snapshot from the live board.

        Caller holds the lock; advisory only, never raises. The snapshot is
        derived purely from game state and the plan's own commitments — no
        model call, no reform.
        """
        plan = self._plan
        if plan is None:
            return
        try:
            snapshot = compute_upkeep(plan, game_state)
        except Exception as error:
            logger.debug("plan upkeep snapshot skipped: %s", error)
            return
        plan.route_state = snapshot["route_state"]
        plan.engines = snapshot["engines"]
        plan.next_steps = snapshot["next_steps"]
        self._update_plan_synergies_locked(plan, game_state)

    def _tricks(self) -> Any:
        """The opponent-trick table service, or None when it can't be had."""
        if self.trick_service is not None:
            return self.trick_service
        try:
            from arenamcp.opponent_tricks import TrickTableService

            return TrickTableService.shared()
        except Exception as error:
            logger.debug("trick table service unavailable: %s", error)
            return None

    def _observe_tricks(self, game_state: dict[str, Any], turn: int) -> None:
        """Trick telemetry, advisory only (caller holds the lock; never raises).

        * ``ensure_for_state``: loads or builds the set's table off-thread.
        * 'Trick risk (turn N, step): p_any=..., verdict=...' once per turn and
          step, at DeclareAttack and DeclareBlock.
        * 'Trick observed: <name> (predicted p_any=...)' when the opponent's
          stack (or, after a combat snapshot this turn, graveyard) gains an
          instant-speed card during combat.
        """
        try:
            service = self._tricks()
            if service is None or not isinstance(game_state, dict):
                return
            try:
                service.ensure_for_state(game_state)
            except Exception as error:  # a loader failure must not stop the telemetry
                logger.debug("trick table loading skipped: %s", error)
            from arenamcp.board_model import canonical_phase_step
            from arenamcp.opponent_tricks import observed_tricks

            phase, step = canonical_phase_step(game_state.get("turn") or {})
            match = self._match_id
            seen = self._trick_seen
            if phase == "Phase_Combat" and seen is not None and seen[0] == (match, turn):
                # Before this turn's first combat snapshot, only what is on the stack now is new in combat.
                current = game_state if seen[1] == "Phase_Combat" else dict(game_state, graveyard=[])
                predicted = self._trick_predicted
                p_any = f"{predicted[2]:.3f}" if predicted and predicted[:2] == (match, turn) else "n/a"
                for name in observed_tricks(seen[2], current):
                    logger.info("Trick observed: %s (predicted p_any=%s)", name, p_any)
            self._trick_seen = (
                (match, turn),
                phase,
                {
                    zone: [
                        {"instance_id": c.get("instance_id"), "name": c.get("name")}
                        for c in game_state.get(zone) or []
                        if isinstance(c, dict)
                    ]
                    for zone in ("stack", "graveyard")
                },
            )
            logged = (match, turn, step)
            if step not in ("Step_DeclareAttack", "Step_DeclareBlock") or self._trick_logged == logged:
                return
            risk = opponent_interaction(game_state, service)
            if risk is None or not risk.known:
                return
            self._trick_logged = logged
            self._trick_predicted = (match, turn, risk.p_any)
            logger.info(
                "Trick risk (turn %d, %s): p_any=%.3f, verdict=%s | %s",
                turn,
                step.removeprefix("Step_"),
                risk.p_any,
                risk.verdict_line(),
                risk.summary(),
            )
        except Exception as error:
            logger.debug("trick telemetry skipped: %s", error)

    def note_stall(self, what: str) -> None:
        """Record that a plan-advancing play could not be executed.

        Called by the tactical coach when it has to auto_respond/escape/pause on a
        decision the plan wanted. Enough of these forces the next reform to pick
        a different, executable line rather than re-emitting the stuck plan.
        """
        with self._lock:
            self._stall_count += 1
            if what:
                self._stall_hint = what.strip()

    def seed(self, deck_strategy: str | None) -> None:
        """Store the static deck archetype summary used to seed the first plan."""
        with self._lock:
            self._seed = (
                deck_strategy.strip() if isinstance(deck_strategy, str) and deck_strategy.strip() else None
            )

    def invalidate_for_strategy_update(self) -> None:
        """Clear reform cooldown/signature so a live strategy edit takes effect immediately."""
        with self._lock:
            self._last_sig = None
            self._last_attempt_at = None
            self._last_seed = None
            if self._plan is not None and isinstance(self._last_state, dict):
                self._update_plan_synergies_locked(self._plan, self._last_state)

    def export_for_reload(self) -> dict:
        """Retain strategy, not pending actions or an in-flight model request."""
        from dataclasses import asdict

        with self._lock:
            return {
                "plan": asdict(self._plan) if self._plan else None,
                "seed": self._seed,
                "last_sig": self._last_sig,
                "last_key": list(self._last_key[:3]) + [sorted(self._last_key[3])]
                if self._last_key
                else None,
                "reload_lethal_unchecked": self._reload_lethal_unchecked,
                "switch_active": sorted(self._switch_active),
                "switch_pending": sorted(self._switch_pending),
                "last_reform_turn": self._last_reform_turn,
            }

    def restore_after_reload(self, saved: dict, state: dict) -> None:
        """Restore a validated same-match handoff without an extra model call."""

        def freeze(value):
            return tuple(freeze(item) for item in value) if isinstance(value, list) else value

        with self._lock:
            if not self.observe(state):
                return
            raw_plan = saved.get("plan")
            if isinstance(raw_plan, dict):
                self._plan = GamePlan(
                    **{key: value for key, value in raw_plan.items() if key in GamePlan.__dataclass_fields__}
                )
            self.seed(saved.get("seed"))
            self._last_seed = self._seed
            self._last_sig = freeze(saved.get("last_sig"))
            saved_key = saved.get("last_key")
            if isinstance(saved_key, (list, tuple)) and len(saved_key) == 4:
                self._last_key = (*freeze(list(saved_key[:3])), frozenset(saved_key[3]))
                self._reload_lethal_unchecked = bool(saved.get("reload_lethal_unchecked"))
            else:
                # Preserve the same-match plan and signature from older engines.
                # Current threats and switch conditions are still checked. A
                # visible lethal has no historical baseline and merits one
                # immediate check before trusting the restored strategy.
                self._last_key = self._strategic_key(state)
                self._reload_lethal_unchecked = True
            self._upkeep_key = self._last_key
            self._switch_active = set(saved.get("switch_active") or [])
            self._switch_pending = set(saved.get("switch_pending") or [])
            self._last_reform_turn = saved.get("last_reform_turn", -1)
            self._last_attempt_at = time.monotonic()

    def _snapshot_plan_locked(self) -> tuple[GamePlan | None, Any]:
        """Return a thread-safe shallow snapshot of the active plan and failure note."""
        plan = self._plan
        if plan is not None:
            plan = replace(
                plan,
                live_synergies=list(plan.live_synergies),
                one_step_synergies=list(plan.one_step_synergies),
                active_switches=list(plan.active_switches),
            )
        return plan, getattr(self, "_refresh_failed", None)

    @property
    def current(self) -> GamePlan | None:
        return self._plan

    def plan_text(self) -> str:
        """Planner-prompt block for the current plan ("" if none yet), flagged when its re-plan failed."""
        with self._lock:
            plan, refresh_failed = self._snapshot_plan_locked()
        if not plan:
            return ""
        refresh = plan_refresh_note(plan, refresh_failed)
        return plan.as_planner_block() + (f"\n{refresh}" if refresh else "")

    def coach_intro(self) -> str:
        plan = self._plan
        return plan.as_coach_intro() if plan else ""

    def current_step(self, state):
        """Only the installed step for this match and turn can reserve an activation."""
        plan = self._plan
        if not plan or not self._match_id or state.get("match_id") != self._match_id:
            return None
        if self._game_number and _round(state.get("game_number")) not in (0, self._game_number):
            return None
        phase = str((state.get("turn") or {}).get("phase")).lower().removeprefix("phase_")
        if removal_board_changed(plan, state) or (
            phase == "main2" and plan_board_changes(plan, state, threats_only=True)
        ):
            return None
        step = plan.step_for((state.get("turn") or {}).get("turn_number"))
        if step is None:
            return None
        # When the board changed or a planned attacker left since the plan was
        # formed, strategy_block already tells the model to re-check attacks.
        # Drop the stale attack string here so sync_turn_plan_from_game_plan
        # does not keep has_pending_attack_intent() True and overrule an
        # explicit model hold (2026-11-22 match 639f4fba T15).
        if step.get("attack") and (plan_board_changes(plan, state) or plan_attackers_gone(plan, state)):
            step = {**step, "attack": ""}
        return step

    def strategy_block(
        self,
        game_state: dict[str, Any] | None,
        *,
        with_lines: bool = True,
        opening_timing: dict | None = None,
    ) -> str:
        """Fresh ROLE + this turn + facts for ``game_state``, then the plan spine.

        Adds the opponent's instant-speed interaction verdict (no card names)
        when the match's trick table is loaded. ``with_lines=False`` leaves out
        the search's LINES line (the typed decision prompt shows it above its
        options; the coach prompt keeps it).
        """
        from arenamcp.board_assessment import assess

        state = game_state if isinstance(game_state, dict) else None
        with self._lock:
            if self._plan is not None and state is not None:
                self._update_plan_synergies_locked(self._plan, state)
            plan, refresh_failed = self._snapshot_plan_locked()
            # Sample under the same lock as the prompt's plan, even when it
            # is absent. A response arriving during rendering is too late.
            if (
                opening_timing is not None
                and self._opening_timing is not None
                and state
                and state.get("match_id") == self._match_id
                and _round(state.get("game_number")) == self._game_number
            ):
                opening_timing.update(self._opening_timing.snapshot())
        assessment = assess(state) if state is not None else None
        risk = opponent_interaction(state, self._tricks()) if state is not None else None
        verdict = risk.verdict_line() if risk is not None and risk.known else ""
        posture_lines: tuple[str, ...] = ()
        if state is not None:
            try:
                posture = self._opponent_read.opponent_posture(state, trick=risk)
                include_inter = not bool(verdict) or (
                    bool(posture.pass_signals) and (risk is None or not risk.known or risk.p_any >= 0.10)
                )
                posture_lines = posture.constraint_lines(
                    assessment,
                    include_interaction=include_inter,
                )
            except Exception as error:
                logger.debug("adversarial posture unavailable: %s", error)
        from arenamcp.damage_decisions import strategy_facts
        from arenamcp.loyalty_removal import loyalty_strategy_context

        extra = "\n".join(
            filter(
                None,
                (
                    strategy_facts(state) if state else "",
                    *posture_lines,
                    f"  OPP INTERACTION: {verdict}" if verdict else "",
                    self._opponent_read.plan_block(state),
                    loyalty_strategy_context(state) if state else "",
                ),
            )
        )
        block = compose_strategy_block(
            assessment,
            plan,
            extra_facts=extra,
            state=state,
            with_lines=with_lines,
            refresh_failed=refresh_failed,
        )
        # The ledger's deterministic lessons reach every tactical prompt at
        # once, not only after the next reform echoes them into the plan.
        lessons = [item for item in self._ledger.lessons() if item not in (plan.lessons if plan else ())]
        if lessons:
            block += "\n" + "\n".join(f"  Ledger this match: {item}" for item in lessons)
        return block

    def plan_status(self, game_state: dict[str, Any] | None = None) -> dict[str, Any]:
        """Whether a plan exists, how old it is, and what the last reform attempt did (for the sidebar)."""
        turn = (
            _round(((game_state or {}).get("turn") or {}).get("turn_number"))
            if isinstance(game_state, dict)
            else 0
        )
        with self._lock:
            plan = self._plan
            inflight = bool(self._inflight)
            started = getattr(self, "_inflight_started_at", None)
            running = round(time.monotonic() - float(started)) if inflight and started else 0
            lifecycle = (
                "ready"
                if plan is not None
                else ("forming" if inflight else ("failed" if self._plan_outcome else "never_scheduled"))
            )
            status: dict[str, Any] = {
                "state": "ready" if plan is not None else ("forming" if inflight else "none"),
                "lifecycle": lifecycle,
                "turn_formed": plan.turn_formed if plan is not None else 0,
                "age_turns": max(0, turn - plan.turn_formed) if plan is not None and turn else 0,
                "inflight": inflight,
                "inflight_s": running,
                "inflight_for_turn": self._inflight_plan_turn if inflight else 0,
                "last_outcome": self._plan_outcome,
                "attempts": self._plan_attempts,
                "cancels": self._plan_cancels,
                "effort": plan.effort if plan is not None else "",
            }
            if plan is not None and plan.objective_only:
                status["state"] = status["lifecycle"] = "objective_only"
            if plan is None and turn >= 3 and self._no_plan_warned_turn != turn:
                self._no_plan_warned_turn = turn
                last_label = self._plan_outcome or (
                    "in flight" if inflight else ("started" if self._plan_attempts > 0 else "never attempted")
                )
                # While attempt #1 is actively running within normal strategic latency,
                # log at INFO rather than WARNING so routine early-turn formation isn't
                # conflated with a stalled or failed game-plan loop.
                log_fn = (
                    logger.info if (inflight and not self._plan_outcome and running < 25) else logger.warning
                )
                log_fn(
                    "No game plan on turn %d (%d attempts, %d cancelled; last: %s; reform %s)",
                    turn,
                    self._plan_attempts,
                    self._plan_cancels,
                    last_label,
                    f"running {running}s" if inflight else "not running",
                )
        return status

    def ui_payload(self, game_state: dict[str, Any] | None = None) -> dict[str, Any]:
        """Plan payload for the desktop plan card, with current board facts.

        Facts (role, clocks, flags, board-math lookahead) are recomputed from
        ``game_state`` so the card shows "behind on board" before the first
        model plan arrives; ``{}`` when there is neither a plan nor a board.
        """
        with self._lock:
            if self._plan is not None and isinstance(game_state, dict):
                self._update_plan_synergies_locked(self._plan, game_state)
            payload: dict[str, Any] = dict(self._plan.as_payload()) if self._plan else {}
            # Never pair an earlier objective with a newer plan's ready flag.
            payload["plan_status"] = self.plan_status(game_state)
        if isinstance(game_state, dict):
            try:
                from arenamcp.board_assessment import assess

                assessment = assess(game_state)
            except Exception as error:
                logger.debug("game-plan facts unavailable: %s", error)
                assessment = None
            if assessment is not None:
                payload["facts"] = assessment.as_payload()
                try:
                    from arenamcp import coaching_hooks
                    from arenamcp.outlook import outlook

                    now = outlook(assessment)
                    if now and not now.get("stack_threat") and now.get("label") in ("behind", "losing"):
                        outs_provider = coaching_hooks.get_outlook_outs_provider()
                        if outs_provider is not None:
                            try:
                                provided = outs_provider(game_state)
                                if isinstance(provided, list):
                                    extra_outs = [str(item).strip() for item in provided if str(item).strip()]
                                    now = outlook(assessment, outs=extra_outs)
                            except Exception:
                                pass
                    if now and now.get("stack_threat"):
                        # The current card gets a new snapshot key. Do not certify
                        # a retained plan or a combat-only win under that key while
                        # the stack can end the game. Keep the manager intact.
                        warning = (now.get("why") or ["Unresolved threat on the stack"])[0]
                        facts = payload["facts"]
                        return {
                            "outlook": {**now, "trend": []},
                            "facts": {
                                **{
                                    k: facts[k]
                                    for k in ("oracle_stack_threat", "our_life", "opp_life")
                                    if k in facts
                                },
                                "role": "Stack threat",
                                "role_reason": warning,
                            },
                            "threat": warning,
                        }
                    trend = self._ledger.outlook_trend()
                    if now:
                        payload["outlook"] = {**now, "trend": trend[-6:]}
                except Exception as error:
                    logger.debug("outlook unavailable: %s", error)
                payload.setdefault("role", assessment.role)
                if not payload.get("role"):
                    payload["role"] = assessment.role
                if not payload.get("role_reason"):
                    payload["role_reason"] = assessment.role_reason
                # The trick estimate for the card (card names allowed there).
                risk = opponent_interaction(game_state, self._tricks())
                if risk is not None and risk.known:
                    payload["opp_interaction"] = risk.as_payload()
        entries = self._ledger.entries
        if entries:
            payload["ledger"] = {
                "lessons": self._ledger.lessons(),
                "turns": [e.line().strip().lstrip("- ").strip() for e in entries[-4:]],
            }
        return payload

    # ----- reform decision -------------------------------------------------
    def _early_opening_refresh(self, state: dict[str, Any]) -> bool:
        """Experiment: replace an expired first line in the opponent's immediately following turn."""
        if (
            self._expired_opening is None
            or self._plan_attempts != 1
            or self._plan is None
            or not self._plan.objective_only
            or self._plan_outcome != "late objective only"
        ):
            return False
        if os.environ.get("ARENAMCP_EARLY_OPENING_REFRESH") == "1":
            return self._quiet_opening_window(state) and self._confirmed_opening_window(state)

        # Observe only the first opportunity. A fresh idle sample is necessary
        # but does not guarantee lane availability or uninterrupted quiet.
        timing = self._opening_timing
        if (
            timing is not None
            and "shadow_bound_ms" in timing.marks
            and "shadow_closed_ms" not in timing.marks
            and "shadow_verified_ms" not in timing.marks
            and os.environ.get("ARENAMCP_OBSERVE_OPENING_REFRESH") == "1"
            and self._quiet_opening_window(state)
        ):
            timing.mark("shadow_quiet_ms")
            if self._confirmed_opening_window(state):
                timing.mark("shadow_verified_ms")
        return False

    def _confirmed_opening_window(self, state: dict[str, Any]) -> bool:
        # Missing evidence does not establish that the client can spare a call.
        try:
            check = self.opening_window_current
            return callable(check) and check(state) is True
        except Exception:
            return False

    def _quiet_opening_window(self, state: dict[str, Any]) -> bool:
        from arenamcp.coaching_hooks import live_request_info

        turn = state.get("turn") or {}
        local, active = state.get("local_seat_id"), turn.get("active_player")
        number, game = turn.get("turn_number"), state.get("game_number")
        request = live_request_info(state)
        return (
            all(type(value) is int for value in (local, active, number, game))
            and (state.get("match_id"), game, local, number) == self._expired_opening
            and active == 3 - local
            and type(turn.get("priority_player")) is int
            and turn["priority_player"] == active
            and (
                turn.get("decision_player") is None
                or (type(turn["decision_player"]) is int and turn["decision_player"] in (0, active))
            )
            and isinstance(state.get("controlled_turn", {}), dict)
            and not any(state.get("controlled_turn", {}).values())
            and local == self._local_seat(state)
            and number == self._observed_turn
            and state.get("stack") == []
            and not state.get("game_over")
            and not state.get("decision_context")
            and not request.get("request_payload")
            and not request.get("has_actions")
            and _settled_opening(state)
            and not _opening_hand_pending(state)
            and not critical_decision_call_inflight()
            and not live_decision_inflight()
        )

    def request_reform(
        self,
        game_state: dict[str, Any],
        *,
        on_updated: Callable[[], None] | None = None,
    ) -> bool:
        """Schedule one bounded background refresh without delaying a decision.

        Repeated windows do not queue work. A live stack takes priority over
        speculative strategy, and failures share the cooldown with successes.
        Nothing is requested while the model server's breaker is open (the
        prior plan stays; the next call after it closes re-requests), while
        another background job holds :data:`STRATEGIC_LANE`, or, for routine
        reforms, while a decision is pending. A reform still in flight for a
        turn that has passed is cancelled, and so, on the opponent's turn, is
        one whose snapshot misses a threat they have added since (re-requested
        from the current board; one threat-driven reform per turn).
        """
        with self._lock:
            if not self.observe(game_state):
                return False
            if (
                self._inflight
                and self._plan
                and self._inflight_key
                and self._upkeep_key
                and not game_state.get("stack")
                and not game_state.get("game_over")
                and self._key_change_reason(self._inflight_key, self._upkeep_key) == "lethal flip"
                and _lethal_flag_appeared(self._inflight_key, self._upkeep_key)
            ):
                self._plan_cancels += 1
                self._plan_outcome = "superseded by a lethal change"
                self._abandon_inflight_locked("lethal_change")
            if self._inflight:
                self._supersede_stale_inflight_locked(game_state)
                if self._inflight:
                    self._supersede_for_threat_locked(game_state)
                if self._inflight:
                    return False
            if not self._isolated_strategic_lane() and (
                critical_decision_call_inflight() or live_decision_inflight()
            ):
                # Re-requested at the next window: nothing was attempted.
                logger.debug("Game plan reform waits: a live decision call is in flight")
                return False
            if game_state.get("stack") or game_state.get("game_over"):
                return False
            turn = _round((game_state.get("turn") or {}).get("turn_number"))
            if turn < 1 or (turn == 1 and _opening_hand_pending(game_state)):
                return False
            now = time.monotonic()
            cooldown = (
                self._DEFERRED_RETRY_S
                if self._plan_outcome == self._LANE_DEFERRED
                else self._REFRESH_INTERVAL_S
            )
            sig = self._signature(game_state)
            our_turn = self._our_turn(game_state)
            key = self._strategic_key(game_state, sig)
            reason = self._should_reform(
                sig, our_turn=our_turn, key=key, board=self._live_basis, state=game_state
            )
            early_refresh = False
            if self._last_attempt_at is not None and now - self._last_attempt_at < cooldown:
                # Act once on a genuinely new lethal situation. A failed request
                # for the same flags still observes the normal retry cooldown.
                if reason == "late plan refresh":
                    early_refresh = self._early_opening_refresh(game_state)
                    if not early_refresh:
                        return False
                elif reason != "lethal flip" or self._last_lethal_attempt == key[0][1:]:
                    return False
            if not reason:
                return False
            if (
                reason == "new opposing threat"
                and self._threat_turn == sig[0]
                # E5b: a threat supersede re-aims the in-flight call at the
                # newest board; that re-request is not a second reform (the
                # supersede path is itself bounded by _MAX_THREAT_SUPERSEDES).
                and self._threat_superseded_turn != sig[0]
            ):
                return False  # one threat-driven reform per turn
            if (
                reason == "new opposing threat"
                and self._plan is not None
                and self._threat_turn > 0
                and self._threat_superseded_turn != sig[0]
                and not (sig[0] - self._threat_turn >= 6 and self._has_major_threat_addition(game_state))
            ):
                if sig[0] - self._threat_turn >= 6:
                    # Window elapsed with only minor additions: absorb them cleanly.
                    added = board_changes(self._plan.basis, self._live_basis, threats_only=True)
                    self._plan.basis = dict(self._live_basis)
                    if self._last_key is not None and key is not None:
                        self._last_key = (*self._last_key[:3], key[3])
                    summary = "; ".join(added[:3]) if added else "board development"
                    self._plan.updates.append(f"T{sig[0]}: opposing threats ({summary}); strategy kept"[:160])
                elif self._suppressed_threat_turn != sig[0]:
                    # Keep self._plan.basis intact during [T+1..T+5] so any major
                    # threat added in that window remains visible when 6 turns elapse.
                    added = board_changes(self._plan.basis, self._live_basis, threats_only=True)
                    summary = "; ".join(added[:3]) if added else "board development"
                    self._plan.updates.append(f"T{sig[0]}: opposing threats ({summary}); strategy kept"[:160])
                    self._suppressed_threat_turn = sig[0]
                return False
            if (
                our_turn
                and reason not in self._OUR_TURN_REASONS
                and reason != "lethal flip"
                and not (
                    reason == "new opposing threat"
                    and plan_removal_target_predates_threat(self._plan, self._live_basis, sig[0])
                )
            ):
                # 2026-10-11 audit: 72 of 168 plan calls were cancelled or
                # discarded, and decision calls overlapping one had ~2x TTFT
                # (1.1 s -> 1.9 s). A mid-turn reform replans a turn that is
                # mostly played by the time a ~20 s high-effort call returns;
                # every decision prompt already re-renders the live board
                # facts. Wait for the opponent's turn and let the routine
                # reason fire there, at full effort. (E5: with one plan kept
                # per match, routine reasons are rare — switch_if
                # met, win route lost, planned step unavailable.)
                # Exception (#223): a genuine lethal flip — we can suddenly win
                # or suddenly die — replans the current turn at once; waiting
                # for the opponent's turn could cost the game.
                logger.debug("Game plan reform (%s) deferred to the opponent's turn", reason)
                return False
            if (
                not self._isolated_strategic_lane()
                and reason in self._ROUTINE_REASONS
                and _decision_pending(game_state)
            ):
                return False
            if not background_llm_allowed(self._backend):
                logger.debug("Game plan reform (%s) skipped: model server unavailable", reason)
                return False
            # Only ask deck work to yield once this plan is otherwise admissible.
            # Older gates accept no arguments and retain their existing veto.
            suspended = getattr(self, "background_suspended_fn", None)
            if callable(suspended):
                options = {}
                if turn == 1 and self._plan is None and _settled_opening(game_state):
                    try:
                        if "settled_opening" in inspect.signature(suspended).parameters:
                            options["settled_opening"] = True
                    except (TypeError, ValueError):
                        pass
                if suspended(**options):
                    return False
            if early_refresh and not self._early_opening_refresh(game_state):
                return False
            token = STRATEGIC_LANE.try_acquire("game_plan")
            if token is None:
                logger.debug("Game plan reform (%s) waits: %s holds the lane", reason, STRATEGIC_LANE.holder)
                return False
            if not self._plan_attempts:
                if self._opening_timing is not None:
                    self._opening_timing.mark("admitted_ms")
                elif (
                    turn == 1
                    and self._plan is None
                    and game_state.get("match_id")
                    and game_state.get("local_seat_id") in (1, 2)
                    and (game_state.get("turn") or {}).get("active_player") in (1, 2)
                ):
                    # The first action can already be pending on the first poll.
                    # Only start this clock AFTER admission. It cannot establish
                    # a quiet hand, preempt deck work or measure earlier delays.
                    self._opening_timing = _OpeningTiming(
                        our_turn, origin="admission", marks={"admitted_ms": 0}
                    )
            snapshot = deepcopy(game_state)
            generation = self._generation
            cancel = _EarlyOpeningRefresh() if early_refresh else threading.Event()
            self._resume_after_yield = False
            self._inflight = True
            self._inflight_cancel = cancel
            self._inflight_key = key
            self._inflight_lane = token
            self._inflight_plan_turn = self._plan_turn(snapshot)
            self._inflight_started_at = now
            self._inflight_basis = dict(self._live_basis)
            self._last_attempt_at = now
            self._last_lethal_attempt = key[0][1:] if reason == "lethal flip" else None
            self._plan_attempts += 1
            if self._opening_timing is not None:
                self._opening_timing.close_shadow_window()
            if early_refresh:
                logger.info("Early opening refresh admitted on turn %d", turn)
            if reason == "new opposing threat" or self._threat_superseded_turn == sig[0]:
                self._threat_turn = sig[0]
                self._threat_superseded_turn = 0
            logger.info(
                "Game plan reform (%s): turn %d, plan for turn %d", reason, sig[0], self._inflight_plan_turn
            )

        def refresh() -> None:
            try:
                self.maybe_reform(snapshot, _expected_generation=generation, _cancel=cancel)
                with self._lock:
                    publish = generation == self._generation and not cancel.is_set()
                if publish and on_updated is not None:
                    on_updated()
            except Exception as error:
                logger.debug("background game-plan refresh failed: %s", error)
            finally:
                with self._lock:
                    # An abandoned reform (superseded or reset) already
                    # cleared these; a newer reform may own them by now.
                    if self._inflight_cancel is cancel:
                        if self._opening_timing is not None and self._plan_attempts == 1:
                            timing = self._opening_timing
                            if timing.result == "pending":
                                timing.result = "not_adopted"
                        self._inflight = False
                        self._inflight_cancel = None
                        self._inflight_lane = None
                STRATEGIC_LANE.release(token)

        try:
            threading.Thread(target=refresh, daemon=True, name="game-plan-reform").start()
        except Exception:
            with self._lock:
                self._inflight = False
                self._inflight_cancel = None
                self._inflight_lane = None
            STRATEGIC_LANE.release(token)
            raise
        return True

    def _sparse_late_hand(self, game_state: dict[str, Any], turn: int) -> bool:
        """True on turn 9+ when our hand has <=1 castable (non-land) card (#141, match d9a33232)."""
        if turn < 9 or not isinstance(game_state.get("hand"), list):
            return False
        if not (game_state.get("battlefield") or game_state.get("hand") or game_state.get("graveyard")):
            return False
        castable = sum(1 for c in _castable_cards(game_state) if not _is_hand_land(c))
        return castable <= 1

    def _low_effort_reform(self, game_state: dict[str, Any], turn_num: int) -> bool:
        """True when this reform should run at low effort (#141: first plan, after a supersede in a row,
        or in the late game with <=1 castable card in hand)."""
        return (
            self._plan is None
            or self._consecutive_supersedes >= 1
            or self._sparse_late_hand(game_state, turn_num)
        )

    def _keep_late_plan(self, game_state: dict[str, Any], turn: int) -> bool:
        """#141: after two supersedes in a row, or one in the late game with a sparse hand, a
        threat-superseded reform runs on and its late answer is kept (review 2026-10-20: the
        keep-running and discard paths disagreed, so the late plan was still discarded)."""
        return self._consecutive_supersedes >= 2 or (
            self._consecutive_supersedes >= 1 and self._sparse_late_hand(game_state, turn)
        )

    def _keep_late_after_supersede(self) -> bool:
        """#141 replay 2026-11-02: after one supersede in a row, a reform whose turn has passed runs
        on instead of being cancelled again (its replacement is a cheap bounded call), and the late
        answer it produces is kept rather than discarded."""
        return self._consecutive_supersedes >= 1

    def _supersede_stale_inflight_locked(self, game_state: dict[str, Any]) -> None:
        """Cancel the in-flight reform once the turn it plans for has passed."""
        cancel = self._inflight_cancel
        turn = _round((game_state.get("turn") or {}).get("turn_number"))
        if cancel is None or cancel.is_set() or turn <= self._inflight_plan_turn:
            return
        started = getattr(self, "_inflight_started_at", None)
        running = time.monotonic() - float(started) if started else 0.0
        if (
            self._plan is None or self._keep_late_after_supersede()
        ) and running <= self._FIRST_PLAN_PATIENCE_S:
            # 2026-10-10 Brawl, turn 20 after a restart: the first plan's call
            # (73k-character prompt) outlived the turn and was superseded, then
            # the next one too. With no plan at all, or after a supersede in a
            # row (#141 replay 2026-11-02: the replacement is a cheap bounded
            # call), a late plan is kept (see the apply path), so the call runs
            # on; only a request stuck past the patience bound is cancelled.
            logger.info(
                "Game plan reform for turn %d keeps running on turn %d (%.0fs in): %s",
                self._inflight_plan_turn,
                turn,
                running,
                "no plan exists yet"
                if self._plan is None
                else f"after {self._consecutive_supersedes} consecutive supersedes",
            )
            return
        logger.info(
            "Superseding the in-flight game plan for turn %d (now turn %d); its answer will be discarded",
            self._inflight_plan_turn,
            turn,
        )
        self._plan_cancels += 1
        self._consecutive_supersedes += 1
        self._plan_outcome = "superseded by a newer turn"
        self._abandon_inflight_locked("new_turn")

    def _supersede_for_threat_locked(self, game_state: dict[str, Any]) -> None:
        """On the opponent's turn, cancel an in-flight reform whose snapshot misses a threat they added since.

        Match f9e0ec3b: the T10 plan requested at 09:18:55 was written before
        Lyra Dawnbringer resolved (09:19:08) and installed at 09:19:29 anyway.
        Its answer is known stale, so the call is cancelled and re-requested
        from the current board (the cooldown does not apply). Once per turn,
        except that a threat reform that has only just started is re-aimed at
        a burst of plays (match a51dea64: Valkyrie at 10:22:39, Ajani 3 s
        later), up to ``_MAX_THREAT_SUPERSEDES`` times. Never for the first
        plan (a quick low-effort call), never on our turn (a reform then would
        replan a turn that is mostly played; prompts flag the stale plan).
        """
        cancel = self._inflight_cancel
        turn = _round((game_state.get("turn") or {}).get("turn_number"))
        if cancel is None or cancel.is_set() or self._plan is None or self._our_turn(game_state):
            return
        if self._keep_late_plan(game_state, turn):
            return
        count = self._threat_supersedes[1] if self._threat_supersedes[0] == turn else 0
        if self._threat_turn == turn:
            started = getattr(self, "_inflight_started_at", None)
            running = time.monotonic() - float(started) if started else float("inf")
            if running > self._YIELD_GRACE_S or count >= self._MAX_THREAT_SUPERSEDES:
                return
        added = board_changes(self._inflight_basis, self._live_basis, threats_only=True)
        if not added:
            return
        if isinstance(cancel, _EarlyOpeningRefresh):
            # No immediate retry. Do not spend the next real plan's
            # supersede allowance on this speculative refresh.
            self._plan_cancels += 1
            self._plan_outcome = "superseded by a board change"
            self._abandon_inflight_locked("new_threat")
            return
        self._threat_supersedes = (turn, count + 1)
        logger.info(
            "Superseding the in-flight game plan for turn %d: the opponent's board changed after its snapshot "
            "(%s); re-requesting from the current board",
            self._inflight_plan_turn,
            "; ".join(added),
        )
        self._plan_cancels += 1
        self._consecutive_supersedes += 1
        self._plan_outcome = "superseded by a board change"
        self._abandon_inflight_locked("new_threat")
        self._threat_superseded_turn = turn
        self._last_attempt_at = None

    def _abandon_inflight_locked(self, source: str) -> None:
        """Cancel the in-flight reform and free its slot and the strategic lane now.

        The cancel event makes the proxy drop the request (socket shut down);
        the worker thread may still take a moment to unwind, so the manager
        and the lane are released here instead of in its ``finally`` (2026-10-07
        review: a superseded request queued on a busy server held both for up
        to its 75 s budget, so the plan for the new turn could not start).
        Its answer, if any, is discarded.
        """
        cancel = self._inflight_cancel
        if cancel is None:
            return
        if not cancel.is_set():
            cancel._cancel_source = source
            cancel._cancel_requested_at = time.perf_counter()
            cancel.set()
        lane = self._inflight_lane
        self._inflight = False
        self._inflight_cancel = None
        self._inflight_lane = None
        if (
            self._opening_timing is not None
            and self._plan_attempts == 1
            and self._opening_timing.result == "pending"
        ):
            self._opening_timing.result = "abandoned"
        STRATEGIC_LANE.release(lane)

    def maybe_reform(
        self,
        game_state: dict[str, Any],
        *,
        force: bool = False,
        _expected_generation: int | None = None,
        _cancel: threading.Event | None = None,
    ) -> GamePlan | None:
        """(Re)form the plan iff the cadence calls for it; else return current.

        Cheap to call on every trigger — the LLM is only invoked when
        :meth:`_should_reform` names a reason. A plan whose request was
        cancelled, or whose turn has passed by the time it arrives, is
        discarded and the prior plan kept.
        """
        try:
            sig = self._signature(game_state)
            key = self._strategic_key(game_state, sig)
            board = board_basis(game_state)
        except Exception as e:  # never let plan formation break the decision loop
            logger.debug("game-plan signature failed: %s", e)
            return self._plan

        turn_num = sig[0]
        with self._lock:
            if _expected_generation is not None and _expected_generation != self._generation:
                return self._plan
            # request_reform already observed the snapshot before dispatch.
            # Re-observing an older snapshot after a new turn arrives would
            # mistake normal background lag for the next match starting.
            if _expected_generation is None and not self.observe(game_state):
                return None
            generation = self._generation
            reason = self._should_reform(
                sig, our_turn=self._our_turn(game_state), key=key, board=board, state=game_state
            )
            if not force and not reason:
                return self._plan
            if (
                reason == "lethal flip"
                and key is not None
                and isinstance(key[0], tuple)
                and len(key[0]) >= 4
                and key[0][3]
            ):
                self._last_dead_soon_turn = turn_num
            seed = self._seed
            stall_count = self._stall_count
            plan_turn = self._plan_turn(game_state)

            detail = self._reform_change_detail or reason

        plan = self._reform(game_state, turn_num, cancel=_cancel, reason=reason, change_detail=detail)
        with self._lock:
            if generation != self._generation:
                return self._plan
            if _cancel is not None and _cancel.is_set():
                # Yielded or superseded: its replacement owns the status and the
                # stall count, and may already have landed.
                return self._plan
            if plan is None:
                # A slow failure can outlast the whole refresh interval. Start
                # its retry cooldown now, otherwise the next trigger launches
                # another full reform immediately and keeps the lane busy.
                # Superseded/reset workers returned above and cannot postpone
                # the replacement's work.
                self._last_attempt_at = time.monotonic()
                if self._reform_failure == self._LANE_DEFERRED:
                    # Admission never sent a model request. Retry briefly after
                    # the lane frees, without consuming this turn's threat slot
                    # or clearing a stalled-plan reason. Generation/cancellation
                    # checks above keep abandoned workers from rearming new work.
                    self._plan_outcome = self._LANE_DEFERRED
                    if self._threat_turn == turn_num:
                        self._threat_turn = 0
                    return self._plan
            if (
                plan is not None
                and self._observed_turn > plan_turn
                and self._plan is not None
                and not self._keep_late_after_supersede()
            ):
                logger.info(
                    "Discarded the game plan for turn %d: it arrived on turn %d",
                    plan_turn,
                    self._observed_turn,
                )
                self._plan_outcome = "arrived late"
                return self._plan
            if plan is not None and self._observed_turn > plan_turn:
                # Validation ran on the dispatch snapshot. Never publish its
                # actionable fields after their turn, even on the first call.
                # Keep the previous plan if the answer has no usable objective.
                if not any(str(w).strip() for w in plan.win_conditions):
                    self._plan_outcome = "arrived late without objective"
                    self._last_attempt_at = time.monotonic()
                    return self._plan
                logger.info(
                    "Keeping only the objective for turn %d (arrived on turn %d): %s",
                    plan_turn,
                    self._observed_turn,
                    "there was no plan"
                    if self._plan is None
                    else f"after {self._consecutive_supersedes} consecutive supersedes",
                )
                plan = GamePlan(
                    win_conditions=list(plan.win_conditions),
                    turn_formed=plan.turn_formed,
                    effort=plan.effort,
                    basis=plan.basis,
                    objective_only=True,
                )
            if plan is None and not self._plan_outcome.startswith(("yielded", "superseded")):
                failure = getattr(self, "_reform_failure", "") or "no usable plan from the model"
                self._plan_outcome = failure
                if self._plan is not None:
                    # 2026-10-19 115944ce: the T6 decisions ran on a plan whose
                    # reform had failed, and nothing in their prompts said so.
                    self._refresh_failed = (turn_num, failure)
            if plan is not None:
                # Still the newest plan, but written before what changed since its
                # snapshot: prompts flag its lines; a threat re-plans on their turn.
                late = board_changes(plan.basis, self._live_basis)
                if late:
                    logger.info(
                        "GamePlan for turn %d predates changes on the opponent's board (%s); "
                        "prompts flag its stale lines",
                        plan_turn,
                        "; ".join(late),
                    )
                self._plan_outcome = "late objective only" if plan.objective_only else "ok"
                self._plan = plan
                if _cancel is not None and self._opening_timing is not None and self._plan_attempts == 1:
                    self._opening_timing.mark("adopted_ms")
                    self._opening_timing.result = "objective_only" if plan.objective_only else "validated"
                    # Bind to the original request, never fill missing identity from a later poll.
                    game = game_state.get("game_number")
                    local = game_state.get("local_seat_id")
                    if (
                        plan.objective_only
                        and turn_num == 1
                        and plan_turn in (1, 2)
                        and type(game) is int
                        and game > 0
                        and type(local) is int
                        and local in (1, 2)
                        and local == self._local_seat(game_state)
                        and isinstance(self._match_id, str)
                        and self._match_id.strip()
                        and self._match_id == game_state.get("match_id")
                    ):
                        self._expired_opening = (self._match_id, game, local, plan_turn + 1)
                        if (
                            os.environ.get("ARENAMCP_OBSERVE_OPENING_REFRESH") == "1"
                            and os.environ.get("ARENAMCP_EARLY_OPENING_REFRESH") != "1"
                        ):
                            self._opening_timing.mark("shadow_bound_ms")
                try:
                    if not plan.objective_only:
                        self._refresh_upkeep_state_locked(game_state)
                except Exception as error:  # pragma: no cover - defensive
                    logger.debug("plan upkeep refresh on adopt skipped: %s", error)
                self._refresh_failed = None
                self._consecutive_supersedes = 0
                self._consecutive_failures = 0
                self._last_sig = sig
                self._last_key = key
                self._reload_lethal_unchecked = False
                self._last_seed = seed
                self._last_reform_turn = turn_num
                # E5b: baseline the upkeep comparison from the plan we just
                # adopted. Without this the first post-adoption observation
                # finds _upkeep_key None and silently re-baselines — the
                # commander tax change that happened in between is never
                # compared, never folded, never recorded.
                self._upkeep_key = key
                # E5b: the reform consumed the switch conditions that held at
                # its snapshot. A condition still true afterwards is persistent
                # — it must not fire again until it stops holding and returns.
                self._switch_pending.clear()
            self._stall_count = max(0, self._stall_count - stall_count)
            if not self._stall_count:
                self._stall_hint = ""
            return self._plan

    def _should_reform(
        self,
        sig: tuple,
        *,
        our_turn: bool = False,
        key: tuple | None = None,
        board: dict | None = None,
        state: dict | None = None,
    ) -> str:
        """Why the plan should be re-formed now ("" = keep it).

        Card identities, creature counts and life deltas are deliberately not
        reasons any more: they changed after nearly every action. The fresh
        board facts reach every decision prompt anyway (strategy_block); the
        plan itself only changes when the strategic picture flips, or when
        ``board`` (the live :func:`board_basis`) has an opposing threat the
        plan was not written from ("new opposing threat": a new evasive,
        lifelink or big creature, a lasting buff or keyword; 2026-10-19
        41753907 and f9e0ec3b, :func:`board_changes`). ``request_reform``
        allows that one once per turn.
        """
        self._reform_change_detail = ""
        if self._plan is None or self._last_sig is None:
            return "first plan"
        turn_num = sig[0]
        change = (
            self._key_change_reason(self._last_key, key)
            if key is not None and self._last_key is not None
            else ""
        )
        # E5b: observe() folds role flips into the kept plan (plan.role) and
        # records commander events as plan updates. Neither alone justifies a
        # model call — the live role and command zone are rendered into every
        # decision prompt. If the fold did not land (plan.role still stale),
        # fold it here in code; a role change NEVER reforms by itself.
        if change == "role flip" and self._plan is not None and key is not None:
            new_role = _role_word(key[0][0] if isinstance(key[0], tuple) else key[0])
            if new_role and self._plan.role != new_role:
                self._apply_role_update(new_role, "board maths", turn_num)
            change = ""
        elif change == "commander change":
            # E5b: observe() suppresses this by advancing the reform baseline
            # only when the fold actually landed (see _plan_upkeep_locked);
            # reaching here means the fold did not, so reform rather than let
            # the event vanish silently.
            pass

        def fire(reason: str, detail: str) -> str:
            self._reform_change_detail = detail
            return reason

        missing_facts = self._last_key is not None and self._last_key[0] is None
        if (self._reload_lethal_unchecked or missing_facts) and key is not None and key[0] is not None:
            if any(key[0][1:]):
                return fire(
                    "lethal flip",
                    "lethal or a two-turn clock is visible and the previous board assessment is unavailable",
                )
            if missing_facts:
                self._last_key = (key[0], *self._last_key[1:])
            self._reload_lethal_unchecked = False
        if change == "lethal flip":
            # The lethal flags live in the FACTS component ([0][1:]); [1] is
            # the command zone — quoting it described the wrong change.
            was = (
                tuple(self._last_key[0][1:])
                if self._last_key and isinstance(self._last_key[0], tuple)
                else None
            )
            now = tuple(key[0][1:]) if key is not None and isinstance(key[0], tuple) else None
            if not _lethal_flag_appeared(self._last_key, key):
                if now is not None and len(now) >= 3 and not now[2] and turn_num > self._last_dead_soon_turn:
                    # Distinct clock cleared on a subsequent turn: allow a fresh
                    # two-turn clock later in the match to trigger one reform.
                    self._last_dead_soon_turn = -99
                if self._last_key is not None and key is not None:
                    self._last_key = (key[0], *self._last_key[1:])
                if self._plan is not None:
                    self._plan.updates.append(
                        f"T{turn_num}: lethal/clock flags cleared {was} -> {now}; strategy kept"[:160]
                    )
                change = ""
            elif (
                was is not None
                and now is not None
                and len(was) >= 3
                and len(now) >= 3
                and not (now[0] and not was[0])
                and not (now[1] and not was[1])
                and self._last_dead_soon_turn >= 0
            ):
                if self._last_key is not None and key is not None:
                    self._last_key = (key[0], *self._last_key[1:])
                if self._plan is not None:
                    self._plan.updates.append(f"T{turn_num}: two-turn clock persists; strategy kept"[:160])
                change = ""
            else:
                return fire("lethal flip", f"the lethal flags flipped {was} -> {now}")
        if removal_board_changed(self._plan, state):
            return "removal board changed"
        if board and plan_attackers_gone(self._plan, basis=board):
            return "planned attacker gone"
        if self._seed != self._last_seed:
            return "deck playbook changed"
        if getattr(self, "_resume_after_yield", False):
            return "resumed after a decision"
        if self._stall_count >= self._STALL_REFORM_THRESHOLD:
            return "plan stalled"
        # E5: the plan stays for the whole match. Cheap code checks decide
        # whether the written strategy is still the right one; none burns a
        # model call until it actually fires.
        if state is not None:
            clauses = [c for c in (self._plan.switch_if or []) if c]
            satisfied = set(switch_if_satisfied(self._plan, state, basis=board)) if clauses else set()
            for clause in clauses:
                now_sat = clause in satisfied
                was_sat = clause in self._switch_active
                if now_sat and not was_sat:
                    # New episode: this condition started holding.
                    self._switch_pending.add(clause)
                elif not now_sat:
                    # Episode ended before it could fire; a later re-satisfaction
                    # starts a fresh episode.
                    self._switch_pending.discard(clause)
                if now_sat:
                    self._switch_active.add(clause)
                else:
                    self._switch_active.discard(clause)
            fired = next((c for c in clauses if c in satisfied and c in self._switch_pending), "")
            if fired:
                return fire(
                    "switch_if met",
                    f'a switch condition the plan itself named now holds: "{fired}"',
                )
            if win_route_lost(self._plan, state):
                routes = [name for name in (self._plan.route_cards or []) if name][:4]
                return fire(
                    "win route lost",
                    "the win route collapsed — "
                    + (", ".join(routes) or "its cards")
                    + " can no longer be reached from hand / battlefield / command",
                )
        if change and change != "new opposing permanent":
            return fire(change, f"the strategic picture changed ({change})")
        if board and board_changes(self._plan.basis, board, threats_only=True):
            return fire(
                "new opposing threat",
                "the opponent added a threat the plan was not written from: "
                + "; ".join(board_changes(self._plan.basis, board, threats_only=True)),
            )
        if change == "new opposing permanent":
            if key is not None and self._last_key is not None:
                self._last_key = (*self._last_key[:3], key[3])
            if self._plan is not None:
                self._plan.basis = board or self._plan.basis
                self._plan.updates.append(
                    f"T{turn_num}: non-threat opposing permanent noted; strategy kept"[:160]
                )
        # A step that names cards we no longer have is broken; replan it. A turn
        # with no step at all is fine — the strategy block plus the live board
        # facts carry those decisions (2026-11-10 corpus: 26 of 746 reforms were
        # pure per-turn refreshes with nothing changed).
        target = turn_num if our_turn else turn_num + 1
        if state is not None and self._planned_step_broken(state, target):
            return fire(
                "planned step unavailable",
                f"the plan's step for turn {target} names cards we no longer have",
            )
        if self._plan.objective_only:
            return fire("late plan refresh", "the initial line expired before it arrived")
        # E5b: no time-based refresh — an unchanged board keeps its plan.
        return ""

    def _apply_role_update(
        self, new_role: str, reason: str, turn: int | None = None, old_role: str | None = None
    ) -> None:
        """Flip the plan's role in place (E5): no reform, one logged update."""
        plan = self._plan
        if plan is None:
            return
        new = (new_role or "").strip().lower()
        old = ((plan.role if old_role is None else old_role) or "").strip().lower()
        if not new or new == old:
            return
        plan.role = new
        plan.role_reason = reason or plan.role_reason
        if turn is None:
            turn = self._last_sig[0] if self._last_sig else "?"
        entry = f"T{turn}: role {new} <- {old}"
        if reason:
            entry += f" ({reason})"
        plan.updates.append(entry[:160])
        logger.info("Game plan role updated in place: %s", entry)

    def _record_commander_update(
        self, old_command: tuple, new_command: tuple, turn: int | None = None
    ) -> bool:
        """Log a commander-zone/cast change against the kept plan (E5).

        The commander entering or leaving the battlefield (zone identities) or
        being recast (cast counts) does not invalidate the strategy; the next
        decision prompt renders the live command zone anyway. Recorded so the
        planner block shows why the plan survived the change. Returns True when
        the transition was folded (recorded, or nothing to record) — callers
        use this to decide whether a commander-change reform may be suppressed.
        """
        plan = self._plan
        if plan is None or old_command == new_command:
            # Nothing folded — callers must not advance their baseline on a
            # no-op, or unrelated changes riding the same observation (e.g. a
            # role flip) would be suppressed too.
            return False
        old_ids, old_casts = old_command[0], old_command[1]
        new_ids, new_casts = new_command[0], new_command[1]
        if turn is None:
            turn = self._last_sig[0] if self._last_sig else "?"
        if old_ids != new_ids:
            entered = [gid for gid in new_ids if gid not in old_ids]
            left = [gid for gid in old_ids if gid not in new_ids]
            verb = "entered" if entered else "left"
            plan.updates.append(f"T{turn}: commander {verb} the battlefield; strategy kept"[:160])
            logger.info("Game plan kept through commander zone change: %s", plan.updates[-1])
            return True
        if old_casts != new_casts:
            # Real strategic keys carry cast counts as (group-id, count) pairs
            # (see _strategic_key); tolerate flat integer counts too.
            total = _cast_total(new_casts)
            plan.updates.append(f"T{turn}: commander recast ({total} casts); strategy kept"[:160])
            logger.info("Game plan kept through commander recast: %s", plan.updates[-1])
            return True
        return True

    def _planned_step_broken(self, state: dict, turn: int) -> bool:
        """True when a step covers ``turn`` but names cards we no longer have.

        E5 splits the old availability check: a missing/empty step is fine (the
        strategy block plus live board facts carry that turn), but a step whose
        casts/land are gone from our playable zones is broken and needs a replan.
        """
        step = self._plan.step_for(turn) if self._plan else None
        if not step or not (
            step.get("land")
            or step.get("cast")
            or step.get("hold")
            or (step.get("attack") and not _NO_ATTACK.match(step["attack"]))
        ):
            return False
        local = state.get("local_seat_id") or self._local_seat(state)
        cards = _castable_cards(state) + [
            card
            for card in state.get("graveyard") or []
            if isinstance(card, dict) and card.get("owner_seat_id", local) == local and _flashback_cost(card)
        ]
        available = _card_names(cards)

        def known(name):
            return _named_card(name, available)

        for entry in [*step.get("cast", []), step.get("land")]:
            if entry and not known(_cast_parts(entry, known)[0]):
                return True
        return False

    def _planned_step_available(self, state: dict, turn: int) -> bool:
        """True when a real step covers ``turn`` and its cards are still ours."""
        step = self._plan.step_for(turn) if self._plan else None
        if not step or not (
            step.get("land")
            or step.get("cast")
            or step.get("hold")
            or (step.get("attack") and not _NO_ATTACK.match(step["attack"]))
        ):
            return False
        return not self._planned_step_broken(state, turn)

    def _key_change_reason(self, old: tuple, new: tuple) -> str:
        """Why the strategic key moved enough to re-form the plan ("" = it didn't)."""
        old_facts, new_facts = old[0], new[0]
        if old_facts is not None and new_facts is not None and old_facts != new_facts:
            if tuple(old_facts[1:]) != tuple(new_facts[1:]):
                # A lethal flag moved (we can now win or die, or the clock says
                # two turns): the plan must follow at once, mid-turn (#223).
                return "lethal flip"
            if not {old_facts[0], new_facts[0]} <= self._ROLE_NOISE:
                return "role flip"
        if tuple(old[1:3]) != tuple(new[1:3]):
            return "commander change"
        old_engines = old[3] if len(old) > 3 else frozenset()
        new_engines = new[3] if len(new) > 3 else frozenset()
        if set(new_engines) - set(old_engines):
            return "new opposing permanent"
        return ""

    def _strategic_key(self, game_state: dict[str, Any], sig: tuple | None = None) -> tuple:
        """What must change for a mid-turn reform, whoever's turn and phase it is.

        * The board-math role and lethal/dead-soon flags, assessed on a copy
          set to the start of our own (next) turn (:meth:`_normalized_for_key`).
          On the raw snapshot, ``lethal_now`` needs our attack still pending
          and the role moves with the phase, so a key taken on their turn
          never matched one taken on ours: a "role/lethal flip" reform at
          nearly every turn change (2026-10-07 review: 6-8 plan calls over 6
          unchanged turns where 4 were due).
        * The commander zone and tax (rare, plan-changing).
        * The opponent's noncreature, nonland, nontoken permanents: a new
          engine or answer on their side can change the whole line (this used
          to be caught by the card-identity trigger).
        """
        sig = sig if sig is not None else self._signature(game_state)
        try:
            from arenamcp.board_assessment import assess

            assessment = assess(self._normalized_for_key(game_state))
        except Exception as error:  # a strategic-layer failure must not block planning
            logger.debug("board assessment unavailable for the plan cadence: %s", error)
            assessment = None
        facts = None
        if assessment is not None:
            dead_in = getattr(assessment, "dead_in", None)
            role = getattr(assessment, "role", "")
            our_lethal = bool(
                getattr(assessment, "lethal_now", False) or getattr(assessment, "lethal_next_turn", False)
            )
            opp_lethal = bool(getattr(assessment, "opp_lethal_on_board", False))
            dead_soon = dead_in is not None and dead_in <= 2
            truncated = bool(getattr(getattr(assessment, "line_search", None), "truncated", False)) or bool(
                (getattr(assessment, "search_stats", None) or {}).get("truncated")
            )
            if truncated and not our_lethal and not opp_lethal:
                prev = (
                    getattr(self, "_upkeep_key", None)
                    or getattr(self, "_inflight_key", None)
                    or getattr(self, "_last_key", None)
                )
                prev_facts = prev[0] if isinstance(prev, tuple) and prev else None
                if isinstance(prev_facts, tuple) and len(prev_facts) >= 4:
                    # A hard-deadline line-search truncation falls back to dead_in_greedy;
                    # never let a transient CPU timeout fabricate a lethal or role flip.
                    role = prev_facts[0]
                    dead_soon = bool(prev_facts[3])
            facts = (role, our_lethal, opp_lethal, dead_soon)
        return (facts, sig[12], sig[13], self._opposing_engines(game_state))

    def _normalized_for_key(self, game_state: dict[str, Any]) -> dict[str, Any]:
        """A shallow copy at the start of our own turn: this one if ours, else our next.

        Our side is active in Main1 with nothing attacking or blocking and our
        permanents untapped, as after our untap step.
        """
        local = game_state.get("local_seat_id") or self._local_seat(game_state)
        if local is None:
            return game_state
        turn = dict(game_state.get("turn") or {})
        turn_number = _round(turn.get("turn_number"))
        if turn.get("active_player") != local and turn_number:
            turn_number += 1
        turn.update(
            turn_number=turn_number, active_player=local, priority_player=local, phase="Phase_Main1", step=""
        )
        battlefield = []
        for card in game_state.get("battlefield") or []:
            if isinstance(card, dict):
                ours = (card.get("controller_seat_id") or card.get("owner_seat_id")) == local
                card = dict(
                    card,
                    is_attacking=False,
                    is_blocking=False,
                    is_tapped=False if ours else card.get("is_tapped"),
                )
            battlefield.append(card)
        return dict(game_state, turn=turn, battlefield=battlefield, stack=[])

    def _has_major_threat_addition(self, game_state: dict[str, Any]) -> bool:
        """True when opposing additions since plan.basis include a big threat, planeswalker, or commander."""
        if self._plan is None or not self._live_basis:
            return False
        added = board_changes(self._plan.basis, self._live_basis, threats_only=True)
        if len(added) >= 2:
            return True
        old_ids = {
            str(c.get("id")) for c in (self._plan.basis or {}).get("creatures") or [] if isinstance(c, dict)
        }
        old_eng_ids = {
            str(e.get("id")) for e in (self._plan.basis or {}).get("engines") or [] if isinstance(e, dict)
        }
        local = game_state.get("local_seat_id") or self._local_seat(game_state)
        for card in game_state.get("battlefield") or []:
            if not isinstance(card, dict):
                continue
            ctrl = card.get("controller_seat_id") or card.get("owner_seat_id")
            if ctrl is None or ctrl == local:
                continue
            cid = str(card.get("instance_id") or card.get("name") or "")
            if cid in old_ids or cid in old_eng_ids:
                continue
            if card.get("is_commander"):
                return True
            types = str(card.get("type_line") or "").lower()
            if "planeswalker" in types or "battle" in types:
                return True
            if _round(card.get("power")) >= 5:
                return True
        return False

    def _opposing_engines(self, game_state: dict[str, Any]) -> frozenset:
        """Instance ids of the opponent's noncreature, nonland, nontoken permanents."""
        local = game_state.get("local_seat_id") or self._local_seat(game_state)
        if local is None:
            return frozenset()
        engines = set()
        for card in game_state.get("battlefield") or []:
            if not isinstance(card, dict):
                continue
            controller = card.get("controller_seat_id") or card.get("owner_seat_id")
            if controller is None or controller == local:
                continue
            if _is_engine(card):
                engines.add(str(card.get("instance_id") or card.get("name") or ""))
        return frozenset(engines)

    def _plan_turn(self, game_state: dict[str, Any]) -> int:
        """The turn a plan formed from ``game_state`` is for: this turn if ours, else our next."""
        turn = _round((game_state.get("turn") or {}).get("turn_number"))
        return turn if self._our_turn(game_state) else turn + 1

    # ----- board reading ---------------------------------------------------
    def _local_seat(self, game_state: dict[str, Any]) -> int | None:
        for p in game_state.get("players", []):
            if p.get("is_local"):
                return p.get("seat_id")
        return None

    def _our_turn(self, game_state: dict[str, Any]) -> bool:
        local = game_state.get("local_seat_id") or self._local_seat(game_state)
        active = (game_state.get("turn") or {}).get("active_player")
        return local is not None and active == local

    def _signature(self, game_state: dict[str, Any]) -> tuple:
        """Compact tuple capturing the strategically-material board state."""
        turn = game_state.get("turn", {}) or {}
        turn_num = _round(turn.get("turn_number", 0))
        local_seat = self._local_seat(game_state)

        players = game_state.get("players", []) or []
        my_life = opp_life = 20
        for p in players:
            life = _round(p.get("life_total", 20), 20)
            if p.get("is_local"):
                my_life = life
            else:
                opp_life = life

        my_cr = opp_cr = my_pow = opp_pow = 0
        bf = game_state.get("battlefield", []) or []
        if not bf:
            # Some snapshots nest zones; fall back to any list-valued "battlefield".
            bf = (
                game_state.get("zones", {}).get("battlefield", [])
                if isinstance(game_state.get("zones"), dict)
                else []
            )
        for card in bf:
            types = card.get("card_types") or []
            is_creature = (
                any(str(t).removeprefix("CardType_") == "Creature" for t in types)
                if types
                else "creature" in str(card.get("type_line", "")).lower()
            )
            if not is_creature:
                continue
            controller = card.get("controller_seat_id") or card.get("owner_seat_id")
            power = _round(card.get("power", 0))
            if controller == local_seat:
                my_cr += 1
                my_pow += power
            else:
                opp_cr += 1
                opp_pow += power

        hand_size = 0
        for p in players:
            if p.get("is_local"):
                hand_size = _round(p.get("hand_size", p.get("hand_count", 0)))
                break
        if not hand_size:
            hand = game_state.get("hand")
            if isinstance(hand, list):
                hand_size = len(hand)

        def identities(cards: list[dict]) -> tuple:
            # Deliberately omit tapped status and state ids: paying mana and
            # passing priority should not trigger another strategy request.
            return tuple(
                sorted(
                    (
                        str(card.get("instance_id") or card.get("grp_id") or card.get("name") or ""),
                        str(card.get("name") or ""),
                        str(card.get("controller_seat_id") or card.get("owner_seat_id") or ""),
                    )
                    for card in cards
                    if isinstance(card, dict)
                )
            )

        return (
            turn_num,
            my_life,
            opp_life,
            my_cr,
            opp_cr,
            my_pow,
            opp_pow,
            hand_size,
            identities(bf),
            identities(game_state.get("hand") or []),
            identities(game_state.get("graveyard") or []),
            identities(game_state.get("exile") or []),
            identities(game_state.get("command") or []),
            tuple(
                sorted((str(gid), count) for gid, count in (game_state.get("commander_casts") or {}).items())
            ),
        )

    # ----- LLM call --------------------------------------------------------
    def _shared_playbook_blocks(self, game_state: dict[str, Any], seed: str | None) -> tuple[str, str, str]:
        """Return ``(shared_core, plan_playbook_core, plan_playbook_variable)``.

        ``shared_core`` matches the tactical decision prompt's leading playbook
        block in ``system_prompt``. ``plan_playbook_core`` is invariant to
        ``omit_oracle_for`` and sits ahead of growing card rules;
        ``plan_playbook_variable`` (mechanisms whose citations shorten as cards
        enter ``deck_rules_grp_ids``) rides after ``rules`` so drawing a cited
        card never invalidates the prefix cache.
        """
        source = getattr(self, "_playbook_source", None)
        if callable(source):
            try:
                from arenamcp.deck_strategy import DeckPlaybook

                book = source()
                if type(book) is DeckPlaybook:
                    fields, core = DeckPlaybook._decision_context_lines(book, game_state, request_type=None)
                    if (
                        type(fields) is list
                        and all(type(field) is str for field in fields)
                        and type(core) is set
                        and all(type(index) is int and 0 <= index < len(fields) for index in core)
                    ):
                        shared_core = "\n".join(field for index, field in enumerate(fields) if index in core)
                        plan_core, plan_variable = self._seed_parts(seed, game_state)
                        return shared_core, plan_core, plan_variable
            except Exception as error:
                logger.debug("shared playbook core unavailable: %s", error)
        if seed:
            return f"DECK STRATEGY:\n{seed}", "", ""
        return "", "", ""

    def _shared_playbook_core(self, game_state: dict[str, Any], seed: str | None) -> tuple[str, str]:
        """Return ``(shared_core, plan_playbook_tail)`` matching ActionPlanner's leading playbook block."""
        shared_core, plan_core, plan_variable = self._shared_playbook_blocks(game_state, seed)
        return shared_core, "\n\n".join(filter(None, (plan_core, plan_variable)))

    def _build_context(self, game_state: dict[str, Any]) -> str:
        """Rich board/hand context, reusing the coach formatter when possible."""
        try:
            from arenamcp.coach import CoachEngine

            formatter = CoachEngine.__new__(CoachEngine)
            ctx = formatter._format_game_context(game_state, for_planner=True)
            if ctx and ctx.strip():
                return ctx
        except Exception as e:
            logger.debug("game-plan context formatter unavailable: %s", e)
        # Minimal fallback from the signature.
        sig = self._signature(game_state)
        return (
            f"Turn {sig[0]}. Your life {sig[1]}, opponent {sig[2]}. "
            f"Your board: {sig[3]} creatures ({sig[5]} power). "
            f"Opponent board: {sig[4]} creatures ({sig[6]} power). "
            f"Cards in hand: {sig[7]}."
        )

    def _reform(
        self,
        game_state: dict[str, Any],
        turn_num: int,
        *,
        cancel: threading.Event | None = None,
        reason: str = "",
        change_detail: str = "",
    ) -> GamePlan | None:
        from arenamcp.board_assessment import assess
        from arenamcp.match_context import (
            prepare_match_context,
            shared_match_system_prompt,
            split_deck_reference,
        )

        # A plan spans turns: it lists the library's remaining cards (outs).
        game_state = prepare_match_context(
            game_state,
            library=True,
            compact_decision=True,
            compact_starting_deck=True,
            source_ids_complete=True,
        )
        context = self._build_context(game_state)
        assessment = assess(game_state)
        # Stable text first, for the server's prefix cache: system prompt,
        # deck list and commanders, the deck playbook, then the RULES
        # section (grows only as cards are seen), then the volatile board.
        seed = self._seed_text(game_state)
        user_parts = []
        user_parts.append(context)
        from arenamcp.damage_decisions import strategy_facts
        from arenamcp.loyalty_removal import loyalty_strategy_context

        removal = "\n".join(filter(None, (loyalty_strategy_context(game_state), strategy_facts(game_state))))
        if removal:
            user_parts.append(removal)
        read = self._opponent_read.plan_block(game_state)
        if read:
            user_parts.append(read)
        try:
            posture = self._opponent_read.opponent_posture(game_state)
            posture_lines = posture.constraint_lines(assessment)
        except Exception as error:
            logger.debug("adversarial posture in reform skipped: %s", error)
            posture_lines = ()
        if posture_lines:
            user_parts.append("\n".join(posture_lines))
        user_parts.append(_plan_availability_block(game_state, self._plan))
        if assessment is not None:
            logger.info(
                "Board facts (turn %d, %.1fms): %s | %s%s",
                turn_num,
                assessment.elapsed_ms,
                assessment.headline(),
                assessment.facts_line(),
                _line_telemetry(assessment),
            )
            when = "this turn" if assessment.our_turn else "our next turn"
            user_parts.append(
                "\nBOARD FACTS (deterministic; recomputed from the live board — treat as hard facts):\n"
                + assessment.planning_block()
                + f"\nT = turn {assessment.plan_turn} ({when}); T+1 = turn {assessment.plan_turn + 2}; "
                f"T+2 = turn {assessment.plan_turn + 4}. ASSESSED ROLE: {assessment.role}."
            )
        if self._plan:
            user_parts.append(self._plan.as_planner_block())
            stale = plan_board_note(self._plan, plan_board_changes(self._plan, game_state))
            if stale:
                user_parts.append(stale)
            losses = plan_card_losses(self._plan, game_state)
            if losses:
                user_parts.append(losses)
            # E5b: an update request carries the prior structured plan and the
            # precise change that triggered it, so the model revises in place
            # instead of re-deriving a fresh plan from scratch.
            detail = change_detail.strip() or reason
            if detail:
                user_parts.append(
                    "PLAN UPDATE REQUEST — revise the plan below in place. "
                    f"What changed: {detail}. Keep every part of the plan the "
                    "change does not affect. Return the complete updated JSON, "
                    "including unchanged commitments."
                )
        recent = ""
        source = getattr(self, "_recent_actions_source", None)
        if callable(source):
            try:
                recent = str(source() or "")
            except Exception as error:  # the feed never blocks a reform
                logger.debug("recent actions unavailable: %s", error)
        if recent:
            user_parts.append(
                "\nWHAT WE DID SINCE THE LAST PLAN (our own decisions, oldest first; "
                "the plan must account for cards these spent):\n" + recent
            )
        ledger = self._ledger.prompt_block()
        if ledger:
            user_parts.append("\n" + ledger)
        if self._stall_count >= self._STALL_REFORM_THRESHOLD and self._stall_hint:
            user_parts.append(
                f"\nPRIOR PLAN STALLED: the previous plan-advancing play "
                f'"{self._stall_hint}" could NOT be executed across several '
                f"attempts. Do not rely on that line again — choose a DIFFERENT, "
                f"executable win condition / next play this time."
            )
        user_parts.append("\nForm the GAME PLAN as JSON now.")
        # The deck list, commanders and playbook core belong to every
        # request. Keep the plan-only deck profile out of this system block.
        route_fn = getattr(self._backend, "_route_model_for_call_class", None)
        routed_model = (
            route_fn(self._CALL_CLASS) if callable(route_fn) else getattr(self._backend, "model", "")
        )
        model = str(routed_model or "").strip().lower()
        hosted = model in ("current", "current-strategic")
        instructions_first = hosted or model == "current-mtga-strategic"
        shared_core, plan_playbook_core, plan_playbook_variable = self._shared_playbook_blocks(
            game_state, seed
        )
        if (
            instructions_first
            and not self._has_dedicated_strategic_hardware()
            and not self._seed
            and seed
            and not plan_playbook_core
            and not plan_playbook_variable
        ):
            shared_core, plan_playbook_core = "", shared_core
        stable_reference = str(
            game_state.get("deck_reference_stable") or game_state.get("deck_reference") or ""
        )
        candidate_rules = str(game_state.get("decision_candidate_rules") or "")
        head, rules = split_deck_reference(stable_reference)
        system_prompt = shared_match_system_prompt(game_state, reference_head=head, playbook_core=shared_core)

        self._reform_failure = ""
        legacy_compact_host = any(name in model for name in ("deepseek", "dsv4"))
        prior_failed_no_plan = self._plan is None and getattr(self, "_consecutive_failures", 0) >= 1
        compact = (
            legacy_compact_host
            and (
                self._plan is None
                or self._consecutive_supersedes >= 1
                or reason
                in {
                    "new opposing permanent",
                    "switch_if met",
                    "win route lost",
                    "planned step unavailable",
                }
            )
        ) or (hosted and (self._consecutive_supersedes >= 2 or prior_failed_no_plan))
        plan_instructions = LIVE_PLAN_INSTRUCTIONS if compact else GAME_PLAN_INSTRUCTIONS
        # Keep stable planning instructions and the omit-invariant playbook
        # core ahead of growing card rules, and place variable mechanism
        # citations after rules so drawing a cited card never rewrites prefix.
        if instructions_first:
            ordered_blocks = (
                plan_instructions,
                plan_playbook_core,
                rules,
                plan_playbook_variable,
                candidate_rules,
                "\n".join(user_parts),
            )
        else:
            ordered_blocks = (
                rules,
                plan_playbook_core,
                plan_playbook_variable,
                candidate_rules,
                plan_instructions,
                "\n".join(user_parts),
            )
        user_message = "\n\n".join(block for block in ordered_blocks if block)
        budget = min(self._timeout, self._INITIAL_HOSTED_PLAN_TIMEOUT_S) if compact else self._timeout
        # Parsing repair is part of this reform, not a second full occupation
        # of the background lane (#141/#223). Share one wall-clock deadline.
        deadline = time.monotonic() + budget
        early_refresh = isinstance(cancel, _EarlyOpeningRefresh)
        if early_refresh:
            with self._lock:
                if cancel.is_set() or cancel is not self._inflight_cancel:
                    return None
                if (
                    turn_num != self._observed_turn
                    or critical_decision_call_inflight()
                    or live_decision_inflight()
                    or not self._confirmed_opening_window(game_state)
                ):
                    self._reform_failure = "opening window closed"
                    return None
        try:
            # 2026-10-10 Brawl: the first plan after a mid-game restart took 35 s
            # at high effort on a 21k-token prompt. With no plan at all, a quick
            # low-effort plan comes first; a reform that follows a cancellation is
            # bounded the same way (#141); any other reform runs at high effort.
            effort = (
                "low"
                if not self.separate_strategy_planning and self._low_effort_reform(game_state, turn_num)
                else self._PLAN_REASONING_EFFORT
            )
            if compact:
                effort = "none"
                logger.info(
                    "Game plan: compact %s without hidden reasoning (%.1fs budget)",
                    reason or "update",
                    budget,
                )
            elif effort == "low":
                logger.info("Game plan: reform at low effort for speed")
            response = self._complete(
                system_prompt, user_message, cancel=cancel, effort=effort, deadline=deadline, compact=compact
            )
        except Exception as e:
            if cancel is not None and cancel.is_set():
                return None
            logger.warning("game-plan LLM call failed (keeping prior plan): %s", e)
            self._reform_failure = "call failed"
            self._consecutive_failures = getattr(self, "_consecutive_failures", 0) + 1
            return None

        plan = self._usable_plan(
            response, turn_num, cancel=cancel, effort=effort, defer_if_busy=not early_refresh
        )
        json_retried = False
        if not early_refresh and plan is None and self._reform_failure == "no usable plan from the model":
            json_retried = True
            retry_effort = "none" if compact else "low"
            plan = self._retry_for_json(
                user_message,
                turn_num,
                cancel=cancel,
                deadline=deadline,
                effort=retry_effort,
                prompt=system_prompt,
                compact=compact,
            )
            if plan is not None:
                effort = retry_effort
        if plan is None:
            if not (cancel and cancel.is_set()) and self._reform_failure not in (
                "",
                self._LANE_DEFERRED,
                "call not made (model server unavailable)",
                "invalid plan cast field",  # validation failures must not select the compact fallback
            ):
                self._consecutive_failures = getattr(self, "_consecutive_failures", 0) + 1
            return None
        self._consecutive_failures = 0
        plan.effort = effort
        try:
            plan.basis = board_basis(game_state)
        except Exception as error:  # the board comparison is advisory
            logger.debug("board basis unavailable: %s", error)
        try:
            validate_plan(plan, assessment, game_state)
        except Exception as error:
            # The validator mutates the candidate. Never publish a partially
            # checked line or let malformed casts reach step_text.
            logger.warning("game-plan validation failed (keeping prior plan): %s", error)
            self._reform_failure = "plan validation failed"
            return None
        # A compact update can use the validated legal fallback immediately.
        # Keep the optional second mana-repair call for deeper strategic reviews.
        if not early_refresh and not compact and not json_retried and assessment is not None:
            plan = self._repair_mana_plan(
                plan,
                assessment,
                game_state,
                user_message,
                turn_num,
                cancel=cancel,
                deadline=deadline,
                effort="low",
                system_prompt=system_prompt,
                compact=compact,
            )
            if plan is None:
                return None
        from arenamcp.loyalty_removal import align_offered_removal

        align_offered_removal(plan, game_state)
        if assessment is not None:
            plan.facts = assessment.as_payload()
        for issue in plan.issues:
            logger.info("GamePlan validation (turn %d): %s", turn_num, issue)
        logger.info(
            "GamePlan (turn %d): role=%s | win=%s | path=%s | turns=%s",
            turn_num,
            plan.role or "?",
            plan.win_conditions,
            plan.path,
            " | ".join(f"T{step['turn']}: {step_text(step)}" for step in plan.turn_plan) or "-",
        )
        return plan

    def _repair_mana_plan(
        self,
        plan: GamePlan,
        assessment: Any,
        state: dict,
        user_message: str,
        turn_num: int,
        *,
        cancel: threading.Event | None,
        deadline: float,
        effort: str = "low",
        system_prompt: str = GAME_PLAN_PROMPT,
        compact: bool | None = None,
    ) -> GamePlan | None:
        """#235: repair a broken schedule once, within the first call's budget.

        A parse retry uses this opportunity up. A live decision, cancellation,
        exhausted budget or unhealthy backend must not start extra work. Keep
        the validated fallback when repair fails, and retain rejected evidence.
        """
        rejected = [issue for issue in plan.issues if "not mana-legal" in issue]
        remaining = deadline - time.monotonic()
        if (
            not rejected
            or remaining <= 0
            or _decision_pending(state)
            or critical_decision_call_inflight()
            or live_decision_inflight()
        ):
            return plan
        if cancel is not None and cancel.is_set():
            return None
        if not background_llm_allowed(self._backend):
            return plan
        logger.info("GamePlan before mana repair (turn %d): %s | raw=%s", turn_num, rejected, plan.raw)
        nudge = (
            "\nVALIDATION REPAIR: the first plan lost casts to the mana check:\n"
            + "\n".join(rejected)
            + "\nReturn one corrected full JSON plan. Rebuild dependent attacks, holds and path; "
            "do not sequence around a dropped spell. Respect coloured pips and combined costs."
        )
        try:
            response = self._complete(
                system_prompt,
                user_message + nudge,
                cancel=cancel,
                effort=effort,
                deadline=deadline,
                compact=compact,
            )
            repaired = self._usable_plan(response, turn_num, cancel=cancel, effort=effort)
            if cancel is not None and cancel.is_set():
                return None
            if repaired is not None:
                validate_plan(repaired, assessment, state)
                if not any("not mana-legal" in issue for issue in repaired.issues):
                    repaired.basis = plan.basis
                    repaired.effort = effort
                    repaired.issues = [f"Initial validation: {issue}" for issue in rejected] + repaired.issues
                    return repaired
        except Exception as error:
            logger.warning("GamePlan mana repair failed (keeping validated fallback): %s", error)
        if cancel is not None and cancel.is_set():
            return None
        self._reform_failure = ""
        return plan

    # 2026-10-19 ladder: "game-plan answer had no usable plan (keeping prior
    # plan)" 15 times in one session, with the answer never logged (10:56:57
    # match 15e0eb20: a 30.7 s high-effort call, 4233 reasoning tokens;
    # 11:11:47 match 115944ce). The answer's head goes to the log, and one
    # bounded retry at low effort (a few seconds) asks for just the JSON.
    _UNUSABLE_LOG_CHARS = 300
    _RETRY_NUDGE = (
        "\n\nYOUR PREVIOUS ANSWER WAS NOT A USABLE GAME PLAN (no JSON object with role, turns, "
        "win_conditions and path). Answer again with ONLY that JSON object: no prose, no markdown."
    )

    def _usable_plan(
        self,
        response: Any,
        turn_num: int,
        *,
        cancel: threading.Event | None,
        effort: str,
        defer_if_busy: bool = False,
    ) -> GamePlan | None:
        """The parsed plan in ``response``, or None with ``_reform_failure`` saying why (never raises)."""
        if cancel is not None and cancel.is_set():
            logger.info("Discarded a superseded game plan (turn %d); keeping the prior plan", turn_num)
            return None
        if is_skipped_call_text(response):
            # Skipped while the model server is down, or cancelled/dropped by
            # the background lane: nothing failed, the prior plan stays.
            logger.info("game-plan call not made (keeping prior plan): %s", str(response)[:160])
            if "request cancelled (dropped)" in str(response):
                # Only the initial admission can rearm a short retry. A repair
                # dropped after an actual model answer still used this attempt.
                self._reform_failure = (
                    self._LANE_DEFERRED if defer_if_busy else "repair deferred (background lane busy)"
                )
            else:
                self._reform_failure = "call not made (model server unavailable)"
            return None
        if is_backend_error_text(response):
            # The proxy returns an error sentinel instead of raising; on
            # 2026-10-06 five of seven plan calls timed out this way unlogged.
            logger.warning("game-plan LLM call failed (keeping prior plan): %s", str(response)[:160])
            self._reform_failure = "call failed"
            return None
        plan = self._parse(response, turn_num)
        if plan is not None:
            for step in plan.turn_plan:
                casts = step.get("cast")
                if casts is not None and not (
                    isinstance(casts, str)
                    or isinstance(casts, list)
                    and all(isinstance(name, str) for name in casts)
                ):
                    self._reform_failure = "invalid plan cast field"
                    return None
        if plan is None or plan.is_empty():
            text = response if isinstance(response, str) else repr(response)
            logger.warning(
                "game-plan answer had no usable plan (%s effort, %d chars; keeping prior plan): %r",
                effort,
                len(text),
                text[: self._UNUSABLE_LOG_CHARS],
            )
            saved = save_unusable_answer(
                text,
                turn_num=turn_num,
                effort=effort,
                match_id=str(getattr(self, "_match_id", "") or ""),
            )
            if saved is not None:
                logger.info("game-plan: the full unusable answer is in %s", saved)
            self._reform_failure = "no usable plan from the model"
            return None
        self._reform_failure = ""
        return plan

    def _retry_for_json(
        self,
        user_message: str,
        turn_num: int,
        *,
        cancel: threading.Event | None,
        deadline: float | None = None,
        effort: str = "low",
        prompt: str = GAME_PLAN_PROMPT,
        compact: bool | None = None,
    ) -> GamePlan | None:
        """One cheap retry within this reform's budget, unless cancelled or the server is down."""
        if (cancel is not None and cancel.is_set()) or not background_llm_allowed(self._backend):
            return None
        if deadline is not None and deadline - time.monotonic() < self._JSON_RETRY_MIN_RUN_S:
            logger.info("game-plan: JSON retry skipped; insufficient reform time budget (turn %d)", turn_num)
            self._reform_failure = "reform time budget exhausted"
            return None
        logger.info(
            "game-plan: asking once more, at %s effort, for just the JSON plan (turn %d)", effort, turn_num
        )
        try:
            response = self._complete(
                prompt,
                user_message + self._RETRY_NUDGE,
                cancel=cancel,
                effort=effort,
                deadline=deadline,
                compact=compact,
            )
        except Exception as e:
            if cancel is not None and cancel.is_set():
                return None
            logger.warning("game-plan retry call failed (keeping prior plan): %s", e)
            self._reform_failure = "call failed"
            return None
        plan = self._usable_plan(response, turn_num, cancel=cancel, effort=effort)
        if plan is not None:
            logger.info("game-plan retry produced a usable plan (turn %d)", turn_num)
        return plan

    def _complete(
        self,
        system_prompt: str,
        user_message: str,
        *,
        cancel: threading.Event | None = None,
        effort: str | None = None,
        deadline: float | None = None,
        compact: bool | None = None,
    ) -> str:
        """Call the backend for a background strategy plan.

        Background strategy: high reasoning effort (the per-decision calls
        use low) with a larger token/time budget (_PLAN_MAX_TOKENS, 75 s).
        Labelled as background work at low scheduling priority, and
        cancellable once its turn has passed, where the backend supports
        those keywords.
        """
        is_compact = (system_prompt == LIVE_PLAN_PROMPT) if compact is None else bool(compact)
        from arenamcp.language import is_non_english, language_prompt_instruction

        if is_non_english():
            lang_inst = language_prompt_instruction(
                json_prose_fields=(
                    "role_reason",
                    "hold",
                    "win_conditions",
                    "path",
                    "threat",
                    "develop_next",
                    "switch_if",
                    "resource_priorities",
                    "assumptions",
                    "lessons",
                ),
            )
        else:
            lang_inst = "Respond in English for all JSON text fields even if deck names or user notes are in another language."
        # Locale-specific JSON fields belong to this task. Keep the system
        # shared with decisions and the complete first attempt ahead of retries.
        if lang_inst:
            base = user_message.removesuffix(self._RETRY_NUDGE)
            if not base.endswith(lang_inst):
                user_message = f"{base}\n\n{lang_inst}" + user_message[len(base) :]
        labels = accepted_call_kwargs(
            self._backend,
            call_class=self._CALL_CLASS,
            priority=BACKGROUND_PRIORITY,
            cancel_event=cancel,
            response_format={"type": "json_object"} if is_compact else None,
            lane_wait_s=self._PLAN_LANE_WAIT_S,
        )
        # The game may have ended during context construction.
        if getattr(cancel, "_cancel_source", None) == "match_reset":
            return ""
        remaining = self._timeout if deadline is None else min(self._timeout, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("game-plan reform time budget exhausted")
        timing = self._opening_timing
        if (
            timing is not None
            and cancel is not None
            and cancel is self._inflight_cancel
            and self._plan_attempts == 1
        ):
            timing.mark("backend_dispatch_ms")  # client call boundary, not server admission
        return self._backend.complete(
            system_prompt,
            user_message,
            self._COMPACT_PLAN_MAX_TOKENS if is_compact else self._PLAN_MAX_TOKENS,
            temperature=0.0,
            request_timeout_s=remaining,
            background=True,
            reasoning_effort=effort or self._PLAN_REASONING_EFFORT,
            **labels,
        )

    @staticmethod
    def _parse(response: str, turn_num: int) -> GamePlan | None:
        if not response or not isinstance(response, str):
            return None
        text = response.strip()
        if is_backend_error_text(text):
            return None
        # The whole answer, fences and all: the plan is not always in the first
        # fenced block (a broken draft, then the plan again below it; #114).
        found = _plan_object(text)
        if found is None:
            return None
        data, blob = found

        wins_raw = data.get("win_conditions") or data.get("win_condition") or []
        if isinstance(wins_raw, str):
            wins = [wins_raw.strip()] if wins_raw.strip() else []
        elif isinstance(wins_raw, list):
            wins = [str(w).strip() for w in wins_raw if str(w).strip()][:2]
        else:
            wins = []

        def items(key):
            value = data.get(key)
            if isinstance(value, str):
                return [value.strip()] if value.strip() else []
            return (
                [item.strip() for item in value if isinstance(item, str) and item.strip()][:8]
                if isinstance(value, list)
                else []
            )

        turns = data.get("turns") or data.get("turn_plan") or []
        if isinstance(turns, dict):
            turns = [
                dict(value, turn=key) if isinstance(value, dict) else {"turn": key}
                for key, value in turns.items()
            ]
        return GamePlan(
            win_conditions=wins,
            path=str(data.get("path", "") or "").strip(),
            threat=str(data.get("threat", "") or "").strip(),
            develop_next=str(data.get("develop_next", "") or "").strip(),
            turn_formed=turn_num,
            raw=blob,
            active_mechanisms=items("active_mechanisms"),
            resource_priorities=items("resource_priorities"),
            assumptions=items("assumptions"),
            role=str(data.get("role", "") or "").strip().lower(),
            role_reason=str(data.get("role_reason", "") or "").strip(),
            # Kept raw until validate_plan maps them to absolute turns.
            turn_plan=[t for t in turns if isinstance(t, dict)][:3] if isinstance(turns, list) else [],
            switch_if=items("switch_if"),
            lessons=items("lessons")[:4],
        )
