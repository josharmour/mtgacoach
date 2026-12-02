"""Phase 1 tests: live-decision game-plan preemption, Leg-1 preservation, and proactive fallback."""

from __future__ import annotations

import json
import threading
import time
from unittest.mock import Mock

import pytest
from tests.test_a3_outcome import REASON as FURY_FALSE_REASON
from tests.test_a3_outcome import fixture as a3_fury_fixture
from tests.test_game_plan import _plan_json
from tests.test_game_plan import _state as gp_state

from arenamcp.action_planner import ActionPlanner, SecondLookError
from arenamcp.action_types import LLMUnavailableError
from arenamcp.autopilot import AutopilotEngine
from arenamcp.decisions import DecisionOption, PendingDecision
from arenamcp.game_plan import GamePlan, GamePlanManager, live_decision_call, live_decision_inflight


def _land(iid: int, name: str = "Mountain", *, seat: int = 1, tapped: bool = False) -> dict:
    return {
        "instance_id": iid,
        "name": name,
        "type_line": f"Basic Land — {name}",
        "oracle_text": "{T}: Add {R}.",
        "card_types": ["CardType_Land"],
        "subtypes": [name],
        "controller_seat_id": seat,
        "owner_seat_id": seat,
        "is_tapped": tapped,
    }


def _creature(
    iid: int,
    name: str,
    *,
    cost: str = "{1}{R}",
    power: int = 2,
    toughness: int = 2,
    oracle: str = "",
    seat: int = 1,
    turn_entered: int = 1,
) -> dict:
    return {
        "instance_id": iid,
        "name": name,
        "type_line": "Creature — Human Warrior",
        "mana_cost": cost,
        "oracle_text": oracle,
        "card_types": ["CardType_Creature"],
        "power": power,
        "toughness": toughness,
        "controller_seat_id": seat,
        "owner_seat_id": seat,
        "is_tapped": False,
        "turn_entered_battlefield": turn_entered,
    }


def _main1_state(
    *,
    hand: list[dict],
    battlefield: list[dict],
    active_player: int = 1,
    phase: str = "Phase_Main1",
    stack: list[dict] | None = None,
    turn_number: int = 3,
    lands_played: int = 0,
) -> dict:
    return {
        "match_id": "phase1-test-match",
        "local_seat_id": 1,
        "turn": {
            "turn_number": turn_number,
            "active_player": active_player,
            "priority_player": 1,
            "phase": phase,
            "step": "",
        },
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 20, "lands_played": lands_played},
            {"seat_id": 2, "is_local": False, "life_total": 20, "lands_played": 0},
        ],
        "hand": hand,
        "battlefield": battlefield,
        "stack": stack or [],
        "graveyard": [],
        "exile": [],
    }


# --- 1. Background game_plan preemption & live_decision_call gating ------------------


def test_cancel_in_flight_for_decision_preempts_initial_and_older_reforms(plan_threads):
    """Reported case: cancel_in_flight_for_decision cancels even initial (_plan=None) and >4s reforms."""
    entered = threading.Event()
    release = threading.Event()

    class HangingBackend:
        def complete(self, *args, **kwargs):
            entered.set()
            cancel = kwargs.get("cancel_event")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if release.is_set() or (cancel is not None and cancel.is_set()):
                    raise LLMUnavailableError("cancelled")
                time.sleep(0.01)
            return _plan_json()

    mgr = GamePlanManager(HangingBackend(), separate_strategy_planning=False)
    try:
        assert mgr.request_reform(gp_state(turn=3)) is True
        assert entered.wait(2.0)
        assert mgr._plan is None
        # Legacy yield_for_decision refused to cancel initial plan (_plan is None),
        # causing plan_in_flight=True downgrades & Leg-2 blocks.
        assert mgr.yield_for_decision() is False
        assert mgr._inflight is True

        # New unconditional live-decision preemption cancels it immediately.
        assert mgr.cancel_in_flight_for_decision() is True
        assert mgr._inflight is False
        assert mgr._plan_cancels == 1
        assert mgr._last_attempt_at is None
    finally:
        release.set()

    # Older (>4s) reform when a plan already exists is also preempted and armed for resume.
    entered.clear()
    release.clear()
    mgr._plan = GamePlan(win_conditions=["win"], path="attack", turn_formed=2)
    try:
        assert mgr.request_reform(gp_state(turn=4)) is True
        assert entered.wait(2.0)
        mgr._inflight_started_at = time.monotonic() - 10.0
        assert mgr.yield_for_decision() is False
        assert mgr.cancel_in_flight_for_decision() is True
        assert mgr._inflight is False
        assert mgr._resume_after_yield is True
    finally:
        release.set()


