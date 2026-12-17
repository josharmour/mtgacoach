"""Generic mana cost reductions read from Oracle text.

"This spell costs {X} less to cast, where X is the greatest power among
creatures you control" (Ghalta the Unstoppable), "This spell costs {1} less
to cast for each artifact you control", "... where X is the number of
creatures you control". ``parse_cost_reduction`` reads the spell's own
reduction ("this spell"). The plan validator and replay also read
unconditional static reductions granted by other permanents.

Pro YFRA game 2026-10-18 (match 1 turn 15): Seed Suture made the Beast 5/5,
then Ghalta cost {3}{G}. The planner read Ghalta at its printed nine.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_HEAD = r"\bthis spell costs \{(?P<n>x|\d+)\} less to cast\b"
_GREATEST_POWER = re.compile(
    _HEAD + r",? where x is the greatest power among (?:other )?creatures you control\b"
)
_NUMBER_OF = re.compile(_HEAD + r",? where x is the number of (?P<what>[a-z -]+?) you control\b")
_FOR_EACH = re.compile(_HEAD + r" for each (?P<what>[a-z -]+?) you control\b")


@dataclass(frozen=True)
class CostReduction:
    """``amount`` generic mana less per unit of ``per``: "greatest_power" or a permanent noun."""

    amount: int
    per: str
    text: str


def parse_cost_reduction(oracle_text: str) -> CostReduction | None:
    text = re.sub(r"<[^>]*>", "", str(oracle_text or "")).lower()
    match = _GREATEST_POWER.search(text)
    if match and match.group("n") == "x":
        return CostReduction(1, "greatest_power", match.group(0))
    for pattern in (_NUMBER_OF, _FOR_EACH):
        match = pattern.search(text)
        if match:
            n = match.group("n")
            amount = 1 if n == "x" else int(n)
            if pattern is _NUMBER_OF and n != "x":
                continue
            what = re.sub(r"^(?:a|an|other)\s+", "", match.group("what").strip())
            return CostReduction(amount, what.rstrip("s") if what.endswith("s") else what, match.group(0))
    return None


def _matches(card: dict, noun: str) -> bool:
    type_line = str(card.get("type_line") or "").lower()
    if noun in ("permanent", "card"):
        return True
    words = noun.split()
    return all(re.search(rf"\b{re.escape(w)}s?\b", type_line) for w in words if w not in ("and", "or"))


def reduction_amount(reduction: CostReduction | None, creature_powers, permanents=()) -> int:
    """How much generic mana ``reduction`` saves now: ``creature_powers`` are our creatures'
    powers, ``permanents`` our permanents (cards with type lines)."""
    if reduction is None:
        return 0
    if reduction.per == "greatest_power":
        return reduction.amount * max(0, max(creature_powers, default=0))
    if reduction.per == "creature":
        return reduction.amount * len(list(creature_powers))
    return reduction.amount * sum(1 for c in permanents if isinstance(c, dict) and _matches(c, reduction.per))


def reduced_mana_value(mana_value: int, pips: int, reduction: int) -> int:
    """The mana to pay once ``reduction`` generic is taken off: coloured pips stay."""
    generic = max(0, mana_value - pips)
    return mana_value - min(generic, max(0, reduction))


# A permanent that makes some of its controller's spells cheaper, as one whole sentence:
# "White spells you cast cost {1} less to cast." (Pearl Medallion), "Instant and sorcery
# spells you cast cost {1} less to cast.", "Spells you cast cost {1} less to cast." A
# condition or count after it ("for each", "if", "during") is not read: no reduction.
_STATIC_REDUCER = re.compile(r"(?P<what>[a-z ,]*?)\s*spells you cast cost \{o?(?P<n>\d+)\} less to cast\.?")
_COLOR_WORDS = {"white": "W", "blue": "U", "black": "B", "red": "R", "green": "G"}


def _static_reducers(cards: list[dict]) -> list[tuple[list[list[str]], int]]:
    """(qualifier groups, generic mana off) for each static cost reduction on ``cards`` (#170).

    "instant and sorcery" is two groups (either), "white creature" one (both);
    no qualifier at all reduces every spell.
    """
    from arenamcp.combat_keywords import printed_abilities_suppressed

    found: list[tuple[list[list[str]], int]] = []
    for card in cards:
        if not isinstance(card, dict) or card.get("is_phased_out") or printed_abilities_suppressed(card):
            continue
        text = re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")).lower()
        for sentence in re.split(r"\n|(?<=\.)\s+", text):
            match = _STATIC_REDUCER.fullmatch(sentence.strip())
            if not match:
                continue
            groups: list[list[str]] = [[]]
            for word in match.group("what").replace(",", " ").split():
                if word in ("and", "or"):
                    groups.append([])
                else:
                    groups[-1].append(word)
            found.append(([group for group in groups if group], int(match.group("n"))))
    return found


def _spell_colors(card: dict, pips: tuple) -> set[str]:
    colors = set()
    for color in card.get("colors") or card.get("color") or []:
        word = str(color).lower().replace("cardcolor_", "")
        colors.add(_COLOR_WORDS.get(word, word.upper()[:1]))
    if not colors:
        colors = {color for pip in pips for color in pip} - {"C"}
    return colors & set(_COLOR_WORDS.values())


def _reduction_for(card: dict, pips: tuple, reducers: list[tuple[list[list[str]], int]]) -> int:
    """The generic mana our static reducers take off this spell (#170)."""
    if not reducers:
        return 0
    types = f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or [])}".lower()
    colors = _spell_colors(card, pips)

    def fits(word: str) -> bool:
        if word in _COLOR_WORDS:
            return _COLOR_WORDS[word] in colors
        if word == "colorless":
            return not colors
        if word == "multicolored":
            return len(colors) > 1
        if word == "monocolored":
            return len(colors) == 1
        if word.startswith("non") and len(word) > 3:
            return not fits(word[3:])
        return bool(re.search(rf"\b{re.escape(word)}s?\b", types))

    return sum(
        amount for groups, amount in reducers if not groups or any(all(fits(w) for w in g) for g in groups)
    )
