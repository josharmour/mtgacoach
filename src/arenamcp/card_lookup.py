"""Core card, ability, and face-down object enrichment over the local card database.

Checks optional registered lookup hooks first (so hosted/extended runtimes can
overlay dynamic runtime card caches) and falls back cleanly to the unified
local FallbackCardDatabase.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from arenamcp.card_db import get_card_database
from arenamcp.coaching_hooks import get_card_lookup_provider

logger = logging.getLogger(__name__)

FACE_DOWN_GRP_ID = 3

_FACE_DOWN_REASONS: dict[int, str] = {
    2: "Morph",
    3: "Manifest",
    5: "Foretell",
    6: "Disguise",
    7: "Cloak",
    8: "Manifest Dread",
}


def _coerce_int(value: Any, default: int | None = None) -> int | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_ability_kind(kind: Any) -> bool:
    name = str(getattr(kind, "name", kind) or "").upper()
    return name in ("ABILITY", "GAMEOBJECTTYPE_ABILITY")


def face_down_reason_name(value: Any) -> str:
    """Resolve GRE face-down reason codes to readable names ('Disguise', 'Cloak', etc.)."""
    number = _coerce_int(value)
    if number is not None:
        return _FACE_DOWN_REASONS.get(number, "")
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(value or "").removeprefix("ReasonFaceDown_"))
    return name if name in _FACE_DOWN_REASONS.values() else ""


def is_face_down(obj: dict[str, Any]) -> bool:
    """True for a face-down object (explicit flag or non-ability grpId 3)."""
    if obj.get("face_down") or obj.get("isFacedown") or face_down_reason_name(obj.get("face_down_reason")):
        return True
    kind = obj.get("object_kind") or obj.get("object_type")
    return _coerce_int(obj.get("grp_id")) == FACE_DOWN_GRP_ID and not _is_ability_kind(kind)


def face_down_info(obj: dict[str, Any] | None = None) -> dict[str, Any]:
    """Name, type line, and granted ability text for a face-down object."""
    provider = get_card_lookup_provider()
    if provider is not None and hasattr(provider, "face_down_info"):
        return provider.face_down_info(obj)

    obj = obj or {}
    reason = face_down_reason_name(obj.get("face_down_reason"))
    types = " ".join(str(t) for t in obj.get("card_types") or []).lower()
    creature = ("creature" in types or not types) and reason != "Foretell"
    texts: list[str] = []
    db = get_card_database()
    for grp in obj.get("ability_grp_ids") or []:
        try:
            text = str(db.get_ability_text(int(grp)) or "")
        except Exception:
            text = ""
        if text and text not in texts:
            texts.append(text)
    name = ("Face-down 2/2" if creature else "Face-down card") + (f" ({reason})" if reason else "")
    return {
        "grp_id": _coerce_int(obj.get("grp_id"), FACE_DOWN_GRP_ID),
        "name": name,
        "oracle_text": "\n".join(texts),
        "type_line": "Creature" if creature else "",
        "mana_cost": "",
    }


def enrich_ability(grp_id: int) -> dict[str, Any]:
    """Look up ability text from the local MTGA database."""
    provider = get_card_lookup_provider()
    if provider is not None and hasattr(provider, "enrich_ability"):
        return provider.enrich_ability(grp_id)

    text = ""
    try:
        text = str(get_card_database().get_ability_text(int(grp_id)) or "")
    except Exception:
        pass
    return {
        "grp_id": grp_id,
        "name": f"Ability (ID: {grp_id})",
        "oracle_text": text,
        "type_line": "Ability",
        "mana_cost": "",
    }


def enrich_with_oracle_text(grp_id: int) -> dict[str, Any]:
    """Resolve card metadata (name, type_line, mana_cost, oracle_text) by MTGA grp_id."""
    provider = get_card_lookup_provider()
    if provider is not None and hasattr(provider, "enrich_with_oracle_text"):
        return provider.enrich_with_oracle_text(grp_id)

    if grp_id == 0:
        return {"grp_id": 0, "name": "Unknown", "oracle_text": "", "type_line": "", "mana_cost": ""}
    if grp_id == FACE_DOWN_GRP_ID:
        return face_down_info()

    try:
        card = get_card_database().get_card_by_arena_id(grp_id)
    except Exception:
        card = None

    if card is None:
        return {
            "grp_id": grp_id,
            "name": f"Card#{grp_id}",
            "oracle_text": "",
            "type_line": "",
            "mana_cost": "",
        }

    result: dict[str, Any] = {
        "grp_id": grp_id,
        "name": str(getattr(card, "name", "") or f"Card#{grp_id}"),
        "oracle_text": str(getattr(card, "oracle_text", "") or ""),
        "type_line": str(getattr(card, "type_line", "") or ""),
        "mana_cost": str(getattr(card, "mana_cost", "") or ""),
    }
    related = getattr(card, "related_faces", None)
    if related:
        result["related_faces"] = related
    return result


def card_object_info(obj: dict[str, Any]) -> dict[str, Any]:
    """Enrich a non-ability game object, keeping face-down objects distinct from ability ids."""
    provider = get_card_lookup_provider()
    if provider is not None and hasattr(provider, "card_object_info"):
        return provider.card_object_info(obj)

    if is_face_down(obj):
        return face_down_info(obj)
    grp_id = _coerce_int(obj.get("grp_id"), 0) or 0
    info = enrich_with_oracle_text(grp_id)
    kind = str(getattr(obj.get("object_kind"), "name", obj.get("object_kind")) or "").upper()
    if kind in ("CARD", "GAMEOBJECTTYPE_CARD") and str(info.get("type_line") or "") == "Ability":
        return {**info, "name": f"Unknown ({grp_id})", "oracle_text": "", "type_line": ""}
    return info


def get_card_info(grp_id: int) -> dict[str, Any]:
    """Return full card details dict for ``grp_id``."""
    provider = get_card_lookup_provider()
    if provider is not None and hasattr(provider, "get_card_info"):
        return provider.get_card_info(grp_id)

    info = enrich_with_oracle_text(grp_id)
    try:
        card = get_card_database().get_card_by_arena_id(grp_id)
        if card is not None:
            info.setdefault("cmc", getattr(card, "cmc", 0))
            info.setdefault("colors", list(getattr(card, "colors", ()) or ()))
            info.setdefault("scryfall_uri", str(getattr(card, "scryfall_uri", "") or ""))
    except Exception:
        pass
    return info
