"""Stage 3A: Fleet Value Network ``V(s) -> P(Win)`` & Mulligan EV Trainer.

Extracts fixed-length numeric game-state and opening-hand features directly
from MTGA Coach ``state_snapshot`` objects, trains calibrated zero-leakage
(GroupKFold by ``match_id``) regularized Logistic + Shallow GBDT models using
``TD(lambda)`` discounted match outcomes, and exports a standalone JSON
artifact supporting sub-millisecond pure-Python inference with zero heavy ML
dependencies.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from tools.flywheel._common import (
    DEFAULT_BUNDLES_DIR,
    archetype_label,
    bundle_format,
    bundle_match_id,
    bundle_result,
    card_colors,
    card_has_evasion,
    card_is_creature,
    card_is_engine,
    card_is_land,
    card_is_removal,
    card_keywords,
    card_mana_value,
    count_untapped_mana,
    extract_life_totals,
    extract_seats,
    extract_turn_number,
    infer_play_or_draw,
    is_mulligan_away,
    iter_bundle_paths,
    load_bundle,
    parse_mana_cost,
    snapshot_state,
    starting_life_for,
)

MODEL_SCHEMA_VERSION = 1

STATE_FEATURE_NAMES: tuple[str, ...] = (
    "hero_life",
    "opp_life",
    "life_delta",
    "hero_life_ratio",
    "opp_life_ratio",
    "starting_life",
    "turn_number",
    "is_hero_turn",
    "on_play",
    "hero_creature_count",
    "opp_creature_count",
    "creature_count_delta",
    "hero_total_power",
    "opp_total_power",
    "power_delta",
    "hero_total_toughness",
    "opp_total_toughness",
    "hero_flier_count",
    "opp_flier_count",
    "hero_evasion_power",
    "opp_evasion_power",
    "hero_engines_count",
    "opp_engines_count",
    "hero_counters_total",
    "opp_counters_total",
    "hero_nonland_permanents",
    "opp_nonland_permanents",
    "hero_lands",
    "opp_lands",
    "lands_delta",
    "hero_untapped_mana",
    "opp_untapped_mana",
    "hero_commander_tax",
    "opp_commander_tax",
    "hero_hand_size",
    "opp_hand_size",
    "card_advantage_delta",
    "hero_hand_lands",
    "hero_hand_creatures",
    "hero_hand_spells",
    "hero_hand_removal",
    "hero_hand_avg_cmc",
    "hero_graveyard_size",
    "opp_graveyard_size",
    "is_brawl",
    "arch_aggro",
    "arch_midrange",
    "arch_control",
    "arch_combo",
)

MULLIGAN_FEATURE_NAMES: tuple[str, ...] = (
    "mulligan_count",
    "kept_hand_size",
    "on_play",
    "land_count",
    "land_count_sq",
    "colored_sources",
    "creature_count",
    "early_creature_count",
    "cheap_play_count",
    "turn3_play_count",
    "removal_count",
    "ramp_or_dork_count",
    "avg_nonland_cmc",
    "castable_early_plays",
    "is_brawl",
    "arch_aggro",
    "arch_midrange",
    "arch_control",
    "arch_combo",
)


def _sigmoid_scalar(x: float) -> float:
    if x >= 35.0:
        return 1.0 - 1e-15
    if x <= -35.0:
        return 1e-15
    return 1.0 / (1.0 + math.exp(-x))


def _logit_scalar(p: float) -> float:
    p_c = min(1.0 - 1e-6, max(1e-6, float(p)))
    return math.log(p_c / (1.0 - p_c))


def _sigmoid_arr(x: np.ndarray) -> np.ndarray:
    clipped = np.clip(x, -35.0, 35.0)
    return 1.0 / (1.0 + np.exp(-clipped))


def _archetype_flags(archetype: str) -> tuple[float, float, float, float]:
    low = str(archetype or "").lower()
    aggro = 1.0 if any(k in low for k in ("aggro", "burn", "token", "go-wide", "tempo", "sligh")) else 0.0
    midrange = 1.0 if any(k in low for k in ("midrange", "counter", "ramp", "value", "goodstuff")) else 0.0
    control = 1.0 if any(k in low for k in ("control", "sweeper", "shrine", "mill", "draw-go")) else 0.0
    combo = 1.0 if any(k in low for k in ("combo", "landfall", "cascade", "discover", "reanimator")) else 0.0
    return aggro, midrange, control, combo


def _card_counters_sum(card: dict[str, Any]) -> float:
    counters = card.get("counters")
    if not isinstance(counters, dict):
        return 0.0
    total = 0.0
    for val in counters.values():
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            total += float(val)
    return total


def _commander_tax_for_seats(
    state: dict[str, Any], local: int | None, opp: int | None
) -> tuple[float, float]:
    casts_map = state.get("commander_casts")
    if not isinstance(casts_map, dict) or not casts_map:
        return 0.0, 0.0
    owner_by_grp: dict[str, int] = {}
    for zone_key in ("command", "battlefield", "graveyard", "exile"):
        for card in state.get(zone_key) or ():
            if (
                isinstance(card, dict)
                and card.get("grp_id") is not None
                and card.get("owner_seat_id") is not None
            ):
                owner_by_grp[str(card["grp_id"])] = int(card["owner_seat_id"])
    for player in state.get("players") or ():
        if isinstance(player, dict) and player.get("seat_id") is not None:
            for cid in player.get("commander_ids") or ():
                owner_by_grp.setdefault(str(cid), int(player["seat_id"]))
    hero_tax = 0.0
    opp_tax = 0.0
    for gid, raw_casts in casts_map.items():
        if not isinstance(raw_casts, (int, float)) or isinstance(raw_casts, bool):
            continue
        tax = 2.0 * max(0.0, float(raw_casts))
        owner = owner_by_grp.get(str(gid))
        if owner is None or owner == local:
            hero_tax += tax
        elif owner == opp:
            opp_tax += tax
    return hero_tax, opp_tax


def _play_draw_numeric(play_or_draw: str) -> float:
    val = str(play_or_draw or "").lower()
    if val == "play":
        return 1.0
    if val == "draw":
        return 0.0
    return 0.5


def extract_state_features(
    snapshot: dict[str, Any],
    *,
    play_or_draw: str = "unknown",
    archetype: str = "",
) -> dict[str, float]:
    """Extract a fixed-schema numeric feature dict from a ``state_snapshot`` (or raw state)."""
    st = snapshot_state(snapshot)
    local, opp = extract_seats(st)
    hero_life, opp_life = extract_life_totals(st)
    fmt = str(st.get("format_name") or st.get("event_id") or "")
    start_life = float(starting_life_for(fmt))
    turn_num = float(extract_turn_number(st))
    turn_obj = st.get("turn") if isinstance(st.get("turn"), dict) else {}
    active_player = turn_obj.get("active_player")
    is_hero_turn = 1.0 if (local is not None and active_player == local) else 0.0

    # If play_or_draw not passed, infer directly on turn 0/1/2.
    if (
        play_or_draw == "unknown"
        and local is not None
        and isinstance(active_player, int)
        and active_player > 0
    ):
        if int(turn_num) in (0, 1):
            play_or_draw = "play" if active_player == local else "draw"
        elif int(turn_num) == 2:
            play_or_draw = "draw" if active_player == local else "play"

    bf = [c for c in (st.get("battlefield") or []) if isinstance(c, dict)]
    hero_creatures = 0.0
    opp_creatures = 0.0
    hero_power = 0.0
    opp_power = 0.0
    hero_tough = 0.0
    opp_tough = 0.0
    hero_fliers = 0.0
    opp_fliers = 0.0
    hero_evasion_pow = 0.0
    opp_evasion_pow = 0.0
    hero_engines = 0.0
    opp_engines = 0.0
    hero_counters = 0.0
    opp_counters = 0.0
    hero_nonland = 0.0
    opp_nonland = 0.0
    hero_lands = 0.0
    opp_lands = 0.0

    for card in bf:
        ctrl = card.get("controller_seat_id")
        is_hero = (local is None) or (ctrl == local)
        is_opp = (opp is not None and ctrl == opp) or (
            local is not None and ctrl is not None and ctrl != local
        )
        if not is_hero and not is_opp:
            continue

        is_land = card_is_land(card)
        is_crea = card_is_creature(card)
        cnt_sum = _card_counters_sum(card)
        if is_hero:
            hero_counters += cnt_sum
            if is_land:
                hero_lands += 1.0
            else:
                hero_nonland += 1.0
                if card_is_engine(card):
                    hero_engines += 1.0
            if is_crea:
                hero_creatures += 1.0
                p = float(card.get("power") or 0.0)
                t = float(card.get("toughness") or 0.0)
                hero_power += p
                hero_tough += t
                kws = card_keywords(card)
                if "flying" in kws:
                    hero_fliers += 1.0
                if card_has_evasion(card):
                    hero_evasion_pow += max(0.0, p)
        else:
            opp_counters += cnt_sum
            if is_land:
                opp_lands += 1.0
            else:
                opp_nonland += 1.0
                if card_is_engine(card):
                    opp_engines += 1.0
            if is_crea:
                opp_creatures += 1.0
                p = float(card.get("power") or 0.0)
                t = float(card.get("toughness") or 0.0)
                opp_power += p
                opp_tough += t
                kws = card_keywords(card)
                if "flying" in kws:
                    opp_fliers += 1.0
                if card_has_evasion(card):
                    opp_evasion_pow += max(0.0, p)

    hero_untapped, _ = count_untapped_mana(bf, local)
    opp_untapped, _ = count_untapped_mana(bf, opp)
    hero_tax, opp_tax = _commander_tax_for_seats(st, local, opp)

    hand = [c for c in (st.get("hand") or []) if isinstance(c, dict)]
    hero_hand_size = float(st.get("hand_count") if isinstance(st.get("hand_count"), int) else len(hand))
    zones = st.get("zones") if isinstance(st.get("zones"), dict) else {}
    opp_hand_raw = zones.get("opponent_hand_count")
    opp_hand_size = float(opp_hand_raw) if isinstance(opp_hand_raw, int) else 3.0

    hand_lands = 0.0
    hand_creatures = 0.0
    hand_spells = 0.0
    hand_removal = 0.0
    nonland_cmcs: list[float] = []
    for card in hand:
        if card_is_land(card):
            hand_lands += 1.0
        else:
            nonland_cmcs.append(card_mana_value(card))
            if card_is_creature(card):
                hand_creatures += 1.0
            else:
                hand_spells += 1.0
            if card_is_removal(card):
                hand_removal += 1.0
    hand_avg_cmc = (sum(nonland_cmcs) / len(nonland_cmcs)) if nonland_cmcs else 0.0

    local_gy = zones.get("local_graveyard")
    opp_gy = zones.get("opponent_graveyard")
    if isinstance(local_gy, list):
        hero_gy_size = float(len(local_gy))
    elif isinstance(local_gy, int):
        hero_gy_size = float(local_gy)
    else:
        hero_gy_size = float(
            sum(
                1
                for c in (st.get("graveyard") or [])
                if isinstance(c, dict) and (local is None or c.get("owner_seat_id") == local)
            )
        )
    if isinstance(opp_gy, list):
        opp_gy_size = float(len(opp_gy))
    elif isinstance(opp_gy, int):
        opp_gy_size = float(opp_gy)
    else:
        opp_gy_size = float(
            sum(
                1
                for c in (st.get("graveyard") or [])
                if isinstance(c, dict) and opp is not None and c.get("owner_seat_id") == opp
            )
        )

    card_adv_delta = (hero_hand_size + hero_nonland + 0.4 * hero_lands) - (
        opp_hand_size + opp_nonland + 0.4 * opp_lands
    )

    is_brawl = 1.0 if ("brawl" in fmt.lower() or start_life >= 25.0) else 0.0
    arch_aggro, arch_mid, arch_ctrl, arch_combo = _archetype_flags(archetype)

    return {
        "hero_life": hero_life,
        "opp_life": opp_life,
        "life_delta": hero_life - opp_life,
        "hero_life_ratio": hero_life / max(1.0, start_life),
        "opp_life_ratio": opp_life / max(1.0, start_life),
        "starting_life": start_life,
        "turn_number": turn_num,
        "is_hero_turn": is_hero_turn,
        "on_play": _play_draw_numeric(play_or_draw),
        "hero_creature_count": hero_creatures,
        "opp_creature_count": opp_creatures,
        "creature_count_delta": hero_creatures - opp_creatures,
        "hero_total_power": hero_power,
        "opp_total_power": opp_power,
        "power_delta": hero_power - opp_power,
        "hero_total_toughness": hero_tough,
        "opp_total_toughness": opp_tough,
        "hero_flier_count": hero_fliers,
        "opp_flier_count": opp_fliers,
        "hero_evasion_power": hero_evasion_pow,
        "opp_evasion_power": opp_evasion_pow,
        "hero_engines_count": hero_engines,
        "opp_engines_count": opp_engines,
        "hero_counters_total": hero_counters,
        "opp_counters_total": opp_counters,
        "hero_nonland_permanents": hero_nonland,
        "opp_nonland_permanents": opp_nonland,
        "hero_lands": hero_lands,
        "opp_lands": opp_lands,
        "lands_delta": hero_lands - opp_lands,
        "hero_untapped_mana": float(hero_untapped),
        "opp_untapped_mana": float(opp_untapped),
        "hero_commander_tax": hero_tax,
        "opp_commander_tax": opp_tax,
        "hero_hand_size": hero_hand_size,
        "opp_hand_size": opp_hand_size,
        "card_advantage_delta": card_adv_delta,
        "hero_hand_lands": hand_lands,
        "hero_hand_creatures": hand_creatures,
        "hero_hand_spells": hand_spells,
        "hero_hand_removal": hand_removal,
        "hero_hand_avg_cmc": hand_avg_cmc,
        "hero_graveyard_size": hero_gy_size,
        "opp_graveyard_size": opp_gy_size,
        "is_brawl": is_brawl,
        "arch_aggro": arch_aggro,
        "arch_midrange": arch_mid,
        "arch_control": arch_ctrl,
        "arch_combo": arch_combo,
    }


def extract_mulligan_features(
    snapshot: dict[str, Any],
    *,
    play_or_draw: str = "unknown",
    archetype: str = "",
) -> dict[str, float]:
    """Extract opening-hand features for the Mulligan EV model."""
    st = snapshot_state(snapshot)
    local, _ = extract_seats(st)
    fmt = str(st.get("format_name") or st.get("event_id") or "")
    start_life = float(starting_life_for(fmt))
    dc = st.get("decision_context") if isinstance(st.get("decision_context"), dict) else {}
    mull_count = dc.get("mulligan_count", dc.get("mulliganCount"))
    if not isinstance(mull_count, int):
        for p in st.get("players") or ():
            if isinstance(p, dict) and (p.get("seat_id") == local or p.get("is_local") is True):
                if isinstance(p.get("mulligan_count"), int):
                    mull_count = p["mulligan_count"]
                    break
    mull_f = float(max(0, int(mull_count or 0)))

    if play_or_draw == "unknown":
        turn_obj = st.get("turn") if isinstance(st.get("turn"), dict) else {}
        ap = turn_obj.get("active_player")
        if local is not None and isinstance(ap, int) and ap > 0:
            play_or_draw = "play" if ap == local else "draw"

    hand = [c for c in (st.get("hand") or []) if isinstance(c, dict)]
    kept_hand_size = float(max(1, min(len(hand) or 7, 7 - int(mull_f))))

    land_count = 0.0
    land_colors: set[str] = set()
    creature_count = 0.0
    early_creature = 0.0
    cheap_play = 0.0
    turn3_play = 0.0
    removal_count = 0.0
    ramp_count = 0.0
    nonland_cmcs: list[float] = []
    nonlands: list[dict[str, Any]] = []

    for card in hand:
        if card_is_land(card):
            land_count += 1.0
            land_colors.update(card_colors(card))
        else:
            nonlands.append(card)
            cmc = card_mana_value(card)
            nonland_cmcs.append(cmc)
            is_crea = card_is_creature(card)
            if is_crea:
                creature_count += 1.0
                if cmc <= 2.0:
                    early_creature += 1.0
            if cmc <= 2.0:
                cheap_play += 1.0
            if cmc <= 3.0:
                turn3_play += 1.0
            if card_is_removal(card):
                removal_count += 1.0
            oracle = str(card.get("oracle_text") or "").lower()
            if cmc <= 2.0 and (
                "add {" in oracle or "search your library for a" in oracle and "land" in oracle
            ):
                ramp_count += 1.0

    castable_early = 0.0
    for card in nonlands:
        cmc, req_colors, _ = parse_mana_cost(card.get("mana_cost"))
        eff_cmc = card_mana_value(card) if cmc == 0.0 else cmc
        if (
            eff_cmc <= max(2.0, min(3.0, land_count))
            and req_colors.issubset(land_colors)
            and land_count >= 1.0
        ):
            castable_early += 1.0

    avg_cmc = (sum(nonland_cmcs) / len(nonland_cmcs)) if nonland_cmcs else 0.0
    is_brawl = 1.0 if ("brawl" in fmt.lower() or start_life >= 25.0) else 0.0
    arch_aggro, arch_mid, arch_ctrl, arch_combo = _archetype_flags(archetype)

    return {
        "mulligan_count": mull_f,
        "kept_hand_size": kept_hand_size,
        "on_play": _play_draw_numeric(play_or_draw),
        "land_count": land_count,
        "land_count_sq": land_count * land_count,
        "colored_sources": float(len(land_colors)),
        "creature_count": creature_count,
        "early_creature_count": early_creature,
        "cheap_play_count": cheap_play,
        "turn3_play_count": turn3_play,
        "removal_count": removal_count,
        "ramp_or_dork_count": ramp_count,
        "avg_nonland_cmc": avg_cmc,
        "castable_early_plays": castable_early,
        "is_brawl": is_brawl,
        "arch_aggro": arch_aggro,
        "arch_midrange": arch_mid,
        "arch_control": arch_ctrl,
        "arch_combo": arch_combo,
    }


def _vectorize(feat_dict: dict[str, float], names: tuple[str, ...]) -> list[float]:
    return [float(feat_dict.get(name, 0.0)) for name in names]


# ---------------------------------------------------------------------------
# Zero-leakage GroupKFold + Calibration Metrics
# ---------------------------------------------------------------------------


def group_kfold_indices(
    groups: list[str],
    *,
    n_splits: int = 5,
    seed: int = 42,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Deterministic GroupKFold splitting distinct groups across folds with zero leakage."""
    group_to_rows: dict[str, list[int]] = collections.defaultdict(list)
    for idx, grp in enumerate(groups):
        group_to_rows[str(grp)].append(idx)
    unique_groups = sorted(group_to_rows.keys())
    if len(unique_groups) < 2:
        all_idx = np.arange(len(groups), dtype=int)
        return [(all_idx, all_idx)]

    k = max(2, min(int(n_splits), len(unique_groups)))
    rng = np.random.default_rng(seed)
    perm = list(rng.permutation(len(unique_groups)))
    shuffled_groups = [unique_groups[i] for i in perm]
    # Balance fold sizes by greedy assignment of largest groups first.
    shuffled_groups.sort(key=lambda g: -len(group_to_rows[g]))
    fold_groups: list[list[str]] = [[] for _ in range(k)]
    fold_sizes = [0] * k
    for grp in shuffled_groups:
        target = min(range(k), key=lambda f: fold_sizes[f])
        fold_groups[target].append(grp)
        fold_sizes[target] += len(group_to_rows[grp])

    splits: list[tuple[np.ndarray, np.ndarray]] = []
    for val_fold in range(k):
        val_set = set(fold_groups[val_fold])
        val_idx = np.array(
            [i for grp in fold_groups[val_fold] for i in group_to_rows[grp]],
            dtype=int,
        )
        train_idx = np.array(
            [i for grp in unique_groups if grp not in val_set for i in group_to_rows[grp]],
            dtype=int,
        )
        if len(train_idx) > 0 and len(val_idx) > 0:
            splits.append((train_idx, val_idx))
    return splits


