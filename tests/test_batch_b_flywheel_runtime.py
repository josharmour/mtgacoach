"""Batch B regression & opposite-control tests: live flywheel runtime wiring & Burn 2-land keeps."""

from __future__ import annotations

import pytest

from arenamcp.deck_study import CANONICAL_SWITCH_KEYS, validate_study_chapters
from arenamcp.flywheel_runtime import (
    RuntimeMetaRanges,
    RuntimeValueModel,
    hypergeom_at_least_one,
    reset_runtime_cache,
    set_runtime_artifacts_for_test,
)
from arenamcp.mulligan_policy import describe, mulligan_verdict, situation
from arenamcp.opponent_tricks import opponent_posture


@pytest.fixture(autouse=True)
def _clean_flywheel():
    reset_runtime_cache()
    yield
    reset_runtime_cache()


def _mini_value_model(bias_state: float = 1.2, bias_mull: float = 0.4) -> RuntimeValueModel:
    payload = {
        "schema_version": 1,
        "state_model": {
            "feature_names": ["life_delta", "power_delta"],
            "scaler_mean": [0.0, 0.0],
            "scaler_std": [10.0, 5.0],
            "logistic_weights": [1.0, 1.0],
            "logistic_bias": bias_state,
            "gbdt_base_score": 0.0,
            "gbdt_learning_rate": 0.1,
            "gbdt_trees": [],
            "blend_gbdt_weight": 0.0,
            "cal_a": 1.0,
            "cal_b": 0.0,
        },
        "mulligan_model": {
            "feature_names": ["land_count", "early_creature_count"],
            "scaler_mean": [2.5, 1.0],
            "scaler_std": [1.0, 1.0],
            "logistic_weights": [0.3, 0.8],
            "logistic_bias": bias_mull,
            "gbdt_base_score": 0.0,
            "gbdt_learning_rate": 0.1,
            "gbdt_trees": [],
            "blend_gbdt_weight": 0.0,
            "cal_a": 1.0,
            "cal_b": 0.0,
        },
    }
    return RuntimeValueModel.from_dict(payload)


def _mini_meta_ranges(games: int = 198, p_rem: float = 0.40, p_swp: float = 0.34) -> RuntimeMetaRanges:
    return RuntimeMetaRanges(
        {
            "schema_version": 1,
            "total_games_analyzed": 3230,
            "formats": {
                "Ladder": {
                    "WU": {
                        "games": games,
                        "dominant_archetype": "control",
                        "p_instant_removal_by_open_mana": {"1": 0.13, "2": p_rem, "3": p_rem, "4+": p_rem},
                        "p_counterspell_by_open_mana": {"1": 0.19, "2": 0.30, "3": 0.31, "4+": 0.31},
                        "p_combat_trick_by_open_mana": {"1": 0.02, "2": 0.03, "3": 0.03, "4+": 0.03},
                        "p_sweeper_by_turn": {"<=3": 0.05, "4": p_swp, "5": p_swp, "6+": p_swp},
                    }
                }
            },
        }
    )


def test_hypergeom_and_value_model_mulligan_ev_appear_in_mulligan_describe():
    set_runtime_artifacts_for_test(value_model=_mini_value_model())
    state = {
        "turn": {"turn_number": 1, "active_player": 1, "priority_player": 1},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 20},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "hand": [
            {"name": "Mountain", "type_line": "Basic Land — Mountain"},
            {"name": "Mountain", "type_line": "Basic Land — Mountain"},
            {
                "name": "Hired Claw",
                "type_line": "Creature — Lizard Mercenary",
                "mana_cost": "{R}",
                "power": 1,
                "toughness": 2,
            },
            {
                "name": "Shock",
                "type_line": "Instant",
                "mana_cost": "{R}",
                "oracle_text": "Shock deals 2 damage to any target.",
            },
            {
                "name": "Lightning Strike",
                "type_line": "Instant",
                "mana_cost": "{1}{R}",
                "oracle_text": "Lightning Strike deals 3 damage to any target.",
            },
            {
                "name": "Burst Lightning",
                "type_line": "Instant",
                "mana_cost": "{R}",
                "oracle_text": "Burst Lightning deals 2 damage to any target.",
            },
            {
                "name": "Slickshot Show-Off",
                "type_line": "Creature — Bird Wizard",
                "mana_cost": "{1}{R}",
                "power": 1,
                "toughness": 2,
            },
        ],
    }
    text = "\n".join(describe(state, mulligans=0))
    assert "DRAW ODDS" in text
    assert "FLEET MULLIGAN EV:" in text
    # Hypergeom sanity check: 21 remaining lands in 53 cards over 2 draws = ~64%
    assert 0.60 < hypergeom_at_least_one(53, 21, 2) < 0.68

    # Extreme clamping sanity: huge positive logit clamps to <= 0.90, huge negative >= 0.05.
    vm = _mini_value_model(bias_state=20.0)
    assert vm.predict_state_features({"life_delta": 50.0, "power_delta": 50.0}) == pytest.approx(0.90)
    vm_neg = _mini_value_model(bias_state=-20.0)
    assert vm_neg.predict_state_features({"life_delta": -50.0, "power_delta": -50.0}) == pytest.approx(0.05)


