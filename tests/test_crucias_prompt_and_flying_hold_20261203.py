"""Regression tests for 2026-12-03 Crucias bug report (bug_20261203_151216.json).

Covers two issues from match f3908ca9 (Crucias, Titan of the Waves vs Lady Octopus):
1. Crucias's ambitious/expedient SelectN (IdType_PromptParameterIndex) carries
   Prompts.LocId values (704023 / 704024) directly in promptId and omits
   unfilteredIds when both options are legal. Both MTGADatabase.get_prompt_text
   and decisions.prompt_choice_ids now resolve them to "ambitious" / "expedient".
2. Turn 10 combat held Crucias (3/1 ground) with "Hold Crucias to block
   Mischievous Mystic 2/1 flying". attack_line_note now avoids telling the model
   that tapping prevents blocking when none of our creatures can legally block
   any opposing threat, and false_blocker_hold_correction corrects illegal
   hold-to-block reasoning before turn intent is locked.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

import arenamcp.decisions as decisions
import arenamcp.server as server_module
from arenamcp.action_planner import ActionPlan, ActionPlanner, ActionType, GameAction
from arenamcp.attack_premises import false_blocker_hold_correction
from arenamcp.board_assessment import assess
from arenamcp.decisions import build_pending_decision, prompt_choice_ids
from arenamcp.gamestate import GameState
from arenamcp.gamestate_decisions import _handle_decision_message
from arenamcp.gamestate_models import GameObject
from arenamcp.line_guard import attack_line_note
from arenamcp.mtgadb import MTGADatabase

pytestmark = pytest.mark.usefixtures("unlimited_search_deadline")

CRUCIAS_ORACLE = (
    "At the beginning of your end step, you may discard a card. If you do, create a "
    "Treasure token and choose ambitious or expedient. If you chose ambitious, seek a "
    "card with greater mana value than the discarded card. If you chose expedient, seek "
    "a card with lesser mana value than the discarded card."
)

# Exact GRE SelectNReq shape from bug_20261203_151216.json (msgId 359, gameStateId 238).
CRUCIAS_SELECT_N_REQ = {
    "type": "GREMessageType_SelectNReq",
    "systemSeatIds": [2],
    "msgId": 359,
    "gameStateId": 238,
    "prompt": {
        "promptId": 23,
        "parameters": [
            {"parameterName": "CardId", "type": "ParameterType_Number", "numberValue": 456},
            {"parameterName": "CardId", "type": "ParameterType_Number", "numberValue": 704023},
            {"parameterName": "CardId", "type": "ParameterType_Number", "numberValue": 704024},
        ],
    },
    "selectNReq": {
        "minSel": 1,
        "maxSel": 1,
        "context": "SelectionContext_Resolution",
        "optionContext": "OptionContext_Resolution",
        "listType": "SelectionListType_Dynamic",
        "ids": [704023, 704024],
        "prompt": {
            "parameters": [
                {"parameterName": "Parameter", "type": "ParameterType_PromptId", "promptId": 704023},
                {"parameterName": "Parameter", "type": "ParameterType_PromptId", "promptId": 704024},
            ]
        },
        "idType": "IdType_PromptParameterIndex",
        "sourceId": 456,
        "validationType": "SelectionValidationType_NonRepeatable",
        "minWeight": -2147483648,
        "maxWeight": 2147483647,
    },
    "allowCancel": "AllowCancel_No",
}


def _crucias_poll() -> dict:
    return {
        "has_pending": True,
        "request_type": "SelectN",
        "request_class": "SelectNRequest",
        "game_state_id": 238,
        "msg_id": 359,
        "select_n_ids": [704023, 704024],
        "select_n_id_type": "PromptParameterIndex",
        "select_n_list_type": "Dynamic",
        "select_n_context": "Resolution",
        "select_n_min": 1,
        "select_n_max": 1,
        "request_payload": {
            "requestType": "SelectN",
            "requestClass": "SelectNRequest",
            "ids": [704023, 704024],
            "reqPrompt": {
                "parameters": [
                    {
                        "parameterName": "Parameter",
                        "type": "PromptId",
                        "value": 704023,
                        "valueCase": "PromptId",
                    },
                    {
                        "parameterName": "Parameter",
                        "type": "PromptId",
                        "value": 704024,
                        "valueCase": "PromptId",
                    },
                ]
            },
            "sourceId": 456,
        },
    }


def _t10_combat_state(
    *,
    opp_flying: bool = True,
    extra_ours: list[dict] | None = None,
) -> dict:
    battlefield = [
        {
            "instance_id": 456,
            "grp_id": 85000,
            "name": "Crucias, Titan of the Waves",
            "owner_seat_id": 2,
            "controller_seat_id": 2,
            "type_line": "Legendary Creature — Dragon",
            "card_types": ["CardType_Creature"],
            "power": 3,
            "toughness": 1,
            "keywords": [],
            "oracle_text": CRUCIAS_ORACLE,
            "is_tapped": False,
            "turn_entered_battlefield": 6,
        },
        {
            "instance_id": 485,
            "grp_id": 90297,
            "name": "Caldera Breaker",
            "owner_seat_id": 2,
            "controller_seat_id": 2,
            "type_line": "Creature — Elemental",
            "card_types": ["CardType_Creature"],
            "power": 6,
            "toughness": 6,
            "keywords": ["trample"],
            "oracle_text": "Trample",
            "is_tapped": False,
            "turn_entered_battlefield": 10,
        },
        {
            "instance_id": 480,
            "grp_id": 93760,
            "name": "Mischievous Mystic" if opp_flying else "Grizzly Bears",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Creature — Human Wizard" if opp_flying else "Creature — Bear",
            "card_types": ["CardType_Creature"],
            "power": 2,
            "toughness": 1 if opp_flying else 2,
            "keywords": ["flying"] if opp_flying else [],
            "oracle_text": "Flying" if opp_flying else "",
            "is_tapped": False,
            "turn_entered_battlefield": 9,
        },
    ]
    if extra_ours:
        battlefield.extend(extra_ours)
    return {
        "match_id": "f3908ca9-t10-combat",
        "local_seat_id": 2,
        "opponent_seat_id": 1,
        "turn": {
            "turn_number": 10,
            "active_player": 2,
            "priority_player": 2,
            "phase": "Phase_Combat",
            "step": "Step_DeclareAttack",
        },
        "players": [
            {"seat_id": 1, "life_total": 22, "is_local": False},
            {"seat_id": 2, "life_total": 25, "is_local": True},
        ],
        "battlefield": battlefield,
        "stack": [],
        "decision_context": {
            "type": "declare_attackers",
            "legal_attacker_ids": [456] + [c["instance_id"] for c in (extra_ours or [])],
            "raw_attackers": [
                {"attackerInstanceId": iid} for iid in [456] + [c["instance_id"] for c in (extra_ours or [])]
            ],
        },
    }


# --- Issue 1: Prompts.LocId + missing unfilteredIds resolution ----------------


def test_mtga_database_resolves_prompt_loc_id_and_preserves_id_precedence(tmp_path):
    path = tmp_path / "Raw_CardDatabase_test.mtga"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE Cards (GrpId INTEGER PRIMARY KEY, TitleId INTEGER);
        CREATE TABLE Prompts (Id INTEGER PRIMARY KEY, LocId INTEGER);
        CREATE TABLE Localizations_enUS (LocId INTEGER, Formatted INTEGER, Loc TEXT);
        INSERT INTO Prompts VALUES (23, 185);
        INSERT INTO Prompts VALUES (14646, 704023);
        INSERT INTO Prompts VALUES (14647, 704024);
        INSERT INTO Prompts VALUES (100, 23);
        INSERT INTO Localizations_enUS VALUES (185, 1, 'Choose options.');
        INSERT INTO Localizations_enUS VALUES (23, 1, 'Collision loc text');
        INSERT INTO Localizations_enUS VALUES (704023, 1, 'ambitious');
        INSERT INTO Localizations_enUS VALUES (704024, 1, 'expedient');
        INSERT INTO Localizations_enUS VALUES (4242, 1, 'Mind''s Desire');
        """
    )
    conn.commit()
    conn.close()

    db = MTGADatabase(path)
    assert db.get_prompt_text(704023) == "ambitious"
    assert db.get_prompt_text(704024) == "expedient"
    # Control: Prompts.Id takes precedence over Prompts.LocId on collision.
    assert db.get_prompt_text(23) == "Choose options."
    # Control: non-prompt Localizations_enUS entries (e.g. card titles) stay None.
    assert db.get_prompt_text(4242) is None


