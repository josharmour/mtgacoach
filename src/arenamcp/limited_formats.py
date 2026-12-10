"""Which 17lands expansion rates a limited event (stdlib only: on the decision path).

Alchemy drafts: Arena names the event "PremierDraft_YFRA_20261013"; 17lands files
it as "Y26FRA" (Alchemy year + base set). Its win rates stay hidden until a card
has ~500 games, so paper cards borrow the base set's numbers until then
(draftstats.merge_alchemy_rows).
"""

from __future__ import annotations

import logging
import re
import time

logger = logging.getLogger(__name__)

_ALCHEMY_TOKEN = re.compile(r"^Y([A-Z][A-Z0-9]{2})$")
_EVENT_DATE = re.compile(r"^(20\d\d)\d{4}$")
_SET_TOKEN_3 = re.compile(r"^[A-Z][A-Z0-9]{2}$")
_SET_TOKEN_4 = re.compile(r"^[A-Z][A-Z0-9]{3}$")
_NON_SET_TOKENS = frozenset(
    {
        "BO1",
        "BO3",
        "BOT",
        "COMP",
        "CUBE",
        "DAY1",
        "DAY2",
        "JUMP",
        "LIVE",
        "MCQ",
        "MTG",
        "MTGA",
        "MWM",
        "OPEN",
        "PICK",
        "PLAY",
        "POD",
        "PRO",
        "PTQ",
        "QUAL",
        "RCQ",
        "TEST",
        "TRAD",
        "TWO",
        "WCQ",
    }
)
# Base set -> 17lands expansion of the limited event being played.
_event_expansions: dict[str, str] = {}
# Base set -> 17lands draft format ("PremierDraft", "TradDraft", "PickTwoDraft").
_event_formats: dict[str, str] = {}


def draft_format_from_event(event_name: str) -> str:
    """Map an Arena draft event name to a 17lands public-dataset draft format."""
    low = str(event_name or "").strip().lower()
    if "picktwo" in low or "pick_two" in low:
        return "PickTwoDraft"
    if "trad" in low:
        return "TradDraft"
    return "PremierDraft"


def _base_set_from_event(event_name: str) -> str:
    alchemy = alchemy_expansion(event_name)
    if alchemy is not None:
        return alchemy[0]
    parts = [p.strip() for p in str(event_name or "").split("_") if p.strip()]
    # Prefer uppercase-in-source 3-char set codes (TRK, FRA, OM1, MH3) before 4-char codes
    for raw in parts:
        if raw.isupper() and _SET_TOKEN_3.match(raw) and raw not in _NON_SET_TOKENS and not raw.isdigit():
            return raw
    for raw in parts:
        tok = raw.upper()
        if raw.isupper() and _SET_TOKEN_4.match(tok) and tok not in _NON_SET_TOKENS and not tok.isdigit():
            return tok
    for raw in parts:
        tok = raw.upper()
        if _SET_TOKEN_3.match(tok) and tok not in _NON_SET_TOKENS and not tok.isdigit():
            return tok
    return ""


def alchemy_expansion(event_name: str) -> tuple[str, str] | None:
    """(base set, 17lands expansion) for an Alchemy event name, e.g. ("FRA", "Y26FRA")."""
    parts = str(event_name or "").split("_")
    base = next((m.group(1) for part in parts if (m := _ALCHEMY_TOKEN.match(part))), "")
    if not base:
        return None
    year = next((m.group(1) for part in parts if (m := _EVENT_DATE.match(part))), "")
    yy = (year or time.strftime("%Y"))[2:]
    return base, f"Y{yy}{base}"


def use_event_expansion(event_name: str) -> None:
    """Point a base set's ratings at the 17lands expansion and format of this event."""
    fmt = draft_format_from_event(event_name)
    alchemy = alchemy_expansion(event_name)
    if alchemy is not None:
        base, expansion = alchemy
        if _event_expansions.get(base) != expansion:
            logger.info(f"17lands ratings for {base} come from {expansion} ({event_name})")
        _event_expansions[base] = expansion
        _event_formats[base] = fmt
        return
    base = _base_set_from_event(event_name)
    for part in str(event_name or "").split("_"):
        if _event_expansions.pop(part.upper(), None):
            logger.info(f"17lands ratings for {part.upper()} back to the base set ({event_name})")
    if base:
        if _event_formats.get(base) != fmt:
            logger.info(f"17lands draft format for {base} set to {fmt} ({event_name})")
        _event_formats[base] = fmt


def ratings_expansion(set_code: str) -> str:
    """The 17lands expansion that rates ``set_code`` for the current event."""
    code = str(set_code or "").upper()
    return _event_expansions.get(code, code)


def ratings_format(set_code: str) -> str:
    """The 17lands draft format that rates ``set_code`` for the current event."""
    code = str(set_code or "").upper()
    return _event_formats.get(code, "PremierDraft")
