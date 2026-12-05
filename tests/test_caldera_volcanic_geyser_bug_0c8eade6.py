"""Regression tests for BUG-0C8EADE6 (Caldera Breaker + Volcanic Geyser high-X lethal).

Covers:
1. High-X ChooseX synthesis (`build_pending_decision` + `submit_option` -> `bridge.submit_x`)
   above the bridge's 20-entry cap (X=0..19) when dozens of lands are on board.
2. Brawl lifegain and parity/disallowed controls, plus low-mana opposite-decision control.
3. Advise-only (`Coach._resolve_modal_legal_actions`), log-only (`RulesEngine._choose_x_options`),
   fallback (`casting_fallback_choice`), planner X-alignment (`ActionPlanner._align_numeric_x_choice`),
   and prefetch cancel-on-request-change fingerprint stability.
"""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock

from arenamcp.action_planner import ActionPlanner
from arenamcp.casting_options import casting_fallback_choice
from arenamcp.coach import CoachEngine
from arenamcp.decisions import build_pending_decision, submit_option
from arenamcp.request_tracker import decision_fingerprint
from arenamcp.rules_engine import RulesEngine

LOCAL = 1
OPP = 2
GEYSER_IID = 887
GEYSER_GRP = 90325


def _mountain(iid: int) -> dict[str, Any]:
    return {
        "instance_id": iid,
        "grp_id": 65385,
        "name": "Mountain",
        "type_line": "Basic Land — Mountain",
        "oracle_text": "({T}: Add {R}.)",
        "card_types": ["CardType_Land"],
        "controller_seat_id": LOCAL,
        "owner_seat_id": LOCAL,
        "is_tapped": False,
        "turn_entered_battlefield": 1,
    }


def _swamp(iid: int) -> dict[str, Any]:
    return {
        "instance_id": iid,
        "grp_id": 75557,
        "name": "Swamp",
        "type_line": "Basic Land — Swamp",
        "oracle_text": "({T}: Add {B}.)",
        "card_types": ["CardType_Land"],
        "controller_seat_id": LOCAL,
        "owner_seat_id": LOCAL,
        "is_tapped": False,
        "turn_entered_battlefield": 1,
    }


def _volcanic_geyser_card() -> dict[str, Any]:
    return {
        "instance_id": GEYSER_IID,
        "grp_id": GEYSER_GRP,
        "name": "Volcanic Geyser",
        "type_line": "Instant",
        "mana_cost": "{X}{R}{R}",
        "oracle_text": "Volcanic Geyser deals X damage to any target.",
        "card_types": ["CardType_Instant"],
        "controller_seat_id": LOCAL,
        "owner_seat_id": LOCAL,
        "object_kind": "CARD",
    }


