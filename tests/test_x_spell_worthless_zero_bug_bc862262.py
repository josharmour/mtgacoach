"""Regression and control tests for BUG-BC862262 (unpayable X proposal & worthless X=0 cast).

Turn 9 in BUG-BC862262:
- First Song of Totentanz ({X}{R}) resolved for X=3, creating 3 Rat tokens and
  granting haste to all controlled creatures.
- After playing a Mountain, only 1 untapped Mountain ({R}) remained
  (affordable_x == 0), with Warleader's Call (ETB trigger only) and Seam Rip
  on board — no spell-cast triggers and no summoning-sick creatures without haste.
- Autopilot proposed casting the 2nd Song of Totentanz for X=1 and then committed
  X=0 on CastingTimeOptions for zero Rat tokens and redundant haste.
"""

from __future__ import annotations

import copy
import json
import threading
from typing import Any
from unittest.mock import Mock

from tests.test_llm_down_fallback import _Backend, _Bridge, _engine

from arenamcp.action_planner import DECLINE_DECISION, ActionPlanner
from arenamcp.action_types import ActionType, GameAction
from arenamcp.casting_options import casting_fallback_choice
from arenamcp.coach import CoachEngine
from arenamcp.decisions import DecisionOption, PendingDecision, build_pending_decision
from arenamcp.play_safety import (
    affordable_x,
    filter_play_options,
    unsafe_play_reason,
    x_choice_reason,
    x_spell_worthless_at_zero,
)
from arenamcp.rules_engine import RulesEngine

ME, THEM = 2, 1

SONG_ORACLE = (
    'Create X 1/1 black Rat creature tokens with "This token can\'t block." '
    "Creatures you control gain haste until end of turn."
)
CALL_ORACLE = (
    "Creatures you control get +1/+1.\n"
    "Whenever a creature you control enters, this enchantment deals 1 damage to each opponent."
)


def _song(instance_id: int = 454) -> dict[str, Any]:
    return {
        "instance_id": instance_id,
        "grp_id": 86852,
        "name": "Song of Totentanz",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Sorcery",
        "card_types": ["CardType_Sorcery"],
        "mana_cost": "{X}{R}",
        "oracle_text": SONG_ORACLE,
    }


def _mountain(instance_id: int, *, tapped: bool = False) -> dict[str, Any]:
    return {
        "instance_id": instance_id,
        "grp_id": 75555,
        "name": "Mountain",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Basic Land — Mountain",
        "card_types": ["CardType_Land"],
        "is_tapped": tapped,
        "turn_entered_battlefield": 5,
        "oracle_text": "({T}: Add {R}.)",
    }


def _goblin(instance_id: int, *, turn_entered: int = 5, haste: bool = True) -> dict[str, Any]:
    return {
        "instance_id": instance_id,
        "name": "Goblin",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Creature — Goblin",
        "card_types": ["CardType_Creature"],
        "power": 4,
        "toughness": 4,
        "is_tapped": False,
        "turn_entered_battlefield": turn_entered,
        "keywords": ["haste"] if haste else [],
        "oracle_text": "",
    }


def _rat(instance_id: int, *, turn_entered: int = 9, haste: bool = True) -> dict[str, Any]:
    return {
        "instance_id": instance_id,
        "name": "Rat",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Creature — Rat",
        "card_types": ["CardType_Creature"],
        "power": 4,
        "toughness": 4,
        "is_tapped": False,
        "turn_entered_battlefield": turn_entered,
        "keywords": ["haste"] if haste else [],
        "oracle_text": "This token can't block.",
    }


def _warleaders_call(instance_id: int = 367) -> dict[str, Any]:
    return {
        "instance_id": instance_id,
        "name": "Warleader's Call",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Enchantment",
        "card_types": ["CardType_Enchantment"],
        "turn_entered_battlefield": 7,
        "oracle_text": CALL_ORACLE,
    }


