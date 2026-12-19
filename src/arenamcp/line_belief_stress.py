"""Hybrid Belief-Sampled Opponent Stress Test layered on top of ``line_search``.

``line_search`` compares candidate multi-turn lines against a deterministic
``ParanoidOpponent`` that does not cast hidden spells from hand. This module
adds a fast (<5 ms), deterministic, seeded Monte Carlo belief-sampling second
stage over the top candidate lines from ``LineSearchResult``:

- Reads ONLY public board facts (opponent untapped mana sources, produced
  colors, total lands, and opponent hand count — never hidden card identities).
- Samples ``n_samples`` opponent-hand counterplay scenarios conditioned on the
  opponent's open mana, colors, and hand size (instant removal, counterspell,
  combat trick, bounce, flash blocker, or next-turn sweeper).
- Evaluates each surviving ``line_search`` line for 2-for-1 blowout exposure,
  counterspell tempo loss, combat-trick traps, lethal crackback flips, and
  overextension into sweepers.
- Pure, deterministic, stdlib-only, zero I/O, zero LLM calls. Safe for Shared
  Core (Open + Pro) and advisory UI/telemetry.
"""

from __future__ import annotations

import hashlib
import math
import random
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from arenamcp.line_search_moves import ALIVE, DEAD, WIN
from arenamcp.mulligan_policy import _land_colors, _mana_value

DEFAULT_STRESS_SAMPLES = 64
MAX_STRESS_LINES = 5

_AURA_OR_EQUIP_TYPE_RE = re.compile(r"\b(?:aura|equipment)\b", re.IGNORECASE)
_TARGETED_PUMP_RE = re.compile(
    r"\b(?:enchant creature|target\s+(?:[a-z0-9,\-]+\s+){0,2}creature\s+gets?\s+\+\d+/\+\d+"
    r"|equip\b|put\s+(?:a|\d+|two)\s+\+1/\+1\s+counter[s]?\s+on\s+target\s+creature)",
    re.IGNORECASE,
)
_HEXPROOF_OR_PROTECT_RE = re.compile(
    r"\b(?:hexproof|shroud|ward|indestructible|protection from)\b",
    re.IGNORECASE,
)
_LAND_TYPE_RE = re.compile(r"(?:\bland\b|cardtype_land)", re.IGNORECASE)
_CREATURE_TYPE_RE = re.compile(r"(?:\bcreature\b|cardtype_creature)", re.IGNORECASE)
_TAP_ADD_RE = re.compile(r"\{o?t\}\s*:\s*add\b", re.IGNORECASE)
_COLOR_NAME_MAP = {
    "W": "W",
    "U": "U",
    "B": "B",
    "R": "R",
    "G": "G",
    "WHITE": "W",
    "BLUE": "U",
    "BLACK": "B",
    "RED": "R",
    "GREEN": "G",
}
_SWEEPER_COLORS = frozenset({"W", "B", "R"})
_REMOVAL_COLORS = frozenset({"B", "W", "R"})
_TRICK_COLORS = frozenset({"G", "W", "R", "B"})


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _type_tokens_str(card_types: Any) -> str:
    if isinstance(card_types, str):
        return card_types
    if isinstance(card_types, (list, tuple, set, frozenset)):
        return " ".join(str(x) for x in card_types if x is not None)
    return ""


@dataclass(frozen=True)
class OpponentManaWindow:
    """Public opponent open-mana and hand-count facts extracted from board state."""

    open_mana: int
    total_lands: int
    open_colors: frozenset[str]
    all_colors: frozenset[str]
    hand_count: int
    untapped_blockers: int
    threat_power: int

    def mana_summary(self) -> str:
        if self.open_mana <= 0:
            return "tapped out"
        cols = "".join(c for c in "WUBRG" if c in self.open_colors)
        return f"{self.open_mana} open ({cols})" if cols else f"{self.open_mana} open mana"

    def to_dict(self) -> dict[str, Any]:
        return {
            "open_mana": self.open_mana,
            "total_lands": self.total_lands,
            "open_colors": sorted(self.open_colors),
            "all_colors": sorted(self.all_colors),
            "hand_count": self.hand_count,
            "untapped_blockers": self.untapped_blockers,
            "threat_power": self.threat_power,
            "summary": self.mana_summary(),
        }


