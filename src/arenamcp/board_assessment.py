"""Deterministic, log-derived board assessment: clocks, race, role and lookahead.

Answers, from the same snapshot the planner sees (``server.get_game_state``
shape: ``players``/``turn``/``battlefield``/``hand``), the questions a human
asks before planning a turn:

* **clocks** - how many attacks each side needs to kill the other through the
  other side's best blocks (``combat_solver``), counting flying/reach, menace,
  trample, first strike, deathtouch and printed "can't be blocked";
* **race** - whose killing attack comes first, with turn order;
* **role** - "who's the beatdown": aggressor, defender, race or
  control/stabilize, with a one-line reason;
* **threats** - the opponent's most dangerous permanents and why;
* **mana** - lands, land drops in hand, colours, castability on T/T+1/T+2;
* **lookahead** - deploy the best castable plays each of our next three turns
  (a small knapsack that prefers board presence when defending) and project
  our life if the opponent attacks every turn and we block with what we have;
* **lines** - ``line_search`` compares candidate lines (land, casts and modes,
  attacks, two opponent attacks and a greedy third turn) against that greedy
  projection, which stays the baseline. The best line becomes the lookahead
  and sets dead_in (``dead_in_greedy`` keeps the greedy value), adds the only
  surviving / lethal line flags, the attack posture and the LINES prompt
  facts. While a hand spell castable on T or T+1 does something the search
  can't value (``line_search_moves.unmodelled_effect``), or our own choice or
  effect waits on the stack, those claims are qualified ("best modelled
  line ...; not modelled: X") and force no role; such a cast castable before
  their next attack, or the pending choice, also rules out ALL-IN.
  ARENAMCP_LINE_SEARCH=0, a failed or a truncated search keep the greedy
  facts (with the search switched on, the pending check still applies).

Everything is board-only and deliberately conservative. The opponent's hand,
top-decks, combat tricks, cost reductions, engines that add attackers (token
makers) and anthem changes are NOT modelled; they are listed in ``unknowns``
instead of guessed. Lifelink is (``_combat_life``): a lifelink blocker's
damage heals its side inside a clock, and a side's own lifelink attacks
heal it between the other side's attacks (``_simulate_attacks``' drain). No
LLM, no I/O; a typical board takes a few milliseconds.

Example (2026-10-06 FRA game 1, our T12 at 11 life, no creatures, opponent
with four creatures and 7 power): role ``control/stabilize``, their clock 2,
"dead in 2 turns unless we stabilize", lookahead T12 = play Island and cast
Undulating Witness rather than the Murmuring Volume the tactical coach chose.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from itertools import combinations
from types import SimpleNamespace
from typing import Any

from arenamcp.attack_potential import (
    annotated,
    attack_bodies,
    attack_round,
    attack_trigger_drain,
    modelled_attack_trigger,
)
from arenamcp.combat_hit import loses_on_combat_hit
from arenamcp.combat_keywords import (
    grants_minimum_blocker_power,
    has_combat_keyword,
    is_creature_modified,
    modified_conditional_keywords,
    printed_abilities_suppressed,
    projected_blocker_power,
)
from arenamcp.combat_solver import _death_life, _resolve_attacker, _search_blocks, combat_resource_roles
from arenamcp.combat_strategy import _CANT_BLOCK, _rules_text, loyalty
from arenamcp.limited_rules import rules_profile
from arenamcp.mulligan_policy import _land_colors, _mana_value, _pip_matching, hand_card
from arenamcp.persistent_returns import returned_enchantment
from arenamcp.ward import ward_of

logger = logging.getLogger(__name__)

ROLE_AGGRESSOR = "aggressor"
ROLE_DEFENDER = "defender"
ROLE_RACE = "race"
ROLE_CONTROL = "control/stabilize"
ROLE_UNDETERMINED = "undetermined"
ROLES = (ROLE_AGGRESSOR, ROLE_DEFENDER, ROLE_RACE, ROLE_CONTROL, ROLE_UNDETERMINED)

# Attacks simulated for a clock; beyond this, once nobody dies any more, the
# last attack is extrapolated (``_simulate_attacks``).
_HORIZON = 6
# Clocks longer than this are reported as this value.
_MAX_CLOCK = 20
# Our turns in the lookahead (T, T+1, T+2).
_LOOKAHEAD_TURNS = 3
# Block assignments scored per combat; larger boards use the solver's greedy
# fallback, which keeps one assessment within a few milliseconds.
_MAX_BLOCK_OPTIONS = 2048
# Spells considered together in one turn of the deployment knapsack.
_MAX_SPELLS_PER_TURN = 3

# Plays that neither add to the board nor interact with the opponent's board.
NON_BOARD_ROLES = frozenset({"draw", "selection", "ramp", "cycling"})


# --- small card helpers ------------------------------------------------------


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _types(card: dict) -> str:
    return f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or [])}".lower()


def _is_creature(card: dict) -> bool:
    return "creature" in _types(card)


def _is_land(card: dict) -> bool:
    return bool(re.search(r"\bland\b", _types(card).replace("cardtype_land", "land")))


def _controller(card: dict) -> int | None:
    return card.get("controller_seat_id") or card.get("owner_seat_id")


def _name(card: dict) -> str:
    return str(card.get("name") or "a card")


def _text(card: dict) -> str:
    """Lower-case rules text without reminder text; the card's name becomes '~'."""
    text = _rules_text(card)
    name = str(card.get("name") or "").lower()
    if name:
        text = text.replace(name, "~")
        short = name.split(",")[0].strip()
        if short and short != name:
            text = text.replace(short, "~")
    return text


def _seats(state: dict) -> tuple[int | None, int | None]:
    players = [p for p in state.get("players") or [] if isinstance(p, dict)]
    local = state.get("local_seat_id") or next((p.get("seat_id") for p in players if p.get("is_local")), None)
    opponent = state.get("opponent_seat_id") or next(
        (p.get("seat_id") for p in players if p.get("seat_id") is not None and p.get("seat_id") != local),
        None,
    )
    return local, opponent


def _life(state: dict, seat: int | None) -> int:
    for player in state.get("players") or []:
        if isinstance(player, dict) and player.get("seat_id") == seat:
            value = _int(player.get("life_total"))
            return 20 if value is None else value
    return 20


def _player(state: dict, seat: int | None) -> dict:
    return next(
        (p for p in state.get("players") or [] if isinstance(p, dict) and p.get("seat_id") == seat),
        {},
    )


# --- card roles ----------------------------------------------------------------

_TARGET_PHRASE = r"target (?P<what>(?:[a-z-]+,? (?:or )?)*?(?:creature|permanent|planeswalker)s?)"
_DESTROY = re.compile(r"\b(?:destroy|exile) " + _TARGET_PHRASE)
_BLINK_RETURN = re.compile(
    r"^exile\b[^.;\n]*?(?:[.;]\s*)?\breturn (?:it|them|that card|those cards)\b"
    r"[^.;\n]*?\b(?:to|onto) the battlefield\b[^.;\n]*"
)
_DAMAGE = re.compile(
    r"\bdeals? (?P<n>\d+|x) damage to (?:target|any target|each creature|each (?:other )?creature"
    r"|each creature (?:and planeswalker )?(?:your opponents|an opponent) controls?|up to)"
)
_SHRINK = re.compile(r"\btarget creature (?:an opponent controls )?gets? [-−–](?P<p>\d+|x)/[-−–](?P<n>\d+|x)")
_FIGHT = re.compile(r"\bfights? (?:target|another target|up to one target)")
_BOUNCE = re.compile(
    r"\breturn (?:up to one )?target (?:[a-z-]+ )*?(?:creature|nonland permanent|permanent)[^.]*?\bto (?:its|their) owner'?s?'? hands?"
)
_COUNTER = re.compile(r"\bcounter target\b")
_DRAW = re.compile(r"\bdraws? (?:a|one|two|three|four|five|x|\d+) cards?\b")
_SELECTION = re.compile(r"\b(?:surveil|scry) \d|\blook at the top\b|\bmill (?:a|one|two|three|\d+) cards?\b")
_MANA_ABILITY = re.compile(r"\{o?t\}[^:\n]*:\s*add\b")
_LAND_SEARCH = re.compile(
    r"search your library for (?:a|up to \w+) (?:basic )?lands?[^.]*?\bonto the battlefield"
)
_LIFEGAIN = re.compile(r"\byou gain (\d+) life\b")
# Reactive protection instants ("Target permanent you control gains hexproof and
# indestructible until end of turn. You gain 2 life.") must not be classified as
# proactive lifegain/selection spells for Main-1 line search (2026-11-22 match
# b37a03c3 T2: LINES ranked Tamiyo's Safekeeping on a Forest above passing).
_PROTECTION_INSTANT = re.compile(
    r"\b(?:gains?|have)\b[^.\n]*\b(?:hexproof|indestructible|shroud|protection from)\b[^.\n]*\buntil end of turn\b"
)
_CYCLING = re.compile(r"\b(?:basic )?(?:land|plains|island|swamp|mountain|forest|wastes)?cycling\b")
_PUMP = re.compile(
    r"\btarget creature (?:you control )?gets? \+\d|\benchant creature\b|\+1/\+1 counters? on target"
)


_PERMANENT_TYPES = ("artifact", "enchantment", "creature", "planeswalker", "battle", "land")
_QUOTED = re.compile(r"\"[^\"]*\"|“[^”]*”")
# "When ~ enter": the card's own enters trigger under a plural name (The Notary Hobbits).
_ENTERS_TRIGGER = re.compile(r"(?:when|whenever)\b[^.:]*?\b(?:enters|(?<=~ )enter)\b")
# The subject of an enters trigger ("when <subject> enters"), and the "or another ..." that lets
# the card's own trigger fire again for other permanents.
_ENTERS_SUBJECT = re.compile(r"(?:when|whenever) (?P<subject>[^.:,]*?) (?:enters|(?<=~ )enter)\b")
_OR_ANOTHER = re.compile(r"\s+or (?:another|one or more other)\b.*$")
_CHAPTER_ONE = re.compile(r"i(?:\s*,\s*ii)?(?:\s*,\s*iii)?\s*[—–]")
_TRIGGER_WORDS = re.compile(r"(?:when|whenever|at|if|as long as)\b")
# Player damage and life loss (the line search's face variants; line evaluation "unmodelled finisher").
_FACE_ALT = re.compile(
    r"\bdeals? (?P<n>\d+) damage to (?:any (?:other )?target|target (?:player|opponent)"
    r"(?: or (?:planeswalker|battle))?|target creature or player)\b"
    r"|\btarget (?:player|opponent) loses (?P<m>\d+) life\b"
)
_FACE_EACH = re.compile(
    r"\bdeals? (?P<n>\d+) damage to each (?:opponent|player)\b|\beach opponent loses (?P<m>\d+) life\b"
)
_PLAYER_HARM = re.compile(
    r"\bdamage to (?:any (?:other )?target|target (?:player|opponent)|each (?:opponent|player)"
    r"|target creature or player|that player|its controller)\b|\b(?:player|opponent)s? loses? (?:\d+|x) life\b"
)
_LIFE_LOSS = re.compile(r"\byou lose (\d+) life\b")
_EXTRA_COST = re.compile(r"\bas an additional cost to cast this spell,(?P<what>[^.\n]*)")


def _activated(line: str) -> bool:
    """An activated ability's line ("{2}, {T}: ...", "Discard this card: ...", "[-3]: ...")."""
    head, colon, _rest = line.partition(":")
    return bool(colon) and "." not in head and len(head) < 90 and not _TRIGGER_WORDS.match(head.strip())


def own_subject(subject: str, name: str = "") -> bool:
    """A trigger's subject is the card itself: '~', 'this creature' (any 'this <type>'),
    Arena's 'CARDNAME', the first word of a legendary's name, each optionally followed by
    'or another ...' (that part fires for other permanents too)."""
    subject = _OR_ANOTHER.sub("", " ".join(str(subject).lower().split()))
    first = str(name or "").lower().split(",")[0].split()[:1]
    return (
        subject in ("~", "cardname")
        or bool(re.fullmatch(r"this [a-z]+", subject))
        or bool(first and len(first[0]) > 2 and subject == first[0])
    )


def own_enters_trigger(line: str, name: str = "") -> bool:
    """``line`` (lower-case rules text) starts with the card's own enters trigger
    ("When this creature enters, ..."), not one on another permanent entering
    ("Whenever another creature you control enters, ...")."""
    match = _ENTERS_SUBJECT.match(line)
    return match is not None and own_subject(match.group("subject"), name)


def _cast_text(card: dict) -> str:
    """The rules text that acts when the card is cast (lower case, name as '~').

    A real card (one with a type line) never acts through its activated
    abilities ("{3}{R}: Exile ...", "{1}{W}, Discard this card: ...") or the
    abilities it grants in quotes; a permanent acts only through its own
    enters triggers (with their modes; a trigger on another permanent
    entering, "Whenever another creature you control enters", does not act
    when it is cast) and a Saga's chapter I, and keeps its additional-cost
    line. Text without types (a mode, an ability's effect) is read whole.
    Arena's repeated formatting variants are collapsed.
    """
    text = _text(card)
    types = _types(card)
    if not types.strip():
        return text
    permanent = not re.search(r"\b(?:instant|sorcery)\b", types) and any(t in types for t in _PERMANENT_TYPES)
    kept: list[str] = []
    seen: set[str] = set()
    in_trigger = False
    for raw in _QUOTED.sub("", text).splitlines():
        line = " ".join(raw.split())
        if line in seen:
            continue  # Arena repeats each rules line in up to three formats
        seen.add(line)
        if line.startswith("•"):
            if in_trigger or not permanent:
                kept.append(line)
            continue
        in_trigger = False
        if not line or _activated(line):
            continue
        if permanent:
            if line.startswith("as an additional cost to cast this spell"):
                kept.append(line)  # a casting cost, not an ability
                continue
            if _ENTERS_TRIGGER.match(line):
                if not own_enters_trigger(line, str(card.get("name") or "")):
                    continue
            elif not _CHAPTER_ONE.match(line):
                continue
            in_trigger = True
        kept.append(line)
    return "\n".join(kept)


@dataclass(frozen=True)
class _Clause:
    """One way a card's cast text removes a creature: kind, amount and the target words."""

    kind: str  # destroy / damage / shrink / fight / bounce
    limit: int | None  # damage or -N toughness
    words: str  # the clause from the verb to the end of its sentence
    targeted: bool


def _clause_words(text: str, start: int) -> str:
    end = re.search(r"[.;\n]", text[start:])
    return text[start : start + end.start()] if end else text[start:]


def _ours_only(words: str) -> bool:
    """'target creature you control': our own creature, not removal."""
    return bool(
        re.search(
            r"\b(?:creature|permanent|planeswalker)s?(?: or (?:creature|planeswalker))? you control\b", words
        )
    )


def _immediate_blink(text: str, start: int) -> bool:
    """An exile clause immediately returns its target to the same side.

    Planar Incision is not a lasting answer to a nontoken threat. Its ETB,
    counters, attachment reset and token exception need contextual reasoning;
    the simple removal forecast cannot count those as a removed creature.
    Delayed returns and return under our control remain separate effects.
    """
    match = _BLINK_RETURN.match(text[start:])
    if match is None:
        return False
    effect = match.group()
    return not re.search(
        r"\bat (?:the )?(?:beginning|end)\b|\buntil\b|\bnext (?:turn|end step|upkeep)\b"
        r"|\bunder your control\b",
        effect,
    )


def _removal_clauses(card: dict) -> list[_Clause]:
    """Every clause of the card's cast text that removes an opposing creature."""
    text = _cast_text(card)
    found: list[_Clause] = []

    def add(kind: str, limit: int | None, start: int) -> None:
        words = _clause_words(text, start)
        if not _ours_only(words):
            found.append(_Clause(kind, limit, words, "target" in words))

    for match in _DESTROY.finditer(text):
        what = match.group("what")
        if (
            "noncreature" not in what
            and ("creature" in what or "permanent" in what)
            and not _immediate_blink(text, match.start())
        ):
            add("destroy", None, match.start())
    for match in _DAMAGE.finditer(text):
        amount = _int(match.group("n"))
        add("damage", 3 if amount is None else amount, match.start())
    for match in _SHRINK.finditer(text):
        amount = _int(match.group("n"))
        if amount:
            add("shrink", amount, match.start())
    for match in _FIGHT.finditer(text):
        add("fight", None, match.start())
    for match in _BOUNCE.finditer(text):
        add("bounce", None, match.start())
    return found


def removal_reach(card: dict) -> tuple[str, int | None] | None:
    """How a spell's text kills an opposing creature: (kind, toughness limit).

    ``("destroy", None)`` kills any creature; ``("damage", 3)`` kills
    toughness <= 3; ``("bounce", None)`` removes it for a turn. Returns None
    when the text has no recognisable creature removal (noncreature-only
    removal such as "destroy target noncreature permanent" is not creature
    removal, nor is "exile target creature you control"). Only the text that
    acts on casting counts (``_cast_text``): a permanent's activated or granted
    abilities are not removal. Target restrictions ("with toughness 4 or
    greater", hexproof, fight needing our creature) are ``_kills``' job.
    """
    clauses = _removal_clauses(card)
    for kind in ("destroy", "damage", "shrink", "fight", "bounce"):
        limits = [c.limit for c in clauses if c.kind == kind]
        if limits:
            # Modal burn: the strongest mode (Fulminous Forte: 1 to each, or 5 to one).
            return kind, (max(limit or 0 for limit in limits) if kind in ("damage", "shrink") else None)
    return None


def face_damage(card: dict) -> tuple[int, int]:
    """(damage to an opponent instead of a creature, damage to each opponent as well) from cast text.

    "deals 2 damage to any target" can go face (the first); "Exile target
    creature. ~ deals 1 damage to each opponent" always does (the second).
    "target player loses N life" counts as the first, "each opponent loses N
    life" as the second.
    """
    text = _cast_text(card)
    alt = max((_int(m.group("n") or m.group("m")) or 0 for m in _FACE_ALT.finditer(text)), default=0)
    each = _per_mode(
        text, lambda line: sum(_int(m.group("n") or m.group("m")) or 0 for m in _FACE_EACH.finditer(line))
    )
    return alt, each


def _per_mode(text: str, amount: Any) -> int:
    """``amount`` summed over the lines outside 'choose one' bullets, plus the largest bullet's."""
    lines = text.splitlines()
    base = sum(amount(line) for line in lines if not line.startswith("•"))
    return base + max((amount(line) for line in lines if line.startswith("•")), default=0)


def harms_players(card: dict) -> bool:
    """The card's text can damage a player or make one lose life (activated and triggered text included)."""
    return bool(_PLAYER_HARM.search(_text(card)))


def life_loss(card: dict) -> int:
    """Life we lose by casting it: "You lose N life." in its cast text (the costliest mode of a
    modal card), plus N life paid as an additional cost."""
    text = _cast_text(card)
    return _per_mode(text, lambda line: sum(int(m.group(1)) for m in _LIFE_LOSS.finditer(line))) + (
        extra_life_cost(card)
    )


def extra_life_cost(card: dict) -> int:
    """Life an additional cost asks for ("As an additional cost to cast this spell, pay 3 life")."""
    extra = _EXTRA_COST.search(_cast_text(card))
    paid = re.search(r"\bpay (\d+) life\b", extra.group("what")) if extra else None
    return int(paid.group(1)) if paid else 0


def extra_mana_cost(card: dict) -> int:
    """Generic mana an additional cost asks for ("As an additional cost ..., ... or pay {3}").

    A sacrifice / behold alternative is not modelled: the mana is counted.
    """
    extra = _EXTRA_COST.search(_cast_text(card))
    if not extra:
        return 0
    paid = re.search(r"\bpay \{o?(\d+)\}", extra.group("what"))
    return int(paid.group(1)) if paid else 0


_UNMODELLED_EXTRA_ACTION = re.compile(r"\b(?:sacrifice|discard|exile|return|tap|blight)\b")


def has_unmodelled_additional_cost(card: dict) -> bool:
    """True when ``card`` has a mandatory non-mana additional cast cost without a mana alternative."""
    for match in _EXTRA_COST.finditer(_cast_text(card)):
        what = match.group("what").strip()
        if not what or re.match(r"^you may\b", what):
            continue
        if re.search(r"\bor pay \{o?\d+\}", what):
            continue
        if _UNMODELLED_EXTRA_ACTION.search(what):
            return True
    return False


def card_role(card: dict) -> str:
    """Strategic role of a card for deployment and the role guard.

    One of: land, creature, planeswalker, removal, bounce, counter, lifegain,
    draw, selection, ramp, pump, other. Board bodies win over their ETB text
    (Archive Arbiter is a creature, not removal).
    """
    types = _types(card)
    if _is_land(card) and "creature" not in types:
        return "land"
    if "creature" in types:
        return "creature"
    if "planeswalker" in types:
        return "planeswalker"
    profile = rules_profile(card)
    if profile.get("unconditional_body"):
        return "creature"
    reach = removal_reach(card)
    if reach is not None:
        return "bounce" if reach[0] == "bounce" else "removal"
    text = _text(card)
    if _COUNTER.search(text):
        return "counter"
    if ("artifact" in types or "enchantment" in types) and _spendable_mana(text):
        return "ramp"
    if _LAND_SEARCH.search(text):
        return "ramp"
    if ("enchantment" in types or "artifact" in types) and (
        _PUMP.search(text) or re.search(r"\bequipped creature\b[^.\n]*(?:\+\d|has\b|gains?\b)", text)
    ):
        return "pump"
    if _DRAW.search(text):
        return "draw"
    if "instant" in types and _PROTECTION_INSTANT.search(text):
        return "pump" if _PUMP.search(text) else "other"
    if _SELECTION.search(text):
        return "selection"
    if _LIFEGAIN.search(text):
        return "lifegain"
    if _PUMP.search(text):
        return "pump"
    return "other"


def _source_card(state: dict, meta: dict) -> tuple[dict, str]:
    """The option's source card and its zone (hand/battlefield/graveyard/...)."""
    instance_id = meta.get("instanceId")
    if not instance_id:
        return {}, ""
    for zone in ("hand", "battlefield", "graveyard", "exile", "command", "stack"):
        for card in state.get(zone) or []:
            if isinstance(card, dict) and card.get("instance_id") == instance_id:
                return card, zone
    return {}, ""


def option_role(option: Any, state: dict) -> str:
    """Role of one ActionsAvailable option (land/creature/removal/draw/...)."""
    meta = getattr(option, "meta", None) or {}
    option_id = getattr(option, "option_id", "")
    action = str(meta.get("actionType") or "").removeprefix("ActionType_").lower()
    if option_id == "pass" or action == "pass":
        return "pass"
    if action in ("play", "playland"):
        return "land"
    source, zone = _source_card(state, meta)
    if action == "cast":
        return card_role(source) if source else "other"
    if action == "activate":
        # The label carries the ability's own rules text (built from the
        # ability database); the source's text is the fallback.
        label = str(getattr(option, "label", "") or "")
        detail = label.split("[", 1)[1] if "[" in label else ""
        ability = {"name": _name(source), "oracle_text": detail, "type_line": ""}
        lowered = detail.lower()
        if zone == "hand" and _CYCLING.search(lowered):
            return "cycling"
        role = card_role(ability) if detail else "other"
        if role in ("removal", "bounce", "creature", "draw", "selection", "lifegain"):
            return role
        if "cycling" in lowered:
            return "cycling"
        return "pump" if role == "pump" else "other"
    return "other"


# --- creatures in combat -----------------------------------------------------

_GLOBAL_UNBLOCKABLE = re.compile(
    r"creatures you control with power or toughness (\d+) or less can't be blocked"
)
_GLOBAL_ALL_UNBLOCKABLE = re.compile(r"(?:^|\n)\s*(?:other )?creatures you control can't be blocked\.")
_SELF_UNBLOCKABLE = re.compile(r"(?:^|\n)\s*(?:~|this creature|this card)? ?can't be blocked\.\s*(?:$|\n)")
_GLOBAL_HASTE = re.compile(r"(?:^|\n)\s*(?:other )?creatures you control have haste\b")
_CANT_ATTACK = re.compile(r"(?:^|\n)\s*(?:~|this creature)? ?can't attack\b")