def _turn9_state(
    *,
    untapped_mountains: int = 1,
    tapped_mountains: int = 3,
    extra_battlefield: list[dict[str, Any]] | None = None,
    hand_cards: list[dict[str, Any]] | None = None,
    stack: list[dict[str, Any]] | None = None,
    phase: str = "Phase_Main1",
    step: str = "",
    opp_life: int = 14,
) -> dict[str, Any]:
    lands = [_mountain(458 + i, tapped=False) for i in range(untapped_mountains)] + [
        _mountain(290 + i, tapped=True) for i in range(tapped_mountains)
    ]
    board = (
        lands
        + [
            _warleaders_call(),
            _goblin(302),
            _goblin(303),
            _rat(439),
            _rat(440),
            _rat(441),
        ]
        + list(extra_battlefield or [])
    )
    return {
        "local_seat_id": ME,
        "turn": {
            "turn_number": 9,
            "active_player": ME,
            "priority_player": ME,
            "phase": phase,
            "step": step,
        },
        "players": [
            {"seat_id": THEM, "is_local": False, "life_total": opp_life, "mana_pool": {}},
            {"seat_id": ME, "is_local": True, "life_total": 20, "lands_played": 1, "mana_pool": {}},
        ],
        "battlefield": board,
        "hand": list(hand_cards if hand_cards is not None else [_song(454)]),
        "stack": list(stack or []),
        "graveyard": [],
        "exile": [],
        "command": [],
        "legal_actions": ["Cast Song of Totentanz", "Pass"],
    }


def _actions_poll(card: dict[str, Any] | None = None) -> dict[str, Any]:
    spell = card or _song(454)
    return {
        "has_pending": True,
        "request_type": "ActionsAvailable",
        "request_class": "ActionsAvailableRequest",
        "game_state_id": 244,
        "msg_id": 328,
        "can_pass": True,
        "can_cancel": False,
        "actions": [
            {
                "actionType": "ActionType_Cast",
                "grpId": spell.get("grp_id", 86852),
                "instanceId": spell["instance_id"],
                "hasAutoTap": True,
                "autoTapActions": [{"instanceId": 458, "manaId": 0}],
            },
            {"actionType": "ActionType_Pass"},
        ],
    }


def _actions_decision(card: dict[str, Any] | None = None) -> PendingDecision:
    spell = card or _song(454)
    return build_pending_decision(
        _actions_poll(spell),
        resolve_name=lambda _gid: str(spell.get("name") or "Song of Totentanz"),
    )


def _x_poll(
    values=range(0, 6),
    *,
    source_id: int = 959,
    can_cancel: bool = True,
) -> dict[str, Any]:
    return {
        "has_pending": True,
        "request_type": "CastingTimeOptions",
        "request_class": "CastingTimeOptionRequest",
        "game_state_id": 245,
        "msg_id": 330,
        "can_pass": False,
        "can_cancel": can_cancel,
        "actions": [
            {
                "actionType": "CastingTimeOption",
                "choiceKind": "numeric_input",
                "childIndex": 0,
                "numericValue": x,
                "sourceId": source_id,
                "label": f"X = {x}",
            }
            for x in values
        ],
    }


def _x_decision(
    values=range(0, 6),
    *,
    source_id: int = 959,
    can_cancel: bool = True,
) -> PendingDecision:
    return PendingDecision(
        request_id=(245, 330),
        request_type="CastingTimeOptions",
        options=tuple(
            DecisionOption(
                f"idx:{x}",
                f"X = {x}",
                meta={
                    "choiceKind": "numeric_input",
                    "childIndex": 0,
                    "numericValue": x,
                    "sourceId": source_id,
                },
            )
            for x in values
        ),
        can_cancel=can_cancel,
    )


class _ScriptedBackend:
    """Thread-safe backend recording prompts and returning scripted or handler-driven JSON."""

    def __init__(self, responses: list[str] | Any) -> None:
        self._lock = threading.Lock()
        self._handler = responses if callable(responses) else None
        self._responses = [] if callable(responses) else list(responses)
        self.prompts: list[str] = []

    def complete(self, system_prompt: str, user_message: str, **kwargs: Any) -> str:
        with self._lock:
            self.prompts.append(user_message)
            if self._handler is not None:
                return self._handler(user_message, **kwargs)
            if not self._responses:
                raise RuntimeError("No scripted responses left")
            return self._responses.pop(0)


# --- Reported BUG-BC862262 Turn 9 regression tests --------------------------