def test_crucias_select_n_labels_ambitious_and_expedient_without_unfiltered_ids(monkeypatch):
    prompts = {704023: "ambitious", 704024: "expedient"}
    assert prompt_choice_ids(CRUCIAS_SELECT_N_REQ["selectNReq"]) == {704023: 704023, 704024: 704024}
    assert prompt_choice_ids(_crucias_poll()["request_payload"]) == {704023: 704023, 704024: 704024}

    monkeypatch.setattr(decisions, "prompt_text", lambda pid: prompts.get(pid, ""))
    monkeypatch.setattr(
        server_module,
        "enrich_with_oracle_text",
        lambda grp_id: {
            "name": "Crucias, Titan of the Waves",
            "type_line": "Legendary Creature — Dragon",
            "oracle_text": CRUCIAS_ORACLE,
        },
    )
    state = GameState()
    state.set_local_seat_id(2, source=2)
    state.game_objects[456] = GameObject(
        instance_id=456, grp_id=85000, zone_id=28, owner_seat_id=2, controller_seat_id=2, power=3, toughness=1
    )
    _handle_decision_message(state, "GREMessageType_SelectNReq", CRUCIAS_SELECT_N_REQ)

    assert state.decision_context["option_cards"] == ["ambitious", "expedient"]
    assert state.decision_context["source_card"] == "Crucias, Titan of the Waves"

    monkeypatch.setattr(decisions, "_live_game_state", lambda: None)
    decision = build_pending_decision(
        _crucias_poll(),
        resolve_instance=lambda iid: {456: "Crucias, Titan of the Waves"}.get(iid, ""),
        resolve_prompt=prompts.get,
    )
    assert decision is not None and decision.request_type == "SelectN"
    assert [(o.option_id, o.label) for o in decision.options] == [
        ("sel:704023", "ambitious"),
        ("sel:704024", "expedient"),
    ]
    assert all(o.meta["identity_known"] for o in decision.options)


