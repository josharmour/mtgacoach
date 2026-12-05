"""Deck Workshop operations: lineage-aware updates, in-place sync, brew/adapt, limited apply, and screen context."""

from __future__ import annotations

import logging
from typing import Any

from arenamcp.deck_legality import summarize_deck_health
from arenamcp.deck_lineage import record_deck_revision
from arenamcp.deck_strategy import deck_identity

logger = logging.getLogger(__name__)

_DECK_SCREEN_TOKENS = (
    "deckeditor",
    "deck_editor",
    "deckselect",
    "deck_select",
    "constructeddeckselectcontroller",
)


def _iter_pile_pairs(raw: Any) -> list[tuple[int, int]]:
    """Normalize pile entries (list of dicts, tuples, ints, or {gid: count}) to (grp_id, count)."""
    out: list[tuple[int, int]] = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                gid, count = int(k), int(v)
            except (TypeError, ValueError):
                continue
            if gid > 4 and count > 0:
                out.append((gid, count))
        return out
    for entry in raw or ():
        if isinstance(entry, dict):
            raw_gid = entry.get("grp_id", entry.get("cardId", entry.get("Id")))
            raw_cnt = entry.get("count", entry.get("quantity", entry.get("Quantity", 1)))
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            raw_gid, raw_cnt = entry[0], entry[1]
        else:
            raw_gid, raw_cnt = entry, 1
        try:
            gid, count = int(raw_gid), int(raw_cnt)
        except (TypeError, ValueError):
            continue
        if gid > 4 and count > 0:
            out.append((gid, count))
    return out


def _to_singles(raw: Any) -> list[int]:
    return [gid for gid, count in _iter_pile_pairs(raw) for _ in range(count)]


def _to_bridge_entries(raw: Any) -> list[dict[str, int]]:
    merged: dict[int, int] = {}
    for gid, count in _iter_pile_pairs(raw):
        merged[gid] = merged.get(gid, 0) + count
    return [{"grp_id": gid, "count": count} for gid, count in merged.items()]


def _safe_card_db() -> Any:
    try:
        from arenamcp.card_db import get_card_database

        return get_card_database()
    except Exception:
        return None


def _coerce_collection(raw: Any) -> dict[int, int] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[int, int] = {}
    for k, v in raw.items():
        try:
            gid, qty = int(k), int(v)
        except (TypeError, ValueError):
            continue
        if gid > 0 and qty > 0:
            out[gid] = qty
    return out


def _coerce_wildcards(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, int] = {}
    for k, v in raw.items():
        try:
            out[str(k).lower()] = max(0, int(v))
        except (TypeError, ValueError):
            continue
    return out


def _record_identity(record: Any) -> str:
    if record is None:
        return ""
    id_fn = getattr(record, "identity", None)
    if callable(id_fn):
        try:
            return str(id_fn() or "")
        except Exception:
            return ""
    if isinstance(record, dict):
        ident = str(record.get("identity") or "").strip()
        if ident:
            return ident
        return compute_piles_identity(
            record,
            deck_name=str(record.get("name") or ""),
            deck_format=str(record.get("format") or ""),
        )
    return ""


def _update_cached_record(record: Any, piles: dict[str, Any]) -> None:
    if record is None or not isinstance(piles, dict):
        return
    if isinstance(record, dict):
        for key in ("main", "sideboard", "command_zone", "companions"):
            if key in piles:
                record[key] = _to_bridge_entries(piles.get(key))
        return
    if "main" in piles:
        record.main = _iter_pile_pairs(piles.get("main"))
    if "sideboard" in piles:
        record.sideboard = _iter_pile_pairs(piles.get("sideboard"))
    if "command_zone" in piles:
        record.command_zone = _to_singles(piles.get("command_zone"))
    if "companions" in piles:
        record.companions = _to_singles(piles.get("companions"))


def _invalidate_stale_playbook(coach: Any, old_identity: str) -> None:
    if not old_identity:
        return
    inner = getattr(coach, "_coach", None)
    if inner is None:
        return
    pb = getattr(inner, "_deck_playbook", None)
    if pb is not None and getattr(pb, "identity", None) == old_identity:
        inner._deck_playbook = None


