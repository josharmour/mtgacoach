"""Resolve printed Oracle facts for conjured and spellbook-referenced cards.

Keeps strategic knowledge card-name-agnostic: extracts referenced card names
from Oracle rules text or Arena's native linked-conjuration metadata and looks
up only printed card facts locally without network downloads.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any

from arenamcp.card_db import (
    FallbackCardDatabase,
    ScryfallAdapter,
    initialized_card_database,
    is_bogus_type_line,
)
from arenamcp.card_facts.prompt_render import _BRACE_RE, _normalize_native_token
from arenamcp.match_context import oracle_lines

logger = logging.getLogger(__name__)

_CONJURE_TRIGGER_RE = re.compile(r"\b(?:conjure\w*|spellbook)\b", re.I)
_COUNT_WORD = r"(?:a|an|one|two|three|four|five|six|seven|eight|nine|ten|x|\d+)"
_CHAIN_SEP = rf"(?:,\s*(?:and\s+)?|\s+and\s+){_COUNT_WORD}\s+cards?\s+named\b"
_STOP_LOOKAHEAD = (
    r"(?="
    r"\s+(?:into|onto)\b"
    rf"|{_CHAIN_SEP}"
    r"|\s+and\s+(?:you\s+may|put|exile|shuffle|reveal|discard|sacrifice|create|draw)\b"
    r"|\s+(?:where\s+[x0-9]|that\s+perpetually|if\s+you|unless)\b"
    r"|,\s*(?:then|if|where|which|that)\b"
    r"|[.;!\n]|$"
    r")"
)
_CONJURE_NAMED_RE = re.compile(
    rf"\bconjures?\s+{_COUNT_WORD}\s+cards?\s+named\s+(.+?){_STOP_LOOKAHEAD}",
    re.I,
)
_CHAINED_NAMED_RE = re.compile(
    rf"(?:,\s*(?:and\s+)?|\s+and\s+){_COUNT_WORD}\s+cards?\s+named\s+(.+?){_STOP_LOOKAHEAD}",
    re.I,
)


def _clean_mtga_oracle(text: Any) -> str:
    """Convert MTGA brace/tag markup into clean deduplicated Oracle rules text."""
    raw = str(text or "")
    if not raw.strip():
        return ""
    converted = _BRACE_RE.sub(lambda m: _normalize_native_token(m.group(1)), raw)
    return "\n".join(oracle_lines(converted))


def extract_conjured_card_names(oracle_text: Any) -> list[str]:
    """Extract explicitly named conjured card titles from Oracle text."""
    text = str(oracle_text or "")
    if not text or not _CONJURE_TRIGGER_RE.search(text):
        return []
    names: list[str] = []
    seen: set[str] = set()

    def _add(raw_name: str) -> None:
        cleaned = raw_name.strip(" \t\r\n.,;:\"'")
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            names.append(cleaned)

    pos = 0
    while True:
        match = _CONJURE_NAMED_RE.search(text, pos)
        if not match:
            break
        _add(match.group(1))
        end = match.end()
        while True:
            chained = _CHAINED_NAMED_RE.match(text, end)
            if not chained:
                break
            _add(chained.group(1))
            end = chained.end()
        pos = end
    return names


def _card_texts(card: dict[str, Any]) -> str:
    parts: list[str] = []
    if card.get("oracle_text"):
        parts.append(str(card["oracle_text"]))
    for key in ("related_faces", "card_faces"):
        for face in card.get(key) or ():
            if isinstance(face, dict) and face.get("oracle_text"):
                parts.append(str(face["oracle_text"]))
    return "\n".join(parts)


def _local_only_db(card_db: Any) -> Any:
    """Wrap FallbackCardDatabase without ScryfallAdapter so offline lookups never hit the network."""
    sources = getattr(card_db, "sources", None)
    if sources is not None:
        local_sources = [source for source in sources if not isinstance(source, ScryfallAdapter)]
        return FallbackCardDatabase(local_sources) if local_sources else None
    return card_db


def _safe_str(val: Any) -> str:
    return "" if val is None else str(val).strip()


def _normalize_entry(
    *,
    name: str,
    grp_id: int | None,
    mana_cost: Any,
    type_line: Any,
    power: Any,
    toughness: Any,
    oracle_text: Any,
    kind: str,
) -> dict[str, Any]:
    tline = _safe_str(type_line)
    if tline and is_bogus_type_line(tline):
        tline = ""
    return {
        "name": _safe_str(name),
        "grp_id": int(grp_id)
        if isinstance(grp_id, int) and not isinstance(grp_id, bool) and grp_id > 0
        else 0,
        "mana_cost": _safe_str(mana_cost),
        "type_line": tline,
        "power": _safe_str(power),
        "toughness": _safe_str(toughness),
        "oracle_text": _clean_mtga_oracle(oracle_text),
        "kind": kind,
    }


def _enrich_native_entry(entry: dict[str, Any], name_db: Any) -> dict[str, Any]:
    if entry["mana_cost"] and entry["oracle_text"] and entry["type_line"]:
        return entry
    if name_db is None or not callable(getattr(name_db, "get_card_by_name", None)):
        return entry
    try:
        extra = name_db.get_card_by_name(entry["name"])
    except Exception:
        return entry
    if extra is None:
        return entry
    updated = dict(entry)
    if not updated["mana_cost"]:
        updated["mana_cost"] = _safe_str(getattr(extra, "mana_cost", ""))
    if not updated["type_line"]:
        tline = _safe_str(getattr(extra, "type_line", ""))
        if tline and not is_bogus_type_line(tline):
            updated["type_line"] = tline
    if not updated["power"]:
        updated["power"] = _safe_str(getattr(extra, "power", ""))
    if not updated["toughness"]:
        updated["toughness"] = _safe_str(getattr(extra, "toughness", ""))
    if not updated["oracle_text"]:
        updated["oracle_text"] = _clean_mtga_oracle(getattr(extra, "oracle_text", ""))
    return updated


def resolve_conjured_cards_for_card(
    gid: int | None,
    card: dict[str, Any],
    *,
    card_db: Any = None,
    allow_init_db: bool = False,
    include_spellbook: bool = True,
) -> list[dict[str, Any]]:
    """Resolve printed facts for cards conjured or drafted by ``card``."""
    if not isinstance(card, dict):
        return []
    combined_text = _card_texts(card)
    if not _CONJURE_TRIGGER_RE.search(combined_text):
        return []

    db = card_db
    if db is None:
        if allow_init_db:
            from arenamcp.card_db import get_card_database

            db = get_card_database()
        else:
            db = initialized_card_database()
    if db is None:
        return []

    local_db = _local_only_db(db)
    source_name_cf = _safe_str(card.get("name")).casefold()
    resolved: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    native = db.get_raw_mtgadb() if callable(getattr(db, "get_raw_mtgadb", None)) else None
    if (
        isinstance(gid, int)
        and not isinstance(gid, bool)
        and gid > 4
        and native is not None
        and getattr(native, "available", False)
        and callable(getattr(native, "get_linked_conjurations", None))
    ):
        for link_kind, linked_gid in native.get_linked_conjurations(gid):
            if link_kind == 1 and not include_spellbook:
                continue
            if linked_gid == gid:
                continue
            linked_card = native.get_card(linked_gid) if callable(getattr(native, "get_card", None)) else None
            if linked_card is None or getattr(linked_card, "is_token", False):
                continue
            lname = _safe_str(getattr(linked_card, "name", ""))
            lkey = lname.casefold()
            if not lname or lkey == source_name_cf or lkey in seen_names:
                continue
            entry = _normalize_entry(
                name=lname,
                grp_id=linked_gid,
                mana_cost=getattr(linked_card, "mana_cost", ""),
                type_line=getattr(linked_card, "type_line", ""),
                power=getattr(linked_card, "power", ""),
                toughness=getattr(linked_card, "toughness", ""),
                oracle_text=getattr(linked_card, "oracle_text", ""),
                kind="spellbook" if link_kind == 1 else "conjure",
            )
            entry = _enrich_native_entry(entry, local_db)
            seen_names.add(lkey)
            resolved.append(entry)

    if local_db is not None and callable(getattr(local_db, "get_card_by_name", None)):
        for ref_name in extract_conjured_card_names(combined_text):
            rkey = ref_name.casefold()
            if rkey == source_name_cf or rkey in seen_names:
                continue
            try:
                info = local_db.get_card_by_name(ref_name)
            except Exception as exc:
                logger.debug("Conjured card lookup failed for '%s': %s", ref_name, exc)
                continue
            if info is None or getattr(info, "is_token", False):
                continue
            tline = _safe_str(getattr(info, "type_line", ""))
            if "token" in tline.lower():
                continue
            iname = _safe_str(getattr(info, "name", "")) or ref_name
            ikey = iname.casefold()
            if ikey == source_name_cf or ikey in seen_names:
                continue
            arena_id = getattr(info, "arena_id", 0)
            entry = _normalize_entry(
                name=iname,
                grp_id=arena_id if isinstance(arena_id, int) else 0,
                mana_cost=getattr(info, "mana_cost", ""),
                type_line=tline,
                power=getattr(info, "power", ""),
                toughness=getattr(info, "toughness", ""),
                oracle_text=getattr(info, "oracle_text", ""),
                kind="conjure",
            )
            seen_names.add(ikey)
            seen_names.add(rkey)
            resolved.append(entry)

    return resolved


def resolve_catalog_conjured_cards(
    catalog: dict[int, dict[str, Any]],
    *,
    card_db: Any = None,
    allow_init_db: bool = False,
    include_spellbook: bool = True,
    source_ids: Iterable[int] | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """Resolve conjured/spellbook cards referenced by any card in ``catalog``.

    Skips card names already present in ``catalog`` so basic lands or other cards
    already described in the starting deck are not redundantly duplicated.
    """
    if not catalog:
        return {}
    catalog_names = {
        _safe_str(card.get("name")).casefold()
        for card in catalog.values()
        if isinstance(card, dict) and _safe_str(card.get("name"))
    }
    target_gids = (
        sorted(gid for gid in set(source_ids) if gid in catalog)
        if source_ids is not None
        else sorted(catalog)
    )
    out: dict[int, list[dict[str, Any]]] = {}
    for gid in target_gids:
        card = catalog[gid]
        entries = resolve_conjured_cards_for_card(
            gid,
            card,
            card_db=card_db,
            allow_init_db=allow_init_db,
            include_spellbook=include_spellbook,
        )
        filtered = [entry for entry in entries if entry["name"].casefold() not in catalog_names]
        if filtered:
            out[gid] = filtered
    return out


def format_conjured_card_entry(entry: dict[str, Any]) -> str:
    """Format one conjured/spellbook card as a single prompt line."""
    parts = [entry["name"]]
    if entry.get("mana_cost"):
        parts.append(entry["mana_cost"])
    type_str = entry.get("type_line") or ""
    if entry.get("power") != "" and entry.get("toughness") != "":
        type_str = f"{type_str} {entry['power']}/{entry['toughness']}".strip()
    if type_str:
        parts.append(type_str)
    oracle = " ".join(str(entry.get("oracle_text") or "").split())
    parts.append(oracle or "Rules unavailable.")
    return " | ".join(parts)


def format_conjured_cards_block(
    conjured_by_source: dict[int, list[dict[str, Any]]],
    catalog: dict[int, dict[str, Any]],
    *,
    max_spellbook_items: int = 15,
) -> str:
    """Format a clearly labeled block for deck playbook prompts."""
    if not conjured_by_source:
        return ""
    lines = [
        "REFERENCED CONJURED / SPELLBOOK CARDS "
        "(printed Oracle facts, not in starting deck; do NOT cite these as starting-deck card IDs in JSON):"
    ]
    for src_gid in sorted(conjured_by_source):
        entries = conjured_by_source[src_gid]
        src_name = _safe_str((catalog.get(src_gid) or {}).get("name")) or f"Unknown({src_gid})"
        conjured = [entry for entry in entries if entry.get("kind") != "spellbook"]
        spellbook = [entry for entry in entries if entry.get("kind") == "spellbook"]
        if conjured:
            lines.append(f"Conjured by {src_name} [grp:{src_gid}]:")
            for entry in conjured:
                lines.append(f"  {format_conjured_card_entry(entry)}")
        if spellbook:
            lines.append(f"Spellbook of {src_name} [grp:{src_gid}] (draft/conjure pool):")
            for entry in spellbook[:max_spellbook_items]:
                lines.append(f"  {format_conjured_card_entry(entry)}")
            if len(spellbook) > max_spellbook_items:
                lines.append(f"  ... (+{len(spellbook) - max_spellbook_items} more spellbook cards)")
    return "\n".join(lines)


def format_inline_conjured_summary(entries: list[dict[str, Any]], *, max_items: int = 9) -> str:
    """Format compact inline conjuration notes for a card's live rules line."""
    if not entries:
        return ""
    rendered: list[str] = []
    for entry in entries[:max_items]:
        head_parts = [part for part in (entry.get("mana_cost"), entry.get("type_line")) if part]
        if entry.get("power") != "" and entry.get("toughness") != "":
            head_parts.append(f"{entry['power']}/{entry['toughness']}")
        oracle = " ".join(str(entry.get("oracle_text") or "").split())
        detail = (
            f"{' '.join(head_parts)}: {oracle}" if head_parts and oracle else (oracle or " ".join(head_parts))
        )
        rendered.append(f"{entry['name']} ({detail})" if detail else entry["name"])
    suffix = f"; (+{len(entries) - max_items} more)" if len(entries) > max_items else ""
    return f"Conjures: {'; '.join(rendered)}{suffix}"