# --- Issue 2: Flying-blocker hold note & false-blocker-hold correction --------


def test_attack_line_note_does_not_claim_blocking_when_none_can_block_flyer():
    state = _t10_combat_state(opp_flying=True)
    facts = assess(state)
    assert facts.line_search is not None
    assert facts.line_search.posture == "hold"

    note = attack_line_note(facts.line_search, state)
    assert "Verdict: HOLD." in note
    assert "None of our creatures can legally block their Mischievous Mystic" in note
    assert "do not hold expecting to block them" in note
    assert "stays tapped through their next turn and cannot block" not in note


def test_attack_line_note_control_keeps_blocking_warning_when_we_can_block():
    # Opposite control: two 2/4 ground threats at 4 life where holding Crucias blocks one to survive.
    state = _t10_combat_state(opp_flying=False)
    state["players"][1]["life_total"] = 4
    state["battlefield"] = [c for c in state["battlefield"] if c["instance_id"] != 485]
    for card in state["battlefield"]:
        if card["instance_id"] == 480:
            card["toughness"] = 4
    state["battlefield"].append(
        {
            "instance_id": 481,
            "grp_id": 93761,
            "name": "Armored Bear",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Creature — Bear",
            "card_types": ["CardType_Creature"],
            "power": 2,
            "toughness": 4,
            "keywords": [],
            "oracle_text": "",
            "is_tapped": False,
            "turn_entered_battlefield": 8,
        }
    )
    facts = assess(state)
    assert facts.line_search is not None
    assert facts.line_search.posture == "hold"

    note = attack_line_note(facts.line_search, state)
    assert "Verdict: HOLD." in note
    assert "stays tapped through their next turn and cannot block" in note