def roc_auc_score(y_true: np.ndarray | list[float], y_prob: np.ndarray | list[float]) -> float:
    """Exact rank-based ROC-AUC (handles ties cleanly; returns 0.5 for single-class inputs)."""
    yt = np.asarray(y_true, dtype=float)
    yp = np.asarray(y_prob, dtype=float)
    pos = yt >= 0.5
    n_pos = int(np.sum(pos))
    n_neg = int(len(yt) - n_pos)
    if n_pos == 0 or n_neg == 0:
        return 0.5
    order = np.argsort(yp, kind="mergesort")
    sorted_scores = yp[order]
    ranks = np.empty(len(yp), dtype=float)
    i = 0
    while i < len(sorted_scores):
        j = i + 1
        while j < len(sorted_scores) and sorted_scores[j] == sorted_scores[i]:
            j += 1
        avg_rank = 0.5 * (i + j - 1) + 1.0
        ranks[order[i:j]] = avg_rank
        i = j
    sum_pos_ranks = float(np.sum(ranks[pos]))
    auc = (sum_pos_ranks - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)
    return float(min(1.0, max(0.0, auc)))


def brier_score(y_true: np.ndarray | list[float], y_prob: np.ndarray | list[float]) -> float:
    yt = np.asarray(y_true, dtype=float)
    yp = np.asarray(y_prob, dtype=float)
    if len(yt) == 0:
        return 0.25
    return float(np.mean((yp - yt) ** 2))


