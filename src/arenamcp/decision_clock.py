"""Arena's decision clock for our seat, read from Player.log timer messages.

Arena sends a ``GREMessageType_TimerStateMessage`` when a seat's timers start
running visibly (the rope), with the seat at message level and each timer as
``durationSec`` / ``elapsedSec`` / ``elapsedMs`` / ``running`` / ``behavior``::

    {"seatId": 1, "timers": [
        {"timerId": 3, "type": "TimerType_ActivePlayer", "durationSec": 140,
         "elapsedSec": 13, "running": true, "behavior": "TimerBehavior_TakeControl"},
        {"timerId": 6, "type": "TimerType_Inactivity", "durationSec": 150,
         "running": true, "behavior": "TimerBehavior_Timeout"}]}

``TakeControl`` expiry is the rope running out (a ``TimeoutMessage``, Arena
takes over); ``Timeout`` expiry loses the game (``ResultReason_Timeout``,
2026-10-18 18:38:20 after an unanswered Search). These messages are sparse —
15 in a whole game — and nothing says when a timer stops, so a reading only
describes the request that was pending when it arrived: callers pass
``not_before`` (when the request appeared) and older readings are ignored.

The wall-clock time a reading was made comes from the event's own
``timestamp`` (ms), so a log read late (startup catch-up) is not mistaken
for a fresh clock.

GameStateMessages carry the same timers (``timers``, each with its
``timerId``; ``players[].timerIds`` says whose) whenever one changes —
started, stopped, extended — so between TimerStateMessages the clock is still
in the log: a turn spent on a cast/cancel loop (2026-10-19 11:12:52-11:14:00)
sent no TimerStateMessage at all, but every GameStateMessage reported our
ActivePlayer timer running. gamestate merges both per timer
(:func:`seat_entry`); :func:`wrap_up_reason` reads our turn's rope from it.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

# Behaviors whose expiry costs us: the rope (Arena acts for us) or the game.
_DEADLINE_BEHAVIORS = frozenset({"TimerBehavior_TakeControl", "TimerBehavior_Timeout"})
# Real GreToClientEvent timestamps are Unix epoch milliseconds (2020-01-01..);
# synthetic test numbers ("0", "1000") or future clock skew fall back to now.
_MIN_EPOCH_S = 1_577_836_800.0
_MAX_FUTURE_SKEW_S = 24 * 3600.0

# A server timestamp and the machine clock are not necessarily synchronized.
# The Windows VM on 2026-11-04 was 54 minutes ahead: fresh commander prompts
# appeared thousands of seconds overdue. Old catch-up readings are equally
# unsuitable for automatic deadline decisions. Do not rebase either to now.
_MAX_READING_AGE_S = 300.0
_READING_FUTURE_TOLERANCE_S = 5.0


def _reading_age(entry: dict[str, Any], now: float) -> float | None:
    """Elapsed seconds, or unknown for stale/skewed readings; bridge reads are fresh."""
    received = entry.get("received_at")
    if received is None:
        return 0.0
    try:
        age = now - float(received)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(age) or not -_READING_FUTURE_TOLERANCE_S <= age <= _MAX_READING_AGE_S:
        return None
    return max(0.0, age)


def event_wall_time(payload: dict[str, Any] | None, now: float | None = None) -> float:
    """Wall-clock seconds of a GreToClientEvent from its ``timestamp`` (ms), else now."""
    now = time.time() if now is None else now
    raw = (payload or {}).get("timestamp") if isinstance(payload, dict) else None
    try:
        stamp = float(raw) / 1000.0
    except (TypeError, ValueError):
        return now
    return stamp if _MIN_EPOCH_S <= stamp <= now + _MAX_FUTURE_SKEW_S else now


def _seconds(timer: dict[str, Any], key_ms: str, key_s: str) -> float:
    if key_ms in timer:
        try:
            return float(timer[key_ms]) / 1000.0
        except (TypeError, ValueError):
            pass
    try:
        return float(timer.get(key_s) or 0)
    except (TypeError, ValueError):
        return 0.0


def timer_entry(timer_msg: dict[str, Any], received_at: float) -> tuple[int, dict[str, Any]] | None:
    """``(seat, entry)`` for a real-format timerStateMessage, or None for other shapes.

    ``entry`` keeps the legacy snapshot keys (``time_remaining_ms``,
    ``timer_type``, ``behavior``, ``is_ticking``) for the soonest running
    deadline, plus every running deadline and ``received_at``.
    """
    if not isinstance(timer_msg, dict):
        return None
    try:
        seat = int(timer_msg.get("seatId") or 0)
    except (TypeError, ValueError):
        return None
    timers = timer_msg.get("timers")
    if isinstance(timers, dict):
        timers = [timers]
    if not seat or not isinstance(timers, list):
        return None
    timers = [timer for timer in timers if isinstance(timer, dict)]
    if not any("durationSec" in timer for timer in timers):
        return None
    return seat, seat_entry([(timer, received_at) for timer in timers], received_at)


# The rope: the active player's turn budget and the other player's response
# budget. Arena adds time to them as the player acts (61 s + 7 s per action
# seen 2026-10-19); their TakeControl expiry is a TimeoutMessage.
_ROPE_TYPES = ("TimerType_ActivePlayer", "TimerType_NonActivePlayer")


def seat_entry(timers: list[tuple], received_at: float) -> dict[str, Any]:
    """The ``timer_state`` entry for one seat from its latest report of each timer.

    Each timer comes as ``(timer, reported_at[, turn])`` (a GameStateMessage
    reports only the timers that changed); a running one has run on since, so
    every remaining time is as of ``received_at``. Besides the soonest running
    deadline (the legacy keys), ``rope_s`` / ``rope_running`` / ``rope_turn``
    give each rope timer's time left, paused or not, and the turn it was read
    in (a turn's first request comes before Arena resets the rope).
    """
    running, rope, rope_running, rope_turn = [], {}, {}, {}
    for report in timers:
        timer, at = report[0], report[1]
        turn = report[2] if len(report) > 2 else None
        if timer.get("behavior") not in _DEADLINE_BEHAVIORS:
            continue
        duration = _seconds(timer, "durationMs", "durationSec")
        if duration <= 0:
            continue
        remaining = duration - _seconds(timer, "elapsedMs", "elapsedSec")
        if timer.get("running"):
            remaining -= max(0.0, float(received_at) - float(at))
        remaining = max(0.0, remaining)
        kind = str(timer.get("type") or "")
        if kind in _ROPE_TYPES:
            rope[kind] = remaining
            rope_running[kind] = bool(timer.get("running"))
            rope_turn[kind] = turn
        if timer.get("running"):
            running.append(
                {"type": kind, "behavior": str(timer.get("behavior") or ""), "remaining_s": remaining}
            )
    soonest = min(running, key=lambda timer: timer["remaining_s"]) if running else None
    return {
        "time_remaining_ms": int(soonest["remaining_s"] * 1000) if soonest else 0,
        "timer_type": soonest["type"] if soonest else "",
        "behavior": soonest["behavior"] if soonest else "",
        "is_ticking": bool(running),
        "running": running,
        "rope_s": rope,
        "rope_running": rope_running,
        "rope_turn": rope_turn,
        "received_at": float(received_at),
    }


def timeout_entry(timeout_msg: dict[str, Any], received_at: float) -> tuple[int, dict[str, Any]] | None:
    """``(seat, entry)`` for a ``timeoutMessage``: that seat's rope just ran out."""
    if not isinstance(timeout_msg, dict):
        return None
    try:
        seat = int(timeout_msg.get("seatId") or 0)
    except (TypeError, ValueError):
        return None
    if not seat:
        return None
    timer = timeout_msg.get("timer") if isinstance(timeout_msg.get("timer"), dict) else {}
    return seat, {
        "time_remaining_ms": 0,
        "timer_type": str(timer.get("type") or ""),
        "behavior": str(timer.get("behavior") or ""),
        "is_ticking": True,
        "running": [],
        "timed_out": True,
        "received_at": float(received_at),
    }


def seconds_remaining(
    timer_state: dict[Any, Any] | None,
    seat: int | None,
    *,
    now: float | None = None,
    not_before: float | None = None,
) -> float | None:
    """Seconds left on our seat's soonest running deadline, or None when unknown.

    A reading made before ``not_before`` (wall clock) belongs to an earlier
    window and is ignored. Bridge-provided entries carry no ``received_at``
    and are read as current.
    """
    if not timer_state or not seat:
        return None
    entry = timer_state.get(seat)
    if entry is None:
        entry = timer_state.get(str(seat))
    if not isinstance(entry, dict) or not entry.get("is_ticking"):
        return None
    now = time.time() if now is None else now
    age = _reading_age(entry, now)
    if age is None:
        return None
    received = entry.get("received_at")
    received = now if received is None else float(received)
    if not_before is not None and received < not_before:
        return None
    try:
        remaining = float(entry.get("time_remaining_ms") or 0) / 1000.0
    except (TypeError, ValueError):
        return None
    return remaining - age


def decision_seconds_remaining(
    state: dict[str, Any], *, now: float | None = None, not_before: float | None = None
) -> float | None:
    """A fresh request deadline or the still-running rope for this exact turn.

    Active/nonactive rope reports span multiple requests. Their turn identity,
    not the current request's first observation, establishes freshness. Other
    timer types still require a recent report so stale windows cannot authorize
    a default in a later phase or game.
    """
    if state.get("match_ended"):
        return None
    now = time.time() if now is None else now
    turn = state.get("turn") or {}
    seat = state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")), None
    )
    timers = state.get("timer_state") or {}
    remaining = seconds_remaining(timers, seat, now=now, not_before=not_before)
    entry = timers.get(seat, timers.get(str(seat)))
    if not isinstance(entry, dict) or not seat or not turn.get("turn_number"):
        return remaining
    active = turn.get("active_player")
    if not active:
        return remaining
    kind = "TimerType_ActivePlayer" if active == seat else "TimerType_NonActivePlayer"
    reported_kind = entry.get("timer_type")
    known_turns = entry.get("rope_turn") or {}
    if reported_kind in known_turns and (
        reported_kind != kind or known_turns[reported_kind] != turn["turn_number"]
    ):
        remaining = None
    if (entry.get("rope_turn") or {}).get(kind) != turn["turn_number"] or not (
        entry.get("rope_running") or {}
    ).get(kind):
        return remaining
    rope = (entry.get("rope_s") or {}).get(kind)
    if not isinstance(rope, (int, float)):
        return remaining
    age = _reading_age(entry, now)
    if age is None:
        return None
    rope -= age
    return rope if remaining is None else min(rope, remaining)