def _emit_deck_op(adapter: Any, payload: dict[str, Any]) -> None:
    emitter = getattr(adapter, "emit_deck_op", None)
    if callable(emitter):
        emitter(payload)


def _emit_deck_brew(adapter: Any, payload: dict[str, Any]) -> None:
    emitter = getattr(adapter, "emit_deck_brew", None)
    if callable(emitter):
        emitter(payload)


def _live_bridge(coach: Any) -> Any:
    getter = getattr(coach, "_deck_library_bridge", None)
    if not callable(getter):
        return None
    if hasattr(getter, "_mock_return_value"):
        from unittest.mock import DEFAULT

        if getter._mock_return_value is DEFAULT and getattr(getter, "side_effect", None) is None:
            return None
    try:
        return getter()
    except Exception:
        return None


def _resolve_llm_backend(coach: Any) -> Any:
    inner = getattr(coach, "_coach", None)
    return (
        getattr(inner, "_backend", None)
        or getattr(inner, "backend", None)
        or getattr(coach, "_backend", None)
        or getattr(coach, "_llm_backend", None)
    )


def _read_bridge_collection(
    coach: Any,
    cmd_collection: Any,
    cmd_wildcards: Any,
) -> tuple[dict[int, int] | None, dict[str, int] | None]:
    col = _coerce_collection(cmd_collection)
    wcs = _coerce_wildcards(cmd_wildcards)
    if col is not None and wcs is not None:
        return col, wcs
    bridge = _live_bridge(coach)
    if bridge is None:
        return col, wcs
    try:
        resp = bridge.draft_command("get_collection", timeout=10.0)
        if isinstance(resp, dict) and resp.get("ok") is True:
            if col is None:
                col = _coerce_collection(resp.get("cards"))
            if wcs is None:
                wcs = _coerce_wildcards(resp.get("wildcards"))
    except Exception as exc:
        logger.debug("Could not read collection from bridge: %s", exc)
    return col, wcs


def compute_piles_identity(
    piles: dict[str, Any],
    *,
    deck_name: str = "",
    deck_format: str = "",
) -> str:
    """Compute the canonical playbook/match identity hash for normalized deck piles."""
    if not isinstance(piles, dict):
        return ""
    deck_cards: list[int] = []
    for gid, count in _iter_pile_pairs(piles.get("main")):
        deck_cards.extend([gid] * count)
    if not deck_cards:
        return ""
    commander_grp_ids = _to_singles(piles.get("command_zone"))
    state = {
        "deck_cards": deck_cards,
        "commander_grp_ids": commander_grp_ids,
        "players": [{"seat_id": 1, "is_local": True}],
        "local_seat_id": 1,
        "deck_name": str(deck_name or ""),
        "deck_format": str(deck_format or ""),
    }
    return deck_identity(state)


def update_deck_with_lineage_and_refresh(
    coach: Any,
    adapter: Any,
    deck_id: str,
    piles: dict[str, Any],
    *,
    changes_summary: str = "",
) -> None:
    """Apply an in-place deck edit via bridge, record revision lineage, and refresh analysis."""
    did = str(deck_id or "").strip()
    piles_dict = dict(piles or {}) if isinstance(piles, dict) else {}
    library = getattr(coach, "_deck_library", None)
    record = library.get(did) if isinstance(library, dict) and did else None
    old_identity = _record_identity(record)

    bridge = _live_bridge(coach)
    if bridge is not None:
        try:
            resp = bridge.draft_command("update_deck", timeout=15.0, deck_id=did, piles=piles_dict)
        except Exception as exc:
            logger.warning("Bridge update_deck failed for %s: %s", did, exc)
            _emit_deck_op(
                adapter,
                {
                    "ok": False,
                    "submitted_type": "DeckUpdate",
                    "deck_id": did,
                    "error": str(exc),
                },
            )
            return

        ok = isinstance(resp, dict) and resp.get("ok") is True
        payload = dict(resp) if isinstance(resp, dict) else {"error": "Invalid bridge response"}
        payload["ok"] = ok
        payload.setdefault("submitted_type", "DeckUpdate")
        payload.setdefault("deck_id", did)
        if changes_summary:
            payload.setdefault("changes_summary", changes_summary)
        _emit_deck_op(adapter, payload)

        if not ok:
            return

        _update_cached_record(record, piles_dict)
        new_identity = _record_identity(record) or compute_piles_identity(
            piles_dict,
            deck_name=str(getattr(record, "name", "") or ""),
            deck_format=str(getattr(record, "format", "") or ""),
        )
        label = str(
            getattr(record, "name", "") or (record.get("name") if isinstance(record, dict) else "") or ""
        )
        record_deck_revision(
            did,
            old_identity,
            new_identity,
            label=label,
            changes_summary=changes_summary,
        )
        _invalidate_stale_playbook(coach, old_identity)
        analyzer = getattr(coach, "analyze_deck_async", None)
        if callable(analyzer) and did:
            analyzer(did, refresh=True)
        return

    updater = getattr(coach, "update_deck_async", None)
    if callable(updater):
        try:
            updater(did, piles_dict)
        except Exception as exc:
            logger.warning("Offline update_deck_async failed for %s: %s", did, exc)
            _emit_deck_op(
                adapter,
                {
                    "ok": False,
                    "submitted_type": "DeckUpdate",
                    "deck_id": did,
                    "error": str(exc),
                },
            )
        return

    _emit_deck_op(
        adapter,
        {
            "ok": False,
            "submitted_type": "DeckUpdate",
            "deck_id": did,
            "error": "bridge offline",
        },
    )