def binary_log_loss(y_true: np.ndarray | list[float], y_prob: np.ndarray | list[float]) -> float:
    yt = np.asarray(y_true, dtype=float)
    yp = np.clip(np.asarray(y_prob, dtype=float), 1e-6, 1.0 - 1e-6)
    if len(yt) == 0:
        return math.log(2.0)
    return float(-np.mean(yt * np.log(yp) + (1.0 - yt) * np.log(1.0 - yp)))


def reliability_bins(
    y_true: np.ndarray | list[float],
    y_prob: np.ndarray | list[float],
    *,
    n_bins: int = 10,
) -> tuple[list[dict[str, Any]], float]:
    """Compute calibration reliability diagram bins and Expected Calibration Error (ECE)."""
    yt = np.asarray(y_true, dtype=float)
    yp = np.clip(np.asarray(y_prob, dtype=float), 0.0, 1.0)
    n = len(yt)
    if n == 0:
        return [], 0.0
    bins: list[dict[str, Any]] = []
    ece = 0.0
    for b in range(n_bins):
        lo = b / n_bins
        hi = (b + 1) / n_bins
        mask = (yp >= lo) & (yp <= hi if b == n_bins - 1 else yp < hi)
        cnt = int(np.sum(mask))
        if cnt == 0:
            bins.append(
                {
                    "bin_low": round(lo, 3),
                    "bin_high": round(hi, 3),
                    "count": 0,
                    "mean_pred": None,
                    "empirical_win_rate": None,
                    "gap": None,
                }
            )
            continue
        mean_pred = float(np.mean(yp[mask]))
        emp_wr = float(np.mean(yt[mask]))
        gap = abs(mean_pred - emp_wr)
        ece += (cnt / n) * gap
        bins.append(
            {
                "bin_low": round(lo, 3),
                "bin_high": round(hi, 3),
                "count": cnt,
                "mean_pred": round(mean_pred, 4),
                "empirical_win_rate": round(emp_wr, 4),
                "gap": round(gap, 4),
            }
        )
    return bins, round(float(ece), 5)