def test_action_planner_corrects_false_flying_blocker_hold_before_turn_intent():
    state = _t10_combat_state(opp_flying=True)
    bad = "Hold Crucias to block Mischievous Mystic 2/1 flying"
    action = GameAction(ActionType.CLICK_BUTTON, card_name="done", reasoning=bad)
    plan = ActionPlan(actions=[action], overall_strategy=bad, voice_advice=bad)

    planner = ActionPlanner(None, timeout=5.0)
    planner._check_attack_premises(plan, state, state["decision_context"])
    planner._maybe_capture_turn_intent(plan, state, 10)

    # Pick is preserved (narration-only), but illegal block claim is replaced everywhere.
    assert len(plan.actions) == 1 and plan.actions[0].action_type == ActionType.CLICK_BUTTON
    assert "Crucias, Titan of the Waves cannot legally block Mischievous Mystic (flying)." in action.reasoning
    assert "Hold Crucias to block" not in plan.overall_strategy
    assert "Hold Crucias to block" not in plan.voice_advice
    assert planner._turn_intent is not None
    assert "Hold Crucias to block" not in planner._turn_intent
    assert "cannot legally block Mischievous Mystic (flying)" in planner._turn_intent


def test_typed_decision_hook_also_corrects_false_flying_blocker_hold():
    state = _t10_combat_state(opp_flying=True)
    planner = ActionPlanner(None, timeout=5.0)
    planner._last_decision_reasoning = "Hold Crucias to block Mischievous Mystic 2/1 flying"
    planner._last_decision_trace = {}

    planner._correct_tapped_crackback_claim(state, SimpleNamespace(request_type="DeclareAttackers"), [])
    assert "Crucias, Titan of the Waves cannot legally block Mischievous Mystic (flying)." in (
        planner._last_decision_reasoning
    )
    assert "false_blocker_hold_claim" in planner._last_decision_trace


def test_false_blocker_hold_controls_stay_silent_when_block_is_legal_or_not_claimed():
    # Control 1: enemy is ground (2/2 Grizzly Bears) — Crucias CAN block it.
    ground_state = _t10_combat_state(opp_flying=False)
    assert false_blocker_hold_correction(ground_state, "Hold Crucias to block Grizzly Bears").text == ""

    # Control 2: we hold a reach creature — Giant Spider CAN block Mischievous Mystic.
    spider = {
        "instance_id": 499,
        "grp_id": 70000,
        "name": "Giant Spider",
        "owner_seat_id": 2,
        "controller_seat_id": 2,
        "type_line": "Creature — Spider",
        "card_types": ["CardType_Creature"],
        "power": 2,
        "toughness": 4,
        "keywords": ["reach"],
        "oracle_text": "Reach",
        "is_tapped": False,
        "turn_entered_battlefield": 5,
    }
    reach_state = _t10_combat_state(opp_flying=True, extra_ours=[spider])
    assert (
        false_blocker_hold_correction(reach_state, "Hold Giant Spider to block Mischievous Mystic").text == ""
    )
    # Generic hold without naming Crucias: Spider can block Mystic, so silent.
    assert false_blocker_hold_correction(reach_state, "Hold back to block Mischievous Mystic").text == ""
    # Explicitly naming Crucias still fires even when Giant Spider is on board.
    assert "Crucias, Titan of the Waves cannot legally block Mischievous Mystic (flying)." in (
        false_blocker_hold_correction(reach_state, "Hold Crucias to block Mischievous Mystic").text
    )

    fly_state = _t10_combat_state(opp_flying=True)
    # Positive regressions: "Don't attack" / "Not attacking" negations must NOT suppress block correction.
    for bad_hold in (
        "Don't attack; keep Crucias to block Mischievous Mystic.",
        "Not attacking — hold Crucias to block Mischievous Mystic.",
    ):
        corr = false_blocker_hold_correction(fly_state, bad_hold)
        assert "Crucias, Titan of the Waves cannot legally block Mischievous Mystic (flying)." in corr.text, (
            bad_hold
        )

    # Control 3: hold reasoning not claiming to block, opponent-as-blocker, or negated block clauses.
    for safe_reason in (
        "Hold Crucias to avoid trading with Mischievous Mystic.",
        "Hold Crucias to avoid being blocked by Mischievous Mystic.",
        "Hold Crucias because Mischievous Mystic can block and trade with it.",
        "Don't attack with Crucias; Mischievous Mystic can block it.",
        "Hold Crucias without expecting to block Mischievous Mystic.",
        "Keep Crucias back; unable to block Mischievous Mystic anyway.",
    ):
        assert false_blocker_hold_correction(fly_state, safe_reason).text == "", safe_reason