@dataclass(frozen=True)
class LineStressScore:
    """Belief-sampled opponent counterplay stress result for one candidate line."""

    line_index: int
    summary: str
    base_outcome: str  # "win", "alive", "dead", "unknown"
    base_v: float
    samples: int
    resilience_pct: float  # % of samples without blowout or lethal flip
    blowout_pct: float  # % of samples suffering 2-for-1, counter blowout, or lethal flip
    lethal_flip_pct: float  # % of samples turning an alive/win line into lethal crackback
    expected_v: float  # belief-adjusted value estimate
    worst_response: str  # dominant risk class or "none"
    response_hits: dict[str, int] = field(default_factory=dict)
    risk_flags: tuple[str, ...] = ()
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["risk_flags"] = list(self.risk_flags)
        return data


@dataclass(frozen=True)
class BeliefStressReport:
    """Aggregate hybrid belief-sampling stress report across top searched lines."""

    active: bool
    samples_per_line: int
    total_samples: int
    elapsed_ms: float
    opponent_window: OpponentManaWindow
    response_priors: dict[str, float]
    lines: tuple[LineStressScore, ...]
    recommended_index: int
    reranked: bool
    rerank_reason: str = ""
    methodology: str = (
        "Seeded Monte Carlo opponent-response sampling conditioned on public open mana, "
        "land colors, and hand size (does not inspect hidden cards)."
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "samples_per_line": self.samples_per_line,
            "total_samples": self.total_samples,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "opponent_window": self.opponent_window.to_dict(),
            "response_priors": {k: round(v, 3) for k, v in self.response_priors.items()},
            "lines": [ls.to_dict() for ls in self.lines],
            "recommended_index": self.recommended_index,
            "reranked": self.reranked,
            "rerank_reason": self.rerank_reason,
            "methodology": self.methodology,
        }


def _parse_color_token(raw: Any) -> set[str]:
    tok = str(raw or "").strip().upper().removeprefix("MANACOLOR_")
    if not tok:
        return set()
    if tok in _COLOR_NAME_MAP:
        return {_COLOR_NAME_MAP[tok]}
    # Split comma/space/slash lists (e.g., "White, Blue" or "U/B") before symbol fallback
    parts = [p for p in re.split(r"[\s,/|{}]+", tok) if p]
    if len(parts) > 1:
        found: set[str] = set()
        for part in parts:
            norm = part.removeprefix("MANACOLOR_")
            if norm in _COLOR_NAME_MAP:
                found.add(_COLOR_NAME_MAP[norm])
        return found
    # Only split compact all-WUBRG strings (like "UBR"), never words like "BLUE"
    if set(tok) <= {"W", "U", "B", "R", "G", "C"}:
        return {ch for ch in tok if ch in "WUBRG"}
    return set()


def _card_colors_produced(card: dict[str, Any]) -> set[str]:
    """Extract produced mana colors from a battlefield land/rock dict (public info only)."""
    colors: set[str] = set()
    raw_prod = card.get("color_production")
    if raw_prod is None:
        raw_prod = card.get("produces")
    if isinstance(raw_prod, str):
        colors.update(_parse_color_token(raw_prod))
    elif isinstance(raw_prod, (list, tuple, set, frozenset)):
        for item in raw_prod:
            colors.update(_parse_color_token(item))
    if not colors:
        try:
            colors.update(c for c in _land_colors(card) if c in "WUBRG")
        except Exception:
            pass
    return colors


def _is_land_card(card: dict[str, Any]) -> bool:
    tl = _type_tokens_str(card.get("card_types"))
    tstr = str(card.get("type_line") or "")
    return bool(_LAND_TYPE_RE.search(tl) or _LAND_TYPE_RE.search(tstr))


