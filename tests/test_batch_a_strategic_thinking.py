"""Batch A regression & opposite-control tests: isolated strategic thinking-ON & priority."""

from __future__ import annotations

import json
import threading
import time

from arenamcp.action_types import LLMUnavailableError
from arenamcp.backends.proxy import ProxyBackend
from arenamcp.game_plan import (
    GAME_PLAN_INSTRUCTIONS,
    LIVE_PLAN_INSTRUCTIONS,
    GamePlan,
    GamePlanManager,
    live_decision_call,
)


def _plan_json(win: str = "Beatdown with Hired Claw") -> str:
    return json.dumps(
        {
            "role": "aggressor",
            "win_conditions": [win],
            "path": "Curve creatures and burn face",
            "threat": "Board wipe on turn 4",
            "develop_next": "Cast Hired Claw",
            "turns": [
                {"turn": "T", "land": "Mountain", "cast": [], "attack": "all", "hold": ""},
                {"turn": "T+1", "land": "", "cast": [], "attack": "all", "hold": ""},
            ],
            "switch_if": ["opponent stabilizes above 15 life"],
        }
    )


def _state(turn: int = 3) -> dict:
    return {
        "turn": {
            "turn_number": turn,
            "active_player": 2,
            "priority_player": 1,
            "phase": "Phase_Main1",
            "step": "",
        },
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 20, "lands_played": 0},
            {"seat_id": 2, "is_local": False, "life_total": 20, "lands_played": 0},
        ],
        "hand": [],
        "battlefield": [],
        "stack": [],
        "graveyard": [],
        "exile": [],
    }


def test_isolated_current_game_plan_is_not_preempted_by_live_decisions(monkeypatch):
    """Reported case (#6401): hosted 'current' (GPU 1 strategic lane) keeps running during live clicks."""
    monkeypatch.delenv("ARENAMCP_PREEMPT_GAME_PLAN", raising=False)
    entered = threading.Event()
    release = threading.Event()
    done = threading.Event()
    calls: list[dict] = []

    class HostedCurrentBackend:
        model = "current"

        def complete(self, system, user, max_tokens, **kwargs):
            calls.append({"user": user, "max_tokens": max_tokens, **kwargs})
            entered.set()
            release.wait(3.0)
            return _plan_json()

    mgr = GamePlanManager(HostedCurrentBackend(), separate_strategy_planning=False)
    try:
        with live_decision_call():
            # Isolated strategic lane starts cleanly even while a tactical call is in flight.
            assert mgr.request_reform(_state(turn=3), on_updated=done.set) is True
        assert entered.wait(2.0)
        # Live decision arrival must NOT preempt/kill the isolated strategic plan.
        assert mgr.cancel_in_flight_for_decision() is False
        assert mgr.yield_for_decision() is False
        assert mgr._inflight is True
        assert mgr._plan_cancels == 0
    finally:
        release.set()
    assert done.wait(3.0)
    assert mgr._plan is not None
    # Thinking-ON full strategic instructions, NOT compact effort="none".
    assert calls and GAME_PLAN_INSTRUCTIONS in calls[0]["user"]
    assert LIVE_PLAN_INSTRUCTIONS not in calls[0]["user"]
    assert calls[0]["reasoning_effort"] != "none"
    assert calls[0]["max_tokens"] == GamePlanManager._PLAN_MAX_TOKENS


def test_preempt_override_env_restores_legacy_single_slot_preemption(monkeypatch):
    """Opposite control: ARENAMCP_PREEMPT_GAME_PLAN=1 still preempts even on model='current'."""
    monkeypatch.setenv("ARENAMCP_PREEMPT_GAME_PLAN", "1")
    entered = threading.Event()
    release = threading.Event()

    class HostedCurrentBackend:
        model = "current"

        def complete(self, *args, **kwargs):
            entered.set()
            cancel = kwargs.get("cancel_event")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if release.is_set() or (cancel is not None and cancel.is_set()):
                    raise LLMUnavailableError("preempted")
                time.sleep(0.01)
            return _plan_json()

    mgr = GamePlanManager(HostedCurrentBackend(), separate_strategy_planning=False)
    try:
        assert mgr.request_reform(_state(turn=3)) is True
        assert entered.wait(2.0)
        assert mgr.cancel_in_flight_for_decision() is True
        assert mgr._inflight is False
        assert mgr._plan_cancels == 1
    finally:
        release.set()


