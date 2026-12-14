"""Regression tests for recorded game: MDFC land faces, Sol lands, and imprint fast mana in mulligans."""

from __future__ import annotations

from arenamcp import mulligan_policy
from arenamcp.coach import CoachEngine
from arenamcp.coach_postprocess import _mulligan_hand_call


def _bug_b36e700b_state() -> dict:
    """Exact opening 7-card hand on the play from recorded game."""
    return {
        "turn": {"turn_number": 1, "active_player": 2, "priority_player": 2},
        "players": [
            {"seat_id": 1, "is_local": False, "mulligan_count": 0},
            {"seat_id": 2, "is_local": True, "mulligan_count": 0},
        ],
        "hand": [
            {
                "instance_id": 237,
                "name": "Broadside Bombardiers",
                "type_line": "Creature — Goblin Pirate",
                "card_types": ["Creature"],
                "mana_cost": "{2}{R}",
                "colors": ["Red"],
                "oracle_text": "Menace\nHaste\nBoast — Sacrifice another creature or artifact: This creature deals damage equal to 2 plus the sacrificed permanent's mana value to any target.",
                "related_faces": [],
            },
            {
                "instance_id": 238,
                "name": "Chrome Mox",
                "type_line": "Artifact",
                "card_types": ["Artifact"],
                "mana_cost": "{0}",
                "oracle_text": "<i>Imprint</i> — When this artifact enters, you may exile a nonartifact, nonland card from your hand.\n{oT}: Add one mana of any of the exiled card's colors.",
            },
            {
                "instance_id": 239,
                "name": "Ancient Tomb",
                "type_line": "Land",
                "card_types": ["Land"],
                "mana_cost": "",
                "oracle_text": "{oT}: Add {oCoC}. This land deals 2 damage to you.",
            },
            {
                "instance_id": 240,
                "name": "Pinnacle Monk",
                "type_line": "Creature — Djinn Monk",
                "card_types": ["Creature"],
                "mana_cost": "{3}{R}{R}",
                "colors": ["Red"],
                "oracle_text": "Prowess\nWhen this creature enters, return target instant or sorcery card from your graveyard to your hand.",
                "related_faces": [
                    {
                        "grp_id": 90819,
                        "name": "Mystic Peak",
                        "type_line": "Land",
                        "mana_cost": "",
                        "oracle_text": "As this land enters, you may pay 3 life. If you don't, it enters tapped.\n{oT}: Add {oR}.",
                    }
                ],
            },
            {
                "instance_id": 241,
                "name": "Pyrogoyf",
                "type_line": "Creature — Lhurgoyf",
                "card_types": ["Creature"],
                "mana_cost": "{3}{R}",
                "colors": ["Red"],
                "oracle_text": "Pyrogoyf's power is equal to the number of card types among cards in all graveyards.",
                "related_faces": [],
            },
            {
                "instance_id": 242,
                "name": "The One Ring",
                "type_line": "Legendary Artifact",
                "card_types": ["Artifact"],
                "mana_cost": "{4}",
                "oracle_text": "Indestructible\nWhen The One Ring enters, if you cast it, you gain protection from everything until your next turn.",
                "related_faces": [],
            },
            {
                "instance_id": 243,
                "name": "Hexing Squelcher",
                "type_line": "Creature — Goblin Sorcerer",
                "card_types": ["Creature"],
                "mana_cost": "{1}{R}",
                "colors": ["Red"],
                "oracle_text": "Ward — Pay 2 life.",
                "related_faces": [],
            },
        ],
    }