def test_turn9_song_of_totentanz_at_one_mana_withheld_from_actions_and_x_menu():
    state = _turn9_state(untapped_mountains=1)
    song = _song(454)
    assert affordable_x(state, song) == 0
    assert "haste adds no value" in x_spell_worthless_at_zero(state, song)
    assert unsafe_play_reason(state, song, "ActionType_Cast") != ""

    kept_actions = filter_play_options(_actions_decision(song), state)
    assert [o.option_id for o in kept_actions.options] == ["pass"]

    stack_state = _turn9_state(untapped_mountains=1, hand_cards=[], stack=[_song(959)])
    kept_x = filter_play_options(_x_decision(source_id=959, can_cancel=True), stack_state)
    assert kept_x.options == ()


def test_turn9_planner_and_autopilot_decline_worthless_x0_and_never_submit_it(monkeypatch):
    # ActionsAvailable: after filtering, only Pass remains; planner passes without casting.
    state = _turn9_state(untapped_mountains=1)
    backend = _ScriptedBackend(
        [json.dumps({"option_ids": ["pass"], "reasoning": "No playable spell adds board value."})]
    )
    planner = ActionPlanner(backend=backend)
    assert planner.plan_decision_options(_actions_decision(), state) == ["pass"]

    # CastingTimeOptions (can_cancel=True): planner declines without consulting LLM.
    stack_state = _turn9_state(untapped_mountains=1, hand_cards=[], stack=[_song(959)])
    x_backend = _ScriptedBackend([])
    x_planner = ActionPlanner(backend=x_backend)
    assert x_planner.plan_decision_options(_x_decision(source_id=959, can_cancel=True), stack_state) == [
        DECLINE_DECISION
    ]
    assert x_backend.prompts == []

    # Casting fallback also declines instead of committing X=0.
    assert casting_fallback_choice(_x_decision(source_id=959, can_cancel=True), stack_state) == ([], "")

    # End-to-end AutopilotEngine._try_typed_decision_path cancels CastingTimeOptions instead of submitting X=0.
    poll = _x_poll(source_id=959, can_cancel=True)

    class _CancelBridge(_Bridge):
        def __init__(self, pending: dict[str, Any]) -> None:
            super().__init__(pending)
            self.submitted: list[Any] = []
            self.cancelled = False

        def submit_action_by_index(self, index: int, expected=None) -> bool:
            self.submitted.append((index, expected))
            return True

        def cancel_action(self) -> bool:
            self.cancelled = True
            return True

    bridge = _CancelBridge(copy.deepcopy(poll))
    down_planner = ActionPlanner(backend=_Backend())
    engine = _engine(monkeypatch, down_planner, bridge, copy.deepcopy(stack_state))
    engine_state = {
        **copy.deepcopy(stack_state),
        "_bridge_connected": True,
        "_bridge_request_type": "CastingTimeOptions",
    }
    assert engine._try_typed_decision_path(engine_state, "decision_required") is True
    assert bridge.cancelled is True
    assert bridge.submitted == []


def test_interactive_safe_default_cancels_worthless_x_and_submits_forced_x0(monkeypatch):
    class _SafeBridge(_Bridge):
        def __init__(self, pending: dict[str, Any]) -> None:
            super().__init__(pending)
            self.submitted: list[Any] = []
            self.cancelled = False

        def submit_action_by_index(self, index: int, expected=None) -> bool:
            self.submitted.append((index, expected))
            return True

        def cancel_action(self) -> bool:
            self.cancelled = True
            return True

    stack_state = _turn9_state(untapped_mountains=1, hand_cards=[], stack=[_song(959)])
    stack_state["_bridge_request_type"] = "CastingTimeOptions"
    stack_state["decision_context"] = {
        "type": "casting_time_options",
        "raw": {
            "castingTimeOptionReq": [
                {
                    "castingTimeOptionType": "CastingTimeOptionType_ChooseX",
                    "affectedId": 959,
                    "numericInputReq": {"numericInputType": "NumericInputType_ChooseX", "sourceId": 959},
                }
            ]
        },
    }

    # can_cancel=True -> watchdog / safe default cancels instead of getting blocked before cancel_action.
    cancel_bridge = _SafeBridge(copy.deepcopy(_x_poll(source_id=959, can_cancel=True)))
    cancel_engine = _engine(monkeypatch, ActionPlanner(backend=_Backend()), cancel_bridge, stack_state)
    assert cancel_engine._try_interactive_safe_default(copy.deepcopy(stack_state), "watchdog") is True
    assert cancel_bridge.cancelled is True
    assert cancel_bridge.submitted == []

    # can_cancel=False (forced free cast) -> submits X=0 instead of wedging.
    forced_bridge = _SafeBridge(copy.deepcopy(_x_poll(source_id=959, can_cancel=False)))
    forced_engine = _engine(monkeypatch, ActionPlanner(backend=_Backend()), forced_bridge, stack_state)
    assert forced_engine._try_interactive_safe_default(copy.deepcopy(stack_state), "watchdog") is True
    assert forced_bridge.cancelled is False
    assert len(forced_bridge.submitted) == 1
    assert forced_bridge.submitted[0][0] == 0