def _side_rules(battlefield: list[dict], seat: int | None) -> dict:
    """Static grants from a side's permanents that the snapshot doesn't bake in."""
    rules = {"unblockable_max": None, "all_unblockable": False, "haste": False}
    for card in battlefield:
        if not isinstance(card, dict) or _controller(card) != seat:
            continue
        text = _text(card)
        match = _GLOBAL_UNBLOCKABLE.search(text)
        if match:
            limit = int(match.group(1))
            rules["unblockable_max"] = max(rules["unblockable_max"] or 0, limit)
        if _GLOBAL_ALL_UNBLOCKABLE.search(text):
            rules["all_unblockable"] = True
        if _GLOBAL_HASTE.search(text):
            rules["haste"] = True
    return rules


def _body(
    card: dict, turn: int, rules: dict, *, attached: dict[int, list[dict]] | None = None
) -> dict | None:
    """A solver-ready creature, or None when its power/toughness is unknown."""
    power, toughness = _int(card.get("power")), _int(card.get("toughness"))
    if power is None or toughness is None:
        return None
    if printed_abilities_suppressed(card):
        # Solver projections also parse rules text for triggers and evasion.
        # Keep fresh native grants, but never re-introduce the printed abilities.
        card = {**card, "oracle_text": ""}
    text = _text(card)
    haste = rules.get("haste") or has_combat_keyword(card, "haste")
    entered = _int(card.get("turn_entered_battlefield"))
    sick = entered is not None and entered >= 0 and entered >= turn and not haste
    can_attack = not has_combat_keyword(card, "defender") and not _CANT_ATTACK.search(text)
    can_block = not _CANT_BLOCK.search(text)
    card_attached = (attached or {}).get(_int(card.get("instance_id")) or -1, [])
    from arenamcp.combat_keywords import attachment_combat_limits

    attack_banned, block_banned = attachment_combat_limits(card_attached)
    can_attack = can_attack and not attack_banned
    can_block = can_block and not block_banned
    # cant_be_blocked: combat_keywords.annotate_cant_be_blocked (own text named
    # by card name, attached Auras/Equipment) when the snapshot was marked.
    unblockable = (
        bool(_SELF_UNBLOCKABLE.search(text))
        or rules.get("all_unblockable")
        or bool(card.get("cant_be_blocked"))
    )
    limit = rules.get("unblockable_max")
    if limit is not None and (power <= limit or toughness <= limit):
        unblockable = True
    body_keywords = list(card.get("keywords") or [])
    if card_attached:
        from arenamcp.combat_keywords import attached_granted_keywords

        existing_kw = {str(k).lower() for k in body_keywords}
        for att_kw in attached_granted_keywords(card_attached):
            if att_kw not in existing_kw:
                body_keywords.append(att_kw)
                existing_kw.add(att_kw)
        if "haste" in existing_kw:
            sick = False
        if "defender" in existing_kw:
            can_attack = False
    if is_creature_modified(card, attached=card_attached):
        for mod_kw in modified_conditional_keywords(card.get("oracle_text") or ""):
            if mod_kw not in body_keywords:
                body_keywords.append(mod_kw)
    return {
        "instance_id": _int(card.get("instance_id")) or id(card),
        "name": _name(card),
        "power": max(0, power),
        "toughness": max(0, toughness),
        "oracle_text": card.get("oracle_text") or "",
        "keywords": body_keywords,
        "removed_abilities": list(card.get("removed_abilities") or ()),
        # Odin's chapter grant is active state, not just printed Saga text (#247).
        "counters": dict(card.get("counters") or {}),
        "ability_grp_ids": list(card.get("ability_grp_ids") or ()),
        "granted_abilities": list(card.get("granted_abilities") or ()),
        "type_line": card.get("type_line") or "",
        "card_types": (
            [str(card.get("card_types"))]
            if isinstance(card.get("card_types"), str)
            else list(card.get("card_types") or ())
        ),
        "is_token": (
            bool(card.get("is_token"))
            or "token" in str(card.get("object_kind") or "").lower()
            or "token" in _types(card)
        ),
        "_tapped": bool(card.get("is_tapped")),
        "_attacking": bool(card.get("is_attacking")),
        "_sick": sick,
        "_grants_blocker_power": grants_minimum_blocker_power(card),
        "minimum_blocker_power": card.get("minimum_blocker_power"),
        "_can_attack": can_attack,
        "_can_block": can_block,
        "_unblockable": bool(unblockable),
        "_ward": _ward_mana(ward_of(card, card_attached), body_keywords),
        "_card": card,
    }


def engine_role(body: dict) -> float:
    """What a creature is worth beyond its body each turn of its controller's: the damage its
    drain triggers deal the other side (``_drain``), counted twice (no block stops it: like an
    unblockable attacker's power with its evasion), plus the +1/+1 counters it grows
    (``_growth``) and the tokens its engine makes (``_token_value``: Squirrel Girl's X Squirrels
    an activation, as many as their mana pays for), from ``board_model.annotate_engines`` (either
    side's); 0 for a body without them (a bare snapshot). Ledger #132 / #143 / #172 (2026-10-19,
    matches 16ed84d0, 970d9b41 and 2b77f14d)."""
    return float(
        2 * (body.get("_drain") or 0)
        + (body.get("_growth") or 0)
        + (body.get("_combat_source_growth") or 0)
        + (body.get("_token_value") or 0)
    )


def _keeps_engine(body: dict, removal: dict, ours: list[dict] | tuple) -> bool:
    """A death-return creature keeps its engine as an enchantment (#270/#307).

    Killing it removes the body, not the drain/draw the returned enchantment still
    provides. Visible exile or death-trigger suppression withholds that credit, so
    the engine is counted as removed again.
    """
    raw = body.get("_card") or body
    if raw.get("_return_credit_blocked") or body.get("_return_credit_blocked"):
        return False
    return returned_enchantment(body) is not None and not _kills(removal, body, ours=ours, without_death=True)


def _flying(body: dict) -> bool:
    return has_combat_keyword(body, "flying")


def _reach_or_flying(body: dict) -> bool:
    return has_combat_keyword(body, "flying") or has_combat_keyword(body, "reach")


def _lifelink(body: dict) -> bool:
    return has_combat_keyword(body, "lifelink")


def _first_striker(body: dict) -> bool:
    return has_combat_keyword(body, "first strike") or has_combat_keyword(body, "double strike")


def _combat(attackers: list[dict], blockers: list[dict], life: int) -> tuple[int, set[int], set[int]]:
    """One combat with the defender's best blocks: (damage, dead attackers, dead blockers)."""
    return _combat_life(attackers, blockers, life)[:3]


def _combat_life(
    attackers: list[dict],
    blockers: list[dict],
    life: int,
    *,
    detail: bool = False,
    defender=None,
    defending_player: bool = True,
    with_loss: bool = False,
) -> tuple:
    """``_combat`` plus lifelink: (damage, dead attackers, dead blockers, attacker gain, defender gain).

    ``detail``: a sixth item, each attacker's damage through ({instance id: damage}), and a
    seventh, the ids of the blockers that blocked: an attack split between the player and a
    planeswalker reads them (``line_search_moves``).

    The attacking side gains what its lifelink attackers deal (to blockers and
    through, ``combat_solver._resolve_attacker``); the defending side gains a
    lifelink blocker's power, unless a first-striking attacker killed it
    before it dealt damage (twice for a double-striking blocker whose attacker
    survived). Both happen with the combat damage: the net life change is
    what decides lethal. Before this (match 41753907, 2026-10-19 T7) every
    line was blind to a 4/4 flying lifelink Dawnwing Marshal that gained the
    opponent 29 life over the game.

    Ledger #199(a): the lifelink gains and the death-trigger life swings
    (``_death_life``, signed: a "when this dies, each opponent loses 2 life"
    is a loss) are returned separately. Indexes 3/4 stay the NET life change
    (lifelink + death swings) every life-total computation reads; indexes 5/6
    are the lifelink gains alone, what "life gained this turn" counts
    (``line_search_moves``' token scalers, ledger #195) — a death-trigger
    drain is not life gained.
    """
    from arenamcp.combat_loss import CombatDetail, LossState

    defender = defender or LossState()
    if not attackers:
        empty = (0, set(), set(), 0, 0, 0, 0, {}, set()) if detail else (0, set(), set(), 0, 0, 0, 0)
        return CombatDetail(
            empty + (defender, defender.lost) if with_loss else empty, defender, defender.lost
        )
    blockers = [b for b in blockers if b["_can_block"]]
    groups: dict[int, list[dict]] = {}
    # Bodies are unchanged through block selection and winner resolution. Keep
    # content keys for this call only; later projected combats may mutate them.
    fight_keys: dict[int, tuple | None] = {}
    if blockers:
        allowed = None
        if any(a["_unblockable"] for a in attackers):
            blockable = {a["instance_id"] for a in attackers if not a["_unblockable"]}
            allowed = {b["instance_id"]: set(blockable) for b in blockers}
        plan = _search_blocks(
            attackers,
            blockers,
            max(1, life),
            blocker_allowed_attackers=allowed,
            max_options=_MAX_BLOCK_OPTIONS,
            defender=defender,
            defending_player=defending_player,
            _fight_keys=fight_keys,
            _only_assignments=True,
        )
        by_id = {b["instance_id"]: b for b in blockers}
        for blocker_id, attacker_id in (plan.assignments if plan else {}).items():
            if blocker_id in by_id:
                groups.setdefault(attacker_id, []).append(by_id[blocker_id])
    damage, dead_attackers, dead_blockers = 0, set(), set()
    attacker_gain = defender_gain = 0
    attacker_lifelink = defender_lifelink = 0
    through: dict[int, int] = {}
    remaining, terminal = defender, False
    counter_deltas = {}
    damage_deltas = {}
    first_damage = first_gain = 0
    for attacker in attackers:
        group = groups.get(attacker["instance_id"], [])
        outcome = _resolve_attacker(attacker, group, defending_player=defending_player, keys=fight_keys)
        for identity, amount in outcome.counter_deltas.items():
            counter_deltas[identity] = counter_deltas.get(identity, 0) + amount
        for identity, amount in outcome.damage_deltas.items():
            damage_deltas[identity] = damage_deltas.get(identity, 0) + amount
        first_damage += outcome.first_strike_damage
        first_gain += outcome.first_strike_blocker_gain
        remaining = remaining.hit(outcome.poison_given, outcome.cards_milled)
        terminal |= outcome.player_loses or (defending_player and remaining.lost)
        damage += outcome.damage_through
        through[attacker["instance_id"]] = outcome.combat_damage
        attacker_gain += outcome.life_gained
        attacker_lifelink += outcome.life_gained
        if outcome.attacker_died or outcome.blockers_died:
            blocking_death, attacking_death = _death_life(attacker, outcome)
            defender_gain += blocking_death
            attacker_gain += attacking_death
        if group and outcome.attacker_died:
            dead_attackers.add(attacker["instance_id"])
        dead_blockers.update(dead["instance_id"] for dead in outcome.blockers_died)
        defender_lifelink += outcome.blocker_life_gained
        defender_gain += outcome.blocker_life_gained
    if defending_player and first_damage - first_gain >= life:
        defender_gain -= defender_lifelink - first_gain
        defender_lifelink = first_gain
    if detail:
        used = {b["instance_id"] for group in groups.values() for b in group}
        result = (
            damage,
            dead_attackers,
            dead_blockers,
            attacker_gain,
            defender_gain,
            attacker_lifelink,
            defender_lifelink,
            through,
            used,
        )
        return CombatDetail(
            result + (remaining, terminal) if with_loss else result,
            remaining,
            terminal,
            counter_deltas,
            damage_deltas,
        )
    return CombatDetail(
        (
            damage,
            dead_attackers,
            dead_blockers,
            attacker_gain,
            defender_gain,
            attacker_lifelink,
            defender_lifelink,
        ),
        remaining,
        terminal,
        counter_deltas,
        damage_deltas,
    )


def _attack_round(attackers: list[dict], blockers: list[dict], life: int) -> tuple[int, set[int], set[int]]:
    """``_attack_round_life`` without the lifelink gains."""
    return _attack_round_life(attackers, blockers, life)[:3]


def _attack_round_life(
    attackers: list[dict],
    blockers: list[dict],
    life: int,
    *,
    declared: bool = False,
    side=None,
    side_creatures: list[dict] | None = None,
) -> tuple[int, set[int], set[int], int, int, int, int]:
    """Resolve the attack, including triggered pumps, grants, created tokens, damage, and extra combats."""
    once = _attack_once
    if side is not None:
        sent = {b["instance_id"] for b in attackers}
        held = [b for b in side if b.get("_grants_blocker_power") and b["instance_id"] not in sent]

        def once(current, defending, left):
            return _attack_once(projected_blocker_power(current, held), defending, left)

    if annotated(attackers):
        return attack_round(
            attackers,
            blockers,
            life,
            once,
            declared=declared,
            side=side_creatures if side_creatures is not None else side,
        )
    return once(attackers, blockers, life)


def _attack_once(
    attackers: list[dict], blockers: list[dict], life: int
) -> tuple[int, set[int], set[int], int, int, int, int]:
    """The attacker's better of 'everyone attacks' and 'hold back what just dies'.

    Attacking with everything and letting the defender's best blocks answer it
    is the worst case for the defender's life; withholding attackers that only
    die keeps the attacker's board for the next turn. The attacker picks the
    line with more damage (ties keep the creatures home). A held-back attack
    that gets nothing through and kills no blocker is no attack at all: nobody
    is sent to die for nothing (2026-10-08: the survivors of a full attack were
    re-blocked and killed one by one, "losing" creatures that never attacked).
    Damage is counted net of what lifelink blockers heal the defender.
    """
    full = _combat_life(attackers, blockers, life)
    if not full[1]:
        return full
    survivors = [a for a in attackers if a["instance_id"] not in full[1]]
    held = _combat_life(survivors, blockers, life) if survivors else (0, set(), set(), 0, 0, 0, 0)
    if held[0] <= 0 and not held[2]:
        held = (0, set(), set(), 0, 0, 0, 0)
    return full if full[0] - full[4] > held[0] - held[4] else held


def _racers(
    attackers: list[dict],
    defenders: list[dict],
    life: int,
    first_attackers,
    first_blockers,
    clock: int | None,
) -> frozenset[int]:
    """Ids of the creatures a side's clock attacks with (``_attack_plan`` of its first attack),
    without vigilance; none when it has no clock."""
    if clock is None or not attackers:
        return frozenset()
    able = (
        list(first_attackers) if first_attackers is not None else [a for a in attackers if a["_can_attack"]]
    )
    blockers = (
        list(first_blockers) if first_attackers is not None and first_blockers is not None else defenders
    )
    return frozenset(
        a["instance_id"]
        for a in _attack_plan(able, list(blockers), life)
        if not has_combat_keyword(a, "vigilance")
    )


def _attack_plan(attackers: list[dict], blockers: list[dict], life: int) -> list[dict]:
    """The attackers ``_attack_round_life`` sends: everyone, or the survivors of everyone's
    attack, or nobody when that held-back attack would do nothing."""
    full = _combat_life(attackers, blockers, life)
    if not full[1]:
        return list(attackers)
    survivors = [a for a in attackers if a["instance_id"] not in full[1]]
    held = _combat_life(survivors, blockers, life) if survivors else (0, set(), set(), 0, 0)
    if held[0] <= 0 and not held[2]:
        held, survivors = (0, set(), set(), 0, 0), []
    return list(attackers) if full[0] - full[4] > held[0] - held[4] else survivors


# Permanents whose effects the board-only clocks don't play (ledger #98): an attack trigger
# ("Whenever enchanted creature attacks, put a +1/+1 counter on it ...", Ordeal of Nylea; "Whenever
# you attack ...") and an Aura's other triggers.
_ATTACK_TRIGGER = re.compile(r"\bwhenever\b[^.,:]*?\battacks?\b|\bwhenever you attack\b")
_ATTACK_KEYWORD = re.compile(
    r"\b(?:mobilize\s+(?:\d+|x)|myriad|exalted|annihilator\s+\d+|melee|enlist|boast|battalion|"
    r"battle cry|flanking|rampage\s+\d+|bushido\s+\d+|provoke|training|mentor|dethrone|"
    r"afflict\s+\d+|firebending\s+\d+)\b"
)
_TRIGGER = re.compile(r"\b(?:whenever|at the beginning of)\b")


def clock_unmodelled(battlefield: list[dict], modelled_seat: int | None = None) -> list[str]:
    """'Ordeal of Nylea (attack trigger)' for each permanent on the battlefield with an attack
    trigger, unmodelled attack keyword, or an Aura with a triggered ability: what the clocks
    leave out. An attack trigger the projections play for their side (``modelled_seat``: a team
    grant, extra combat, created attacking tokens, or attack damage/drain via
    ``attack_potential``) is not left out."""
    found: dict[str, str] = {}
    for card in battlefield:
        if not isinstance(card, dict) or _is_land(card):
            continue
        text = _QUOTED.sub("", _text(card))
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        kws = [str(kw).lower().strip() for kw in (card.get("keywords") or ()) if str(kw).strip()]
        attack_items = [
            item for item in (*lines, *kws) if _ATTACK_TRIGGER.search(item) or _ATTACK_KEYWORD.search(item)
        ]
        if any(
            not (
                modelled_seat is not None
                and _controller(card) == modelled_seat
                and modelled_attack_trigger(card, item)
            )
            for item in attack_items
        ):
            found.setdefault(_name(card), "attack trigger")
        elif "aura" in _types(card) and _TRIGGER.search(text):
            found.setdefault(_name(card), "aura trigger")
    return [f"{name} ({why})" for name, why in found.items()]


def opponent_attack_unmodelled(battlefield: list[dict], opponent: int | None) -> list[str]:
    """Unmodelled attack triggers/keywords controlled by ``opponent``."""
    if opponent is None:
        return []
    opp_cards = [c for c in battlefield if isinstance(c, dict) and _controller(c) == opponent]
    return [
        entry
        for entry in clock_unmodelled(opp_cards, modelled_seat=opponent)
        if entry.endswith("(attack trigger)")
    ]


def lifelink_drain(attackers: list[dict], blockers: list[dict], life: int) -> int:
    """Life the attacking side gains from its lifelink attackers in one ``_attack_round``.

    The other side's clock adds it back between its own attacks
    (``_simulate_attacks``' ``drain``). 0 without a lifelink attacker.
    """
    able = [a for a in attackers if a["_can_attack"]]
    if not any(_lifelink(a) for a in able):
        return 0
    # Index 5 is the lifelink gains alone (#199(a)): the net gain at index 3 mixes in the
    # death-trigger swings, which are not lifelink.
    return _attack_round_life(able, blockers, life)[5]


@dataclass(frozen=True)
class ClockEngines:
    """The attacking side's engines for ``_simulate_attacks`` (its bodies' ``_growth``, ``_per_gain``
    and ``_drain``, ``board_model.annotate_engines``): ``static_drain`` is what its noncreature
    engines deal the defender a turn; ``grow_first`` / ``drain_first``: its first attack comes
    after its growth / its drains of that turn (False when that turn is already under way)."""

    static_drain: int = 0
    static_drain_after_upkeep: int = 0
    grow_first: bool = True
    combat_grow_first: bool = True
    drain_first: bool = True
    after_upkeep: bool = False
    combat_noncreature: bool = False
    outlet: int = 0  # its sacrifice outlets' damage a creature: its board's reach on any turn


_MAX_TOKEN_BODIES = 8  # their tokens a projection adds to the board, at most (combat cost)
_TOKEN_BODY_IDS = 650_000_000


def _walker_token_sources(battlefield: list[dict], seat: int | None) -> list[dict]:
    """Bodies for ``seat``'s planeswalkers whose loyalty abilities make creature tokens (#229):
    non-attacking token sources for ``_simulate_attacks`` — ``_tokens``, ``_token_pt`` and
    ``_token_every`` (a minus ability paces at one casting per recharge by its plus ability:
    Garruk, Curse Breaker's −3 Beast every second turn of his, not every turn).

    The walkers themselves never attack (no ``_can_attack``) and never die in the
    simulation; only their tokens join the board.
    """
    try:
        from arenamcp.combat_strategy import loyalty as walker_loyalty
        from arenamcp.line_search_moves import walker_growth
    except Exception:  # a reading aid: the clocks never fail on it
        return []
    out: list[dict] = []
    for card in battlefield or []:
        if not isinstance(card, dict) or card.get("controller_seat_id") != seat:
            continue
        if "planeswalker" not in _types(card):
            continue
        plus, abilities = walker_growth(card)
        if not abilities:
            continue
        loyal = walker_loyalty(card)
        best = max(
            (a for a in abilities if loyal is None or loyal + a[0] >= 0),
            key=lambda a: a[1] * (2 * a[2] + a[3]),
            default=None,
        )
        if best is None:
            continue
        delta, n, p, t = best
        every = 1 if delta >= 0 else max(1, math.ceil(-delta / plus)) if plus > 0 else -delta
        origin = _int(card.get("instance_id")) or 0
        out.append(
            {
                "instance_id": origin,
                "name": _name(card),
                "power": p,
                "toughness": t,
                "_tokens": n,
                "_token_pt": (p, t),
                "_token_every": every,
            }
        )
    return out


def made_tokens(source: dict, count: int, generation: int, rules: dict | None = None) -> list[dict]:
    """``count`` creature token bodies ``source``'s token engine makes (``_token_pt``), with ids
    fixed by the source and ``generation`` (a projection's turn), so repeated projections share
    the bodies' identities (ledger #172)."""
    power, toughness = source.get("_token_pt") or (1, 1)
    card = source.get("_card") or source
    origin = _int(card.get("instance_id")) or 0
    out = []
    for index in range(max(0, count)):
        token = {
            "instance_id": _TOKEN_BODY_IDS + (origin % 100_000) * 100 + (generation % 10) * 10 + index,
            "name": f"{_name(card)} token", "power": power, "toughness": toughness, "oracle_text": "",
            "type_line": "Token Creature", "card_types": ["CardType_Creature"], "object_kind": "TOKEN",
            "controller_seat_id": _controller(card), "owner_seat_id": _controller(card),
        }  # fmt: skip
        body = _body(token, 0, rules or {})
        if body is not None:
            out.append(body)
    return out


def _grown(able: list[dict], turns: int, events: int, combat_turns: int | None = None) -> list[dict]:
    """``able`` with ``turns`` turns of growth (``_growth``), ``combat_turns`` beginning-of-combat
    counters (``_combat_growth``) and ``events`` life-gain events' counters (``_per_gain``) each:
    copies, the same ids."""
    if combat_turns is None:
        combat_turns = turns
    out = []
    for body in able:
        n = (
            (body.get("_growth") or 0) * turns
            + (body.get("_combat_growth") or 0) * combat_turns
            + (body.get("_per_gain") or 0) * events
        )
        out.append(
            {**body, "power": body["power"] + n, "toughness": body["toughness"] + n} if n > 0 else body
        )
    return out


