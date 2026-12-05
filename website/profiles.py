"""Auth-enabled mtgacoach.com profiles, server-side deck sync, wildcard planner, and leaderboard."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote, unquote, urlparse

import deck_rules
import httpx
import match_bundles
import state
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from state import _extract_license_key, _get_db, get_discord_invite_url

logger = logging.getLogger("website.profiles")

router = APIRouter()

RARITIES = ("common", "uncommon", "rare", "mythic")
BASIC_LANDS = frozenset({"Plains", "Island", "Swamp", "Mountain", "Forest"})
FORMAT_BUCKETS = ("standard", "brawl", "historic", "alchemy", "limited", "other")
ALLOWED_DECK_FORMATS = frozenset(
    {
        "standard",
        "brawl",
        "competitive_brawl",
        "standardbrawl",
        "historic",
        "alchemy",
        "explorer",
        "timeless",
        "limited",
    }
)
MIN_WINRATE_GAMES = 20
MIN_DECK_WINRATE_GAMES = 10
LOGIN_TOKEN_TTL_S = 300
SESSION_TTL_S = 14 * 86400
MAX_MATCHES_PER_SYNC = 500
MAX_COLLECTION_CARDS = 30000
MAX_CATALOG_ENTRIES = 5000
MAX_DECKS_PER_SYNC = 300
MAX_SYNC_BODY_BYTES = 8 * 1024 * 1024
VALID_REPLAY_MODES = ("off", "autopilot", "all")


def normalize_replay_mode(value: Any, *, is_patron: bool = True) -> str:
    """Normalize account-wide replay opt-in mode; non-subscribers stay 'off'."""
    if not is_patron:
        return "off"
    mode = str(value or "off").strip().lower()
    return mode if mode in VALID_REPLAY_MODES else "off"


_DISPLAY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{1,31}$")
_DISCORD_HANDLE_RE = re.compile(r"^[A-Za-z0-9._#@-]{0,40}$")
_DECK_LINE_RE = re.compile(r"^\s*(\d+)\s+(.+?)\s*$")
_SET_SUFFIX_RE = re.compile(r"\s+\([A-Za-z0-9]{2,8}\)\s+[A-Za-z0-9-]+\s*$")

_RANK_ORDER = {
    "bronze": 100.0,
    "silver": 200.0,
    "gold": 300.0,
    "platinum": 400.0,
    "diamond": 500.0,
    "mythic": 1000.0,
}

_SECTION_HEADERS = {
    "deck": "main",
    "main": "main",
    "sideboard": "sideboard",
    "commander": "commander",
    "companion": "companion",
}

PATRON_DISCORD_ROOMS = (
    {"channel": "#patron-lounge", "topic": "Direct chat with the dev team and active patrons"},
    {"channel": "#winning-decks-and-meta", "topic": "High-winrate lists, sideboard notes, and meta calls"},
    {"channel": "#autopilot-tuning", "topic": "Share deck playbooks, guard configs, and match logs"},
    {"channel": "#feature-requests", "topic": "Vote on upcoming Coach 4.0 and bridge features"},
)


# ---------------------------------------------------------------------------
# Database schema
# ---------------------------------------------------------------------------


def init_db() -> None:
    """Create profile, match, deck, catalog, and auth session tables."""
    with _get_db().get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS player_profiles (
                owner TEXT PRIMARY KEY,
                display_name TEXT NOT NULL DEFAULT '',
                leaderboard_opt_in INTEGER NOT NULL DEFAULT 1,
                is_patron INTEGER NOT NULL DEFAULT 0,
                constructed_rank_class TEXT NOT NULL DEFAULT '',
                constructed_rank_tier INTEGER NOT NULL DEFAULT 0,
                constructed_rank_step INTEGER NOT NULL DEFAULT 0,
                constructed_mythic_pct REAL,
                constructed_mythic_place INTEGER,
                constructed_rank_score REAL NOT NULL DEFAULT 0,
                limited_rank_class TEXT NOT NULL DEFAULT '',
                limited_rank_tier INTEGER NOT NULL DEFAULT 0,
                limited_rank_step INTEGER NOT NULL DEFAULT 0,
                limited_mythic_pct REAL,
                limited_mythic_place INTEGER,
                limited_rank_score REAL NOT NULL DEFAULT 0,
                wildcards_json TEXT NOT NULL DEFAULT '{}',
                gold INTEGER NOT NULL DEFAULT 0,
                gems INTEGER NOT NULL DEFAULT 0,
                collection_json TEXT NOT NULL DEFAULT '{}',
                collection_card_count INTEGER NOT NULL DEFAULT 0,
                collection_updated_at REAL,
                discord_handle TEXT NOT NULL DEFAULT '',
                discord_user_id TEXT NOT NULL DEFAULT '',
                replay_mode TEXT NOT NULL DEFAULT 'off',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_profiles_display_name
                ON player_profiles(lower(display_name))
                WHERE display_name != '';

            CREATE TABLE IF NOT EXISTS player_matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner TEXT NOT NULL,
                match_id TEXT NOT NULL,
                played_at REAL NOT NULL,
                result TEXT NOT NULL,
                format_name TEXT NOT NULL DEFAULT '',
                format_bucket TEXT NOT NULL DEFAULT 'other',
                deck_identity TEXT NOT NULL DEFAULT '',
                deck_name TEXT NOT NULL DEFAULT '',
                deck_colors TEXT NOT NULL DEFAULT '',
                opponent_colors TEXT NOT NULL DEFAULT '',
                turns INTEGER NOT NULL DEFAULT 0,
                autopilot INTEGER,
                rank_class TEXT NOT NULL DEFAULT '',
                rank_tier INTEGER NOT NULL DEFAULT 0,
                rank_step INTEGER NOT NULL DEFAULT 0,
                mythic_pct REAL,
                mythic_place INTEGER,
                rank_score REAL NOT NULL DEFAULT 0,
                UNIQUE(owner, match_id)
            );
            CREATE INDEX IF NOT EXISTS idx_player_matches_owner_ts
                ON player_matches(owner, played_at DESC);
            CREATE INDEX IF NOT EXISTS idx_player_matches_bucket_ts
                ON player_matches(format_bucket, played_at DESC);
            CREATE INDEX IF NOT EXISTS idx_player_matches_deck_identity
                ON player_matches(owner, deck_identity);

            CREATE TABLE IF NOT EXISTS synced_decks (
                id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                slug TEXT UNIQUE NOT NULL,
                arena_deck_id TEXT NOT NULL DEFAULT '',
                deck_identity TEXT NOT NULL DEFAULT '',
                list_hash TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL,
                format TEXT NOT NULL DEFAULT 'standard',
                archetype TEXT NOT NULL DEFAULT '',
                colors TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                main_json TEXT NOT NULL,
                sideboard_json TEXT NOT NULL DEFAULT '[]',
                commander_json TEXT NOT NULL DEFAULT '[]',
                companion_json TEXT NOT NULL DEFAULT '[]',
                is_public INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'arena',
                parent_deck_id TEXT,
                wins INTEGER NOT NULL DEFAULT 0,
                losses INTEGER NOT NULL DEFAULT 0,
                autopilot_wins INTEGER NOT NULL DEFAULT 0,
                autopilot_losses INTEGER NOT NULL DEFAULT 0,
                sync_to_arena_status TEXT NOT NULL DEFAULT '',
                sync_to_arena_error TEXT NOT NULL DEFAULT '',
                sync_requested_at REAL,
                in_arena INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_synced_decks_owner
                ON synced_decks(owner, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_synced_decks_public
                ON synced_decks(is_public, format, wins DESC);
            CREATE INDEX IF NOT EXISTS idx_synced_decks_pending
                ON synced_decks(owner, sync_to_arena_status);

            CREATE TABLE IF NOT EXISTS canonical_decks (
                list_hash TEXT PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                creator_owner TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS card_catalog_cache (
                name_key TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                rarity TEXT NOT NULL DEFAULT '',
                grp_id INTEGER NOT NULL DEFAULT 0,
                colors TEXT NOT NULL DEFAULT '',
                color_identity TEXT NOT NULL DEFAULT '',
                mana_cost TEXT NOT NULL DEFAULT '',
                type_line TEXT NOT NULL DEFAULT '',
                legalities_json TEXT NOT NULL DEFAULT '{}',
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_card_catalog_name
                ON card_catalog_cache(name);

            CREATE TABLE IF NOT EXISTS card_prints_cache (
                grp_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                rarity TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS web_login_tokens (
                token_hash TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                auth_source TEXT NOT NULL,
                expires_at REAL NOT NULL,
                used_at REAL
            );

            CREATE TABLE IF NOT EXISTS web_sessions (
                session_hash TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                active_owner TEXT NOT NULL DEFAULT '',
                auth_source TEXT NOT NULL,
                csrf_token TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_web_sessions_expires
                ON web_sessions(expires_at);

            CREATE TABLE IF NOT EXISTS linked_accounts (
                group_owner TEXT NOT NULL,
                target_owner TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                arena_account_id TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                PRIMARY KEY (group_owner, target_owner)
            );
            CREATE INDEX IF NOT EXISTS idx_linked_accounts_target
                ON linked_accounts(target_owner);
            CREATE INDEX IF NOT EXISTS idx_linked_accounts_arena
                ON linked_accounts(group_owner, arena_account_id)
                WHERE arena_account_id != '';

            CREATE TABLE IF NOT EXISTS deck_revisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner TEXT NOT NULL,
                deck_id TEXT NOT NULL,
                old_identity TEXT NOT NULL DEFAULT '',
                new_identity TEXT NOT NULL DEFAULT '',
                changes_summary TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_deck_revisions_owner_deck
                ON deck_revisions(owner, deck_id, created_at DESC);
            """
        )
        prof_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(player_profiles)").fetchall()}
        if "replay_mode" not in prof_cols:
            conn.execute("ALTER TABLE player_profiles ADD COLUMN replay_mode TEXT NOT NULL DEFAULT 'off'")
        if "arena_account_id" not in prof_cols:
            conn.execute("ALTER TABLE player_profiles ADD COLUMN arena_account_id TEXT NOT NULL DEFAULT ''")
        if "discord_user_id" not in prof_cols:
            conn.execute("ALTER TABLE player_profiles ADD COLUMN discord_user_id TEXT NOT NULL DEFAULT ''")
        sess_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(web_sessions)").fetchall()}
        if "active_owner" not in sess_cols:
            conn.execute("ALTER TABLE web_sessions ADD COLUMN active_owner TEXT NOT NULL DEFAULT ''")
        match_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(player_matches)").fetchall()}
        for col_name, col_def in (
            ("rank_step", "INTEGER NOT NULL DEFAULT 0"),
            ("mythic_pct", "REAL"),
            ("mythic_place", "INTEGER"),
            ("rank_score", "REAL NOT NULL DEFAULT 0"),
        ):
            if col_name not in match_cols:
                conn.execute(f"ALTER TABLE player_matches ADD COLUMN {col_name} {col_def}")
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(synced_decks)").fetchall()}
        if "list_hash" not in cols:
            conn.execute("ALTER TABLE synced_decks ADD COLUMN list_hash TEXT NOT NULL DEFAULT ''")
        if "in_arena" not in cols:
            conn.execute("ALTER TABLE synced_decks ADD COLUMN in_arena INTEGER NOT NULL DEFAULT 1")
        dup_groups = conn.execute(
            """
            SELECT owner, arena_deck_id
            FROM synced_decks
            WHERE arena_deck_id != ''
            GROUP BY owner, arena_deck_id
            HAVING COUNT(*) > 1
            """
        ).fetchall()
        for dg in dup_groups:
            group_rows = conn.execute(
                """
                SELECT id FROM synced_decks
                WHERE owner = ? AND arena_deck_id = ?
                ORDER BY (wins + losses) DESC, updated_at DESC, id ASC
                """,
                (dg["owner"], dg["arena_deck_id"]),
            ).fetchall()
            if len(group_rows) < 2:
                continue
            survivor_id = str(group_rows[0]["id"])
            dup_ids = [str(r["id"]) for r in group_rows[1:]]
            d_ph = ",".join("?" for _ in dup_ids)
            conn.execute(
                f"UPDATE deck_revisions SET deck_id = ? WHERE owner = ? AND deck_id IN ({d_ph})",
                (survivor_id, dg["owner"], *dup_ids),
            )
            conn.execute(
                f"UPDATE synced_decks SET parent_deck_id = ? WHERE parent_deck_id IN ({d_ph})",
                (survivor_id, *dup_ids),
            )
            conn.execute(f"DELETE FROM synced_decks WHERE id IN ({d_ph})", tuple(dup_ids))
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_synced_decks_owner_arena_id
                ON synced_decks(owner, arena_deck_id)
                WHERE arena_deck_id != ''
            """
        )
        cat_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(card_catalog_cache)").fetchall()}
        if "color_identity" not in cat_cols:
            conn.execute("ALTER TABLE card_catalog_cache ADD COLUMN color_identity TEXT NOT NULL DEFAULT ''")
        if "legalities_json" not in cat_cols:
            conn.execute("ALTER TABLE card_catalog_cache ADD COLUMN legalities_json TEXT NOT NULL DEFAULT '{}'")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_synced_decks_list_hash ON synced_decks(list_hash)")
        for r in conn.execute(
            "SELECT id, main_json, sideboard_json, commander_json, companion_json FROM synced_decks WHERE list_hash = ''"
        ).fetchall():
            try:
                piles = {
                    "main": json.loads(r["main_json"] or "[]"),
                    "sideboard": json.loads(r["sideboard_json"] or "[]"),
                    "commander": json.loads(r["commander_json"] or "[]"),
                    "companion": json.loads(r["companion_json"] or "[]"),
                }
            except (json.JSONDecodeError, TypeError):
                continue
            lh = _deck_identity_from_piles(piles)
            if lh:
                conn.execute("UPDATE synced_decks SET list_hash = ? WHERE id = ?", (lh, r["id"]))
        for r in conn.execute(
            """
            SELECT owner, list_hash, name, created_at, updated_at
            FROM synced_decks
            WHERE list_hash != ''
              AND owner NOT LIKE 'source:%'
              AND NOT EXISTS (
                  SELECT 1 FROM canonical_decks c WHERE c.list_hash = synced_decks.list_hash
              )
            ORDER BY created_at ASC, id ASC
            """
        ).fetchall():
            conn.execute(
                """
                INSERT OR IGNORE INTO canonical_decks (list_hash, canonical_name, creator_owner, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (r["list_hash"], r["name"], r["owner"], r["created_at"], r["updated_at"]),
            )


# ---------------------------------------------------------------------------
# Pure domain helpers (ranks, formats, deck parsing, craftability)
# ---------------------------------------------------------------------------


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _name_key(name: str) -> str:
    return " ".join(str(name or "").strip().casefold().split())


def anonymous_handle(owner: str) -> str:
    """Deterministic privacy-preserving handle shown when no custom name is set."""
    tag = "".join(ch for ch in str(owner or "") if ch.isalnum())[:4].upper() or "0000"
    return f"Player #{tag}"


def canonical_format_bucket(format_name: str) -> str:
    """Bucket an Arena format/queue string into a canonical leaderboard format."""
    folded = " ".join(str(format_name or "").replace("_", " ").replace("-", " ").lower().split())
    if not folded:
        return "other"
    if "brawl" in folded:
        return "brawl"
    if "alchemy" in folded:
        return "alchemy"
    if "historic" in folded or "timeless" in folded or "explorer" in folded:
        return "historic"
    if any(tok in folded for tok in ("draft", "sealed", "limited", "jumpin", "jump in")):
        return "limited"
    if folded in {"ladder", "tradladder", "play", "standard", "traditional standard"} or "standard" in folded:
        return "standard"
    return "other"


def normalize_deck_format(fmt: str) -> str:
    folded = " ".join(str(fmt or "").replace("_", " ").replace("-", " ").lower().split())
    if "brawl" in folded:
        if "standard" in folded:
            return "standardbrawl"
        if "competitive" in folded or "ranked" in folded or "ladder" in folded:
            return "competitive_brawl"
        return "brawl"
    if "alchemy" in folded:
        return "alchemy"
    if "timeless" in folded:
        return "timeless"
    if "explorer" in folded or "pioneer" in folded:
        return "explorer"
    if "historic" in folded:
        return "historic"
    if "draft" in folded or "sealed" in folded or "limited" in folded:
        return "limited"
    if "standard" in folded or folded in {"", "ladder", "play", "tradladder"}:
        return "standard"
    return folded if folded in ALLOWED_DECK_FORMATS else "standard"


def _is_ranked_match(format_name: Any, format_bucket: str) -> bool:
    """True for MTGA ranked Constructed Ladder or Limited Draft/Sealed events."""
    fb = str(format_bucket or "other").strip().lower()
    if fb == "limited":
        return True
    if fb == "brawl":
        return False
    fl = str(format_name or "").strip().lower()
    return ("ladder" in fl) or ("ranked" in fl)


def compute_rank_score(
    rank_class: str,
    tier: int = 0,
    step: int = 0,
    mythic_pct: Optional[float] = None,
    mythic_place: Optional[int] = None,
) -> float:
    """Numeric rank score for ordering players (Mythic #1 highest, Bronze 4 lowest)."""
    cls = str(rank_class or "").strip().lower()
    if not cls:
        return 0.0
    if cls == "mythic":
        if mythic_place is not None and int(mythic_place) > 0:
            # #1 -> ~1999, #1000 -> ~1000.1
            return 1000.0 + max(0.0, 1000.0 - float(int(mythic_place)) * 0.5)
        if mythic_pct is not None and math.isfinite(float(mythic_pct)):
            return 1000.0 + max(0.0, min(100.0, float(mythic_pct)))
        return 1000.0
    base = _RANK_ORDER.get(cls, 0.0)
    if base <= 0.0:
        return 0.0
    tier_num = max(1, min(4, int(tier or 4)))
    step_num = max(0, min(10, int(step or 0)))
    # Tier 1 > Tier 4
    return base + (5 - tier_num) * 10.0 + step_num


def format_rank_label(
    rank_class: str,
    tier: int = 0,
    step: int = 0,
    mythic_pct: Optional[float] = None,
    mythic_place: Optional[int] = None,
) -> str:
    cls = str(rank_class or "").strip()
    if not cls:
        return "Unranked"
    if cls.lower() == "mythic":
        if mythic_place is not None and int(mythic_place) > 0:
            return f"Mythic #{int(mythic_place)}"
        if mythic_pct is not None and math.isfinite(float(mythic_pct)):
            return f"Mythic {float(mythic_pct):.1f}%"
        return "Mythic"
    return f"{cls} {int(tier)}" if int(tier or 0) > 0 else cls


def _parse_iso_ts(value: Any) -> float:
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return time.time()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return time.time()


def _sanitize_card_entries(raw: Any, *, max_cards: int = 250) -> list[dict[str, Any]]:
    """Normalize a list of deck card entries into [{name, count, grp_id, rarity}]."""
    merged: dict[str, dict[str, Any]] = {}
    total = 0
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())[:120]
        if not name:
            continue
        try:
            count = int(item.get("count") or 0)
        except (TypeError, ValueError):
            continue
        if count <= 0 or count > 250:
            continue
        total += count
        if total > max_cards:
            raise ValueError(f"Deck pile exceeds {max_cards} cards")
        rarity = str(item.get("rarity") or "").strip().lower()
        if rarity not in RARITIES:
            rarity = ""
        try:
            grp_id = int(item.get("grp_id") or 0)
        except (TypeError, ValueError):
            grp_id = 0
        key = _name_key(name)
        slot = merged.get(key)
        if slot is None:
            merged[key] = {
                "name": name,
                "count": count,
                "grp_id": grp_id if grp_id > 0 else None,
                "rarity": rarity,
            }
        else:
            slot["count"] += count
            if grp_id > 0 and not slot.get("grp_id"):
                slot["grp_id"] = grp_id
            if rarity and not slot.get("rarity"):
                slot["rarity"] = rarity
    return list(merged.values())


def parse_arena_deck_text(text: str) -> dict[str, list[dict[str, Any]]]:
    """Parse an Arena clipboard deck export into structured card piles."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Deck export text is empty")
    if len(text) > 64 * 1024:
        raise ValueError("Deck export text is too large")
    piles: dict[str, list[dict[str, Any]]] = {
        "main": [],
        "sideboard": [],
        "commander": [],
        "companion": [],
    }
    current = "main"
    total_cards = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        header = _SECTION_HEADERS.get(line.casefold())
        if header is not None:
            current = header
            continue
        if line.casefold() in {"about", "name"}:
            continue
        if line.casefold().startswith("name "):
            continue
        match = _DECK_LINE_RE.fullmatch(line)
        if not match:
            raise ValueError(f"Unrecognized deck line: {line[:80]}")
        count = int(match.group(1))
        name = _SET_SUFFIX_RE.sub("", match.group(2)).strip()
        if count <= 0 or count > 250 or not name:
            raise ValueError(f"Invalid card entry: {line[:80]}")
        total_cards += count
        if total_cards > 300:
            raise ValueError("Deck exceeds 300 total cards")
        piles[current].append({"name": name, "count": count, "grp_id": None, "rarity": ""})
    if not piles["main"]:
        raise ValueError("Main deck cannot be empty")
    return {pile: _sanitize_card_entries(entries, max_cards=250) for pile, entries in piles.items()}


def format_arena_export(deck: dict[str, Any]) -> str:
    """Format a deck dict into Arena's clipboard import format (including About/Name)."""
    sections = (
        ("Commander", deck.get("commander") or []),
        ("Companion", deck.get("companion") or []),
        ("Deck", deck.get("main") or []),
        ("Sideboard", deck.get("sideboard") or []),
    )
    blocks: list[str] = []
    deck_name = " ".join(str(deck.get("name") or "").split())[:80]
    if deck_name:
        blocks.append(f"About\nName {deck_name}")
    for label, cards in sections:
        lines = [
            f"{int(c['count'])} {c['name']}"
            for c in cards
            if isinstance(c, dict) and int(c.get("count") or 0) > 0 and c.get("name")
        ]
        if lines:
            blocks.append(label + "\n" + "\n".join(lines))
    return "\n\n".join(blocks)


def _deck_identity_from_piles(piles: dict[str, list[dict[str, Any]]]) -> str:
    """Deterministic card-name hash when an Arena grp_id identity isn't supplied."""
    parts: list[str] = []
    for pile in ("commander", "main", "sideboard", "companion"):
        for item in sorted(piles.get(pile) or [], key=lambda c: _name_key(c.get("name", ""))):
            parts.append(f"{pile}:{_name_key(item['name'])}:{int(item['count'])}")
    return _sha256_hex("|".join(parts)) if parts else ""


def _enrich_piles_from_catalog(
    conn, piles: dict[str, list[dict[str, Any]]]
) -> dict[str, list[dict[str, Any]]]:
    """Attach known rarities and grp_ids from card_catalog_cache."""
    keys = {_name_key(card["name"]) for cards in piles.values() for card in cards if card.get("name")}
    catalog: dict[str, dict[str, Any]] = {}
    if keys:
        placeholders = ",".join("?" for _ in keys)
        rows = conn.execute(
            f"SELECT name_key, name, rarity, grp_id FROM card_catalog_cache WHERE name_key IN ({placeholders})",
            tuple(keys),
        ).fetchall()
        for row in rows:
            catalog[row["name_key"]] = dict(row)

    out: dict[str, list[dict[str, Any]]] = {}
    for pile, cards in piles.items():
        enriched: list[dict[str, Any]] = []
        for card in cards:
            item = dict(card)
            key = _name_key(item["name"])
            cat = catalog.get(key)
            if item["name"] in BASIC_LANDS:
                item["rarity"] = "common"
            elif cat:
                if not item.get("rarity") and cat.get("rarity") in RARITIES:
                    item["rarity"] = cat["rarity"]
                if not item.get("grp_id") and int(cat.get("grp_id") or 0) > 0:
                    item["grp_id"] = int(cat["grp_id"])
            enriched.append(item)
        out[pile] = enriched
    return out


def _catalog_rarities_for_cards(conn, names: set[str]) -> dict[str, str]:
    keys = {_name_key(n) for n in names if n}
    out: dict[str, str] = {}
    if not keys:
        return out
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        f"SELECT name_key, rarity FROM card_catalog_cache WHERE name_key IN ({placeholders})",
        tuple(keys),
    ).fetchall()
    for row in rows:
        r = str(row["rarity"] or "").lower()
        if r in RARITIES:
            out[row["name_key"]] = r
    return out


def _catalog_by_name(conn) -> dict[str, dict[str, Any]]:
    """Load card metadata from ``card_catalog_cache`` keyed by normalized card name."""
    out: dict[str, dict[str, Any]] = {}
    rows = conn.execute(
        "SELECT name_key, name, rarity, grp_id, colors, color_identity, mana_cost, type_line, legalities_json FROM card_catalog_cache"
    ).fetchall()
    for row in rows:
        disp_name = str(row["name"] or "").strip()
        key = deck_rules.normalize_card_name(disp_name or str(row["name_key"] or ""))
        if not key:
            continue
        ci_raw = str(row["color_identity"] or "").strip().upper()
        try:
            leg_raw = json.loads(row["legalities_json"] or "{}")
            legalities = leg_raw if isinstance(leg_raw, dict) else {}
        except Exception:
            legalities = {}
        entry: dict[str, Any] = {
            "name": disp_name or str(row["name_key"] or ""),
            "rarity": str(row["rarity"] or "").strip().lower(),
            "grp_id": int(row["grp_id"] or 0),
            "colors": str(row["colors"] or "").strip().upper(),
            "mana_cost": str(row["mana_cost"] or "").strip(),
            "type_line": str(row["type_line"] or "").strip(),
            "legalities": legalities,
        }
        if ci_raw:
            entry["color_identity"] = ci_raw
        out[key] = entry
    return out


