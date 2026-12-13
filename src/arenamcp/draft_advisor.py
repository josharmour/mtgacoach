"""Explain draft choices from current card rules and the actual drafted pool."""

from __future__ import annotations

import concurrent.futures
import contextlib
import html
import json
import logging
import re
import threading
import time
from collections import Counter
from typing import Any

from arenamcp.draft_facts import reason_corrections
from arenamcp.draft_guidance import (
    COLOR_LETTERS,
    FormatContext,
    _is_contested_early_card,
    _is_narrow_wheel_candidate,
    analyze_pool,
    compute_lane,
    detect_two_card_combos,
    is_ordinary_basic,
    is_power_locked_pool,
    normalize_card,
    opening_pick,
)
from arenamcp.draft_plan import deck_build_discipline_note, heavy_pip_cut_candidates, plan_colors
from arenamcp.limited_rules import rules_profile, synergy_evidence, synergy_graph
from arenamcp.set_primer import normalize_colors

logger = logging.getLogger(__name__)

_PIP_RE = re.compile(r"\{(.*?)\}")

# Proxy call classes (backends/proxy.py CALL_CLASSES) for the metrics lines.
DRAFT_PICK_CALL_CLASS = "draft.pick"
DRAFT_BUILD_CALL_CLASS = "draft.build"

# Bounded native thinking policy for draft.pick calls (Gemma-4 + MTP enforces
# thinking_token_budget cleanly within the pick timeout).
DRAFT_PICK_DEFAULT_TIMEOUT_S = 12.0
DRAFT_PICK_BASE_MAX_TOKENS = 1200
DRAFT_PICK_THINKING_MIN_TIMEOUT_S = 5.0
DRAFT_PICK_THINKING_MIN_CLOCK_S = 10.0
DRAFT_PICK_UNRATED_BUDGET = 256
DRAFT_PICK_OPENING_BUDGET = 256
DRAFT_PICK_PIVOTAL_BUDGET = 192
DRAFT_BUILD_THINKING_MIN_TIMEOUT_S = 10.0
DRAFT_BUILD_THINKING_BUDGET = 768

_ACTIVE_PICK_LOCK = threading.Lock()
_ACTIVE_PICK_COND = threading.Condition(_ACTIVE_PICK_LOCK)
_ACTIVE_PICK_COUNT = 0


def active_draft_pick_count() -> int:
    """Return the number of currently in-flight ``draft.pick`` model calls."""
    with _ACTIVE_PICK_LOCK:
        return _ACTIVE_PICK_COUNT


def wait_until_draft_pick_idle(timeout: float = 15.0) -> bool:
    """Block until no ``draft.pick`` call is active so background tasks yield cleanly."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _ACTIVE_PICK_COND:
        while _ACTIVE_PICK_COUNT > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            _ACTIVE_PICK_COND.wait(timeout=remaining)
        return True


@contextlib.contextmanager
def _track_active_draft_pick():
    global _ACTIVE_PICK_COUNT
    with _ACTIVE_PICK_COND:
        _ACTIVE_PICK_COUNT += 1
    try:
        yield
    finally:
        with _ACTIVE_PICK_COND:
            _ACTIVE_PICK_COUNT = max(0, _ACTIVE_PICK_COUNT - 1)
            if _ACTIVE_PICK_COUNT == 0:
                _ACTIVE_PICK_COND.notify_all()


_BAND_RANK = {
    "rarely played": 0,
    "weak": 1,
    "below average": 2,
    "average": 3,
    "good": 4,
    "strong": 5,
}


def _call_labels(backend: Any, call_class: str, **extra: Any) -> dict[str, Any]:
    """Optional ProxyBackend kwargs accepted by ``backend.complete`` (older/test ones: none).

    Passing an unknown keyword would hit the TypeError fallback below, which
    also drops the budget and the JSON response format.
    """
    try:
        from arenamcp.game_plan import accepted_call_kwargs
    except Exception:  # pragma: no cover - the label is optional
        return {}
    return accepted_call_kwargs(backend, call_class=call_class, **extra)


DRAFT_SYSTEM_PROMPT = """You are an expert Limited draft coach. Build a playable, coherent deck
from the cards the player ACTUALLY picked. Card rules in the supplied pack and pool
are authoritative; do not invent abilities or rely on memorized card names.

Choose exactly picks_required cards from this pack. In PickTwo, evaluate the TWO
cards together: their interaction, colors, curve, and combined contribution matter.
Explain each pick's actual function and, where relevant, how it works with a NAMED
card already in the pool. Shared creature types or words alone are not synergy:
identify an enabler, its payoff, the triggering condition, and sufficient support.
Examples: scry/surveil enables a Thopter payoff; artifact tokens enable a Dragon
replacement effect; cheap creatures give counters and combat tricks useful targets.
Do not imply that every card that draws a card enables scry or surveil.
Adding loyalty counters is not activating a loyalty ability. Bounce does not
destroy a creature or trigger its death abilities. Different counter types are
not interchangeable. A hybrid symbol can be paid with either of its colors;
it does not inherently require a splash. Tricks are not early creature plays.
Read related_faces too: prepared spells, Adventures, and alternate faces have
their own costs and conditions. Do not treat a linked spell as freely repeatable.

Early picks should preserve flexibility. As the actual pool develops, settle on
supported main colors and a specific game plan. Continue that plan unless card
quality, real pool support, or mana justify changing it; explain a change.
Lane discipline (how strong drafters commit): picks 1-4 of pack 1 take the best
card and declare NO lane (lane = ""); keep plan open without prescribing a deck. From pick
5 on, a lane may be declared only when the ACTUAL pool already casts at least two
cards in it and no other pair casts clearly more; a single bomb is a lean, not a
lane. color_signals (0-1 per color) say how strongly good cards of that color have
been arriving late, i.e. what the table is passing: when the pool is close between
pairs, settle toward the colors that are flowing and away from ones that are cut.
previous_lane is the committed lane: keep lane equal to it unless the pool now
casts at least two more cards in another pair (three from pack 2 on, since
abandoning picks costs more as the pool grows; one fewer when that pair is clearly
flowing or its cards are clearly stronger than the held lane's). One strong
off-color card is a speculative pick or a splash, never a new lane; a change must
name the pool cards that support the new pair. A lane the pool does not support is
discarded.
Previous advice is provisional: the user may have picked different cards. Never
count a previous recommendation as owned unless it appears in the actual pool.
Prefer early creatures, interaction, fixing, and missing enablers over more expensive
payoffs or combat tricks when the deck lacks bodies. Track cheap plays, creature
density, removal, mana requirements, and top-end saturation. Avoid a deck of five-mana
creatures and buffs with no early board. Off-color cards need realistic fixing.
Do not spend picks on ordinary basic lands while useful spells remain in the pack.

Start with standalone card quality and castability, then weigh demonstrated deck fit.
Opening picks (draft_stage = "opening") take standalone power and flexibility:
an empty or tiny pool has no binding curve holes or synergy requirements. Do not
prefer an ordinary role-player because it fits a speculative deck or future cards.
Once a supported lane exists, compare the following factors together:
1. Quality: quality_band (strong / good / average / below average / weak /
   rarely played / unknown) summarizes 17lands results; "unknown" is not weak.
   Quality is a baseline, not merely a tie-breaker. A narrow synergy link does not
   by itself make a weak card better than a strong, playable standalone card.
2. Castability: account for real fixing and costs (deck_plan, previous_lane).
3. The planned archetype: set_strategy is this set's pre-draft research (archetype
   tiers, plans, engines, payoffs, enablers, synergy notes, traps). When
   expert_draft_strategy is supplied, treat it as authoritative format-specific
   draft coaching (format thesis, phase navigation, pack/pool trap, bomb, and
   synergy callouts, and archetype priorities for this set or Cube). deck_plan lists
   the live archetypes for this pool, each with its engine and what the pool already
   holds (creatures, two-drops, removal, card advantage, finishers, engine enablers
   and payoffs). Fill what the deck lacks: a payoff when enablers are plentiful,
   enablers when payoffs wait for them, removal and early creatures when short.
4. Rules-text synergy with cards ALREADY drafted (supported_synergies, card text).
   A supported link is not necessarily profitable: weigh activation costs, lost
   mana production, and leave-the-battlefield effects such as returning an exiled enemy.
   Read edge cautions: source_id identifies the card whose sacrifice has the cost.
