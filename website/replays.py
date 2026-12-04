"""Lightweight turn-by-turn match replays, on-demand bundle extraction, and bug-report diagnostics.

Design goals:
- Account-wide subscriber opt-in (``player_profiles.replay_mode``: 'off', 'autopilot', 'all').
- Lightweight cached replay files (``replays/YYYY-MM-DD/<owner>/<share_id>.json.gz``)
  with deduplicated card dictionaries and compact board snapshots for instant playback.
- On-demand extraction from already-uploaded ``match_bundles`` for opted-in subscribers.
- Bug-report tier ("have everything"): stores full decisions, legal actions, coach advice,
  redacted coach log excerpts, and screenshots privately under ``replays/diag/...`` and
  restricts access to the match owner and admins/moderators.
- Public share links (``/matches/<share_id>``) with rich OpenGraph/Discord embed metadata
  and strict privacy (opponent screen names are never included).
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import httpx
import match_bundles
import profiles
import state
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from state import _get_db, _record_client_telemetry

logger = logging.getLogger("website.replays")

router = APIRouter()

REPLAY_SCHEMA_VERSION = 1
MAX_LIGHT_REPLAY_BODY_BYTES = 2 * 1024 * 1024  # 2 MB upload cap for compact replays
MAX_LIGHT_REPLAY_JSON_BYTES = 8 * 1024 * 1024
MAX_STEPS = 400
MAX_CARDS = 400
SCRYFALL_COLLECTION_URL = "https://api.scryfall.com/cards/collection"
SCRYFALL_HEADERS = {
    "User-Agent": "mtgacoach-web/4.0 (+https://mtgacoach.com)",
    "Accept": "application/json",
    "Content-Type": "application/json",
}
_SHARE_ID_RE = re.compile(r"^r_[A-Za-z0-9]{8,20}$")
_SAFE_IMG_PREFIXES = (
    "https://cards.scryfall.io/",
    "https://api.scryfall.com/",
    "https://c1.scryfall.com/",
    "https://c2.scryfall.com/",
)

_PHASE_LABELS = {
    "Phase_Beginning": "Beginning",
    "Phase_Main1": "Main 1",
    "Phase_Combat": "Combat",
    "Phase_Main2": "Main 2",
    "Phase_Ending": "Ending",
}
_STEP_LABELS = {
    "Step_Untap": "Untap",
    "Step_Upkeep": "Upkeep",
    "Step_Draw": "Draw",
    "Step_BeginCombat": "Begin Combat",
    "Step_DeclareAttack": "Declare Attackers",
    "Step_DeclareBlock": "Declare Blockers",
    "Step_CombatDamage": "Combat Damage",
    "Step_FirstStrikeDamage": "First Strike",
    "Step_EndCombat": "End Combat",
    "Step_End": "End Step",
    "Step_Cleanup": "Cleanup",
}
_CARD_TYPE_LABELS = {
    "CardType_Land": "Land",
    "CardType_Creature": "Creature",
    "CardType_Instant": "Instant",
    "CardType_Sorcery": "Sorcery",
    "CardType_Enchantment": "Enchantment",
    "CardType_Artifact": "Artifact",
    "CardType_Planeswalker": "Planeswalker",
    "CardType_Battle": "Battle",
}
_COUNTER_LABELS = {
    "CounterType_P1P1": "+1/+1",
    "CounterType_M1M1": "-1/-1",
    "CounterType_Loyalty": "Loyalty",
    "CounterType_Lore": "Lore",
    "CounterType_Shield": "Shield",
    "CounterType_Stun": "Stun",
    "CounterType_Oil": "Oil",
    "CounterType_Charge": "Charge",
    "CounterType_Finality": "Finality",
    "CounterType_Time": "Time",
    "CounterType_Poison": "Poison",
    "CounterType_Energy": "Energy",
}


# ---------------------------------------------------------------------------
# Storage & DB schema
# ---------------------------------------------------------------------------


_INITIALIZED_DB_PATHS: set[str] = set()


def replays_root() -> Path:
    """Directory holding cached lightweight replays and private diagnostics."""
    return Path(_get_db().DB_PATH).parent / "replays"


def _decompress_gzip_capped(raw: bytes, max_bytes: int) -> bytes:
    """Decompress gzip *raw* incrementally while enforcing *max_bytes*."""
    chunks: list[bytes] = []
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        while True:
            chunk = gz.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(413, "Decompressed replay exceeds size limit")
            chunks.append(chunk)
    return b"".join(chunks)


def init_db() -> None:
    """Create match_replays and replay_card_art tables (idempotent)."""
    db_key = str(Path(_get_db().DB_PATH).resolve())
    if db_key in _INITIALIZED_DB_PATHS:
        return
    with _get_db().get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS match_replays (
                share_id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                match_id TEXT NOT NULL,
                played_at REAL NOT NULL,
                result TEXT NOT NULL DEFAULT '',
                format_name TEXT NOT NULL DEFAULT '',
                format_bucket TEXT NOT NULL DEFAULT 'other',
                deck_name TEXT NOT NULL DEFAULT '',
                deck_colors TEXT NOT NULL DEFAULT '',
                opponent_colors TEXT NOT NULL DEFAULT '',
                turns INTEGER NOT NULL DEFAULT 0,
                step_count INTEGER NOT NULL DEFAULT 0,
                autopilot INTEGER,
                tier TEXT NOT NULL DEFAULT 'light',
                source TEXT NOT NULL DEFAULT 'client',
                bug_id TEXT NOT NULL DEFAULT '',
                bug_thread_url TEXT NOT NULL DEFAULT '',
                replay_rel_path TEXT NOT NULL DEFAULT '',
                diag_rel_path TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                featured_card_name TEXT NOT NULL DEFAULT '',
                featured_card_art TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(owner, match_id)
            );
            CREATE INDEX IF NOT EXISTS idx_match_replays_owner_match
                ON match_replays(owner, match_id);
            CREATE INDEX IF NOT EXISTS idx_match_replays_owner_ts
                ON match_replays(owner, played_at DESC);
            CREATE INDEX IF NOT EXISTS idx_match_replays_bug_id
                ON match_replays(bug_id)
                WHERE bug_id != '';

            CREATE TABLE IF NOT EXISTS replay_card_art (
                grp_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                mana_cost TEXT NOT NULL DEFAULT '',
                type_line TEXT NOT NULL DEFAULT '',
                power TEXT NOT NULL DEFAULT '',
                toughness TEXT NOT NULL DEFAULT '',
                colors TEXT NOT NULL DEFAULT '',
                rarity TEXT NOT NULL DEFAULT '',
                oracle_text TEXT NOT NULL DEFAULT '',
                img_normal TEXT NOT NULL DEFAULT '',
                img_art TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_replay_card_art_name
                ON replay_card_art(lower(name));
            """
        )
    _INITIALIZED_DB_PATHS.add(db_key)


def _new_share_id() -> str:
    return "r_" + secrets.token_hex(6)


def _sanitize_img_url(url: Any) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if any(text.startswith(p) for p in _SAFE_IMG_PREFIXES):
        return text[:400]
    return ""


_TYPE_TOKEN_RE = re.compile(r"\b(?:CardType|SubType|SuperType)_([A-Za-z0-9_]+)")


def _clean_type_label(
    types: Any = None,
    subtypes: Any = None,
    *,
    is_token: bool = False,
) -> str:
    """Format Arena enum card types / subtypes into a human-readable type line."""
    clean_types: list[str] = []
    if isinstance(types, str):
        cleaned = _TYPE_TOKEN_RE.sub(lambda m: m.group(1).replace("_", " "), types).strip()
        if cleaned:
            clean_types = [cleaned]
    elif isinstance(types, list):
        for ct in types:
            raw = str(ct or "").strip()
            if not raw:
                continue
            label = (
                _CARD_TYPE_LABELS.get(raw)
                or _TYPE_TOKEN_RE.sub(lambda m: m.group(1).replace("_", " "), raw).strip()
            )
            if label and label not in clean_types:
                clean_types.append(label)
    clean_subs: list[str] = []
    if isinstance(subtypes, list):
        for st in subtypes:
            raw = str(st or "").strip()
            if not raw:
                continue
            label = _TYPE_TOKEN_RE.sub(lambda m: m.group(1).replace("_", " "), raw).strip()
            if label and label not in clean_subs:
                clean_subs.append(label)
    prefix = "Token " if (is_token and "Token" not in " ".join(clean_types)) else ""
    base = (prefix + " ".join(clean_types)).strip()
    if clean_subs and base:
        return f"{base} — {' '.join(clean_subs)}"[:120]
    if clean_subs:
        return f"{prefix}{' '.join(clean_subs)}".strip()[:120]
    return base[:120] if clean_types else ""


def _fallback_token_name(
    gid: int,
    types: Any = None,
    subtypes: Any = None,
    *,
    is_token: bool = False,
    power: Any = None,
    toughness: Any = None,
) -> str:
    """Synthesize a readable name for Arena tokens when no printed card name is known."""
    if not is_token:
        return f"Card #{gid}"
    clean_subs: list[str] = []
    sub_items = (
        [subtypes]
        if isinstance(subtypes, str)
        else (subtypes if isinstance(subtypes, (list, tuple, set)) else ())
    )
    for st in sub_items:
        raw = str(st or "").strip()
        if raw:
            label = _TYPE_TOKEN_RE.sub(lambda m: m.group(1).replace("_", " "), raw).strip()
            if label and label not in clean_subs:
                clean_subs.append(label)
    clean_types: list[str] = []
    type_items = (
        [types] if isinstance(types, str) else (types if isinstance(types, (list, tuple, set)) else ())
    )
    for ct in type_items:
        raw = str(ct or "").strip()
        if raw:
            label = (
                _CARD_TYPE_LABELS.get(raw)
                or _TYPE_TOKEN_RE.sub(lambda m: m.group(1).replace("_", " "), raw).strip()
            )
            if label and label not in clean_types:
                clean_types.append(label)
    noun = " ".join(clean_subs) if clean_subs else (" ".join(clean_types) if clean_types else f"#{gid}")
    if power is not None and toughness is not None:
        return f"{power}/{toughness} {noun} Token"[:120]
    return f"{noun} Token"[:120]


def _replay_security_headers(response: Any, *, is_html: bool = False, no_store: bool = False) -> Any:
    """Apply strict headers while permitting Scryfall card art images on replay pages."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    if is_html:
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data: https://cards.scryfall.io https://api.scryfall.com https://c1.scryfall.com https://c2.scryfall.com; "
            "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'",
        )
    if no_store:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response


def replay_mode_allows_match(replay_mode: str, autopilot: Any) -> bool:
    """Return True if an owner's replay_mode covers a match with *autopilot*."""
    mode = str(replay_mode or "off").strip().lower()
    if mode == "all":
        return True
    if mode == "autopilot":
        return bool(autopilot)
    return False


def _is_admin_request(request: Request) -> bool:
    """Check whether the request carries valid admin credentials (never raises)."""
    admin_token = os.environ.get("ADMIN_TOKEN", "").strip()
    if not admin_token:
        return False
    auth_hdr = request.headers.get("Authorization", "")
    cand = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""
    if not cand:
        cand = request.cookies.get("admin_token", "").strip()
    if not cand:
        return False
    return secrets.compare_digest(cand, admin_token)


# ---------------------------------------------------------------------------
# Card art & metadata cache
# ---------------------------------------------------------------------------


def _upsert_card_art_rows(conn, cards: dict[str, dict[str, Any]]) -> None:
    now = time.time()
    for raw_gid, info in (cards or {}).items():
        if not isinstance(info, dict):
            continue
        try:
            gid = int(raw_gid)
        except (TypeError, ValueError):
            continue
        if gid <= 0:
            continue
        name = " ".join(str(info.get("name") or "").split())[:120]
        img = _sanitize_img_url(info.get("img"))
        art = _sanitize_img_url(info.get("art"))
        if not name and not img:
            continue
        conn.execute(
            """
            INSERT INTO replay_card_art (
                grp_id, name, mana_cost, type_line, power, toughness,
                colors, rarity, oracle_text, img_normal, img_art, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(grp_id) DO UPDATE SET
                name = CASE WHEN excluded.name != '' THEN excluded.name ELSE replay_card_art.name END,
                mana_cost = CASE WHEN excluded.mana_cost != '' THEN excluded.mana_cost ELSE replay_card_art.mana_cost END,
                type_line = CASE WHEN excluded.type_line != '' THEN excluded.type_line ELSE replay_card_art.type_line END,
                power = CASE WHEN excluded.power != '' THEN excluded.power ELSE replay_card_art.power END,
                toughness = CASE WHEN excluded.toughness != '' THEN excluded.toughness ELSE replay_card_art.toughness END,
                colors = CASE WHEN excluded.colors != '' THEN excluded.colors ELSE replay_card_art.colors END,
                rarity = CASE WHEN excluded.rarity != '' THEN excluded.rarity ELSE replay_card_art.rarity END,
                oracle_text = CASE WHEN excluded.oracle_text != '' THEN excluded.oracle_text ELSE replay_card_art.oracle_text END,
                img_normal = CASE WHEN excluded.img_normal != '' THEN excluded.img_normal ELSE replay_card_art.img_normal END,
                img_art = CASE WHEN excluded.img_art != '' THEN excluded.img_art ELSE replay_card_art.img_art END,
                updated_at = excluded.updated_at
            """,
            (
                gid,
                name,
                str(info.get("cost") or "")[:60],
                str(info.get("type") or "")[:120],
                str(info.get("power") or "")[:12],
                str(info.get("toughness") or "")[:12],
                "".join(c for c in str(info.get("colors") or "").upper() if c in "WUBRG")[:5],
                str(info.get("rarity") or "").lower()[:16],
                str(info.get("text") or "")[:1200],
                img,
                art,
                now,
            ),
        )


