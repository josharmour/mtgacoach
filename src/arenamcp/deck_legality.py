"""Deterministic MTG Arena format legality & banlist checks (including Competitive Brawl).

Catches format-breaking issues locally without relying on an LLM:
- Competitive Brawl's "Banned as Commander" list (legal in the 99, illegal in Command Zone),
  including Minsc & Boo, Timeless Heroes (added Nov 30, 2026).
- Format banlists and Timeless restricted list, with local file cache and live refresh.
- Scryfall / CardDatabase format legalities when populated.
- Brawl / Standard Brawl / Constructed deck size, copy limits (singleton / restricted / 4-of),
  and commander color identity.
- Automatic legal commander swap suggestions from cards already in the 99 when a
  commander is banned as commander.
"""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BANLIST_VERSION = "2026-12-04"
BANLIST_CACHE_PATH = Path.home() / ".arenamcp" / "cache" / "banlists.json"
BANLIST_CACHE_TTL_SECONDS = 6 * 3600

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

BUILTIN_FORMAT_BANLISTS: dict[str, dict[str, list[str]]] = {
    "competitive_brawl": {
        "banned_as_commander": sorted(COMPETITIVE_BRAWL_BANNED_AS_COMMANDER),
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

_BANLIST_LOCK = threading.RLock()
_BANLIST_OVERRIDE: dict[str, Any] | None = None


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


def _clean_card_list(items: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        norm = normalize_card_name(str(raw or ""))
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _normalize_banlist_payload(
    payload: dict[str, Any] | None,
    *,
    source: str = "builtin",
) -> dict[str, Any]:
    """Merge an optional override/server payload onto BUILTIN_FORMAT_BANLISTS."""
    formats: dict[str, dict[str, list[str]]] = copy.deepcopy(BUILTIN_FORMAT_BANLISTS)
    version = BANLIST_VERSION
    if isinstance(payload, dict):
        if str(payload.get("version") or "").strip():
            version = str(payload["version"]).strip()
        raw_formats = payload.get("formats")
        if not isinstance(raw_formats, dict):
            # Support direct {format_key: {banned_as_commander, banned, restricted}} shape.
            raw_formats = {
                k: v
                for k, v in payload.items()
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
    return {
        "version": version,
        "formats": formats,
        "source": source,
    }


def _is_valid_banlist_response(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("ok") is False:
        return False
    if isinstance(payload.get("formats"), dict):
        return True
    return any(
        isinstance(v, dict) and any(rk in v for rk in ("banned_as_commander", "banned", "restricted"))
        for v in payload.values()
    )


def _read_banlist_cache(path: Path) -> tuple[dict[str, Any] | None, float]:
    try:
        if not path.is_file():
            return None, 0.0
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not _is_valid_banlist_response(raw):
            return None, 0.0
        fetched_at = float(raw.get("fetched_at") or 0.0)
        if fetched_at <= 0.0:
            fetched_at = float(path.stat().st_mtime)
        return raw, fetched_at
    except Exception:
        return None, 0.0


def _write_banlist_cache(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        to_save = {
            "version": payload.get("version") or BANLIST_VERSION,
            "formats": payload.get("formats") or {},
            "fetched_at": time.time(),
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(to_save, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:
        logger.debug("Failed to write banlist cache %s: %s", path, exc)


def set_banlist_override(payload: dict[str, Any] | None) -> None:
    """Set or clear the thread-safe in-memory banlist override."""
    global _BANLIST_OVERRIDE
    with _BANLIST_LOCK:
        if payload is None:
            _BANLIST_OVERRIDE = None
        else:
            _BANLIST_OVERRIDE = _normalize_banlist_payload(payload, source="override")


def get_active_banlists(
    *,
    refresh: bool = False,
    cache_path: Path | None = None,
    fetcher: Callable[[], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Return active format banlists from override, local cache, fetcher, or builtin defaults."""
    global _BANLIST_OVERRIDE
    path = cache_path if cache_path is not None else BANLIST_CACHE_PATH
    now = time.time()

    with _BANLIST_LOCK:
        if not refresh and _BANLIST_OVERRIDE is not None:
            return copy.deepcopy(_BANLIST_OVERRIDE)

    cached_raw, fetched_at = _read_banlist_cache(path)
    cache_fresh = cached_raw is not None and (now - fetched_at) < BANLIST_CACHE_TTL_SECONDS

    if not refresh and cache_fresh:
        return _normalize_banlist_payload(cached_raw, source="cache")

    if fetcher is not None:
        try:
            fetched = fetcher()
        except Exception as exc:
            logger.debug("Banlist fetcher failed: %s", exc)
            fetched = None
        if _is_valid_banlist_response(fetched):
            normalized = _normalize_banlist_payload(fetched, source="network")
            _write_banlist_cache(path, normalized)
            with _BANLIST_LOCK:
                if _BANLIST_OVERRIDE is not None:
                    _BANLIST_OVERRIDE = _normalize_banlist_payload(normalized, source="override")
            return normalized

    if refresh:
        with _BANLIST_LOCK:
            if _BANLIST_OVERRIDE is not None:
                return copy.deepcopy(_BANLIST_OVERRIDE)

    if cached_raw is not None:
        return _normalize_banlist_payload(cached_raw, source="cache")

    return _normalize_banlist_payload(None, source="builtin")


def refresh_banlists_async(*, cache_path: Path | None = None) -> None:
    """Start a daemon thread to refresh banlists from ``cloud_sync.fetch_meta_banlists``."""

    def _work() -> None:
        try:
            from arenamcp.cloud_sync import fetch_meta_banlists

            res = get_active_banlists(
                refresh=True,
                cache_path=cache_path,
                fetcher=fetch_meta_banlists,
            )
            if res.get("source") == "network":
                set_banlist_override(res)
        except Exception as exc:
            logger.debug("Async banlist refresh failed: %s", exc)

    threading.Thread(target=_work, name="banlist-refresh", daemon=True).start()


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


def _extract_pile_entries(deck: dict[str, Any], *keys: str) -> list[tuple[int, int, str]]:
    raw_entries: list[Any] = []
    for key in keys:
        val = deck.get(key)
        if val:
            raw_entries = list(val)
            break
    out: list[tuple[int, int, str]] = []
    for entry in raw_entries:
        if isinstance(entry, dict):
            gid = int(entry.get("grp_id") or entry.get("cardId") or 0)
            qty = int(entry.get("count") or entry.get("quantity") or 1)
            raw_name = str(entry.get("name") or "").strip()
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            gid, qty = int(entry[0]), int(entry[1])
            raw_name = str(entry[2]).strip() if len(entry) >= 3 and entry[2] else ""
        else:
            gid, qty, raw_name = int(entry or 0), 1, ""
        if (gid > 0 or raw_name) and qty > 0:
            out.append((gid, qty, raw_name))
    return out


def _is_basic_land(info: Any, norm_name: str) -> bool:
    if norm_name in BASIC_LAND_NAMES:
        return True
    type_line = str(getattr(info, "type_line", "") or "").lower()
    return "basic" in type_line and "land" in type_line


def _is_unlimited_copy_card(info: Any, norm_name: str) -> bool:
    if _is_basic_land(info, norm_name):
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


def _lookup_card(card_db: Any, gid: int, raw_name: str = "") -> tuple[Any, int, str]:
    info = None
    if card_db is not None and gid > 0:
        getter = getattr(card_db, "get_card_by_arena_id", None)
        if callable(getter):
            try:
                info = getter(int(gid))
            except Exception:
                info = None
    if info is None and card_db is not None and raw_name:
        by_name = getattr(card_db, "get_card_by_name", None)
        if callable(by_name):
            try:
                info = by_name(raw_name)
            except Exception:
                info = None
    resolved_gid = int(gid) if gid > 0 else int(getattr(info, "arena_id", 0) or 0)
    resolved_name = str(getattr(info, "name", "") or raw_name or (f"#{resolved_gid}" if resolved_gid else ""))
    return info, resolved_gid, resolved_name


def check_deck_legality(
    deck: dict[str, Any],
    *,
    format_name: str = "",
    card_db: Any = None,
) -> LegalityReport:
    """Validate a deck's piles against Arena format rules and banlists.

    ``deck`` accepts both bridge/editor piles (``main``, ``sideboard``, ``command_zone``,
    ``companions``) and synced/web piles (``commander``, ``companion``), with entries as
    ``{"grp_id": int, "count": int}``, ``{"name": str, "count": int}``, or ``(grp_id, count)`` pairs.
    """
    fmt_key = canonical_format(format_name or str(deck.get("format") or ""))
    report = LegalityReport(format_key=fmt_key, format_label=format_display_name(fmt_key))

    main = _extract_pile_entries(deck, "main")
    sideboard = _extract_pile_entries(deck, "sideboard")
    command_zone = _extract_pile_entries(deck, "command_zone", "commander")
    companions = _extract_pile_entries(deck, "companions", "companion")

    # Infer Brawl if the deck has a commander and format wasn't explicitly specified.
    if not fmt_key and command_zone:
        fmt_key = "brawl"
        report.format_key = fmt_key
        report.format_label = format_display_name(fmt_key)

    active_banlists = get_active_banlists()
    fmt_rules = (active_banlists.get("formats") or {}).get(fmt_key) or {}
    banned_as_cmd_set = {
        normalize_card_name(x) for x in (fmt_rules.get("banned_as_commander") or []) if str(x).strip()
    }
    banned_set = {normalize_card_name(x) for x in (fmt_rules.get("banned") or []) if str(x).strip()}
    restricted_set = {normalize_card_name(x) for x in (fmt_rules.get("restricted") or []) if str(x).strip()}

    is_brawl = fmt_key in {"competitive_brawl", "brawl", "standardbrawl"}
    is_comp_brawl = fmt_key == "competitive_brawl"

    # 1. Deck size & commander presence
    main_total = sum(qty for _, qty, _ in main)
    cmd_total = sum(qty for _, qty, _ in command_zone)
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

    for raw_gid, _qty, raw_name in command_zone:
        info, gid, name = _lookup_card(card_db, raw_gid, raw_name)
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
        if is_brawl and norm in banned_as_cmd_set:
            banned_commanders.append((gid, name))
            report.issues.append(
                LegalityIssue(
                    code="banned_as_commander",
                    message=(
                        f"{name} is banned as a commander in {report.format_label} (still legal in the 99)."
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
    restricted_norms: set[str] = set(restricted_set)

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
        for raw_gid, qty, raw_name in entries:
            info, gid, name = _lookup_card(card_db, raw_gid, raw_name)
            norm = normalize_card_name(name)
            name_counts[norm] = name_counts.get(norm, 0) + qty
            name_display.setdefault(norm, name)
            name_gid.setdefault(norm, gid)
            if info is not None:
                name_info.setdefault(norm, info)

            if norm in banned_set:
                if ("banned", norm) not in seen_legality_flags:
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

            if (scryfall_fmt or is_comp_brawl) and info is not None:
                legalities = getattr(info, "legalities", None) or {}
                if scryfall_fmt:
                    status = str(legalities.get(scryfall_fmt) or "").lower()
                    if status == "restricted":
                        restricted_norms.add(norm)
                    elif status == "banned" and ("banned", norm) not in seen_legality_flags:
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
                elif is_comp_brawl:
                    # Competitive Brawl has its own banlist (don't inherit casual Brawl bans),
                    # but cards marked not_legal in Arena Brawl are also not legal here.
                    brawl_status = str(legalities.get("brawl") or "").lower()
                    if brawl_status == "not_legal" and ("not_legal", norm) not in seen_legality_flags:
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

    for norm, total_qty in name_counts.items():
        is_restricted = norm in restricted_norms
        max_copies = 1 if (is_brawl or is_restricted) else 4
        if total_qty <= max_copies:
            continue
        info = name_info.get(norm)
        if _is_unlimited_copy_card(info, norm):
            continue
        disp = name_display.get(norm, norm)
        if is_restricted and not is_brawl:
            msg = f"{disp} is restricted in {report.format_label} ({total_qty} copies, max 1)."
        else:
            msg = f"{disp} has {total_qty} copies ({report.format_label} allows at most {max_copies})."
        report.issues.append(
            LegalityIssue(
                code="copy_limit",
                message=msg,
                card_name=disp,
                grp_id=name_gid.get(norm, 0),
                pile="main",
                count=total_qty,
            )
        )

    # 4. Suggest immediate legal commander swaps from the 99 when banned as commander
    if banned_commanders and (is_comp_brawl or is_brawl):
        deck_colors: set[str] = set(commander_colors)
        for raw_gid, _qty, raw_name in main:
            info, _gid, _name = _lookup_card(card_db, raw_gid, raw_name)
            ci = _explicit_color_identity(info)
            if ci:
                deck_colors |= ci
        for raw_gid, _qty, raw_name in main:
            info, gid, name = _lookup_card(card_db, raw_gid, raw_name)
            if info is None or not _is_legal_brawl_commander_candidate(info):
                continue
            norm = normalize_card_name(name)
            if not name or norm in banned_as_cmd_set or norm in banned_set:
                continue
            info_legalities = getattr(info, "legalities", None) or {}
            if isinstance(info_legalities, dict):
                if scryfall_fmt:
                    st = str(info_legalities.get(scryfall_fmt) or "").lower()
                    if st in ("banned", "not_legal"):
                        continue
                elif is_comp_brawl:
                    if str(info_legalities.get("brawl") or "").lower() == "not_legal":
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


def _compute_missing_count(
    deck: dict[str, Any],
    collection: dict[int, int],
    card_db: Any = None,
) -> int:
    col_int: dict[int, int] = {}
    for k, v in collection.items():
        try:
            gid = int(k)
            qty = int(v)
        except (TypeError, ValueError):
            continue
        if gid > 0 and qty > 0:
            col_int[gid] = qty

    owned_by_norm: dict[str, int] = {}
    if card_db is not None:
        by_id = getattr(card_db, "get_card_by_arena_id", None)
        if callable(by_id):
            for gid, qty in col_int.items():
                try:
                    info = by_id(gid)
                except Exception:
                    info = None
                cname = str(getattr(info, "name", "") or "").strip()
                if cname:
                    norm = normalize_card_name(cname)
                    owned_by_norm[norm] = owned_by_norm.get(norm, 0) + qty

    needed_by_key: dict[str, int] = {}
    gids_by_key: dict[str, set[int]] = {}
    for pile_keys in (("command_zone", "commander"), ("main",), ("sideboard",), ("companions", "companion")):
        for raw_gid, qty, raw_name in _extract_pile_entries(deck, *pile_keys):
            info, gid, name = _lookup_card(card_db, raw_gid, raw_name)
            norm = normalize_card_name(name)
            if _is_basic_land(info, norm):
                continue
            key = norm if norm and not norm.startswith("#") else f"#{gid}"
            needed_by_key[key] = needed_by_key.get(key, 0) + qty
            if gid > 0:
                gids_by_key.setdefault(key, set()).add(gid)

    missing = 0
    for key, needed in needed_by_key.items():
        if key in owned_by_norm:
            owned = owned_by_norm[key]
        else:
            owned = sum(col_int.get(gid, 0) for gid in gids_by_key.get(key, set()))
        if needed > owned:
            missing += needed - owned
    return missing


def summarize_deck_health(
    deck: dict[str, Any],
    *,
    format_name: str = "",
    card_db: Any = None,
    collection: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Return UI-ready legality & collection health summary for a deck."""
    main_entries = _extract_pile_entries(deck, "main")
    has_main_cards = sum(qty for _, qty, _ in main_entries) > 0
    explicit_fmt = format_name or str(deck.get("format") or "")
    fmt_key = canonical_format(explicit_fmt)
    if deck.get("complete") is False and not has_main_cards:
        report = LegalityReport(format_key=fmt_key, format_label=format_display_name(fmt_key))
    else:
        report = check_deck_legality(deck, format_name=explicit_fmt, card_db=card_db)

    missing_count = (
        _compute_missing_count(deck, collection, card_db=card_db)
        if collection is not None and has_main_cards
        else 0
    )

    issue_dicts = [asdict(i) for i in report.issues]
    banned_cards: list[str] = []
    seen_banned: set[str] = set()
    for issue in report.issues:
        if issue.code in ("banned_as_commander", "banned", "not_legal") and issue.card_name:
            norm = normalize_card_name(issue.card_name)
            if norm not in seen_banned:
                seen_banned.add(norm)
                banned_cards.append(issue.card_name)

    if any(issue.code == "banned_as_commander" for issue in report.issues):
        status = "banned_commander"
        pill_label = "Banned Commander"
        tone = "bad"
    elif not report.legal:
        status = "illegal"
        pill_label = f"Illegal ({len(report.issues)})"
        tone = "bad"
    elif collection is not None and missing_count > 0:
        status = "missing"
        pill_label = f"Missing {missing_count}"
        tone = "warn"
    elif not has_main_cards or deck.get("complete") is False:
        status = "unknown"
        pill_label = "Unknown"
        tone = "muted"
    else:
        status = "legal"
        pill_label = "Legal"
        tone = "good"

    return {
        "status": status,
        "pill_label": pill_label,
        "tone": tone,
        "issues": issue_dicts,
        "missing_count": missing_count,
        "banned_cards": banned_cards,
        "format_key": report.format_key,
        "format_label": report.format_label,
        "legal": report.legal,
        "suggested_commander_swaps": list(report.suggested_commander_swaps),
    }


def banlist_alerts_for_decks(
    decks: list[dict[str, Any]],
    *,
    card_db: Any = None,
) -> list[dict[str, Any]]:
    """Return banlist alert entries for decks affected by banned/not-legal cards."""
    alerts: list[dict[str, Any]] = []
    for deck in decks or []:
        if not isinstance(deck, dict):
            continue
        health = summarize_deck_health(deck, card_db=card_db)
        ban_issues = [
            issue
            for issue in health["issues"]
            if issue.get("code") in ("banned_as_commander", "banned", "not_legal")
        ]
        if not ban_issues:
            continue
        deck_id = str(deck.get("deck_id") or deck.get("arena_deck_id") or "")
        deck_name = str(deck.get("name") or "Unnamed deck")
        fmt_label = health["format_label"]
        message = f"{deck_name} ({fmt_label}): " + "; ".join(
            str(i.get("message") or "") for i in ban_issues[:2] if i.get("message")
        )
        alerts.append(
            {
                "deck_id": deck_id,
                "deck_name": deck_name,
                "format_key": health["format_key"],
                "format_label": fmt_label,
                "banned_cards": health["banned_cards"],
                "pill_label": health["pill_label"],
                "issues": ban_issues,
                "message": message,
            }
        )
    return alerts


__all__ = [
    "BANLIST_VERSION",
    "BASIC_LAND_NAMES",
    "BUILTIN_FORMAT_BANLISTS",
    "COMPETITIVE_BRAWL_BANNED_AS_COMMANDER",
    "COMPETITIVE_BRAWL_BANNED_CARDS",
    "LegalityIssue",
    "LegalityReport",
    "banlist_alerts_for_decks",
    "canonical_format",
    "check_deck_legality",
    "format_display_name",
    "get_active_banlists",
    "normalize_card_name",
    "refresh_banlists_async",
    "set_banlist_override",
    "summarize_deck_health",
]