def _is_mana_source_card(card: dict[str, Any], current_turn: int = 0) -> bool:
    if bool(card.get("is_phased_out") or card.get("phased_out")):
        return False
    if _is_land_card(card):
        return True
    oracle = str(card.get("oracle_text") or "")
    if _TAP_ADD_RE.search(oracle):
        sick = bool(
            card.get("summoning_sickness")
            or card.get("summoning_sick")
            or card.get("is_summoning_sick")
            or card.get("_sick")
        )
        if not sick and current_turn > 0:
            entered = _safe_int(card.get("turn_entered_battlefield"), 0)
            if entered == current_turn and _is_creature_card(card):
                sick = True
        if not sick:
            return True
    return False


def _is_creature_card(card: dict[str, Any]) -> bool:
    tl = _type_tokens_str(card.get("card_types"))
    tstr = str(card.get("type_line") or "")
    return bool(_CREATURE_TYPE_RE.search(tl) or _CREATURE_TYPE_RE.search(tstr))


def _card_controller(card: dict[str, Any]) -> int | None:
    """Resolve card controller across Arena snapshots (controller_seat_id) and compact dicts.

    Treats Arena's unset ``0`` sentinel as absent so ``owner_seat_id`` fallback works.
    """
    for key in ("controller_seat_id", "controller", "owner_seat_id", "owner"):
        val = _safe_int(card.get(key), 0)
        if val > 0:
            return val
    return None


def _resolve_opponent_seat(model: Any, game_state: dict[str, Any] | None) -> int | None:
    seat = _safe_int(getattr(model, "opponent", None), 0)
    if seat > 0:
        return seat
    if isinstance(game_state, dict):
        opp_s = _safe_int(game_state.get("opponent_seat_id"), 0)
        if opp_s > 0:
            return opp_s
        local_s = _safe_int(game_state.get("local_seat_id"), 0)
        for p in game_state.get("players") or ():
            if not isinstance(p, dict):
                continue
            sid = _safe_int(p.get("seat_id"), 0)
            if sid > 0 and (p.get("is_local") is False or (local_s > 0 and sid != local_s)):
                return sid
    return None


def extract_opponent_window(model: Any, game_state: dict[str, Any] | None = None) -> OpponentManaWindow:
    """Read ONLY public opponent open mana, land colors, blockers, and hand count."""
    opp_seat = _resolve_opponent_seat(model, game_state)
    current_turn = _safe_int(getattr(model, "turn", None), 0)
    if current_turn <= 0 and isinstance(game_state, dict):
        turn_obj = game_state.get("turn")
        if isinstance(turn_obj, dict):
            current_turn = _safe_int(turn_obj.get("turn_number"), 0)

    battlefield = getattr(model, "battlefield", ()) or ()
    if not battlefield and isinstance(game_state, dict):
        battlefield = game_state.get("battlefield") or ()

    open_mana = 0
    total_lands = 0
    open_colors: set[str] = set()
    all_colors: set[str] = set()

    # Never scan battlefield without a verified opponent seat (prevents counting our own lands!)
    if opp_seat is not None:
        for card in battlefield:
            if not isinstance(card, dict):
                continue
            owner_or_ctrl = _card_controller(card)
            if owner_or_ctrl != opp_seat:
                continue
            if not _is_mana_source_card(card, current_turn):
                continue
            if _is_land_card(card):
                total_lands += 1
            cols = _card_colors_produced(card)
            all_colors.update(cols)
            tapped = bool(card.get("is_tapped") or card.get("tapped"))
            if not tapped:
                open_mana += 1
                open_colors.update(cols)

    model_lands = _safe_int(getattr(model, "their_lands", 0), 0)
    if total_lands == 0 and model_lands > 0:
        total_lands = model_lands

    # Hand count from BoardModel or public zones/players (never card identities)
    their_hand = getattr(model, "their_hand", None)
    if their_hand is None and isinstance(game_state, dict):
        zones = game_state.get("zones")
        if isinstance(zones, dict) and zones.get("opponent_hand_count") is not None:
            their_hand = zones.get("opponent_hand_count")
        elif game_state.get("opponent_hand_count") is not None:
            their_hand = game_state.get("opponent_hand_count")
        elif opp_seat is not None:
            for p in game_state.get("players") or ():
                if (
                    isinstance(p, dict)
                    and _safe_int(p.get("seat_id"), 0) == opp_seat
                    and p.get("hand_count") is not None
                ):
                    their_hand = p.get("hand_count")
                    break
    hand_count = max(0, _safe_int(their_hand, 0))

    untapped_theirs = getattr(model, "untapped_theirs", ()) or ()
    theirs = getattr(model, "theirs", ()) or ()
    threat_power = sum(max(0, _safe_int(b.get("power"), 0)) for b in theirs if isinstance(b, dict))

    return OpponentManaWindow(
        open_mana=open_mana,
        total_lands=total_lands,
        open_colors=frozenset(open_colors),
        all_colors=frozenset(all_colors),
        hand_count=hand_count,
        untapped_blockers=sum(1 for b in untapped_theirs if isinstance(b, dict)),
        threat_power=threat_power,
    )