def test_false_blocker_hold_is_idempotent_and_coexists_with_tapped_crackback():
    # Generic (unnamed) hold emits "None of our held creatures can legally block ..." — must be idempotent.
    fly_state = _t10_combat_state(opp_flying=True)
    first = false_blocker_hold_correction(fly_state, "Hold back to block Mischievous Mystic.")
    assert "None of our held creatures can legally block Mischievous Mystic (flying)." in first.text
    assert false_blocker_hold_correction(fly_state, first.text).text == ""

    # Partial attack with BOTH a false blocker hold AND a tapped-enemy crackback premise:
    # both corrections must apply independently.
    fly_state["battlefield"].append(
        {
            "instance_id": 490,
            "grp_id": 70001,
            "name": "Tapped Giant",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Creature — Giant",
            "card_types": ["CardType_Creature"],
            "power": 5,
            "toughness": 5,
            "keywords": [],
            "oracle_text": "",
            "is_tapped": True,
            "turn_entered_battlefield": 5,
        }
    )
    fly_state["battlefield"].append(
        {
            "instance_id": 491,
            "grp_id": 70002,
            "name": "Hasty Raider",
            "owner_seat_id": 2,
            "controller_seat_id": 2,
            "type_line": "Creature — Goblin",
            "card_types": ["CardType_Creature"],
            "power": 2,
            "toughness": 2,
            "keywords": ["haste"],
            "oracle_text": "Haste",
            "is_tapped": False,
            "turn_entered_battlefield": 10,
        }
    )
    fly_state["decision_context"]["legal_attacker_ids"] = [456, 491]
    mixed = (
        "Hold Crucias to block Mischievous Mystic. "
        "Attack with Hasty Raider because their Tapped Giant is tapped so crackback is limited."
    )
    action = GameAction(
        ActionType.DECLARE_ATTACKERS,
        attacker_names=["Hasty Raider"],
        attacker_instance_ids=[491],
        reasoning=mixed,
    )
    plan = ActionPlan(actions=[action], overall_strategy=mixed)
    ActionPlanner(None, timeout=5.0)._check_attack_premises(plan, fly_state, fly_state["decision_context"])
    assert "Crucias, Titan of the Waves cannot legally block Mischievous Mystic (flying)." in action.reasoning
    assert "Tapped now is not tapped next combat" in action.reasoning