def _simulate_attacks(
    attackers: list[dict],
    defenders: list[dict],
    life: int,
    *,
    first_attackers: list[dict] | None,
    first_blockers: list[dict] | None,
    horizon: int = _HORIZON,
    drain: int = 0,
    racing: frozenset = frozenset(),
    engines: ClockEngines | None = None,
    first_declared: bool = False,
) -> tuple[int | None, list[int]]:
    """Attacks needed to kill the defender (None when the board stalls) and life after each
    of the first ``horizon`` attacks.

    ``first_declared``: the immediate attack is the one under way (its attack-trigger grants
    are in the snapshot; ``_attack_round_life``).

    ``racing``: the defender's creatures that attack on its own turns (``_attack_plan``,
    no vigilance): from the second attack on they are tapped and don't block.

    Board-only: no new creatures on either side. ``first_attackers`` /
    ``first_blockers`` restrict the immediate attack to creatures that can act
    now (untapped, not summoning sick); later attacks use everything alive.
    Attacks are simulated one by one for ``horizon`` attacks; from then on, as
    soon as an attack changes neither board (nobody died) its damage repeats
    and the rest is arithmetic (a lone 1/2 flyer is a 20-turn clock, not "no
    clock"). While creatures keep dying past the horizon — chump blocks, trades
    — the simulation goes on (at most ``_MAX_CLOCK`` attacks): a chump at the
    horizon is one attack of nothing, not "no clock".

    Lifelink: a lifelink blocker heals the defender in the same combat, and
    ``drain`` (``lifelink_drain`` of the defender's own attack) heals it
    between two of these attacks, never before the first. An attack that only
    keeps pace with what the defender heals is no progress: a 2-power clock
    against a 4/4 lifelinker that drains 4 a turn is "no clock", not ten turns.

    ``engines`` (ledger #128, #133, #143): the attacking side's creatures grow
    before each of its attacks (``_growth`` a turn; ``_per_gain`` per lifelink
    gain of an earlier attack) and its drain engines deal the defender their
    damage each of its turns, combat or not. A growing board is simulated to
    the end (no stall, no extrapolation: its damage keeps rising).
    """
    alive_att = list(attackers)
    power_grant = any(
        a.get("_grants_blocker_power") or a.get("minimum_blocker_power") is not None for a in alive_att
    )
    alive_def = list(defenders)
    lives: list[int] = []
    events = 0  # life-gain events of the attacking side's lifelink damage so far
    made = 0  # token bodies its token engines added so far
    combat_turns = 0  # beginning-of-combat counter steps resolved while a source lives
    for index in range(_MAX_CLOCK):
        if index == 0 and first_attackers is not None:
            able = [a for a in first_attackers if a.get("_can_attack")]
            blockers = list(first_blockers if first_blockers is not None else alive_def)
        else:
            able = [a for a in alive_att if a.get("_can_attack")]
            blockers = [d for d in alive_def if d["instance_id"] not in racing] if index else list(alive_def)
        engine = growing = 0
        if engines is not None:
            combat_alive = engines.combat_noncreature or any(
                a.get("_combat_source_growth") for a in alive_att
            )
            if combat_alive and (index > 0 or engines.combat_grow_first):
                combat_turns += 1
            able = _grown(
                able,
                index + (1 if engines.grow_first else 0),
                events,
                combat_turns,
            )
            if index:
                engine = engines.static_drain + sum(a.get("_drain") or 0 for a in alive_att)
            elif engines.drain_first:
                if engines.after_upkeep:
                    engine = engines.static_drain_after_upkeep + sum(
                        a.get("_drain_after_upkeep", a.get("_drain") or 0) for a in alive_att
                    )
                else:
                    engine = engines.static_drain + sum(a.get("_drain") or 0 for a in alive_att)
            growing = any(
                a.get("_growth")
                or (combat_alive and a.get("_combat_growth"))
                or (events and a.get("_per_gain"))
                for a in alive_att
            )
        # Their token engines' tokens of this turn, made in their main phase before the attack (#172;
        # not for the turn already under way: its mana is spent or not read). A source with
        # ``_token_every`` (a planeswalker's minus loyalty ability, #229) makes them only once per
        # recharge by its plus ability.
        new_tokens: list[dict] = []
        if engines is not None and made < _MAX_TOKEN_BODIES and (index or engines.grow_first):
            for source in [a for a in alive_att if a.get("_tokens")]:
                if index % max(1, int(source.get("_token_every") or 1)):
                    continue
                new_tokens += made_tokens(
                    source, min(source["_tokens"], _MAX_TOKEN_BODIES - made - len(new_tokens)), index
                )
        damage, dead_att, dead_def, gain, healed, _ll_gain, _ll_heal = _attack_round_life(
            able,
            blockers,
            life,
            declared=first_declared and index == 0 and first_attackers is not None,
            side=alive_att if power_grant else None,
            side_creatures=alive_att,
        )
        life -= damage - healed + engine
        if index < horizon:
            lives.append(life)
        if engines is not None and engines.outlet and life > 0:
            # Their sacrifice outlet (Goblin Bombardment): every creature of theirs this turn, those
            # that died in this combat and the tokens it made included, is that much reach (gb62).
            reach = engines.outlet * (len(alive_att) + len(new_tokens))
            if life - reach <= 0:
                life -= reach
                if index < horizon:
                    lives[-1] = life
        alive_att = [a for a in alive_att if a["instance_id"] not in dead_att]
        alive_def = [d for d in alive_def if d["instance_id"] not in dead_def]
        if life <= 0:
            return index + 1, lives
        if engines is not None and gain > 0 and any(a.get("_per_gain") for a in alive_att):
            events += 1
            growing = True
        if new_tokens:  # (made before this attack: they attack from the next one on)
            alive_att += new_tokens
            made += len(new_tokens)
            growing = True
        net = damage - healed - drain + engine
        settled = not dead_att and not dead_def
        if net <= 0 and settled and index > 0 and not growing:
            return None, lives  # a stalled board repeats; no progress
        if net > 0 and settled and index + 1 >= horizon and not growing:
            return min(_MAX_CLOCK, index + 1 + math.ceil(life / net)), lives
        life += drain
    return None, lives


# --- mana and deployment -----------------------------------------------------


_RESTRICTED_MANA = re.compile(r"\bspend this mana only\b|\bcan't be spent to cast\b")


def _spendable_mana(text: str) -> bool:
    """A mana ability whose mana casts spells from hand (not "Spend this mana only to ...")."""
    return any(_MANA_ABILITY.search(line) and not _RESTRICTED_MANA.search(line) for line in text.splitlines())


def _mana_source(card: dict, turn: int, permanents=()) -> SimpleNamespace | None:
    """A permanent that taps for mana, with its colours (C for colourless).

    A nonland source whose mana can't cast spells from hand (Heartwood
    Crafter, Gideon's Memorial) is not one.
    """
    text = _text(card)
    is_land = _is_land(card) and not _is_creature(card)
    if not is_land and not _spendable_mana(text):
        return None
    if _is_creature(card):
        entered = _int(card.get("turn_entered_battlefield"))
        if entered is not None and entered >= turn and not has_combat_keyword(card, "haste"):
            return None  # summoning-sick mana creature
    if is_land:
        from arenamcp.land_mana import mana_source

        return mana_source(card, permanents)
    colors = set(_land_colors(card)) or {"C"}
    return SimpleNamespace(produces=frozenset(colors), name=_name(card))


def _enters_tapped(card: dict, permanents=None) -> bool:
    from arenamcp.land_mana import enters_tapped

    return enters_tapped(card, permanents)


@dataclass
class _Spell:
    card: dict
    name: str
    role: str
    mana_value: int  # mana to cast it: printed mana value plus any generic additional cost
    pips: tuple
    has_x: bool
    value: float = 0.0
    uncastable: bool = False  # e.g. Threshold "can't cast this spell unless ..." not met
    # "command": our commander, cast from the command zone (``mana_value`` includes the tax).
    zone: str = "hand"
    # Current restriction only: search re-evaluates it after a source leaves.
    zone_blocked: tuple[str, ...] = ()


@dataclass
class TurnProjection:
    """One of our upcoming turns in the lookahead."""

    label: str  # "T", "T+1", "T+2"
    turn: int  # absolute turn number
    mana: int  # mana sources available that turn
    colors: str  # producible colours, e.g. "GU"
    land: str  # land played that turn ("" when none)
    casts: list[str]  # the knapsack's deployment
    castable: list[str]  # every hand spell castable alone that turn
    life_after: int | None = None  # our life after the opponent's following attack
    opponent_creatures_after: int | None = None
    # Producible colours per mana source that turn, before any rock the
    # board-math schedule casts (plan validation adds the plan's own rocks).
    source_colors: list[str] = field(default_factory=list)
    # From the line search's best line (empty/None on the greedy projection):
    attack: list[str] = field(default_factory=list)  # our attackers that turn
    opp_life_after: int | None = None  # their life after our attack
    modes: dict[str, str] = field(default_factory=dict)  # card -> chosen mode
    held: str = ""  # instants used on their following turn
    posture: str = ""  # T only: lethal / attack / hold / either
    cycles: list[str] = field(default_factory=list)  # landcycled cards
    # Casts that change nothing about this turn's attack: after combat (line search only).
    post_combat: list[str] = field(default_factory=list)


@dataclass
class Threat:
    name: str
    instance_id: int | None
    score: float
    why: str


@dataclass(frozen=True)
class OracleStackThreat:
    """Public-information threat assessment for Thassa's Oracle / Tainted Pact on the stack.

    Distinguishes pending Pact-over-Oracle combo risk, publicly known low/zero
    library for an Oracle ETB trigger, and incomplete evidence. Never asserts
    irreversible loss and never enables concession.
    """

    status: str  # "pending_pact_over_oracle" | "known_low_library" | "incomplete_evidence"
    controller_seat_id: int | None
    oracle_instance_id: int | None = None
    pact_instance_id: int | None = None
    oracle_is_trigger: bool = False
    pact_above_oracle: bool = False
    opponent_library_count: int | None = None
    opponent_blue_devotion: int | None = None
    missing_evidence: tuple[str, ...] = ()
    summary: str = ""

    @property
    def is_active(self) -> bool:
        return self.status in ("pending_pact_over_oracle", "known_low_library")

    def flag(self) -> str:
        if self.status == "known_low_library":
            return f"STACK ALTERNATE WIN RISK: {self.summary}"
        if self.status == "pending_pact_over_oracle":
            return f"STACK COMBO RISK: {self.summary}"
        return ""

    def fact(self) -> str:
        if not self.is_active:
            return ""
        return self.summary

    def as_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "is_active": self.is_active,
            "controller_seat_id": self.controller_seat_id,
            "oracle_instance_id": self.oracle_instance_id,
            "pact_instance_id": self.pact_instance_id,
            "oracle_is_trigger": self.oracle_is_trigger,
            "pact_above_oracle": self.pact_above_oracle,
            "opponent_library_count": self.opponent_library_count,
            "opponent_blue_devotion": self.opponent_blue_devotion,
            "missing_evidence": list(self.missing_evidence),
            "summary": self.summary,
        }


_ORACLE_ETB_WIN_RE = re.compile(
    r"\bdevotion to blue\b.*"
    r"\bif x is greater than or equal to the number of cards in your library,\s*you win the game\b",
    re.IGNORECASE | re.DOTALL,
)
_TAINTED_PACT_TEXT_RE = re.compile(
    r"\bexile the top card of your library\b.*"
    r"\bsame name as another card exiled this way\b.*"
    r"\brepeat this process\b",
    re.IGNORECASE | re.DOTALL,
)
_STACK_SPELL_KINDS = frozenset(
    {
        "SPELL",
        "CARD",
        "SPLIT_CARD",
        "SPLIT_LEFT",
        "SPLIT_RIGHT",
        "ADVENTURE",
        "MDFC_BACK",
        "DISTURB_BACK",
        "PROTOTYPE_FACET",
        "ROOM_LEFT",
        "ROOM_RIGHT",
        "OMEN",
    }
)
_STACK_ABILITY_KINDS = frozenset({"ABILITY", "TRIGGER_HOLDER", "TRIGGERHOLDER"})
_NON_PERMANENT_DEVOTION_KINDS = frozenset(
    {"ABILITY", "EMBLEM", "BOON", "TRIGGER_HOLDER", "TRIGGERHOLDER", "REVEALED_CARD"}
)


def _norm_card_name(value: Any) -> str:
    return " ".join(str(value or "").replace("\u2019", "'").replace("\u2018", "'").lower().split())


def _stack_controller(obj: dict) -> int | None:
    ctrl = _int(obj.get("controller_seat_id"))
    if ctrl is not None and ctrl > 0:
        return ctrl
    owner = _int(obj.get("owner_seat_id"))
    if owner is not None and owner > 0:
        return owner
    return None


def _stack_item_kind(obj: dict) -> str:
    """Classify a stack object as ``'ability'``, ``'spell'``, or ``'unknown'``."""
    raw_kind = str(obj.get("object_kind") or "").strip().upper().removeprefix("GAMEOBJECTTYPE_")
    raw_type = str(obj.get("object_type") or "").strip().lower()
    if (
        raw_kind in _STACK_ABILITY_KINDS
        or "ability" in raw_kind.lower()
        or "trigger" in raw_kind.lower()
        or "ability" in raw_type
        or "trigger" in raw_type
    ):
        return "ability"
    if raw_kind in _STACK_SPELL_KINDS or "spell" in raw_type:
        return "spell"
    if raw_kind in ("", "UNKNOWN", "NONE"):
        type_line = str(obj.get("type_line") or "").lower()
        if "ability" in type_line or "trigger" in type_line:
            return "ability"
        if (_int(obj.get("parent_instance_id")) or 0) > 0:
            return "ability"
        return "unknown"
    return "unknown"


def _opponent_library_count(state: dict, opponent: int | None) -> int | None:
    """Publicly known opponent library count, or None when absent or marked unknown."""
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    opp_player = _player(state, opponent)
    source = zones.get("opponent_library_count_source", state.get("opponent_library_count_source"))
    if source is None:
        source = opp_player.get("library_count_source")
    if str(source or "").strip().lower() == "unknown":
        return None
    if "opponent_library_count" in zones:
        raw = zones.get("opponent_library_count")
    elif "opponent_library_count" in state:
        raw = state.get("opponent_library_count")
    else:
        raw = opp_player.get("library_count")
    count = _int(raw) if isinstance(raw, (str, int)) else None
    if count is None or count < 0:
        return None
    return count


def _stack_order_known(state: dict) -> bool:
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    provenance = state.get("state_provenance") or {}
    evidence = (state.get("zone_evidence") or {}).get("stack") or {}
    marker = state.get("_log_summarized_at_gsid")
    return not (
        state.get("stack_order_known", True) is not True
        or zones.get("stack_order_known") is False
        or provenance.get("stack_order_known") is False
        or evidence.get("complete") is False
        or evidence.get("source") == "gre_summarized"
        or provenance.get("summarized_active")
        or (isinstance(marker, int) and marker >= 0)
        or state.get("stack_invalidated_by_summary")
        or state.get("_stack_invalidated_by_summary")
        or state.get("stack_source") == "gre_summarized"
        or zones.get("stack_source") == "gre_summarized"
    )


def _stack_parent_index(state: dict) -> dict[int, dict]:
    parents: dict[int, dict] = {}
    for zone in ("battlefield", "graveyard", "exile", "command", "hand"):
        for card in state.get(zone) or []:
            if not isinstance(card, dict):
                continue
            iid = _int(card.get("instance_id"))
            if iid is not None:
                parents[iid] = card
    return parents


def _is_oracle_stack_item(obj: dict, parents: dict[int, dict]) -> bool:
    text = str(obj.get("ability_text") or obj.get("oracle_text") or "")
    if _ORACLE_ETB_WIN_RE.search(text):
        return True
    name = _norm_card_name(obj.get("name"))
    if name in ("thassa's oracle", "thassa's oracle ability", "thassa's oracle trigger"):
        return not text.strip() or "devotion to blue" in text.lower()
    parent_id = _int(obj.get("parent_instance_id"))
    parent = parents.get(parent_id) if parent_id is not None else None
    if parent is not None and (
        _norm_card_name(parent.get("name")) == "thassa's oracle"
        or bool(_ORACLE_ETB_WIN_RE.search(str(parent.get("oracle_text") or "")))
    ):
        return not text.strip() or "devotion to blue" in text.lower()
    return False


def _is_pact_stack_item(obj: dict) -> bool:
    text = str(obj.get("oracle_text") or obj.get("ability_text") or "")
    if _TAINTED_PACT_TEXT_RE.search(text):
        return True
    if _norm_card_name(obj.get("name")) == "tainted pact":
        return True
    return False


def _opponent_blue_devotion(state: dict, opponent: int | None) -> tuple[int, bool]:
    """Return ``(visible_blue_devotion, devotion_incomplete)`` from opponent's battlefield."""
    from arenamcp.mana_potential import devotion_by_color

    opp_bf = [
        c for c in (state.get("battlefield") or []) if isinstance(c, dict) and _controller(c) == opponent
    ]
    visible = int(devotion_by_color(opp_bf).get("U", 0))
    incomplete = False
    for card in opp_bf:
        if card.get("is_phased_out") or card.get("face_down") or card.get("is_face_down"):
            continue
        kind = str(card.get("object_kind") or "").strip().upper().removeprefix("GAMEOBJECTTYPE_")
        if kind in _NON_PERMANENT_DEVOTION_KINDS or _is_land(card):
            continue
        if str(card.get("mana_cost") or "").strip():
            continue
        colors = {str(c).strip().lower().removeprefix("cardcolor_") for c in (card.get("colors") or ())}
        if _norm_card_name(card.get("name")) == "thassa's oracle" or bool(colors & {"u", "blue"}):
            incomplete = True
            break
    return visible, incomplete


def oracle_stack_threat(state: dict | None) -> OracleStackThreat | None:
    """Evaluate the opponent's public trigger, never an Oracle creature spell.

    Index zero resolves first. Pact can stop early, and even an empty library
    is not a game result until the trigger resolves.
    """
    if not state or not state.get("stack"):
        return None
    local, opponent = _seats(state)
    if local is None or opponent is None:
        return None
    parents = _stack_parent_index(state)
    stack = [obj for obj in state["stack"] if isinstance(obj, dict)]
    oracles = [
        (i, obj)
        for i, obj in enumerate(stack)
        if _is_oracle_stack_item(obj, parents)
        and _stack_controller(obj) != local
        and _stack_item_kind(obj) != "spell"
    ]
    if not oracles:
        return None

    library = _opponent_library_count(state, opponent)
    devotion, partial = _opponent_blue_devotion(state, opponent)
    uncertain = None
    for index, oracle in oracles:
        controller = _stack_controller(oracle)
        trigger = _stack_item_kind(oracle) == "ability"
        missing = []
        if not _stack_order_known(state):
            missing.append("stack_order")
        if controller != opponent:
            missing.append("stack_controller")
        if not trigger:
            missing.append("oracle_object_kind")
        pacts = [
            obj
            for obj in stack[:index]
            if _is_pact_stack_item(obj)
            and _stack_controller(obj) != local
            and _stack_item_kind(obj) != "ability"
        ]
        pact = next(
            (p for p in pacts if _stack_controller(p) == opponent and _stack_item_kind(p) == "spell"), None
        )
        paired = not missing and pact is not None
        if not missing and library is not None and library <= devotion:
            status = "known_low_library"
            summary = (
                f"Their Thassa's Oracle trigger can win on resolution unless disrupted. "
                f"Library {library}, visible blue devotion {devotion}."
            )
        elif paired:
            status = "pending_pact_over_oracle"
            summary = (
                "Tainted Pact resolves before their Thassa's Oracle trigger. "
                "Even if Pact stops early or hits a duplicate, check cards left against blue devotion."
            )
            if library is None:
                missing.append("opponent_library_count")
        else:
            if library is None:
                missing.append("opponent_library_count")
            if partial:
                missing.append("opponent_blue_devotion")
            if pacts and pact is None:
                missing.append(
                    "stack_controller" if _stack_controller(pacts[0]) is None else "pact_object_kind"
                )
            if not missing:
                continue
            status = "incomplete_evidence"
            summary = "Thassa's Oracle on the stack. Incomplete public evidence to assess the win condition."

        result = OracleStackThreat(
            status=status,
            controller_seat_id=controller,
            oracle_instance_id=_int(oracle.get("instance_id")),
            pact_instance_id=_int(pact.get("instance_id")) if paired else None,
            oracle_is_trigger=trigger,
            pact_above_oracle=paired,
            opponent_library_count=library,
            opponent_blue_devotion=devotion,
            missing_evidence=tuple(missing),
            summary=summary,
        )
        if result.is_active:
            return result
        uncertain = result
    return uncertain


