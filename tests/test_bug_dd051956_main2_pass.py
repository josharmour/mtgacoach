"""Regression tests for BUG-DD051956: Main 2 pass with open mana and no instant-speed play.

2026-12-03 (match c12412a2, Turn 3 Main 2): after casting Ethereal Armor with 1 of 2
Plains, Autopilot ran at low effort (thinking OFF) and passed with 1 Plains open and a
second Optimistic Scavenger ({W}) in hand (all hand cards sorcery-speed, opponent on 1
tapped land), while the line search rated Cast Optimistic Scavenger best and Pass -4
below best (opponent at 3 vs 7).
"""

from __future__ import annotations

import pytest

from arenamcp.action_planner import ActionPlanner
from arenamcp.board_assessment import assess
from arenamcp.decisions import DecisionOption, PendingDecision
from arenamcp.line_guard import option_note

pytestmark = pytest.mark.usefixtures("unlimited_search_deadline")


def _t3_main2_state(
    *,
    phase: str = "Phase_Main2",
    extra_hand: list[dict] | None = None,
    extra_battlefield: list[dict] | None = None,
    opp_lands: int = 1,
) -> tuple[dict, PendingDecision]:
    battlefield = [
        {
            "instance_id": 279,
            "grp_id": 75556,
            "name": "Plains",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Basic Land — Plains",
            "card_types": ["CardType_Land"],
            "oracle_text": "({T}: Add {W}.)",
            "is_tapped": True,
        },
        {
            "instance_id": 285,
            "grp_id": 75556,
            "name": "Plains",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Basic Land — Plains",
            "card_types": ["CardType_Land"],
            "oracle_text": "({T}: Add {W}.)",
            "is_tapped": False,
        },
        {
            "instance_id": 280,
            "grp_id": 92081,
            "name": "Optimistic Scavenger",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Creature — Human Scout",
            "card_types": ["CardType_Creature"],
            "mana_cost": "{W}",
            "power": 3,
            "toughness": 3,
            "keywords": ["first strike"],
            "oracle_text": (
                "Eerie — Whenever an enchantment you control enters and whenever you fully "
                "unlock a Room, put a +1/+1 counter on target creature."
            ),
            "is_tapped": True,
            "turn_entered_battlefield": 1,
        },
        {
            "instance_id": 286,
            "grp_id": 92000,
            "name": "Ethereal Armor",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Enchantment — Aura",
            "card_types": ["CardType_Enchantment"],
            "mana_cost": "{W}",
            "oracle_text": (
                "Enchant creature\nEnchanted creature gets +1/+1 for each enchantment you control "
                "and has first strike."
            ),
            "attached_to_id": 280,
            "is_tapped": False,
        },
    ]
    for i in range(opp_lands):
        battlefield.append(
            {
                "instance_id": 300 + i,
                "grp_id": 75556,
                "name": "Deserted Beach",
                "owner_seat_id": 2,
                "controller_seat_id": 2,
                "type_line": "Land",
                "card_types": ["CardType_Land"],
                "oracle_text": "({T}: Add {W} or {U}.)",
                "is_tapped": i == 0,
            }
        )
    if extra_battlefield:
        battlefield.extend(extra_battlefield)

    hand = [
        {
            "instance_id": 284,
            "grp_id": 92081,
            "name": "Optimistic Scavenger",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Creature — Human Scout",
            "card_types": ["CardType_Creature"],
            "mana_cost": "{W}",
            "power": 1,
            "toughness": 1,
            "oracle_text": (
                "Eerie — Whenever an enchantment you control enters and whenever you fully "
                "unlock a Room, put a +1/+1 counter on target creature."
            ),
        },
        {
            "instance_id": 161,
            "grp_id": 93001,
            "name": "Origin of Spider-Man",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Enchantment — Saga",
            "card_types": ["CardType_Enchantment"],
            "mana_cost": "{1}{W}",
            "oracle_text": "Create a 2/1 green Spider creature token with reach.",
        },
        {
            "instance_id": 162,
            "grp_id": 93002,
            "name": "Spellbook Vendor",
            "owner_seat_id": 1,
            "controller_seat_id": 1,
            "type_line": "Creature — Human Peasant",
            "card_types": ["CardType_Creature"],
            "mana_cost": "{1}{W}",
            "power": 2,
            "toughness": 2,
            "oracle_text": "At the beginning of combat on your turn, you may pay {1}.",
        },
    ]
    if extra_hand:
        hand.extend(extra_hand)

    state = {
        "match_id": "bug-dd051956",
        "local_seat_id": 1,
        "opponent_seat_id": 2,
        "turn": {
            "turn_number": 3,
            "active_player": 1,
            "priority_player": 1,
            "phase": phase,
            "step": "",
        },
        "players": [
            {"seat_id": 1, "life_total": 20, "lands_played": 1, "is_local": True},
            {"seat_id": 2, "life_total": 17, "lands_played": 0, "is_local": False},
        ],
        "battlefield": battlefield,
        "hand": hand,
        "stack": [],
    }
    decision = PendingDecision(
        request_id=(69, 100),
        request_type="ActionsAvailable",
        options=(
            DecisionOption(
                option_id="idx:3",
                label="Cast Optimistic Scavenger",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 284, "grpId": 92081},
            ),
            DecisionOption(
                option_id="pass",
                label="Pass",
                payable=True,
                meta={"actionType": "ActionType_Pass"},
            ),
        ),
        can_pass=True,
    )
    return state, decision