def test_align_numeric_x_choice_declines_x0_when_reasoning_demands_unaffordable_x():
    decision = _x_decision(values=[0], source_id=959, can_cancel=True)
    trace: dict[str, Any] = {}
    chosen = ActionPlanner._align_numeric_x_choice(
        decision,
        {
            "reasoning": (
                "Only one mana remains (untapped Mountain), so X=1 adds one hasty 2/2 Rat "
                "plus a Call ping and Triumph charge."
            )
        },
        ["idx:0"],
        trace,
    )
    assert chosen == [DECLINE_DECISION]
    assert trace["x_value_declined"] == {"picked": 0, "wanted": 1}


def test_second_look_challenges_unpayable_x_proposal_and_rejects_persistent_claim():
    # Give board a summoning-sick creature so Song at X=0 is legal in ActionsAvailable,
    # allowing us to test ActionsAvailable's unpayable-X second-look check directly.
    sick_creature = _goblin(500, turn_entered=9, haste=False)

    # 1) Non-hedged (opp_life=30): first answer proposes Song for X=1; second look re-evaluates to pass.
    non_lethal_state = _turn9_state(untapped_mountains=1, extra_battlefield=[sick_creature], opp_life=30)
    backend = _ScriptedBackend(
        [
            json.dumps(
                {
                    "option_ids": ["idx:0"],
                    "reasoning": "Cast Song of Totentanz for X=1 to add a hasty Rat and ping.",
                }
            ),
            json.dumps(
                {
                    "option_ids": ["pass"],
                    "reasoning": "With only 1 mana, X=0 makes no Rat token, so passing is better.",
                }
            ),
        ]
    )
    planner = ActionPlanner(backend=backend)
    chosen = planner.plan_decision_options(_actions_decision(), non_lethal_state)
    assert chosen == ["pass"]
    assert len(backend.prompts) == 2
    assert "max affordable X=0 right now" in backend.prompts[0]
    assert "SECOND LOOK:" in backend.prompts[1]
    assert "only pays up to X=0" in backend.prompts[1]

    # 2) Hedged high-effort (opp_life=14, like Turn 9): answered_high=True still triggers second look.
    lethal_state = _turn9_state(untapped_mountains=1, extra_battlefield=[sick_creature], opp_life=14)
    hedged_backend = _ScriptedBackend(
        lambda prompt, **_kw: json.dumps(
            {
                "option_ids": ["pass"],
                "reasoning": "With only 1 mana, X=0 makes no Rat token, so passing is better.",
            }
            if "SECOND LOOK:" in prompt
            else {
                "option_ids": ["idx:0"],
                "reasoning": "Cast Song of Totentanz for X=1 to add a hasty Rat and ping.",
            }
        )
    )
    hedged_planner = ActionPlanner(backend=hedged_backend)
    assert hedged_planner.plan_decision_options(_actions_decision(), lethal_state) == ["pass"]
    assert any("SECOND LOOK:" in prompt for prompt in hedged_backend.prompts)

    # 3) Persistent unpayable X=1 on second look triggers lingering_x SecondLookError & outcome_rejected_ids.
    stubborn_backend = _ScriptedBackend(
        lambda prompt, **_kw: json.dumps(
            {
                "option_ids": ["idx:0"],
                "reasoning": (
                    "Still casting Song for X=1 for a Rat."
                    if "SECOND LOOK:" in prompt
                    else "Cast Song for X=1 to make a Rat."
                ),
            }
        )
    )
    stubborn_planner = ActionPlanner(backend=stubborn_backend)
    fallback_chosen = stubborn_planner.plan_decision_options(_actions_decision(), lethal_state)
    assert fallback_chosen == ["pass"]
    trace = stubborn_planner.get_last_decision_trace()
    assert "idx:0" in trace.get("outcome_rejected_ids", [])
    assert trace.get("second_look", {}).get("final") == "fallback"
    assert any("only pays up to X=0" in c for c in trace["second_look"]["refuted_claims"])