heuristic_rankings is a fallible deterministic estimate (rank, deck_value,
quality_band, why). With unknown ratings, inspect card rules rather than treating
its order as measured card quality. Explain why the strongest plausible alternative
loses, including any power sacrificed for fit. Never cite win-rate numbers; none are supplied. If card
rules are missing, say so and avoid invented synergy.
For Cube events, retail-set archetype tiers and ratings are not Cube evidence.
Never invent a tier for a color pair. In Powered Cube explicitly compare fast mana,
efficient card advantage and standalone engines against ordinary curve fillers,
especially before a lane is established. Evaluate mana artifacts as acceleration,
not just as future sacrifice fodder. Distinguish cards actually in our pool from
support we might see later; possible future Moxes do not establish an artifact deck.
Wheel-aware early ordering (especially Pack 1 and Pack 3 picks 1-5): weigh wheel
probability — prioritize contested 1-mana interaction and dual/fetchland fixing ahead
of narrow high-CMC (6+) or heavy-pip ({B}{B}{B}, double-pip 6-drop) payoffs likely to
wheel back around the table; reward zero-commitment colorless power and synergy hubs.
Power-locked Pack 2-3 fixing & 2-card combos: once pool_summary shows
power_locked_fixing_priority (high bomb/win-con density already secured in Pack 2-3),
elevate dual, rainbow, and fetchland fixing above replaceable mid-tier spells so your
bombs are consistently castable. When combo_pairs highlights a verified 2-card combo
completing a card already in your pool (such as Draw-7 + Draw-Lock, target-trigger
engine + {0}/{1} Equip, Equipment tutor + payoff Equipment, or Show and Tell + payoff),
explicitly weigh completing the combo!

Pick ONLY from pack_choices: every picks[].grp_id must appear in pickable_grp_ids.
already_drafted_not_pickable lists cards we already own; they can never be picked again.
Return ONLY JSON:
{"picks": [{"grp_id": 123, "reason": "1-2 concise sentences explaining why",
"synergy_with": []}], "plan": "one sentence describing the deck's supported theme",
"lane": "the plan's main colors as a WUBRG code such as UR (normally previous_lane), or an empty string while open",
"needs": ["up to three concrete remaining needs"],
"alternative": {"grp_id": 789, "reason": "why it loses to the chosen pick(s)"}}
lane must be exactly the main colors the plan names (an archetype or guild such as
Izzet is UR); a splash or a color merely kept open is never part of lane.
synergy_with may contain only pool_grp_id values of already drafted cards (or the other chosen card)
that supported_synergies links to this pick; when supported_synergies is empty,
synergy_with must be []. Unsupported ids are discarded. Only assert named synergies
present in supported_synergies; it lists conservative rules-text enabler/payoff
links, not guaranteed trigger frequency. Explain the
actual condition and costs. For unmodeled interactions, explain card roles instead
of claiming a verified synergy. Loyalty counters never substitute for +1/+1 counters.
Read printed mana_cost literally: generic {1} is not a second colored pip or
colorless {C}. A card's color does not determine the mana its ability produces.
Putting Equipment onto the battlefield does not activate equip or waive its cost.
Living weapon and For Mirrodin attach that Equipment to their own created token;
attribute that attachment to the Equipment, not to a tutor or deployment ability.
When passing a higher quality_band card, alternative must identify the strongest
higher-band card left in the pack. Explain the concrete trade-off: the actual pool's
missing role (cite counts only if you counted them, or name the relevant owned cards),
what this pick adds, and what power you give up. "In lane" or "synergy" alone is not
an explanation. Distinguish a demonstrated shortage from a speculative preference;
say when the choice is uncertain. Never claim that deck fit proves higher win rate.
Include an alternative whenever a distinct unpicked card remains, including equal
or unknown bands. With no measured rating gap, use the strongest plausible
remaining heuristic candidate and explain the trade-off without claiming a
measured advantage. An alternative is optional only when no distinct unpicked
card remains. Keep each explanation under 40 words.
"""

DECK_SUNK_COST_DISCIPLINE_PROMPT = """Zero sunk-cost deckbuilding discipline: never force an early pick into the 40-card deck
merely because you drafted it early. When your primary colors (2-3 core colors) plus easy
single-pip splashes already supply 23+ strong playables, cut heavy-pip off-color spells
(such as {B}{B}{B} or {B}{B} off-color cards) and straining turn-1 off-color spells rather
than warping the mana base. Respect mana_base_cut_guidance when supplied.
"""


_TRAILING_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "but",
        "for",
        "in",
        "it",
        "of",
        "or",
        "still",
        "that",
        "the",
        "this",
        "to",
        "while",
        "with",
    }
)


def _text(value: Any, words: int = 40) -> str:
    if not isinstance(value, str):
        return ""
    tokens = value.split()
    if len(tokens) <= words:
        return " ".join(tokens)
    clipped = " ".join(tokens[:words])
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s|$)", clipped)]
    if ends and ends[-1] >= max(1, len(clipped) // 2):
        return clipped[: ends[-1]]
    breaks = [m.start() for m in re.finditer(r"[;,—–](?=\s|$)", clipped)]
    if breaks and breaks[-1] >= int(len(clipped) * 0.6):
        return clipped[: breaks[-1]].rstrip() + "…"
    kept = list(tokens[:words])
    while len(kept) > 1 and kept[-1].rstrip(",;:").lower() in _TRAILING_WORDS:
        kept.pop()
    return " ".join(kept).rstrip(" ,;:-") + "…"


def _plan_lane(plan: str, stated: Any, archetypes: list[dict] | None) -> dict[str, str]:
    """The lane the plan text names, overriding the model's ``lane`` when they disagree.

    2026-10-08 FRA: the plan said Izzet from P1p5 on while the spoken lane said
    blue-black, so the lane is recomputed from the plan; the model's own code
    counts only for a plan that names no colors.
    """
    stated = normalize_colors(stated) if isinstance(stated, str) and len(stated.strip()) <= 2 else ""
    parsed = plan_colors(plan, archetypes)
    if parsed.main and stated and stated != parsed.main:
        logger.warning(
            "Draft lane %s disagrees with the plan's colors %s (%s); using the plan",
            stated,
            parsed.main,
            plan,
        )
    return {"lane": parsed.main or ("" if parsed.uncommitted else stated), "splash": parsed.splash}


# 2026-10-10 FRA quick draft: the spoken lane went BG, RG, BG, UG, RG, UB, BG, BG
# over picks 3-10 because the model re-derived it from each pack's best card
# (P1p7 took a blue card while declaring red-green). Later that day a lane was
# declared red-green on pick 4 from one green card and held for four picks of
# blue cards. The rules below follow what strong drafters do (see the
# 2026-10-10 research in docs/DECISIONS.md): best card and no lane for the
# first picks, a lane only once the pool supports it, and a switch only when
# the pool clearly favours the other pair, with the bar rising in later packs.
LANE_OPEN_PICKS = 4  # pack 1 picks 1-4: best card, no lane declared
LANE_MIN_SUPPORT = 2  # a declared lane must already cast this many pool cards
LANE_SWITCH_MARGIN = 2  # pack 1: a switch needs this many more castable cards
LANE_SWITCH_MARGIN_LATE = 3  # pack 2 on: abandoning picks costs more

ALL_PAIRS = ("WU", "WB", "WR", "WG", "UB", "UR", "UG", "BR", "BG", "RG")


def _castable(card: Any, lane: str) -> bool:
    """Whether every colored pip of ``card`` can be paid from ``lane`` (hybrid: either half)."""
    pips = _PIP_RE.findall((card.mana_cost or "").split(" // ", 1)[0])
    colored = [{part.upper() for part in pip.split("/") if part.upper() in COLOR_LETTERS} for pip in pips]
    colored = [pip for pip in colored if pip]
    if not colored:
        return all(color in lane for color in card.colors)
    return all(pip & set(lane) for pip in colored)


def lane_support(pool: list[dict[str, Any]], lane: str) -> int:
    """How many colored nonland pool cards ``lane`` (one or two colors) casts outright."""
    if not 1 <= len(lane) <= 2:
        return 0
    count = 0
    for raw in pool:
        card = normalize_card(raw)
        if card.is_land or not card.colors:
            continue
        count += _castable(card, lane)
    return count


def best_support(pool: list[dict[str, Any]], width: int) -> tuple[str, int]:
    """(lane, support) of the pair (width 2) or single color (width 1) the pool casts most of."""
    lanes = ALL_PAIRS if width == 2 else tuple(COLOR_LETTERS)
    scored = [(lane_support(pool, lane), lane) for lane in lanes]
    support, lane = max(scored, default=(0, ""))
    return (lane, support) if support else ("", 0)


_FIXING_RE = re.compile(r"\badd\b[^.\n]*", re.IGNORECASE)
_BASIC_SUBTYPE_COLORS = {
    "plains": "W",
    "island": "U",
    "swamp": "B",
    "mountain": "R",
    "forest": "G",
}


def splash_supported(pool: list[dict[str, Any]], color: str) -> bool:
    """Whether the pool holds a source for ``color`` outside basics: a land or artifact that adds it or any color."""
    if not color:
        return False
    target = color.upper()
    for raw in pool:
        type_line = str(raw.get("type_line") or "").lower()
        if "basic land" in type_line:
            continue
        if target in {str(c).upper() for c in (raw.get("produced_mana") or [])}:
            return True
        if "land" in type_line:
            words = set(re.findall(r"[a-z]+", type_line))
            if any(_BASIC_SUBTYPE_COLORS.get(w) == target for w in words):
                return True
        text = html.unescape(re.sub(r"<[^>]+>", "", str(raw.get("oracle_text") or "")))
        for match in _FIXING_RE.finditer(text):
            clause = match.group(0).lower()
            if (
                "any color" in clause
                or "chosen color" in clause
                or f"{{{color.lower()}}}" in clause
                or f"{{o{color.lower()}}}" in clause
            ):
                return True
    return False


def validate_splash(pool: list[dict[str, Any]], lane: str, splash: str) -> tuple[str, str]:
    """(the splash to keep, why dropped): a splash needs fixing in the pool; a lane color is never a splash."""
    kept = "".join(c for c in normalize_colors(splash) if c not in lane) if splash else ""
    if not kept:
        return "", ""
    supported = "".join(c for c in kept if splash_supported(pool, c))
    dropped = "".join(c for c in kept if c not in supported)
    why = f"no fixing in the pool for a {dropped} splash" if dropped else ""
    return supported, why


# A pair is "flowing" when its colors' accumulated signal is this strong and
# this far above the alternative's.
SIGNAL_FLOWING = 0.5
SIGNAL_EDGE = 0.25
# Quality (mean GIH win rate of the castable cards) this far apart changes the
# switch margin by one: value above replacement, not raw card count.
QUALITY_EDGE = 0.02


def lane_signal(signals: dict[str, float] | None, lane: str) -> float:
    """Mean accumulated openness of a lane's colors (0 when unknown)."""
    if not signals or not lane:
        return 0.0
    return sum(float(signals.get(color, 0.0)) for color in lane) / len(lane)


