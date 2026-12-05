"""Deterministic MTG Arena format legality & banlist checks (including Competitive Brawl).

Catches format-breaking issues locally without relying on an LLM:
- Competitive Brawl's "Banned as Commander" list (legal in the 99, illegal in Command Zone),
  including Minsc & Boo, Timeless Heroes (added Nov 30, 2026).
- Scryfall / CardDatabase format legalities when populated.
- Brawl / Standard Brawl / Constructed deck size, copy limits (singleton vs 4-of),
  and commander color identity.
- Automatic legal commander swap suggestions from cards already in the 99 when a
  commander is banned as commander.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Competitive Brawl ("Brawl Ladder") banned-as-commander list on MTG Arena.
# Cards on this list cannot sit in the Command Zone in Competitive Brawl,
# but remain legal in the 99-card main deck.
COMPETITIVE_BRAWL_BANNED_AS_COMMANDER: frozenset[str] = frozenset(
    {
        "ajani, nacatl pariah",
        "ajani, nacatl avenger",
        "light-paws, emperor's voice",
        "minsc & boo, timeless heroes",
        "nadu, winged wisdom",
        "oko, thief of crowns",
        "old stickfingers",
        "ragavan, nimble pilferer",
        "rusko, clockmaker",
        "spider-man 2099",
        "tajic, legion's valor",
        "tamiyo, inquisitive student",
        "wrenn and six",
        "yuriko, the tiger's shadow",
    }
)

# Cards banned in Competitive Brawl's 99 as well as casual Brawl.
COMPETITIVE_BRAWL_BANNED_CARDS: frozenset[str] = frozenset(
    {
        "channel",
    }
)

BASIC_LAND_NAMES: frozenset[str] = frozenset(
    {
        "plains",
        "island",
        "swamp",
        "mountain",
        "forest",
        "wastes",
        "snow-covered plains",
        "snow-covered island",
        "snow-covered swamp",
        "snow-covered mountain",
        "snow-covered forest",
        "snow-covered wastes",
    }
)


def normalize_card_name(name: str) -> str:
    """Normalize an Arena/Scryfall card name for banlist matching.

    Strips Arena's ``A-`` rebalance prefix and keeps the front face of DFCs.
    """
    text = " ".join(str(name or "").strip().split()).lower()
    if "//" in text:
        text = text.split("//", 1)[0].strip()
    if text.startswith("a-"):
        text = text[2:].strip()
    return text


def canonical_format(format_name: str) -> str:
    """Map an Arena event/deck format label to a canonical legality key."""
    raw = str(format_name or "").strip().lower().replace("_", " ").replace("-", " ")
    compact = " ".join(raw.split())
    if not compact:
        return ""
    if "brawl" in compact:
        if "standard" in compact:
            return "standardbrawl"
        if "ladder" in compact or "competitive" in compact or "ranked" in compact:
            return "competitive_brawl"
        return "brawl"
    if "timeless" in compact:
        return "timeless"
    if "historic" in compact:
        return "historic"
    if "alchemy" in compact:
        return "alchemy"
    if "explorer" in compact or "pioneer" in compact:
        return "pioneer"
    if "standard" in compact or compact in {
        "ladder",
        "play",
        "traditional ladder",
        "constructed",
        "constructedbestof3",
    }:
        return "standard"
    return compact


def format_display_name(format_key: str) -> str:
    return {
        "competitive_brawl": "Competitive Brawl",
        "brawl": "Brawl",
        "standardbrawl": "Standard Brawl",
        "standard": "Standard",
        "alchemy": "Alchemy",
        "historic": "Historic",
        "pioneer": "Pioneer / Explorer",
        "timeless": "Timeless",
    }.get(format_key, format_key or "Unknown format")


@dataclass(frozen=True)
class LegalityIssue:
    code: str  # "banned_as_commander" | "banned" | "not_legal" | "deck_size" | "copy_limit" | "color_identity" | "missing_commander" | "invalid_commander"
    message: str
    card_name: str = ""
    grp_id: int = 0
    pile: str = ""
    count: int = 1


@dataclass
class LegalityReport:
    format_key: str
    format_label: str
    issues: list[LegalityIssue] = field(default_factory=list)
    suggested_commander_swaps: list[dict[str, Any]] = field(default_factory=list)

    @property
    def legal(self) -> bool:
        return not self.issues

    def summary_lines(self) -> list[str]:
        return [issue.message for issue in self.issues]


def _extract_pile(deck: dict[str, Any], key: str) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for entry in deck.get(key) or []:
        if isinstance(entry, dict):
            gid = int(entry.get("grp_id") or entry.get("cardId") or 0)
            qty = int(entry.get("count") or entry.get("quantity") or 1)
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            gid, qty = int(entry[0]), int(entry[1])
        else:
            gid, qty = int(entry or 0), 1
        if gid > 0 and qty > 0:
            out.append((gid, qty))
    return out


def _is_unlimited_copy_card(info: Any, norm_name: str) -> bool:
    if norm_name in BASIC_LAND_NAMES:
        return True
    type_line = str(getattr(info, "type_line", "") or "").lower()
    if "basic" in type_line and "land" in type_line:
        return True
    oracle = str(getattr(info, "oracle_text", "") or "").lower()
    return "any number of cards named" in oracle


def _is_legal_brawl_commander_candidate(info: Any) -> bool:
    type_line = str(getattr(info, "type_line", "") or "").lower()
    if "legendary" not in type_line:
        return False
    return "creature" in type_line or "planeswalker" in type_line


def _explicit_color_identity(info: Any) -> set[str] | None:
    """Return authoritative color identity, or None when the adapter did not populate it.

    Never falls back to ``info.colors`` because cards like Golos, Kenrith, and DFCs
    have additional colors in oracle text or back faces.
    """
    if info is None:
        return None
    ci = getattr(info, "color_identity", None)
    if ci:
        return {str(c).upper() for c in ci if str(c).upper() in {"W", "U", "B", "R", "G"}}
    # Empty list is only authoritative when populated by Scryfall or an explicit test fixture
    # that did not leave color_identity at CardInfo's empty default alongside non-empty colors/mana.
    source = str(getattr(info, "source", "") or "").lower()
    if source == "scryfall" and isinstance(ci, list):
        return set()
    return None


def check_deck_legality(
    deck: dict[str, Any],
    *,
    format_name: str = "",
    card_db: Any = None,
) -> LegalityReport:
    """Validate a deck's piles against Arena format rules and banlists.

    ``deck`` uses the bridge/editor shape: ``main``, ``sideboard``,
    ``command_zone``, ``companions`` (each a list of ``{"grp_id": int, "count": int}``
    or ``(grp_id, count)`` pairs), plus optional ``format``.
    """
    fmt_key = canonical_format(format_name or str(deck.get("format") or ""))
    report = LegalityReport(format_key=fmt_key, format_label=format_display_name(fmt_key))

    main = _extract_pile(deck, "main")
    sideboard = _extract_pile(deck, "sideboard")
    command_zone = _extract_pile(deck, "command_zone")
    companions = _extract_pile(deck, "companions")

    # Infer Brawl if the deck has a commander and format wasn't explicitly specified.
    if not fmt_key and command_zone:
        fmt_key = "brawl"
        report.format_key = fmt_key
        report.format_label = format_display_name(fmt_key)

    is_brawl = fmt_key in {"competitive_brawl", "brawl", "standardbrawl"}
    is_comp_brawl = fmt_key == "competitive_brawl"

    def lookup(gid: int) -> Any:
        if card_db is None:
            return None
        getter = getattr(card_db, "get_card_by_arena_id", None)
        if not callable(getter):
            return None
        try:
            return getter(int(gid))
        except Exception:
            return None

    # 1. Deck size & commander presence
    main_total = sum(qty for _, qty in main)
    cmd_total = sum(qty for _, qty in command_zone)
    if is_brawl:
        expected = 60 if fmt_key == "standardbrawl" else 100
        if cmd_total == 0:
            report.issues.append(
                LegalityIssue(
                    code="missing_commander",
                    message=f"{report.format_label} requires a designated commander.",
                    pile="command_zone",
                )
            )
        if main_total + cmd_total != expected:
            report.issues.append(
                LegalityIssue(
                    code="deck_size",
                    message=f"{report.format_label} decks must be exactly {expected} cards (currently {main_total + cmd_total}).",
                    pile="main",
                )
            )
    elif fmt_key in {"standard", "alchemy", "historic", "pioneer", "timeless"}:
        if main_total < 60:
            report.issues.append(
                LegalityIssue(
                    code="deck_size",
                    message=f"{report.format_label} main deck must be at least 60 cards (currently {main_total}).",
                    pile="main",
                )
            )

    # 2. Commander legality & color identity
    commander_colors: set[str] = set()
    commander_has_color_data = bool(command_zone)
    banned_commanders: list[tuple[int, str]] = []

    if is_brawl and cmd_total > 2:
        report.issues.append(
            LegalityIssue(
                code="invalid_commander",
                message=f"{report.format_label} decks cannot have {cmd_total} commanders.",
                pile="command_zone",
            )
        )

    for gid, _qty in command_zone:
        info = lookup(gid)
        name = str(getattr(info, "name", "") or f"#{gid}")
        norm = normalize_card_name(name)
        ci = _explicit_color_identity(info)
        if ci is None:
            commander_has_color_data = False
        else:
            commander_colors |= ci
        if is_brawl and info is not None and getattr(info, "type_line", ""):
            if not _is_legal_brawl_commander_candidate(info):
                report.issues.append(
                    LegalityIssue(
                        code="invalid_commander",
                        message=f"{name} cannot be your commander in {report.format_label}.",
                        card_name=name,
                        grp_id=gid,
                        pile="command_zone",
                    )
                )
        if is_comp_brawl and norm in COMPETITIVE_BRAWL_BANNED_AS_COMMANDER:
            banned_commanders.append((gid, name))
            report.issues.append(
                LegalityIssue(
                    code="banned_as_commander",
                    message=(
                        f"{name} is banned as a commander in Competitive Brawl (still legal in the 99)."
                    ),
                    card_name=name,
                    grp_id=gid,
                    pile="command_zone",
                )
            )

    # 3. Copy limits & per-card legality across main/command_zone/sideboard
    name_counts: dict[str, int] = {}
    name_display: dict[str, str] = {}
    name_gid: dict[str, int] = {}
    name_info: dict[str, Any] = {}

    check_piles = [("command_zone", command_zone), ("main", main)]
    if not is_brawl:
        check_piles.append(("sideboard", sideboard))
    if companions:
        check_piles.append(("companions", companions))

    scryfall_fmt = {
        "standard": "standard",
        "alchemy": "alchemy",
        "historic": "historic",
        "pioneer": "pioneer",
        "timeless": "timeless",
        "brawl": "brawl",
        "standardbrawl": "standardbrawl",
        "competitive_brawl": "",  # Competitive Brawl has its own banlist; don't apply casual Brawl bans.
    }.get(fmt_key, "")

    seen_legality_flags: set[tuple[str, str]] = set()
    for pile_name, entries in check_piles:
        for gid, qty in entries:
            info = lookup(gid)
            name = str(getattr(info, "name", "") or f"#{gid}")
            norm = normalize_card_name(name)
            name_counts[norm] = name_counts.get(norm, 0) + qty
            name_display.setdefault(norm, name)
            name_gid.setdefault(norm, gid)
            if info is not None:
                name_info.setdefault(norm, info)

            if is_comp_brawl and norm in COMPETITIVE_BRAWL_BANNED_CARDS:
                if ("banned", norm) not in seen_legality_flags:
                    seen_legality_flags.add(("banned", norm))
                    report.issues.append(
                        LegalityIssue(
                            code="banned",
                            message=f"{name} is banned in Competitive Brawl.",
                            card_name=name,
                            grp_id=gid,
                            pile=pile_name,
                            count=qty,
                        )
                    )

            if scryfall_fmt and info is not None:
                legalities = getattr(info, "legalities", None) or {}
                status = str(legalities.get(scryfall_fmt) or "").lower()
                if status == "banned" and ("banned", norm) not in seen_legality_flags:
                    seen_legality_flags.add(("banned", norm))
                    report.issues.append(
                        LegalityIssue(
                            code="banned",
                            message=f"{name} is banned in {report.format_label}.",
                            card_name=name,
                            grp_id=gid,
                            pile=pile_name,
                            count=qty,
                        )
                    )
                elif status == "not_legal" and ("not_legal", norm) not in seen_legality_flags:
                    seen_legality_flags.add(("not_legal", norm))
                    report.issues.append(
                        LegalityIssue(
                            code="not_legal",
                            message=f"{name} is not legal in {report.format_label}.",
                            card_name=name,
                            grp_id=gid,
                            pile=pile_name,
                            count=qty,
                        )
                    )

            if (
                is_brawl
                and pile_name in ("main", "companions")
                and commander_has_color_data
                and info is not None
            ):
                card_ci = _explicit_color_identity(info)
                if card_ci and not card_ci.issubset(commander_colors):
                    if ("color_identity", norm) not in seen_legality_flags:
                        seen_legality_flags.add(("color_identity", norm))
                        report.issues.append(
                            LegalityIssue(
                                code="color_identity",
                                message=(
                                    f"{name} ({''.join(sorted(card_ci))}) is outside your commander's "
                                    f"color identity ({''.join(sorted(commander_colors)) or 'Colorless'})."
                                ),
                                card_name=name,
                                grp_id=gid,
                                pile=pile_name,
                                count=qty,
                            )
                        )

    max_copies = 1 if is_brawl else 4
    for norm, total_qty in name_counts.items():
        if total_qty <= max_copies:
            continue
        info = name_info.get(norm)
        if _is_unlimited_copy_card(info, norm):
            continue
        disp = name_display.get(norm, norm)
        report.issues.append(
            LegalityIssue(
                code="copy_limit",
                message=(
                    f"{disp} has {total_qty} copies ({report.format_label} allows at most {max_copies})."
                ),
                card_name=disp,
                grp_id=name_gid.get(norm, 0),
                pile="main",
            )
        )

    # 4. Suggest immediate legal commander swaps from the 99 when banned as commander
    if banned_commanders and is_comp_brawl:
        deck_colors: set[str] = set(commander_colors)
        for gid, _qty in main:
            ci = _explicit_color_identity(lookup(gid))
            if ci:
                deck_colors |= ci
        for gid, _qty in main:
            info = lookup(gid)
            if info is None or not _is_legal_brawl_commander_candidate(info):
                continue
            name = str(getattr(info, "name", "") or "")
            norm = normalize_card_name(name)
            if not name or norm in COMPETITIVE_BRAWL_BANNED_AS_COMMANDER:
                continue
            ci = _explicit_color_identity(info)
            if deck_colors and (ci is None or not deck_colors.issubset(ci)):
                continue
            report.suggested_commander_swaps.append(
                {
                    "grp_id": int(gid),
                    "name": name,
                    "replaces_grp_id": int(banned_commanders[0][0]),
                    "replaces_name": banned_commanders[0][1],
                }
            )

    return report


__all__ = [
    "COMPETITIVE_BRAWL_BANNED_AS_COMMANDER",
    "COMPETITIVE_BRAWL_BANNED_CARDS",
    "LegalityIssue",
    "LegalityReport",
    "canonical_format",
    "check_deck_legality",
    "format_display_name",
    "normalize_card_name",
]