@dataclass
class BoardAssessment:
    """Deterministic facts for the strategic layer (see module docstring)."""

    turn: int
    our_turn: bool
    phase: str
    our_life: int
    opp_life: int
    our_creatures: int
    their_creatures: int
    our_power: int
    their_power: int
    our_hand: int
    their_hand: int | None
    our_lands: int
    their_lands: int
    lands_in_hand: int
    land_drop_available: bool
    colors: str
    missing_colors: str
    our_clock: int | None
    their_clock: int | None
    race: str  # ahead / behind / even / stalled
    race_detail: str
    role: str
    role_reason: str
    lethal_now: bool
    lethal_next_turn: bool
    opp_lethal_on_board: bool
    dead_in: int | None  # opponent attacks until we die, with our best deployment
    our_life_now_attack: int | None  # after an opponent attack already pending now
    card_advantage: int | None
    board_advantage: int
    deck_curve: float | None
    flags: list[str] = field(default_factory=list)
    # No defensive line survives the opponent's next attack, so holding back
    # blockers gains nothing: attack with everything (recorded game).
    all_in: bool = False
    threats: list[Threat] = field(default_factory=list)
    lookahead: list[TurnProjection] = field(default_factory=list)
    unknowns: list[str] = field(default_factory=list)
    library_count: int | None = None
    elapsed_ms: float = 0.0
    # The line search (``arenamcp.line_search``): its result, kept even when
    # truncated (consumers check ``.truncated``); the top lines, the attack
    # posture and the greedy projection's dead_in it is compared with. Empty
    # when the search is off (ARENAMCP_LINE_SEARCH=0), failed or truncated.
    line_search: Any = field(default=None, repr=False, compare=False)
    lines: list = field(default_factory=list)  # top 5 line_search.Line, best first
    posture: str = ""  # lethal / attack / hold / either
    posture_reason: str = ""
    dead_in_greedy: int | None = None
    search_stats: dict[str, Any] = field(default_factory=dict)  # nodes, combats, ms, bounded, truncated
    # What the line facts can't see: hand spells castable on T or T+1 whose effect the search
    # can't value (``_unmodelled_castable``), and our own pending stack objects (``_our_pending``).
    unmodelled: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    # Commander games: per commander of ours in the command zone, its cost now (tax included)
    # and when the lookahead can cast it (``_commander_facts``); empty elsewhere.
    commander: list[str] = field(default_factory=list)
    # Their clock while our clock's attackers keep attacking (they can't block: the race's);
    # their next attack on the board-only clock: (damage, our life after), None when it does
    # nothing; and the permanents whose triggers the clocks leave out (``clock_unmodelled``).
    their_clock_racing: int | None = None
    their_next_attack: tuple[int, int] | None = None
    clock_unmodelled: list[str] = field(default_factory=list)
    opponent_clock_unmodelled: list[str] = field(default_factory=list)
    # What their clock counts beyond combat: drains and growth each turn of theirs
    # ("Biotech Specialist drains 2 a turn"; ``their_clock_engines``, ledger #128-#133, #143).
    clock_engines: list[str] = field(default_factory=list)
    # Alternate win conditions (ledger #221): the opposing mill clock against our
    # library — turns until we deck, its rate and engines (``arenamcp.decking_clock``),
    # plus the opponent's library count for our own mill plans.
    decking_turns: int | None = None
    mill_rate: int | None = None
    mill_engines: list[str] = field(default_factory=list)
    milled_recent: int = 0
    opponent_library_count: int | None = None
    decking_fact: str = ""  # the rendered FACTS-line fact ('we deck in ~N turns (...)')
    poison_fact: str = ""
    poison_turns: int | None = None
    poison_urgent: bool = False
    devotion: dict[str, int] = field(default_factory=dict)
    devotion_fact: str = ""
    library_threshold_fact: str = ""
    oracle_stack_threat: OracleStackThreat | None = None
    oracle_stack_fact: str = ""
    unknown_bodies: tuple[str, ...] = ()

    @property
    def survival_mode(self) -> bool:
        """Defending, losing the race, or dead within two turns (and no lethal of our own)."""
        if self.lethal_now:
            return False
        if self.poison_urgent or self.opp_lethal_on_board or (self.dead_in is not None and self.dead_in <= 2):
            return True
        under_pressure = self.their_clock is not None and self.their_clock <= _HORIZON
        return under_pressure and (self.role in (ROLE_DEFENDER, ROLE_CONTROL) or self.race == "behind")

    def _clock_text(self, clock: int | None) -> str:
        return "—" if clock is None else str(clock)

    def headline(self) -> str:
        return f"{self.role.upper()} — {self.role_reason}"

    @property
    def plan_turn(self) -> int:
        """Absolute turn that 'T' refers to: this turn if ours, else our next turn."""
        return self.lookahead[0].turn if self.lookahead else turns_label(self.our_turn, self.turn)

    def suggestion(self, index: int) -> str:
        """The board-math deployment for lookahead turn ``index``."""
        if index >= len(self.lookahead):
            return ""
        step = self.lookahead[index]
        bits = []
        lethal = index == 0 and self.lethal_now
        if lethal:
            bits.append("ATTACK FOR LETHAL (their best blocks can't stop it)")
        if step.land:
            bits.append(f"play {step.land}")
        modes = step.modes or {}
        later = [name for name in step.casts if name in step.post_combat] if step.attack else []
        casts = [
            f"{name} (choose: {modes[name]})" if modes.get(name) else name
            for name in step.casts
            if name not in later
        ]
        if casts or not (step.cycles or later):
            bits.append("cast " + " + ".join(casts) if casts else "no castable board play")
        bits += [f"landcycle {name}" for name in step.cycles]
        # Attack or hold only when the line had attackers to choose from.
        if step.attack and not lethal:
            bits.append("attack with " + ", ".join(step.attack))
        if later:
            bits.append("then cast " + " + ".join(later) + " after combat")
        elif index == 0 and self.posture == "hold":
            bits.append("hold back (no attack)")
        text = "; ".join(bits)
        if step.life_after is not None and not (index == 0 and self.lethal_now):
            text += f" (life after their attack: {step.life_after})"
        return text

    def facts_line(self) -> str:
        notes = []
        if self.their_clock_racing != self.their_clock:
            notes.append(f"{self._clock_text(self.their_clock_racing)} while ours attack")
        if self.their_next_attack is not None:
            damage, after = self.their_next_attack
            notes.append(f"their next attack: {damage} -> {f'you at {after}' if after > 0 else 'lethal'}")
        nxt = f" ({'; '.join(notes)})" if notes else ""
        line = (
            f"they kill us in {self._clock_text(self.their_clock)} attack(s){nxt}, we kill them in "
            f"{self._clock_text(self.our_clock)} | race {self.race.upper()} ({self.race_detail}) "
            f"| life {self.our_life} vs {self.opp_life}"
        )
        if self.clock_engines:
            line += " | their clock counts: " + ", ".join(self.clock_engines[:4])
        if self.clock_unmodelled:
            line += " | clock leaves out: " + ", ".join(self.clock_unmodelled[:4])
            if self.opponent_clock_unmodelled:
                line += " (opponent crackback/clock is a lower bound)"
        if self.decking_fact:
            line += " | " + self.decking_fact
        if self.poison_fact:
            line += " | " + self.poison_fact
        if self.devotion_fact:
            line += " | " + self.devotion_fact
        if self.library_threshold_fact:
            line += " | " + self.library_threshold_fact
        if self.oracle_stack_fact:
            line += " | " + self.oracle_stack_fact
        if self.flags:
            line += " | !! " + "; ".join(self.flags)
        return line

    def prompt_block(
        self,
        *,
        this_turn: str | None = None,
        next_turns: str | None = None,
        role_note: str = "",
        with_lines: bool = True,
    ) -> str:
        """Short, decisive facts for per-decision prompts: ROLE, this turn, facts, next.

        ``this_turn`` / ``next_turns`` replace the board-math deployment with a
        validated game-plan step; ``role_note`` explains a plan/role mismatch.
        ``with_lines=False`` leaves out the '  LINES ...' line (a prompt that
        shows the search's lines elsewhere, e.g. above a typed decision's options).
        """
        when = "now" if self.our_turn else "our next turn"
        lines = [f"STRATEGIC ROLE (deterministic board math, recomputed now): {self.headline()}{role_note}"]
        # The search's own T step is the best it can value while a cast it can't value, or our
        # pending choice, could change it.
        modelled = (
            " (best modelled)" if not this_turn and self.lines and (self.unmodelled or self.pending) else ""
        )
        lines.append(f"  THIS TURN (T{self.plan_turn}, {when}): {this_turn or self.suggestion(0)}{modelled}")
        lines.append(f"  FACTS: {self.facts_line()}")
        if next_turns is None:
            next_turns = " | ".join(
                f"T{step.turn}: {self.suggestion(k)}" for k, step in enumerate(self.lookahead[1:], start=1)
            )
        if next_turns:
            lines.append(f"  NEXT: {next_turns}")
        if with_lines and self.line_search is not None and self.lines:
            lines.append("  " + self.lines_line(318))
        if self.commander:
            lines.append("  " + self.commander_line())
        hand = "?" if self.their_hand is None else str(self.their_hand)
        lines.append(
            f"  Board: us {self.our_creatures} creatures/{self.our_power} power vs them "
            f"{self.their_creatures}/{self.their_power} | hand {self.our_hand} vs {hand} | lands "
            f"{self.our_lands}{' + land drop' if self.land_drop_available else ''} vs {self.their_lands}"
        )
        if self.threats:
            lines.append("  Threats: " + "; ".join(f"{t.name} ({t.why})" for t in self.threats[:3]))
        if self.survival_mode:
            lines.append(
                "  Priority: survive first — creatures that block, removal on attackers and life gain "
                "before card draw, mana rocks, cycling or bouncing cheap creatures."
            )
        elif self.role == ROLE_AGGRESSOR:
            lines.append(
                "  Priority: pressure — attack when the attack math is good, spend removal on blockers, "
                "don't durdle."
            )
        else:
            lines.append("  Priority: develop the board on curve; card draw and rocks only with spare mana.")
        return "\n".join(lines)

    def commander_line(self) -> str:
        """'COMMANDER ...': our commanders in the command zone, their cost now and when castable."""
        if not self.commander:
            return ""
        return (
            "COMMANDER (command zone: casting restrictions apply; each cast from there adds {2} to the next): "
            + " | ".join(self.commander)
        )

    def lines_line(self, max_chars: int = 320) -> str:
        """The search's 'LINES ...' prompt line, marking casts it can't value and our pending choice."""
        if self.line_search is None or not self.lines:
            return ""
        return self.line_search.prompt_line(max_chars, unmodelled=self.unmodelled, pending=self.pending)

    def planning_block(self) -> str:
        """Fuller facts for the background strategic plan call.

        The CANDIDATE LINES list the searched lines in full, so the block's
        one-line "LINES ..." summary of the first two is left out; the plan
        prompt's game view states the library count.
        """
        searched = self.line_search is not None and bool(self.lines)
        lines = [self.prompt_block(with_lines=not searched).replace("recomputed now", "at plan time")]
        if self.lookahead:
            lines.append(
                "BOARD-MATH PROJECTION (we deploy the best castable plays and block; they attack every turn): "
                + self._lookahead_text()
            )
        if searched:
            lines.append(
                "CANDIDATE LINES (2-turn search + greedy third turn; they attack each turn with their "
                "worst-for-us attack; their new cards and tricks are not modelled):"
            )
            lines += [
                f"  {n}. {_candidate_text(line, self.unmodelled)}"
                for n, line in enumerate(self.lines[:5], start=1)
            ]
            if self.pending:
                lines.append(
                    f"  (These lines read the board before our pending {', '.join(self.pending)} resolves.)"
                )
            lines.append("Prefer one of these lines; a deviation needs a concrete card or combat reason.")
        lines.append("MANA BUDGET BY TURN (lands + mana permanents; one land drop per turn from hand):")
        for step in self.lookahead:
            castable = ", ".join(step.castable) or "nothing in hand"
            land = f", play {step.land}" if step.land else ""
            lines.append(
                f"  {step.label} = turn {step.turn}: {step.mana} mana ({step.colors or 'no colours'}){land}; "
                f"castable alone: {castable}"
            )
        if self.deck_curve is not None:
            lines.append(f"Our deck curve: average mana value {self.deck_curve:.1f}.")
        if self.card_advantage is not None:
            lines.append(f"Cards in hand advantage: {self.card_advantage:+d}.")
        if self.unknowns:
            lines.append("Not modelled (unknown, do not assume): " + "; ".join(self.unknowns))
        return "\n".join(lines)

    def _lookahead_text(self) -> str:
        parts = []
        if self.our_life_now_attack is not None:
            parts.append(f"their attack now -> life {self.our_life_now_attack}")
        for step in self.lookahead:
            casts = " + ".join(step.casts) or "nothing"
            land = f"{step.land}, " if step.land else ""
            attack = f", attack with {', '.join(step.attack)}" if step.attack else ""
            life = "" if step.life_after is None else f" -> life {step.life_after}"
            parts.append(f"T{step.turn}: {land}{casts}{attack}{life}")
        return " | ".join(parts)

    def as_payload(self) -> dict[str, Any]:
        """JSON-safe summary for the desktop plan card."""
        payload: dict[str, Any] = {
            "role": self.role,
            "role_reason": self.role_reason,
            "our_clock": self.our_clock,
            "their_clock": self.their_clock,
            "race": self.race,
            "our_life": self.our_life,
            "opp_life": self.opp_life,
            "flags": list(self.flags),
            "dead_in": self.dead_in,
            "lethal_now": self.lethal_now,
            "lookahead": [
                {"turn": s.turn, "label": s.label, "casts": list(s.casts), "life_after": s.life_after}
                for s in self.lookahead
            ],
            "threats": [{"name": t.name, "why": t.why} for t in self.threats[:3]],
            "lines": [line.as_payload() for line in self.lines[:3]],
            "posture": self.posture,
            "search": dict(self.search_stats),
        }
        if self.oracle_stack_threat is not None:
            payload["oracle_stack_threat"] = self.oracle_stack_threat.as_payload()
        return payload


def _candidate_text(line: Any, unmodelled: Any = ()) -> str:
    """One searched line for the plan prompt: each turn's play, attack and lives, then the outcome.

    A turn casting a card named in ``unmodelled`` (casts the search can't value) is marked
    "(not modelled)" (its only cast) or "(X not modelled)".
    """
    parts = []
    blocks = {"none": "no blocks now", "crackback": "block now without our counterattackers"}
    if line.block in blocks:
        parts.append(blocks[line.block])
    if line.now_life is not None:
        parts.append(f"their attack now -> life {line.now_life}")
    for step in line.steps:
        life = "" if step.life_after is None else f" -> life {step.life_after}"
        opp = "" if step.opp_life_after is None else f", opponent {step.opp_life_after}"
        marks = [name for name in dict.fromkeys(step.casts) if name in unmodelled]
        mark = ""
        if marks:
            mark = (
                " (not modelled)" if list(step.casts) == marks[:1] else f" ({', '.join(marks)} not modelled)"
            )
        parts.append(f"T{step.turn}: {step.text()}{mark}{life}{opp}")
    if line.outcome == "win":
        outcome = f"lethal on T{line.win_turn}"
    elif line.outcome == "dead":
        outcome = f"dead on T{line.dead_turn}"
    else:
        outcome = "alive"
    return " | ".join(parts) + f" => {outcome}" + (" (greedy)" if line.baseline else "")


# --- assessment ---------------------------------------------------------------

_CACHE: OrderedDict[tuple, BoardAssessment] = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_SIZE = 32


def _signature(state: dict) -> tuple:
    from arenamcp.board_model import canonical_phase_step
    from arenamcp.combat_protection import protection_key

    turn = state.get("turn") or {}
    # _assess reads phase/step only in log form: 'Main1'/'None' and 'Phase_Main1'/'' share one entry.
    phase, step = canonical_phase_step(turn)
    cards = tuple(
        (
            c.get("instance_id"),
            c.get("name"),
            c.get("oracle_text"),  # newly resolved poison/proliferate text changes the clock
            loses_on_combat_hit(c),  # chapter/grant changes can be fatal at unchanged P/T
            c.get("power"),
            c.get("toughness"),
            c.get("is_tapped"),
            c.get("is_attacking"),
            _controller(c),
            c.get("turn_entered_battlefield"),
            tuple(c.get("keywords") or ()),
            tuple(c.get("protection_from_players") or ()),
            protection_key(c),
            c.get("owner_seat_id"),
            c.get("printed_power"),
            c.get("printed_toughness"),
            c.get("type_line"),
            tuple(c.get("card_types") or ()),
            tuple(c.get("supertypes") or ()),
            c.get("is_token"),
            c.get("object_kind"),
            c.get("is_copy"),
            c.get("is_phased_out"),
            c.get("face_down"),
            c.get("is_face_down"),
            c.get("mana_cost"),
            tuple(c.get("colors") or ()),
            tuple(c.get("removed_abilities") or ()),
        )
        for c in state.get("battlefield") or []
        if isinstance(c, dict)
    )
    # Replays retain the assessed hand's bodies. Updated rules/keywords (notably
    # haste) must invalidate that snapshot even when the instance ids are unchanged.
    hand = tuple(
        (
            c.get("instance_id"),
            c.get("name"),
            c.get("oracle_text"),
            c.get("power"),
            c.get("toughness"),
            c.get("type_line"),
            c.get("mana_cost"),
            tuple(c.get("keywords") or ()),
            tuple(c.get("removed_abilities") or ()),
        )
        for c in state.get("hand") or []
        if isinstance(c, dict)
    )
    players = tuple(
        (
            p.get("seat_id"),
            p.get("life_total"),
            p.get("lands_played"),
            p.get("has_enduring_story"),
            tuple(sorted((str(k), str(v)) for k, v in (p.get("mana_pool") or {}).items())),
            p.get("is_local"),
            p.get("library_count"),
            p.get("library_count_source"),
            tuple(sorted((str(k), str(v)) for k, v in (p.get("counters") or {}).items())),
        )
        for p in state.get("players") or []
        if isinstance(p, dict)
    )
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    # Commander games: the command zone and what our commanders cost now, tax included
    # (Arena's cast action when there is one); empty elsewhere.
    command = tuple(
        (c.get("instance_id"), c.get("name"), c.get("owner_seat_id"), c.get("mana_cost"))
        for c in state.get("command") or []
        if isinstance(c, dict)
    )
    if command:
        from arenamcp.board_model import our_commanders

        command += tuple((c.name, c.cost, c.casts) for c in our_commanders(state))
    casts = state.get("commander_casts") if isinstance(state.get("commander_casts"), dict) else {}
    # The stack's objects and their targets: the line search resolves our pending damage
    # first (ledger #122), so a spell's target being chosen changes the facts.
    # Preserve resolution order. Swapping a trigger and an instant can change the outcome.
    parents = _stack_parent_index(state) if state.get("stack") else {}
    stack = tuple(
        (
            _int(c.get("instance_id")) or 0,
            c.get("controller_seat_id"),
            c.get("owner_seat_id"),
            c.get("name"),
            c.get("object_kind"),
            c.get("object_type"),
            c.get("type_line"),
            tuple(c.get("card_types") or ()),
            c.get("parent_instance_id"),
            (
                (parents[pid].get("name"), parents[pid].get("oracle_text"))
                if (pid := _int(c.get("parent_instance_id"))) is not None and pid in parents
                else None
            ),
            c.get("oracle_text"),
            c.get("ability_text"),
            tuple(c.get("targeting") or ()),
        )
        for c in state.get("stack") or []
        if isinstance(c, dict)
    )
    from arenamcp.offered_casts import free_exile_casts

    offered = tuple(
        (c.get("instance_id"), c.get("name"), c.get("oracle_text"), cost)
        for c, _, cost in free_exile_casts(state)
    )
    return (
        offered,
        state.get("match_id"),
        state.get("local_seat_id"),
        state.get("opponent_seat_id"),
        state.get("on_play"),
        turn.get("turn_number"),
        turn.get("active_player"),
        phase,
        step,
        players,
        cards,
        hand,
        len(state.get("graveyard") or []),
        zones.get("library_count", state.get("library_count")),
        zones.get("library_count_source", state.get("library_count_source")),
        "opponent_library_count" in zones,
        zones.get("opponent_library_count"),
        "opponent_library_count" in state,
        state.get("opponent_library_count"),
        zones.get("opponent_library_count_source", state.get("opponent_library_count_source")),
        _stack_order_known(state),
        zones.get("stack_order_known"),
        state.get("stack_invalidated_by_summary"),
        zones.get("stack_source"),
        state.get("starting_deck_size"),
        len(state.get("deck_cards") or []) if isinstance(state.get("deck_cards"), list) else 0,
        zones.get("opponent_hand_count"),
        bool(state.get("deck_catalog")),  # the deck curve only exists on prepared states
        command,
        tuple(sorted((str(k), str(v)) for k, v in casts.items())),
        stack,
        tuple(
            (e.get("seat_id"), e.get("turn"), e.get("counter_type"), e.get("amount"))
            for e in state.get("recent_events") or []
            if isinstance(e, dict) and e.get("type") == "player_counter_changed"
        ),
        tuple(
            tuple(g)
            for g in (state.get("_synergy_groups") or ())
            if isinstance(g, (list, tuple, set, frozenset))
        ),
        tuple(
            tuple(sorted(g for g in (syn.get("pieces") or ()) if type(g) is int))
            for syn in (state.get("live_synergies") or ())
            if isinstance(syn, dict) and (syn.get("pieces") or ())
        ),
    )


# Signatures being assessed right now: concurrent callers (coaching loop, plan
# reform thread, tactical coaching) wait for the first one instead of searching again.
_INFLIGHT: dict[tuple, threading.Event] = {}
_INFLIGHT_WAIT_S = 0.5  # past the search's hard cap: a stuck owner never blocks for long


def assess(state: dict | None) -> BoardAssessment | None:
    """Assess a planner-shape snapshot; None when seats/turn are unknown.

    One assessment per board signature: the result is cached, and a caller
    that arrives while the same signature is being assessed waits for that
    result (at most ``_INFLIGHT_WAIT_S``) rather than running its own search.
    """
    if not isinstance(state, dict):
        return None
    try:
        # The kill switch is part of the key: flipping it never serves the other pipeline's facts.
        key = (_signature(state), _line_search_enabled())
    except Exception:
        key = None
    owner, event = False, None
    if key is not None:
        with _CACHE_LOCK:
            cached = _CACHE.get(key)
            if cached is not None:
                _CACHE.move_to_end(key)
                return cached
            event = _INFLIGHT.get(key)
            if event is None:
                owner, event = True, threading.Event()
                _INFLIGHT[key] = event
        if not owner:
            event.wait(_INFLIGHT_WAIT_S)
            with _CACHE_LOCK:
                cached = _CACHE.get(key)
                if cached is not None:
                    _CACHE.move_to_end(key)
                    return cached
    try:
        result = _assess(state)
    except Exception as error:  # never break a decision on the strategic layer
        logger.debug("board assessment failed: %s", error, exc_info=True)
        result = None
    if key is not None:
        with _CACHE_LOCK:
            if result is not None:
                _CACHE[key] = result
                while len(_CACHE) > _CACHE_SIZE:
                    _CACHE.popitem(last=False)
            if owner:
                _INFLIGHT.pop(key, None)
        if owner and event is not None:
            event.set()
    return result


def _line_search_enabled() -> bool:
    """False when ARENAMCP_LINE_SEARCH=0: the greedy projection alone, as before the line search."""
    return os.environ.get("ARENAMCP_LINE_SEARCH", "").strip() != "0"


def _run_line_search(model: Any, *, survival: bool, lethal_now: bool) -> Any:
    """``line_search.search_lines`` on this board, or None (switched off or failed)."""
    if not _line_search_enabled():
        return None
    try:
        # Imported here: line_search builds on this module's helpers.
        from arenamcp import line_search

        return line_search.search_lines(model, survival=survival, lethal_now=lethal_now)
    except Exception as error:  # never break the assessment on the search
        logger.debug("line search failed: %s", error, exc_info=True)
        return None


def _leaf_race(search: Any, line: Any) -> float | None:
    """The race term of the line's last board (+15/our clock when ours is no slower, else -15/theirs)."""
    leaf = getattr(line, "_leaf", None)
    engine = getattr(search, "_search", None)
    if leaf is None or engine is None or getattr(leaf, "terminal", True):
        return None
    try:
        return float(engine.race(leaf))
    except Exception:
        logger.debug("line race term failed", exc_info=True)
        return None


def _stalled_text(who: str, lives: list[int], start: int) -> str:
    """Why a side has no clock: nothing gets through, or some did before the board stalled."""
    low = min(lives) if lives else start
    if low >= start:
        return f"{who} get nothing through"
    return f"{who} get {start - low} through before the blocks stall it ({low} life left)"


def _side_engines(
    engines: Any,
    bodies,
    *,
    active: bool,
    attack_pending: bool,
    attacking: bool,
    before_combat: bool = False,
    after_upkeep: bool = False,
) -> ClockEngines | None:
    """``ClockEngines`` for one side's attacks (None when nothing of that side grows or drains):
    its next turn's growth and drains come before that turn's attack, unless the turn is under way
    (``active`` with its attack still ``attack_pending``: the land drop and spell rule, growth only
    on later turns) or its attackers are already declared (``attacking``: no drain first either)."""
    if engines is None or not (
        engines.static_drain
        or engines.outlet
        or any(
            b.get("_drain")
            or b.get("_growth")
            or b.get("_combat_growth")
            or b.get("_per_gain")
            or b.get("_tokens")
            for b in bodies
        )
    ):
        return None
    static_after = getattr(engines, "static_drain_after_upkeep", engines.static_drain)
    combat_noncreature = any(not is_c for _sid, is_c, _n, _k, _o in getattr(engines, "combat_counters", ()))
    if not active or not attack_pending:
        return ClockEngines(
            engines.static_drain,
            static_after,
            combat_noncreature=combat_noncreature,
            outlet=engines.outlet,
        )
    return ClockEngines(
        engines.static_drain,
        static_after,
        grow_first=False,
        combat_grow_first=before_combat and not attacking,
        drain_first=not attacking,
        after_upkeep=after_upkeep,
        combat_noncreature=combat_noncreature,
        outlet=engines.outlet,
    )


def their_clock_engines(model: Any) -> ClockEngines | None:
    """``ClockEngines`` for their attacks on this board (``_side_engines``)."""
    before_combat = model.phase in ("Phase_Beginning", "Phase_Main1")
    after_upkeep = not model.our_turn and (
        model.phase not in ("", "Phase_Beginning") or model.step == "Step_Draw"
    )
    return _side_engines(
        getattr(model, "engines", None),
        # Their planeswalkers' token-making loyalty abilities count too (#229): Garruk's beasts
        # are an engine even with no creature of theirs on the battlefield.
        [*model.theirs, *_walker_token_sources(model.battlefield, model.opponent)],
        active=not model.our_turn,
        attack_pending=model.their_attack_pending, attacking=model.any_theirs_attacking,
        before_combat=before_combat, after_upkeep=after_upkeep,
    )  # fmt: skip


def our_clock_engines(model: Any) -> ClockEngines | None:
    """``ClockEngines`` for our attacks: ours are read as theirs are (the clocks are symmetric),
    except that this turn's drains of ours are not in the attack still to come: they are ours to
    make happen (a land drop, a sacrifice), never "lethal on board"."""
    pending = model.our_turn and (
        model.pre_combat or (model.in_combat_before_damage and model.any_ours_attacking)
    )
    return _side_engines(
        getattr(model, "our_engines", None),
        [*model.ours, *_walker_token_sources(model.battlefield, model.local)],
        active=model.our_turn, attack_pending=pending,
        attacking=pending,
    )  # fmt: skip


def _engine_notes(model: Any) -> list[str]:
    """'Biotech Specialist drains 2 a turn', 'Ravenhill Flock grows +1/+1 a turn': what their clock
    counts beyond combat (``their_clock_engines``)."""
    notes = [f"{b['name']} drains {b['_drain']} a turn" for b in model.theirs if b.get("_drain")]
    notes += [
        f"{b['name']} grows +{n}/+{n} a turn"
        for b in model.theirs
        if (n := (b.get("_growth") or 0) + (b.get("_combat_source_growth") or 0))
    ]
    notes += [f"{b['name']} makes ~{b['_tokens']} tokens a turn" for b in model.theirs if b.get("_tokens")]
    notes += [
        f"{body['name']} makes ~{body['_tokens']} token(s) every {body['_token_every']} turn(s)"
        for body in _walker_token_sources(model.battlefield, model.opponent)
    ]
    engines = getattr(model, "engines", None)
    creatures = {b["name"] for b in model.theirs}
    notes += [
        name
        for name in (engines.names if engines is not None else ())
        if name.split(" (")[0] not in creatures
    ]
    if engines is not None and engines.outlet:
        reach = engines.reach(len(model.theirs))
        notes.append(f"a sacrifice outlet ({engines.outlet} a creature: ~{reach} reach)")
    return notes