def test_cancel_in_flight_for_decision_control_respects_separate_strategy_planning(plan_threads):
    """Opposite control: explicit separate_strategy_planning=True keeps isolated strategy lane running."""
    entered = threading.Event()
    release = threading.Event()
    done = threading.Event()

    class SlowBackend:
        def complete(self, *args, **kwargs):
            entered.set()
            release.wait(3.0)
            return _plan_json()

    mgr = GamePlanManager(SlowBackend(), separate_strategy_planning=True)
    try:
        assert mgr.request_reform(gp_state(turn=3), on_updated=done.set) is True
        assert entered.wait(2.0)
        assert mgr.cancel_in_flight_for_decision() is False
        assert mgr._inflight is True
        assert mgr._inflight_cancel is not None and not mgr._inflight_cancel.is_set()
    finally:
        release.set()
        assert done.wait(3.0)


def test_live_decision_call_blocks_background_reform_and_resumes_after_exit(plan_threads):
    """Background reforms must not start during a live decision, and must work once it exits."""
    calls = []
    done = threading.Event()

    class CountingBackend:
        def complete(self, *args, **kwargs):
            calls.append(kwargs)
            return _plan_json()

    mgr = GamePlanManager(CountingBackend(), separate_strategy_planning=False)
    assert live_decision_inflight() is False
    with live_decision_call():
        assert live_decision_inflight() is True
        assert mgr.request_reform(gp_state(turn=3)) is False
    assert live_decision_inflight() is False
    assert calls == []

    # Opposite control: outside live_decision_call(), reform dispatches normally.
    assert mgr.request_reform(gp_state(turn=3), on_updated=done.set) is True
    assert done.wait(3.0)
    assert len(calls) == 1


