"""Regression & opposite-control tests for land-heavy combo decks (Crucias + Caldera Breaker)."""

from __future__ import annotations

from arenamcp.board_assessment import assess
from arenamcp.game_plan import GamePlan, validate_plan
from arenamcp.mulligan_policy import (
    best_keep,
    describe,
    hand_card,
    mulligan_fallback_choice,
    mulligan_verdict,
    situation,
)

MTN_GID = 65385
SWAMP_GID = 65383
BREAKER_GID = 90001
CRUCIAS_GID = 83510


def _mtn(iid: int, seat: int = 1) -> dict:
    return {
        "instance_id": iid,
        "grp_id": MTN_GID,
        "name": "Mountain",
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "type_line": "Basic Land — Mountain",
        "oracle_text": "({T}: Add {R}.)",
    }


def _swamp(iid: int, seat: int = 1) -> dict:
    return {
        "instance_id": iid,
        "grp_id": SWAMP_GID,
        "name": "Swamp",
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "type_line": "Basic Land — Swamp",
        "oracle_text": "({T}: Add {B}.)",
    }


def _crucias(seat: int = 1) -> dict:
    return {
        "instance_id": 238,
        "grp_id": CRUCIAS_GID,
        "name": "Crucias, Titan of the Waves",
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "type_line": "Legendary Creature — Dragon",
        "mana_cost": "{1}{B}{R}",
        "power": 3,
        "toughness": 3,
        "oracle_text": (
            "At the beginning of your end step, discard a card, then choose greater or lesser. "
            "Create a Treasure token, then seek a nonland card with greater or lesser mana value "
            "than the discarded card."
        ),
    }


def _crucias_state(hand: list[dict], *, mulligans: int = 0) -> dict:
    deck_cards = [MTN_GID] * 88 + [SWAMP_GID] * 10 + [BREAKER_GID]
    return {
        "turn": {"turn_number": 1, "active_player": 1, "priority_player": 1},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 25, "free_mulligan_count": 1},
            {"seat_id": 2, "is_local": False, "life_total": 25},
        ],
        "hand": hand,
        "battlefield": [],
        "command": [_crucias(1)],
        "deck_cards": deck_cards,
        "deck_catalog": {
            MTN_GID: {"name": "Mountain", "type_line": "Basic Land — Mountain"},
            SWAMP_GID: {"name": "Swamp", "type_line": "Basic Land — Swamp"},
            BREAKER_GID: {
                "name": "Caldera Breaker",
                "type_line": "Creature — Elemental",
                "mana_cost": "{4}{R}{R}",
            },
            CRUCIAS_GID: _crucias(1),
        },
        "decision_context": {"type": "mulligan", "mulligan_count": mulligans, "free_mulligan_count": 1},
    }


def test_land_heavy_crucias_deck_keeps_covered_colors_and_mulligans_missing_swamp():
    """Reported Crucias Brawl bug (#6470): 7 lands with Swamp must deterministically KEEP,
    7 Mountains missing {B} must deterministically MULLIGAN, and Swamp is preserved on bottoming."""
    hand_with_swamp = [_mtn(1), _mtn(2), _mtn(3), _mtn(4), _mtn(5), _mtn(6), _swamp(7)]
    for mulls in (0, 1, 2):
        st = _crucias_state(hand_with_swamp, mulligans=mulls)
        sit = situation(st, mulligans=mulls)
        assert sit.land_heavy_deck is True
        verdict = mulligan_verdict(sit)
        assert verdict is not None and verdict[0] == "keep"
        assert "Crucias" in verdict[1]
        assert mulligan_fallback_choice(sit)[0] == "keep"

    prompt = "\n".join(describe(_crucias_state(hand_with_swamp, mulligans=0)))
    assert "LAND-HEAVY DECK" in prompt
    assert "Crucias, Titan of the Waves" in prompt
    assert "all required colors COVERED" in prompt

    # Even with Swamp at the very last index, keeping 6 must keep Swamp and bottom a duplicate Mountain.
    kept, bottom = best_keep([hand_card(c) for c in hand_with_swamp], 6)
    assert any(c.name == "Swamp" for c in kept)
    assert len(bottom) == 1 and bottom[0].name == "Mountain"

    # Opposite control 1: 7 Mountains (no Swamp) deterministically mulligans to dig for {B} at mulls 0..2,
    # and keeps at mull 4 (keep_size=4) rather than going to 3.
    hand_no_swamp = [_mtn(i) for i in range(1, 8)]
    for mulls in (0, 1, 2):
        sit_no_b = situation(_crucias_state(hand_no_swamp, mulligans=mulls), mulligans=mulls)
        v_no_b = mulligan_verdict(sit_no_b)
        assert v_no_b is not None and v_no_b[0] == "mulligan"
        assert "missing" in v_no_b[1]
    sit_4 = situation(_crucias_state(hand_no_swamp, mulligans=4), mulligans=4)
    v_4 = mulligan_verdict(sit_4)
    assert v_4 is not None and v_4[0] == "keep"

    prompt_no_b = "\n".join(describe(_crucias_state(hand_no_swamp, mulligans=0)))
    assert "NOT castable from this hand (missing B)" in prompt_no_b

    # Opposite control 2: Normal 40-land Brawl deck with 7 lands STILL deterministically mulligans.
    normal_deck = [MTN_GID] * 25 + [SWAMP_GID] * 15 + [BREAKER_GID] * 59
    normal_st = dict(_crucias_state(hand_with_swamp, mulligans=0), deck_cards=normal_deck)
    normal_sit = situation(normal_st, mulligans=0)
    assert normal_sit.land_heavy_deck is False
    verdict = mulligan_verdict(normal_sit)
    assert verdict is not None and verdict[0] == "mulligan"