def test_burn_two_land_on_play_proactive_hand_keeps_while_burn_only_defers():
    """Reported Mono-Red Burn bug (#6361/#6389): 2 Mountains + Hired Claw + Slickshot + burn on play keeps."""
    base_state = {
        "turn": {"turn_number": 1, "active_player": 1, "priority_player": 1},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 20},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "hand": [
            {"name": "Mountain", "type_line": "Basic Land — Mountain"},
            {"name": "Mountain", "type_line": "Basic Land — Mountain"},
            {
                "name": "Hired Claw",
                "type_line": "Creature — Lizard Mercenary",
                "mana_cost": "{R}",
                "power": 1,
                "toughness": 2,
            },
            {
                "name": "Slickshot Show-Off",
                "type_line": "Creature — Bird Wizard",
                "mana_cost": "{1}{R}",
                "power": 1,
                "toughness": 2,
            },
            {
                "name": "Shock",
                "type_line": "Instant",
                "mana_cost": "{R}",
                "oracle_text": "Shock deals 2 damage to any target.",
            },
            {
                "name": "Burst Lightning",
                "type_line": "Instant",
                "mana_cost": "{R}",
                "oracle_text": "Burst Lightning deals 2 damage to any target.",
            },
            {
                "name": "Lightning Strike",
                "type_line": "Instant",
                "mana_cost": "{1}{R}",
                "oracle_text": "Lightning Strike deals 3 damage to any target.",
            },
        ],
    }
    verdict = mulligan_verdict(situation(base_state, 0))
    assert verdict is not None and verdict[0] == "keep"

    # Opposite control: 2-land hand with ZERO creatures (5 burn spells only) still defers to LLM.
    burn_only = dict(base_state)
    burn_only["hand"] = [
        {"name": "Mountain", "type_line": "Basic Land — Mountain"},
        {"name": "Mountain", "type_line": "Basic Land — Mountain"},
        *[
            {"name": "Shock", "type_line": "Instant", "mana_cost": "{R}", "oracle_text": "Deals 2 damage."}
            for _ in range(5)
        ],
    ]
    assert mulligan_verdict(situation(burn_only, 0)) is None