def _load_cached_cards(conn, grp_ids: set[int]) -> dict[int, dict[str, Any]]:
    if not grp_ids:
        return {}
    clean_ids = sorted(g for g in grp_ids if isinstance(g, int) and g > 0)
    if not clean_ids:
        return {}
    out: dict[int, dict[str, Any]] = {}
    for i in range(0, len(clean_ids), 200):
        chunk = clean_ids[i : i + 200]
        ph = ",".join("?" for _ in chunk)
        for r in conn.execute(f"SELECT * FROM replay_card_art WHERE grp_id IN ({ph})", chunk).fetchall():
            out[int(r["grp_id"])] = {
                "name": r["name"] or "",
                "cost": r["mana_cost"] or "",
                "type": r["type_line"] or "",
                "power": r["power"] or "",
                "toughness": r["toughness"] or "",
                "colors": r["colors"] or "",
                "rarity": r["rarity"] or "",
                "text": r["oracle_text"] or "",
                "img": r["img_normal"] or "",
                "art": r["img_art"] or "",
            }
        # Fill names/rarities from card_prints_cache / card_catalog_cache if missing
        missing = [g for g in chunk if g not in out]
        if missing:
            mph = ",".join("?" for _ in missing)
            try:
                for r in conn.execute(
                    f"SELECT grp_id, name, rarity FROM card_prints_cache WHERE grp_id IN ({mph})",
                    missing,
                ).fetchall():
                    out[int(r["grp_id"])] = {
                        "name": r["name"] or "",
                        "rarity": r["rarity"] or "",
                    }
            except Exception:
                pass
    return out


_PLACEHOLDER_NAME_RE = re.compile(
    r"^(?:Card #\d+|Unknown(?: Card)?(?:[_ ]#?\d+|#\d+|_?\s*\(\d+\))?)$",
    re.IGNORECASE,
)


def _is_placeholder_name(name: Any) -> bool:
    s = str(name or "").strip()
    return (not s) or bool(_PLACEHOLDER_NAME_RE.fullmatch(s))


def _scryfall_lookup_name(name: Any) -> str:
    nm = str(name or "").strip()
    if nm.lower().endswith(" ability"):
        nm = nm[:-8].strip()
    return nm


def _is_token_entry(entry: dict[str, Any]) -> bool:
    return entry.get("is_token") is True or entry.get("token") is True


def _is_synthesized_token_entry(entry: dict[str, Any]) -> bool:
    if not _is_token_entry(entry):
        return False
    nm = str(entry.get("name") or "").strip()
    return _is_placeholder_name(nm) or nm.lower().endswith(" token")


def _rewrite_placeholder_event_names(steps: list[dict[str, Any]], cards: dict[str, dict[str, Any]]) -> None:
    """Replace any 'Card #<gid>' placeholders in step event text once card names are resolved."""
    if not cards or not steps:
        return
    card_id_re = re.compile(r"Card #(\d+)")

    def _sub(match: re.Match[str]) -> str:
        c = cards.get(match.group(1))
        if isinstance(c, dict) and not _is_placeholder_name(c.get("name")):
            return str(c["name"])
        return match.group(0)

    for st in steps:
        for ev in st.get("events") or []:
            if isinstance(ev, dict) and isinstance(ev.get("text"), str) and "Card #" in ev["text"]:
                ev["text"] = card_id_re.sub(_sub, ev["text"])