def _clock_facts(model: Any) -> SimpleNamespace:
    """Board-only clocks, race and the survival hint the deployment values (and the search) use."""
    ours, theirs = list(model.ours), list(model.theirs)
    our_turn = model.our_turn
    our_attack_pending, their_attack_pending = model.our_attack_pending, model.their_attack_pending
    first_our_attackers = None if model.first_our_attackers is None else list(model.first_our_attackers)
    first_their_attackers = None if model.first_their_attackers is None else list(model.first_their_attackers)
    # What each side's lifelink attackers heal it between the other side's attacks
    # (match 41753907 T7: a 4/4 lifelink flier made a 2-power race "lethal on T9").
    their_drain = lifelink_drain(theirs, ours, model.our_life)
    our_drain = lifelink_drain(ours, theirs, model.opp_life)
    # Their creatures' growth and their drain engines each turn of theirs (ledger #128-#133, #143);
    # ours alike in our clock. Their planeswalkers' token-making loyalty abilities join the board
    # too (#229): Garruk's beasts are the escalation the race projection missed.
    engines = their_clock_engines(model)
    their_walker_sources = _walker_token_sources(model.battlefield, model.opponent)
    our_walker_sources = _walker_token_sources(model.battlefield, model.local)
    our_clock, our_lives = _simulate_attacks(
        [*ours, *our_walker_sources],
        theirs,
        model.opp_life,
        first_attackers=first_our_attackers,
        first_blockers=list(model.untapped_theirs) if our_attack_pending else None,
        drain=their_drain,
        engines=our_clock_engines(model),
        first_declared=model.any_ours_attacking,
    )
    their_clock, their_lives = _simulate_attacks(
        [*theirs, *their_walker_sources],
        ours,
        model.our_life,
        first_attackers=first_their_attackers,
        # On our turn, creatures that attacked stay tapped through theirs.
        first_blockers=list(model.our_first_blockers),
        drain=our_drain,
        engines=engines,
        first_declared=model.any_theirs_attacking,
    )
    # Their clock while our clock's attackers keep attacking: those (no vigilance) can't block
    # their later attacks (ledger #98, match 18b1601a T10: "they kill us in 5" counted chump
    # blocks by the fliers "we kill in 2" attacked with). The race compares the two; the
    # documented clocks (each side blocking with everything) stay as they are.
    racing_clock = their_clock
    our_racers = _racers(ours, theirs, model.opp_life, first_our_attackers, model.untapped_theirs, our_clock)
    if our_racers:
        racing_clock, _racing_lives = _simulate_attacks(
            [*theirs, *their_walker_sources],
            ours,
            model.our_life,
            first_attackers=first_their_attackers,
            first_blockers=list(model.our_first_blockers),
            drain=our_drain,
            racing=our_racers,
            engines=engines,
            first_declared=model.any_theirs_attacking,
        )
    # Their first attack with no blocks at all: when our best blocks stop none
    # of it, their clock is evasive and "hold blockers" is an empty lane
    # (2026-10-08 game 1 T8-T12: Tetsuko made every 1-power attacker
    # unblockable and the role said "defender — block, trade, deploy bodies").
    _unblocked_clock, unblocked_lives = _simulate_attacks(
        [*theirs, *their_walker_sources], [], model.our_life, first_attackers=first_their_attackers, first_blockers=[], engines=engines,
        first_declared=model.any_theirs_attacking,
    )  # fmt: skip
    # Only with creatures of our own to block with: an empty board is "deploy
    # bodies" (defender), not an evasion problem.
    evasive_clock = bool(
        their_clock is not None
        and ours
        and their_lives
        and unblocked_lives
        and model.our_life - their_lives[0] > 0
        and unblocked_lives[0] >= their_lives[0]
    )
    lethal_now = our_attack_pending and our_clock == 1
    if our_attack_pending and not lethal_now:
        next_clock, _ = _simulate_attacks(
            ours, theirs, model.opp_life, first_attackers=None, first_blockers=None, horizon=1
        )
        lethal_next_turn = next_clock == 1
    else:
        lethal_next_turn = (not lethal_now) and our_clock == 1
    opp_lethal_on_board = their_clock == 1

    # Whose killing attack lands first (our k-th vs their j-th attack).
    def attack_time(index: int, ours_side: bool) -> int:
        if our_attack_pending:
            first_ours = True
        elif their_attack_pending:
            first_ours = False
        else:
            first_ours = not our_turn  # their turn, post-combat: our attack comes next
        offset = 0 if first_ours == ours_side else 1
        return 2 * (index - 1) + offset

    if our_clock is None and their_clock is None:
        race, race_detail = "stalled", "neither side gets damage through the other's blocks"
    elif racing_clock is None:
        race = "ahead"
        race_detail = f"we kill in {our_clock}, {_stalled_text('they', their_lives, model.our_life)}"
    elif our_clock is None:
        race = "behind"
        race_detail = f"they kill in {their_clock}, {_stalled_text('we', our_lives, model.opp_life)}"
    else:
        ours_at, theirs_at = attack_time(our_clock, True), attack_time(racing_clock, False)
        if ours_at < theirs_at:
            race = "ahead"
        elif theirs_at < ours_at:
            race = "behind"
        else:
            race = "even"
        first = "we strike first" if attack_time(1, True) < attack_time(1, False) else "they strike first"
        attacking = " while ours attack" if racing_clock != their_clock else ""
        race_detail = f"our clock {our_clock} vs their {racing_clock}{attacking}, {first}"
    survival_hint = (
        opp_lethal_on_board
        or race == "behind"
        or (their_clock is not None and their_clock <= 2)
        or (
            len(theirs) > len(ours) + 1
            and sum(b["power"] for b in theirs) > sum(b["power"] for b in ours) + 2
        )
    )
    # Their next attack, said outright: "they kill us in 5" hid a first hit of 9 -> 4.
    their_next = None
    if their_lives and their_lives[0] < model.our_life:
        their_next = (model.our_life - their_lives[0], their_lives[0])
    return SimpleNamespace(
        our_clock=our_clock,
        our_lives=our_lives,
        their_clock=their_clock,
        their_lives=their_lives,
        their_clock_racing=racing_clock,
        their_next=their_next,
        unmodelled=clock_unmodelled(list(model.battlefield), model.opponent),
        opponent_unmodelled=opponent_attack_unmodelled(list(model.battlefield), model.opponent),
        engines=_engine_notes(model) if engines is not None else [],
        lethal_now=lethal_now,
        lethal_next_turn=lethal_next_turn,
        opp_lethal_on_board=opp_lethal_on_board,
        race=race,
        race_detail=race_detail,
        survival_hint=survival_hint,
        evasive_clock=evasive_clock,
    )


def search_hints(model: Any) -> tuple[bool, bool]:
    """(survival, lethal_now) exactly as ``_assess`` passes them to the line search; no search runs."""
    clocks = _clock_facts(model)
    return bool(clocks.survival_hint and not clocks.lethal_now), bool(clocks.lethal_now)


def _assess(state: dict) -> BoardAssessment | None:
    started = time.perf_counter()
    # Imported here: board_model builds on this module's helpers.
    from arenamcp.board_model import build_board_model

    # The board facts (seats, timing, bodies, mana, the hand's spells). Phase
    # and step come back in the log's names, so a bridge snapshot ("Main1",
    # step "None") gets the same attack timing as Player.log ("Phase_Main1").
    model = build_board_model(state)
    if model is None:
        return None
    opponent, turn, our_turn, phase = model.opponent, model.turn, model.our_turn, model.phase
    our_life, opp_life = model.our_life, model.opp_life
    battlefield, hand = list(model.battlefield), list(model.hand)
    our_rules = dict(model.our_rules)
    ours, theirs = list(model.ours), list(model.theirs)
    unknowns = model.unknowns  # a fresh list: unknown bodies, then X spells
    their_attack_pending = model.their_attack_pending
    first_their_attackers = None if model.first_their_attackers is None else list(model.first_their_attackers)
    # Our blockers for their next attack: what is untapped now when that
    # attack comes before our untap step, otherwise everything.
    our_first_blockers = list(model.our_first_blockers)

    # --- clocks (board only) -------------------------------------------------
    clocks = _clock_facts(model)
    our_clock, our_lives = clocks.our_clock, clocks.our_lives
    their_clock, their_lives = clocks.their_clock, clocks.their_lives
    lethal_now, lethal_next_turn = clocks.lethal_now, clocks.lethal_next_turn
    opp_lethal_on_board = clocks.opp_lethal_on_board
    race, race_detail = clocks.race, clocks.race_detail

    # --- mana ----------------------------------------------------------------
    our_permanents = list(model.our_permanents)
    sources_all, sources_now = list(model.sources_all), list(model.sources_now)
    our_lands, their_lands = model.our_lands, model.their_lands
    hand_lands = list(model.hand_lands)
    land_drop_now, land_drop_available = model.land_drop_now, model.land_drop_available
    colors_all = model.colors_all
    spells = list(model.spells)
    missing = list(model.missing_colors)

    # --- threats -------------------------------------------------------------
    our_air = any(_reach_or_flying(b) for b in ours)
    threats = _threats(battlefield, opponent, theirs, our_air, len(ours), engines=model.engines)
    if any("adds attackers" in t.why or "token" in t.why for t in threats):
        unknowns.append("token/copy engines add attackers each turn (clocks may be faster)")
    unknowns.append("opponent's hand, draws and combat tricks")

    # --- preliminary role (board only) feeds the deployment values -----------
    survival_hint = clocks.survival_hint
    # At our ending phase T is instant-speed only: no land drop, no sorcery-speed casts.
    budgets_turns = _budget_turns(
        our_turn,
        turn,
        sources_now,
        sources_all,
        hand_lands,
        land_drop_now and not model.t_instant_only,
        our_permanents,
    )
    schedule = _schedule(
        spells,
        budgets_turns,
        survival=survival_hint and not lethal_now,
        theirs=theirs,
        ours=ours,
        instant_only_first=model.t_instant_only,
        battlefield=battlefield,
    )
    lookahead, dead_in, now_life = _project(
        schedule=schedule,
        budgets=budgets_turns,
        spells=spells,
        ours=ours,
        theirs=theirs,
        our_life=our_life,
        turn=turn,
        our_rules=our_rules,
        their_attack_pending=their_attack_pending,
        first_their_attackers=first_their_attackers,
        untapped_ours=our_first_blockers,
        their_declared=model.any_theirs_attacking,
        battlefield=battlefield,
    )
    dead_in_greedy = dead_in

    # --- line search: candidate lines replace the greedy projection ------------
    # The greedy line above stays the baseline (and the fallback): a failed or
    # truncated search keeps its facts.
    search = _run_line_search(model, survival=survival_hint and not lethal_now, lethal_now=lethal_now)
    unsupported_search = tuple(getattr(search, "unsupported", ())) if search is not None else ()
    from arenamcp.entry_draw_projection import model_reasons as entry_draw_reasons

    entry_draw_unknowns = entry_draw_reasons(model)
    if search is None:
        from arenamcp.sacrifice_continuation import relevant

        if relevant(model.battlefield):
            unsupported_search = ("sacrifice continuation requires an available line search",)
        unsupported_search += entry_draw_unknowns
    if model.attack_tax_notes:
        unsupported_search += ("attack-tax payment and source tapping across future turns",)
    if unsupported_search:
        # The legacy fallback omits the same public effects/taxes. It must
        # not become a fabricated lethal/survival verdict when search declines.
        unsupported_label = (
            "attack-tax projection unsupported"
            if model.attack_tax_notes
            else "entry-draw continuation unsupported"
            if entry_draw_unknowns
            else "sacrifice continuation unsupported"
        )
        unknowns.extend(unsupported_label + ": " + note for note in unsupported_search)
        lookahead, our_lives, their_lives = [], [], []
        dead_in = dead_in_greedy = now_life = our_clock = their_clock = None
        lethal_now = lethal_next_turn = opp_lethal_on_board = False
        race, race_detail = "unknown", unsupported_label
    found = None  # the search, when its facts are used
    best_text, race_term = "", None
    if search is not None and not search.truncated:
        try:
            rows = search.to_projections()
            for row, step in zip(rows, search.best.steps, strict=False):
                row.cycles = list(step.cycles)
            best_text, race_term = search.best.summary(), _leaf_race(search, search.best)
            lookahead, dead_in, now_life = rows, search.dead_in, search.now_life
            found = search
        except Exception as error:
            logger.debug("line search facts failed: %s", error, exc_info=True)
            best_text, race_term = "", None
    best = found.best if found is not None else None

    # --- what the line facts can't see -----------------------------------------
    # Casts the search can't value (castable on T or T+1; for claims about their next
    # attack, castable before it) and our own pending choice or effect on the stack: the
    # line search's "only" and "lethal" claims, ALL-IN and the roles they force are
    # qualified while any of them could change the outcome. The casts only with the
    # search's facts in use (its fallbacks keep today's greedy facts); the pending check
    # reads only the stack, so it applies whenever the search is switched on, even when
    # the search failed or was cut short.
    pending: list[str] = []
    unmodelled: list[str] = []  # castable on T or T+1
    unmodelled_first: list[str] = []  # castable before their next attack
    if _line_search_enabled():
        try:
            pending = _our_pending(state, model)
        except Exception as error:
            logger.debug("pending check failed: %s", error, exc_info=True)
    if found is not None:
        try:
            unmodelled, unmodelled_first = _unmodelled_castable(model, found, lookahead)
        except Exception as error:
            logger.debug("unmodelled checks failed: %s", error, exc_info=True)
    ours_pending = [f"our pending {name}" for name in pending]
    choice_caveats = list(getattr(search, "choice_caveats", ())) if search is not None else []
    unknowns.extend(choice_caveats)
    if choice_caveats:
        # Legal continuation alternatives are retained, but their material
        # policy is not a proof that every victim/block choice loses a race.
        # Keep the advisory lines; do not turn them into concede/forced-race facts.
        dead_in = dead_in_greedy = our_clock = their_clock = None
        lethal_next_turn = opp_lethal_on_board = False
        race, race_detail = "unknown", "bounded public sacrifice choices"
    caveat = ", ".join([*unmodelled, *ours_pending, *choice_caveats])
    first_caveat = ", ".join([*unmodelled_first, *ours_pending, *choice_caveats])
    pending_note = f" — before our pending {', '.join(pending)} resolves" if pending else ""

    # --- advantages ----------------------------------------------------------
    their_hand = _opponent_hand(state)
    card_advantage = None if their_hand is None else len(hand) - their_hand
    our_nonland = sum(1 for c in our_permanents if not _is_land(c))
    their_nonland = sum(1 for c in battlefield if _controller(c) == opponent and not _is_land(c))
    board_advantage = our_nonland - their_nonland
    deck_curve = _deck_curve(state)

    # --- alternate win conditions (ledger #221) -------------------------------
    # Their mill clock against our library: an engine on board or observed Mill
    # transfers out of our library (decking_clock). Never raises.
    try:
        from arenamcp.decking_clock import decking_threat
        from arenamcp.decking_clock import role_note as decking_role_note

        decking = decking_threat(state)
    except Exception as error:
        logger.debug("decking clock failed: %s", error, exc_info=True)
        decking, decking_role_note = None, (lambda threat, our_clock: "")

    from arenamcp.poison_clock import poison_threat

    poison = poison_threat(state)
    oracle_threat = oracle_stack_threat(state)
    if oracle_threat is not None and not oracle_threat.is_active and oracle_threat.summary:
        unknowns.append(oracle_threat.summary)
    our_power = sum(b["power"] for b in ours)
    their_power = sum(b["power"] for b in theirs)

    # --- flags ---------------------------------------------------------------
    flags: list[str] = []
    if oracle_threat is not None and oracle_threat.is_active:
        oracle_flag = oracle_threat.flag()
        if oracle_flag:
            flags.append(oracle_flag)
    leaf = getattr(best, "_leaf", None)
    alternate_loss = bool(
        leaf is not None
        and leaf.dead_at is not None
        and leaf.our_life > 0
        and (leaf.our_loss.lost or leaf.our_loss.draw_loses)
    )
    if alternate_loss:
        cause = "POISON" if leaf.our_loss.lost else "FAILED DRAW"
        flags.append(
            f"LOSS BY {cause} ON T{leaf.dead_turn} in the best modeled line; life gain does not stop it"
        )
    if poison and poison.urgent:
        flags.append("POISON LOSS RISK — life total and combat-only survival lines cannot rule it out")
    # An assembled drain loop (Vito + Exquisite Blood, 2026-10-11) kills on the
    # next life change whatever the combat math says: it leads the flags.
    try:
        from arenamcp.drain_loop import facts_flag

        loop_flag = facts_flag(state)
    except Exception as error:
        logger.debug("drain-loop flag failed: %s", error, exc_info=True)
        loop_flag = ""
    if loop_flag:
        flags.append(loop_flag)
    if lethal_now:
        flags.append(
            f"LETHAL AVAILABLE NOW ({opp_life - our_lives[0]} through their blocks vs {opp_life} life)"
        )
    elif lethal_next_turn:
        flags.append("LETHAL AVAILABLE NEXT TURN on board if nothing changes")
    if opp_lethal_on_board:
        flags.append(
            f"OPPONENT HAS LETHAL ON BOARD ({our_life - their_lives[0]} through our best blocks vs {our_life} life)"
        )
    # A hard cutoff leaves the greedy deployment in lookahead. Its loss cannot
    # force an attack while the current turn still offers plays to compare.
    unchecked_defenses = False
    if search is not None and search.truncated and model.our_attack_pending and our_power and dead_in == 1:
        from arenamcp.sneak import sneak_casts

        # Greedy does not evaluate Sneak. An incomplete search cannot rule out
        # alternate payments, including mana from a creature we keep home.
        unchecked_defenses = bool((lookahead and lookahead[0].castable) or sneak_casts(state))
    if dead_in is not None and dead_in <= 2 and not alternate_loss:
        saved = their_clock is not None and dead_in > their_clock
        # Casts the search can't value may be the play that saves us (for their next attack,
        # only those castable before it); a pending choice of ours (a 'gain 4 life' mode)
        # resolves before their attack.
        names = unmodelled_first if dead_in == 1 else unmodelled
        unsure = (f" (not modelled: {', '.join(names)})" if names else "") + pending_note
        if dead_in == 1 and unchecked_defenses:
            flags.append(
                f"The greedy line dies next attack. Search stopped before ruling out other plays{unsure}."
            )
        elif dead_in == 1:
            plays = "our best modelled plays" if names else "our best castable plays"
            flags.append(f"DEAD NEXT ATTACK even after {plays}{unsure}")
        else:
            flags.append(
                "DEAD IN 2 TURNS UNLESS WE STABILIZE"
                + (" (our castable blockers buy one turn)" if saved else "")
                + unsure
            )
    elif their_clock is not None and their_clock <= 2 and dead_in is None:
        flags.append(f"their board kills us in {their_clock} but our castable plays stabilize")
    # Nothing to lose: dead next attack even after our best castable plays,
    # by a clear margin or to evasion we cannot block. Requires the facts to be
    # unambiguous, since an all-in attack throws away blockers.
    through = our_life - their_lives[0] if their_lives else 0
    evasive = 0 if our_air else sum(b["power"] for b in theirs if _flying(b))
    # Their drain engines before that attack hit us whatever we block, like evasion (ledger #197,
    # match 45de8f40 T19: The Scarab God's 7 at their upkeep against our 6; we held 36 power home).
    drain_engines = their_clock_engines(model)
    drained = (
        drain_engines.static_drain + sum(b.get("_drain") or 0 for b in theirs)
        if drain_engines is not None and drain_engines.drain_first
        else 0
    )
    # Dead to their next attack whatever we do: every T step of an exact search
    # dies there (exact_first_attack needs a complete root, and all_dead_at_first
    # reads only root nodes, so a T+1 cut short by the soft budget doesn't
    # matter); otherwise the greedy line's verdict. A searched line that survives
    # their first attack disproves it either way (the greedy line can't see what
    # the search models, such as an enters trigger's life gain).
    if found is not None and (dead_in is None or dead_in > 1):
        dead_first = False
    elif found is not None and found.exact_first_attack:
        dead_first = found.all_dead_at_first
    elif found is not None and drained >= our_life:
        dead_first = True  # their drain alone kills us before that attack: no block changes it (#197)
    else:
        dead_first = dead_in_greedy == 1
    # Our own pending choice (a 'gain 4 life' mode on the stack) resolves before their attack,
    # and a cast the search can't value (a fog, an aura) may be castable before it: "no
    # defensive line survives" is not established while either is.
    all_in = bool(
        opp_lethal_on_board
        and dead_first
        and not unchecked_defenses
        and not lethal_now
        and our_power > 0
        and (through >= our_life + 2 or evasive + drained >= our_life)
        and not pending
        and not unmodelled_first
    )
    if all_in:
        flags.append(
            "ALL-IN: no defensive line survives their next attack — attack with everything; "
            "holding back blockers changes nothing"
        )
    if found is not None and best is not None and not found.dead_now:
        unsure = f"not modelled: {caveat}"
        if found.only_survivor:
            flags.append(
                f"BEST MODELLED LINE (the other modelled lines die; {unsure}): {best_text}"
                if caveat
                else f"ONLY SURVIVING LINE: {best_text}"
            )
        elif getattr(found, "greedy_dies", False):
            flags.append(
                f"GREEDY LINE DIES; BEST MODELLED LINE ({unsure}): {best_text}"
                if caveat
                else f"GREEDY LINE DIES; BEST SURVIVING LINE: {best_text}"
            )
        elif opp_lethal_on_board and found.only_first_attack_survivor:
            flags.append(
                f"BEST MODELLED LINE THROUGH THEIR NEXT ATTACK (not modelled: {first_caveat}): {best_text}"
                if first_caveat
                else f"ONLY LINE THAT SURVIVES THEIR NEXT ATTACK: {best_text}"
            )
        if _wins_by_next_turn(best) and not lethal_now:
            # A win the search found stands whatever the casts it can't value do (they are
            # ours to cast or not): named, since one of them may win sooner.
            flags.append(f"LETHAL LINE: {best_text}" + (f" ({unsure})" if caveat else ""))
    # Ledger #177 / #180 (c0af235f): their life-threshold anthem (Righteous Valkyrie: "1 damage
    # switches off ...") and their "draw if you didn't attack" permanent (Faramir).
    try:
        from arenamcp.line_search_moves import hold_punishers, life_anthem_facts

        flags.extend(life_anthem_facts(model))
        punished = hold_punishers(model)[1]
        if punished:
            flags.append(punished)
    except Exception as error:
        logger.debug("anthem / punisher facts failed: %s", error, exc_info=True)
    if decking is not None and decking.turns is not None and decking.turns <= 2:
        names = ", ".join(decking.engines[:2]) or "their mill engine"
        flags.append(f"DECKING IN ~{decking.turns} TURNS — remove {names} or win before it fires")

    # Infer on-the-draw early-game posture + low-life shock-land preservation flag.
    turn_num = int((state.get("turn") or {}).get("turn_number") or 0)
    active_seat = (state.get("turn") or {}).get("active_player")
    on_play_raw = state.get("on_play")
    if isinstance(on_play_raw, bool):
        on_draw = not on_play_raw
    elif 1 <= turn_num <= 8 and model.local is not None and isinstance(active_seat, int):
        # MTGA GRE turn numbers alternate odd (on-play player's turns 1, 3, 5, 7)
        # and even (on-draw player's turns 2, 4, 6, 8).
        on_draw = (active_seat != model.local) if (turn_num % 2 == 1) else (active_seat == model.local)
    else:
        on_draw = False

    if our_life <= 12 and not lethal_now and model.our_turn and model.land_drop_available:
        shock_re = re.compile(
            r"you may pay 2 life\.?\s*if you don't,\s*[^.\n]*enters?(?: the battlefield)? tapped",
            re.IGNORECASE,
        )
        shock_names = [
            name
            for c in (state.get("hand") or ())
            if isinstance(c, dict)
            and (name := str(c.get("name") or "").strip())
            and "land" in str(c.get("type_line") or c.get("card_types") or "").lower()
            and shock_re.search(str(c.get("oracle_text") or ""))
        ]
        if shock_names:
            flags.append(
                f"LOW LIFE ({our_life}): enter shock land ({shock_names[0]}) tapped unless paying 2 life unlocks lethal or survival."
            )

    # --- role ----------------------------------------------------------------
    role, reason = _role(
        all_in=all_in,
        lethal_now=lethal_now,
        opp_lethal=opp_lethal_on_board,
        dead_in=dead_in,
        race=race,
        our_clock=our_clock,
        their_clock=their_clock,
        our_power=our_power,
        their_power=their_power,
        ours=len(ours),
        theirs=len(theirs),
        our_life=our_life,
        opp_life=opp_life,
        our_lives=our_lives,
        their_lives=their_lives,
        card_advantage=card_advantage,
        deck_curve=deck_curve,
        lookahead=lookahead,
        best_line=best,
        line_text=best_text,
        evasive_clock=bool(getattr(clocks, "evasive_clock", False)),
        walkers=_their_walkers(battlefield, opponent),
        our_walkers=_their_walkers(battlefield, model.local),  # (the same listing, our side)
        # "Only" claims force no role while a cast or pending effect they can't see could change them.
        only_survivor=bool(found and found.only_survivor) and not caveat,
        greedy_dies=bool(found and getattr(found, "greedy_dies", False)) and not caveat,
        only_first_attack_survivor=bool(found and found.only_first_attack_survivor),
        race_term=race_term,
        caveat=first_caveat,
        on_draw=on_draw,
        turn_number=turn_num,
    )
    posture = found.posture if found is not None else ""
    posture_reason = found.posture_reason if found is not None else ""
    if posture in ("attack", "hold") and posture_reason:
        reason = f"{reason}; {posture_reason}"
    reason += pending_note
    deck_note = decking_role_note(decking, our_clock)
    if deck_note:
        reason = f"{reason}; {deck_note}"

    if poison:
        poison_note = poison.role_note(our_clock)
        if poison_note:
            if not lethal_now:
                role = ROLE_CONTROL
            reason = f"{reason}; {poison_note}"

    if alternate_loss:
        role = ROLE_CONTROL
        reason = f"{best.outcome_text()} in the best modeled line — stop the poison/mill source or win first"

    if oracle_threat is not None and oracle_threat.is_active:
        if not lethal_now:
            role = ROLE_CONTROL
        reason = oracle_threat.summary

    commander: list[str] = []
    if model.commanders:
        try:
            commander = _commander_facts(model, lookahead, found)
        except Exception as error:
            logger.debug("commander facts failed: %s", error, exc_info=True)

    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    library = _int(zones.get("library_count", state.get("library_count")))
    if zones.get("library_count_source", state.get("library_count_source")) == "unknown":
        library = None

    own_bf_cards = [c for c in battlefield if isinstance(c, dict) and _controller(c) == model.local]
    devotion_map, devotion_fact, library_threshold_fact = _devotion_and_library_facts(
        state,
        local_seat=model.local,
        own_battlefield=own_bf_cards,
        hand=hand,
        library_count=library,
    )

    result = BoardAssessment(
        turn=turn,
        our_turn=our_turn,
        phase=phase,
        our_life=our_life,
        opp_life=opp_life,
        our_creatures=len(ours),
        their_creatures=len(theirs),
        our_power=our_power,
        their_power=their_power,
        our_hand=len(hand),
        their_hand=their_hand,
        our_lands=our_lands,
        their_lands=their_lands,
        lands_in_hand=len(hand_lands),
        land_drop_available=land_drop_available,
        colors="".join(sorted(c for c in colors_all if c != "C")),
        missing_colors="".join(missing),
        our_clock=our_clock,
        their_clock=their_clock,
        race=race,
        race_detail=race_detail,
        role=role,
        role_reason=reason,
        lethal_now=lethal_now,
        lethal_next_turn=lethal_next_turn,
        opp_lethal_on_board=opp_lethal_on_board,
        all_in=all_in,
        dead_in=dead_in,
        our_life_now_attack=now_life,
        card_advantage=card_advantage,
        board_advantage=board_advantage,
        deck_curve=deck_curve,
        flags=flags,
        threats=threats,
        lookahead=lookahead,
        unknowns=unknowns,
        unknown_bodies=model.unknown_bodies,
        library_count=library,
        decking_turns=decking.turns if decking is not None else None,
        mill_rate=decking.rate if decking is not None else None,
        mill_engines=list(decking.engines) if decking is not None else [],
        milled_recent=decking.milled_recent if decking is not None else 0,
        opponent_library_count=_opponent_library_count(state, opponent),
        decking_fact=decking.fact() if decking is not None else "",
        poison_fact=poison.fact() if poison is not None else "",
        poison_turns=poison.turns if poison is not None else None,
        poison_urgent=bool(poison and poison.urgent),
        devotion=devotion_map,
        devotion_fact=devotion_fact,
        library_threshold_fact=library_threshold_fact,
        oracle_stack_threat=oracle_threat,
        oracle_stack_fact=oracle_threat.fact() if oracle_threat is not None else "",
        line_search=search,
        lines=list(found.lines) if found is not None else [],
        posture=posture,
        posture_reason=posture_reason,
        dead_in_greedy=dead_in_greedy,
        search_stats=search.stats() if search is not None else {},
        unmodelled=unmodelled,
        pending=pending,
        commander=commander,
        their_clock_racing=getattr(clocks, "their_clock_racing", their_clock),
        their_next_attack=getattr(clocks, "their_next", None),
        clock_unmodelled=list(getattr(clocks, "unmodelled", ()) or ()),
        opponent_clock_unmodelled=list(getattr(clocks, "opponent_unmodelled", ()) or ()),
        clock_engines=list(getattr(clocks, "engines", ()) or ()),
    )
    result.elapsed_ms = (time.perf_counter() - started) * 1000
    return result