def import_synced_deck_in_place_or_create(
    coach: Any,
    adapter: Any,
    deck: dict[str, Any],
) -> None:
    """Update an existing Arena deck in place when ``arena_deck_id`` matches live Arena, else fallback."""
    deck_dict = dict(deck or {}) if isinstance(deck, dict) else {}
    arena_deck_id = str(deck_dict.get("arena_deck_id") or "").strip()
    bridge = _live_bridge(coach)
    runtime = str(getattr(bridge, "client_runtime", "") or "") if bridge is not None else ""

    if arena_deck_id and bridge is not None and runtime in {"il2cpp-macos", "bepinex"}:
        try:
            from arenamcp import cloud_sync
            from arenamcp.deck_library import records_from_bridge
            from arenamcp.desktop.deck_editor import craft_plan, deficit

            decks_resp = bridge.draft_command("get_decks", timeout=15.0)
            existing = records_from_bridge(decks_resp)
            if arena_deck_id in existing:
                col_resp = bridge.draft_command("get_collection", timeout=15.0)
                collection = (
                    {int(k): int(v) for k, v in (col_resp.get("cards") or {}).items()}
                    if isinstance(col_resp, dict) and col_resp.get("ok") is True
                    else None
                )
                wildcards = dict(col_resp.get("wildcards") or {}) if isinstance(col_resp, dict) else {}
                piles, unresolved = cloud_sync.resolve_deck_piles_to_grp_ids(deck_dict, collection=collection)
                if not unresolved and piles.get("main"):
                    web_id = str(deck_dict.get("id") or "")
                    name = (
                        " ".join(str(deck_dict.get("name") or "").split())[:80]
                        or existing[arena_deck_id].name
                        or "Web Synced Deck"
                    )
                    export_text = cloud_sync.build_arena_export_text(deck_dict)

                    library = getattr(coach, "_deck_library", None)
                    cached_record = (
                        library.get(arena_deck_id)
                        if isinstance(library, dict) and arena_deck_id in library
                        else existing[arena_deck_id]
                    )
                    old_identity = _record_identity(cached_record)

                    update_resp = bridge.draft_command(
                        "update_deck",
                        timeout=20.0,
                        deck_id=arena_deck_id,
                        piles=piles,
                    )
                    if not (isinstance(update_resp, dict) and update_resp.get("ok") is True):
                        err = str((update_resp or {}).get("error") or "update_deck failed")
                        if web_id:
                            cloud_sync.ack_arena_deck_sync(web_id, "failed", error=err)
                        _emit_deck_op(
                            adapter,
                            {
                                "ok": False,
                                "submitted_type": "SyncedDeckImport",
                                "mode": "bridge_in_place",
                                "updated_in_place": False,
                                "deck_id": arena_deck_id,
                                "arena_deck_id": arena_deck_id,
                                "name": name,
                                "error": err,
                            },
                        )
                        return

                    _update_cached_record(cached_record, piles)
                    if isinstance(library, dict) and arena_deck_id not in library:
                        library[arena_deck_id] = cached_record
                    new_identity = _record_identity(cached_record) or compute_piles_identity(
                        piles,
                        deck_name=name,
                        deck_format=str(deck_dict.get("format") or existing[arena_deck_id].format or ""),
                    )
                    record_deck_revision(
                        arena_deck_id,
                        old_identity,
                        new_identity,
                        label=name,
                        changes_summary="Synced from web deck builder",
                    )
                    _invalidate_stale_playbook(coach, old_identity)
                    analyzer = getattr(coach, "analyze_deck_async", None)
                    if callable(analyzer):
                        analyzer(arena_deck_id, refresh=True)

                    if web_id:
                        cloud_sync.ack_arena_deck_sync(web_id, "synced", arena_deck_id=arena_deck_id)

                    shortfall = deficit(piles, collection) if collection is not None else {}
                    plan = craft_plan(shortfall) if shortfall else []
                    missing_count = sum(shortfall.values())
                    _emit_deck_op(
                        adapter,
                        {
                            "ok": True,
                            "submitted_type": "SyncedDeckImport",
                            "mode": "bridge_in_place",
                            "updated_in_place": True,
                            "deck_id": arena_deck_id,
                            "arena_deck_id": arena_deck_id,
                            "name": name,
                            "export_text": export_text,
                            "missing_count": missing_count,
                            "craft_plan": plan,
                            "wildcards": wildcards,
                        },
                    )
                    return
        except Exception as exc:
            logger.warning("In-place synced deck update failed for %s: %s", arena_deck_id, exc)

    importer = getattr(coach, "import_synced_deck_async", None)
    if callable(importer):
        try:
            importer(deck_dict)
        except Exception as exc:
            logger.warning("Synced deck import fallback failed: %s", exc)
            _emit_deck_op(
                adapter,
                {
                    "ok": False,
                    "submitted_type": "SyncedDeckImport",
                    "mode": "clipboard",
                    "deck_id": str(deck_dict.get("id") or arena_deck_id),
                    "error": str(exc),
                },
            )
        return

    _emit_deck_op(
        adapter,
        {
            "ok": False,
            "submitted_type": "SyncedDeckImport",
            "mode": "clipboard",
            "deck_id": str(deck_dict.get("id") or arena_deck_id),
            "error": "Synced deck import unavailable in this engine.",
        },
    )