def lane_quality(pool: list[dict[str, Any]], lane: str) -> float | None:
    """Mean GIH win rate of the colored pool cards the lane casts (None without ratings)."""
    rates = []
    for raw in pool:
        card = normalize_card(raw)
        if card.is_land or not card.colors or not _castable(card, lane):
            continue
        rate = raw.get("gih_wr")
        if isinstance(rate, (int, float)):
            rates.append(float(rate) / (100.0 if rate > 1 else 1.0))
    return sum(rates) / len(rates) if rates else None


def _flowing(signals: dict[str, float] | None, lane: str, against: str) -> bool:
    mine, theirs = lane_signal(signals, lane), lane_signal(signals, against)
    return mine >= SIGNAL_FLOWING and mine >= theirs + SIGNAL_EDGE


def _signal_note(signals: dict[str, float] | None, lane: str) -> str:
    return f"{lane} signal {lane_signal(signals, lane):.2f}" if signals else ""


def validate_lane(
    previous: str,
    proposed: str,
    pool: list[dict[str, Any]],
    *,
    pack_number: int = 1,
    pick_number: int = 1,
    signals: dict[str, float] | None = None,
) -> tuple[str, str]:
    """(the lane to use, why) given the committed lane, the model's proposal, the pool and the table's signals.

    - Pack 1 picks 1-4 with nothing committed: no lane, whatever is proposed.
    - Declaring from open: the proposed lane must cast at least
      ``LANE_MIN_SUPPORT`` pool cards and be within one card of the best lane
      of its width (a pair or a single main color); two short is enough when
      the proposed colors are clearly flowing, and a lane within one card is
      refused when a better-supported lane is clearly flowing instead.
    - Settling the second color (U -> UB) uses the same tests.
    - Switching a committed lane needs ``LANE_SWITCH_MARGIN`` more castable
      cards than the held lane (``LANE_SWITCH_MARGIN_LATE`` from pack 2 on),
      one fewer when the new pair is flowing or its cards are clearly
      stronger, one more when the held lane's cards are clearly stronger.
      Proposing fewer colors than the committed lane, or none, never
      un-commits it.
    """
    previous = normalize_colors(previous) if previous else ""
    proposed = normalize_colors(proposed) if proposed and len(proposed) <= 2 else ""
    if proposed == previous:
        return previous, ""

    def declare(label: str) -> tuple[str, str] | None:
        support = lane_support(pool, proposed)
        best_lane, best = best_support(pool, len(proposed))
        signal = _signal_note(signals, proposed)
        if support < LANE_MIN_SUPPORT:
            return None, f"{proposed} casts {support} pool card(s); best {best_lane or 'none'} casts {best}"
        if support >= best - 1:
            if (
                best_lane
                and best_lane != proposed
                and best >= support
                and _flowing(signals, best_lane, proposed)
            ):
                return None, (
                    f"{best_lane} casts {best} and is flowing ({_signal_note(signals, best_lane)}) "
                    f"vs {proposed} ({support}, {signal})"
                )
            return proposed, f"{label}: the pool casts {support} cards in {proposed}" + (
                f" ({signal})" if signal else ""
            )
        if support >= best - 2 and _flowing(signals, proposed, best_lane):
            return (
                proposed,
                f"{label} on the signal: {proposed} is flowing ({signal}), casts {support} vs best {best}",
            )
        return None, f"{proposed} casts {support} pool card(s); best {best_lane or 'none'} casts {best}"

    if not previous:
        if not proposed:
            return "", ""
        if pack_number <= 1 and pick_number <= LANE_OPEN_PICKS:
            return "", f"picks 1-{LANE_OPEN_PICKS} take the best card; no lane yet"
        lane, why = declare("declared")
        return (lane, why) if lane else ("", f"stay open: {why}")
    if len(previous) == 1 and len(proposed) == 2 and previous in proposed:
        lane, why = declare("second color settled")
        return (lane, why) if lane else (previous, f"held at {previous}: {why}")
    if len(proposed) < len(previous):
        return previous, f"held at {previous}: a committed lane is not dropped for '{proposed or 'open'}'"
    margin = LANE_SWITCH_MARGIN if pack_number <= 1 else LANE_SWITCH_MARGIN_LATE
    notes = []
    if _flowing(signals, proposed, previous):
        margin -= 1
        notes.append(f"{proposed} is flowing")
    held_q, new_q = lane_quality(pool, previous), lane_quality(pool, proposed)
    if held_q is not None and new_q is not None:
        if new_q >= held_q + QUALITY_EDGE:
            margin -= 1
            notes.append(f"{proposed} cards stronger ({new_q:.3f} vs {held_q:.3f})")
        elif held_q >= new_q + QUALITY_EDGE:
            margin += 1
            notes.append(f"{previous} cards stronger ({held_q:.3f} vs {new_q:.3f})")
    margin = max(1, margin)
    mine, theirs = lane_support(pool, previous), lane_support(pool, proposed)
    extra = f"; {', '.join(notes)}" if notes else ""
    if theirs >= mine + margin:
        return proposed, f"switch: the pool casts {theirs} cards in {proposed} vs {mine} in {previous}{extra}"
    return previous, f"held at {previous}: {proposed} casts {theirs} vs {mine} (needs +{margin}{extra})"


def _band_from_gih(gih: Any) -> str:
    """A coarse 17lands band when the caller supplied a raw GIH win rate (no set baseline)."""
    if isinstance(gih, bool) or not isinstance(gih, (int, float)) or gih <= 0:
        return "unknown"
    rate = float(gih) / (100.0 if gih > 1 else 1.0)
    for floor, word in ((0.60, "strong"), (0.57, "good"), (0.54, "average"), (0.52, "below average")):
        if rate >= floor:
            return word
    return "weak"


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if val == val else None


def _card_quality_band(card: dict[str, Any]) -> str:
    raw = str(card.get("quality_band") or "").strip().lower()
    if raw in _BAND_RANK:
        return raw
    return _band_from_gih(card.get("gih_wr"))