def _poisson_hit(hand_count: int, expected_copies_per_60: float) -> float:
    """Calibrated Poisson probability of holding >=1 copy in a hidden hand of size ``hand_count``."""
    if hand_count <= 0 or expected_copies_per_60 <= 0.0:
        return 0.0
    lam = hand_count * (expected_copies_per_60 / 60.0)
    return max(0.0, min(0.85, 1.0 - math.exp(-lam)))


def compute_response_priors(window: OpponentManaWindow) -> dict[str, float]:
    """Compute honest color- and open-mana-conditioned response priors (no fabricated cards)."""
    h = window.hand_count
    om = window.open_mana
    oc = window.open_colors
    ac = window.all_colors
    priors: dict[str, float] = {
        "instant_removal": 0.0,
        "counterspell": 0.0,
        "combat_trick": 0.0,
        "bounce_tempo": 0.0,
        "flash_blocker": 0.0,
        "sweeper_next": 0.0,
    }
    if h <= 0:
        return priors

    if om >= 1 and (oc & _REMOVAL_COLORS):
        copies = 0.0
        if "B" in oc:
            copies += 4.5 if om >= 2 else 1.5
        if "W" in oc:
            copies += 3.5 if om >= 2 else 2.0
        if "R" in oc:
            copies += 4.5 if om >= 2 else 3.0
        priors["instant_removal"] = _poisson_hit(h, min(7.0, copies))

    if "U" in oc and om >= 1:
        copies = 5.0 if om >= 3 else (4.0 if om >= 2 else 1.2)
        priors["counterspell"] = _poisson_hit(h, copies)

    if om >= 1 and (oc & _TRICK_COLORS) and (window.untapped_blockers > 0 or window.threat_power > 0):
        copies = 3.2 if ("G" in oc or "W" in oc) else 2.2
        priors["combat_trick"] = _poisson_hit(h, copies)

    if "U" in oc and om >= 1:
        copies = 2.8 if om >= 2 else 1.4
        priors["bounce_tempo"] = _poisson_hit(h, copies)

    if om >= 2 and (oc & {"U", "W", "G"}):
        copies = 2.4 if om >= 3 else 1.6
        priors["flash_blocker"] = _poisson_hit(h, copies)

    if window.total_lands >= 3 and (ac & _SWEEPER_COLORS):
        copies = 3.2 if ("W" in ac and window.total_lands >= 4) else 2.0
        priors["sweeper_next"] = _poisson_hit(h, copies)

    return priors


