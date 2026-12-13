"""Prompt rules that apply only when their subject is in the game.

The decision, planner and coach system prompts grew special cases from past
games: Vehicles and crew, animated lands and artifacts, haste-granting
Equipment, commanders, library searches. Every call carried all of them: in a
Limited game with none of those cards, ~800 of a typed decision's ~1,950
system-prompt tokens (2026-10-18 prompt audit). A rule now names its subject
(:data:`SUBJECTS`); a prompt leaves out a rule whose subject is absent from our
visible cards and the pending decision. With every subject present the text is
the full prompt, unchanged.

The check is deliberately generous: any of our cards in any visible zone, or
an option label, that mentions the subject keeps its rules. The coach's
Secrets of Strixhaven keyword primer ("set_mechanics") counts either side's
cards.
``ARENAMCP_SITUATIONAL_RULES=0`` sends every rule.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Iterable, Sequence
from typing import Any

logger = logging.getLogger(__name__)

SUBJECTS = frozenset(
    {
        "commander",
        "vehicle",
        "animation",
        "equipment",
        "library",
        "set_mechanics",
        "mana_float",
        "hand_size",
        "burst_mana",
        "cantrip",
        "free_cast",
    }
)
_ZONES = ("hand", "battlefield", "stack", "command", "graveyard", "exile")
# The Secrets of Strixhaven keywords the coach prompt explains (coach_prompts):
# present on any visible card, either side.
_SET_MECHANICS = re.compile(
    r"\b(?:prepared?|increment|paradigm|infusion|opus|repartee|flashback|converge)\b", re.I
)
_VEHICLE = re.compile(r"\bvehicle\b|\bcrew(?:s|ed)?\b", re.I)
_ANIMATION = re.compile(
    r"\bbecomes? (?:a|an)\b[^.]*\bcreature\b|\bit'?s an? [^.]*\bcreature\b|\bis (?:also )?an? [^.]*\bcreature\b",
    re.I,
)
_EQUIPMENT = re.compile(r"\bequip", re.I)
_MANA_FLOAT = re.compile(
    r"\breturn all permanents to their owners['’] hands\b"
    r"|\buntap up to (?:two|three|four|five|six|seven|\d+|all) lands\b"
    r"|\buntap (?:two|three|four|five|six|seven|\d+|all) lands(?: you control)?\b"
    r"|\buntap all tapped permanents\b"
    r"|\bdestroy all lands\b"
    r"|\bchooses a number of lands they control equal to the number of lands controlled by\b",
    re.I,
)
_HAND_SIZE = re.compile(
    r"\b(?:activate|use this ability) only if you have (?:exactly )?(?:seven|7|no|zero|one or fewer) cards? in hand\b"
    r"|\bhellbent\b"
    r"|\b(?:as long as|if) you have no cards in hand\b"
    r"|\bgreater than the number of cards in your hand\b",
    re.I,
)
_BURST_MANA = re.compile(
    r"(?:^|\n)\s*(?:"
    r"(?:\{o?t\}\s*,\s*|discard your hand\s*,\s*)sacrifice (?!this token\b)[^:\n]+"
    r"|sacrifice (?!this token\b)[^:,\n]+\s*,\s*discard your hand"
    r"):\s*add (?:one|two|three) mana of any(?: one)? colou?r\b",
    re.I,
)
_CANTRIP = re.compile(
    r"\bdraw three cards,\s*then put two cards from your hand on top of your library\b",
    re.I,
)
_FREE_CAST = re.compile(
    r"\byou may cast (?:spells|nonland cards|a spell) from your hand(?: or [^.\n]+)? without paying (?:their|its) mana costs?\b",
    re.I,
)


def _strip_reminder(text: str) -> str:
    return re.sub(r"\([^)]*\)", "", text)


def _is_zero_mana_burst_artifact(card: dict[str, Any]) -> bool:
    """True for consumable 0-mana burst-mana artifacts (e.g. Lotus-class), excluding tokens."""
    if card.get("is_token"):
        return False
    ct = " ".join(str(t).removeprefix("CardType_") for t in (card.get("card_types") or ()))
    type_line = f"{card.get('type_line') or ''} {ct}".lower()
    if "artifact" not in type_line or any(t in type_line for t in ("token", "creature", "land")):
        return False
    raw_cost = str(card.get("mana_cost") or "").strip().lower().replace("{o", "{")
    if raw_cost and raw_cost != "{0}":
        return False
    cmc = card.get("cmc")
    if isinstance(cmc, (int, float)) and cmc != 0:
        return False
    oracle = _strip_reminder(str(card.get("oracle_text") or ""))
    return bool(_BURST_MANA.search(oracle))


def _card_extra_subjects(card: dict[str, Any], card_text: str) -> set[str]:
    """Card-scoped situational subjects derived purely from Oracle text and types."""
    found: set[str] = set()
    if _MANA_FLOAT.search(card_text):
        found.add("mana_float")
    if _HAND_SIZE.search(card_text):
        found.add("hand_size")
    if _is_zero_mana_burst_artifact(card):
        found.add("burst_mana")
    if _CANTRIP.search(card_text):
        found.add("cantrip")
    if _FREE_CAST.search(card_text):
        found.add("free_cast")
    return found


def compose(parts: Sequence[tuple[str | None, str]], subjects: Iterable[str] = SUBJECTS) -> str:
    """The text of ``parts`` (subject, text) whose subject is None (always) or in ``subjects``."""
    wanted = set(subjects)
    return "".join(text for subject, text in parts if subject is None or subject in wanted)


def subjects_in_play(
    state: dict | None, decision: Any = None, extra_text: Iterable[str] = ()
) -> frozenset[str]:
    """The :data:`SUBJECTS` our visible cards, the pending decision or ``extra_text`` (menu lines) touch.

    A snapshot it cannot read gets every subject: a rule is never dropped by an error.
    """
    if os.environ.get("ARENAMCP_SITUATIONAL_RULES") == "0":
        return SUBJECTS
    try:
        return _subjects_in_play(state if isinstance(state, dict) else {}, decision, extra_text)
    except Exception as error:
        logger.debug("situational rules: sending every rule (%s)", error)
        return SUBJECTS


def _subjects_in_play(state: dict, decision: Any, extra_text: Iterable[str]) -> frozenset[str]:
    local = state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players") or [] if isinstance(p, dict) and p.get("is_local")),
        None,
    )
    texts: list[str] = [str(text) for text in extra_text]
    for option in getattr(decision, "options", ()) or ():
        texts.append(str(getattr(option, "label", "") or ""))
    found: set[str] = set()
    for zone in _ZONES:
        for card in state.get(zone) or []:
            if not isinstance(card, dict):
                continue
            card_text = f"{card.get('type_line') or ''}\n{card.get('oracle_text') or ''}"
            if _SET_MECHANICS.search(card_text):
                found.add("set_mechanics")
            side = card.get("controller_seat_id") or card.get("owner_seat_id")
            if local is not None and side not in (None, local):
                continue
            if zone == "command":
                found.add("commander")
            found.update(_card_extra_subjects(card, card_text))
            texts.append(card_text)
    text = "\n".join(texts)
    if _SET_MECHANICS.search(text):
        found.add("set_mechanics")
    if getattr(decision, "min_weight", None) is not None or _VEHICLE.search(text):
        found.update(("vehicle", "animation"))  # crewing animates the Vehicle
    if _ANIMATION.search(text):
        found.add("animation")
    if _EQUIPMENT.search(text):
        found.add("equipment")
    if _MANA_FLOAT.search(text):
        found.add("mana_float")
    if _HAND_SIZE.search(text):
        found.add("hand_size")
    if _CANTRIP.search(text):
        found.add("cantrip")
    if _FREE_CAST.search(text):
        found.add("free_cast")
    from arenamcp.deck_strategy import commander_ids
    from arenamcp.match_context import library_in_play

    if commander_ids(state):
        found.add("commander")

    if (
        getattr(decision, "request_type", None) == "Search"
        or state.get("library_listed")
        or library_in_play(state)
    ):
        found.add("library")
    return frozenset(found)


def deck_subjects(state: dict | None) -> frozenset[str]:
    """The :data:`SUBJECTS` present in the starting deck or format/commander metadata.

    Never reads live zones (``hand``, ``battlefield``, ``stack``, ``graveyard``,
    ``exile``), pending decision options, or ``library_in_play`` so callers can
    build a match-immutable prefix.
    """
    if os.environ.get("ARENAMCP_SITUATIONAL_RULES") == "0":
        return SUBJECTS
    if not isinstance(state, dict):
        return frozenset()
    try:
        return _deck_subjects(state)
    except Exception as error:
        logger.debug("deck situational rules: sending every rule (%s)", error)
        return SUBJECTS


def _deck_subjects(state: dict) -> frozenset[str]:
    from arenamcp.deck_strategy import commander_ids
    from arenamcp.match_context import _LIBRARY_EFFECT_RE, _local_card

    found: set[str] = set()
    fmt = f"{state.get('format_name') or ''} {state.get('event_id') or ''}".lower()
    if commander_ids(state) or "brawl" in fmt or "commander" in fmt:
        found.add("commander")

    entries: list[dict[str, Any]] = []
    catalog_raw = state.get("deck_catalog")
    if catalog_raw is not None:
        if not isinstance(catalog_raw, dict):
            raise TypeError(f"deck_catalog must be a dict, got {type(catalog_raw).__name__}")
        for card in catalog_raw.values():
            if not isinstance(card, dict):
                raise TypeError(f"deck_catalog entry must be a dict, got {type(card).__name__}")
            entries.append(card)
    if not entries:
        deck_cards = state.get("deck_cards")
        if deck_cards:
            epoch = int(time.monotonic() // 30)
            for gid in sorted({gid for gid in deck_cards if isinstance(gid, int) and gid > 4}):
                card = _local_card(gid, epoch)
                if isinstance(card, dict):
                    entries.append(card)

    for card in entries:
        card_text = f"{card.get('type_line') or ''}\n{card.get('oracle_text') or ''}"
        if _SET_MECHANICS.search(card_text):
            found.add("set_mechanics")
        if _VEHICLE.search(card_text):
            found.update(("vehicle", "animation"))  # crewing animates the Vehicle
        if _ANIMATION.search(card_text):
            found.add("animation")
        if _EQUIPMENT.search(card_text):
            found.add("equipment")
        if _LIBRARY_EFFECT_RE.search(card_text):
            found.add("library")
        found.update(_card_extra_subjects(card, card_text))
    return frozenset(found)


def dynamic_subjects(
    state: dict | None,
    decision: Any = None,
    extra_text: Iterable[str] = (),
    *,
    match_subjects: Iterable[str] = (),
) -> frozenset[str]:
    """Live situational subjects active right now beyond ``match_subjects``."""
    return subjects_in_play(state, decision, extra_text) - frozenset(match_subjects)
