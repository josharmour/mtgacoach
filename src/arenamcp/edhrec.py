"""EDHREC synergy client and collection-aware Competitive Brawl deck builder.

Instead of only matching exact 100-card singleton netdecks (which almost always
fail a player's wildcard balance due to 15-35 specific singleton rares/mythics),
this module queries EDHREC's public commander synergy JSON, filters strictly to
cards that exist on MTG Arena and are legal in Competitive Brawl, and assembles
complete 100-card decks prioritizing cards the player ALREADY owns (plus optional
affordable upgrades within their wildcard balance).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from arenamcp.cache_utils import FileCache
from arenamcp.deck_legality import (
    BASIC_LAND_NAMES,
    COMPETITIVE_BRAWL_BANNED_AS_COMMANDER,
    COMPETITIVE_BRAWL_BANNED_CARDS,
    normalize_card_name,
)

logger = logging.getLogger(__name__)

CACHE_DIR = Path.home() / ".arenamcp" / "cache" / "edhrec"
EDHREC_JSON_BASE = "https://json.edhrec.com/pages"
EDHREC_WEB_BASE = "https://edhrec.com"
CACHE_TTL_SECONDS = 12 * 3600
REQUEST_TIMEOUT_S = 8.0

_HEADERS = {
    "User-Agent": "mtgacoach/4.1 (+https://mtgacoach.com)",
    "Accept": "application/json",
}

_COLOR_TO_BASIC = {
    "W": "Plains",
    "U": "Island",
    "B": "Swamp",
    "R": "Mountain",
    "G": "Forest",
}

_LAND_HEADERS = frozenset({"lands", "utility lands"})
_RARITY_ORDER = ("common", "uncommon", "rare", "mythic")

# Paper EDH staples that appear in Arena's non-collectible/event tables (e.g. TLE/Cube)
# but are NOT legal in Brawl or Timeless on MTG Arena.
_ARENA_NOT_BRAWL_LEGAL: frozenset[str] = frozenset(
    {
        "sol ring",
        "mana crypt",
        "mana vault",
        "jeweled lotus",
        "black lotus",
        "ancestral recall",
        "time walk",
        "timetwister",
        "mox pearl",
        "mox sapphire",
        "mox jet",
        "mox ruby",
        "mox emerald",
        "tolarian academy",
        "gaea's cradle",
        "dockside extortionist",
    }
)


def commander_slug(name: str) -> str:
    """Convert a commander card name into an EDHREC URL slug."""
    front = str(name or "").split("//", 1)[0].strip()
    if front.lower().startswith("a-"):
        front = front[2:].strip()
    norm = "".join(
        ch for ch in unicodedata.normalize("NFKD", front.casefold()) if not unicodedata.combining(ch)
    )
    norm = norm.replace("'", "").replace("’", "").replace(",", "")
    slug = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")
    return slug


class EDHRECClient:
    """Cached client for EDHREC's public commander popularity & synergy JSON."""

    def __init__(self, cache_dir: Path | None = None, ttl_seconds: int = CACHE_TTL_SECONDS) -> None:
        self._cache = FileCache(cache_dir or CACHE_DIR, ttl_seconds=ttl_seconds)

    def _get_json(self, cache_key: str, url: str) -> dict[str, Any] | None:
        cached = self._cache.read(cache_key)
        if isinstance(cached, dict):
            return cached
        try:
            resp = requests.get(url, headers=_HEADERS, timeout=REQUEST_TIMEOUT_S)
            if resp.status_code != 200:
                logger.debug("EDHREC %s returned HTTP %s", url, resp.status_code)
                return None
            data = resp.json()
            if isinstance(data, dict):
                self._cache.write(cache_key, data)
                return data
        except Exception as exc:
            logger.debug("EDHREC fetch failed for %s: %s", url, exc)
        return None

    def get_top_commanders(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return EDHREC's most popular commanders of the past 2 years."""
        data = self._get_json("top_commanders_year", f"{EDHREC_JSON_BASE}/commanders/year.json")
        if not data:
            return []
        cardlists = (data.get("container") or {}).get("json_dict", {}).get("cardlists") or []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for cl in cardlists:
            for view in cl.get("cardviews") or []:
                name = str(view.get("name") or "").strip()
                slug = str(view.get("sanitized") or commander_slug(name)).strip()
                if not name or not slug or slug in seen:
                    continue
                seen.add(slug)
                out.append(
                    {
                        "name": name,
                        "slug": slug,
                        "num_decks": int(view.get("num_decks") or 0),
                        "url": f"{EDHREC_WEB_BASE}/commanders/{slug}",
                    }
                )
                if len(out) >= limit:
                    return out
        return out

    def get_commander_page(self, slug: str) -> dict[str, Any] | None:
        """Fetch and return the full synergy JSON for one commander slug."""
        clean = str(slug or "").strip().strip("/")
        if not clean:
            return None
        return self._get_json(f"cmd_{clean}", f"{EDHREC_JSON_BASE}/commanders/{clean}.json")


def _extract_edhrec_pool(
    page: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract commander metadata, nonland synergy cards, and nonbasic land synergy cards."""
    json_dict = (page.get("container") or {}).get("json_dict") or {}
    cmd_card = json_dict.get("card") or {}
    cardlists = json_dict.get("cardlists") or []

    spells_by_key: dict[str, dict[str, Any]] = {}
    lands_by_key: dict[str, dict[str, Any]] = {}

    for cl in cardlists:
        header = str(cl.get("header") or "").strip()
        header_low = header.lower()
        is_land_section = header_low in _LAND_HEADERS
        is_highlight = header_low in {"top cards", "high lift cards", "high synergy cards"}
        for view in cl.get("cardviews") or []:
            name = str(view.get("name") or "").strip()
            if not name:
                continue
            norm = normalize_card_name(name)
            if norm in BASIC_LAND_NAMES:
                continue
            synergy = float(view.get("synergy") or 0.0)
            num_decks = int(view.get("num_decks") or 0)
            potential = int(view.get("potential_decks") or 0)
            inclusion = (num_decks / potential) if potential > 0 else float(view.get("inclusion") or 0.0)
            # Highlight cards ("Top Cards" / "High Synergy Cards") get a small tie-break boost.
            score = synergy * 2.0 + inclusion + (0.25 if is_highlight else 0.0)
            entry = {
                "name": name,
                "norm": norm,
                "header": header,
                "synergy": synergy,
                "inclusion": inclusion,
                "score": score,
            }
            bucket = lands_by_key if is_land_section else spells_by_key
            prev = bucket.get(norm)
            if prev is None or score > prev["score"]:
                bucket[norm] = entry

    # If a land also appeared in Top Cards / High Synergy Cards, keep it strictly in lands.
    for land_norm in list(lands_by_key):
        if land_norm in spells_by_key:
            if spells_by_key[land_norm]["score"] > lands_by_key[land_norm]["score"]:
                lands_by_key[land_norm]["score"] = spells_by_key[land_norm]["score"]
            del spells_by_key[land_norm]

    return cmd_card, list(spells_by_key.values()), list(lands_by_key.values())


def _canonical_arena_card(name: str, database: Any) -> tuple[str, str] | None:
    """Return (canonical_name, rarity) if the card exists on Arena, else None."""
    if database is None:
        return None
    card = database.get_card_by_name(name)
    if card is None and "//" in name:
        card = database.get_card_by_name(name.split("//", 1)[0].strip())
    if card is None or not int(getattr(card, "arena_id", 0) or 0):
        return None
    rarity = str(getattr(card, "rarity", "") or "").lower()
    if rarity not in _RARITY_ORDER:
        return None
    return (str(getattr(card, "name", name) or name), rarity)


def _fill_basic_lands(color_identity: list[str], count: int) -> list[str]:
    """Distribute ``count`` basic lands evenly across the commander's color identity."""
    if count <= 0:
        return []
    basics = [_COLOR_TO_BASIC[c.upper()] for c in color_identity if str(c).upper() in _COLOR_TO_BASIC]
    if not basics:
        basics = ["Wastes"]
    per, rem = divmod(count, len(basics))
    lines: list[str] = []
    for idx, land_name in enumerate(basics):
        qty = per + (1 if idx < rem else 0)
        if qty > 0:
            lines.append(f"{qty} {land_name}")
    return lines


def assemble_brawl_deck_from_edhrec(
    page: dict[str, Any],
    *,
    owned_counts: Counter[str],
    wildcards: dict[str, int],
    database: Any,
    prefer_owned: bool = True,
    respect_budget: bool = True,
) -> dict[str, Any] | None:
    """Build a complete, Competitive-Brawl-legal 100-card deck from an EDHREC commander page.

    Prioritizes cards the player already owns, then fills remaining slots with the
    highest-synergy Arena-legal EDHREC cards within the player's wildcard balance.
    Returns a deck dict ready for ``arena_export`` / ``compare_collection``, or None
    if the commander is banned/not on Arena or lacks enough Arena-legal synergy cards.
    """
    cmd_card, raw_spells, raw_lands = _extract_edhrec_pool(page)
    cmd_raw_name = str(cmd_card.get("name") or "").strip()
    if not cmd_raw_name:
        return None
    cmd_norm = normalize_card_name(cmd_raw_name)
    if cmd_norm in COMPETITIVE_BRAWL_BANNED_AS_COMMANDER or cmd_norm in COMPETITIVE_BRAWL_BANNED_CARDS:
        return None

    cmd_resolved = _canonical_arena_card(cmd_raw_name, database)
    if cmd_resolved is None:
        return None
    cmd_name, cmd_rarity = cmd_resolved

    remaining_wc = {r: max(0, int((wildcards or {}).get(r) or 0)) for r in _RARITY_ORDER}
    cmd_owned = owned_counts.get(cmd_name, 0) > 0
    if not cmd_owned:
        if respect_budget and remaining_wc.get(cmd_rarity, 0) <= 0:
            return None
        if remaining_wc.get(cmd_rarity, 0) > 0:
            remaining_wc[cmd_rarity] -= 1

    ci = [str(c).upper() for c in (cmd_card.get("color_identity") or []) if str(c).upper() in _COLOR_TO_BASIC]

    # Target land count from EDHREC average (clamped to healthy 100-card Brawl range: 36-40).
    raw_land_target = int(page.get("land") or 37)
    target_lands = max(36, min(40, raw_land_target))
    target_spells = 99 - target_lands
    raw_nonbasic = int(page.get("nonbasic") or 18)
    target_nonbasics = max(8, min(target_lands - 10, raw_nonbasic))

    def _prepare_pool(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen_names: set[str] = {cmd_name}
        for item in items:
            if (
                item["norm"] in COMPETITIVE_BRAWL_BANNED_CARDS
                or item["norm"] in _ARENA_NOT_BRAWL_LEGAL
                or item["norm"] == cmd_norm
            ):
                continue
            resolved = _canonical_arena_card(item["name"], database)
            if resolved is None:
                continue
            canon_name, rarity = resolved
            if canon_name in seen_names or normalize_card_name(canon_name) in BASIC_LAND_NAMES:
                continue
            seen_names.add(canon_name)
            is_owned = owned_counts.get(canon_name, 0) > 0
            out.append(
                {
                    **item,
                    "canon_name": canon_name,
                    "rarity": rarity,
                    "owned": is_owned,
                }
            )
        # Sort: owned cards first (if prefer_owned), then synergy/inclusion, then cheaper rarity.
        out.sort(
            key=lambda x: (
                0 if (prefer_owned and x["owned"]) else 1,
                -x["score"],
                _RARITY_ORDER.index(x["rarity"]),
                x["canon_name"],
            )
        )
        return out

    spell_pool = _prepare_pool(raw_spells)
    land_pool = _prepare_pool(raw_lands)

    # Pick spells first (synergy core matters more than nonbasic lands if wildcards are tight!)
    chosen_spells: list[str] = []
    chosen_set: set[str] = {cmd_name}
    owned_picked = 1 if cmd_owned else 0

    for item in spell_pool:
        if len(chosen_spells) >= target_spells:
            break
        cname = item["canon_name"]
        if cname in chosen_set:
            continue
        if item["owned"]:
            chosen_spells.append(cname)
            chosen_set.add(cname)
            owned_picked += 1
        elif not respect_budget or remaining_wc.get(item["rarity"], 0) > 0:
            if remaining_wc.get(item["rarity"], 0) > 0:
                remaining_wc[item["rarity"]] -= 1
            chosen_spells.append(cname)
            chosen_set.add(cname)

    # Need a real synergistic spell base (at least 45 Arena-legal spells) to emit a quality list.
    if len(chosen_spells) < 45:
        return None

    # If budget left us slightly under target_spells (e.g. 52 spells instead of 62), adjust land count
    # slightly (up to 42 lands) or top up with cheapest remaining spells only if budget wasn't respected.
    if len(chosen_spells) < target_spells:
        shortfall = target_spells - len(chosen_spells)
        if shortfall > 4:
            # Too few affordable synergy spells for a real 100-card deck under this budget.
            return None
        target_lands += shortfall
        target_spells = len(chosen_spells)

    # Pick nonbasic lands (owned first, then affordable within remaining wildcards).
    chosen_nonbasics: list[str] = []
    for item in land_pool:
        if len(chosen_nonbasics) >= target_nonbasics:
            break
        cname = item["canon_name"]
        if cname in chosen_set:
            continue
        if item["owned"]:
            chosen_nonbasics.append(cname)
            chosen_set.add(cname)
            owned_picked += 1
        elif not respect_budget or remaining_wc.get(item["rarity"], 0) > 0:
            if remaining_wc.get(item["rarity"], 0) > 0:
                remaining_wc[item["rarity"]] -= 1
            chosen_nonbasics.append(cname)
            chosen_set.add(cname)

    basics_needed = 99 - len(chosen_spells) - len(chosen_nonbasics)
    if basics_needed < 0:
        chosen_nonbasics = chosen_nonbasics[: 99 - len(chosen_spells)]
        basics_needed = 0
    basic_lines = _fill_basic_lands(ci, basics_needed)
    mainboard = (
        [f"1 {name}" for name in chosen_spells] + [f"1 {name}" for name in chosen_nonbasics] + basic_lines
    )

    slug = str(cmd_card.get("slug") or cmd_card.get("sanitized") or commander_slug(cmd_name))
    return {
        "name": f"{cmd_name} (EDHREC Brawl)",
        "commander": [f"1 {cmd_name}"],
        "mainboard": mainboard,
        "sideboard": [],
        "companion": [],
        "url": f"{EDHREC_WEB_BASE}/commanders/{slug}",
        "colors": "".join(ci),
        "meta_share": f"{int(cmd_card.get('num_decks') or 0):,} decks" if cmd_card.get("num_decks") else "",
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "owned_synergy_cards": owned_picked,
        "edhrec_num_decks": int(cmd_card.get("num_decks") or 0),
    }


def load_edhrec_brawl_candidates(
    collection: dict,
    wildcards: dict,
    database: Any,
    *,
    index: tuple[Counter[str], dict[str, Any]] | None = None,
    client: EDHRECClient | None = None,
    max_decks: int = 12,
    max_probe: int = 20,
) -> list[dict[str, Any]]:
    """Build Competitive-Brawl-legal decks tailored to the player's owned cards via EDHREC."""
    from arenamcp.deck_candidates import arena_export, collection_index, compare_collection

    cli = client or EDHRECClient()
    top = cli.get_top_commanders(limit=100)
    if not top:
        return []

    idx = index if index is not None else collection_index(collection, database)
    owned_counts = idx[0]

    # Filter to Arena-available, Competitive-Brawl-legal commanders; prioritize commanders owned!
    eligible: list[tuple[int, int, dict[str, Any]]] = []
    for rank, entry in enumerate(top, 1):
        norm = normalize_card_name(entry["name"])
        if norm in COMPETITIVE_BRAWL_BANNED_AS_COMMANDER or norm in COMPETITIVE_BRAWL_BANNED_CARDS:
            continue
        resolved = _canonical_arena_card(entry["name"], database)
        if resolved is None:
            continue
        canon_name, _rarity = resolved
        is_owned = owned_counts.get(canon_name, 0) > 0
        eligible.append((0 if is_owned else 1, rank, {**entry, "canon_name": canon_name}))

    eligible.sort(key=lambda item: (item[0], item[1]))
    to_fetch = eligible[:max_probe]
    if not to_fetch:
        return []

    has_collection = bool(collection)
    pages: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    with ThreadPoolExecutor(max_workers=min(6, len(to_fetch))) as pool:
        futures = {
            pool.submit(cli.get_commander_page, entry["slug"]): (rank, entry)
            for _owned_flag, rank, entry in to_fetch
        }
        for fut in as_completed(futures):
            rank, entry = futures[fut]
            try:
                page = fut.result()
            except Exception:
                page = None
            if page:
                pages.append((rank, entry, page))

    pages.sort(key=lambda row: row[0])
    results: list[dict[str, Any]] = []
    for rank, _entry, page in pages:
        # First try building strictly within the player's wildcard balance (owned cards first!).
        deck = assemble_brawl_deck_from_edhrec(
            page,
            owned_counts=owned_counts,
            wildcards=wildcards,
            database=database,
            prefer_owned=True,
            respect_budget=has_collection,
        )
        # If budget was too tight (e.g. 0 wildcards and small collection), fall back to best-effort
        # owned-prioritized build so the user still sees near-affordable options under "All candidates".
        if deck is None and has_collection:
            deck = assemble_brawl_deck_from_edhrec(
                page,
                owned_counts=owned_counts,
                wildcards=wildcards,
                database=database,
                prefer_owned=True,
                respect_budget=False,
            )
        if deck is None:
            continue
        try:
            exported = arena_export(deck, format_name="brawl", database=database)
        except (ValueError, KeyError) as exc:
            logger.debug("Skipping EDHREC Brawl build %r: %s", deck.get("name"), exc)
            continue
        cost = compare_collection(deck, collection, wildcards, database, index=idx)
        results.append(
            {
                **deck,
                "source_rank": rank,
                "format": "Brawl",
                "source": "EDHREC synergy (built from your collection)",
                "source_site": "EDHREC",
                "export": exported,
                "cost": cost,
            }
        )
        if len(results) >= max_decks:
            break
    return results


__all__ = [
    "EDHRECClient",
    "assemble_brawl_deck_from_edhrec",
    "commander_slug",
    "load_edhrec_brawl_candidates",
]