async def enrich_cards_with_scryfall(cards: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Fill missing card metadata & Scryfall art URLs via cached DB + batch Scryfall lookup."""
    if not isinstance(cards, dict) or not cards:
        return {}
    gids_to_check: set[int] = set()
    for k in cards:
        try:
            g = int(k)
            if g > 0:
                gids_to_check.add(g)
        except (TypeError, ValueError):
            continue

    with _get_db().get_db() as conn:
        cached = _load_cached_cards(conn, gids_to_check)

    # First pass: apply cached grp_id hits (including card_prints_cache names)
    name_to_keys: dict[str, list[str]] = {}
    for k, entry in list(cards.items()):
        if not isinstance(entry, dict):
            continue
        try:
            gid = int(k)
        except (TypeError, ValueError):
            gid = 0
        hit = cached.get(gid) if gid > 0 else None
        if hit:
            for field in (
                "name",
                "cost",
                "type",
                "power",
                "toughness",
                "colors",
                "rarity",
                "text",
                "img",
                "art",
            ):
                cur_val = entry.get(field)
                if hit.get(field) and (
                    not cur_val
                    or (field == "name" and _is_placeholder_name(cur_val))
                    or (field in ("img", "art") and "api.scryfall.com" in str(cur_val))
                ):
                    entry[field] = hit[field]
        if not _is_placeholder_name(entry.get("name")):
            raw_nm = str(entry["name"]).strip()
            low_nm = raw_nm.lower()
            name_to_keys.setdefault(low_nm, []).append(k)
            if low_nm.endswith(" ability"):
                base_nm = raw_nm[:-8].strip().lower()
                if base_nm:
                    name_to_keys.setdefault(base_nm, []).append(k)

    # Reuse cached Scryfall art by exact card name across different Arena print grpIds
    if name_to_keys:
        with _get_db().get_db() as conn:
            names_list = list(name_to_keys.keys())
            for i in range(0, len(names_list), 200):
                chunk = names_list[i : i + 200]
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT * FROM replay_card_art WHERE lower(name) IN ({ph}) AND img_normal != ''",
                    chunk,
                ).fetchall():
                    hit_row = {
                        "name": r["name"] or "",
                        "cost": r["mana_cost"] or "",
                        "type": r["type_line"] or "",
                        "power": r["power"] or "",
                        "toughness": r["toughness"] or "",
                        "colors": r["colors"] or "",
                        "rarity": r["rarity"] or "",
                        "text": r["oracle_text"] or "",
                        "img": r["img_normal"] or "",
                        "art": r["img_art"] or "",
                    }
                    for k in name_to_keys.get(str(r["name"] or "").strip().lower(), ()):
                        _merge_card_entry(cards[k], hit_row)

    missing_names: list[str] = []
    missing_arena_ids: list[int] = []
    seen_missing_names: set[str] = set()
    not_found_arena_ids: set[int] = set()
    not_found_names: set[str] = set()
    for k, entry in list(cards.items()):
        if not isinstance(entry, dict):
            continue
        if _is_synthesized_token_entry(entry):
            continue
        is_tok = _is_token_entry(entry)
        needs_art = not entry.get("img") or "api.scryfall.com" in str(entry.get("img"))
        needs_name = _is_placeholder_name(entry.get("name"))
        if not needs_art and not needs_name:
            continue
        if not needs_name:
            nm = _scryfall_lookup_name(entry.get("name"))
            low = nm.lower()
            if low and low not in seen_missing_names:
                seen_missing_names.add(low)
                missing_names.append(nm)
        elif not is_tok:
            try:
                gid = int(k)
                if gid > 0:
                    missing_arena_ids.append(gid)
            except (TypeError, ValueError):
                pass

    # Fetch missing named cards in batches of 75 via Scryfall /cards/collection (1 HTTP call per match)
    fetched_to_cache: dict[str, dict[str, Any]] = {}
    if (missing_names or missing_arena_ids) and os.environ.get("REPLAY_SCRYFALL_LOOKUP", "1") != "0":
        client = state.http_client
        close_after = False
        if client is None:
            client = httpx.AsyncClient(timeout=6.0)
            close_after = True
        try:
            for i in range(0, len(missing_names[:150]), 75):
                batch = [{"name": nm} for nm in missing_names[i : i + 75]]
                resp = await client.post(
                    SCRYFALL_COLLECTION_URL,
                    json={"identifiers": batch},
                    headers=SCRYFALL_HEADERS,
                    timeout=6.0,
                )
                if resp.status_code != 200:
                    continue
                data = resp.json()
                for nf in data.get("not_found") or []:
                    if isinstance(nf, dict) and nf.get("name"):
                        nf_low = _scryfall_lookup_name(nf["name"]).lower()
                        if nf_low:
                            not_found_names.add(nf_low)
                for sc in data.get("data") or []:
                    if not isinstance(sc, dict):
                        continue
                    parsed = _parse_scryfall_card(sc)
                    sc_name_low = parsed["name"].strip().lower()
                    for k in name_to_keys.get(sc_name_low, ()):
                        _merge_card_entry(cards[k], parsed)
                        fetched_to_cache[k] = parsed
                    # Also match front-face name for double-faced cards ("Front // Back")
                    if " // " in sc_name_low:
                        front = sc_name_low.split(" // ", 1)[0].strip()
                        for k in name_to_keys.get(front, ()):
                            _merge_card_entry(cards[k], parsed)
                            fetched_to_cache[k] = parsed

            # Resolve any still-unnamed Arena IDs directly via /cards/arena/<id>
            for gid in missing_arena_ids[:20]:
                try:
                    aresp = await client.get(
                        f"https://api.scryfall.com/cards/arena/{gid}",
                        headers={"User-Agent": SCRYFALL_HEADERS["User-Agent"], "Accept": "application/json"},
                        timeout=4.0,
                    )
                    if aresp.status_code == 200:
                        parsed = _parse_scryfall_card(aresp.json())
                        if str(gid) in cards:
                            _merge_card_entry(cards[str(gid)], parsed)
                            fetched_to_cache[str(gid)] = parsed
                    elif aresp.status_code == 404:
                        not_found_arena_ids.add(gid)
                except Exception:
                    continue
        except Exception as exc:
            logger.debug("Scryfall batch lookup skipped: %s", exc)
        finally:
            if close_after:
                await client.aclose()

    # Only persist authoritative Scryfall-fetched metadata to the shared cache.
    if fetched_to_cache:
        with _get_db().get_db() as conn:
            _upsert_card_art_rows(conn, fetched_to_cache)

    # Ensure non-token resolved cards have a Scryfall redirect fallback URL unless Scryfall returned 404
    for k, entry in cards.items():
        if not isinstance(entry, dict):
            continue
        if _is_token_entry(entry):
            continue
        if not entry.get("img"):
            try:
                gid = int(k)
            except (TypeError, ValueError):
                gid = 0
            nm = str(entry.get("name") or "").strip()
            lookup_low = _scryfall_lookup_name(nm).lower()
            if (
                gid > 0
                and gid not in not_found_arena_ids
                and not _is_placeholder_name(nm)
                and lookup_low not in not_found_names
            ):
                entry["img"] = f"https://api.scryfall.com/cards/arena/{gid}?format=image&version=normal"
                if not entry.get("art"):
                    entry["art"] = f"https://api.scryfall.com/cards/arena/{gid}?format=image&version=art_crop"
            elif nm and not _is_placeholder_name(nm) and lookup_low not in not_found_names:
                q = quote(nm, safe="")
                entry["img"] = f"https://api.scryfall.com/cards/named?exact={q}&format=image&version=normal"
                if not entry.get("art"):
                    entry["art"] = (
                        f"https://api.scryfall.com/cards/named?exact={q}&format=image&version=art_crop"
                    )
    return cards


def _parse_scryfall_card(sc: dict[str, Any]) -> dict[str, Any]:
    faces = sc.get("card_faces") if isinstance(sc.get("card_faces"), list) else []
    img_uris = sc.get("image_uris") if isinstance(sc.get("image_uris"), dict) else {}
    if not img_uris and faces and isinstance(faces[0], dict):
        img_uris = faces[0].get("image_uris") if isinstance(faces[0].get("image_uris"), dict) else {}
    oracle = str(sc.get("oracle_text") or "")
    mana_cost = str(sc.get("mana_cost") or "")
    if not oracle and faces:
        oracle = "\n---\n".join(
            str(f.get("oracle_text") or "") for f in faces if isinstance(f, dict) and f.get("oracle_text")
        )
    if not mana_cost and faces and isinstance(faces[0], dict):
        mana_cost = str(faces[0].get("mana_cost") or "")
    colors = "".join(c for c in (sc.get("colors") or []) if c in "WUBRG")
    if not colors and sc.get("color_identity"):
        colors = "".join(c for c in (sc.get("color_identity") or []) if c in "WUBRG")
    return {
        "name": str(sc.get("name") or "")[:120],
        "cost": mana_cost[:60],
        "type": str(sc.get("type_line") or "")[:120],
        "power": str(sc.get("power") or "")[:12],
        "toughness": str(sc.get("toughness") or "")[:12],
        "colors": colors[:5],
        "rarity": str(sc.get("rarity") or "").lower()[:16],
        "text": oracle[:1200],
        "img": _sanitize_img_url(img_uris.get("normal") or img_uris.get("small")),
        "art": _sanitize_img_url(img_uris.get("art_crop") or img_uris.get("normal")),
    }


def _merge_card_entry(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for field in ("name", "cost", "type", "power", "toughness", "colors", "rarity", "text", "img", "art"):
        cur = dst.get(field)
        if src.get(field) and (
            not cur
            or (field == "name" and _is_placeholder_name(cur))
            or (field in ("img", "art") and "api.scryfall.com" in str(cur))
        ):
            dst[field] = src[field]


def _pick_featured_card(cards: dict[str, dict[str, Any]], steps: list[dict[str, Any]]) -> tuple[str, str]:
    """Pick an iconic non-land card (preferring commander/mythic/rare) for OG embeds."""
    rarity_rank = {"mythic": 4, "rare": 3, "uncommon": 2, "common": 1}
    seen_order: list[str] = []
    # Prefer command zone cards first, then permanents on your battlefield
    for st in steps:
        you = st.get("you") or {}
        for zkey in ("cmd", "bf", "hand"):
            for item in you.get(zkey) or []:
                gid = str(item.get("gid") or "")
                if gid and gid not in seen_order:
                    seen_order.append(gid)
    for gid in cards:
        if gid not in seen_order:
            seen_order.append(gid)

    best_score = -1
    best_name = ""
    best_art = ""
    for gid in seen_order:
        c = cards.get(gid)
        if not isinstance(c, dict):
            continue
        art = _sanitize_img_url(c.get("art") or c.get("img"))
        name = str(c.get("name") or "")
        if not name or not art:
            continue
        tline = str(c.get("type") or "").lower()
        is_land = "land" in tline and "creature" not in tline
        score = (0 if is_land else 10) + rarity_rank.get(str(c.get("rarity") or "").lower(), 0)
        if "cards.scryfall.io" in art:
            score += 2
        if score > best_score:
            best_score = score
            best_name = name
            best_art = art
    return best_name, best_art


# ---------------------------------------------------------------------------
# Standalone GRE match-bundle -> lightweight replay extractor
# ---------------------------------------------------------------------------


def _format_phase_label(phase: str, step: str) -> str:
    if step and step in _STEP_LABELS:
        return _STEP_LABELS[step]
    if phase and phase in _PHASE_LABELS:
        return _PHASE_LABELS[phase]
    raw = (step or phase or "").replace("Step_", "").replace("Phase_", "")
    return raw or "Turn"


def _clean_counter_name(raw: str) -> str:
    if raw in _COUNTER_LABELS:
        return _COUNTER_LABELS[raw]
    return raw.replace("CounterType_", "").replace("_", " ").strip()[:24]


def _extract_gre_messages(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    pl = bundle.get("player_log")
    if not isinstance(pl, dict):
        return []
    events = pl.get("events")
    if not isinstance(events, list):
        return []
    msgs: list[dict[str, Any]] = []
    for ev in events:
        raw_json = ev.get("json") if isinstance(ev, dict) else None
        if not isinstance(raw_json, str) or not raw_json:
            continue
        try:
            obj = json.loads(raw_json)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        gre_ev = obj.get("greToClientEvent")
        if isinstance(gre_ev, dict):
            for m in gre_ev.get("greToClientMessages") or []:
                if isinstance(m, dict):
                    msgs.append(m)
        elif obj.get("type", "").startswith("GREMessageType_"):
            msgs.append(obj)
    return msgs


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _parse_decision_note(dec: dict[str, Any]) -> tuple[int, Optional[dict[str, Any]]]:
    """Extract (turn_number, compact_coach_note) from either real MatchPacket or flat dicts."""
    raw_turn = dec.get("turn")
    phase = str(dec.get("phase") or "")
    if isinstance(raw_turn, dict):
        turn = _safe_int(raw_turn.get("turn_number"), 0)
        if not phase:
            phase = str(raw_turn.get("phase") or "")
    else:
        turn = _safe_int(raw_turn, 0)

    pd = dec.get("pending_decision") if isinstance(dec.get("pending_decision"), dict) else {}
    dtype = str(
        dec.get("decision_type") or dec.get("type") or pd.get("request_type") or pd.get("decision_type") or ""
    ).strip()
    reason = str(
        dec.get("explanation") or dec.get("reason") or dec.get("summary") or dec.get("advice") or ""
    ).strip()

    chosen = str(dec.get("chosen") or dec.get("chosen_action") or "").strip()
    if not chosen:
        chosen_opts = dec.get("chosen_options")
        opts = pd.get("options") if isinstance(pd.get("options"), list) else []
        if isinstance(chosen_opts, list) and chosen_opts:
            resolved: list[str] = []
            for tok in chosen_opts[:4]:
                st = str(tok or "").strip()
                if st.startswith("idx:") and st[4:].isdigit():
                    oi = int(st[4:])
                    if 0 <= oi < len(opts) and isinstance(opts[oi], dict):
                        lbl = str(
                            opts[oi].get("label") or opts[oi].get("text") or opts[oi].get("description") or ""
                        ).strip()
                        if lbl:
                            resolved.append(lbl)
                            continue
                if st and not st.startswith("idx:"):
                    resolved.append(st)
            chosen = ", ".join(resolved)
    if not chosen and reason:
        first_sent = reason.split(". ", 1)[0].strip()
        chosen = first_sent[:160]

    if not chosen and not reason:
        return turn, None
    return turn, {
        "phase": phase[:40],
        "chosen": chosen[:200],
        "summary": reason[:320],
        "kind": dtype.replace("GREMessageType_", "").replace("Req", "")[:40],
    }


def _index_coach_notes(bundle: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
    """Index brief coach / autopilot decision summaries by turn number."""
    by_turn: dict[int, list[dict[str, Any]]] = {}
    packet = bundle.get("packet")
    if isinstance(packet, dict):
        for dec in packet.get("decisions") or []:
            if not isinstance(dec, dict):
                continue
            turn, note = _parse_decision_note(dec)
            if note is not None:
                by_turn.setdefault(turn, []).append(note)
    for adv in bundle.get("advice_history") or []:
        if not isinstance(adv, dict):
            continue
        raw_t = adv.get("turn")
        turn = _safe_int(raw_t.get("turn_number") if isinstance(raw_t, dict) else raw_t, 0)
        text = str(adv.get("advice") or adv.get("text") or "").strip()
        if not text:
            continue
        by_turn.setdefault(turn, []).append(
            {
                "phase": str(adv.get("phase") or ""),
                "chosen": "",
                "summary": text[:320],
                "kind": str(adv.get("trigger") or "coach")[:40],
            }
        )
    return by_turn


def _detect_local_seat(bundle: dict[str, Any], gre_msgs: list[dict[str, Any]]) -> int:
    fs = bundle.get("final_state")
    if isinstance(fs, dict):
        seat = fs.get("local_seat_id")
        if isinstance(seat, int) and seat in (1, 2):
            return seat
    for m in gre_msgs:
        seats = m.get("systemSeatIds")
        if isinstance(seats, list) and len(seats) == 1 and seats[0] in (1, 2):
            return int(seats[0])
    return 1


def _harvest_bundle_card_names(bundle: dict[str, Any]) -> dict[int, str]:
    """Walk packet decision snapshots and final_state to recover Arena grp_id -> card name mappings.

    New Arena set printings (e.g. 106xxx basic lands or reprints) often aren't in Scryfall's
    /cards/arena/{id} index yet, but the desktop Coach already resolved their exact names from
    Arena's local Raw_CardDatabase and saved them inside packet/final_state snapshots.
    """
    found: dict[int, str] = {}

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            raw_gid = node.get("grp_id") if "grp_id" in node else node.get("grpId")
            nm = node.get("name")
            if isinstance(raw_gid, int) and raw_gid > 0 and isinstance(nm, str):
                clean = " ".join(nm.split())[:120]
                if clean and not _is_placeholder_name(clean):
                    if raw_gid not in found or (
                        found[raw_gid].endswith(" ability") and not clean.endswith(" ability")
                    ):
                        found[raw_gid] = clean
            for v in node.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    _walk(item)

    _walk(bundle.get("final_state"))
    _walk(bundle.get("packet"))
    return found


def extract_replay_from_bundle(
    bundle: dict[str, Any],
    *,
    match_row: Optional[dict[str, Any]] = None,
    cached_cards: Optional[dict[int, dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Build a compact ``match_replay_v1`` dict from a stored match bundle."""
    cached_cards = cached_cards or {}
    bundle_names = _harvest_bundle_card_names(bundle)
    gre_msgs = _extract_gre_messages(bundle)
    local_seat = _detect_local_seat(bundle, gre_msgs)
    opp_seat = 2 if local_seat == 1 else 1
    coach_by_turn = _index_coach_notes(bundle)

    zones: dict[int, dict[str, Any]] = {}
    objects: dict[int, dict[str, Any]] = {}
    life: dict[int, int] = {1: 20, 2: 20}
    starting_life = 20
    turn_num = 0
    active_seat = local_seat
    phase = ""
    step_raw = ""
    first_player: Optional[str] = None

    cards_dict: dict[str, dict[str, Any]] = {}
    non_token_keys: set[str] = set()

    def _register_card(
        gid: int,
        fallback_name: str = "",
        card_types: Optional[list[str]] = None,
        *,
        subtypes: Optional[list[str]] = None,
        is_token: bool = False,
        power: Any = None,
        toughness: Any = None,
    ) -> None:
        if gid <= 0:
            return
        key = str(gid)
        raw_fallback = " ".join(str(fallback_name or "").split())[:120]
        clean_fallback = "" if _is_placeholder_name(raw_fallback) else raw_fallback
        resolved_name = clean_fallback or bundle_names.get(gid, "")
        if not resolved_name and is_token:
            resolved_name = _fallback_token_name(
                gid, card_types, subtypes, is_token=True, power=power, toughness=toughness
            )
        if not is_token:
            non_token_keys.add(key)
        hit = cached_cards.get(gid) or {}
        hit_type = hit.get("type")
        if key in cards_dict:
            existing = cards_dict[key]
            existing_name = str(existing.get("name") or "")
            if not is_token:
                existing.pop("is_token", None)
                if resolved_name and (
                    _is_placeholder_name(existing_name) or existing_name.endswith(" Token")
                ):
                    existing["name"] = resolved_name
                if str(existing.get("type") or "").startswith("Token "):
                    updated_type = (
                        _clean_type_label(hit_type, is_token=False)
                        if hit_type
                        else _clean_type_label(card_types, subtypes, is_token=False)
                    )
                    if updated_type:
                        existing["type"] = updated_type
            elif resolved_name and _is_placeholder_name(existing_name):
                existing["name"] = resolved_name
            return
        eff_is_token = bool(is_token and key not in non_token_keys)
        type_str = (
            _clean_type_label(hit_type, is_token=eff_is_token)
            if hit_type
            else _clean_type_label(card_types, subtypes, is_token=eff_is_token)
        )
        entry: dict[str, Any] = {
            "name": hit.get("name") or resolved_name or f"Card #{gid}",
            "cost": hit.get("cost") or "",
            "type": type_str,
            "power": hit.get("power") or (str(power) if power is not None else ""),
            "toughness": hit.get("toughness") or (str(toughness) if toughness is not None else ""),
            "colors": hit.get("colors") or "",
            "rarity": hit.get("rarity") or "",
            "text": hit.get("text") or "",
            "img": hit.get("img") or "",
            "art": hit.get("art") or "",
        }
        if eff_is_token:
            entry["is_token"] = True
        cards_dict[key] = entry

    def _zone_ids_by_type(ztype: str, owner_seat: Optional[int] = None) -> list[int]:
        out: list[int] = []
        for z in zones.values():
            if z.get("type") != ztype:
                continue
            if owner_seat is not None and z.get("owner") != owner_seat:
                continue
            out.extend(z.get("ids") or [])
        return out

    def _build_board_snapshot() -> tuple[
        dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]
    ]:
        bf_zone_ids = {zid for zid, z in zones.items() if z.get("type") == "ZoneType_Battlefield"}
        stack_ids = _zone_ids_by_type("ZoneType_Stack")
        my_hand_ids = _zone_ids_by_type("ZoneType_Hand", local_seat)
        opp_hand_ids = _zone_ids_by_type("ZoneType_Hand", opp_seat)
        my_gy_ids = _zone_ids_by_type("ZoneType_Graveyard", local_seat)
        opp_gy_ids = _zone_ids_by_type("ZoneType_Graveyard", opp_seat)
        exile_ids = _zone_ids_by_type("ZoneType_Exile")
        cmd_ids = _zone_ids_by_type("ZoneType_Command")
        my_lib_ids = _zone_ids_by_type("ZoneType_Library", local_seat)
        opp_lib_ids = _zone_ids_by_type("ZoneType_Library", opp_seat)

        def _compact_card(iid: int) -> Optional[dict[str, Any]]:
            o = objects.get(iid)
            if not o or o.get("gid", 0) <= 0:
                return None
            _register_card(
                o["gid"],
                o.get("name", ""),
                o.get("types"),
                subtypes=o.get("subtypes"),
                is_token=bool(o.get("tok")),
                power=o.get("p"),
                toughness=o.get("t"),
            )
            return {"iid": iid, "gid": o["gid"]}

        def _compact_perm(o: dict[str, Any]) -> dict[str, Any]:
            gid = o.get("gid", 0)
            _register_card(
                gid,
                o.get("name", ""),
                o.get("types"),
                subtypes=o.get("subtypes"),
                is_token=bool(o.get("tok")),
                power=o.get("p"),
                toughness=o.get("t"),
            )
            is_land = "CardType_Land" in (o.get("types") or []) and "CardType_Creature" not in (
                o.get("types") or []
            )
            perm: dict[str, Any] = {
                "iid": o["iid"],
                "gid": gid,
                "land": is_land,
            }
            if o.get("tapped"):
                perm["tapped"] = True
            if o.get("sick"):
                perm["sick"] = True
            if o.get("p") is not None:
                perm["p"] = o["p"]
            if o.get("t") is not None:
                perm["t"] = o["t"]
            if o.get("dmg"):
                perm["dmg"] = o["dmg"]
            if o.get("atk"):
                perm["atk"] = True
            if o.get("blk"):
                perm["blk"] = list(o["blk"])
            if o.get("ctr"):
                perm["ctr"] = dict(o["ctr"])
            if o.get("att"):
                perm["att"] = o["att"]
            if o.get("tok"):
                perm["tok"] = True
            return perm

        my_bf: list[dict[str, Any]] = []
        opp_bf: list[dict[str, Any]] = []
        for o in objects.values():
            if o.get("zone") not in bf_zone_ids:
                continue
            if o.get("kind") in ("GameObjectType_Ability", "GameObjectType_Emblem") and o.get("gid", 0) <= 0:
                continue
            if o.get("gid", 0) <= 0:
                continue
            ctrl = o.get("ctrl") or o.get("owner")
            if ctrl == local_seat:
                my_bf.append(_compact_perm(o))
            elif ctrl == opp_seat:
                opp_bf.append(_compact_perm(o))
        my_bf.sort(key=lambda x: (1 if x.get("land") else 0, x["gid"], x["iid"]))
        opp_bf.sort(key=lambda x: (1 if x.get("land") else 0, x["gid"], x["iid"]))

        my_hand = [c for iid in my_hand_ids if (c := _compact_card(iid)) is not None]
        opp_rev = [c for iid in opp_hand_ids if (c := _compact_card(iid)) is not None]
        my_gy = [c for iid in my_gy_ids if (c := _compact_card(iid)) is not None]
        opp_gy = [c for iid in opp_gy_ids if (c := _compact_card(iid)) is not None]

        my_ex: list[dict[str, Any]] = []
        opp_ex: list[dict[str, Any]] = []
        for iid in exile_ids:
            o = objects.get(iid)
            if not o or o.get("gid", 0) <= 0:
                continue
            c = _compact_card(iid)
            if c is None:
                continue
            if o.get("owner") == local_seat:
                my_ex.append(c)
            else:
                opp_ex.append(c)

        my_cmd: list[dict[str, Any]] = []
        opp_cmd: list[dict[str, Any]] = []
        for iid in cmd_ids:
            o = objects.get(iid)
            if not o or o.get("gid", 0) <= 0:
                continue
            c = _compact_card(iid)
            if c is None:
                continue
            if o.get("owner") == local_seat:
                my_cmd.append(c)
            else:
                opp_cmd.append(c)

        stack: list[dict[str, Any]] = []
        for iid in reversed(stack_ids):
            o = objects.get(iid)
            if not o or o.get("gid", 0) <= 0:
                continue
            _register_card(o["gid"], o.get("name", ""), o.get("types"), subtypes=o.get("subtypes"))
            stack.append(
                {
                    "iid": iid,
                    "gid": o["gid"],
                    "ctrl": "you" if (o.get("ctrl") or o.get("owner")) == local_seat else "opp",
                    "ability": o.get("kind") == "GameObjectType_Ability",
                }
            )

        you_snap = {
            "life": life.get(local_seat, starting_life),
            "lib": len(my_lib_ids),
            "hand": my_hand,
            "bf": my_bf,
            "gy": my_gy,
            "ex": my_ex,
            "cmd": my_cmd,
        }
        opp_snap = {
            "life": life.get(opp_seat, starting_life),
            "lib": len(opp_lib_ids),
            "hand_n": len(opp_hand_ids),
            "hand_rev": opp_rev,
            "bf": opp_bf,
            "gy": opp_gy,
            "ex": opp_ex,
            "cmd": opp_cmd,
        }
        sig = {
            "t": turn_num,
            "a": active_seat,
            "p": phase,
            "s": step_raw,
            "yl": you_snap["life"],
            "ol": opp_snap["life"],
            "yh": tuple(c["iid"] for c in my_hand),
            "oh": opp_snap["hand_n"],
            "yb": tuple(
                (
                    p["iid"],
                    p.get("tapped", False),
                    p.get("p"),
                    p.get("t"),
                    p.get("dmg", 0),
                    p.get("atk", False),
                    tuple(p.get("blk") or ()),
                    tuple(sorted((p.get("ctr") or {}).items())),
                )
                for p in my_bf
            ),
            "ob": tuple(
                (
                    p["iid"],
                    p.get("tapped", False),
                    p.get("p"),
                    p.get("t"),
                    p.get("dmg", 0),
                    p.get("atk", False),
                    tuple(p.get("blk") or ()),
                    tuple(sorted((p.get("ctr") or {}).items())),
                )
                for p in opp_bf
            ),
            "st": tuple(s["iid"] for s in stack),
            "yg": len(my_gy),
            "og": len(opp_gy),
        }
        return you_snap, opp_snap, stack, sig

    def _describe_diff(
        prev: Optional[dict[str, Any]],
        cur_you: dict[str, Any],
        cur_opp: dict[str, Any],
        cur_stack: list[dict[str, Any]],
        cur_turn: int,
        cur_active: str,
        cur_phase: str,
    ) -> list[dict[str, Any]]:
        ev_list: list[dict[str, Any]] = []
        if prev is None:
            ev_list.append({"kind": "start", "actor": cur_active, "text": f"Turn {cur_turn or 1} begins"})
            return ev_list

        prev_you = prev["you"]
        prev_opp = prev["opp"]
        prev_stack_iids = {s["iid"] for s in prev.get("stack") or []}

        if cur_turn != prev["t"]:
            who = "Your" if cur_active == "you" else "Opponent's"
            ev_list.append({"kind": "turn", "actor": cur_active, "text": f"Turn {cur_turn} — {who} turn"})

        for side_key, label, cur_s, prev_s in (
            ("you", "You", cur_you, prev_you),
            ("opp", "Opponent", cur_opp, prev_opp),
        ):
            # New battlefield permanents
            prev_bf = {p["iid"] for p in prev_s.get("bf") or []}
            for p in cur_s.get("bf") or []:
                if p["iid"] not in prev_bf:
                    cname = (cards_dict.get(str(p["gid"])) or {}).get("name") or f"Card #{p['gid']}"
                    if p.get("land"):
                        ev_list.append(
                            {
                                "kind": "land",
                                "actor": side_key,
                                "gid": p["gid"],
                                "text": f"{label} played {cname}",
                            }
                        )
                    else:
                        ev_list.append(
                            {
                                "kind": "enter",
                                "actor": side_key,
                                "gid": p["gid"],
                                "text": f"{label} put {cname} onto the battlefield",
                            }
                        )
            # Attackers declared
            prev_atk = {p["iid"] for p in prev_s.get("bf") or [] if p.get("atk")}
            new_atk = [p for p in cur_s.get("bf") or [] if p.get("atk") and p["iid"] not in prev_atk]
            if new_atk:
                names = ", ".join(
                    (cards_dict.get(str(p["gid"])) or {}).get("name") or f"Card #{p['gid']}"
                    for p in new_atk[:4]
                )
                extra = f" (+{len(new_atk) - 4})" if len(new_atk) > 4 else ""
                ev_list.append(
                    {
                        "kind": "combat",
                        "actor": side_key,
                        "gid": new_atk[0]["gid"],
                        "text": f"{label} attacked with {names}{extra}",
                    }
                )
            # Life changes
            if cur_s["life"] != prev_s["life"]:
                diff = cur_s["life"] - prev_s["life"]
                sign = "+" if diff > 0 else ""
                ev_list.append(
                    {
                        "kind": "life",
                        "actor": side_key,
                        "text": f"{label} life: {prev_s['life']} → {cur_s['life']} ({sign}{diff})",
                    }
                )
            # New graveyard cards
            prev_gy = {c["iid"] for c in prev_s.get("gy") or []}
            for c in cur_s.get("gy") or []:
                if c["iid"] not in prev_gy:
                    cname = (cards_dict.get(str(c["gid"])) or {}).get("name") or f"Card #{c['gid']}"
                    ev_list.append(
                        {
                            "kind": "gy",
                            "actor": side_key,
                            "gid": c["gid"],
                            "text": f"{cname} went to {label.lower()}'s graveyard",
                        }
                    )

        # New spells / abilities on the stack
        for s in cur_stack:
            if s["iid"] not in prev_stack_iids:
                cname = (cards_dict.get(str(s["gid"])) or {}).get("name") or f"Card #{s['gid']}"
                who = "You" if s["ctrl"] == "you" else "Opponent"
                verb = "activated" if s.get("ability") else "cast"
                ev_list.append(
                    {"kind": "cast", "actor": s["ctrl"], "gid": s["gid"], "text": f"{who} {verb} {cname}"}
                )

        if not ev_list and cur_phase != prev.get("phase"):
            ev_list.append({"kind": "phase", "actor": cur_active, "text": f"Phase: {cur_phase}"})
        return ev_list[:8]

    steps: list[dict[str, Any]] = []
    last_sig: Optional[dict[str, Any]] = None
    used_coach_turns: set[int] = set()

    for msg in gre_msgs:
        if msg.get("type") != "GREMessageType_GameStateMessage":
            continue
        gsm = msg.get("gameStateMessage")
        if not isinstance(gsm, dict):
            continue
        if gsm.get("type") == "GameStateType_Full":
            zones.clear()
            objects.clear()
        for zid in gsm.get("diffDeletedInstanceIds") or []:
            objects.pop(int(zid), None)
        for z in gsm.get("zones") or []:
            if not isinstance(z, dict) or "zoneId" not in z:
                continue
            zid = int(z["zoneId"])
            existing = zones.get(zid) or {}
            zones[zid] = {
                "type": z.get("type") or existing.get("type") or "",
                "owner": int(z.get("ownerSeatId") or existing.get("owner") or 0),
                "ids": [int(x) for x in z.get("objectInstanceIds")]
                if "objectInstanceIds" in z
                else list(existing.get("ids") or []),
            }
        for o in gsm.get("gameObjects") or []:
            if not isinstance(o, dict) or "instanceId" not in o:
                continue
            iid = int(o["instanceId"])
            prev_o = objects.get(iid) or {"iid": iid}
            gid = int(o.get("grpId") or prev_o.get("gid") or 0)
            ctrs: dict[str, int] = {}
            for c in o.get("counters") or []:
                if isinstance(c, dict) and int(c.get("count") or 0) > 0:
                    ctrs[_clean_counter_name(str(c.get("type") or ""))] = int(c["count"])
            if not ctrs and "counters" not in o:
                ctrs = dict(prev_o.get("ctr") or {})
            blk: list[int] = []
            binfo = o.get("blockInfo")
            if isinstance(binfo, dict) and isinstance(binfo.get("attackerIds"), list):
                blk = [int(a) for a in binfo["attackerIds"] if isinstance(a, int)]
            elif "blockInfo" not in o:
                blk = list(prev_o.get("blk") or [])
            atk_state = str(o.get("attackState") or prev_o.get("attackState") or "")
            is_atk = atk_state in ("AttackState_Attacking", "AttackState_Declared")
            p_val = (
                o["power"]["value"]
                if isinstance(o.get("power"), dict) and "value" in o["power"]
                else prev_o.get("p")
            )
            t_val = (
                o["toughness"]["value"]
                if isinstance(o.get("toughness"), dict) and "value" in o["toughness"]
                else prev_o.get("t")
            )
            objects[iid] = {
                "iid": iid,
                "gid": gid,
                "zone": int(o.get("zoneId") or prev_o.get("zone") or 0),
                "owner": int(o.get("ownerSeatId") or prev_o.get("owner") or 0),
                "ctrl": int(o.get("controllerSeatId") or prev_o.get("ctrl") or 0),
                "types": list(o.get("cardTypes")) if "cardTypes" in o else list(prev_o.get("types") or []),
                "subtypes": list(o.get("subtypes"))
                if "subtypes" in o
                else list(prev_o.get("subtypes") or []),
                "kind": str(o.get("type") or prev_o.get("kind") or ""),
                "tapped": bool(o.get("isTapped")) if "isTapped" in o else bool(prev_o.get("tapped")),
                "sick": bool(o.get("hasSummoningSickness"))
                if "hasSummoningSickness" in o
                else bool(prev_o.get("sick")),
                "p": p_val,
                "t": t_val,
                "dmg": int(o.get("damage") or 0) if "damage" in o else int(prev_o.get("dmg") or 0),
                "attackState": atk_state,
                "atk": is_atk,
                "blk": blk,
                "ctr": ctrs,
                "att": int(o.get("parentId") or 0) if o.get("parentId") else (prev_o.get("att") or 0),
                "tok": str(o.get("type") or prev_o.get("kind") or "") == "GameObjectType_Token",
            }
        for p in gsm.get("players") or []:
            if not isinstance(p, dict):
                continue
            seat = int(p.get("systemSeatNumber") or p.get("seatId") or 0)
            if seat in (1, 2) and "lifeTotal" in p:
                val = int(p["lifeTotal"])
                if turn_num <= 1 and val in (20, 25, 40):
                    starting_life = val
                life[seat] = val
        ti = gsm.get("turnInfo")
        if isinstance(ti, dict):
            if ti.get("turnNumber"):
                turn_num = int(ti["turnNumber"])
            if ti.get("activePlayer") in (1, 2):
                active_seat = int(ti["activePlayer"])
                if first_player is None and turn_num == 1:
                    first_player = "you" if active_seat == local_seat else "opp"
            if ti.get("phase"):
                phase = str(ti["phase"])
            if "step" in ti:
                step_raw = str(ti.get("step") or "")

        if turn_num <= 0 and not objects:
            continue
        you_snap, opp_snap, stack_snap, sig = _build_board_snapshot()
        if last_sig == sig:
            continue
        # Avoid tiny step spam when only tapping mana lands without other changes, unless capped
        phase_label = _format_phase_label(phase, step_raw)
        active_label = "you" if active_seat == local_seat else "opp"
        prev_step = steps[-1] if steps else None
        ev_items = _describe_diff(
            prev_step, you_snap, opp_snap, stack_snap, turn_num, active_label, phase_label
        )

        coach_note = None
        if turn_num not in used_coach_turns and coach_by_turn.get(turn_num):
            used_coach_turns.add(turn_num)
            notes = coach_by_turn[turn_num]
            coach_note = notes[0]

        steps.append(
            {
                "i": len(steps),
                "t": max(1, turn_num),
                "active": active_label,
                "phase": phase_label,
                "phase_raw": phase,
                "step_raw": step_raw,
                "you": you_snap,
                "opp": opp_snap,
                "stack": stack_snap,
                "events": ev_items,
                "coach": coach_note,
            }
        )
        last_sig = sig
        if len(steps) >= MAX_STEPS:
            break

    # Fallback: if Player.log had no GRE messages (e.g. truncated), synthesize from final_state + packet
    if not steps:
        steps, cards_dict = _fallback_steps_from_packet_and_final(bundle, cached_cards, local_seat)

    # Extract summary metadata
    fs = bundle.get("final_state") if isinstance(bundle.get("final_state"), dict) else {}
    dims = match_bundles._outcome_dimensions(bundle)
    result = str((match_row or {}).get("result") or bundle.get("result") or "unknown").strip().lower()
    format_name = str(
        (match_row or {}).get("format_name") or dims.get("format_name") or fs.get("format_name") or ""
    ).strip()
    deck_name = str((match_row or {}).get("deck_name") or dims.get("deck_name") or "").strip()
    autopilot = (match_row or {}).get("autopilot")
    if autopilot is None:
        autopilot = dims.get("autopilot_enabled")
    played_at = float((match_row or {}).get("played_at") or bundle.get("started_at") or time.time())
    total_turns = max([s["t"] for s in steps], default=int((match_row or {}).get("turns") or 0))
    deck_colors = str((match_row or {}).get("deck_colors") or "")
    opp_colors = str((match_row or {}).get("opponent_colors") or "")

    return {
        "v": REPLAY_SCHEMA_VERSION,
        "match_id": str(bundle.get("match_id") or (match_row or {}).get("match_id") or ""),
        "meta": {
            "result": result,
            "format_name": format_name,
            "format_bucket": profiles.canonical_format_bucket(format_name),
            "deck_name": deck_name,
            "deck_colors": deck_colors,
            "opponent_colors": opp_colors,
            "autopilot": None if autopilot is None else bool(autopilot),
            "turns": total_turns,
            "played_at": played_at,
            "starting_life": starting_life,
            "first_player": first_player or "you",
        },
        "cards": cards_dict,
        "steps": steps,
    }