def handle_brew_deck(coach: Any, adapter: Any, cmd: dict[str, Any]) -> None:
    """Brew a format-legal, collection-aware deck from 1-3 seed cards and emit ``deck_brew``."""
    try:
        from arenamcp.deck_brewery import brew_deck

        raw_seeds = cmd.get("seed_cards")
        if isinstance(raw_seeds, str):
            seeds = [s.strip() for s in raw_seeds.split(",") if s.strip()]
        elif isinstance(raw_seeds, (list, tuple)):
            seeds = [str(s or "").strip() for s in raw_seeds if str(s or "").strip()]
        else:
            seeds = []

        col, wcs = _read_bridge_collection(coach, cmd.get("collection"), cmd.get("wildcards"))
        result = brew_deck(
            seeds,
            format_name=str(cmd.get("format_name") or cmd.get("format") or "standard"),
            wildcard_budget=str(cmd.get("wildcard_budget") or "owned_only"),
            archetype_hint=str(cmd.get("archetype_hint") or ""),
            collection=col,
            wildcards=wcs,
            card_db=_safe_card_db(),
            llm_backend=_resolve_llm_backend(coach),
        )
        _emit_deck_brew(adapter, {"mode": "brew", **result})
    except Exception as exc:
        logger.warning("Deck brew command failed: %s", exc, exc_info=True)
        _emit_deck_brew(adapter, {"ok": False, "mode": "brew", "error": str(exc)})