def _is_unrated_pack(cards: list[dict[str, Any]], evaluations: list[dict[str, Any]]) -> bool:
    """True when the pack lacks 17Lands card ratings (e.g. Cube or day-1 unrated sets)."""
    nonbasics = [c for c in cards if not is_ordinary_basic(str(c.get("name") or ""))]
    sample = nonbasics or cards
    if not sample:
        return False
    rated_ids: set[int] = set()
    rated_cards = 0
    for card in sample:
        if _card_quality_band(card) in _BAND_RANK:
            rated_cards += 1
            gid = card.get("grp_id")
            if isinstance(gid, int) and not isinstance(gid, bool):
                rated_ids.add(gid)
    rated_evals = 0
    for row in evaluations:
        if not isinstance(row, dict):
            continue
        if _card_quality_band(row) in _BAND_RANK:
            rated_evals += 1
            gid = row.get("grp_id")
            if isinstance(gid, int) and not isinstance(gid, bool):
                rated_ids.add(gid)
    rated_count = max(rated_cards, len(rated_ids), min(rated_evals, len(sample)))
    if rated_count == 0:
        return True
    return len(sample) >= 3 and rated_count * 2 < len(sample)


def _has_close_top_candidates(
    cards: list[dict[str, Any]],
    evaluations: list[dict[str, Any]],
    required: int,
) -> bool:
    """True when the #required vs #(required+1) rated candidates are genuinely close."""
    rows = [row for row in evaluations if isinstance(row, dict)]
    if len(rows) >= required + 1:
        if all(isinstance(row.get("rank"), int) and not isinstance(row.get("rank"), bool) for row in rows):
            rows = sorted(rows, key=lambda row: row["rank"])
        top = rows[required - 1]
        runner_up = rows[required]
        top_score = _finite_number(top.get("score"))
        next_score = _finite_number(runner_up.get("score"))
        if top_score is not None and next_score is not None:
            threshold = 6.0 if max(abs(top_score), abs(next_score)) > 15.0 else 0.6
            if top_score - next_score <= threshold:
                return True
            top_gih = _finite_number(top.get("gih_wr"))
            next_gih = _finite_number(runner_up.get("gih_wr"))
            if top_gih and next_gih and top_gih > 0 and next_gih > 0:
                if (next_gih / (100.0 if next_gih > 1 else 1.0)) > (
                    top_gih / (100.0 if top_gih > 1 else 1.0)
                ):
                    return True
            top_band = _BAND_RANK.get(_card_quality_band(top))
            next_band = _BAND_RANK.get(_card_quality_band(runner_up))
            return top_band is not None and next_band is not None and next_band > top_band

        top_band = _BAND_RANK.get(_card_quality_band(top))
        next_band = _BAND_RANK.get(_card_quality_band(runner_up))
        top_dv = _finite_number(top.get("deck_value"))
        next_dv = _finite_number(runner_up.get("deck_value"))
        has_dv = top_dv is not None and next_dv is not None
        if top_band is not None and next_band is not None:
            if next_band > top_band:
                return True
            if top_band == next_band:
                return not has_dv or (top_dv - next_dv <= 0.8)
            if top_band - next_band == 1:
                return has_dv and (next_dv >= top_dv - 0.35)
            return has_dv and (next_dv >= top_dv + 1.0)
        if has_dv:
            return top_dv - next_dv <= 0.6
        return False

    sample = [c for c in cards if not is_ordinary_basic(str(c.get("name") or ""))]
    if len(sample) <= required:
        return False
    gih_rates = [
        val / (100.0 if val > 1 else 1.0)
        for c in sample
        if (val := _finite_number(c.get("gih_wr"))) is not None and val > 0
    ]
    if len(gih_rates) >= required + 1:
        gih_rates.sort(reverse=True)
        return gih_rates[required - 1] - gih_rates[required] <= 0.025
    comp_scores = [val for c in sample if (val := _finite_number(c.get("composite_score"))) is not None]
    if len(comp_scores) >= required + 1:
        comp_scores.sort(reverse=True)
        return comp_scores[required - 1] - comp_scores[required] <= 6.0
    band_ranks = [_BAND_RANK[band] for c in sample if (band := _card_quality_band(c)) in _BAND_RANK]
    if len(band_ranks) >= required + 1:
        band_ranks.sort(reverse=True)
        return band_ranks[required - 1] == band_ranks[required]
    return False


def draft_pick_thinking_policy(
    pack: dict[str, Any],
    fallback: dict[str, Any],
    *,
    timeout_s: float,
    required: int,
) -> tuple[bool, str, int | None, int]:
    """Return ``(enable_thinking, reasoning_effort, thinking_token_budget, max_tokens)`` for ``draft.pick``.

    Keeps thinking OFF for forced/trivial late picks and tight clocks so we never
    miss a pick timer; enables bounded native ``thinking_token_budget`` for Cube /
    unrated packs, opening/pivotal picks, and close rated picks.
    """
    cards = pack.get("cards") or []
    nonbasics = [c for c in cards if not is_ordinary_basic(str(c.get("name") or ""))]
    if len(cards) <= required or len(nonbasics) <= required:
        return False, "none", None, DRAFT_PICK_BASE_MAX_TOKENS

    if timeout_s < DRAFT_PICK_THINKING_MIN_TIMEOUT_S:
        return False, "none", None, DRAFT_PICK_BASE_MAX_TOKENS
    remaining_clock = _finite_number(pack.get("remaining_clock_s"))
    if remaining_clock is not None and remaining_clock < DRAFT_PICK_THINKING_MIN_TIMEOUT_S:
        return False, "none", None, DRAFT_PICK_BASE_MAX_TOKENS
    pick_seconds = _finite_number(pack.get("pick_seconds_remaining"))
    if pick_seconds is not None and 0 < pick_seconds < DRAFT_PICK_THINKING_MIN_CLOCK_S:
        return False, "none", None, DRAFT_PICK_BASE_MAX_TOKENS

    pool = pack.get("picked_cards") or []
    pack_num = int(pack.get("pack_number") or 1)
    picks_per_pass = max(1, int(pack.get("picks_per_pack") or 1))
    raw_pick = pack.get("pick_number")
    pick_num = (
        int(raw_pick)
        if isinstance(raw_pick, int) and not isinstance(raw_pick, bool) and raw_pick > 0
        else None
    )

    late_threshold = 6 if picks_per_pass >= 2 else 12
    is_late = pick_num is not None and pick_num >= late_threshold
    if is_late and len(nonbasics) <= required + 1:
        return False, "none", None, DRAFT_PICK_BASE_MAX_TOKENS

    event_name = str(pack.get("event_name") or pack.get("set_code") or "")
    evaluations = fallback.get("evaluations") if isinstance(fallback, dict) else None
    eval_rows = evaluations if isinstance(evaluations, list) else []
    is_cube = "cube" in event_name.casefold()
    is_unrated = is_cube or _is_unrated_pack(cards, eval_rows)
    close_pick = False if is_unrated else _has_close_top_candidates(cards, eval_rows, required)

    if is_late and len(nonbasics) <= required + 2:
        if is_unrated or close_pick:
            budget = DRAFT_PICK_PIVOTAL_BUDGET
        else:
            return False, "none", None, DRAFT_PICK_BASE_MAX_TOKENS
    elif is_unrated:
        budget = DRAFT_PICK_UNRATED_BUDGET
    else:
        opening = opening_pick(pack_num, pick_num, len(pool), picks_per_pass)
        is_early_p1 = pack_num == 1 and (
            opening or (pick_num is not None and 1 <= pick_num <= (4 if picks_per_pass >= 2 else 6))
        )
        if picks_per_pass >= 2:
            is_pivotal_pick = (pack_num == 2 and pick_num is not None and 1 <= pick_num <= 2) or (
                pack_num == 3 and pick_num == 1
            )
        else:
            is_pivotal_pick = (
                (pack_num == 1 and pick_num is not None and 7 <= pick_num <= 8)
                or (pack_num == 2 and pick_num is not None and 1 <= pick_num <= 3)
                or (pack_num == 3 and pick_num is not None and 1 <= pick_num <= 2)
            )
        if is_early_p1:
            budget = DRAFT_PICK_OPENING_BUDGET
        elif is_pivotal_pick or close_pick:
            budget = DRAFT_PICK_PIVOTAL_BUDGET
        else:
            return False, "none", None, DRAFT_PICK_BASE_MAX_TOKENS

    max_tokens = max(DRAFT_PICK_BASE_MAX_TOKENS, DRAFT_PICK_BASE_MAX_TOKENS + budget, budget + 768)
    return True, "low", budget, max_tokens


def draft_build_thinking_policy(*, timeout_s: float) -> tuple[bool, str, int | None]:
    """Return ``(enable_thinking, reasoning_effort, thinking_token_budget)`` for ``draft.build``.

    40-card deck building runs with bounded native thinking (768 tokens) when
    the caller provides at least ``DRAFT_BUILD_THINKING_MIN_TIMEOUT_S`` (10 s);
    tight timeouts stay fast/unthinking.
    """
    if timeout_s < DRAFT_BUILD_THINKING_MIN_TIMEOUT_S:
        return False, "none", None
    return True, "low", DRAFT_BUILD_THINKING_BUDGET