def _spell_mana_value(sp: Any, card: dict[str, Any] | None) -> int:
    for attr in ("mana_value", "mv"):
        val = getattr(sp, attr, None)
        if val is not None:
            parsed = _safe_int(val, -1)
            if parsed >= 0:
                return parsed
    if isinstance(card, dict):
        for key in ("mana_value", "cmc"):
            if card.get(key) is not None:
                parsed = _safe_int(card.get(key), -1)
                if parsed >= 0:
                    return parsed
        mc = str(card.get("mana_cost") or "").strip()
        if mc:
            try:
                return max(0, _safe_int(_mana_value(mc), 0))
            except Exception:
                pass
    return 0


def _classify_line_exposure(line: Any, model: Any, window: OpponentManaWindow) -> dict[str, Any]:
    """Extract deterministic structural exposure features from a ``line_search.Line``."""
    steps = getattr(line, "steps", ()) or ()
    step0 = steps[0] if steps else None
    casts = tuple(getattr(step0, "casts", ()) or ()) if step0 is not None else ()
    post_combat = set(getattr(step0, "post_combat", ()) or ()) if step0 is not None else set()
    attacks = tuple(getattr(step0, "attack", ()) or ()) if step0 is not None else ()
    held = tuple(getattr(step0, "held", ()) or ()) if step0 is not None else ()
    life_after = getattr(step0, "life_after", None) if step0 is not None else None
    opp_life_after = getattr(step0, "opp_life_after", None) if step0 is not None else None

    spell_by_name: dict[str, dict[str, Any]] = {}
    for sp in getattr(model, "spells", ()) or ():
        card = getattr(sp, "card", None)
        card_dict = card if isinstance(card, dict) else None
        nm = str(getattr(sp, "name", "") or (card_dict.get("name") if card_dict else "") or "").strip()
        if nm:
            spell_by_name[nm.lower()] = {
                "mv": _spell_mana_value(sp, card_dict),
                "text": str(card_dict.get("oracle_text") or "") if card_dict else "",
                "type": str(card_dict.get("type_line") or "") if card_dict else "",
                "card_types": card_dict.get("card_types") if card_dict else (),
            }
    for hc in getattr(model, "hand", ()) or ():
        if not isinstance(hc, dict):
            continue
        nm = str(hc.get("name") or "").strip()
        if nm and nm.lower() not in spell_by_name:
            spell_by_name[nm.lower()] = {
                "mv": _spell_mana_value(None, hc),
                "text": str(hc.get("oracle_text") or ""),
                "type": str(hc.get("type_line") or ""),
                "card_types": hc.get("card_types") or (),
            }

    our_dicts = [b for b in (getattr(model, "ours", ()) or ()) if isinstance(b, dict)]
    our_count = len(our_dicts)
    all_ours_protected = bool(our_dicts) and all(
        bool(_HEXPROOF_OR_PROTECT_RE.search(str(b.get("oracle_text") or "")))
        or any(str(k).lower() in ("hexproof", "shroud", "indestructible") for k in (b.get("keywords") or ()))
        for b in our_dicts
    )

    aura_or_pump_casts = 0
    creature_casts = 0
    max_cast_mv = 0
    pre_combat_casts = 0
    for nm in casts:
        info = spell_by_name.get(str(nm).lower(), {})
        mv = _safe_int(info.get("mv"), 0)
        max_cast_mv = max(max_cast_mv, mv)
        type_str = f"{info.get('type', '')} {_type_tokens_str(info.get('card_types'))}"
        oracle_str = str(info.get("text") or "")
        is_creature = bool(_CREATURE_TYPE_RE.search(type_str))
        if is_creature:
            creature_casts += 1
        elif _AURA_OR_EQUIP_TYPE_RE.search(type_str) or _TARGETED_PUMP_RE.search(oracle_str):
            # Only non-creature Auras, Equipment, and targeted pump spells risk classic 2-for-1 blowouts
            aura_or_pump_casts += 1
        if nm not in post_combat:
            pre_combat_casts += 1

    our_life_now = _safe_int(getattr(model, "our_life", 20), 20)
    proj_life = _safe_int(life_after, our_life_now) if life_after is not None else our_life_now
    tight_survival = proj_life <= 4 or getattr(line, "dead_at", None) == 2

    attack_count = len(attacks)
    all_in_attack = attack_count > 0 and our_count > 0 and attack_count >= our_count
    untapped_attack_into_blockers = attack_count > 0 and window.untapped_blockers > 0
    sweeper_overextend = creature_casts > 0 and (our_count + creature_casts) >= 3 and not all_ours_protected
    tapped_out_single_bomb = len(casts) == 1 and max_cast_mv >= 3 and not held

    return {
        "cast_count": len(casts),
        "pre_combat_casts": pre_combat_casts,
        "aura_or_pump_casts": aura_or_pump_casts,
        "creature_casts": creature_casts,
        "max_cast_mv": max_cast_mv,
        "attack_count": attack_count,
        "held_count": len(held),
        "all_ours_protected": all_ours_protected,
        "proj_life": proj_life,
        "opp_life_after": opp_life_after,
        "tight_survival": tight_survival,
        "all_in_attack": all_in_attack,
        "attack_into_blockers": untapped_attack_into_blockers,
        "sweeper_overextend": sweeper_overextend,
        "tapped_out_single_bomb": tapped_out_single_bomb,
    }