# ---------------------------------------------------------------------------
# Pure NumPy Regularized Logistic + Shallow Second-Order GBDT
# ---------------------------------------------------------------------------


def _fit_logistic_irls(
    X: np.ndarray,
    y: np.ndarray,
    *,
    l2: float = 5.0,
    max_iter: int = 25,
) -> tuple[np.ndarray, float]:
    """Fit L2-regularized logistic regression via damped Newton/IRLS (supports soft y in [0, 1])."""
    n, d = X.shape
    if n == 0:
        return np.zeros(d, dtype=float), 0.0
    # Augment X with bias column (unregularized).
    Xa = np.hstack([X, np.ones((n, 1), dtype=float)])
    w = np.zeros(d + 1, dtype=float)
    mean_y = float(np.clip(np.mean(y), 1e-4, 1.0 - 1e-4))
    w[-1] = _logit_scalar(mean_y)

    reg = np.eye(d + 1, dtype=float) * float(l2)
    reg[-1, -1] = 1e-6  # tiny ridge on intercept for numerical stability

    for _ in range(max_iter):
        logits = Xa @ w
        p = _sigmoid_arr(logits)
        weights = np.clip(p * (1.0 - p), 1e-5, 0.25)
        grad = Xa.T @ (p - y) + reg @ w
        hess = (Xa.T * weights) @ Xa + reg
        try:
            step = np.linalg.solve(hess, grad)
        except np.linalg.LinAlgError:
            step = np.linalg.lstsq(hess, grad, rcond=None)[0]
        w -= step
        if float(np.max(np.abs(step))) < 1e-6:
            break
    return w[:-1], float(w[-1])


def _fit_tree_node(
    X: np.ndarray,
    g: np.ndarray,
    h: np.ndarray,
    indices: np.ndarray,
    *,
    depth: int,
    max_depth: int,
    reg_lambda: float,
    min_child_weight: float,
    min_gain: float,
    n_thresholds: int = 12,
) -> dict[str, Any]:
    sum_g = float(np.sum(g[indices]))
    sum_h = float(np.sum(h[indices]))
    leaf_val = -sum_g / (sum_h + reg_lambda)
    if depth >= max_depth or len(indices) < 8 or sum_h < 2.0 * min_child_weight:
        return {"leaf": round(float(leaf_val), 6)}

    parent_score = (sum_g * sum_g) / (sum_h + reg_lambda)
    best_gain = min_gain
    best_feat = -1
    best_thresh = 0.0
    best_left: np.ndarray | None = None
    best_right: np.ndarray | None = None

    X_sub = X[indices]
    g_sub = g[indices]
    h_sub = h[indices]
    n_feats = X.shape[1]

    for f_idx in range(n_feats):
        col = X_sub[:, f_idx]
        c_min = float(np.min(col))
        c_max = float(np.max(col))
        if c_max - c_min < 1e-9:
            continue
        quantiles = np.linspace(0.1, 0.9, n_thresholds)
        thresholds = np.unique(np.quantile(col, quantiles))
        for thr in thresholds:
            left_mask = col <= thr
            hl = float(np.sum(h_sub[left_mask]))
            hr = sum_h - hl
            if hl < min_child_weight or hr < min_child_weight:
                continue
            gl = float(np.sum(g_sub[left_mask]))
            gr = sum_g - gl
            gain = 0.5 * ((gl * gl) / (hl + reg_lambda) + (gr * gr) / (hr + reg_lambda) - parent_score)
            if gain > best_gain:
                best_gain = gain
                best_feat = f_idx
                best_thresh = float(thr)
                best_left = indices[left_mask]
                best_right = indices[~left_mask]

    if best_feat < 0 or best_left is None or best_right is None:
        return {"leaf": round(float(leaf_val), 6)}

    return {
        "f": int(best_feat),
        "t": round(best_thresh, 6),
        "l": _fit_tree_node(
            X,
            g,
            h,
            best_left,
            depth=depth + 1,
            max_depth=max_depth,
            reg_lambda=reg_lambda,
            min_child_weight=min_child_weight,
            min_gain=min_gain,
            n_thresholds=n_thresholds,
        ),
        "r": _fit_tree_node(
            X,
            g,
            h,
            best_right,
            depth=depth + 1,
            max_depth=max_depth,
            reg_lambda=reg_lambda,
            min_child_weight=min_child_weight,
            min_gain=min_gain,
            n_thresholds=n_thresholds,
        ),
    }