def test_post_match_and_contrastive_x_negation_do_not_trigger_false_second_look():
    planner = ActionPlanner(backend=_ScriptedBackend([]))
    sick_creature = _goblin(500, turn_entered=9, haste=False)
    state = _turn9_state(untapped_mountains=1, extra_battlefield=[sick_creature], opp_life=30)
    decision = _actions_decision()
    for reasoning in (
        "Cast at X=0 since X=1 is unpayable with only one Mountain.",
        "Cast Song at X=0 instead of X=2 to give the summoning-sick Goblin haste.",
        "X=1 is not payable right now, so cast at X=0 for haste.",
    ):
        assert planner._unpayable_x_cast_concern(decision, state, ["idx:0"], reasoning) == ""


def test_coach_tags_ok_x0_for_local_estimates_and_planner_prompt_shows_affordable_x():
    # Local estimate mode (no engine_casts) tags [S,OK,X=0] when only base cost {R} is available.
    state = _turn9_state(untapped_mountains=1)
    hand_lines, _, _ = CoachEngine.__new__(CoachEngine)._format_hand_cards(
        state, ME, 1, {"R": 1, "total": 1}, [], state["battlefield"], True, "Phase_Main1", 9, []
    )
    assert any("[S,OK,X=0]" in line and "Song of Totentanz" in line for line in hand_lines)

    # Planner prompt shows max affordable X=3 when 4 mana is untapped (opp_life=30 avoids hedge).
    four_mana_state = _turn9_state(untapped_mountains=4, tapped_mountains=0, opp_life=30)
    backend = _ScriptedBackend(
        [json.dumps({"option_ids": ["idx:0"], "reasoning": "Cast Song for X=3 to make three Rats."})]
    )
    planner = ActionPlanner(backend=backend)
    assert planner.plan_decision_options(_actions_decision(), four_mana_state) == ["idx:0"]
    assert "[X spell: max affordable X=3 right now]" in backend.prompts[0]

    # When Arena marks payable=True but the snapshot lacks even the base {R}, omit the X cap note.
    empty_board_state = _turn9_state(
        untapped_mountains=0,
        tapped_mountains=0,
        extra_battlefield=[_goblin(500, turn_entered=9, haste=False)],
        opp_life=30,
    )
    empty_backend = _ScriptedBackend(
        [json.dumps({"option_ids": ["idx:0"], "reasoning": "Cast Song for X=1 using unmodeled mana."})]
    )
    empty_planner = ActionPlanner(backend=empty_backend)
    assert empty_planner.plan_decision_options(_actions_decision(), empty_board_state) == ["idx:0"]
    assert "[X spell: max affordable" not in empty_backend.prompts[0]


def test_legacy_choose_x_and_bridge_numeric_paths_block_worthless_x0():
    stack_state = _turn9_state(untapped_mountains=1, hand_cards=[], stack=[_song(959)])
    stack_state["_bridge_request_type"] = "CastingTimeOptions"
    stack_state["decision_context"] = {
        "type": "casting_time_options",
        "raw": {
            "castingTimeOptionReq": [
                {
                    "castingTimeOptionType": "CastingTimeOptionType_ChooseX",
                    "affectedId": 959,
                    "numericInputReq": {"numericInputType": "NumericInputType_ChooseX", "sourceId": 959},
                }
            ]
        },
    }
    assert RulesEngine._choose_x_options(stack_state, stack_state["decision_context"]) == [
        "No useful X values"
    ]

    engine = _engine_with_mock_bridge(stack_state)
    res = engine._try_gre_bridge(
        GameAction(action_type=ActionType.NUMERIC_INPUT, numeric_value=0), stack_state
    )
    assert res.success is False
    engine._gre_bridge.submit_x.assert_not_called()
    engine._gre_bridge.submit_numeric.assert_not_called()