def test_autopilot_wires_preemption_so_pivotal_runs_high_even_with_initial_plan_inflight(
    monkeypatch, plan_threads
):
    """End-to-end: Autopilot preempts initial game_plan so pivotal thinking runs at high without Leg-2 block."""
    monkeypatch.setenv("ARENAMCP_PIVOTAL_THINKING", "1")
    plan_entered = threading.Event()
    plan_release = threading.Event()
    decision_efforts: list[str | None] = []

    class DualBackend:
        def complete(self, system, user, max_tokens, **kwargs):
            if kwargs.get("background"):
                plan_entered.set()
                cancel = kwargs.get("cancel_event")
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if plan_release.is_set() or (cancel is not None and cancel.is_set()):
                        raise LLMUnavailableError("preempted")
                    time.sleep(0.01)
                return _plan_json()
            decision_efforts.append(kwargs.get("reasoning_effort"))
            return json.dumps({"option_ids": ["idx:0"], "reasoning": "Cast our threat cleanly."})

    backend = DualBackend()
    planner = ActionPlanner(backend, separate_strategy_planning=False, land_drop_first=False)
    engine = AutopilotEngine.__new__(AutopilotEngine)
    engine._planner = planner
    mgr = GamePlanManager(backend, separate_strategy_planning=False)
    engine._game_plan_mgr = mgr
    planner.set_background_yield(mgr.cancel_in_flight_for_decision)

    bear = _creature(101, "Grizzly Bears", cost="{1}{R}", power=2, toughness=2)
    state = _main1_state(hand=[bear], battlefield=[_land(1), _land(2)], lands_played=1)
    dec = PendingDecision(
        (1, 1),
        "ActionsAvailable",
        (
            DecisionOption(
                "idx:0",
                "Cast Grizzly Bears",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 101},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )

    # Mark decision pivotal via unmodelled/engine signal so E4 wants high effort.
    monkeypatch.setattr(
        "arenamcp.selective_thinking.pivotal_evidence",
        lambda *a, **k: ("commander or engine cast",),
    )
    try:
        assert mgr.request_reform(gp_state(turn=3)) is True
        assert plan_entered.wait(2.0)
        assert mgr._inflight is True

        engine._preempt_background_plan_for_decision()
        assert mgr._inflight is False

        chosen = planner.plan_decision_options(dec, state)
        assert chosen == ["idx:0"]
        assert decision_efforts == ["high"]
        pivotal = planner.get_last_decision_trace().get("pivotal_thinking") or {}
        assert pivotal.get("high_calls") == 1
    finally:
        plan_release.set()


# --- 2. Preserve valid Leg-1 decisions on Leg-2 / second-look failure ----------------


def test_e4_promotion_busy_failure_preserves_valid_uncontradicted_leg1(monkeypatch):
    """Reported case (36/40 fleet busy blocks): preserve valid Leg-1 when E4 Leg-2 promotion fails."""
    monkeypatch.setenv("ARENAMCP_PIVOTAL_THINKING", "1")
    bear = _creature(
        101,
        "Runic Vanguard",
        cost="{1}{R}",
        power=2,
        toughness=2,
        oracle="Whenever Runic Vanguard attacks, scry 1.",
    )
    state = _main1_state(hand=[bear], battlefield=[_land(1), _land(2)], lands_played=1)
    dec = PendingDecision(
        (1, 2),
        "ActionsAvailable",
        (
            DecisionOption(
                "cast",
                "Cast Runic Vanguard",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 101},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )
    backend = Mock()
    backend.degraded = lambda: (
        True
    )  # forces Leg 1 low, and Leg 2 throws "no additional call while server or plan is busy"
    backend.complete.return_value = json.dumps(
        {"option_ids": ["cast"], "reasoning": "Deploy Runic Vanguard to apply pressure."}
    )
    planner = ActionPlanner(backend, separate_strategy_planning=False, land_drop_first=False)
    monkeypatch.setattr(planner, "_line_prompt_context", lambda *a: (None, "", {"cast": "scry unmodelled"}))

    chosen = planner.plan_decision_options(dec, state)
    assert chosen == ["cast"]
    trace = planner.get_last_decision_trace()
    assert trace["pivotal_thinking"]["promotion_fallback"] == "preserved_leg1"
    assert "busy" in trace["pivotal_thinking"]["promotion_error"].lower()
    assert "outcome_rejected_ids" not in trace


def test_e4_promotion_invalid_leg2_preserves_valid_leg1(monkeypatch):
    """When Leg-2 promotion produces an invalid selection, keep valid uncontradicted Leg-1."""
    monkeypatch.setenv("ARENAMCP_PIVOTAL_THINKING", "1")
    bear = _creature(
        101,
        "Runic Vanguard",
        cost="{1}{R}",
        power=2,
        toughness=2,
        oracle="Whenever Runic Vanguard attacks, scry 1.",
    )
    state = _main1_state(hand=[bear], battlefield=[_land(1), _land(2)], lands_played=1)
    dec = PendingDecision(
        (1, 3),
        "ActionsAvailable",
        (
            DecisionOption(
                "cast",
                "Cast Runic Vanguard",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 101},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )
    backend = Mock()
    backend.degraded = lambda: False
    backend.complete.side_effect = [
        json.dumps({"option_ids": ["cast"], "reasoning": "Deploy Runic Vanguard."}),
        json.dumps({"option_ids": ["bogus_id"], "reasoning": "Invalid id."}),
    ]
    planner = ActionPlanner(backend, separate_strategy_planning=False, land_drop_first=False)
    monkeypatch.setattr(planner, "_line_prompt_context", lambda *a: (None, "", {"cast": "scry unmodelled"}))

    chosen = planner.plan_decision_options(dec, state)
    assert chosen == ["cast"]
    assert planner.get_last_decision_trace()["pivotal_thinking"]["promotion_fallback"] == "preserved_leg1"


def test_e4_promotion_control_does_not_preserve_contradicted_leg1(monkeypatch):
    """Opposite control: a contradicted Leg-1 (false Fury claim) is NOT preserved on Leg-2 denial."""
    monkeypatch.setenv("ARENAMCP_PIVOTAL_THINKING", "1")
    state, menu = a3_fury_fixture()
    backend = Mock()
    backend.degraded = lambda: True
    backend.complete.return_value = json.dumps({"option_ids": ["cast"], "reasoning": FURY_FALSE_REASON})
    planner = ActionPlanner(backend, separate_strategy_planning=False, land_drop_first=False)
    monkeypatch.setattr(planner, "_line_prompt_context", lambda *a: (None, "", {"cast": "unknown"}))

    chosen = planner.plan_decision_options(menu, state)
    assert chosen == ["pass"]
    assert "cast" in (planner.get_last_decision_trace().get("outcome_rejected_ids") or [])


def test_second_look_preserves_valid_leg1_on_soft_concern_and_fails_closed_on_hard_concern():
    """Soft second-look failure preserves valid Leg-1; hard factual contradiction still fails closed."""
    bear = _creature(101, "Grizzly Bears", cost="{1}{R}", power=2, toughness=2)
    state = _main1_state(hand=[bear], battlefield=[_land(1), _land(2)], lands_played=1)
    dec = PendingDecision(
        (1, 4),
        "ActionsAvailable",
        (
            DecisionOption(
                "cast",
                "Cast Grizzly Bears",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 101},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )
    planner = ActionPlanner(Mock())
    planner._last_decision_trace = {}
    leg1_data = {"option_ids": ["cast"], "reasoning": "Deploy bear."}

    def fail_ask(*args, **kwargs):
        raise TimeoutError("no additional call while server or plan is busy")

    # Soft concern -> preserves valid Leg-1.
    out_data, out_chosen = planner._second_look(
        dec,
        state,
        leg1_data,
        ["cast"],
        lambda _ids, _data: [("soft_advisory", "Double check timing.")],
        fail_ask,
        lambda raw: (json.loads(raw), ["pass"]),
        "PROMPT",
        answered_high=False,
    )
    assert out_chosen == ["cast"]
    assert out_data == leg1_data
    assert planner._last_decision_trace["second_look"]["fallback"] == "preserved_leg1"

    # Opposite control: hard concern (false_lethal) -> fails closed with SecondLookError.
    planner._last_decision_trace = {}
    with pytest.raises(SecondLookError):
        planner._second_look(
            dec,
            state,
            leg1_data,
            ["cast"],
            lambda _ids, _data: [("false_lethal", "Board is not lethal.")],
            fail_ask,
            lambda raw: (json.loads(raw), ["pass"]),
            "PROMPT",
            answered_high=False,
        )


# --- 3. Proactive fallback recovery on genuine LLM outage ----------------------------


def test_proactive_fallback_plays_safe_threat_instead_of_blindly_passing(monkeypatch):
    """Reported case: when LLM is down and board_math returns 'no safe payable cast', deploy safe creature."""
    bear = _creature(101, "Ash Zealot", cost="{R}{R}", power=2, toughness=2, oracle="First strike, haste")
    state = _main1_state(hand=[bear], battlefield=[_land(1), _land(2)], lands_played=1)
    dec = PendingDecision(
        (1, 5),
        "ActionsAvailable",
        (
            DecisionOption(
                "cast",
                "Cast Ash Zealot",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 101},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )
    planner = ActionPlanner(Mock())
    planner._last_decision_trace = {}
    planner.last_llm_failure = "unavailable"
    monkeypatch.setattr(
        "arenamcp.action_planner.board_math_option_pick",
        lambda _d, _s: (
            ["pass"],
            "passing: no safe payable cast from the searched line is available in this menu",
        ),
    )
    monkeypatch.setattr("arenamcp.action_planner.line_fallback_option_pick", lambda _d, _s, _p: None)

    chosen = planner._board_math_fallback(dec, state)
    assert chosen == ["cast"]
    assert planner._last_decision_trace["fallback"] == "proactive_fallback"


def test_proactive_fallback_controls_preserve_pass_on_opp_turn_stack_reactive_and_set_aside(monkeypatch):
    """Opposite controls: never force proactive casts on opp turn, non-empty stack, reactive/X spells, or set_aside."""
    bear = _creature(101, "Ash Zealot", cost="{R}{R}", power=2, toughness=2)
    x_spell = {
        "instance_id": 102,
        "name": "Song of Totentanz",
        "type_line": "Sorcery",
        "mana_cost": "{X}{R}",
        "oracle_text": "Create X 1/1 black Rat creature tokens. Creatures you control gain haste until end of turn.",
        "card_types": ["CardType_Sorcery"],
        "controller_seat_id": 1,
        "owner_seat_id": 1,
    }
    counterspell = {
        "instance_id": 103,
        "name": "Counterspell",
        "type_line": "Instant",
        "mana_cost": "{U}{U}",
        "oracle_text": "Counter target spell.",
        "card_types": ["CardType_Instant"],
        "controller_seat_id": 1,
        "owner_seat_id": 1,
    }
    monkeypatch.setattr(
        "arenamcp.action_planner.board_math_option_pick",
        lambda _d, _s: (
            ["pass"],
            "passing: no safe payable cast from the searched line is available in this menu",
        ),
    )
    monkeypatch.setattr("arenamcp.action_planner.line_fallback_option_pick", lambda _d, _s, _p: None)

    def _menu_for(cid: int, name: str) -> PendingDecision:
        return PendingDecision(
            (1, 6),
            "ActionsAvailable",
            (
                DecisionOption(
                    "cast",
                    f"Cast {name}",
                    payable=True,
                    meta={"actionType": "ActionType_Cast", "instanceId": cid},
                ),
                DecisionOption("pass", "Pass"),
            ),
        )

    # 1. Opponent's turn -> stays pass.
    opp_state = _main1_state(hand=[bear], battlefield=[_land(1), _land(2)], active_player=2, lands_played=1)
    p = ActionPlanner(Mock())
    p._last_decision_trace = {}
    p.last_llm_failure = "unavailable"
    assert p._board_math_fallback(_menu_for(101, "Ash Zealot"), opp_state) == ["pass"]

    # 2. Non-empty stack -> stays pass.
    stack_state = _main1_state(
        hand=[bear],
        battlefield=[_land(1), _land(2)],
        stack=[{"instance_id": 999, "name": "Shock", "controller_seat_id": 2}],
        lands_played=1,
    )
    p._last_decision_trace = {}
    assert p._board_math_fallback(_menu_for(101, "Ash Zealot"), stack_state) == ["pass"]

    # 3. X-spell or reactive counterspell -> stays pass.
    x_state = _main1_state(hand=[x_spell], battlefield=[_land(1), _land(2)], lands_played=1)
    p._last_decision_trace = {}
    assert p._board_math_fallback(_menu_for(102, "Song of Totentanz"), x_state) == ["pass"]

    c_state = _main1_state(
        hand=[counterspell],
        battlefield=[_land(1, "Island"), _land(2, "Island")],
        lands_played=1,
    )
    p._last_decision_trace = {}
    assert p._board_math_fallback(_menu_for(103, "Counterspell"), c_state) == ["pass"]

    # 4. Model answer was explicitly set aside -> do NOT override with proactive cast.
    own_state = _main1_state(hand=[bear], battlefield=[_land(1), _land(2)], lands_played=1)
    p._last_decision_trace = {}
    p.last_llm_failure = "set_aside"
    assert p._board_math_fallback(_menu_for(101, "Ash Zealot"), own_state) == ["pass"]


def test_e4_leg1_preservation_keeps_answered_high_false(monkeypatch):
    """P1-4: Preserving Leg-1 on failed E4 promotion must pass answered_high=False to _second_look."""
    monkeypatch.setenv("ARENAMCP_PIVOTAL_THINKING", "1")
    bear = _creature(
        101,
        "Runic Vanguard",
        cost="{1}{R}",
        power=2,
        toughness=2,
        oracle="Whenever Runic Vanguard attacks, scry 1.",
    )
    state = _main1_state(hand=[bear], battlefield=[_land(1), _land(2)], lands_played=1)
    dec = PendingDecision(
        (1, 3),
        "ActionsAvailable",
        (
            DecisionOption(
                "cast",
                "Cast Runic Vanguard",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 101},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )
    backend = Mock()
    backend.degraded = lambda: False
    backend.complete.side_effect = [
        json.dumps({"option_ids": ["cast"], "reasoning": "Deploy Runic Vanguard."}),
        TimeoutError("promotion timed out"),
    ]
    planner = ActionPlanner(backend, separate_strategy_planning=False, land_drop_first=False)
    monkeypatch.setattr(planner, "_line_prompt_context", lambda *a: (None, "", {"cast": "scry unmodelled"}))

    seen_answered_high: list[bool] = []
    orig_second_look = planner._second_look

    def spy_second_look(*args, **kwargs):
        seen_answered_high.append(bool(kwargs.get("answered_high")))
        return orig_second_look(*args, **kwargs)

    monkeypatch.setattr(planner, "_second_look", spy_second_look)
    chosen = planner.plan_decision_options(dec, state)
    assert chosen == ["cast"]
    assert seen_answered_high == [False]