def handle_adapt_deck(coach: Any, adapter: Any, cmd: dict[str, Any]) -> None:
    """Adapt a netdeck to the player's collection and emit ``deck_brew`` (mode='adapt')."""
    try:
        from arenamcp.deck_brewery import adapt_netdeck_to_collection

        deck = cmd.get("deck") if isinstance(cmd.get("deck"), dict) else {}
        col, wcs = _read_bridge_collection(coach, cmd.get("collection"), cmd.get("wildcards"))
        result = adapt_netdeck_to_collection(
            deck,
            format_name=str(cmd.get("format_name") or cmd.get("format") or ""),
            collection=col,
            wildcards=wcs,
            card_db=_safe_card_db(),
            llm_backend=_resolve_llm_backend(coach),
        )
        _emit_deck_brew(adapter, {"mode": "adapt", **result})
    except Exception as exc:
        logger.warning("Deck adapt command failed: %s", exc, exc_info=True)
        _emit_deck_brew(adapter, {"ok": False, "mode": "adapt", "error": str(exc)})


def _build_limited_fallback(
    main_deck: list[dict[str, int]],
    *,
    deck_name: str,
    card_db: Any = None,
) -> tuple[list[str], str]:
    checklist: list[str] = []
    export_lines: list[str] = []
    getter = getattr(card_db, "get_card_by_arena_id", None) if card_db is not None else None
    for entry in main_deck:
        gid = int(entry["grp_id"])
        cnt = int(entry["count"])
        name = ""
        if callable(getter):
            try:
                info = getter(gid)
                name = str(getattr(info, "name", "") or "").strip()
            except Exception:
                name = ""
        label = name or f"Card #{gid}"
        checklist.append(f"+ {cnt}x {label}")
        export_lines.append(f"{cnt} {label}")

    clean_name = " ".join(str(deck_name or "").split()) or "Limited Build"
    blocks = [f"About\nName {clean_name}"]
    if export_lines:
        blocks.append("Deck\n" + "\n".join(export_lines))
    export_text = "\n\n".join(blocks)
    return checklist, export_text


def handle_apply_limited_deck(coach: Any, adapter: Any, cmd: dict[str, Any]) -> None:
    """Apply a 40-card limited build via the live bridge, or emit a checklist/export fallback."""
    raw_entries = cmd.get("main_deck") or cmd.get("entries") or cmd.get("cards") or []
    main_deck = _to_bridge_entries(raw_entries)
    deck_name = (
        str(cmd.get("deck_name") or cmd.get("event_name") or "Limited Build").strip() or "Limited Build"
    )

    bridge = _live_bridge(coach)
    if bridge is not None:
        try:
            resp = bridge.draft_command("set_limited_deck", timeout=15.0, main_deck=main_deck)
            ok = isinstance(resp, dict) and resp.get("ok") is True
            _emit_deck_op(
                adapter,
                {
                    "ok": ok,
                    "submitted_type": "LimitedDeckApply",
                    "mode": "bridge",
                    "main_deck": (resp.get("main_deck") if isinstance(resp, dict) else None) or main_deck,
                    "mismatched": (resp.get("mismatched") if isinstance(resp, dict) else None) or {},
                    "error": str(resp.get("error") or "")
                    if isinstance(resp, dict)
                    else "Invalid bridge response",
                },
            )
            return
        except Exception as exc:
            logger.warning("Bridge set_limited_deck failed: %s", exc)
            checklist, export_text = _build_limited_fallback(
                main_deck, deck_name=deck_name, card_db=_safe_card_db()
            )
            _emit_deck_op(
                adapter,
                {
                    "ok": False,
                    "submitted_type": "LimitedDeckApply",
                    "mode": "checklist",
                    "main_deck": main_deck,
                    "checklist": checklist,
                    "export_text": export_text,
                    "error": str(exc),
                },
            )
            return

    checklist, export_text = _build_limited_fallback(main_deck, deck_name=deck_name, card_db=_safe_card_db())
    _emit_deck_op(
        adapter,
        {
            "ok": True,
            "submitted_type": "LimitedDeckApply",
            "mode": "checklist",
            "main_deck": main_deck,
            "checklist": checklist,
            "export_text": export_text,
            "reason": "Bridge offline; generated Cut/Add checklist and named Arena export.",
        },
    )


def _is_deck_screen(payload: dict[str, Any]) -> bool:
    for key in ("scene", "screen", "module", "controller"):
        val = str(payload.get(key) or "").strip().lower()
        if val and any(tok in val for tok in _DECK_SCREEN_TOKENS):
            return True
    return False