def _card_details(card: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_card(card)
    oracle = html.unescape(re.sub(r"<[^>]+>", "", str(card.get("oracle_text") or "")))
    lines = list(dict.fromkeys(line.strip() for line in oracle.splitlines() if line.strip()))
    return {
        "grp_id": card["grp_id"],
        "name": card.get("name", "Unknown"),
        "mana_cost": normalized.mana_cost,
        "mana_value": normalized.cmc,
        "colors": list(normalized.colors),
        "type_line": card.get("type_line", ""),
        "oracle_text": "\n".join(lines),
        "quality_band": card.get("quality_band") or _band_from_gih(card.get("gih_wr")),
        "power": card.get("power", ""),
        "toughness": card.get("toughness", ""),
        "related_faces": card.get("related_faces") or [],
        "rules_roles": rules_profile(card),
        **({"limited_role": normalized.limited_role} if normalized.limited_role else {}),
    }


def _answer_summary(payload: Any, cards: list[dict[str, Any]]) -> str:
    """A rejected answer in card names, so later reviews can judge the model, not just the error."""
    if not isinstance(payload, dict):
        return _text(json.dumps(payload, ensure_ascii=False, default=str), 60)
    names = {card["grp_id"]: card.get("name", "Unknown") for card in cards}

    def name(grp_id: Any) -> Any:
        return names.get(grp_id, grp_id) if isinstance(grp_id, int) else grp_id

    picks = payload.get("picks") if isinstance(payload.get("picks"), list) else []
    summary = [
        {
            "pick": name(pick.get("grp_id")),
            "synergy_with": [name(g) for g in pick.get("synergy_with") or []]
            if isinstance(pick.get("synergy_with"), list)
            else pick.get("synergy_with"),
            "reason": _text(pick.get("reason"), 40),
        }
        for pick in picks
        if isinstance(pick, dict)
    ]
    return json.dumps(
        {"picks": summary, "plan": _text(payload.get("plan"), 30)}, ensure_ascii=False, default=str
    )


_WIN_RATE_NOTE = re.compile(r"(?:GIH|WR|win rate)[^;|,]*\d|\d+(?:\.\d+)?%|\bz [+-]?\d", re.IGNORECASE)


def _without_win_rates(row: Any) -> Any:
    """A ranking row for the prompt with any win-rate figures left out."""
    if not isinstance(row, dict):
        return row
    clean = dict(row)
    for key in ("reason", "why"):
        if isinstance(clean.get(key), str):
            parts = re.split(r"\s*[;|]\s*", clean[key])
            clean[key] = "; ".join(part for part in parts if part and not _WIN_RATE_NOTE.search(part))
    for key in ("gih_wr", "win_rate", "score_breakdown"):
        clean.pop(key, None)
    return clean


def pool_summary(cards: list[dict[str, Any]]) -> dict[str, Any]:
    normalized = [normalize_card(card) for card in cards]
    lane = compute_lane(normalized, FormatContext())
    needs = analyze_pool(normalized, FormatContext(), lane)
    return {
        "main_colors": list(lane.main_colors[:2]),
        "creatures": needs.creatures,
        "early_plays": needs.early_plays,
        "removal": needs.removal,
        "five_plus_mana": needs.heavy_drops,
        "fixing": needs.fixing,
        "pool_size": len(cards),
    }


def _resolve_draft_strategy(
    explicit: Any = None,
    *,
    event_name: str = "",
    set_code: str = "",
) -> Any:
    """Return an explicit DraftStrategy or safely auto-load one for the event/set."""
    if explicit is not None:
        return explicit
    ev = str(event_name or "").strip()
    sc = str(set_code or "").strip()
    if not ev and not sc:
        return None
    try:
        from arenamcp.draft_strategy import load_draft_strategy

        return load_draft_strategy(event_name=ev, set_code=sc)
    except Exception as exc:
        logger.warning("Draft strategy unavailable for %s/%s: %s", ev, sc, exc)
        return None


def _format_pick_strategy(
    strategy: Any,
    *,
    pack_number: int,
    pick_number: int,
    lane_colors: str,
    pack_names: list[str],
    pool_names: list[str],
) -> str:
    if strategy is None:
        return ""
    if isinstance(strategy, str):
        return strategy.strip()
    formatter = getattr(strategy, "format_pick_context", None)
    if not callable(formatter):
        return ""
    try:
        return str(
            formatter(
                pack_number=pack_number,
                pick_number=pick_number,
                lane_colors=lane_colors,
                pack_names=pack_names,
                pool_names=pool_names,
            )
            or ""
        ).strip()
    except Exception as exc:
        logger.warning("Draft strategy pick context unavailable: %s", exc)
        return ""


def _format_deck_build_strategy(
    strategy: Any,
    *,
    pool_names: list[str],
    colors: str,
) -> str:
    if strategy is None:
        return ""
    if isinstance(strategy, str):
        return strategy.strip()
    formatter = getattr(strategy, "format_deck_build_context", None)
    if not callable(formatter):
        return ""
    try:
        return str(formatter(pool_names=pool_names, colors=colors) or "").strip()
    except Exception as exc:
        logger.warning("Draft strategy deck-build context unavailable: %s", exc)
        return ""


def _deck_colors_hint(fallback: dict[str, Any], pool: list[dict[str, Any]], lane: str) -> str:
    pool_main = ""
    if pool:
        pool_lane = compute_lane([normalize_card(card) for card in pool], FormatContext())
        pool_main = "".join(pool_lane.main_colors[:3])

    def _expand_three_color(hint: str) -> str:
        clean = "".join(c for c in str(hint or "").upper() if c in "WUBRG")
        if len(clean) == 2 and len(pool_main) == 3 and set(clean) < set(pool_main):
            return pool_main
        return clean or str(hint or "").strip()

    if isinstance(fallback.get("colors"), str) and fallback["colors"].strip():
        return fallback["colors"].strip()
    quality = fallback.get("quality")
    if isinstance(quality, dict) and quality.get("colors"):
        return str(quality["colors"])
    basics = fallback.get("basic_lands")
    if isinstance(basics, dict) and basics:
        major = [
            str(c).upper()
            for c, count in basics.items()
            if isinstance(count, (int, float)) and not isinstance(count, bool) and count >= 3
        ]
        if len(major) >= 2:
            return "".join(major)
        return "".join(str(c) for c, count in basics.items() if count)
    deck_plan = fallback.get("deck_plan")
    if isinstance(deck_plan, dict) and deck_plan.get("drafted_lane"):
        return _expand_three_color(str(deck_plan["drafted_lane"]))
    if lane:
        return _expand_three_color(lane)
    return pool_main


class DraftAdvisor:
    """One bounded model call per pick, with a validated deterministic fallback."""

    def __init__(self, backend: Any, timeout: float = DRAFT_PICK_DEFAULT_TIMEOUT_S) -> None:
        self._backend = backend
        self._timeout = timeout
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self._pending: concurrent.futures.Future | None = None
        self._event_name = ""
        self._pool_size = 0
        self._plan = ""
        self._lane = ""  # the validated pair the current plan commits to, "" while open
        self._splash = ""
        self._announced_strategy_key = ""

    def _announce_auto_strategy(self, strategy: Any, event_name: str, set_code: str) -> None:
        summary_fn = getattr(strategy, "summary_line", None)
        if not callable(summary_fn):
            return
        key = f"{event_name}|{set_code}|{getattr(strategy, 'key', '')}|{getattr(strategy, 'source', '')}"
        if key != self._announced_strategy_key:
            self._announced_strategy_key = key
            logger.info("[DRAFT STRATEGY] %s", summary_fn())

    def set_plan_context(self, plan: str, lane: str, splash: str) -> None:
        """Use the driver's accepted plan, not a recommendation it may veto."""
        self._plan, self._lane, self._splash = plan, lane, splash

    def _complete(
        self,
        message: str,
        system_prompt: str = DRAFT_SYSTEM_PROMPT,
        max_tokens: int = DRAFT_PICK_BASE_MAX_TOKENS,
        response_format: dict | None = None,
        call_class: str = DRAFT_PICK_CALL_CLASS,
        *,
        enable_thinking: bool | None = None,
        reasoning_effort: str | None = None,
        thinking_token_budget: int | None = None,
    ) -> str:
        from arenamcp.language import get_coach_language, is_non_english, language_prompt_instruction

        lang = get_coach_language()
        if is_non_english(lang):
            prose_fields = (
                ("plan", "cuts[].reason")
                if call_class == DRAFT_BUILD_CALL_CLASS
                else ("picks[].reason", "plan", "needs", "alternative.reason")
            )
            lang_inst = language_prompt_instruction(lang, json_prose_fields=prose_fields)
            if lang_inst:
                system_prompt = f"{system_prompt}\n\n{lang_inst}"
        try:
            kwargs: dict[str, Any] = {"temperature": 0.0, "request_timeout_s": self._timeout}
            if response_format:
                kwargs["response_format"] = response_format
            kwargs.update(
                _call_labels(
                    self._backend,
                    call_class,
                    enable_thinking=enable_thinking,
                    reasoning_effort=reasoning_effort,
                    thinking_token_budget=thinking_token_budget,
                )
            )
            return self._backend.complete(system_prompt, message, max_tokens, **kwargs)
        except TypeError:
            return self._backend.complete(system_prompt, message)

    # 2026-10-05 sealed: 2400 tokens let glm-5.3-flash spend 1284 on reasoning
    # and truncate the JSON (finish_reason=length), so the model review never ran.
    DECK_MAX_TOKENS = 8000

    def recommend_deck(
        self,
        fallback: dict[str, Any],
        *,
        draft_strategy: Any = None,
    ) -> dict[str, Any]:
        """Model review of the counted build: compares the scored candidates, validated, one retry."""
        from arenamcp.card_facts.limited_roles import rebind_attached_role
        from arenamcp.limited_deck import DECK_SYSTEM_PROMPT, _reviewed_set_record, validate_deck

        raw_pool = fallback.get("pool_cards") or []
        if not raw_pool or (self._pending is not None and not self._pending.done()):
            return fallback
        pool = [rebind_attached_role(card) for card in raw_pool]
        counts = Counter(card["grp_id"] for card in pool)
        unique = {card["grp_id"]: card for card in pool}
        raw_event_name = str(fallback.get("event_name") or "")
        raw_set_code = str(fallback.get("set_code") or "")
        if not raw_event_name and not raw_set_code:
            raw_event_name = self._event_name
        explicit_strategy = draft_strategy if draft_strategy is not None else fallback.get("draft_strategy")
        strategy = _resolve_draft_strategy(
            explicit_strategy,
            event_name=raw_event_name,
            set_code=raw_set_code,
        )
        if explicit_strategy is None and strategy is not None:
            self._announce_auto_strategy(strategy, raw_event_name, raw_set_code)
        colors_hint = _deck_colors_hint(fallback, pool, self._lane)
        strategy_text = _format_deck_build_strategy(
            strategy,
            pool_names=[str(card.get("name") or "") for card in pool if card.get("name")],
            colors=colors_hint,
        )
        deck_synergies = list(synergy_graph(pool))
        seen_syn = {
            (e.get("source_id"), e.get("payoff_id"), e.get("mechanic"))
            for e in deck_synergies
            if isinstance(e, dict)
        }
        for combo in detect_two_card_combos(pool, pool):
            key = (combo.pool_grp_id, combo.pack_grp_id, combo.combo_type)
            rev_key = (combo.pack_grp_id, combo.pool_grp_id, combo.combo_type)
            if key not in seen_syn and rev_key not in seen_syn:
                seen_syn.add(key)
                deck_synergies.append(
                    {
                        "source_id": combo.pool_grp_id,
                        "payoff_id": combo.pack_grp_id,
                        "mechanic": combo.combo_type,
                        "reason": combo.reason,
                    }
                )
        cut_info = heavy_pip_cut_candidates(pool, colors_hint, splash_colors=self._splash)
        cut_note = deck_build_discipline_note(pool, colors_hint, splash_colors=self._splash)
        payload_input: dict[str, Any] = {
            "target_size": 40,
            "previous_plan": self._plan,
            "supported_synergies": deck_synergies,
            **({"expert_draft_strategy": strategy_text} if strategy_text else {}),
            **(
                {
                    "mana_base_cut_guidance": {
                        "note": cut_note,
                        "primary_colors": cut_info["primary_colors"],
                        "core_playable_count": cut_info["core_playable_count"],
                        "recommended_cuts": cut_info["recommended_cuts"],
                    }
                }
                if cut_note
                else {}
            ),
            "set_strategy": fallback.get("set_strategy") or {},
            "deck_plan": fallback.get("deck_plan") or {},
            "scored_candidates": fallback.get("candidates") or [],
            "pool": [{**_card_details(card), "count": counts[grp_id]} for grp_id, card in unique.items()],
        }
        if srec := _reviewed_set_record(pool):
            payload_input["reviewed_set_record"] = srec
        message = json.dumps(payload_input, ensure_ascii=False)
        deck_system_prompt = f"{DECK_SYSTEM_PROMPT}\n{DECK_SUNK_COST_DISCIPLINE_PROMPT}"
        enable_thinking, reasoning_effort, thinking_budget = draft_build_thinking_policy(
            timeout_s=self._timeout
        )
        error: Exception | None = None
        for _attempt in range(2):
            prompt = message
            if error is not None:
                prompt += f"\n\nYour previous answer was rejected ({error}). Return ONLY valid JSON for a legal deck."
            self._pending = self._executor.submit(
                self._complete,
                prompt,
                deck_system_prompt,
                self.DECK_MAX_TOKENS,
                {"type": "json_object"},
                DRAFT_BUILD_CALL_CLASS,
                enable_thinking=enable_thinking,
                reasoning_effort=reasoning_effort,
                thinking_token_budget=thinking_budget,
            )
            try:
                response = self._pending.result(timeout=self._timeout)
                start = response.find("{")
                if start < 0:
                    raise ValueError("Deck response has no JSON object")
                payload, _end = json.JSONDecoder().raw_decode(response[start:])
                result = validate_deck(payload, pool, source="card_rules")
                checked = result.get("limited_checks") or {}
                baseline = fallback.get("limited_checks") or {}
                if checked and baseline and checked["colors"] == baseline["colors"]:
                    for count, target in (("early_bodies", "early_target"), ("removal", "removal_target")):
                        if checked[count] < min(baseline[count], checked[target]):
                            return fallback
                    if len(checked.get("orphan_payoffs") or ()) > len(baseline.get("orphan_payoffs") or ()):
                        return fallback
                return {**fallback, **result}
            except concurrent.futures.TimeoutError as exc:
                error = exc
                break
            except Exception as exc:
                error = exc
        logger.warning("Deck reasoning unavailable; keeping counted fallback build: %s", error)
        return fallback

    def recommend(
        self,
        pack: dict[str, Any],
        fallback: dict[str, Any],
        *,
        draft_strategy: Any = None,
    ) -> dict[str, Any]:
        cards = pack.get("cards") or []
        pool = pack.get("picked_cards") or []
        if not cards:
            return fallback
        raw_event_name = str(pack.get("event_name") or "")
        raw_set_code = str(pack.get("set_code") or "")
        event_name = str(pack.get("event_name") or pack.get("set_code") or "")
        if event_name != self._event_name or len(pool) < self._pool_size:
            self._plan = ""
            self._lane = ""
            self._splash = ""
            self._announced_strategy_key = ""
        self._event_name = event_name
        self._pool_size = len(pool)
        opening = opening_pick(
            int(pack.get("pack_number") or 1),
            pack.get("pick_number"),
            len(pool),
            int(pack.get("picks_per_pack") or 1),
        )
        if opening:
            # A rejected color code is insufficient: its prose plan otherwise
            # becomes the next pick's premise (Oct 25 Cube P1p1-4).
            self._plan = self._lane = self._splash = ""
        if self._pending is not None and not self._pending.done():
            return fallback
        required = min(max(1, int(pack.get("picks_per_pack") or 1)), len(cards))
        # 2026-10-06 P1p8-9: the pool came first with the same shape as the
        # pack, and the model "picked" Geist of Saint Thalia from its own pool
        # twice. Pack choices now come first with their ids listed; pool cards
        # carry pool_grp_id so no pool id can pass for a pickable one.
        counted_pool: dict[int, dict[str, Any]] = {}
        for card in pool:
            grp_id = card["grp_id"]
            if grp_id not in counted_pool:
                details = _card_details(card)
                details["pool_grp_id"] = details.pop("grp_id")
                counted_pool[grp_id] = {**details, "copies": 0}
            counted_pool[grp_id]["copies"] += 1
        pack_ids = {card["grp_id"] for card in cards}
        pool_ids = {card["grp_id"] for card in pool}
        graph = [
            edge
            for edge in synergy_graph(cards + pool)
            if (edge["source_id"] in pack_ids and edge["payoff_id"] in pool_ids)
            or (edge["payoff_id"] in pack_ids and edge["source_id"] in pool_ids)
            or (required > 1 and edge["source_id"] in pack_ids and edge["payoff_id"] in pack_ids)
        ]
        combo_pairs = detect_two_card_combos(cards, pool)
        if combo_pairs:
            existing_edges = {
                (e.get("source_id"), e.get("payoff_id"), e.get("mechanic"))
                for e in graph
                if isinstance(e, dict)
            }
            for combo in combo_pairs:
                edge_key = (combo.pool_grp_id, combo.pack_grp_id, combo.combo_type)
                if edge_key not in existing_edges:
                    existing_edges.add(edge_key)
                    graph.append(
                        {
                            "source_id": combo.pool_grp_id,
                            "payoff_id": combo.pack_grp_id,
                            "mechanic": combo.combo_type,
                            "reason": combo.reason,
                        }
                    )
        summary = pool_summary(pool)
        if opening:
            summary["main_colors"] = []
        pack_num = int(pack.get("pack_number") or 1)
        pick_num = int(pack.get("pick_number") or 1)
        norm_pool = [normalize_card(c) for c in pool]
        pool_lane = compute_lane(norm_pool, FormatContext())
        pool_needs = analyze_pool(norm_pool, FormatContext(), pool_lane)
        if is_power_locked_pool(norm_pool, pool_needs, pack_num):
            summary["power_locked_fixing_priority"] = True
            summary["power_cards"] = pool_needs.power_cards
        wheel_guidance: dict[str, Any] | None = None
        if 1 <= pick_num <= 5:
            norm_pack = [normalize_card(c) for c in cards]
            likely_wheel = [
                {"grp_id": c.grp_id, "name": c.name, "mana_cost": c.mana_cost}
                for c in norm_pack
                if _is_narrow_wheel_candidate(c) or (c.alsa is not None and c.alsa >= 9.0)
            ]
            contested = [
                {"grp_id": c.grp_id, "name": c.name, "mana_cost": c.mana_cost}
                for c in norm_pack
                if _is_contested_early_card(c)
            ]
            if likely_wheel:
                wheel_guidance = {
                    "likely_to_wheel": likely_wheel,
                    "contested_early_picks": contested,
                    "note": (
                        f"Early pick (Pack {pack_num}, Pick {pick_num}): prefer contested 1-mana "
                        "interaction and dual/fetch fixing ahead of narrow high-CMC/heavy-pip "
                        "payoffs likely to wheel."
                    ),
                }
        explicit_strategy = draft_strategy if draft_strategy is not None else pack.get("draft_strategy")
        strategy = _resolve_draft_strategy(
            explicit_strategy,
            event_name=raw_event_name,
            set_code=raw_set_code,
        )
        if explicit_strategy is None and strategy is not None:
            self._announce_auto_strategy(strategy, raw_event_name, raw_set_code)
        strategy_text = _format_pick_strategy(
            strategy,
            pack_number=pack_num,
            pick_number=pick_num,
            lane_colors="" if opening else (self._lane or "".join(summary.get("main_colors") or ())),
            pack_names=[str(card.get("name") or "") for card in cards if card.get("name")],
            pool_names=[str(card.get("name") or "") for card in pool if card.get("name")],
        )
        request: dict[str, Any] = {
            "event": event_name,
            "draft_stage": "opening" if opening else "established" if self._lane else "open",
            "pack_number": pack.get("pack_number"),
            "pick_number": pack.get("pick_number"),
            "picks_required": required,
            "pickable_grp_ids": [card["grp_id"] for card in cards],
            "pack_choices": [_card_details(card) for card in cards],
            "supported_synergies": graph,
        }
        if combo_pairs:
            request["combo_pairs"] = [
                {
                    "pack_grp_id": c.pack_grp_id,
                    "pack_name": c.pack_name,
                    "pool_grp_id": c.pool_grp_id,
                    "pool_name": c.pool_name,
                    "combo_type": c.combo_type,
                    "reason": c.reason,
                }
                for c in combo_pairs
            ]
        if wheel_guidance:
            request["wheel_guidance"] = wheel_guidance
        if not graph:
            # 2026-10-06 FRA draft: the graph was empty at every pick, yet the
            # model kept naming partners and 18 of 22 answers were discarded.
            request["synergy_rule"] = "supported_synergies is empty: every synergy_with must be []"
        request.update(
            {
                "previous_plan": self._plan,
                "previous_lane": self._lane,
                "color_signals": pack.get("color_signals") or {},
                "already_drafted_not_pickable": list(counted_pool.values()),
                "pool_summary": summary,
                "heuristic_rankings": [_without_win_rates(row) for row in fallback.get("evaluations") or []],
                **({"expert_draft_strategy": strategy_text} if strategy_text else {}),
                "set_strategy": pack.get("set_strategy") or {},
                "deck_plan": [] if opening else pack.get("deck_plan") or [],
            }
        )
        message = json.dumps(request, ensure_ascii=False)
        enable_thinking, reasoning_effort, thinking_budget, max_tokens = draft_pick_thinking_policy(
            pack,
            fallback,
            timeout_s=self._timeout,
            required=required,
        )
        response, payload = "", None
        try:
            with _track_active_draft_pick():
                self._pending = self._executor.submit(
                    self._complete,
                    message,
                    DRAFT_SYSTEM_PROMPT,
                    max_tokens,
                    {"type": "json_object"},
                    DRAFT_PICK_CALL_CLASS,
                    enable_thinking=enable_thinking,
                    reasoning_effort=reasoning_effort,
                    thinking_token_budget=thinking_budget,
                )
                response = self._pending.result(timeout=self._timeout)
            start = response.find("{")
            if start < 0:
                raise ValueError("Draft response has no JSON object")
            payload, _end = json.JSONDecoder().raw_decode(response[start:])
            result = self._validate(
                payload,
                cards,
                pool,
                required,
                (pack.get("set_strategy") or {}).get("archetypes"),
                rankings=fallback.get("evaluations"),
            )
        except Exception as exc:
            logger.warning("Draft reasoning unavailable; using card-text guidance: %s", exc)
            if payload is not None:
                logger.warning("Rejected draft answer: %s", _answer_summary(payload, cards + pool))
            elif isinstance(response, str) and response:
                logger.warning("Unparsed draft answer: %.300s", response)
            return {**fallback, "reasoning_source": "heuristic"}
        proposed = str(result.get("lane") or "")
        lane, why = validate_lane(
            self._lane,
            proposed,
            pool,
            pack_number=int(pack.get("pack_number") or 1),
            pick_number=int(pack.get("pick_number") or 1),
            signals=pack.get("color_signals") or None,
        )
        if lane != proposed:
            logger.info("Draft lane %s: the model proposed %s (%s)", why, proposed or "open", result["plan"])
            result["lane_rejected"] = proposed
            result["rejected_plan"] = result["plan"]
            result["lane"] = lane
            if lane == self._lane and self._lane:
                # The committed plan is what the next pick continues from.
                result.update({"splash": self._splash, "plan": self._plan})
            else:
                result["splash"] = ""
        elif lane != self._lane:
            logger.info("Draft lane %s (%s)", why or f"{self._lane or 'open'} -> {lane}", result["plan"])
        splash, why = validate_splash(pool, lane, str(result.get("splash") or ""))
        if why:
            logger.info("Draft splash dropped: %s (%s)", why, result["plan"])
        result["splash"] = splash if lane else ""
        from arenamcp.language import get_coach_language

        lang = get_coach_language()
        if opening:
            result.setdefault("rejected_plan", result["plan"])
            open_plan = (
                "Держи цвета открытыми; выбирай сильнейшие отдельные карты и гибкость."
                if lang == "ru"
                else "Stay open; prioritize standalone power and flexibility."
            )
            result.update(plan=open_plan, lane="", splash="", needs=[])
        self._plan = result["plan"]
        self._lane = str(result.get("lane") or "")
        self._splash = str(result.get("splash") or "")
        if lang == "ru":
            advice = f"Пак {pack.get('pack_number')}, пик {pack.get('pick_number')}. "
            advice += " ".join(f"Бери {pick['name']}. {pick['reason']}" for pick in result["recommendations"])
            advice += f" План: {result['plan']}"
            detailed = advice
            if result["needs"]:
                detailed += "\nЕщё нужно: " + "; ".join(result["needs"])
            if result.get("alternative"):
                alternative = result["alternative"]
                detailed += f"\nАльтернатива: {alternative['name']}. {alternative['reason']}"
        else:
            advice = f"Pack {pack.get('pack_number')}, Pick {pack.get('pick_number')}. "
            advice += " ".join(f"Take {pick['name']}. {pick['reason']}" for pick in result["recommendations"])
            advice += f" Plan: {result['plan']}"
            detailed = advice
            if result["needs"]:
                detailed += "\nStill need: " + "; ".join(result["needs"])
            if result.get("alternative"):
                alternative = result["alternative"]
                detailed += f"\nAlternative: {alternative['name']}. {alternative['reason']}"
        return {
            **fallback,
            **result,
            "spoken_advice": advice,
            "detailed_advice": detailed,
            "reasoning_source": "card_rules",
        }

    @staticmethod
    def _validate(
        payload: Any,
        cards: list[dict],
        pool: list[dict],
        required: int,
        archetypes: list[dict] | None = None,
        *,
        rankings: list[dict] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Draft response must be an object")
        picks = payload.get("picks")
        if not isinstance(picks, list) or len(picks) != required:
            raise ValueError("Draft response has the wrong number of picks")
        available = Counter(card["grp_id"] for card in cards)
        names = {card["grp_id"]: card["name"] for card in cards}
        by_id = {card["grp_id"]: card for card in cards + pool}
        selected = []
        for pick in picks:
            if not isinstance(pick, dict) or type(pick.get("grp_id")) is not int:
                raise ValueError("Draft pick must identify a pack card")
            grp_id = pick["grp_id"]
            if available[grp_id] <= 0:
                raise ValueError("Draft pick is absent from the pack")
            available[grp_id] -= 1
            reason = _text(pick.get("reason"))
            if not reason:
                raise ValueError("Draft pick needs an explanation")
            explanation = {"grp_id": grp_id, "name": names[grp_id], "reason": reason}
            # Check the full reason before truncation, so an omitted condition
            # cannot turn a qualified payment claim into a printed-cost claim.
            corrections = reason_corrections(pick["reason"], by_id[grp_id], cards + pool)
            if corrections:
                logger.warning(
                    "Draft rationale corrected for %s: %s; original: %s",
                    names[grp_id],
                    corrections,
                    pick["reason"],
                )
                explanation.update(
                    original_reason=pick["reason"],
                    rules_corrections=corrections,
                    reason="Rules check: "
                    + " ".join(corrections)
                    + " The pick rationale was omitted because it contradicted supplied card data.",
                )
            selected.append(explanation)
        owned = {card["grp_id"] for card in pool} | {pick["grp_id"] for pick in selected}
        for pick, raw in zip(selected, picks, strict=True):
            # synergy_with explains a pick; it does not make it. A partner that
            # is outside the pool or lacks a rules-text link is dropped and
            # logged, and the pick is still judged on everything else.
            claimed = raw.get("synergy_with") or []
            if not isinstance(claimed, list):
                claimed = [claimed]
            kept: list[int] = []
            dropped: list[Any] = []
            evidence: list[dict] = []
            for grp_id in claimed:
                edges = (
                    synergy_evidence(by_id[pick["grp_id"]], by_id[grp_id])
                    if type(grp_id) is int and grp_id in owned and grp_id != pick["grp_id"]
                    else []
                )
                if not edges and type(grp_id) is int and grp_id in owned and grp_id != pick["grp_id"]:
                    combos = detect_two_card_combos([by_id[pick["grp_id"]]], [by_id[grp_id]])
                    edges = [
                        {
                            "source_id": c.pool_grp_id,
                            "payoff_id": c.pack_grp_id,
                            "mechanic": c.combo_type,
                            "reason": c.reason,
                        }
                        for c in combos
                    ]
                if edges and grp_id not in kept:
                    kept.append(grp_id)
                    evidence.extend(edges)
                elif not edges:
                    dropped.append(grp_id)
            if dropped:
                partners = [
                    by_id[grp_id].get("name", grp_id) if type(grp_id) is int and grp_id in by_id else grp_id
                    for grp_id in dropped
                ]
                logger.warning(
                    "Draft synergy claim stripped: %s with %s has no rules-text link in the pool; reason was: %s",
                    pick["name"],
                    partners,
                    pick["reason"],
                )
                pick["unsupported_synergy"] = partners
                pick["reason"] = f"{pick['reason']} (synergy unverified)"
            pick["synergy_with"] = kept
            pick["synergy_evidence"] = evidence
        plan = _text(payload.get("plan"))
        if not plan:
            raise ValueError("Draft response needs a deck plan")
        needs = payload.get("needs") or []
        if not isinstance(needs, list):
            raise ValueError("Draft needs must be a list")
        result = {"recommendations": selected, "plan": plan, "needs": [_text(need, 16) for need in needs[:3]]}
        result.update(_plan_lane(plan, payload.get("lane"), archetypes))
        alternative = payload.get("alternative")
        if isinstance(alternative, dict):
            grp_id = alternative.get("grp_id")
            reason = _text(alternative.get("reason"))
            if (
                type(grp_id) is int
                and available[grp_id] > 0
                and grp_id not in {p["grp_id"] for p in selected}
                and reason
            ):
                result["alternative"] = {"grp_id": grp_id, "name": names[grp_id], "reason": reason}
                if corrections := reason_corrections(alternative["reason"], by_id[grp_id], cards + pool):
                    logger.warning(
                        "Draft alternative corrected for %s: %s; original: %s",
                        names[grp_id],
                        corrections,
                        alternative["reason"],
                    )
                    result["alternative"].update(
                        original_reason=alternative["reason"],
                        rules_corrections=corrections,
                        reason="Rules check: "
                        + " ".join(corrections)
                        + " The comparison rationale was omitted because it contradicted supplied card data.",
                    )
        # Preserve a reviewable comparison through the driver's reason channel.
        # These are supplied 17Lands quality bands, never Untapped scores.
        bands = {
            name: rank
            for rank, name in enumerate(
                ("rarely played", "weak", "below average", "average", "good", "strong")
            )
        }
        details = {card["grp_id"]: _card_details(card) for card in cards}
        selected_ids = {pick["grp_id"] for pick in selected}
        unpicked = list(
            {
                c["grp_id"]: c
                for c in cards
                if available[c["grp_id"]] > 0 and c["grp_id"] not in selected_ids
            }.values()
        )
        remaining = [c for c in unpicked if details[c["grp_id"]]["quality_band"] in bands]
        if unpicked and "alternative" not in result:
            # Expose the missing comparison without inventing the model's
            # reasoning or implying that an unrated estimate is ground truth.
            ranks = {
                row["grp_id"]: row["rank"]
                for row in rankings or []
                if isinstance(row, dict)
                and type(row.get("grp_id")) is int
                and type(row.get("rank")) is int
                and row["rank"] > 0
            }
            if remaining:
                top_band = max(bands[details[c["grp_id"]]["quality_band"]] for c in remaining)
                candidates = [c for c in remaining if bands[details[c["grp_id"]]["quality_band"]] == top_band]
                basis = "highest known supplied 17Lands band"
            elif any(c["grp_id"] in ranks for c in unpicked):
                candidates = [c for c in unpicked if c["grp_id"] in ranks]
                basis = "supplied heuristic ranking, not measured quality"
            else:
                candidates = unpicked
                basis = "unranked remaining pack card; strongest alternative unknown"
            candidate = min(candidates, key=lambda c: ranks.get(c["grp_id"], float("inf")))
            result["alternative"] = {
                "grp_id": candidate["grp_id"],
                "name": candidate["name"],
                "reason": f"No comparison was supplied; this trade-off is unverified. Comparison candidate: {basis}.",
                "comparison_missing": True,
            }
        for pick in selected:
            band = details[pick["grp_id"]]["quality_band"]
            if band not in bands or not remaining:
                continue
            top_rank = max(bands[details[c["grp_id"]]["quality_band"]] for c in remaining)
            if top_rank <= bands[band]:
                continue
            leaders = [c for c in remaining if bands[details[c["grp_id"]]["quality_band"]] == top_rank]
            alt = result.get("alternative", {})
            leader = next((c for c in leaders if c["grp_id"] == alt.get("grp_id")), leaders[0])
            comparison = (
                f"Rating trade-off: {pick['name']} is {band}; {leader['name']} is "
                f"{details[leader['grp_id']]['quality_band']} in the supplied 17Lands bands. "
            )
            comparison += (
                f"Coach's rationale: {alt['reason']} (judgment, not proven advantage)."
                if alt.get("grp_id") == leader["grp_id"] and not alt.get("comparison_missing")
                else "No comparison with this higher-rated alternative was supplied; this choice is unverified."
            )
            pick["rating_tradeoff"] = comparison
            pick["reason"] += " " + comparison
        # Equal/unknown bands are not evidence that two cards are equally good.
        # Preserve a supplied comparison for Cube/unrated packs too, without
        # describing it as a measured rating gap (#317).
        if alternative := result.get("alternative"):
            comparison = (
                f"Alternative: {alternative['name']}. {alternative['reason']} "
                "(Coach's judgment, not proven advantage.)"
            )
            for pick in selected:
                if "rating_tradeoff" not in pick:
                    pick["alternative_comparison"] = comparison
                    pick["reason"] += " " + comparison
        return result