def test_current_pivots_keep_thinking_on_until_two_supersedes():
    """Reported case: switch_if/threat pivots on 'current' keep thinking ON; 2 supersedes fall back."""
    calls: list[dict] = []

    class CaptureBackend:
        model = "current"

        def complete(self, system, user, max_tokens, **kwargs):
            calls.append({"user": user, "max_tokens": max_tokens, **kwargs})
            return _plan_json()

    mgr = GamePlanManager(CaptureBackend(), separate_strategy_planning=False)
    mgr._plan = GamePlan(win_conditions=["old"], path="old", turn_formed=2)

    assert mgr._reform(_state(turn=4), 4, reason="switch_if met") is not None
    assert GAME_PLAN_INSTRUCTIONS in calls[-1]["user"]
    assert calls[-1]["reasoning_effort"] == "high"

    # Opposite control: after 2 consecutive supersedes, fall back to bounded compact mode.
    mgr._consecutive_supersedes = 2
    assert mgr._reform(_state(turn=5), 5, reason="switch_if met") is not None
    assert LIVE_PLAN_INSTRUCTIONS in calls[-1]["user"]
    assert calls[-1]["reasoning_effort"] == "none"


def test_create_online_enables_priority_for_current_and_disables_for_test_model():
    online = ProxyBackend.create_online(
        model="current", license_key="test-key", base_url="http://127.0.0.1:9/v1"
    )
    assert online._priority_supported() is True
    assert online._resolve_priority(10, is_background=True) == 10

    # Opposite control: test models (OpenRouter) do not advertise vLLM priority support.
    test_be = ProxyBackend.create_online(
        model="or-gemma-4-31b", license_key="test-key", base_url="http://127.0.0.1:9/v1"
    )
    assert test_be._priority_supported() is False
    assert test_be._resolve_priority(10, is_background=True) is None
    # Routed OpenRouter override on an online "current" backend also suppresses vLLM priority.
    assert online._resolve_priority(10, is_background=True, routed_model="or-qwen35") is None


def test_sentinel_error_triggers_compact_fallback_on_next_reform():
    """Reviewer P1 #4: ProxyBackend sentinel error strings must advance _consecutive_failures."""
    calls: list[dict] = []

    class _SentinelThenGoodBackend:
        model = "current"

        def __init__(self):
            self.n = 0

        def complete(self, system, user, max_tokens=2800, **kwargs):
            self.n += 1
            calls.append({"system": system, "user": user, "max_tokens": max_tokens, **kwargs})
            if self.n == 1:
                return "[BACKEND ERROR] stream timeout"
            return _plan_json()

    mgr = GamePlanManager(_SentinelThenGoodBackend())
    assert mgr.maybe_reform(_state(turn=1)) is None
    assert mgr._consecutive_failures == 1
    plan = mgr.maybe_reform(_state(turn=2))
    assert plan is not None
    assert calls[0]["reasoning_effort"] == "low"
    assert calls[1]["reasoning_effort"] == "none"
    assert calls[1]["max_tokens"] == 2048
    assert LIVE_PLAN_INSTRUCTIONS in calls[1]["user"]


def test_action_planner_yield_background_does_not_mark_isolated_current_busy():
    """Reviewer P1 #5: isolated GPU 1 strategic lane never marks GPU 0 decisions as plan_in_flight."""
    from arenamcp.action_planner import ActionPlanner

    started = threading.Event()
    release = threading.Event()
    done = threading.Event()

    class _BlockingCurrentBackend:
        model = "current"

        def complete(self, system, user, max_tokens=2800, **kwargs):
            started.set()
            release.wait(3.0)
            return _plan_json()

    mgr = GamePlanManager(_BlockingCurrentBackend())
    planner = ActionPlanner(backend=None, land_drop_first=False)
    planner.set_background_yield(mgr.yield_for_decision)

    assert mgr.request_reform(_state(turn=2), on_updated=done.set) is True
    assert started.wait(timeout=3.0)
    try:
        # _yield_background returns True (no GPU 0 contention), and GPU 1 reform stays uncancelled.
        assert planner._yield_background() is True
        assert mgr._inflight_cancel is not None and not mgr._inflight_cancel.is_set()
    finally:
        release.set()
        done.wait(timeout=3.0)