def _evaluate_sample_impact(
    response: str,
    exposure: dict[str, Any],
    base_cls: int,
    base_v: float,
    window: OpponentManaWindow,
) -> tuple[float, bool, bool]:
    """Return ``(value_delta, is_blowout, is_lethal_flip)`` for one sampled opponent response."""
    if response == "none":
        return 0.0, False, False

    held_cushion = 0.65 if exposure["held_count"] > 0 else 1.0
    protected = exposure["all_ours_protected"]

    if response == "instant_removal":
        if exposure["aura_or_pump_casts"] > 0 and not protected:
            flip = exposure["tight_survival"] or (
                exposure["all_in_attack"] and window.threat_power >= exposure["proj_life"]
            )
            return (-6.2 * held_cushion, True, flip)
        if exposure["attack_count"] > 0 and not protected:
            flip = exposure["tight_survival"] and exposure["all_in_attack"]
            delta = -3.4 * held_cushion if flip else -2.2 * held_cushion
            return (delta, flip or exposure["all_in_attack"], flip)
        if exposure["creature_casts"] > 0 and not protected:
            return (-1.6 * held_cushion, False, False)
        return (-0.4 * held_cushion, False, False)

    if response == "counterspell":
        if exposure["tapped_out_single_bomb"]:
            flip = exposure["tight_survival"]
            return (-4.8 * held_cushion, True, flip)
        if exposure["cast_count"] >= 2:
            return (-1.8 * held_cushion, False, False)
        if exposure["cast_count"] == 1:
            return (-2.8 * held_cushion, exposure["max_cast_mv"] >= 2, False)
        return (0.0, False, False)

    if response == "combat_trick":
        if exposure["attack_into_blockers"]:
            flip = exposure["tight_survival"] or (
                exposure["all_in_attack"] and window.threat_power + 3 >= exposure["proj_life"]
            )
            return (-4.5 * held_cushion, True, flip)
        if exposure["all_in_attack"] and window.threat_power > 0:
            flip = window.threat_power + 3 >= exposure["proj_life"]
            return (-3.6 * held_cushion if flip else -1.5 * held_cushion, flip, flip)
        return (-0.3 * held_cushion, False, False)

    if response == "bounce_tempo":
        if exposure["aura_or_pump_casts"] > 0 and not protected:
            return (-5.4 * held_cushion, True, exposure["tight_survival"])
        if exposure["attack_count"] > 0 and exposure["max_cast_mv"] >= 3 and not protected:
            return (-2.8 * held_cushion, True, False)
        if exposure["attack_count"] > 0 and not protected:
            return (-1.6 * held_cushion, False, False)
        return (-0.3 * held_cushion, False, False)

    if response == "flash_blocker":
        if exposure["attack_count"] > 0:
            flip = exposure["tight_survival"] and exposure["all_in_attack"]
            return (-2.6 * held_cushion, exposure["all_in_attack"], flip)
        return (-0.2 * held_cushion, False, False)

    if response == "sweeper_next":
        if exposure["sweeper_overextend"]:
            return (-4.2 * held_cushion, True, False)
        if exposure["creature_casts"] > 0:
            return (-1.4 * held_cushion, False, False)
        return (0.0, False, False)

    return 0.0, False, False