def _eval_tree_scalar(node: dict[str, Any], row: list[float]) -> float:
    cur = node
    while "leaf" not in cur:
        cur = cur["l"] if row[cur["f"]] <= cur["t"] else cur["r"]
    return float(cur["leaf"])


def _eval_tree_batch(node: dict[str, Any], X: np.ndarray) -> np.ndarray:
    if "leaf" in node:
        return np.full(X.shape[0], float(node["leaf"]), dtype=float)
    mask = X[:, node["f"]] <= node["t"]
    out = np.empty(X.shape[0], dtype=float)
    if np.any(mask):
        out[mask] = _eval_tree_batch(node["l"], X[mask])
    if np.any(~mask):
        out[~mask] = _eval_tree_batch(node["r"], X[~mask])
    return out


def _fit_gbdt_classifier(
    X: np.ndarray,
    y: np.ndarray,
    *,
    n_trees: int = 32,
    learning_rate: float = 0.08,
    max_depth: int = 2,
    reg_lambda: float = 8.0,
    min_child_weight: float = 4.0,
    min_gain: float = 0.05,
    subsample: float = 0.85,
    seed: int = 42,
) -> tuple[float, list[dict[str, Any]]]:
    """Fit a compact, regularized second-order GBDT for log-odds classification."""
    n = X.shape[0]
    if n == 0:
        return 0.0, []
    base = _logit_scalar(float(np.mean(y)))
    logits = np.full(n, base, dtype=float)
    trees: list[dict[str, Any]] = []
    rng = np.random.default_rng(seed)

    for _ in range(n_trees):
        p = _sigmoid_arr(logits)
        g = p - y
        h = np.clip(p * (1.0 - p), 1e-4, 0.25)
        if subsample < 1.0 and n >= 20:
            sub_n = max(12, int(n * subsample))
            idx = rng.choice(n, size=sub_n, replace=False)
        else:
            idx = np.arange(n, dtype=int)
        tree = _fit_tree_node(
            X,
            g,
            h,
            idx,
            depth=0,
            max_depth=max_depth,
            reg_lambda=reg_lambda,
            min_child_weight=min_child_weight,
            min_gain=min_gain,
        )
        if "leaf" in tree and abs(tree["leaf"]) < 1e-5:
            break
        trees.append(tree)
        logits += learning_rate * _eval_tree_batch(tree, X)
    return float(base), trees


def _fit_platt_calibration(logits: np.ndarray, y_true: np.ndarray) -> tuple[float, float]:
    """Fit monotone Platt scaling ``sigmoid(a * logit + b)`` on out-of-fold logits."""
    if len(logits) < 10 or float(np.std(logits)) < 1e-6:
        return 1.0, 0.0
    pos = float(np.sum(y_true >= 0.5))
    if pos == 0.0 or pos == float(len(y_true)):
        return 1.0, 0.0
    X_cal = logits.reshape(-1, 1)
    w, b = _fit_logistic_irls(X_cal, y_true, l2=1.0, max_iter=20)
    a = float(w[0])
    if not math.isfinite(a) or a <= 0.05:
        return 1.0, 0.0
    return round(min(4.0, a), 6), round(float(b), 6)


# ---------------------------------------------------------------------------
# Sub-model + Top-level ValueModel Artifact
# ---------------------------------------------------------------------------


@dataclass
class BinaryHead:
    """Blended L2-Logistic + Shallow GBDT head with pure-Python <1ms inference."""

    feature_names: tuple[str, ...]
    scaler_mean: list[float]
    scaler_std: list[float]
    logistic_weights: list[float]
    logistic_bias: float
    gbdt_base_score: float
    gbdt_learning_rate: float
    gbdt_trees: list[dict[str, Any]]
    blend_gbdt_weight: float = 0.55
    cal_a: float = 1.0
    cal_b: float = 0.0
    metrics: dict[str, Any] = field(default_factory=dict)

    def predict_logit_vector(self, raw_vec: list[float]) -> float:
        """Pure-Python sub-millisecond logit prediction for one feature vector."""
        log_z = self.logistic_bias
        for val, mu, sd, w in zip(
            raw_vec, self.scaler_mean, self.scaler_std, self.logistic_weights, strict=True
        ):
            log_z += ((val - mu) / sd) * w

        gbdt_z = self.gbdt_base_score
        lr = self.gbdt_learning_rate
        for tree in self.gbdt_trees:
            gbdt_z += lr * _eval_tree_scalar(tree, raw_vec)

        w_g = self.blend_gbdt_weight if self.gbdt_trees else 0.0
        return (1.0 - w_g) * log_z + w_g * gbdt_z

    def predict_proba_vector(self, raw_vec: list[float]) -> float:
        z = self.predict_logit_vector(raw_vec)
        return _sigmoid_scalar(self.cal_a * z + self.cal_b)

    def predict_proba_matrix(self, X: np.ndarray) -> np.ndarray:
        Xs = (X - np.asarray(self.scaler_mean, dtype=float)) / np.asarray(self.scaler_std, dtype=float)
        log_z = Xs @ np.asarray(self.logistic_weights, dtype=float) + self.logistic_bias
        gbdt_z = np.full(X.shape[0], self.gbdt_base_score, dtype=float)
        for tree in self.gbdt_trees:
            gbdt_z += self.gbdt_learning_rate * _eval_tree_batch(tree, X)
        w_g = self.blend_gbdt_weight if self.gbdt_trees else 0.0
        blended = (1.0 - w_g) * log_z + w_g * gbdt_z
        return _sigmoid_arr(self.cal_a * blended + self.cal_b)

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_names": list(self.feature_names),
            "scaler_mean": [round(float(x), 6) for x in self.scaler_mean],
            "scaler_std": [round(float(x), 6) for x in self.scaler_std],
            "logistic_weights": [round(float(x), 6) for x in self.logistic_weights],
            "logistic_bias": round(float(self.logistic_bias), 6),
            "gbdt_base_score": round(float(self.gbdt_base_score), 6),
            "gbdt_learning_rate": round(float(self.gbdt_learning_rate), 6),
            "gbdt_trees": self.gbdt_trees,
            "blend_gbdt_weight": round(float(self.blend_gbdt_weight), 4),
            "cal_a": round(float(self.cal_a), 6),
            "cal_b": round(float(self.cal_b), 6),
            "metrics": self.metrics,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BinaryHead:
        return cls(
            feature_names=tuple(data["feature_names"]),
            scaler_mean=[float(x) for x in data["scaler_mean"]],
            scaler_std=[float(x) for x in data["scaler_std"]],
            logistic_weights=[float(x) for x in data["logistic_weights"]],
            logistic_bias=float(data["logistic_bias"]),
            gbdt_base_score=float(data["gbdt_base_score"]),
            gbdt_learning_rate=float(data["gbdt_learning_rate"]),
            gbdt_trees=list(data.get("gbdt_trees") or []),
            blend_gbdt_weight=float(data.get("blend_gbdt_weight", 0.55)),
            cal_a=float(data.get("cal_a", 1.0)),
            cal_b=float(data.get("cal_b", 0.0)),
            metrics=dict(data.get("metrics") or {}),
        )