_DEVOTION_COLOR_WORD_RE = re.compile(
    r"\bdevotion to (white|blue|black|red|green)(?:\s+and\s+(white|blue|black|red|green))?\b",
    re.I,
)
_DEVOTION_ANY_RE = re.compile(
    r"\bdevotion to (?:that|the chosen) colou?r\b|\bdevotion to each\b",
    re.I,
)
_DEVOTION_WORD_TO_LETTER = {
    "white": "W",
    "blue": "U",
    "black": "B",
    "red": "R",
    "green": "G",
}


def _devotion_and_library_facts(
    state: dict,
    *,
    local_seat: int | None,
    own_battlefield: list[dict],
    hand: list[dict],
    library_count: int | None,
) -> tuple[dict[str, int], str, str]:
    """Oracle-gated devotion totals and library-vs-starting-deck threshold facts.

    Returns ``({}, '', '')`` unless one of our visible cards (battlefield, hand,
    graveyard, or command zone) references devotion or a library-vs-starting-deck
    comparison, keeping unrelated games completely free of extra prompt lines.
    """
    visible: list[dict] = list(own_battlefield) + [c for c in hand if isinstance(c, dict)]
    for zone_name in ("graveyard", "command", "stack"):
        zone_cards = state.get(zone_name)
        if not isinstance(zone_cards, (list, tuple)):
            continue
        for card in zone_cards:
            if not isinstance(card, dict):
                continue
            owner = card.get("owner_seat_id") or card.get("controller_seat_id")
            if local_seat is not None and owner is not None and owner != local_seat:
                continue
            visible.append(card)

    wanted_colors: list[str] = []
    any_devotion = False
    wants_starting_deck = False
    for card in visible:
        text = str(card.get("oracle_text") or "")
        if not text:
            continue
        low = text.lower()
        if "devotion" in low:
            for match in _DEVOTION_COLOR_WORD_RE.finditer(low):
                for grp in (match.group(1), match.group(2)):
                    if not grp:
                        continue
                    letter = _DEVOTION_WORD_TO_LETTER[grp]
                    if letter not in wanted_colors:
                        wanted_colors.append(letter)
            if _DEVOTION_ANY_RE.search(low):
                any_devotion = True
        if "starting deck" in low and "library" in low:
            wants_starting_deck = True

    devotion_map: dict[str, int] = {}
    devotion_fact = ""
    if wanted_colors or any_devotion:
        from arenamcp.mana_potential import devotion_by_color

        devotion_map = devotion_by_color(own_battlefield)
        if any_devotion:
            ordered_colors = [
                c for c, v in sorted(devotion_map.items(), key=lambda kv: (-kv[1], kv[0])) if v > 0
            ]
            for c in wanted_colors:
                if c not in ordered_colors:
                    ordered_colors.append(c)
        else:
            ordered_colors = wanted_colors
        if ordered_colors:
            devotion_fact = "devotion " + ", ".join(f"{c}={devotion_map[c]}" for c in ordered_colors)
        else:
            devotion_fact = "devotion 0"

    library_threshold_fact = ""
    if wants_starting_deck and isinstance(library_count, int) and not isinstance(library_count, bool):
        starting_size = _int(state.get("starting_deck_size"))
        if not starting_size:
            deck_cards = state.get("deck_cards") or []
            if isinstance(deck_cards, list) and len(deck_cards) >= 40:
                cmd_ids = state.get("commander_grp_ids") or []
                extra_cmd = (
                    len(cmd_ids)
                    if isinstance(cmd_ids, list) and cmd_ids and len(deck_cards) in (59, 99)
                    else 0
                )
                starting_size = len(deck_cards) + extra_cmd
        if starting_size and starting_size > 0:
            if library_count > starting_size:
                library_threshold_fact = (
                    f"library {library_count} vs starting {starting_size} "
                    f"(exceeds by {library_count - starting_size})"
                )
            else:
                need = starting_size - library_count + 1
                library_threshold_fact = (
                    f"library {library_count} vs starting {starting_size} (need +{need} to exceed)"
                )
    return devotion_map, devotion_fact, library_threshold_fact


def _their_walkers(battlefield: list[dict], opponent: int | None) -> str:
    """'Kaito, Cunning Infiltrator (loyalty 4), ...' for the opponent's planeswalkers, '' without one."""
    found = [
        f"{_name(card)} (loyalty {loyal})"
        for card in battlefield
        if isinstance(card, dict)
        and _controller(card) == opponent
        and "planeswalker" in _types(card)
        and (loyal := loyalty(card)) is not None
    ]
    return ", ".join(found)


def _commander_facts(model: Any, lookahead: list[TurnProjection], search: Any) -> list[str]:
    """One fact per commander of ours in the command zone; [] outside commander games.

    Its cost now, tax included (Arena's own when the snapshot has its cast
    action; an unknown tax is called that), when it is castable (now at
    instant speed on their turn, else the first lookahead turn that can pay
    for it), when the best line (or, without the search, the board-math
    projection) casts it, and what its cast does that the search can't value.
    """
    from arenamcp.line_search_moves import hand_info, unmodelled_effect

    best = search.best if search is not None else None
    facts: list[str] = []
    for commander in getattr(model, "commanders", ()):
        name = commander.name
        if commander.blocked_by:
            facts.append(
                f"{name}: cannot cast from command while "
                + ", ".join(commander.blocked_by)
                + " restricts casting outside the hand; remove the restriction before casting"
            )
            continue
        if not commander.cost:
            facts.append(
                f"{name}: cost unknown (no card data, no cast action from Arena) — judge it yourself"
            )
            continue
        plural = "s" if commander.casts != 1 else ""
        if commander.casts is None:
            cost = f"{commander.cost} now" if commander.from_action else f"{commander.cost} + unknown tax"
        elif commander.casts:
            cost = (
                f"{commander.cost} now ({{{commander.tax}}} tax for {commander.casts} previous cast{plural})"
            )
        else:
            cost = f"{commander.cost} now (no tax yet)"
        parts = [f"{name} {cost}"]
        spell = next((s for s in model.spells if s.zone == "command" and s.name == name), None)
        flash_now = (
            spell is not None
            and not spell.uncastable
            and not spell.zone_blocked
            and not model.our_turn
            and bool(hand_info(spell.card).instant_speed)
            and spell.mana_value <= len(model.sources_now)
            and _pip_matching(spell.pips, list(model.sources_now))
        )
        when = next((k for k, row in enumerate(lookahead) if name in row.castable), None)
        if flash_now:
            parts.append("castable now at instant speed")
        elif when == 0:
            parts.append(
                "castable this turn"
                if model.our_turn
                else f"castable on our next turn (T{lookahead[0].turn})"
            )
        elif when is not None:
            parts.append(f"castable from T{lookahead[when].turn}")
        elif lookahead:
            parts.append(f"not castable by T{lookahead[-1].turn} ({commander.mana_value} mana needed)")
        if best is not None:
            cast = next((f"casts it on T{s.turn}" for s in best.steps if name in s.casts), "")
            cast = cast or next((f"flashes it in on T{s.turn + 1}" for s in best.steps if name in s.held), "")
            leaf = getattr(best, "_leaf", None)
            if not cast and spell is not None and leaf is not None and model.their_attack_pending:
                spells = getattr(getattr(search, "_search", None), "spells", None) or []
                index = next((h.index for h in spells if h.spell.zone == "command" and h.name == name), None)
                if index is not None and index not in leaf.hand:
                    cast = "flashes it in against their attack now"
            if cast or flash_now or when is not None:
                parts.append(f"the best line {cast}" if cast else "the best line does not cast it")
        elif when is not None:
            cast_at = next((row.turn for row in lookahead if name in row.casts), None)
            parts.append(
                f"the board-math projection casts it on T{cast_at}"
                if cast_at
                else "the board-math projection does not cast it"
            )
        why = unmodelled_effect(spell.card, search) if spell is not None else ""
        if why:
            parts.append(f"not modelled: {why} — weigh that yourself")
        facts.append("; ".join(parts))
    return facts


def _wins_by_next_turn(line: Any) -> bool:
    """The line kills them with our attack at T or T+1."""
    return line is not None and line.outcome == "win" and line.win_at is not None and line.win_at <= 2


def _unmodelled_castable(
    model: Any, search: Any, lookahead: list[TurnProjection]
) -> tuple[list[str], list[str]]:
    """Hand spells whose effect the line search can't value, by name: (castable on T or T+1,
    castable before their next attack).

    ``line_search_moves.unmodelled_effect``: an aura, a fog, a planeswalker,
    tokens it can't read, an attack trigger, an X spell that touches the
    board or life totals (X card flow and counterspells change nothing it
    values). A combat trick counts only with a creature of ours to pump (on
    the battlefield, or castable on T). Before their next attack: on our
    turn (or theirs, after their attack), what T can cast; while their attack
    is still to come this turn, only instants payable from our untapped mana.
    Our commanders in the command zone are spells like the hand's; one whose
    cost is unknown (``BoardModel.commanders``) counts as castable now.
    """
    from arenamcp.line_search_moves import hand_info, unmodelled_effect

    rows = lookahead[:2]

    def payable(spell: _Spell, mana: int, sources: Any = None, colors: str = "") -> bool:
        if spell.zone_blocked:
            return False
        need = spell.mana_value + (1 if spell.has_x else 0)  # X = 1 at least to do anything
        if need > mana:
            return False
        if sources is not None:
            return not spell.pips or _pip_matching(spell.pips, list(sources))
        return all(pip & (set(colors) | {"C"}) for pip in spell.pips)

    creature_on_t = bool(rows) and any(
        s.role == "creature" and s.name in rows[0].castable for s in model.spells
    )
    found: list[str] = []
    first: list[str] = []
    for spell in model.spells:
        if spell.uncastable or spell.name in found:
            continue
        why = unmodelled_effect(spell.card, search)
        if not why or (why == "a combat trick" and not (model.ours or creature_on_t)):
            continue
        turns = [
            k
            for k, row in enumerate(rows)
            if (payable(spell, row.mana, colors=row.colors) if spell.has_x else spell.name in row.castable)
        ]
        if not turns:
            continue
        found.append(spell.name)
        instant = bool(hand_info(spell.card).instant_speed)
        if model.their_attack_pending:
            before = instant and payable(spell, len(model.sources_now), model.sources_now)
        else:
            before = 0 in turns and (instant or not model.t_instant_only)
        if before:
            first.append(spell.name)
    # Our commander whose cost is unknown is never cast in a line: it may be castable now.
    for commander in getattr(model, "commanders", ()):
        if commander.blocked_by or commander.cost or commander.name in found:
            continue
        found.append(commander.name)
        instant = bool(hand_info(commander.card).instant_speed)
        if instant if model.their_attack_pending else (instant or not model.t_instant_only):
            first.append(commander.name)
    return found, first


def _our_pending(state: dict, model: Any) -> list[str]:
    """Our own spells and abilities on the stack whose choice or effect the board facts don't count.

    A 'choose one' trigger or spell with a mode that changes the board or
    life totals ("Archive Arbiter trigger (choose one)"; a draw-or-scry
    charm is not listed); one that removes a creature, gains life, makes
    creature tokens or damages the opponent; any other effect the line
    search can't value (a fog, a tap-down, an aura: ``unmodelled_effect``)
    that is not card flow. A creature spell's body is already counted: only
    its own enters trigger is. The facts read the board before any of them
    resolves, except a damage spell whose whole effect the line search
    resolves at its root (``play_safety.our_stack_damage``'s ``settled``,
    ledger #122): it is not listed.
    """
    from arenamcp.line_search_moves import bullets, card_flow, classify, token_specs, unmodelled_effect
    from arenamcp.play_safety import our_stack_damage

    settled = our_stack_damage(state).settled
    cards: dict[int, dict] = {}
    for zone in ("battlefield", "graveyard", "exile", "hand", "command"):
        for card in state.get(zone) or []:
            if isinstance(card, dict) and _int(card.get("instance_id")) is not None:
                cards[_int(card.get("instance_id"))] = card
    found: list[str] = []
    for obj in state.get("stack") or []:
        if not isinstance(obj, dict) or _controller(obj) != model.local:
            continue
        if obj.get("instance_id") in settled:
            continue
        ability = "ability" in str(obj.get("object_kind") or obj.get("type_line") or "").lower()
        parent = cards.get(_int(obj.get("parent_instance_id"))) if ability else None
        name = _name(parent) if parent else ("our ability" if ability else _name(obj))
        label = f"{name} trigger" if parent else name
        text = str(obj.get("oracle_text") or "")
        modes = bullets(text)
        if modes and any(classify(name, mode)[0] != "other" or not card_flow(mode.lower()) for mode in modes):
            found.append(f"{label} (choose one)")
            continue
        pseudo = {
            "name": name,
            "oracle_text": text,
            "type_line": "" if ability else obj.get("type_line") or "",
            "card_types": [] if ability else obj.get("card_types") or [],
        }
        cast = _cast_text(pseudo)
        if (
            removal_reach(pseudo) is not None
            or _LIFEGAIN.search(cast)
            or token_specs(cast) != []
            or any(face_damage(pseudo))
        ):
            found.append(label)
        elif _is_creature(pseudo):
            # Its body is counted; its own enters trigger (``_cast_text``) is not.
            effect = "\n".join(
                line for line in cast.splitlines() if not line.startswith("as an additional cost")
            )
            if effect.strip() and not card_flow(effect):
                found.append(label)
        elif unmodelled_effect(pseudo) and not card_flow(cast):
            found.append(label)
    return found


def _opponent_hand(state: dict) -> int | None:
    """Opponent hand size when the snapshot knows it (None otherwise)."""
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    for value in (state.get("opponent_hand_count"), zones.get("opponent_hand_count")):
        count = _int(value)
        if count is not None:
            return max(0, count)
    return None


def _deck_curve(state: dict) -> float | None:
    catalog = state.get("deck_catalog")
    deck = [g for g in state.get("deck_cards") or [] if isinstance(g, int)]
    if not isinstance(catalog, dict) or not deck:
        return None
    values = []
    for grp_id in deck:
        info = catalog.get(grp_id) or catalog.get(str(grp_id)) or {}
        if "land" in str(info.get("type_line") or "").lower():
            continue
        cmc = info.get("cmc")
        try:
            values.append(float(cmc))
        except (TypeError, ValueError):
            continue
    return sum(values) / len(values) if values else None


def _room_door_threats(card: dict) -> list[tuple[str, int, int, int, tuple[str, ...], str]]:
    """The tokens a Room's locked doors promise (#112): [(door label, count, P/T, keywords, name)].

    "When you unlock this door, create ..." hides a creature behind an enchantment
    the board shows as inert. Each face's own text decides (``related_faces``;
    mtgadb has no '---' separator to split on), so an unlocked half is never named
    locked; without faces the card's own text is scanned but only ever labelled a
    generic "door". Empty once the promised token has been seen — gamestate marks
    the Room ``door_token_seen`` from game events when the token appears (sticky,
    so a Demon that later dies stays spent).
    """
    if card.get("door_token_seen"):
        return []
    from arenamcp.line_search_moves import token_specs

    def scan(text: str, label: str | None) -> list[tuple[str, int, int, int, tuple[str, ...], str]]:
        out: list[tuple[str, int, int, int, tuple[str, ...], str]] = []
        for raw_line in (text or "").splitlines():
            low = raw_line.lower()
            idx = low.find("when you unlock this door")
            if idx < 0:
                continue
            for count, power, toughness, keywords, tok_name in token_specs(low[idx:]) or []:
                out.append((label or "door", count, power, toughness, keywords, tok_name))
        return out

    found: list[tuple[str, int, int, int, tuple[str, ...], str]] = []
    for face in card.get("related_faces") or []:
        found.extend(scan(str(face.get("oracle_text") or ""), str(face.get("name") or "") or None))
    if not found:
        found.extend(scan(str(card.get("oracle_text") or ""), None))
    return found


