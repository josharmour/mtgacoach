"""Standalone format legality, banlists, deck tuning, brewing, and adaptation for the website.

This module is intentionally self-contained for Docker isolation and has ZERO imports
from ``arenamcp``.
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

BANLIST_VERSION = "2026-12-04"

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

_COLOR_TO_BASIC = {
    "W": "Plains",
    "U": "Island",
    "B": "Swamp",
    "R": "Mountain",
    "G": "Forest",
}

BUILTIN_FORMAT_BANLISTS: dict[str, dict[str, list[str]]] = {
    "competitive_brawl": {
        "banned_as_commander": [
            "ajani, nacatl avenger",
            "ajani, nacatl pariah",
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
        ],
        "banned": ["channel"],
        "restricted": [],
    },
    "brawl": {
        "banned_as_commander": [],
        "banned": [
            "agent of treachery",
            "channel",
            "demonic tutor",
            "drannith magistrate",
            "lutri, the spellchaser",
            "natural order",
            "oko, thief of crowns",
            "pithing needle",
            "sorcerous spyglass",
            "winota, joiner of forces",
        ],
        "restricted": [],
    },
    "standardbrawl": {
        "banned_as_commander": [],
        "banned": [],
        "restricted": [],
    },
    "standard": {
        "banned_as_commander": [],
        "banned": [],
        "restricted": [],
    },
    "historic": {
        "banned_as_commander": [],
        "banned": [
            "channel",
            "demonic tutor",
            "natural order",
            "oko, thief of crowns",
            "once upon a time",
            "tibalt's trickery",
            "uro, titan of nature's wrath",
            "veil of summer",
            "wilderness reclamation",
        ],
        "restricted": [],
    },
    "alchemy": {
        "banned_as_commander": [],
        "banned": [],
        "restricted": [],
    },
    "pioneer": {
        "banned_as_commander": [],
        "banned": [
            "karn, the great creator",
            "nexus of fate",
            "oko, thief of crowns",
            "once upon a time",
            "tibalt's trickery",
            "uro, titan of nature's wrath",
            "veil of summer",
            "wilderness reclamation",
            "winota, joiner of forces",
        ],
        "restricted": [],
    },
    "timeless": {
        "banned_as_commander": [],
        "banned": [],
        "restricted": [
            "channel",
            "demonic tutor",
            "tibalt's trickery",
        ],
    },
}

_RARITIES = ("common", "uncommon", "rare", "mythic")
_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")


def normalize_card_name(name: str) -> str:
    """Normalize a card name for banlist and catalog matching."""
    text = " ".join(str(name or "").strip().split()).lower()
    if "//" in text:
        text = text.split("//", 1)[0].strip()
    if text.startswith("a-"):
        text = text[2:].strip()
    return text


def canonical_format(format_name: str) -> str:
    """Map an Arena/web format label to a canonical legality key."""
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


def _clean_card_list(items: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        norm = normalize_card_name(str(raw or ""))
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def get_banlists_payload() -> dict[str, Any]:
    """Return active banlists, honoring optional ``MTGACOACH_BANLISTS_PATH`` JSON override."""
    formats = copy.deepcopy(BUILTIN_FORMAT_BANLISTS)
    version = BANLIST_VERSION
    override_path = os.environ.get("MTGACOACH_BANLISTS_PATH", "").strip()
    if override_path:
        try:
            p = Path(override_path)
            if p.is_file():
                parsed = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    if str(parsed.get("version") or "").strip():
                        version = str(parsed["version"]).strip()
                    raw_formats = parsed.get("formats")
                    if not isinstance(raw_formats, dict):
                        raw_formats = {
                            k: v
                            for k, v in parsed.items()
                            if isinstance(v, dict)
                            and any(rk in v for rk in ("banned_as_commander", "banned", "restricted"))
                        }
                    for raw_fmt, rules in raw_formats.items():
                        if not isinstance(rules, dict):
                            continue
                        fmt_key = canonical_format(str(raw_fmt)) or str(raw_fmt).strip().lower()
                        if not fmt_key:
                            continue
                        target = formats.setdefault(
                            fmt_key,
                            {"banned_as_commander": [], "banned": [], "restricted": []},
                        )
                        for list_key in ("banned_as_commander", "banned", "restricted"):
                            if list_key in rules and isinstance(rules[list_key], list):
                                target[list_key] = _clean_card_list(rules[list_key])
        except Exception:
            pass
    return {
        "ok": True,
        "version": version,
        "formats": formats,
    }


def _index_catalog(catalog_by_name: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    idx: dict[str, dict[str, Any]] = {}
    if not isinstance(catalog_by_name, dict):
        return idx
    for key, meta in catalog_by_name.items():
        if not isinstance(meta, dict):
            continue
        display_name = str(meta.get("name") or key or "").strip()
        norm = normalize_card_name(display_name or str(key))
        if norm:
            entry = dict(meta)
            if display_name and not entry.get("name"):
                entry["name"] = display_name
            idx.setdefault(norm, entry)
    return idx


def _parse_color_set(raw: Any) -> set[str]:
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(x).strip().upper() for x in raw]
        return {c for c in tokens if c in {"W", "U", "B", "R", "G"}}
    text = str(raw or "").upper()
    return {ch for ch in text if ch in {"W", "U", "B", "R", "G"}}


def _entry_color_identity(meta: dict[str, Any] | None) -> set[str] | None:
    if not isinstance(meta, dict):
        return None
    raw_ci = meta.get("color_identity")
    if raw_ci is not None:
        if isinstance(raw_ci, (list, tuple, set)):
            return _parse_color_set(raw_ci)
        ci_text = str(raw_ci).strip().upper()
        if ci_text == "C":
            return set()
        if ci_text:
            return _parse_color_set(ci_text)
    # Fall back to non-empty `colors` only when explicit `color_identity` was not populated,
    # and never treat empty `colors` as colorless (avoids false positives on Golos/DFCs).
    raw_colors = meta.get("colors")
    if raw_colors:
        parsed = _parse_color_set(raw_colors)
        if parsed:
            return parsed
    return None


def _is_basic_land_web(norm_name: str, meta: dict[str, Any] | None = None) -> bool:
    if norm_name in BASIC_LAND_NAMES:
        return True
    if isinstance(meta, dict):
        type_line = str(meta.get("type_line") or "").lower()
        if "basic" in type_line and "land" in type_line:
            return True
    return False


def _is_unlimited_copy_web(norm_name: str, meta: dict[str, Any] | None = None) -> bool:
    if _is_basic_land_web(norm_name, meta):
        return True
    if isinstance(meta, dict):
        oracle = str(meta.get("oracle_text") or "").lower()
        if "any number of cards named" in oracle:
            return True
    return False


def _is_commander_candidate_web(meta: dict[str, Any] | None) -> bool:
    if not isinstance(meta, dict):
        return False
    type_line = str(meta.get("type_line") or "").lower()
    if "legendary" not in type_line:
        return False
    return "creature" in type_line or "planeswalker" in type_line


def _extract_web_pile(deck: dict[str, Any], *keys: str) -> list[dict[str, Any]]:
    raw_items: list[Any] = []
    for key in keys:
        val = deck.get(key)
        if val:
            raw_items = list(val)
            break
    out: list[dict[str, Any]] = []
    for entry in raw_items:
        if isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            gid = int(entry.get("grp_id") or entry.get("cardId") or 0)
            count = int(entry.get("count") or entry.get("quantity") or 1)
            rarity = str(entry.get("rarity") or "").strip().lower()
            if (name or gid > 0) and count > 0:
                out.append({"name": name, "grp_id": gid, "count": count, "rarity": rarity})
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            first, count = entry[0], int(entry[1])
            if isinstance(first, str) and first.strip() and count > 0:
                out.append({"name": first.strip(), "grp_id": 0, "count": count, "rarity": ""})
        elif isinstance(entry, str) and entry.strip():
            out.append({"name": entry.strip(), "grp_id": 0, "count": 1, "rarity": ""})
    return out


def check_deck_legality_web(
    deck: dict[str, Any],
    *,
    format_name: str = "",
    catalog_by_name: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a web deck dict deterministically against format rules and banlists."""
    catalog_idx = _index_catalog(catalog_by_name)
    fmt_key = canonical_format(format_name or str(deck.get("format") or ""))

    main = _extract_web_pile(deck, "main")
    sideboard = _extract_web_pile(deck, "sideboard")
    commander = _extract_web_pile(deck, "commander", "command_zone")
    companion = _extract_web_pile(deck, "companion", "companions")

    if not fmt_key and commander:
        fmt_key = "brawl"
    fmt_label = format_display_name(fmt_key)

    banlist_payload = get_banlists_payload()
    fmt_rules = (banlist_payload.get("formats") or {}).get(fmt_key) or {}
    banned_as_cmd_set = {normalize_card_name(x) for x in fmt_rules.get("banned_as_commander") or []}
    banned_set = {normalize_card_name(x) for x in fmt_rules.get("banned") or []}
    restricted_set = {normalize_card_name(x) for x in fmt_rules.get("restricted") or []}

    is_brawl = fmt_key in {"competitive_brawl", "brawl", "standardbrawl"}
    is_comp_brawl = fmt_key == "competitive_brawl"
    issues: list[dict[str, Any]] = []
    suggested_commander_swaps: list[dict[str, Any]] = []

    main_total = sum(e["count"] for e in main)
    cmd_total = sum(e["count"] for e in commander)
    has_main_cards = main_total > 0

    if is_brawl:
        expected = 60 if fmt_key == "standardbrawl" else 100
        if cmd_total == 0:
            issues.append(
                {
                    "code": "missing_commander",
                    "message": f"{fmt_label} requires a designated commander.",
                    "card_name": "",
                    "grp_id": 0,
                    "pile": "commander",
                    "count": 1,
                }
            )
        if main_total + cmd_total != expected:
            issues.append(
                {
                    "code": "deck_size",
                    "message": f"{fmt_label} decks must be exactly {expected} cards (currently {main_total + cmd_total}).",
                    "card_name": "",
                    "grp_id": 0,
                    "pile": "main",
                    "count": main_total + cmd_total,
                }
            )
    elif fmt_key in {"standard", "alchemy", "historic", "pioneer", "timeless"}:
        if main_total < 60:
            issues.append(
                {
                    "code": "deck_size",
                    "message": f"{fmt_label} main deck must be at least 60 cards (currently {main_total}).",
                    "card_name": "",
                    "grp_id": 0,
                    "pile": "main",
                    "count": main_total,
                }
            )

    if is_brawl and cmd_total > 2:
        issues.append(
            {
                "code": "invalid_commander",
                "message": f"{fmt_label} decks cannot have {cmd_total} commanders.",
                "card_name": "",
                "grp_id": 0,
                "pile": "commander",
                "count": cmd_total,
            }
        )

    commander_colors: set[str] = set()
    commander_has_color_data = bool(commander)
    banned_commanders: list[tuple[int, str]] = []

    for entry in commander:
        name = entry["name"] or f"#{entry['grp_id']}"
        norm = normalize_card_name(name)
        meta = catalog_idx.get(norm)
        disp_name = str((meta or {}).get("name") or name)
        gid = int(entry.get("grp_id") or (meta or {}).get("grp_id") or (meta or {}).get("arena_id") or 0)
        ci = _entry_color_identity(meta)
        if ci is None:
            commander_has_color_data = False
        else:
            commander_colors |= ci
        if is_brawl and meta is not None and str(meta.get("type_line") or "").strip():
            if not _is_commander_candidate_web(meta):
                issues.append(
                    {
                        "code": "invalid_commander",
                        "message": f"{disp_name} cannot be your commander in {fmt_label}.",
                        "card_name": disp_name,
                        "grp_id": gid,
                        "pile": "commander",
                        "count": entry["count"],
                    }
                )
        if is_brawl and norm in banned_as_cmd_set:
            banned_commanders.append((gid, disp_name))
            issues.append(
                {
                    "code": "banned_as_commander",
                    "message": f"{disp_name} is banned as a commander in {fmt_label} (still legal in the 99).",
                    "card_name": disp_name,
                    "grp_id": gid,
                    "pile": "commander",
                    "count": entry["count"],
                }
            )

    scryfall_fmt = {
        "standard": "standard",
        "alchemy": "alchemy",
        "historic": "historic",
        "pioneer": "pioneer",
        "timeless": "timeless",
        "brawl": "brawl",
        "standardbrawl": "standardbrawl",
        "competitive_brawl": "",
    }.get(fmt_key, "")

    check_piles: list[tuple[str, list[dict[str, Any]]]] = [("commander", commander), ("main", main)]
    if not is_brawl:
        check_piles.append(("sideboard", sideboard))
    if companion:
        check_piles.append(("companion", companion))

    name_counts: dict[str, int] = {}
    name_display: dict[str, str] = {}
    name_gid: dict[str, int] = {}
    name_meta: dict[str, dict[str, Any] | None] = {}
    restricted_norms: set[str] = set(restricted_set)
    seen_flags: set[tuple[str, str]] = set()

    for pile_name, entries in check_piles:
        for entry in entries:
            raw_name = entry["name"] or f"#{entry['grp_id']}"
            norm = normalize_card_name(raw_name)
            meta = catalog_idx.get(norm)
            disp = str((meta or {}).get("name") or raw_name)
            gid = int(entry.get("grp_id") or (meta or {}).get("grp_id") or (meta or {}).get("arena_id") or 0)
            qty = entry["count"]

            name_counts[norm] = name_counts.get(norm, 0) + qty
            name_display.setdefault(norm, disp)
            name_gid.setdefault(norm, gid)
            if meta is not None:
                name_meta.setdefault(norm, meta)

            if norm in banned_set and ("banned", norm) not in seen_flags:
                seen_flags.add(("banned", norm))
                issues.append(
                    {
                        "code": "banned",
                        "message": f"{disp} is banned in {fmt_label}.",
                        "card_name": disp,
                        "grp_id": gid,
                        "pile": pile_name,
                        "count": qty,
                    }
                )

            if (scryfall_fmt or is_comp_brawl) and meta is not None:
                legalities = meta.get("legalities") or {}
                if isinstance(legalities, dict):
                    if scryfall_fmt:
                        status = str(legalities.get(scryfall_fmt) or "").lower()
                        if status == "restricted":
                            restricted_norms.add(norm)
                        elif status == "banned" and ("banned", norm) not in seen_flags:
                            seen_flags.add(("banned", norm))
                            issues.append(
                                {
                                    "code": "banned",
                                    "message": f"{disp} is banned in {fmt_label}.",
                                    "card_name": disp,
                                    "grp_id": gid,
                                    "pile": pile_name,
                                    "count": qty,
                                }
                            )
                        elif status == "not_legal" and ("not_legal", norm) not in seen_flags:
                            seen_flags.add(("not_legal", norm))
                            issues.append(
                                {
                                    "code": "not_legal",
                                    "message": f"{disp} is not legal in {fmt_label}.",
                                    "card_name": disp,
                                    "grp_id": gid,
                                    "pile": pile_name,
                                    "count": qty,
                                }
                            )
                    elif is_comp_brawl:
                        brawl_status = str(legalities.get("brawl") or "").lower()
                        if brawl_status == "not_legal" and ("not_legal", norm) not in seen_flags:
                            seen_flags.add(("not_legal", norm))
                            issues.append(
                                {
                                    "code": "not_legal",
                                    "message": f"{disp} is not legal in {fmt_label}.",
                                    "card_name": disp,
                                    "grp_id": gid,
                                    "pile": pile_name,
                                    "count": qty,
                                }
                            )

            if is_brawl and pile_name in ("main", "companion") and commander_has_color_data and meta is not None:
                card_ci = _entry_color_identity(meta)
                if card_ci and not card_ci.issubset(commander_colors):
                    if ("color_identity", norm) not in seen_flags:
                        seen_flags.add(("color_identity", norm))
                        issues.append(
                            {
                                "code": "color_identity",
                                "message": (
                                    f"{disp} ({''.join(sorted(card_ci))}) is outside your commander's "
                                    f"color identity ({''.join(sorted(commander_colors)) or 'Colorless'})."
                                ),
                                "card_name": disp,
                                "grp_id": gid,
                                "pile": pile_name,
                                "count": qty,
                            }
                        )

    for norm, total_qty in name_counts.items():
        is_restricted = norm in restricted_norms
        max_copies = 1 if (is_brawl or is_restricted) else 4
        if total_qty <= max_copies:
            continue
        meta = name_meta.get(norm)
        if _is_unlimited_copy_web(norm, meta):
            continue
        disp = name_display.get(norm, norm)
        if is_restricted and not is_brawl:
            msg = f"{disp} is restricted in {fmt_label} ({total_qty} copies, max 1)."
        else:
            msg = f"{disp} has {total_qty} copies ({fmt_label} allows at most {max_copies})."
        issues.append(
            {
                "code": "copy_limit",
                "message": msg,
                "card_name": disp,
                "grp_id": name_gid.get(norm, 0),
                "pile": "main",
                "count": total_qty,
                "max_copies": max_copies,
            }
        )

    if banned_commanders and (is_comp_brawl or is_brawl):
        deck_colors: set[str] = set(commander_colors)
        for entry in main:
            ci = _entry_color_identity(catalog_idx.get(normalize_card_name(entry["name"])))
            if ci:
                deck_colors |= ci
        seen_swaps: set[str] = set()
        for entry in main:
            norm = normalize_card_name(entry["name"])
            if not norm or norm in seen_swaps:
                continue
            meta = catalog_idx.get(norm)
            if not _is_commander_candidate_web(meta):
                continue
            if norm in banned_as_cmd_set or norm in banned_set:
                continue
            if scryfall_fmt and isinstance((meta or {}).get("legalities"), dict):
                st = str(meta["legalities"].get(scryfall_fmt) or "").lower()
                if st in ("banned", "not_legal"):
                    continue
            elif is_comp_brawl and isinstance((meta or {}).get("legalities"), dict):
                if str(meta["legalities"].get("brawl") or "").lower() == "not_legal":
                    continue
            ci = _entry_color_identity(meta)
            if deck_colors and (ci is None or not deck_colors.issubset(ci)):
                continue
            seen_swaps.add(norm)
            disp = str((meta or {}).get("name") or entry["name"])
            gid = int(entry.get("grp_id") or (meta or {}).get("grp_id") or (meta or {}).get("arena_id") or 0)
            suggested_commander_swaps.append(
                {
                    "grp_id": gid,
                    "name": disp,
                    "replaces_grp_id": banned_commanders[0][0],
                    "replaces_name": banned_commanders[0][1],
                }
            )

    banned_cards: list[str] = []
    seen_banned: set[str] = set()
    for issue in issues:
        if issue["code"] in ("banned_as_commander", "banned", "not_legal") and issue["card_name"]:
            n = normalize_card_name(issue["card_name"])
            if n not in seen_banned:
                seen_banned.add(n)
                banned_cards.append(issue["card_name"])

    legal = not issues
    if any(i["code"] == "banned_as_commander" for i in issues):
        status = "banned_commander"
        pill_label = "Banned Commander"
        tone = "bad"
    elif not legal:
        status = "illegal"
        pill_label = f"Illegal ({len(issues)})"
        tone = "bad"
    elif not has_main_cards:
        status = "unknown"
        pill_label = "Unknown"
        tone = "muted"
    else:
        status = "legal"
        pill_label = "Legal"
        tone = "good"

    return {
        "format_key": fmt_key,
        "format_label": fmt_label,
        "legal": legal,
        "status": status,
        "pill_label": pill_label,
        "tone": tone,
        "issues": issues,
        "banned_cards": banned_cards,
        "suggested_commander_swaps": suggested_commander_swaps,
    }


