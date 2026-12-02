"""Deterministic loss confidence and the cancellable auto-concede countdown.

When the board says we are dead no matter what, the coach recommends
conceding (once per game). With autoplay on it also offers a countdown the
user can cancel, then concedes the current game through the bridge
(``GREBridge.concede``: the client's own ``GreInterface.ConcedeGame``).

``estimate_loss`` is board math on top of ``board_assessment.assess``: no LLM,
no I/O. It returns a confidence >= 0.95 only when all of these hold:

* lethal is **confirmed** — either the opponent has declared lethal attackers
  targeting us in combat (``DeclareBlockers`` / ``DeclareAttack`` with
  ``is_attacking=True`` / ``CombatDamage``) that kill us through our best
  blocks by a clear margin (damage through >= our life + 2) or with evasion we
  cannot block, OR the opponent has a confirmed lethal spell currently on the
  stack; projected pre-combat ("next attack" before attackers are declared) is
  capped at advisory confidence (<= 0.85) so Autopilot never concedes before an
  opponent actually commits lethal;
* we have no possible out: no card (including castable counterspells against a
  lethal stack spell) or activated ability we can use with our untapped mana
  that could prevent damage, gain life, remove or tap an attacker, or add a
  blocker; nothing we cast or activated this turn whose lingering effect (a
  resolved fog, "doesn't untap") the board cannot show. Anything unclear counts
  as an out;
* nothing is unknown or in flight: no conflicting stack objects, no
  half-finished decision, and known power/toughness.

Every unknown is resolved in our favour first (``_best_case_view``): an
attacker aimed at a planeswalker deals us nothing, a creature that may be
summoning sick stays home, an "until end of turn" pump on our turn wears off,
an aura we can't place sits on their best attacker. The verdict only stands
if we still die in that best case.

bug_20261006_180436 (FRA, T22, opponent's Main1): 3 life, a 3/3 flying Thopter
and 17 damage through our best blocks, one Island in hand. The coach played
on; this module recommends conceding there.
"""

from __future__ import annotations

import itertools
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from arenamcp.attack_potential import annotate as annotate_attack
from arenamcp.attack_potential import attack_bodies, extra_combats
from arenamcp.board_assessment import (
    _body,
    _controller,
    _enters_tapped,
    _flying,
    _int,
    _is_creature,
    _is_land,
    _mana_source,
    _name,
    _reach_or_flying,
    _seats,
    _side_rules,
    _text,
    _types,
    assess,
    card_role,
)
from arenamcp.combat_keywords import has_combat_keyword
from arenamcp.mulligan_policy import _land_colors, _mana_value, _pip_matching, _pips, _symbols, hand_card

logger = logging.getLogger(__name__)

DEFAULT_THRESHOLD = 0.95
# 2026-10-10: 10 s plus the spoken offer (8 s) meant the game ended before the
# concede; the player wants a short count and a "Good game" before it goes.
DEFAULT_COUNTDOWN_S = 3
# Confidence when every condition holds. Below 1.0: the opponent's hand and
# our next draw are never certain, but none of them can arrive in time.
DEAD_CONFIDENCE = 0.97
THRESHOLD_RANGE = (0.90, 0.99)
COUNTDOWN_RANGE = (2, 60)
# A running countdown survives estimate flicker: it aborts only when the loss
# confidence falls this far under the threshold (decisions in progress and
# stack activity lowered it 0.97 -> 0.60 within a turn on 2026-10-10).
ABORT_HYSTERESIS = 0.15
# Spoken right before the concede is sent.
FAREWELL = "Good game."
# After Arena's "Good Game" emote goes to the opponent, the concede waits this
# long so the bubble shows before the game ends on their screen. Until
# 2026-10-20 the farewell was only spoken and shown in the coach's own feed.
FAREWELL_EMOTE_GAP_S = 1.0
# Countdowns per turn: a flickering estimate must not re-announce endlessly on
# the same turn, while later turns still get fresh attempts if a stalling
# opponent passes and causes earlier countdowns to abort.
MAX_ARMS_PER_TURN = 2
# How long to watch for the game end after a concede before warning.
CONFIRM_S = 10.0
# The verdict must hold on this many observations, at least MIN_GAP_S apart,
# before the coach recommends or offers anything: one odd snapshot (a half
# applied diff, the first-strike damage step) is never enough.
CONFIRM_OBSERVATIONS = 2
MIN_GAP_S = 0.5
# Caps for "maybe": below the lowest allowed threshold (0.90).
_MAYBE = 0.85
_PROJECTED_ATTACK_CAP = _MAYBE
_LIKELY_OUT = 0.6

# Confirmed lethal stack spell patterns (opponent's instant/sorcery spell currently on the stack).
_STACK_PERMANENT_TYPES = (
    "creature",
    "planeswalker",
    "artifact",
    "enchantment",
    "land",
    "battle",
    "room",
    "saga",
    "class",
    "case",
)
_STACK_TARGET_DMG = re.compile(
    r"\bdeals? (\d+|x) damage to (?:any target|target player(?: or planeswalker)?|target opponent|defending player)\b"
)
_STACK_EACH_DMG = re.compile(r"\bdeals? (\d+|x) damage to (?:each opponent|each player)\b")
_STACK_TARGET_LOSS = re.compile(r"\btarget (?:player|opponent) loses (\d+|x) life\b")
_STACK_EACH_LOSS = re.compile(r"\beach (?:opponent|player) loses (\d+|x) life\b")
_STACK_TARGET_LOSE_GAME = re.compile(r"\btarget (?:player|opponent) loses the game\b")
_STACK_CONDITIONAL_GUARD = re.compile(
    r":|\b(?:if|unless|instead|prevent|flip a coin|choose|may|when|whenever|"
    r"at the beginning|kicker|spree|bargain|escalate|entwine|for each)\b"
)

# Steps after which a combat's damage has been dealt.
_COMBAT_DONE_STEPS = ("Step_EndCombat",)
# Decisions that leave the board as it is (priority, combat declarations).
_BENIGN_DECISIONS = {"", "action required", "priority", "declare blockers", "declare attackers"}

# Roles that never stop an attack, unless their text says more (below).
_HARMLESS_ROLES = {"land", "draw", "selection", "ramp", "cycling"}
# Card draw and selection: harmless themselves, but they dig for an answer.
_DIG_ROLES = {"draw", "selection", "cycling"}
# Words that could make a card or ability an out. Anything matching is
# treated as an out; only text with none of them is harmless.
_OUT_HINT = re.compile(
    r"prevent|gain|lifelink|destroy|exile|\btaps?\b|untap|can't|cannot|return|damage|sacrific|fight"
    r"|create|flash|phase|indestructible|hexproof|protection|block|counter|loses?\b|becomes?|copy"
    r"|switch|skip|remove|token|reach|flying|gets?\b|power|toughness|attack|regenerate|fog|life"
    r"|stun|shuffle|owner|choose|each|you may|cast"
)
# "Counter target spell": stops nothing already on the battlefield.
_PURE_COUNTER = re.compile(r"counter target (?:[a-z-]+ )*?spell\b(?![^.\n]*abilit)[^.\n]*\.?")
# Protection from a colour on OUR creatures (ledger #211, match cd673437): it
# stops neither their attackers nor the damage they deal to us — it only keeps
# our blockers alive through blocks and makes our creatures hard to block on
# offence. A spell or ability that only grants it defends us against nothing.
_PROTECTION_GRANT = re.compile(
    r"(?:\bchoose a color\.?\s*)?"
    r"[^.\n]*\bcreatures? you control\b[^.\n]*?\b(?:gains?|gets?|has|have)\b[^.\n]*?\bprotection\b[^.\n]*"
)
# "cost: effect" lines; costs mention mana, a loyalty change or a cost verb.
_ABILITY = re.compile(r"^\s*(?P<cost>[^:\n\"“”]{1,90}?)\s*:\s*(?P<effect>.+)$")
_COSTISH = re.compile(
    r"\{|^[+−–-]?(?:\d+|x)$|\b(?:sacrifice|discard|pay|exile|remove|tap|untap|return|reveal|mill"
    r"|collect evidence|forage|exert)\b|^channel|^crew"
)
_LOYALTY_COST = re.compile(r"^[+−–-]?(?:\d+|x)$")
_TAP_COST = re.compile(r"\{o?t\}")
# Abilities that only work while the card is in hand or in the graveyard.
_HAND_COST = re.compile(r"discard (?:this card|~)|^channel\b")
_GRAVE_COST = re.compile(r"(?:exile|return) (?:this card|~) from your graveyard")
_MANA_EFFECT = re.compile(r"^add\b")
# Keyword abilities used from hand: cycling (and its variants), reinforce.
_HAND_KEYWORD = re.compile(
    r"(?m)^\s*(?P<keyword>[a-z]*cycling|reinforce \d+)\s*[—–-]?\s*(?P<cost>(?:\{[^}]*\})+|\d+)"
)
_CYCLE_TRIGGER = re.compile(r"when(?:ever)? you cycle (?:~|this card|it)[^,]*,\s*(?P<effect>[^\n]+)")
_ALT_COST = re.compile(
    r"\b(?:convoke|delve|improvise|affinity for|emerge|evoke|madness|miracle|surge|spectacle|prowl)\b"
    r"|costs? \{?[^.]*\}? less|costs? less|without paying (?:its|their) mana cost|rather than pay"
)
_FLASH_GRANT = re.compile(
    r"as though (?:it|they) had flash|spells? (?:you cast )?(?:have|has) flash"
    r"|you may cast (?:[a-z-]+ )*spells? (?:as though|any time)"
)
_GRAVE_CAST = re.compile(
    r"\b(?:flashback|jump-start|retrace|escape|disturb|aftermath)\b|cast (?:this card|~) from your graveyard"
)
_EXILE_CAST = re.compile(r"\b(?:foretell|foretold|plot|plotted)\b|adventure")
_SORCERY_KEYWORDS = re.compile(r"(?m)^\s*(?:equip|reconfigure|fortify|outlast|level up)\b")
_PROTECTIVE = re.compile(
    r"\bprevent\b|can't lose the game|can't attack you|can't attack unless|attacking you unless"
    r"|damage (?:can't|that would) be dealt to you|can't be dealt"
)
# Permanents that stay tapped: Claustrophobia, Blossombind, exert.
_NO_UNTAP = re.compile(r"doesn't untap|don't untap|can't become untapped|won't untap|\bexert")
# Auras and equipment that take a creature out of the attack.
_NEUTRALIZES = re.compile(
    r"(?:enchanted|equipped) creature (?:can't attack|doesn't untap|can't become untapped|loses all abilities"
    r"|phases out|has base power)"
)
# Effects that outlive the spell or ability that made them: a resolved fog,
# "tap target creature, it doesn't untap", "can't attack this turn".
_LINGERING = re.compile(
    r"prevent|can't|cannot|\btaps?\b|untap|skip|phase|\bfog\b|redirect|loses? all abilities|base power"
    r"|gain control|exchange control|switch"
)
# Of those, the ones that last into the next turn.
_NEXT_TURN = re.compile(
    r"next untap step|until your next turn|next turn|don't untap|doesn't untap|won't untap"
    r"|can't become untapped|next combat"
)
# Ways our attack deals more than its creatures' power.
_HIDDEN_REACH = re.compile(
    r"whenever [^.\n]*\battacks?\b|battle cry|\bexalted\b|each opponent|deals? double|that much damage plus"
    r"|damage plus|deals? twice"
)
_LANDFALL = re.compile(r"landfall|whenever (?:a|one or more) lands? (?:you control )?enters?")
_MULTI_BLOCK = re.compile(
    r"can block any number of creatures|can block an additional|can block (?:two|three|four|\d+) "
    r"(?:additional )?creatures"
)
_WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
# A mana ability whose amount we cannot count ("add {G} for each..."): assume plenty.
_UNKNOWN_MANA = 4
_FACE_SPLIT = re.compile(r"\n\s*(?:---|//)\s*\n")
_EMBLEM = re.compile(r"\bemblem\b")
# An opponent's spell or ability on the stack that could still take their own
# attackers out of the fight or protect us: a board-wide or symmetric effect...
_THEIR_STACK_BOARDWIDE = re.compile(
    r"\b(?:all|each) (?:other )?(?:creatures?|permanents?|nonland|attacking|blocking)\b|\beach player\b"
    r"|sacrific|gains? control|exchange control|\bswitch|\bphases?\b|\bprevent|can't (?:attack|block)"
    r"|\bskip|loses? all abilities|lose the game|base power|tap all|doesn't untap"
)
# ...or a targeted one that hurts what it targets, aimed at anything but us and ours.
_THEIR_STACK_TARGETED = re.compile(
    r"\b(?:destroy|exile|damage|return|tap|taps|fights?|loses?|can't)\b|[-−]\d+/[-−]\d+|gets? [-−]\d"
)