def _fallback_steps_from_packet_and_final(
    bundle: dict[str, Any],
    cached_cards: dict[int, dict[str, Any]],
    local_seat: int,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Synthesize replay steps from packet decision snapshots or final_state when GRE log is absent."""
    cards: dict[str, dict[str, Any]] = {}
    non_token_keys: set[str] = set()
    steps: list[dict[str, Any]] = []

    def _reg_obj(obj: dict[str, Any]) -> Optional[dict[str, Any]]:
        gid = int(obj.get("grp_id") or obj.get("grpId") or 0)
        raw_name = " ".join(str(obj.get("name") or "").split())[:120]
        name = "" if _is_placeholder_name(raw_name) else raw_name
        is_token = str(obj.get("object_kind") or "").upper() == "TOKEN"
        if gid <= 0 and not name:
            return None
        if not name and is_token:
            name = _fallback_token_name(
                gid,
                obj.get("card_types"),
                obj.get("subtypes"),
                is_token=True,
                power=obj.get("power"),
                toughness=obj.get("toughness"),
            )
        key = str(gid) if gid > 0 else f"n:{name.lower()}"
        if not is_token:
            non_token_keys.add(key)
        hit = cached_cards.get(gid) if gid > 0 else {}
        raw_type = (hit or {}).get("type") or obj.get("type_line")
        if key in cards:
            existing = cards[key]
            existing_name = str(existing.get("name") or "")
            if not is_token:
                existing.pop("is_token", None)
                if name and (_is_placeholder_name(existing_name) or existing_name.endswith(" Token")):
                    existing["name"] = name
                if str(existing.get("type") or "").startswith("Token "):
                    updated_type = (
                        _clean_type_label(raw_type, is_token=False)
                        if raw_type
                        else _clean_type_label(obj.get("card_types"), obj.get("subtypes"), is_token=False)
                    )
                    if updated_type:
                        existing["type"] = updated_type
            elif name and _is_placeholder_name(existing_name):
                existing["name"] = name
        else:
            eff_is_token = bool(is_token and key not in non_token_keys)
            clean_type = (
                _clean_type_label(raw_type, is_token=eff_is_token)
                if raw_type
                else _clean_type_label(obj.get("card_types"), obj.get("subtypes"), is_token=eff_is_token)
            )
            entry: dict[str, Any] = {
                "name": name or (hit or {}).get("name") or f"Card #{gid}",
                "cost": (hit or {}).get("cost") or str(obj.get("mana_cost") or ""),
                "type": clean_type,
                "colors": (hit or {}).get("colors") or "",
                "rarity": (hit or {}).get("rarity") or "",
                "text": (hit or {}).get("text") or str(obj.get("oracle_text") or ""),
                "img": (hit or {}).get("img") or "",
                "art": (hit or {}).get("art") or "",
            }
            if eff_is_token:
                entry["is_token"] = True
            cards[key] = entry
        return {"iid": int(obj.get("instance_id") or len(cards)), "gid": gid if gid > 0 else key}

    def _from_state_dict(
        st: dict[str, Any], idx: int, coach: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        raw_turn = st.get("turn")
        raw_ti = st.get("turn_info") or (raw_turn if isinstance(raw_turn, dict) else {})
        ti = raw_ti if isinstance(raw_ti, dict) else {}
        turn_val = ti.get("turn_number") or (raw_turn if isinstance(raw_turn, (int, float)) else 0) or 1
        turn = int(turn_val)
        active = "you" if ti.get("active_player") == local_seat else "opp"
        phase = _format_phase_label(str(ti.get("phase") or ""), str(ti.get("step") or ""))
        you_life = 20
        opp_life = 20
        for p in st.get("players") or []:
            if not isinstance(p, dict):
                continue
            if p.get("is_local") or p.get("seat_id") == local_seat:
                you_life = int(p.get("life_total", 20))
            else:
                opp_life = int(p.get("life_total", 20))
        zones = st.get("zones") or {}
        my_bf, opp_bf = [], []
        for obj in zones.get("battlefield") or []:
            if not isinstance(obj, dict):
                continue
            c = _reg_obj(obj)
            if not c:
                continue
            perm = {
                **c,
                "land": "Land" in str(obj.get("type_line") or "")
                and "Creature" not in str(obj.get("type_line") or ""),
                "tapped": bool(obj.get("is_tapped")),
                "p": obj.get("power"),
                "t": obj.get("toughness"),
                "dmg": int(obj.get("damage") or 0),
                "atk": bool(obj.get("is_attacking")),
            }
            ctrl = obj.get("controller_seat_id") or obj.get("owner_seat_id")
            if ctrl == local_seat:
                my_bf.append(perm)
            else:
                opp_bf.append(perm)
        my_hand = [c for o in (zones.get("my_hand") or []) if isinstance(o, dict) and (c := _reg_obj(o))]
        return {
            "i": idx,
            "t": max(1, turn),
            "active": active,
            "phase": phase,
            "phase_raw": str(ti.get("phase") or ""),
            "step_raw": str(ti.get("step") or ""),
            "you": {
                "life": you_life,
                "lib": int(zones.get("library_count") or 0)
                if str(zones.get("library_count") or "").isdigit()
                else 0,
                "hand": my_hand,
                "bf": my_bf,
                "gy": [],
                "ex": [],
                "cmd": [],
            },
            "opp": {
                "life": opp_life,
                "lib": int(zones.get("opponent_library_count") or 0)
                if str(zones.get("opponent_library_count") or "").isdigit()
                else 0,
                "hand_n": int(zones.get("opponent_hand_count") or 0),
                "hand_rev": [],
                "bf": opp_bf,
                "gy": [],
                "ex": [],
                "cmd": [],
            },
            "stack": [],
            "events": [
                {
                    "kind": "coach" if coach else "phase",
                    "actor": active,
                    "text": (coach or {}).get("chosen") or f"Turn {turn} · {phase}",
                }
            ],
            "coach": coach,
        }

    packet = bundle.get("packet")
    if isinstance(packet, dict):
        for dec in (packet.get("decisions") or [])[:MAX_STEPS]:
            if not isinstance(dec, dict):
                continue
            snap = dec.get("state_snapshot") or dec.get("snapshot")
            if isinstance(snap, dict):
                _t, coach = _parse_decision_note(dec)
                steps.append(_from_state_dict(snap, len(steps), coach=coach))
    fs = bundle.get("final_state")
    if isinstance(fs, dict):
        steps.append(_from_state_dict(fs, len(steps), coach=None))
    return steps, cards


# ---------------------------------------------------------------------------
# Full ("everything") bug-report diagnostics builder
# ---------------------------------------------------------------------------


def build_bug_diagnostics_payload(
    *,
    bug_id: str,
    title: str,
    category: str,
    note: str,
    app_version: str = "",
    platform: str = "",
    thread_url: str = "",
    report_data: Optional[dict[str, Any]] = None,
    bundle: Optional[dict[str, Any]] = None,
    screenshots: Optional[list[tuple[str, bytes]]] = None,
) -> dict[str, Any]:
    """Assemble the private full-diagnostics artifact for a bug-report match replay."""
    decisions: list[dict[str, Any]] = []
    advice_history: list[dict[str, Any]] = []
    coach_log: list[str] = []

    if isinstance(bundle, dict):
        packet = bundle.get("packet")
        if isinstance(packet, dict):
            decisions = list(packet.get("decisions") or [])[:250]
        advice_history = list(bundle.get("advice_history") or [])[:100]
        clog = bundle.get("coach_log")
        if isinstance(clog, dict):
            coach_log = [str(ln) for ln in (clog.get("lines") or [])][-800:]
    if isinstance(report_data, dict):
        if not advice_history and isinstance(report_data.get("advice_history"), list):
            advice_history = list(report_data["advice_history"])[:100]
        if not coach_log and isinstance(report_data.get("recent_logs"), list):
            coach_log = [str(ln) for ln in report_data["recent_logs"]][-800:]

    shot_items = []
    for idx, (fname, raw_png) in enumerate((screenshots or [])[:4]):
        shot_items.append(
            {
                "index": idx,
                "name": str(fname or f"screenshot_{idx + 1}.png"),
                "bytes": len(raw_png),
                "png_b64": base64.b64encode(raw_png).decode("ascii"),
            }
        )

    return {
        "v": 1,
        "bug_id": bug_id,
        "title": title,
        "category": category,
        "note": note,
        "app_version": app_version,
        "platform": platform,
        "thread_url": thread_url,
        "created_at": time.time(),
        "decisions": decisions,
        "advice_history": advice_history,
        "coach_log": coach_log,
        "screenshots": shot_items,
        "report_summary": {
            k: v
            for k, v in (report_data or {}).items()
            if k not in ("recent_logs", "log_tail", "player_log", "events", "advice_history")
        },
    }


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------


def _relative_replay_path(owner: str, share_id: str, *, is_diag: bool = False) -> str:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if is_diag:
        return f"diag/{day}/{owner}/{share_id}.diag.json.gz"
    return f"{day}/{owner}/{share_id}.json.gz"


def _write_gz_json(root: Path, rel: str, payload: dict[str, Any]) -> int:
    match_bundles._enforce_free_space(root)
    target = match_bundles._safe_target(root, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = gzip.compress(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    )
    tmp = target.with_name(f"{target.name}.{secrets.token_hex(6)}.part")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return len(raw)


def _read_gz_json(root: Path, rel: str) -> Optional[dict[str, Any]]:
    if not rel:
        return None
    try:
        target = match_bundles._safe_target(root, rel)
        if not target.is_file():
            return None
        return json.loads(gzip.decompress(target.read_bytes()).decode("utf-8"))
    except Exception as exc:
        logger.warning("Failed to read replay payload %s: %s", rel, exc)
        return None


def _sanitize_replay_payload(payload: dict[str, Any], match_id: str) -> dict[str, Any]:
    """Validate and normalize an uploaded light replay dict, enforcing strict redaction."""
    meta_in = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    cards_in = payload.get("cards") if isinstance(payload.get("cards"), dict) else {}
    steps_in = payload.get("steps") if isinstance(payload.get("steps"), list) else []

    if not steps_in:
        raise HTTPException(422, "Replay must include at least one step.")

    cards_clean: dict[str, dict[str, Any]] = {}
    for k, c in list(cards_in.items())[:MAX_CARDS]:
        if not isinstance(c, dict):
            continue
        ckey = str(k).strip()[:64]
        if not ckey:
            continue
        is_tok = c.get("is_token") is True or c.get("token") is True
        card_entry = {
            "name": " ".join(str(c.get("name") or "").split())[:120],
            "cost": str(c.get("cost") or "")[:60],
            "type": _clean_type_label(str(c.get("type") or ""), is_token=is_tok)[:120],
            "power": str(c.get("power") or "")[:12],
            "toughness": str(c.get("toughness") or "")[:12],
            "colors": "".join(ch for ch in str(c.get("colors") or "").upper() if ch in "WUBRG")[:5],
            "rarity": str(c.get("rarity") or "").lower()[:16],
            "text": str(c.get("text") or "")[:1200],
            "img": _sanitize_img_url(c.get("img")),
            "art": _sanitize_img_url(c.get("art")),
        }
        if is_tok:
            card_entry["is_token"] = True
        cards_clean[ckey] = card_entry

    steps_clean: list[dict[str, Any]] = []
    for idx, st in enumerate(steps_in[:MAX_STEPS]):
        if not isinstance(st, dict):
            continue
        you = st.get("you") if isinstance(st.get("you"), dict) else {}
        opp = st.get("opp") if isinstance(st.get("opp"), dict) else {}
        events = []
        for ev in (st.get("events") or [])[:12]:
            if isinstance(ev, dict) and ev.get("text"):
                events.append(
                    {
                        "kind": str(ev.get("kind") or "event")[:24],
                        "actor": "you" if ev.get("actor") == "you" else "opp",
                        "gid": ev.get("gid"),
                        "text": str(ev.get("text") or "")[:240],
                    }
                )
        coach_in = st.get("coach") if isinstance(st.get("coach"), dict) else None
        coach_clean = None
        if coach_in and (coach_in.get("summary") or coach_in.get("chosen")):
            coach_clean = {
                "chosen": str(coach_in.get("chosen") or "")[:200],
                "summary": str(coach_in.get("summary") or "")[:360],
                "kind": str(coach_in.get("kind") or "")[:40],
            }
        steps_clean.append(
            {
                "i": idx,
                "t": max(1, int(st.get("t") or 1)),
                "active": "you" if st.get("active") == "you" else "opp",
                "phase": str(st.get("phase") or "Main 1")[:40],
                "phase_raw": str(st.get("phase_raw") or "")[:40],
                "step_raw": str(st.get("step_raw") or "")[:40],
                "you": {
                    "life": int(you.get("life", 20)),
                    "lib": int(you.get("lib", 0)),
                    "hand": list(you.get("hand") or [])[:30],
                    "bf": list(you.get("bf") or [])[:80],
                    "gy": list(you.get("gy") or [])[:80],
                    "ex": list(you.get("ex") or [])[:80],
                    "cmd": list(you.get("cmd") or [])[:6],
                },
                "opp": {
                    "life": int(opp.get("life", 20)),
                    "lib": int(opp.get("lib", 0)),
                    "hand_n": int(opp.get("hand_n", 0)),
                    "hand_rev": list(opp.get("hand_rev") or [])[:20],
                    "bf": list(opp.get("bf") or [])[:80],
                    "gy": list(opp.get("gy") or [])[:80],
                    "ex": list(opp.get("ex") or [])[:80],
                    "cmd": list(opp.get("cmd") or [])[:6],
                },
                "stack": list(st.get("stack") or [])[:25],
                "events": events,
                "coach": coach_clean,
            }
        )

    result = str(meta_in.get("result") or "unknown").strip().lower()
    if result not in ("win", "loss", "draw", "unknown"):
        result = "unknown"
    fmt_name = " ".join(str(meta_in.get("format_name") or "").split())[:120]
    deck_name = " ".join(str(meta_in.get("deck_name") or "").split())[:120]
    ap = meta_in.get("autopilot")
    ap_bool = None if ap is None else bool(ap)
    turns = int(meta_in.get("turns") or max((s["t"] for s in steps_clean), default=0))

    return {
        "v": REPLAY_SCHEMA_VERSION,
        "match_id": match_id,
        "meta": {
            "result": result,
            "format_name": fmt_name,
            "format_bucket": profiles.canonical_format_bucket(fmt_name),
            "deck_name": deck_name,
            "deck_colors": "".join(c for c in str(meta_in.get("deck_colors") or "").upper() if c in "WUBRG")[
                :5
            ],
            "opponent_colors": "".join(
                c for c in str(meta_in.get("opponent_colors") or "").upper() if c in "WUBRG"
            )[:5],
            "autopilot": ap_bool,
            "turns": turns,
            "played_at": float(meta_in.get("played_at") or time.time()),
            "starting_life": int(meta_in.get("starting_life") or 20),
            "first_player": "opp" if meta_in.get("first_player") == "opp" else "you",
        },
        "cards": cards_clean,
        "steps": steps_clean,
    }


async def store_replay(
    *,
    owner: str,
    match_id: str,
    replay_payload: dict[str, Any],
    source: str = "client",
    tier: str = "light",
    bug_id: str = "",
    bug_thread_url: str = "",
    diag_payload: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Enrich card art, write gzipped replay (and optional diagnostics), and upsert DB index."""
    init_db()
    clean = _sanitize_replay_payload(replay_payload, match_id)
    clean["cards"] = await enrich_cards_with_scryfall(clean["cards"])
    _rewrite_placeholder_event_names(clean["steps"], clean["cards"])
    feat_name, feat_art = _pick_featured_card(clean["cards"], clean["steps"])

    root = replays_root()
    now = time.time()
    meta = clean["meta"]
    ap_val = None if meta["autopilot"] is None else (1 if meta["autopilot"] else 0)

    with _get_db().get_db() as conn:
        existing = conn.execute(
            "SELECT * FROM match_replays WHERE owner = ? AND match_id = ?",
            (owner, match_id),
        ).fetchone()
        if existing:
            share_id = str(existing["share_id"])
            created_at = float(existing["created_at"])
            existing_tier = str(existing["tier"] or "light")
            existing_bug_id = str(existing["bug_id"] or "")
            existing_thread = str(existing["bug_thread_url"] or "")
            existing_diag = str(existing["diag_rel_path"] or "")
            existing_steps = int(existing["step_count"] or 0)
            existing_source = str(existing["source"] or "")
            existing_rel = str(existing["replay_rel_path"] or "")
            existing_size = int(existing["size_bytes"] or 0)
        else:
            share_id = _new_share_id()
            for _ in range(8):
                if not conn.execute("SELECT 1 FROM match_replays WHERE share_id = ?", (share_id,)).fetchone():
                    break
                share_id = _new_share_id()
            created_at = now
            existing_tier = "light"
            existing_bug_id = ""
            existing_thread = ""
            existing_diag = ""
            existing_steps = 0
            existing_source = ""
            existing_rel = ""
            existing_size = 0

    new_steps = len(clean["steps"])
    should_replace_payload = (
        existing is None
        or not existing_rel
        or new_steps > existing_steps
        or (
            new_steps == existing_steps
            and (existing_source in ("client", "client_checked") or source in ("bundle", "bug_report"))
        )
    )
    clean["share_id"] = share_id
    if should_replace_payload:
        rel = _relative_replay_path(owner, share_id, is_diag=False)
        size_bytes = _write_gz_json(root, rel, clean)
    else:
        rel = existing_rel
        size_bytes = existing_size

    diag_rel = existing_diag
    final_tier = "bug_report" if (tier == "bug_report" or existing_tier == "bug_report") else "light"
    final_bug_id = bug_id or existing_bug_id
    final_thread = bug_thread_url or existing_thread
    if diag_payload is not None:
        diag_rel = _relative_replay_path(owner, share_id, is_diag=True)
        _write_gz_json(root, diag_rel, diag_payload)
        final_tier = "bug_report"

    upgrade_sql = (
        "(excluded.step_count > match_replays.step_count "
        "OR (excluded.step_count = match_replays.step_count "
        "AND (match_replays.source IN ('client', 'client_checked') OR excluded.source IN ('bundle', 'bug_report'))))"
    )
    with _get_db().get_db() as conn:
        conn.execute(
            f"""
            INSERT INTO match_replays (
                share_id, owner, match_id, played_at, result, format_name, format_bucket,
                deck_name, deck_colors, opponent_colors, turns, step_count, autopilot,
                tier, source, bug_id, bug_thread_url, replay_rel_path, diag_rel_path,
                size_bytes, featured_card_name, featured_card_art, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(owner, match_id) DO UPDATE SET
                played_at = CASE WHEN excluded.played_at > 0 THEN excluded.played_at ELSE match_replays.played_at END,
                result = CASE WHEN excluded.result NOT IN ('', 'unknown') THEN excluded.result ELSE match_replays.result END,
                format_name = CASE WHEN excluded.format_name != '' THEN excluded.format_name ELSE match_replays.format_name END,
                format_bucket = CASE WHEN excluded.format_bucket != 'other' THEN excluded.format_bucket ELSE match_replays.format_bucket END,
                deck_name = CASE WHEN excluded.deck_name != '' THEN excluded.deck_name ELSE match_replays.deck_name END,
                deck_colors = CASE WHEN excluded.deck_colors != '' THEN excluded.deck_colors ELSE match_replays.deck_colors END,
                opponent_colors = CASE WHEN excluded.opponent_colors != '' THEN excluded.opponent_colors ELSE match_replays.opponent_colors END,
                turns = CASE WHEN {upgrade_sql} AND excluded.turns > 0 THEN excluded.turns WHEN match_replays.turns > 0 THEN match_replays.turns ELSE excluded.turns END,
                step_count = CASE WHEN {upgrade_sql} THEN excluded.step_count ELSE match_replays.step_count END,
                autopilot = COALESCE(excluded.autopilot, match_replays.autopilot),
                tier = CASE WHEN excluded.tier = 'bug_report' THEN 'bug_report' ELSE match_replays.tier END,
                source = CASE WHEN {upgrade_sql} THEN excluded.source ELSE match_replays.source END,
                bug_id = CASE WHEN excluded.bug_id != '' THEN excluded.bug_id ELSE match_replays.bug_id END,
                bug_thread_url = CASE WHEN excluded.bug_thread_url != '' THEN excluded.bug_thread_url ELSE match_replays.bug_thread_url END,
                replay_rel_path = CASE WHEN {upgrade_sql} THEN excluded.replay_rel_path ELSE match_replays.replay_rel_path END,
                diag_rel_path = CASE WHEN excluded.diag_rel_path != '' THEN excluded.diag_rel_path ELSE match_replays.diag_rel_path END,
                size_bytes = CASE WHEN {upgrade_sql} THEN excluded.size_bytes ELSE match_replays.size_bytes END,
                featured_card_name = CASE WHEN {upgrade_sql} AND excluded.featured_card_name != '' THEN excluded.featured_card_name ELSE match_replays.featured_card_name END,
                featured_card_art = CASE WHEN {upgrade_sql} AND excluded.featured_card_art != '' THEN excluded.featured_card_art ELSE match_replays.featured_card_art END,
                updated_at = excluded.updated_at
            """,
            (
                share_id,
                owner,
                match_id[:120],
                float(meta["played_at"]),
                meta["result"],
                meta["format_name"],
                meta["format_bucket"],
                meta["deck_name"],
                meta["deck_colors"],
                meta["opponent_colors"],
                int(meta["turns"]),
                new_steps,
                ap_val,
                final_tier,
                source,
                final_bug_id,
                final_thread,
                rel,
                diag_rel,
                size_bytes,
                feat_name,
                feat_art,
                created_at,
                now,
            ),
        )
        stored_row = conn.execute(
            "SELECT step_count, size_bytes, tier FROM match_replays WHERE owner = ? AND match_id = ?",
            (owner, match_id),
        ).fetchone()
    if source != "bug_report" and share_id:
        try:
            import bug_reports

            await bug_reports.link_replay_to_open_bug_reports(
                owner=owner,
                match_id=match_id,
                share_id=share_id,
                autopilot=ap_val,
            )
        except Exception as exc:
            logger.debug("Post-match bug-report replay link skipped for %s: %s", match_id, exc)
    return {
        "share_id": share_id,
        "url": f"/matches/{share_id}",
        "tier": str(stored_row["tier"]) if stored_row else final_tier,
        "step_count": int(stored_row["step_count"]) if stored_row else new_steps,
        "size_bytes": int(stored_row["size_bytes"]) if stored_row else size_bytes,
    }


async def attach_bug_report_to_match(
    *,
    owner: str,
    match_id: str,
    bug_id: str,
    title: str,
    category: str,
    note: str,
    app_version: str,
    platform: str,
    thread_url: str,
    report_data: Optional[dict[str, Any]] = None,
    screenshots: Optional[list[tuple[str, bytes]]] = None,
) -> Optional[dict[str, Any]]:
    """Upgrade (or build from bundle/report) a match replay to full bug_report diagnostics tier."""
    mid = str(match_id or "").strip()[:120]
    if not owner or not mid:
        return None
    init_db()

    bundle_dict: Optional[dict[str, Any]] = None
    match_row: Optional[dict[str, Any]] = None
    existing_replay_row: Optional[dict[str, Any]] = None

    with _get_db().get_db() as conn:
        er = conn.execute(
            "SELECT * FROM match_replays WHERE owner = ? AND match_id = ?",
            (owner, mid),
        ).fetchone()
        if er:
            existing_replay_row = dict(er)
        mr = conn.execute(
            "SELECT * FROM player_matches WHERE owner = ? AND match_id = ?",
            (owner, mid),
        ).fetchone()
        if mr:
            match_row = dict(mr)
        br = conn.execute(
            "SELECT * FROM match_bundles WHERE owner = ? AND match_id = ? ORDER BY received_at DESC LIMIT 1",
            (owner, mid),
        ).fetchone()
        if br and br["path"]:
            bundle_dict = _read_gz_json(match_bundles.bundle_root(), str(br["path"]))

    diag = build_bug_diagnostics_payload(
        bug_id=bug_id,
        title=title,
        category=category,
        note=note,
        app_version=app_version,
        platform=platform,
        thread_url=thread_url,
        report_data=report_data,
        bundle=bundle_dict,
        screenshots=screenshots,
    )

    # Case 1: replay already exists -> attach private diagnostics without overwriting light replay
    if existing_replay_row and existing_replay_row.get("replay_rel_path"):
        share_id = str(existing_replay_row["share_id"])
        diag_rel = _relative_replay_path(owner, share_id, is_diag=True)
        _write_gz_json(replays_root(), diag_rel, diag)
        with _get_db().get_db() as conn:
            conn.execute(
                """
                UPDATE match_replays
                SET tier = 'bug_report', bug_id = ?, bug_thread_url = ?, diag_rel_path = ?, updated_at = ?
                WHERE share_id = ?
                """,
                (bug_id, thread_url, diag_rel, time.time(), share_id),
            )
        return {"share_id": share_id, "url": f"/matches/{share_id}", "tier": "bug_report"}

    # Case 2: build replay from stored match bundle or embedded report game_state
    replay_payload: Optional[dict[str, Any]] = None
    if bundle_dict:
        replay_payload = extract_replay_from_bundle(bundle_dict, match_row=match_row)
    elif isinstance(report_data, dict):
        synth_bundle = {
            "match_id": mid,
            "result": str((match_row or {}).get("result") or "unknown"),
            "final_state": report_data.get("game_state")
            if isinstance(report_data.get("game_state"), dict)
            else None,
            "advice_history": report_data.get("advice_history")
            if isinstance(report_data.get("advice_history"), list)
            else [],
            "packet": report_data.get("packet") if isinstance(report_data.get("packet"), dict) else None,
        }
        replay_payload = extract_replay_from_bundle(synth_bundle, match_row=match_row)

    if not replay_payload or not replay_payload.get("steps"):
        return None

    return await store_replay(
        owner=owner,
        match_id=mid,
        replay_payload=replay_payload,
        source="bug_report",
        tier="bug_report",
        bug_id=bug_id,
        bug_thread_url=thread_url,
        diag_payload=diag,
    )


# ---------------------------------------------------------------------------
# Lookup helper for Recent Matches tables (profiles.py)
# ---------------------------------------------------------------------------


def lookup_match_replay_links(
    conn,
    owner: str,
    matches: list[dict[str, Any]],
    *,
    is_patron: bool = False,
    replay_mode: str = "off",
    include_private: bool = False,
) -> dict[str, dict[str, Any]]:
    """Return ``match_id -> {replay_url, share_id, tier, bug_id}`` for a list of match dicts.

    Includes:
    1. Existing ``match_replays`` rows permitted by the owner's ``replay_mode`` (or all
       rows when ``include_private=True`` for the signed-in owner's own profile).
    2. Already-uploaded ``match_bundles`` rows for opted-in subscribers (lazy on-demand route
       ``/matches/b/<owner>/<match_id>``).
    """
    if not owner or not matches:
        return {}
    match_ids = [str(m.get("match_id") or "") for m in matches if m.get("match_id")]
    if not match_ids:
        return {}
    ph = ",".join("?" for _ in match_ids)
    out: dict[str, dict[str, Any]] = {}
    effective_mode = profiles.normalize_replay_mode(replay_mode, is_patron=is_patron)
    match_ap_map = {str(m.get("match_id") or ""): m.get("autopilot") for m in matches}

    # Include linked Arena accounts under the same Patron key so replays uploaded
    # before account-specific routing (or under a sibling linked owner) still attach.
    linked_owners = profiles.get_linked_owners(conn, owner)
    search_owners = [owner] + [lo for lo in linked_owners if lo != owner]
    oph = ",".join("?" for _ in search_owners)

    try:
        rows = conn.execute(
            f"""
            SELECT owner, match_id, share_id, tier, bug_id, autopilot
            FROM match_replays
            WHERE owner IN ({oph}) AND match_id IN ({ph})
            """,
            [*search_owners, *match_ids],
        ).fetchall()
    except sqlite3.OperationalError:
        return {}

    rows_sorted = sorted(rows, key=lambda r: 0 if str(r["owner"]) == owner else 1)
    for r in rows_sorted:
        mid = str(r["match_id"])
        if mid in out:
            continue
        ap = match_ap_map.get(mid)
        if ap is None and r["autopilot"] is not None:
            ap = bool(r["autopilot"])
        if not include_private and not replay_mode_allows_match(effective_mode, ap):
            continue
        out[mid] = {
            "replay_url": f"/matches/{r['share_id']}",
            "share_id": str(r["share_id"]),
            "tier": str(r["tier"] or "light"),
            "bug_id": str(r["bug_id"] or ""),
        }

    # On-demand bundle-backed replays for opted-in subscribers
    if effective_mode != "off":
        missing = [mid for mid in match_ids if mid not in out]
        if missing:
            mph = ",".join("?" for _ in missing)
            try:
                bundle_rows = conn.execute(
                    f"""
                    SELECT owner, match_id, autopilot_enabled
                    FROM match_bundles
                    WHERE owner IN ({oph}) AND match_id IN ({mph})
                    """,
                    [*search_owners, *missing],
                ).fetchall()
                bundle_rows_sorted = sorted(bundle_rows, key=lambda br: 0 if str(br["owner"]) == owner else 1)
                for br in bundle_rows_sorted:
                    mid = str(br["match_id"])
                    if mid in out:
                        continue
                    ap = match_ap_map.get(mid)
                    if ap is None and br["autopilot_enabled"] is not None:
                        ap = bool(br["autopilot_enabled"])
                    if replay_mode_allows_match(effective_mode, ap):
                        out[mid] = {
                            "replay_url": f"/matches/b/{quote(owner, safe='')}/{quote(mid, safe='')}",
                            "share_id": "",
                            "tier": "light",
                            "bug_id": "",
                        }
            except Exception as exc:
                logger.debug("match_bundles lookup skipped: %s", exc)
    return out


# ---------------------------------------------------------------------------
# HTTP Routes
# ---------------------------------------------------------------------------


@router.post("/v1/replays")
async def api_upload_replay(request: Request, auth: dict = Depends(match_bundles.authorize_upload)):
    """Upload a lightweight turn-by-turn match replay from the Coach client."""
    raw = await match_bundles._read_body_capped(request, MAX_LIGHT_REPLAY_BODY_BYTES)
    if not raw:
        raise HTTPException(400, "Empty body")
    if raw[:2] == match_bundles.GZIP_MAGIC:
        try:
            raw = _decompress_gzip_capped(raw, MAX_LIGHT_REPLAY_JSON_BYTES)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(400, f"Invalid gzip payload: {exc}") from exc
    if len(raw) > MAX_LIGHT_REPLAY_JSON_BYTES:
        raise HTTPException(413, "Decompressed replay exceeds size limit")
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(400, f"Invalid JSON payload: {exc}") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "Replay payload must be a JSON object")

    _record_client_telemetry(request, auth["license_key"])
    root_owner = match_bundles.owner_of(auth["license_key"])
    match_id = str(body.get("match_id") or "").strip()[:120]
    if not match_id:
        raise HTTPException(422, "match_id is required")

    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    autopilot = meta.get("autopilot")
    arena_account_id = str(
        body.get("arena_account_id")
        or meta.get("arena_account_id")
        or request.headers.get("X-Arena-Account-Id")
        or ""
    ).strip()[:64]

    with _get_db().get_db() as conn:
        owner = profiles.resolve_sync_target_owner(
            conn,
            root_owner,
            arena_account_id,
            auth_source=auth["source"],
        )
        prof = profiles.ensure_profile(conn, owner, auth_source=auth["source"])
        is_patron = bool(prof.get("is_patron")) or auth["source"] == "subscriber"
        effective_mode = profiles.normalize_replay_mode(prof.get("replay_mode"), is_patron=is_patron)

    if not is_patron:
        raise HTTPException(403, "Turn-by-turn match replays require an active Patreon subscription.")
    if not replay_mode_allows_match(effective_mode, autopilot):
        return JSONResponse(
            {
                "ok": True,
                "skipped": True,
                "reason": f"account replay_mode is '{effective_mode}'",
                "replay_mode": effective_mode,
            }
        )

    res = await store_replay(
        owner=owner,
        match_id=match_id,
        replay_payload=body,
        source="client",
        tier="light",
    )
    return JSONResponse({"ok": True, **res})