def build_banlist_alerts(
    decks: list[dict[str, Any]],
    catalog_by_name: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build alert rows for synced web decks affected by banned or illegal cards."""
    alerts: list[dict[str, Any]] = []
    for deck in decks or []:
        if not isinstance(deck, dict):
            continue
        rep = check_deck_legality_web(deck, catalog_by_name=catalog_by_name)
        ban_issues = [
            i for i in rep["issues"] if i.get("code") in ("banned_as_commander", "banned", "not_legal")
        ]
        if not ban_issues:
            continue
        deck_id = str(deck.get("id") or deck.get("deck_id") or deck.get("arena_deck_id") or "")
        deck_name = str(deck.get("name") or "Unnamed deck")
        message = f"{deck_name} ({rep['format_label']}): " + "; ".join(
            str(i.get("message") or "") for i in ban_issues[:2] if i.get("message")
        )
        alerts.append(
            {
                "deck_id": deck_id,
                "deck_name": deck_name,
                "format_key": rep["format_key"],
                "format_label": rep["format_label"],
                "banned_cards": rep["banned_cards"],
                "pill_label": rep["pill_label"],
                "issues": ban_issues,
                "message": message,
            }
        )
    return alerts


def _normalize_web_pile_key(pile: str) -> str:
    p = str(pile or "main").strip().lower()
    if p in ("command_zone", "commander"):
        return "commander"
    if p in ("companions", "companion"):
        return "companion"
    if p == "sideboard":
        return "sideboard"
    return "main"


def _clone_web_piles(piles: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    aliases = {
        "main": ("main",),
        "sideboard": ("sideboard",),
        "commander": ("commander", "command_zone"),
        "companion": ("companion", "companions"),
    }
    out: dict[str, list[dict[str, Any]]] = {}
    for target, keys in aliases.items():
        merged: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        raw_list: Any = []
        for k in keys:
            if (piles or {}).get(k):
                raw_list = piles[k]
                break
        if isinstance(raw_list, dict):
            iter_items = [{"name": str(k), "count": int(v)} for k, v in raw_list.items()]
        else:
            iter_items = list(raw_list or [])
        for entry in iter_items:
            if isinstance(entry, dict):
                name = str(entry.get("name") or "").strip()
                count = int(entry.get("count") or entry.get("quantity") or 0)
                if not name or count <= 0:
                    continue
                norm = normalize_card_name(name)
                if norm not in merged:
                    row = dict(entry)
                    row["name"] = name
                    row["count"] = count
                    merged[norm] = row
                    order.append(norm)
                else:
                    merged[norm]["count"] += count
        out[target] = [merged[n] for n in order]
    return out


def _add_card_to_web_pile(
    pile_rows: list[dict[str, Any]],
    card_name: str,
    count: int,
    *,
    rarity: str = "",
    grp_id: int = 0,
) -> None:
    if not card_name or count <= 0:
        return
    norm = normalize_card_name(card_name)
    for row in pile_rows:
        if normalize_card_name(row["name"]) == norm:
            row["count"] += count
            return
    new_row: dict[str, Any] = {"name": card_name, "count": count}
    if rarity:
        new_row["rarity"] = rarity
    if grp_id:
        new_row["grp_id"] = grp_id
    pile_rows.append(new_row)


def _cut_card_from_web_pile(pile_rows: list[dict[str, Any]], card_name: str, count: int) -> int:
    if not card_name or count <= 0:
        return 0
    norm = normalize_card_name(card_name)
    for idx, row in enumerate(pile_rows):
        if normalize_card_name(row["name"]) == norm:
            actual = min(int(row["count"]), count)
            rem = int(row["count"]) - actual
            if rem <= 0:
                pile_rows.pop(idx)
            else:
                row["count"] = rem
            return actual
    return 0


def apply_modification_changes_web(
    piles: dict[str, Any],
    changes: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Apply deck changes in place onto web piles ``{main, sideboard, commander, companion}``."""
    updated = _clone_web_piles(piles)
    valid_kinds = {"swap_commander", "swap", "cut", "add"}
    valid_piles = {"main", "sideboard", "commander", "command_zone", "companion", "companions"}
    for change in changes or []:
        if not isinstance(change, dict):
            raise ValueError("Each modification change must be an object")
        kind = str(change.get("kind") or "").strip().lower()
        if kind not in valid_kinds:
            raise ValueError(f"Unsupported modification kind: {kind or '<empty>'}")
        raw_pile = str(change.get("pile") or ("commander" if kind == "swap_commander" else "main")).strip().lower()
        if raw_pile not in valid_piles:
            raise ValueError(f"Unsupported pile: {raw_pile}")
        pile_key = _normalize_web_pile_key(raw_pile)
        raw_count = change.get("count", 1)
        if isinstance(raw_count, bool):
            raise ValueError("Modification count must be an integer")
        try:
            count = int(1 if raw_count is None or raw_count == "" else raw_count)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid modification count: {raw_count!r}") from exc
        if count <= 0 or count > 250:
            raise ValueError(f"Modification count out of range (1-250): {count}")
        cut_card = str(change.get("cut_card") or "").strip()
        add_card = str(change.get("add_card") or "").strip()
        rarity = str(change.get("rarity") or "").strip().lower()
        raw_gid = change.get("add_grp_id") or 0
        try:
            add_gid = max(0, int(raw_gid))
        except (TypeError, ValueError):
            add_gid = 0

        if kind == "swap_commander":
            if not add_card:
                raise ValueError("swap_commander requires add_card")
            add_norm = normalize_card_name(add_card)
            for existing in list(updated["commander"]):
                if normalize_card_name(existing["name"]) != add_norm:
                    _add_card_to_web_pile(
                        updated["main"],
                        existing["name"],
                        1,
                        rarity=str(existing.get("rarity") or ""),
                        grp_id=int(existing.get("grp_id") or 0),
                    )
            _cut_card_from_web_pile(updated["main"], add_card, 1)
            new_cmd: dict[str, Any] = {"name": add_card, "count": 1}
            if rarity:
                new_cmd["rarity"] = rarity
            if add_gid:
                new_cmd["grp_id"] = add_gid
            updated["commander"] = [new_cmd]
            continue

        if kind == "cut" and not cut_card:
            raise ValueError("cut modification requires cut_card")
        if kind == "add" and not add_card:
            raise ValueError("add modification requires add_card")
        if kind == "swap" and (not cut_card or not add_card):
            raise ValueError("swap modification requires both cut_card and add_card")

        if kind in ("cut", "swap") and cut_card:
            actual_cut = _cut_card_from_web_pile(updated[pile_key], cut_card, count)
            if kind == "swap":
                if actual_cut <= 0:
                    continue
                count = actual_cut

        if kind in ("add", "swap") and add_card:
            _add_card_to_web_pile(updated[pile_key], add_card, count, rarity=rarity, grp_id=add_gid)

    return updated


def _normalize_collection_web(
    collection: Any,
    catalog_idx: dict[str, dict[str, Any]],
) -> dict[str, int]:
    """Normalize web collection shapes into ``{normalized_card_name: count}``."""
    owned: dict[str, int] = {}
    if not collection:
        return owned
    raw_map: dict[Any, Any]
    if isinstance(collection, dict) and isinstance(collection.get("cards_by_name"), dict):
        raw_map = collection["cards_by_name"]
    elif isinstance(collection, dict) and isinstance(collection.get("cards"), dict):
        raw_map = collection["cards"]
    elif isinstance(collection, dict):
        raw_map = collection
    else:
        return owned

    gid_to_norm: dict[int, str] = {}
    for norm, meta in catalog_idx.items():
        for k in ("grp_id", "arena_id"):
            try:
                g = int(meta.get(k) or 0)
            except (TypeError, ValueError):
                g = 0
            if g > 0:
                gid_to_norm[g] = norm

    for raw_k, raw_v in raw_map.items():
        try:
            qty = int(raw_v)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        if isinstance(raw_k, int) or str(raw_k).isdigit():
            norm = gid_to_norm.get(int(raw_k), "")
            if not norm:
                continue
        else:
            norm = normalize_card_name(str(raw_k))
        if norm:
            owned[norm] = owned.get(norm, 0) + qty
    return owned


def _normalize_wildcards_web(wildcards: dict[str, Any] | None) -> dict[str, int]:
    src = wildcards or {}
    return {r: max(0, int(src.get(r) or 0)) for r in _RARITIES}


def _classify_role(meta: dict[str, Any] | None) -> str:
    if not isinstance(meta, dict):
        return "other_spells"
    type_line = str(meta.get("type_line") or "").lower()
    oracle = str(meta.get("oracle_text") or "").lower()
    if "land" in type_line:
        return "lands"
    if any(w in oracle for w in ("destroy target", "exile target", "deals ", "counter target", "damage to")):
        return "removal"
    if any(w in oracle for w in ("draw a card", "draw two", "draw cards", "scry ", "seek ")):
        return "draw"
    if "creature" in type_line:
        return "creatures"
    return "other_spells"


def _compute_structure_web(
    piles: dict[str, list[dict[str, Any]]],
    catalog_idx: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, int]]:
    curve = {"0-1": 0, "2": 0, "3": 0, "4": 0, "5+": 0}
    roles = {"lands": 0, "creatures": 0, "removal": 0, "draw": 0, "other_spells": 0}
    lands = 0
    nonlands = 0
    cmc_sum = 0.0

    for row in piles.get("main") or []:
        qty = int(row.get("count") or 0)
        if qty <= 0:
            continue
        norm = normalize_card_name(row.get("name") or "")
        meta = catalog_idx.get(norm)
        type_line = str((meta or {}).get("type_line") or "").lower()
        is_land = "land" in type_line or _is_basic_land_web(norm, meta)
        if is_land:
            lands += qty
            roles["lands"] += qty
        else:
            nonlands += qty
            cmc = float((meta or {}).get("cmc") or (meta or {}).get("mana_value") or 0.0)
            cmc_sum += cmc * qty
            if cmc <= 1:
                curve["0-1"] += qty
            elif cmc <= 2:
                curve["2"] += qty
            elif cmc <= 3:
                curve["3"] += qty
            elif cmc <= 4:
                curve["4"] += qty
            else:
                curve["5+"] += qty
            role = _classify_role(meta)
            roles[role] = roles.get(role, 0) + qty

    cmd_count = sum(int(r.get("count") or 0) for r in (piles.get("commander") or []))
    avg_cmc = round(cmc_sum / nonlands, 2) if nonlands > 0 else 0.0
    structure = {
        "total_cards": lands + nonlands + cmd_count,
        "lands": lands,
        "nonlands": nonlands,
        "avg_cmc": avg_cmc,
        "curve": {**curve, "avg_cmc": avg_cmc},
    }
    return structure, roles