@dataclass
class LossEstimate:
    """How sure we are that the next opposing attack kills us, and why."""

    confidence: float
    reason: str
    facts: dict[str, Any] = field(default_factory=dict)
    # What held the confidence down (outs, unknowns); empty when it is high.
    blockers: list[str] = field(default_factory=list)

    def as_payload(self) -> dict[str, Any]:
        return {
            "confidence": round(self.confidence, 3),
            "reason": self.reason,
            "blockers": list(self.blockers),
            "facts": dict(self.facts),
        }


def _none(reason: str, **facts: Any) -> LossEstimate:
    return LossEstimate(0.0, reason, facts)


# --- state helpers -------------------------------------------------------------


def _prefixed(value: Any, prefix: str) -> str:
    text = str(value or "").strip()
    bare = text[len(prefix) :] if text.startswith(prefix) else text
    if not bare or bare == "None":
        return ""
    return prefix + bare


def normalize_phases(state: dict) -> dict:
    """A copy with log-style phase/step names ("Phase_Main1", "Step_DeclareAttack").

    The bridge reports ``CurrentPhase.ToString()`` ("Main1", step "None"), but
    ``board_assessment`` only recognises the log's names; with bridge names it
    never sees an attack as pending.
    """
    turn = state.get("turn")
    if not isinstance(turn, dict):
        return state
    phase = _prefixed(turn.get("phase"), "Phase_")
    step = _prefixed(turn.get("step"), "Step_")
    if phase == str(turn.get("phase") or "") and step == str(turn.get("step") or ""):
        return state
    copy = dict(state)
    copy["turn"] = {**turn, "phase": phase, "step": step}
    return copy


def _known_life(state: dict, seat: int | None) -> int | None:
    for player in state.get("players") or []:
        if isinstance(player, dict) and player.get("seat_id") == seat:
            return _int(player.get("life_total"))
    return None


def _player_of(state: dict, seat: int | None) -> dict:
    return next(
        (p for p in state.get("players") or [] if isinstance(p, dict) and p.get("seat_id") == seat), {}
    )


def game_not_live(state: Any) -> str:
    """Why this snapshot is not a game in progress ("" when it is)."""
    if not isinstance(state, dict) or not state:
        return "no game state"
    if not state.get("match_id"):
        return "no match"
    turn = state.get("turn") if isinstance(state.get("turn"), dict) else {}
    if (_int(turn.get("turn_number")) or 0) <= 0:
        return "no turn yet"
    pending = str(state.get("pending_decision") or "").strip().lower()
    if pending == "intermission" or pending.startswith("mulligan"):
        return f"not in play ({pending})"
    bridge_request = str(state.get("_bridge_request_type") or "")
    if bridge_request.startswith(("Intermission", "Mulligan")):
        return f"not in play ({bridge_request})"
    if state.get("_bridge_in_intermission") or state.get("match_ended"):
        return "match ended"
    stage = str(turn.get("stage") or "").removeprefix("GameStage_")
    if stage and stage != "Play":
        return f"game stage is {stage}"
    for player in state.get("players") or []:
        if not isinstance(player, dict):
            continue
        status = str(player.get("status") or "")
        if status and "InGame" not in status:
            return f"player status is {status}"
        life = _int(player.get("life_total"))
        if life is not None and life <= 0:
            return "a player is at 0 life"
    return ""


def _owner(card: dict) -> int | None:
    return _int(card.get("owner_seat_id")) or _controller(card)


# --- mana ------------------------------------------------------------------------


def _mana_amount(card: dict) -> int:
    """Mana one activation makes: Sol Ring 2, Lotus Field 3, a basic land 1."""
    best = 1
    for clause in re.findall(r"\badd\b([^.\n]*)", _text(card)):
        if re.search(r"\bx\b|for each|equal to|amount of", clause):
            best = max(best, _UNKNOWN_MANA)
            continue
        word = re.search(r"\b(one|two|three|four|five) (?:additional )?mana\b", clause)
        if word:
            best = max(best, _WORD_NUMBERS[word.group(1)])
            continue
        symbols = _symbols(clause.upper().replace("O", "o"))
        if " or " in clause or "," in clause:
            continue  # one of several colours
        best = max(best, len(symbols))
    return best


def _sources_of(card: dict, turn: int) -> list:
    """One entry per mana the permanent makes when tapped (none if it makes none)."""
    source = _mana_source(card, turn)
    return [source] * _mana_amount(card) if source is not None else []


def _phyrexian(cost: str) -> int:
    return sum(1 for symbol in _symbols(cost) if "P" in symbol.split("/"))