@router.get("/matches/b/{owner}/{match_id}")
async def resolve_bundle_replay(owner: str, match_id: str, request: Request):
    """On-demand compile a replay from an existing match_bundle and redirect to /matches/<share_id>."""
    init_db()
    clean_owner = owner.strip()[:64]
    clean_mid = match_id.strip()[:120]

    with _get_db().get_db() as conn:
        linked_owners = profiles.get_linked_owners(conn, clean_owner)
        search_owners = [clean_owner] + [lo for lo in linked_owners if lo != clean_owner]
        oph = ",".join("?" for _ in search_owners)

        existing = conn.execute(
            f"SELECT owner, share_id FROM match_replays WHERE owner IN ({oph}) AND match_id = ?",
            [*search_owners, clean_mid],
        ).fetchall()
        if existing:
            existing_sorted = sorted(existing, key=lambda r: 0 if str(r["owner"]) == clean_owner else 1)
            return RedirectResponse(url=f"/matches/{existing_sorted[0]['share_id']}", status_code=302)

        prof = conn.execute(
            "SELECT is_patron, replay_mode FROM player_profiles WHERE owner = ?",
            (clean_owner,),
        ).fetchone()
        if not prof or not bool(prof["is_patron"]):
            raise HTTPException(404, "Replay not available")
        effective_mode = profiles.normalize_replay_mode(prof["replay_mode"], is_patron=True)
        if effective_mode == "off":
            raise HTTPException(404, "Replay not available")

        br_rows = conn.execute(
            f"SELECT * FROM match_bundles WHERE owner IN ({oph}) AND match_id = ? ORDER BY received_at DESC",
            [*search_owners, clean_mid],
        ).fetchall()
        br = sorted(br_rows, key=lambda r: 0 if str(r["owner"]) == clean_owner else 1)[0] if br_rows else None
        if not br or not br["path"]:
            raise HTTPException(404, "Match bundle not found")

        mr = conn.execute(
            "SELECT * FROM player_matches WHERE owner = ? AND match_id = ?",
            (clean_owner, clean_mid),
        ).fetchone()
        match_row = dict(mr) if mr else None
        ap = (match_row or {}).get("autopilot")
        if ap is None and br["autopilot_enabled"] is not None:
            ap = bool(br["autopilot_enabled"])
        if not replay_mode_allows_match(effective_mode, ap):
            raise HTTPException(404, "Replay not enabled for this match type")

        bundle_path = str(br["path"])
        cached_cards = _load_cached_cards(conn, set())

    bundle_dict = _read_gz_json(match_bundles.bundle_root(), bundle_path)
    if not bundle_dict:
        raise HTTPException(404, "Stored match bundle could not be read")

    extracted = extract_replay_from_bundle(bundle_dict, match_row=match_row, cached_cards=cached_cards)
    if not extracted.get("steps"):
        raise HTTPException(404, "No playable turns found in match bundle")

    res = await store_replay(
        owner=clean_owner,
        match_id=clean_mid,
        replay_payload=extracted,
        source="bundle",
        tier="light",
    )
    return RedirectResponse(url=res["url"], status_code=302)