def stress_test_lines(
    search_result: Any,
    game_state: dict[str, Any] | None = None,
    *,
    n_samples: int = DEFAULT_STRESS_SAMPLES,
) -> BeliefStressReport:
    """Run deterministic belief-sampled opponent counterplay stress tests on top searched lines."""
    t0 = time.perf_counter()
    model = getattr(search_result, "model", None)
    lines = list(getattr(search_result, "lines", ()) or ())[:MAX_STRESS_LINES]
    window = extract_opponent_window(model, game_state)
    priors = compute_response_priors(window)
    samples_n = max(16, min(256, _safe_int(n_samples, DEFAULT_STRESS_SAMPLES)))

    active_priors = {k: v for k, v in priors.items() if v > 0.02}
    if not lines or window.hand_count <= 0 or not active_priors:
        return BeliefStressReport(
            active=False,
            samples_per_line=0,
            total_samples=0,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            opponent_window=window,
            response_priors=priors,
            lines=(),
            recommended_index=0,
            reranked=False,
            rerank_reason="",
        )

    p_none = 1.0
    for p in active_priors.values():
        p_none *= max(0.0, 1.0 - p)
    p_any = max(0.0, min(0.92, 1.0 - p_none))
    sum_p = sum(active_priors.values()) or 1.0
    ordered_responses = sorted(active_priors.items())
    cdf: list[tuple[float, str]] = []
    acc = 0.0
    for r_name, p_i in ordered_responses:
        acc += p_any * (p_i / sum_p)
        cdf.append((acc, r_name))

    seed_parts = [
        str(_safe_int(getattr(model, "turn", 0), 0)),
        str(_safe_int(getattr(model, "our_life", 20), 20)),
        str(_safe_int(getattr(model, "opp_life", 20), 20)),
        str(window.open_mana),
        "".join(sorted(window.open_colors)),
        str(window.hand_count),
        "|".join(str(line.summary()) for line in lines),
    ]
    seed_int = int(hashlib.sha256(":".join(seed_parts).encode("utf-8")).hexdigest()[:12], 16)
    rng = random.Random(seed_int)

    sampled_responses: list[str] = []
    for _ in range(samples_n):
        u = rng.random()
        picked = "none"
        for thresh, r_name in cdf:
            if u < thresh:
                picked = r_name
                break
        sampled_responses.append(picked)

    line_scores: list[LineStressScore] = []
    for idx, line in enumerate(lines):
        exposure = _classify_line_exposure(line, model, window)
        base_cls = _safe_int(getattr(line, "cls", ALIVE), ALIVE)
        base_v = float(getattr(line, "v", 0.0) or 0.0)
        base_outcome = str(getattr(line, "outcome", "unknown"))

        blowouts = 0
        lethal_flips = 0
        delta_sum = 0.0
        hits: dict[str, int] = {}
        worst_impact_by_kind: dict[str, float] = {}

        for resp in sampled_responses:
            delta, is_blowout, is_flip = _evaluate_sample_impact(resp, exposure, base_cls, base_v, window)
            delta_sum += delta
            if is_blowout:
                blowouts += 1
                hits[resp] = hits.get(resp, 0) + 1
                worst_impact_by_kind[resp] = worst_impact_by_kind.get(resp, 0.0) + abs(delta)
            if is_flip:
                lethal_flips += 1

        blowout_pct = round(100.0 * blowouts / samples_n, 1)
        resilience_pct = round(max(0.0, 100.0 - blowout_pct), 1)
        lethal_flip_pct = round(100.0 * lethal_flips / samples_n, 1)
        expected_v = round(base_v + (delta_sum / samples_n), 2)

        worst_resp = (
            max(worst_impact_by_kind.items(), key=lambda kv: kv[1])[0] if worst_impact_by_kind else "none"
        )

        flags: list[str] = []
        if (
            exposure["aura_or_pump_casts"] > 0
            and not exposure["all_ours_protected"]
            and priors["instant_removal"] >= 0.15
        ):
            flags.append("aura_2for1_risk")
        if exposure["tapped_out_single_bomb"] and priors["counterspell"] >= 0.15:
            flags.append("counter_tempo_risk")
        if exposure["attack_into_blockers"] and priors["combat_trick"] >= 0.15:
            flags.append("combat_trick_risk")
        if exposure["sweeper_overextend"] and priors["sweeper_next"] >= 0.15:
            flags.append("sweeper_overextend")
        if lethal_flip_pct >= 15.0:
            flags.append("lethal_crackback_flip")

        label_map = {
            "instant_removal": "instant removal",
            "counterspell": "counterspell",
            "combat_trick": "combat trick",
            "bounce_tempo": "bounce",
            "flash_blocker": "flash blocker",
            "sweeper_next": "board wipe",
        }
        if blowout_pct >= 30.0 and worst_resp in label_map:
            note = f"{int(round(blowout_pct))}% blowout risk vs {label_map[worst_resp]} ({window.mana_summary()})"
        elif blowout_pct >= 15.0 and worst_resp in label_map:
            note = f"Watch {label_map[worst_resp]} ({int(round(resilience_pct))}% resilient)"
        else:
            note = f"{int(round(resilience_pct))}% resilient vs {window.mana_summary()}"

        line_scores.append(
            LineStressScore(
                line_index=idx,
                summary=str(line.summary()),
                base_outcome=base_outcome,
                base_v=round(base_v, 2),
                samples=samples_n,
                resilience_pct=resilience_pct,
                blowout_pct=blowout_pct,
                lethal_flip_pct=lethal_flip_pct,
                expected_v=expected_v,
                worst_response=worst_resp,
                response_hits=hits,
                risk_flags=tuple(flags),
                note=note,
            )
        )

    best_idx = 0
    reranked = False
    rerank_reason = ""
    if len(line_scores) >= 2:
        top0 = line_scores[0]
        top0_cls = _safe_int(getattr(lines[0], "cls", ALIVE), ALIVE)
        top0_immediate_win = top0_cls == WIN and getattr(lines[0], "win_at", None) == 1
        if not top0_immediate_win and top0_cls != DEAD:
            candidates = [
                (i, ls)
                for i, ls in enumerate(line_scores[1:], start=1)
                if _safe_int(getattr(lines[i], "cls", ALIVE), ALIVE) >= top0_cls
                and ls.resilience_pct >= top0.resilience_pct + 12.0
                and ls.expected_v >= top0.expected_v + 0.5
            ]
            if candidates:
                candidates.sort(key=lambda pair: (-pair[1].expected_v, -pair[1].resilience_pct, pair[0]))
                best_idx, chosen = candidates[0]
                reranked = True
                rerank_reason = (
                    f"Line #{best_idx + 1} ({chosen.resilience_pct:.0f}% resilient) avoids "
                    f"{top0.worst_response.replace('_', ' ')} blowout on Line #1 ({top0.resilience_pct:.0f}%)"
                )

    return BeliefStressReport(
        active=True,
        samples_per_line=samples_n,
        total_samples=samples_n * len(line_scores),
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        opponent_window=window,
        response_priors=priors,
        lines=tuple(line_scores),
        recommended_index=best_idx,
        reranked=reranked,
        rerank_reason=rerank_reason,
    )