# Default protected reserves (seconds) when building an end-to-end decision budget.
# Their sum matches model_deadline's default reserve_s (5.0s) so existing clock
# cutoffs stay aligned while every stage shares one monotonic deadline.
DEFAULT_EXECUTION_RESERVE_S = 2.0
DEFAULT_RECONCILIATION_RESERVE_S = 1.5
DEFAULT_SAFETY_MARGIN_S = 1.5
DEFAULT_TOTAL_RESERVE_S = (
    DEFAULT_EXECUTION_RESERVE_S + DEFAULT_RECONCILIATION_RESERVE_S + DEFAULT_SAFETY_MARGIN_S
)
DEFAULT_FALLBACK_BUDGET_S = 20.0


@dataclass(frozen=True)
class DecisionBudget:
    """Single monotonic deadline budget shared across all stages of one decision.

    Created once when an actionable request is established, then passed through
    state reconciliation, search/prompt preparation, model calls, rechecks, and
    submission so earlier stages deduct from the same budget and never consume
    the protected execution reserve.
    """

    request_id: str
    observed_at: float
    hard_deadline: float
    execution_reserve: float
    soft_deadline: float
    reconciliation_reserve: float = DEFAULT_RECONCILIATION_RESERVE_S
    safety_margin: float = DEFAULT_SAFETY_MARGIN_S
    clock_known: bool = False

    def remaining(self, now: float | None = None) -> float:
        """Total seconds remaining until the hard deadline."""
        current = time.monotonic() if now is None else now
        return max(0.0, self.hard_deadline - current)

    def remaining_ms(self, now: float | None = None) -> int:
        """Whole milliseconds remaining until the hard deadline (floored, 0 when expired)."""
        rem = self.remaining(now)
        if rem <= 0.0:
            return 0
        return max(0, int(math.floor(rem * 1000.0)))

    def bridge_expires_in_ms(
        self,
        *,
        max_ms: int | None = 4000,
        now: float | None = None,
    ) -> int:
        """Wire ``expires_in_ms`` derived from ``hard_deadline``; returns 0 if already expired.

        Never inflates past the remaining hard deadline and floors cleanly to
        whole milliseconds so callers fail closed once the budget expires.
        """
        rem_ms = self.remaining_ms(now)
        if rem_ms <= 0:
            return 0
        if max_ms is not None and max_ms > 0:
            return min(rem_ms, int(max_ms))
        return rem_ms

    def bridge_read_timeout(
        self,
        default_timeout: float,
        *,
        grace_s: float = 0.5,
        now: float | None = None,
    ) -> float:
        """Bound a bridge socket read wait by the active hard deadline (0.0 if expired)."""
        rem = self.remaining(now)
        if rem <= 0.0:
            return 0.0
        cap = max(0.05, float(default_timeout))
        return min(cap, max(0.25, rem + max(0.0, float(grace_s))))

    def planning_remaining(self, now: float | None = None) -> float:
        """Usable seconds remaining for optional search/model inference before the soft cutoff."""
        current = time.monotonic() if now is None else now
        return max(0.0, self.soft_deadline - current)

    def elapsed(self, now: float | None = None) -> float:
        """Seconds elapsed since this decision request was first observed."""
        current = time.monotonic() if now is None else now
        return max(0.0, current - self.observed_at)

    def expired(self, now: float | None = None) -> bool:
        """True once the hard deadline has elapsed."""
        return self.remaining(now) <= 0.0

    def planning_expired(self, now: float | None = None) -> bool:
        """True once optional search/inference must yield to preserve execution reserve."""
        return self.planning_remaining(now) <= 0.0

    def reconciliation_timeout(self, max_wait: float, now: float | None = None) -> float:
        """Max seconds state reconciliation may wait without consuming the execution reserve."""
        current = time.monotonic() if now is None else now
        cap = max(0.0, float(max_wait))
        protected = max(0.0, self.execution_reserve) + (
            max(0.0, self.safety_margin) if self.clock_known else 0.0
        )
        available = max(0.0, self.hard_deadline - protected - current)
        return min(cap, available)

    def model_timeout(self, cap_s: float, now: float | None = None) -> float:
        """Seconds available for a model call capped by both ``cap_s`` and ``soft_deadline``."""
        return max(0.0, min(max(0.0, float(cap_s)), self.planning_remaining(now)))

    def tighten_from_state(
        self,
        state: dict[str, Any],
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> DecisionBudget:
        """Update with a fresher clock reading without relaxing an already-known deadline."""
        wall = time.time() if now_wall is None else now_wall
        mono = time.monotonic() if now_mono is None else now_mono
        remaining = decision_seconds_remaining(state, now=wall, not_before=wall - 3.0)
        if remaining is None:
            return self
        total_reserve = (
            max(0.0, self.execution_reserve)
            + max(0.0, self.reconciliation_reserve)
            + max(0.0, self.safety_margin)
        )
        candidate_hard = mono + max(0.0, remaining)
        candidate_soft = mono + max(0.0, remaining - total_reserve)
        if self.clock_known:
            hard = min(self.hard_deadline, candidate_hard)
            soft = min(self.soft_deadline, candidate_soft, hard)
        else:
            hard = candidate_hard
            soft = min(candidate_soft, hard)
        return DecisionBudget(
            request_id=self.request_id,
            observed_at=self.observed_at,
            hard_deadline=hard,
            execution_reserve=self.execution_reserve,
            soft_deadline=soft,
            reconciliation_reserve=self.reconciliation_reserve,
            safety_margin=self.safety_margin,
            clock_known=True,
        )

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        """Structured stage-timing metrics for diagnostics and telemetry."""
        current = time.monotonic() if now is None else now
        return {
            "request_id": self.request_id,
            "clock_known": self.clock_known,
            "elapsed_ms": round(self.elapsed(current) * 1000.0, 1),
            "remaining_s": round(self.remaining(current), 3),
            "planning_remaining_s": round(self.planning_remaining(current), 3),
            "execution_reserve_s": round(self.execution_reserve, 3),
        }


def build_decision_budget(
    state: dict[str, Any] | None,
    *,
    request_id: str = "",
    fallback_budget_s: float = DEFAULT_FALLBACK_BUDGET_S,
    execution_reserve: float = DEFAULT_EXECUTION_RESERVE_S,
    reconciliation_reserve: float = DEFAULT_RECONCILIATION_RESERVE_S,
    safety_margin: float = DEFAULT_SAFETY_MARGIN_S,
    now_wall: float | None = None,
    now_mono: float | None = None,
) -> DecisionBudget:
    """Create a single end-to-end ``DecisionBudget`` for an actionable decision request."""
    wall = time.time() if now_wall is None else now_wall
    mono = time.monotonic() if now_mono is None else now_mono
    exec_res = max(0.0, float(execution_reserve))
    recon_res = max(0.0, float(reconciliation_reserve))
    safety = max(0.0, float(safety_margin))
    remaining = (
        decision_seconds_remaining(state, now=wall, not_before=wall - 3.0)
        if isinstance(state, dict)
        else None
    )
    if remaining is not None:
        total_reserve = exec_res + recon_res + safety
        hard = mono + max(0.0, remaining)
        soft = mono + max(0.0, remaining - total_reserve)
        return DecisionBudget(
            request_id=str(request_id or ""),
            observed_at=mono,
            hard_deadline=hard,
            execution_reserve=exec_res,
            soft_deadline=min(soft, hard),
            reconciliation_reserve=recon_res,
            safety_margin=safety,
            clock_known=True,
        )
    fallback = max(0.0, float(fallback_budget_s))
    hard = mono + fallback
    soft = mono + max(0.0, fallback - exec_res)
    return DecisionBudget(
        request_id=str(request_id or ""),
        observed_at=mono,
        hard_deadline=hard,
        execution_reserve=exec_res,
        soft_deadline=min(soft, hard),
        reconciliation_reserve=recon_res,
        safety_margin=safety,
        clock_known=False,
    )


def model_deadline(state: dict[str, Any], *, reserve_s: float = DEFAULT_TOTAL_RESERVE_S) -> float | None:
    """Monotonic deadline leaving time for the existing safe default/submission."""
    now = time.time()
    remaining = decision_seconds_remaining(state, now=now, not_before=now - 3.0)
    return None if remaining is None else time.monotonic() + max(0.0, remaining - reserve_s)


# Our turn's rope this low: stop starting optional plays (each costs a model
# call or several) and move on to the attack / the pass. The decision
# watchdog's CLOCK_MARGIN_S takes over at the same mark for an unanswered
# request.
WRAP_UP_REMAINING_S = 20.0


def wrap_up_reason(
    timer_state: dict[Any, Any] | None,
    seat: int | None,
    turn: int,
    active_player: int | None,
    *,
    now: float | None = None,
    threshold: float = WRAP_UP_REMAINING_S,
) -> str:
    """Why this turn of ours must wrap up now, or "".

    2026-10-19 (match 115944ce T8, #66): a cast/cancel loop spent the whole
    turn clock — Arena's TimeoutMessage for our seat at 11:14:00 used up a
    banked timeout, and 30 s later Arena's AI took our seat over, cancelled
    the pending cast and passed Main 1. The clock was in the log all along
    (GameStateMessage timers: ActivePlayer 75 s, 56 s elapsed at 11:13:41)
    but only a TimeoutMessage was ever logged.

    Wrap up once Arena has reported a timeout for our seat this turn, or when
    our turn's rope (read this turn) is down to ``threshold`` seconds.
    """
    if not timer_state or not seat or not turn:
        return ""
    entry = timer_state.get(seat)
    if entry is None:
        entry = timer_state.get(str(seat))
    if not isinstance(entry, dict):
        return ""
    if entry.get("timed_out_turn") == turn:
        return "Arena's turn timer already ran out on us this turn"
    if active_player != seat or (entry.get("rope_turn") or {}).get("TimerType_ActivePlayer") != turn:
        return ""
    now = time.time() if now is None else now
    age = _reading_age(entry, now)
    if age is None:
        return ""
    rope = (entry.get("rope_s") or {}).get("TimerType_ActivePlayer")
    if not isinstance(rope, (int, float)):
        return ""
    if (entry.get("rope_running") or {}).get("TimerType_ActivePlayer"):
        rope -= age
    if rope > threshold:
        return ""
    return f"{max(0.0, rope):.0f}s left on our turn clock"