def test_bug_b36e700b_fast_mana_mdfc_hand_is_keep():
    """Reported opening 7 (Ancient Tomb + Chrome Mox + Pinnacle Monk // Mystic Peak) must keep."""
    state = _bug_b36e700b_state()
    sit = mulligan_policy.situation(state, 0)
    verdict = mulligan_policy.mulligan_verdict(sit)
    assert verdict is not None
    assert verdict[0] == "keep", f"Expected keep verdict, got {verdict}"
    assert _mulligan_hand_call(state) == "KEEP"

    desc = "\n".join(mulligan_policy.describe(state, 0))
    assert "HAND: 2 lands (colors: R" in desc
    assert "1 MDFC land-face" in desc
    assert "1 two-mana land(s)" in desc
    assert "+1 fast-mana source(s)" in desc
    assert "Ancient Tomb: land, taps for {C}{C} (2 mana)" in desc
    assert "Pinnacle Monk // Mystic Peak: MDFC land/spell" in desc
    assert "Broadside Bombardiers {2}{R}: Creature — Goblin Pirate, mana value 3, castable turn 1" in desc


def test_sol_land_and_chrome_mox_without_mdfc_does_not_auto_mulligan():
    """1 Sol land + Chrome Mox + red spells has 3 Turn-1 mana and must not auto-mulligan."""
    state = _bug_b36e700b_state()
    # Replace Pinnacle Monk MDFC with a plain nonland red spell.
    state["hand"][3] = {
        "instance_id": 240,
        "name": "Fable of the Mirror-Breaker",
        "type_line": "Enchantment — Saga",
        "card_types": ["Enchantment"],
        "mana_cost": "{2}{R}",
        "colors": ["Red"],
        "oracle_text": "I — Create a 2/2 red Goblin Shaman creature token.",
    }
    sit = mulligan_policy.situation(state, 0)
    verdict = mulligan_policy.mulligan_verdict(sit)
    assert verdict is None or verdict[0] != "mulligan"


def test_control_normal_one_land_hand_still_mulligans():
    """Opposite-decision control: a plain 1-land hand with no fast mana or MDFC still mulligans."""
    state = {
        "turn": {"turn_number": 1, "active_player": 2, "priority_player": 2},
        "players": [
            {"seat_id": 1, "is_local": False, "mulligan_count": 0},
            {"seat_id": 2, "is_local": True, "mulligan_count": 0},
        ],
        "hand": [
            {
                "instance_id": 1,
                "name": "Mountain",
                "type_line": "Basic Land — Mountain",
                "card_types": ["Land"],
                "oracle_text": "{oT}: Add {oR}.",
            },
            {
                "instance_id": 2,
                "name": "Broadside Bombardiers",
                "type_line": "Creature — Goblin Pirate",
                "mana_cost": "{2}{R}",
                "colors": ["Red"],
            },
            {
                "instance_id": 3,
                "name": "Pyrogoyf",
                "type_line": "Creature — Lhurgoyf",
                "mana_cost": "{3}{R}",
                "colors": ["Red"],
            },
            {"instance_id": 4, "name": "The One Ring", "type_line": "Legendary Artifact", "mana_cost": "{4}"},
            {
                "instance_id": 5,
                "name": "Hexing Squelcher",
                "type_line": "Creature — Goblin Sorcerer",
                "mana_cost": "{1}{R}",
                "colors": ["Red"],
            },
            {
                "instance_id": 6,
                "name": "Fury",
                "type_line": "Creature — Elemental Incarnation",
                "mana_cost": "{3}{R}{R}",
                "colors": ["Red"],
            },
            {"instance_id": 7, "name": "Chalice of the Void", "type_line": "Artifact", "mana_cost": "{X}{X}"},
        ],
    }
    verdict = mulligan_policy.mulligan_verdict(mulligan_policy.situation(state, 0))
    assert verdict is not None and verdict[0] == "mulligan"