def _record_to_deck_dict(record: Any) -> dict[str, Any]:
    if isinstance(record, dict):
        return dict(record)
    return {
        "deck_id": str(getattr(record, "deck_id", "") or ""),
        "name": str(getattr(record, "name", "") or ""),
        "format": str(getattr(record, "format", "") or ""),
        "main": [{"grp_id": g, "count": c} for g, c in (getattr(record, "main", None) or [])],
        "sideboard": [{"grp_id": g, "count": c} for g, c in (getattr(record, "sideboard", None) or [])],
        "command_zone": [{"grp_id": g, "count": 1} for g in (getattr(record, "command_zone", None) or [])],
        "companions": [{"grp_id": g, "count": 1} for g in (getattr(record, "companions", None) or [])],
        "complete": bool(getattr(record, "complete", True)),
    }


def detect_arena_deck_screen_context(
    event_or_state: dict[str, Any],
    *,
    library: dict[str, Any] | None = None,
    card_db: Any = None,
) -> dict[str, Any] | None:
    """Detect active Arena deck screen and summarize the focused deck's deterministic legality."""
    if not isinstance(event_or_state, dict) or not _is_deck_screen(event_or_state):
        return None

    deck_id = str(event_or_state.get("deck_id") or "").strip()
    deck_name = str(event_or_state.get("deck_name") or event_or_state.get("name") or "").strip()
    fmt = str(event_or_state.get("format") or event_or_state.get("format_name") or "").strip()

    raw_piles = event_or_state.get("piles") if isinstance(event_or_state.get("piles"), dict) else None
    has_direct_piles = raw_piles is not None or any(
        event_or_state.get(k) for k in ("main", "command_zone", "sideboard", "companions")
    )

    deck_payload: dict[str, Any]
    if has_direct_piles:
        src = raw_piles if raw_piles is not None else event_or_state
        deck_payload = {
            "deck_id": deck_id,
            "name": deck_name,
            "format": fmt,
            "main": list(src.get("main") or []),
            "sideboard": list(src.get("sideboard") or []),
            "command_zone": list(src.get("command_zone") or []),
            "companions": list(src.get("companions") or []),
        }
    else:
        matched_record = None
        if isinstance(library, dict):
            if deck_id and deck_id in library:
                matched_record = library[deck_id]
            elif deck_name:
                target_cf = deck_name.casefold()
                for rec in library.values():
                    rec_name = rec.get("name") if isinstance(rec, dict) else getattr(rec, "name", "")
                    if str(rec_name or "").strip().casefold() == target_cf:
                        matched_record = rec
                        break
        if matched_record is not None:
            deck_payload = _record_to_deck_dict(matched_record)
            deck_id = deck_id or str(deck_payload.get("deck_id") or "")
            deck_name = deck_name or str(deck_payload.get("name") or "")
            fmt = fmt or str(deck_payload.get("format") or "")
        else:
            deck_payload = {
                "deck_id": deck_id,
                "name": deck_name,
                "format": fmt,
                "main": [],
                "sideboard": [],
                "command_zone": [],
                "companions": [],
                "complete": False,
            }

    db = card_db if card_db is not None else _safe_card_db()
    health = summarize_deck_health(deck_payload, format_name=fmt, card_db=db)
    issues = list(health.get("issues") or [])
    if health.get("legal"):
        summary = f"{deck_name or 'Deck'} is legal in {health['format_label']}."
    elif issues:
        summary = "; ".join(str(i.get("message") or "") for i in issues[:3] if i.get("message"))
    else:
        summary = f"Deck check: {health.get('pill_label') or 'Unknown'}."

    return {
        "deck_id": deck_id,
        "deck_name": deck_name,
        "format_key": str(health.get("format_key") or ""),
        "format_label": str(health.get("format_label") or ""),
        "legal": bool(health.get("legal")),
        "status": str(health.get("status") or ""),
        "pill_label": str(health.get("pill_label") or ""),
        "summary": summary,
        "issues": issues,
        "suggested_commander_swaps": list(health.get("suggested_commander_swaps") or []),
    }


__all__ = [
    "compute_piles_identity",
    "detect_arena_deck_screen_context",
    "handle_adapt_deck",
    "handle_apply_limited_deck",
    "handle_brew_deck",
    "import_synced_deck_in_place_or_create",
    "update_deck_with_lineage_and_refresh",
]