def _record_deck_revision(
    conn,
    owner: str,
    deck_id: str,
    old_identity: str,
    new_identity: str,
    changes_summary: str = "",
) -> None:
    """Record a deck list revision entry in ``deck_revisions``."""
    if not owner or not deck_id:
        return
    old_id = str(old_identity or "").strip()[:128]
    new_id = str(new_identity or "").strip()[:128]
    summary = " ".join(str(changes_summary or "").split())[:500]
    conn.execute(
        """
        INSERT INTO deck_revisions (owner, deck_id, old_identity, new_identity, changes_summary, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (owner, deck_id, old_id, new_id, summary, time.time()),
    )


def _recent_form_and_lineage(
    conn,
    owner: str,
    deck_id: str,
    current_identity: str,
) -> tuple[list[str], Optional[dict[str, Any]]]:
    """Compute last-5 match form and before/after revision progression for one deck."""
    deck_row = conn.execute(
        "SELECT name, deck_identity FROM synced_decks WHERE id = ? AND owner = ?",
        (deck_id, owner),
    ).fetchone()
    deck_name_lc = str(deck_row["name"] or "").strip().lower() if deck_row is not None else ""
    cur_ident = str(current_identity or (deck_row["deck_identity"] if deck_row else "") or "").strip()

    revs = conn.execute(
        """
        SELECT old_identity, new_identity, changes_summary, created_at
        FROM deck_revisions
        WHERE owner = ? AND deck_id = ?
        ORDER BY created_at DESC, id DESC
        """,
        (owner, deck_id),
    ).fetchall()

    all_idents: set[str] = {cur_ident}
    for rev in revs:
        all_idents.add(str(rev["old_identity"] or "").strip())
        all_idents.add(str(rev["new_identity"] or "").strip())
    all_idents.discard("")

    match_rows = conn.execute(
        """
        SELECT played_at, result, deck_identity, deck_name
        FROM player_matches
        WHERE owner = ? AND lower(result) IN ('win', 'loss')
        ORDER BY played_at DESC, id DESC
        """,
        (owner,),
    ).fetchall()

    deck_matches: list[Any] = []
    for m in match_rows:
        m_ident = str(m["deck_identity"] or "").strip()
        m_name = str(m["deck_name"] or "").strip().lower()
        if (m_ident and m_ident in all_idents) or (not m_ident and deck_name_lc and m_name == deck_name_lc):
            deck_matches.append(m)

    recent_form = ["W" if str(m["result"] or "").lower() == "win" else "L" for m in deck_matches[:5]]

    if not revs:
        return recent_form, None

    latest = revs[0]
    rev_ts = float(latest["created_at"] or 0.0)
    old_id = str(latest["old_identity"] or "").strip()
    new_id = str(latest["new_identity"] or "").strip()
    changes_summary = str(latest["changes_summary"] or "").strip()

    before_matches: list[Any] = []
    after_matches: list[Any] = []
    for m in deck_matches:
        m_ident = str(m["deck_identity"] or "").strip()
        m_ts = float(m["played_at"] or 0.0)
        if new_id and old_id and new_id != old_id:
            if m_ident == new_id or (not m_ident and m_ts >= rev_ts):
                after_matches.append(m)
            else:
                before_matches.append(m)
        elif m_ts >= rev_ts:
            after_matches.append(m)
        else:
            before_matches.append(m)

    def _wl(items: list[Any]) -> dict[str, Any]:
        w = sum(1 for item in items if str(item["result"] or "").lower() == "win")
        l = sum(1 for item in items if str(item["result"] or "").lower() == "loss")
        g = w + l
        return {
            "wins": w,
            "losses": l,
            "games": g,
            "win_rate": round(w / g, 4) if g > 0 else None,
        }

    before_stats = _wl(before_matches)
    after_stats = _wl(after_matches)
    if before_stats["games"] > 0 and after_stats["games"] > 0:
        b_pct = round((before_stats["win_rate"] or 0.0) * 100.0, 1)
        a_pct = round((after_stats["win_rate"] or 0.0) * 100.0, 1)
        summary_text = (
            f"Before edit: {before_stats['wins']}W-{before_stats['losses']}L ({b_pct}%) "
            f"→ After edit: {after_stats['wins']}W-{after_stats['losses']}L ({a_pct}%)"
        )
    elif before_stats["games"] > 0:
        b_pct = round((before_stats["win_rate"] or 0.0) * 100.0, 1)
        summary_text = (
            f"Before edit: {before_stats['wins']}W-{before_stats['losses']}L ({b_pct}%) "
            "· 0 matches since edit"
        )
    elif after_stats["games"] > 0:
        a_pct = round((after_stats["win_rate"] or 0.0) * 100.0, 1)
        summary_text = f"Since edit: {after_stats['wins']}W-{after_stats['losses']}L ({a_pct}%)"
    else:
        summary_text = changes_summary or "Deck revised; no matches recorded yet."

    progression = {
        "has_progression": True,
        "before": before_stats,
        "after": after_stats,
        "summary_text": summary_text,
        "changes_summary": changes_summary,
        "revision_count": len(revs),
    }
    return recent_form, progression


_DECK_AI_RATE_LOCK = threading.Lock()
_DECK_AI_RATE_BUCKETS: dict[str, list[float]] = {}


def _check_deck_ai_rate_limit(owner: str, *, limit: int = 10, window_s: float = 60.0) -> None:
    """Enforce a per-owner sliding-window rate limit for AI deck actions."""
    key = str(owner or "").strip() or "_anon"
    now = time.time()
    cutoff = now - window_s
    with _DECK_AI_RATE_LOCK:
        bucket = [ts for ts in _DECK_AI_RATE_BUCKETS.get(key, []) if ts > cutoff]
        if len(bucket) >= limit:
            _DECK_AI_RATE_BUCKETS[key] = bucket
            raise HTTPException(429, "Rate limit exceeded for AI deck actions. Please wait a minute.")
        bucket.append(now)
        _DECK_AI_RATE_BUCKETS[key] = bucket


async def _call_strategic_llm(system_prompt: str, user_prompt: str) -> Optional[str]:
    """Call strategic LLM (thinking ON, background.deck_study, 1536t budget). Fails open to None."""
    body: dict[str, Any] = {
        "model": "current",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 3500,
        "metadata": {"call_class": "background.deck_study"},
        "extra_body": {
            "chat_template_kwargs": {"enable_thinking": True},
            "thinking_token_budget": 1536,
        },
    }

    litellm_url = os.environ.get("LITELLM_URL", "").strip()
    if litellm_url:
        base = litellm_url.rstrip("/")
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        headers = {"Content-Type": "application/json"}
        litellm_key = os.environ.get("LITELLM_MASTER_KEY", "").strip()
        if litellm_key:
            headers["Authorization"] = f"Bearer {litellm_key}"
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(
                    f"{base}/chat/completions",
                    json=body,
                    headers=headers,
                    timeout=25.0,
                )
            if getattr(resp, "status_code", 0) == 200:
                data = resp.json()
                choices = data.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if isinstance(content, str) and content.strip():
                        return content.strip()
            else:
                logger.warning(
                    "Strategic deck LiteLLM HTTP %s; falling back to router",
                    getattr(resp, "status_code", 0),
                )
        except Exception as exc:
            logger.warning("Strategic deck LiteLLM request failed: %s", exc)

    router_obj = getattr(state, "provider_router", None) or getattr(state, "router", None)
    if router_obj is None:
        return None
    provider = None
    if hasattr(router_obj, "select_provider"):
        provider = router_obj.select_provider("current")
    if provider is None:
        providers_list = getattr(router_obj, "providers", None) or []
        provider = next((p for p in providers_list if getattr(p, "available", True)), None)
    if provider is None:
        return None

    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            if hasattr(provider, "forward_chat"):
                resp = await provider.forward_chat(body, client)
            else:
                base_url = str(getattr(provider, "base_url", "") or "").rstrip("/")
                if not base_url:
                    return None
                api_key = str(getattr(provider, "api_key", "") or "")
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                resp = await client.post(
                    f"{base_url}/chat/completions",
                    json=body,
                    headers=headers,
                    timeout=25.0,
                )
        if getattr(resp, "status_code", 0) != 200:
            return None
        data = resp.json()
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return None
        msg = choices[0].get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str) and content.strip():
            return content.strip()
        return None
    except Exception as exc:
        logger.warning("Strategic deck LLM request failed: %s", exc)
        return None


async def _run_deck_ai_sync(fn, *args, **kwargs):
    """Run synchronous deck_rules AI helper in a worker thread with async LLM bridging."""
    loop = asyncio.get_running_loop()

    async def _invoke(sys_p: str, usr_p: str) -> Optional[str]:
        res = _call_strategic_llm(sys_p, usr_p)
        if inspect.isawaitable(res):
            return await res
        return res

    def _llm_complete_fn(sys_p: str, usr_p: str, **_opts: Any) -> Optional[str]:
        fut = asyncio.run_coroutine_threadsafe(_invoke(sys_p, usr_p), loop)
        try:
            return fut.result(timeout=65.0)
        except Exception as exc:
            logger.warning("Strategic deck LLM worker future failed: %s", exc)
            return None

    return await asyncio.to_thread(fn, *args, llm_complete_fn=_llm_complete_fn, **kwargs)


def evaluate_deck_craftability(
    deck: dict[str, Any],
    collection_by_name: dict[str, int],
    wildcards: dict[str, int],
    catalog_rarities: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Compare a deck's card needs against a player's collection and wildcard balance.

    Mirrors ``arenamcp.deck_candidates.compare_collection``:
    - Basic lands cost 0 wildcards.
    - Companion shares copy with sideboard (max).
    - Missing cards with unknown rarity are never treated as free (``affordable=False``).
    """
    owned_norm = Counter()
    for raw_name, qty in (collection_by_name or {}).items():
        try:
            q = int(qty or 0)
        except (TypeError, ValueError):
            continue
        if q > 0 and raw_name:
            owned_norm[_name_key(raw_name)] += q

    main_counts: Counter[str] = Counter()
    side_counts: Counter[str] = Counter()
    cmd_counts: Counter[str] = Counter()
    comp_counts: Counter[str] = Counter()
    display_names: dict[str, str] = {}
    card_rarities: dict[str, str] = dict(catalog_rarities or {})

    for pile, target in (
        ("main", main_counts),
        ("sideboard", side_counts),
        ("commander", cmd_counts),
        ("companion", comp_counts),
    ):
        for entry in deck.get(pile) or []:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            cnt = int(entry.get("count") or 0)
            if not name or cnt <= 0:
                continue
            k = _name_key(name)
            display_names.setdefault(k, name)
            target[k] += cnt
            r = str(entry.get("rarity") or "").lower()
            if r in RARITIES and k not in card_rarities:
                card_rarities[k] = r

    for k, cnt in comp_counts.items():
        side_counts[k] = max(side_counts[k], cnt)

    required = main_counts + side_counts + cmd_counts
    spend: Counter[str] = Counter()
    missing_cards: list[dict[str, Any]] = []
    unknown: list[str] = []
    missing_total = 0

    for k, needed in required.items():
        display = display_names.get(k, k)
        if display in BASIC_LANDS:
            continue
        have = owned_norm.get(k, 0)
        shortfall = max(0, needed - have)
        if shortfall <= 0:
            continue
        missing_total += shortfall
        rarity = card_rarities.get(k, "")
        if rarity not in RARITIES:
            unknown.append(display)
            missing_cards.append({"name": display, "missing": shortfall, "rarity": "unknown"})
        else:
            spend[rarity] += shortfall
            missing_cards.append({"name": display, "missing": shortfall, "rarity": rarity})

    bal = {r: max(0, int((wildcards or {}).get(r) or 0)) for r in RARITIES}
    shortfall_wildcards = {r: spend[r] - bal[r] for r in RARITIES if spend[r] > bal[r]}
    owned = bool(required) and missing_total == 0
    affordable = bool(required) and not unknown and not shortfall_wildcards
    extra_needed = sum(shortfall_wildcards.values())
    close = bool(required) and not unknown and (affordable or extra_needed <= 4)

    return {
        "owned": owned,
        "affordable": affordable,
        "close": close,
        "spend": {r: int(spend.get(r, 0)) for r in RARITIES},
        "shortfall_wildcards": shortfall_wildcards,
        "extra_wildcards_needed": int(extra_needed),
        "missing_total": int(missing_total),
        "missing_cards": missing_cards[:40],
        "unknown": unknown[:20],
        "has_collection": bool(owned_norm) or any(v > 0 for v in bal.values()),
    }


# ---------------------------------------------------------------------------
# Auth, sessions, login tokens, and security headers
# ---------------------------------------------------------------------------


def _is_https_request(request: Request) -> bool:
    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


def _safe_next_url(value: Any, default: str = "/profile") -> str:
    val = str(value or "").strip()
    if (
        not val
        or not val.startswith("/")
        or val.startswith("//")
        or "\\" in val
        or any(ch in val for ch in ("\r", "\n", "\t"))
    ):
        return default
    return val


def _public_origin(request: Request) -> str:
    configured = (
        os.environ.get("PUBLIC_BASE_URL", "").strip()
        or str(
            (state.config.get("server", {}) if isinstance(state.config, dict) else {}).get("public_url") or ""
        ).strip()
    )
    if configured:
        return configured.rstrip("/")
    parsed = urlparse(str(request.base_url))
    host = (parsed.hostname or "").lower()
    allowed = host in {"localhost", "127.0.0.1", "testserver", "mtgacoach.com"} or host.endswith(
        ".mtgacoach.com"
    )
    if not allowed:
        return "https://mtgacoach.com"
    scheme = "https" if _is_https_request(request) else (parsed.scheme or "http")
    netloc = parsed.netloc
    return f"{scheme}://{netloc}".rstrip("/")


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_opt_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _safe_opt_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _session_cookie_name(request: Request) -> str:
    return "__Host-mc-session" if _is_https_request(request) else "mc-session"


def _set_session_cookie(response: Any, request: Request, raw_session: str) -> None:
    is_https = _is_https_request(request)
    response.set_cookie(
        _session_cookie_name(request),
        raw_session,
        max_age=SESSION_TTL_S,
        httponly=True,
        secure=is_https,
        samesite="lax",
        path="/",
    )


def _clear_session_cookie(response: Any, request: Request) -> None:
    is_https = _is_https_request(request)
    for name, sec in (("__Host-mc-session", True), ("mc-session", False)):
        if name == "__Host-mc-session" and not is_https:
            continue
        response.delete_cookie(name, secure=sec, httponly=True, samesite="lax", path="/")


def _apply_security_headers(response: Any, *, is_html: bool = False, no_store: bool = False) -> Any:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    if is_html:
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; "
            "base-uri 'none'; form-action 'self'",
        )
    if no_store:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response


def ensure_profile(conn, owner: str, *, auth_source: str = "", default_opt_in: bool = True) -> dict[str, Any]:
    """Ensure a player_profiles row exists for owner and refresh patron status."""
    now = time.time()
    is_patron = (1 if auth_source == "subscriber" else 0) if auth_source else None
    row = conn.execute("SELECT * FROM player_profiles WHERE owner = ?", (owner,)).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO player_profiles (owner, leaderboard_opt_in, is_patron, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (owner, 1 if default_opt_in else 0, 1 if is_patron else 0, now, now),
        )
        row = conn.execute("SELECT * FROM player_profiles WHERE owner = ?", (owner,)).fetchone()
    elif is_patron is not None and int(row["is_patron"] or 0) != is_patron:
        conn.execute(
            "UPDATE player_profiles SET is_patron = ?, updated_at = ? WHERE owner = ?",
            (is_patron, now, owner),
        )
        row = conn.execute("SELECT * FROM player_profiles WHERE owner = ?", (owner,)).fetchone()
    return dict(row)


def record_discord_identity(
    owner: str,
    *,
    discord_user_id: str = "",
    discord_handle: str = "",
    auth_source: str = "",
) -> dict[str, Any]:
    """Privately store a verified Discord user ID and/or username on *owner*'s profile.

    Never alters ``display_name`` or ``leaderboard_opt_in`` — users stay under
    their anonymous ``Player #XXXX`` handle on the public leaderboard until
    they explicitly opt in.
    """
    uid = str(discord_user_id or "").strip()[:40]
    handle = str(discord_handle or "").strip().lstrip("@")[:40]
    with _get_db().get_db() as conn:
        prof = ensure_profile(conn, owner, auth_source=auth_source)
        updates: dict[str, Any] = {}
        if uid and str(prof.get("discord_user_id") or "") != uid:
            updates["discord_user_id"] = uid
        if handle and str(prof.get("discord_handle") or "") != handle:
            updates["discord_handle"] = handle
        if updates:
            updates["updated_at"] = time.time()
            cols = ", ".join(f"{k} = ?" for k in updates)
            vals = list(updates.values()) + [owner]
            conn.execute(f"UPDATE player_profiles SET {cols} WHERE owner = ?", vals)
            prof.update(updates)
        return prof