def _resolve_replay_context(conn, share_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM match_replays WHERE share_id = ?", (share_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    prof = conn.execute(
        "SELECT display_name, is_patron, leaderboard_opt_in, replay_mode FROM player_profiles WHERE owner = ?",
        (d["owner"],),
    ).fetchone()
    handle = (prof["display_name"] or "").strip() if prof else ""
    effective_handle = handle or profiles.anonymous_handle(d["owner"])
    is_patron = bool(prof["is_patron"]) if prof else False
    public_profile = bool(prof["leaderboard_opt_in"]) if prof else False
    effective_mode = profiles.normalize_replay_mode(
        prof["replay_mode"] if prof else "off", is_patron=is_patron
    )
    ap = None if d.get("autopilot") is None else bool(d.get("autopilot"))
    d["is_public"] = replay_mode_allows_match(effective_mode, ap)

    # Resolve public deck link if available
    deck_slug = ""
    if d.get("deck_name"):
        drow = conn.execute(
            """
            SELECT slug FROM synced_decks
            WHERE owner = ? AND is_public = 1 AND lower(name) = lower(?)
            ORDER BY updated_at DESC LIMIT 1
            """,
            (d["owner"], d["deck_name"]),
        ).fetchone()
        if drow:
            deck_slug = str(drow["slug"])

    d["player_handle"] = effective_handle
    d["player_is_patron"] = is_patron
    d["player_profile_url"] = f"/players/{quote(effective_handle, safe='')}" if public_profile else ""
    d["deck_slug"] = deck_slug
    d["played_label"] = (
        datetime.fromtimestamp(float(d["played_at"]), tz=timezone.utc).strftime("%Y-%m-%d")
        if float(d.get("played_at") or 0) > 0
        else "—"
    )
    return d