def _state(
    *,
    mountains: int = 82,
    swamps: int = 2,
    opp_life: int = 20,
    opp_creatures: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    geyser = _volcanic_geyser_card()
    battlefield = [_mountain(1000 + i) for i in range(mountains)] + [_swamp(2000 + i) for i in range(swamps)]
    if opp_creatures:
        battlefield.extend(opp_creatures)
    return {
        "local_seat_id": LOCAL,
        "opponent_seat_id": OPP,
        "turn": {"turn_number": 11, "active_player": LOCAL, "priority_player": LOCAL, "phase": "Main1"},
        "players": [
            {"seat_id": LOCAL, "life_total": 25, "is_local": True, "mana_pool": {}},
            {"seat_id": OPP, "life_total": opp_life, "is_local": False, "mana_pool": {}},
        ],
        "battlefield": battlefield,
        "stack": [geyser],
        "hand": [],
        "graveyard": [],
        "exile": [],
        "command": [],
        "zones": {
            "battlefield": battlefield,
            "stack": [geyser],
            "hand": [],
            "graveyard": [],
            "exile": [],
            "command": [],
        },
    }


def _choose_x_poll(
    *,
    max_cap: int = 2147483647,
    step: int = 1,
    disallowed: list[int] | None = None,
    disallow_even: bool = False,
    disallow_odd: bool = False,
    enumerated_count: int = 20,
) -> dict[str, Any]:
    actions = []
    val = 0
    while len(actions) < enumerated_count and val <= max_cap:
        if (
            val not in (disallowed or [])
            and not (disallow_even and val % 2 == 0)
            and not (disallow_odd and val % 2 == 1)
        ):
            actions.append(
                {
                    "actionType": "CastingTimeOption",
                    "choiceKind": "numeric_input",
                    "requestClass": "CastingTimeOption_NumericInputRequest",
                    "childIndex": 0,
                    "label": f"X = {val}",
                    "grpId": GEYSER_GRP,
                    "sourceId": GEYSER_IID,
                    "numericValue": val,
                    "min": 0,
                    "max": max_cap,
                }
            )
        val += step
    poll: dict[str, Any] = {
        "has_pending": True,
        "request_type": "CastingTimeOptions",
        "request_class": "CastingTimeOptionsRequest",
        "game_state_id": 262,
        "msg_id": 378,
        "can_pass": True,
        "can_cancel": True,
        "numeric_min": 0,
        "numeric_max": max_cap,
        "numeric_step": step,
        "actions": actions,
    }
    if disallowed:
        poll["numeric_disallowed"] = disallowed
    if disallow_even:
        poll["numeric_disallow_even"] = True
    if disallow_odd:
        poll["numeric_disallow_odd"] = True
    return poll


def test_volcanic_geyser_84_lands_exposes_lethal_and_max_x_and_submits_via_submit_x():
    state = _state(mountains=82, swamps=2, opp_life=20)
    poll = _choose_x_poll()

    decision = build_pending_decision(poll, game_state=state)
    assert decision is not None

    x_by_val = {
        opt.meta.get("numericValue"): opt
        for opt in decision.options
        if opt.meta.get("choiceKind") == "numeric_input"
    }
    assert 19 in x_by_val and x_by_val[19].option_id == "idx:19"
    assert 20 in x_by_val and x_by_val[20].option_id == "x:20"
    assert 82 in x_by_val and x_by_val[82].option_id == "x:82"
    assert 83 not in x_by_val

    assert decision.selection_is_valid(["x:20"]) is True
    assert decision.selection_is_valid(["x:82"]) is True

    bridge = MagicMock()
    bridge.submit_x.return_value = True
    assert submit_option(bridge, decision, ["x:20"]) is True
    bridge.submit_x.assert_called_once_with(20)
    bridge.submit_action_by_index.assert_not_called()


def test_brawl_lifegain_control_exposes_exact_opponent_life_target():
    state = _state(mountains=82, swamps=2, opp_life=37)
    decision = build_pending_decision(_choose_x_poll(), game_state=state)
    assert decision is not None
    by_id = {opt.option_id: opt for opt in decision.options}
    assert "x:37" in by_id
    assert "x:82" in by_id


def test_low_mana_control_does_not_synthesize_unaffordable_x():
    # 5 lands total -> Volcanic Geyser ({X}{R}{R}) can only pay up to X = 3.
    state = _state(mountains=3, swamps=2, opp_life=20)
    decision = build_pending_decision(_choose_x_poll(), game_state=state)
    assert decision is not None
    synthesized = [opt.option_id for opt in decision.options if opt.option_id.startswith("x:")]
    assert synthesized == []


def test_parity_filter_excludes_odd_life_and_snaps_upward():
    opp_creature = {
        "instance_id": 910,
        "name": "Big Wurm",
        "type_line": "Creature — Wurm",
        "card_types": ["CardType_Creature"],
        "power": 23,
        "toughness": 23,
        "controller_seat_id": OPP,
        "owner_seat_id": OPP,
    }
    opp_walker = {
        "instance_id": 911,
        "name": "Big Planeswalker",
        "type_line": "Planeswalker",
        "card_types": ["CardType_Planeswalker"],
        "loyalty": 27,
        "controller_seat_id": OPP,
        "owner_seat_id": OPP,
    }
    state = _state(mountains=82, swamps=2, opp_life=25, opp_creatures=[opp_creature, opp_walker])
    poll = _choose_x_poll(disallow_odd=True, enumerated_count=20)
    decision = build_pending_decision(poll, game_state=state)
    assert decision is not None
    vals = {
        opt.meta.get("numericValue")
        for opt in decision.options
        if opt.meta.get("choiceKind") == "numeric_input"
    }
    assert 25 not in vals
    assert 26 in vals
    assert 24 in vals  # creature toughness 23 snapped upward
    assert 28 in vals  # planeswalker loyalty 27 snapped upward
    assert 82 in vals
    assert all(v % 2 == 0 for v in vals)


def test_interactive_safe_default_submits_high_x_for_84_lands():
    from arenamcp.autopilot import AutopilotConfig, AutopilotEngine

    state = _state(mountains=82, swamps=2, opp_life=20)
    poll = _choose_x_poll()
    bridge = MagicMock()
    bridge.connected = True
    bridge.get_pending_actions.return_value = poll
    bridge.submit_x.return_value = True

    ap = AutopilotEngine(planner=MagicMock(), config=AutopilotConfig(dry_run=False))
    ap._gre_bridge = bridge

    assert ap._try_interactive_safe_default(state, "decision_required") is True
    bridge.submit_x.assert_called_once_with(82)


def test_advise_only_coach_and_rules_engine_expose_high_x_only_when_affordable():
    poll = _choose_x_poll()
    high_state = _state(mountains=82, swamps=2, opp_life=20)
    high_state.update(
        {
            "_bridge_actions": poll["actions"],
            "_bridge_numeric_min": 0,
            "_bridge_numeric_max": poll["numeric_max"],
            "_bridge_numeric_step": 1,
        }
    )
    coach = CoachEngine.__new__(CoachEngine)
    legal_high = coach._resolve_modal_legal_actions(high_state)
    assert "X = 20" in legal_high
    assert "X = 82" in legal_high

    low_state = _state(mountains=3, swamps=2, opp_life=20)
    low_state.update(
        {
            "_bridge_actions": poll["actions"],
            "_bridge_numeric_min": 0,
            "_bridge_numeric_max": poll["numeric_max"],
            "_bridge_numeric_step": 1,
        }
    )
    legal_low = coach._resolve_modal_legal_actions(low_state)
    assert "X = 20" not in legal_low
    assert "X = 82" not in legal_low

    # Log-only fallback RulesEngine._choose_x_options
    ctx = {
        "raw": {
            "castingTimeOptionReq": [
                {
                    "castingTimeOptionType": "CastingTimeOptionType_ChooseX",
                    "affectedId": GEYSER_IID,
                    "numericInputReq": {
                        "maxValue": 2147483647,
                        "stepSize": 1,
                        "sourceId": GEYSER_IID,
                        "numericInputType": "NumericInputType_ChooseX",
                    },
                }
            ]
        }
    }
    re_high = RulesEngine._choose_x_options(high_state, ctx)
    assert "X = 20" in re_high
    assert "X = 82" in re_high

    re_low = RulesEngine._choose_x_options(low_state, ctx)
    assert "X = 20" not in re_low
    assert "X = 82" not in re_low


def test_planner_x_alignment_and_fallback_use_synthesized_high_x():
    state = _state(mountains=82, swamps=2, opp_life=20)
    decision = build_pending_decision(_choose_x_poll(), game_state=state)
    assert decision is not None

    trace: dict[str, Any] = {}
    aligned = ActionPlanner._align_numeric_x_choice(
        decision,
        {"reasoning": "Choose X=20 to deal lethal damage directly to the opponent."},
        ["idx:19"],
        trace,
    )
    assert aligned == ["x:20"]
    assert trace["x_value_repaired"] == {"from": 19, "to": 20}

    fb_ids, fb_reason = casting_fallback_choice(decision, state)
    assert fb_ids == ["x:82"]
    assert "X=82" in fb_reason


def test_cancel_on_request_change_does_not_cancel_unchanged_synthesized_choose_x():
    from arenamcp.autopilot import AutopilotEngine

    state = _state(mountains=82, swamps=2, opp_life=20)
    poll = _choose_x_poll()
    decision = build_pending_decision(poll, game_state=state)
    assert decision is not None
    fp = decision_fingerprint(decision)

    ap = AutopilotEngine.__new__(AutopilotEngine)
    listeners: list[Any] = []
    ap._request_watch_fn = lambda cb: listeners.append(cb) or (lambda: None)
    cancel = threading.Event()
    ap._cancel_on_request_change(decision, fp, cancel, game_state=state)

    assert len(listeners) == 1
    listeners[0](poll)
    assert not cancel.is_set()
