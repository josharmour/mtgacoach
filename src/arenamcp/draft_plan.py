"""The colors a stated draft plan names, so the narrator follows the plan.

2026-10-08 QuickDraft_FRA: the model's plan read "Izzet spells/Jace-empowerment
tempo ... light black splash" from P1p2 on, but the spoken lane came from the
pool's color count, which tipped to blue-black at P1p9 and stayed there, so the
coach said "the deck is Dimir Threshold Mill" and called red cards "outside our
blue-black colors" while every pick followed the Izzet plan. A plan that names
a guild, a primer archetype, a color pair or a color code is the lane; the pool
estimate is only for a plan that names nothing, or no plan at all.

The reading is deterministic and conservative: a color named as a splash or a
secondary is the splash, a clause about staying open, a fallback or a pivot
names nothing, and alternatives joined by "or" count only for what they share
("Izzet or Azorius" is blue).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from arenamcp.set_primer import PAIR_NAMES, normalize_colors

COLOR_WORDS = {"white": "W", "blue": "U", "black": "B", "red": "R", "green": "G"}
GUILD_COLORS = {name.lower(): colors for colors, name in PAIR_NAMES.items()}

_COLOR = r"(white|blue|black|red|green)"
_GUILD = r"\b(" + "|".join(GUILD_COLORS) + r")\b"
# "blue-red", "blue/black", "blue and red", "red-blue"
_COLOR_PAIR = re.compile(rf"\b{_COLOR}(?:\s*[/-]\s*|\s+and\s+){_COLOR}\b")
# "UB", "U/R" (uppercase, so ordinary words never match)
_PAIR_CODE = re.compile(r"\b([WUBRG])/?([WUBRG])\b")
# "blue-based", "blue-centered", "mono-blue", "blue tempo", "blue deck"
_SINGLE_COLOR = re.compile(
    rf"\b(?:mono[- ]?{_COLOR}|{_COLOR}(?:-(?:based|centered|centred|led|heavy|leaning)"
    r"|\s+(?:deck|tempo|control|aggro|midrange|lane|core|plan|spells|threshold|ramp|mill)))\b"
)
# "splashing black", "splash for black", "light black splash", "red as a secondary splash",
# "black as a light secondary", "green as a possible secondary"
_SPLASH = re.compile(
    rf"\bsplash\w*\s+(?:\w+\s+){{0,2}}?{_COLOR}\b|\b{_COLOR}\s+(?:as\s+(?:a\s+)?)?(?:\w+\s+){{0,2}}?(?:splash|secondary)\b"
)
_CLAUSE_BREAK = re.compile(r"[,;:()]|\s[-—–]\s|\s(?:while|with|but|though|although|whereas)\s")
_OPEN = re.compile(
    r"\bopen\b|fallback|pivot(?! to\b)|flexib|alternativ|\bif\b|\bunless\b|possible|optional"
    r"|\bkeeping\b.*\bviable\b"
)
_OR = re.compile(r"\bor\b")


@dataclass(frozen=True)
class PlanColors:
    main: str = ""  # WUBRG order, at most two colors
    splash: str = ""  # colors named as a splash or secondary, outside main
    archetype: str = ""  # the primer archetype the plan names, if any
    uncommitted: bool = False  # named colors are only alternatives, not a declared lane

    def __bool__(self) -> bool:
        return bool(self.main)


@dataclass(frozen=True)
class _Mention:
    start: int
    colors: str
    pair: bool  # a guild, archetype, color pair or code (vs a single color word)
    archetype: str = ""
    words: bool = False  # named by color words ("blue-red"), not a guild, archetype or code


def _archetype_pattern(name: str) -> re.Pattern | None:
    words = re.findall(r"[a-z0-9]+", name.lower())
    if not words:
        return None
    return re.compile(r"\b" + r"\W+".join(map(re.escape, words)) + r"\b")


def _mentions(plan: str, archetypes: list[dict] | None) -> list[_Mention]:
    lowered = plan.lower()
    found: list[_Mention] = []
    for archetype in archetypes or []:
        colors = normalize_colors(archetype.get("colors", ""))
        pattern = _archetype_pattern(str(archetype.get("name") or ""))
        if len(colors) == 2 and pattern:
            for match in pattern.finditer(lowered):
                found.append(_Mention(match.start(), colors, True, str(archetype.get("name"))))
    for match in re.finditer(_GUILD, lowered):
        found.append(_Mention(match.start(), GUILD_COLORS[match.group(1)], True))
    for match in _COLOR_PAIR.finditer(lowered):
        colors = normalize_colors(COLOR_WORDS[match.group(1)] + COLOR_WORDS[match.group(2)])
        if len(colors) == 2:
            found.append(_Mention(match.start(), colors, True, words=True))
    for match in _PAIR_CODE.finditer(plan):
        colors = normalize_colors(match.group(1) + match.group(2))
        if len(colors) == 2:
            found.append(_Mention(match.start(), colors, True))
    for match in _SINGLE_COLOR.finditer(lowered):
        word = match.group(1) or match.group(2)
        found.append(_Mention(match.start(), COLOR_WORDS[word], False))
    return sorted(found, key=lambda m: (m.start, not m.pair))


def _clauses(plan: str) -> list[tuple[int, int, str]]:
    lowered = plan.lower()
    spans, start = [], 0
    for match in _CLAUSE_BREAK.finditer(lowered):
        spans.append((start, match.start(), lowered[start : match.start()]))
        start = match.end()
    spans.append((start, len(lowered), lowered[start:]))
    return spans


def plan_colors(plan: str, archetypes: list[dict] | None = None) -> PlanColors:
    """The main colors (and splash) a plan sentence names, or nothing when it is still open."""
    plan = " ".join(str(plan or "").split())
    if not plan:
        return PlanColors()
    splash = ""
    for match in _SPLASH.finditer(plan.lower()):
        splash += COLOR_WORDS[match.group(1) or match.group(2)]
    splash_spans = [(m.start(), m.end()) for m in _SPLASH.finditer(plan.lower())]
    mentions = _mentions(plan, archetypes)
    # "blue, black and red goodstuff" names no pair: color words count only when
    # the plan (its splash aside) names at most two colors.
    clauses = _clauses(plan)
    outside_splash = _SPLASH.sub(" ", " ".join(text for _, _, text in clauses if not _OPEN.search(text)))
    many_colors = len(set(re.findall(rf"\b{_COLOR}\b", outside_splash))) >= 3
    main, archetype = "", ""
    for start, end, text in clauses:
        if _OPEN.search(text):
            continue
        here = [m for m in mentions if start <= m.start < end]
        pairs = [m for m in here if m.pair and not (m.words and many_colors)]
        if pairs:
            if _OR.search(text) and len(pairs) > 1:
                shared = set(pairs[0].colors)
                for mention in pairs[1:]:
                    shared &= set(mention.colors)
                main = normalize_colors("".join(shared))
            else:
                main = pairs[0].colors
            archetype = next((m.archetype for m in pairs if m.archetype and m.colors == main), "")
            break
        if not main:
            for mention in here:
                if not mention.pair and not any(s <= mention.start < e for s, e in splash_spans):
                    main = mention.colors
                    break
    if main:
        splash = normalize_colors("".join(c for c in splash if c not in main))
    else:
        main, splash = "", ""
    return PlanColors(main=main, splash=splash, archetype=archetype, uncommitted=bool(mentions) and not main)


# --- Zero sunk-cost deckbuilding discipline ----------------------------------

_MANA_PIP_RE = re.compile(r"\{([^}]+)\}")
_WUBRG = frozenset("WUBRG")


def _non_hybrid_pips(mana_cost: str) -> dict[str, int]:
    """Count non-hybrid, non-Phyrexian colored mana pips on the front face of ``mana_cost``."""
    counts: dict[str, int] = {}
    front = str(mana_cost or "").split(" // ", 1)[0]
    for raw in _MANA_PIP_RE.findall(front):
        if "/" in raw:
            continue
        sym = raw.strip().upper().lstrip("O")
        if sym in _WUBRG:
            counts[sym] = counts.get(sym, 0) + 1
    return counts


def _estimated_cmc(card: dict[str, Any]) -> float:
    for key in ("cmc", "mana_value"):
        val = card.get(key)
        if not isinstance(val, bool) and isinstance(val, (int, float)) and val >= 0:
            return float(val)
    front = str(card.get("mana_cost") or "").split(" // ", 1)[0]
    total = 0.0
    for raw in _MANA_PIP_RE.findall(front):
        token = raw.strip().upper().lstrip("O")
        if token.isdigit():
            total += int(token)
        elif token in {"X", "Y", "Z"}:
            continue
        elif token.startswith("2/"):
            total += 2.0
        else:
            total += 1.0
    return total


def _is_land_card(card: dict[str, Any]) -> bool:
    tl = str(card.get("type_line") or "").lower()
    if "land" in tl:
        return True
    types = card.get("types") or card.get("card_types") or ()
    return any("land" in str(t).lower() for t in types)


def heavy_pip_cut_candidates(
    pool: Sequence[dict[str, Any]],
    primary_colors: str,
    *,
    splash_colors: str = "",
    min_playables: int = 23,
) -> dict[str, Any]:
    """Identify heavy-pip or early off-primary spells to cut when core + easy splashes hit ``min_playables``.

    Prevents sunk-cost deckbuilding (forcing early double-/triple-pip off-color picks like
    ``{3}{B}{B}{B}`` or ``{B}{B}`` into a crisp 2-3 primary-color + light-splash mana base
    once the deck already has 23+ strong playables).
    """
    primary = set(normalize_colors(primary_colors))
    if not primary or not pool:
        return {
            "primary_colors": "",
            "sufficient_core_playables": False,
            "core_playable_count": 0,
            "recommended_cuts": [],
        }
    splash = set(normalize_colors(splash_colors)) - primary

    core_playables = 0
    straining: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    for card in pool:
        if not isinstance(card, dict) or _is_land_card(card):
            continue
        mana_cost = str(card.get("mana_cost") or "")
        pips = _non_hybrid_pips(mana_cost)
        off_pips = {c: cnt for c, cnt in pips.items() if c not in primary}
        total_off = sum(off_pips.values())
        max_single_off = max(off_pips.values(), default=0)
        cmc = _estimated_cmc(card)

        is_heavy_off = max_single_off >= 2 or total_off >= 2
        is_early_off_one_drop = total_off == 1 and cmc <= 1.0

        if is_heavy_off or is_early_off_one_drop:
            gid = card.get("grp_id")
            if isinstance(gid, int) and gid in seen_ids:
                continue
            if isinstance(gid, int):
                seen_ids.add(gid)
            if max_single_off >= 2:
                pip_desc = "".join(f"{{{c}}}" * cnt for c, cnt in sorted(off_pips.items()))
                why = f"heavy off-primary pips ({pip_desc}) strain the {normalize_colors(''.join(primary))} mana base"
            elif total_off >= 2:
                why = f"multiple off-primary pips ({mana_cost}) strain the {normalize_colors(''.join(primary))} mana base"
            else:
                why = f"off-primary 1-drop ({mana_cost}) strains turn-1 mana without belonging to primary colors"
            straining.append(
                {
                    "grp_id": gid,
                    "name": str(card.get("name") or f"card [{gid}]"),
                    "mana_cost": mana_cost,
                    "off_primary_pips": off_pips,
                    "reason": why,
                }
            )
            continue

        # Primary-color, colorless, or easy single-pip splash playable.
        if total_off == 0:
            core_playables += 1
        elif total_off == 1 and cmc >= 2.0:
            off_color = next(iter(off_pips))
            if not splash or off_color in splash or cmc >= 3.0:
                core_playables += 1

    sufficient = core_playables >= min_playables
    return {
        "primary_colors": normalize_colors("".join(primary)),
        "sufficient_core_playables": sufficient,
        "core_playable_count": core_playables,
        "recommended_cuts": straining if sufficient else [],
    }


def deck_build_discipline_note(
    pool: Sequence[dict[str, Any]],
    primary_colors: str,
    *,
    splash_colors: str = "",
    min_playables: int = 23,
) -> str:
    """Return a concise zero-sunk-cost cut advisory when primary + easy splashes supply 23+ playables."""
    info = heavy_pip_cut_candidates(
        pool,
        primary_colors,
        splash_colors=splash_colors,
        min_playables=min_playables,
    )
    if not info["sufficient_core_playables"] or not info["recommended_cuts"]:
        return ""
    names = ", ".join(
        f"{item['name']} ({item['mana_cost']})" if item["mana_cost"] else item["name"]
        for item in info["recommended_cuts"]
    )
    return (
        f"Zero sunk-cost discipline: your primary colors ({info['primary_colors']}) plus easy single-pip "
        f"splashes already supply {info['core_playable_count']} playables (>={min_playables}). "
        f"Cut straining heavy-pip / early off-color picks ({names}) rather than warping the mana base "
        "for sunk-cost early draft picks."
    )