def create_web_session(owner: str, auth_source: str) -> tuple[str, str]:
    """Create a persistent browser session and return (raw_session_token, csrf_token)."""
    init_db()
    raw_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(24)
    now = time.time()
    with _get_db().get_db() as conn:
        ensure_profile(conn, owner, auth_source=auth_source)
        conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (now,))
        conn.execute(
            """
            INSERT INTO web_sessions (session_hash, owner, auth_source, csrf_token, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (_sha256_hex(raw_token), owner, auth_source, csrf_token, now, now + SESSION_TTL_S),
        )
    return raw_token, csrf_token


def mint_login_token(owner: str, auth_source: str) -> tuple[str, int]:
    """Mint a 5-minute single-use login token for desktop -> web handoff."""
    init_db()
    raw_token = secrets.token_urlsafe(32)
    now = time.time()
    with _get_db().get_db() as conn:
        ensure_profile(conn, owner, auth_source=auth_source)
        conn.execute("DELETE FROM web_login_tokens WHERE expires_at <= ?", (now - 3600,))
        conn.execute(
            """
            INSERT INTO web_login_tokens (token_hash, owner, auth_source, expires_at, used_at)
            VALUES (?, ?, ?, ?, NULL)
            """,
            (_sha256_hex(raw_token), owner, auth_source, now + LOGIN_TOKEN_TTL_S),
        )
    return raw_token, LOGIN_TOKEN_TTL_S


def consume_login_token(raw_token: str) -> Optional[dict[str, str]]:
    """Atomically verify and consume a single-use login token."""
    token = str(raw_token or "").strip()
    if not token:
        return None
    token_hash = _sha256_hex(token)
    now = time.time()
    with _get_db().get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT owner, auth_source, expires_at, used_at FROM web_login_tokens WHERE token_hash = ?",
            (token_hash,),
        ).fetchone()
        if not row or row["used_at"] is not None or float(row["expires_at"]) <= now:
            return None
        conn.execute(
            "UPDATE web_login_tokens SET used_at = ? WHERE token_hash = ?",
            (now, token_hash),
        )
        return {"owner": row["owner"], "auth_source": row["auth_source"]}


async def authorize_key_value(raw_key: str) -> dict[str, str]:
    """Authorize a raw license or trial key using the canonical match_bundles rules."""
    key = str(raw_key or "").strip()
    if not key:
        raise HTTPException(401, "Missing license key")

    database = _get_db()
    sub = database.check_license(key)
    if sub:
        if sub["status"] in ("active", "trial"):
            return {"license_key": key, "source": "subscriber"}
        raise HTTPException(402, f"Subscription {sub['status']}")

    trial = match_bundles.get_trial_by_key(key)
    if trial:
        expires = match_bundles._parse_iso(trial.get("expires_at") or "")
        if expires and expires > datetime.now(timezone.utc):
            return {"license_key": key, "source": "trial"}
        raise HTTPException(402, "Trial expired")

    if await match_bundles._litellm_key_is_live(key):
        return {"license_key": key, "source": "litellm"}

    raise HTTPException(401, "Invalid license key")


def _resolve_group_owner(conn, owner: str) -> str:
    """Return the primary group_owner for *owner* (either itself or its parent link)."""
    row = conn.execute(
        "SELECT group_owner FROM linked_accounts WHERE target_owner = ? ORDER BY created_at ASC LIMIT 1",
        (owner,),
    ).fetchone()
    return str(row["group_owner"]) if row else owner


def get_linked_owners(conn, owner: str) -> list[str]:
    """Return all owner IDs in *owner*'s linked account group, primary first."""
    group = _resolve_group_owner(conn, owner)
    ordered = [group]
    for r in conn.execute(
        "SELECT target_owner FROM linked_accounts WHERE group_owner = ? ORDER BY created_at ASC",
        (group,),
    ).fetchall():
        t = str(r["target_owner"])
        if t and t not in ordered:
            ordered.append(t)
    return ordered


def list_linked_accounts(
    conn, active_owner: str, primary_owner: Optional[str] = None
) -> list[dict[str, Any]]:
    """Return display summaries for every Arena profile in the caller's linked group."""
    base = primary_owner or active_owner
    group = _resolve_group_owner(conn, base)
    owners = get_linked_owners(conn, group)
    label_map: dict[str, str] = {}
    for r in conn.execute(
        "SELECT target_owner, label FROM linked_accounts WHERE group_owner = ?",
        (group,),
    ).fetchall():
        label_map[str(r["target_owner"])] = str(r["label"] or "")

    out: list[dict[str, Any]] = []
    for o in owners:
        prof = conn.execute(
            """
            SELECT owner, display_name, is_patron,
                   constructed_rank_class, constructed_rank_tier, constructed_rank_step,
                   constructed_mythic_pct, constructed_mythic_place,
                   limited_rank_class, limited_rank_tier, limited_rank_step,
                   limited_mythic_pct, limited_mythic_place
            FROM player_profiles WHERE owner = ?
            """,
            (o,),
        ).fetchone()
        if prof is None:
            continue
        handle = (prof["display_name"] or "").strip() or label_map.get(o) or anonymous_handle(o)
        c_rank = format_rank_label(
            prof["constructed_rank_class"] or "",
            int(prof["constructed_rank_tier"] or 0),
            int(prof["constructed_rank_step"] or 0),
            prof["constructed_mythic_pct"],
            prof["constructed_mythic_place"],
        )
        out.append(
            {
                "owner": o,
                "handle": handle,
                "label": label_map.get(o, ""),
                "constructed_rank": c_rank,
                "is_patron": bool(prof["is_patron"]),
                "is_primary": o == group,
                "is_active": o == active_owner,
            }
        )
    return out


def resolve_sync_target_owner(
    conn,
    root_owner: str,
    arena_account_id: str,
    *,
    auth_source: str = "",
) -> str:
    """Route single-key multi-Arena sync payloads to the matching linked Arena profile.

    - If *arena_account_id* is empty: stays on *root_owner* (legacy single-account behavior).
    - First Arena account seen on *root_owner* binds to *root_owner* (zero migration disruption).
    - A second distinct *arena_account_id* under a Patron key binds/creates a linked Arena profile
      under ``linked_accounts`` so two Wizards accounts never mix their decks or ladder climb.
    """
    aid = str(arena_account_id or "").strip()[:64]
    if not aid:
        return root_owner
    prof = ensure_profile(conn, root_owner, auth_source=auth_source)
    cur_aid = str(prof.get("arena_account_id") or "").strip()
    if not cur_aid:
        conn.execute(
            "UPDATE player_profiles SET arena_account_id = ?, updated_at = ? WHERE owner = ?",
            (aid, time.time(), root_owner),
        )
        return root_owner
    if cur_aid == aid:
        return root_owner

    group = _resolve_group_owner(conn, root_owner)
    # Check if already bound to a linked account in this group
    bound = conn.execute(
        "SELECT target_owner FROM linked_accounts WHERE group_owner = ? AND arena_account_id = ?",
        (group, aid),
    ).fetchone()
    if bound:
        return str(bound["target_owner"])
    # Check if another already-linked account has this arena_account_id on its profile
    for lo in get_linked_owners(conn, group):
        r = conn.execute("SELECT arena_account_id FROM player_profiles WHERE owner = ?", (lo,)).fetchone()
        if r and str(r["arena_account_id"] or "") == aid:
            return lo

    # Auto-provision a linked child profile for a Patron's 2nd Wizards account under the same key
    if not bool(prof.get("is_patron")) and auth_source != "subscriber":
        return root_owner
    child_owner = _sha256_hex(f"{group}:arena:{aid}")[:16]
    now = time.time()
    ensure_profile(conn, child_owner, auth_source="subscriber")
    conn.execute(
        """
        UPDATE player_profiles
        SET arena_account_id = ?, is_patron = 1, replay_mode = ?, updated_at = ?
        WHERE owner = ?
        """,
        (aid, str(prof.get("replay_mode") or "off"), now, child_owner),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO linked_accounts (group_owner, target_owner, label, arena_account_id, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (group, child_owner, "Arena Account 2", aid, now),
    )
    return child_owner


async def resolve_auth(
    request: Request,
    *,
    required: bool = True,
    check_csrf: bool = False,
    allow_bearer: bool = True,
    allow_cookie: bool = True,
    csrf_override: str = "",
) -> Optional[dict[str, Any]]:
    """Authenticate via Bearer license/trial key or HttpOnly web session cookie."""
    bearer = _extract_license_key(request).strip()
    if bearer and allow_bearer:
        auth = await match_bundles.authorize_upload(request)
        primary_owner = match_bundles.owner_of(auth["license_key"])
        arena_account_id = str(request.headers.get("X-Arena-Account-Id") or "").strip()[:64]
        with _get_db().get_db() as conn:
            ensure_profile(conn, primary_owner, auth_source=auth["source"])
            owner = (
                resolve_sync_target_owner(
                    conn,
                    primary_owner,
                    arena_account_id,
                    auth_source=auth["source"],
                )
                if arena_account_id
                else primary_owner
            )
            linked = get_linked_owners(conn, primary_owner)
        return {
            "owner": owner,
            "primary_owner": primary_owner,
            "linked_owners": linked,
            "auth_source": auth["source"],
            "via": "bearer",
            "csrf_token": "",
        }

    if allow_cookie:
        cookie_val = (
            request.cookies.get("__Host-mc-session") or request.cookies.get("mc-session") or ""
        ).strip()
        if cookie_val:
            now = time.time()
            sess_hash = _sha256_hex(cookie_val)
            with _get_db().get_db() as conn:
                row = conn.execute(
                    "SELECT owner, active_owner, auth_source, csrf_token, expires_at FROM web_sessions WHERE session_hash = ?",
                    (sess_hash,),
                ).fetchone()
                if row and float(row["expires_at"]) > now:
                    if check_csrf:
                        supplied = (csrf_override or request.headers.get("X-CSRF-Token") or "").strip()
                        if not supplied or not hmac.compare_digest(supplied, str(row["csrf_token"])):
                            raise HTTPException(403, "Invalid or missing CSRF token")
                    primary_owner = str(row["owner"])
                    ensure_profile(conn, primary_owner, auth_source=row["auth_source"])
                    linked = get_linked_owners(conn, primary_owner)
                    cand_active = str(row["active_owner"] or "").strip()
                    active_owner = cand_active if (cand_active and cand_active in linked) else primary_owner
                    if active_owner != primary_owner:
                        ensure_profile(conn, active_owner)
                    return {
                        "owner": active_owner,
                        "primary_owner": primary_owner,
                        "linked_owners": linked,
                        "session_hash": sess_hash,
                        "auth_source": row["auth_source"],
                        "via": "cookie",
                        "csrf_token": str(row["csrf_token"]),
                    }

    if required:
        raise HTTPException(401, "Authentication required")
    return None


# ---------------------------------------------------------------------------
# Sync, deck, and stats aggregation
# ---------------------------------------------------------------------------


def refresh_owner_deck_stats(conn, owner: str) -> None:
    """Recompute W/L and autopilot W/L on synced_decks from player_matches."""
    decks = conn.execute(
        "SELECT id, deck_identity, name FROM synced_decks WHERE owner = ?", (owner,)
    ).fetchall()
    if not decks:
        return
    matches = conn.execute(
        "SELECT result, deck_identity, deck_name, autopilot FROM player_matches WHERE owner = ?",
        (owner,),
    ).fetchall()

    by_ident: dict[str, list[int]] = {}
    by_name: dict[str, list[int]] = {}
    for m in matches:
        res = str(m["result"] or "").lower()
        if res not in ("win", "loss"):
            continue
        is_win = 1 if res == "win" else 0
        is_ap = m["autopilot"] == 1
        ident = str(m["deck_identity"] or "").strip()
        dname = _name_key(m["deck_name"] or "")
        if ident:
            slot = by_ident.setdefault(ident, [0, 0, 0, 0])
            slot[0 if is_win else 1] += 1
            if is_ap:
                slot[2 if is_win else 3] += 1
        if dname:
            slot = by_name.setdefault(dname, [0, 0, 0, 0])
            slot[0 if is_win else 1] += 1
            if is_ap:
                slot[2 if is_win else 3] += 1

    for d in decks:
        ident = str(d["deck_identity"] or "").strip()
        dname = _name_key(d["name"] or "")
        counts = by_ident.get(ident) if ident and ident in by_ident else by_name.get(dname)
        w, l, aw, al = counts if counts else (0, 0, 0, 0)
        conn.execute(
            """
            UPDATE synced_decks
            SET wins = ?, losses = ?, autopilot_wins = ?, autopilot_losses = ?
            WHERE id = ?
            """,
            (w, l, aw, al, d["id"]),
        )


def _deck_row_list_hash(row: Any) -> str:
    """Return the normalized card-list hash for a synced_decks row."""
    try:
        stored = str(row["list_hash"] or "").strip()
    except (KeyError, IndexError, TypeError):
        stored = ""
    if stored:
        return stored
    try:
        piles = {
            "main": json.loads(row["main_json"] or "[]"),
            "sideboard": json.loads(row["sideboard_json"] or "[]"),
            "commander": json.loads(row["commander_json"] or "[]"),
            "companion": json.loads(row["companion_json"] or "[]"),
        }
    except (json.JSONDecodeError, TypeError):
        return ""
    return _deck_identity_from_piles(piles)


def _ensure_canonical_deck(conn, list_hash: str, name: str, owner: str, now: float) -> None:
    """Claim canonical deck ownership for a card list if no non-source player owns it yet."""
    if not list_hash or not owner or owner.startswith("source:"):
        return
    clean = " ".join(str(name or "").split())[:100] or "Unnamed Deck"
    conn.execute(
        """
        INSERT OR IGNORE INTO canonical_decks (list_hash, canonical_name, creator_owner, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (list_hash, clean, owner, now, now),
    )


def _collect_community_matches(conn, list_hash: str) -> tuple[list[Any], int]:
    """Return deduplicated matches across every player copy sharing list_hash."""
    if not list_hash:
        return [], 0
    deck_rows = conn.execute(
        """
        SELECT owner, deck_identity, name
        FROM synced_decks
        WHERE list_hash = ? AND owner NOT LIKE 'source:%'
        """,
        (list_hash,),
    ).fetchall()
    if not deck_rows:
        return [], 0
    copies_count = len({str(dr["owner"] or "") for dr in deck_rows if str(dr["owner"] or "")})
    by_owner: dict[str, tuple[set[str], set[str]]] = {}
    for dr in deck_rows:
        d_owner = str(dr["owner"] or "")
        if not d_owner:
            continue
        idents, names = by_owner.setdefault(d_owner, (set(), set()))
        d_ident = str(dr["deck_identity"] or "").strip()
        d_name = str(dr["name"] or "").strip().lower()
        if d_ident:
            idents.add(d_ident)
        if d_name:
            names.add(d_name)

    matched_by_id: dict[int, Any] = {}
    for d_owner, (idents, names) in by_owner.items():
        for m in conn.execute(
            "SELECT * FROM player_matches WHERE owner = ? ORDER BY played_at DESC",
            (d_owner,),
        ).fetchall():
            m_ident = str(m["deck_identity"] or "").strip()
            m_name = str(m["deck_name"] or "").strip().lower()
            if (m_ident and m_ident in idents) or (not m_ident and m_name and m_name in names):
                matched_by_id[int(m["id"])] = m
    matches = sorted(matched_by_id.values(), key=lambda m: float(m["played_at"] or 0.0), reverse=True)
    return matches, copies_count


def _batch_canonical_and_community_meta(
    conn,
    deck_rows: list[Any],
    *,
    viewer_owner: Optional[str] = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load canonical deck names and aggregated community W/L stats for a batch of deck rows."""
    hashes = sorted({lh for r in deck_rows if (lh := _deck_row_list_hash(r))})
    if not hashes:
        return {}, {}

    placeholders = ",".join("?" for _ in hashes)
    canon_rows = conn.execute(
        f"""
        SELECT c.list_hash, c.canonical_name, c.creator_owner,
               COALESCE(p.display_name, '') AS creator_display_name,
               COALESCE(p.leaderboard_opt_in, 1) AS creator_opt_in
        FROM canonical_decks c
        LEFT JOIN player_profiles p ON p.owner = c.creator_owner
        WHERE c.list_hash IN ({placeholders})
        """,
        tuple(hashes),
    ).fetchall()

    canonical_by_hash: dict[str, dict[str, Any]] = {}
    for cr in canon_rows:
        c_owner = str(cr["creator_owner"] or "")
        opt_in = bool(cr["creator_opt_in"])
        if opt_in and not c_owner.startswith("source:"):
            c_handle = str(cr["creator_display_name"] or "").strip() or anonymous_handle(c_owner)
            c_url = f"/players/{quote(c_handle, safe='')}"
        else:
            c_handle = "Community"
            c_url = ""
        canonical_by_hash[str(cr["list_hash"])] = {
            "canonical_name": str(cr["canonical_name"] or ""),
            "creator_handle": c_handle,
            "creator_profile_url": c_url,
            "is_canonical_owner": bool(viewer_owner and viewer_owner == c_owner),
        }

    community_by_hash: dict[str, dict[str, Any]] = {}
    player_copy_rows = conn.execute(
        f"""
        SELECT list_hash, owner, deck_identity, name
        FROM synced_decks
        WHERE list_hash IN ({placeholders}) AND owner NOT LIKE 'source:%'
        """,
        tuple(hashes),
    ).fetchall()
    if player_copy_rows:
        hash_copies: dict[str, set[str]] = {}
        hash_owner_specs: dict[str, dict[str, tuple[set[str], set[str]]]] = {}
        relevant_owners: set[str] = set()
        for dr in player_copy_rows:
            lh = str(dr["list_hash"] or "")
            d_owner = str(dr["owner"] or "")
            if not lh or not d_owner:
                continue
            relevant_owners.add(d_owner)
            hash_copies.setdefault(lh, set()).add(d_owner)
            idents, names = hash_owner_specs.setdefault(lh, {}).setdefault(d_owner, (set(), set()))
            d_ident = str(dr["deck_identity"] or "").strip()
            d_name = str(dr["name"] or "").strip().lower()
            if d_ident:
                idents.add(d_ident)
            if d_name:
                names.add(d_name)

        matches_by_owner: dict[str, list[Any]] = {}
        if relevant_owners:
            o_ph = ",".join("?" for _ in relevant_owners)
            for m in conn.execute(
                f"SELECT id, owner, played_at, result, deck_identity, deck_name, autopilot FROM player_matches WHERE owner IN ({o_ph})",
                tuple(relevant_owners),
            ).fetchall():
                matches_by_owner.setdefault(str(m["owner"]), []).append(m)

        for lh, owner_specs in hash_owner_specs.items():
            matched_by_id: dict[int, Any] = {}
            for d_owner, (idents, names) in owner_specs.items():
                for m in matches_by_owner.get(d_owner, ()):
                    m_ident = str(m["deck_identity"] or "").strip()
                    m_name = str(m["deck_name"] or "").strip().lower()
                    if (m_ident and m_ident in idents) or (not m_ident and m_name and m_name in names):
                        matched_by_id[int(m["id"])] = m
            matched_list = list(matched_by_id.values())
            summary = _summarize_match_window(matched_list)
            pilots = len(
                {str(m["owner"]) for m in matched_list if str(m["result"] or "").lower() in ("win", "loss")}
            )
            community_by_hash[lh] = {
                "wins": summary["wins"],
                "losses": summary["losses"],
                "games": summary["games"],
                "win_rate": summary["win_rate"],
                "pilots": pilots,
                "copies": len(hash_copies.get(lh, set())),
            }
    return canonical_by_hash, community_by_hash


def _deck_row_to_dict(
    row: Any,
    *,
    collection: Optional[dict[str, int]] = None,
    wildcards: Optional[dict[str, int]] = None,
    catalog_rarities: Optional[dict[str, str]] = None,
    catalog_by_name: Optional[dict[str, dict[str, Any]]] = None,
    recent_form: Optional[list[str]] = None,
    revision_progression: Optional[dict[str, Any]] = None,
    author_name: str = "",
    author_is_patron: bool = False,
    canonical_info: Optional[dict[str, Any]] = None,
    community_summary: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    main = json.loads(row["main_json"] or "[]")
    sideboard = json.loads(row["sideboard_json"] or "[]")
    commander = json.loads(row["commander_json"] or "[]")
    companion = json.loads(row["companion_json"] or "[]")
    wins = int(row["wins"] or 0)
    losses = int(row["losses"] or 0)
    ap_wins = int(row["autopilot_wins"] or 0)
    ap_losses = int(row["autopilot_losses"] or 0)
    total = wins + losses
    ap_total = ap_wins + ap_losses
    lh = _deck_row_list_hash(row)
    c_name = str(canonical_info.get("canonical_name") or "").strip() if canonical_info else ""
    try:
        in_arena_val = bool(int(row["in_arena"])) if row["in_arena"] is not None else True
    except (KeyError, IndexError, TypeError, ValueError):
        in_arena_val = True
    fmt_low = str(row["format"] or "").strip().lower()
    name_low = str(row["name"] or "").strip().lower()
    is_limited_event = fmt_low == "limited" or name_low in {"draft deck", "sealed deck"}
    deck_dict: dict[str, Any] = {
        "id": row["id"],
        "slug": row["slug"],
        "arena_deck_id": row["arena_deck_id"] or "",
        "in_arena": in_arena_val,
        "is_limited_event": is_limited_event,
        "deck_identity": row["deck_identity"] or "",
        "list_hash": lh,
        "name": row["name"],
        "canonical_name": c_name or row["name"],
        "canonical_owner_handle": str(canonical_info.get("creator_handle") or author_name)
        if canonical_info
        else author_name,
        "canonical_owner_url": str(canonical_info.get("creator_profile_url") or "") if canonical_info else "",
        "is_canonical_owner": bool(canonical_info.get("is_canonical_owner")) if canonical_info else False,
        "is_nicknamed": bool(c_name and str(row["name"] or "").strip().lower() != c_name.lower()),
        "format": row["format"],
        "archetype": row["archetype"] or "",
        "colors": row["colors"] or "",
        "description": row["description"] or "",
        "main": main,
        "sideboard": sideboard,
        "commander": commander,
        "companion": companion,
        "card_count": sum(int(c.get("count") or 0) for c in main)
        + sum(int(c.get("count") or 0) for c in commander),
        "is_public": bool(row["is_public"]),
        "source": row["source"] or "arena",
        "wins": wins,
        "losses": losses,
        "games": total,
        "win_rate": round(wins / total, 4) if total > 0 else None,
        "autopilot_wins": ap_wins,
        "autopilot_losses": ap_losses,
        "autopilot_games": ap_total,
        "autopilot_win_rate": round(ap_wins / ap_total, 4) if ap_total > 0 else None,
        "sync_to_arena_status": row["sync_to_arena_status"] or "",
        "sync_to_arena_error": row["sync_to_arena_error"] or "",
        "updated_at": float(row["updated_at"] or 0),
        "created_at": float(row["created_at"] or 0),
    }
    if community_summary is not None:
        deck_dict["community_wins"] = int(community_summary.get("wins") or 0)
        deck_dict["community_losses"] = int(community_summary.get("losses") or 0)
        deck_dict["community_games"] = int(community_summary.get("games") or 0)
        deck_dict["community_win_rate"] = community_summary.get("win_rate")
        deck_dict["community_pilots"] = int(community_summary.get("pilots") or 0)
        deck_dict["community_copies"] = int(community_summary.get("copies") or 0)
    if author_name:
        deck_dict["author_name"] = author_name
        deck_dict["author_is_patron"] = bool(author_is_patron)
    deck_dict["export_text"] = format_arena_export(deck_dict)
    deck_dict["legality"] = deck_rules.check_deck_legality_web(
        deck_dict,
        format_name=str(row["format"] or ""),
        catalog_by_name=catalog_by_name,
    )
    if recent_form is not None:
        deck_dict["recent_form"] = list(recent_form)
    if revision_progression is not None:
        deck_dict["revision_progression"] = revision_progression
    if collection is not None or wildcards is not None:
        deck_dict["craftability"] = evaluate_deck_craftability(
            deck_dict, collection or {}, wildcards or {}, catalog_rarities
        )
    return deck_dict


def _classify_and_sort_owner_decks(
    decks: list[dict[str, Any]],
    *,
    catalog_by_name: Optional[dict[str, dict[str, Any]]] = None,
) -> tuple[list[dict[str, Any]], dict[str, int], list[dict[str, Any]]]:
    """Tag each owner deck into active/unplayed_arena/limited/archived, sort, and scope banlist alerts."""
    counts = {
        "active": 0,
        "unplayed_arena": 0,
        "limited": 0,
        "archived": 0,
        "limited_or_archived": 0,
        "total": len(decks),
    }
    for d in decks:
        if d.get("is_limited_event"):
            bucket = "limited"
        elif d.get("source") == "arena" and not d.get("in_arena", True):
            bucket = "archived"
        elif (
            d.get("source") != "arena"
            or d.get("sync_to_arena_status") in {"pending", "synced"}
            or int(d.get("games") or 0) > 0
            or bool((d.get("revision_progression") or {}).get("has_progression"))
        ):
            bucket = "active"
        else:
            bucket = "unplayed_arena"
        d["deck_bucket"] = bucket
        d["is_active_deck"] = bucket == "active"
        counts[bucket] += 1
        if bucket in ("limited", "archived"):
            counts["limited_or_archived"] += 1

    bucket_rank = {"active": 0, "unplayed_arena": 1, "limited": 2, "archived": 3}
    sorted_decks = sorted(
        decks,
        key=lambda d: (
            bucket_rank.get(str(d.get("deck_bucket") or "unplayed_arena"), 9),
            0 if d.get("sync_to_arena_status") == "pending" else 1,
            -int(d.get("games") or 0),
            -float(d.get("updated_at") or 0.0),
        ),
    )

    active_for_alerts = [d for d in sorted_decks if d["deck_bucket"] == "active"]
    unplayed_for_alerts = [d for d in sorted_decks if d["deck_bucket"] == "unplayed_arena"]
    if active_for_alerts:
        alert_candidates = active_for_alerts
    elif len(unplayed_for_alerts) <= 15:
        alert_candidates = unplayed_for_alerts
    else:
        alert_candidates = []
    banlist_alerts = (
        deck_rules.build_banlist_alerts(alert_candidates, catalog_by_name=catalog_by_name)
        if alert_candidates
        else []
    )
    return sorted_decks, counts, banlist_alerts


def _summarize_match_window(
    matches: list[Any], *, days: Optional[int] = None, now: Optional[float] = None
) -> dict[str, Any]:
    cutoff = ((now or time.time()) - days * 86400.0) if days is not None else 0.0
    w = 0
    l = 0
    ap_w = 0
    ap_l = 0
    man_w = 0
    man_l = 0
    for m in matches:
        if float(m["played_at"]) < cutoff:
            continue
        res = str(m["result"] or "").lower()
        if res not in ("win", "loss"):
            continue
        is_win = res == "win"
        if is_win:
            w += 1
        else:
            l += 1
        if m["autopilot"] == 1:
            if is_win:
                ap_w += 1
            else:
                ap_l += 1
        elif m["autopilot"] == 0:
            if is_win:
                man_w += 1
            else:
                man_l += 1
    tot = w + l
    ap_tot = ap_w + ap_l
    man_tot = man_w + man_l
    return {
        "wins": w,
        "losses": l,
        "games": tot,
        "win_rate": round(w / tot, 4) if tot > 0 else None,
        "autopilot_wins": ap_w,
        "autopilot_losses": ap_l,
        "autopilot_games": ap_tot,
        "autopilot_win_rate": round(ap_w / ap_tot, 4) if ap_tot > 0 else None,
        "manual_wins": man_w,
        "manual_losses": man_l,
        "manual_games": man_tot,
        "manual_win_rate": round(man_w / man_tot, 4) if man_tot > 0 else None,
    }


def _build_match_performance_summary(
    matches: list[Any], *, now: float, include_recent: bool = True
) -> dict[str, Any]:
    all_time = _summarize_match_window(matches, now=now)
    last_30d = _summarize_match_window(matches, days=30, now=now)
    streak_ch = ""
    streak_len = 0
    turns_sum = 0
    turns_cnt = 0
    by_opp: dict[str, list[int]] = {}
    recent: list[dict[str, Any]] = []

    for m in matches:
        res = str(m["result"] or "").lower()
        if res in ("win", "loss"):
            ch = "W" if res == "win" else "L"
            if not streak_ch:
                streak_ch = ch
                streak_len = 1
            elif streak_ch == ch and streak_len > 0:
                streak_len += 1
            elif streak_len > 0:
                streak_len = -streak_len
            opp = "".join(sorted(set(str(m["opponent_colors"] or ""))))
            if opp:
                slot = by_opp.setdefault(opp, [0, 0])
                slot[0 if res == "win" else 1] += 1
        t = int(m["turns"] or 0)
        if t > 0:
            turns_sum += t
            turns_cnt += 1
        if include_recent and len(recent) < 15:
            ts = float(m["played_at"] or 0)
            recent.append(
                {
                    "match_id": m["match_id"],
                    "result": res,
                    "format_name": m["format_name"] or m["format_bucket"] or "",
                    "turns": t,
                    "autopilot": None if m["autopilot"] is None else bool(m["autopilot"]),
                    "played_at": ts,
                    "played_label": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                    if ts > 0
                    else "—",
                    "replay_url": "",
                }
            )

    return {
        "all_time": all_time,
        "last_30d": last_30d,
        "autopilot": {
            "wins": all_time["autopilot_wins"],
            "losses": all_time["autopilot_losses"],
            "games": all_time["autopilot_games"],
            "win_rate": all_time["autopilot_win_rate"],
        },
        "manual": {
            "wins": all_time["manual_wins"],
            "losses": all_time["manual_losses"],
            "games": all_time["manual_games"],
            "win_rate": all_time["manual_win_rate"],
        },
        "avg_turns": round(turns_sum / turns_cnt, 1) if turns_cnt else None,
        "streak": f"{streak_ch}{abs(streak_len)}" if streak_ch else "",
        "matchups": [
            {
                "colors": cols,
                "wins": wl[0],
                "losses": wl[1],
                "games": wl[0] + wl[1],
                "win_rate": round(wl[0] / (wl[0] + wl[1]), 4) if (wl[0] + wl[1]) else 0.0,
            }
            for cols, wl in sorted(by_opp.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[:8]
        ],
        "recent_matches": recent,
    }


def _build_deck_performance(conn, row: Any) -> dict[str, Any]:
    """Compute pilot performance and fleet-wide community performance for one deck row."""
    owner = str(row["owner"] or "")
    is_source = owner.startswith("source:")
    now = time.time()
    lh = _deck_row_list_hash(row)
    c_matches, copies = _collect_community_matches(conn, lh)
    community_perf = _build_match_performance_summary(c_matches, now=now, include_recent=False)
    community_perf["pilots"] = len(
        {str(m["owner"]) for m in c_matches if str(m["result"] or "").lower() in ("win", "loss")}
    )
    community_perf["copies"] = copies

    if is_source:
        fb = canonical_format_bucket(row["format"])
        target_fold = _fold_deck_label(row["name"] or "")
        matches: list[Any] = []
        if target_fold:
            cand_rows = conn.execute(
                "SELECT * FROM player_matches WHERE format_bucket = ? AND result IN ('win', 'loss') ORDER BY played_at DESC",
                (fb,),
            ).fetchall()
            matched = [m for m in cand_rows if _fold_deck_label(m["deck_name"] or "") == target_fold]
            if len(matched) >= MIN_WINRATE_GAMES:
                matches = matched
        perf = _build_match_performance_summary(matches, now=now, include_recent=False)
    else:
        ident = str(row["deck_identity"] or "").strip()
        dname = str(row["name"] or "").strip()
        if ident and dname:
            matches = conn.execute(
                """
                SELECT * FROM player_matches
                WHERE owner = ? AND ((deck_identity != '' AND deck_identity = ?) OR (deck_identity = '' AND lower(deck_name) = lower(?)))
                ORDER BY played_at DESC
                """,
                (owner, ident, dname),
            ).fetchall()
        elif ident:
            matches = conn.execute(
                "SELECT * FROM player_matches WHERE owner = ? AND deck_identity = ? ORDER BY played_at DESC",
                (owner, ident),
            ).fetchall()
        elif dname:
            matches = conn.execute(
                "SELECT * FROM player_matches WHERE owner = ? AND lower(deck_name) = lower(?) ORDER BY played_at DESC",
                (owner, dname),
            ).fetchall()
        else:
            matches = []
        perf = _build_match_performance_summary(matches, now=now, include_recent=True)
        if perf.get("recent_matches"):
            try:
                import replays

                owner_prof = conn.execute(
                    "SELECT is_patron, replay_mode FROM player_profiles WHERE owner = ?",
                    (owner,),
                ).fetchone()
                rlinks = replays.lookup_match_replay_links(
                    conn,
                    owner,
                    perf["recent_matches"],
                    is_patron=bool(owner_prof and owner_prof["is_patron"]),
                    replay_mode=str((owner_prof["replay_mode"] if owner_prof else "off") or "off"),
                )
                for rm in perf["recent_matches"]:
                    info = rlinks.get(str(rm.get("match_id") or ""))
                    if info:
                        rm["replay_url"] = info["replay_url"]
            except Exception:
                pass

    perf["community"] = community_perf
    return perf


def _deck_slug_lookup(deck_rows: list[Any]) -> tuple[dict[str, str], dict[str, str]]:
    slug_by_ident: dict[str, str] = {}
    slug_by_name: dict[str, str] = {}
    for dr in deck_rows:
        slug = str(dr["slug"] or "")
        if not slug:
            continue
        ident = str(dr["deck_identity"] or "").strip()
        dname = str(dr["name"] or "").strip().lower()
        if ident and ident not in slug_by_ident:
            slug_by_ident[ident] = slug
        if dname and dname not in slug_by_name:
            slug_by_name[dname] = slug
    return slug_by_ident, slug_by_name


def _build_profile_summary(conn, owner: str, *, include_private_replays: bool = False) -> dict[str, Any]:
    prof = dict(conn.execute("SELECT * FROM player_profiles WHERE owner = ?", (owner,)).fetchone())
    wildcards = json.loads(prof.get("wildcards_json") or "{}")
    collection = json.loads(prof.get("collection_json") or "{}")

    matches = conn.execute(
        "SELECT * FROM player_matches WHERE owner = ? ORDER BY played_at DESC",
        (owner,),
    ).fetchall()

    now = time.time()

    def _window_stats(days: Optional[int]) -> dict[str, Any]:
        cutoff = (now - days * 86400.0) if days is not None else 0.0
        w = 0
        l = 0
        ap_w = 0
        ap_l = 0
        for m in matches:
            if float(m["played_at"]) < cutoff:
                continue
            res = str(m["result"] or "").lower()
            if res not in ("win", "loss"):
                continue
            if res == "win":
                w += 1
                if m["autopilot"] == 1:
                    ap_w += 1
            else:
                l += 1
                if m["autopilot"] == 1:
                    ap_l += 1
        tot = w + l
        ap_tot = ap_w + ap_l
        return {
            "wins": w,
            "losses": l,
            "games": tot,
            "win_rate": round(w / tot, 4) if tot > 0 else None,
            "autopilot_wins": ap_w,
            "autopilot_losses": ap_l,
            "autopilot_games": ap_tot,
            "autopilot_win_rate": round(ap_w / ap_tot, 4) if ap_tot > 0 else None,
        }

    # Current streak + avg turns + format breakdown + opponent color matchups
    streak_ch = ""
    streak_len = 0
    turns_sum = 0
    turns_cnt = 0
    by_format: dict[str, list[int]] = {}
    by_opp_colors: dict[str, list[int]] = {}
    recent_matches: list[dict[str, Any]] = []

    for m in matches:
        res = str(m["result"] or "").lower()
        if res in ("win", "loss"):
            ch = "W" if res == "win" else "L"
            if not streak_ch:
                streak_ch = ch
                streak_len = 1
            elif streak_ch == ch and streak_len > 0:
                streak_len += 1
            elif streak_len > 0:
                streak_len = -streak_len
            bucket = str(m["format_bucket"] or "other")
            fslot = by_format.setdefault(bucket, [0, 0])
            fslot[0 if res == "win" else 1] += 1
            opp = "".join(sorted(set(str(m["opponent_colors"] or ""))))
            if opp:
                cslot = by_opp_colors.setdefault(opp, [0, 0])
                cslot[0 if res == "win" else 1] += 1
        t = int(m["turns"] or 0)
        if t > 0:
            turns_sum += t
            turns_cnt += 1
        if len(recent_matches) < 30:
            ts = float(m["played_at"])
            recent_matches.append(
                {
                    "match_id": m["match_id"],
                    "played_at": ts,
                    "played_label": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                    if ts > 0
                    else "—",
                    "result": res,
                    "format_name": m["format_name"] or m["format_bucket"],
                    "format_bucket": m["format_bucket"],
                    "deck_identity": m["deck_identity"] or "",
                    "deck_name": m["deck_name"] or "",
                    "deck_slug": "",
                    "deck_colors": m["deck_colors"] or "",
                    "opponent_colors": m["opponent_colors"] or "",
                    "turns": t,
                    "autopilot": None if m["autopilot"] is None else bool(m["autopilot"]),
                }
            )

    deck_rows = conn.execute(
        "SELECT * FROM synced_decks WHERE owner = ? ORDER BY updated_at DESC",
        (owner,),
    ).fetchall()
    slug_by_ident, slug_by_name = _deck_slug_lookup(deck_rows)
    replay_links: dict[str, dict[str, Any]] = {}
    if recent_matches:
        try:
            import replays

            replay_links = replays.lookup_match_replay_links(
                conn,
                owner,
                recent_matches,
                is_patron=bool(prof.get("is_patron")),
                replay_mode=str(prof.get("replay_mode") or "off"),
                include_private=include_private_replays,
            )
        except Exception:
            replay_links = {}
    for rm in recent_matches:
        ident = rm.get("deck_identity") or ""
        dname = str(rm.get("deck_name") or "").strip().lower()
        rm["deck_slug"] = (ident and slug_by_ident.get(ident)) or (dname and slug_by_name.get(dname)) or ""
        rinfo = replay_links.get(str(rm.get("match_id") or ""))
        rm["replay_url"] = rinfo["replay_url"] if rinfo else ""
        rm["replay_tier"] = rinfo["tier"] if rinfo else ""
        rm["bug_id"] = rinfo["bug_id"] if rinfo else ""
    all_card_names = {
        c.get("name", "")
        for r in deck_rows
        for pile in ("main_json", "sideboard_json", "commander_json", "companion_json")
        for c in json.loads(r[pile] or "[]")
        if isinstance(c, dict)
    }
    catalog_rarities = _catalog_rarities_for_cards(conn, all_card_names)
    catalog_by_name = _catalog_by_name(conn)
    canon_by_hash, comm_by_hash = _batch_canonical_and_community_meta(conn, deck_rows, viewer_owner=owner)
    decks = []
    for r in deck_rows:
        rf, rev_prog = _recent_form_and_lineage(
            conn, owner, str(r["id"]), str(r["deck_identity"] or "")
        )
        decks.append(
            _deck_row_to_dict(
                r,
                collection=collection,
                wildcards=wildcards,
                catalog_rarities=catalog_rarities,
                catalog_by_name=catalog_by_name,
                recent_form=rf,
                revision_progression=rev_prog,
                canonical_info=canon_by_hash.get(_deck_row_list_hash(r)),
                community_summary=comm_by_hash.get(_deck_row_list_hash(r)),
            )
        )
    decks, deck_counts, banlist_alerts = _classify_and_sort_owner_decks(
        decks, catalog_by_name=catalog_by_name
    )

    constructed_label = format_rank_label(
        prof.get("constructed_rank_class", ""),
        int(prof.get("constructed_rank_tier") or 0),
        int(prof.get("constructed_rank_step") or 0),
        prof.get("constructed_mythic_pct"),
        prof.get("constructed_mythic_place"),
    )
    limited_label = format_rank_label(
        prof.get("limited_rank_class", ""),
        int(prof.get("limited_rank_tier") or 0),
        int(prof.get("limited_rank_step") or 0),
        prof.get("limited_mythic_pct"),
        prof.get("limited_mythic_place"),
    )

    return {
        "profile": {
            "owner": prof["owner"],
            "display_name": prof["display_name"] or "",
            "effective_handle": (prof["display_name"] or "").strip() or anonymous_handle(prof["owner"]),
            "leaderboard_opt_in": bool(prof["leaderboard_opt_in"]),
            "is_patron": bool(prof["is_patron"]),
            "discord_handle": prof["discord_handle"] or "",
            "discord_user_id": prof.get("discord_user_id") or "",
            "replay_mode": normalize_replay_mode(prof.get("replay_mode"), is_patron=bool(prof["is_patron"])),
            "constructed_rank": constructed_label,
            "constructed_rank_score": float(prof.get("constructed_rank_score") or 0.0),
            "limited_rank": limited_label,
            "limited_rank_score": float(prof.get("limited_rank_score") or 0.0),
            "wildcards": {r: int(wildcards.get(r) or 0) for r in RARITIES},
            "gold": int(prof.get("gold") or 0),
            "gems": int(prof.get("gems") or 0),
            "collection_card_count": int(prof.get("collection_card_count") or 0),
            "collection_unique_count": len(collection),
            "collection_updated_at": prof.get("collection_updated_at"),
        },
        "stats": {
            "all_time": _window_stats(None),
            "last_30d": _window_stats(30),
            "last_7d": _window_stats(7),
            "streak": f"{streak_ch}{abs(streak_len)}" if streak_ch else "",
            "avg_turns": round(turns_sum / turns_cnt, 1) if turns_cnt else None,
            "by_format": [
                {
                    "format": fmt,
                    "wins": wl[0],
                    "losses": wl[1],
                    "games": wl[0] + wl[1],
                    "win_rate": round(wl[0] / (wl[0] + wl[1]), 4) if (wl[0] + wl[1]) else 0.0,
                }
                for fmt, wl in sorted(by_format.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))
            ],
            "matchups": [
                {
                    "colors": colors,
                    "wins": wl[0],
                    "losses": wl[1],
                    "games": wl[0] + wl[1],
                    "win_rate": round(wl[0] / (wl[0] + wl[1]), 4) if (wl[0] + wl[1]) else 0.0,
                }
                for colors, wl in sorted(by_opp_colors.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[:8]
            ],
        },
        "decks": decks,
        "deck_counts": deck_counts,
        "banlist_alerts": banlist_alerts,
        "recent_matches": recent_matches,
        "linked_accounts": list_linked_accounts(conn, owner),
        "discord": {
            "invite_url": get_discord_invite_url(),
            "patron_rooms_unlocked": bool(prof["is_patron"]),
            "rooms": list(PATRON_DISCORD_ROOMS),
        },
    }


def _build_analytics_payload(conn, owner: str, *, include_private: bool = False) -> dict[str, Any]:
    """Build chronological match, deck, rank, and optional collection analytics."""
    prof_row = conn.execute("SELECT * FROM player_profiles WHERE owner = ?", (owner,)).fetchone()
    if prof_row is None:
        raise HTTPException(404, "Player profile not found")
    prof = dict(prof_row)

    deck_rows = conn.execute(
        """
        SELECT id, slug, name, format, colors, deck_identity, is_public,
               wins, losses, autopilot_wins, autopilot_losses
        FROM synced_decks
        WHERE owner = ?
        ORDER BY (wins + losses) DESC, updated_at DESC
        """,
        (owner,),
    ).fetchall()

    deck_by_ident: dict[str, dict[str, Any]] = {}
    deck_by_name: dict[str, dict[str, Any]] = {}
    decks_out: list[dict[str, Any]] = []
    for dr in deck_rows:
        is_pub = bool(dr["is_public"])
        w = int(dr["wins"] or 0)
        l = int(dr["losses"] or 0)
        aw = int(dr["autopilot_wins"] or 0)
        al = int(dr["autopilot_losses"] or 0)
        tot = w + l
        entry = {
            "name": str(dr["name"] or "Unnamed Deck"),
            "slug": str(dr["slug"] or ""),
            "format": str(dr["format"] or "standard"),
            "colors": str(dr["colors"] or ""),
            "is_public": is_pub,
            "wins": w,
            "losses": l,
            "games": tot,
            "win_rate": round(w / tot, 4) if tot > 0 else None,
            "ap_wins": aw,
            "ap_losses": al,
        }
        ident = str(dr["deck_identity"] or "").strip()
        dname = str(dr["name"] or "").strip().lower()
        if ident and ident not in deck_by_ident:
            deck_by_ident[ident] = entry
        if dname and dname not in deck_by_name:
            deck_by_name[dname] = entry
        if (include_private or is_pub) and tot > 0 and len(decks_out) < 40:
            decks_out.append(entry)

    match_rows = conn.execute(
        """
        SELECT * FROM (
            SELECT id, match_id, played_at, result, format_name, format_bucket,
                   deck_identity, deck_name, turns, autopilot,
                   rank_class, rank_tier, rank_step, mythic_pct, mythic_place, rank_score
            FROM player_matches
            WHERE owner = ? AND result IN ('win', 'loss')
            ORDER BY played_at DESC, id DESC
            LIMIT 1500
        ) sub
        ORDER BY played_at ASC, id ASC
        """,
        (owner,),
    ).fetchall()

    peak_c_score = float(prof.get("constructed_rank_score") or 0.0)
    peak_c_label = format_rank_label(
        prof.get("constructed_rank_class", ""),
        int(prof.get("constructed_rank_tier") or 0),
        int(prof.get("constructed_rank_step") or 0),
        prof.get("constructed_mythic_pct"),
        prof.get("constructed_mythic_place"),
    )
    peak_l_score = float(prof.get("limited_rank_score") or 0.0)
    peak_l_label = format_rank_label(
        prof.get("limited_rank_class", ""),
        int(prof.get("limited_rank_tier") or 0),
        int(prof.get("limited_rank_step") or 0),
        prof.get("limited_mythic_pct"),
        prof.get("limited_mythic_place"),
    )

    matches_out: list[dict[str, Any]] = []
    for m in match_rows:
        ident = str(m["deck_identity"] or "").strip()
        raw_dname = str(m["deck_name"] or "").strip()
        matched = (ident and deck_by_ident.get(ident)) or (raw_dname and deck_by_name.get(raw_dname.lower()))
        if matched and not include_private and not matched["is_public"]:
            dname_out = "Private Deck"
            slug_out = ""
        else:
            dname_out = raw_dname or (matched["name"] if matched else "") or "Unknown Deck"
            slug_out = matched["slug"] if matched and (include_private or matched["is_public"]) else ""

        r_cls = str(m["rank_class"] or "").strip()
        r_score = float(m["rank_score"] or 0.0)
        if r_cls and r_score <= 0.0:
            r_score = compute_rank_score(
                r_cls,
                int(m["rank_tier"] or 0),
                int(m["rank_step"] or 0),
                m["mythic_pct"],
                m["mythic_place"],
            )
        r_label = (
            format_rank_label(
                r_cls,
                int(m["rank_tier"] or 0),
                int(m["rank_step"] or 0),
                m["mythic_pct"],
                m["mythic_place"],
            )
            if r_cls
            else ""
        )
        bucket = str(m["format_bucket"] or "other")
        if r_score > 0.0:
            if bucket == "limited":
                if r_score > peak_l_score:
                    peak_l_score = r_score
                    peak_l_label = r_label
            elif r_score > peak_c_score:
                peak_c_score = r_score
                peak_c_label = r_label

        matches_out.append(
            {
                "ts": int(float(m["played_at"] or 0.0)),
                "win": 1 if str(m["result"] or "").lower() == "win" else 0,
                "fmt": bucket,
                "ranked": 1 if _is_ranked_match(m["format_name"], bucket) else 0,
                "ap": None if m["autopilot"] is None else (1 if m["autopilot"] == 1 else 0),
                "turns": int(m["turns"] or 0),
                "deck": dname_out,
                "slug": slug_out,
                "rank_score": round(r_score, 2) if r_score > 0.0 else 0.0,
                "rank_label": r_label,
            }
        )

    constructed_label = format_rank_label(
        prof.get("constructed_rank_class", ""),
        int(prof.get("constructed_rank_tier") or 0),
        int(prof.get("constructed_rank_step") or 0),
        prof.get("constructed_mythic_pct"),
        prof.get("constructed_mythic_place"),
    )
    limited_label = format_rank_label(
        prof.get("limited_rank_class", ""),
        int(prof.get("limited_rank_tier") or 0),
        int(prof.get("limited_rank_step") or 0),
        prof.get("limited_mythic_pct"),
        prof.get("limited_mythic_place"),
    )

    result: dict[str, Any] = {
        "ok": True,
        "handle": str(prof.get("display_name") or "").strip() or anonymous_handle(owner),
        "is_patron": bool(prof.get("is_patron")),
        "constructed_rank": constructed_label,
        "constructed_rank_score": round(float(prof.get("constructed_rank_score") or 0.0), 2),
        "limited_rank": limited_label,
        "limited_rank_score": round(float(prof.get("limited_rank_score") or 0.0), 2),
        "peak_constructed_rank": peak_c_label,
        "peak_limited_rank": peak_l_label,
        "matches": matches_out,
        "decks": decks_out,
    }

    if include_private:
        wildcards = json.loads(prof.get("wildcards_json") or "{}")
        collection = json.loads(prof.get("collection_json") or "{}")
        rarities = _catalog_rarities_for_cards(conn, set(collection.keys()))
        by_rarity = {r: {"unique": 0, "copies": 0} for r in RARITIES}
        for cname, qty in collection.items():
            q = int(qty or 0)
            if q <= 0:
                continue
            r = rarities.get(_name_key(cname), "")
            if r in by_rarity:
                by_rarity[r]["unique"] += 1
                by_rarity[r]["copies"] += q
        result["collection_summary"] = {
            "unique_cards": len(collection),
            "total_copies": int(prof.get("collection_card_count") or 0),
            "gold": int(prof.get("gold") or 0),
            "gems": int(prof.get("gems") or 0),
            "wildcards": {r: int(wildcards.get(r) or 0) for r in RARITIES},
            "by_rarity": by_rarity,
        }

    return result


def _upsert_deck_record(
    conn,
    owner: str,
    *,
    name: str,
    fmt: str,
    piles: dict[str, list[dict[str, Any]]],
    arena_deck_id: str = "",
    deck_identity: str = "",
    archetype: str = "",
    colors: str = "",
    description: str = "",
    is_public: Optional[bool] = False,
    default_public: bool = False,
    source: str = "arena",
    parent_deck_id: Optional[str] = None,
    queue_for_arena: bool = False,
    deck_id: Optional[str] = None,
    clear_empty_meta: bool = True,
    mark_in_arena: bool = False,
) -> str:
    now = time.time()
    enriched = _enrich_piles_from_catalog(conn, piles)
    ident = deck_identity.strip() or _deck_identity_from_piles(enriched)
    clean_name = " ".join(str(name or "").split())[:100] or "Unnamed Deck"
    clean_fmt = normalize_deck_format(fmt)
    clean_arch = " ".join(str(archetype or "").split())[:80]
    clean_desc = str(description or "").strip()[:1000]
    clean_colors = "".join(c for c in str(colors or "").upper() if c in "WUBRG")[:5]

    existing = None
    if deck_id:
        existing = conn.execute(
            "SELECT * FROM synced_decks WHERE id = ? AND owner = ?", (deck_id, owner)
        ).fetchone()
    elif arena_deck_id:
        existing = conn.execute(
            """
            SELECT * FROM synced_decks
            WHERE owner = ? AND arena_deck_id = ?
            ORDER BY (wins + losses) DESC, updated_at DESC, id ASC
            LIMIT 1
            """,
            (owner, arena_deck_id),
        ).fetchone()

    main_json = json.dumps(enriched.get("main") or [])
    side_json = json.dumps(enriched.get("sideboard") or [])
    cmd_json = json.dumps(enriched.get("commander") or [])
    comp_json = json.dumps(enriched.get("companion") or [])
    list_hash = _deck_identity_from_piles(enriched)

    def _update_existing_row(row_obj: Any) -> str:
        sync_status = "pending" if queue_for_arena else row_obj["sync_to_arena_status"]
        sync_ts = now if queue_for_arena else row_obj["sync_requested_at"]
        resolved_public = row_obj["is_public"] if is_public is None else (1 if is_public else 0)
        resolved_arch = clean_arch if clear_empty_meta else (clean_arch or row_obj["archetype"])
        resolved_desc = clean_desc if clear_empty_meta else (clean_desc or row_obj["description"])
        conn.execute(
            """
            UPDATE synced_decks
            SET name = ?, format = ?, deck_identity = ?, list_hash = ?, archetype = ?, colors = ?, description = ?,
                main_json = ?, sideboard_json = ?, commander_json = ?, companion_json = ?,
                is_public = ?, sync_to_arena_status = ?, sync_requested_at = ?,
                in_arena = CASE WHEN ? THEN 1 ELSE in_arena END,
                updated_at = ?
            WHERE id = ? AND owner = ?
            """,
            (
                clean_name,
                clean_fmt,
                ident,
                list_hash,
                resolved_arch,
                clean_colors or row_obj["colors"],
                resolved_desc,
                main_json,
                side_json,
                cmd_json,
                comp_json,
                resolved_public,
                sync_status,
                sync_ts,
                1 if mark_in_arena else 0,
                now,
                row_obj["id"],
                owner,
            ),
        )
        _ensure_canonical_deck(conn, list_hash, clean_name, owner, now)
        return str(row_obj["id"])

    if existing is not None:
        return _update_existing_row(existing)

    new_id = uuid.uuid4().hex
    slug = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:10]
    if not slug:
        slug = new_id[:10]
    initial_public = 1 if (default_public if is_public is None else is_public) else 0
    try:
        conn.execute(
            """
            INSERT INTO synced_decks (
                id, owner, slug, arena_deck_id, deck_identity, list_hash, name, format, archetype, colors, description,
                main_json, sideboard_json, commander_json, companion_json, is_public, source, parent_deck_id,
                sync_to_arena_status, sync_requested_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id,
                owner,
                slug,
                arena_deck_id,
                ident,
                list_hash,
                clean_name,
                clean_fmt,
                clean_arch,
                clean_colors,
                clean_desc,
                main_json,
                side_json,
                cmd_json,
                comp_json,
                initial_public,
                source,
                parent_deck_id,
                "pending" if queue_for_arena else "",
                now if queue_for_arena else None,
                now,
                now,
            ),
        )
    except sqlite3.IntegrityError:
        if arena_deck_id:
            raced = conn.execute(
                """
                SELECT * FROM synced_decks
                WHERE owner = ? AND arena_deck_id = ?
                ORDER BY (wins + losses) DESC, updated_at DESC, id ASC
                LIMIT 1
                """,
                (owner, arena_deck_id),
            ).fetchone()
            if raced is not None:
                return _update_existing_row(raced)
        raise
    _ensure_canonical_deck(conn, list_hash, clean_name, owner, now)
    return new_id


# ---------------------------------------------------------------------------
# HTML pages
# ---------------------------------------------------------------------------


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    next_url = _safe_next_url(request.query_params.get("next") or "/profile")
    auth = await resolve_auth(request, required=False)
    if auth is not None:
        resp = RedirectResponse(next_url, status_code=302)
        return _apply_security_headers(resp, no_store=True)
    resp = state.templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"next_url": next_url, "error": str(request.query_params.get("error") or "")},
    )
    return _apply_security_headers(resp, is_html=True, no_store=True)


@router.post("/login/key")
async def login_with_key(request: Request):
    content_type = (request.headers.get("content-type") or "").lower()
    wants_json = "application/json" in content_type
    license_key = ""
    next_url = "/profile"
    if wants_json:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "Invalid JSON body")
        if isinstance(body, dict):
            license_key = str(body.get("license_key") or "").strip()
            next_url = str(body.get("next") or "/profile").strip()
    else:
        form = await request.form()
        license_key = str(form.get("license_key") or "").strip()
        next_url = str(form.get("next") or "/profile").strip()

    next_url = _safe_next_url(next_url)

    try:
        auth = await authorize_key_value(license_key)
    except HTTPException as exc:
        if wants_json:
            raise
        resp = state.templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"next_url": next_url, "error": str(exc.detail)},
            status_code=exc.status_code,
        )
        return _apply_security_headers(resp, is_html=True, no_store=True)

    owner = match_bundles.owner_of(auth["license_key"])
    raw_session, _csrf = create_web_session(owner, auth["source"])
    if wants_json:
        resp = JSONResponse({"ok": True, "redirect": next_url})
    else:
        resp = RedirectResponse(next_url, status_code=303)
    _set_session_cookie(resp, request, raw_session)
    return _apply_security_headers(resp, no_store=True)


@router.post("/logout")
async def logout(request: Request):
    form_csrf = ""
    try:
        form = await request.form()
        form_csrf = str(form.get("csrf_token") or "").strip()
    except Exception:
        pass
    await resolve_auth(request, required=False, check_csrf=True, allow_bearer=False, csrf_override=form_csrf)
    cookie_val = (request.cookies.get("__Host-mc-session") or request.cookies.get("mc-session") or "").strip()
    if cookie_val:
        with _get_db().get_db() as conn:
            conn.execute("DELETE FROM web_sessions WHERE session_hash = ?", (_sha256_hex(cookie_val),))
    resp = RedirectResponse("/", status_code=303)
    _clear_session_cookie(resp, request)
    resp.headers["Clear-Site-Data"] = '"cookies", "storage", "cache"'
    return _apply_security_headers(resp, no_store=True)


@router.get("/profile/auth/exchange")
async def exchange_login_token(request: Request, token: str = ""):
    consumed = consume_login_token(token)
    if not consumed:
        resp = state.templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"next_url": "/profile", "error": "That sign-in link has expired or was already used."},
            status_code=403,
        )
        return _apply_security_headers(resp, is_html=True, no_store=True)
    raw_session, _csrf = create_web_session(consumed["owner"], consumed["auth_source"])
    next_hash = str(request.query_params.get("section") or "").strip()
    target = "/profile" + (
        f"#{quote(next_hash)}"
        if next_hash in {"overview", "decks", "builder", "discover", "leaderboard"}
        else ""
    )
    resp = RedirectResponse(target, status_code=303)
    _set_session_cookie(resp, request, raw_session)
    return _apply_security_headers(resp, no_store=True)


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request):
    auth = await resolve_auth(request, required=False, allow_bearer=False)
    if auth is None:
        resp = RedirectResponse("/login?next=/profile", status_code=302)
        return _apply_security_headers(resp, no_store=True)
    with _get_db().get_db() as conn:
        summary = _build_profile_summary(conn, auth["owner"], include_private_replays=True)
    resp = state.templates.TemplateResponse(
        request=request,
        name="profile.html",
        context={
            "csrf_token": auth["csrf_token"],
            "auth_source": auth["auth_source"],
            "summary": summary,
            "discord_invite_url": get_discord_invite_url(),
            "patron_rooms": PATRON_DISCORD_ROOMS,
        },
    )
    return _apply_security_headers(resp, is_html=True, no_store=True)


@router.get("/leaderboard", response_class=HTMLResponse)
async def leaderboard_page(request: Request):
    auth = await resolve_auth(request, required=False, allow_bearer=False)
    resp = state.templates.TemplateResponse(
        request=request,
        name="leaderboard.html",
        context={
            "signed_in": auth is not None,
            "csrf_token": auth["csrf_token"] if auth else "",
            "discord_invite_url": get_discord_invite_url(),
        },
    )
    return _apply_security_headers(resp, is_html=True)


@router.get("/decks/{slug}", response_class=HTMLResponse)
async def deck_detail_page(request: Request, slug: str):
    auth = await resolve_auth(request, required=False, allow_bearer=False)
    with _get_db().get_db() as conn:
        row = conn.execute(
            """
            SELECT d.*, COALESCE(p.display_name, '') AS author_name,
                   COALESCE(p.is_patron, 0) AS author_is_patron,
                   COALESCE(p.leaderboard_opt_in, 1) AS author_opt_in
            FROM synced_decks d
            LEFT JOIN player_profiles p ON p.owner = d.owner
            WHERE d.slug = ?
            """,
            (slug,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Deck not found")
        row_owner = str(row["owner"] or "")
        is_source = row_owner.startswith("source:")
        public_ok = bool(row["is_public"]) and (is_source or bool(row["author_opt_in"]))
        if not public_ok and (not auth or auth["owner"] != row_owner):
            raise HTTPException(404, "Deck not found")
        collection = None
        wildcards = None
        catalog_rarities = None
        if auth:
            prof = conn.execute(
                "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
                (auth["owner"],),
            ).fetchone()
            if prof:
                collection = json.loads(prof["collection_json"] or "{}")
                wildcards = json.loads(prof["wildcards_json"] or "{}")
                names = {
                    c.get("name", "")
                    for pile in ("main_json", "sideboard_json", "commander_json", "companion_json")
                    for c in json.loads(row[pile] or "[]")
                    if isinstance(c, dict)
                }
                catalog_rarities = _catalog_rarities_for_cards(conn, names)
        author_display = row["author_name"] or anonymous_handle(row_owner)
        canon_by_hash, comm_by_hash = _batch_canonical_and_community_meta(
            conn, [row], viewer_owner=auth["owner"] if auth else None
        )
        catalog_by_name = _catalog_by_name(conn)
        recent_form, revision_progression = _recent_form_and_lineage(
            conn, row_owner, str(row["id"]), str(row["deck_identity"] or "")
        )
        lh = _deck_row_list_hash(row)
        canon_info = canon_by_hash.get(lh)
        comm_info = comm_by_hash.get(lh)
        deck = _deck_row_to_dict(
            row,
            collection=collection,
            wildcards=wildcards,
            catalog_rarities=catalog_rarities,
            catalog_by_name=catalog_by_name,
            recent_form=recent_form,
            revision_progression=revision_progression,
            author_name=author_display,
            author_is_patron=bool(row["author_is_patron"]),
            canonical_info=canon_info,
            community_summary=comm_info,
        )
        performance = _build_deck_performance(conn, row)
        author_profile_url = (
            ""
            if (is_source or not bool(row["author_opt_in"]))
            else f"/players/{quote(author_display, safe='')}"
        )
    resp = state.templates.TemplateResponse(
        request=request,
        name="deck_detail.html",
        context={
            "deck": deck,
            "legality": deck["legality"],
            "recent_form": recent_form,
            "revision_progression": revision_progression,
            "performance": performance,
            "canonical": canon_info
            or {
                "canonical_name": deck["name"],
                "creator_handle": author_display,
                "creator_profile_url": author_profile_url,
                "is_canonical_owner": bool(auth and auth["owner"] == row_owner),
            },
            "is_source": is_source,
            "author_profile_url": author_profile_url,
            "discord_invite_url": get_discord_invite_url(),
            "signed_in": auth is not None,
            "is_owner": bool(auth and auth["owner"] == row_owner),
            "csrf_token": auth["csrf_token"] if auth else "",
        },
    )
    return _apply_security_headers(resp, is_html=True)


def _resolve_public_player_row(conn, handle: str) -> Optional[dict[str, Any]]:
    target = unquote(str(handle or "")).strip().lower()
    if not target:
        return None
    direct = conn.execute(
        """
        SELECT * FROM player_profiles
        WHERE leaderboard_opt_in = 1 AND owner NOT LIKE 'source:%' AND lower(trim(display_name)) = ?
        """,
        (target,),
    ).fetchone()
    if direct is not None:
        return dict(direct)
    rows = conn.execute(
        "SELECT * FROM player_profiles WHERE leaderboard_opt_in = 1 AND owner NOT LIKE 'source:%' ORDER BY trim(display_name) != '' ASC"
    ).fetchall()
    for r in rows:
        if anonymous_handle(r["owner"]).lower() == target:
            return dict(r)
    return None


@router.get("/players/{handle}", response_class=HTMLResponse)
async def player_profile_page(request: Request, handle: str):
    auth = await resolve_auth(request, required=False, allow_bearer=False)
    with _get_db().get_db() as conn:
        target = _resolve_public_player_row(conn, handle)
        if target is None:
            raise HTTPException(404, "Player profile not found")
        canonical_name = str(target.get("display_name") or "").strip()
        if canonical_name and unquote(str(handle or "")).strip().lower() != canonical_name.lower():
            return RedirectResponse(url=f"/players/{quote(canonical_name, safe='')}", status_code=302)
        target_owner = target["owner"]
        # Keep only public decks on public player pages unless viewer is the owner
        is_self = bool(auth and auth["owner"] == target_owner)
        summary = _build_profile_summary(conn, target_owner, include_private_replays=is_self)
        public_rows = conn.execute(
            """
            SELECT * FROM synced_decks
            WHERE owner = ? AND is_public = 1
            ORDER BY (wins + losses) DESC, updated_at DESC
            """,
            (target_owner,),
        ).fetchall()
        viewer_col = None
        viewer_wc = None
        viewer_rarities = None
        if auth:
            vprof = conn.execute(
                "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
                (auth["owner"],),
            ).fetchone()
            if vprof:
                viewer_col = json.loads(vprof["collection_json"] or "{}")
                viewer_wc = json.loads(vprof["wildcards_json"] or "{}")
                names = {
                    c.get("name", "")
                    for r in public_rows
                    for pile in ("main_json", "sideboard_json", "commander_json", "companion_json")
                    for c in json.loads(r[pile] or "[]")
                    if isinstance(c, dict)
                }
                viewer_rarities = _catalog_rarities_for_cards(conn, names)
        catalog_by_name = _catalog_by_name(conn)
        canon_by_hash, comm_by_hash = _batch_canonical_and_community_meta(
            conn, public_rows, viewer_owner=auth["owner"] if auth else None
        )
        decks = [
            _deck_row_to_dict(
                r,
                collection=viewer_col,
                wildcards=viewer_wc,
                catalog_rarities=viewer_rarities,
                catalog_by_name=catalog_by_name,
                canonical_info=canon_by_hash.get(_deck_row_list_hash(r)),
                community_summary=comm_by_hash.get(_deck_row_list_hash(r)),
            )
            for r in public_rows
        ]
        pub_slug_ident, pub_slug_name = _deck_slug_lookup(public_rows)
        recent_matches = []
        for rm in summary["recent_matches"][:15]:
            ident = rm.get("deck_identity") or ""
            dname = str(rm.get("deck_name") or "").strip().lower()
            recent_matches.append(
                {
                    **rm,
                    "deck_slug": (ident and pub_slug_ident.get(ident))
                    or (dname and pub_slug_name.get(dname))
                    or "",
                }
            )

    player_ctx = {
        "handle": summary["profile"]["effective_handle"],
        "is_patron": summary["profile"]["is_patron"],
        "constructed_rank": summary["profile"]["constructed_rank"],
        "limited_rank": summary["profile"]["limited_rank"],
    }
    resp = state.templates.TemplateResponse(
        request=request,
        name="player_profile.html",
        context={
            "player": player_ctx,
            "stats": summary["stats"],
            "decks": decks,
            "recent_matches": recent_matches,
            "signed_in": auth is not None,
            "is_self": is_self,
            "csrf_token": auth["csrf_token"] if auth else "",
            "discord_invite_url": get_discord_invite_url(),
        },
    )
    return _apply_security_headers(resp, is_html=True)


# ---------------------------------------------------------------------------
# JSON APIs (/v1/...)
# ---------------------------------------------------------------------------


@router.post("/v1/profile/login-token")
async def api_mint_login_token(request: Request):
    auth = await resolve_auth(request, required=True, allow_cookie=False)
    token, ttl = mint_login_token(auth["owner"], auth["auth_source"])
    base = _public_origin(request)
    section = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            sec = str(body.get("section") or "").strip()
            if sec in {"overview", "decks", "builder", "discover", "leaderboard"}:
                section = f"&section={sec}"
    except Exception:
        pass
    return JSONResponse(
        {
            "ok": True,
            "login_url": f"{base}/profile/auth/exchange?token={quote(token)}{section}",
            "expires_in": ttl,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/v1/profile/me")
async def api_profile_me(request: Request):
    auth = await resolve_auth(request, required=True)
    with _get_db().get_db() as conn:
        summary = _build_profile_summary(conn, auth["owner"], include_private_replays=True)
    return JSONResponse(summary, headers={"Cache-Control": "no-store"})


@router.get("/v1/profile/analytics")
async def api_profile_analytics(request: Request):
    auth = await resolve_auth(request, required=True)
    with _get_db().get_db() as conn:
        payload = _build_analytics_payload(conn, auth["owner"], include_private=True)
    return _apply_security_headers(JSONResponse(payload), no_store=True)


@router.get("/v1/players/{handle}/analytics")
async def api_public_player_analytics(request: Request, handle: str):
    with _get_db().get_db() as conn:
        target = _resolve_public_player_row(conn, handle)
        if target is None:
            raise HTTPException(404, "Player profile not found")
        payload = _build_analytics_payload(conn, target["owner"], include_private=False)
    return _apply_security_headers(JSONResponse(payload))


def _notify_discord_feed() -> None:
    try:
        import discord_feed

        discord_feed.notify_leaderboard_dirty()
    except Exception:
        pass


@router.patch("/v1/profile/settings")
async def api_profile_settings(request: Request):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be a JSON object")

    updates: dict[str, Any] = {}
    use_discord_as_display_name = bool(body.get("use_discord_as_display_name"))
    if "display_name" in body:
        name = " ".join(str(body.get("display_name") or "").split())
        if name and not _DISPLAY_NAME_RE.fullmatch(name):
            raise HTTPException(
                422,
                "Handle must be 2-32 characters (letters, numbers, spaces, ., _ or -).",
            )
        updates["display_name"] = name
    if "leaderboard_opt_in" in body:
        updates["leaderboard_opt_in"] = 1 if bool(body.get("leaderboard_opt_in")) else 0
    if "discord_handle" in body:
        d_handle = str(body.get("discord_handle") or "").strip()
        if d_handle and not _DISCORD_HANDLE_RE.fullmatch(d_handle):
            raise HTTPException(422, "Invalid Discord handle format.")
        updates["discord_handle"] = d_handle
    if "replay_mode" in body:
        raw_mode = str(body.get("replay_mode") or "off").strip().lower()
        if raw_mode not in VALID_REPLAY_MODES:
            raise HTTPException(422, "Replay mode must be 'off', 'autopilot', or 'all'.")
        updates["replay_mode"] = raw_mode

    now = time.time()
    with _get_db().get_db() as conn:
        if use_discord_as_display_name and "display_name" not in updates:
            row = conn.execute(
                "SELECT discord_handle FROM player_profiles WHERE owner = ?",
                (auth["owner"],),
            ).fetchone()
            candidate = " ".join(
                str(updates.get("discord_handle") or (row["discord_handle"] if row else "") or "")
                .lstrip("@")
                .split()
            )
            if not candidate:
                raise HTTPException(422, "No Discord username is linked to this profile yet.")
            if not _DISPLAY_NAME_RE.fullmatch(candidate):
                raise HTTPException(
                    422,
                    "Discord username contains characters not allowed in a leaderboard handle; enter a custom handle instead.",
                )
            updates["display_name"] = candidate
            updates.setdefault("leaderboard_opt_in", 1)
        if "replay_mode" in updates and updates["replay_mode"] != "off":
            prof_row = conn.execute(
                "SELECT is_patron FROM player_profiles WHERE owner = ?",
                (auth["owner"],),
            ).fetchone()
            is_patron = bool(prof_row and prof_row["is_patron"]) or auth.get("auth_source") == "subscriber"
            if not is_patron:
                raise HTTPException(
                    403,
                    "Turn-by-turn match replays require an active Patreon subscription.",
                )
        if "display_name" in updates and updates["display_name"]:
            clash = conn.execute(
                "SELECT owner FROM player_profiles WHERE lower(display_name) = lower(?) AND owner != ?",
                (updates["display_name"], auth["owner"]),
            ).fetchone()
            if clash is not None:
                raise HTTPException(409, "That leaderboard handle is already taken.")
        if updates:
            updates["updated_at"] = now
            cols = ", ".join(f"{k} = ?" for k in updates)
            vals = list(updates.values()) + [auth["owner"]]
            conn.execute(f"UPDATE player_profiles SET {cols} WHERE owner = ?", vals)
        summary = _build_profile_summary(conn, auth["owner"], include_private_replays=True)
    if "display_name" in updates or "leaderboard_opt_in" in updates:
        _notify_discord_feed()
    return JSONResponse({"ok": True, "profile": summary["profile"]})


def _mask_key_hint(key: str) -> str:
    k = str(key or "").strip()
    if len(k) <= 10:
        return "sk-..."
    return f"{k[:6]}…{k[-4:]}"


_SEAT_MINT_LOCKS: dict[str, Any] = {}


def _seat_mint_lock(email: str):
    import asyncio

    key = str(email or "").strip().lower()
    lock = _SEAT_MINT_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SEAT_MINT_LOCKS[key] = lock
    return lock


def _find_primary_subscriber_for_owner(conn, owner: str) -> Optional[dict[str, Any]]:
    """Resolve ONLY the primary Seat 1 ``subscribers`` row matching *owner*."""
    target = str(owner or "").strip()
    if not target:
        return None
    for row in conn.execute("SELECT * FROM subscribers WHERE status = 'active'").fetchall():
        d = dict(row)
        if match_bundles.owner_of(d["license_key"]) == target:
            return d
    return None


def _find_parent_subscriber_for_owner(conn, owner: str) -> Optional[dict[str, Any]]:
    """Resolve the active primary ``subscribers`` row for *owner* (primary key or any seat key)."""
    primary = _find_primary_subscriber_for_owner(conn, owner)
    if primary is not None:
        return primary
    target = str(owner or "").strip()
    if not target:
        return None
    for row in conn.execute(
        """
        SELECT p.*, s.license_key AS _seat_key, s.seat_number AS _caller_seat_number
        FROM subscriber_seats s
        JOIN subscribers p ON lower(p.email) = lower(s.subscriber_email)
        WHERE s.status = 'active' AND p.status = 'active'
        """
    ).fetchall():
        d = dict(row)
        if match_bundles.owner_of(d["_seat_key"]) == target:
            d.pop("_seat_key", None)
            return d
    return None


def _seat_summary_payload(
    conn,
    sub: Optional[dict[str, Any]],
    *,
    is_primary_caller: bool = True,
    caller_owner: str = "",
) -> dict[str, Any]:
    if not sub:
        return {"ok": True, "tier_slug": "free", "max_seats": 0, "is_primary_caller": False, "seats": []}
    tier_slug = str(sub.get("tier_slug") or "patron")
    max_seats = max(1, int(sub.get("max_seats") or 1))
    primary_owner = match_bundles.owner_of(sub["license_key"])
    seats: list[dict[str, Any]] = []
    if is_primary_caller:
        seats.append(
            {
                "seat_number": 1,
                "is_primary": True,
                "label": str(sub.get("name") or "Primary Seat"),
                "key_hint": _mask_key_hint(sub["license_key"]),
                "expected_arena_account": "",
                "owner": primary_owner,
                "created_at": sub.get("created_at"),
            }
        )
    email = str(sub.get("email") or "").strip().lower()
    if email:
        for s in conn.execute(
            "SELECT * FROM subscriber_seats WHERE lower(subscriber_email) = ? AND status = 'active' ORDER BY seat_number ASC",
            (email,),
        ).fetchall():
            sd = dict(s)
            s_owner = match_bundles.owner_of(sd["license_key"])
            if not is_primary_caller and s_owner != caller_owner:
                continue
            seats.append(
                {
                    "seat_number": int(sd["seat_number"]),
                    "is_primary": False,
                    "label": sd.get("label") or f"Seat {sd['seat_number']}",
                    "key_hint": _mask_key_hint(sd["license_key"]),
                    "expected_arena_account": sd.get("expected_arena_account") or "",
                    "owner": s_owner,
                    "created_at": sd.get("created_at"),
                }
            )
    return {
        "ok": True,
        "tier_slug": tier_slug,
        "max_seats": max_seats,
        "is_primary_caller": is_primary_caller,
        "seats": seats,
    }


@router.get("/v1/profile/seats")
async def api_list_seats(request: Request):
    """Return the signed-in subscriber's tier, seat quota, and masked seat keys."""
    auth = await resolve_auth(request, required=True)
    primary = auth.get("primary_owner") or auth["owner"]
    with _get_db().get_db() as conn:
        primary_sub = _find_primary_subscriber_for_owner(conn, primary)
        if primary_sub is not None:
            return JSONResponse(
                _seat_summary_payload(conn, primary_sub, is_primary_caller=True, caller_owner=primary)
            )
        parent_sub = _find_parent_subscriber_for_owner(conn, primary)
        return JSONResponse(
            _seat_summary_payload(conn, parent_sub, is_primary_caller=False, caller_owner=primary)
        )


@router.post("/v1/profile/seats")
async def api_create_seat(request: Request):
    """Mint an additional simultaneous seat key for Multi-Account ($20/mo) patrons.

    Strictly restricted to the primary Seat 1 Patron principal (secondary seat
    keys cannot mint additional seats or view other seats' keys).
    """
    auth = await resolve_auth(request, required=True, check_csrf=True)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be a JSON object")

    label = " ".join(str(body.get("label") or "").split())[:40]
    expected_arena = " ".join(str(body.get("expected_arena_account") or "").split())[:40]

    primary = auth.get("primary_owner") or auth["owner"]
    with _get_db().get_db() as conn:
        sub = _find_primary_subscriber_for_owner(conn, primary)
        if not sub:
            raise HTTPException(403, "Only the primary Patron license key can create additional seats.")
        email = str(sub.get("email") or "").strip().lower()
        if not email:
            raise HTTPException(403, "An active Patreon subscription is required to manage seats.")

    import patreon as _patreon

    async with _seat_mint_lock(email):
        with _get_db().get_db() as conn:
            sub = _find_primary_subscriber_for_owner(conn, primary)
            if not sub:
                raise HTTPException(403, "Only the primary Patron license key can create additional seats.")
            max_seats = max(1, int(sub.get("max_seats") or 1))
            if max_seats < 2:
                raise HTTPException(
                    403,
                    "Additional simultaneous seats require the Multi-Account ($20/mo) Patreon tier.",
                )
            active_seats = {
                int(r["seat_number"])
                for r in conn.execute(
                    "SELECT seat_number FROM subscriber_seats WHERE lower(subscriber_email) = ? AND status = 'active'",
                    (email,),
                ).fetchall()
            }
            next_seat = next((n for n in range(2, max_seats + 1) if n not in active_seats), None)
            if next_seat is None:
                raise HTTPException(409, f"All {max_seats} simultaneous seats are already active.")
            primary_owner = match_bundles.owner_of(sub["license_key"])
            parent_prof = conn.execute(
                "SELECT discord_handle, discord_user_id, replay_mode FROM player_profiles WHERE owner = ?",
                (primary_owner,),
            ).fetchone()

        try:
            new_key = await _patreon.mint_seat_litellm_key(
                email,
                str(sub.get("name") or ""),
                next_seat,
                label=label,
            )
        except Exception as exc:
            logger.error("Failed to mint seat %s key for %s: %s", next_seat, email, exc)
            raise HTTPException(503, "Gateway key minting failed; please try again shortly.") from exc

        # Re-check atomically that next_seat is still free before persisting; roll back gateway key if conflicted.
        with _get_db().get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            clash = conn.execute(
                "SELECT id FROM subscriber_seats WHERE lower(subscriber_email) = ? AND seat_number = ? AND status = 'active'",
                (email, next_seat),
            ).fetchone()
            if clash is not None:
                conn.rollback()
                await _patreon.delete_litellm_key(new_key)
                raise HTTPException(409, f"Seat {next_seat} is already active; please retry.")

        seat_row = _get_db().upsert_subscriber_seat(
            email,
            next_seat,
            new_key,
            label=label or f"Seat {next_seat}",
            expected_arena_account=expected_arena,
        )
        seat_owner = match_bundles.owner_of(new_key)

        with _get_db().get_db() as conn:
            ensure_profile(conn, seat_owner, auth_source="subscriber")
            if parent_prof:
                conn.execute(
                    """
                    UPDATE player_profiles
                    SET discord_handle = COALESCE(NULLIF(discord_handle, ''), ?),
                        discord_user_id = COALESCE(NULLIF(discord_user_id, ''), ?),
                        replay_mode = ?,
                        updated_at = ?
                    WHERE owner = ?
                    """,
                    (
                        parent_prof["discord_handle"] or "",
                        parent_prof["discord_user_id"] or "",
                        parent_prof["replay_mode"] or "off",
                        time.time(),
                        seat_owner,
                    ),
                )
            group = _resolve_group_owner(conn, primary_owner)
            conn.execute(
                """
                INSERT INTO linked_accounts (group_owner, target_owner, label, arena_account_id, created_at)
                VALUES (?, ?, ?, '', ?)
                ON CONFLICT(group_owner, target_owner) DO UPDATE SET label = excluded.label
                """,
                (group, seat_owner, seat_row["label"], time.time()),
            )
            summary = _seat_summary_payload(conn, sub, is_primary_caller=True, caller_owner=primary)

    return JSONResponse(
        {
            "ok": True,
            "license_key": new_key,
            "seat": {
                "seat_number": next_seat,
                "label": seat_row["label"],
                "key_hint": _mask_key_hint(new_key),
                "expected_arena_account": seat_row["expected_arena_account"],
                "owner": seat_owner,
            },
            **summary,
        }
    )


@router.delete("/v1/profile/seats/{seat_number}")
async def api_revoke_seat(seat_number: int, request: Request):
    """Revoke an additional simultaneous seat key (Seat 2 or 3) and delete it from LiteLLM.

    Strictly restricted to the primary Seat 1 Patron principal.
    """
    if seat_number < 2:
        raise HTTPException(400, "Primary seat (Seat 1) cannot be revoked here.")
    auth = await resolve_auth(request, required=True, check_csrf=True)
    primary = auth.get("primary_owner") or auth["owner"]
    with _get_db().get_db() as conn:
        sub = _find_primary_subscriber_for_owner(conn, primary)
        if not sub or not sub.get("email"):
            raise HTTPException(403, "Only the primary Patron license key can revoke seats.")
        email = str(sub["email"]).strip().lower()
        row = conn.execute(
            "SELECT * FROM subscriber_seats WHERE lower(subscriber_email) = ? AND seat_number = ? AND status = 'active'",
            (email, seat_number),
        ).fetchone()
        if not row:
            raise HTTPException(404, f"Seat {seat_number} is not active.")
        seat_key = str(row["license_key"] or "")

    import patreon as _patreon

    if seat_key.startswith("sk-"):
        if not await _patreon.delete_litellm_key(seat_key):
            raise HTTPException(503, "Gateway seat revocation failed; retry shortly.")
    _get_db().revoke_subscriber_seat(email, seat_number)
    with _get_db().get_db() as conn:
        summary = _seat_summary_payload(conn, sub, is_primary_caller=True, caller_owner=primary)
    return JSONResponse(summary)


@router.post("/v1/profile/switch-account")
async def api_switch_account(request: Request):
    """Switch the active Arena profile for the current signed-in web session."""
    auth = await resolve_auth(request, required=True, check_csrf=True, allow_bearer=False)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    target = str((body or {}).get("owner") or "").strip()[:64]
    if not target:
        raise HTTPException(422, "Target account owner is required.")
    with _get_db().get_db() as conn:
        linked_ids = get_linked_owners(conn, auth["primary_owner"])
        if target not in linked_ids:
            raise HTTPException(403, "That Arena account is not linked to your session.")
        ensure_profile(conn, target)
        conn.execute(
            "UPDATE web_sessions SET active_owner = ? WHERE session_hash = ?",
            (target, auth["session_hash"]),
        )
        accounts = list_linked_accounts(conn, target, auth["primary_owner"])
    return JSONResponse({"ok": True, "active_owner": target, "linked_accounts": accounts})


@router.post("/v1/profile/link-account")
async def api_link_account(request: Request):
    """Link another Coach license key OR create a second Arena profile under one Patron account."""
    auth = await resolve_auth(request, required=True, check_csrf=True)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be a JSON object")

    label = " ".join(str(body.get("label") or "").split())[:40]
    raw_key = str(body.get("license_key") or "").strip()
    create_new = bool(body.get("create_arena_profile"))
    now = time.time()

    with _get_db().get_db() as conn:
        group = _resolve_group_owner(conn, auth["primary_owner"])
        existing_links = get_linked_owners(conn, group)
        if len(existing_links) >= 6:
            raise HTTPException(422, "Maximum of 6 linked Arena accounts per profile.")
        group_prof = ensure_profile(conn, group)
        group_is_patron = bool(group_prof.get("is_patron")) or auth.get("auth_source") == "subscriber"

    if raw_key:
        verified = await authorize_key_value(raw_key)
        target_owner = match_bundles.owner_of(verified["license_key"])
        if target_owner == group:
            raise HTTPException(422, "That license key is already your primary account.")
        with _get_db().get_db() as conn:
            other_parent = conn.execute(
                "SELECT group_owner FROM linked_accounts WHERE target_owner = ?",
                (target_owner,),
            ).fetchone()
            if other_parent and str(other_parent["group_owner"]) != group:
                raise HTTPException(409, "That account is already linked to a different profile.")
            has_children = conn.execute(
                "SELECT 1 FROM linked_accounts WHERE group_owner = ? LIMIT 1",
                (target_owner,),
            ).fetchone()
            if has_children:
                raise HTTPException(
                    409,
                    "That account already has linked sub-accounts. Unlink them first before linking it.",
                )
            ensure_profile(conn, target_owner, auth_source=verified["source"])
            conn.execute(
                """
                INSERT INTO linked_accounts (group_owner, target_owner, label, arena_account_id, created_at)
                VALUES (?, ?, ?, '', ?)
                ON CONFLICT(group_owner, target_owner) DO UPDATE SET
                    label = CASE WHEN excluded.label != '' THEN excluded.label ELSE linked_accounts.label END
                """,
                (group, target_owner, label, now),
            )
            accounts = list_linked_accounts(conn, auth["owner"], auth["primary_owner"])
        return JSONResponse({"ok": True, "linked_owner": target_owner, "linked_accounts": accounts})

    if create_new:
        if not group_is_patron:
            raise HTTPException(
                403, "Multiple Arena profiles under one key require an active Patreon subscription."
            )
        dname = " ".join(str(body.get("display_name") or label).split())
        if not dname or not _DISPLAY_NAME_RE.fullmatch(dname):
            raise HTTPException(
                422,
                "Arena account name must be 2-32 characters (letters, numbers, spaces, ., _ or -).",
            )
        target_owner = _sha256_hex(f"{group}:sub:{secrets.token_hex(8)}")[:16]
        with _get_db().get_db() as conn:
            clash = conn.execute(
                "SELECT owner FROM player_profiles WHERE lower(display_name) = lower(?)",
                (dname,),
            ).fetchone()
            if clash is not None:
                raise HTTPException(409, "That leaderboard handle is already taken.")
            ensure_profile(conn, target_owner, auth_source="subscriber")
            conn.execute(
                """
                UPDATE player_profiles
                SET display_name = ?, is_patron = 1, replay_mode = ?, updated_at = ?
                WHERE owner = ?
                """,
                (dname, str(group_prof.get("replay_mode") or "off"), now, target_owner),
            )
            conn.execute(
                """
                INSERT INTO linked_accounts (group_owner, target_owner, label, arena_account_id, created_at)
                VALUES (?, ?, ?, '', ?)
                """,
                (group, target_owner, dname, now),
            )
            accounts = list_linked_accounts(conn, auth["owner"], auth["primary_owner"])
        return JSONResponse({"ok": True, "linked_owner": target_owner, "linked_accounts": accounts})

    raise HTTPException(422, "Provide either a Coach license_key to link or create_arena_profile=true.")


@router.delete("/v1/profile/link-account/{target_owner}")
async def api_unlink_account(target_owner: str, request: Request):
    """Unlink a secondary Arena account (keeps all match history and decks intact)."""
    auth = await resolve_auth(request, required=True, check_csrf=True)
    clean_target = target_owner.strip()[:64]
    with _get_db().get_db() as conn:
        group = _resolve_group_owner(conn, auth["primary_owner"])
        if clean_target == group:
            raise HTTPException(422, "Cannot unlink your primary account.")
        cur = conn.execute(
            "DELETE FROM linked_accounts WHERE group_owner = ? AND target_owner = ?",
            (group, clean_target),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Linked account not found.")
        if auth.get("via") == "cookie" and auth["owner"] == clean_target:
            conn.execute(
                "UPDATE web_sessions SET active_owner = ? WHERE session_hash = ?",
                (group, auth["session_hash"]),
            )
        new_active = group if auth["owner"] == clean_target else auth["owner"]
        accounts = list_linked_accounts(conn, new_active, auth["primary_owner"])
    return JSONResponse({"ok": True, "active_owner": new_active, "linked_accounts": accounts})


@router.post("/v1/sync/push")
async def api_sync_push(request: Request):
    auth = await resolve_auth(request, required=True, allow_cookie=False)
    raw = await match_bundles._read_body_capped(request, MAX_SYNC_BODY_BYTES)
    try:
        body = json.loads(raw)
    except Exception:
        raise HTTPException(400, "Invalid JSON payload")
    if not isinstance(body, dict):
        raise HTTPException(400, "Payload must be a JSON object")

    root_owner = auth.get("primary_owner") or auth["owner"]
    arena_account_id = str(
        body.get("arena_account_id") or request.headers.get("X-Arena-Account-Id") or ""
    ).strip()[:64]
    now = time.time()
    counts = {"matches": 0, "decks": 0, "catalog": 0, "collection": 0}

    with _get_db().get_db() as conn:
        owner = resolve_sync_target_owner(
            conn,
            root_owner,
            arena_account_id,
            auth_source=auth["auth_source"],
        )
        prof = ensure_profile(conn, owner, auth_source=auth["auth_source"])
        owner_default_public = bool(prof.get("leaderboard_opt_in"))

        # 1. Catalog entries (name -> rarity/grp_id/colors)
        catalog_entries = body.get("catalog_entries")
        if isinstance(catalog_entries, list):
            for entry in catalog_entries[:MAX_CATALOG_ENTRIES]:
                if not isinstance(entry, dict):
                    continue
                cname = " ".join(str(entry.get("name") or "").split())[:120]
                if not cname:
                    continue
                rarity = str(entry.get("rarity") or "").lower()
                if rarity not in RARITIES:
                    rarity = ""
                grp_id = int(entry.get("grp_id") or 0) if str(entry.get("grp_id") or "").isdigit() else 0
                colors = "".join(c for c in str(entry.get("colors") or "").upper() if c in "WUBRG")[:5]
                raw_ci = entry.get("color_identity")
                if isinstance(raw_ci, (list, tuple, set)):
                    ci_str = "".join(sorted({str(c).upper() for c in raw_ci if str(c).upper() in "WUBRG"}))[:5]
                    if not ci_str and len(raw_ci) == 0:
                        ci_str = ""
                else:
                    ci_text = str(raw_ci or "").strip().upper()
                    if ci_text == "C":
                        ci_str = "C"
                    else:
                        ci_str = "".join(c for c in ci_text if c in "WUBRG")[:5]
                mana_cost = str(entry.get("mana_cost") or "").strip()[:60]
                type_line = " ".join(str(entry.get("type_line") or "").split())[:120]
                raw_leg = entry.get("legalities")
                if isinstance(raw_leg, dict):
                    compact_leg = {
                        str(k).lower(): str(v).lower()
                        for k, v in raw_leg.items()
                        if str(v).lower() in {"legal", "banned", "restricted", "not_legal"}
                    }
                    legalities_json = json.dumps(compact_leg, separators=(",", ":"))
                else:
                    legalities_json = "{}"
                conn.execute(
                    """
                    INSERT INTO card_catalog_cache (
                        name_key, name, rarity, grp_id, colors, color_identity,
                        mana_cost, type_line, legalities_json, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name_key) DO UPDATE SET
                        name = excluded.name,
                        rarity = CASE WHEN excluded.rarity != '' THEN excluded.rarity ELSE card_catalog_cache.rarity END,
                        grp_id = CASE WHEN excluded.grp_id > 0 THEN excluded.grp_id ELSE card_catalog_cache.grp_id END,
                        colors = CASE WHEN excluded.colors != '' THEN excluded.colors ELSE card_catalog_cache.colors END,
                        color_identity = CASE WHEN excluded.color_identity != '' THEN excluded.color_identity ELSE card_catalog_cache.color_identity END,
                        mana_cost = CASE WHEN excluded.mana_cost != '' THEN excluded.mana_cost ELSE card_catalog_cache.mana_cost END,
                        type_line = CASE WHEN excluded.type_line != '' THEN excluded.type_line ELSE card_catalog_cache.type_line END,
                        legalities_json = CASE WHEN excluded.legalities_json != '{}' THEN excluded.legalities_json ELSE card_catalog_cache.legalities_json END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        _name_key(cname),
                        cname,
                        rarity,
                        grp_id,
                        colors,
                        ci_str,
                        mana_cost,
                        type_line,
                        legalities_json,
                        now,
                    ),
                )
                if grp_id > 0:
                    conn.execute(
                        """
                        INSERT INTO card_prints_cache (grp_id, name, rarity)
                        VALUES (?, ?, ?)
                        ON CONFLICT(grp_id) DO UPDATE SET
                            name = excluded.name,
                            rarity = CASE WHEN excluded.rarity != '' THEN excluded.rarity ELSE card_prints_cache.rarity END
                        """,
                        (grp_id, cname, rarity),
                    )
                counts["catalog"] += 1

        # 2. Ranks
        ranks = body.get("ranks")
        if isinstance(ranks, dict):
            c_raw = ranks.get("constructed") if isinstance(ranks.get("constructed"), dict) else ranks
            l_raw = ranks.get("limited") if isinstance(ranks.get("limited"), dict) else ranks

            if isinstance(c_raw, dict):
                tier = _safe_int(c_raw.get("tier") or c_raw.get("constructedLevel"), 0)
                cls = str(c_raw.get("rank_class") or c_raw.get("constructedClass") or "").strip()[:32]
                if not cls and tier > 0:
                    cls = "Bronze"
                if cls:
                    step = _safe_int(c_raw.get("step") or c_raw.get("constructedStep"), 0)
                    pct = _safe_opt_float(c_raw.get("mythic_pct", c_raw.get("constructedPercentile")))
                    place = _safe_opt_int(
                        c_raw.get("mythic_place", c_raw.get("constructedLeaderboardPlace"))
                    )
                    score = compute_rank_score(cls, tier, step, pct, place)
                    conn.execute(
                        """
                        UPDATE player_profiles
                        SET constructed_rank_class = ?, constructed_rank_tier = ?, constructed_rank_step = ?,
                            constructed_mythic_pct = ?, constructed_mythic_place = ?, constructed_rank_score = ?,
                            updated_at = ?
                        WHERE owner = ?
                        """,
                        (cls, tier, step, pct, place, score, now, owner),
                    )
            if isinstance(l_raw, dict):
                tier = _safe_int(l_raw.get("tier") or l_raw.get("limitedLevel"), 0)
                cls = str(l_raw.get("rank_class") or l_raw.get("limitedClass") or "").strip()[:32]
                if not cls and tier > 0:
                    cls = "Bronze"
                if cls:
                    step = _safe_int(l_raw.get("step") or l_raw.get("limitedStep"), 0)
                    pct = _safe_opt_float(l_raw.get("mythic_pct", l_raw.get("limitedPercentile")))
                    place = _safe_opt_int(l_raw.get("mythic_place", l_raw.get("limitedLeaderboardPlace")))
                    score = compute_rank_score(cls, tier, step, pct, place)
                    conn.execute(
                        """
                        UPDATE player_profiles
                        SET limited_rank_class = ?, limited_rank_tier = ?, limited_rank_step = ?,
                            limited_mythic_pct = ?, limited_mythic_place = ?, limited_rank_score = ?,
                            updated_at = ?
                        WHERE owner = ?
                        """,
                        (cls, tier, step, pct, place, score, now, owner),
                    )

        # 3. Collection & wildcards
        col = body.get("collection")
        if isinstance(col, dict):
            cards_raw = col.get("cards_by_name") if isinstance(col.get("cards_by_name"), dict) else {}
            clean_col: dict[str, int] = {}
            total_copies = 0
            for idx, (cname, qty) in enumerate(cards_raw.items()):
                if idx >= MAX_COLLECTION_CARDS:
                    break
                q = _safe_int(qty, 0)
                clean_name = " ".join(str(cname or "").split())[:120]
                if clean_name and q > 0:
                    clean_col[clean_name] = min(99, q)
                    total_copies += min(99, q)
            wc_raw = col.get("wildcards") if isinstance(col.get("wildcards"), dict) else {}
            clean_wc = {r: max(0, _safe_int(wc_raw.get(r), 0)) for r in RARITIES}
            gold = max(0, _safe_int(col.get("gold"), 0))
            gems = max(0, _safe_int(col.get("gems"), 0))
            if clean_col or wc_raw:
                conn.execute(
                    """
                    UPDATE player_profiles
                    SET wildcards_json = ?, gold = ?, gems = ?,
                        collection_json = CASE WHEN ? > 0 THEN ? ELSE collection_json END,
                        collection_card_count = CASE WHEN ? > 0 THEN ? ELSE collection_card_count END,
                        collection_updated_at = ?, updated_at = ?
                    WHERE owner = ?
                    """,
                    (
                        json.dumps(clean_wc),
                        gold,
                        gems,
                        len(clean_col),
                        json.dumps(clean_col),
                        len(clean_col),
                        total_copies,
                        now,
                        now,
                        owner,
                    ),
                )
                counts["collection"] = len(clean_col) or 1

        # 4. Matches
        matches = body.get("matches")
        if isinstance(matches, list):
            prof_ranks = dict(
                conn.execute(
                    """
                    SELECT constructed_rank_class, constructed_rank_tier, constructed_rank_step,
                           constructed_mythic_pct, constructed_mythic_place,
                           limited_rank_class, limited_rank_tier, limited_rank_step,
                           limited_mythic_pct, limited_mythic_place
                    FROM player_profiles WHERE owner = ?
                    """,
                    (owner,),
                ).fetchone()
                or {}
            )
            for m in matches[:MAX_MATCHES_PER_SYNC]:
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("match_id") or "").strip()[:120]
                res = str(m.get("result") or "").strip().lower()
                if not mid or res not in ("win", "loss", "draw"):
                    continue
                fmt_name = str(m.get("format_name") or "").strip()[:120]
                fmt_bucket = canonical_format_bucket(fmt_name)
                ap = m.get("autopilot")
                ap_val = None if ap is None else (1 if bool(ap) else 0)
                deck_colors = "".join(
                    c
                    for c in str(m.get("deck_colors") or m.get("local_deck_colors") or "").upper()
                    if c in "WUBRG"
                )[:5]
                opp_colors = "".join(
                    c
                    for c in str(m.get("opponent_colors") or m.get("opponent_colors_seen") or "").upper()
                    if c in "WUBRG"
                )[:5]
                existing_row = conn.execute(
                    "SELECT rank_score FROM player_matches WHERE owner = ? AND match_id = ?",
                    (owner, mid),
                ).fetchone()
                existed = existing_row is not None
                existing_has_rank = bool(existing_row and float(existing_row["rank_score"] or 0.0) > 0.0)
                played_ts = _parse_iso_ts(m.get("played_at") or m.get("timestamp"))
                r_cls = str(m.get("rank_class") or "")[:32]
                r_tier = _safe_int(m.get("rank_tier"), 0)
                r_step = _safe_int(m.get("rank_step"), 0)
                r_pct = _safe_opt_float(m.get("mythic_pct"))
                r_place = _safe_opt_int(m.get("mythic_place"))
                if not r_cls and not existing_has_rank and (now - played_ts) <= 86400.0:
                    fmt_lower = fmt_name.lower()
                    if fmt_bucket == "limited" and prof_ranks.get("limited_rank_class"):
                        r_cls = str(prof_ranks["limited_rank_class"] or "")[:32]
                        r_tier = int(prof_ranks["limited_rank_tier"] or 0)
                        r_step = int(prof_ranks["limited_rank_step"] or 0)
                        r_pct = prof_ranks.get("limited_mythic_pct")
                        r_place = prof_ranks.get("limited_mythic_place")
                    elif (
                        fmt_bucket in ("standard", "historic", "alchemy", "other")
                        and ("ladder" in fmt_lower or "ranked" in fmt_lower)
                        and prof_ranks.get("constructed_rank_class")
                    ):
                        r_cls = str(prof_ranks["constructed_rank_class"] or "")[:32]
                        r_tier = int(prof_ranks["constructed_rank_tier"] or 0)
                        r_step = int(prof_ranks["constructed_rank_step"] or 0)
                        r_pct = prof_ranks.get("constructed_mythic_pct")
                        r_place = prof_ranks.get("constructed_mythic_place")
                r_score = compute_rank_score(r_cls, r_tier, r_step, r_pct, r_place) if r_cls else 0.0

                cur = conn.execute(
                    """
                    INSERT INTO player_matches (
                        owner, match_id, played_at, result, format_name, format_bucket,
                        deck_identity, deck_name, deck_colors, opponent_colors, turns,
                        autopilot, rank_class, rank_tier, rank_step, mythic_pct, mythic_place, rank_score
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(owner, match_id) DO UPDATE SET
                        format_name = CASE WHEN excluded.format_name != '' THEN excluded.format_name ELSE player_matches.format_name END,
                        format_bucket = CASE WHEN excluded.format_bucket != 'other' THEN excluded.format_bucket ELSE player_matches.format_bucket END,
                        deck_identity = CASE WHEN excluded.deck_identity != '' THEN excluded.deck_identity ELSE player_matches.deck_identity END,
                        deck_name = CASE WHEN excluded.deck_name != '' THEN excluded.deck_name ELSE player_matches.deck_name END,
                        deck_colors = CASE WHEN excluded.deck_colors != '' THEN excluded.deck_colors ELSE player_matches.deck_colors END,
                        opponent_colors = CASE WHEN excluded.opponent_colors != '' THEN excluded.opponent_colors ELSE player_matches.opponent_colors END,
                        turns = CASE WHEN excluded.turns > 0 THEN excluded.turns ELSE player_matches.turns END,
                        autopilot = COALESCE(excluded.autopilot, player_matches.autopilot),
                        rank_class = CASE WHEN excluded.rank_class != '' THEN excluded.rank_class ELSE player_matches.rank_class END,
                        rank_tier = CASE WHEN excluded.rank_tier > 0 THEN excluded.rank_tier ELSE player_matches.rank_tier END,
                        rank_step = CASE WHEN excluded.rank_class != '' THEN excluded.rank_step ELSE player_matches.rank_step END,
                        mythic_pct = COALESCE(excluded.mythic_pct, player_matches.mythic_pct),
                        mythic_place = COALESCE(excluded.mythic_place, player_matches.mythic_place),
                        rank_score = CASE WHEN excluded.rank_score > 0 THEN excluded.rank_score ELSE player_matches.rank_score END
                    """,
                    (
                        owner,
                        mid,
                        played_ts,
                        res,
                        fmt_name,
                        fmt_bucket,
                        str(m.get("deck_identity") or "").strip()[:128],
                        " ".join(str(m.get("deck_name") or "").split())[:100],
                        deck_colors,
                        opp_colors,
                        max(0, _safe_int(m.get("turns"), 0)),
                        ap_val,
                        r_cls,
                        r_tier,
                        r_step,
                        r_pct,
                        r_place,
                        r_score,
                    ),
                )
                if not existed and cur.rowcount > 0:
                    counts["matches"] += 1

        # 5. Arena decks
        decks_in = body.get("decks")
        if isinstance(decks_in, list):
            for d in decks_in[:MAX_DECKS_PER_SYNC]:
                if not isinstance(d, dict):
                    continue
                try:
                    piles = {
                        "main": _sanitize_card_entries(d.get("main") or [], max_cards=250),
                        "sideboard": _sanitize_card_entries(d.get("sideboard") or [], max_cards=100),
                        "commander": _sanitize_card_entries(d.get("commander") or [], max_cards=5),
                        "companion": _sanitize_card_entries(d.get("companion") or [], max_cards=5),
                    }
                except ValueError:
                    continue
                if not piles["main"]:
                    continue
                _upsert_deck_record(
                    conn,
                    owner,
                    name=str(d.get("name") or "Unnamed Deck"),
                    fmt=str(d.get("format") or "standard"),
                    piles=piles,
                    arena_deck_id=str(d.get("arena_deck_id") or d.get("deck_id") or "")[:120],
                    deck_identity=str(d.get("deck_identity") or d.get("identity") or "")[:128],
                    archetype=str(d.get("archetype") or ""),
                    colors=str(d.get("colors") or ""),
                    is_public=bool(d["is_public"]) if "is_public" in d else None,
                    default_public=owner_default_public,
                    source="arena",
                    clear_empty_meta=False,
                    mark_in_arena=True,
                )
                counts["decks"] += 1

        if body.get("full_arena_sync") is True:
            active_ids: set[str] = set()
            for x in (body.get("active_arena_deck_ids") or [])[:500]:
                sx = str(x or "").strip()[:120]
                if sx:
                    active_ids.add(sx)
            if isinstance(decks_in, list):
                for d in decks_in[:MAX_DECKS_PER_SYNC]:
                    if isinstance(d, dict):
                        aid_d = str(d.get("arena_deck_id") or d.get("deck_id") or "").strip()[:120]
                        if aid_d:
                            active_ids.add(aid_d)
            if active_ids:
                a_ph = ",".join("?" for _ in active_ids)
                a_tuple = tuple(active_ids)
                conn.execute(
                    f"""
                    UPDATE synced_decks
                    SET in_arena = 1
                    WHERE owner = ? AND source = 'arena' AND arena_deck_id IN ({a_ph})
                    """,
                    (owner, *a_tuple),
                )
                conn.execute(
                    f"""
                    UPDATE synced_decks
                    SET in_arena = 0
                    WHERE owner = ?
                      AND source = 'arena'
                      AND arena_deck_id != ''
                      AND sync_to_arena_status != 'pending'
                      AND arena_deck_id NOT IN ({a_ph})
                    """,
                    (owner, *a_tuple),
                )

        refresh_owner_deck_stats(conn, owner)

        pending_rows = conn.execute(
            "SELECT * FROM synced_decks WHERE owner = ? AND sync_to_arena_status = 'pending' ORDER BY sync_requested_at ASC",
            (owner,),
        ).fetchall()
        pending = [_deck_row_to_dict(r) for r in pending_rows]
        is_patron_flag = bool(prof.get("is_patron"))
        effective_replay_mode = normalize_replay_mode(prof.get("replay_mode"), is_patron=is_patron_flag)

    if counts["matches"] > 0 or counts["decks"] > 0 or isinstance(body.get("ranks"), dict):
        _notify_discord_feed()
    return JSONResponse(
        {
            "ok": True,
            "synced": counts,
            "pending_arena_decks": pending,
            "is_patron": is_patron_flag,
            "replay_mode": effective_replay_mode,
        }
    )


@router.get("/v1/sync/pending-decks")
async def api_pending_decks(request: Request):
    auth = await resolve_auth(request, required=True)
    with _get_db().get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM synced_decks WHERE owner = ? AND sync_to_arena_status = 'pending' ORDER BY sync_requested_at ASC",
            (auth["owner"],),
        ).fetchall()
        decks = [_deck_row_to_dict(r) for r in rows]
    return JSONResponse({"ok": True, "decks": decks}, headers={"Cache-Control": "no-store"})


@router.post("/v1/sync/pending-decks/{deck_id}/ack")
async def api_ack_pending_deck(request: Request, deck_id: str):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    try:
        body = await request.json()
    except Exception:
        body = {}
    status = str((body or {}).get("status") or "synced").strip().lower()
    if status not in ("synced", "failed"):
        raise HTTPException(422, "status must be 'synced' or 'failed'")
    arena_deck_id = str((body or {}).get("arena_deck_id") or "").strip()[:120]
    error = str((body or {}).get("error") or "").strip()[:300]
    now = time.time()
    with _get_db().get_db() as conn:
        cur = conn.execute(
            """
            UPDATE synced_decks
            SET sync_to_arena_status = ?,
                sync_to_arena_error = ?,
                arena_deck_id = CASE WHEN ? != '' THEN ? ELSE arena_deck_id END,
                updated_at = ?
            WHERE id = ? AND owner = ?
            """,
            (status, error, arena_deck_id, arena_deck_id, now, deck_id, auth["owner"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Deck not found")
    return JSONResponse({"ok": True, "status": status})


@router.get("/v1/meta/banlists")
async def api_meta_banlists():
    return JSONResponse(
        deck_rules.get_banlists_payload(),
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/v1/decks")
async def api_my_decks(request: Request):
    auth = await resolve_auth(request, required=True)
    with _get_db().get_db() as conn:
        prof = conn.execute(
            "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
            (auth["owner"],),
        ).fetchone()
        collection = json.loads(prof["collection_json"] or "{}") if prof else {}
        wildcards = json.loads(prof["wildcards_json"] or "{}") if prof else {}
        rows = conn.execute(
            "SELECT * FROM synced_decks WHERE owner = ? ORDER BY updated_at DESC",
            (auth["owner"],),
        ).fetchall()
        names = {
            c.get("name", "")
            for r in rows
            for pile in ("main_json", "sideboard_json", "commander_json", "companion_json")
            for c in json.loads(r[pile] or "[]")
            if isinstance(c, dict)
        }
        rarities = _catalog_rarities_for_cards(conn, names)
        catalog_by_name = _catalog_by_name(conn)
        canon_by_hash, comm_by_hash = _batch_canonical_and_community_meta(
            conn, rows, viewer_owner=auth["owner"]
        )
        decks = []
        for r in rows:
            rf, rev_prog = _recent_form_and_lineage(
                conn, auth["owner"], str(r["id"]), str(r["deck_identity"] or "")
            )
            decks.append(
                _deck_row_to_dict(
                    r,
                    collection=collection,
                    wildcards=wildcards,
                    catalog_rarities=rarities,
                    catalog_by_name=catalog_by_name,
                    recent_form=rf,
                    revision_progression=rev_prog,
                    canonical_info=canon_by_hash.get(_deck_row_list_hash(r)),
                    community_summary=comm_by_hash.get(_deck_row_list_hash(r)),
                )
            )
        decks, deck_counts, banlist_alerts = _classify_and_sort_owner_decks(
            decks, catalog_by_name=catalog_by_name
        )
    return JSONResponse(
        {
            "ok": True,
            "decks": decks,
            "deck_counts": deck_counts,
            "banlist_alerts": banlist_alerts,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/v1/decks")
async def api_create_deck(request: Request):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be a JSON object")

    try:
        if body.get("import_text"):
            piles = parse_arena_deck_text(str(body.get("import_text") or ""))
        else:
            piles = {
                "main": _sanitize_card_entries(body.get("main") or [], max_cards=250),
                "sideboard": _sanitize_card_entries(body.get("sideboard") or [], max_cards=100),
                "commander": _sanitize_card_entries(body.get("commander") or [], max_cards=5),
                "companion": _sanitize_card_entries(body.get("companion") or [], max_cards=5),
            }
            if not piles["main"]:
                raise ValueError("Main deck cannot be empty")
    except ValueError as exc:
        raise HTTPException(422, str(exc))

    name = str(body.get("name") or "New Deck").strip()
    fmt = str(body.get("format") or "standard").strip()
    with _get_db().get_db() as conn:
        new_id = _upsert_deck_record(
            conn,
            auth["owner"],
            name=name,
            fmt=fmt,
            piles=piles,
            archetype=str(body.get("archetype") or ""),
            colors=str(body.get("colors") or ""),
            description=str(body.get("description") or ""),
            is_public=bool(body.get("is_public", False)),
            source="web_builder",
            queue_for_arena=bool(body.get("queue_for_arena", False)),
        )
        refresh_owner_deck_stats(conn, auth["owner"])
        row = conn.execute("SELECT * FROM synced_decks WHERE id = ?", (new_id,)).fetchone()
        prof = conn.execute(
            "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
            (auth["owner"],),
        ).fetchone()
        collection = json.loads(prof["collection_json"] or "{}") if prof else {}
        wildcards = json.loads(prof["wildcards_json"] or "{}") if prof else {}
        canon_by_hash, comm_by_hash = _batch_canonical_and_community_meta(
            conn, [row], viewer_owner=auth["owner"]
        )
        catalog_by_name = _catalog_by_name(conn)
        rf, rev_prog = _recent_form_and_lineage(
            conn, auth["owner"], str(row["id"]), str(row["deck_identity"] or "")
        )
        lh = _deck_row_list_hash(row)
        deck = _deck_row_to_dict(
            row,
            collection=collection,
            wildcards=wildcards,
            catalog_by_name=catalog_by_name,
            recent_form=rf,
            revision_progression=rev_prog,
            canonical_info=canon_by_hash.get(lh),
            community_summary=comm_by_hash.get(lh),
        )
    if deck.get("is_public"):
        _notify_discord_feed()
    return JSONResponse({"ok": True, "deck": deck}, status_code=201)


@router.post("/v1/decks/brew")
async def api_brew_deck(request: Request):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    _check_deck_ai_rate_limit(auth["owner"])
    try:
        raw_body = await request.body()
        body = json.loads(raw_body) if raw_body.strip() else {}
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be a JSON object")

    raw_seeds = body.get("seed_cards") if "seed_cards" in body else body.get("seeds")
    if raw_seeds is None:
        seed_cards: list[Any] = []
    elif isinstance(raw_seeds, list):
        seed_cards = raw_seeds
    elif isinstance(raw_seeds, str):
        seed_cards = [s.strip() for s in raw_seeds.split(",") if s.strip()]
    else:
        raise HTTPException(422, "seed_cards must be a list of card names or entries")

    fmt_name = str(body.get("format") or body.get("format_name") or "standard").strip()
    wildcard_budget = body.get("wildcard_budget", "owned_only")
    archetype_hint = str(body.get("archetype_hint") or body.get("archetype") or "").strip()[:200]

    with _get_db().get_db() as conn:
        prof = conn.execute(
            "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
            (auth["owner"],),
        ).fetchone()
        collection = json.loads(prof["collection_json"] or "{}") if prof else {}
        wildcards = json.loads(prof["wildcards_json"] or "{}") if prof else {}
        catalog_by_name = _catalog_by_name(conn)

    result = await _run_deck_ai_sync(
        deck_rules.brew_deck_web,
        seed_cards,
        format_name=fmt_name,
        wildcard_budget=wildcard_budget,
        archetype_hint=archetype_hint,
        collection=collection,
        wildcards=wildcards,
        catalog_by_name=catalog_by_name,
    )
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.patch("/v1/decks/{deck_id}")
async def api_update_deck(request: Request, deck_id: str):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be a JSON object")

    with _get_db().get_db() as conn:
        existing = conn.execute(
            "SELECT * FROM synced_decks WHERE id = ? AND owner = ?", (deck_id, auth["owner"])
        ).fetchone()
        if existing is None:
            raise HTTPException(404, "Deck not found")
        try:
            if body.get("import_text"):
                piles = parse_arena_deck_text(str(body.get("import_text") or ""))
            elif any(k in body for k in ("main", "sideboard", "commander", "companion")):
                piles = {
                    "main": _sanitize_card_entries(
                        body.get("main", json.loads(existing["main_json"] or "[]")), max_cards=250
                    ),
                    "sideboard": _sanitize_card_entries(
                        body.get("sideboard", json.loads(existing["sideboard_json"] or "[]")),
                        max_cards=100,
                    ),
                    "commander": _sanitize_card_entries(
                        body.get("commander", json.loads(existing["commander_json"] or "[]")),
                        max_cards=5,
                    ),
                    "companion": _sanitize_card_entries(
                        body.get("companion", json.loads(existing["companion_json"] or "[]")),
                        max_cards=5,
                    ),
                }
                if not piles["main"]:
                    raise ValueError("Main deck cannot be empty")
            else:
                piles = {
                    "main": json.loads(existing["main_json"] or "[]"),
                    "sideboard": json.loads(existing["sideboard_json"] or "[]"),
                    "commander": json.loads(existing["commander_json"] or "[]"),
                    "companion": json.loads(existing["companion_json"] or "[]"),
                }
        except ValueError as exc:
            raise HTTPException(422, str(exc))

        old_name = str(existing["name"] or "").strip()
        old_ident = str(existing["deck_identity"] or "").strip()
        if "name" in body:
            next_name = " ".join(str(body.get("name") or "").split())[:100]
            if not next_name:
                raise HTTPException(422, "Deck name cannot be empty.")
        else:
            next_name = old_name

        _upsert_deck_record(
            conn,
            auth["owner"],
            deck_id=deck_id,
            name=next_name,
            fmt=str(body.get("format", existing["format"])),
            piles=piles,
            archetype=str(body.get("archetype", existing["archetype"])),
            colors=str(body.get("colors", existing["colors"])),
            description=str(body.get("description", existing["description"])),
            is_public=bool(body.get("is_public", existing["is_public"])),
            source=str(existing["source"] or "arena"),
            queue_for_arena=bool(body.get("queue_for_arena", False)),
        )
        if "name" in body and next_name != old_name:
            if old_ident:
                conn.execute(
                    "UPDATE player_matches SET deck_name = ? WHERE owner = ? AND deck_identity = ?",
                    (next_name, auth["owner"], old_ident),
                )
            if old_name:
                sibling_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM synced_decks WHERE owner = ? AND id != ? AND lower(trim(name)) = lower(trim(?))",
                        (auth["owner"], deck_id, old_name),
                    ).fetchone()[0]
                )
                if sibling_count == 0:
                    conn.execute(
                        "UPDATE player_matches SET deck_name = ? WHERE owner = ? AND deck_identity = '' AND lower(trim(deck_name)) = lower(trim(?))",
                        (next_name, auth["owner"], old_name),
                    )
        refresh_owner_deck_stats(conn, auth["owner"])
        row = conn.execute("SELECT * FROM synced_decks WHERE id = ?", (deck_id,)).fetchone()
        new_ident = str(row["deck_identity"] or "").strip()
        if new_ident != old_ident:
            _record_deck_revision(
                conn,
                auth["owner"],
                deck_id,
                old_ident,
                new_ident,
                changes_summary="Deck list updated" if next_name == old_name else f"Updated {next_name}",
            )
        lh = _deck_row_list_hash(row)
        if "name" in body and next_name != old_name and lh:
            c_row = conn.execute(
                "SELECT creator_owner FROM canonical_decks WHERE list_hash = ?", (lh,)
            ).fetchone()
            if c_row is not None and str(c_row["creator_owner"] or "") == auth["owner"]:
                conn.execute(
                    "UPDATE canonical_decks SET canonical_name = ?, updated_at = ? WHERE list_hash = ?",
                    (next_name, time.time(), lh),
                )
        prof = conn.execute(
            "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
            (auth["owner"],),
        ).fetchone()
        collection = json.loads(prof["collection_json"] or "{}") if prof else {}
        wildcards = json.loads(prof["wildcards_json"] or "{}") if prof else {}
        catalog_by_name = _catalog_by_name(conn)
        rf, rev_prog = _recent_form_and_lineage(conn, auth["owner"], deck_id, new_ident)
        canon_by_hash, comm_by_hash = _batch_canonical_and_community_meta(
            conn, [row], viewer_owner=auth["owner"]
        )
        deck = _deck_row_to_dict(
            row,
            collection=collection,
            wildcards=wildcards,
            catalog_by_name=catalog_by_name,
            recent_form=rf,
            revision_progression=rev_prog,
            canonical_info=canon_by_hash.get(lh),
            community_summary=comm_by_hash.get(lh),
        )
    if deck.get("is_public") or bool(existing["is_public"]):
        _notify_discord_feed()
    return JSONResponse({"ok": True, "deck": deck})


@router.delete("/v1/decks/{deck_id}")
async def api_delete_deck(request: Request, deck_id: str):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    with _get_db().get_db() as conn:
        cur = conn.execute("DELETE FROM synced_decks WHERE id = ? AND owner = ?", (deck_id, auth["owner"]))
        if cur.rowcount == 0:
            raise HTTPException(404, "Deck not found")
    _notify_discord_feed()
    return JSONResponse({"ok": True})


@router.post("/v1/decks/{deck_id}/clone")
async def api_clone_deck(request: Request, deck_id: str):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    queue = False
    try:
        body = await request.json()
        if isinstance(body, dict):
            queue = bool(body.get("queue_for_arena", False))
    except Exception:
        pass
    with _get_db().get_db() as conn:
        src = conn.execute(
            """
            SELECT d.*, COALESCE(p.leaderboard_opt_in, 1) AS author_opt_in
            FROM synced_decks d
            LEFT JOIN player_profiles p ON p.owner = d.owner
            WHERE d.id = ?
            """,
            (deck_id,),
        ).fetchone()
        if src is None:
            raise HTTPException(404, "Deck not found")
        src_owner = str(src["owner"] or "")
        public_ok = bool(src["is_public"]) and (src_owner.startswith("source:") or bool(src["author_opt_in"]))
        if not public_ok and src_owner != auth["owner"]:
            raise HTTPException(404, "Deck not found")
        piles = {
            "main": json.loads(src["main_json"] or "[]"),
            "sideboard": json.loads(src["sideboard_json"] or "[]"),
            "commander": json.loads(src["commander_json"] or "[]"),
            "companion": json.loads(src["companion_json"] or "[]"),
        }
        src_lh = _deck_row_list_hash(src)
        canon_row = (
            conn.execute(
                "SELECT canonical_name FROM canonical_decks WHERE list_hash = ?", (src_lh,)
            ).fetchone()
            if src_lh
            else None
        )
        base_name = (
            str(canon_row["canonical_name"] or "").strip()
            if canon_row is not None
            else str(src["name"] or "")
        ) or str(src["name"] or "Deck")
        new_id = _upsert_deck_record(
            conn,
            auth["owner"],
            name=f"{base_name} (Copy)" if src["owner"] == auth["owner"] else base_name,
            fmt=src["format"],
            piles=piles,
            archetype=src["archetype"],
            colors=src["colors"],
            description=src["description"],
            is_public=False,
            source="cloned",
            parent_deck_id=src["id"],
            queue_for_arena=queue,
        )
        row = conn.execute("SELECT * FROM synced_decks WHERE id = ?", (new_id,)).fetchone()
        prof = conn.execute(
            "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
            (auth["owner"],),
        ).fetchone()
        collection = json.loads(prof["collection_json"] or "{}") if prof else {}
        wildcards = json.loads(prof["wildcards_json"] or "{}") if prof else {}
        canon_by_hash, comm_by_hash = _batch_canonical_and_community_meta(
            conn, [row], viewer_owner=auth["owner"]
        )
        catalog_by_name = _catalog_by_name(conn)
        rf, rev_prog = _recent_form_and_lineage(
            conn, auth["owner"], str(row["id"]), str(row["deck_identity"] or "")
        )
        lh = _deck_row_list_hash(row)
        deck = _deck_row_to_dict(
            row,
            collection=collection,
            wildcards=wildcards,
            catalog_by_name=catalog_by_name,
            recent_form=rf,
            revision_progression=rev_prog,
            canonical_info=canon_by_hash.get(lh),
            community_summary=comm_by_hash.get(lh),
        )
    if deck.get("is_public"):
        _notify_discord_feed()
    return JSONResponse({"ok": True, "deck": deck}, status_code=201)


@router.post("/v1/decks/{deck_id}/queue-arena")
async def api_queue_deck_for_arena(request: Request, deck_id: str):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    now = time.time()
    with _get_db().get_db() as conn:
        cur = conn.execute(
            """
            UPDATE synced_decks
            SET sync_to_arena_status = 'pending', sync_to_arena_error = '',
                sync_requested_at = ?, updated_at = ?
            WHERE id = ? AND owner = ?
            """,
            (now, now, deck_id, auth["owner"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Deck not found")
    return JSONResponse({"ok": True, "status": "pending"})


@router.post("/v1/decks/{deck_id}/modifications")
async def api_deck_modifications(request: Request, deck_id: str):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    _check_deck_ai_rate_limit(auth["owner"])
    try:
        raw_body = await request.body()
        body = json.loads(raw_body) if raw_body.strip() else {}
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be a JSON object")

    with _get_db().get_db() as conn:
        row = conn.execute(
            "SELECT * FROM synced_decks WHERE id = ? AND owner = ?",
            (deck_id, auth["owner"]),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Deck not found")
        prof = conn.execute(
            "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
            (auth["owner"],),
        ).fetchone()
        collection = json.loads(prof["collection_json"] or "{}") if prof else {}
        wildcards = json.loads(prof["wildcards_json"] or "{}") if prof else {}
        catalog_by_name = _catalog_by_name(conn)

        revs = conn.execute(
            "SELECT old_identity, new_identity FROM deck_revisions WHERE owner = ? AND deck_id = ?",
            (auth["owner"], deck_id),
        ).fetchall()
        cur_ident = str(row["deck_identity"] or "").strip()
        all_idents = (
            {cur_ident}
            | {str(r["old_identity"] or "").strip() for r in revs}
            | {str(r["new_identity"] or "").strip() for r in revs}
        )
        all_idents.discard("")
        deck_name_lc = str(row["name"] or "").strip().lower()
        loss_rows = conn.execute(
            """
            SELECT match_id, format_name, opponent_colors, turns, deck_identity, deck_name
            FROM player_matches
            WHERE owner = ? AND lower(result) = 'loss'
            ORDER BY played_at DESC, id DESC
            LIMIT 50
            """,
            (auth["owner"],),
        ).fetchall()
        recent_losses: list[dict[str, Any]] = []
        for lr in loss_rows:
            m_ident = str(lr["deck_identity"] or "").strip()
            m_name = str(lr["deck_name"] or "").strip().lower()
            if (m_ident and m_ident in all_idents) or (not m_ident and deck_name_lc and m_name == deck_name_lc):
                recent_losses.append(
                    {
                        "match_id": lr["match_id"],
                        "format_name": lr["format_name"] or "",
                        "opponent_colors": lr["opponent_colors"] or "",
                        "turns": int(lr["turns"] or 0),
                    }
                )
                if len(recent_losses) >= 5:
                    break

        deck_obj = {
            "id": row["id"],
            "name": row["name"],
            "format": row["format"],
            "main": json.loads(row["main_json"] or "[]"),
            "sideboard": json.loads(row["sideboard_json"] or "[]"),
            "commander": json.loads(row["commander_json"] or "[]"),
            "companion": json.loads(row["companion_json"] or "[]"),
        }

    fmt_name = str(body.get("format") or body.get("format_name") or row["format"] or "").strip()
    goal = str(body.get("goal") or "").strip()[:300]
    owned_only = bool(body.get("owned_only", True))

    result = await _run_deck_ai_sync(
        deck_rules.tune_deck_web,
        deck_obj,
        format_name=fmt_name,
        goal=goal,
        owned_only=owned_only,
        collection=collection,
        wildcards=wildcards,
        recent_losses=recent_losses,
        catalog_by_name=catalog_by_name,
    )
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/v1/decks/{deck_id}/modifications/apply")
async def api_apply_deck_modifications(request: Request, deck_id: str):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be a JSON object")

    raw_changes = body.get("changes")
    if not isinstance(raw_changes, list):
        raise HTTPException(422, "changes must be a list")
    if len(raw_changes) > 50:
        raise HTTPException(422, "Too many modification changes in a single request (max 50)")
    checked_changes = [c for c in raw_changes if isinstance(c, dict) and c.get("checked", True)]
    if not checked_changes:
        raise HTTPException(422, "At least one checked change is required")

    with _get_db().get_db() as conn:
        existing = conn.execute(
            "SELECT * FROM synced_decks WHERE id = ? AND owner = ?",
            (deck_id, auth["owner"]),
        ).fetchone()
        if existing is None:
            raise HTTPException(404, "Deck not found")

        old_ident = str(existing["deck_identity"] or "").strip()
        old_piles = {
            "main": json.loads(existing["main_json"] or "[]"),
            "sideboard": json.loads(existing["sideboard_json"] or "[]"),
            "commander": json.loads(existing["commander_json"] or "[]"),
            "companion": json.loads(existing["companion_json"] or "[]"),
        }
        try:
            updated_piles = deck_rules.apply_modification_changes_web(old_piles, checked_changes)
            sanitized_piles = {
                "main": _sanitize_card_entries(updated_piles.get("main") or [], max_cards=250),
                "sideboard": _sanitize_card_entries(updated_piles.get("sideboard") or [], max_cards=100),
                "commander": _sanitize_card_entries(updated_piles.get("commander") or [], max_cards=5),
                "companion": _sanitize_card_entries(updated_piles.get("companion") or [], max_cards=5),
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        if not sanitized_piles.get("main"):
            raise HTTPException(422, "Main deck cannot be empty after applying changes")

        target_fmt = str(body.get("format") or existing["format"] or "standard")
        fmt_key = deck_rules.canonical_format(target_fmt)
        catalog_by_name = _catalog_by_name(conn)
        catalog_idx = deck_rules._index_catalog(catalog_by_name)
        for ch in checked_changes:
            kind = str(ch.get("kind") or "").strip().lower()
            if kind in ("add", "swap", "swap_commander"):
                add_name = str(ch.get("add_card") or "").strip()
                norm_add = deck_rules.normalize_card_name(add_name)
                meta = catalog_idx.get(norm_add)
                if not deck_rules._card_allowed_in_format(
                    norm_add, meta, fmt_key, as_commander=(kind == "swap_commander")
                ):
                    raise HTTPException(
                        422, f"{add_name or norm_add} is not legal in {deck_rules.format_display_name(fmt_key)}"
                    )

        prof = conn.execute(
            "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
            (auth["owner"],),
        ).fetchone()
        collection = json.loads(prof["collection_json"] or "{}") if prof else {}
        wildcards = json.loads(prof["wildcards_json"] or "{}") if prof else {}

        # Require explicit wildcard confirmation when newly added cards exceed synced collection.
        if collection and not bool(body.get("confirm_wildcards")):
            owned_by_norm = deck_rules._normalize_collection_web(collection, catalog_idx)
            old_counts: Counter[str] = Counter()
            new_counts: Counter[str] = Counter()
            for p_name in ("commander", "main", "sideboard", "companion"):
                for entry in old_piles.get(p_name) or []:
                    old_counts[deck_rules.normalize_card_name(entry.get("name") or "")] += int(
                        entry.get("count") or 0
                    )
                for entry in sanitized_piles.get(p_name) or []:
                    new_counts[deck_rules.normalize_card_name(entry.get("name") or "")] += int(
                        entry.get("count") or 0
                    )
            for norm, new_qty in new_counts.items():
                if not norm or new_qty <= old_counts.get(norm, 0):
                    continue
                meta = catalog_idx.get(norm)
                if deck_rules._is_basic_land_web(norm, meta):
                    continue
                owned_qty = owned_by_norm.get(norm, 0)
                if new_qty > max(old_counts.get(norm, 0), owned_qty):
                    raise HTTPException(
                        422,
                        "Wildcard confirmation required for unowned card changes (pass confirm_wildcards=true).",
                    )

        _upsert_deck_record(
            conn,
            auth["owner"],
            deck_id=deck_id,
            arena_deck_id=str(existing["arena_deck_id"] or ""),
            name=str(existing["name"] or ""),
            fmt=target_fmt,
            piles=sanitized_piles,
            archetype=str(existing["archetype"] or ""),
            colors=str(existing["colors"] or ""),
            description=str(existing["description"] or ""),
            is_public=bool(existing["is_public"]),
            source=str(existing["source"] or "arena"),
            queue_for_arena=bool(body.get("queue_for_arena", True)),
            clear_empty_meta=False,
        )

        summary_parts: list[str] = []
        for ch in checked_changes[:5]:
            kind = str(ch.get("kind") or "").strip().lower()
            cut_c = str(ch.get("cut_card") or "").strip()
            add_c = str(ch.get("add_card") or "").strip()
            if kind == "swap_commander" and add_c:
                summary_parts.append(f"Commander: {cut_c} -> {add_c}" if cut_c else f"Commander -> {add_c}")
            elif kind == "swap" and cut_c and add_c:
                summary_parts.append(f"-{cut_c} / +{add_c}")
            elif kind == "cut" and cut_c:
                summary_parts.append(f"-{cut_c}")
            elif kind == "add" and add_c:
                summary_parts.append(f"+{add_c}")
        changes_summary = "; ".join(summary_parts) or f"Applied {len(checked_changes)} change(s)"

        updated_row = conn.execute("SELECT * FROM synced_decks WHERE id = ?", (deck_id,)).fetchone()
        new_ident = str(updated_row["deck_identity"] or "").strip()
        _record_deck_revision(
            conn,
            auth["owner"],
            deck_id,
            old_ident,
            new_ident,
            changes_summary=changes_summary,
        )
        refresh_owner_deck_stats(conn, auth["owner"])
        row = conn.execute("SELECT * FROM synced_decks WHERE id = ?", (deck_id,)).fetchone()
        rf, rev_prog = _recent_form_and_lineage(conn, auth["owner"], deck_id, new_ident)
        canon_by_hash, comm_by_hash = _batch_canonical_and_community_meta(
            conn, [row], viewer_owner=auth["owner"]
        )
        lh = _deck_row_list_hash(row)
        deck = _deck_row_to_dict(
            row,
            collection=collection,
            wildcards=wildcards,
            catalog_by_name=catalog_by_name,
            recent_form=rf,
            revision_progression=rev_prog,
            canonical_info=canon_by_hash.get(lh),
            community_summary=comm_by_hash.get(lh),
        )
    if deck.get("is_public"):
        _notify_discord_feed()
    return JSONResponse({"ok": True, "deck": deck, "applied_count": len(checked_changes)})


@router.post("/v1/decks/{deck_id}/adapt")
async def api_adapt_deck(request: Request, deck_id: str):
    auth = await resolve_auth(request, required=True, check_csrf=True)
    _check_deck_ai_rate_limit(auth["owner"])
    try:
        raw_body = await request.body()
        body = json.loads(raw_body) if raw_body.strip() else {}
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be a JSON object")

    with _get_db().get_db() as conn:
        src = conn.execute(
            """
            SELECT d.*, COALESCE(p.leaderboard_opt_in, 1) AS author_opt_in
            FROM synced_decks d
            LEFT JOIN player_profiles p ON p.owner = d.owner
            WHERE d.id = ?
            """,
            (deck_id,),
        ).fetchone()
        if src is None:
            raise HTTPException(404, "Deck not found")
        src_owner = str(src["owner"] or "")
        public_ok = bool(src["is_public"]) and (src_owner.startswith("source:") or bool(src["author_opt_in"]))
        if not public_ok and src_owner != auth["owner"]:
            raise HTTPException(404, "Deck not found")

        prof = conn.execute(
            "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
            (auth["owner"],),
        ).fetchone()
        collection = json.loads(prof["collection_json"] or "{}") if prof else {}
        wildcards = json.loads(prof["wildcards_json"] or "{}") if prof else {}
        catalog_by_name = _catalog_by_name(conn)

        deck_obj = {
            "id": src["id"],
            "name": src["name"],
            "format": src["format"],
            "main": json.loads(src["main_json"] or "[]"),
            "sideboard": json.loads(src["sideboard_json"] or "[]"),
            "commander": json.loads(src["commander_json"] or "[]"),
            "companion": json.loads(src["companion_json"] or "[]"),
        }

    fmt_name = str(body.get("format") or body.get("format_name") or src["format"] or "").strip()
    result = await _run_deck_ai_sync(
        deck_rules.adapt_deck_web,
        deck_obj,
        format_name=fmt_name,
        collection=collection,
        wildcards=wildcards,
        catalog_by_name=catalog_by_name,
    )
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/v1/decks/discover")
async def api_discover_decks(
    request: Request,
    fmt: str = Query(default="all", alias="format"),
    craftability: str = Query(default="all"),
    sort: str = Query(default="winrate"),
    q: str = Query(default=""),
    limit: int = Query(default=60, ge=1, le=250),
):
    auth = await resolve_auth(request, required=False)
    fmt_clean = fmt.strip().lower()
    craft_filter = craftability.strip().lower()
    sort_key = sort.strip().lower()
    query_text = q.strip().casefold()

    with _get_db().get_db() as conn:
        collection: dict[str, int] = {}
        wildcards: dict[str, int] = {}
        if auth:
            prof = conn.execute(
                "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
                (auth["owner"],),
            ).fetchone()
            if prof:
                collection = json.loads(prof["collection_json"] or "{}")
                wildcards = json.loads(prof["wildcards_json"] or "{}")

        sql = """
            SELECT d.*, COALESCE(p.display_name, '') AS author_name,
                   COALESCE(p.is_patron, 0) AS author_is_patron
            FROM synced_decks d
            LEFT JOIN player_profiles p ON p.owner = d.owner
            WHERE d.is_public = 1
              AND (d.owner LIKE 'source:%' OR COALESCE(p.leaderboard_opt_in, 1) = 1)
        """
        params: list[Any] = []
        if fmt_clean and fmt_clean != "all":
            sql += " AND lower(d.format) = ?"
            params.append(fmt_clean)
        rows = conn.execute(sql, params).fetchall()

        names = {
            c.get("name", "")
            for r in rows
            for pile in ("main_json", "sideboard_json", "commander_json", "companion_json")
            for c in json.loads(r[pile] or "[]")
            if isinstance(c, dict)
        }
        rarities = _catalog_rarities_for_cards(conn, names)
        catalog_by_name = _catalog_by_name(conn)
        canon_by_hash, comm_by_hash = _batch_canonical_and_community_meta(
            conn, rows, viewer_owner=auth["owner"] if auth else None
        )

        items: list[dict[str, Any]] = []
        for r in rows:
            author_display = r["author_name"] or anonymous_handle(r["owner"])
            is_src = str(r["owner"] or "").startswith("source:")
            lh = _deck_row_list_hash(r)
            deck = _deck_row_to_dict(
                r,
                collection=collection if auth else None,
                wildcards=wildcards if auth else None,
                catalog_rarities=rarities,
                catalog_by_name=catalog_by_name,
                author_name=author_display,
                author_is_patron=bool(r["author_is_patron"]),
                canonical_info=canon_by_hash.get(lh),
                community_summary=comm_by_hash.get(lh),
            )
            deck["is_source"] = is_src
            deck["author_profile_url"] = "" if is_src else f"/players/{quote(author_display, safe='')}"
            if query_text:
                hay = f"{deck['name']} {deck['archetype']} {deck['author_name']}".casefold()
                if query_text not in hay:
                    continue
            if auth and craft_filter in ("owned", "affordable", "close"):
                cinfo = deck.get("craftability") or {}
                if not cinfo.get(craft_filter):
                    continue
            items.append(deck)

    def _sort_val(d: dict[str, Any]) -> tuple:
        if sort_key == "wildcards":
            cinfo = d.get("craftability") or {}
            return (
                0 if cinfo.get("owned") else (1 if cinfo.get("affordable") else 2),
                cinfo.get("extra_wildcards_needed", 999),
                -(d["games"]),
            )
        if sort_key == "games":
            return (-d["games"], -(d["win_rate"] or 0.0))
        if sort_key == "newest":
            return (-d["updated_at"], -d["games"])
        # winrate (20+ games prioritized, then raw WR)
        qualified = 0 if d["games"] >= 5 else 1
        return (qualified, -(d["win_rate"] or -1.0), -d["games"], -d["updated_at"])

    items.sort(key=_sort_val)
    return JSONResponse({"ok": True, "decks": items[:limit], "authenticated": auth is not None})


@router.get("/v1/cards/search")
async def api_card_search(q: str = Query(default=""), limit: int = Query(default=20, ge=1, le=50)):
    query = q.strip()
    if len(query) < 2:
        return JSONResponse({"ok": True, "cards": []})
    like = f"%{query}%"
    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    for land in sorted(BASIC_LANDS):
        if query.casefold() in land.casefold():
            seen.add(_name_key(land))
            results.append({"name": land, "rarity": "common", "grp_id": 0})

    with _get_db().get_db() as conn:
        rows = conn.execute(
            "SELECT name, rarity, grp_id FROM card_catalog_cache WHERE name LIKE ? ORDER BY length(name) ASC, name ASC LIMIT ?",
            (like, limit),
        ).fetchall()
        for r in rows:
            k = _name_key(r["name"])
            if k not in seen:
                seen.add(k)
                results.append(
                    {"name": r["name"], "rarity": r["rarity"] or "", "grp_id": int(r["grp_id"] or 0)}
                )
        if len(results) < limit:
            cf_rows = conn.execute(
                "SELECT DISTINCT name FROM card_facts WHERE name LIKE ? ORDER BY length(name) ASC LIMIT ?",
                (like, limit - len(results)),
            ).fetchall()
            for r in cf_rows:
                k = _name_key(r["name"])
                if k not in seen and r["name"]:
                    seen.add(k)
                    results.append({"name": r["name"], "rarity": "", "grp_id": 0})

    return JSONResponse({"ok": True, "cards": results[:limit]})


def compute_leaderboard_entries(
    conn,
    *,
    tab: str = "rank",
    fmt: str = "all",
    mode: str = "all",
    window: str = "30d",
    limit: int = 50,
    auth_owner: Optional[str] = None,
    include_owner: bool = False,
) -> dict[str, Any]:
    """Compute public-safe leaderboard rows (and optional caller standing)."""
    tab_clean = tab.strip().lower()
    if tab_clean not in ("rank", "winrate", "decks"):
        tab_clean = "rank"
    fmt_clean = fmt.strip().lower()
    if fmt_clean not in ("all", *FORMAT_BUCKETS):
        fmt_clean = "all"
    mode_clean = mode.strip().lower()
    if mode_clean not in ("all", "autopilot", "manual"):
        mode_clean = "all"
    win_clean = window.strip().lower()
    since = 0.0
    if win_clean == "7d":
        since = time.time() - 7 * 86400.0
    elif win_clean == "30d":
        since = time.time() - 30 * 86400.0
    else:
        win_clean = "all"

    entries: list[dict[str, Any]] = []
    my_standing: Optional[dict[str, Any]] = None

    if tab_clean == "decks":
        sql = """
            SELECT d.*, COALESCE(p.display_name, '') AS author_name,
                   COALESCE(p.is_patron, 0) AS author_is_patron
            FROM synced_decks d
            LEFT JOIN player_profiles p ON p.owner = d.owner
            WHERE d.is_public = 1
              AND (d.wins + d.losses) > 0
              AND (d.owner LIKE 'source:%' OR COALESCE(p.leaderboard_opt_in, 1) = 1)
        """
        params: list[Any] = []
        if fmt_clean != "all":
            sql += " AND lower(d.format) = ?"
            params.append(fmt_clean)
        rows = conn.execute(sql, params).fetchall()
        collection: dict[str, int] = {}
        wildcards: dict[str, int] = {}
        if auth_owner:
            prof = conn.execute(
                "SELECT collection_json, wildcards_json FROM player_profiles WHERE owner = ?",
                (auth_owner,),
            ).fetchone()
            if prof:
                collection = json.loads(prof["collection_json"] or "{}")
                wildcards = json.loads(prof["wildcards_json"] or "{}")
        names = {
            c.get("name", "")
            for r in rows
            for pile in ("main_json", "sideboard_json", "commander_json", "companion_json")
            for c in json.loads(r[pile] or "[]")
            if isinstance(c, dict)
        }
        rarities = _catalog_rarities_for_cards(conn, names)
        catalog_by_name = _catalog_by_name(conn)
        for r in rows:
            author_display = r["author_name"] or anonymous_handle(r["owner"])
            is_src = str(r["owner"] or "").startswith("source:")
            d = _deck_row_to_dict(
                r,
                collection=collection if auth_owner else None,
                wildcards=wildcards if auth_owner else None,
                catalog_rarities=rarities,
                catalog_by_name=catalog_by_name,
                author_name=author_display,
                author_is_patron=bool(r["author_is_patron"]),
            )
            d["is_source"] = is_src
            d["author_profile_url"] = "" if is_src else f"/players/{quote(author_display, safe='')}"
            if mode_clean == "autopilot":
                g = d["autopilot_games"]
                w = d["autopilot_wins"]
                l = d["autopilot_losses"]
                wr = d["autopilot_win_rate"]
            elif mode_clean == "manual":
                w = max(0, d["wins"] - d["autopilot_wins"])
                l = max(0, d["losses"] - d["autopilot_losses"])
                g = w + l
                wr = round(w / g, 4) if g > 0 else None
            else:
                g = d["games"]
                w = d["wins"]
                l = d["losses"]
                wr = d["win_rate"]
            if g <= 0:
                continue
            d["display_games"] = g
            d["display_wins"] = w
            d["display_losses"] = l
            d["display_win_rate"] = wr
            entries.append(d)
        entries.sort(
            key=lambda x: (
                0 if x["display_games"] >= MIN_DECK_WINRATE_GAMES else 1,
                -(x["display_win_rate"] or 0.0),
                -x["display_games"],
            )
        )
        for idx, item in enumerate(entries[:limit], start=1):
            item["position"] = idx
        entries = entries[:limit]
    else:
        profiles_rows = conn.execute(
            """
            SELECT owner, display_name, is_patron,
                   constructed_rank_class, constructed_rank_tier, constructed_rank_step,
                   constructed_mythic_pct, constructed_mythic_place, constructed_rank_score,
                   limited_rank_class, limited_rank_tier, limited_rank_step,
                   limited_mythic_pct, limited_mythic_place, limited_rank_score
            FROM player_profiles
            WHERE leaderboard_opt_in = 1 AND owner NOT LIKE 'source:%'
            """
        ).fetchall()

        match_sql = """
            SELECT owner, result, format_bucket, autopilot, deck_name
            FROM player_matches
            WHERE result IN ('win', 'loss') AND played_at >= ?
        """
        m_params: list[Any] = [since]
        if fmt_clean != "all":
            match_sql += " AND format_bucket = ?"
            m_params.append(fmt_clean)
        if mode_clean == "autopilot":
            match_sql += " AND autopilot = 1"
        elif mode_clean == "manual":
            match_sql += " AND (autopilot IS NULL OR autopilot = 0)"
        match_rows = conn.execute(match_sql, m_params).fetchall()

        agg: dict[str, dict[str, Any]] = {}
        for m in match_rows:
            slot = agg.setdefault(m["owner"], {"wins": 0, "losses": 0, "decks": Counter()})
            if m["result"] == "win":
                slot["wins"] += 1
            else:
                slot["losses"] += 1
            if m["deck_name"]:
                slot["decks"][m["deck_name"]] += 1

        public_decks_by_owner: dict[str, list[tuple[str, str, int, int]]] = {}
        for dr in conn.execute(
            """
            SELECT owner, name, slug, wins, losses
            FROM synced_decks
            WHERE is_public = 1 AND owner NOT LIKE 'source:%'
            ORDER BY (wins + losses) DESC, updated_at DESC
            """
        ).fetchall():
            public_decks_by_owner.setdefault(dr["owner"], []).append(
                (
                    str(dr["name"] or ""),
                    str(dr["slug"] or ""),
                    int(dr["wins"] or 0),
                    int(dr["losses"] or 0),
                )
            )

        is_limited = fmt_clean == "limited"
        ranked_rows: list[dict[str, Any]] = []
        for p in profiles_rows:
            owner = p["owner"]
            stats = agg.get(owner, {"wins": 0, "losses": 0, "decks": Counter()})
            wins = stats["wins"]
            losses = stats["losses"]
            games = wins + losses
            wr = round(wins / games, 4) if games > 0 else None

            if is_limited:
                r_score = float(p["limited_rank_score"] or 0.0)
                r_label = format_rank_label(
                    p["limited_rank_class"],
                    int(p["limited_rank_tier"] or 0),
                    int(p["limited_rank_step"] or 0),
                    p["limited_mythic_pct"],
                    p["limited_mythic_place"],
                )
            else:
                r_score = float(p["constructed_rank_score"] or 0.0)
                r_label = format_rank_label(
                    p["constructed_rank_class"],
                    int(p["constructed_rank_tier"] or 0),
                    int(p["constructed_rank_step"] or 0),
                    p["constructed_mythic_pct"],
                    p["constructed_mythic_place"],
                )

            if tab_clean == "rank" and r_score <= 0.0 and games <= 0:
                continue
            if tab_clean == "winrate" and games < MIN_WINRATE_GAMES:
                continue

            top_deck = stats["decks"].most_common(1)[0][0] if stats["decks"] else ""
            owner_decks = public_decks_by_owner.get(owner) or []
            matched_deck = next((d for d in owner_decks if d[0].lower() == top_deck.lower()), None)
            if matched_deck is None and not top_deck and owner_decks:
                matched_deck = owner_decks[0]
                top_deck = matched_deck[0]
            top_slug = matched_deck[1] if matched_deck else ""
            d_wins = matched_deck[2] if matched_deck else 0
            d_losses = matched_deck[3] if matched_deck else 0
            d_games = d_wins + d_losses
            handle_display = str(p["display_name"] or "").strip() or anonymous_handle(owner)
            row_entry = {
                "handle": handle_display,
                "profile_url": f"/players/{quote(handle_display, safe='')}",
                "is_patron": bool(p["is_patron"]),
                "is_me": bool(auth_owner and auth_owner == owner),
                "rank_label": r_label,
                "rank_score": r_score,
                "wins": wins,
                "losses": losses,
                "games": games,
                "win_rate": wr,
                "top_deck": top_deck,
                "top_deck_slug": top_slug,
                "top_deck_games": d_games,
                "top_deck_win_rate": round(d_wins / d_games, 4) if d_games > 0 else None,
            }
            if include_owner:
                row_entry["owner"] = owner
            ranked_rows.append(row_entry)

        if tab_clean == "rank":
            ranked_rows.sort(
                key=lambda r: (-r["rank_score"], -(r["win_rate"] or 0.0), -r["games"], r["handle"].lower())
            )
        else:
            ranked_rows.sort(
                key=lambda r: (-(r["win_rate"] or 0.0), -r["games"], -r["rank_score"], r["handle"].lower())
            )

        for idx, item in enumerate(ranked_rows, start=1):
            item["position"] = idx
            if item["is_me"]:
                my_standing = item
        entries = ranked_rows[:limit]

    if auth_owner and my_standing is None:
        me = conn.execute(
            "SELECT display_name, leaderboard_opt_in, is_patron, constructed_rank_class, "
            "constructed_rank_tier, constructed_rank_step, constructed_mythic_pct, constructed_mythic_place, "
            "limited_rank_class, limited_rank_tier, limited_rank_step, limited_mythic_pct, limited_mythic_place "
            "FROM player_profiles WHERE owner = ?",
            (auth_owner,),
        ).fetchone()
        if me:
            is_lim = fmt_clean == "limited"
            my_standing = {
                "handle": str(me["display_name"] or "").strip() or anonymous_handle(auth_owner),
                "leaderboard_opt_in": bool(me["leaderboard_opt_in"]),
                "is_patron": bool(me["is_patron"]),
                "rank_label": format_rank_label(
                    me["limited_rank_class"] if is_lim else me["constructed_rank_class"],
                    int((me["limited_rank_tier"] if is_lim else me["constructed_rank_tier"]) or 0),
                    int((me["limited_rank_step"] if is_lim else me["constructed_rank_step"]) or 0),
                    me["limited_mythic_pct"] if is_lim else me["constructed_mythic_pct"],
                    me["limited_mythic_place"] if is_lim else me["constructed_mythic_place"],
                ),
                "position": None,
            }

    return {
        "tab": tab_clean,
        "format": fmt_clean,
        "mode": mode_clean,
        "window": win_clean,
        "entries": entries,
        "my_standing": my_standing,
    }


@router.get("/v1/leaderboard")
async def api_leaderboard(
    request: Request,
    tab: str = Query(default="rank"),
    fmt: str = Query(default="all", alias="format"),
    mode: str = Query(default="all"),
    window: str = Query(default="30d"),
    limit: int = Query(default=50, ge=1, le=100),
):
    auth = await resolve_auth(request, required=False)
    with _get_db().get_db() as conn:
        data = compute_leaderboard_entries(
            conn,
            tab=tab,
            fmt=fmt,
            mode=mode,
            window=window,
            limit=limit,
            auth_owner=auth["owner"] if auth else None,
            include_owner=False,
        )

    return JSONResponse(
        {
            "ok": True,
            **data,
            "min_winrate_games": MIN_WINRATE_GAMES,
            "discord_invite_url": get_discord_invite_url(),
            "updated_at": time.time(),
        }
    )


# ---------------------------------------------------------------------------
# Historical backfill & live match-bundle mirroring
# ---------------------------------------------------------------------------


_PLAYBOOK_PREFIX_RE = re.compile(r"^\s*DECK\s+PLAYBOOK(?:\s+v\d+)?\s*:\s*", re.IGNORECASE)


def _clean_bundle_deck_name(raw: Optional[str]) -> str:
    text = _PLAYBOOK_PREFIX_RE.sub("", str(raw or "").strip())
    return " ".join(text.split())[:100]


def record_match_from_bundle(
    *,
    owner: str,
    match_id: str,
    received_at: float,
    result: str,
    format_name: Optional[str],
    deck_name: Optional[str],
    autopilot_enabled: Optional[bool],
    auth_source: str = "",
) -> None:
    """Mirror a match_bundle upload into player_matches so older clients stay synced."""
    res = str(result or "").strip().lower()
    if not owner or not match_id or res not in ("win", "loss", "draw"):
        return
    init_db()
    fmt = str(format_name or "").strip()[:120]
    dname = _clean_bundle_deck_name(deck_name)
    ap_val = None if autopilot_enabled is None else (1 if bool(autopilot_enabled) else 0)
    with _get_db().get_db() as conn:
        prof = ensure_profile(conn, owner, auth_source=auth_source)
        fb = canonical_format_bucket(fmt)
        r_cls, r_tier, r_step, r_pct, r_place, r_score = "", 0, 0, None, None, 0.0
        if (time.time() - float(received_at)) <= 86400.0 and _is_ranked_match(fmt, fb):
            if fb == "limited" and prof.get("limited_rank_class"):
                r_cls = str(prof["limited_rank_class"] or "")[:32]
                r_tier = int(prof["limited_rank_tier"] or 0)
                r_step = int(prof["limited_rank_step"] or 0)
                r_pct = prof.get("limited_mythic_pct")
                r_place = prof.get("limited_mythic_place")
            elif fb != "limited" and prof.get("constructed_rank_class"):
                r_cls = str(prof["constructed_rank_class"] or "")[:32]
                r_tier = int(prof["constructed_rank_tier"] or 0)
                r_step = int(prof["constructed_rank_step"] or 0)
                r_pct = prof.get("constructed_mythic_pct")
                r_place = prof.get("constructed_mythic_place")
            if r_cls:
                r_score = compute_rank_score(r_cls, r_tier, r_step, r_pct, r_place)
        conn.execute(
            """
            INSERT OR IGNORE INTO player_matches (
                owner, match_id, played_at, result, format_name, format_bucket,
                deck_identity, deck_name, deck_colors, opponent_colors, turns,
                autopilot, rank_class, rank_tier, rank_step, mythic_pct, mythic_place, rank_score
            ) VALUES (?, ?, ?, ?, ?, ?, '', ?, '', '', 0, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                owner,
                match_id[:120],
                float(received_at),
                res,
                fmt,
                fb,
                dname,
                ap_val,
                r_cls,
                r_tier,
                r_step,
                r_pct,
                r_place,
                r_score,
            ),
        )
        refresh_owner_deck_stats(conn, owner)
    _notify_discord_feed()


def _bundle_deck_identity(deck_cards: list[int], commanders: list[int]) -> str:
    """Matches arenamcp.deck_strategy.deck_identity when card_prints_cache has grpIds."""
    parts = [f"m:{gid}" for gid in sorted(deck_cards)]
    parts.extend(f"c:{gid}" for gid in sorted(commanders))
    return _sha256_hex("|".join(parts)) if parts else ""


def backfill_from_match_bundles(
    *, extract_decks: bool = True, max_bundles_per_owner: int = 40
) -> dict[str, int]:
    """Idempotently backfill player_profiles, player_matches, and private synced_decks.

    Backfilled profiles appear on the leaderboard under anonymous handles by
    default unless opted out; extracted personal decks remain private
    (is_public = 0) until explicitly shared. Safe to run repeatedly on live DBs.
    """
    init_db()
    counts = {"profiles": 0, "matches_inserted": 0, "decks_created": 0}
    touched_owners: set[str] = set()

    with _get_db().get_db() as conn:
        # 1. Ensure profiles for all active subscribers + all match_bundles owners
        sub_rows = conn.execute(
            "SELECT license_key, status FROM subscribers WHERE status IN ('active', 'trial')"
        ).fetchall()
        for sr in sub_rows:
            owner = match_bundles.owner_of(sr["license_key"])
            before = conn.execute("SELECT 1 FROM player_profiles WHERE owner = ?", (owner,)).fetchone()
            ensure_profile(conn, owner, auth_source="subscriber")
            if before is None:
                counts["profiles"] += 1
            touched_owners.add(owner)

        mb_owners = conn.execute("SELECT DISTINCT owner, auth_source FROM match_bundles").fetchall()
        for mr in mb_owners:
            owner = mr["owner"]
            before = conn.execute("SELECT 1 FROM player_profiles WHERE owner = ?", (owner,)).fetchone()
            ensure_profile(conn, owner, auth_source=str(mr["auth_source"] or ""))
            if before is None:
                counts["profiles"] += 1
            touched_owners.add(owner)

        # 2. Backfill all match_bundles rows into player_matches
        bundles = conn.execute(
            """
            SELECT owner, match_id, received_at, result, format_name, deck_name, autopilot_enabled
            FROM match_bundles
            WHERE lower(COALESCE(result, '')) IN ('win', 'loss', 'draw')
            """
        ).fetchall()
        for b in bundles:
            fmt = str(b["format_name"] or "").strip()[:120]
            dname = _clean_bundle_deck_name(b["deck_name"])
            ap = b["autopilot_enabled"]
            ap_val = None if ap is None else (1 if int(ap) else 0)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO player_matches (
                    owner, match_id, played_at, result, format_name, format_bucket,
                    deck_identity, deck_name, deck_colors, opponent_colors, turns,
                    autopilot, rank_class, rank_tier
                ) VALUES (?, ?, ?, ?, ?, ?, '', ?, '', '', 0, ?, '', 0)
                """,
                (
                    b["owner"],
                    str(b["match_id"])[:120],
                    float(b["received_at"] or time.time()),
                    str(b["result"]).lower(),
                    fmt,
                    canonical_format_bucket(fmt),
                    dname,
                    ap_val,
                ),
            )
            if cur.rowcount > 0:
                counts["matches_inserted"] += 1

        # 3. Extract decks from newest distinct bundles per owner when print map exists
        if extract_decks:
            prints = {
                int(r["grp_id"]): (str(r["name"]), str(r["rarity"] or ""))
                for r in conn.execute("SELECT grp_id, name, rarity FROM card_prints_cache").fetchall()
            }
            if prints:
                root = match_bundles.bundle_root().resolve()
                # Pick newest bundle for each distinct (owner, format_name, deck_name)
                cand_rows = conn.execute(
                    """
                    SELECT owner, path, format_name, deck_name, MAX(received_at) AS newest
                    FROM match_bundles
                    WHERE path IS NOT NULL AND path != ''
                    GROUP BY owner, COALESCE(format_name, ''), COALESCE(deck_name, '')
                    ORDER BY owner ASC, newest DESC
                    """
                ).fetchall()
                per_owner_seen: Counter[str] = Counter()
                existing_idents_by_owner: dict[str, set[str]] = {}
                for dr in conn.execute(
                    "SELECT owner, deck_identity FROM synced_decks WHERE deck_identity != ''"
                ).fetchall():
                    existing_idents_by_owner.setdefault(dr["owner"], set()).add(dr["deck_identity"])

                for row in cand_rows:
                    owner = row["owner"]
                    if per_owner_seen[owner] >= max_bundles_per_owner:
                        continue
                    per_owner_seen[owner] += 1
                    fpath = (root / str(row["path"])).resolve()
                    if root not in fpath.parents or not fpath.is_file():
                        continue
                    try:
                        with gzip.open(fpath, "rt", encoding="utf-8") as fh:
                            payload = json.load(fh)
                    except Exception:
                        continue
                    fs = payload.get("final_state")
                    if not isinstance(fs, dict):
                        continue
                    raw_deck_cards = [
                        int(g) for g in (fs.get("deck_cards") or []) if str(g).isdigit() and int(g) > 0
                    ]
                    raw_cmd = [
                        int(g) for g in (fs.get("commander_grp_ids") or []) if str(g).isdigit() and int(g) > 0
                    ]
                    if len(raw_deck_cards) < 40:
                        continue
                    ident = _bundle_deck_identity(raw_deck_cards, raw_cmd)
                    known_idents = existing_idents_by_owner.setdefault(owner, set())
                    if not ident or ident in known_idents:
                        continue

                    main_counts: Counter[int] = Counter(raw_deck_cards)
                    cmd_counts: Counter[int] = Counter(raw_cmd)
                    main_entries: list[dict[str, Any]] = []
                    for gid, qty in main_counts.items():
                        info = prints.get(gid)
                        if not info:
                            continue
                        main_entries.append({"name": info[0], "count": qty, "grp_id": gid, "rarity": info[1]})
                    if sum(e["count"] for e in main_entries) < 40:
                        continue
                    cmd_entries: list[dict[str, Any]] = []
                    for gid, qty in cmd_counts.items():
                        info = prints.get(gid)
                        if info:
                            cmd_entries.append(
                                {"name": info[0], "count": qty, "grp_id": gid, "rarity": info[1]}
                            )

                    fmt_raw = str(fs.get("format_name") or row["format_name"] or "standard")
                    dname = (
                        _clean_bundle_deck_name(fs.get("deck_name") or row["deck_name"])
                        or f"{normalize_deck_format(fmt_raw).title()} Deck"
                    )
                    opt_row = conn.execute(
                        "SELECT leaderboard_opt_in FROM player_profiles WHERE owner = ?", (owner,)
                    ).fetchone()
                    owner_opt_in = bool(opt_row["leaderboard_opt_in"]) if opt_row is not None else True
                    _upsert_deck_record(
                        conn,
                        owner,
                        name=dname,
                        fmt=fmt_raw,
                        piles={
                            "main": main_entries,
                            "sideboard": [],
                            "commander": cmd_entries,
                            "companion": [],
                        },
                        deck_identity=ident,
                        is_public=None,
                        default_public=owner_opt_in,
                        source="bundle_backfill",
                        clear_empty_meta=False,
                    )
                    known_idents.add(ident)
                    counts["decks_created"] += 1

        for owner in touched_owners:
            refresh_owner_deck_stats(conn, owner)
    if touched_owners:
        _notify_discord_feed()

    return counts


def _fold_deck_label(name: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", _name_key(name)))


def upsert_sourced_decks(decks: list[dict[str, Any]]) -> dict[str, int]:
    """Idempotently seed/update public metagame decks from Coach internet sources.

    Mirrors public deck lists from AetherHub, MTGGoldfish, MTGTop8, and Moxfield
    into Discover Community Decks under dedicated ``source:<site>`` system
    profiles (excluded from the player rank/win-rate leaderboard). Attaches real
    fleet-wide ``player_matches`` W/L only when >= MIN_WINRATE_GAMES exist for
    the matching (format, deck_name); never invents win rates.
    """
    init_db()
    stats = {"created": 0, "updated": 0, "skipped": 0, "total_public_sourced": 0}
    if not decks:
        return stats

    with _get_db().get_db() as conn:
        # Aggregate real fleet match W/L by (format_bucket, folded_deck_name)
        fleet_wl: dict[tuple[str, str], list[int]] = {}
        for mr in conn.execute(
            "SELECT format_bucket, deck_name, result, autopilot FROM player_matches WHERE result IN ('win', 'loss')"
        ).fetchall():
            dkey = _fold_deck_label(mr["deck_name"] or "")
            if not dkey:
                continue
            slot = fleet_wl.setdefault((str(mr["format_bucket"] or "other"), dkey), [0, 0, 0, 0])
            is_win = mr["result"] == "win"
            slot[0 if is_win else 1] += 1
            if mr["autopilot"]:
                slot[2 if is_win else 3] += 1

        now = time.time()
        for raw in decks:
            if not isinstance(raw, dict):
                stats["skipped"] += 1
                continue
            name = " ".join(str(raw.get("name") or "").split())[:100]
            if not name:
                stats["skipped"] += 1
                continue
            site_label = " ".join(str(raw.get("source_site") or raw.get("source") or "Meta").split())[:32]
            site_slug = re.sub(r"[^a-z0-9]+", "", site_label.lower()) or "meta"
            sys_owner = f"source:{site_slug}"

            prof = ensure_profile(conn, sys_owner, default_opt_in=False)
            if prof.get("display_name") != site_label or int(prof.get("leaderboard_opt_in") or 0) != 0:
                conn.execute(
                    "UPDATE player_profiles SET display_name = ?, leaderboard_opt_in = 0, updated_at = ? WHERE owner = ?",
                    (site_label, now, sys_owner),
                )

            piles: dict[str, list[dict[str, Any]]] | None = None
            export_txt = str(raw.get("export") or raw.get("bo1_export") or "").strip()
            if isinstance(raw.get("main"), list) and raw.get("main"):
                try:
                    piles = {
                        "main": _sanitize_card_entries(raw.get("main") or [], max_cards=250),
                        "sideboard": _sanitize_card_entries(raw.get("sideboard") or [], max_cards=100),
                        "commander": _sanitize_card_entries(raw.get("commander") or [], max_cards=5),
                        "companion": _sanitize_card_entries(raw.get("companion") or [], max_cards=5),
                    }
                except ValueError:
                    piles = None
            if (piles is None or not piles["main"]) and export_txt:
                try:
                    piles = parse_arena_deck_text(export_txt)
                except ValueError:
                    piles = None
            if not piles or not piles.get("main"):
                stats["skipped"] += 1
                continue

            fmt = normalize_deck_format(str(raw.get("format") or "standard"))
            url = str(raw.get("url") or "").strip()
            colors = "".join(c for c in str(raw.get("colors") or "").upper() if c in "WUBRG")[:5]
            source_label = " ".join(str(raw.get("source") or site_label).split())[:80]
            desc = f"Sourced from {source_label}" + (f" ({url})" if url else "")
            ext_id = f"{site_slug}:{_sha256_hex(url or f'{fmt}:{name}')[:20]}"

            existed = conn.execute(
                "SELECT id FROM synced_decks WHERE owner = ? AND arena_deck_id = ?",
                (sys_owner, ext_id),
            ).fetchone()
            deck_id = _upsert_deck_record(
                conn,
                sys_owner,
                name=name,
                fmt=fmt,
                piles=piles,
                arena_deck_id=ext_id,
                archetype=source_label,
                colors=colors,
                description=desc[:1000],
                is_public=True,
                source=f"meta:{site_slug}",
                clear_empty_meta=False,
            )

            wl = fleet_wl.get((canonical_format_bucket(fmt), _fold_deck_label(name)))
            if wl and (wl[0] + wl[1]) >= MIN_WINRATE_GAMES:
                conn.execute(
                    """
                    UPDATE synced_decks
                    SET wins = ?, losses = ?, autopilot_wins = ?, autopilot_losses = ?
                    WHERE id = ?
                    """,
                    (wl[0], wl[1], wl[2], wl[3], deck_id),
                )
            else:
                conn.execute(
                    "UPDATE synced_decks SET wins = 0, losses = 0, autopilot_wins = 0, autopilot_losses = 0 WHERE id = ?",
                    (deck_id,),
                )

            if existed is not None:
                stats["updated"] += 1
            else:
                stats["created"] += 1

        stats["total_public_sourced"] = int(
            conn.execute(
                "SELECT COUNT(*) FROM synced_decks WHERE is_public = 1 AND owner LIKE 'source:%'"
            ).fetchone()[0]
        )

    return stats