def _line_tags(state: dict, decision: PendingDecision):
    facts = assess(state)
    ls = facts.line_search
    assert ls is not None
    tags = {opt.option_id: option_note(ls, opt, state) for opt in decision.options}
    return ls, tags


def test_bug_dd051956_main2_pass_raises_second_look_concern():
    state, decision = _t3_main2_state()
    ls, tags = _line_tags(state, decision)
    assert tags["idx:3"].startswith("[LINE best:")
    assert tags["pass"].startswith("[LINE: -")

    planner = ActionPlanner(None, timeout=5.0)
    concerns = planner._second_look_concerns(
        decision,
        state,
        ["pass"],
        "Pass to end turn and preserve the second Optimistic Scavenger in hand.",
        line_source=ls,
        line_tags=tags,
    )
    kinds = [k for k, _ in concerns]
    assert "main2_pass" in kinds
    text = dict(concerns)["main2_pass"]
    assert "Optimistic Scavenger" in text
    assert "second main phase" in text


def test_main2_pass_controls_stay_silent_when_holding_mana_is_justified():
    planner = ActionPlanner(None, timeout=5.0)

    # Control 1: instant in hand (holding up interaction is legitimate).
    instant = {
        "instance_id": 295,
        "grp_id": 88001,
        "name": "Surge of Salvation",
        "owner_seat_id": 1,
        "controller_seat_id": 1,
        "type_line": "Instant",
        "card_types": ["CardType_Instant"],
        "mana_cost": "{W}",
        "oracle_text": "You and permanents you control gain hexproof until end of turn.",
    }
    s_inst, d_inst = _t3_main2_state(extra_hand=[instant])
    ls_inst, tags_inst = _line_tags(s_inst, d_inst)
    assert planner._main2_pass_concern(d_inst, s_inst, "pass", "Hold up Surge", ls_inst, tags_inst) == ""

    # Control 2: Main 1 (passing to attack before casting post-combat is legitimate).
    s_m1, d_m1 = _t3_main2_state(phase="Phase_Main1")
    ls_m1, tags_m1 = _line_tags(s_m1, d_m1)
    assert planner._main2_pass_concern(d_m1, s_m1, "pass", "Pass to combat", ls_m1, tags_m1) == ""

    # Control 3: Opponent has 4+ lands and we already have 2+ creatures (real sweeper risk).
    extra_creature = {
        "instance_id": 288,
        "grp_id": 92082,
        "name": "Savannah Lions",
        "owner_seat_id": 1,
        "controller_seat_id": 1,
        "type_line": "Creature — Cat",
        "card_types": ["CardType_Creature"],
        "mana_cost": "{W}",
        "power": 2,
        "toughness": 1,
        "oracle_text": "",
        "is_tapped": False,
        "turn_entered_battlefield": 2,
    }
    s_wipe, d_wipe = _t3_main2_state(extra_battlefield=[extra_creature], opp_lands=4)
    ls_wipe, tags_wipe = _line_tags(s_wipe, d_wipe)
    assert (
        planner._main2_pass_concern(d_wipe, s_wipe, "pass", "Hold against sweeper", ls_wipe, tags_wipe) == ""
    )

    # Control 4: Instant-speed mana sink (Clue) on our battlefield.
    clue = {
        "instance_id": 289,
        "grp_id": 92083,
        "name": "Clue",
        "owner_seat_id": 1,
        "controller_seat_id": 1,
        "type_line": "Token Artifact — Clue",
        "card_types": ["CardType_Artifact"],
        "oracle_text": "{2}, Sacrifice this artifact: Draw a card.",
        "is_tapped": False,
    }
    s_clue, d_clue = _t3_main2_state(extra_battlefield=[clue])
    ls_clue, tags_clue = _line_tags(s_clue, d_clue)
    assert planner._main2_pass_concern(d_clue, s_clue, "pass", "Hold for Clue", ls_clue, tags_clue) == ""

    # Control 5: Instant Adventure face in hand (related_faces) -> holding mana is legitimate.
    adventure = {
        "instance_id": 296,
        "grp_id": 88002,
        "name": "Bonecrusher Giant",
        "owner_seat_id": 1,
        "controller_seat_id": 1,
        "type_line": "Creature — Giant",
        "card_types": ["CardType_Creature"],
        "mana_cost": "{2}{R}",
        "oracle_text": "Whenever this creature becomes the target of a spell, it deals 2 damage.",
        "related_faces": [
            {
                "name": "Stomp",
                "type_line": "Instant — Adventure",
                "card_types": ["CardType_Instant"],
                "mana_cost": "{1}{R}",
                "oracle_text": "Stomp deals 2 damage to any target.",
            }
        ],
    }
    s_adv, d_adv = _t3_main2_state(extra_hand=[adventure])
    ls_adv, tags_adv = _line_tags(s_adv, d_adv)
    assert planner._main2_pass_concern(d_adv, s_adv, "pass", "Hold Stomp", ls_adv, tags_adv) == ""

    # Control 6: Flashback instant in our graveyard -> holding mana is legitimate.
    s_gy, d_gy = _t3_main2_state()
    s_gy["graveyard"] = [
        {
            "instance_id": 297,
            "grp_id": 88003,
            "name": "Moment's Peace",
            "owner_seat_id": 1,
            "type_line": "Instant",
            "card_types": ["CardType_Instant"],
            "mana_cost": "{1}{G}",
            "oracle_text": "Prevent all combat damage.\nFlashback {2}{G}",
        }
    ]
    ls_gy, tags_gy = _line_tags(s_gy, d_gy)
    assert planner._main2_pass_concern(d_gy, s_gy, "pass", "Hold Flashback", ls_gy, tags_gy) == ""

    # Positive control: a pure mana rock ("{T}: Add ...") is NOT an instant-speed mana sink,
    # so Main 2 pass with Optimistic Scavenger still raises the concern when pass trails best.
    s_base, d_base = _t3_main2_state()
    ls_base, tags_base = _line_tags(s_base, d_base)
    mana_rock = {
        "instance_id": 298,
        "grp_id": 88004,
        "name": "Arcane Signet",
        "owner_seat_id": 1,
        "controller_seat_id": 1,
        "type_line": "Artifact",
        "card_types": ["CardType_Artifact"],
        "oracle_text": "{T}: Add one mana of any color in your commander's color identity.\n{T}: Add {W}.",
        "is_tapped": True,
    }
    s_dork, d_dork = _t3_main2_state(extra_battlefield=[mana_rock])
    assert "Optimistic Scavenger" in planner._main2_pass_concern(
        d_dork, s_dork, "pass", "Pass", ls_base, tags_base
    )

    # Positive control: a permanently exiled instant (e.g. Rest in Peace) does NOT disable the check.
    s_exile, d_exile = _t3_main2_state()
    s_exile["exile"] = [
        {
            "instance_id": 299,
            "grp_id": 88005,
            "name": "Lightning Bolt",
            "owner_seat_id": 1,
            "type_line": "Instant",
            "card_types": ["CardType_Instant"],
            "mana_cost": "{R}",
            "oracle_text": "Lightning Bolt deals 3 damage to any target.",
        }
    ]
    assert "Optimistic Scavenger" in planner._main2_pass_concern(
        d_exile, s_exile, "pass", "Pass", ls_base, tags_base
    )