def _threats(
    battlefield: list[dict],
    opponent: int | None,
    theirs: list[dict],
    our_air: bool,
    our_count: int,
    *,
    limit: int | None = 5,
    engines: Any = None,
) -> list[Threat]:
    """The opponent's most dangerous permanents, best first (the top ``limit``; None: all).

    A drain engine (``engine_role``: Biotech Specialist's 2 damage a sacrificed artifact) and a
    creature that grows every turn of theirs (Ravenhill Flock on their draws) rank by what they do
    each turn, not only their body (ledger #132, #143); ``engines`` (``BoardModel.engines``) reads
    their noncreature drains.
    """
    threats: list[Threat] = []
    for body in theirs:
        score = float(body["power"]) + 0.3 * body["toughness"]
        why = [f"{body['power']}/{body['toughness']}"]
        drain, growth = body.get("_drain") or 0, body.get("_growth") or 0
        if drain:
            score += 1.5 * drain
            why.append(f"drain engine: ~{drain} damage to us each turn of theirs")
        if growth:
            score += growth
            why.append(f"grows +{growth}/+{growth} each turn of theirs")
        tokens = body.get("_tokens") or 0
        if tokens:
            power, toughness = body.get("_token_pt") or (1, 1)
            score += body.get("_token_value") or 0
            why.append(f"token engine: ~{tokens} {power}/{toughness} tokens each turn of theirs (must-kill)")
        atk_toks = body.get("_atk_tokens") or ()
        if atk_toks:
            score += 1.5 * sum(tok.count * max(1, tok.power) for tok in atk_toks)
            tok_desc = ", ".join(f"{tok.count} {tok.power}/{tok.toughness}" for tok in atk_toks)
            why.append(f"attack trigger: creates {tok_desc} attacking token(s)")
        atk_dmgs = body.get("_atk_damage") or ()
        if atk_dmgs:
            bid = body.get("instance_id")
            isolated = [
                {**b, "_atk_team_damage": ()}
                if b.get("instance_id") == bid
                else {**b, "_atk_damage": (), "_atk_team_damage": ()}
                for b in attack_bodies(theirs)
            ]
            stripped_side = [{**c, "_atk_damage": (), "_atk_team_damage": ()} for c in theirs]
            est_dmg, _ = attack_trigger_drain(isolated, side_creatures=stripped_side)
            if est_dmg > 0:
                score += 1.5 * est_dmg
                why.append(f"attack trigger: ~{est_dmg} direct damage")
        if body["_unblockable"]:
            score += body["power"] * 1.0
            why.append("can't be blocked")
        elif _flying(body) and not our_air:
            score += body["power"] * 0.8 + 1
            why.append("flying, we have no flyer/reach")
        elif _flying(body):
            why.append("flying")
        for keyword, bonus in (
            ("trample", 1.0),
            ("deathtouch", 2.0),
            ("lifelink", 1.0),
            ("double strike", 2.0),
        ):
            if has_combat_keyword(body, keyword):
                score += bonus
                why.append(keyword)
        if has_combat_keyword(body, "menace") and our_count < 2:
            score += 1
            why.append("menace")
        roles = combat_resource_roles(body["_card"])
        if roles:
            score += 2 * len(roles)
            why.append(" + ".join(roles))
        threats.append(Threat(body["name"], body["instance_id"], score, ", ".join(why)))
    for card in battlefield:
        if _controller(card) != opponent or _is_creature(card) or _is_land(card):
            continue
        text = _text(card)
        roles = combat_resource_roles(card)
        why = []
        score = 0.0
        if "planeswalker" in _types(card):
            loyal = loyalty(card)
            score += 4 + (loyal or 0) * 0.5
            why.append(f"planeswalker{f' (loyalty {loyal})' if loyal is not None else ''}")
        if "token production" in roles or re.search(r"create a token that's a copy", text):
            score += 5
            why.append("adds attackers each turn (token/copy engine)")
        if "card draw" in roles:
            score += 2
            why.append("card advantage engine")
        if re.search(r"creatures you control (?:get|have)\b", text):
            score += 3
            why.append("anthem/keyword grant")
        drain = engines.body_drain(card) if engines is not None else 0
        if drain:
            score += 2 + 1.5 * drain
            why.append(f"drain engine: ~{drain} damage to us each turn of theirs")
        tokens, power, toughness = engines.body_tokens(card) if engines is not None else (0, 0, 0)
        if tokens:
            from arenamcp.board_model import token_value

            score += token_value(tokens, power, toughness)
            why.append(f"~{tokens} {power}/{toughness} tokens each turn of theirs")
        if engines is not None and engines.outlet:
            from arenamcp.line_search_moves import sac_outlet

            outlet = sac_outlet(card)
            if outlet:
                reach = outlet * len(theirs)
                score += 2 + reach
                why.append(
                    f"sacrifice outlet: {outlet} damage a creature they sacrifice (~{reach} reach now)"
                )
        elif re.search(r"deals? \d+ damage to each opponent|each opponent loses \d+ life", text):
            score += 2
            why.append("direct damage")
        # #112: a locked Room door hides the creature it promises until gamestate
        # marks the token seen (on the board or dead — the record is sticky).
        for door_label, count, tok_power, tok_toughness, kw, tok_name in _room_door_threats(card):
            flying_bonus = tok_power * 0.8 + 1 if "flying" in kw and not our_air else 0
            score += count * (float(tok_power) + 0.3 * tok_toughness + flying_bonus)
            kw_text = f" {' '.join(kw)}" if kw else ""
            qty = f"{count}x " if count > 1 else ""
            why.append(
                f"locked {door_label}: creates {qty}{tok_power}/{tok_toughness}{kw_text} {tok_name} when unlocked"
            )
        if score:
            threats.append(Threat(_name(card), _int(card.get("instance_id")), score, ", ".join(why)))
    threats.sort(key=lambda t: (-t.score, t.name))
    return threats if limit is None else threats[:limit]


def highest_public_creature_threat(battlefield, candidates, local, opponent):
    """Rank already-qualified public creature bodies with Coach's threat scorer.

    No hand, deck, line-search, or model inputs. Missing effective stats and
    tied scores have no unique highest threat.
    """
    ours = [c for c in battlefield if _controller(c) == local and _is_creature(c)]
    bodies = []
    for card in candidates:
        power = card.get("modified_power", card.get("power"))
        toughness = card.get("modified_toughness", card.get("toughness"))
        if type(power) is not int or type(toughness) is not int or min(power, toughness) <= 0:
            return None
        body = _body({**card, "power": power, "toughness": toughness}, 0, {})
        if body is None:
            return None
        bodies.append(body)
    air = any(_reach_or_flying(c) for c in ours)
    ranked = _threats(battlefield, opponent, bodies, air, len(ours), limit=2)
    if not ranked or (len(ranked) == 2 and ranked[0].score == ranked[1].score):
        return None
    return next((c for c in candidates if c["instance_id"] == ranked[0].instance_id), None)


def _budget_turns(
    our_turn: bool,
    turn: int,
    sources_now: list,
    sources_all: list,
    hand_lands: list[dict],
    land_drop_now: bool,
    our_permanents: list[dict],
) -> list[dict]:
    """Mana sources for T, T+1, T+2 (land drops from hand, one per turn).

    Untapped-entering lands are played first; a land that enters tapped adds
    mana from the following turn. Rocks cast on a turn are added by
    ``_schedule`` for later turns.
    """
    from arenamcp.land_mana import land_colors, mana_source, refresh_sources

    lands = list(hand_lands)
    played: list[SimpleNamespace] = []
    plan = []
    first_turn = turn if our_turn else turn + 1
    board = list(our_permanents)
    for k in range(_LOOKAHEAD_TURNS):
        base = list(sources_now if (k == 0 and our_turn) else sources_all)
        land_name = ""
        new_land = None
        tapped = False
        can_drop = land_drop_now if k == 0 else True
        if can_drop and lands:
            have = {
                c for source in refresh_sources([*sources_all, *played], board) for c in source.produces
            } - {"C"}
            lands.sort(
                key=lambda c: (_enters_tapped(c, board), -len(set(land_colors(c, board)) - have), _name(c))
            )
            card = lands.pop(0)
            land_name = _name(card)
            tapped = _enters_tapped(card, board)
            board.append(card)
            new_land = mana_source(card, board)
        current = refresh_sources(base + played, board)
        if new_land is not None and not tapped:
            current.append(new_land)
        plan.append(
            {
                "turn": first_turn + 2 * k,
                "label": "T" if k == 0 else f"T+{k}",
                "sources": current,
                "land": land_name,
            }
        )
        if new_land is not None:
            played.append(new_land)
    return plan


def _is_instant_nonpermanent(card: dict) -> bool:
    """True when ``card`` is an instant-type non-permanent spell that creates no body."""
    types = _types(card)
    if "instant" not in types or any(perm in types for perm in _PERMANENT_TYPES):
        return False
    from arenamcp.target_effects import resolves_to_creature

    return not resolves_to_creature(card)


def _spell_value(
    spell: _Spell,
    *,
    survival: bool,
    theirs: list[dict],
    ours: list[dict] | tuple = (),
    allow_instant_utility: bool = False,
) -> float:
    card = spell.card
    if has_unmodelled_additional_cost(card):
        return 0.0
    their_air = any(_flying(b) for b in theirs)
    if spell.role == "creature":
        power, toughness = _int(card.get("power")) or 0, _int(card.get("toughness")) or 0
        if survival:
            value = 2 + toughness + 0.5 * power
            if their_air and _reach_or_flying(card):
                value += 2
            if has_combat_keyword(card, "deathtouch"):
                value += 1.5
        else:
            value = 2 + 1.5 * power + 0.5 * toughness
            if has_combat_keyword(card, "flying") or _SELF_UNBLOCKABLE.search(_text(card)):
                value += 2
        if has_combat_keyword(card, "lifelink"):
            value += 1
        return value
    if spell.role in ("removal", "bounce"):
        killable = [b for b in theirs if _kills(spell.card, b, ours=ours)]
        if not killable:
            return 0.0  # no target yet: hold it rather than schedule it
        # The most dangerous target: its power plus its engine role (ledger #132: Biotech
        # Specialist's 2 damage a sacrificed artifact outranks a 2/2's extra power). A
        # death-return creature keeps that engine as an enchantment (#270/#307), so killing
        # it is worth its body only; exile or suppression removes the engine for real.
        threat = max(b["power"] + (0.0 if _keeps_engine(b, card, ours) else engine_role(b)) for b in killable)
        return (3 if spell.role == "removal" else 1) + threat * (1.5 if survival else 1.0)
    if spell.role == "planeswalker":
        return 4.0
    if spell.role == "lifegain":
        match = _LIFEGAIN.search(_text(card))
        return 1 + (int(match.group(1)) / 2 if match and survival else 0)
    if (
        spell.role == "counter"
        or (spell.role == "pump" and _is_instant_nonpermanent(card))
        or (_is_instant_nonpermanent(card) and _PROTECTION_INSTANT.search(_text(card)))
    ):
        return 0.0  # reactive: hold mana for it, don't schedule it
    if (
        spell.role in ("draw", "selection")
        and not survival
        and not allow_instant_utility
        and _is_instant_nonpermanent(card)
    ):
        return 0.0  # hold instant-speed cantrips/selection unless end-step or searched line justifies main-phase cast
    if spell.role == "ramp":
        return 1.5
    if spell.role == "other" and not survival and not _is_creature(card):
        # Damage to each creature they control with none of theirs to kill yet (Tectonic Hazard
        # into an empty board): hold it like removal with no target, unless under a clock
        # (ledger #147, match 1b4af0f9 T6; ``line_search_moves.held_removal_floor``).
        from arenamcp.line_search_moves import _sweep

        sweep = _sweep(_cast_text(card))
        if sweep and not any(b["toughness"] <= sweep for b in theirs):
            return 0.0
    return 1.0


_COLOR_WORDS = {"white": "W", "blue": "U", "black": "B", "red": "R", "green": "G"}
_STAT_LIMIT = re.compile(
    r"\bwith (?P<stat>power|toughness|mana value|converted mana cost) (?P<n>\d+) or (?P<dir>greater|more|less|fewer)\b"
)


def _keyword_set(body: dict) -> set[str]:
    return {str(k).lower() for k in body.get("keywords") or []}


def _untargetable(body: dict) -> bool:
    """Hexproof or shroud on the body (the snapshot's keywords, or a printed keyword line)."""
    if _keyword_set(body) & {"hexproof", "shroud"}:
        return True
    return bool(re.search(r"(?m)^\s*(?:hexproof|shroud)\s*$", _text(body.get("_card") or body)))


# "Lifelink, hexproof from instants" (Elenda, Saint of Dusk), "Protection from red": the
# quality a spell must not have to target (hexproof) or to target and damage (protection) it.
_PROTECTED_FROM = re.compile(r"\b(?P<kind>hexproof|protection) from (?P<what>[a-z ,]+)")


def _spell_traits(card: dict) -> tuple[str, set[str] | None]:
    """(type words, colours or None) of the spell a removal text belongs to.

    A mode's or an enters trigger's text (no type line of its own) carries its
    card's as ``_source_types`` / ``_source_colors`` (``line_search_moves``).
    """
    types = str(card.get("_source_types") or _types(card))
    colors = card.get("_source_colors")
    return types, (set(colors) if colors is not None else _body_colors(card))


def _protected_from(body: dict, card: dict, *, targeted: bool = True, damage: bool = True) -> bool:
    """The body has protection (or, for a ``targeted`` effect, hexproof) from a quality
    ``card`` (the spell) has.

    Match c36db3a3 (2026-10-19): Elenda, Saint of Dusk's "hexproof from
    instants" read as targetable by an all-instant burn hand. A spell whose
    type or colour is unknown counts as having none of them.
    """
    from arenamcp.combat_protection import damage_is_unpreventable, protected_from_source

    # Protection prevents targeting and damage, not untargeted destruction,
    # exile, bounce or -X/-X. Hexproof below only applies to targeting.
    if not targeted and not damage:
        return False
    if not targeted and damage and damage_is_unpreventable(card):
        return False
    if protected_from_source(body, card):
        return True
    text = _text(body.get("_card") or body)
    if " from " not in text:
        return False
    types, colors = _spell_traits(card)
    for line in text.splitlines():
        match = _PROTECTED_FROM.search(line)
        if match is None or re.search(r"\b(?:have|has|gains?|gets?|as long as|if)\b", line[: match.start()]):
            continue  # a grant to others, or a condition: not this body's printed keyword
        if match.group("kind") == "hexproof" and not targeted:
            continue
        for what in re.findall(r"[a-z]+", match.group("what")):
            if what == "everything":
                return True
            if what == "instants" and "instant" in types:
                return True
            if what == "sorceries" and "sorcery" in types:
                return True
            if colors is None:
                continue
            if what in _COLOR_WORDS and _COLOR_WORDS[what] in colors:
                return True
            if (what, len(colors)) in (("monocolored", 1), ("colorless", 0)) or (
                what == "multicolored" and len(colors) > 1
            ):
                return True
    return False


_NO_WARD_PAYMENT = 99  # ward paid with life, a discard or a sacrifice: not modelled, never paid


def ward_cost(body: dict) -> int:
    """Generic mana a spell targeting this body must also pay (0: no ward).

    Every ward instance adds up (``ward.ward_of``): GRE's ability list, or the
    printed ward plus an attached Aura's grant (``_body`` keeps that as
    ``_ward``). Match a9cd5a2e T8 (2026-10-19): Skyward Spider's own Ward {2}
    and Sheltered by Ghosts' ward {2} cost {4}; the line read {2} and aimed an
    Impractical Joke there with two mana left.
    """
    if "_ward" in body:
        return body["_ward"]
    return _ward_mana(ward_of(body.get("_card") or body), body.get("keywords"))


def _ward_mana(ward: Any, keywords: Any) -> int:
    if ward is not None:
        mana_only = ward.mana is not None and ward.life is None and ward.discard is None and ward.modelled
        return ward.mana if mana_only else _NO_WARD_PAYMENT
    if any(str(k).lower().startswith("ward") for k in keywords or ()):
        return _NO_WARD_PAYMENT  # a ward keyword without its cost in the text
    return 0


def _body_colors(body: dict) -> set[str] | None:
    """The body's colours, None when the snapshot doesn't say."""
    card = body.get("_card") or body
    named = {_COLOR_WORDS.get(str(c).lower().removeprefix("cardcolor_")) for c in card.get("colors") or []}
    named.discard(None)
    if named:
        return named  # type: ignore[return-value]
    cost = str(card.get("mana_cost") or "")
    if cost:
        return {c for c in "WUBRG" if c in cost.upper()}
    return None


def _body_mana_value(body: dict) -> int:
    card = body.get("_card") or body
    return _mana_value(str(card.get("mana_cost") or ""))


def _body_types(body: dict) -> set[str]:
    """Normalized card/object types for a body (e.g. 'land', 'creature', 'artifact', 'token')."""
    types: set[str] = set()
    card = body.get("_card")
    sources = (body, card) if isinstance(card, dict) else (body,)
    for src in sources:
        type_line = str(src.get("type_line") or "").lower()
        if type_line:
            types.update(re.findall(r"[a-z]+", type_line))
        raw_types = src.get("card_types") or ()
        if isinstance(raw_types, str):
            raw_types = (raw_types,)
        for raw_type in raw_types:
            cleaned = str(raw_type).lower().removeprefix("cardtype_").strip()
            if cleaned:
                types.update(re.findall(r"[a-z]+", cleaned))
        if src.get("is_token") or "token" in str(src.get("object_kind") or "").lower():
            types.add("token")
    return types


def _legal_target(clause: _Clause, body: dict, *, attacking: bool, ward_mana: int) -> bool:
    """The clause's target words allow this creature (hexproof, ward, stats, flying, colour, combat)."""
    words = clause.words
    if clause.targeted and (_untargetable(body) or ward_cost(body) > ward_mana):
        return False
    if re.search(r"\b(?:attacking|blocking)\b|\btapped (?:creature|permanent)", words) and not attacking:
        return False  # never cast proactively; their attack under way only
    for match in _STAT_LIMIT.finditer(words):
        stat, n = match.group("stat"), int(match.group("n"))
        value = (
            body["power"]
            if stat == "power"
            else body["toughness"]
            if stat == "toughness"
            else _body_mana_value(body)
        )
        if (value < n) if match.group("dir") in ("greater", "more") else (value > n):
            return False
    if re.search(r"\bwith flying\b", words) and not _flying(body):
        return False
    target = words.split("target", 1)[1] if "target" in words else words
    noun = re.split(r"\b(?:creature|permanent|planeswalker)s?\b", target, maxsplit=1)
    before = noun[0] if noun else ""
    after = noun[1] if len(noun) > 1 else ""
    banned_types = set(
        re.findall(r"\bnon-?(land|creature|artifact|enchantment|planeswalker|token)\b", before)
    )
    if banned_types and (_body_types(body) & banned_types):
        return False
    wanted = {_COLOR_WORDS[w] for w in re.findall(r"\b(white|blue|black|red|green)\b", before)}
    that = re.match(r"(?: or planeswalker)? that's ([a-z ,]+)", after)
    if that:
        wanted |= {_COLOR_WORDS[w] for w in re.findall(r"\b(white|blue|black|red|green)\b", that.group(1))}
    banned = {_COLOR_WORDS[w] for w in re.findall(r"\bnon(white|blue|black|red|green)\b", before)}
    if wanted or banned:
        colors = _body_colors(body)
        if colors is None or (wanted and not colors & wanted) or colors & banned:
            return False
    return True


def _kills(
    card: dict,
    body: dict,
    *,
    ours: list[dict] | tuple = (),
    attacking: bool = False,
    ward_mana: int = 0,
    without_death: bool = False,
) -> bool:
    """The card's cast text can legally target this opposing creature and remove it.

    Respects hexproof/shroud, ward (its mana cost must fit in ``ward_mana``,
    the mana left after the spell; other ward costs are never paid), "with
    toughness/power/mana value N or greater/less", "with flying", colour words
    and attacking/blocking/tapped targets (legal only for ``attacking``
    bodies, i.e. during their attack). A fight needs a creature of ``ours``
    whose power reaches the target's toughness. Bounce removes anything it may
    target. Hexproof or protection from the spell's type or colour ("hexproof
    from instants") stops it (``_protected_from``).
    """
    for clause in _removal_clauses(card):
        exiles = clause.words.startswith("exile ")
        if without_death and not (exiles or clause.kind == "bounce"):
            continue
        if not _legal_target(clause, body, attacking=attacking, ward_mana=ward_mana):
            continue
        if _protected_from(body, card, targeted=clause.targeted, damage=clause.kind in ("damage", "fight")):
            continue
        if clause.kind in ("damage", "shrink"):
            if (
                not has_combat_keyword(body, "indestructible")
                and clause.limit is not None
                and body["toughness"] <= clause.limit
            ):
                return True
        elif clause.kind == "destroy":
            if exiles or not has_combat_keyword(body, "indestructible"):
                return True
        elif clause.kind == "fight":
            if not has_combat_keyword(body, "indestructible") and any(
                b["power"] >= body["toughness"] for b in ours
            ):
                return True
        else:
            return True  # bounce
    return False


def burn_damage(card: dict, body: dict, *, ward_mana: int = 0) -> int:
    """Damage the card's targeted damage text can legally deal this opposing creature (0: none).

    The piece of a combined kill (``line_search_moves``: Lightning Strike +
    Burst Lightning on a 4/4, match 41753907 T7): the same target rules as
    ``_kills`` (hexproof, ward, protection, stats, colours), and 0 for an
    indestructible body, which damage never kills. "Each creature" damage is
    not one (it targets nothing).
    """
    if has_combat_keyword(body, "indestructible"):
        return 0
    best = 0
    for clause in _removal_clauses(card):
        if clause.kind != "damage" or not clause.targeted or not clause.limit or clause.limit <= best:
            continue
        if _legal_target(clause, body, attacking=False, ward_mana=ward_mana) and not _protected_from(
            body, card
        ):
            best = clause.limit
    return best


def _schedule(
    spells: list[_Spell],
    budgets: list[dict],
    *,
    survival: bool,
    theirs: list[dict],
    ours: list[dict] | tuple = (),
    instant_only_first: bool = False,
    battlefield: list[dict] | tuple = (),
) -> list[list[_Spell]]:
    """Per-turn knapsack: the highest-value affordable set (<=3 spells) each turn.

    ``instant_only_first``: T is our ending phase, so only instant-speed spells
    can be cast on it. Spells that can't be cast at all (``_Spell.uncastable``)
    are never scheduled.
    """
    for spell in spells:
        spell.value = _spell_value(
            spell,
            survival=survival,
            theirs=theirs,
            ours=ours,
            allow_instant_utility=instant_only_first,
        )
    remaining = [s for s in spells if not s.has_x and not s.uncastable and not s.zone_blocked and s.value > 0]
    from arenamcp.legend_rule import resolve_legends

    projected = list(ours)
    schedule: list[list[_Spell]] = []
    extra: list[SimpleNamespace] = []
    for index, budget in enumerate(budgets):
        sources = list(budget["sources"]) + extra
        best: tuple = ()
        best_key = (0.0, 0)
        pool = [s for s in remaining if not index or not s.card.get("_current_exile_offer")]
        if index == 0 and instant_only_first:
            pool = [s for s in pool if hand_card({**s.card, "rarity": "-"}).instant_speed]
        for size in range(1, min(_MAX_SPELLS_PER_TURN, len(pool)) + 1):
            for combo in combinations(pool, size):
                total = sum(s.mana_value for s in combo)
                if total > len(sources):
                    continue
                if not _pip_matching(tuple(p for s in combo for p in s.pips), sources):
                    continue
                together = projected + [s.card for s in combo if s.role == "creature"]
                survivors = resolve_legends(
                    together, battlefield=battlefield, prefer_ids=[b.get("instance_id") for b in projected]
                )
                lost_value = 0.0
                for lost in together:
                    if not any(lost is kept for kept in survivors):
                        raw = {
                            **(lost.get("_card") or lost),
                            "power": lost.get("power"),
                            "toughness": lost.get("toughness"),
                        }
                        lost_value += _spell_value(
                            _Spell(raw, _name(raw), "creature", 0, (), False),
                            survival=survival,
                            theirs=theirs,
                        )
                key = (round(sum(s.value for s in combo) - lost_value, 3), total)
                if key[0] > 0 and key > best_key:
                    best, best_key = combo, key
        schedule.append(list(best))
        projected = resolve_legends(
            projected + [s.card for s in best if s.role == "creature"],
            battlefield=battlefield,
            prefer_ids=[b.get("instance_id") for b in projected],
        )
        remaining = [s for s in remaining if s not in best]
        for spell in best:
            if spell.role == "ramp":
                extra.append(SimpleNamespace(produces=frozenset("WUBRGC"), name=spell.name))
        budget["castable"] = [
            s.name
            for s in spells
            if not s.has_x
            and not s.uncastable
            and not s.zone_blocked
            and (not index or not s.card.get("_current_exile_offer"))
            and s.mana_value <= len(sources)
            and _pip_matching(s.pips, sources)
        ]
        budget["mana"] = len(sources)
        budget["colors"] = "".join(sorted({c for s in sources for c in s.produces if c != "C"}))
    return schedule