def test_control_chrome_mox_without_colored_imprint_still_mulligans():
    """Opposite-decision control: Chrome Mox with only colorless artifacts cannot imprint."""
    state = {
        "turn": {"turn_number": 1, "active_player": 2, "priority_player": 2},
        "players": [
            {"seat_id": 1, "is_local": False, "mulligan_count": 0},
            {"seat_id": 2, "is_local": True, "mulligan_count": 0},
        ],
        "hand": [
            {
                "instance_id": 1,
                "name": "Ancient Tomb",
                "type_line": "Land",
                "card_types": ["Land"],
                "oracle_text": "{oT}: Add {oCoC}. This land deals 2 damage to you.",
            },
            {
                "instance_id": 2,
                "name": "Chrome Mox",
                "type_line": "Artifact",
                "card_types": ["Artifact"],
                "mana_cost": "{0}",
                "oracle_text": "Imprint — When this artifact enters, you may exile a nonartifact, nonland card from your hand.\n{oT}: Add one mana of any of the exiled card's colors.",
            },
            {"instance_id": 3, "name": "The One Ring", "type_line": "Legendary Artifact", "mana_cost": "{4}"},
            {"instance_id": 4, "name": "The One Ring", "type_line": "Legendary Artifact", "mana_cost": "{4}"},
            {
                "instance_id": 5,
                "name": "Karn, the Great Creator",
                "type_line": "Legendary Planeswalker — Karn",
                "mana_cost": "{4}",
            },
            {"instance_id": 6, "name": "Trinisphere", "type_line": "Artifact", "mana_cost": "{3}"},
            {"instance_id": 7, "name": "Mystic Forge", "type_line": "Artifact", "mana_cost": "{4}"},
        ],
    }
    verdict = mulligan_policy.mulligan_verdict(mulligan_policy.situation(state, 0))
    assert verdict is not None and verdict[0] == "mulligan"


def test_control_transforming_dfc_land_back_not_counted_as_mdfc():
    """Transforming DFCs (e.g. Search for Azcanta) must not be counted as playable MDFC lands."""
    card = mulligan_policy.hand_card(
        {
            "instance_id": 10,
            "name": "Search for Azcanta",
            "type_line": "Legendary Enchantment",
            "card_types": ["Enchantment"],
            "mana_cost": "{1}{U}",
            "oracle_text": "At the beginning of your upkeep, surveil 1. Then if you have seven or more cards in your graveyard, you may transform Search for Azcanta.",
            "related_faces": [
                {
                    "name": "Azcanta, the Sunken Ruin",
                    "type_line": "Legendary Land",
                    "mana_cost": "",
                    "oracle_text": "{oT}: Add {oU}.",
                }
            ],
        }
    )
    assert not card.is_land
    assert not card.is_mdfc_land


def test_control_conditional_two_mana_land_not_counted_as_sol_land():
    """Conditional 2-mana lands (Temple of the False God) must keep mana_amount == 1."""
    card = mulligan_policy.hand_card(
        {
            "instance_id": 11,
            "name": "Temple of the False God",
            "type_line": "Land",
            "card_types": ["Land"],
            "oracle_text": "{oT}: Add {oCoC}. Activate only if you control five or more lands.",
        }
    )
    assert card.is_land
    assert card.mana_amount == 1


def test_coach_mulligan_uses_decision_mulligan_call_class():
    """CoachEngine.get_advice routes mulligan decisions to call_class='decision.mulligan' for bounded thinking."""
    captured: list[dict] = []

    class _StubBackend:
        model = "current"

        def complete(self, *args, call_class=None, **kwargs):
            if call_class in ("decision.mulligan", "coach.advice", "coach.question"):
                captured.append({"call_class": call_class})
            return "KEEP"

    engine = CoachEngine(backend=_StubBackend())
    mull_state = {
        **_bug_b36e700b_state(),
        "pending_decision": "Mulligan",
        "decision_context": {"type": "mulligan", "mulligan_count": 0},
    }
    engine.get_advice(mull_state, style="quick")
    assert captured and captured[-1]["call_class"] == "decision.mulligan"

    prio_state = {
        **_bug_b36e700b_state(),
        "pending_decision": "Priority",
        "decision_context": {"type": "priority"},
    }
    engine.get_advice(prio_state, style="quick")
    assert captured[-1]["call_class"] == "coach.advice"