def test_meta_ranges_elevates_opponent_posture_and_ignores_tiny_samples():
    set_runtime_artifacts_for_test(meta_ranges=_mini_meta_ranges(games=198, p_rem=0.40, p_swp=0.34))
    state = {
        "format_name": "Ladder",
        "turn": {"turn_number": 4, "active_player": 1, "priority_player": 1},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 20},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "zones": {"opponent_hand_count": 2},
        "battlefield": [
            {
                "name": "Hired Claw",
                "controller_seat_id": 1,
                "type_line": "Creature",
                "power": 1,
                "toughness": 2,
            },
            {
                "name": "Slickshot",
                "controller_seat_id": 1,
                "type_line": "Creature",
                "power": 1,
                "toughness": 2,
            },
            {
                "name": "Island",
                "controller_seat_id": 2,
                "type_line": "Basic Land — Island",
                "is_tapped": False,
            },
            {
                "name": "Island",
                "controller_seat_id": 2,
                "type_line": "Basic Land — Island",
                "is_tapped": False,
            },
            {
                "name": "Plains",
                "controller_seat_id": 2,
                "type_line": "Basic Land — Plains",
                "is_tapped": False,
            },
            {
                "name": "Plains",
                "controller_seat_id": 2,
                "type_line": "Basic Land — Plains",
                "is_tapped": False,
            },
        ],
    }
    posture = opponent_posture(state)
    assert posture.sweeper_risk == "high"
    assert posture.interaction_risk == "high"
    assert "fleet meta (WU, n=198, control)" in posture.evidence_text

    # Opposite control: tiny sample (n=5 < 15) must NOT inject noisy fleet meta note.
    set_runtime_artifacts_for_test(meta_ranges=_mini_meta_ranges(games=5, p_rem=0.90, p_swp=0.90))
    posture_small = opponent_posture(state)
    assert "fleet meta" not in posture_small.evidence_text


def test_validate_study_chapters_accepts_empirical_addendum_and_rejects_unknown_keys():
    catalog = {
        101: {"name": "Hired Claw", "type_line": "Creature", "mana_cost": "{R}", "oracle_text": ""},
        102: {"name": "Shock", "type_line": "Instant", "mana_cost": "{R}", "oracle_text": "Deals 2 damage."},
    }
    base_chapters = {
        "sequencing": {
            "mulligan": "Keep 2 lands with a 1-drop.",
            "mana": "Play red sources.",
            "recovery": "Burn face to close.",
            "sequencing": [
                {"id": "s1", "before": [101], "after": [102], "turn_window": "T1-T2", "why": "Lead threat."}
            ],
        },
        "switches": {
            key: {
                "posture": "race",
                "prioritize": [101],
                "hold_up": [102],
                "trim_or_delay": [],
                "rule": "Keep pressure up.",
            }
            for key in CANONICAL_SWITCH_KEYS
        },
        "empirical_fleet_addendum": {"bullets": ["Fleet baseline: 58% WR (n=100)."]},
    }
    out = validate_study_chapters(base_chapters, catalog)
    assert out["sequencing_rules"] == 1

    # Opposite control: arbitrary unknown key is still rejected.
    bad = dict(base_chapters, bogus_key={"x": 1})
    with pytest.raises(ValueError):
        validate_study_chapters(bad, catalog)


def test_meta_ranges_turn_le3_and_no_limited_leakage():
    """Reviewer P0 #1 & P1 #9: real '<=3' turn bucket works on T1-T3, and Limited never falls back to Ladder."""
    tbl = _mini_meta_ranges(games=198, p_rem=0.40, p_swp=0.34)
    hit_t2 = tbl.lookup("Ladder", {"W", "U"}, open_mana=2, turn=2)
    assert hit_t2 is not None
    assert hit_t2["p_sweeper"] == 0.05
    # Limited format must NOT inherit Constructed Ladder priors.
    assert tbl.lookup("PremierDraft_FDN", {"W", "U"}, open_mana=4, turn=4) is None


def test_mulligan_features_zero_land_and_corrupt_head_validation():
    """Reviewer P1 #10 & P2 #16: 0-land hand has 0 castable plays; corrupt head rejected on load."""
    from arenamcp.flywheel_runtime import RuntimeBinaryHead, extract_mulligan_features_runtime

    zero_land_hand = [{"name": "Hired Claw", "type_line": "Creature", "mana_cost": "{R}"} for _ in range(5)]
    feats = extract_mulligan_features_runtime(zero_land_hand, on_play=True)
    assert feats["land_count"] == 0.0
    assert feats["castable_early_plays"] == 0.0

    with pytest.raises(ValueError):
        RuntimeBinaryHead.from_dict(
            {
                "feature_names": ["a", "b"],
                "scaler_mean": [0.0],
                "scaler_std": [1.0, 1.0],
                "logistic_weights": [0.1, 0.2],
                "logistic_bias": 0.0,
                "gbdt_base_score": 0.0,
                "gbdt_learning_rate": 0.1,
            }
        )