def test_summoning_sick_reach_blocker_outside_legal_attackers_prevents_false_positive():
    # Newly cast Giant Spider (turn_entered_battlefield=10) is NOT in legal_attacker_ids,
    # but it CAN legally block Mischievous Mystic on the opponent's turn.
    spider = {
        "instance_id": 499,
        "grp_id": 70000,
        "name": "Giant Spider",
        "owner_seat_id": 2,
        "controller_seat_id": 2,
        "type_line": "Creature — Spider",
        "card_types": ["CardType_Creature"],
        "power": 2,
        "toughness": 4,
        "keywords": ["reach"],
        "oracle_text": "Reach",
        "is_tapped": False,
        "turn_entered_battlefield": 10,
    }
    state = _t10_combat_state(opp_flying=True)
    state["battlefield"].append(spider)
    # Crucially: legal_attacker_ids ONLY contains Crucias (456), not summoning-sick Spider (499).
    assert state["decision_context"]["legal_attacker_ids"] == [456]

    reason = "Hold back to block Mischievous Mystic."
    action = GameAction(ActionType.CLICK_BUTTON, card_name="done", reasoning=reason)
    plan = ActionPlan(actions=[action], overall_strategy=reason)
    ActionPlanner(None, timeout=5.0)._check_attack_premises(plan, state, state["decision_context"])
    assert action.reasoning == reason
    assert plan.overall_strategy == reason


def test_unblockable_threat_names_handles_tapped_blocker_menace_and_cant_block():
    from arenamcp.line_guard import _unblockable_threat_names

    # 1. Tapped reach blocker cannot block opponent's flyer on their next turn.
    tapped_reach = SimpleNamespace(
        ours=(
            {"name": "Crucias", "_tapped": False, "_can_block": True, "keywords": []},
            {"name": "Giant Spider", "_tapped": True, "_can_block": True, "keywords": ["reach"]},
        ),
        our_first_blockers=({"name": "Crucias", "_tapped": False, "_can_block": True, "keywords": []},),
        theirs=(
            {
                "name": "Mischievous Mystic",
                "power": 2,
                "_can_attack": True,
                "_unblockable": False,
                "keywords": ["flying"],
            },
        ),
    )
    assert _unblockable_threat_names(tapped_reach) == ["Mischievous Mystic"]

    # 2. Menace threat vs 1 legal blocker is still unblockable.
    menace_model = SimpleNamespace(
        ours=({"name": "Crucias", "_tapped": False, "_can_block": True, "keywords": []},),
        our_first_blockers=({"name": "Crucias", "_tapped": False, "_can_block": True, "keywords": []},),
        theirs=(
            {
                "name": "Menace Beast",
                "power": 3,
                "_can_attack": True,
                "_unblockable": False,
                "keywords": ["menace"],
            },
        ),
    )
    assert _unblockable_threat_names(menace_model) == ["Menace Beast"]

    # 3. Can't-block-only creature on our side cannot block anything.
    cant_block_model = SimpleNamespace(
        ours=({"name": "Frenzied Goblin", "_tapped": False, "_can_block": False, "keywords": []},),
        our_first_blockers=(
            {"name": "Frenzied Goblin", "_tapped": False, "_can_block": False, "keywords": []},
        ),
        theirs=(
            {"name": "Grizzly Bears", "power": 2, "_can_attack": True, "_unblockable": False, "keywords": []},
        ),
    )
    assert _unblockable_threat_names(cant_block_model) == ["Grizzly Bears"]


def test_prompt_choice_ids_handles_filtered_ids_and_select_n_unfiltered_ids():
    # Filtered ids shorter than prompt parameters without unfilteredIds -> refuse to mis-pair.
    filtered_no_unfiltered = {
        "ids": [704024],
        "prompt": CRUCIAS_SELECT_N_REQ["selectNReq"]["prompt"],
    }
    assert prompt_choice_ids(filtered_no_unfiltered) == {}

    # Poll-level select_n_unfiltered_ids takes precedence over filtered select_n_ids.
    poll_with_unfiltered = {
        "select_n_ids": [9, 11],
        "select_n_unfiltered_ids": [8, 9, 11],
        "reqPrompt": {
            "parameters": [
                {"parameterName": "Parameter", "type": "PromptId", "value": 1216, "valueCase": "PromptId"},
                {"parameterName": "Parameter", "type": "PromptId", "value": 1217, "valueCase": "PromptId"},
                {"parameterName": "Parameter", "type": "PromptId", "value": 1218, "valueCase": "PromptId"},
            ]
        },
    }
    assert prompt_choice_ids(poll_with_unfiltered) == {8: 1216, 9: 1217, 11: 1218}