def _engine_with_mock_bridge(state: dict[str, Any]):
    from arenamcp.autopilot import AutopilotConfig, AutopilotEngine

    engine = AutopilotEngine(planner=Mock(), config=AutopilotConfig(dry_run=False))
    engine._gre_bridge = Mock(connected=True)
    engine._gre_bridge.get_pending_actions.return_value = {
        "has_pending": True,
        "request_type": "CastingTimeOptions",
    }
    engine._pause_for_manual = Mock()
    return engine


# --- Control tests: legitimate casts must remain allowed --------------------


def test_control_affordable_x_ge_1_keeps_cast_and_positive_x_options():
    state = _turn9_state(untapped_mountains=2, tapped_mountains=2)
    song = _song(454)
    assert affordable_x(state, song) == 1
    assert unsafe_play_reason(state, song, "ActionType_Cast") == ""
    assert [o.option_id for o in filter_play_options(_actions_decision(song), state).options] == [
        "idx:0",
        "pass",
    ]

    stack_state = _turn9_state(untapped_mountains=4, tapped_mountains=0, hand_cards=[], stack=[_song(959)])
    kept_x = filter_play_options(_x_decision(source_id=959), stack_state)
    assert [o.meta["numericValue"] for o in kept_x.options] == [1, 2, 3]


def test_control_x0_allowed_when_haste_enables_summoning_sick_attacker_or_tapper():
    # Main 1 (both Phase_Main1 and bridge-style "Main1") with summoning-sick creature without haste -> X=0 allowed.
    sick_belladonna = {
        "instance_id": 457,
        "name": "Belladonna Took",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Legendary Creature — Halfling Citizen",
        "card_types": ["CardType_Creature"],
        "power": 2,
        "toughness": 2,
        "is_tapped": False,
        "turn_entered_battlefield": 9,
        "oracle_text": "Whenever a token you control enters, gain 1 life.",
    }
    song = _song(454)
    for phase in ("Phase_Main1", "Main1"):
        main1_state = _turn9_state(untapped_mountains=1, extra_battlefield=[sick_belladonna], phase=phase)
        assert x_spell_worthless_at_zero(main1_state, song) == ""
        assert [o.option_id for o in filter_play_options(_actions_decision(song), main1_state).options] == [
            "idx:0",
            "pass",
        ]
    stack_main1 = _turn9_state(
        untapped_mountains=1, extra_battlefield=[sick_belladonna], hand_cards=[], stack=[_song(959)]
    )
    kept = filter_play_options(_x_decision(source_id=959), stack_main1)
    assert [o.meta["numericValue"] for o in kept.options] == [0]
    assert casting_fallback_choice(kept, stack_main1)[0] == ["idx:0"]

    # Main 2: summoning-sick tap creature (Llanowar Elves) or external {T} grant (Cryptolith Rite) values haste.
    sick_elf = {
        "instance_id": 601,
        "name": "Llanowar Elves",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Creature — Elf Druid",
        "card_types": ["CardType_Creature"],
        "power": 1,
        "toughness": 1,
        "is_tapped": False,
        "turn_entered_battlefield": 9,
        "oracle_text": "{T}: Add {G}.",
    }
    main2_elf = _turn9_state(untapped_mountains=1, extra_battlefield=[sick_elf], phase="Phase_Main2")
    assert x_spell_worthless_at_zero(main2_elf, song) == ""

    cryptolith = {
        "instance_id": 603,
        "name": "Cryptolith Rite",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Enchantment",
        "card_types": ["CardType_Enchantment"],
        "oracle_text": 'Creatures you control have "{T}: Add one mana of any color."',
    }
    sick_vanilla = _goblin(602, turn_entered=9, haste=False)
    main2_cryptolith = _turn9_state(
        untapped_mountains=1, extra_battlefield=[sick_vanilla, cryptolith], phase="Phase_Main2"
    )
    assert x_spell_worthless_at_zero(main2_cryptolith, song) == ""

    # Granted {T} ability directly on the sick creature also values haste in Main 2.
    sick_granted_tap = {**_goblin(604, turn_entered=9, haste=False), "granted_abilities": ["{T}: Add {G}."]}
    main2_granted = _turn9_state(untapped_mountains=1, extra_battlefield=[sick_granted_tap], phase="Main2")
    assert x_spell_worthless_at_zero(main2_granted, song) == ""

    # Main 2 vanilla summoning-sick creature with no {T} ability does NOT value haste.
    main2_vanilla = _turn9_state(untapped_mountains=1, extra_battlefield=[sick_vanilla], phase="Phase_Main2")
    assert x_spell_worthless_at_zero(main2_vanilla, song) != ""

    # Missing turn_number with omitted summoning_sickness conservatively assumes possibly sick.
    unknown_turn_state = _turn9_state(
        untapped_mountains=1, extra_battlefield=[sick_belladonna], phase="Main1"
    )
    unknown_turn_state["turn"] = {"active_player": ME, "phase": "Main1"}
    assert x_spell_worthless_at_zero(unknown_turn_state, song) == ""