def _project(
    *,
    schedule: list[list[_Spell]],
    budgets: list[dict],
    spells: list[_Spell],
    ours: list[dict],
    theirs: list[dict],
    our_life: int,
    turn: int,
    our_rules: dict,
    their_attack_pending: bool,
    first_their_attackers: list[dict] | None,
    untapped_ours: list[dict],
    their_declared: bool = False,
    battlefield: list[dict] | tuple = (),
) -> tuple[list[TurnProjection], int | None, int | None]:
    """Our life if we deploy the schedule and they attack after each of our turns
    (``their_declared``: the attack pending now is under way, ``_attack_round_life``)."""
    life = our_life
    board = list(ours)
    blockers_first = list(untapped_ours)
    enemy = list(theirs)
    power_grant = any(
        b.get("_grants_blocker_power") or b.get("minimum_blocker_power") is not None for b in enemy
    )
    attacks = 0
    dead_in: int | None = None
    now_life: int | None = None
    if their_attack_pending:
        able = [a for a in (first_their_attackers or []) if a["_can_attack"]]
        damage, dead_att, dead_def, _gain, healed, _ll_gain, _ll_heal = _attack_round_life(
            able, blockers_first, life, declared=their_declared, side=enemy if power_grant else None
        )
        life -= damage - healed  # our lifelink blockers heal us
        attacks += 1
        now_life = life
        enemy = [e for e in enemy if e["instance_id"] not in dead_att]
        board = [b for b in board if b["instance_id"] not in dead_def]
        blockers_first = list(board)
        if life <= 0:
            dead_in = attacks
    projections: list[TurnProjection] = []
    for k, (budget, casts) in enumerate(zip(budgets, schedule, strict=False)):
        returning: list[dict] = []
        for spell in casts:
            if spell.role == "creature" and _is_creature(spell.card):
                body = _body(spell.card, turn + 2 * k + 1, our_rules)
                if body is not None:
                    from arenamcp.legend_rule import resolve_legends

                    prior_ids = {b["instance_id"] for b in board}
                    board = resolve_legends(board + [body], battlefield=battlefield, prefer_ids=prior_ids)
                    blockers_first = [
                        b for b in blockers_first + [body] if any(b is alive for alive in board)
                    ]
            elif spell.role in ("removal", "bounce"):
                killable = [b for b in enemy if _kills(spell.card, b, ours=board)]
                if killable:
                    target = max(killable, key=lambda b: (b["power"], b["toughness"]))
                    enemy = [b for b in enemy if b is not target]
                    if spell.role == "bounce":
                        returning.append(target)
        blockers = blockers_first if k == 0 else board
        life_after = None
        if dead_in is None:
            able = [a for a in enemy if a["_can_attack"]]
            damage, dead_att, dead_def, _gain, healed, _ll_gain, _ll_heal = _attack_round_life(
                able, blockers, life, side=enemy if power_grant else None
            )
            life -= damage - healed
            attacks += 1
            life_after = life
            enemy = [e for e in enemy if e["instance_id"] not in dead_att] + returning
            board = [b for b in board if b["instance_id"] not in dead_def]
            if life <= 0:
                dead_in = attacks
        projections.append(
            TurnProjection(
                label=budget["label"],
                turn=budget["turn"],
                mana=budget.get("mana", len(budget["sources"])),
                colors=budget.get("colors", ""),
                land=budget.get("land", ""),
                casts=[s.name for s in casts],
                castable=list(budget.get("castable", [])),
                life_after=life_after,
                opponent_creatures_after=len(enemy),
                source_colors=["".join(sorted(source.produces)) for source in budget["sources"]],
            )
        )
    return projections, dead_in, now_life


def _role(
    *,
    all_in: bool = False,
    lethal_now: bool,
    opp_lethal: bool,
    dead_in: int | None,
    race: str,
    our_clock: int | None,
    their_clock: int | None,
    our_power: int,
    their_power: int,
    ours: int,
    theirs: int,
    our_life: int,
    opp_life: int,
    our_lives: list[int],
    their_lives: list[int],
    card_advantage: int | None,
    deck_curve: float | None,
    lookahead: list[TurnProjection],
    best_line: Any = None,
    line_text: str = "",
    only_survivor: bool = False,
    only_first_attack_survivor: bool = False,
    race_term: float | None = None,
    greedy_dies: bool = False,
    caveat: str = "",
    evasive_clock: bool = False,
    walkers: str = "",
    our_walkers: str = "",
    on_draw: bool = False,
    turn_number: int = 0,
) -> tuple[str, str]:
    """Who's the beatdown: lethal and survival first, then fast clocks, then board/cards/curve.

    ``evasive_clock``: our best blocks stop none of their next attack (flying
    we can't reach, "can't be blocked"), so a defender lane built on holding
    blockers is empty — behind such a clock the role is RACE: push damage and
    find removal, keep nothing home that changes nothing.

    A clock within the simulation horizon (<= 6 attacks) is "fast" and drives
    the role; slower clocks only break ties, so a lone 1/2 flyer does not turn
    the game into a race. ``best_line`` (the line search's best line, None
    without the search; ``line_text`` its summary) adds: a line that kills by
    T+1 is the beatdown, the only surviving line is control, and with slow
    clocks a line that attacks for a third of their life by T+2 at a
    non-negative race term, without dropping us below min(life, 10), is the
    beatdown. ``caveat`` names what the lines can't see (casts the search
    can't value, our pending choice): the caller then passes no "only" claims,
    and the opponent-lethal reason calls the line the best modelled one.
    """
    board = f"{ours} vs {theirs} creatures, {our_power} vs {their_power} power"
    if walkers:  # a51dea64 (2026-10-19): "1 vs 0 creatures" with Kaito and Ajani Resolute out
        board += f", their planeswalkers {walkers}"

    def fast(clock: int | None) -> bool:
        return clock is not None and clock <= _HORIZON

    def text(clock: int | None) -> str:
        return "none" if clock is None else str(clock)

    if lethal_now:
        through = opp_life - (our_lives[0] if our_lives else opp_life)
        return ROLE_AGGRESSOR, f"lethal on board now ({through} through their best blocks vs {opp_life} life)"
    if all_in:
        through = our_life - (their_lives[0] if their_lives else our_life)
        return ROLE_AGGRESSOR, (
            f"all-in: {through} gets through our best blocks vs {our_life} life next attack whatever we do — "
            f"attack with everything; blockers held back change nothing"
        )
    if _wins_by_next_turn(best_line):
        return ROLE_AGGRESSOR, f"best line kills on T{best_line.win_turn}: {line_text}"
    if race == "ahead" and fast(our_clock) and (their_clock is None or our_clock <= 3):
        return ROLE_AGGRESSOR, (
            f"our clock {our_clock} beats their {text(their_clock)} ({board}) — we're the beatdown"
        )
    # Ledger #161 (c0af235f T12, be1a945f T12): a surviving line that attacks is a race, not
    # "survive first": the declaration echoed "stabilize behind the token wall" and held.
    first = (list(getattr(best_line, "steps", None) or ()) or [None])[0]
    line_attacks = bool(line_text and getattr(first, "attack", ()))
    if opp_lethal:
        through = our_life - (their_lives[0] if their_lives else our_life)
        lethal = f"opponent has lethal on board ({through} through our best blocks vs {our_life} life)"
        if only_first_attack_survivor and line_attacks and not caveat:
            return ROLE_RACE, f"only attacking survives: {lethal}; only line: {line_text}"
        if evasive_clock and line_attacks and not caveat:
            # Nothing of ours blocks it (fliers) and the best line attacks: blockers held home save
            # nothing. A best line that gains life or removes instead stays survive-first.
            return ROLE_RACE, f"{lethal} and none of ours can block it — race it; best line: {line_text}"
        only = ""
        if only_first_attack_survivor and line_text:
            only = (
                f"; best modelled line: {line_text} (not modelled: {caveat})"
                if caveat
                else f"; only line: {line_text}"
            )
        return ROLE_CONTROL, (
            f"opponent has lethal on board ({through} through our best blocks vs {our_life} life) — survive first"
            f"{only}"
        )
    if only_survivor and line_text:
        if line_attacks:
            return ROLE_RACE, f"only attacking survives: {line_text}"
        return ROLE_CONTROL, f"only line that survives: {line_text}"
    if greedy_dies and line_text:
        if line_attacks:
            return ROLE_RACE, f"the greedy line dies; attacking survives: {line_text}"
        return ROLE_CONTROL, f"the greedy line dies; best surviving line: {line_text}"
    if dead_in is not None and dead_in <= 2:
        deployed = next((s for s in lookahead if s.casts), None)
        if deployed:
            after = f" even after casting {', '.join(deployed.casts)} (T{deployed.turn})"
        elif caveat:
            # The search cannot value these casts, so "nothing castable" would deny
            # plays Arena offers (ledger #244: two Auras offered while the reason
            # said nothing castable stops it). Name them instead of guessing.
            after = " and nothing modelled stops it"
        else:
            after = " and nothing castable stops it"
        board_note = f"{board}; not modelled: {caveat}" if caveat else board
        return (
            ROLE_CONTROL,
            f"dead in {dead_in} turns{after} ({board_note}) — stabilize: block, remove, gain life",
        )
    # "Race it or remove it" only while we have a clock to race with (2026-10-19 10:24:18: "race
    # it" with our clock none).
    answer = "race it or remove it" if our_clock is not None else "remove it"
    pressure = _line_pressure(best_line, our_life=our_life, opp_life=opp_life, race_term=race_term)
    if race == "behind" and fast(their_clock):
        if pressure is not None and our_life > opp_life:
            # The board clock counts creatures on the battlefield only: a hasty creature we
            # recast each turn and face burn are the line's (2026-10-19 10:31:19, 20 vs 7 life:
            # "DEFENDER — their clock 5 vs ours none" while the line put them at 1).
            return ROLE_AGGRESSOR, (
                f"their clock {their_clock} vs ours {text(our_clock)} on board ({board}), but at {our_life} vs "
                f"{opp_life} life the best line attacks for {pressure[0]} by T+2 while taking {pressure[1]}"
            )
        if evasive_clock:
            return ROLE_RACE, (
                f"their clock {their_clock} vs ours {text(our_clock)} ({board}) is evasive — our blockers stop "
                f"none of it: {answer}, holding creatures back changes nothing"
            )
        if on_draw and 1 <= turn_number <= 6 and their_power >= our_power + 2:
            return ROLE_DEFENDER, (
                f"STABILIZE on the draw (T{turn_number}, {board}): prioritize blockers and cheap removal "
                f"over slow value or face burn before racing"
            )
        return ROLE_DEFENDER, (
            f"their clock {their_clock} vs ours {text(our_clock)} ({board}) — behind: block, trade, deploy bodies"
        )
    if race == "ahead" and fast(our_clock):
        return (
            ROLE_AGGRESSOR,
            f"our clock {our_clock} beats their {text(their_clock)} ({board}) — keep attacking",
        )
    if race == "even" and fast(our_clock):
        if card_advantage is not None and card_advantage >= 2:
            return ROLE_DEFENDER, (
                f"clocks even ({our_clock} vs {their_clock}) but +{card_advantage} cards — trade and grind"
            )
        if card_advantage is not None and card_advantage <= -2:
            return ROLE_AGGRESSOR, (
                f"clocks even ({our_clock} vs {their_clock}) but {card_advantage} cards — push damage now"
            )
        return ROLE_RACE, (
            f"clocks even ({our_clock} vs {their_clock}) — damage matters most; block only to swing the race"
        )
    # No fast clock on either side.
    if ours == 0 and theirs == 0 and (walkers or our_walkers):
        # Ledger #91 (2026-10-19 c8ea2b6c T13): "AGGRESSOR — empty boards" with Elspeth out.
        sides = "; ".join(
            part
            for part in (
                f"their planeswalkers {walkers}" if walkers else "",
                f"our planeswalkers {our_walkers}" if our_walkers else "",
            )
            if part
        )
        if walkers:
            return ROLE_AGGRESSOR, (
                f"no creatures on either side, but {sides} — deploy threats and pressure the planeswalker "
                "before it takes over"
            )
        return ROLE_CONTROL, f"no creatures on either side; {sides} — protect it and grind"
    if ours == 0 and theirs == 0:
        if deck_curve is None:
            return (
                ROLE_UNDETERMINED,
                "empty boards; deck curve unavailable — develop while looking for pressure or answers",
            )
        if deck_curve is not None and deck_curve <= 2.9:
            return (
                ROLE_AGGRESSOR,
                f"empty boards; low curve (avg MV {deck_curve:.1f}) — curve out and pressure",
            )
        curve = f" (avg MV {deck_curve:.1f})" if deck_curve is not None else ""
        return ROLE_DEFENDER, f"empty boards{curve} — develop on curve, trade early"
    slow = f"slow clocks (ours {text(our_clock)}, theirs {text(their_clock)}; {board})"
    if pressure is not None:
        return (
            ROLE_AGGRESSOR,
            f"{slow}; best line attacks for {pressure[0]} by T+2 while taking {pressure[1]}",
        )
    if card_advantage is not None and card_advantage >= 2:
        return ROLE_CONTROL, f"{slow}; +{card_advantage} cards — we win the long game"
    if card_advantage is not None and card_advantage <= -2:
        return ROLE_AGGRESSOR, f"{slow}; {card_advantage} cards — force damage before they out-card us"
    if race == "ahead":
        return ROLE_AGGRESSOR, f"{slow} — we're slightly ahead: keep pressure, add evasion"
    if race == "behind" or their_power > our_power:
        if evasive_clock and race == "behind":
            return ROLE_RACE, f"{slow} — their damage is evasive, blockers stop none of it: {answer}"
        if on_draw and 1 <= turn_number <= 6 and their_power >= our_power + 2:
            return (
                ROLE_DEFENDER,
                f"STABILIZE on the draw (T{turn_number}, {board}): prioritize blockers and cheap removal before racing",
            )
        return ROLE_DEFENDER, f"{slow} — hold blockers, develop bigger threats"
    return ROLE_RACE, f"{slow} — find evasion or removal to break the stall"


def _line_pressure(
    line: Any, *, our_life: int, opp_life: int, race_term: float | None
) -> tuple[int, int] | None:
    """(damage by T+2, life we lose by their second attack) when the line is a safe beatdown.

    Safe: at least ceil(their life / 3) through by T+2, a race term >= 0 at
    the line's last board (a lethal line wins the race), and our life after
    their second attack still >= min(our life, 10). None otherwise.
    """
    if line is None or not line.steps or line.outcome == "dead":
        return None
    if line.outcome != "win" and (race_term is None or race_term < 0):
        return None
    opp_after = [s.opp_life_after for s in line.steps[:3] if s.opp_life_after is not None]
    damage = opp_life - min(opp_after) if opp_after else 0
    if damage <= 0 or damage < math.ceil(opp_life / 3):
        return None
    lives = [s.life_after for s in line.steps if s.life_after is not None]
    if len(lives) < 2 or lives[1] < min(our_life, 10):
        return None
    return damage, max(0, our_life - lives[1])


# --- role guard --------------------------------------------------------------


@dataclass
class GuardVerdict:
    option_id: str
    reason: str  # full reason for the log
    summary: str = ""  # short reasoning for narration


def _life_loss(
    assessment_state: dict,
    *,
    add_body: dict | None = None,
    remove_id: int | None = None,
    attacks: int = 2,
) -> int:
    """Our life lost over the next opponent attacks with one hypothetical change."""
    local, opponent = _seats(assessment_state)
    turn = _int((assessment_state.get("turn") or {}).get("turn_number")) or 0
    battlefield = [c for c in assessment_state.get("battlefield") or [] if isinstance(c, dict)]
    our_rules = _side_rules(battlefield, local)
    their_rules = _side_rules(battlefield, opponent)
    ours = [
        b
        for c in battlefield
        if _is_creature(c) and _controller(c) == local and (b := _body(c, turn, our_rules))
    ]
    theirs = [
        b
        for c in battlefield
        if _is_creature(c) and _controller(c) == opponent and (b := _body(c, turn, their_rules))
    ]
    # Their drain engines and growing creatures count (removing Biotech Specialist saves its drain).
    from arenamcp.board_model import annotate_engines, engines_of

    engines = engines_of(battlefield, local, opponent)
    annotate_engines(theirs, engines)
    if remove_id is not None:
        theirs = [b for b in theirs if b["instance_id"] != remove_id]
    blockers = [b for b in ours if not b["_tapped"]]
    if add_body is not None:
        ours.append(add_body)
        blockers.append(add_body)
    life = _life(assessment_state, local)
    _clock, lives = _simulate_attacks(
        theirs, ours, life, first_attackers=None, first_blockers=blockers, horizon=attacks,
        engines=ClockEngines(engines.static_drain, outlet=engines.outlet) if engines is not None else None,
    )  # fmt: skip
    final = lives[-1] if lives else life
    return life - final


def role_guard(
    assessment: BoardAssessment | None, decision: Any, chosen_id: str, state: dict
) -> GuardVerdict | None:
    """Steer a non-board pick to a board play when we're defending.

    Fires only when ALL hold:
      * the assessment is in survival mode (defender, control/stabilize,
        losing the race, or dead within two attacks) and we don't have lethal;
      * the request is ActionsAvailable and the pick is card draw, selection,
        a mana rock, cycling, or bouncing a creature while every opposing
        creature is a cheap (MV <= 2) nontoken;
      * another payable option - a creature, creature removal, or the land
        drop that makes one castable this turn - lowers our projected life
        loss over the next two opponent attacks.
    Never overrides a land, creature, removal, counter, life gain or pass.
    """
    if assessment is None or not assessment.survival_mode or assessment.lethal_now:
        return None
    if getattr(decision, "request_type", "") != "ActionsAvailable":
        return None
    chosen = decision.find(chosen_id)
    if chosen is None:
        return None
    chosen_meta = getattr(chosen, "meta", None) or {}
    chosen_action = str(chosen_meta.get("actionType") or "").removeprefix("ActionType_").lower()
    if chosen_action == "cast":
        chosen_source, _ = _source_card(state, chosen_meta)
        if chosen_source:
            chosen_types = _types(chosen_source)
            if (
                "enchantment" in chosen_types and "enchant creature" in _text(chosen_source)
            ) or "equipment" in chosen_types:
                local, _ = _seats(state)
                if any(
                    isinstance(c, dict) and _is_creature(c) and _controller(c) == local
                    for c in state.get("battlefield") or []
                ):
                    return None
    chosen_role = option_role(chosen, state)
    if chosen_role == "bounce":
        local, opponent = _seats(state)
        enemy = [c for c in state.get("battlefield") or [] if _is_creature(c) and _controller(c) == opponent]
        cheap = enemy and all(
            "token" not in str(c.get("object_kind") or "").lower() and hand_card(c).mana_value <= 2
            for c in enemy
        )
        if not (cheap and assessment.our_turn):
            return None
    elif chosen_role not in NON_BOARD_ROLES:
        return None

    baseline = _life_loss(state)
    turn = assessment.turn
    local, opponent = _seats(state)
    battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
    our_rules = _side_rules(battlefield, local)
    their_rules = _side_rules(battlefield, opponent)
    enemy = [
        b
        for c in battlefield
        if _is_creature(c) and _controller(c) == opponent and (b := _body(c, turn, their_rules))
    ]
    friends = [
        b
        for c in battlefield
        if _is_creature(c) and _controller(c) == local and (b := _body(c, turn, our_rules))
    ]
    candidates: list[tuple[int, int, str, str]] = []  # (loss, preference, option_id, description)
    for option in decision.options:
        if option.option_id == chosen_id or option.payable is False:
            continue
        role = option_role(option, state)
        source, _zone = _source_card(state, option.meta or {})
        if role == "creature" and source and _is_creature(source):
            body = _body(source, turn + 1, our_rules)
            if body is None:
                continue
            loss = _life_loss(state, add_body=body)
            candidates.append(
                (loss, 0, option.option_id, f"cast {_name(source)} ({body['power']}/{body['toughness']})")
            )
        elif role == "removal" and source:
            killable = [b for b in enemy if _kills(source, b, ours=friends)]
            if not killable:
                continue
            target = max(killable, key=lambda b: (b["power"], b["toughness"]))
            loss = _life_loss(state, remove_id=target["instance_id"])
            candidates.append((loss, 1, option.option_id, f"cast {_name(source)} on {target['name']}"))
        elif role == "land" and assessment.our_turn and assessment.land_drop_available:
            enabled = _enabled_by_land(state, option, source, our_rules, enemy, turn, friends)
            if enabled is not None:
                loss, what = enabled
                candidates.append(
                    (loss, 2, option.option_id, f"play {_name(source) or 'a land'} first to {what}")
                )
    better = sorted(c for c in candidates if c[0] < baseline)
    if not better:
        return None
    loss, _pref, option_id, description = better[0]
    reason = (
        f"Role guard: {assessment.role} ({assessment.role_reason}); "
        f"{description} instead of {chosen.label} ({chosen_role}) — projected life loss over the next two "
        f"attacks {baseline} -> {loss}"
    )
    if assessment.opp_lethal_on_board:
        why = "The opponent has lethal on board"
    elif assessment.dead_in is not None and assessment.dead_in <= 2:
        why = f"We're dead in {assessment.dead_in} turns unless we stabilize"
    else:
        why = f"We're behind on board (their clock {assessment.their_clock})"
    summary = f"{why}: {description[0].upper()}{description[1:]} instead of {chosen.label}."
    return GuardVerdict(option_id, reason, summary)


def _enabled_by_land(
    state: dict,
    option: Any,
    land: dict,
    our_rules: dict,
    enemy: list[dict],
    turn: int,
    friends: list[dict] | tuple = (),
) -> tuple[int, str] | None:
    """Best survival play this land drop makes castable this turn: (loss, description).

    The play is a hand card or our commander in the command zone (its cost now, tax included).
    """
    local, _opponent = _seats(state)
    board = [c for c in state.get("battlefield") or [] if isinstance(c, dict) and _controller(c) == local]
    if not land or _enters_tapped(land, board):
        return None
    from arenamcp.land_mana import mana_source

    board = [*board, land]
    sources = [
        s
        for c in state.get("battlefield") or []
        if isinstance(c, dict)
        and _controller(c) == local
        and not c.get("is_tapped")
        and (s := _mana_source(c, turn, board))
    ]
    sources.append(mana_source(land, board))
    best: tuple[int, str] | None = None
    cards: list[tuple[Any, str | None]] = [(card, None) for card in state.get("hand") or []]
    if state.get("command"):
        # Our commanders in the command zone, at what casting them costs now (tax included).
        from arenamcp.board_model import our_commanders

        cards += [(c.card, c.cost) for c in our_commanders(state, local) if c.cost and not c.blocked_by]
    for card, cost in cards:
        if not isinstance(card, dict) or card.get("instance_id") == land.get("instance_id"):
            continue
        role = card_role(card)
        if role not in ("creature", "removal"):
            continue
        info = hand_card(
            card if cost is None else {**card, "mana_cost": cost, "rarity": card.get("rarity") or "-"}
        )
        if "x" in str(card.get("mana_cost") or "").lower() or info.mana_value > len(sources):
            continue
        if not _pip_matching(info.pips, sources):
            continue
        if role == "creature":
            body = _body(card, turn + 1, our_rules)
            if body is None:
                continue
            loss = _life_loss(state, add_body=body)
            what = f"cast {_name(card)} ({body['power']}/{body['toughness']})"
        else:
            killable = [b for b in enemy if _kills(card, b, ours=friends)]
            if not killable:
                continue
            target = max(killable, key=lambda b: (b["power"], b["toughness"]))
            loss = _life_loss(state, remove_id=target["instance_id"])
            what = f"cast {_name(card)} on {target['name']}"
        if best is None or loss < best[0]:
            best = (loss, what)
    return best


def turns_label(our_turn: bool, turn: int) -> int:
    """Absolute turn number that 'T' refers to (this turn if ours, else our next)."""
    return turn if our_turn else turn + 1


def verified_combat_consequences(state: dict, candidate_ids: list[int] | None = None) -> list[Any]:
    """Return structured visible-board combat consequences for eligible attackers."""
    from arenamcp.combat_strategy import evaluate_attack_candidates
    from arenamcp.combat_targets import attack_candidates

    ids = list(candidate_ids) if candidate_ids is not None else []
    if not ids:
        raw = attack_candidates(state) or []
        ids = [
            int(entry["attackerInstanceId"])
            for entry in raw
            if isinstance(entry, dict) and str(entry.get("attackerInstanceId", "")).isdigit()
        ]
    if not ids:
        local = next((p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")), None)
        if local is not None:
            ids = [
                int(c["instance_id"])
                for c in state.get("battlefield") or []
                if isinstance(c, dict)
                and _controller(c) == local
                and _is_creature(c)
                and not c.get("is_tapped")
                and _int(c.get("instance_id")) is not None
            ]
    return evaluate_attack_candidates(state, ids)


__all__ = [
    "BoardAssessment",
    "GuardVerdict",
    "NON_BOARD_ROLES",
    "OracleStackThreat",
    "ROLES",
    "ROLE_AGGRESSOR",
    "ROLE_CONTROL",
    "ROLE_DEFENDER",
    "ROLE_RACE",
    "Threat",
    "TurnProjection",
    "assess",
    "card_role",
    "option_role",
    "oracle_stack_threat",
    "removal_reach",
    "role_guard",
    "turns_label",
    "verified_combat_consequences",
]