def _compute_wildcard_delta_web(
    piles: dict[str, list[dict[str, Any]]],
    owned_by_norm: dict[str, int] | None,
    catalog_idx: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    delta: dict[str, Any] = {r: 0 for r in _RARITIES}
    delta["total"] = 0
    missing_cards: list[dict[str, Any]] = []
    if owned_by_norm is None:
        delta["missing_cards"] = missing_cards
        return delta

    needed_by_norm: dict[str, tuple[str, int, str]] = {}
    for pile_name in ("commander", "main", "sideboard", "companion"):
        for row in piles.get(pile_name) or []:
            name = str(row.get("name") or "").strip()
            qty = int(row.get("count") or 0)
            if not name or qty <= 0:
                continue
            norm = normalize_card_name(name)
            meta = catalog_idx.get(norm)
            if _is_basic_land_web(norm, meta):
                continue
            rarity = str(row.get("rarity") or (meta or {}).get("rarity") or "common").lower()
            if rarity not in _RARITIES:
                rarity = "common"
            prev_name, prev_qty, prev_rarity = needed_by_norm.get(norm, (name, 0, rarity))
            needed_by_norm[norm] = (prev_name, prev_qty + qty, prev_rarity or rarity)

    for norm, (disp_name, needed, rarity) in needed_by_norm.items():
        owned = owned_by_norm.get(norm, 0)
        short = max(0, needed - owned)
        if short > 0:
            delta[rarity] += short
            delta["total"] += short
            missing_cards.append({"name": disp_name, "count": short, "rarity": rarity})
    delta["missing_cards"] = missing_cards
    return delta


def build_arena_export_text_web(deck_name: str, piles: dict[str, list[dict[str, Any]]]) -> str:
    """Render a named MTG Arena deck export starting with ``About\\nName <Deck Name>``."""
    clean_name = " ".join(str(deck_name or "Coach Deck").split())[:80] or "Coach Deck"
    blocks = [f"About\nName {clean_name}"]
    sections = (
        ("Commander", piles.get("commander") or []),
        ("Companion", piles.get("companion") or []),
        ("Deck", piles.get("main") or []),
        ("Sideboard", piles.get("sideboard") or []),
    )
    for label, rows in sections:
        lines = [
            f"{int(r.get('count') or 0)} {str(r.get('name') or '').strip()}"
            for r in rows
            if int(r.get("count") or 0) > 0 and str(r.get("name") or "").strip()
        ]
        if lines:
            blocks.append(label + "\n" + "\n".join(lines))
    return "\n\n".join(blocks)


def _extract_json_payload(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK_RE.search(text)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _invoke_strategic_llm(
    llm_complete_fn: Callable[..., Any],
    system_prompt: str,
    user_prompt: str,
) -> dict[str, Any] | None:
    """Invoke strategic LLM with thinking ON (background.deck_study, 1536t budget)."""
    options = {
        "call_class": "background.deck_study",
        "enable_thinking": True,
        "thinking_token_budget": 1536,
        "max_tokens": 3500,
        "temperature": 0.2,
    }
    try:
        raw = llm_complete_fn(system_prompt, user_prompt, **options)
    except TypeError:
        raw = llm_complete_fn(system_prompt, user_prompt)
    return _extract_json_payload(raw)


def _deck_colors_from_piles(
    piles: dict[str, list[dict[str, Any]]],
    catalog_idx: dict[str, dict[str, Any]],
) -> set[str]:
    cmd_colors: set[str] = set()
    for row in piles.get("commander") or []:
        ci = _entry_color_identity(catalog_idx.get(normalize_card_name(row["name"])))
        if ci:
            cmd_colors |= ci
    if cmd_colors:
        return cmd_colors
    colors: set[str] = set()
    for row in piles.get("main") or []:
        ci = _entry_color_identity(catalog_idx.get(normalize_card_name(row["name"])))
        if ci:
            colors |= ci
    return colors


def _card_allowed_in_format(
    norm_name: str,
    meta: dict[str, Any] | None,
    fmt_key: str,
    *,
    as_commander: bool = False,
) -> bool:
    banlists = get_banlists_payload()
    fmt_rules = (banlists.get("formats") or {}).get(fmt_key) or {}
    if norm_name in {normalize_card_name(x) for x in fmt_rules.get("banned") or []}:
        return False
    if as_commander and norm_name in {normalize_card_name(x) for x in fmt_rules.get("banned_as_commander") or []}:
        return False
    scryfall_fmt = {
        "standard": "standard",
        "alchemy": "alchemy",
        "historic": "historic",
        "pioneer": "pioneer",
        "timeless": "timeless",
        "brawl": "brawl",
        "standardbrawl": "standardbrawl",
        "competitive_brawl": "",
    }.get(fmt_key, "")
    if isinstance(meta, dict):
        legalities = meta.get("legalities") or {}
        if isinstance(legalities, dict):
            if scryfall_fmt:
                st = str(legalities.get(scryfall_fmt) or "").lower()
                if st in ("banned", "not_legal"):
                    return False
            elif fmt_key == "competitive_brawl":
                if str(legalities.get("brawl") or "").lower() == "not_legal":
                    return False
    return True


def _max_copies_in_format(norm_name: str, meta: dict[str, Any] | None, fmt_key: str) -> int:
    if _is_unlimited_copy_web(norm_name, meta):
        return 999
    if fmt_key in {"competitive_brawl", "brawl", "standardbrawl"}:
        return 1
    banlists = get_banlists_payload()
    fmt_rules = (banlists.get("formats") or {}).get(fmt_key) or {}
    if norm_name in {normalize_card_name(x) for x in fmt_rules.get("restricted") or []}:
        return 1
    if isinstance(meta, dict):
        legalities = meta.get("legalities") or {}
        if isinstance(legalities, dict) and str(legalities.get(fmt_key) or "").lower() == "restricted":
            return 1
    return 4


def tune_deck_web(
    deck: dict[str, Any],
    *,
    format_name: str = "",
    goal: str = "",
    owned_only: bool = True,
    collection: Any = None,
    wildcards: dict[str, Any] | None = None,
    recent_losses: list[dict[str, Any]] | None = None,
    catalog_by_name: dict[str, Any] | None = None,
    llm_complete_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run deterministic legality checks plus optional strategic tuning on a web deck."""
    catalog_idx = _index_catalog(catalog_by_name)
    owned_by_norm = _normalize_collection_web(collection, catalog_idx) if collection is not None else None
    legality = check_deck_legality_web(deck, format_name=format_name, catalog_by_name=catalog_by_name)
    fmt_key = legality["format_key"]
    fmt_label = legality["format_label"]
    piles = _clone_web_piles(deck)
    structure, role_breakdown = _compute_structure_web(piles, catalog_idx)

    is_brawl = fmt_key in {"competitive_brawl", "brawl", "standardbrawl"}
    cmd_colors = set()
    cmd_has_ci = bool(piles["commander"])
    for row in piles["commander"]:
        ci = _entry_color_identity(catalog_idx.get(normalize_card_name(row["name"])))
        if ci is None:
            cmd_has_ci = False
        else:
            cmd_colors |= ci

    deck_colors = set(cmd_colors)
    if is_brawl:
        for row in piles["main"]:
            ci = _entry_color_identity(catalog_idx.get(normalize_card_name(row["name"])))
            if ci:
                deck_colors |= ci

    changes: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for idx, swap in enumerate(legality["suggested_commander_swaps"][:3]):
        key = ("swap_commander", normalize_card_name(swap["replaces_name"]), normalize_card_name(swap["name"]))
        seen_keys.add(key)
        changes.append(
            {
                "kind": "swap_commander",
                "pile": "commander",
                "cut_card": swap["replaces_name"],
                "add_card": swap["name"],
                "count": 1,
                "reason": (
                    f"{swap['replaces_name']} is banned as commander in {fmt_label}; "
                    f"promote {swap['name']} from your 99 and move {swap['replaces_name']} to main."
                ),
                "owned": True,
                "rarity": "",
                "wildcard_cost": 0,
                "category": "required",
                "source": "legality",
                "default_checked": idx == 0,
            }
        )

    for issue in legality["issues"]:
        code = issue["code"]
        card_name = issue.get("card_name") or ""
        if not card_name:
            continue
        if code in ("banned", "not_legal", "color_identity"):
            cut_count = max(1, int(issue.get("count") or 1))
        elif code == "copy_limit":
            max_allowed = int(issue.get("max_copies") or 1)
            cut_count = max(1, int(issue.get("count") or 2) - max_allowed)
        else:
            continue
        pile_name = _normalize_web_pile_key(issue.get("pile") or "main")
        key = ("cut", normalize_card_name(card_name), "")
        if key in seen_keys:
            continue
        seen_keys.add(key)
        changes.append(
            {
                "kind": "cut",
                "pile": pile_name,
                "cut_card": card_name,
                "add_card": "",
                "count": cut_count,
                "reason": issue["message"],
                "owned": True,
                "rarity": "",
                "wildcard_cost": 0,
                "category": "required",
                "source": "legality",
                "default_checked": True,
            }
        )

    in_deck: dict[str, tuple[str, str, int]] = {}
    total_copies: dict[str, int] = {}
    for pile_name in ("commander", "main", "sideboard", "companion"):
        for row in piles[pile_name]:
            norm = normalize_card_name(row["name"])
            total_copies[norm] = total_copies.get(norm, 0) + int(row["count"])
            if norm not in in_deck:
                in_deck[norm] = (row["name"], pile_name, int(row["count"]))

    running_copies: dict[str, int] = dict(total_copies)
    running_pile_avail: dict[str, int] = {norm: qty for norm, (_disp, _p, qty) in in_deck.items()}
    remaining_wc: dict[str, int] | None = (
        _normalize_wildcards_web(wildcards) if wildcards is not None else None
    )

    diagnosis_parts: list[str] = []
    if not legality["legal"]:
        diagnosis_parts.append(
            f"Found {len(legality['issues'])} legality issue(s) for {fmt_label}: "
            + "; ".join(i["message"] for i in legality["issues"][:3])
        )

    warning = ""
    if llm_complete_fn is not None:
        order = {"W": 0, "U": 1, "B": 2, "R": 3, "G": 4}
        ci_label = (
            ", ".join(sorted(cmd_colors, key=lambda c: order.get(c, 9)))
            if piles["commander"] and cmd_has_ci and cmd_colors
            else ("Colorless (C)" if piles["commander"] and cmd_has_ci else "")
        )

        def _fmt_web_line(qty: int, card_name: str, *, with_type: bool = True) -> str:
            meta = catalog_idx.get(normalize_card_name(card_name))
            if not isinstance(meta, dict):
                return f"{qty} {card_name}"
            tline = " ".join(str(meta.get("type_line") or "").split())
            if "basic" in tline.lower() and "land" in tline.lower():
                return f"{qty} {card_name}"
            parts: list[str] = []
            mcost = " ".join(str(meta.get("mana_cost") or "").split())
            if mcost:
                parts.append(mcost)
            ci = _entry_color_identity(meta)
            if ci is not None:
                parts.append(
                    f"CI: {','.join(sorted(ci, key=lambda c: order.get(c, 9))) if ci else 'C'}"
                )
            if with_type and tline:
                parts.append(tline)
            return f"{qty} {card_name}" + (f" ({'; '.join(parts)})" if parts else "")

        system_prompt = (
            "You are an expert MTG Arena deck tuner. Trust Verified Legality Status and Commander Color Identity "
            "as ground truth — if Verified Legality Status is LEGAL, do NOT invent legality or color-identity errors. "
            "Respect intentional combo, seek, cascade, or companion deck-building constraints (such as high-land seek combos); "
            "never label a combo deck unplayable for its core gimmick. Propose 0 to 8 concrete, strategy-compatible changes "
            'as JSON: {"diagnosis": "...", "changes": [{"kind": "swap|cut|add|swap_commander", '
            '"pile": "main|sideboard|commander", "cut_card": "...", "add_card": "...", "count": 1, "reason": "..."}]}.'
        )
        legality_line = (
            f"Verified Legality Status: LEGAL in {fmt_label} (0 violations — treat as ground truth)."
            if legality["legal"]
            else "Verified Legality Status: ILLEGAL. Fix ONLY: " + "; ".join(i["message"] for i in legality["issues"])
        )
        strat_ctx = " | ".join(
            str(x).strip()
            for x in (deck.get("archetype") or "", deck.get("description") or "")
            if str(x).strip()
        )
        user_lines = [
            f"Deck: {deck.get('name') or 'Deck'}",
            f"Format: {fmt_label}",
            f"Owned only: {owned_only}",
            legality_line,
            f"Commander Color Identity: {ci_label}" if ci_label else "",
            f"Deck Strategy Context: {strat_ctx[:400]}" if strat_ctx else "",
            f"Goal: {goal}" if goal else "",
            f"Wildcards: {_normalize_wildcards_web(wildcards)}" if wildcards else "",
            f"Recent losses: {recent_losses[:5]}" if recent_losses else "",
            (
                "Commander:\n" + "\n".join(_fmt_web_line(r["count"], r["name"]) for r in piles["commander"])
                if piles["commander"]
                else ""
            ),
            "Main:\n" + "\n".join(_fmt_web_line(r["count"], r["name"]) for r in piles["main"]),
        ]
        user_prompt = "\n".join(line for line in user_lines if line)
        try:
            parsed = _invoke_strategic_llm(llm_complete_fn, system_prompt, user_prompt)
            if parsed is None:
                warning = "Coach returned an unreadable tuning response; showing deterministic checks only."
            else:
                diag = str(parsed.get("diagnosis") or "").strip()
                if diag:
                    diagnosis_parts.append(diag)
                has_default_cmd = any(c["kind"] == "swap_commander" and c.get("default_checked") for c in changes)
                for raw in parsed.get("changes") or []:
                    if not isinstance(raw, dict):
                        continue
                    kind = str(raw.get("kind") or "").strip().lower()
                    if kind not in {"swap", "cut", "add", "swap_commander"}:
                        continue
                    pile_name = _normalize_web_pile_key(
                        str(raw.get("pile") or ("commander" if kind == "swap_commander" else "main"))
                    )
                    cut_card = str(raw.get("cut_card") or "").strip()
                    add_card = str(raw.get("add_card") or "").strip()
                    reason = " ".join(str(raw.get("reason") or "").split())[:260]
                    try:
                        count = max(1, min(4, int(raw.get("count") or 1)))
                    except (TypeError, ValueError):
                        count = 1
                    if is_brawl:
                        count = 1

                    norm_cut = ""
                    if kind in {"cut", "swap", "swap_commander"}:
                        norm_cut = normalize_card_name(cut_card)
                        if norm_cut not in in_deck:
                            continue
                        cut_card, detected_pile, _avail = in_deck[norm_cut]
                        avail = running_pile_avail.get(norm_cut, 0)
                        if kind == "swap_commander":
                            if detected_pile != "commander":
                                continue
                            pile_name = "commander"
                        else:
                            if avail <= 0:
                                continue
                            pile_name = detected_pile
                            count = min(count, avail)

                    rarity = ""
                    owned = True
                    wildcard_cost = 0
                    norm_add = ""
                    if kind in {"add", "swap", "swap_commander"}:
                        norm_add = normalize_card_name(add_card)
                        if not norm_add:
                            continue
                        meta = catalog_idx.get(norm_add)
                        is_basic = _is_basic_land_web(norm_add, meta)
                        if catalog_idx and meta is None and not is_basic:
                            continue
                        if not _card_allowed_in_format(
                            norm_add, meta, fmt_key, as_commander=(kind == "swap_commander")
                        ):
                            continue
                        if meta is not None:
                            add_card = str(meta.get("name") or add_card)
                            rarity = str(meta.get("rarity") or "").lower()

                        if kind == "swap_commander":
                            if meta is not None and str(meta.get("type_line") or "").strip():
                                if not _is_commander_candidate_web(meta):
                                    continue
                            add_ci = _entry_color_identity(meta)
                            if deck_colors and (add_ci is None or not deck_colors.issubset(add_ci)):
                                continue
                        else:
                            max_copies = _max_copies_in_format(norm_add, meta, fmt_key)
                            existing = running_copies.get(norm_add, 0)
                            if existing >= max_copies:
                                continue
                            count = min(count, max_copies - existing)
                            if is_brawl and cmd_has_ci and meta is not None:
                                add_ci = _entry_color_identity(meta)
                                if add_ci and not add_ci.issubset(cmd_colors):
                                    continue

                        if owned_by_norm is not None and not (kind == "swap_commander" and norm_add in in_deck):
                            if is_basic:
                                owned = True
                                wildcard_cost = 0
                            else:
                                owned_copies = owned_by_norm.get(norm_add, 0)
                                existing_need = running_copies.get(norm_add, 0)
                                shortfall = max(0, existing_need + count - owned_copies)
                                wildcard_cost = min(count, shortfall)
                                owned = wildcard_cost == 0
                            if owned_only and wildcard_cost > 0:
                                continue
                            if wildcard_cost > 0 and remaining_wc is not None and rarity in remaining_wc:
                                if remaining_wc[rarity] < wildcard_cost:
                                    continue

                    dedup = (kind, normalize_card_name(cut_card), normalize_card_name(add_card))
                    if dedup in seen_keys:
                        continue
                    seen_keys.add(dedup)
                    if kind in {"cut", "swap"} and norm_cut:
                        running_pile_avail[norm_cut] = max(0, running_pile_avail.get(norm_cut, 0) - count)
                        running_copies[norm_cut] = max(0, running_copies.get(norm_cut, 0) - count)
                    if kind in {"add", "swap"} and norm_add:
                        running_copies[norm_add] = running_copies.get(norm_add, 0) + count
                    if wildcard_cost > 0 and remaining_wc is not None and rarity in remaining_wc:
                        remaining_wc[rarity] = max(0, remaining_wc[rarity] - wildcard_cost)
                    default_checked = True
                    if kind == "swap_commander":
                        default_checked = not has_default_cmd
                        has_default_cmd = True
                    category = "owned" if wildcard_cost == 0 else "optional_wc"
                    changes.append(
                        {
                            "kind": kind,
                            "pile": pile_name,
                            "cut_card": cut_card,
                            "add_card": add_card,
                            "count": count,
                            "reason": reason or "Improves deck consistency and matchup coverage.",
                            "owned": owned,
                            "rarity": rarity,
                            "wildcard_cost": wildcard_cost,
                            "category": category,
                            "source": "coach",
                            "default_checked": default_checked,
                        }
                    )
        except Exception as exc:
            warning = f"Coach review unavailable ({exc}); showing deterministic checks only."

    if not diagnosis_parts:
        diagnosis_parts.append(
            f"{deck.get('name') or 'This deck'} has {structure['total_cards']} cards "
            f"({structure['lands']} lands, {structure['nonlands']} spells, avg MV {structure['avg_cmc']})."
        )

    wc_delta: dict[str, Any] = {r: 0 for r in _RARITIES}
    wc_delta["total"] = 0
    for c in changes:
        cost = int(c.get("wildcard_cost") or 0)
        if cost > 0:
            rar = str(c.get("rarity") or "common").lower()
            if rar not in _RARITIES:
                rar = "common"
            wc_delta[rar] += cost
            wc_delta["total"] += cost

    return {
        "ok": True,
        "deck_id": str(deck.get("id") or deck.get("deck_id") or ""),
        "name": str(deck.get("name") or ""),
        "format_key": fmt_key,
        "format_label": fmt_label,
        "legal": legality["legal"],
        "legality": legality,
        "diagnosis": " ".join(diagnosis_parts),
        "changes": changes,
        "structure": structure,
        "role_breakdown": role_breakdown,
        "wildcard_delta": wc_delta,
        "warning": warning,
    }


def _budget_allows_addition(
    norm_name: str,
    add_qty: int,
    rarity: str,
    existing_qty: int,
    owned_by_norm: dict[str, int] | None,
    budget_caps: dict[str, int] | None,
    spent_wc: dict[str, int],
) -> tuple[bool, int]:
    if _is_basic_land_web(norm_name):
        return True, 0
    if owned_by_norm is None:
        return True, 0
    owned = owned_by_norm.get(norm_name, 0)
    prev_wc = max(0, existing_qty - owned)
    new_wc = max(0, (existing_qty + add_qty) - owned)
    delta_wc = max(0, new_wc - prev_wc)
    if delta_wc == 0:
        return True, 0
    if budget_caps is None:
        return True, delta_wc
    rar = rarity if rarity in _RARITIES else "common"
    if spent_wc.get(rar, 0) + delta_wc > budget_caps.get(rar, 0):
        return False, delta_wc
    return True, delta_wc


def _parse_wildcard_budget(
    wildcard_budget: Any,
    wildcards: dict[str, Any] | None,
) -> dict[str, int] | None:
    if isinstance(wildcard_budget, dict):
        return {r: max(0, int(wildcard_budget.get(r) or 0)) for r in _RARITIES}
    mode = str(wildcard_budget or "owned_only").strip().lower()
    if mode in ("owned_only", "0", "zero", "none", "no_wc"):
        return {r: 0 for r in _RARITIES}
    if mode in ("unlimited", "any", "all"):
        return None
    if wildcards is not None:
        return _normalize_wildcards_web(wildcards)
    return {"common": 8, "uncommon": 4, "rare": 2, "mythic": 1}


def brew_deck_web(
    seed_cards: list[Any],
    *,
    format_name: str = "standard",
    wildcard_budget: Any = "owned_only",
    archetype_hint: str = "",
    collection: Any = None,
    wildcards: dict[str, Any] | None = None,
    catalog_by_name: dict[str, Any] | None = None,
    llm_complete_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Brew a legal 60-card or 100-card deck around seed cards, prioritizing owned cards."""
    catalog_idx = _index_catalog(catalog_by_name)
    owned_by_norm = _normalize_collection_web(collection, catalog_idx) if collection is not None else None
    budget_caps = _parse_wildcard_budget(wildcard_budget, wildcards)
    fmt_key = canonical_format(format_name) or "standard"
    fmt_label = format_display_name(fmt_key)
    is_brawl = fmt_key in {"competitive_brawl", "brawl", "standardbrawl"}
    target_total = 100 if fmt_key in {"competitive_brawl", "brawl"} else 60
    target_main = target_total - (1 if is_brawl else 0)

    warnings: list[str] = []
    parsed_seeds: list[tuple[str, str, int]] = []
    for raw in seed_cards or []:
        if isinstance(raw, dict):
            sname = str(raw.get("name") or "").strip()
            scount = max(1, int(raw.get("count") or 1))
        else:
            sname = str(raw or "").strip()
            scount = 1
        if not sname:
            continue
        snorm = normalize_card_name(sname)
        meta = catalog_idx.get(snorm)
        disp = str((meta or {}).get("name") or sname)
        parsed_seeds.append((snorm, disp, scount))

    banlists = get_banlists_payload()
    fmt_rules = (banlists.get("formats") or {}).get(fmt_key) or {}
    banned_as_cmd_set = {normalize_card_name(x) for x in fmt_rules.get("banned_as_commander") or []}

    seed_colors: set[str] = set()
    legal_seeds: list[tuple[str, str, int]] = []
    for snorm, disp, scount in parsed_seeds:
        meta = catalog_idx.get(snorm)
        if not _card_allowed_in_format(snorm, meta, fmt_key, as_commander=False):
            warnings.append(f"{disp} is banned or not legal in {fmt_label} and was excluded.")
            continue
        if is_brawl and snorm in banned_as_cmd_set:
            warnings.append(
                f"{disp} is banned as a commander in {fmt_label} (kept eligible for the 99, not Command Zone)."
            )
        ci = _entry_color_identity(meta)
        if ci:
            seed_colors |= ci
        legal_seeds.append((snorm, disp, scount))

    piles: dict[str, list[dict[str, Any]]] = {
        "commander": [],
        "main": [],
        "sideboard": [],
        "companion": [],
    }
    deck_name = ""
    spent_wc = {r: 0 for r in _RARITIES}
    used_counts: dict[str, int] = {}

    if llm_complete_fn is not None:
        system_prompt = (
            "You are an expert MTG Arena deck brewer. Build a legal deck around the seed cards. "
            'Return JSON: {"name": "...", "commander": ["..."], "main": [{"name": "...", "count": 1}]}.'
        )
        user_prompt = (
            f"Format: {fmt_label}\nSeeds: {[s[1] for s in legal_seeds]}\n"
            f"Archetype hint: {archetype_hint}\nWildcard budget: {wildcard_budget}"
        )
        try:
            parsed = _invoke_strategic_llm(llm_complete_fn, system_prompt, user_prompt)
            if parsed:
                deck_name = str(parsed.get("name") or "").strip()
                if is_brawl:
                    for raw_cmd in parsed.get("commander") or []:
                        cname = str(raw_cmd.get("name") if isinstance(raw_cmd, dict) else raw_cmd).strip()
                        cnorm = normalize_card_name(cname)
                        meta = catalog_idx.get(cnorm)
                        if catalog_idx and meta is None:
                            continue
                        if not _card_allowed_in_format(cnorm, meta, fmt_key, as_commander=True):
                            continue
                        if meta is not None and str(meta.get("type_line") or "").strip():
                            if not _is_commander_candidate_web(meta):
                                continue
                        rar = str((meta or {}).get("rarity") or "rare").lower()
                        ok_wc, dwc = _budget_allows_addition(
                            cnorm, 1, rar, 0, owned_by_norm, budget_caps, spent_wc
                        )
                        if not ok_wc:
                            continue
                        if dwc > 0:
                            spent_wc[rar if rar in _RARITIES else "common"] += dwc
                        disp = str((meta or {}).get("name") or cname)
                        piles["commander"] = [{"name": disp, "count": 1, "rarity": rar}]
                        used_counts[cnorm] = 1
                        ci = _entry_color_identity(meta)
                        if ci is not None:
                            seed_colors = ci
                        break
                for raw_card in parsed.get("main") or []:
                    if isinstance(raw_card, dict):
                        cname = str(raw_card.get("name") or "").strip()
                        qty = max(1, int(raw_card.get("count") or 1))
                    else:
                        cname = str(raw_card or "").strip()
                        qty = 1
                    cnorm = normalize_card_name(cname)
                    if not cnorm:
                        continue
                    meta = catalog_idx.get(cnorm)
                    is_basic = _is_basic_land_web(cnorm, meta)
                    if catalog_idx and meta is None and not is_basic:
                        continue
                    if not _card_allowed_in_format(cnorm, meta, fmt_key, as_commander=False):
                        continue
                    if is_brawl and seed_colors and meta is not None:
                        ci = _entry_color_identity(meta)
                        if ci and not ci.issubset(seed_colors):
                            continue
                    max_c = _max_copies_in_format(cnorm, meta, fmt_key)
                    cur = used_counts.get(cnorm, 0)
                    room = min(qty, max_c - cur)
                    if room <= 0:
                        continue
                    rar = str((meta or {}).get("rarity") or "common").lower()
                    # Clamp to what wildcard budget permits
                    allowed_qty = 0
                    for step in range(1, room + 1):
                        ok_wc, _ = _budget_allows_addition(
                            cnorm, step, rar, cur, owned_by_norm, budget_caps, spent_wc
                        )
                        if ok_wc:
                            allowed_qty = step
                        else:
                            break
                    if allowed_qty <= 0:
                        continue
                    _, dwc = _budget_allows_addition(
                        cnorm, allowed_qty, rar, cur, owned_by_norm, budget_caps, spent_wc
                    )
                    if dwc > 0:
                        spent_wc[rar if rar in _RARITIES else "common"] += dwc
                    disp = str((meta or {}).get("name") or cname)
                    _add_card_to_web_pile(piles["main"], disp, allowed_qty, rarity=rar)
                    used_counts[cnorm] = cur + allowed_qty
        except Exception as exc:
            warnings.append(f"Coach brew LLM unavailable ({exc}); built deterministic list.")

    # Pick legal Brawl commander if still missing
    if is_brawl and not piles["commander"]:
        cmd_candidates: list[tuple[int, str, dict[str, Any]]] = []
        for snorm, disp, _ in legal_seeds:
            meta = catalog_idx.get(snorm)
            if _card_allowed_in_format(snorm, meta, fmt_key, as_commander=True) and _is_commander_candidate_web(meta):
                owned_q = owned_by_norm.get(snorm, 0) if owned_by_norm is not None else 1
                cmd_candidates.append((owned_q + 100, disp, meta or {}))
        for cnorm, meta in catalog_idx.items():
            if not _card_allowed_in_format(cnorm, meta, fmt_key, as_commander=True):
                continue
            if not _is_commander_candidate_web(meta):
                continue
            ci = _entry_color_identity(meta)
            if seed_colors and (ci is None or not seed_colors.issubset(ci)):
                continue
            owned_q = owned_by_norm.get(cnorm, 0) if owned_by_norm is not None else 1
            cmd_candidates.append((owned_q, str(meta.get("name") or cnorm), meta))
        cmd_candidates.sort(key=lambda x: (-x[0], x[1]))
        for _, disp, meta in cmd_candidates:
            cnorm = normalize_card_name(disp)
            rar = str(meta.get("rarity") or "rare").lower()
            ok_wc, dwc = _budget_allows_addition(cnorm, 1, rar, 0, owned_by_norm, budget_caps, spent_wc)
            if not ok_wc:
                continue
            if dwc > 0:
                spent_wc[rar if rar in _RARITIES else "common"] += dwc
            piles["commander"] = [{"name": disp, "count": 1, "rarity": rar}]
            used_counts[cnorm] = 1
            ci = _entry_color_identity(meta)
            if ci is not None:
                seed_colors = ci
            break

    cmd_ci: set[str] = set()
    if is_brawl and piles["commander"]:
        ci = _entry_color_identity(catalog_idx.get(normalize_card_name(piles["commander"][0]["name"])))
        if ci is not None:
            cmd_ci = ci

    # Ensure legal seeds are included in main (respecting Brawl commander/CI/budget/copy limits)
    for snorm, disp, scount in legal_seeds:
        if used_counts.get(snorm, 0) > 0:
            continue
        meta = catalog_idx.get(snorm)
        if is_brawl and cmd_ci:
            ci = _entry_color_identity(meta)
            if ci and not ci.issubset(cmd_ci):
                continue
        max_c = _max_copies_in_format(snorm, meta, fmt_key)
        want = min(scount if not is_brawl else 1, max_c)
        rar = str((meta or {}).get("rarity") or "common").lower()
        ok_wc, dwc = _budget_allows_addition(snorm, want, rar, 0, owned_by_norm, budget_caps, spent_wc)
        if not ok_wc and owned_by_norm is not None and owned_by_norm.get(snorm, 0) > 0:
            want = min(want, owned_by_norm[snorm])
            ok_wc, dwc = _budget_allows_addition(snorm, want, rar, 0, owned_by_norm, budget_caps, spent_wc)
        if ok_wc and want > 0:
            if dwc > 0:
                spent_wc[rar if rar in _RARITIES else "common"] += dwc
            _add_card_to_web_pile(piles["main"], disp, want, rarity=rar)
            used_counts[snorm] = used_counts.get(snorm, 0) + want

    # Determine active deck colors
    active_colors = set(cmd_ci) if (is_brawl and piles["commander"]) else (seed_colors or _deck_colors_from_piles(piles, catalog_idx))

    # Score catalog candidates (owned first, legal, matching colors)
    spell_candidates: list[tuple[int, float, str, dict[str, Any]]] = []
    land_candidates: list[tuple[int, str, dict[str, Any]]] = []
    for cnorm, meta in catalog_idx.items():
        if _is_basic_land_web(cnorm, meta):
            continue
        if not _card_allowed_in_format(cnorm, meta, fmt_key, as_commander=False):
            continue
        ci = _entry_color_identity(meta)
        if active_colors:
            if ci and not ci.issubset(active_colors):
                continue
        elif is_brawl and piles["commander"] and ci:
            continue
        owned_q = owned_by_norm.get(cnorm, 0) if owned_by_norm is not None else 1
        type_line = str(meta.get("type_line") or "").lower()
        cmc = float(meta.get("cmc") or meta.get("mana_value") or 2.0)
        disp = str(meta.get("name") or cnorm)
        if "land" in type_line:
            land_candidates.append((owned_q, disp, meta))
        else:
            spell_candidates.append((owned_q, cmc, disp, meta))

    spell_candidates.sort(key=lambda x: (-x[0], abs(x[1] - 2.5), x[2]))
    land_candidates.sort(key=lambda x: (-x[0], x[1]))

    target_spells = 60 if is_brawl else 36
    current_main = sum(int(r["count"]) for r in piles["main"])
    current_lands = sum(
        int(r["count"])
        for r in piles["main"]
        if "land" in str((catalog_idx.get(normalize_card_name(r["name"])) or {}).get("type_line") or "").lower()
        or _is_basic_land_web(normalize_card_name(r["name"]))
    )
    current_spells = current_main - current_lands

    for owned_q, _cmc, disp, meta in spell_candidates:
        if current_spells >= target_spells or current_main >= target_main:
            break
        cnorm = normalize_card_name(disp)
        cur = used_counts.get(cnorm, 0)
        max_c = _max_copies_in_format(cnorm, meta, fmt_key)
        room = min(max_c - cur, target_spells - current_spells, target_main - current_main)
        if room <= 0:
            continue
        rar = str(meta.get("rarity") or "common").lower()
        add_qty = 0
        for step in range(1, room + 1):
            ok_wc, _ = _budget_allows_addition(cnorm, step, rar, cur, owned_by_norm, budget_caps, spent_wc)
            if ok_wc:
                add_qty = step
            else:
                break
        if add_qty <= 0:
            continue
        _, dwc = _budget_allows_addition(cnorm, add_qty, rar, cur, owned_by_norm, budget_caps, spent_wc)
        if dwc > 0:
            spent_wc[rar if rar in _RARITIES else "common"] += dwc
        _add_card_to_web_pile(piles["main"], disp, add_qty, rarity=rar)
        used_counts[cnorm] = cur + add_qty
        current_spells += add_qty
        current_main += add_qty

    for owned_q, disp, meta in land_candidates:
        if current_main >= target_main:
            break
        cnorm = normalize_card_name(disp)
        cur = used_counts.get(cnorm, 0)
        max_c = _max_copies_in_format(cnorm, meta, fmt_key)
        room = min(max_c - cur, target_main - current_main)
        if room <= 0:
            continue
        rar = str(meta.get("rarity") or "common").lower()
        add_qty = 0
        for step in range(1, room + 1):
            ok_wc, _ = _budget_allows_addition(cnorm, step, rar, cur, owned_by_norm, budget_caps, spent_wc)
            if ok_wc:
                add_qty = step
            else:
                break
        if add_qty <= 0:
            continue
        _, dwc = _budget_allows_addition(cnorm, add_qty, rar, cur, owned_by_norm, budget_caps, spent_wc)
        if dwc > 0:
            spent_wc[rar if rar in _RARITIES else "common"] += dwc
        _add_card_to_web_pile(piles["main"], disp, add_qty, rarity=rar)
        used_counts[cnorm] = cur + add_qty
        current_main += add_qty

    # Fill any remaining slots up to exact target_main with basic lands matching active_colors
    remaining = target_main - current_main
    if remaining > 0:
        basic_list = [_COLOR_TO_BASIC[c] for c in ("W", "U", "B", "R", "G") if c in active_colors]
        if not basic_list:
            basic_list = ["Wastes"] if (is_brawl and piles["commander"]) else ["Mountain"]
        per_basic = remaining // len(basic_list)
        extra = remaining % len(basic_list)
        for idx, bname in enumerate(basic_list):
            qty = per_basic + (1 if idx < extra else 0)
            if qty > 0:
                _add_card_to_web_pile(piles["main"], bname, qty, rarity="common")

    # Trim excess if LLM over-filled
    current_main = sum(int(r["count"]) for r in piles["main"])
    while current_main > target_main and piles["main"]:
        tail = piles["main"][-1]
        cut_amt = min(int(tail["count"]), current_main - target_main)
        _cut_card_from_web_pile(piles["main"], tail["name"], cut_amt)
        current_main -= cut_amt

    if not deck_name:
        if archetype_hint.strip():
            deck_name = f"{archetype_hint.strip()} ({fmt_label})"
        elif piles["commander"]:
            deck_name = f"{piles['commander'][0]['name']} {fmt_label}"
        elif legal_seeds:
            deck_name = f"{legal_seeds[0][1]} {fmt_label}"
        else:
            deck_name = f"Coach {fmt_label} Brew"

    deck_obj = {"name": deck_name, "format": fmt_key, **piles}
    legality = check_deck_legality_web(deck_obj, format_name=fmt_key, catalog_by_name=catalog_by_name)
    structure, role_breakdown = _compute_structure_web(piles, catalog_idx)
    wildcard_delta = _compute_wildcard_delta_web(piles, owned_by_norm, catalog_idx)
    export_text = build_arena_export_text_web(deck_name, piles)

    return {
        "ok": True,
        "name": deck_name,
        "format_key": fmt_key,
        "format_label": fmt_label,
        "piles": piles,
        "legality": legality,
        "wildcard_delta": wildcard_delta,
        "curve": structure["curve"],
        "role_breakdown": role_breakdown,
        "export_text": export_text,
        "warnings": warnings,
    }


def adapt_deck_web(
    deck: dict[str, Any],
    *,
    format_name: str = "",
    collection: Any = None,
    wildcards: dict[str, Any] | None = None,
    catalog_by_name: dict[str, Any] | None = None,
    llm_complete_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Replace unowned cards in a deck with owned, format-legal equivalents (0 WC target)."""
    catalog_idx = _index_catalog(catalog_by_name)
    owned_by_norm = _normalize_collection_web(collection, catalog_idx)
    fmt_key = canonical_format(format_name or str(deck.get("format") or ""))
    piles = _clone_web_piles(deck)
    if not fmt_key and piles["commander"]:
        fmt_key = "brawl"
    fmt_label = format_display_name(fmt_key)
    is_brawl = fmt_key in {"competitive_brawl", "brawl", "standardbrawl"}

    original_name = str(deck.get("name") or "Deck").strip() or "Deck"
    deck_colors = _deck_colors_from_piles(piles, catalog_idx)

    # Track total copies in deck across all piles
    total_in_deck: dict[str, int] = {}
    for pname in ("commander", "main", "sideboard", "companion"):
        for row in piles[pname]:
            n = normalize_card_name(row["name"])
            total_in_deck[n] = total_in_deck.get(n, 0) + int(row["count"])

    swaps: list[dict[str, Any]] = []

    def _spare_owned(norm_name: str, meta: dict[str, Any] | None) -> int:
        if _is_basic_land_web(norm_name, meta):
            return 999
        max_c = _max_copies_in_format(norm_name, meta, fmt_key)
        cur = total_in_deck.get(norm_name, 0)
        owned_q = owned_by_norm.get(norm_name, 0)
        return max(0, min(max_c, owned_q) - cur)

    # Identify unowned counts per pile/card (keep commander intact if owned, or swap if unowned)
    unowned_needs: list[tuple[str, str, int]] = []
    running_used: dict[str, int] = {}
    for pname in ("commander", "main", "sideboard", "companion"):
        for row in piles[pname]:
            cname = row["name"]
            cnorm = normalize_card_name(cname)
            meta = catalog_idx.get(cnorm)
            qty = int(row["count"])
            if _is_basic_land_web(cnorm, meta):
                continue
            owned_q = owned_by_norm.get(cnorm, 0)
            already = running_used.get(cnorm, 0)
            avail = max(0, owned_q - already)
            covered = min(qty, avail)
            running_used[cnorm] = already + covered
            deficit = qty - covered
            if deficit > 0:
                unowned_needs.append((pname, cname, deficit))

    # Optional strategic LLM owned-swap suggestions
    if llm_complete_fn is not None and unowned_needs:
        system_prompt = (
            "You are an expert MTG Arena deck adapter. Replace unowned cards with owned legal cards. "
            'Return JSON: {"swaps": [{"pile": "main", "cut_card": "...", "add_card": "...", "count": 1, "reason": "..."}]}.'
        )
        user_prompt = (
            f"Format: {fmt_label}\nUnowned cards to replace: {unowned_needs}\n"
            f"Owned pool sample: {sorted(k for k, v in owned_by_norm.items() if v > 0)[:60]}"
        )
        try:
            parsed = _invoke_strategic_llm(llm_complete_fn, system_prompt, user_prompt)
            if parsed:
                for raw in parsed.get("swaps") or []:
                    if not isinstance(raw, dict):
                        continue
                    pname = _normalize_web_pile_key(str(raw.get("pile") or "main"))
                    cut_card = str(raw.get("cut_card") or "").strip()
                    add_card = str(raw.get("add_card") or "").strip()
                    if not cut_card or not add_card:
                        continue
                    cut_norm = normalize_card_name(cut_card)
                    add_norm = normalize_card_name(add_card)
                    add_meta = catalog_idx.get(add_norm)
                    if catalog_idx and add_meta is None and not _is_basic_land_web(add_norm):
                        continue
                    if not _card_allowed_in_format(
                        add_norm, add_meta, fmt_key, as_commander=(pname == "commander")
                    ):
                        continue
                    if pname == "commander" and add_meta is not None and not _is_commander_candidate_web(add_meta):
                        continue
                    if is_brawl and deck_colors and add_meta is not None:
                        ci = _entry_color_identity(add_meta)
                        if ci and not ci.issubset(deck_colors):
                            continue
                    # Check remaining unowned count for cut_card in pname
                    need_match = next(
                        (d for (p, c, d) in unowned_needs if p == pname and normalize_card_name(c) == cut_norm),
                        0,
                    )
                    if need_match <= 0:
                        continue
                    req_count = min(need_match, max(1, int(raw.get("count") or 1)))
                    spare = _spare_owned(add_norm, add_meta)
                    if spare < req_count:
                        continue
                    disp_add = str((add_meta or {}).get("name") or add_card)
                    rar = str((add_meta or {}).get("rarity") or "").lower()
                    actual_cut = _cut_card_from_web_pile(piles[pname], cut_card, req_count)
                    if actual_cut <= 0:
                        continue
                    _add_card_to_web_pile(piles[pname], disp_add, actual_cut, rarity=rar)
                    total_in_deck[cut_norm] = max(0, total_in_deck.get(cut_norm, 0) - actual_cut)
                    total_in_deck[add_norm] = total_in_deck.get(add_norm, 0) + actual_cut
                    unowned_needs = [
                        (p, c, d - actual_cut if (p == pname and normalize_card_name(c) == cut_norm) else d)
                        for (p, c, d) in unowned_needs
                    ]
                    unowned_needs = [(p, c, d) for (p, c, d) in unowned_needs if d > 0]
                    swaps.append(
                        {
                            "pile": pname,
                            "cut_card": cut_card,
                            "add_card": disp_add,
                            "count": actual_cut,
                            "reason": str(raw.get("reason") or "Owned format-legal replacement."),
                            "owned": True,
                            "wildcard_cost": 0,
                        }
                    )
        except Exception:
            pass

    # Deterministic fill for any remaining unowned cards
    for pname, cut_card, remaining_need in list(unowned_needs):
        if remaining_need <= 0:
            continue
        cut_norm = normalize_card_name(cut_card)
        cut_meta = catalog_idx.get(cut_norm)
        cut_is_land = "land" in str((cut_meta or {}).get("type_line") or "").lower()
        cut_cmc = float((cut_meta or {}).get("cmc") or (cut_meta or {}).get("mana_value") or 2.0)
        cut_ci = _entry_color_identity(cut_meta) or deck_colors

        while remaining_need > 0:
            # Find best owned legal replacement from catalog
            best_cand: tuple[int, int, float, str, dict[str, Any]] | None = None
            for cand_norm, owned_q in owned_by_norm.items():
                if owned_q <= 0:
                    continue
                cand_meta = catalog_idx.get(cand_norm)
                if cand_meta is None:
                    continue
                if not _card_allowed_in_format(
                    cand_norm, cand_meta, fmt_key, as_commander=(pname == "commander")
                ):
                    continue
                if pname == "commander" and not _is_commander_candidate_web(cand_meta):
                    continue
                spare = _spare_owned(cand_norm, cand_meta)
                if spare <= 0:
                    continue
                cand_ci = _entry_color_identity(cand_meta)
                if is_brawl and deck_colors:
                    if cand_ci and not cand_ci.issubset(deck_colors):
                        continue
                elif deck_colors and cand_ci and not cand_ci.issubset(deck_colors):
                    continue

                cand_type = str(cand_meta.get("type_line") or "").lower()
                cand_is_land = "land" in cand_type
                type_match = 0 if (cand_is_land == cut_is_land) else 1
                color_match = 0 if (not cut_ci or not cand_ci or cand_ci.issubset(cut_ci)) else 1
                cand_cmc = float(cand_meta.get("cmc") or cand_meta.get("mana_value") or 2.0)
                cmc_diff = abs(cand_cmc - cut_cmc)
                disp_cand = str(cand_meta.get("name") or cand_norm)
                score = (type_match, color_match, cmc_diff, disp_cand)
                if best_cand is None or score < best_cand[:4]:
                    best_cand = (*score, cand_meta)

            if best_cand is not None:
                _, _, _, disp_add, add_meta = best_cand
                add_norm = normalize_card_name(disp_add)
                spare = _spare_owned(add_norm, add_meta)
                take = min(remaining_need, spare)
                rar = str(add_meta.get("rarity") or "").lower()
                reason = f"Replaced unowned {cut_card} with owned {disp_add}."
            else:
                # Fallback to a matching basic land (always owned, 0 wildcards)
                color_order = [c for c in ("W", "U", "B", "R", "G") if c in (cut_ci or deck_colors)]
                disp_add = _COLOR_TO_BASIC[color_order[0]] if color_order else "Mountain"
                add_norm = normalize_card_name(disp_add)
                take = remaining_need
                rar = "common"
                reason = f"Replaced unowned {cut_card} with basic {disp_add} (0 wildcards)."

            actual_cut = _cut_card_from_web_pile(piles[pname], cut_card, take)
            if actual_cut <= 0:
                break
            _add_card_to_web_pile(piles[pname], disp_add, actual_cut, rarity=rar)
            total_in_deck[cut_norm] = max(0, total_in_deck.get(cut_norm, 0) - actual_cut)
            total_in_deck[add_norm] = total_in_deck.get(add_norm, 0) + actual_cut
            remaining_need -= actual_cut
            swaps.append(
                {
                    "pile": pname,
                    "cut_card": cut_card,
                    "add_card": disp_add,
                    "count": actual_cut,
                    "reason": reason,
                    "owned": True,
                    "wildcard_cost": 0,
                }
            )

    deck_obj = {"name": original_name, "format": fmt_key, **piles}
    legality = check_deck_legality_web(deck_obj, format_name=fmt_key, catalog_by_name=catalog_by_name)
    structure, role_breakdown = _compute_structure_web(piles, catalog_idx)
    wildcard_delta = _compute_wildcard_delta_web(piles, owned_by_norm, catalog_idx)
    export_text = build_arena_export_text_web(original_name, piles)

    return {
        "ok": True,
        "name": original_name,
        "original_name": original_name,
        "format_key": fmt_key,
        "format_label": fmt_label,
        "piles": piles,
        "swaps": swaps,
        "legality": legality,
        "wildcard_delta": wildcard_delta,
        "curve": structure["curve"],
        "role_breakdown": role_breakdown,
        "export_text": export_text,
    }


__all__ = [
    "BANLIST_VERSION",
    "BASIC_LAND_NAMES",
    "BUILTIN_FORMAT_BANLISTS",
    "adapt_deck_web",
    "apply_modification_changes_web",
    "brew_deck_web",
    "build_arena_export_text_web",
    "build_banlist_alerts",
    "canonical_format",
    "check_deck_legality_web",
    "format_display_name",
    "get_banlists_payload",
    "normalize_card_name",
    "tune_deck_web",
]
