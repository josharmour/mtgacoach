"""Pure-stdlib runtime loader and <0.1ms inference for nightly flywheel artifacts.

Loads ``value_model_v1.json`` (Stage 3A fleet-trained ``V(s)`` board evaluator +
Mulligan EV head) and ``meta_ranges_v1.json`` (Loop 1 Bayesian opponent-range
priors) from local cache or asynchronously from ``GET /v1/flywheel/bundle``.

Contracts:
- Zero third-party ML/numeric dependencies (pure Python stdlib).
- Never blocks a live Arena decision: reads from memory/disk cache only and
  refreshes asynchronously on a daemon thread at most once every 6 hours.
- Fails closed/silently when offline or unconfigured (returns ``None``).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CACHE_DIR = Path.home() / ".arenamcp" / "cache" / "flywheel"
BUNDLE_PATH = "/v1/flywheel/bundle"
REFRESH_INTERVAL_S = 6 * 3600.0
REQUEST_TIMEOUT_S = 8.0

# Clamp predicted win probabilities away from small-sample extreme bins.
PROB_MIN = 0.05
PROB_MAX = 0.90

WUBRG_ORDER = ("W", "U", "B", "R", "G")
_MANA_PIP_RE = re.compile(r"\{([^}]+)\}")
_EVASION_KWS = frozenset(
    {"flying", "menace", "unblockable", "trample", "shadow", "fear", "intimidate", "skulk"}
)
_REMOVAL_TERMS = (
    "destroy target",
    "exile target",
    "deals 2 damage",
    "deals 3 damage",
    "deals 4 damage",
    "deals x damage",
    "gets -2/-2",
    "gets -3/-3",
    "gets -4/-4",
    "counter target",
    "return target",
    "fight target",
)
_RAMP_TERMS = (
    "add {",
    "add one mana",
    "search your library for a basic land",
    "search your library for a land",
    "treasure token",
)
_ENGINE_TERMS = (
    "whenever ",
    "at the beginning of your upkeep",
    "at the beginning of each upkeep",
    "at the beginning of combat",
    "draw a card",
    "create a ",
)

_LOCK = threading.RLock()
_VALUE_MODEL: RuntimeValueModel | None = None
_META_RANGES: RuntimeMetaRanges | None = None
_LOADED_FROM_DISK = False
_LAST_SYNC_ATTEMPT = 0.0
_LAST_REFRESH_CHECK = 0.0
_LAST_BUNDLE_SYNC_OK = 0.0
_SYNC_IN_FLIGHT = False

_LIMITED_FORMAT_TOKENS = ("draft", "sealed", "limited", "cube", "jumpin", "jump_in", "jump in")


def _sigmoid(x: float) -> float:
    if x >= 35.0:
        return 1.0 - 1e-15
    if x <= -35.0:
        return 1e-15
    return 1.0 / (1.0 + math.exp(-x))


def _clamp_prob(p: float) -> float:
    return min(PROB_MAX, max(PROB_MIN, float(p)))


def hypergeom_at_least_one(deck_size: int, successes: int, draws: int) -> float:
    """Exact P(X >= 1) drawing ``draws`` cards without replacement from ``deck_size``."""
    n = int(deck_size)
    k = int(successes)
    d = int(draws)
    if n <= 0 or k <= 0 or d <= 0:
        return 0.0
    if k >= n or d > n - k:
        return 1.0
    if d > n:
        return 1.0
    p_zero = math.comb(n - k, d) / math.comb(n, d)
    return max(0.0, min(1.0, 1.0 - p_zero))


# ---------------------------------------------------------------------------
# Pure-stdlib feature extraction (mirrors tools/flywheel/value_model.py)
# ---------------------------------------------------------------------------


def _card_type_line(card: dict[str, Any]) -> str:
    return str(card.get("type_line") or card.get("card_types") or card.get("types") or "").lower()


def _card_oracle(card: dict[str, Any]) -> str:
    return str(card.get("oracle_text") or card.get("text") or "").lower()


def _card_is_land(card: dict[str, Any]) -> bool:
    tl = _card_type_line(card)
    if "land" in tl:
        return True
    name = str(card.get("name") or "").strip().lower()
    return name in {"plains", "island", "swamp", "mountain", "forest", "wastes"}


def _card_is_creature(card: dict[str, Any]) -> bool:
    if "creature" in _card_type_line(card):
        return True
    return card.get("power") is not None and card.get("toughness") is not None and not _card_is_land(card)


def _card_mana_value(card: dict[str, Any]) -> float:
    for key in ("cmc", "mana_value", "mv"):
        val = card.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return max(0.0, float(val))
    cost = str(card.get("mana_cost") or "")
    if not cost:
        return 0.0
    total = 0.0
    for pip in _MANA_PIP_RE.findall(cost):
        up = pip.upper().strip()
        if up.isdigit():
            total += float(int(up))
        elif up in ("X", "Y", "Z"):
            continue
        elif up:
            total += 1.0
    return total


def _card_colors(card: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for key in ("colors", "color_identity", "produced_mana"):
        raw = card.get(key)
        if isinstance(raw, (list, tuple, set)):
            for item in raw:
                ch = str(item or "").upper()[:1]
                if ch in WUBRG_ORDER:
                    out.add(ch)
        elif isinstance(raw, str):
            for ch in raw.upper():
                if ch in WUBRG_ORDER:
                    out.add(ch)
    if not out:
        cost = str(card.get("mana_cost") or "")
        for pip in _MANA_PIP_RE.findall(cost):
            for ch in pip.upper():
                if ch in WUBRG_ORDER:
                    out.add(ch)
        tl = _card_type_line(card)
        for basic, col in (
            ("plains", "W"),
            ("island", "U"),
            ("swamp", "B"),
            ("mountain", "R"),
            ("forest", "G"),
        ):
            if basic in tl:
                out.add(col)
    return out


def _card_keywords(card: dict[str, Any]) -> set[str]:
    kws: set[str] = set()
    raw = card.get("keywords") or card.get("abilities") or ()
    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            if isinstance(item, str):
                kws.add(item.strip().lower())
    text = _card_oracle(card)
    for kw in _EVASION_KWS:
        if kw in text:
            kws.add(kw)
    return kws


def _card_is_removal(card: dict[str, Any]) -> bool:
    txt = _card_oracle(card)
    return any(term in txt for term in _REMOVAL_TERMS)


def _card_is_ramp(card: dict[str, Any]) -> bool:
    txt = _card_oracle(card)
    return any(term in txt for term in _RAMP_TERMS)


def _card_is_engine(card: dict[str, Any]) -> bool:
    tl = _card_type_line(card)
    if "planeswalker" in tl:
        return True
    txt = _card_oracle(card)
    return any(term in txt for term in _ENGINE_TERMS)


def _card_counters_sum(card: dict[str, Any]) -> float:
    counters = card.get("counters")
    if not isinstance(counters, dict):
        return 0.0
    total = 0.0
    for val in counters.values():
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            total += float(val)
    return total


def _archetype_flags(archetype: str) -> tuple[float, float, float, float]:
    low = str(archetype or "").lower()
    aggro = 1.0 if any(k in low for k in ("aggro", "burn", "token", "go-wide", "tempo", "sligh")) else 0.0
    mid = 1.0 if any(k in low for k in ("midrange", "counter", "ramp", "value", "goodstuff")) else 0.0
    ctrl = 1.0 if any(k in low for k in ("control", "sweeper", "shrine", "mill", "draw-go")) else 0.0
    combo = 1.0 if any(k in low for k in ("combo", "landfall", "cascade", "discover", "reanimator")) else 0.0
    return aggro, mid, ctrl, combo


def _play_draw_numeric(play_or_draw: str) -> float:
    low = str(play_or_draw or "").strip().lower()
    if low == "play":
        return 1.0
    if low == "draw":
        return 0.0
    return 0.5


def _extract_seats_and_life(state: dict[str, Any]) -> tuple[int | None, int | None, float, float]:
    local: int | None = None
    opp: int | None = None
    hero_life = 20.0
    opp_life = 20.0
    for player in state.get("players") or ():
        if not isinstance(player, dict):
            continue
        seat = player.get("seat_id")
        life = player.get("life_total")
        if player.get("is_local") is True:
            if isinstance(seat, int):
                local = seat
            if isinstance(life, (int, float)):
                hero_life = float(life)
        else:
            if isinstance(seat, int) and opp is None:
                opp = seat
            if isinstance(life, (int, float)):
                opp_life = float(life)
    return local, opp, hero_life, opp_life


def _starting_life_for(fmt: str) -> float:
    low = fmt.lower()
    if "brawl" in low or "commander" in low:
        return 25.0
    return 20.0


def extract_state_features_runtime(
    state: dict[str, Any],
    *,
    play_or_draw: str = "unknown",
    archetype: str = "",
) -> dict[str, float]:
    """Pure-stdlib equivalent of ``tools.flywheel.value_model.extract_state_features``."""
    st = state.get("game_state") if isinstance(state.get("game_state"), dict) else state
    local, opp, hero_life, opp_life = _extract_seats_and_life(st)
    fmt = str(st.get("format_name") or st.get("event_id") or "")
    start_life = _starting_life_for(fmt)
    turn_obj = st.get("turn") if isinstance(st.get("turn"), dict) else {}
    turn_num = float(turn_obj.get("turn_number") or 0)
    active_player = turn_obj.get("active_player")
    is_hero_turn = 1.0 if (local is not None and active_player == local) else 0.0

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
    hero_crea = opp_crea = hero_pow = opp_pow = hero_tgh = opp_tgh = 0.0
    hero_fly = opp_fly = hero_eva = opp_eva = hero_eng = opp_eng = 0.0
    hero_cnt = opp_cnt = hero_nl = opp_nl = hero_lands = opp_lands = 0.0
    hero_untapped = opp_untapped = 0.0

    for card in bf:
        ctrl = card.get("controller_seat_id")
        is_hero = (local is None) or (ctrl == local)
        is_opp = (opp is not None and ctrl == opp) or (
            local is not None and ctrl is not None and ctrl != local
        )
        if not is_hero and not is_opp:
            continue
        is_land = _card_is_land(card)
        is_crea = _card_is_creature(card)
        tapped = bool(card.get("is_tapped") or card.get("tapped"))
        cnt_sum = _card_counters_sum(card)
        if is_hero:
            hero_cnt += cnt_sum
            if is_land:
                hero_lands += 1.0
                if not tapped:
                    hero_untapped += 1.0
            else:
                hero_nl += 1.0
                if _card_is_engine(card):
                    hero_eng += 1.0
            if is_crea:
                hero_crea += 1.0
                p = float(card.get("power") or 0.0)
                t = float(card.get("toughness") or 0.0)
                hero_pow += p
                hero_tgh += t
                kws = _card_keywords(card)
                if "flying" in kws:
                    hero_fly += 1.0
                if kws & _EVASION_KWS:
                    hero_eva += max(0.0, p)
        else:
            opp_cnt += cnt_sum
            if is_land:
                opp_lands += 1.0
                if not tapped:
                    opp_untapped += 1.0
            else:
                opp_nl += 1.0
                if _card_is_engine(card):
                    opp_eng += 1.0
            if is_crea:
                opp_crea += 1.0
                p = float(card.get("power") or 0.0)
                t = float(card.get("toughness") or 0.0)
                opp_pow += p
                opp_tgh += t
                kws = _card_keywords(card)
                if "flying" in kws:
                    opp_fly += 1.0
                if kws & _EVASION_KWS:
                    opp_eva += max(0.0, p)

    hand = [c for c in (st.get("hand") or []) if isinstance(c, dict)]
    hero_hand_size = float(st.get("hand_count") if isinstance(st.get("hand_count"), int) else len(hand))
    zones = st.get("zones") if isinstance(st.get("zones"), dict) else {}
    opp_hand_raw = zones.get("opponent_hand_count")
    opp_hand_size = float(opp_hand_raw) if isinstance(opp_hand_raw, int) else 3.0

    hand_lands = hand_crea = hand_spells = hand_rem = 0.0
    nonland_cmcs: list[float] = []
    for card in hand:
        if _card_is_land(card):
            hand_lands += 1.0
        else:
            nonland_cmcs.append(_card_mana_value(card))
            if _card_is_creature(card):
                hand_crea += 1.0
            else:
                hand_spells += 1.0
            if _card_is_removal(card):
                hand_rem += 1.0
    hand_avg_cmc = (sum(nonland_cmcs) / len(nonland_cmcs)) if nonland_cmcs else 0.0

    gy = [c for c in (st.get("graveyard") or []) if isinstance(c, dict)]
    hero_gy = float(sum(1 for c in gy if local is None or c.get("owner_seat_id") == local))
    opp_gy = float(sum(1 for c in gy if opp is not None and c.get("owner_seat_id") == opp))

    card_adv = (hero_hand_size + hero_nl + 0.4 * hero_lands) - (opp_hand_size + opp_nl + 0.4 * opp_lands)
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
        "hero_creature_count": hero_crea,
        "opp_creature_count": opp_crea,
        "creature_count_delta": hero_crea - opp_crea,
        "hero_total_power": hero_pow,
        "opp_total_power": opp_pow,
        "power_delta": hero_pow - opp_pow,
        "hero_total_toughness": hero_tgh,
        "opp_total_toughness": opp_tgh,
        "hero_flier_count": hero_fly,
        "opp_flier_count": opp_fly,
        "hero_evasion_power": hero_eva,
        "opp_evasion_power": opp_eva,
        "hero_engines_count": hero_eng,
        "opp_engines_count": opp_eng,
        "hero_counters_total": hero_cnt,
        "opp_counters_total": opp_cnt,
        "hero_nonland_permanents": hero_nl,
        "opp_nonland_permanents": opp_nl,
        "hero_lands": hero_lands,
        "opp_lands": opp_lands,
        "lands_delta": hero_lands - opp_lands,
        "hero_untapped_mana": hero_untapped,
        "opp_untapped_mana": opp_untapped,
        "hero_commander_tax": 0.0,
        "opp_commander_tax": 0.0,
        "hero_hand_size": hero_hand_size,
        "opp_hand_size": opp_hand_size,
        "card_advantage_delta": card_adv,
        "hero_hand_lands": hand_lands,
        "hero_hand_creatures": hand_crea,
        "hero_hand_spells": hand_spells,
        "hero_hand_removal": hand_rem,
        "hero_hand_avg_cmc": hand_avg_cmc,
        "hero_graveyard_size": hero_gy,
        "opp_graveyard_size": opp_gy,
        "is_brawl": is_brawl,
        "arch_aggro": arch_aggro,
        "arch_midrange": arch_mid,
        "arch_control": arch_ctrl,
        "arch_combo": arch_combo,
    }


def extract_mulligan_features_runtime(
    hand_cards: list[dict[str, Any]],
    *,
    mulligan_count: int = 0,
    keep_size: int = 7,
    on_play: bool | None = None,
    is_brawl: bool = False,
    archetype: str = "",
) -> dict[str, float]:
    """Pure-stdlib equivalent of ``tools.flywheel.value_model.extract_mulligan_features``."""
    land_count = 0.0
    land_colors: set[str] = set()
    creature_count = early_creature = cheap_play = turn3_play = removal_count = ramp_count = 0.0
    nonland_cmcs: list[float] = []
    nonlands: list[dict[str, Any]] = []

    for card in hand_cards:
        if not isinstance(card, dict):
            continue
        if _card_is_land(card):
            land_count += 1.0
            land_colors.update(_card_colors(card))
        else:
            nonlands.append(card)
            cmc = _card_mana_value(card)
            nonland_cmcs.append(cmc)
            if _card_is_creature(card):
                creature_count += 1.0
                if cmc <= 2.0:
                    early_creature += 1.0
            if cmc <= 2.0:
                cheap_play += 1.0
            if cmc <= 3.0:
                turn3_play += 1.0
            if _card_is_removal(card):
                removal_count += 1.0
            if _card_is_ramp(card):
                ramp_count += 1.0

    castable_early = 0.0
    if land_count >= 1.0:
        max_early_cmc = max(2.0, min(3.0, land_count))
        for card in nonlands:
            cmc = _card_mana_value(card)
            if cmc <= max_early_cmc:
                req_colors = _card_colors(card)
                if not req_colors or req_colors.issubset(land_colors):
                    castable_early += 1.0

    avg_cmc = (sum(nonland_cmcs) / len(nonland_cmcs)) if nonland_cmcs else 0.0
    pd = "play" if on_play is True else ("draw" if on_play is False else "unknown")
    arch_aggro, arch_mid, arch_ctrl, arch_combo = _archetype_flags(archetype)
    return {
        "mulligan_count": float(max(0, int(mulligan_count))),
        "kept_hand_size": float(max(1, int(keep_size))),
        "on_play": _play_draw_numeric(pd),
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
        "is_brawl": 1.0 if is_brawl else 0.0,
        "arch_aggro": arch_aggro,
        "arch_midrange": arch_mid,
        "arch_control": arch_ctrl,
        "arch_combo": arch_combo,
    }


@dataclass(frozen=True)
class RuntimeBinaryHead:
    feature_names: tuple[str, ...]
    scaler_mean: tuple[float, ...]
    scaler_std: tuple[float, ...]
    logistic_weights: tuple[float, ...]
    logistic_bias: float
    gbdt_base_score: float
    gbdt_learning_rate: float
    gbdt_trees: tuple[dict[str, Any], ...]
    blend_gbdt_weight: float = 0.55
    cal_a: float = 1.0
    cal_b: float = 0.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RuntimeBinaryHead:
        feature_names = tuple(str(x) for x in data["feature_names"])
        scaler_mean = tuple(float(x) for x in data["scaler_mean"])
        scaler_std = tuple(float(x) or 1.0 for x in data["scaler_std"])
        logistic_weights = tuple(float(x) for x in data["logistic_weights"])
        n = len(feature_names)
        if not (len(scaler_mean) == len(scaler_std) == len(logistic_weights) == n):
            raise ValueError("RuntimeBinaryHead vector length mismatch")
        logistic_bias = float(data["logistic_bias"])
        gbdt_base_score = float(data["gbdt_base_score"])
        gbdt_learning_rate = float(data["gbdt_learning_rate"])
        blend_gbdt_weight = float(data.get("blend_gbdt_weight", 0.55))
        cal_a = float(data.get("cal_a", 1.0))
        cal_b = float(data.get("cal_b", 0.0))
        scalars = (logistic_bias, gbdt_base_score, gbdt_learning_rate, blend_gbdt_weight, cal_a, cal_b)
        if not all(math.isfinite(x) for x in (*scalars, *scaler_mean, *scaler_std, *logistic_weights)):
            raise ValueError("RuntimeBinaryHead contains non-finite numeric parameter")
        return cls(
            feature_names=feature_names,
            scaler_mean=scaler_mean,
            scaler_std=scaler_std,
            logistic_weights=logistic_weights,
            logistic_bias=logistic_bias,
            gbdt_base_score=gbdt_base_score,
            gbdt_learning_rate=gbdt_learning_rate,
            gbdt_trees=tuple(data.get("gbdt_trees") or ()),
            blend_gbdt_weight=blend_gbdt_weight,
            cal_a=cal_a,
            cal_b=cal_b,
        )

    def predict_proba(self, features: dict[str, float]) -> float:
        raw_vec = [float(features.get(name, 0.0)) for name in self.feature_names]
        log_z = self.logistic_bias
        for val, mu, sd, w in zip(
            raw_vec, self.scaler_mean, self.scaler_std, self.logistic_weights, strict=True
        ):
            log_z += ((val - mu) / sd) * w
        gbdt_z = self.gbdt_base_score
        lr = self.gbdt_learning_rate
        for tree in self.gbdt_trees:
            cur = tree
            while "leaf" not in cur:
                cur = cur["l"] if raw_vec[cur["f"]] <= cur["t"] else cur["r"]
            gbdt_z += lr * float(cur["leaf"])
        w_g = self.blend_gbdt_weight if self.gbdt_trees else 0.0
        z = (1.0 - w_g) * log_z + w_g * gbdt_z
        return _clamp_prob(_sigmoid(self.cal_a * z + self.cal_b))


class RuntimeValueModel:
    """Sub-millisecond pure-Python inference wrapper for ``value_model_v1.json``."""

    def __init__(
        self,
        state_head: RuntimeBinaryHead,
        mulligan_head: RuntimeBinaryHead | None = None,
        metadata: dict[str, Any] | None = None,
    ):
        self.state_head = state_head
        self.mulligan_head = mulligan_head
        self.metadata = dict(metadata or {})

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RuntimeValueModel:
        state_head = RuntimeBinaryHead.from_dict(payload["state_model"])
        mull_raw = payload.get("mulligan_model")
        mull_head = RuntimeBinaryHead.from_dict(mull_raw) if isinstance(mull_raw, dict) else None
        return cls(state_head=state_head, mulligan_head=mull_head, metadata=payload.get("metadata"))

    def predict_state_value(
        self,
        state: dict[str, Any],
        *,
        play_or_draw: str = "unknown",
        archetype: str = "",
    ) -> float:
        feats = extract_state_features_runtime(state, play_or_draw=play_or_draw, archetype=archetype)
        return self.state_head.predict_proba(feats)

    def predict_state_features(self, features: dict[str, float]) -> float:
        return self.state_head.predict_proba(features)

    def predict_mulligan_ev(
        self,
        hand_cards: list[dict[str, Any]],
        *,
        mulligan_count: int = 0,
        keep_size: int = 7,
        on_play: bool | None = None,
        is_brawl: bool = False,
        archetype: str = "",
    ) -> float | None:
        if self.mulligan_head is None:
            return None
        feats = extract_mulligan_features_runtime(
            hand_cards,
            mulligan_count=mulligan_count,
            keep_size=keep_size,
            on_play=on_play,
            is_brawl=is_brawl,
            archetype=archetype,
        )
        return self.mulligan_head.predict_proba(feats)


# ---------------------------------------------------------------------------
# Pure-stdlib O(1) Bayesian opponent meta-range table
# ---------------------------------------------------------------------------


def _mana_bucket(open_mana: int) -> str:
    m = max(0, int(open_mana))
    if m <= 1:
        return "1"
    if m == 2:
        return "2"
    if m == 3:
        return "3"
    return "4+"


def _turn_bucket(turn: int) -> str:
    t = max(1, int(turn))
    if t <= 3:
        return "<=3"
    if t == 4:
        return "4"
    if t == 5:
        return "5"
    return "6+"


def _bucket_prob(mapping: Any, bucket: str, *, fallback_bucket: str = "") -> float:
    if not isinstance(mapping, dict):
        return 0.0
    if bucket in mapping:
        return float(mapping[bucket])
    if fallback_bucket and fallback_bucket in mapping:
        return float(mapping[fallback_bucket])
    return 0.0


class RuntimeMetaRanges:
    """O(1) lookup over ``meta_ranges_v1.json`` for ``AdversarialPosture`` & combat."""

    def __init__(self, payload: dict[str, Any]):
        self.payload = payload
        self.formats: dict[str, dict[str, dict[str, Any]]] = dict(payload.get("formats") or {})
        self.total_games = int(payload.get("total_games_analyzed") or 0)

    def lookup(
        self,
        format_name: str,
        open_colors: set[str] | tuple[str, ...] | list[str] | str,
        *,
        open_mana: int,
        turn: int,
    ) -> dict[str, Any] | None:
        if isinstance(open_colors, str):
            cset = {c for c in open_colors.upper() if c in WUBRG_ORDER}
        else:
            cset = {str(c).upper()[:1] for c in open_colors if str(c).upper()[:1] in WUBRG_ORDER}
        if not cset:
            return None
        color_key = "".join(c for c in WUBRG_ORDER if c in cset)
        mb = _mana_bucket(open_mana)
        tb = _turn_bucket(turn)
        tb_fb = "3" if tb == "<=3" else ""

        fmt_map = self.formats.get(format_name)
        low_fmt = (format_name or "").lower()
        is_limited = any(tok in low_fmt for tok in _LIMITED_FORMAT_TOKENS)
        if not fmt_map and format_name:
            for k, v in self.formats.items():
                if k.lower() == low_fmt:
                    fmt_map = v
                    break
            if not fmt_map and not is_limited:
                # Map common Arena event IDs (e.g. "Standard_Ladder") to canonical buckets ("Ladder"/"Play").
                for hint in ("brawl", "historic", "ladder", "play"):
                    if hint in low_fmt:
                        for k, v in self.formats.items():
                            if hint in k.lower():
                                fmt_map = v
                                break
                        if fmt_map:
                            break
        if not fmt_map and not is_limited:
            fmt_map = self.formats.get("Ladder") or self.formats.get("Play")
        if not fmt_map:
            return None

        entry = fmt_map.get(color_key)
        source = "exact"
        if entry is None:
            matching = [
                cell
                for ck, cell in fmt_map.items()
                if cset.issubset(set(ck)) and int(cell.get("games", 0)) > 0
            ]
            if not matching:
                return None
            total_w = sum(int(c["games"]) for c in matching)
            p_inst = (
                sum(
                    int(c["games"]) * _bucket_prob(c.get("p_instant_removal_by_open_mana"), mb)
                    for c in matching
                )
                / total_w
            )
            p_sweep = (
                sum(
                    int(c["games"]) * _bucket_prob(c.get("p_sweeper_by_turn"), tb, fallback_bucket=tb_fb)
                    for c in matching
                )
                / total_w
            )
            p_cnt = (
                sum(
                    int(c["games"]) * _bucket_prob(c.get("p_counterspell_by_open_mana"), mb) for c in matching
                )
                / total_w
            )
            p_tr = (
                sum(
                    int(c["games"]) * _bucket_prob(c.get("p_combat_trick_by_open_mana"), mb) for c in matching
                )
                / total_w
            )
            dom = str(max(matching, key=lambda c: int(c["games"])).get("dominant_archetype") or "")
            games = total_w
            source = "superset_pool"
        else:
            p_inst = _bucket_prob(entry.get("p_instant_removal_by_open_mana"), mb)
            p_sweep = _bucket_prob(entry.get("p_sweeper_by_turn"), tb, fallback_bucket=tb_fb)
            p_cnt = _bucket_prob(entry.get("p_counterspell_by_open_mana"), mb)
            p_tr = _bucket_prob(entry.get("p_combat_trick_by_open_mana"), mb)
            dom = str(entry.get("dominant_archetype") or "")
            games = int(entry.get("games") or 0)

        if open_mana <= 0:
            p_inst = 0.0
            p_cnt = 0.0
            p_tr = 0.0

        return {
            "colors": color_key,
            "sample_games": games,
            "source": source,
            "dominant_archetype": dom,
            "p_instant_removal": round(p_inst, 3),
            "p_sweeper": round(p_sweep, 3),
            "p_counterspell": round(p_cnt, 3),
            "p_combat_trick": round(p_tr, 3),
        }


# ---------------------------------------------------------------------------
# Disk cache + non-blocking background refresh
# ---------------------------------------------------------------------------


def _in_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _cache_dir() -> Path:
    env_dir = (os.environ.get("ARENAMCP_FLYWHEEL_CACHE_DIR") or "").strip()
    return Path(env_dir) if env_dir else CACHE_DIR


def _load_disk_cache_locked() -> None:
    global _VALUE_MODEL, _META_RANGES, _LOADED_FROM_DISK
    if _LOADED_FROM_DISK:
        return
    _LOADED_FROM_DISK = True
    cdir = _cache_dir()
    vm_path = cdir / "value_model_v1.json"
    mr_path = cdir / "meta_ranges_v1.json"
    if vm_path.is_file():
        try:
            _VALUE_MODEL = RuntimeValueModel.from_dict(json.loads(vm_path.read_text(encoding="utf-8")))
        except Exception as exc:
            logger.debug("flywheel value_model disk load skipped: %s", exc)
    if mr_path.is_file():
        try:
            _META_RANGES = RuntimeMetaRanges(json.loads(mr_path.read_text(encoding="utf-8")))
        except Exception as exc:
            logger.debug("flywheel meta_ranges disk load skipped: %s", exc)


def _needs_refresh_locked() -> bool:
    if _LAST_BUNDLE_SYNC_OK and (time.monotonic() - _LAST_BUNDLE_SYNC_OK) < REFRESH_INTERVAL_S:
        return False
    cdir = _cache_dir()
    now = time.time()
    for fn in ("value_model_v1.json", "meta_ranges_v1.json"):
        p = cdir / fn
        try:
            age = now - p.stat().st_mtime
        except OSError:
            return True
        if age >= REFRESH_INTERVAL_S:
            return True
    return False


def _fetch_bundle_sync() -> bool:
    global _VALUE_MODEL, _META_RANGES, _LAST_BUNDLE_SYNC_OK
    try:
        from arenamcp.card_facts.client import _license_key, _website_base

        key = _license_key().strip()
        base = _website_base().rstrip("/")
    except Exception:
        return False
    if not key or not base:
        return False
    url = f"{base}{BUNDLE_PATH}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {key}",
            "User-Agent": "mtgacoach-flywheel/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        logger.debug("flywheel bundle refresh failed: %s", exc)
        return False
    if not isinstance(payload, dict) or not payload.get("available"):
        return False
    cdir = _cache_dir()
    try:
        cdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    pid = os.getpid()
    updated = False
    vm_raw = payload.get("value_model")
    if isinstance(vm_raw, dict) and isinstance(vm_raw.get("state_model"), dict):
        try:
            vm = RuntimeValueModel.from_dict(vm_raw)
            tmp = cdir / f".value_model_v1.{pid}.tmp"
            tmp.write_text(json.dumps(vm_raw), encoding="utf-8")
            tmp.replace(cdir / "value_model_v1.json")
            with _LOCK:
                _VALUE_MODEL = vm
            updated = True
        except Exception as exc:
            logger.debug("flywheel value_model save failed: %s", exc)
    mr_raw = payload.get("meta_ranges")
    if isinstance(mr_raw, dict) and isinstance(mr_raw.get("formats"), dict):
        try:
            mr = RuntimeMetaRanges(mr_raw)
            tmp = cdir / f".meta_ranges_v1.{pid}.tmp"
            tmp.write_text(json.dumps(mr_raw), encoding="utf-8")
            tmp.replace(cdir / "meta_ranges_v1.json")
            with _LOCK:
                _META_RANGES = mr
            updated = True
        except Exception as exc:
            logger.debug("flywheel meta_ranges save failed: %s", exc)
    if updated:
        with _LOCK:
            _LAST_BUNDLE_SYNC_OK = time.monotonic()
        logger.info("Flywheel runtime artifacts synced (V(s) + meta ranges)")
    return updated


def _maybe_trigger_refresh() -> None:
    global _LAST_SYNC_ATTEMPT, _LAST_REFRESH_CHECK, _SYNC_IN_FLIGHT
    if _in_pytest():
        return
    if os.environ.get("ARENAMCP_FLYWHEEL_OFFLINE", "").strip().lower() in ("1", "true", "yes"):
        return
    now = time.monotonic()
    # Fast lock-free throttle so hot-path lookups never stat() disk per node.
    if _LAST_REFRESH_CHECK and (now - _LAST_REFRESH_CHECK) < 300.0:
        return
    with _LOCK:
        if _SYNC_IN_FLIGHT:
            return
        now = time.monotonic()
        if _LAST_REFRESH_CHECK and (now - _LAST_REFRESH_CHECK) < 300.0:
            return
        _LAST_REFRESH_CHECK = now
        if _LAST_SYNC_ATTEMPT and (now - _LAST_SYNC_ATTEMPT) < 300.0:
            return
        if not _needs_refresh_locked():
            return
        _LAST_SYNC_ATTEMPT = now
        _SYNC_IN_FLIGHT = True

    def _worker() -> None:
        global _SYNC_IN_FLIGHT
        try:
            _fetch_bundle_sync()
        finally:
            with _LOCK:
                _SYNC_IN_FLIGHT = False

    threading.Thread(target=_worker, daemon=True, name="flywheel-runtime-sync").start()


def get_value_model() -> RuntimeValueModel | None:
    """Return cached ``RuntimeValueModel`` without blocking (or ``None`` if unavailable)."""
    with _LOCK:
        if not _in_pytest():
            _load_disk_cache_locked()
        model = _VALUE_MODEL
    _maybe_trigger_refresh()
    return model


def get_meta_ranges() -> RuntimeMetaRanges | None:
    """Return cached ``RuntimeMetaRanges`` without blocking (or ``None`` if unavailable)."""
    with _LOCK:
        if not _in_pytest():
            _load_disk_cache_locked()
        ranges = _META_RANGES
    _maybe_trigger_refresh()
    return ranges


def set_runtime_artifacts_for_test(
    *,
    value_model: RuntimeValueModel | None = None,
    meta_ranges: RuntimeMetaRanges | None = None,
) -> None:
    """Inject in-memory artifacts cleanly during unit tests."""
    global _VALUE_MODEL, _META_RANGES, _LOADED_FROM_DISK
    with _LOCK:
        _VALUE_MODEL = value_model
        _META_RANGES = meta_ranges
        _LOADED_FROM_DISK = True


def reset_runtime_cache() -> None:
    """Clear in-memory flywheel runtime cache (used by tests)."""
    global _VALUE_MODEL, _META_RANGES, _LOADED_FROM_DISK
    global _LAST_SYNC_ATTEMPT, _LAST_REFRESH_CHECK, _LAST_BUNDLE_SYNC_OK, _SYNC_IN_FLIGHT
    with _LOCK:
        _VALUE_MODEL = None
        _META_RANGES = None
        _LOADED_FROM_DISK = False
        _LAST_SYNC_ATTEMPT = 0.0
        _LAST_REFRESH_CHECK = 0.0
        _LAST_BUNDLE_SYNC_OK = 0.0
        _SYNC_IN_FLIGHT = False