_UPGRADE_LOCKS: dict[str, asyncio.Lock] = {}


def _get_upgrade_lock(share_id: str) -> asyncio.Lock:
    if len(_UPGRADE_LOCKS) > 512:
        for k in [k for k, lk in _UPGRADE_LOCKS.items() if not lk.locked()]:
            _UPGRADE_LOCKS.pop(k, None)
    lock = _UPGRADE_LOCKS.get(share_id)
    if lock is None:
        lock = asyncio.Lock()
        _UPGRADE_LOCKS[share_id] = lock
    return lock


def _seed_match_row_from_ctx(mr: Any, fresh: dict[str, Any]) -> dict[str, Any]:
    seeded: dict[str, Any] = dict(mr) if mr else {}
    for col in ("match_id", "format_name", "deck_name", "deck_colors", "opponent_colors"):
        if not seeded.get(col) and fresh.get(col):
            seeded[col] = fresh[col]
    if str(seeded.get("result") or "").strip().lower() in ("", "unknown") and fresh.get("result"):
        seeded["result"] = fresh["result"]
    for num_col in ("played_at", "turns"):
        if not seeded.get(num_col) and fresh.get(num_col):
            seeded[num_col] = fresh[num_col]
    if seeded.get("autopilot") is None and fresh.get("autopilot") is not None:
        seeded["autopilot"] = fresh["autopilot"]
    return seeded


