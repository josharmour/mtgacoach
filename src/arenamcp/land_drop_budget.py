"""Per-turn land-drop budget: how many land plays remain once grants count.

The rules allow one land drop per turn. Permanents such as Icetill Explorer
("You may play an additional land on each of your turns") or Exploration raise
that allowance, while permissions like Crucible of Worlds change *where* a
land may be played from without adding a drop. Readers that equate
``lands_played == 0`` with "a drop is available" misreport those boards: after
the first drop they call the allowance used even while the game still offers a
Play Land action.
"""

from __future__ import annotations

import re
from typing import Any

DEFAULT_DROP_BUDGET = 1
# "You may play any number of lands" opens the floodgates; three is generous
# enough for every real board without inventing a fourth legal slot.
_ANY_NUMBER_BONUS = 3

_GRANT_WORD = re.compile(r"\b(?:additional|extra|one more)\b", re.I)
_NEGATED = re.compile(r"\b(?:can'?t|cannot|don'?t|doesn'?t|won'?t|never|no player|nobody)\b", re.I)
_OPPONENT_SUBJECT = re.compile(
    r"\bopponents?\b|\bdefending player\b|\beach opponent\b|\btarget opponent\b", re.I
)
_SELF_SUBJECT = re.compile(r"\byou\b|\byour\b|\beach player\b|\ball players\b", re.I)
_ANY_NUMBER = re.compile(r"\bany number of lands\b", re.I)
_TIED_NUMBER = re.compile(
    r"\b(an|one|two|three|four|five|six|\d+)\s+(?:additional|extra|one more)\s+lands?\b", re.I
)
_COUNT_WORDS = {"an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
_GRAVEYARD_PLAY = re.compile(
    r"\bplay\s+(?:any number of\s+)?lands?\s+from\s+(?:your|their)\s+graveyard\b", re.I
)


def _local_seat(state: dict[str, Any]) -> int | None:
    for player in state.get("players") or []:
        if isinstance(player, dict) and player.get("is_local"):
            seat = player.get("seat_id")
            if seat is not None:
                return seat
    seat = state.get("local_seat_id")
    return seat if isinstance(seat, int) else None


def _controlled(state: dict[str, Any], seat: int | None) -> list[dict[str, Any]]:
    if seat is None:
        seat = _local_seat(state)
    if seat is None:
        return []
    return [
        card
        for card in state.get("battlefield") or []
        if isinstance(card, dict) and (card.get("controller_seat_id") or card.get("owner_seat_id")) == seat
    ]


def _text(card: dict[str, Any]) -> str:
    raw = card.get("oracle_text") or card.get("text") or ""
    return re.sub(r"<[^>]*>", "", str(raw))


def _sentence_grant_count(sentence: str) -> int:
    if _ANY_NUMBER.search(sentence):
        return _ANY_NUMBER_BONUS
    match = _TIED_NUMBER.search(sentence)
    if match:
        word = match.group(1).lower()
        if word.isdigit():
            return int(word)
        return _COUNT_WORDS.get(word, 1)
    return 1


def extra_land_drop_grants(state: dict[str, Any], seat: int | None = None) -> list[tuple[str, int]]:
    """``(name, extra drops)`` per controlled permanent granting extra drops.

    Sentence-scoped matching, same shape as the deck-profile reader: a
    self-addressed permission to play additional/extra lands. Negated
    permissions are restrictions, and permissions aimed only at opponents
    never count. Each matching sentence adds its tied count (default one);
    one-shot wording counts while the permanent is out.
    """
    grants: list[tuple[str, int]] = []
    for card in _controlled(state, seat):
        name = str(card.get("name") or "?").strip() or "?"
        count = 0
        for sentence in re.split(r"[.;\n]", _text(card).lower()):
            if not (_GRANT_WORD.search(sentence) and "play" in sentence and "land" in sentence):
                continue
            if _NEGATED.search(sentence) or _OPPONENT_SUBJECT.search(sentence):
                continue
            if not _SELF_SUBJECT.search(sentence):
                continue
            count += _sentence_grant_count(sentence)
        if count:
            grants.append((name, count))
    return grants


def graveyard_land_plays(state: dict[str, Any], seat: int | None = None) -> list[str]:
    """Names of controlled permanents allowing land plays from the graveyard.

    A zone permission, not a drop: it changes where the turn's drops may be
    spent, never how many (Crucible of Worlds alone still allows one).
    """
    names: list[str] = []
    for card in _controlled(state, seat):
        for sentence in re.split(r"[.;\n]", _text(card)):
            if not _GRAVEYARD_PLAY.search(sentence):
                continue
            if _NEGATED.search(sentence) or _OPPONENT_SUBJECT.search(sentence):
                continue
            names.append(str(card.get("name") or "?").strip() or "?")
            break
    return names


def land_drop_budget(state: dict[str, Any], seat: int | None = None) -> int:
    """Total land plays available this turn: the default drop plus grants."""
    return DEFAULT_DROP_BUDGET + sum(count for _, count in extra_land_drop_grants(state, seat))


def land_drop_note(state: dict[str, Any], seat: int | None = None) -> str | None:
    """Compact prompt note naming the grants, e.g. ``"Icetill Explorer grants
    an extra land drop"``; None when no controlled permanent grants extras."""
    grants = extra_land_drop_grants(state, seat)
    if not grants:
        return None
    merged: dict[str, int] = {}
    for name, count in grants:
        merged[name] = merged.get(name, 0) + count
    total = sum(merged.values())
    if len(merged) == 1:
        name = next(iter(merged))
        if total == 1:
            return f"{name} grants an extra land drop"
        return f"{name} grants {total} extra land drops"
    names = ", ".join(list(merged)[:3])
    return f"{names} grant {total} extra land drops"