def test_seek_commander_allows_library_combo_win_condition_and_seek_path():
    """Reported Crucias GamePlan bug: Crucias seeking Caldera Breaker from library must not be stripped."""
    base_state = {
        "turn": {"turn_number": 6, "active_player": 1, "priority_player": 1, "phase": "Phase_Main1"},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 25},
            {"seat_id": 2, "is_local": False, "life_total": 25},
        ],
        "battlefield": [_mtn(1), _mtn(2)],
        "hand": [_mtn(3), _mtn(4)],
        "command": [_crucias(1)],
        "zones": {"library_count": 90, "opponent_hand_count": 5},
        "deck_catalog": {
            MTN_GID: {"name": "Mountain", "type_line": "Basic Land — Mountain"},
            SWAMP_GID: {"name": "Swamp", "type_line": "Basic Land — Swamp"},
            BREAKER_GID: {"name": "Caldera Breaker", "type_line": "Creature — Elemental"},
            CRUCIAS_GID: _crucias(1),
        },
    }
    facts = assess(base_state)
    assert facts is not None
    plan = GamePlan(
        role="control/stabilize",
        role_reason="build mana for Crucias combo",
        win_conditions=["Caldera Breaker land-flood combo"],
        path="Draw Swamp -> Cast Crucias -> Seek Caldera Breaker -> Cast Breaker to clear threat.",
        turn_plan=[],
    )
    validate_plan(plan, facts, base_state)
    assert "Caldera Breaker land-flood combo" in plan.win_conditions
    assert "Seek Caldera Breaker" in plan.path
    assert not any("still in the library" in issue for issue in plan.issues)

    # Opposite control: vanilla commander without seek/tutor STILL rejects undrawn library win condition.
    vanilla_cmd = {
        "instance_id": 239,
        "grp_id": 99999,
        "name": "Isamaru, Hound of Konda",
        "owner_seat_id": 1,
        "controller_seat_id": 1,
        "type_line": "Legendary Creature — Dog",
        "mana_cost": "{W}",
        "power": 2,
        "toughness": 2,
        "oracle_text": "",
    }
    ctrl_state = dict(base_state, command=[vanilla_cmd])
    ctrl_plan = GamePlan(
        role="control/stabilize",
        role_reason="wait for combo",
        win_conditions=["Caldera Breaker land-flood combo"],
        path="Play Caldera Breaker and win.",
        turn_plan=[],
    )
    validate_plan(ctrl_plan, facts, ctrl_state)
    assert any("still in the library" in issue for issue in ctrl_plan.issues)

    # Opposite control 2: spent ETB tutor on battlefield (Imperial Recruiter) or land-only seek
    # MUST NOT bypass library-win validation.
    spent_etb = {
        "instance_id": 240,
        "name": "Imperial Recruiter",
        "owner_seat_id": 1,
        "controller_seat_id": 1,
        "type_line": "Creature — Human Advisor",
        "power": 1,
        "toughness": 1,
        "oracle_text": "When Imperial Recruiter enters, search your library for a creature card with power 2 or less.",
    }
    land_seeker = {
        "instance_id": 241,
        "name": "Land Guide",
        "owner_seat_id": 1,
        "controller_seat_id": 1,
        "type_line": "Creature — Elf",
        "power": 1,
        "toughness": 1,
        "oracle_text": "At the beginning of your upkeep, seek a basic land card.",
    }
    spent_state = dict(
        base_state, command=[vanilla_cmd], battlefield=[_mtn(1), _mtn(2), spent_etb, land_seeker]
    )
    spent_plan = GamePlan(
        role="control/stabilize",
        role_reason="wait for combo",
        win_conditions=["Caldera Breaker land-flood combo"],
        path="Play Caldera Breaker and win.",
        turn_plan=[],
    )
    validate_plan(spent_plan, facts, spent_state)
    assert any("still in the library" in issue for issue in spent_plan.issues)


def test_partial_catalog_and_double_pip_commander_edge_cases():
    """Reviewer P1 #4 & P1 #6: partial catalog never false-positives normal deck; double-pip commander needs 2 sources."""
    hand = [_mtn(1), _mtn(2), _mtn(3), _mtn(4), _mtn(5), _mtn(6), _swamp(7)]
    # 60-card deck with 24 lands + 36 spells, where only 24 lands + 6 spells are resolved in deck_catalog.
    partial_deck = [MTN_GID] * 24 + [BREAKER_GID] * 6 + [77777] * 30
    partial_st = _crucias_state(hand, mulligans=0)
    partial_st["deck_cards"] = partial_deck
    assert situation(partial_st, mulligans=0).land_heavy_deck is False

    # Double-pip commander {2}{B}{B} with only 1 Swamp + 6 Mountains -> NOT castable (missing enough color sources).
    bb_cmd = {
        "instance_id": 242,
        "grp_id": 88888,
        "name": "Sheoldred, the Apocalypse",
        "owner_seat_id": 1,
        "controller_seat_id": 1,
        "type_line": "Legendary Creature — Phyrexian Praetor",
        "mana_cost": "{2}{B}{B}",
        "power": 4,
        "toughness": 5,
        "oracle_text": "Deathtouch",
    }
    st_bb = dict(_crucias_state(hand, mulligans=0), command=[bb_cmd])
    prompt_bb = "\n".join(describe(st_bb))
    assert "NOT castable from this hand (missing enough color sources)" in prompt_bb