def _fit_head_raw(
    X: np.ndarray,
    y: np.ndarray,
    feature_names: tuple[str, ...],
    *,
    l2: float = 5.0,
    n_trees: int = 28,
    learning_rate: float = 0.08,
    max_depth: int = 2,
    reg_lambda: float = 8.0,
    blend_gbdt_weight: float = 0.55,
    seed: int = 42,
) -> BinaryHead:
    mu = np.mean(X, axis=0) if len(X) else np.zeros(len(feature_names), dtype=float)
    sd = np.std(X, axis=0) if len(X) else np.ones(len(feature_names), dtype=float)
    sd = np.where(sd < 1e-6, 1.0, sd)
    Xs = (X - mu) / sd
    w_log, b_log = _fit_logistic_irls(Xs, y, l2=l2)
    base_g, trees = _fit_gbdt_classifier(
        X,
        y,
        n_trees=n_trees,
        learning_rate=learning_rate,
        max_depth=max_depth,
        reg_lambda=reg_lambda,
        seed=seed,
    )
    return BinaryHead(
        feature_names=feature_names,
        scaler_mean=mu.tolist(),
        scaler_std=sd.tolist(),
        logistic_weights=w_log.tolist(),
        logistic_bias=b_log,
        gbdt_base_score=base_g,
        gbdt_learning_rate=learning_rate,
        gbdt_trees=trees,
        blend_gbdt_weight=blend_gbdt_weight,
    )


def _compute_td_lambda_targets(
    match_ids: list[str],
    y_terminal: np.ndarray,
    v_pred: np.ndarray,
    *,
    td_lambda: float = 0.85,
    gamma: float = 0.98,
) -> np.ndarray:
    """Compute forward-view TD(lambda) return targets per match sequence."""
    lam = min(1.0, max(0.0, float(td_lambda)))
    gam = min(1.0, max(0.5, float(gamma)))
    by_match: dict[str, list[int]] = collections.defaultdict(list)
    for idx, mid in enumerate(match_ids):
        by_match[mid].append(idx)

    targets = np.array(y_terminal, dtype=float)
    for idxs in by_match.values():
        if not idxs:
            continue
        z = float(y_terminal[idxs[-1]])
        # Backward recursion: G_{T-1} = z; G_t = 0.5 + gamma * ((1-lam)*V(s_{t+1}) + lam*G_{t+1} - 0.5)
        g_next = z
        targets[idxs[-1]] = z
        for pos in range(len(idxs) - 2, -1, -1):
            next_v = float(v_pred[idxs[pos + 1]])
            blended = (1.0 - lam) * next_v + lam * g_next
            g_cur = 0.5 + gam * (blended - 0.5)
            targets[idxs[pos]] = min(1.0, max(0.0, g_cur))
            g_next = targets[idxs[pos]]
    return targets