async def _maybe_upgrade_stale_replay_from_bundle(ctx: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a 1-step client replay from its stored match_bundle while keeping share_id."""
    if ctx.get("source") != "client" or int(ctx.get("step_count") or 0) > 1:
        return ctx
    share_id = str(ctx.get("share_id") or "")
    if not share_id:
        return ctx
    try:
        async with _get_upgrade_lock(share_id):
            with _get_db().get_db() as conn:
                fresh = _resolve_replay_context(conn, share_id)
                if not fresh or fresh.get("source") != "client" or int(fresh.get("step_count") or 0) > 1:
                    return fresh or ctx
                owner = str(fresh.get("owner") or "")
                mid = str(fresh.get("match_id") or "")
                if not owner or not mid:
                    return fresh
                br = conn.execute(
                    "SELECT path FROM match_bundles WHERE owner = ? AND match_id = ? ORDER BY received_at DESC LIMIT 1",
                    (owner, mid),
                ).fetchone()
                if not br or not br["path"]:
                    return fresh
                mr = conn.execute(
                    "SELECT * FROM player_matches WHERE owner = ? AND match_id = ?",
                    (owner, mid),
                ).fetchone()
                bundle_path = str(br["path"])
                match_row = _seed_match_row_from_ctx(mr, fresh)

            def _extract() -> Optional[dict[str, Any]]:
                bundle_dict = _read_gz_json(match_bundles.bundle_root(), bundle_path)
                if not bundle_dict:
                    return None
                return extract_replay_from_bundle(bundle_dict, match_row=match_row, cached_cards={})

            extracted = await asyncio.to_thread(_extract)
            if not extracted or len(extracted.get("steps") or []) <= int(fresh.get("step_count") or 0):
                with _get_db().get_db() as conn:
                    conn.execute(
                        "UPDATE match_replays SET source = 'client_checked' WHERE share_id = ? AND source = 'client'",
                        (share_id,),
                    )
                fresh["source"] = "client_checked"
                return fresh

            await store_replay(
                owner=owner,
                match_id=mid,
                replay_payload=extracted,
                source="bundle",
                tier=str(fresh.get("tier") or "light"),
                bug_id=str(fresh.get("bug_id") or ""),
                bug_thread_url=str(fresh.get("bug_thread_url") or ""),
            )
            with _get_db().get_db() as conn:
                refreshed = _resolve_replay_context(conn, share_id)
            return refreshed or fresh
    except Exception as exc:
        logger.debug("Stale replay upgrade skipped for %s: %s", share_id, exc)
        return ctx


@router.get("/matches/{share_id}", response_class=HTMLResponse)
async def match_replay_page(share_id: str, request: Request):
    """Public shareable turn-by-turn match replay page with Discord OpenGraph metadata."""
    init_db()
    if not _SHARE_ID_RE.fullmatch(share_id):
        raise HTTPException(404, "Match replay not found")
    is_admin = _is_admin_request(request)
    auth = None if is_admin else await profiles.resolve_auth(request, required=False)

    with _get_db().get_db() as conn:
        ctx = _resolve_replay_context(conn, share_id)
    if ctx is None:
        raise HTTPException(404, "Match replay not found")

    is_owner = bool(
        auth and (auth.get("owner") == ctx["owner"] or ctx["owner"] in (auth.get("linked_owners") or ()))
    )
    if not ctx.get("is_public") and not (is_owner or is_admin):
        raise HTTPException(404, "Match replay not found")
    ctx = await _maybe_upgrade_stale_replay_from_bundle(ctx)
    can_view_diagnostics = bool((is_owner or is_admin) and ctx.get("diag_rel_path"))

    res_upper = (ctx.get("result") or "MATCH").upper()
    deck_label = ctx.get("deck_name") or "MTGA Match"
    opp_col = ctx.get("opponent_colors") or ""
    vs_part = f" vs. {opp_col}" if opp_col else ""
    turns_part = f" ({ctx['turns']} turns)" if ctx.get("turns") else ""
    og_title = f"{res_upper} · {deck_label}{vs_part}{turns_part} — mtgacoach Replay"

    mode_label = "Autopilot" if ctx.get("autopilot") == 1 else ("Manual" if ctx.get("autopilot") == 0 else "")
    fmt_label = ctx.get("format_name") or ctx.get("format_bucket") or "MTG Arena"
    desc_parts = [p for p in (fmt_label, mode_label, f"Played by {ctx['player_handle']}") if p]
    og_description = (
        " · ".join(desc_parts) + " — Watch the turn-by-turn board replay with card art on mtgacoach.com."
    )
    base_url = str(request.base_url).rstrip("/")
    og_url = f"{base_url}/matches/{share_id}"
    og_image = ctx.get("featured_card_art") or ""

    is_private_view = bool(can_view_diagnostics or not ctx.get("is_public"))
    resp = state.templates.TemplateResponse(
        request=request,
        name="match_replay.html",
        context={
            "replay": ctx,
            "og_title": og_title,
            "og_description": og_description,
            "og_url": og_url,
            "og_image": og_image,
            "signed_in": auth is not None,
            "is_owner": is_owner,
            "can_view_diagnostics": can_view_diagnostics,
            "discord_invite_url": profiles.get_discord_invite_url(),
        },
    )
    return _replay_security_headers(resp, is_html=True, no_store=is_private_view)


@router.get("/v1/replays/{share_id}")
async def api_get_replay(share_id: str, request: Request):
    """Serve the lightweight cached turn-by-turn replay JSON."""
    init_db()
    if not _SHARE_ID_RE.fullmatch(share_id):
        raise HTTPException(404, "Match replay not found")
    is_admin = _is_admin_request(request)
    auth = None if is_admin else await profiles.resolve_auth(request, required=False)

    with _get_db().get_db() as conn:
        ctx = _resolve_replay_context(conn, share_id)
    if ctx is None:
        raise HTTPException(404, "Match replay not found")

    is_owner = bool(
        auth and (auth.get("owner") == ctx["owner"] or ctx["owner"] in (auth.get("linked_owners") or ()))
    )
    if not ctx.get("is_public") and not (is_owner or is_admin):
        raise HTTPException(404, "Match replay not found")
    ctx = await _maybe_upgrade_stale_replay_from_bundle(ctx)

    data = _read_gz_json(replays_root(), str(ctx.get("replay_rel_path") or ""))
    if not data:
        raise HTTPException(404, "Replay data file missing")

    can_view_diagnostics = bool((is_owner or is_admin) and ctx.get("diag_rel_path"))

    data["share_id"] = share_id
    data["player"] = {
        "handle": ctx["player_handle"],
        "is_patron": ctx["player_is_patron"],
        "profile_url": ctx["player_profile_url"],
    }
    data["deck_slug"] = ctx["deck_slug"]
    data["tier"] = ctx["tier"]
    data["can_view_diagnostics"] = can_view_diagnostics
    if can_view_diagnostics:
        data["bug_report"] = {
            "bug_id": ctx.get("bug_id") or "",
            "thread_url": ctx.get("bug_thread_url") or "",
        }
    else:
        data.pop("bug_report", None)

    resp = JSONResponse(data)
    if can_view_diagnostics or not ctx.get("is_public"):
        return _replay_security_headers(resp, no_store=True)
    resp.headers["Cache-Control"] = "public, max-age=300"
    return _replay_security_headers(resp)


@router.get("/v1/replays/{share_id}/diagnostics")
async def api_get_replay_diagnostics(share_id: str, request: Request):
    """Owner-or-admin ONLY full bug-report diagnostic bundle for a match replay."""
    init_db()
    if not _SHARE_ID_RE.fullmatch(share_id):
        raise HTTPException(404, "Match replay not found")
    is_admin = _is_admin_request(request)
    auth = None if is_admin else await profiles.resolve_auth(request, required=False)

    with _get_db().get_db() as conn:
        row = conn.execute(
            "SELECT owner, diag_rel_path, bug_id, bug_thread_url FROM match_replays WHERE share_id = ?",
            (share_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Match replay not found")

    is_owner = bool(
        auth and (auth.get("owner") == row["owner"] or row["owner"] in (auth.get("linked_owners") or ()))
    )
    if not (is_owner or is_admin):
        raise HTTPException(403, "Full bug-report diagnostics are private to the match owner and moderators.")
    if not row["diag_rel_path"]:
        raise HTTPException(404, "No full bug diagnostics attached to this match.")

    diag = _read_gz_json(replays_root(), str(row["diag_rel_path"]))
    if not diag:
        raise HTTPException(404, "Diagnostic file not found")

    # Strip inline base64 PNGs from JSON response and expose screenshot URLs instead for fast loading
    shots_meta = []
    for s in diag.get("screenshots") or []:
        if isinstance(s, dict):
            idx = int(s.get("index", len(shots_meta)))
            shots_meta.append(
                {
                    "index": idx,
                    "name": str(s.get("name") or f"screenshot_{idx + 1}.png"),
                    "bytes": int(s.get("bytes") or 0),
                    "url": f"/v1/replays/{share_id}/screenshots/{idx}",
                }
            )
    out = {**diag, "screenshots": shots_meta}
    return _replay_security_headers(JSONResponse(out), no_store=True)


@router.get("/v1/replays/{share_id}/screenshots/{idx}")
async def api_get_replay_screenshot(share_id: str, idx: int, request: Request):
    """Owner-or-admin ONLY PNG screenshot attached to a bug-report replay."""
    init_db()
    if not _SHARE_ID_RE.fullmatch(share_id) or idx < 0 or idx > 8:
        raise HTTPException(404, "Screenshot not found")
    is_admin = _is_admin_request(request)
    auth = None if is_admin else await profiles.resolve_auth(request, required=False)

    with _get_db().get_db() as conn:
        row = conn.execute(
            "SELECT owner, diag_rel_path FROM match_replays WHERE share_id = ?",
            (share_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Replay not found")
    if not (
        is_admin
        or (auth and (auth.get("owner") == row["owner"] or row["owner"] in (auth.get("linked_owners") or ())))
    ):
        raise HTTPException(403, "Private diagnostic screenshot")
    diag = _read_gz_json(replays_root(), str(row["diag_rel_path"] or ""))
    if not diag:
        raise HTTPException(404, "Diagnostic file not found")
    shots = diag.get("screenshots") or []
    if idx >= len(shots) or not isinstance(shots[idx], dict):
        raise HTTPException(404, "Screenshot not found")
    try:
        raw_png = base64.b64decode(shots[idx].get("png_b64") or "")
    except Exception as exc:
        raise HTTPException(404, "Corrupt screenshot") from exc
    return _replay_security_headers(Response(content=raw_png, media_type="image/png"), no_store=True)