def test_control_x0_allowed_for_cast_triggers_non_x_clauses_and_cost_reducers():
    # Prowess creature on board: even when all creatures already have haste, casting a sorcery triggers prowess.
    swiftspear = {
        "instance_id": 701,
        "name": "Monastery Swiftspear",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Creature — Human Monk",
        "card_types": ["CardType_Creature"],
        "power": 1,
        "toughness": 2,
        "turn_entered_battlefield": 5,
        "keywords": ["haste", "prowess"],
        "oracle_text": "Haste\nProwess",
    }
    prowess_state = _turn9_state(untapped_mountains=1, extra_battlefield=[swiftspear])
    assert x_spell_worthless_at_zero(prowess_state, _song(454)) == ""

    # "Whenever a player casts a spell" (e.g. Managorger Hydra) also makes X=0 useful.
    managorger = {
        "instance_id": 703,
        "name": "Managorger Hydra",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Creature — Hydra",
        "card_types": ["CardType_Creature"],
        "power": 1,
        "toughness": 1,
        "turn_entered_battlefield": 5,
        "oracle_text": "Trample\nWhenever a player casts a spell, put a +1/+1 counter on Managorger Hydra.",
    }
    hydra_state = _turn9_state(untapped_mountains=1, extra_battlefield=[managorger])
    assert x_spell_worthless_at_zero(hydra_state, _song(454)) == ""

    # Spells with genuine non-X clauses (including semicolon or extra verbs) are never blocked at X=0.
    plain_state = _turn9_state(untapped_mountains=1)
    for oracle in (
        "Create X 1/1 red Goblin creature tokens. Draw a card.",
        "Create X 1/1 white Soldier creature tokens; draw a card.",
        "Create X 1/1 green Saproling creature tokens and proliferate.",
    ):
        spell = {**_song(455), "name": "Experimental Surge", "oracle_text": oracle}
        assert x_spell_worthless_at_zero(plain_state, spell) == "", oracle

    # Cost reducer makes exact_mana_total None -> affordable_x is None -> cast remains allowed.
    medallion = {
        "instance_id": 702,
        "name": "Ruby Medallion",
        "controller_seat_id": ME,
        "owner_seat_id": ME,
        "type_line": "Artifact",
        "card_types": ["CardType_Artifact"],
        "oracle_text": "Red spells you cast cost {1} less to cast.",
    }
    reducer_state = _turn9_state(untapped_mountains=1, extra_battlefield=[medallion])
    assert affordable_x(reducer_state, _song(454)) is None
    assert unsafe_play_reason(reducer_state, _song(454), "ActionType_Cast") == ""


def test_control_non_cancellable_casting_options_preserves_x0_and_negated_x_not_declined():
    # Forced free cast (can_cancel=False) keeps X=0 when no X>=1 is affordable so Autopilot won't wedge.
    stack_state = _turn9_state(untapped_mountains=1, hand_cards=[], stack=[_song(959)])
    forced_menu = _x_decision(source_id=959, can_cancel=False)
    kept = filter_play_options(forced_menu, stack_state)
    assert [o.meta["numericValue"] for o in kept.options] == [0]
    assert casting_fallback_choice(kept, stack_state)[0] == ["idx:0"]

    # Negated X=1 mention in reasoning must not trigger a false decline.
    cancellable_menu = _x_decision(values=[0], source_id=959, can_cancel=True)
    trace: dict[str, Any] = {}
    chosen = ActionPlanner._align_numeric_x_choice(
        cancellable_menu,
        {"reasoning": "Cannot afford X=1, casting for haste on Belladonna Took."},
        ["idx:0"],
        trace,
    )
    assert chosen == ["idx:0"]
    assert "x_value_declined" not in trace
    assert x_choice_reason(stack_state, _song(959), 0) != ""