@dataclass
class ValueModel:
    """Standalone Stage 3A Value Network ``V(s)`` + Mulligan EV ``V_mull`` artifact."""

    state_head: BinaryHead
    mulligan_head: BinaryHead | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def predict_value(
        self,
        snapshot: dict[str, Any],
        *,
        play_or_draw: str = "unknown",
        archetype: str = "",
    ) -> float:
        feats = extract_state_features(snapshot, play_or_draw=play_or_draw, archetype=archetype)
        vec = _vectorize(feats, self.state_head.feature_names)
        return self.state_head.predict_proba_vector(vec)

    def predict_mulligan_ev(
        self,
        snapshot: dict[str, Any],
        *,
        play_or_draw: str = "unknown",
        archetype: str = "",
    ) -> float:
        if self.mulligan_head is None:
            return self.predict_value(snapshot, play_or_draw=play_or_draw, archetype=archetype)
        feats = extract_mulligan_features(snapshot, play_or_draw=play_or_draw, archetype=archetype)
        vec = _vectorize(feats, self.mulligan_head.feature_names)
        return self.mulligan_head.predict_proba_vector(vec)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": MODEL_SCHEMA_VERSION,
            "state_model": self.state_head.to_dict(),
            "mulligan_model": self.mulligan_head.to_dict() if self.mulligan_head is not None else None,
            "metadata": self.metadata,
        }

    def save(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ValueModel:
        state_head = BinaryHead.from_dict(data["state_model"])
        mull_raw = data.get("mulligan_model")
        mull_head = BinaryHead.from_dict(mull_raw) if isinstance(mull_raw, dict) else None
        return cls(
            state_head=state_head,
            mulligan_head=mull_head,
            metadata=dict(data.get("metadata") or {}),
        )

    @classmethod
    def load(cls, path: str | Path) -> ValueModel:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(payload)


def predict_value(
    snapshot: dict[str, Any],
    model: ValueModel | str | Path,
    *,
    play_or_draw: str = "unknown",
    archetype: str = "",
) -> float:
    """Convenience wrapper predicting ``V(s) in [0, 1]`` from a loaded or path-referenced model."""
    vm = model if isinstance(model, ValueModel) else ValueModel.load(model)
    return vm.predict_value(snapshot, play_or_draw=play_or_draw, archetype=archetype)


def compute_match_delta_v(
    packet: dict[str, Any],
    model: ValueModel,
    *,
    archetype: str = "",
) -> dict[str, Any]:
    """Score every decision in *packet* and pinpoint the turn with the worst ``Delta V`` drop."""
    decisions = (packet.get("decisions") or []) if isinstance(packet, dict) else []
    play_draw = infer_play_or_draw(decisions)
    if not archetype and isinstance(packet, dict):
        strat = str(packet.get("deck_strategy") or "")
        if strat:
            archetype = strat.splitlines()[0]

    scored: list[dict[str, Any]] = []
    for idx, dec in enumerate(decisions):
        if not isinstance(dec, dict):
            continue
        snap = dec.get("state_snapshot")
        if not isinstance(snap, dict) or not isinstance(snap.get("state"), dict):
            continue
        v_cur = model.predict_value(snap, play_or_draw=play_draw, archetype=archetype)
        pending = dec.get("pending_decision") or {}
        scored.append(
            {
                "decision_index": idx,
                "turn": extract_turn_number(snap["state"]),
                "request_type": str(pending.get("request_type") or "unknown"),
                "chosen_options": list(dec.get("chosen_options") or []),
                "v_before": round(v_cur, 5),
                "v_after": None,
                "delta_v": 0.0,
            }
        )

    worst_entry: dict[str, Any] | None = None
    deltas: list[float] = []
    for i in range(len(scored)):
        if i + 1 < len(scored):
            v_next = scored[i + 1]["v_before"]
            dv = round(v_next - scored[i]["v_before"], 5)
            scored[i]["v_after"] = v_next
            scored[i]["delta_v"] = dv
            deltas.append(dv)
            if worst_entry is None or dv < worst_entry["delta_v"]:
                worst_entry = scored[i]
        else:
            # Terminal decision: compare against final result if known.
            res = str((packet or {}).get("result") or "").lower()
            if res in ("win", "loss"):
                v_term = 1.0 if res == "win" else 0.0
                dv = round(v_term - scored[i]["v_before"], 5)
                scored[i]["v_after"] = v_term
                scored[i]["delta_v"] = dv
                deltas.append(dv)
                if worst_entry is None or dv < worst_entry["delta_v"]:
                    worst_entry = scored[i]

    return {
        "play_or_draw": play_draw,
        "num_decisions": len(scored),
        "initial_v": scored[0]["v_before"] if scored else None,
        "final_v": scored[-1]["v_before"] if scored else None,
        "mean_delta_v": round(sum(deltas) / len(deltas), 5) if deltas else 0.0,
        "mean_abs_delta_v": round(sum(abs(d) for d in deltas) / len(deltas), 5) if deltas else 0.0,
        "worst_drop": worst_entry,
        "max_drop_magnitude": round(max(0.0, -worst_entry["delta_v"]), 5) if worst_entry else 0.0,
        "trajectory": scored,
    }


# ---------------------------------------------------------------------------
# Dataset extraction & Training Pipeline
# ---------------------------------------------------------------------------


def extract_training_samples_from_bundles(
    bundles: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Convert ``(match_id, bundle)`` pairs into aligned state and mulligan training arrays."""
    state_rows: list[list[float]] = []
    state_y: list[float] = []
    state_groups: list[str] = []
    state_turns: list[int] = []

    mull_rows: list[list[float]] = []
    mull_y: list[float] = []
    mull_groups: list[str] = []

    skipped_undecided = 0
    used_matches: set[str] = set()

    for match_id, bundle in bundles:
        result = bundle_result(bundle)
        if result not in ("win", "loss"):
            skipped_undecided += 1
            continue
        target = 1.0 if result == "win" else 0.0
        decisions = (bundle.get("packet") or {}).get("decisions") or []
        if not decisions:
            continue
        play_draw = infer_play_or_draw(decisions)
        arch = archetype_label(bundle)
        used_matches.add(match_id)

        for dec in decisions:
            if not isinstance(dec, dict):
                continue
            snap = dec.get("state_snapshot")
            if not isinstance(snap, dict) or not isinstance(snap.get("state"), dict):
                continue
            pending = dec.get("pending_decision") or {}
            req_type = str(pending.get("request_type") or "")
            turn = extract_turn_number(snap["state"])

            if req_type == "Mulligan":
                chosen = dec.get("chosen_options") or []
                # Train mulligan EV on kept hands (note Arena encodes keeps as 'mull:keep').
                if not is_mulligan_away(chosen):
                    mf = extract_mulligan_features(snap, play_or_draw=play_draw, archetype=arch)
                    mull_rows.append(_vectorize(mf, MULLIGAN_FEATURE_NAMES))
                    mull_y.append(target)
                    mull_groups.append(match_id)

            sf = extract_state_features(snap, play_or_draw=play_draw, archetype=arch)
            state_rows.append(_vectorize(sf, STATE_FEATURE_NAMES))
            state_y.append(target)
            state_groups.append(match_id)
            state_turns.append(turn)

    return {
        "X_state": np.asarray(state_rows, dtype=float)
        if state_rows
        else np.zeros((0, len(STATE_FEATURE_NAMES)), dtype=float),
        "y_state": np.asarray(state_y, dtype=float),
        "groups_state": state_groups,
        "turns_state": state_turns,
        "X_mull": np.asarray(mull_rows, dtype=float)
        if mull_rows
        else np.zeros((0, len(MULLIGAN_FEATURE_NAMES)), dtype=float),
        "y_mull": np.asarray(mull_y, dtype=float),
        "groups_mull": mull_groups,
        "matches_used": len(used_matches),
        "skipped_undecided": skipped_undecided,
    }


def _train_and_evaluate_head(
    X: np.ndarray,
    y_terminal: np.ndarray,
    groups: list[str],
    feature_names: tuple[str, ...],
    *,
    td_lambda: float = 0.85,
    gamma: float = 0.98,
    use_td: bool = True,
    n_splits: int = 5,
    n_trees: int = 28,
    max_depth: int = 2,
    l2: float = 5.0,
    seed: int = 42,
) -> tuple[BinaryHead, dict[str, Any]]:
    """Train a head with strict zero-leakage GroupKFold OOF evaluation & Platt calibration."""
    n = len(y_terminal)
    if n == 0:
        raise ValueError("Cannot train value head with zero samples")

    splits = group_kfold_indices(groups, n_splits=n_splits, seed=seed)
    oof_raw_logits = np.zeros(n, dtype=float)
    oof_covered = np.zeros(n, dtype=bool)
    fold_aucs: list[float] = []
    fold_briers: list[float] = []

    for fold_i, (tr_idx, va_idx) in enumerate(splits):
        # Verify zero group leakage across every fold.
        tr_groups = [groups[i] for i in tr_idx]
        va_groups = {groups[i] for i in va_idx}
        if set(tr_groups) & va_groups and len(set(groups)) >= 2:
            raise RuntimeError("GroupKFold leakage detected between train and validation folds")

        X_tr, y_tr = X[tr_idx], y_terminal[tr_idx]
        X_va, y_va = X[va_idx], y_terminal[va_idx]

        # Pass 0 (MC) inside training fold only
        head_0 = _fit_head_raw(
            X_tr,
            y_tr,
            feature_names,
            l2=l2,
            n_trees=n_trees,
            max_depth=max_depth,
            seed=seed + fold_i,
        )
        if use_td and td_lambda < 1.0:
            v_tr = head_0.predict_proba_matrix(X_tr)
            y_td = _compute_td_lambda_targets(tr_groups, y_tr, v_tr, td_lambda=td_lambda, gamma=gamma)
            head_f = _fit_head_raw(
                X_tr,
                y_td,
                feature_names,
                l2=l2,
                n_trees=n_trees,
                max_depth=max_depth,
                seed=seed + 100 + fold_i,
            )
        else:
            head_f = head_0

        p_va = head_f.predict_proba_matrix(X_va)
        logits_va = np.array([_logit_scalar(float(p)) for p in p_va], dtype=float)
        oof_raw_logits[va_idx] = logits_va
        oof_covered[va_idx] = True
        fold_aucs.append(roc_auc_score(y_va, p_va))
        fold_briers.append(brier_score(y_va, p_va))

    valid_mask = oof_covered
    cal_a, cal_b = _fit_platt_calibration(oof_raw_logits[valid_mask], y_terminal[valid_mask])
    oof_probs = _sigmoid_arr(cal_a * oof_raw_logits[valid_mask] + cal_b)
    y_eval = y_terminal[valid_mask]

    oof_auc = roc_auc_score(y_eval, oof_probs)
    oof_brier = brier_score(y_eval, oof_probs)
    oof_logloss = binary_log_loss(y_eval, oof_probs)
    bins, ece = reliability_bins(y_eval, oof_probs, n_bins=10)

    # Fit final full-data head using the same TD(lambda) procedure + OOF Platt calibration.
    full_0 = _fit_head_raw(
        X, y_terminal, feature_names, l2=l2, n_trees=n_trees, max_depth=max_depth, seed=seed
    )
    if use_td and td_lambda < 1.0:
        v_full = full_0.predict_proba_matrix(X)
        y_full_td = _compute_td_lambda_targets(groups, y_terminal, v_full, td_lambda=td_lambda, gamma=gamma)
        final_head = _fit_head_raw(
            X, y_full_td, feature_names, l2=l2, n_trees=n_trees, max_depth=max_depth, seed=seed + 999
        )
    else:
        final_head = full_0

    final_head.cal_a = cal_a
    final_head.cal_b = cal_b
    metrics = {
        "samples": int(n),
        "unique_matches": int(len(set(groups))),
        "positive_rate": round(float(np.mean(y_terminal)), 4),
        "n_folds": len(splits),
        "td_lambda": float(td_lambda) if use_td else 1.0,
        "gamma": float(gamma) if use_td else 1.0,
        "oof_roc_auc": round(oof_auc, 5),
        "oof_brier": round(oof_brier, 5),
        "oof_log_loss": round(oof_logloss, 5),
        "oof_ece": ece,
        "fold_roc_aucs": [round(a, 4) for a in fold_aucs],
        "fold_briers": [round(b, 4) for b in fold_briers],
        "reliability_bins": bins,
    }
    final_head.metrics = metrics
    return final_head, metrics


def train_value_model_from_bundles(
    bundles: list[tuple[str, dict[str, Any]]],
    *,
    td_lambda: float = 0.85,
    gamma: float = 0.98,
    n_splits: int = 5,
    n_trees: int = 28,
    max_depth: int = 2,
    seed: int = 42,
) -> tuple[ValueModel, dict[str, Any]]:
    """Train both ``V(s)`` and ``V_mull`` models from loaded ``(match_id, bundle)`` pairs."""
    started = time.perf_counter()
    dataset = extract_training_samples_from_bundles(bundles)
    X_state = dataset["X_state"]
    y_state = dataset["y_state"]
    groups_state = dataset["groups_state"]

    if len(y_state) < 4:
        raise ValueError(f"Need at least 4 state snapshots to train V(s), got {len(y_state)}")

    state_head, state_metrics = _train_and_evaluate_head(
        X_state,
        y_state,
        groups_state,
        STATE_FEATURE_NAMES,
        td_lambda=td_lambda,
        gamma=gamma,
        use_td=True,
        n_splits=n_splits,
        n_trees=n_trees,
        max_depth=max_depth,
        seed=seed,
    )

    mull_head: BinaryHead | None = None
    mull_metrics: dict[str, Any] | None = None
    X_mull = dataset["X_mull"]
    y_mull = dataset["y_mull"]
    groups_mull = dataset["groups_mull"]
    if len(y_mull) >= 8 and len(set(groups_mull)) >= 2:
        mull_head, mull_metrics = _train_and_evaluate_head(
            X_mull,
            y_mull,
            groups_mull,
            MULLIGAN_FEATURE_NAMES,
            td_lambda=1.0,
            gamma=1.0,
            use_td=False,
            n_splits=min(n_splits, len(set(groups_mull))),
            n_trees=min(16, n_trees),
            max_depth=2,
            l2=8.0,
            seed=seed + 7,
        )

    elapsed = round(time.perf_counter() - started, 3)
    formats = collections.Counter(bundle_format(b) for _, b in bundles)
    metadata = {
        "trained_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "train_seconds": elapsed,
        "bundles_total": len(bundles),
        "matches_used": dataset["matches_used"],
        "skipped_undecided": dataset["skipped_undecided"],
        "formats": dict(formats),
        "state_metrics": state_metrics,
        "mulligan_metrics": mull_metrics,
    }
    model = ValueModel(state_head=state_head, mulligan_head=mull_head, metadata=metadata)
    return model, metadata


def train_from_directory(
    bundles_dir: str | Path,
    *,
    output_path: str | Path | None = None,
    td_lambda: float = 0.85,
    gamma: float = 0.98,
    n_splits: int = 5,
    n_trees: int = 28,
    max_depth: int = 2,
    seed: int = 42,
    max_bundles: int | None = None,
) -> tuple[ValueModel, dict[str, Any]]:
    """Load match bundles from *bundles_dir*, train ``V(s)`` + ``V_mull``, and optionally save JSON."""
    paths = iter_bundle_paths(bundles_dir)
    if max_bundles is not None and max_bundles > 0:
        paths = paths[:max_bundles]
    loaded: list[tuple[str, dict[str, Any]]] = []
    for path in paths:
        bundle = load_bundle(path, expand_snapshots=True)
        if bundle is None:
            continue
        loaded.append((bundle_match_id(bundle, path), bundle))

    model, report = train_value_model_from_bundles(
        loaded,
        td_lambda=td_lambda,
        gamma=gamma,
        n_splits=n_splits,
        n_trees=n_trees,
        max_depth=max_depth,
        seed=seed,
    )
    if output_path is not None:
        model.save(output_path)
    return model, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Train Stage 3A Fleet V(s) Value & Mulligan EV model.")
    parser.add_argument("--bundles", type=Path, default=DEFAULT_BUNDLES_DIR, help="Match bundles directory")
    parser.add_argument("--out", type=Path, required=True, help="Output JSON model artifact path")
    parser.add_argument("--td-lambda", type=float, default=0.85, help="TD(lambda) trace parameter in [0, 1]")
    parser.add_argument("--gamma", type=float, default=0.98, help="Per-decision discount factor in [0.5, 1]")
    parser.add_argument("--folds", type=int, default=5, help="GroupKFold CV splits (grouped by match_id)")
    parser.add_argument("--trees", type=int, default=28, help="Number of GBDT boosting rounds")
    parser.add_argument("--max-depth", type=int, default=2, help="Max tree depth")
    parser.add_argument("--seed", type=int, default=42, help="Random seed")
    parser.add_argument("--max-bundles", type=int, default=None, help="Optional cap on bundles read")
    args = parser.parse_args(argv)

    _, report = train_from_directory(
        args.bundles,
        output_path=args.out,
        td_lambda=args.td_lambda,
        gamma=args.gamma,
        n_splits=args.folds,
        n_trees=args.trees,
        max_depth=args.max_depth,
        seed=args.seed,
        max_bundles=args.max_bundles,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
