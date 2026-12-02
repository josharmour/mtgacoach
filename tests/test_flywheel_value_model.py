"""Unit & integration tests for Stage 3A Fleet V(s) Value & Mulligan EV Trainer."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from tools.flywheel.value_model import (
    MULLIGAN_FEATURE_NAMES,
    STATE_FEATURE_NAMES,
    ValueModel,
    _compute_td_lambda_targets,
    brier_score,
    compute_match_delta_v,
    extract_mulligan_features,
    extract_state_features,
    group_kfold_indices,
    predict_value,
    reliability_bins,
    roc_auc_score,
    train_value_model_from_bundles,
)


def _land(iid: int, seat: int, color: str = "Red", tapped: bool = False) -> dict[str, Any]:
    name_map = {"White": "Plains", "Blue": "Island", "Black": "Swamp", "Red": "Mountain", "Green": "Forest"}
    return {
        "instance_id": iid,
        "grp_id": 1000 + iid,
        "name": name_map.get(color, "Mountain"),
        "type_line": f"Basic Land — {name_map.get(color, 'Mountain')}",
        "card_types": ["Land"],
        "subtypes": [name_map.get(color, "Mountain")],
        "color_production": [color],
        "mana_cost": "",
        "oracle_text": f"({{T}}: Add {{{color[0]}}}.)",
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "is_tapped": tapped,
        "counters": {},
    }


def _creature(
    iid: int,
    seat: int,
    power: int,
    toughness: int,
    *,
    mana_cost: str = "{1}{R}",
    keywords: list[str] | None = None,
    oracle_text: str = "",
    counters: dict[str, int] | None = None,
) -> dict[str, Any]:
    return {
        "instance_id": iid,
        "grp_id": 2000 + iid,
        "name": f"Creature_{power}_{toughness}_{iid}",
        "type_line": "Creature — Warrior",
        "card_types": ["Creature"],
        "mana_cost": mana_cost,
        "power": power,
        "toughness": toughness,
        "keywords": keywords or [],
        "oracle_text": oracle_text,
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "is_tapped": False,
        "counters": counters or {},
    }


def _removal(iid: int, seat: int, mana_cost: str = "{1}{R}") -> dict[str, Any]:
    return {
        "instance_id": iid,
        "grp_id": 3000 + iid,
        "name": "Lightning Strike",
        "type_line": "Instant",
        "card_types": ["Instant"],
        "mana_cost": mana_cost,
        "oracle_text": "Lightning Strike deals 3 damage to any target.",
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "counters": {},
    }


def _make_snapshot(
    *,
    turn: int,
    hero_life: int,
    opp_life: int,
    hero_creatures: list[dict[str, Any]],
    opp_creatures: list[dict[str, Any]],
    hero_lands: int,
    opp_lands: int,
    hand: list[dict[str, Any]],
    opp_hand_count: int = 3,
    local_seat: int = 1,
    opp_seat: int = 2,
    active_player: int = 1,
    format_name: str = "Ladder",
    mulligan_count: int = 0,
    commander_casts: dict[str, int] | None = None,
) -> dict[str, Any]:
    bf: list[dict[str, Any]] = []
    for i in range(hero_lands):
        bf.append(_land(10 + i, local_seat, "Red", tapped=(i % 2 == 1)))
    for i in range(opp_lands):
        bf.append(_land(50 + i, opp_seat, "Blue", tapped=False))
    bf.extend(hero_creatures)
    bf.extend(opp_creatures)
    return {
        "version": 1,
        "state": {
            "format_name": format_name,
            "local_seat_id": local_seat,
            "opponent_seat_id": opp_seat,
            "turn": {
                "turn_number": turn,
                "active_player": active_player,
                "priority_player": local_seat,
                "phase": "Phase_Main1" if turn > 0 else "",
                "step": "",
            },
            "players": [
                {
                    "seat_id": local_seat,
                    "life_total": hero_life,
                    "is_local": True,
                    "mulligan_count": mulligan_count,
                },
                {"seat_id": opp_seat, "life_total": opp_life, "is_local": False, "mulligan_count": 0},
            ],
            "battlefield": bf,
            "hand": hand,
            "hand_count": len(hand),
            "graveyard": [],
            "stack": [],
            "exile": [],
            "command": [],
            "commander_casts": commander_casts or {},
            "zones": {
                "opponent_hand_count": opp_hand_count,
                "local_graveyard": 0,
                "opponent_graveyard": 0,
            },
            "decision_context": {"mulligan_count": mulligan_count} if turn == 0 else {},
        },
    }


def _make_synthetic_corpus(n_matches: int = 44) -> list[tuple[str, dict[str, Any]]]:
    """Generate a realistic corpus of wins & losses with strong board/hand signal."""
    rng = np.random.default_rng(1234)
    bundles: list[tuple[str, dict[str, Any]]] = []
    for m in range(n_matches):
        is_win = m % 2 == 0
        mid = f"synthetic-match-{m:04d}"
        on_play = (m % 3) != 0
        active_t0 = 1 if on_play else 2

        # Opening hand: winning games correlate with 3 lands + early creatures; losses with 1 or 6 lands.
        if is_win:
            n_open_lands = int(rng.choice([2, 3, 3, 4]))
            open_hand = [_land(i, 1, "Red") for i in range(n_open_lands)] + [
                _creature(100 + j, 1, 2, 2, mana_cost="{1}{R}") for j in range(7 - n_open_lands)
            ]
        else:
            n_open_lands = int(rng.choice([1, 1, 5, 6]))
            open_hand = [_land(i, 1, "Red") for i in range(n_open_lands)] + [
                _creature(100 + j, 1, 3, 3, mana_cost="{3}{R}") for j in range(7 - n_open_lands)
            ]

        decisions: list[dict[str, Any]] = [
            {
                "turn": 0,
                "pending_decision": {
                    "request_type": "Mulligan",
                    "options": [
                        {"option_id": "keep", "label": "Keep"},
                        {"option_id": "mulligan", "label": "Mulligan"},
                    ],
                },
                "chosen_options": ["keep"],
                "state_snapshot": _make_snapshot(
                    turn=0,
                    hero_life=20,
                    opp_life=20,
                    hero_creatures=[],
                    opp_creatures=[],
                    hero_lands=0,
                    opp_lands=0,
                    hand=open_hand,
                    opp_hand_count=7,
                    active_player=active_t0,
                ),
            }
        ]

        # 4 turns of mid/late game progression
        for t in (2, 4, 6, 8):
            noise = int(rng.integers(-1, 2))
            if is_win:
                hero_life = max(4, 20 - t // 2 + noise)
                opp_life = max(1, 20 - t * 2 + noise)
                hero_c = [
                    _creature(200 + t * 10 + i, 1, 3, 2, keywords=["Flying"]) for i in range(1 + t // 2)
                ]
                opp_c = [_creature(300 + t * 10 + i, 2, 2, 2) for i in range(max(0, t // 4))]
                hand = [_removal(400 + t, 1), _creature(410 + t, 1, 2, 2)]
                opp_hand = max(0, 4 - t // 2)
                hero_lands = min(6, t // 2 + 2)
                opp_lands = min(5, t // 2 + 1)
            else:
                hero_life = max(1, 20 - t * 2 + noise)
                opp_life = max(6, 20 - t // 2 + noise)
                hero_c = [_creature(200 + t * 10 + i, 1, 1, 1) for i in range(max(0, t // 4))]
                opp_c = [_creature(300 + t * 10 + i, 2, 4, 3, keywords=["Flying"]) for i in range(1 + t // 2)]
                hand = [_land(400 + t, 1, "Red")]
                opp_hand = 4
                hero_lands = min(4, t // 2 + 1)
                opp_lands = min(7, t // 2 + 2)

            decisions.append(
                {
                    "turn": t,
                    "pending_decision": {
                        "request_type": "ActionsAvailable",
                        "options": [
                            {"option_id": "cast:1", "label": "Cast"},
                            {"option_id": "pass", "label": "Pass"},
                        ],
                    },
                    "chosen_options": ["cast:1"],
                    "state_snapshot": _make_snapshot(
                        turn=t,
                        hero_life=hero_life,
                        opp_life=opp_life,
                        hero_creatures=hero_c,
                        opp_creatures=opp_c,
                        hero_lands=hero_lands,
                        opp_lands=opp_lands,
                        hand=hand,
                        opp_hand_count=opp_hand,
                        active_player=1,
                    ),
                }
            )

        bundles.append(
            (
                mid,
                {
                    "schema": 1,
                    "match_id": mid,
                    "result": "win" if is_win else "loss",
                    "final_state": {"format_name": "Ladder", "turn_info": {"turn_number": 8}},
                    "packet": {
                        "result": "win" if is_win else "loss",
                        "deck_strategy": "DECK PLAYBOOK v4: Mono-red aggro",
                        "decisions": decisions,
                    },
                    "coach_log": {"lines": []},
                },
            )
        )
    return bundles


def test_feature_extraction_completeness_and_values() -> None:
    snap = _make_snapshot(
        turn=5,
        hero_life=17,
        opp_life=9,
        hero_creatures=[
            _creature(
                201,
                1,
                4,
                3,
                keywords=["Flying"],
                oracle_text="Whenever this creature attacks, draw a card.",
                counters={"P1P1": 2},
            )
        ],
        opp_creatures=[_creature(301, 2, 2, 2)],
        hero_lands=4,
        opp_lands=3,
        hand=[_land(501, 1, "Red"), _creature(502, 1, 2, 1), _removal(503, 1)],
        opp_hand_count=2,
        format_name="Brawl Ladder",
        commander_casts={"99999": 2},
    )
    feats = extract_state_features(snap, play_or_draw="play", archetype="Mono-red aggro")
    assert tuple(feats.keys()) == STATE_FEATURE_NAMES
    assert feats["life_delta"] == 8.0
    assert feats["hero_flier_count"] == 1.0
    assert feats["hero_evasion_power"] == 4.0
    assert feats["hero_engines_count"] == 1.0
    assert feats["hero_counters_total"] == 2.0
    assert feats["hero_commander_tax"] == 4.0
    assert feats["hero_hand_removal"] == 1.0
    assert feats["is_brawl"] == 1.0
    assert feats["arch_aggro"] == 1.0

    mull_snap = _make_snapshot(
        turn=0,
        hero_life=20,
        opp_life=20,
        hero_creatures=[],
        opp_creatures=[],
        hero_lands=0,
        opp_lands=0,
        hand=[
            _land(1, 1, "Red"),
            _land(2, 1, "Red"),
            _land(3, 1, "White"),
            _creature(4, 1, 2, 1, mana_cost="{R}"),
            _creature(5, 1, 2, 2, mana_cost="{1}{W}"),
            _removal(6, 1, mana_cost="{1}{R}"),
            _creature(7, 1, 4, 4, mana_cost="{3}{R}"),
        ],
        mulligan_count=1,
        active_player=1,
    )
    mfeats = extract_mulligan_features(mull_snap, archetype="RW aggro")
    assert tuple(mfeats.keys()) == MULLIGAN_FEATURE_NAMES
    assert mfeats["land_count"] == 3.0
    assert mfeats["land_count_sq"] == 9.0
    assert mfeats["colored_sources"] == 2.0
    assert mfeats["kept_hand_size"] == 6.0
    assert mfeats["castable_early_plays"] >= 2.0


def test_group_kfold_zero_leakage() -> None:
    groups = [f"match_{i // 5}" for i in range(100)]  # 20 matches, 5 decisions each
    splits = group_kfold_indices(groups, n_splits=5, seed=7)
    assert len(splits) == 5
    seen_val: list[int] = []
    for tr_idx, va_idx in splits:
        tr_groups = {groups[i] for i in tr_idx}
        va_groups = {groups[i] for i in va_idx}
        assert tr_groups.isdisjoint(va_groups), "Match leaked between train and validation fold!"
        seen_val.extend(va_idx.tolist())
    assert sorted(seen_val) == list(range(100))


def test_td_lambda_targets_behavior() -> None:
    match_ids = ["m1", "m1", "m1", "m2", "m2"]
    y_term = np.array([1.0, 1.0, 1.0, 0.0, 0.0])
    v_pred = np.array([0.5, 0.6, 0.8, 0.4, 0.2])

    mc = _compute_td_lambda_targets(match_ids, y_term, v_pred, td_lambda=1.0, gamma=1.0)
    np.testing.assert_allclose(mc, y_term)

    td = _compute_td_lambda_targets(match_ids, y_term, v_pred, td_lambda=0.5, gamma=1.0)
    # Last step of each match equals terminal outcome; earlier steps pull toward V(s_{t+1})
    assert td[2] == pytest.approx(1.0)
    assert td[4] == pytest.approx(0.0)
    assert 0.5 < td[1] < 1.0
    assert 0.0 < td[3] < 0.4


def test_train_calibrate_save_load_and_fast_inference(tmp_path: Path) -> None:
    corpus = _make_synthetic_corpus(n_matches=44)
    model, report = train_value_model_from_bundles(
        corpus,
        td_lambda=0.85,
        n_splits=5,
        n_trees=20,
        seed=42,
    )
    st_metrics = report["state_metrics"]
    assert st_metrics["unique_matches"] == 44
    assert st_metrics["oof_roc_auc"] >= 0.85
    assert st_metrics["oof_brier"] < 0.20
    assert len(st_metrics["reliability_bins"]) == 10
    assert 0.0 <= st_metrics["oof_ece"] < 0.25

    assert model.mulligan_head is not None
    assert report["mulligan_metrics"]["oof_roc_auc"] >= 0.70

    # Round-trip JSON artifact persistence
    model_path = tmp_path / "value_model_v1.json"
    model.save(model_path)
    reloaded = ValueModel.load(model_path)

    winning_snap = _make_snapshot(
        turn=6,
        hero_life=18,
        opp_life=5,
        hero_creatures=[_creature(1, 1, 4, 4, keywords=["Flying"]), _creature(2, 1, 3, 3)],
        opp_creatures=[],
        hero_lands=5,
        opp_lands=3,
        hand=[_removal(3, 1), _creature(4, 1, 2, 2)],
        opp_hand_count=1,
    )
    losing_snap = _make_snapshot(
        turn=6,
        hero_life=4,
        opp_life=19,
        hero_creatures=[],
        opp_creatures=[_creature(1, 2, 5, 5, keywords=["Flying"]), _creature(2, 2, 4, 4)],
        hero_lands=3,
        opp_lands=6,
        hand=[_land(3, 1, "Red")],
        opp_hand_count=4,
    )
    v_win = reloaded.predict_value(winning_snap, play_or_draw="play", archetype="Mono-red aggro")
    v_loss = reloaded.predict_value(losing_snap, play_or_draw="draw", archetype="Mono-red aggro")
    assert v_win > v_loss + 0.35
    assert predict_value(
        winning_snap, reloaded, play_or_draw="play", archetype="Mono-red aggro"
    ) == pytest.approx(v_win)

    good_hand = _make_snapshot(
        turn=0,
        hero_life=20,
        opp_life=20,
        hero_creatures=[],
        opp_creatures=[],
        hero_lands=0,
        opp_lands=0,
        hand=[_land(i, 1, "Red") for i in range(3)]
        + [_creature(10 + i, 1, 2, 2, mana_cost="{1}{R}") for i in range(4)],
        active_player=1,
    )
    bad_hand = _make_snapshot(
        turn=0,
        hero_life=20,
        opp_life=20,
        hero_creatures=[],
        opp_creatures=[],
        hero_lands=0,
        opp_lands=0,
        hand=[_land(0, 1, "Red")] + [_creature(10 + i, 1, 4, 4, mana_cost="{4}{R}") for i in range(6)],
        active_player=2,
    )
    assert reloaded.predict_mulligan_ev(good_hand) > reloaded.predict_mulligan_ev(bad_hand)

    # Verify sub-millisecond inference latency (<1.0ms median)
    times_ms = []
    for _ in range(50):
        t0 = time.perf_counter()
        reloaded.predict_value(winning_snap, play_or_draw="play", archetype="Mono-red aggro")
        times_ms.append((time.perf_counter() - t0) * 1000.0)
    times_ms.sort()
    assert times_ms[len(times_ms) // 2] < 1.0

    # Verify compute_match_delta_v pinpoints exact blunder drop
    packet = {
        "result": "loss",
        "deck_strategy": "DECK PLAYBOOK v4: Mono-red aggro",
        "decisions": [
            {
                "turn": 4,
                "pending_decision": {"request_type": "ActionsAvailable", "options": [{"option_id": "a"}]},
                "chosen_options": ["a"],
                "state_snapshot": winning_snap,
            },
            {
                "turn": 5,
                "pending_decision": {
                    "request_type": "DeclareAttackers",
                    "options": [{"option_id": "bad_attack"}],
                },
                "chosen_options": ["bad_attack"],
                "state_snapshot": winning_snap,
            },
            {
                "turn": 6,
                "pending_decision": {"request_type": "ActionsAvailable", "options": [{"option_id": "pass"}]},
                "chosen_options": ["pass"],
                "state_snapshot": losing_snap,
            },
        ],
    }
    dv = compute_match_delta_v(packet, reloaded)
    assert dv["worst_drop"] is not None
    assert dv["worst_drop"]["decision_index"] == 1
    assert dv["worst_drop"]["delta_v"] < -0.25
    assert dv["max_drop_magnitude"] > 0.25


def test_metrics_edge_cases() -> None:
    assert roc_auc_score([0, 0, 1, 1], [0.1, 0.2, 0.8, 0.9]) == pytest.approx(1.0)
    assert roc_auc_score([1, 1, 1], [0.2, 0.5, 0.9]) == pytest.approx(0.5)
    assert brier_score([0, 1], [0.0, 1.0]) == pytest.approx(0.0)
    bins, ece = reliability_bins([0, 0, 1, 1], [0.1, 0.1, 0.9, 0.9], n_bins=5)
    assert len(bins) == 5
    assert ece == pytest.approx(0.1, abs=1e-4)
