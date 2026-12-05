"""Cloud profile, deck sync, wildcard planner, and leaderboard client for mtgacoach.com."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from arenamcp.client_metadata import get_client_headers

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_S = 12.0
RARITIES = ("common", "uncommon", "rare", "mythic")

Opener = Callable[[str, str, bytes | None, dict[str, str]], tuple[int, str]]


def _website_base() -> str:
    override = os.environ.get("MTGACOACH_WEBSITE_URL", "").strip()
    if override:
        return override.rstrip("/")
    try:
        from arenamcp.subscription import WEBSITE_BASE

        return str(WEBSITE_BASE).rstrip("/")
    except Exception:
        return "https://mtgacoach.com"


def _license_key() -> str:
    try:
        from arenamcp.settings import get_settings

        val = get_settings().get("license_key", "")
        return str(val).strip() if val else ""
    except Exception:
        return ""


def is_cloud_sync_enabled() -> bool:
    try:
        from arenamcp.settings import get_settings

        return bool(get_settings().get("cloud_sync_enabled", True))
    except Exception:
        return True


def _default_opener(method: str, url: str, body: bytes | None, headers: dict[str, str]) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        try:
            text = err.read().decode("utf-8", "replace")
        except Exception:
            text = ""
        return int(err.code), text
    except Exception as exc:
        logger.debug("cloud_sync HTTP error (%s %s): %s", method, url, exc)
        return 0, f"{type(exc).__name__}: {exc}"


def hash_arena_account_id(raw_account_id: str | None) -> str:
    """Return a privacy-preserving 24-char SHA-256 prefix for an Arena account ID."""
    raw = str(raw_account_id or "").strip()
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _current_arena_account_raw(arena_account_id: str | None = None) -> str:
    """Resolve the active raw Wizards account ID, if available."""
    raw = str(arena_account_id or "").strip()
    if not raw:
        with contextlib.suppress(Exception):
            from arenamcp.log_utils import get_local_player_id

            raw = str(get_local_player_id() or "").strip()
    return raw


def _current_arena_account_hash(arena_account_id: str | None = None) -> str:
    """Resolve the active Arena account hash without leaking raw Wizards IDs."""
    raw = _current_arena_account_raw(arena_account_id)
    return hash_arena_account_id(raw) if raw else ""


def _api_call(
    method: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    arena_account_id: str | None = None,
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
    require_key: bool = True,
) -> tuple[int, dict[str, Any]]:
    key = (license_key if license_key is not None else _license_key()).strip()
    if require_key and not key:
        return 401, {"ok": False, "error": "No license or trial key configured."}
    if require_key and method.upper() != "GET" and path.startswith("/v1/sync/"):
        try:
            from arenamcp.log_utils import expected_arena_account_mismatch

            mismatch = expected_arena_account_mismatch()
        except Exception:
            mismatch = None
        if mismatch:
            logger.warning("cloud_sync blocked (%s %s): %s", method, path, mismatch)
            return 403, {"ok": False, "error": mismatch, "account_mismatch": True}
    base = (base_url or _website_base()).rstrip("/")
    headers = {"Accept": "application/json"}
    headers.update(get_client_headers())
    if key:
        headers["Authorization"] = f"Bearer {key}"
        acct_hash = _current_arena_account_hash(arena_account_id)
        if acct_hash:
            headers["X-Arena-Account-Id"] = acct_hash
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    fn = opener or _default_opener
    status, text = fn(method, f"{base}{path}", body, headers)
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        data = {"detail": text[:200]} if text else {}
    if not isinstance(data, dict):
        data = {"data": data}
    return status, data


# ---------------------------------------------------------------------------
# Pure deck formatting & local grpId resolution
# ---------------------------------------------------------------------------


def build_arena_export_text(deck: dict[str, Any]) -> str:
    """Render a synced deck dict in MTG Arena clipboard import format (with About/Name)."""
    deck_name = " ".join(str(deck.get("name") or "").split())[:80]
    existing = str(deck.get("export_text") or "").strip()
    if existing:
        if deck_name and not existing.casefold().startswith("about\n"):
            return f"About\nName {deck_name}\n\n{existing}"
        return existing
    sections = (
        ("Commander", deck.get("commander") or []),
        ("Companion", deck.get("companion") or []),
        ("Deck", deck.get("main") or []),
        ("Sideboard", deck.get("sideboard") or []),
    )
    blocks: list[str] = []
    if deck_name:
        blocks.append(f"About\nName {deck_name}")
    for label, cards in sections:
        lines: list[str] = []
        for entry in cards:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            count = int(entry.get("count") or 0)
            if name and count > 0:
                lines.append(f"{count} {name}")
        if lines:
            blocks.append(label + "\n" + "\n".join(lines))
    return "\n\n".join(blocks)


def _load_card_db():
    try:
        from arenamcp.card_db import get_card_database

        return get_card_database()
    except Exception:
        return None


def resolve_deck_piles_to_grp_ids(
    deck: dict[str, Any],
    collection: dict[int, int] | None = None,
    database: Any = None,
) -> tuple[dict[str, list[dict[str, int]]], list[str]]:
    """Resolve synced deck card entries to bridge ``{grp_id, count}`` piles.

    Prefers printings the player already owns in ``collection`` so bridge-built
    decks avoid unnecessary wildcard deficits when another printing is owned.
    Returns ``(piles, unresolved_names)``.
    """
    db = database if database is not None else _load_card_db()
    owned_by_name: dict[str, list[tuple[int, int]]] = {}
    if db is not None and collection:
        for gid, qty in collection.items():
            try:
                g = int(gid)
                q = int(qty)
            except (TypeError, ValueError):
                continue
            if g <= 0 or q <= 0:
                continue
            info = db.get_card_by_arena_id(g)
            cname = str(getattr(info, "name", "") or "").strip()
            if cname:
                owned_by_name.setdefault(cname.casefold(), []).append((g, q))

    pile_map = {
        "main": "main",
        "sideboard": "sideboard",
        "commander": "command_zone",
        "command_zone": "command_zone",
        "companion": "companions",
        "companions": "companions",
    }
    out: dict[str, list[dict[str, int]]] = {
        "main": [],
        "sideboard": [],
        "command_zone": [],
        "companions": [],
    }
    unresolved: list[str] = []

    for src_pile, dst_pile in pile_map.items():
        entries = deck.get(src_pile) or []
        if not entries:
            continue
        merged: dict[int, int] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            count = int(entry.get("count") or 0)
            if count <= 0:
                continue
            name = str(entry.get("name") or "").strip()
            gid = int(entry.get("grp_id") or 0) if str(entry.get("grp_id") or "").isdigit() else 0
            # Prefer owned printing if one covers (or exists for) this card name.
            if name and owned_by_name.get(name.casefold()):
                owned_candidates = sorted(
                    owned_by_name[name.casefold()], key=lambda pair: (-pair[1], pair[0])
                )
                gid = owned_candidates[0][0]
            if gid <= 0 and name and db is not None:
                info = db.get_card_by_name(name)
                gid = int(getattr(info, "arena_id", 0) or 0) if info else 0
            if gid <= 0:
                if name and name not in unresolved:
                    unresolved.append(name)
                continue
            merged[gid] = merged.get(gid, 0) + count
        for gid, count in sorted(merged.items()):
            out[dst_pile].append({"grp_id": gid, "count": count})

    return out, unresolved


# ---------------------------------------------------------------------------
# Sync payload builders & API calls
# ---------------------------------------------------------------------------


def _serialize_match(rec: Any) -> dict[str, Any]:
    if isinstance(rec, dict):
        return dict(rec)
    return {
        "match_id": getattr(rec, "match_id", ""),
        "played_at": getattr(rec, "timestamp", ""),
        "result": getattr(rec, "result", ""),
        "format_name": getattr(rec, "format_name", ""),
        "deck_identity": getattr(rec, "deck_identity", ""),
        "deck_name": getattr(rec, "deck_name", ""),
        "deck_colors": "".join(getattr(rec, "local_deck_colors", None) or []),
        "opponent_colors": "".join(getattr(rec, "opponent_colors_seen", None) or []),
        "turns": int(getattr(rec, "turns", 0) or 0),
        "autopilot": getattr(rec, "autopilot", None),
        "rank_class": "",
        "rank_tier": int(getattr(rec, "local_rank_tier", 0) or 0),
    }


def _catalog_entry_from_info(name: str, rarity: str, gid: int, info: Any) -> dict[str, Any]:
    colors = "".join(c for c in (getattr(info, "colors", None) or []) if str(c).upper() in "WUBRG")
    entry: dict[str, Any] = {
        "name": name,
        "rarity": rarity if rarity in RARITIES else "",
        "grp_id": gid,
        "colors": colors,
    }
    raw_ci = getattr(info, "color_identity", None)
    if isinstance(raw_ci, (list, tuple, set)):
        ci_str = "".join(
            sorted({str(c).upper() for c in raw_ci if str(c).upper() in {"W", "U", "B", "R", "G"}})
        )
        # Preserve explicit colorless ("C") when Scryfall explicitly supplied []
        if ci_str:
            entry["color_identity"] = ci_str
        elif str(getattr(info, "source", "") or "").lower() == "scryfall":
            entry["color_identity"] = "C"
    mana_cost = str(getattr(info, "mana_cost", "") or "").strip()
    if mana_cost:
        entry["mana_cost"] = mana_cost[:60]
    type_line = " ".join(str(getattr(info, "type_line", "") or "").split())
    if type_line:
        entry["type_line"] = type_line[:120]
    raw_legalities = getattr(info, "legalities", None)
    if isinstance(raw_legalities, dict) and raw_legalities:
        compact_leg = {
            str(k).lower(): str(v).lower()
            for k, v in raw_legalities.items()
            if str(k).lower()
            in {
                "standard",
                "alchemy",
                "historic",
                "pioneer",
                "explorer",
                "timeless",
                "brawl",
                "standardbrawl",
            }
            and str(v).lower() in {"legal", "banned", "restricted", "not_legal"}
        }
        if compact_leg:
            entry["legalities"] = compact_leg
    return entry


def _serialize_collection_and_catalog(
    collection_payload: dict[str, Any], database: Any = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    db = database if database is not None else _load_card_db()
    raw_cards = collection_payload.get("cards") or {}
    cards_by_name: dict[str, int] = {}
    catalog_entries: list[dict[str, Any]] = []
    seen_catalog: set[str] = set()

    for raw_gid, raw_qty in raw_cards.items():
        try:
            gid = int(raw_gid)
            qty = int(raw_qty)
        except (TypeError, ValueError):
            continue
        if gid <= 0 or qty <= 0:
            continue
        info = db.get_card_by_arena_id(gid) if db is not None else None
        name = str(getattr(info, "name", "") or "").strip()
        if not name:
            continue
        cards_by_name[name] = cards_by_name.get(name, 0) + qty
        k = name.casefold()
        if k not in seen_catalog:
            seen_catalog.add(k)
            rarity = str(getattr(info, "rarity", "") or "").lower()
            catalog_entries.append(_catalog_entry_from_info(name, rarity, gid, info))

    col_out = {
        "cards_by_name": cards_by_name,
        "wildcards": dict(collection_payload.get("wildcards") or {}),
        "gold": int(collection_payload.get("gold") or 0),
        "gems": int(collection_payload.get("gems") or 0),
    }
    return col_out, catalog_entries


def _serialize_decks(decks: Any, database: Any = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    db = database if database is not None else _load_card_db()
    items = list(decks.values()) if isinstance(decks, dict) else list(decks or [])
    out: list[dict[str, Any]] = []
    catalog_entries: list[dict[str, Any]] = []
    seen_catalog: set[str] = set()

    def _convert_pairs(pairs: Any) -> list[dict[str, Any]]:
        converted: list[dict[str, Any]] = []
        for entry in pairs or []:
            if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                gid, count = int(entry[0]), int(entry[1])
            elif isinstance(entry, dict):
                gid = int(entry.get("grp_id") or 0)
                count = int(entry.get("count") or 0)
            else:
                continue
            if gid <= 0 or count <= 0:
                continue
            info = db.get_card_by_arena_id(gid) if db is not None else None
            name = str(getattr(info, "name", "") or f"Card {gid}").strip()
            rarity = str(getattr(info, "rarity", "") or "").lower()
            if rarity not in RARITIES:
                rarity = ""
            converted.append({"name": name, "count": count, "grp_id": gid, "rarity": rarity})
            if info is not None and name.casefold() not in seen_catalog:
                seen_catalog.add(name.casefold())
                catalog_entries.append(_catalog_entry_from_info(name, rarity, gid, info))
        return converted

    def _convert_singles(singles: Any) -> list[dict[str, Any]]:
        counts: dict[int, int] = {}
        for item in singles or []:
            if isinstance(item, dict):
                gid = int(item.get("grp_id") or 0)
                qty = int(item.get("count") or 1)
            else:
                gid = int(item or 0)
                qty = 1
            if gid > 0 and qty > 0:
                counts[gid] = counts.get(gid, 0) + qty
        return _convert_pairs(list(counts.items()))

    for rec in items:
        if isinstance(rec, dict):
            deck_id = str(rec.get("deck_id") or "")
            name = str(rec.get("name") or "")
            fmt = str(rec.get("format") or "")
            main = rec.get("main") or []
            side = rec.get("sideboard") or []
            cmd = rec.get("command_zone") or []
            comp = rec.get("companions") or []
            ident = str(rec.get("identity") or "")
        else:
            if not getattr(rec, "complete", True) or getattr(rec, "snapshot", False):
                continue
            deck_id = str(getattr(rec, "deck_id", "") or "")
            name = str(getattr(rec, "name", "") or "")
            fmt = str(getattr(rec, "format", "") or "")
            main = getattr(rec, "main", []) or []
            side = getattr(rec, "sideboard", []) or []
            cmd = getattr(rec, "command_zone", []) or []
            comp = getattr(rec, "companions", []) or []
            ident = rec.identity() if callable(getattr(rec, "identity", None)) else ""
        if not name or name.startswith("?=?Loc/") or not main:
            continue
        fmt_norm = " ".join(fmt.replace("_", " ").replace("-", " ").lower().split())
        name_low = name.strip().casefold()
        if any(tok in fmt_norm for tok in ("limited", "draft", "sealed")) or name_low in {
            "draft deck",
            "sealed deck",
        }:
            continue
        main_conv = _convert_pairs(main)
        if not main_conv:
            continue
        out.append(
            {
                "arena_deck_id": deck_id,
                "deck_identity": ident,
                "name": name,
                "format": fmt,
                "main": main_conv,
                "sideboard": _convert_pairs(side),
                "commander": _convert_singles(cmd),
                "companion": _convert_singles(comp),
            }
        )
    return out, catalog_entries


def push_sync_payload(
    *,
    matches: list[Any] | None = None,
    ranks: dict[str, Any] | None = None,
    collection_payload: dict[str, Any] | None = None,
    decks: Any = None,
    full_arena_sync: bool = False,
    active_arena_deck_ids: list[str] | None = None,
    arena_account_id: str | None = None,
    database: Any = None,
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    """Synchronously push matches, ranks, collection, and decks to mtgacoach.com."""
    payload: dict[str, Any] = {}
    catalog: list[dict[str, Any]] = []
    acct_raw = str(arena_account_id or "").strip()
    has_live_log_or_lib = bool(
        ranks or decks or (collection_payload and collection_payload.get("ok") is True)
    )
    if not acct_raw:
        cur_raw = _current_arena_account_raw()
        match_accts: list[str] = []
        if matches:
            for m in matches:
                cand = (
                    m.get("local_account_id") if isinstance(m, dict) else getattr(m, "local_account_id", "")
                )
                c_str = str(cand or "").strip()
                if c_str and c_str not in match_accts:
                    match_accts.append(c_str)
        if has_live_log_or_lib:
            if cur_raw:
                acct_raw = cur_raw
            elif len(match_accts) == 1:
                acct_raw = match_accts[0]
        elif matches:
            for m in reversed(matches):
                cand = (
                    m.get("local_account_id") if isinstance(m, dict) else getattr(m, "local_account_id", "")
                )
                if cand:
                    acct_raw = str(cand).strip()
                    break
    acct_hash = hash_arena_account_id(acct_raw) if acct_raw else _current_arena_account_hash()
    if acct_hash:
        payload["arena_account_id"] = acct_hash
    if matches:
        payload["matches"] = [_serialize_match(m) for m in matches]
    if ranks:
        payload["ranks"] = ranks
    if collection_payload and collection_payload.get("ok") is True:
        col_data, col_cat = _serialize_collection_and_catalog(collection_payload, database=database)
        payload["collection"] = col_data
        catalog.extend(col_cat)
    if decks:
        deck_list, deck_cat = _serialize_decks(decks, database=database)
        if deck_list:
            payload["decks"] = deck_list
        catalog.extend(deck_cat)
    clean_active_ids = [str(x).strip() for x in (active_arena_deck_ids or []) if str(x).strip()]
    if full_arena_sync and clean_active_ids:
        payload["full_arena_sync"] = True
        payload["active_arena_deck_ids"] = clean_active_ids
    if catalog:
        deduped: dict[str, dict[str, Any]] = {}
        for item in catalog:
            deduped.setdefault(item["name"].casefold(), item)
        payload["catalog_entries"] = list(deduped.values())[:5000]
    if not payload:
        return {"ok": True, "skipped": True}

    status, data = _api_call(
        "POST",
        "/v1/sync/push",
        payload=payload,
        arena_account_id=acct_raw or None,
        license_key=license_key,
        base_url=base_url,
        opener=opener,
    )
    if status != 200:
        return {"ok": False, "status_code": status, **data}
    _cache_replay_mode(data.get("replay_mode"))
    return data


def _cache_replay_mode(mode: Any) -> None:
    """Persist server-confirmed account replay_mode into local settings."""
    val = str(mode or "").strip().lower()
    if val not in ("off", "autopilot", "all"):
        return
    with contextlib.suppress(Exception):
        from arenamcp.settings import get_settings

        settings = get_settings()
        if str(settings.get("replay_mode", "off") or "off").strip().lower() != val:
            settings.set("replay_mode", val)


def _resolve_log_path() -> Any:
    from pathlib import Path

    env_path = os.environ.get("MTGA_LOG_PATH", "").strip()
    if env_path:
        return Path(env_path)
    from arenamcp.watcher import _default_log_path

    return Path(_default_log_path())


def _latest_rank_snapshot(
    log_path: Any = None,
    *,
    expected_account_id: str | None = None,
) -> dict[str, Any] | None:
    try:
        from pathlib import Path

        from arenamcp.ladder import RankLog

        path = Path(log_path) if log_path is not None else _resolve_log_path()
        if not path.exists():
            return None
        rlog = RankLog()
        while rlog.read(path):
            pass
        exp = str(expected_account_id or "").strip()
        observed = str(getattr(rlog, "_account_id", "") or "").strip()
        if exp and observed and observed != exp:
            return None
        snap = dict(rlog.snapshot or {})
        if not snap:
            return None
        # Arena protobuf omits enum 0 ("Bronze") when sending RankGetCombinedRankInfo
        if not snap.get("constructedClass") and int(snap.get("constructedLevel") or 0) > 0:
            snap["constructedClass"] = "Bronze"
        if not snap.get("limitedClass") and int(snap.get("limitedLevel") or 0) > 0:
            snap["limitedClass"] = "Bronze"
        return snap
    except Exception:
        return None


def sync_match_async(
    record: Any,
    rank_snapshot: dict[str, Any] | None = None,
    *,
    delay_s: float = 2.5,
) -> None:
    """Fire-and-forget upload of a finished match and current rank snapshot."""
    if not is_cloud_sync_enabled() or not _license_key():
        return
    rec_acct = str(
        record.get("local_account_id")
        if isinstance(record, dict)
        else getattr(record, "local_account_id", "")
    ).strip()

    def _work() -> None:
        with contextlib.suppress(Exception):
            ranks = rank_snapshot
            if ranks is None:
                cur_before = _current_arena_account_raw()
                if not rec_acct or not cur_before or rec_acct == cur_before:
                    if delay_s > 0:
                        time.sleep(delay_s)
                    cur_after = _current_arena_account_raw()
                    if not rec_acct or not cur_after or rec_acct == cur_after:
                        ranks = _latest_rank_snapshot(expected_account_id=rec_acct or cur_after or None)
            push_sync_payload(
                matches=[record],
                ranks=ranks,
                arena_account_id=rec_acct or None,
            )

    threading.Thread(target=_work, name="cloud-sync-match", daemon=True).start()


def sync_rank_async(
    rank_snapshot: dict[str, Any] | None = None,
    *,
    arena_account_id: str | None = None,
) -> None:
    """Fire-and-forget upload of the current ladder rank snapshot."""
    if not is_cloud_sync_enabled() or not _license_key():
        return
    captured_acct = str(arena_account_id or "").strip() or _current_arena_account_raw()

    def _work() -> None:
        with contextlib.suppress(Exception):
            ranks = (
                rank_snapshot
                if rank_snapshot is not None
                else _latest_rank_snapshot(expected_account_id=captured_acct or None)
            )
            if ranks:
                push_sync_payload(ranks=ranks, arena_account_id=captured_acct or None)

    threading.Thread(target=_work, name="cloud-sync-rank", daemon=True).start()


def upload_replay(
    payload: dict[str, Any],
    *,
    arena_account_id: str | None = None,
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    """Upload a gzip-compressed lightweight match replay to ``POST /v1/replays``."""
    key = (license_key if license_key is not None else _license_key()).strip()
    if not key:
        return {"ok": False, "error": "No license or trial key configured."}
    base = (base_url or _website_base()).rstrip("/")
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    acct_hash = (
        hash_arena_account_id(arena_account_id)
        if arena_account_id
        else str(payload.get("arena_account_id") or meta.get("arena_account_id") or "").strip()
        or _current_arena_account_hash()
    )
    wire_payload = dict(payload)
    if acct_hash and not wire_payload.get("arena_account_id"):
        wire_payload["arena_account_id"] = acct_hash
    raw = gzip.compress(
        json.dumps(wire_payload, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    )
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
        "Authorization": f"Bearer {key}",
    }
    if acct_hash:
        headers["X-Arena-Account-Id"] = acct_hash
    headers.update(get_client_headers())
    fn = opener or _default_opener
    status, text = fn("POST", f"{base}/v1/replays", raw, headers)
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        data = {"detail": text[:200]} if text else {}
    if not isinstance(data, dict):
        data = {"data": data}
    if status != 200:
        return {"ok": False, "status_code": status, **data}
    if data.get("replay_mode"):
        _cache_replay_mode(data.get("replay_mode"))
    return data


def upload_replay_async(payload: dict[str, Any]) -> None:
    """Fire-and-forget background upload of a lightweight match replay."""
    if not is_cloud_sync_enabled() or not _license_key() or not isinstance(payload, dict):
        return

    def _work() -> None:
        with contextlib.suppress(Exception):
            res = upload_replay(payload)
            if res.get("ok") and not res.get("skipped") and res.get("url"):
                logger.info("[REPLAY] uploaded lightweight replay: %s", res["url"])

    threading.Thread(target=_work, name="cloud-sync-replay", daemon=True).start()


def sync_collection_and_decks_async(
    *,
    collection_payload: dict[str, Any] | None = None,
    decks: Any = None,
    full_arena_sync: bool = False,
    active_arena_deck_ids: list[str] | None = None,
    arena_account_id: str | None = None,
) -> None:
    """Fire-and-forget upload of owned cards, wildcards, and Arena deck library."""
    if not is_cloud_sync_enabled() or not _license_key():
        return
    captured_acct = str(arena_account_id or "").strip() or _current_arena_account_raw()

    def _work() -> None:
        with contextlib.suppress(Exception):
            push_sync_payload(
                collection_payload=collection_payload,
                decks=decks,
                full_arena_sync=full_arena_sync,
                active_arena_deck_ids=active_arena_deck_ids,
                arena_account_id=captured_acct or None,
                ranks=_latest_rank_snapshot(expected_account_id=captured_acct or None),
            )

    threading.Thread(target=_work, name="cloud-sync-library", daemon=True).start()


_STARTUP_BACKFILL_LOCK = threading.Lock()
_STARTUP_BACKFILL_RAN = False


def backfill_from_local(
    *,
    limit_matches: int = 500,
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    """Push local MatchHistory, latest RankLog snapshot, and Player.log decks."""
    matches: list[Any] = []
    with contextlib.suppress(Exception):
        from arenamcp.match_history import MatchHistory

        history = MatchHistory()
        matches = history.get_recent(limit_matches)

    decks: Any = None
    with contextlib.suppress(Exception):
        from arenamcp.deck_library import load_log_decks

        decks = load_log_decks()

    ranks = _latest_rank_snapshot()
    if not matches and not decks and not ranks:
        return {"ok": True, "skipped": True}

    cur_raw = _current_arena_account_raw()
    by_acct: dict[str, list[Any]] = {}
    for m in matches:
        acct = str(
            (m.get("local_account_id") if isinstance(m, dict) else getattr(m, "local_account_id", "")) or ""
        ).strip()
        by_acct.setdefault(acct, []).append(m)

    named_accts = [a for a in by_acct if a]
    unattributed = by_acct.pop("", [])
    if unattributed and (not named_accts or (cur_raw and named_accts == [cur_raw])):
        by_acct.setdefault(cur_raw, []).extend(unattributed)

    results: list[dict[str, Any]] = []
    for acct_id, acct_matches in by_acct.items():
        if acct_id == cur_raw:
            continue
        results.append(
            push_sync_payload(
                matches=acct_matches,
                arena_account_id=acct_id or None,
                license_key=license_key,
                base_url=base_url,
                opener=opener,
            )
        )

    cur_matches = by_acct.get(cur_raw, [])
    if cur_matches or decks or ranks:
        results.append(
            push_sync_payload(
                matches=cur_matches or None,
                ranks=ranks,
                decks=decks or None,
                arena_account_id=cur_raw or None,
                license_key=license_key,
                base_url=base_url,
                opener=opener,
            )
        )

    if not results:
        return {"ok": True, "skipped": True}
    if len(results) == 1:
        return results[0]
    merged = dict(results[-1])
    merged["ok"] = all(bool(r.get("ok")) for r in results)
    return merged


def backfill_on_startup_async(delay_s: float = 4.0) -> None:
    """Once per process, push local history/ranks/decks after startup settles."""
    global _STARTUP_BACKFILL_RAN
    if not is_cloud_sync_enabled() or not _license_key():
        return
    with _STARTUP_BACKFILL_LOCK:
        if _STARTUP_BACKFILL_RAN:
            return
        _STARTUP_BACKFILL_RAN = True

    def _work() -> None:
        if delay_s > 0:
            time.sleep(delay_s)
        try:
            res = backfill_from_local()
            logger.info("cloud_sync startup backfill: %s", res)
        except Exception as exc:
            logger.warning("cloud_sync startup backfill failed: %s", exc)

    threading.Thread(target=_work, name="cloud-sync-backfill", daemon=True).start()


# ---------------------------------------------------------------------------
# Desktop UI read/write endpoints
# ---------------------------------------------------------------------------


def create_profile_login_url(
    *,
    section: str = "",
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    body = {"section": section} if section else {}
    status, data = _api_call(
        "POST",
        "/v1/profile/login-token",
        payload=body,
        license_key=license_key,
        base_url=base_url,
        opener=opener,
    )
    if status != 200:
        return {"ok": False, "error": data.get("detail") or data.get("error") or f"HTTP {status}"}
    return data


def fetch_profile_me(
    *,
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    status, data = _api_call(
        "GET",
        "/v1/profile/me",
        license_key=license_key,
        base_url=base_url,
        opener=opener,
    )
    if status != 200:
        return {"ok": False, "error": data.get("detail") or data.get("error") or f"HTTP {status}"}
    prof = data.get("profile")
    if isinstance(prof, dict):
        _cache_replay_mode(prof.get("replay_mode"))
    return {"ok": True, **data}


def update_profile_settings(
    *,
    display_name: str | None = None,
    leaderboard_opt_in: bool | None = None,
    discord_handle: str | None = None,
    replay_mode: str | None = None,
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if display_name is not None:
        payload["display_name"] = display_name
    if leaderboard_opt_in is not None:
        payload["leaderboard_opt_in"] = bool(leaderboard_opt_in)
    if discord_handle is not None:
        payload["discord_handle"] = discord_handle
    if replay_mode is not None:
        payload["replay_mode"] = str(replay_mode).strip().lower()
    status, data = _api_call(
        "PATCH",
        "/v1/profile/settings",
        payload=payload,
        license_key=license_key,
        base_url=base_url,
        opener=opener,
    )
    if status != 200:
        return {"ok": False, "error": data.get("detail") or data.get("error") or f"HTTP {status}"}
    prof = data.get("profile")
    if isinstance(prof, dict):
        _cache_replay_mode(prof.get("replay_mode"))
    return data


def fetch_leaderboard(
    *,
    tab: str = "rank",
    fmt: str = "all",
    mode: str = "all",
    window: str = "30d",
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    qs = urllib.parse.urlencode({"tab": tab, "format": fmt, "mode": mode, "window": window})
    status, data = _api_call(
        "GET",
        f"/v1/leaderboard?{qs}",
        license_key=license_key,
        base_url=base_url,
        opener=opener,
        require_key=False,
    )
    if status != 200:
        return {"ok": False, "error": data.get("detail") or data.get("error") or f"HTTP {status}"}
    return data


def fetch_discover_decks(
    *,
    fmt: str = "all",
    craftability: str = "all",
    sort: str = "winrate",
    q: str = "",
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    qs = urllib.parse.urlencode({"format": fmt, "craftability": craftability, "sort": sort, "q": q})
    status, data = _api_call(
        "GET",
        f"/v1/decks/discover?{qs}",
        license_key=license_key,
        base_url=base_url,
        opener=opener,
        require_key=False,
    )
    if status != 200:
        return {"ok": False, "error": data.get("detail") or data.get("error") or f"HTTP {status}"}
    return data


def fetch_meta_banlists(
    *,
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    """Fetch public format banlists from ``GET /v1/meta/banlists`` (fail-open)."""
    try:
        status, data = _api_call(
            "GET",
            "/v1/meta/banlists",
            license_key=license_key,
            base_url=base_url,
            opener=opener,
            require_key=False,
        )
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if status != 200:
        return {"ok": False, "error": data.get("detail") or data.get("error") or f"HTTP {status}"}
    if "ok" not in data:
        return {"ok": True, **data}
    return data


def fetch_pending_arena_decks(
    *,
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> list[dict[str, Any]]:
    status, data = _api_call(
        "GET",
        "/v1/sync/pending-decks",
        license_key=license_key,
        base_url=base_url,
        opener=opener,
    )
    if status != 200:
        return []
    decks = data.get("decks")
    return list(decks) if isinstance(decks, list) else []


def ack_arena_deck_sync(
    deck_id: str,
    sync_status: str,
    *,
    arena_deck_id: str = "",
    error: str = "",
    license_key: str | None = None,
    base_url: str | None = None,
    opener: Opener | None = None,
) -> dict[str, Any]:
    if not deck_id:
        return {"ok": False, "error": "missing deck_id"}
    status, data = _api_call(
        "POST",
        f"/v1/sync/pending-decks/{urllib.parse.quote(deck_id, safe='')}/ack",
        payload={"status": sync_status, "arena_deck_id": arena_deck_id, "error": error},
        license_key=license_key,
        base_url=base_url,
        opener=opener,
    )
    if status != 200:
        return {"ok": False, "error": data.get("detail") or data.get("error") or f"HTTP {status}"}
    return data