def _mana_needed(cost: str, life: int | None) -> int:
    """Mana to pay ``cost``; each Phyrexian pip may be 2 life instead (never the last 2)."""
    by_life = min(_phyrexian(cost), max(0, ((life or 0) - 1) // 2)) if life is not None else 0
    return max(0, _mana_value(cost) - by_life)


def _affordable(cost: str, sources: list, life: int | None = None) -> bool:
    """The mana in ``cost`` can be paid from distinct untapped ``sources``."""
    return _mana_needed(cost, life) <= len(sources) and _pip_matching(_pips(cost), sources)


# --- outs ------------------------------------------------------------------------


def _abilities(text: str) -> list[tuple[str, str]]:
    """(cost, effect) for each activated-ability line of lower-cased rules text."""
    found: list[tuple[str, str]] = []
    for line in text.split("\n"):
        match = _ABILITY.match(line.strip())
        if not match:
            continue
        cost, effect = match.group("cost").strip(" ,"), match.group("effect").strip()
        if not _COSTISH.search(cost):
            continue
        if (cost, effect) not in found:
            found.append((cost, effect))
    return found


def _hand_abilities(card: dict, text: str) -> list[tuple[str, str]]:
    """(cost, effect) of abilities used from hand: "discard this card" lines, cycling, reinforce."""
    found = [(cost, effect) for cost, effect in _abilities(text) if _HAND_COST.search(cost)]
    for match in _HAND_KEYWORD.finditer(text):
        keyword, cost = match.group("keyword"), match.group("cost")
        if not cost.startswith("{"):
            cost = "{" + cost + "}"
        if keyword.startswith("reinforce"):
            effect = "put +1/+1 counters on target creature"
        elif keyword == "cycling":
            trigger = _CYCLE_TRIGGER.search(text)
            effect = "draw a card. " + (trigger.group("effect") if trigger else "")
        else:  # landcycling and friends find a land
            effect = "search for a land card"
        found.append((cost, effect.strip()))
    return found


def _harmless_text(text: str) -> bool:
    return not _OUT_HINT.search(text)


# Arena's raw cost text: "{o1oR}" is {1}{R}, "{oT}" {T}, "{o(G/W)}" {G/W}.
_ARENA_PIP = re.compile(r"o(\([^)]*\)|\d+|[a-z])", re.IGNORECASE)


def _printed_cost(cost: str) -> str:
    """``cost`` with Arena's raw mana text ("{o1or}") as printed symbols ("{1}{R}")."""

    def symbols(match: re.Match) -> str:
        inner = match.group(1)
        pips = _ARENA_PIP.findall(inner)
        if pips and "".join(f"o{pip}" for pip in pips).lower() == inner.lower():
            return "".join("{" + pip.strip("()").upper() + "}" for pip in pips)
        return "{" + inner.upper() + "}"

    return re.sub(r"\{([^}]*)\}", symbols, cost)


# 2026-10-19 11:54:28 (match c8ea2b6c T19, ledger #90): Hired Claw's "{1}{R}: Put a
# +1/+1 counter on this creature. Activate only if an opponent lost life this turn
# and only once each turn." counted as a possible out (confidence 0.60) against 20
# flying damage at our 9 life. A ground creature growing changes nothing against
# fliers it can't block, and the opponent had lost no life that turn.
_SELF_PUMP = re.compile(
    r"^(?:put (?:a|an|one|two|three|\d+) \+1/\+1 counters? on (?:~|this creature)"
    r"|(?:~|this creature) gets \+\d+/\+\d+ until end of turn)$"
)
_ACTIVATION_RIDER = re.compile(r"^activate (?:this ability )?only\b")
_IF_OPPONENT_LOST_LIFE = re.compile(r"\bactivate (?:this ability )?only if an opponent lost life this turn\b")


def _self_pump_only(effect: str) -> bool:
    """The ability only makes its own creature bigger (its "activate only ..." riders aside)."""
    sentences = [part.strip() for part in re.split(r"\.\s*", effect) if part.strip()]
    return (
        bool(sentences)
        and bool(_SELF_PUMP.match(sentences[0]))
        and all(_ACTIVATION_RIDER.match(part) for part in sentences[1:])
    )


def _opponent_lost_life_this_turn(state: dict, opponent: int | None, turn: int) -> bool | None:
    """Whether the log shows the opponent losing life this turn (None: the record can't tell)."""
    events = state.get("recent_events")
    if not isinstance(events, list) or opponent is None or not turn:
        return None
    dicts = [e for e in events if isinstance(e, dict)]
    for event in dicts:
        if event.get("type") != "life_changed" or _int(event.get("turn")) != turn:
            continue
        affected = {_int(seat) for seat in event.get("affected_ids") or []}
        changes = (event.get("details") or {}).get("life")
        changes = changes if isinstance(changes, list) else [changes]
        if opponent in affected and any((_int(change) or 0) < 0 for change in changes):
            return True
    if dicts and _int(dicts[0].get("turn")) == turn:
        return None  # the bounded buffer may have dropped this turn's earlier events
    return False


def _harmless_card(card: dict, text: str, *, allow_counter_outs: bool = False) -> bool:
    """A card that cannot stop the threat: pure card draw, selection, ramp or (on board) spell counter."""
    if not text.strip():
        return False  # unknown text is never harmless
    stripped = _PROTECTION_GRANT.sub(" ", text)
    if stripped != text and _harmless_text(stripped):
        return True  # only grants our creatures protection from a colour (#211)
    role = card_role(card)
    if role in _HARMLESS_ROLES:
        return _harmless_text(text)
    if role == "counter":
        if allow_counter_outs:
            return False  # counterspells stop an active lethal spell on the stack
        return _harmless_text(_PURE_COUNTER.sub(" ", text))
    return False


def _faces(card: dict) -> list[dict]:
    """The castable faces of a card: an adventure, a modal DFC or a split card has two."""
    costs = [part.strip() for part in str(card.get("mana_cost") or "").split("//")]
    types = [part.strip() for part in str(card.get("type_line") or "").split("//")]
    count = max(len(costs), len(types))
    if count < 2:
        return [card]
    texts = _FACE_SPLIT.split(str(card.get("oracle_text") or ""))
    faces = []
    for index in range(count):
        face = dict(card)
        face["mana_cost"] = costs[index] if index < len(costs) else ""
        face["type_line"] = types[index] if index < len(types) else str(card.get("type_line") or "")
        face["card_types"] = []  # the type line speaks for this face alone
        if len(texts) == count:
            face["oracle_text"] = texts[index]
        faces.append(face)
    return faces


def _mana_pool_sources(player: dict) -> tuple[list, bool]:
    """Floating mana as wildcard sources; (sources, understood)."""
    pool = player.get("mana_pool")
    if not pool:
        return [], True
    wildcard = SimpleNamespace(produces=frozenset("WUBRGC"), name="floating mana")
    if isinstance(pool, dict):
        total = 0
        for value in pool.values():
            amount = _int(value)
            if amount is None:
                return [wildcard] * 2, False
            total += max(0, amount)
        return [wildcard] * total, True
    if isinstance(pool, list):
        return [wildcard] * len(pool), True
    return [wildcard], False


@dataclass
class _Outs:
    outs: list[str] = field(default_factory=list)
    caps: list[tuple[float, str]] = field(default_factory=list)
    # (name, spare mana after casting) for castable draw/selection.
    digs: list[tuple[str, int]] = field(default_factory=list)


def _castable_faces(
    card: dict,
    *,
    flash_granted: bool,
    sorcery_window: bool,
    sources: list,
    life: int | None,
    allow_counter_outs: bool = False,
) -> tuple[str | None, list[tuple[str, int]]]:
    """('instant speed' | 'castable now', or None) for the card's best face, plus digs."""
    digs: list[tuple[str, int]] = []
    faces = _faces(card)
    for face in faces:
        if _is_land(face) and not _is_creature(face):
            continue
        if not _types(face).strip():
            return "unknown card", digs
        cost = str(face.get("mana_cost") or "")
        if not cost.strip() and len(faces) > 1:
            continue  # a transformed back face is never cast from hand
        info = hand_card(face)
        instant = info.instant_speed or flash_granted
        if not (instant or sorcery_window):
            continue
        text = _text(face)
        free = not cost.strip() or bool(_ALT_COST.search(text))
        if not free and not _affordable(cost, sources, life):
            continue
        if _harmless_card(face, text, allow_counter_outs=allow_counter_outs):
            if card_role(face) in _DIG_ROLES:
                spare = len(sources) - (0 if free else _mana_needed(cost, life))
                digs.append((_name(card), spare))
            continue
        return ("instant speed" if instant else "castable now"), digs
    return None, digs


def _scan_outs(
    state: dict,
    *,
    local: int,
    turn: int,
    our_turn: bool,
    sorcery_window: bool,
    battlefield: list[dict],
    ours: list[dict],
    our_life: int | None,
    opponent: int | None = None,
    evasive: list[dict] | tuple = (),
    combat_ahead: bool = False,
    allow_counter_outs: bool = False,
) -> _Outs:
    """Possible outs (names), digs, and confidence caps for things we cannot rule out.

    ``evasive``: their attackers our blockers can't stop; when they alone kill
    us and none of our attacks comes first (``combat_ahead``), a creature
    ability that only makes that creature bigger is no out unless the creature
    could block one of them (ledger #90).
    """
    found = _Outs()
    outs, caps = found.outs, found.caps
    ours_permanents = [c for c in battlefield if _controller(c) == local]
    sources = [s for c in ours_permanents if not c.get("is_tapped") for s in _sources_of(c, turn)]
    player = _player_of(state, local)
    floating, understood = _mana_pool_sources(player)
    sources += floating
    if not understood:
        caps.append((_MAYBE, "floating mana in an unknown shape"))
    flash_granted = any(_FLASH_GRANT.search(_text(c)) for c in ours_permanents)

    hand = state.get("hand")
    if not isinstance(hand, list):
        caps.append((_LIKELY_OUT, "our hand is unknown"))
        hand = []
    # Our main phase with the land drop unused: a land from hand is one more
    # mana, and it triggers landfall.
    lands_played = _int(player.get("lands_played"))
    land_drop = sorcery_window and our_turn and not lands_played
    playable_lands = [
        c
        for c in hand
        if isinstance(c, dict)
        and _is_land(c)
        and not _is_creature(c)
        and "//" not in str(c.get("type_line") or "")
    ]
    if land_drop and playable_lands:
        untapped = [c for c in playable_lands if not _enters_tapped(c, ours_permanents)]
        if untapped:
            best = max(untapped, key=lambda c: len(_land_colors(c)))
            sources.append(SimpleNamespace(produces=frozenset(_land_colors(best) or {"C"}), name=_name(best)))
        landfall = next(
            (
                c
                for c in ours_permanents
                if _LANDFALL.search(_text(c)) and not _harmless_text(_LANDFALL.split(_text(c), 1)[-1])
            ),
            None,
        )
        if landfall is not None:
            outs.append(f"play a land ({_name(landfall)} landfall)")

    # Hand: spells we can cast now, and abilities that work from hand.
    for card in hand:
        if not isinstance(card, dict):
            caps.append((_LIKELY_OUT, "a card in hand is unknown"))
            continue
        name, text = _name(card), _text(card)
        for cost, effect in _hand_abilities(card, text):
            if not _affordable(cost, sources, our_life):
                continue
            if _harmless_text(_PROTECTION_GRANT.sub(" ", effect)):
                if "draw" in effect:
                    found.digs.append((name, len(sources) - _mana_needed(cost, our_life)))
                continue
            outs.append(f"{name} (from hand: {_printed_cost(cost)})")
        how, digs = _castable_faces(
            card,
            flash_granted=flash_granted,
            sorcery_window=sorcery_window,
            sources=sources,
            life=our_life,
            allow_counter_outs=allow_counter_outs,
        )
        found.digs.extend(digs)
        if how:
            outs.append(f"{name} ({how})")

    # Command zone: a commander we can cast at its taxed cost. 2026-11-09 23:42
    # (match c74c0266): Laelia had died six times and cost {12}{R}; the base
    # {2}{R} counted, "possible out: Laelia (command zone, castable now)" held
    # the estimate at 0.60 through our whole turn at 5 life against 19 damage,
    # and the countdown only started on their turn, too late to finish.
    casts_by_card = state.get("commander_casts") or {}
    for card in state.get("command") or []:
        if not isinstance(card, dict) or _owner(card) != local:
            continue
        if _EMBLEM.search(_types(card)) or "emblem" in str(card.get("object_kind") or "").lower():
            continue
        casts = _int(card.get("commander_casts"))
        if casts is None and isinstance(casts_by_card, dict):
            grp = card.get("grp_id")
            casts = _int(casts_by_card.get(grp, casts_by_card.get(str(grp))))
        if casts:
            tax = "{" + str(2 * casts) + "}"
            card = dict(
                card,
                mana_cost=" // ".join(
                    tax + part.strip()
                    for part in str(card.get("mana_cost") or "").split("//")
                    if part.strip()
                ),
            )
        how, _ = _castable_faces(
            card,
            flash_granted=flash_granted,
            sorcery_window=sorcery_window,
            sources=sources,
            life=our_life,
            allow_counter_outs=allow_counter_outs,
        )
        if how:
            outs.append(f"{_name(card)} (command zone, {how})")

    evasive_lethal = our_life is not None and sum(b["power"] for b in evasive) >= our_life
    can_stop = [b for b in evasive if not b.get("_unblockable")]

    # Battlefield: activated abilities, crew, sorcery-speed keywords, statics.
    for card in ours_permanents:
        name, text, types = _name(card), _text(card), _types(card)
        tapped = bool(card.get("is_tapped"))
        token = "token" in types or "token" in str(card.get("object_kind") or "").lower()
        if not text.strip() and not token and not _is_land(card) and not _is_creature(card):
            caps.append((_MAYBE, f"{name} has unknown rules text"))
        for cost, effect in _abilities(text):
            if _HAND_COST.search(cost) or _GRAVE_COST.search(cost) or _MANA_EFFECT.match(effect):
                continue  # works only from hand/graveyard, or makes mana
            if _TAP_COST.search(cost) and tapped:
                continue
            loyalty = bool(_LOYALTY_COST.match(cost))
            if (loyalty or "activate only as a sorcery" in effect) and not sorcery_window:
                continue
            if "activate only during your turn" in effect and not our_turn:
                continue
            if _harmless_text(_PROTECTION_GRANT.sub(" ", effect)) or not _affordable(cost, sources, our_life):
                continue
            if (
                _IF_OPPONENT_LOST_LIFE.search(effect)
                and _opponent_lost_life_this_turn(state, opponent, turn) is False
            ):
                continue
            if _self_pump_only(effect) and evasive_lethal and not combat_ahead:
                body = next((b for b in ours if b.get("_card") is card), None)
                if body is None or not (_reach_or_flying(body) and can_stop):
                    continue
            outs.append(f"{name} (ability: {_printed_cost(cost)})")
        crew = re.search(r"\bcrew (\d+)", text)
        if crew and not tapped:
            need = int(crew.group(1))
            power = sum(b["power"] for b in ours if not b["_tapped"] and b["_card"] is not card)
            if power >= need:
                outs.append(f"{name} (crew {need})")
        if sorcery_window and _SORCERY_KEYWORDS.search(text):
            outs.append(f"{name} (equip/level ability)")
        protective = _PROTECTIVE.search(text)
        if protective:
            caps.append((_LIKELY_OUT, f"{name}: '{protective.group(0)}'"))
        if _is_creature(card) and has_combat_keyword(card, "lifelink"):
            caps.append((0.8, f"{name} has lifelink"))

    # Graveyard and exile: cards we may still cast or activate.
    for card in state.get("graveyard") or []:
        if not isinstance(card, dict) or _owner(card) != local:
            continue
        name, text = _name(card), _text(card)
        if _GRAVE_CAST.search(text):
            instant = hand_card(card).instant_speed or flash_granted
            if (instant or sorcery_window) and not _harmless_card(
                card, text, allow_counter_outs=allow_counter_outs
            ):
                outs.append(f"{name} (from graveyard)")
        for cost, effect in _abilities(text):
            if not _GRAVE_COST.search(cost) or _harmless_text(effect):
                continue
            if "activate only as a sorcery" in effect and not sorcery_window:
                continue
            if _affordable(cost, sources, our_life):
                outs.append(f"{name} (graveyard ability: {_printed_cost(cost)})")
    for card in state.get("exile") or []:
        if not isinstance(card, dict) or _owner(card) != local:
            continue
        name, text = _name(card), _text(card)
        if _EXILE_CAST.search(text) or "adventure" in _types(card):
            instant = hand_card(card).instant_speed or flash_granted
            if (instant or sorcery_window) and not _harmless_card(
                card, text, allow_counter_outs=allow_counter_outs
            ):
                outs.append(f"{name} (from exile)")
    outs[:] = list(dict.fromkeys(outs))
    return found


def _recent_effects(state: dict, *, local: int, turn: int) -> list[tuple[float, str]]:
    """Caps for what we cast or activated recently that the board cannot show.

    A resolved fog leaves only a card in our graveyard; Frost Breath leaves two
    tapped creatures that look like they untap. ``action_history`` (the log's
    UserActionTaken records) says what we did; the card's text says whether
    its effect may still be running: anything from this turn, and "next untap
    step" / "until your next turn" effects from the turn before.
    """
    history = state.get("action_history")
    if not isinstance(history, list):
        return [(_MAYBE, "what we did this turn is unknown")]
    caps: list[tuple[float, str]] = []
    entries = [e for e in history if isinstance(e, dict)]
    if len(entries) >= 50 and (_int(entries[0].get("turn")) or 0) >= turn - 1:
        caps.append((_MAYBE, "earlier actions this turn fell out of the action log"))
    texts: dict[str, list[str]] = {}
    for zone in ("graveyard", "exile", "battlefield", "stack", "hand", "command"):
        for card in state.get(zone) or []:
            if isinstance(card, dict) and _owner(card) == local:
                texts.setdefault(_name(card), []).append(_text(card))
    for entry in entries:
        if _int(entry.get("seat")) != local or str(entry.get("action") or "") not in ("Cast", "Activate"):
            continue
        when = _int(entry.get("turn")) or 0
        if when not in (turn, turn - 1):
            continue
        name = str(entry.get("card") or "") or "a card"
        known = texts.get(name)
        if not known or not any(t.strip() for t in known):
            if when == turn:
                caps.append((_LIKELY_OUT, f"we used {name} this turn and its effect is unknown"))
            continue
        pattern = _LINGERING if when == turn else _NEXT_TURN
        match = next((m for t in known if (m := pattern.search(t))), None)
        if match:
            ago = "this turn" if when == turn else "last turn"
            caps.append((_LIKELY_OUT, f"{name} ({ago}) may still protect us: '{match.group(0)}'"))
    return caps


# --- best case for us ----------------------------------------------------------------


def _counter_delta(card: dict) -> int:
    delta = 0
    counters = card.get("counters") or {}
    if isinstance(counters, dict):
        for kind, count in counters.items():
            key = str(kind).lower().replace("countertype_", "")
            amount = _int(count) or 0
            if key in ("p1p1", "+1/+1"):
                delta += amount
            elif key in ("m1m1", "-1/-1"):
                delta -= amount
    return delta


# A static "+N/+M" from an attached Aura or Equipment ("Enchanted creature gets +1/+0 and
# has lifelink and ward {2}."), not one that lasts a turn or depends on something.
_ATTACHED_BUFF = re.compile(r"\b(?:enchanted|equipped) creature gets ([+-]\d+)/([+-]\d+)")
_BUFF_CONDITION = re.compile(r"\buntil\b|\bfor each\b|\bas long as\b|\bwhere x\b|\bif\b|\bthis turn\b")


def _attached_buff(card: dict, attached: list[dict]) -> tuple[int, int]:
    """The static power/toughness the Auras and Equipment attached to ``card`` give it."""
    power = toughness = 0
    for source in attached:
        text = _text(source).replace("−", "-").replace("–", "-")
        for sentence in re.split(r"[.\n]", text):
            match = _ATTACHED_BUFF.search(sentence)
            if match is None or _BUFF_CONDITION.search(sentence):
                continue
            power += int(match.group(1))
            toughness += int(match.group(2))
    return power, toughness


def _printed_now(card: dict, attached: list[dict] | None = None) -> tuple[int, int] | None:
    """Printed power/toughness plus counters and attached Auras' static buffs, when the printed
    values are known.

    2026-10-19 match a9cd5a2e: Skyward Spider was 5/4 with Sheltered by Ghosts
    (+1/+0) on it; the best case counted it 3/3 once our turn ended, as if the
    Aura's buff wore off with the turn.
    """
    power, toughness = _int(card.get("printed_power")), _int(card.get("printed_toughness"))
    if power is None or toughness is None:
        return None
    delta = _counter_delta(card)
    buff = _attached_buff(card, attached or [])
    return power + delta + buff[0], toughness + delta + buff[1]


def _danger(card: dict) -> tuple[int, int]:
    evasive = has_combat_keyword(card, "flying") or bool(card.get("cant_be_blocked"))
    return (1 if evasive else 0, _int(card.get("power")) or 0)


def _best_case_view(
    state: dict, *, local: int, opponent: int, our_turn: bool, turn: int
) -> tuple[dict, list[tuple[float, str]], list[str]]:
    """The state with every unknown resolved in our favour, plus caps and notes."""
    caps: list[tuple[float, str]] = []
    notes: list[str] = []
    battlefield = [dict(c) if isinstance(c, dict) else c for c in state.get("battlefield") or []]
    cards = [c for c in battlefield if isinstance(c, dict)]
    theirs = [c for c in cards if _controller(c) == opponent and _is_creature(c)]
    removed: set[int] = set()

    # Attackers aimed at a planeswalker or a battle deal us nothing.
    attackers = [c for c in theirs if c.get("is_attacking")]
    if attackers and not our_turn:
        other_targets = [
            c
            for c in cards
            if ("planeswalker" in _types(c) and _controller(c) == local) or "battle" in _types(c)
        ]
        for card in attackers:
            target = _int(card.get("attack_target_id"))
            if not target:
                if other_targets:
                    caps.append(
                        (_LIKELY_OUT, f"{_name(card)} may be attacking {_name(other_targets[0])}, not us")
                    )
            elif target != local:
                removed.add(_int(card.get("instance_id")) or id(card))
                notes.append(f"{_name(card)} attacks something other than us")

    # Their turn before attacks: anything that may be summoning sick stays home.
    if attackers == [] and not our_turn:
        for card in theirs:
            entered = _int(card.get("turn_entered_battlefield"))
            owner = _int(card.get("owner_seat_id"))
            stolen = owner is not None and owner != _controller(card)
            unsure = entered is None or entered < 0
            if (card.get("summoning_sickness") or stolen or unsure) and entered != turn:
                card["turn_entered_battlefield"] = turn
                why = (
                    "is summoning sick"
                    if card.get("summoning_sickness")
                    else "changed control"
                    if stolen
                    else "may have just arrived"
                )
                notes.append(f"{_name(card)} {why}; assuming it can't attack")

    # Our turn: "until end of turn" changes are gone by their attack (an attached
    # Aura's or Equipment's static buff stays).
    if our_turn:
        on_card: dict[int, list[dict]] = {}
        for card in cards:
            host = _int(card.get("attached_to_id"))
            if host and ("aura" in _types(card) or "equipment" in _types(card)):
                on_card.setdefault(host, []).append(card)
        for card in cards:
            if not _is_creature(card):
                continue
            power, toughness = _int(card.get("power")), _int(card.get("toughness"))
            if power is None or toughness is None:
                continue
            mine = _controller(card) == local
            base = _printed_now(card, on_card.get(_int(card.get("instance_id")) or -1))
            if base is None:
                if not mine and (
                    card.get("modified_power") is not None or card.get("modified_toughness") is not None
                ):
                    caps.append((_MAYBE, f"{_name(card)} may be pumped only until end of turn"))
                continue
            if mine:
                new = (max(power, base[0]), max(toughness, base[1]))
            else:
                new = (min(power, base[0]), min(toughness, base[1]))
            if new != (power, toughness):
                card["power"], card["toughness"] = new
                notes.append(f"{_name(card)} counted as {new[0]}/{new[1]} once this turn ends")

    # An aura or equipment we can't place sits on their most dangerous creature.
    neutralized = {
        _int(c.get("attached_to_id"))
        for c in cards
        if _int(c.get("attached_to_id")) and _NEUTRALIZES.search(_text(c))
    }
    for card in cards:
        types = _types(card)
        if not ("aura" in types or "equipment" in types) or not _NEUTRALIZES.search(_text(card)):
            continue
        if _int(card.get("attached_to_id")) or _int(card.get("parent_instance_id")):
            continue
        candidates = [c for c in theirs if (_int(c.get("instance_id")) or id(c)) not in removed | neutralized]
        if not candidates:
            continue
        target = max(candidates, key=_danger)
        target_id = _int(target.get("instance_id")) or id(target)
        card["attached_to_id"] = target_id
        neutralized.add(target_id)
        notes.append(f"assuming {_name(card)} is on {_name(target)}")

    if removed:
        battlefield = [
            c
            for c in battlefield
            if not (isinstance(c, dict) and (_int(c.get("instance_id")) or id(c)) in removed)
        ]
    view = dict(state)
    view["battlefield"] = battlefield
    return view, caps, notes


# --- the estimate --------------------------------------------------------------------


def _stack_spell_x_value(item: dict) -> int | None:
    for container in (item, item.get("details"), item.get("metadata")):
        if not isinstance(container, dict):
            continue
        for key in ("x_value", "xValue", "chosen_x", "chosenX", "value_x", "X"):
            raw = container.get(key)
            if isinstance(raw, bool) or raw is None:
                continue
            val = _int(raw)
            if val is not None and val >= 0:
                return val
    return None


def _find_lethal_stack_spell(
    view: dict, *, local: int, opponent: int, our_life: int
) -> tuple[dict, int | None] | None:
    """Return ``(stack_item, damage_or_None_for_lose_game)`` for a confirmed lethal opponent spell."""
    stack = view.get("stack")
    if not isinstance(stack, list) or not stack:
        return None
    for item in stack:
        if not isinstance(item, dict) or _controller(item) != opponent:
            continue
        kind = f"{item.get('object_kind') or ''} {item.get('object_type') or ''}".lower()
        if "ability" in kind or "trigger" in kind:
            continue
        types = _types(item)
        if not ("instant" in types or "sorcery" in types):
            continue
        if any(pt in types for pt in _STACK_PERMANENT_TYPES):
            continue
        text = _text(item)
        if not text.strip() or _STACK_CONDITIONAL_GUARD.search(text):
            continue
        targets = [_int(t) for t in item.get("targeting") or ()]
        targets_us = local in targets
        if targets_us and _STACK_TARGET_LOSE_GAME.search(text):
            return item, None
        x_val = _stack_spell_x_value(item)
        dmg = 0
        patterns = (
            (_STACK_TARGET_DMG, True),
            (_STACK_TARGET_LOSS, True),
            (_STACK_EACH_DMG, False),
            (_STACK_EACH_LOSS, False),
        )
        for pat, needs_target in patterns:
            if needs_target and not targets_us:
                continue
            for match in pat.finditer(text):
                tok = match.group(1).lower()
                if tok == "x":
                    if x_val is None:
                        continue
                    amt = x_val
                else:
                    amt = int(tok)
                dmg = max(dmg, amt)
        if dmg >= our_life:
            return item, dmg
    return None


def _lethal_stack_estimate(
    view: dict,
    *,
    local: int,
    opponent: int,
    turn: int,
    our_turn: bool,
    our_life: int,
    battlefield: list[dict],
    ours: list[dict],
    base_caps: list[tuple[float, str]],
    facts: dict[str, Any],
) -> LossEstimate | None:
    """Evaluate a confirmed lethal opponent spell currently on the stack.

    Counts castable counterspells, instant-speed lifegain/prevention/hexproof,
    and activated abilities as outs (``sorcery_window=False`` because the stack
    is non-empty). Returns None when no confirmed lethal spell is on the stack.
    """
    found = _find_lethal_stack_spell(view, local=local, opponent=opponent, our_life=our_life)
    if found is None:
        return None
    lethal_item, dmg = found
    spell_name = _name(lethal_item)
    caps = list(base_caps)

    # Check any OTHER stack items (ours, or opponent spells that could alter resolution).
    other_stack = [item for item in (view.get("stack") or []) if item is not lethal_item]
    if other_stack:
        caps.extend(_stack_caps({**view, "stack": other_stack}, local=local, opponent=opponent))

    scan = _scan_outs(
        view,
        local=local,
        turn=turn,
        our_turn=our_turn,
        sorcery_window=False,
        battlefield=battlefield,
        ours=ours,
        our_life=our_life,
        opponent=opponent,
        evasive=(),
        combat_ahead=False,
        allow_counter_outs=True,
    )
    caps.extend(scan.caps)
    outs = scan.outs
    if outs:
        caps.append((_LIKELY_OUT, "possible out: " + ", ".join(outs[:3])))
    dig = next((name for name, spare in scan.digs if spare >= 1), None)
    if dig:
        caps.append((_MAYBE, f"{dig} could dig for an answer with mana to spare"))
    caps.extend(_recent_effects(view, local=local, turn=turn))
    pending = str(view.get("pending_decision") or "").strip()
    if pending.lower() not in _BENIGN_DECISIONS:
        caps.append((0.7, f"a decision is in progress ({pending})"))

    stack_facts = dict(facts)
    stack_facts.update(
        outs=outs,
        confirmed_lethal=True,
        projected_only=False,
        lethal_stack_spell=spell_name,
        lethal_stack_damage=dmg,
    )
    confidence = min([DEAD_CONFIDENCE] + [cap for cap, _ in caps])
    blockers = [why for cap, why in sorted(caps, key=lambda item: item[0])]
    if confidence >= DEFAULT_THRESHOLD:
        if dmg is None:
            reason = (
                f"Concede: their {spell_name} on the stack causes you to lose the game, "
                "and nothing you can cast stops it."
            )
        else:
            reason = (
                f"Concede: their {spell_name} on the stack deals {dmg} vs your {our_life} life, "
                "and nothing you can cast stops it."
            )
    else:
        reason = f"Lethal spell on stack ({spell_name}), but " + blockers[0]
    return LossEstimate(confidence, reason, stack_facts, blockers)


def estimate_loss(state: Any, *, require_confirmed_lethal: bool = False) -> LossEstimate:
    """Confidence that confirmed lethal on the stack or combat kills us (see module doc)."""
    try:
        return _estimate(state, require_confirmed_lethal=require_confirmed_lethal)
    except Exception as error:  # never let the concede check break the coaching loop
        logger.debug("loss estimate failed: %s", error, exc_info=True)
        return _none(f"estimate failed: {error}")


def _estimate(state: Any, *, require_confirmed_lethal: bool = False) -> LossEstimate:
    not_live = game_not_live(state)
    if not_live:
        return _none(not_live)
    controlled = state.get("controlled_turn")
    if isinstance(controlled, dict) and any(controlled.values()):
        return _none("a player's turn is being controlled")
    local, opponent = _seats(state)
    if local is None or opponent is None:
        return _none("seats unknown")
    our_life, opp_life = _known_life(state, local), _known_life(state, opponent)
    if our_life is None or opp_life is None:
        return _none("life totals unknown")

    normalized = normalize_phases(state)
    turn_info = normalized.get("turn") or {}
    turn = _int(turn_info.get("turn_number")) or 0
    phase, step = str(turn_info.get("phase") or ""), str(turn_info.get("step") or "")
    our_turn = _int(turn_info.get("active_player")) == local
    view, caps, notes = _best_case_view(
        normalized, local=local, opponent=opponent, our_turn=our_turn, turn=turn
    )
    assessment = assess(view)
    if assessment is None:
        return _none("board assessment unavailable")

    facts: dict[str, Any] = {
        "turn": turn,
        "phase": phase,
        "step": step,
        "our_turn": our_turn,
        "our_life": our_life,
        "opp_life": opp_life,
        "their_clock": assessment.their_clock,
        "dead_in": assessment.dead_in,
        "opp_lethal_on_board": assessment.opp_lethal_on_board,
    }
    if notes:
        facts["assumed"] = notes

    battlefield = [c for c in view.get("battlefield") or [] if isinstance(c, dict)]
    attached: dict[int, list[dict]] = {}
    for card in battlefield:
        target = _int(card.get("attached_to_id"))
        if target:
            attached.setdefault(target, []).append(card)
    our_rules, their_rules = _side_rules(battlefield, local), _side_rules(battlefield, opponent)
    ours: list[dict] = []
    theirs: list[dict] = []
    for card in battlefield:
        if not _is_creature(card):
            continue
        mine = _controller(card) == local
        body = _body(card, turn, our_rules if mine else their_rules, attached=attached)
        if body is None:
            if mine:
                caps.append((_MAYBE, f"{_name(card)} has unknown power/toughness"))
            continue
        (ours if mine else theirs).append(body)
    declared = not our_turn and any(b["_attacking"] for b in theirs)
    annotate_attack(theirs, battlefield, opponent, untapped_only=not our_turn, declared=declared)

    # Active confirmed lethal spell on the stack (e.g. burn targeting us, lose-the-game).
    stack_est = _lethal_stack_estimate(
        view,
        local=local,
        opponent=opponent,
        turn=turn,
        our_turn=our_turn,
        our_life=our_life,
        battlefield=battlefield,
        ours=ours,
        base_caps=caps,
        facts=facts,
    )
    if stack_est is not None:
        return stack_est

    # --- when does their next attack come, and can we win first? ---------------
    combat_done = phase in ("Phase_Main2", "Phase_Ending") or (
        phase == "Phase_Combat" and step in _COMBAT_DONE_STEPS
    )
    decision_ctx = view.get("decision_context") if isinstance(view.get("decision_context"), dict) else {}
    in_declare_blockers = (
        str(decision_ctx.get("type") or "").strip().lower() == "declare_blockers"
        or str(view.get("pending_decision") or "").strip().lower() == "declare blockers"
        or step in ("Step_DeclareBlock", "Step_DeclareBlockers")
    )
    confirmed_attack = bool(
        declared
        and not our_turn
        and not combat_done
        and step != "Step_FirstStrikeDamage"
        and (phase == "Phase_Combat" or in_declare_blockers)
    )
    facts["confirmed_lethal"] = confirmed_attack
    facts["projected_only"] = not confirmed_attack
    sorcery_window = our_turn and phase in ("Phase_Main1", "Phase_Main2")
    if not phase:
        caps.append((0.5, "phase unknown"))
    if our_turn:
        if phase == "Phase_Beginning":
            caps.append((_LIKELY_OUT, "our draw step may still find an out"))
        if not combat_done:
            if assessment.lethal_now:
                return _none("we have lethal on board", **facts)
            attacking = [b for b in ours if b["_attacking"]]
            able = attacking or [b for b in ours if not b["_tapped"] and not b["_sick"] and b["_can_attack"]]
            power = sum(b["power"] * (2 if has_combat_keyword(b, "double strike") else 1) for b in able)
            if not attacking:
                power += _castable_haste_power(normalized, local, turn, battlefield)
            facts["our_unblocked_power"] = power
            if power >= opp_life:
                return _none("an unblocked all-in attack would kill them first", **facts)
            reach = next(
                (c for c in battlefield if _controller(c) == local and _HIDDEN_REACH.search(_text(c))), None
            )
            if reach is not None:
                found = _HIDDEN_REACH.search(_text(reach))
                caps.append(
                    (_MAYBE, f"our attack may deal more than its power ({_name(reach)}: '{found.group(0)}')")
                )
        when = "their next attack"
        life_after = assessment.lookahead[0].life_after if assessment.lookahead else None
    else:
        if combat_done:
            caps.append((0.5, "our turn (untap and draw) comes before their next attack"))
        if step == "Step_FirstStrikeDamage":
            caps.append((0.5, "first-strike damage was just dealt; the rest of this combat is unclear"))
        elif step == "Step_CombatDamage":
            caps.append((0.5, "combat damage is being dealt; the rest of this combat is unclear"))
        when = "this attack"
        life_after = assessment.our_life_now_attack

    if require_confirmed_lethal and not confirmed_attack:
        # Phase 2 calibration: never auto-concede on projected pre-combat attacks
        # before the opponent actually declares lethal attackers (advisory <= 0.85).
        caps.append((_PROJECTED_ATTACK_CAP, "projected pre-combat attack (attackers not yet declared)"))

    if not (assessment.opp_lethal_on_board and assessment.dead_in == 1):
        return _none("not dead next attack", **facts)
    if life_after is None and confirmed_attack:
        declared_atks = [b for b in theirs if b["_attacking"]]
        avail_blks = [b for b in ours if not b["_tapped"] and b["_can_block"]]
        if declared_atks:
            life_after = _most_chumped_life(declared_atks, avail_blks, our_life)
    timing_known = life_after is not None
    if life_after is None:
        caps.append((0.5, "their attack timing is unclear"))
        life_after = 0  # a bare kill; the cap keeps this below any threshold
    through = our_life - life_after

    # Who can attack in that combat, and what flies over or past our blockers.
    if our_turn:
        their_able = [b for b in theirs if b["_can_attack"]]
        stuck = [b for b in their_able if b["_tapped"] and _stays_tapped(b["_card"], attached)]
        if stuck:
            caps.append((_LIKELY_OUT, f"{_name(stuck[0]['_card'])} may not untap"))
        our_blockers = [b for b in ours if not b["_tapped"] and b["_can_block"]]
    else:
        attacking = [b for b in theirs if b["_attacking"]]
        their_able = attacking or [
            b for b in theirs if not b["_tapped"] and not b["_sick"] and b["_can_attack"]
        ]
        our_blockers = [b for b in ours if not b["_tapped"] and b["_can_block"]]
    multi = next((b for b in our_blockers if _MULTI_BLOCK.search(_text(b["_card"]))), None)
    if multi is not None and len(their_able) > 1:
        caps.append((_MAYBE, f"{multi['name']} can block more than one attacker"))
    # Their engines on that turn (ledger #133, #143): drains hit us whatever we block and their
    # creatures grow before the attack, as the assessment's projection counts them. They are a
    # projection, not a certainty: a kill that needs them is a maybe.
    drain, growth, engine_notes = _their_turn_engines(
        view,
        local,
        opponent,
        battlefield,
        theirs,
        our_turn=our_turn,
        declared=any(b["_attacking"] for b in theirs),
    )
    grown = _counter_damage(growth, their_able)
    their_able = [
        {**b, "power": b["power"] + n, "toughness": b["toughness"] + n}
        if (n := growth.get(b["instance_id"], 0))
        else b
        for b in their_able
    ]
    if (drain or grown) and life_after + drain + grown > 0:
        caps.append((_MAYBE, f"their engines decide it ({', '.join(engine_notes)})"))
    # What their attack adds (ledger #191, #193, #194), as the assessment's projection plays it:
    # Treasure-fed and mana pumps, attack-trigger grants (Harbin's +1/+1 and flying; for an attack
    # under way they are in the snapshot) and an extra combat (Aurelia).
    their_able = attack_bodies(their_able, declared=declared)
    extra = extra_combats(their_able, declared=declared)
    again = [
        b for b in their_able if extra is not None and (extra.untap_all or has_combat_keyword(b, "vigilance"))
    ]
    air_cover = any(_reach_or_flying(b) for b in our_blockers)
    evasive = [b for b in their_able if b["_unblockable"] or (_flying(b) and not air_cover)]
    evasive_power = sum(b["power"] for b in evasive) + sum(b["power"] for b in evasive if b in again)
    facts.update(
        through=through,
        life_after=life_after,
        evasive_power=evasive_power,
        evasive=[f"{b['name']} {b['power']}/{b['toughness']}" for b in evasive],
    )
    # Ledger #52 (match a9cd5a2e review): the margin is the most defensive play's,
    # not the projected best line's. That line may race (attack with the only
    # creature that could chump), and the block solver stops chumping once every
    # block loses (a lost game scores the same however much gets through). So the
    # margin takes the line that leaves us the most life, and every blocker
    # chumping where it stops the most: an exactly lethal board with a chump is
    # a thin margin, not a concede.
    margin_life = life_after
    if timing_known:
        defensive = _most_life_after(assessment, our_turn=our_turn)
        chumped = _most_chumped_life(their_able, our_blockers, our_life)
        if again:  # the extra combat: every blocker again (an upper bound: chump blockers die)
            chumped = _most_chumped_life(again, our_blockers, chumped)
        chumped -= drain
        margin_life = max(life_after, chumped, life_after if defensive is None else defensive)
        if margin_life > life_after:
            facts["defensive_life_after"] = margin_life
    clear_margin = margin_life <= -2 or evasive_power + drain >= our_life
    if not clear_margin:
        caps.append((_MAYBE, f"thin margin: {our_life - margin_life} through vs {our_life} life"))

    # --- outs and unknowns ------------------------------------------------------
    # Ledger #213 (match a96ed16a): while our own attack is planned or already
    # declared but unresolved, a post-block Sneak could still win this very
    # combat; conceding before it resolves would throw a won game away. The
    # hold is bounded by the combat itself: once it is over (Main2 /
    # Step_EndCombat) the estimate above stands unchanged and the concede
    # proceeds if we are still dead.
    if our_turn and phase == "Phase_Combat" and step in ("Step_DeclareAttack", "Step_DeclareBlockers"):
        hold = _sneak_hold_text(
            view, ours=ours, theirs=theirs, opp_life=opp_life, battlefield=battlefield, local=local
        )
        if hold:
            caps.append((_LIKELY_OUT, hold))
    scan = _scan_outs(
        view,
        local=local,
        turn=turn,
        our_turn=our_turn,
        sorcery_window=sorcery_window,
        battlefield=battlefield,
        ours=ours,
        our_life=our_life,
        opponent=opponent,
        evasive=evasive,
        combat_ahead=our_turn and not combat_done,
    )
    caps.extend(scan.caps)
    outs = scan.outs
    if outs:
        caps.append((_LIKELY_OUT, "possible out: " + ", ".join(outs[:3])))
    dig = next((name for name, spare in scan.digs if spare >= 1), None)
    if dig:
        caps.append((_MAYBE, f"{dig} could dig for an answer with mana to spare"))
    caps.extend(_recent_effects(view, local=local, turn=turn))
    facts["outs"] = outs
    caps.extend(_stack_caps(view, local=local, opponent=opponent))
    pending = str(view.get("pending_decision") or "").strip()
    if pending.lower() not in _BENIGN_DECISIONS:
        caps.append((0.7, f"a decision is in progress ({pending})"))

    confidence = min([DEAD_CONFIDENCE] + [cap for cap, _ in caps])
    blockers = [why for cap, why in sorted(caps, key=lambda item: item[0])]
    spoken_through = (
        our_life - margin_life
        if timing_known and margin_life > life_after and evasive_power + drain < our_life
        else through
    )
    if confidence >= DEFAULT_THRESHOLD:
        reason = _concede_reason(evasive, spoken_through, our_life, when)
    else:
        numbers = f" ({spoken_through} through vs {our_life} life)" if timing_known else ""
        reason = f"Dead next attack{numbers}, but " + blockers[0]
    return LossEstimate(confidence, reason, facts, blockers)


def _sneak_hold_text(
    view: dict,
    *,
    ours: list[dict],
    theirs: list[dict],
    opp_life: int,
    battlefield: list[dict],
    local: int | None,
) -> str | None:
    """The post-block Sneak line still ahead this combat when it kills them (#213), as text.

    Two shapes: the attack is only planned (our declare-attackers step,
    ``sneak_main_hold``'s own line) or already declared with blocks not in yet
    (their best blocks against our attackers are what the Sneak follows). Mana
    is checked by count, not colour: an unpayable hold would only delay the
    concede until the combat ends, while a missed one concedes a won game.
    """
    try:
        from arenamcp.sneak import entry_power, sneak_attack, sneak_casts, sneak_main_hold

        mana = sum(
            1
            for card in battlefield
            if isinstance(card, dict)
            and _controller(card) == local
            and _is_land(card)
            and not card.get("is_tapped")
        )
        casts = [cast for cast in sneak_casts(view) if cast.mana_value <= mana]
        if not casts:
            return None
        attacking = [b for b in ours if b["_attacking"]]
        if attacking:
            # The attack is under way: the Sneak follows their best blocks
            # against it (their untapped creatures; blocks are not declared yet).
            blockers = [b for b in theirs if not b["_tapped"]]
            creatures = len(ours)
            best: tuple[int, int] | None = None
            for cast in casts:
                power = entry_power(cast.card, creatures)
                without, with_sneak = sneak_attack(attacking, blockers, opp_life, power)
                if with_sneak <= without or with_sneak < opp_life:
                    continue
                if best is None or with_sneak > best[1]:
                    best = (without, with_sneak)
            if best is None:
                return None
            names = ", ".join(cast.name for cast in casts)
            return (
                f"Sneak {names} after blocks could win this combat "
                f"({best[0]} through now, {best[1]} with it vs their {opp_life} life)"
            )
        hold = sneak_main_hold(view, declare_step=True)
        if hold is None or not hold.lethal:
            return None
        return f"Sneak {hold.cast.name} after blocks could win this combat ({hold.text()})"
    except Exception:
        logger.debug("sneak hold check failed", exc_info=True)
        return None


def _counter_damage(growth: dict[int, int], their_able: list[dict]) -> int:
    """The damage their beginning-of-combat +1/+1 counters add to the attack (#199(b), #198).

    Each counter is +1 power; a double striker deals it twice, so its counters
    count double towards the cap (the power/toughness bump on the bodies stays
    +1/+1 per counter — that is what the blocks face).
    """
    return sum(
        n * (2 if has_combat_keyword(b, "double strike") else 1)
        for b in their_able
        if (n := growth.get(b["instance_id"], 0))
    )


def _their_turn_engines(
    view: dict,
    local: int,
    opponent: int,
    battlefield: list[dict],
    theirs: list[dict],
    *,
    our_turn: bool,
    declared: bool,
) -> tuple[int, dict[int, int], list[str]]:
    """(their drains on the turn of their next attack, +1/+1 counters by creature id before it,
    names) as the assessment counts them (``board_assessment.their_clock_engines``): on our turn
    their whole turn is ahead; on theirs, the drains still to come before their attack is
    declared and no growth (that turn's is in the snapshot)."""
    from arenamcp.board_model import annotate_engines, engines_of, their_draws

    engines = engines_of(battlefield, local, opponent, draws=their_draws(view))
    if engines is None:
        return 0, {}, []
    annotate_engines(theirs, engines)
    turn_info = view.get("turn") if isinstance(view.get("turn"), dict) else {}
    phase = str(turn_info.get("phase") or "")
    step = str(turn_info.get("step") or "")
    after_upkeep = not our_turn and (phase not in ("", "Phase_Beginning") or step == "Step_Draw")
    # A beginning-of-combat counter trigger still on the stack grows them before the attack too
    # (#199(c), ledger #198): Step_BeginCombat is where it resolves; by Step_DeclareAttack it is
    # in the snapshot.
    before_combat = phase in ("Phase_Beginning", "Phase_Main1") or (
        phase == "Phase_Combat" and step in ("", "Step_BeginCombat")
    )
    if after_upkeep:
        drain = engines.static_drain_after_upkeep + sum(
            b.get("_drain_after_upkeep", b.get("_drain") or 0) for b in theirs
        )
    else:
        drain = engines.static_drain + sum(b.get("_drain") or 0 for b in theirs)
    growth: dict[int, int] = {}
    if not our_turn:
        drain = 0 if declared else drain
        if before_combat and not declared:
            growth = {b["instance_id"]: b["_combat_growth"] for b in theirs if b.get("_combat_growth")}
        # (this turn's tokens: what their activations can still pay for)
        tokens = sum(
            engines.body_tokens(b.get("_card") or b, mana=engines.mana_now, activated=True)[0] for b in theirs
        )
    else:
        growth = {
            b["instance_id"]: n
            for b in theirs
            if (n := (b.get("_growth") or 0) + (b.get("_combat_growth") or 0))
        }
        tokens = sum(b.get("_tokens") or 0 for b in theirs)
    creatures = {b["name"] for b in theirs}
    notes = [
        f"{b['name']} drains {d}"
        for b in theirs
        if drain and (d := b.get("_drain_after_upkeep" if after_upkeep else "_drain", b.get("_drain") or 0))
    ]
    notes += [f"{b['name']} +{n}/+{n}" for b in theirs if (n := growth.get(b["instance_id"]))]
    notes += [name for name in engines.names if drain and name.split(" (")[0] not in creatures]
    # Their reach this turn (match b62b73fc): a sacrifice outlet turns each creature of theirs,
    # the tokens they make included, into damage at instant speed (Goblin Bombardment).
    reach = engines.reach(len(theirs) + tokens)
    if reach:
        drain += reach
        notes.append(f"sacrifice outlet: {engines.outlet} a creature, {reach} with {len(theirs) + tokens}")
    return drain, growth, notes


def _most_chumped_life(attackers: list[dict], blockers: list[dict], life: int) -> int:
    """Our life after ``attackers`` hit if ``blockers`` block to stop the most damage (an upper bound).

    A chump stops a whole non-trampling attacker, a trampler only up to the
    blocker's toughness; double strike hits twice; a lifelink blocker that
    blocks heals its power. The most damage blocks can stop is a max flow
    (blocker -> attacker it may block -> the attacker's damage), which is never
    less than the best real assignment, so the result never understates our
    life. Menace is ignored (in our favour).
    """
    from arenamcp.board_assessment import _lifelink
    from arenamcp.combat_solver import _can_block

    def hits(attacker: dict) -> int:
        return max(0, attacker["power"]) * (2 if has_combat_keyword(attacker, "double strike") else 1)

    damage = [hits(a) for a in attackers]
    stop = [
        [
            (min(damage[j], max(0, b["toughness"])) if has_combat_keyword(a, "trample") else damage[j])
            if _can_block(a, b)
            else 0
            for j, a in enumerate(attackers)
        ]
        for b in blockers
    ]
    heal = sum(max(0, b["power"]) for i, b in enumerate(blockers) if any(stop[i]) and _lifelink(b))
    stopped = _max_flow([max(row, default=0) for row in stop], stop, damage)
    return life + heal - max(0, sum(damage) - stopped)


def _max_flow(supply: list[int], capacity: list[list[int]], demand: list[int]) -> int:
    """Max flow source -> left i (``supply[i]``) -> right j (``capacity[i][j]``) -> sink (``demand[j]``)."""
    left, right = len(supply), len(demand)
    flow = [[0] * right for _ in range(left)]
    sent, taken = [0] * left, [0] * right
    total = 0
    while True:
        # Breadth-first search for an augmenting path in the residual graph.
        parent: dict[tuple[str, int], tuple[str, int] | None] = {}
        queue = []
        for i in range(left):
            if supply[i] - sent[i] > 0:
                parent[("L", i)] = None
                queue.append(("L", i))
        end = None
        while queue and end is None:
            node = queue.pop(0)
            side, k = node
            if side == "L":
                for j in range(right):
                    if ("R", j) not in parent and capacity[k][j] - flow[k][j] > 0:
                        parent[("R", j)] = node
                        if demand[j] - taken[j] > 0:
                            end = ("R", j)
                            break
                        queue.append(("R", j))
            else:
                for i in range(left):
                    if ("L", i) not in parent and flow[i][k] > 0:
                        parent[("L", i)] = node
                        queue.append(("L", i))
        if end is None:
            return total
        path = [end]
        while parent[path[-1]] is not None:
            path.append(parent[path[-1]])
        path.reverse()  # L, R, L, R, ..., R
        start, finish = path[0][1], path[-1][1]
        amount = min(supply[start] - sent[start], demand[finish] - taken[finish])
        for a, b in zip(path, path[1:], strict=False):
            if a[0] == "L":
                amount = min(amount, capacity[a[1]][b[1]] - flow[a[1]][b[1]])
            else:
                amount = min(amount, flow[b[1]][a[1]])
        for a, b in zip(path, path[1:], strict=False):
            if a[0] == "L":
                flow[a[1]][b[1]] += amount
            else:
                flow[b[1]][a[1]] -= amount
        sent[start] += amount
        taken[finish] += amount
        total += amount


def _most_life_after(assessment: Any, *, our_turn: bool) -> int | None:
    """Our life after their next attack on the line search's line that leaves us the most.

    The lookahead follows the BEST line, which may race: attack with the only
    creature that could chump, cast a threat instead of holding a blocker. On
    an exactly lethal board that line dies by a clear margin while holding the
    chump back dies by none (0 life left), and a thin margin is no concede
    (ledger #52, match a9cd5a2e review). On our turn: life after the attack
    that follows our T step; on theirs: life after the attack under way, over
    every root block the search tried. None without a line search.
    """
    search = getattr(assessment, "line_search", None)
    lines = list(getattr(assessment, "lines", None) or [])
    if search is not None:
        lines += [getattr(search, "baseline", None), *(getattr(search, "first_action", None) or {}).values()]
    best: int | None = None
    for line in lines:
        if line is None:
            continue
        if our_turn:
            steps = getattr(line, "steps", None) or ()
            value = steps[0].life_after if steps else None
        else:
            value = getattr(line, "now_life", None)
        if isinstance(value, int) and (best is None or value > best):
            best = value
    return best


_AIMS_AT_US = re.compile(
    r"\bany target\b|\btarget (?:player|opponent|planeswalker)\b|\bdefending player\b"
    r"|\ban opponent controls\b|\byou don't control\b"
)


def _aims_at_us(text: str, view: dict, local: int) -> bool:
    """Their targeted text can be aimed at us or our permanents: "any target", "target player",
    "... an opponent controls", or "target creature" while we control a creature."""
    if _AIMS_AT_US.search(text):
        return True
    if re.search(r"\btarget (?:attacking |blocking |tapped |untapped )?creature\b", text):
        return any(
            isinstance(card, dict) and _controller(card) == local and _is_creature(card)
            for card in view.get("battlefield") or []
        )
    return False


def _stack_caps(view: dict, *, local: int, opponent: int) -> list[tuple[float, str]]:
    """A cap for each stack object that could still change their attack or our outs.

    Ours (or one of unknown control) may be an out. One of theirs counts only
    when its text is unknown, has a board-wide or symmetric effect, or hurts
    a target that is not us or ours (their own attacker, say): an attack
    trigger, a pump or their life gain leaves us as dead as before.
    2026-10-19 08:11:51 (match a74bbc90): a Pest's attack trigger on their
    side aborted a running countdown at 23 damage through vs 11 life.
    """
    stack = view.get("stack") or []
    if not isinstance(stack, list):
        return [(0.7, "something is on the stack")]
    ours: set[int] = {local}
    for zone in ("battlefield", "stack", "graveyard", "hand", "exile"):
        for card in view.get(zone) or []:
            if isinstance(card, dict) and _controller(card) == local and _int(card.get("instance_id")):
                ours.add(_int(card.get("instance_id")))
    caps: list[tuple[float, str]] = []
    for item in stack:
        if not isinstance(item, dict):
            caps.append((0.7, "something unknown is on the stack"))
            continue
        name, text = _name(item), _text(item)
        if _controller(item) != opponent:
            caps.append((0.7, f"{name} is on the stack"))
            continue
        if not text.strip():
            caps.append((0.7, f"their {name} on the stack is unknown"))
            continue
        hazard = _THEIR_STACK_BOARDWIDE.search(text)
        if hazard is None and "target" in text and _THEIR_STACK_TARGETED.search(text):
            targets = [_int(t) for t in item.get("targeting") or []]
            is_trigger = name.lower().endswith(" ability") or bool(
                re.search(r"\b(?:when|whenever|at the beginning of)\b", text)
            )
            if targets:
                if any(t not in ours for t in targets):
                    hazard = _THEIR_STACK_TARGETED.search(text)
            elif not (is_trigger and _aims_at_us(text, view, local)):
                # #107: a trigger whose targets are not chosen yet is no out when it can aim at
                # us or ours ("any target"); one that may have to hit their own creature still is
                # (review 2026-10-20: a concede is irreversible).
                hazard = _THEIR_STACK_TARGETED.search(text)
        if hazard is not None:
            caps.append((0.7, f"their {name} on the stack could change the combat ('{hazard.group(0)}')"))
    return caps


def _stays_tapped(card: dict, attached: dict[int, list[dict]]) -> bool:
    counters = card.get("counters") or {}
    if isinstance(counters, dict) and any("stun" in str(key).lower() for key in counters):
        return True
    if _NO_UNTAP.search(_text(card)):
        return True
    return any(
        _NO_UNTAP.search(_text(aura)) for aura in attached.get(_int(card.get("instance_id")) or -1, [])
    )


def _castable_haste_power(state: dict, local: int, turn: int, battlefield: list[dict]) -> int:
    """Power of haste creatures in hand we can cast now (they join an all-in attack)."""
    sources = [
        s
        for c in battlefield
        if _controller(c) == local and not c.get("is_tapped")
        for s in _sources_of(c, turn)
    ]
    total = 0
    for card in state.get("hand") or []:
        if isinstance(card, dict) and _is_creature(card) and has_combat_keyword(card, "haste"):
            cost = str(card.get("mana_cost") or "").split("//")[0]
            if _affordable(cost, sources):
                total += max(0, _int(card.get("power")) or 0)
    return total


def _concede_reason(evasive: list[dict], through: int, our_life: int, when: str) -> str:
    """The spoken concede reason. The named attackers and the damage they leave add up to ``through``.

    2026-10-19 09:21:34 (match f9e0ec3b): "their 2/4 flying Youthful Valkyrie,
    6/6 flying Exemplar of Light get through this attack vs your 11 life" — 8
    named, the 13 through also counted an unnamed 5/5 Lyra Dawnbringer. The
    two strongest are named; the rest is "N more damage".

    ``through`` is an optimistic lower bound, never an exact minimum: the
    block-solver max flow relaxes one-blocker-blocks-one-attacker (a blocker's
    damage absorption may be split across attackers) and ignores menace
    pairing, so real blocks can never stop less than this. Match
    6deb0e48 2026-11-12 02:12:49 (DarkWarrior): the flow said 13 through vs 8
    life while the legal minimum was 17 — the spoken number is therefore
    labelled "at least".
    """
    if evasive:
        named = sorted(evasive, key=lambda b: -b["power"])[:2]
        names = ", ".join(
            f"{b['power']}/{b['toughness']} {'flying' if _flying(b) and not b['_unblockable'] else 'unblockable'} "
            f"{b['name']}"
            for b in named
        )
        more = through - sum(b["power"] for b in named)
        if more > 0:
            head = f"their {names} and at least {more} more damage get through"
        else:
            head = f"their {names} {'gets' if len(named) == 1 else 'get'} through"
    else:
        head = f"at least {through} damage gets through your best blocks"
    return f"Concede: {head} {when} vs your {our_life} life, and nothing you can cast stops it."


def offer_text(seconds: int) -> str:
    """The spoken auto-concede offer; the countdown runs while it is spoken."""
    return f"Conceding in {seconds} seconds — say cancel to keep playing."


# --- the countdown -----------------------------------------------------------------------


@dataclass
class _Armed:
    token: int
    game_key: Any
    match_id: Any
    turn: int
    local: int | None
    seconds: int
    estimate: LossEstimate
    ended_at_arm: bool
    # What to show and say before the countdown starts (reason + offer).
    text: str = ""
    record_state: dict | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    started: bool = False
    claimed: bool = False


def _clamp(value: Any, low: float, high: float, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _remember(store: OrderedDict, key: Any, value: Any = True, limit: int = 32) -> None:
    store[key] = value
    store.move_to_end(key)
    while len(store) > limit:
        store.popitem(last=False)


def _default_start(target: Callable[[_Armed], None], armed: _Armed) -> None:
    threading.Thread(target=target, args=(armed,), daemon=True, name="concede-countdown").start()


def _default_wait(event: threading.Event, seconds: float) -> bool:
    return event.wait(seconds)


class ConcedeController:
    """Recommends conceding once per game and runs the cancellable auto-concede.

    Thread model: ``observe`` runs on the coaching-loop thread; ``cancel`` may
    run on any thread; each countdown runs on its own daemon thread. All state
    lives under one lock, and nothing calls the UI, speech or the bridge while
    holding it. Each countdown has its own Event, and a countdown concedes only
    after claiming itself under the lock, so a cancel either wins (no concede)
    or reports "too late"; a game is never conceded twice. A second lock
    (``_emit_lock``) is held across every state change and the event that
    reports it, so the desktop always sees a countdown's events in order.

    A countdown first shows and starts speaking its offer (``announce``; the
    coach no longer waits for it to be heard, 2026-10-10) and then counts:
    "offering" -> "armed" ->
    "conceding" -> "sent" -> "conceded" (or "cancelled" / "aborted" /
    "failed" / "unconfirmed").
    """

    def __init__(
        self,
        *,
        get_state: Callable[[], dict],
        concede_fn: Callable[[dict], Any],
        advise: Callable[..., None],
        emit: Callable[[dict], None],
        settings_get: Callable[..., Any],
        autopilot_on: Callable[[], bool],
        bridge_ready: Callable[[], bool],
        game_over: Callable[[], bool] = lambda: False,
        draft_active: Callable[[], bool] = lambda: False,
        announce: Callable[[str, dict | None, Callable[[], bool]], bool] | None = None,
        farewell_emote: Callable[[dict], Any] | None = None,
        start_thread: Callable[[Callable[[_Armed], None], _Armed], None] = _default_start,
        wait: Callable[[threading.Event, float], bool] = _default_wait,
        confirm_s: float = CONFIRM_S,
        clock: Callable[[], float] = time.monotonic,
        confirm_observations: int = CONFIRM_OBSERVATIONS,
        min_gap_s: float = MIN_GAP_S,
    ) -> None:
        self._get_state = get_state
        self._concede_fn = concede_fn
        self._advise = advise
        self._emit = emit
        self._settings_get = settings_get
        self._autopilot_on = autopilot_on
        self._bridge_ready = bridge_ready
        self._game_over = game_over
        self._draft_active = draft_active
        self._announce_fn = announce
        self._farewell_emote = farewell_emote
        self._start_thread = start_thread
        self._wait = wait
        self._confirm_s = confirm_s
        self._clock = clock
        self._confirm_observations = max(1, int(confirm_observations))
        self._min_gap_s = min_gap_s
        self._lock = threading.Lock()
        self._emit_lock = threading.RLock()
        self._tokens = itertools.count(1)
        self._armed: _Armed | None = None
        self._recommended: OrderedDict = OrderedDict()
        self._declined: OrderedDict = OrderedDict()
        self._conceded: OrderedDict = OrderedDict()
        # The coach's per-game key -> record of a concede the bridge accepted.
        self._sent: OrderedDict = OrderedDict()
        self._arms: OrderedDict = OrderedDict()
        self._last_logged: tuple | None = None
        self._last_estimate: LossEstimate | None = None
        # (game_key, consecutive high observations, time of the last counted one)
        self._streak: tuple[Any, int, float] | None = None
        # The bridge answered "Unknown action: concede"; recommend only until
        # it goes away and comes back (an updated plugin).
        self._bridge_unsupported = False
        # (game_key, match_id, turn) of the latest observation, for reloads.
        self._current: tuple[Any, Any, int] | None = None
        self._resume: dict | None = None

    # -- settings (read each time, so changes apply live) ---------------------

    def threshold(self) -> float:
        return _clamp(
            self._settings_get("concede_threshold", DEFAULT_THRESHOLD), *THRESHOLD_RANGE, DEFAULT_THRESHOLD
        )

    def countdown_s(self) -> int:
        return int(
            _clamp(
                self._settings_get("concede_countdown_s", DEFAULT_COUNTDOWN_S),
                *COUNTDOWN_RANGE,
                DEFAULT_COUNTDOWN_S,
            )
        )

    def enabled(self) -> bool:
        return self._settings_get("auto_concede", True) is not False

    # -- queries -----------------------------------------------------------------

    @property
    def armed(self) -> bool:
        return self._armed is not None

    def concede_in_progress(self, game_key: Any = None) -> bool:
        """An offer or countdown runs, or this game's concede was claimed (sending, sent, confirming).

        ``armed`` turns False the moment the countdown claims itself, before
        the concede is sent and confirmed; anything that must stay quiet
        through the concede (the "Oops" emote) asks this instead.
        """
        with self._lock:
            return self._armed is not None or (game_key is not None and game_key in self._conceded)

    def recommended(self, game_key: Any) -> bool:
        with self._lock:
            return game_key in self._recommended

    def _remember_sent(self, armed: _Armed, fresh: dict) -> None:
        """Remember which exact game the bridge accepted a concede for.

        Keyed by the coach's per-game key (``armed.game_key``: match id plus
        its own game counter), which exists even when the log snapshot carries
        no ``gameNumber`` — the #711 incident snapshot had none. Only an
        accepted send counts: a countdown, a cancel or a refused concede
        proves nothing about the game.
        """
        key = armed.game_key
        try:
            hash(key)
        except TypeError:
            return
        match_id = key[0] if isinstance(key, tuple) and len(key) == 2 else None
        match_number = key[1] if isinstance(key, tuple) and len(key) == 2 else None
        with self._lock:
            _remember(
                self._sent,
                key,
                {
                    "match_id": match_id,
                    "match_number": match_number,
                    "game_number": fresh.get("game_number"),
                    "turn": (fresh.get("turn") or {}).get("turn_number"),
                    "at": self._clock(),
                },
            )

    def conceded_game(self, match_id: Any = None, match_number: Any = None) -> bool:
        """True when this exact game's concede was accepted by the bridge.

        Identity is the coach's per-game counter (plus the match id when both
        sides know it), so it works when the snapshot has no ``gameNumber``
        (#711) and never carries over into the next game of the same match.
        A missing counter is never evidence.
        """
        if match_number is None:
            return False
        try:
            number = int(match_number)
        except (TypeError, ValueError):
            return False
        with self._lock:
            for record in self._sent.values():
                if record.get("match_number") != number:
                    continue
                recorded_match = record.get("match_id")
                if match_id and recorded_match and str(recorded_match) != str(match_id):
                    continue
                return True
            return False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            armed = self._armed
            return {
                "armed": None
                if armed is None
                else {
                    "id": armed.token,
                    "game_key": repr(armed.game_key),
                    "turn": armed.turn,
                    "seconds": armed.seconds,
                    "started": armed.started,
                },
                "recommended": [repr(k) for k in self._recommended],
                "declined": [repr(k) for k in self._declined],
                "conceded": [repr(k) for k in self._conceded],
                "bridge_unsupported": self._bridge_unsupported,
                "last_estimate": self._last_estimate.as_payload() if self._last_estimate else None,
                "auto_concede": self.enabled(),
                "threshold": self.threshold(),
                "countdown_s": self.countdown_s(),
            }

    # -- engine reloads ---------------------------------------------------------

    def export_state(self) -> dict[str, Any] | None:
        """This game's recommend/decline/concede record, for an engine reload."""
        current = self._current
        if current is None or not current[1]:
            return None
        game_key, match_id, turn = current
        with self._lock:
            return {
                "match_id": match_id,
                "turn": turn,
                "recommended": game_key in self._recommended,
                "declined": game_key in self._declined,
                "conceded": game_key in self._conceded,
                "arms": int(self._arms.get((game_key, turn), 0)),
            }

    def resume_from(self, saved: Any) -> None:
        """Apply a reloaded engine's record to the first observation of the same game."""
        self._resume = dict(saved) if isinstance(saved, dict) and saved.get("match_id") else None

    def _apply_resume(self, game_key: Any, state: dict) -> None:
        saved = self._resume
        match_id = state.get("match_id") if isinstance(state, dict) else None
        turn = _int(((state or {}).get("turn") or {}).get("turn_number")) or 0
        if saved is None or not match_id or turn <= 0:
            return  # keep it for the first snapshot of a game in progress
        self._resume = None
        if match_id != saved.get("match_id") or turn < (_int(saved.get("turn")) or 0):
            logger.info("[CONCEDE] reload record discarded: the game changed")
            return
        with self._lock:
            for flag, store in (
                ("recommended", self._recommended),
                ("declined", self._declined),
                ("conceded", self._conceded),
            ):
                if saved.get(flag):
                    _remember(store, game_key)
            arms = _int(saved.get("arms")) or 0
            if arms:
                saved_turn = _int(saved.get("turn")) or 0
                key = (game_key, saved_turn)
                _remember(self._arms, key, max(arms, self._arms.get(key, 0)))
        logger.info(
            "[CONCEDE] restored after the engine reload (game %r): recommended=%s declined=%s conceded=%s",
            game_key,
            bool(saved.get("recommended")),
            bool(saved.get("declined")),
            bool(saved.get("conceded")),
        )

    def require_confirmed_lethal(self) -> bool:
        return bool(self._settings_get("concede_require_confirmed_lethal", False))

    # -- the coaching-loop hook ---------------------------------------------------

    def observe(self, state: dict, game_key: Any) -> LossEstimate:
        """Re-estimate; recommend once per game; offer, keep or abort the countdown."""
        self._apply_resume(game_key, state)
        estimate = estimate_loss(state, require_confirmed_lethal=self.require_confirmed_lethal())
        threshold = self.threshold()
        self._last_estimate = estimate
        turn = _int(((state or {}).get("turn") or {}).get("turn_number")) or 0
        self._current = (game_key, (state or {}).get("match_id"), turn)
        self._log_estimate(game_key, estimate)
        if self._bridge_unsupported and not self._safe(self._bridge_ready):
            self._bridge_unsupported = False  # it went away; an update may bring it back able
        drafting = bool(self._draft_active())
        armed = self._armed
        if armed is not None:
            why = ""
            if armed.game_key != game_key:
                why = "the game changed"
            elif drafting:
                why = "a draft is active"
            elif estimate.confidence < threshold - ABORT_HYSTERESIS:
                why = f"loss confidence dropped to {estimate.confidence:.2f} ({estimate.reason})"
            elif not self._autopilot_on():
                why = "autoplay is no longer on"
            if why:
                self._abort(armed, why)
        if estimate.confidence < threshold or drafting:
            self._streak = None
            return estimate
        if not self._steady(game_key):
            return estimate

        can_arm, why_not = self._can_arm(game_key, turn)
        seconds = self.countdown_s()
        with self._lock:
            first = game_key not in self._recommended
            if first:
                _remember(self._recommended, game_key)
        if first:
            logger.info(
                "[CONCEDE] recommending a concede (confidence %.2f, game %r): %s",
                estimate.confidence,
                game_key,
                estimate.reason,
            )
        offered = False
        if can_arm:
            offer = offer_text(seconds)
            text = f"{estimate.reason} {offer}" if first else offer
            offered = self._arm(game_key, state, estimate, seconds, text, state if first else None)
        if first and not offered:
            self._advise(estimate.reason, state)
            logger.info("[CONCEDE] recommend only: %s", why_not or "the countdown could not start")
        return estimate

    def _steady(self, game_key: Any) -> bool:
        """The verdict held on enough observations, far enough apart."""
        now = self._clock()
        streak = self._streak
        if streak is None or streak[0] != game_key:
            self._streak = (game_key, 1, now)
            return self._confirm_observations <= 1
        _key, count, last = streak
        if now - last >= self._min_gap_s:
            count += 1
            self._streak = (game_key, count, now)
        return count >= self._confirm_observations

    def _log_estimate(self, game_key: Any, estimate: LossEstimate) -> None:
        key = (game_key, round(estimate.confidence, 2), estimate.reason)
        previous = self._last_logged
        if key == previous:
            return
        high = estimate.confidence >= 0.5
        if high or (previous is not None and previous[1] >= 0.5):
            logger.info(
                "[CONCEDE] loss confidence %.2f: %s%s",
                estimate.confidence,
                estimate.reason,
                f" | {'; '.join(estimate.blockers[:3])}" if estimate.blockers and high else "",
            )
        self._last_logged = key

    def _can_arm(self, game_key: Any, turn: int = 0) -> tuple[bool, str]:
        if not self._autopilot_on():
            return False, "autoplay is off"
        if not self.enabled():
            return False, "auto-concede is turned off"
        if self._bridge_unsupported:
            return False, "this bridge can't concede yet (update the plugin)"
        if not self._bridge_ready():
            return False, "the bridge is not connected or can't concede"
        with self._lock:
            if self._armed is not None:
                return False, "a countdown is already running"
            if game_key in self._declined:
                return False, "you cancelled the auto-concede this game"
            if game_key in self._conceded:
                return False, "already conceded this game"
            if self._arms.get((game_key, turn), 0) >= MAX_ARMS_PER_TURN:
                return False, "too many countdowns this turn"
        return True, ""

    def _arm(
        self,
        game_key: Any,
        state: dict,
        estimate: LossEstimate,
        seconds: int,
        text: str,
        record_state: dict | None,
    ) -> bool:
        turn = state.get("turn") or {}
        turn_number = _int(turn.get("turn_number")) or 0
        arm_key = (game_key, turn_number)
        local, _ = _seats(state)
        with self._emit_lock:
            with self._lock:
                if (
                    self._armed is not None
                    or game_key in self._declined
                    or game_key in self._conceded
                    or self._arms.get(arm_key, 0) >= MAX_ARMS_PER_TURN
                ):
                    return False
                armed = _Armed(
                    token=next(self._tokens),
                    game_key=game_key,
                    match_id=state.get("match_id"),
                    turn=turn_number,
                    local=local,
                    seconds=seconds,
                    estimate=estimate,
                    ended_at_arm=bool(self._safe(self._game_over)),
                    text=text,
                    record_state=record_state,
                )
                self._armed = armed
                _remember(self._arms, arm_key, self._arms.get(arm_key, 0) + 1)
            logger.warning(
                "[CONCEDE] auto-concede offered (countdown %d, %ds, confidence %.2f, game %r)",
                armed.token,
                seconds,
                estimate.confidence,
                game_key,
            )
            self._emit(
                {
                    "state": "offering",
                    "id": armed.token,
                    "seconds": seconds,
                    "reason": estimate.reason,
                    "confidence": round(estimate.confidence, 3),
                }
            )
        self._start_thread(self._run, armed)
        return True

    # -- cancelling -----------------------------------------------------------------

    def cancel(self, source: str = "ui", *, decline: bool = True) -> bool:
        """Stop a running countdown (any thread). False when none, or too late.

        ``decline`` (a user's "keep playing") also stops it for the rest of the
        game; without it the countdown is only aborted (the coach is stopping or
        reloading) and the event says so.
        """
        with self._emit_lock:
            with self._lock:
                armed = self._armed
                if armed is None or armed.claimed:
                    return False
                armed.cancelled.set()
                self._armed = None
                if decline:
                    _remember(self._declined, armed.game_key)
            if decline:
                logger.warning(
                    "[CONCEDE] countdown %d cancelled by %s; keep playing this game", armed.token, source
                )
                self._emit({"state": "cancelled", "id": armed.token, "source": source})
            else:
                logger.warning("[CONCEDE] countdown %d aborted: %s", armed.token, source)
                self._emit({"state": "aborted", "id": armed.token, "reason": source})
        return True

    def _abort(self, armed: _Armed, why: str) -> bool:
        with self._emit_lock:
            with self._lock:
                if self._armed is not armed or armed.claimed:
                    return False
                armed.cancelled.set()
                self._armed = None
            logger.warning("[CONCEDE] countdown %d aborted: %s", armed.token, why)
            self._emit({"state": "aborted", "id": armed.token, "reason": why})
        return True

    # -- the countdown thread -------------------------------------------------------

    def _announce(self, armed: _Armed) -> bool:
        """Show and start speaking the offer; False if that failed or a cancel came in (only logged)."""
        if self._announce_fn is None:
            self._advise(armed.text, armed.record_state)
            return True
        try:
            return bool(self._announce_fn(armed.text, armed.record_state, armed.cancelled.is_set))
        except Exception as error:
            logger.warning("[CONCEDE] announcing countdown %d failed: %s", armed.token, error)
            return False

    def _run(self, armed: _Armed) -> None:
        try:
            if armed.cancelled.is_set():
                return  # cancelled before this thread even started
            heard = self._announce(armed)
            if armed.cancelled.is_set():
                return
            with self._emit_lock:
                with self._lock:
                    if self._armed is not armed or armed.cancelled.is_set():
                        return
                    armed.started = True
                logger.warning(
                    "[CONCEDE] countdown %d started: %ds (offer %s)",
                    armed.token,
                    armed.seconds,
                    "heard" if heard else "not confirmed as heard",
                )
                self._emit(
                    {
                        "state": "armed",
                        "id": armed.token,
                        "seconds": armed.seconds,
                        "reason": armed.estimate.reason,
                        "confidence": round(armed.estimate.confidence, 3),
                    }
                )
            if self._wait(armed.cancelled, armed.seconds) or armed.cancelled.is_set():
                return
            problem, fresh = self._verify(armed)
            if problem:
                self._abort(armed, problem)
                return
            with self._emit_lock:
                with self._lock:
                    if (
                        armed.cancelled.is_set()
                        or self._armed is not armed
                        or armed.game_key in self._conceded
                    ):
                        return
                    armed.claimed = True
                    _remember(self._conceded, armed.game_key)
                    self._armed = None
                logger.warning(
                    "[CONCEDE] countdown %d finished; conceding game %r on turn %s",
                    armed.token,
                    armed.game_key,
                    (fresh.get("turn") or {}).get("turn_number"),
                )
                self._emit({"state": "conceding", "id": armed.token})
            try:
                self._advise(FAREWELL, None)
            except Exception as error:  # the farewell never blocks the concede
                logger.debug("[CONCEDE] farewell not spoken: %s", error)
            self._send_farewell_emote(fresh)
            # The emote deliberately waits; Arena can finish combat during that gap.
            problem, fresh = self._verify(armed)
            if problem:
                with self._emit_lock:
                    with self._lock:
                        self._conceded.pop(armed.game_key, None)
                    logger.warning("[CONCEDE] countdown %d aborted after farewell: %s", armed.token, problem)
                    self._emit({"state": "aborted", "id": armed.token, "reason": problem})
                return
            try:
                result = self._concede_fn(fresh)
            except Exception as error:  # the bridge raised: report, never retry
                result = {"ok": False, "error": str(error)}
            if not isinstance(result, dict):
                result = {"ok": bool(result)}
            if not result.get("ok") and self._safe(self._game_over) and not armed.ended_at_arm:
                # A natural game end can also race the bridge call itself.
                with self._emit_lock:
                    with self._lock:
                        self._conceded.pop(armed.game_key, None)
                    logger.warning("[CONCEDE] countdown %d aborted: the game is over", armed.token)
                    self._emit({"state": "aborted", "id": armed.token, "reason": "the game is over"})
                return
            if result.get("ok"):
                logger.warning("[CONCEDE] concede sent for game %r: %s", armed.game_key, result)
                self._remember_sent(armed, fresh)
                self._emit({"state": "sent", "id": armed.token})
                self._confirm(armed)
                return
            error = str(result.get("error") or "unknown error")
            unknown = bool(result.get("outcome_unknown"))
            unsupported = bool(result.get("unsupported"))
            if unsupported:
                self._bridge_unsupported = True
            logger.warning(
                "[CONCEDE] concede %s for game %r: %s (not retrying)",
                "outcome unknown" if unknown else "unsupported by this bridge" if unsupported else "failed",
                armed.game_key,
                error,
            )
            if unknown:
                message = "Auto-concede may not have gone through. Check Arena, and concede from its menu if you want to."
            elif unsupported:
                message = (
                    "This bridge can't concede yet, so auto-concede is off until the plugin is updated. "
                    "Concede from Arena's menu if you want to."
                )
            else:
                message = "Auto-concede didn't go through. Concede from Arena's menu if you want to."
            self._emit({"state": "failed", "id": armed.token, "error": error, "message": message})
            self._advise(message, None)
        except Exception as error:
            logger.warning("[CONCEDE] countdown %d failed: %s", armed.token, error, exc_info=True)
            self._abort(armed, f"internal error: {error}")

    def _send_farewell_emote(self, state: dict) -> None:
        """Arena's "Good Game" emote to the opponent just before the concede; never stops it."""
        if self._farewell_emote is None or self._settings_get("good_game_emote", True) is False:
            return
        try:
            result = self._farewell_emote(state)
        except Exception as error:
            result = {"ok": False, "error": str(error)}
        if isinstance(result, dict) and result.get("ok"):
            logger.info("[CONCEDE] good game emote sent")
            self._wait(threading.Event(), FAREWELL_EMOTE_GAP_S)
            return
        error = result.get("error") if isinstance(result, dict) else result
        logger.info("[CONCEDE] good game emote not sent (conceding anyway): %s", error or "no answer")

    def _verify(self, armed: _Armed) -> tuple[str, dict]:
        """Re-check everything right before conceding; a non-empty reason aborts."""
        if not self._autopilot_on():
            return "autoplay is no longer on", {}
        if not self.enabled():
            return "auto-concede was turned off", {}
        if not self._bridge_ready():
            return "the bridge disconnected", {}
        if self._draft_active():
            return "a draft is active", {}
        if self._safe(self._game_over) and not armed.ended_at_arm:
            return "the game is over", {}
        try:
            fresh = self._get_state()
        except Exception as error:
            return f"could not read the game state ({error})", {}
        if not isinstance(fresh, dict) or not fresh:
            return "no game state", {}
        not_live = game_not_live(fresh)
        if not_live:
            return f"the game is not in progress ({not_live})", {}
        if fresh.get("match_id") != armed.match_id:
            return "the match changed", {}
        turn_info = fresh.get("turn") or {}
        turn = _int(turn_info.get("turn_number")) or 0
        if turn < armed.turn:
            return "a new game started", {}
        if turn > armed.turn + 1 or (
            _int(turn_info.get("active_player")) == armed.local and turn != armed.turn
        ):
            return "our new turn began (untap and a fresh draw)", {}
        estimate = estimate_loss(fresh, require_confirmed_lethal=self.require_confirmed_lethal())
        threshold = self.threshold()
        if estimate.confidence < threshold:
            return f"loss confidence dropped to {estimate.confidence:.2f} ({estimate.reason})", {}
        logger.info(
            "[CONCEDE] verified before conceding: confidence %.2f, %s", estimate.confidence, estimate.reason
        )
        return "", fresh

    def _confirm(self, armed: _Armed) -> None:
        """Report "conceded" once the game ends; warn (never resend) when it does not."""
        checks = max(1, int(self._confirm_s / 0.5))
        for _ in range(checks):
            ended = ""
            if self._safe(self._game_over) and not armed.ended_at_arm:
                ended = "game end seen"
            else:
                try:
                    fresh = self._get_state()
                except Exception:
                    fresh = {}
                if (
                    not isinstance(fresh, dict)
                    or game_not_live(fresh)
                    or fresh.get("match_id") != armed.match_id
                ):
                    ended = "game no longer in progress"
            if ended:
                logger.info("[CONCEDE] concede confirmed: %s (game %r)", ended, armed.game_key)
                self._emit({"state": "conceded", "id": armed.token, "reason": armed.estimate.reason})
                return
            self._wait(threading.Event(), 0.5)
        logger.warning(
            "[CONCEDE] no game end seen %.0fs after the concede (game %r); not resending",
            self._confirm_s,
            armed.game_key,
        )
        message = (
            "Arena hasn't ended the game after the auto-concede. Check Arena, and concede from its menu "
            "if you want to."
        )
        self._emit({"state": "unconfirmed", "id": armed.token, "message": message})
        self._advise(message, None)

    @staticmethod
    def _safe(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception:
            return None
