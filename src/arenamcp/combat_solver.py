"""Deterministic combat-decision solver.

Enumerates legal block assignments (and attacker subsets) and picks the
best outcome under a simple scoring model. Combat is one of the few MTG
decisions that's fully deterministic once declarations are made, so a
targeted solver is more reliable than the LLM for the mechanical part.

Used two ways:
  1. `optimal_blocks()` / `optimal_attacks()` produce a recommended
     declaration that can be injected into the coach prompt as grounded
     "Computed optimal ..." advice.
  2. When tactical coaching is driving, the planner can compare the LLM's chosen
     declaration against the solver's pick and override if the LLM's
     choice is materially worse.

Scoring is a weighted sum over (life_preserved, material_gained,
material_lost) with life dominant when it's low.
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import combinations, product
from typing import Any

from arenamcp.combat_hit import loses_on_combat_hit
from arenamcp.combat_keywords import ABILITY_KEYWORDS, can_be_blocked_by, has_combat_keyword
from arenamcp.combat_loss import LossState, infect_source, loss_state, player_hit
from arenamcp.combat_protection import future_protection, prevents_damage, protection_key
from arenamcp.death_triggers import swing_of
from arenamcp.persistent_returns import return_credit, return_value
from arenamcp.player_protection import protected_players, source_controller
from arenamcp.token_lifetime import token_expires

logger = logging.getLogger(__name__)

# The planner prompt, the tactical line, the coach's advice prompt and the
# game-plan prompt all solve the same board within seconds of each other
# (2026-09-24: four ~35s runs back to back froze the coach for 2.5 minutes).
_MEMO: OrderedDict[tuple, Any] = OrderedDict()
_MEMO_LOCK = threading.Lock()
_MEMO_SIZE = 64


def _card_key(c: dict) -> tuple:
    """Everything the solver reads from a creature."""
    return (
        c.get("instance_id"),
        c.get("name"),
        c.get("power"),
        c.get("toughness"),
        c.get("oracle_text"),
        tuple(c.get("keywords") or ()),
        tuple(c.get("ability_grp_ids") or ()),
        tuple(c.get("granted_abilities") or ()),
        tuple(c.get("removed_abilities") or ()),
        c.get("cant_be_blocked"),
        c.get("minimum_blocker_power"),
        c.get("combat_hit_bonus"),
        loses_on_combat_hit(c),
        c.get("is_tapped"),
        c.get("cmc"),
        c.get("mana_cost"),
        bool(c.get("is_token")),
        c.get("object_kind"),
        c.get("_engine_value"),
        swing_of(c),
        token_expires(c),
        source_controller(c),
        protected_players(c),
        protection_key(c),
        c.get("_combat_damage", 0),
        bool(c.get("_track_combat_damage")),
        return_credit(c),
    )


def _cards_key(cards: list[dict]) -> tuple:
    return tuple(_card_key(c) for c in cards)


def _memoized(key: tuple, compute: Callable[[], Any]) -> Any:
    with _MEMO_LOCK:
        if key in _MEMO:
            _MEMO.move_to_end(key)
            return copy.deepcopy(_MEMO[key])
    value = compute()
    with _MEMO_LOCK:
        _MEMO[key] = value
        while len(_MEMO) > _MEMO_SIZE:
            _MEMO.popitem(last=False)
    return copy.deepcopy(value)


# --- Helpers -----------------------------------------------------------


def _text(c: dict) -> str:
    return (c.get("oracle_text") or "").lower()


# The canonical keyword function already has this exact calling convention.
# Keep the private alias without a forwarding call in every combat operation.
_has = has_combat_keyword

_KEYWORD_ALIASES = {
    "doublestrike": "double strike",
    "double_strike": "double strike",
    "firststrike": "first strike",
    "first_strike": "first strike",
}


def _normalize_keyword_token(raw: Any) -> str:
    token = str(raw or "").strip().lower()
    if token.startswith("keyword_"):
        token = token[8:]
    return _KEYWORD_ALIASES.get(token, token.replace("_", " "))


def _has_extended_keyword(card: dict, keyword: str) -> bool:
    """Combat keyword check including GRE ability IDs and Keyword_* aliases."""
    if _has(card, keyword):
        return True
    raw_kws = card.get("keywords")
    ability_ids = card.get("ability_grp_ids")
    granted = card.get("granted_abilities")
    if not raw_kws and not ability_ids and not granted:
        return False
    wanted = keyword.lower()
    if raw_kws:
        for kw in raw_kws:
            if _normalize_keyword_token(kw) == wanted:
                return True
    if not ability_ids and not granted:
        return False
    removed = card.get("removed_abilities")
    removed_set = set(removed) if removed else ()
    for field_vals in (ability_ids, granted):
        if not field_vals:
            continue
        for aid in field_vals:
            if aid in removed_set:
                continue
            if ABILITY_KEYWORDS.get(aid) == wanted:
                return True
    return False


_YOUR_TURN_INDESTRUCTIBLE_RE = re.compile(
    r"(?:as long as it(?:'s| is) your turn|during your turn),\s*"
    r"(?:[^.\n]{0,40}?)\b(?:has|have|gains?)\b[^.\n]{0,40}?\bindestructible\b"
    r"|\bindestructible\b[^.\n]{0,30}?\bas long as it(?:'s| is) your turn\b"
)


def _with_turn_indestructible(card: dict) -> dict:
    """Mark attackers whose rules/GRE abilities grant indestructible during their controller's turn."""
    if _has(card, "indestructible"):
        return card
    if _has_extended_keyword(card, "indestructible"):
        return _with_keyword(card, "indestructible")
    text = _plain_rules(card).replace("’", "'")
    if _YOUR_TURN_INDESTRUCTIBLE_RE.search(text):
        return _with_keyword(card, "indestructible")
    return card


def _pt(card: dict) -> tuple[int, int]:
    return int(card.get("power") or 0), int(card.get("toughness") or 0)


@lru_cache(maxsize=2048)
def _resource_roles(oracle: str) -> tuple[str, ...]:
    """Recognize ongoing resource abilities, not resources from a spent ETB."""
    roles: set[str] = set()
    text = re.sub(r"<[^>]*>", "", oracle.lower())
    for ability in text.splitlines():
        ability = ability.strip()
        activated = (
            ":" in ability
            and not re.match(r"(?:when|whenever|at the beginning)\b", ability)
            and not re.search(r"sacrifice (?:this|~)[^:]*:", ability)
        )
        recurring = "whenever" in ability or "at the beginning" in ability
        if not (activated or recurring):
            continue
        if re.search(r"\badd\b[^.]*?(?:\{(?:o?[wubrgc])+\}|\bmana\b)", ability):
            roles.add("mana production")
            if re.search(r"\bfor each\b|\badd x\b|\badditional\b|\binstead\b", ability):
                roles.add("mana scaling")
        if re.search(r"\bdraw\b[^.]*?\bcards?\b", ability):
            roles.add("card draw")
        if re.search(r"\bcreate\b[^.]*?\btokens?\b", ability):
            roles.add("token production")
        if re.search(r"\b(?:return|put)\b[^.]*?\bfrom (?:your|a|the) graveyard\b", ability):
            roles.add("recursion")
    return tuple(sorted(roles))


def combat_resource_roles(card: dict) -> tuple[str, ...]:
    """Strategic roles used by the approximate combat valuation."""
    return _resource_roles(_text(card))


def mana_spending_restriction(card: dict) -> str:
    """Surface a mana source's printed restriction alongside its resource value."""
    text = re.sub(r"<[^>]*>", "", card.get("oracle_text") or "")
    match = re.search(r"\bSpend (?:this|that) mana only\b[^.]*", text, re.IGNORECASE)
    return match.group(0) if match else ""


def _material(card: dict) -> int:
    """Value a body plus ongoing resources; this is not a mana/castability estimate.

    ``_engine_value`` (``board_model.engine_facts``, set by callers that read the board): what its
    engine does each turn beyond the flat +3 a role — Squirrel Girl's 12 Squirrels a turn, Biotech
    Specialist's drain (ledger #172, #132).

    A token that leaves at the next end step (``token_lifetime``: Lagomos's Elemental, sacrificed
    then) is worth nothing past this turn: killing or losing it in combat is 0 (ledger #185). Its
    damage still counts wherever the solver counts damage."""
    if token_expires(card):
        return 0
    power, toughness = _pt(card)
    engine = int(round(float(card.get("_engine_value") or 0)))
    resources = max(3 * len(combat_resource_roles(card)) + engine, return_value(card))
    return max(1, power + toughness) + 2 + resources


def _death_material(card: dict) -> int:
    """Loss from dying, after the bounded retained engine credit (#270/#307)."""
    return max(0, _material(card) - return_credit(card))


def _material_of(body: dict, mats: dict[int, int] | None) -> int:
    """``_death_material`` from a per-search cache of unchanged bodies.

    A block search scores hundreds of fights over the same handful of bodies,
    and a body's material cannot change while the search holds it.
    """
    if mats is None:
        return _death_material(body)
    found = mats.get(id(body))
    if found is None:
        found = mats[id(body)] = _death_material(body)
    return found


def _swing_of(body: dict, swings: dict[int, tuple[int, int]] | None) -> tuple[int, int]:
    """``swing_of`` from a per-search cache of unchanged bodies (see ``_material_of``)."""
    if swings is None:
        return swing_of(body)
    found = swings.get(id(body))
    if found is None:
        found = swings[id(body)] = swing_of(body)
    return found


def _can_block(attacker: dict, blocker: dict) -> bool:
    """Return True iff the blocker can legally block the attacker.

    Checks keyword-level legality (flying/reach + menace partial) and
    "can't be blocked": the attacker's ``cant_be_blocked`` mark (static grants
    such as Tetsuko Umezawa's, see ``combat_keywords.annotate_cant_be_blocked``)
    and its own text, including checkable per-blocker restrictions ("can't be
    blocked by creatures with power 2 or greater"). Other defender-imposed
    restrictions (e.g. skulk) are not modeled — callers should filter those
    externally via the GRE-provided `attackerInstanceIds` list.
    """
    if _has(attacker, "flying") and not (_has(blocker, "flying") or _has(blocker, "reach")):
        return False
    if not can_be_blocked_by(attacker, blocker):
        return False
    # Menace: attacker can't be blocked except by two or more creatures.
    # We model this as a per-attacker constraint enforced later (>=2 blockers).
    return True


# --- Who is still there next turn --------------------------------------------
#
# 2026-10-19 T10 (match 92c09c7a): the safe-default attack kept Fleeting Effigy
# home "to chump" the 7/8 Chocobo, but Effigy returns to its owner's hand at
# our end step ("At the beginning of your end step, return this creature to
# its owner's hand"); we had no blocker on T11 and died. 10:14:31 (match
# 1e4ccb0c) the bridge's attack override cancelled a free Effigy attack for the
# same reason, and counted Slumbering Cerberus ("doesn't untap during your
# untap step", tapped) and Perforating Artist, which died blocking in the very
# attack being scored, in the crackback.

_LEAVES_AT_END_STEP = re.compile(
    r"(?:^|\n)\s*at the beginning of (?:your|the|each) end step, (?:return|sacrifice|exile) "
    r"(?P<who>[^,.\n]+?)(?: to (?:its|their) owner's hand| from the battlefield)?\s*(?:\.|$|\n)"
)
_DOESNT_UNTAP = re.compile(r"doesn't untap during (?:your|its controller's) untap step")
_UNTAPS_ITSELF = re.compile(r"\buntap (?:this creature|this permanent|cardname|~|it)\b")
_CANT_ATTACK = re.compile(r"(?m)^\s*(?:this creature |cardname |~ )?can't attack(?: or block)?\.?\s*$")


def _plain_rules(card: dict) -> str:
    """Lower-case rules text without markup or parenthesized reminder text."""
    return _without_reminders(_text(card))


@lru_cache(maxsize=2048)
def _without_reminders(text: str) -> str:
    text = re.sub(r"<[^>]*>", "", text)
    while re.search(r"\([^()]*\)", text):
        text = re.sub(r"\([^()]*\)", "", text)
    return text


def leaves_at_our_end_step(card: dict) -> bool:
    """The creature returns to hand, is sacrificed or exiled at this turn's end step.

    Only an unconditional clause on the creature itself counts (Fleeting
    Effigy, Ball Lightning); "if ..." conditions and reminder text (unearth)
    keep it as a blocker. Called on our turn, where "your end step" is today's.
    A token whose creator sacrifices or exiles it at the next end step
    (``token_lifetime``, ledger #185) leaves then too.
    """
    if token_expires(card):
        return True
    match = _LEAVES_AT_END_STEP.search(_plain_rules(card))
    if match is None:
        return False
    who = match.group("who").strip()
    name = str(card.get("name") or "").lower()
    return who in ("this creature", "this permanent", "cardname", "~", "it") or (
        bool(name) and (who == name or who == name.split(",")[0])
    )


def can_attack_next_turn(card: dict, *, creature_died: bool | None = None) -> bool:
    """Whether an opposing creature can attack on its controller's next turn.

    Defenders and "can't attack" creatures never do. A tapped creature that
    "doesn't untap during your untap step" stays tapped unless its own text
    untaps it; a morbid untap ("if a creature died this turn") counts unless
    ``creature_died`` is known to be False. A token its creator sacrifices or
    exiles at the next end step (``token_lifetime``) is gone before that turn.
    """
    if _has(card, "defender") or token_expires(card):
        return False
    text = _plain_rules(card)
    if _CANT_ATTACK.search(text):
        return False
    if card.get("is_tapped") and _DOESNT_UNTAP.search(text):
        if not _UNTAPS_ITSELF.search(text):
            return False
        if "died this turn" in text and creature_died is False:
            return False
    return True


# --- Combat resolution for a single attacker + assigned blockers -------


@dataclass
class CombatOutcome:
    damage_through: int = 0
    attacker_died: bool = False
    blockers_died: list[dict] = field(default_factory=list)
    life_gained: int = 0  # a lifelink attacker's damage dealt (to blockers and through)
    blocker_life_gained: int = 0  # actual damage dealt by lifelink blockers
    counter_deltas: dict[int, int] = field(default_factory=dict)
    damage_deltas: dict[int, int] = field(default_factory=dict)
    first_strike_damage: int = 0
    first_strike_blocker_gain: int = 0
    combat_damage: int = 0  # damage dealt to the recipient before infect changes its result
    player_hits: int = 0
    poison_given: int = 0
    cards_milled: int = 0
    player_loses: bool = False


_MANA_SYMBOL_RE = re.compile(r"\{([^}]+)\}")
_DEATH_VALUE_TRIGGER_RE = re.compile(
    r"\bwhen(?:ever)?\b[^.\n]{0,40}\bdies\b[^.\n]{0,100}"
    r"\b(?:draw|create|return|search|gain control|gains?\s+\d+\s+life|loses?\s+\d+\s+life|deals?\s+\d+\s+damage)\b",
    re.IGNORECASE,
)
_KEYWORD_THREAT_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("double strike", 2.0),
    ("deathtouch", 1.5),
    ("lifelink", 1.25),
    ("first strike", 1.0),
    ("flying", 0.75),
    ("hexproof", 0.75),
    ("trample", 0.5),
    ("menace", 0.5),
)


def _mana_value_estimate(card: dict) -> float:
    """Fast mana-value estimate from cmc/mana_value/mana_cost for combat valuation."""
    for key in ("cmc", "mana_value"):
        val = card.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return float(val)
    cost = card.get("mana_cost")
    if not isinstance(cost, str) or not cost:
        return 0.0
    total = 0.0
    for sym in _MANA_SYMBOL_RE.findall(cost):
        token = sym.strip().upper()
        if not token or token == "X":
            continue
        if token.isdigit():
            total += float(int(token))
        elif "/" in token:
            parts = token.split("/")
            nums = [int(p) for p in parts if p.isdigit()]
            total += float(max(nums)) if nums else 1.0
        else:
            total += 1.0
    return total


def _creature_board_value(card: dict) -> float:
    """Post-combat board value of a creature for damage-assignment ordering."""
    power, toughness = _pt(card)
    value = float(max(0, power) + max(0, toughness))
    if token_expires(card):
        value += 0.15
    elif card.get("is_token") or "token" in str(card.get("object_kind") or "").lower():
        value += 0.6
    else:
        value += 3.5
    mv = _mana_value_estimate(card)
    if mv > 0:
        value += 0.35 * min(mv, 8.0)
    for kw, weight in _KEYWORD_THREAT_WEIGHTS:
        if _has(card, kw):
            value += weight
    engine = card.get("_engine_value")
    if isinstance(engine, (int, float)) and not isinstance(engine, bool) and engine > 0:
        value += 1.5 * float(engine)
    oracle = str(card.get("oracle_text") or "")
    if oracle and _resource_roles(oracle):
        value += 1.25
    return value


def _blocker_kill_value(card: dict) -> float:
    """Net value to the attacking player of killing ``card`` in combat."""
    value = _creature_board_value(card)
    rc = return_credit(card)
    if rc > 0:
        value -= 1.2 * float(rc)
    own_life, opp_life = swing_of(card)
    adverse_life = own_life - opp_life
    if adverse_life > 0:
        value -= 0.6 * float(adverse_life)
    elif adverse_life < 0:
        value += 0.4 * float(-adverse_life)
    oracle = str(card.get("oracle_text") or "")
    if oracle and _DEATH_VALUE_TRIGGER_RE.search(oracle):
        value -= 1.5
    return value


def _best_value_kill_subset(
    power: int,
    candidates: list[dict],
    lethal: dict[int, int],
    kill_values: dict[int, float],
    *,
    attacker_survival: tuple[dict, list[dict], list[dict]] | None = None,
) -> tuple[dict, ...]:
    """Choose the killable blocker subset maximizing post-combat board value.

    When ``attacker_survival`` is supplied as ``(source, fs_blockers, unkillable)``,
    models first-strike / double-strike attacker survival and regular-step lifelink
    denial: killing a regular-strike blocker whose damage would otherwise kill the
    attacker credits the attacker's survival value.
    """
    if not candidates or power <= 0:
        return ()

    atk_value = 0.0
    atk_t = 0
    atk_survives_fs = False
    fs_dmg = 0
    fs_dth = False
    unkillable_reg_dmg = 0
    unkillable_reg_dth = False
    reg_info: dict[int, tuple[int, bool, float]] = {}

    if attacker_survival is not None:
        source, fs_blockers, unkillable = attacker_survival
        atk_t = _pt(source)[1]
        atk_indestructible = _has_extended_keyword(source, "indestructible")
        atk_value = max(3.0, _creature_board_value(source))
        for b in fs_blockers:
            if not prevents_damage(source, b):
                bp = max(0, _pt(b)[0])
                fs_dmg += bp
                if bp > 0 and _has(b, "deathtouch"):
                    fs_dth = True
        atk_survives_fs = atk_indestructible or not (fs_dmg >= atk_t or (fs_dmg > 0 and fs_dth))
        for b in unkillable:
            is_fs_only = _has(b, "first strike") and not _has(b, "double strike")
            if not is_fs_only and not prevents_damage(source, b):
                bp = max(0, _pt(b)[0])
                unkillable_reg_dmg += bp
                if bp > 0 and _has(b, "deathtouch"):
                    unkillable_reg_dth = True
        for b in candidates:
            is_fs_only = _has(b, "first strike") and not _has(b, "double strike")
            if is_fs_only or prevents_damage(source, b):
                reg_info[id(b)] = (0, False, 0.0)
            else:
                bp = max(0, _pt(b)[0])
                reg_info[id(b)] = (
                    bp,
                    bp > 0 and _has(b, "deathtouch"),
                    (0.5 * bp) if _has(b, "lifelink") else 0.0,
                )

    if len(candidates) <= 8:
        best_key: tuple[float, int, int] | None = None
        best_combo: tuple[dict, ...] = ()
        all_reg_dmg = unkillable_reg_dmg + sum(info[0] for info in reg_info.values())
        for size in range(1, len(candidates) + 1):
            for combo in combinations(candidates, size):
                cost = sum(lethal[id(b)] for b in combo)
                if cost > power:
                    continue
                score = sum(kill_values[id(b)] for b in combo)
                if attacker_survival is not None:
                    combo_ids = {id(b) for b in combo}
                    # Regular-step lifelink blockers killed in FS step never deal damage.
                    score += sum(reg_info[bid][2] for bid in combo_ids)
                    if atk_survives_fs:
                        killed_reg_dmg = sum(reg_info[bid][0] for bid in combo_ids)
                        surviving_dmg = fs_dmg + all_reg_dmg - killed_reg_dmg
                        surviving_dth = (
                            fs_dth
                            or unkillable_reg_dth
                            or any(reg_info[id(b)][1] for b in candidates if id(b) not in combo_ids)
                        )
                        atk_indestructible = _has_extended_keyword(attacker_survival[0], "indestructible")
                        if atk_indestructible or not (
                            surviving_dmg >= atk_t or (surviving_dmg > 0 and surviving_dth)
                        ):
                            score += atk_value
                body_sum = sum(_pt(b)[0] + _pt(b)[1] for b in combo)
                key = (round(score, 6), len(combo), body_sum)
                if best_key is None or key > best_key:
                    best_key = key
                    best_combo = combo
        return best_combo

    # Beyond 8 killable blockers, pick greedily by value density.
    ranked = sorted(
        candidates,
        key=lambda b: (
            kill_values[id(b)] / max(1, lethal[id(b)]),
            kill_values[id(b)],
            -lethal[id(b)],
        ),
        reverse=True,
    )
    picked: list[dict] = []
    remaining_power = power
    for b in ranked:
        need = lethal[id(b)]
        if need <= remaining_power and kill_values[id(b)] > 0:
            picked.append(b)
            remaining_power -= need
    return tuple(picked)


def _damage_order(
    power: int, blockers: list[dict], deathtouch: bool, source: dict | None = None
) -> list[dict]:
    """The attacker's damage assignment order (rule 510.1c): value-aware post-combat ordering.

    Evaluates feasible blocker kill subsets by post-combat board value rather than
    raw kill count alone: preserves a first-strike or double-strike attacker when
    killing a high-power or deathtouch regular-strike blocker saves it, prioritizes
    high-value threats/engines/lifelink blockers, and discounts blockers with
    adverse death triggers or recurring return effects. Up to eight killable
    blockers are searched exactly; beyond that, highest value-per-damage leads.
    """
    if len(blockers) <= 1:
        # No ordering decision exists; avoid subset scoring for single blocks.
        return list(blockers)
    unkillable = [
        b
        for b in blockers
        if _has_extended_keyword(b, "indestructible") or (source is not None and prevents_damage(b, source))
    ]
    killable = [b for b in blockers if b not in unkillable]
    if not killable:
        return list(unkillable)
    lethal = {
        id(b): (
            min(1, max(0, _pt(b)[1] - b.get("_combat_damage", 0)))
            if deathtouch
            else max(0, _pt(b)[1] - b.get("_combat_damage", 0))
        )
        for b in killable
    }
    kill_values = {id(b): _blocker_kill_value(b) for b in killable}

    atk_fs = source is not None and (_has(source, "first strike") or _has(source, "double strike"))
    atk_ds = source is not None and _has(source, "double strike")
    fs_blockers = (
        [b for b in blockers if _has(b, "first strike") or _has(b, "double strike")] if atk_fs else []
    )
    survival_ctx = (source, fs_blockers, unkillable) if (atk_fs and source is not None) else None

    chosen = _best_value_kill_subset(power, killable, lethal, kill_values, attacker_survival=survival_ctx)
    chosen_ids = {id(b) for b in chosen}
    first = sorted(chosen, key=lambda b: (lethal[id(b)], -kill_values[id(b)]))
    remaining_killable = [b for b in killable if id(b) not in chosen_ids]
    if atk_ds and len(remaining_killable) > 1:
        # For double strike, also order the second strike's kills by value.
        second = _best_value_kill_subset(power, remaining_killable, lethal, kill_values)
        second_ids = {id(b) for b in second}
        rest_head = sorted(second, key=lambda b: (lethal[id(b)], -kill_values[id(b)]))
        rest_tail = sorted(
            (b for b in remaining_killable if id(b) not in second_ids),
            key=lambda b: (-kill_values[id(b)] / max(1, lethal[id(b)]), lethal[id(b)]),
        )
        rest = rest_head + rest_tail
    else:
        rest = sorted(
            remaining_killable,
            key=lambda b: (-kill_values[id(b)] / max(1, lethal[id(b)]), lethal[id(b)]),
        )
    return first + rest + unkillable


def _hit_flags(attacker: dict) -> tuple[bool, bool]:
    """(a player hit needs ``player_hit``, a player hit ends the game) for one attacker."""
    text = str(attacker.get("oracle_text") or "").lower()
    keywords = attacker.get("keywords") or ()
    relevant = any(word in text for word in ("toxic", "poisonous", "infect", "mills"))
    relevant |= any(str(k).lower().startswith(("toxic", "poisonous", "infect")) for k in keywords)
    terminal = (
        "loses the game" in text
        or any(str(a) == "19443" for a in (attacker.get("ability_grp_ids") or ()))
        or any(str(a) == "19443" for a in (attacker.get("granted_abilities") or ()))
    )
    return relevant, terminal


def _resolve_attacker(
    attacker: dict,
    assigned: list[dict],
    *,
    defending_player: bool = True,
    keys: dict[int, tuple | None] | None = None,
    flags: dict[int, tuple[bool, bool]] | None = None,
) -> CombatOutcome:
    out = _resolve_attacker_damage(attacker, assigned, keys=keys)
    out.combat_damage = out.damage_through
    if defending_player and out.player_hits:
        found = None if flags is None else flags.get(id(attacker))
        if found is None:
            found = _hit_flags(attacker)
            if flags is not None:
                flags[id(attacker)] = found
        relevant, terminal = found
        if not relevant and not terminal:
            return out
        bonus = int(attacker.get("combat_hit_bonus") or 0)
        damage = max(0, out.damage_through - bonus)
        life, out.poison_given, out.cards_milled = player_hit(attacker, damage, out.player_hits)
        out.damage_through = life + bonus
        if out.first_strike_damage:
            out.first_strike_damage = player_hit(attacker, out.first_strike_damage, 1)[0]
        out.player_loses = terminal and loses_on_combat_hit(attacker)
    return out


# --- Repeated-fight memo ------------------------------------------------------
#
# One line search resolves the same attacker/blocker fight thousands of times:
# the block-plan walk scores every assignment, and each assignment re-resolves
# fights that differ only in which other attackers were chosen. On the slow
# real boards 9,955 resolutions collapse to 762 distinct fights (~13x). The
# resolution is a pure function of the fields below, so memoize it by content.
#
# The cached value stores dead blockers as indices into ``assigned`` and the
# delta dicts as item tuples: callers get fresh objects and the current card
# dicts, so later scoring (swing_of, material) still reads the live bodies.

_RESOLVE_CACHE: OrderedDict[tuple, _FightSnapshot] = OrderedDict()
_RESOLVE_LOCK = threading.Lock()
_RESOLVE_CACHE_SIZE = 4096


@dataclass(frozen=True)
class _FightSnapshot:
    damage_through: int
    attacker_died: bool
    dead_indices: tuple[int, ...]
    life_gained: int
    blocker_life_gained: int
    counter_deltas: tuple[tuple[int, int], ...]
    damage_deltas: tuple[tuple[int, int], ...]
    first_strike_damage: int
    first_strike_blocker_gain: int
    combat_damage: int
    player_hits: int
    poison_given: int
    cards_milled: int
    player_loses: bool


def _tuple_field(obj: dict, field: str) -> tuple | None:
    value = obj.get(field)
    return None if value is None else tuple(value)


def _counters_key(obj: dict) -> tuple | None:
    """Hashable counter state, or ``None`` when the memo cannot key it.

    ``is_creature_modified`` rejects bool counters, so True and 1 are not
    interchangeable even though Python considers them equal keys. Counter
    values the resolver ignores (a list, say) are not hashable; rather than
    inventing a semantic for them, the caller bypasses the memo and resolves
    exactly as it did before the cache existed.
    """
    counters = obj.get("counters")
    if isinstance(counters, dict):
        parts = []
        for kind, amount in counters.items():
            if not isinstance(amount, (int, float, str)):
                return None
            parts.append((str(kind), type(amount).__name__, amount))
        return tuple(sorted(parts))
    if isinstance(counters, (list, tuple)):
        return tuple(str(counter) for counter in counters)
    return ()


def _colors_key(card: dict) -> tuple | None:
    """The first color field ``source_colors`` would read, card before ``_card``."""
    raw = card.get("_card")
    inner = raw if isinstance(raw, dict) else {}
    for name in ("_source_colors", "modified_colors", "colors"):
        for obj in (card, inner):
            value = obj.get(name)
            if value is not None:
                return tuple(str(color) for color in value)
    return None


def _players_key(card: dict) -> tuple | None:
    raw = card.get("_card")
    value = card.get("protection_from_players")
    if value is None and isinstance(raw, dict):
        value = raw.get("protection_from_players")
    return None if not value else tuple(str(player) for player in value)


def _controller_key(card: dict) -> object:
    value = card.get("_source_controller_seat_id") or card.get("controller_seat_id")
    if value:
        return value
    raw = card.get("_card")
    if isinstance(raw, dict):
        return raw.get("_source_controller_seat_id") or raw.get("controller_seat_id") or None
    return None


def _fight_key(card: dict) -> tuple | None:
    """Every field ``_resolve_attacker_damage`` reads from one body.

    Plain field reads only: this runs on every resolution, so it must stay
    cheaper than the resolution it replaces.
    """
    raw = card.get("_card")
    # ``combat_protection._raw`` is ``card.get("_card") or card``: an empty
    # ``_card`` falls back to the top-level body, so its fields must be keyed
    # from the top level too.
    inner = raw if isinstance(raw, dict) and raw and raw is not card else None
    counters = () if card.get("counters") is None else _counters_key(card)
    if counters is None:
        return None
    # Reuse the same backing dictionary while reading the cache inputs.
    backing = raw if isinstance(raw, dict) else None
    colors = None
    for color_field in ("_source_colors", "modified_colors", "colors"):
        value = card.get(color_field)
        if value is None and backing is not None:
            value = backing.get(color_field)
        if value is not None:
            colors = tuple(str(color) for color in value)
            break
    players = card.get("protection_from_players")
    if players is None and backing is not None:
        players = backing.get("protection_from_players")
    players = None if not players else tuple(str(player) for player in players)
    controller = card.get("_source_controller_seat_id") or card.get("controller_seat_id")
    if not controller and backing is not None:
        controller = backing.get("_source_controller_seat_id") or backing.get("controller_seat_id")
    controller = controller or None
    parts = [
        card.get("instance_id"),
        card.get("name"),
        card.get("power"),
        card.get("toughness"),
        card.get("oracle_text"),
        (None if (value := card.get("keywords")) is None else tuple(value)),
        (None if (value := card.get("ability_grp_ids")) is None else tuple(value)),
        (None if (value := card.get("granted_abilities")) is None else tuple(value)),
        bool(card.get("_protection_future")),
        colors,
        bool(card.get("damage_cant_be_prevented")),
        players,
        controller,
        counters,
        card.get("_combat_damage", 0),
        bool(card.get("_track_combat_damage")),
        card.get("combat_hit_bonus"),
        card.get("_counter_shift", 0),
    ]
    if inner is not None:
        inner_counters = () if inner.get("counters") is None else _counters_key(inner)
        if inner_counters is None:
            return None
        parts.extend(
            (
                inner.get("oracle_text"),
                inner.get("power"),
                inner.get("toughness"),
                (None if (value := inner.get("keywords")) is None else tuple(value)),
                (None if (value := inner.get("ability_grp_ids")) is None else tuple(value)),
                (None if (value := inner.get("granted_abilities")) is None else tuple(value)),
                (None if (value := inner.get("removed_abilities")) is None else tuple(value)),
                inner_counters,
                bool(inner.get("damage_cant_be_prevented")),
                inner.get("_combat_damage", 0),
            )
        )
    else:
        parts.append(None if (value := card.get("removed_abilities")) is None else tuple(value))
    parts.extend(
        (
            card.get("cmc"),
            card.get("mana_value"),
            card.get("mana_cost"),
            bool(card.get("is_token")),
            card.get("object_kind"),
            card.get("_engine_value"),
            swing_of(card),
            token_expires(card),
            return_credit(card),
        )
    )
    return tuple(parts)


_MISSING = object()


def _fight_key_cached(card: dict, keys: dict[int, tuple | None] | None) -> tuple | None:
    """``_fight_key`` from a per-search cache of unchanged bodies, or computed once.

    ``keys`` is local to one ``_search_blocks`` call (see there): the same
    handful of bodies recur in hundreds of fights, and their content cannot
    change while the call holds them. ``id`` is only the lookup handle; the
    value is always the content key ``_fight_key`` would return now.
    """
    if keys is None:
        return _fight_key(card)
    key = keys.get(id(card), _MISSING)
    if key is _MISSING:
        key = _fight_key(card)
        keys[id(card)] = key
    return key


def _fight_snapshot(out: CombatOutcome, assigned: list[dict]) -> _FightSnapshot:
    dead_indices = []
    for dead in out.blockers_died:
        for index, body in enumerate(assigned):
            if body is dead:
                dead_indices.append(index)
                break
    return _FightSnapshot(
        damage_through=out.damage_through,
        attacker_died=out.attacker_died,
        dead_indices=tuple(dead_indices),
        life_gained=out.life_gained,
        blocker_life_gained=out.blocker_life_gained,
        counter_deltas=tuple(out.counter_deltas.items()),
        damage_deltas=tuple(out.damage_deltas.items()),
        first_strike_damage=out.first_strike_damage,
        first_strike_blocker_gain=out.first_strike_blocker_gain,
        combat_damage=out.combat_damage,
        player_hits=out.player_hits,
        poison_given=out.poison_given,
        cards_milled=out.cards_milled,
        player_loses=out.player_loses,
    )


def _outcome_from_snapshot(snapshot: _FightSnapshot, assigned: list[dict]) -> CombatOutcome:
    return CombatOutcome(
        damage_through=snapshot.damage_through,
        attacker_died=snapshot.attacker_died,
        blockers_died=[assigned[index] for index in snapshot.dead_indices],
        life_gained=snapshot.life_gained,
        blocker_life_gained=snapshot.blocker_life_gained,
        counter_deltas=dict(snapshot.counter_deltas),
        damage_deltas=dict(snapshot.damage_deltas),
        first_strike_damage=snapshot.first_strike_damage,
        first_strike_blocker_gain=snapshot.first_strike_blocker_gain,
        combat_damage=snapshot.combat_damage,
        player_hits=snapshot.player_hits,
        poison_given=snapshot.poison_given,
        cards_milled=snapshot.cards_milled,
        player_loses=snapshot.player_loses,
    )


def _resolve_attacker_damage(
    attacker: dict, assigned: list[dict], *, keys: dict[int, tuple | None] | None = None
) -> CombatOutcome:
    if not assigned:
        # Unblocked damage is the cheap fast path and has no blocker-dependent
        # work to reuse; keying it would cost more than resolving it.
        return _resolve_attacker_damage_uncached(attacker, assigned)
    attacker_key = _fight_key_cached(attacker, keys)
    if attacker_key is None:
        return _resolve_attacker_damage_uncached(attacker, assigned)
    blocker_keys = tuple(_fight_key_cached(body, keys) for body in assigned)
    if None in blocker_keys:
        return _resolve_attacker_damage_uncached(attacker, assigned)
    key = (attacker_key, blocker_keys)
    with _RESOLVE_LOCK:
        snapshot = _RESOLVE_CACHE.get(key)
        if snapshot is not None:
            _RESOLVE_CACHE.move_to_end(key)
    if snapshot is not None:
        return _outcome_from_snapshot(snapshot, assigned)
    out = _resolve_attacker_damage_uncached(attacker, assigned)
    with _RESOLVE_LOCK:
        _RESOLVE_CACHE[key] = _fight_snapshot(out, assigned)
        while len(_RESOLVE_CACHE) > _RESOLVE_CACHE_SIZE:
            _RESOLVE_CACHE.popitem(last=False)
    return out


def _resolve_attacker_damage_uncached(attacker: dict, assigned: list[dict]) -> CombatOutcome:
    """Resolve one attacker against its assigned blockers.

    Simplified damage model:
      - If no blockers: all power goes through.
      - If blockers: the attacker orders them (rule 510.1c) to kill as many as
        it can, the biggest bodies among equal counts (``_damage_order``),
        then remaining damage spills to player iff attacker has trample. A
        3/2 double-blocked by a 1/5 and a 1/2 kills the 1/2; it does not dump
        its damage into the 1/5.
      - First strike: attacker strikes first. Blockers killed in the FS
        step don't deal damage back.
      - Deathtouch: any damage to a blocker is lethal; when choosing how
        to spread damage with deathtouch+trample, 1 point per blocker is
        "lethal" for spillover math.
      - An attacker marked ``combat_hit_bonus`` (``combat_strategy.with_hit_bonus``:
        a combat-damage-to-a-player trigger that adds damage this combat,
        such as Shark Shredder's reanimation into an attacker) deals that
        much more when it connects.
    """
    atk_p, atk_t = _pt(attacker)
    atk_p = max(0, atk_p)
    atk_ds = _has(attacker, "double strike")
    atk_lifelink = _has(attacker, "lifelink")
    out = CombatOutcome()

    if not assigned:
        # Unblocked branches dominate repeated forecasts. Only double strike
        # and lifelink affect this result; defer blocked-combat keyword work.
        out.player_hits = (2 if atk_ds else 1) if atk_p > 0 else 0
        out.damage_through = atk_p * (2 if atk_ds else 1)
        out.first_strike_damage = atk_p if atk_ds or _has(attacker, "first strike") else 0
        out.life_gained = out.damage_through if atk_lifelink else 0
        if out.damage_through > 0 and "combat_hit_bonus" in attacker:
            out.damage_through += int(attacker["combat_hit_bonus"] or 0)
        return out

    if (
        attacker.get("_track_combat_damage")
        or attacker.get("_combat_damage")
        or infect_source(attacker)
        or any(b.get("_combat_damage") or infect_source(b) for b in assigned)
    ):
        from arenamcp.combat_infect import resolve_damage_steps

        return resolve_damage_steps(attacker, assigned)
    atk_dth = _has(attacker, "deathtouch")
    atk_trample = _has(attacker, "trample")
    atk_fs = _has(attacker, "first strike") or atk_ds
    atk_indestructible = _has_extended_keyword(attacker, "indestructible")

    assigned = _damage_order(atk_p, assigned, atk_dth, attacker)

    def first_striker(card: dict) -> bool:
        return _has(card, "first strike") or _has(card, "double strike")

    fs_blockers = [b for b in assigned if first_striker(b)]

    def blockers_strike(blockers: list[dict]) -> tuple[int, bool]:
        dealing = [b for b in blockers if not prevents_damage(attacker, b)]
        out.blocker_life_gained += sum(max(0, _pt(b)[0]) for b in dealing if _has(b, "lifelink"))
        return (
            sum(max(0, _pt(b)[0]) for b in dealing),
            any(_has(b, "deathtouch") and _pt(b)[0] > 0 for b in dealing),
        )

    if not atk_fs and not fs_blockers:
        # One simultaneous damage step: the common case, kept cheap for the line search.
        dmg_left = atk_p
        dealt = 0
        # Without trample, overassigning to an unprotected blocker preserves
        # lifelink: no damage need be wasted on a protected blocker. Trample
        # still requires assigning lethal to every blocker before the player.
        damage_targets = (
            assigned if atk_trample else [b for b in assigned if not prevents_damage(b, attacker)]
        )
        for blk in damage_targets:
            blk_t = _pt(blk)[1]
            lethal = 1 if (atk_dth and blk_t > 0) else max(0, blk_t)
            take = min(dmg_left, lethal)
            prevented = prevents_damage(blk, attacker)
            dealt += 0 if prevented else take
            if (
                not prevented
                and take > 0
                and take >= lethal
                and not _has_extended_keyword(blk, "indestructible")
            ):
                out.blockers_died.append(blk)
            dmg_left -= take
            if dmg_left <= 0:
                break
        if atk_trample and dmg_left > 0:
            out.player_hits = 1
            out.damage_through = dmg_left + int(attacker.get("combat_hit_bonus") or 0)
        # Excess without trample is assigned to one of the unprotected
        # blockers, even if lethal damage was already assigned to it.
        if atk_trample or damage_targets:
            dealt += dmg_left
        out.life_gained = dealt if atk_lifelink else 0
        back, deathtouch_back = blockers_strike(assigned)
        if not atk_indestructible and (back >= atk_t or (back > 0 and deathtouch_back)):
            out.attacker_died = True
        return out

    # Damage marked on each blocker and on the attacker carries from the
    # first-strike step into the regular step (a double striker's first hit
    # counts toward lethal on its second).
    marked: dict[int, int] = {id(b): 0 for b in assigned}
    taken = 0
    returning_deathtouch = False

    def attacker_strikes() -> None:
        # A creature whose blockers are all gone deals no damage without trample (702.19e).
        alive = [b for b in assigned if b not in out.blockers_died]
        dmg_left = atk_p
        dealt = 0
        damage_targets = alive if atk_trample else [b for b in alive if not prevents_damage(b, attacker)]
        for blk in damage_targets:
            blk_t = _pt(blk)[1]
            remaining = max(0, blk_t - marked[id(blk)])
            lethal = 1 if (atk_dth and remaining > 0) else remaining
            take = min(dmg_left, lethal)
            prevented = prevents_damage(blk, attacker)
            dealt += 0 if prevented else take
            marked[id(blk)] += 0 if prevented else take
            if (
                not prevented
                and take > 0
                and take >= lethal
                and not _has_extended_keyword(blk, "indestructible")
            ):
                out.blockers_died.append(blk)
            dmg_left -= take
            if dmg_left <= 0:
                break
        if atk_trample and dmg_left > 0:
            out.player_hits += 1
            out.damage_through += dmg_left
        if atk_trample or damage_targets:
            dealt += dmg_left
        if atk_lifelink:
            out.life_gained += dealt

    def attacker_dead() -> bool:
        return not atk_indestructible and ((returning_deathtouch and taken > 0) or taken >= atk_t)

    # --- First-strike step: first and double strikers on both sides, simultaneously ---
    if atk_fs or fs_blockers:
        if atk_fs and atk_p > 0:
            attacker_strikes()
        damage, returning_deathtouch = blockers_strike(fs_blockers)
        taken += damage
        out.first_strike_damage = out.damage_through
        out.first_strike_blocker_gain = out.blocker_life_gained
        if attacker_dead():
            out.attacker_died = True
            if out.damage_through > 0:
                out.damage_through += int(attacker.get("combat_hit_bonus") or 0)
            return out

    # --- Regular step: what has no first strike, and double strikers again ---
    alive = [b for b in assigned if b not in out.blockers_died]
    if atk_p > 0 and (atk_ds or not atk_fs):
        attacker_strikes()
    regular = [b for b in alive if not first_striker(b) or _has(b, "double strike")]
    damage, deathtouch_back = blockers_strike(regular)
    taken += damage
    returning_deathtouch = returning_deathtouch or deathtouch_back
    out.attacker_died = attacker_dead()
    if out.damage_through > 0:
        out.damage_through += int(attacker.get("combat_hit_bonus") or 0)
    return out


# --- Declare blockers solver -------------------------------------------


@dataclass
class BlockPlan:
    # blocker_instance_id -> attacker_instance_id (0 = do not block)
    assignments: dict[int, int] = field(default_factory=dict)
    damage_through: int = 0
    attackers_killed_material: int = 0
    blockers_lost_material: int = 0
    explanation: str = ""
    score: float = 0.0
    evaluated: int = 0  # block assignments scored (search cost)
    blockers_lost_ids: frozenset[int] = frozenset()
    recovery_credit: float = 0.0
    attacker_life_gained: int = 0  # the attacking side's lifelink gain under these blocks
    blocker_life_gained: int = 0  # defending player's lifelink, separate from death triggers
    attackers_killed_ids: frozenset[int] = frozenset()
    # Expected material lost to a combat trick of the attacking player (TrickExposure).
    trick_cost: float = 0.0
    # The blocks in this plan that count on exact damage or two or more blockers into open mana.
    trick_risk: str = ""
    # The best plan before trick risk was priced, when trick risk rejected it.
    trick_rejected: str = ""
    # Death triggers (``death_triggers``, ledger #184): the life the blocking side loses to the
    # deaths this plan causes (negative: gains), and the life the attacking side gains from them
    # (negative: loses; also counted in ``attacker_life_gained``).
    death_drain: int = 0
    attacker_death_life: int = 0
    player_loses: bool = False  # terminal combat-hit trigger or ten poison
    poison_given: int = 0
    cards_milled: int = 0
    draw_loss_pending: bool = False  # milling alone does not lose the game
    # Name of our own affordable combat trick backing this block plan, if any.
    own_trick_used: str = ""
    # False when the search fell back to the greedy heuristic or hit a deadline.
    exhaustive: bool = field(default=True, repr=False, compare=False)

    @property
    def net_life_lost(self) -> int:
        return self.damage_through + self.death_drain - self.blocker_life_gained


# What a life point the attacking side gains from a death trigger costs the blocking side, in
# material points (a life point of the blocking side's own at 20 life is one). Their life is the
# race, not survival: Vein Ripper's gains took them from 4 to 12, out of our lethal range
# (match 4d934402 T11).
DEATH_LIFE_WEIGHT = 0.5


def _death_life(
    attacker: dict, outcome: CombatOutcome, swings: dict[int, tuple[int, int]] | None = None
) -> tuple[int, int]:
    """(blocking side's life change, attacking side's) from one fight's deaths (``death_swing``)."""
    blocking = attacking = 0
    if outcome.attacker_died:
        own, other = _swing_of(attacker, swings)
        attacking += own
        blocking += other
    for dead in outcome.blockers_died:
        own, other = _swing_of(dead, swings)
        blocking += own
        attacking += other
    return blocking, attacking


# --- Combat tricks after blocks (#74) -------------------------------------------
#
# 2026-10-19 T13 (match abde2a07): a lone Creakwood Safewright 5/5 attacked into
# our three untapped creatures with Swamp + Forest open and 4 cards in hand. The
# solver scored the triple block with exactly 5 power (2+2+1) at 0.0 against
# -6.67 for no block, at every life total from 8 to 20; the coach prompt called
# it "Computed optimal blocks" and the model followed. Scarblade's Malice
# (deathtouch + lifelink, {B}) killed all three blockers and gained them 5.
# A block that kills the attacker only by exact damage, or only with two or
# more blockers, is what a pump, a deathtouch grant or a removal spell on one
# blocker turns into a blowout. Its expected cost is charged when the attacking
# player has open mana and cards in hand, hardest for a lone attacker swinging
# into two or more untapped blockers: an attack that only makes sense with a trick.

# Chance one unknown card in hand is a castable combat trick.
TRICK_RATE_PER_CARD = 0.12
# One open mana casts fewer tricks than two.
ONE_MANA_TRICK_FACTOR = 0.6
# A lone attacker into two or more blockers that can kill it: half the remaining doubt.
LONE_ATTACKER_TRICK_WEIGHT = 0.5
TRICK_PROBABILITY_CAP = 0.9
# The trick shapes priced: a +2/+2 pump, and a deathtouch grant (Scarblade's Malice).
TRICK_PUMP = 2


@dataclass(frozen=True)
class TrickExposure:
    """What the attacking player has for a trick once blocks are declared."""

    open_mana: int
    hand_size: int

    @property
    def live(self) -> bool:
        return self.open_mana > 0 and self.hand_size > 0

    def describe(self) -> str:
        cards = "card" if self.hand_size == 1 else "cards"
        return f"{self.open_mana} open mana and {self.hand_size} {cards} in hand"


def trick_probability(exposure: TrickExposure | None, *, lone_attacker: bool = False) -> float:
    """Approximate chance the attacking player holds a castable combat trick."""
    if exposure is None or not exposure.live:
        return 0.0
    chance = 1.0 - (1.0 - TRICK_RATE_PER_CARD) ** min(exposure.hand_size, 7)
    if exposure.open_mana < 2:
        chance *= ONE_MANA_TRICK_FACTOR
    if lone_attacker:
        chance += (1.0 - chance) * LONE_ATTACKER_TRICK_WEIGHT
    return min(chance, TRICK_PROBABILITY_CAP)


def attacking_trick_exposure(state: dict | None, attacking_seat: Any = None) -> TrickExposure | None:
    """The attacking player's open mana and hand size from a planner-shape state; None when unknown.

    The attacker defaults to the opponent (we are the ones blocking). Mana is
    their untapped sources that can tap now plus their pool, mana that cannot
    cast spells left out (``opponent_tricks._mana_sources``).
    """
    if not isinstance(state, dict):
        return None
    players = [p for p in state.get("players") or [] if isinstance(p, dict)]
    local = state.get("local_seat_id") or next((p.get("seat_id") for p in players if p.get("is_local")), None)
    if attacking_seat is None:
        attacking_seat = state.get("opponent_seat_id") or next(
            (p.get("seat_id") for p in players if p.get("seat_id") not in (None, local)), None
        )
    if attacking_seat is None or attacking_seat == local:
        return None
    # This estimate prices unknown spells in hand, not activated abilities.
    # Voice of Victory (#339) forbids those spells on its controller's turn.
    # Match the unconditional static sentence, not a trigger/conditional effect.
    active = (state.get("turn") or {}).get("active_player")
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict) or card.get("is_phased_out"):
            continue
        controller = source_controller(card)
        text = re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")).lower().replace("’", "'")
        if (
            controller is not None
            and controller == active
            and controller != attacking_seat
            and re.search(
                r"(?:^|[.\n])\s*your opponents can't cast spells during your turn\s*(?:[.]|$)", text
            )
        ):
            return TrickExposure(open_mana=0, hand_size=0)
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    hand = next(
        (
            value
            for value in (zones.get("opponent_hand_count"), state.get("opponent_hand_count"))
            if isinstance(value, int) and not isinstance(value, bool)
        ),
        None,
    )
    if hand is None or hand < 0:
        return None
    try:
        from arenamcp.opponent_tricks import _mana_sources

        sources = _mana_sources(state, attacking_seat)
    except Exception as error:  # never let the trick estimate break a block search
        logger.debug("trick exposure: no mana sources (%s)", error)
        return None
    open_mana = sum(1 for source in sources if not getattr(source, "restricted", False))
    return TrickExposure(open_mana=open_mana, hand_size=hand)


def _with_keyword(card: dict, keyword: str) -> dict:
    return {**card, "keywords": [*(card.get("keywords") or ()), keyword]}


def _fight_value(attacker: dict, outcome: CombatOutcome) -> int:
    """Material the blocking side nets in one fight: the attacker if it dies, minus dead blockers."""
    killed = _death_material(attacker) if outcome.attacker_died else 0
    return killed - sum(_death_material(dead) for dead in outcome.blockers_died)


def _blowout_loss(attacker: dict, assigned: list[dict], outcome: CombatOutcome) -> int:
    """Material a trick of the attacker's controller costs this block; 0 when the block is not exposed.

    Exposed: the block kills the attacker, and it does so only by exact
    damage (one more toughness and it lives) or only with two or more
    blockers. The cost is the worst of a +2/+2 pump and a deathtouch grant
    against what the block was counted to net.
    """
    if not assigned or not outcome.attacker_died:
        return 0
    power, toughness = _pt(attacker)
    exact = not _resolve_attacker({**attacker, "toughness": toughness + 1}, assigned).attacker_died
    if len(assigned) < 2 and not exact:
        return 0
    planned = _fight_value(attacker, outcome)
    pumped = {**attacker, "power": power + TRICK_PUMP, "toughness": toughness + TRICK_PUMP}
    worst = min(
        _fight_value(attacker, _resolve_attacker(pumped, assigned)),
        _fight_value(attacker, _resolve_attacker(_with_keyword(attacker, "deathtouch"), assigned)),
    )
    return max(0, planned - worst)


# --- Our own castable combat tricks & on-board pump/protection activations ----

_OWN_TRICK_ARENA_PIP = re.compile(r"o(\([^)]*\)|\d+|[a-z])", re.IGNORECASE)
_OWN_TRICK_KEYWORDS = (
    "indestructible",
    "hexproof",
    "double strike",
    "first strike",
    "lifelink",
    "trample",
    "deathtouch",
    "flying",
    "menace",
)
_OWN_TRICK_WORD_NUMS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4}
_OWN_TRICK_ABILITY_RE = re.compile(r"^\s*(?P<cost>[^:\n\"“”]{1,90}?)\s*:\s*(?P<effect>.+)$")
_OWN_TRICK_LOYALTY_RE = re.compile(r"^[+−–-]?(?:\d+|x)$")
_OWN_TRICK_TAP_RE = re.compile(r"\{o?t\}", re.IGNORECASE)
_OWN_TRICK_MANA_PIP_RE = re.compile(r"\{[^}]+\}")
_OWN_TRICK_SELF_SAC_RE = re.compile(
    r"\bsacrifice\s+(?:this\s+(?:creature|permanent|artifact|enchantment)|~|cardname)\b"
)
_OWN_TRICK_HAND_GY_RE = re.compile(r"\bdiscard\s+(?:this card|~)\b|\bfrom your graveyard\b|^channel\b")
_OWN_TRICK_SILENCE_RE = re.compile(
    r"\bduring your turn,\s*(?:your )?opponents can't cast spells\b"
    r"|\b(?:your )?opponents can't cast spells during your turn\b"
    r"|\bplayers can't cast spells during combat\b"
)
_OWN_TRICK_TEAM_PT_RE = re.compile(
    r"\b(?P<scope>attacking |blocking )?creatures you control get \+(\d+)/([+-]\d+)(?!\s+for each)"
)
_OWN_TRICK_TARGET_PT_RE = re.compile(
    r"\btarget (?:other )?(?P<scope>attacking |blocking |tapped |untapped )?"
    r"(?:creature|permanent)(?: you control)?"
    r"\s+gets \+(\d+)/([+-]\d+)(?!\s+for each)"
)
_OWN_TRICK_ATTACHED_PT_RE = re.compile(
    r"\b(?:enchanted|equipped) creature\s+gets \+(\d+)/([+-]\d+)(?!\s+for each)"
)
_OWN_TRICK_COUNTER_RE = re.compile(
    r"\bput (a|an|one|two|three|four|\d+) \+1/\+1 counters? on "
    r"(?P<who>target (?:other )?(?:attacking |blocking )?creature(?: you control)?"
    r"|each creature you control|this creature|~|cardname)\b"
)
_OWN_TRICK_FLASH_WORD_RE = re.compile(r"\bflash\b")
_OWN_TRICK_HAND_CARD_COST = 2.5
_OWN_TRICK_BOARD_TIEBREAK = 0.1
_OWN_TRICK_MAX_REPEATS = 6


@dataclass(frozen=True)
class OwnCombatTrick:
    """An affordable instant-speed combat trick we hold in hand or on the battlefield."""

    name: str
    source_kind: str  # "hand" | "board"
    power_bonus: int = 0
    toughness_bonus: int = 0
    keywords: tuple[str, ...] = ()
    affects_all: bool = False
    self_only: bool = False
    source_instance_id: int | None = None
    bound_target_id: int | None = None
    only_attacking: bool = False
    only_blocking: bool = False
    mana_cost: str = ""
    uses_tap: bool = False
    max_activations: int = 1

    @property
    def total_power_bonus(self) -> int:
        return self.power_bonus * max(1, self.max_activations)

    @property
    def total_toughness_bonus(self) -> int:
        return self.toughness_bonus * max(1, self.max_activations)


def _normalize_mana_cost(raw: str) -> str:
    """Convert Arena's '{o1oG}' style symbols to standard '{1}{G}'."""
    if not raw:
        return ""

    def _expand(match: re.Match) -> str:
        inner = match.group(1)
        pips = _OWN_TRICK_ARENA_PIP.findall(inner)
        if pips and "".join(f"o{pip}" for pip in pips).lower() == inner.lower():
            return "".join("{" + pip.strip("()").upper() + "}" for pip in pips)
        return "{" + inner.upper() + "}"

    return re.sub(r"\{([^}]*)\}", _expand, str(raw))


def _mana_cost_affordable(cost: str, sources: list) -> bool:
    """True when ``sources`` can pay every mana symbol in ``cost``."""
    from arenamcp.mulligan_policy import _mana_value, _pip_matching, _pips

    norm = _normalize_mana_cost(cost)
    mana_part = "".join(
        sym for sym in _OWN_TRICK_MANA_PIP_RE.findall(norm) if sym.upper() not in ("{T}", "{Q}")
    )
    if not mana_part:
        return True
    if "{X}" in mana_part:
        return False
    return _mana_value(mana_part) <= len(sources) and _pip_matching(_pips(mana_part), sources)


def _repeatable_activations(cost: str, sources: list, cap: int = _OWN_TRICK_MAX_REPEATS) -> int:
    """How many times a repeatable mana-only activation cost can be paid from ``sources``."""
    from arenamcp.mulligan_policy import _mana_value

    norm = _normalize_mana_cost(cost)
    mana_part = "".join(
        sym for sym in _OWN_TRICK_MANA_PIP_RE.findall(norm) if sym.upper() not in ("{T}", "{Q}")
    )
    mv = _mana_value(mana_part)
    if mv <= 0:
        return 1
    max_possible = min(cap, len(sources) // mv)
    count = 0
    for k in range(1, max_possible + 1):
        if _mana_cost_affordable(mana_part * k, sources):
            count = k
        else:
            break
    return max(1, count)


def _extract_trick_keywords(
    text: str, *, allow_self: bool, card_name_lower: str
) -> tuple[tuple[str, ...], bool, bool, bool, bool, bool]:
    """Return (keywords, affects_all, self_only, attached_only, only_attacking, only_blocking)."""
    found: list[str] = []
    affects_all = False
    has_targeted = False
    has_self = False
    has_attached = False
    only_attacking = False
    only_blocking = False
    names = ["this creature", "this permanent", "~", "cardname"]
    if card_name_lower:
        names.append(card_name_lower)
        short = card_name_lower.split(",", 1)[0].strip()
        if short and short != card_name_lower:
            names.append(short)
    self_pattern = "|".join(re.escape(n) for n in sorted(set(names), key=len, reverse=True))
    for sentence in re.split(r"[.\n]+", text):
        s = sentence.strip()
        if not s or "opponent controls" in s or "you don't control" in s:
            continue
        if not re.search(r"\b(?:gains?|has|have)\b", s):
            continue
        matched_kws = [kw for kw in _OWN_TRICK_KEYWORDS if re.search(rf"\b{re.escape(kw)}\b", s)]
        if not matched_kws:
            continue
        if m_team := re.search(r"\b(?P<scope>attacking |blocking )?creatures you control\b", s):
            affects_all = True
            scope = (m_team.group("scope") or "").strip()
            if scope == "attacking":
                only_attacking = True
            elif scope == "blocking":
                only_blocking = True
            for kw in matched_kws:
                if kw not in found:
                    found.append(kw)
        elif re.search(r"\b(?:enchanted|equipped) creature\b", s):
            has_attached = True
            for kw in matched_kws:
                if kw not in found:
                    found.append(kw)
        elif m_tgt := re.search(
            r"\b(?:target (?:other )?(?P<scope>attacking |blocking |tapped |untapped )?"
            r"(?:creature|permanent)(?: you control)?|"
            r"it gains?|that creature gains?)\b",
            s,
        ):
            has_targeted = True
            scope = (m_tgt.group("scope") or "").strip()
            if scope == "attacking":
                only_attacking = True
            elif scope == "blocking":
                only_blocking = True
            for kw in matched_kws:
                if kw not in found:
                    found.append(kw)
        elif allow_self and re.search(rf"\b(?:{self_pattern})\b", s):
            has_self = True
            for kw in matched_kws:
                if kw not in found:
                    found.append(kw)
    self_only = has_self and not has_targeted and not affects_all and not has_attached
    attached_only = has_attached and not has_targeted and not affects_all
    return tuple(found), affects_all, self_only, attached_only, only_attacking, only_blocking


def _parse_trick_effect(
    text: str, *, card_name: str, allow_self: bool
) -> tuple[int, int, tuple[str, ...], bool, bool, bool, bool, bool] | None:
    """Parse (power, toughness, keywords, affects_all, self_only, attached_only, only_attacking, only_blocking)."""
    clean = _without_reminders(text.lower()).replace("’", "'").replace("−", "-").replace("–", "-")
    if "activate only as a sorcery" in clean:
        return None
    card_name_lower = card_name.lower().strip()
    power_bonus = 0
    toughness_bonus = 0
    affects_all = False
    targeted = False
    self_matched = False
    attached_matched = False
    only_attacking = False
    only_blocking = False

    if team_match := _OWN_TRICK_TEAM_PT_RE.search(clean):
        power_bonus += int(team_match.group(2))
        toughness_bonus += int(team_match.group(3))
        affects_all = True
        scope = (team_match.group("scope") or "").strip()
        if scope == "attacking":
            only_attacking = True
        elif scope == "blocking":
            only_blocking = True
    if tgt_match := _OWN_TRICK_TARGET_PT_RE.search(clean):
        if "opponent controls" not in clean[max(0, tgt_match.start() - 25) : tgt_match.end() + 20]:
            power_bonus += int(tgt_match.group(2))
            toughness_bonus += int(tgt_match.group(3))
            targeted = True
            scope = (tgt_match.group("scope") or "").strip()
            if scope == "attacking":
                only_attacking = True
            elif scope == "blocking":
                only_blocking = True
    if not targeted and not affects_all:
        if att_match := _OWN_TRICK_ATTACHED_PT_RE.search(clean):
            power_bonus += int(att_match.group(1))
            toughness_bonus += int(att_match.group(2))
            attached_matched = True
    if allow_self and not targeted and not affects_all and not attached_matched:
        names = ["this creature", "this permanent", "~", "cardname"]
        if card_name_lower:
            names.append(card_name_lower)
            short = card_name_lower.split(",", 1)[0].strip()
            if short and short != card_name_lower:
                names.append(short)
        self_re = re.compile(
            rf"\b(?:{'|'.join(re.escape(n) for n in sorted(set(names), key=len, reverse=True))})"
            r"\s+gets \+(\d+)/([+-]\d+)(?!\s+for each)"
        )
        if self_match := self_re.search(clean):
            power_bonus += int(self_match.group(1))
            toughness_bonus += int(self_match.group(2))
            self_matched = True
    if ctr_match := _OWN_TRICK_COUNTER_RE.search(clean):
        raw_n = ctr_match.group(1)
        n = _OWN_TRICK_WORD_NUMS.get(raw_n, int(raw_n) if raw_n.isdigit() else 1)
        who = ctr_match.group("who")
        if "opponent controls" not in clean[ctr_match.start() : ctr_match.end() + 25]:
            power_bonus += n
            toughness_bonus += n
            if "each creature you control" in who:
                affects_all = True
            elif who.startswith("target"):
                targeted = True
                if "attacking " in who:
                    only_attacking = True
                elif "blocking " in who:
                    only_blocking = True
            elif allow_self:
                self_matched = True

    kws, kw_all, kw_self_only, kw_attached, kw_atk, kw_blk = _extract_trick_keywords(
        clean, allow_self=allow_self, card_name_lower=card_name_lower
    )
    affects_all = affects_all or kw_all
    only_attacking = only_attacking or kw_atk
    only_blocking = only_blocking or kw_blk
    attached_only = (attached_matched or kw_attached) and not targeted and not affects_all
    self_only = (self_matched or kw_self_only) and not targeted and not affects_all and not attached_only
    if power_bonus <= 0 and toughness_bonus <= 0 and not kws:
        return None
    return (
        power_bonus,
        toughness_bonus,
        kws,
        affects_all,
        self_only,
        attached_only,
        only_attacking,
        only_blocking,
    )


def _opponent_forbids_our_spells(state: dict, local_seat: Any) -> bool:
    """True when an active opponent permanent unconditionally forbids us casting spells."""
    active = (state.get("turn") or {}).get("active_player")
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict) or card.get("is_phased_out"):
            continue
        controller = source_controller(card)
        if controller is None or controller == local_seat or controller != active:
            continue
        text = re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")).lower().replace("’", "'")
        if _OWN_TRICK_SILENCE_RE.search(text):
            return True
    return False


def own_combat_tricks(
    state: dict | None,
    *,
    attacking_ids: Iterable[int] | None = None,
    local_seat: int | None = None,
) -> tuple[OwnCombatTrick, ...]:
    """Affordable instant-speed combat tricks in our hand and pump/protection abilities on board.

    Returns an empty tuple when ``state`` is missing or has no open mana/tricks.
    Excludes non-vigilant attackers in ``attacking_ids`` from mana sources and ``{T}`` abilities.
    """
    if not isinstance(state, dict):
        return ()
    players = [p for p in state.get("players") or [] if isinstance(p, dict)]
    local = local_seat
    if local is None:
        local = state.get("local_seat_id") or next(
            (p.get("seat_id") for p in players if p.get("is_local")), None
        )
    if local is None:
        return ()
    battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
    tapped_by_attack = set(attacking_ids or ())
    vigilant_ids = {
        int(c.get("instance_id") or 0)
        for c in battlefield
        if source_controller(c) == local and _has(c, "vigilance")
    }
    unavailable_tap_ids = tapped_by_attack - vigilant_ids

    try:
        from arenamcp.opponent_tricks import _mana_sources

        all_sources = [
            s
            for s in _mana_sources(state, local)
            if getattr(s, "instance_id", None) not in unavailable_tap_ids
        ]
    except Exception as error:
        logger.debug("own_combat_tricks: mana sources unavailable (%s)", error)
        return ()
    spell_sources = [s for s in all_sources if not getattr(s, "restricted", False)]

    tricks: list[OwnCombatTrick] = []
    seen_keys: set[tuple] = set()

    # 1) Hand instant-speed combat tricks (Instants and Flash Auras)
    if not _opponent_forbids_our_spells(state, local):
        zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
        hand = state.get("hand") if isinstance(state.get("hand"), list) else zones.get("my_hand") or []
        for card in hand:
            if not isinstance(card, dict):
                continue
            types = f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or ())}".lower()
            if "land" in types:
                continue
            is_instant = "instant" in types
            is_flash_aura = "aura" in types and (
                _has(card, "flash") or bool(_OWN_TRICK_FLASH_WORD_RE.search(_text(card)))
            )
            if not (is_instant or is_flash_aura):
                continue
            raw_cost = str(card.get("mana_cost") or "").split("//")[0].strip()
            if not raw_cost:
                continue
            if not _mana_cost_affordable(raw_cost, spell_sources):
                continue
            name = str(card.get("name") or "Combat Trick")
            oracle = str(card.get("oracle_text") or "")
            parsed = _parse_trick_effect(oracle, card_name=name, allow_self=False)
            if parsed is None:
                continue
            p_bonus, t_bonus, kws, affects_all, _, _, only_atk, only_blk = parsed
            trick = OwnCombatTrick(
                name=name,
                source_kind="hand",
                power_bonus=p_bonus,
                toughness_bonus=t_bonus,
                keywords=kws,
                affects_all=affects_all,
                self_only=False,
                source_instance_id=card.get("instance_id"),
                only_attacking=only_atk,
                only_blocking=only_blk,
                mana_cost=_normalize_mana_cost(raw_cost),
            )
            dedup_key = (
                trick.name,
                trick.source_kind,
                trick.power_bonus,
                trick.toughness_bonus,
                trick.keywords,
                trick.only_attacking,
                trick.only_blocking,
            )
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                tricks.append(trick)

    # 2) On-board instant-speed pump / protection activated abilities
    turn_info = state.get("turn") if isinstance(state.get("turn"), dict) else {}
    current_turn = turn_info.get("turn_number")
    for card in battlefield:
        if source_controller(card) != local or card.get("is_phased_out"):
            continue
        oracle = str(card.get("oracle_text") or "")
        if not oracle or ":" not in oracle:
            continue
        iid = card.get("instance_id")
        name = str(card.get("name") or "Activated Pump")
        tapped = bool(card.get("is_tapped"))
        card_types = (
            f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or ())}".lower()
        )
        entered_turn = card.get("turn_entered_battlefield")
        summoning_sick = (
            "creature" in card_types
            and not _has(card, "haste")
            and (
                bool(card.get("summoning_sickness"))
                or bool(card.get("has_summoning_sickness"))
                or (current_turn is not None and entered_turn is not None and entered_turn == current_turn)
            )
        )
        clean_oracle = _without_reminders(oracle.lower()).replace("’", "'")
        for line in clean_oracle.splitlines():
            match = _OWN_TRICK_ABILITY_RE.match(line.strip())
            if not match:
                continue
            cost, effect = match.group("cost").strip(" ,"), match.group("effect").strip()
            if _OWN_TRICK_LOYALTY_RE.match(cost) or _OWN_TRICK_HAND_GY_RE.search(cost):
                continue
            if _OWN_TRICK_SELF_SAC_RE.search(cost) or effect.startswith("add "):
                continue
            uses_tap = bool(_OWN_TRICK_TAP_RE.search(cost))
            if uses_tap and (tapped or summoning_sick or iid in unavailable_tap_ids):
                continue
            # Skip non-mana additional costs we can't verify (discard, exile, sacrifice)
            cost_no_mana = _OWN_TRICK_MANA_PIP_RE.sub("", cost).strip(" ,")
            if cost_no_mana and not re.fullmatch(r"(?:pay \d+ life)?", cost_no_mana):
                continue
            ability_sources = (
                [s for s in all_sources if getattr(s, "instance_id", None) != iid]
                if uses_tap and iid is not None
                else all_sources
            )
            if not _mana_cost_affordable(cost, ability_sources):
                continue
            parsed = _parse_trick_effect(effect, card_name=name, allow_self=True)
            if parsed is None:
                continue
            p_bonus, t_bonus, kws, affects_all, self_only, attached_only, only_atk, only_blk = parsed
            bound_target_id: int | None = None
            if attached_only:
                raw_attached = card.get("attached_to_id")
                if raw_attached is None:
                    continue
                try:
                    bound_target_id = int(raw_attached)
                except (TypeError, ValueError):
                    continue
            repeatable = (
                not uses_tap
                and "only once each turn" not in effect
                and (p_bonus > 0 or t_bonus > 0)
                and bool(_OWN_TRICK_MANA_PIP_RE.search(cost))
            )
            max_act = _repeatable_activations(cost, ability_sources) if repeatable else 1
            trick = OwnCombatTrick(
                name=name,
                source_kind="board",
                power_bonus=p_bonus,
                toughness_bonus=t_bonus,
                keywords=kws,
                affects_all=affects_all,
                self_only=self_only,
                source_instance_id=iid,
                bound_target_id=bound_target_id,
                only_attacking=only_atk,
                only_blocking=only_blk,
                mana_cost=_normalize_mana_cost(cost),
                uses_tap=uses_tap,
                max_activations=max_act,
            )
            dedup_key = (
                trick.name,
                trick.source_kind,
                trick.source_instance_id,
                trick.bound_target_id,
                trick.power_bonus,
                trick.toughness_bonus,
                trick.keywords,
                trick.only_attacking,
                trick.only_blocking,
                trick.max_activations,
            )
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                tricks.append(trick)

    return tuple(tricks)


def apply_own_trick(creature: dict, trick: OwnCombatTrick) -> dict:
    """Return a copy of ``creature`` with ``trick`` applied."""
    power, toughness = _pt(creature)
    existing = list(creature.get("keywords") or ())
    existing_norm = {_normalize_keyword_token(k) for k in existing}
    added = [kw for kw in trick.keywords if kw not in existing_norm]
    updated = {
        **creature,
        "power": max(0, power + trick.total_power_bonus),
        "toughness": toughness + trick.total_toughness_bonus,
    }
    if added:
        updated["keywords"] = [*existing, *added]
    return updated


def _trick_applies_to_creature(
    trick: OwnCombatTrick,
    creature: dict,
    *,
    attacking_ids: set[int] | None = None,
    role: str = "",
) -> bool:
    if role == "attacking" and trick.only_blocking:
        return False
    if role == "blocking" and trick.only_attacking:
        return False
    if trick.uses_tap and attacking_ids and trick.source_instance_id in attacking_ids:
        return False
    if trick.bound_target_id is not None:
        return creature.get("instance_id") == trick.bound_target_id
    if trick.self_only:
        return (
            trick.source_instance_id is not None and creature.get("instance_id") == trick.source_instance_id
        )
    return True


def _can_block_this_attacker(attacker: dict, blocker: dict, allowed_ids: set[int] | None) -> bool:
    if allowed_ids is not None and int(attacker.get("instance_id") or 0) not in allowed_ids:
        return False
    return _can_block(attacker, blocker)


# Block searches with more assignments than this enumerate one per permutation of
# interchangeable blockers when that is fewer (ledger #192).
BIG_BLOCK_SEARCH = 4096
# A block search stops here with its best plan so far (ledger #192, 2026-10-19 15:52:14: 19 s
# in safe_default_blocks on a 51-creature board).
BLOCK_DEADLINE_S = 1.0


def optimal_blocks(
    attackers: list[dict],
    blockers: list[dict],
    your_life: int = 20,
    *,
    defender: LossState = LossState(),
    defending_player: bool = True,
    blocker_allowed_attackers: dict[int, set[int]] | None = None,
    max_options: int = 50_000,
    recovery_credit: Callable[[frozenset[int]], float] | None = None,
    trick_exposure: TrickExposure | None = None,
    own_tricks: Iterable[OwnCombatTrick] | None = None,
    deadline_s: float | None = None,
    caller: str = "",
) -> BlockPlan | None:
    """Best block assignment (memoized; see `_search_blocks`)."""
    tricks = tuple(own_tricks) if own_tricks else ()

    def _compute() -> BlockPlan | None:
        base = _search_blocks(
            attackers,
            blockers,
            your_life,
            defender=defender,
            defending_player=defending_player,
            blocker_allowed_attackers=blocker_allowed_attackers,
            max_options=max_options,
            recovery_credit=recovery_credit,
            trick_exposure=trick_exposure,
            deadline_s=deadline_s,
            caller=caller,
        )
        if base is None or not tricks or not blockers:
            return base
        return _improve_blocks_with_tricks(
            base,
            attackers,
            blockers,
            your_life,
            tricks,
            defender=defender,
            defending_player=defending_player,
            blocker_allowed_attackers=blocker_allowed_attackers,
            max_options=max_options,
            recovery_credit=recovery_credit,
            trick_exposure=trick_exposure,
            deadline_s=deadline_s,
            caller=caller,
        )

    if recovery_credit is not None:
        # Recovery reads the whole live board, tax and surviving mana. Never
        # reuse the body-only cache for a stateful forecast.
        return _compute()
    allowed = (
        None
        if blocker_allowed_attackers is None
        else tuple(sorted((k, tuple(sorted(v))) for k, v in blocker_allowed_attackers.items()))
    )
    key = (
        "blocks",
        _cards_key(attackers),
        _cards_key(blockers),
        your_life,
        defender,
        defending_player,
        allowed,
        max_options,
        trick_exposure,
        tricks or None,
        # A search cut by a short deadline must not answer a caller that allows a longer one.
        deadline_s,
    )
    return _memoized(key, _compute)


def _improve_blocks_with_tricks(
    base: BlockPlan,
    attackers: list[dict],
    blockers: list[dict],
    your_life: int,
    tricks: tuple[OwnCombatTrick, ...],
    *,
    defender: LossState,
    defending_player: bool,
    blocker_allowed_attackers: dict[int, set[int]] | None,
    max_options: int,
    recovery_credit: Callable[[frozenset[int]], float] | None,
    trick_exposure: TrickExposure | None,
    deadline_s: float | None,
    caller: str,
) -> BlockPlan:
    """Try backing our blockers with an affordable own combat trick; keep only clear upgrades."""
    best = base
    best_eff_score = base.score
    for trick in tricks[:3]:
        if trick.only_attacking:
            continue
        candidate_boards: list[list[dict]] = []
        if trick.affects_all:
            candidate_boards.append([apply_own_trick(b, trick) for b in blockers])
        elif trick.self_only or trick.bound_target_id is not None:
            for idx, blk in enumerate(blockers):
                if _trick_applies_to_creature(trick, blk, role="blocking"):
                    updated = list(blockers)
                    updated[idx] = apply_own_trick(blk, trick)
                    candidate_boards.append(updated)
                    break
        else:
            # Try pumping up to 4 most impactful blockers (highest power+toughness first).
            ranked = sorted(range(len(blockers)), key=lambda i: sum(_pt(blockers[i])), reverse=True)[:4]
            for idx in ranked:
                if _trick_applies_to_creature(trick, blockers[idx], role="blocking"):
                    updated = list(blockers)
                    updated[idx] = apply_own_trick(blockers[idx], trick)
                    candidate_boards.append(updated)
        for cand_blockers in candidate_boards:
            cand = _search_blocks(
                attackers,
                cand_blockers,
                your_life,
                defender=defender,
                defending_player=defending_player,
                blocker_allowed_attackers=blocker_allowed_attackers,
                max_options=max_options,
                recovery_credit=recovery_credit,
                trick_exposure=trick_exposure,
                deadline_s=deadline_s,
                caller=caller,
            )
            if cand is None or not cand.assignments:
                continue
            saves_life = base.score <= -1_000.0 and cand.score > -1_000.0
            card_cost = (
                0.0
                if saves_life
                else (_OWN_TRICK_HAND_CARD_COST if trick.source_kind == "hand" else _OWN_TRICK_BOARD_TIEBREAK)
            )
            eff_score = cand.score - card_cost
            if eff_score > best_eff_score + 0.25:
                cand.score = eff_score
                cand.own_trick_used = trick.name
                cand.explanation = f"{cand.explanation} [with {trick.name}]"
                best = cand
                best_eff_score = eff_score
    return best


_ASSIGNMENT_CACHE: OrderedDict[tuple, tuple] = OrderedDict()
_ASSIGNMENT_LOCK = threading.Lock()
_ASSIGNMENT_ROW_LIMIT = 32768
_ASSIGNMENT_COMPILE_LIMIT = 2048
_assignment_row_count = 0


def _assignment_rows(options: tuple[tuple[int | None, ...], ...]) -> tuple:
    """Bounded, card-independent geometry in the original product/touch order."""
    global _assignment_row_count
    with _ASSIGNMENT_LOCK:
        found = _ASSIGNMENT_CACHE.get(options)
        if found is not None:
            _ASSIGNMENT_CACHE.move_to_end(options)
            return found
    rows = []
    for choice in product(*options):
        groups = {}
        for b_idx, a_idx in enumerate(choice):
            if a_idx is not None:
                groups.setdefault(a_idx, []).append(b_idx)
        rows.append(
            (
                choice,
                tuple(
                    (a_idx, tuple(indices), (a_idx << len(options)) | sum(1 << b for b in indices))
                    for a_idx, indices in groups.items()
                ),
            )
        )
    result = tuple(rows)
    with _ASSIGNMENT_LOCK:
        found = _ASSIGNMENT_CACHE.get(options)
        if found is not None:
            return found
        _ASSIGNMENT_CACHE[options] = result
        _assignment_row_count += len(result)
        while _assignment_row_count > _ASSIGNMENT_ROW_LIMIT or len(_ASSIGNMENT_CACHE) > 128:
            _, evicted = _ASSIGNMENT_CACHE.popitem(last=False)
            _assignment_row_count -= len(evicted)
    return result


@dataclass(frozen=True)
class _BlockAssignments:
    """Internal result for callers that independently resolve the selected fights."""

    assignments: dict[int, int]
    evaluated: int


def _search_blocks(
    attackers: list[dict],
    blockers: list[dict],
    your_life: int = 20,
    *,
    defender: LossState = LossState(),
    defending_player: bool = True,
    blocker_allowed_attackers: dict[int, set[int]] | None = None,
    max_options: int = 50_000,
    recovery_credit: Callable[[frozenset[int]], float] | None = None,
    trick_exposure: TrickExposure | None = None,
    symmetric: bool = False,
    deadline_s: float | None = None,
    caller: str = "",
    _fight_keys: dict[int, tuple | None] | None = None,
    _only_assignments: bool = False,
) -> BlockPlan | _BlockAssignments | None:
    """Enumerate legal block assignments and pick the best.

    ``symmetric``: past ``max_options`` assignments, enumerate one assignment
    per permutation of interchangeable blockers (``_canonical_choices``)
    before falling back to the greedy plan (the attack search on big boards,
    ledger #162). Off by default: the other callers keep their greedy facts.
    Under the cap, past ``BIG_BLOCK_SEARCH`` assignments, every caller gets
    that enumeration when it is smaller (the same plans, scored once each).

    ``deadline_s`` (default ``BLOCK_DEADLINE_S``): past it the search stops
    with its best plan so far, or the greedy plan when that scores better, and
    logs it once (``caller`` names the asker; ledger #192).

    `_fight_keys` is an internal caller-owned cache valid only while all body
    dictionaries remain unchanged. The board assessment shares it across this
    search and its immediate winner resolution, never across combat calls.

    `blocker_allowed_attackers` maps a blocker's instance_id to the set
    of attacker instance_ids it is allowed to block (from the GRE
    `DeclareBlockersReq.blockers[].attackerInstanceIds` list). When None,
    any attacker the blocker can legally block by keyword is allowed.

    `trick_exposure` (the attacking player's open mana and hand) charges each
    block that counts on exact damage or two or more blockers its expected
    blowout (``_blowout_loss`` times ``trick_probability``); None charges
    nothing (the opponent's view, forecasts, unknown hands).

    Returns None if there are no attackers.
    """
    if not attackers:
        return None
    if deadline_s is None:
        deadline_s = BLOCK_DEADLINE_S

    # Cap search space — 4 attackers x 6 blockers = 5^6 = 15625 which is
    # cheap; but 8 attackers × 8 blockers = 9^8 ≈ 43M which is not. Fall
    # back to a greedy heuristic when combinatorial search would be slow.
    n_attackers = len(attackers)
    n_blockers = len(blockers)
    n_options = (n_attackers + 1) ** n_blockers

    # Pre-compute per-blocker option list: indices into `attackers` plus
    # "None" for no-block.
    blocker_options: list[list[int | None]] = []
    for blk in blockers:
        blk_iid = int(blk.get("instance_id") or 0)
        allowed = None
        if blocker_allowed_attackers is not None:
            allowed = blocker_allowed_attackers.get(blk_iid)
        opts: list[int | None] = [None]  # do not block
        for i, atk in enumerate(attackers):
            if _can_block_this_attacker(atk, blk, allowed):
                opts.append(i)
        blocker_options.append(opts)

    choices: Iterable[tuple] = ()
    compiled_rows = n_options <= min(max_options, BIG_BLOCK_SEARCH, _ASSIGNMENT_COMPILE_LIMIT)
    geometry_seconds = 0.0
    if n_options <= max_options:
        if compiled_rows:
            geometry_started = time.monotonic()
            choices = _assignment_rows(tuple(tuple(opts) for opts in blocker_options))
            geometry_seconds = time.monotonic() - geometry_started
        else:
            choices = product(*blocker_options)
        if n_options > BIG_BLOCK_SEARCH:
            # A big board under the cap (ledger #192, 2026-10-19 15:52:14: Myrel alone into 17
            # blockers, 2^17 fights of up to 17 blockers each, 19 s on the coaching thread): one
            # assignment per permutation of interchangeable blockers scores the same plans.
            groups = _symmetric_groups(blockers, blocker_options)
            if any(len(g) > 1 for g in groups) and _canonical_count(groups, blocker_options) < n_options:
                choices = _canonical_choices(groups, blocker_options)
    else:
        # Big boards (Brawl token swarms, ledger #162): interchangeable blockers (thirteen 2/2
        # Squirrels) make most assignments permutations of each other. Enumerate one per
        # permutation class (``_canonical_choices``); only past the cap is the block greedy.
        groups = _symmetric_groups(blockers, blocker_options) if symmetric else []
        interchangeable = any(len(group) > 1 for group in groups)
        if not interchangeable or _canonical_count(groups, blocker_options) > max_options:
            return _greedy_block_plan(
                attackers,
                blockers,
                your_life,
                defender=defender,
                defending_player=defending_player,
                blocker_allowed_attackers=blocker_allowed_attackers,
                trick_exposure=trick_exposure,
            )
        choices = _canonical_choices(groups, blocker_options)

    # A lone attacker into two or more creatures that can block it.
    lone = n_attackers == 1 and sum(1 for opts in blocker_options if len(opts) > 1) >= 2
    trick_p = trick_probability(trick_exposure, lone_attacker=lone)

    menace = [_has(a, "menace") for a in attackers]
    # An attacker's fight depends only on which blockers it gets, and the
    # same (attacker, blockers) pairs recur across thousands of choices.
    # Keyed by ``attacker << n_blockers | blocker bitmask``: an int costs less to
    # build and hash than the tuple of indices it replaces.
    fights: dict[int, tuple[int, int, int, frozenset[int], int, int, int]] = {}

    def fight_of(a_idx: int, assigned: list[dict]) -> tuple:
        outcome = _resolve_attacker(
            attackers[a_idx], assigned, defending_player=defending_player, keys=keys, flags=flags
        )
        return (
            outcome.damage_through,
            _material_of(attackers[a_idx], mats) if outcome.attacker_died else 0,
            sum(_material_of(dead, mats) for dead in outcome.blockers_died),
            frozenset(dead.get("instance_id", 0) for dead in outcome.blockers_died),
            _blowout_loss(attackers[a_idx], assigned, outcome) if trick_p > 0 else 0,
            *_death_life(attackers[a_idx], outcome, swings),
            outcome.poison_given,
            outcome.cards_milled,
            outcome.player_loses,
            outcome.blocker_life_gained if defending_player else 0,
            outcome.first_strike_damage,
            outcome.first_strike_blocker_gain if defending_player else 0,
        )

    # Content keys for the bodies this search resolves, built once per body:
    # the same attacker/blocker recurs in hundreds of fights (``_fight_key_cached``).
    keys: dict[int, tuple | None] = {} if _fight_keys is None else _fight_keys
    # Material and death-trigger swings of those same bodies, likewise once each.
    mats: dict[int, int] = {}
    swings: dict[int, tuple[int, int]] = {}
    flags: dict[int, tuple[bool, bool]] = {}

    # Every assignment starts from "nobody blocks": one fight per attacker that no
    # choice has to look up again. Only damage through, first-strike damage, poison,
    # mill and "loses the game" can be non-zero there; every other field is a
    # blocked-fight result and is added as it comes.
    unblocked = [fight_of(a_idx, []) for a_idx in range(n_attackers)]
    base_damage = base_first_damage = base_poison = base_mill = base_loses = 0
    for fight in unblocked:
        base_damage += fight[0]
        base_first_damage += fight[11]
        base_poison += fight[7]
        base_mill += fight[8]
        base_loses += fight[9]

    best_score: float | None = None
    best_choice: tuple = ()
    raw_best: float | None = None  # the same search with no trick priced
    raw_choice: tuple = ()
    evaluated = 0
    # Geometry construction replaces work formerly done inside the timed loop.
    # Charge it to the same deadline, including cold-cache compilation.
    started = time.monotonic() - geometry_seconds
    seen = 0
    cut = False
    # Per-choice scratch: which blockers each attacker got this assignment.
    buckets: list[list[int]] = [[] for _ in range(n_attackers)]
    masks = [0] * n_attackers
    touched = [0] * n_attackers
    any_menace = any(menace)
    offsets = [a_idx << n_blockers for a_idx in range(n_attackers)]
    bits = [1 << b_idx for b_idx in range(n_blockers)]
    fights_get = fights.get
    poison_limit = 10 - defender.poison
    library = defender.library
    clock = time.monotonic
    life_scores: dict[int, float] = {}
    life_score_for = life_scores.get
    for selection in choices:
        choice = selection[0] if compiled_rows else selection
        # Wall-clock backstop (ledger #192): the canonical enumeration keeps big boards fast;
        # distinct bodies by the dozen still could not be searched to the end in time.
        seen += 1
        if seen % 256 == 0 and best_score is not None and clock() - started > deadline_s:
            cut = True
            break
        if compiled_rows:
            groups = selection[1]
            n_touched = len(groups)
        else:
            # choice[b] is either None or an attacker index
            n_touched = 0
            for b_idx, atk_idx in enumerate(choice):
                if atk_idx is None:
                    continue
                blks = buckets[atk_idx]
                if not blks:
                    touched[n_touched] = atk_idx
                    n_touched += 1
                blks.append(b_idx)
                masks[atk_idx] |= bits[b_idx]
        # Menace check — attackers with menace need >=2 blockers or none.
        if any_menace:
            illegal = False
            for i in range(n_touched):
                a_idx = groups[i][0] if compiled_rows else touched[i]
                indices = groups[i][1] if compiled_rows else buckets[a_idx]
                if menace[a_idx] and len(indices) == 1:
                    illegal = True
                    break
            if illegal:
                if not compiled_rows:
                    for i in range(n_touched):
                        a_idx = touched[i]
                        buckets[a_idx].clear()
                        masks[a_idx] = 0
                continue

        evaluated += 1
        total_damage = base_damage
        first_damage = base_first_damage
        poison = base_poison
        mill = base_mill
        loses = base_loses
        atk_killed_material = 0
        blocker_lost_material = 0
        blowout = 0
        death_blocking = death_attacking = blocker_gain = first_gain = 0
        lost_ids: set[int] | None = set() if recovery_credit is not None else None
        assignments = (
            groups
            if compiled_rows
            else (
                (touched[i], buckets[touched[i]], offsets[touched[i]] | masks[touched[i]])
                for i in range(n_touched)
            )
        )
        for a_idx, blks, key in assignments:
            fight = fights_get(key)
            if fight is None:
                resolved = fight_of(a_idx, [blockers[b] for b in blks])
                plain = unblocked[a_idx]
                fight = (
                    resolved[0] - plain[0],
                    resolved[1],
                    resolved[2],
                    resolved[3],
                    resolved[4],
                    resolved[5],
                    resolved[6],
                    resolved[7] - plain[7],
                    resolved[8] - plain[8],
                    resolved[9] - plain[9],
                    resolved[10],
                    resolved[11] - plain[11],
                    resolved[12],
                )
                fights[key] = fight
            if not compiled_rows:
                blks.clear()
                masks[a_idx] = 0
            total_damage += fight[0]
            first_damage += fight[11]
            poison += fight[7]
            mill += fight[8]
            loses += fight[9]
            atk_killed_material += fight[1]
            blocker_lost_material += fight[2]
            blowout += fight[4]
            death_blocking += fight[5]
            death_attacking += fight[6]
            blocker_gain += fight[10]
            first_gain += fight[12]
            if lost_ids is not None:
                lost_ids.update(fight[3])

        player_loses = loses > 0
        draw_loses = (library is not None and mill >= library) if poison or mill else library == 0
        if first_damage - first_gain >= your_life:
            blocker_gain = first_gain  # a later damage step cannot rescue a dead player
        player_loses |= defending_player and poison >= poison_limit
        # Inline _block_score's unchanged arithmetic in the assignment hot loop.
        # Winner reconstruction still uses the shared scorer as a cross-check.
        if player_loses or (defending_player and draw_loses):
            score = -1_000_000.0
        else:
            lost = total_damage - death_blocking - blocker_gain
            life_score = life_score_for(lost)
            if life_score is None:
                life_after = your_life - lost
                life_score = (
                    -1000.0 if life_after <= 0 else -lost * (20.0 / (life_after if life_after >= 1 else 1))
                )
                life_scores[lost] = life_score
            score = (
                life_score
                + (atk_killed_material - blocker_lost_material)
                - DEATH_LIFE_WEIGHT * death_attacking
            )
        if (
            recovery_credit is not None
            and not draw_loses
            and not player_loses
            and total_damage - death_blocking - blocker_gain < your_life
        ):
            score += recovery_credit(frozenset(lost_ids))
        if trick_p:
            if raw_best is None or score > raw_best:
                raw_best = score
                raw_choice = choice
            score -= trick_p * blowout
            if best_score is None or score > best_score:
                best_score = score
                best_choice = choice
        elif best_score is None or score > best_score:
            # Without priced tricks the raw and adjusted rankings are identical.
            best_score = score
            best_choice = raw_choice = choice

    # Board assessment resolves these fights itself. Avoid constructing a full
    # explanation/score/outcome object that this internal caller never reads.
    # A deadline cut still needs the original greedy comparison; callbacks keep
    # their original rebuild call sequence regardless of the requested mode.
    if _only_assignments and not cut and recovery_credit is None:
        return _BlockAssignments(
            assignments={
                int(blockers[b].get("instance_id") or 0): int(attackers[a].get("instance_id") or 0)
                for b, a in enumerate(best_choice)
                if a is not None
            },
            evaluated=evaluated,
        )
    # Rebuild the winner in full (plan, kills, explanation) once.
    plan = _rebuild_block_plan(
        attackers,
        blockers,
        best_choice,
        your_life,
        defender=defender,
        defending_player=defending_player,
        recovery_credit=recovery_credit,
        trick_p=trick_p,
        keys=keys,
        mats=mats,
        swings=swings,
        flags=flags,
    )
    plan.evaluated = evaluated
    if cut:
        # Best so far, or the greedy plan when it scores better (the search may have seen only
        # assignments of a few blockers).
        greedy = _greedy_block_plan(
            attackers,
            blockers,
            your_life,
            defender=defender,
            defending_player=defending_player,
            blocker_allowed_attackers=blocker_allowed_attackers,
            trick_exposure=trick_exposure,
        )
        if greedy.score > plan.score:
            plan, best_choice, raw_choice = greedy, (), ()
            plan.evaluated = evaluated
        plan.exhaustive = False
        logger.warning(
            "block search%s hit its %gs deadline with %d attackers x %d blockers after %d assignments; "
            "best so far: %s",
            f" ({caller})" if caller else "",
            deadline_s,
            n_attackers,
            n_blockers,
            evaluated,
            plan.explanation,
        )
        return plan
    if plan.trick_cost > 0:
        plan.trick_risk = _trick_risk_note(attackers, blockers, best_choice, trick_exposure)
    if raw_choice != best_choice:
        rejected = _rebuild_block_plan(
            attackers,
            blockers,
            raw_choice,
            your_life,
            trick_p=trick_p,
            defender=defender,
            defending_player=defending_player,
            keys=keys,
            mats=mats,
            swings=swings,
            flags=flags,
        )
        if rejected.trick_cost > 0:
            plan.trick_rejected = (
                f"{rejected.explanation}: {_trick_risk_note(attackers, blockers, raw_choice, trick_exposure)}"
            )
    return plan


# Fields that only say which body it is and where it came from, never how it fights: the
# snapshot's Rabbit tokens differ in the ability that made them (parent_instance_id) and, since
# #185, in their creator's instance id.
_IDENTITY_FIELDS = frozenset(
    {"instance_id", "_card", "parent_instance_id", "token_creator_id", "token_creator_ability_grp_id",
     "token_source_grp_id", "visibility"}
)  # fmt: skip
# A blocker also blocks whenever it entered: summoning sickness never stops a block.
_BLOCKER_IDENTITY_FIELDS = _IDENTITY_FIELDS | {"turn_entered_battlefield", "summoning_sickness"}


def symmetry_key(card: dict, ignore: frozenset[str] = _IDENTITY_FIELDS) -> tuple:
    """A creature as the solver sees it, without its identity: interchangeable bodies (a
    swarm of identical Rabbit tokens) share it. Conservative: any other field that differs keeps
    two bodies apart."""

    def plain(node: dict) -> tuple:
        return tuple(sorted((key, repr(value)) for key, value in node.items() if key not in ignore))

    inner = card.get("_card")
    return plain(card), plain(inner) if isinstance(inner, dict) else ()


def _symmetric_groups(blockers: list[dict], options: list[list]) -> list[list[int]]:
    """Blocker indices in classes of interchangeable bodies with the same options, in order."""
    groups: dict[tuple, list[int]] = {}
    for index, blocker in enumerate(blockers):
        key = (symmetry_key(blocker, _BLOCKER_IDENTITY_FIELDS), tuple(options[index]))
        groups.setdefault(key, []).append(index)
    return list(groups.values())


def _canonical_count(groups: list[list[int]], options: list[list]) -> int:
    """Block assignments one per permutation class of interchangeable blockers."""
    from math import comb

    total = 1
    for group in groups:
        k = len(options[group[0]])
        total *= comb(len(group) + k - 1, len(group))
    return total


def _canonical_choices(groups: list[list[int]], options: list[list]) -> Iterable[tuple]:
    """Each block assignment up to permuting interchangeable blockers, once: within a class
    the chosen options never decrease (``combinations_with_replacement``)."""
    from itertools import combinations_with_replacement

    size = sum(len(group) for group in groups)
    per_group = [list(combinations_with_replacement(options[group[0]], len(group))) for group in groups]
    for picks in product(*per_group):
        choice: list = [None] * size
        for group, values in zip(groups, picks, strict=True):
            for index, value in zip(group, values, strict=True):
                choice[index] = value
        yield tuple(choice)


def block_search_size(
    attackers: list[dict], blockers: list[dict], max_options: int = 50_000, *, symmetric: bool = False
) -> int:
    """Assignments ``_search_blocks`` scores for these bodies (``symmetric``: canonical ones past
    the plain cap; greedy past the cap)."""
    n_options = (len(attackers) + 1) ** len(blockers)
    if n_options <= max_options:
        return n_options
    if not symmetric:
        return len(attackers) * len(blockers) + 1
    options = [
        [None] + [i for i, attacker in enumerate(attackers) if _can_block(attacker, blocker)]
        for blocker in blockers
    ]
    groups = _symmetric_groups(blockers, options)
    canonical = _canonical_count(groups, options)
    if any(len(group) > 1 for group in groups) and canonical <= max_options:
        return canonical
    return len(attackers) * len(blockers) + 1


def _rebuild_block_plan(
    attackers: list[dict],
    blockers: list[dict],
    choice: tuple,
    your_life: int,
    *,
    recovery_credit: Callable[[frozenset[int]], float] | None = None,
    trick_p: float = 0.0,
    defender: LossState = LossState(),
    defending_player: bool = True,
    keys: dict[int, tuple | None] | None = None,
    mats: dict[int, int] | None = None,
    swings: dict[int, tuple[int, int]] | None = None,
    flags: dict[int, tuple[bool, bool]] | None = None,
) -> BlockPlan:
    """One block assignment in full: plan, kills, losses, score (trick cost included) and explanation."""
    assigned_to_atk: dict[int, list[dict]] = {}
    for b_idx, atk_idx in enumerate(choice):
        if atk_idx is not None:
            assigned_to_atk.setdefault(atk_idx, []).append(blockers[b_idx])
    plan = BlockPlan(
        assignments={
            int(blockers[b_idx].get("instance_id") or 0): int(attackers[atk_idx].get("instance_id") or 0)
            for b_idx, atk_idx in enumerate(choice)
            if atk_idx is not None
        },
    )
    killed_attackers: list[dict] = []
    lost_blockers: list[dict] = []
    blowout = 0
    first_damage = first_gain = 0
    for a_idx, atk in enumerate(attackers):
        assigned = assigned_to_atk.get(a_idx, [])
        outcome = _resolve_attacker(atk, assigned, defending_player=defending_player, keys=keys, flags=flags)
        plan.player_loses |= outcome.player_loses
        plan.poison_given += outcome.poison_given
        plan.cards_milled += outcome.cards_milled
        plan.damage_through += outcome.damage_through
        plan.attacker_life_gained += outcome.life_gained
        if defending_player:
            plan.blocker_life_gained += outcome.blocker_life_gained
            first_gain += outcome.first_strike_blocker_gain
        first_damage += outcome.first_strike_damage
        blocking, attacking = _death_life(atk, outcome, swings)
        plan.death_drain -= blocking
        plan.attacker_death_life += attacking
        plan.attacker_life_gained += attacking
        if assigned:
            if outcome.attacker_died:
                plan.attackers_killed_material += _material_of(atk, mats)
                killed_attackers.append(atk)
            for dead in outcome.blockers_died:
                plan.blockers_lost_material += _material_of(dead, mats)
                lost_blockers.append(dead)
            if trick_p > 0:
                blowout += _blowout_loss(atk, assigned, outcome)
    if first_damage - first_gain >= your_life:
        plan.blocker_life_gained = first_gain
    remaining = defender.hit(plan.poison_given, plan.cards_milled)
    plan.player_loses |= defending_player and remaining.lost
    plan.draw_loss_pending = defending_player and remaining.draw_loses
    plan.score = _score_block_plan(plan, your_life)
    plan.blockers_lost_ids = frozenset(c.get("instance_id", 0) for c in lost_blockers)
    plan.attackers_killed_ids = frozenset(c.get("instance_id", 0) for c in killed_attackers)
    if (
        recovery_credit is not None
        and not plan.player_loses
        and not plan.draw_loss_pending
        and plan.net_life_lost < your_life
    ):
        plan.recovery_credit = recovery_credit(plan.blockers_lost_ids)
        plan.score += plan.recovery_credit
    plan.trick_cost = trick_p * blowout
    plan.score -= plan.trick_cost
    plan.explanation = _explain_block_plan(plan, attackers, blockers, choice, killed_attackers, lost_blockers)
    return plan


def _trick_risk_note(
    attackers: list[dict], blockers: list[dict], choice: tuple, exposure: TrickExposure | None
) -> str:
    """Why the blocks of ``choice`` are exposed to a trick, one clause per exposed attacker."""
    groups: dict[int, list[dict]] = {}
    for b_idx, atk_idx in enumerate(choice):
        if atk_idx is not None:
            groups.setdefault(atk_idx, []).append(blockers[b_idx])

    def killed(count: int, of: int) -> str:
        if of == 1:
            return "the blocker"
        return f"all {of} blockers" if count == of else f"{count} of the {of} blockers"

    notes = []
    for atk_idx, assigned in groups.items():
        attacker = attackers[atk_idx]
        outcome = _resolve_attacker(attacker, assigned)
        if _blowout_loss(attacker, assigned, outcome) <= 0:
            continue
        power, toughness = _pt(attacker)
        exact = not _resolve_attacker({**attacker, "toughness": toughness + 1}, assigned).attacker_died
        pumped = _resolve_attacker(
            {**attacker, "power": power + TRICK_PUMP, "toughness": toughness + TRICK_PUMP}, assigned
        )
        deathtouch = _resolve_attacker(_with_keyword(attacker, "deathtouch"), assigned)
        names = [str(card.get("name") or "a creature") for card in assigned]
        who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
        how = "exactly lethal damage" if exact else f"{len(assigned)} blockers"
        pump = f"a +{TRICK_PUMP}/+{TRICK_PUMP} pump"
        tricks = []
        if not pumped.attacker_died:
            kills = (
                f" and kills {killed(len(pumped.blockers_died), len(assigned))}"
                if pumped.blockers_died
                else ""
            )
            tricks.append(f"{pump} saves it{kills}")
        elif len(pumped.blockers_died) > len(outcome.blockers_died):
            tricks.append(f"{pump} kills {killed(len(pumped.blockers_died), len(assigned))}")
        if len(deathtouch.blockers_died) > len(outcome.blockers_died):
            tricks.append(f"a deathtouch trick kills {killed(len(deathtouch.blockers_died), len(assigned))}")
        notes.append(
            f"{who} on {attacker.get('name') or 'the attacker'} {power}/{toughness} needs {how}: "
            + (", ".join(tricks) if tricks else "a trick turns the fight")
        )
    if not notes:
        return ""
    held = f" (they have {exposure.describe()})" if exposure is not None else ""
    return "; ".join(notes) + held


def _block_score(
    damage_through: int,
    attackers_killed_material: int,
    blockers_lost_material: int,
    your_life: int,
    *,
    death_loss: int = 0,
    life_gained: int = 0,
    their_gain: int = 0,
    player_loses: bool = False,
) -> float:
    """Score a block assignment.

    Nonlethal damage still spends a resource. Value life on the same scale
    as body/material points at a healthy total, increasing its cost as the
    remaining life shrinks. A resource creature can justify a small hit,
    but "not lethal yet" must not make a ten-point hit nearly free.

    ``death_loss``: life the blocking side loses to death triggers of the
    plan's deaths, charged like damage (Vein Ripper's drain kills too);
    ``their_gain``: life the attacking side gains from them, at
    ``DEATH_LIFE_WEIGHT`` a point (ledger #184).
    """
    if player_loses:
        return -1_000_000.0
    # If this block plan kills you, it's worst possible.
    lost = damage_through + death_loss - life_gained
    life_after = your_life - lost
    if life_after <= 0:
        life_score = -1000.0
    else:
        # Normalize around 20 remaining life = one material point per life.
        # The old factor of 5 priced a 24 -> 14 hit at just 3.57, cheaper
        # than losing ANY mana creature regardless of the hit's magnitude.
        life_score = -lost * (20.0 / (life_after if life_after >= 1 else 1))

    material_score = attackers_killed_material - blockers_lost_material
    return life_score + material_score - DEATH_LIFE_WEIGHT * their_gain


def _score_block_plan(plan: BlockPlan, your_life: int) -> float:
    return _block_score(
        plan.damage_through,
        plan.attackers_killed_material,
        plan.blockers_lost_material,
        your_life,
        death_loss=plan.death_drain,
        life_gained=plan.blocker_life_gained,
        their_gain=plan.attacker_death_life,
        player_loses=plan.player_loses or plan.draw_loss_pending,
    )


def _explain_block_plan(
    plan: BlockPlan,
    attackers: list[dict],
    blockers: list[dict],
    choice: tuple,
    killed_attackers: list[dict],
    lost_blockers: list[dict],
) -> str:
    parts: list[str] = []
    for b_idx, atk_idx in enumerate(choice):
        if atk_idx is None:
            continue
        blk = blockers[b_idx]
        atk = attackers[atk_idx]
        parts.append(f"{blk.get('name', '?')} blocks {atk.get('name', '?')}")
    block_desc = ", ".join(parts) if parts else "no blocks"
    kills = [a.get("name", "?") for a in killed_attackers]
    losses = [b.get("name", "?") for b in lost_blockers]
    tail = []
    if plan.player_loses:
        tail.append("poison loses the game" if plan.poison_given else "combat-hit trigger loses the game")
    if plan.poison_given:
        tail.append(f"{plan.poison_given} poison")
    if plan.cards_milled:
        tail.append(f"mill {plan.cards_milled}")
    if plan.draw_loss_pending:
        tail.append("empty library: next draw loses")
    if plan.damage_through > 0:
        tail.append(f"{plan.damage_through} dmg through")
    if plan.blocker_life_gained:
        tail.append(f"lifelink gains you {plan.blocker_life_gained}")
    if kills:
        tail.append(f"kills {', '.join(kills)}")
    if losses:
        tail.append(f"loses {', '.join(losses)}")
    deaths = []
    if plan.death_drain > 0:
        deaths.append(f"drain you {plan.death_drain}")
    elif plan.death_drain < 0:
        deaths.append(f"gain you {-plan.death_drain}")
    if plan.attacker_death_life > 0:
        deaths.append(f"gain them {plan.attacker_death_life}")
    elif plan.attacker_death_life < 0:
        deaths.append(f"drain them {-plan.attacker_death_life}")
    if deaths:
        tail.append(f"death triggers {' and '.join(deaths)}")
    return f"{block_desc}" + (f" ({'; '.join(tail)})" if tail else "")


def _greedy_block_plan(
    attackers: list[dict],
    blockers: list[dict],
    your_life: int,
    *,
    blocker_allowed_attackers: dict[int, set[int]] | None,
    trick_exposure: TrickExposure | None = None,
    defender: LossState = LossState(),
    defending_player: bool = True,
) -> BlockPlan:
    """Fallback for large combat — one blocker per attacker, biggest attackers first.

    Each attacker gets the single blocker whose block scores best
    (``_block_score`` on that fight alone, at the life left after the
    attackers already handled): a free block beats a chump, a chump beats a
    hit that matters, and no block at all when every block loses more than
    the hit costs. The old rule took the cheapest body that could block and
    chump-blocked with it (2026-10-08: Rank Rat 1/1 died to Hallway Heckler
    2/3 while Prudent Fateseer 1/4 stood idle, and the line search read the
    0 damage as "their attacks are stopped"). Multi-blocks are not tried; an
    exactly lethal trade into open mana is charged its trick risk (#74).
    """
    trick_p = trick_probability(trick_exposure)
    # Material, death-trigger swings and full material of the bodies this plan
    # scores, computed once each instead of once per candidate block.
    mats: dict[int, int] = {}
    swings: dict[int, tuple[int, int]] = {}
    values: dict[int, int] = {}
    flags: dict[int, tuple[bool, bool]] = {}
    sorted_atk = sorted(enumerate(attackers), key=lambda ia: (not loses_on_combat_hit(ia[1]), -_pt(ia[1])[0]))
    unblocked_hits = {
        i: _resolve_attacker(a, [], defending_player=defending_player, flags=flags) for i, a in sorted_atk
    }
    pending_poison = sum(o.poison_given for o in unblocked_hits.values())
    pending_mill = sum(o.cards_milled for o in unblocked_hits.values())
    remaining_blockers = list(blockers)
    assignments: dict[int, int] = {}
    total_damage = 0
    atk_killed_material = 0
    blocker_lost_material = 0
    killed_attackers: list[dict] = []
    lost_blockers: list[dict] = []
    trick_cost = 0.0
    death_drain = attacker_death_life = blocker_gain = 0
    player_loses = False
    poison = mill = 0

    for _atk_idx, atk in sorted_atk:
        atk_iid = int(atk.get("instance_id") or 0)
        life_left = max(1, your_life - total_damage - death_drain + blocker_gain)
        unblocked = unblocked_hits[_atk_idx]
        pending_poison -= unblocked.poison_given
        pending_mill -= unblocked.cards_milled

        def risk(outcome, base_poison=poison + pending_poison, base_mill=mill + pending_mill):
            projected = defender.hit(base_poison + outcome.poison_given, base_mill + outcome.cards_milled)
            fatal = defending_player and (projected.lost or projected.draw_loses)
            # When several blocks are needed, each reduction matters even if
            # this one block alone cannot bring the forecast below ten.
            pressure = 100 * (projected.poison + max(0, base_mill + outcome.cards_milled)) if fatal else 0
            return outcome.player_loses or fatal, pressure

        best: tuple[float, int, int, dict, CombatOutcome] | None = None
        for blk in remaining_blockers:
            blk_iid = int(blk.get("instance_id") or 0)
            allowed = (
                blocker_allowed_attackers.get(blk_iid) if blocker_allowed_attackers is not None else None
            )
            if not _can_block_this_attacker(atk, blk, allowed):
                continue
            outcome = _resolve_attacker(atk, [blk], defending_player=defending_player, flags=flags)
            killed = _material_of(atk, mats) if outcome.attacker_died else 0
            lost = sum(_material_of(dead, mats) for dead in outcome.blockers_died)
            blocking, attacking = _death_life(atk, outcome, swings)
            fatal, pressure = risk(outcome)
            score = (
                _block_score(
                    outcome.damage_through,
                    killed,
                    lost,
                    life_left,
                    death_loss=-blocking,
                    life_gained=outcome.blocker_life_gained if defending_player else 0,
                    their_gain=attacking,
                    player_loses=fatal,
                )
                - pressure
            )
            if trick_p > 0:
                score -= trick_p * _blowout_loss(atk, [blk], outcome)
            # Ties: the cheapest surviving body, then the tougher one.
            value = values.get(id(blk))
            if value is None:
                value = values[id(blk)] = _material(blk)
            key = (score, -value, _pt(blk)[1])
            if best is None or key > best[:3]:
                best = (*key, blk, outcome)
        fatal, pressure = risk(unblocked)
        no_block = (
            _block_score(
                unblocked.damage_through,
                0,
                0,
                life_left,
                player_loses=fatal,
            )
            - pressure
        )
        if best is None or best[0] <= no_block:
            player_loses |= unblocked.player_loses
            poison += unblocked.poison_given
            mill += unblocked.cards_milled
            total_damage += unblocked.damage_through
            continue
        chosen, outcome = best[3], best[4]
        remaining_blockers.remove(chosen)
        assignments[int(chosen.get("instance_id") or 0)] = atk_iid
        player_loses |= outcome.player_loses
        poison += outcome.poison_given
        mill += outcome.cards_milled
        total_damage += outcome.damage_through
        if defending_player:
            blocker_gain += outcome.blocker_life_gained
        blocking, attacking = _death_life(atk, outcome, swings)
        death_drain -= blocking
        attacker_death_life += attacking
        if trick_p > 0:
            trick_cost += trick_p * _blowout_loss(atk, [chosen], outcome)
        if outcome.attacker_died:
            atk_killed_material += _material_of(atk, mats)
            killed_attackers.append(atk)
        for dead in outcome.blockers_died:
            blocker_lost_material += _material_of(dead, mats)
            lost_blockers.append(dead)

    choice = tuple(
        next(
            (
                i
                for i, a in enumerate(attackers)
                if a.get("instance_id") == assignments.get(b.get("instance_id"))
            ),
            None,
        )
        for b in blockers
    )
    plan = _rebuild_block_plan(
        attackers,
        blockers,
        choice,
        your_life,
        defender=defender,
        defending_player=defending_player,
        trick_p=trick_p,
        mats=mats,
        swings=swings,
        flags=flags,
    )
    no_blocks = _rebuild_block_plan(
        attackers,
        blockers,
        tuple(None for _ in blockers),
        your_life,
        defender=defender,
        defending_player=defending_player,
        mats=mats,
        swings=swings,
        flags=flags,
    )
    chosen = no_blocks if no_blocks.score >= plan.score else plan
    chosen.explanation = "greedy: " + chosen.explanation
    chosen.exhaustive = False
    return chosen


# --- Declare attackers solver ------------------------------------------


@dataclass
class AttackPlan:
    # ordered list of attacker instance_ids
    attacker_ids: list[int] = field(default_factory=list)
    attacker_names: list[str] = field(default_factory=list)
    damage_through: int = 0  # expected damage to opponent after worst-case blocks
    worst_case_crackback: int = 0  # damage we'd take next opponent turn
    attackers_lost_material: int = 0
    blockers_killed_material: int = 0
    explanation: str = ""
    score: float = 0.0
    life_gained: int = 0  # our lifelink attackers' gain under their best blocks
    walker_crackback_cost: float = 0.0  # crackback that finishes one of our planeswalkers
    # Life the opponent loses to the death triggers of this combat's deaths (negative: gains;
    # Vein Ripper, Blood Artist; ledger #184). Our side's share is in ``life_gained``.
    opponent_death_loss: int = 0
    opponent_life_gained: int = 0  # lifelink blockers, not death triggers
    opponent_loses: bool = False
    lose_to_crackback: bool = False
    # Name of our own affordable combat trick backing this attack, if any.
    trick_used: str = ""
    trick_lethal: bool = False
    _evaluated: int = field(default=0, repr=False, compare=False)


# Attack searches with more candidates than this are "big" for the callers that only show the
# solver's pick (the sidebar's tactical line, the coach's main-phase prompt): they get
# ``QUICK_DEADLINE_S`` instead of the declaration's full 2 s (ledger #162/#182, 2026-10-19
# 15:50:04-15:50:24: 13-17 attackers against 31 creatures, every main-phase state change of
# ours spent the full 2.0 s on the coaching thread, five times in 20 s).
BIG_ATTACK_SEARCH = 12
# Attack searches with this many attackers or more score all-in and the crackback reserve first.
SEED_ATTACKERS = 8
QUICK_DEADLINE_S = 0.25


def display_deadline(attackers: int) -> float:
    """The attack-search deadline for a caller that only displays the pick: short on big boards."""
    return QUICK_DEADLINE_S if attackers > BIG_ATTACK_SEARCH else 2.0


def optimal_attacks(
    candidate_attackers: list[dict],
    opponent_blockers: list[dict],
    opponent_life: int,
    your_life: int,
    opponent_attackers_next_turn: list[dict],
    your_remaining_blockers: list[dict],
    budget: int = 200_000,
    deadline_s: float = 2.0,
    *,
    our_walker_loyalties: tuple[int, ...] = (),
    creature_died_this_turn: bool | None = None,
    caller: str = "",
    attack_budget=None,
    own_tricks: Iterable[OwnCombatTrick] | None = None,
    state: dict | None = None,
) -> AttackPlan | None:
    """Best attack (memoized; see `_search_attacks`). ``caller`` names the asker in the deadline
    log; a deadline under a second is the caller's own cap (``display_deadline``) and logs at
    DEBUG."""
    resolved_tricks = (
        tuple(own_tricks)
        if own_tricks is not None
        else (own_combat_tricks(state) if state is not None else ())
    )
    extra: dict[str, Any] = {}
    if our_walker_loyalties:
        extra["our_walker_loyalties"] = tuple(our_walker_loyalties)
    if creature_died_this_turn is not None:
        extra["creature_died_this_turn"] = creature_died_this_turn
    if caller:
        extra["caller"] = caller
    if attack_budget is not None:
        extra["attack_budget"] = attack_budget
    if resolved_tricks and (state is None or own_tricks is not None):
        extra["own_tricks"] = resolved_tricks
    if state is not None:
        extra["state"] = state
        # Stateful evaluations depend on live engines/mana; bypass the body-only cache.
        return _search_attacks(
            candidate_attackers,
            opponent_blockers,
            opponent_life,
            your_life,
            opponent_attackers_next_turn,
            your_remaining_blockers,
            budget,
            deadline_s,
            **extra,
        )
    key = (
        "attacks",
        attack_budget.key if attack_budget is not None else None,
        _cards_key(candidate_attackers),
        _cards_key(opponent_blockers),
        opponent_life,
        your_life,
        _cards_key(opponent_attackers_next_turn),
        _cards_key(your_remaining_blockers),
        budget,
        # A search cut by a short deadline must not answer a caller that allows the full one.
        deadline_s,
        tuple(our_walker_loyalties),
        creature_died_this_turn,
        resolved_tricks or None,
    )
    return _memoized(
        key,
        lambda: _search_attacks(
            candidate_attackers,
            opponent_blockers,
            opponent_life,
            your_life,
            opponent_attackers_next_turn,
            your_remaining_blockers,
            budget,
            deadline_s,
            **extra,
        ),
    )


def _search_attacks(
    candidate_attackers: list[dict],
    opponent_blockers: list[dict],
    opponent_life: int,
    your_life: int,
    opponent_attackers_next_turn: list[dict],
    your_remaining_blockers: list[dict],
    budget: int,
    deadline_s: float,
    *,
    our_walker_loyalties: tuple[int, ...] = (),
    creature_died_this_turn: bool | None = None,
    caller: str = "",
    attack_budget=None,
    own_tricks: Iterable[OwnCombatTrick] | None = None,
    state: dict | None = None,
) -> AttackPlan | None:
    """Pick the attacker subset that maximizes damage while surviving crackback.

    Worst-case model: assume the opponent blocks to minimize damage
    through using `optimal_blocks` from their perspective.

    Crackback: the creatures you DON'T attack with remain as blockers for
    the opponent's next turn. Opponent will attack with what they have
    (including the candidates still on their board plus next-turn
    attackers we model), and we block optimally with what's left.

    Past ``deadline_s`` the search stops (the crackback reserve's own
    computation included). A big board's seeds (all-in, all-in less the
    reserve) are scored first; when the deadline stops the search with "attack
    with nobody" ahead of them only by the no-attack tie-break, the best seed is
    returned instead (2026-10-19 15:50:04: "best so far: attack with nobody",
    tied with the all-in at -1000 and 0 through, with the opponent at 5).
    """
    if not candidate_attackers:
        return None

    n = len(candidate_attackers)
    best: AttackPlan | None = None
    best_mask = 0
    # Every subset runs two block searches; 2026-09-24 a 7-attacker board
    # spent 69s here on the coaching thread. The budget caps the block
    # assignments scored across all subsets: the most informative subsets
    # go first, and a subset whose searches no longer fit is skipped rather
    # than scored with a cruder model than its rivals.
    remaining = budget
    started = time.monotonic()
    tricks = (
        tuple(own_tricks)
        if own_tricks is not None
        else (own_combat_tricks(state) if state is not None else ())
    )
    extra: dict[str, Any] = {}
    if our_walker_loyalties:
        extra["our_walker_loyalties"] = our_walker_loyalties
    if creature_died_this_turn is not None:
        extra["creature_died_this_turn"] = creature_died_this_turn
    if state is not None:
        extra["state"] = state
    if tricks:
        extra["own_tricks"] = tricks

    seeds: list[tuple[int, ...]] = []
    if n >= SEED_ATTACKERS:
        # Big boards (ledger #162, 2026-10-19 15:05:42: 14 attackers, the 2 s deadline hit after
        # "attack with nobody" and a few one-creature attacks): everyone, and everyone but the
        # weakest bodies their crackback needs us to keep home, are scored before anything else.
        # From eight on (#188, match 9a6ea9be T14: exactly eight attackers were never seeded).
        seeds = [tuple(range(n))]
        reserve = _crackback_reserve(
            candidate_attackers,
            your_remaining_blockers,
            opponent_attackers_next_turn,
            your_life,
            deadline=started + deadline_s,
        )
        if reserve is not None:
            seeds.append(reserve)
    seed_masks = {sum(1 << i for i in seed) for seed in seeds}
    seeded: list[tuple[AttackPlan, int]] = []
    everyone = (1 << n) - 1
    hold_plan: AttackPlan | None = None
    all_in_plan: AttackPlan | None = None
    for subset in _attack_order(candidate_attackers, seeds):
        if seeds and best is not None and best.score >= 10_000.0:
            break  # a big board's all-in (the first seed) is lethal through their best blocks
        # Wall-clock backstop for slow machines: the budget alone keeps a
        # normal board well under a second.
        if best is not None and time.monotonic() - started > deadline_s:
            best, best_mask = _deadline_pick(best, best_mask, seeded)
            logger.log(
                logging.WARNING if deadline_s >= 1.0 else logging.DEBUG,
                "attack search%s hit its %gs deadline with %d attackers; best so far: %s",
                f" ({caller})" if caller else "",
                deadline_s,
                n,
                best.explanation,
            )
            break
        attacking = [candidate_attackers[i] for i in subset]
        payment = attack_budget.player_payment(attacking) if attack_budget is not None else None
        if attack_budget is not None and payment is None:
            continue
        held_back = [candidate_attackers[i] for i in range(n) if i not in set(subset)]
        our_defenders = held_back + your_remaining_blockers
        if payment is not None:
            our_defenders = [c for c in our_defenders if c["instance_id"] not in payment.tapped_creatures]
        # The crackback search may run twice (combat_strategy.guarded_block_plan
        # re-runs it once without the chumps the chump guard refuses), and killing
        # a blocker during our attack can drop the surviving crackback count back
        # under the exhaustive search threshold.
        crack_size = block_search_size(opponent_attackers_next_turn, our_defenders)
        if attacking and len(opponent_attackers_next_turn) > 1:
            shrunk_size = block_search_size(opponent_attackers_next_turn[:-1], our_defenders)
            if shrunk_size > crack_size:
                crack_size = shrunk_size
        cost = block_search_size(attacking, opponent_blockers, symmetric=True) + 2 * crack_size
        if cost > remaining:
            continue
        remaining -= cost
        subset_extra = extra
        if state is not None and own_tricks is None and tricks and attacking:
            non_vig_ids = tuple(
                int(a["instance_id"])
                for a in attacking
                if a.get("instance_id") is not None and not _has(a, "vigilance")
            )
            if non_vig_ids:
                subset_tricks = own_combat_tricks(state, attacking_ids=non_vig_ids)
                subset_extra = {**extra, "own_tricks": subset_tricks}
        plan = evaluate_attack(
            attacking,
            our_defenders,
            opponent_blockers,
            opponent_life,
            your_life,
            opponent_attackers_next_turn,
            **subset_extra,
        )
        if plan._evaluated > cost:
            remaining -= plan._evaluated - cost
        # Ties go to the lowest bitmask (no attack first), whatever order
        # the subsets were searched in. When every attack dies to their crackback anyway
        # (-1000), the one dealing the most damage now is the better loss (board_assessment's
        # ALL-IN: holding blockers back changes nothing).
        mask = sum(1 << i for i in subset)
        if mask in seed_masks:
            seeded.append((plan, mask))
        if best is None or _attack_rank(plan, mask) > _attack_rank(best, best_mask):
            best = plan
            best_mask = mask
        if mask == 0:
            hold_plan = plan
        if mask == everyone:
            all_in_plan = plan
        if not tricks and _every_attack_doomed(
            hold_plan,
            all_in_plan,
            candidate_attackers,
            opponent_blockers,
            opponent_attackers_next_turn,
            your_life,
        ):
            # Ledger #188 (match 9a6ea9be T14, 16:03:47): holding everything home died to their
            # crackback (44 against our 7) and so did everyone attacking; each single attack then
            # re-ran their sixteen attackers into our blockers (0.28 s each) until the 2 s
            # deadline. Every attack is doomed and none gets more through than all of them, so
            # the full search's answer is already known: all-in when it gets damage through,
            # else nobody (``_attack_rank``).
            break

    return best


def _every_attack_doomed(
    hold: AttackPlan | None,
    all_in: AttackPlan | None,
    candidates: list[dict],
    blockers: list[dict],
    crackers: list[dict],
    your_life: int,
) -> bool:
    """Holding and attacking with everyone are both doomed (-1000), and so is every other attack.

    An attack keeps fewer of ours home than holding, so its crackback is at least holding's
    less what its combat removes from their next attack: at most the power of their creatures
    that can die blocking one of ours (toughness within our biggest attacker's power, or any
    against deathtouch), against at most our lifelink attackers' power in life. No attack is
    lethal when the all-in is not (their best blocks against all of ours stop at least as much of
    any part of it). When even that best case is lethal for them on their turn, every attack
    scores -1000 and the all-in gets the most through.
    """
    if hold is None or all_in is None or hold.score > -1_000.0 or all_in.score > -1_000.0:
        return False
    attacking = [c for c in candidates if _pt(c)[0] > 0]
    if not attacking:
        return True
    strongest = max(_pt(c)[0] for c in attacking)
    deathtouch = any(_has(c, "deathtouch") for c in attacking)
    next_attackers = {c.get("instance_id") for c in crackers if c.get("instance_id")}
    removable = sum(
        max(0, _pt(b)[0])
        for b in blockers
        if b.get("instance_id") in next_attackers
        and (deathtouch or _pt(b)[1] - int(b.get("damage") or 0) <= strongest)
    )
    gained = sum(_pt(c)[0] for c in attacking if _has(c, "lifelink"))
    return hold.worst_case_crackback - removable >= your_life + gained


def gang_block_kill(
    attacker: dict, blockers: list[dict], allowed: dict[int, set[int]] | None = None
) -> tuple[list[dict], int] | None:
    """(``blockers`` whose damage together kills ``attacker``, how many of them it can kill), or
    None: an attacker with first or double strike, indestructible or protection (the block may
    not kill it), or not enough legal blockers. ``allowed``: Arena's blocker id -> attacker ids it
    may block. Of the cheapest blockers first and the strongest first, the set whose losses (the
    attacker killing the most valuable it can, ``_material``) are smaller; a deathtouch blocker
    is lethal alone.

    Ledger #172 (match 2b77f14d T7): three untapped Hare Apparents (2/2) could have killed The
    Unbeatable Squirrel Girl (5/5) before her doubling turn; we chumped with Rabbits.
    """
    text = _plain_rules(attacker)
    if (
        any(_has(attacker, k) for k in ("first strike", "double strike", "indestructible"))
        or "protection" in text
    ):
        return None
    iid = attacker.get("instance_id")
    legal = [
        b
        for b in blockers
        if _pt(b)[0] > 0
        and _can_block(attacker, b)
        and (allowed is None or b.get("instance_id") not in allowed or iid in allowed[b.get("instance_id")])
    ]
    need = _pt(attacker)[1] - int(attacker.get("damage") or 0)

    def pick(order: list[dict]) -> list[dict] | None:
        chosen, dealt = [], 0
        for blocker in order:
            if dealt >= need:
                break
            chosen.append(blocker)
            dealt += need if _has(blocker, "deathtouch") else _pt(blocker)[0]
        if dealt < need or not chosen or (_has(attacker, "menace") and len(chosen) < 2):
            return None
        return chosen

    def losses(chosen: list[dict]) -> tuple[int, list[dict]]:
        power, lost = _pt(attacker)[0], []
        for blocker in sorted(chosen, key=lambda b: (-_material(b), _pt(b)[1])):
            cost = 1 if _has(attacker, "deathtouch") else max(1, _pt(blocker)[1])
            if power >= cost:
                power -= cost
                lost.append(blocker)
        return sum(_death_material(b) for b in lost), lost

    def key(b: dict) -> int:
        return b.get("instance_id") or 0

    orders = (
        sorted(legal, key=lambda b: (_material(b), -_pt(b)[0], key(b))),
        sorted(legal, key=lambda b: (-_pt(b)[0], _material(b), key(b))),
    )
    sets = [found for order in orders if (found := pick(order)) is not None]
    if not sets:
        return None
    best = min(sets, key=lambda s: (losses(s)[0], len(s)))
    return best, len(losses(best)[1])


def next_turn_engines(state: dict, crackers: list[dict], alive: list[dict]) -> tuple[list[dict], int]:
    """(``crackers`` grown for their next turn, their drains that turn) on this snapshot.

    Their creatures that grow on their life gain or draws (``line_search_moves.TheirEngines``:
    Unflinching Hortimancer and Ajani's Pridemate on Ajani Resolute's life gain) are bigger when
    they attack, and their drain engines (Biotech Specialist) deal us their damage whatever we
    block; ``alive``: their creatures still there after our attack. Also includes attack-created
    tokens (Mobilize N, tapped-and-attacking tokens) and attack-trigger damage/drain.
    Ledger #128 (match 3e545401 T17: the crackback guard counted 10 through, the real attack
    was 12 into 12)."""
    from arenamcp.attack_potential import projected_attack
    from arenamcp.board_model import engines_of, their_draws
    from arenamcp.combat_strategy import _controller as controller

    battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
    players = [p for p in state.get("players") or [] if isinstance(p, dict)]
    local = next((p.get("seat_id") for p in players if p.get("is_local")), None)
    opponent = next((p.get("seat_id") for p in players if not p.get("is_local")), None)
    engines = engines_of(battlefield, local, opponent, draws=their_draws(state))
    grown = list(crackers)
    drain = 0
    if engines is not None:
        gains = engines.gain_events()
        grown = []
        for card in crackers:
            n = engines.growth(card, gains=gains) if controller(card) == opponent else 0
            power, toughness = _pt(card)
            grown.append({**card, "power": power + n, "toughness": toughness + n} if n > 0 else card)
        drain = engines.static_drain + sum(
            engines.body_drain(c, gains=gains) for c in alive if controller(c) == opponent
        )
        # Their token engine at our end step with the mana they have up (#172): those tokens attack.
        budget, made = engines.mana_now, 0
        for card in alive:
            if controller(card) != opponent or made >= 8:
                continue
            count, power, toughness = engines.body_tokens(card, mana=budget, activated=True)
            for index in range(min(count, 8 - made)):
                grown.append({
                    "instance_id": 650_000_000 + made + index, "name": f"{card.get('name') or 'their'} token",
                    "power": power, "toughness": toughness, "controller_seat_id": opponent, "oracle_text": "",
                    "type_line": "Token Creature",
                })  # fmt: skip
            made += min(count, 8 - made)
    if opponent is not None and grown:
        alive_opp = [c for c in alive if controller(c) == opponent]
        grown, trig_dmg, _trig_gain = projected_attack(
            grown,
            side_creatures=alive_opp,
            declared=False,
        )
        drain += trig_dmg
    return grown, drain


def _attack_rank(plan: AttackPlan, mask: int) -> tuple:
    doomed = plan.score <= -1_000.0
    return (plan.score, plan.damage_through if doomed else 0, -mask)


def _deadline_pick(
    best: AttackPlan, best_mask: int, seeded: list[tuple[AttackPlan, int]]
) -> tuple[AttackPlan, int]:
    """At the deadline: "attack with nobody" ahead of the scored seeds only by the no-attack
    tie-break (same score, same damage when doomed) gives way to the best seed. A finished search
    keeps the tie-break (``test_big_board_combat_20261019``: nobody, not a timeout)."""
    if best_mask != 0 or not seeded:
        return best, best_mask
    plan, mask = max(seeded, key=lambda item: _attack_rank(*item))
    if _attack_rank(plan, mask)[:2] >= _attack_rank(best, best_mask)[:2]:
        return plan, mask
    return best, best_mask


def _crackback_reserve(
    candidates: list[dict],
    remaining: list[dict],
    crackers: list[dict],
    your_life: int,
    *,
    deadline: float | None = None,
) -> tuple[int, ...] | None:
    """Everyone attacks but the fewest weakest bodies (least power, then most toughness) whose
    staying home keeps their crackback below our life; None when even keeping all home dies, or
    when the search's ``deadline`` (a ``time.monotonic`` instant) passes first (15:50:04: 0.55 s
    of crackback block searches, 31 of their creatures against our 13)."""
    from arenamcp.combat_strategy import guarded_block_plan

    def crackback(home: list[dict]) -> int:
        plan = guarded_block_plan(crackers, home, your_life) if crackers else None
        return plan.net_life_lost if plan else sum(_pt(a)[0] for a in crackers)

    order = sorted(range(len(candidates)), key=lambda i: (_pt(candidates[i])[0], -_pt(candidates[i])[1], i))
    home: list[int] = []
    step = 0.0  # the last crackback search's time: the next one is about as long
    for i in [None, *order]:
        now = time.monotonic()
        if deadline is not None and now + step > deadline:
            return None
        if i is not None:
            home.append(i)
        if crackback([candidates[j] for j in home] + list(remaining)) < your_life:
            return tuple(j for j in range(len(candidates)) if j not in home)
        step = time.monotonic() - now
    return None


# Distinct attacks up to swapping interchangeable attackers scored on a big board (#162).
_MAX_CLASS_SUBSETS = 1024


def _attack_order(candidates: list[dict], seeds: list[tuple[int, ...]]) -> Iterable[tuple[int, ...]]:
    """``seeds`` first, then ``_attack_subsets``; past 8 attackers, every attack up to swapping
    interchangeable bodies (how many of each class attack, ``symmetry_key``) when there are at
    most ``_MAX_CLASS_SUBSETS`` of them, most attackers first."""
    n = len(candidates)
    seen: set[tuple[int, ...]] = set()

    def fresh(subsets: Iterable[tuple[int, ...]]) -> Iterable[tuple[int, ...]]:
        for subset in subsets:
            subset = tuple(sorted(subset))
            if subset not in seen:
                seen.add(subset)
                yield subset

    yield from fresh(seeds)
    groups: dict[tuple, list[int]] = {}
    for index, card in enumerate(candidates):
        groups.setdefault(symmetry_key(card), []).append(index)
    classes = list(groups.values())
    count = 1
    for group in classes:
        count *= len(group) + 1
    if n <= 8 or count > _MAX_CLASS_SUBSETS:
        yield from fresh(_attack_subsets(n))
        return
    yield from fresh([()])
    vectors = product(*(range(len(group), -1, -1) for group in classes))
    yield from fresh(
        tuple(i for group, k in zip(classes, vector, strict=True) for i in group[:k]) for vector in vectors
    )


def _choice_from_assignments(
    attacking: list[dict], opponent_blockers: list[dict], assignments: dict[int, int]
) -> tuple[int | None, ...]:
    """Convert blocker_id -> attacker_id dict back into a choice tuple for ``_rebuild_block_plan``."""
    atk_index = {int(a.get("instance_id") or 0): i for i, a in enumerate(attacking)}
    choice: list[int | None] = []
    for blk in opponent_blockers:
        bid = int(blk.get("instance_id") or 0)
        aid = assignments.get(bid)
        choice.append(atk_index.get(aid) if aid is not None else None)
    return tuple(choice)


def _build_attack_plan(
    attacking: list[dict],
    our_defenders: list[dict],
    opponent_blockers: list[dict],
    opponent_life: int,
    your_life: int,
    opponent_attackers_next_turn: list[dict],
    opp_block: BlockPlan | None,
    *,
    our_walker_loyalties: tuple[int, ...] = (),
    creature_died_this_turn: bool | None = None,
    state: dict | None = None,
) -> AttackPlan:
    """Build and score an AttackPlan given a resolved ``opp_block``."""
    opponent_death_loss = 0
    if opp_block is None:
        unblocked = [_resolve_attacker(a, []) for a in attacking]
        damage_through = sum(o.damage_through for o in unblocked)
        life_gained = sum(o.life_gained for o in unblocked)
        atk_lost_mat = 0
        blk_killed_mat = 0
    else:
        damage_through = opp_block.damage_through
        # Their death triggers' life (``death_triggers``): ours is in attacker_life_gained.
        life_gained = opp_block.attacker_life_gained
        opponent_death_loss = opp_block.death_drain
        # optimal_blocks was called with OUR creatures as `attackers`
        # and THEIRS as `blockers`, so the roles carry over directly:
        # attackers killed = our attackers lost; blockers lost = their
        # creatures we killed. (These were swapped before 2026-06-09,
        # which made suicidal attacks score as profitable trades.)
        atk_lost_mat = opp_block.attackers_killed_material
        blk_killed_mat = opp_block.blockers_lost_material

    # Crackback — the creatures we didn't attack with, plus whatever
    # opponent will attack with next turn.
    killed = opp_block.blockers_lost_ids if opp_block is not None else frozenset()
    lost = opp_block.attackers_killed_ids if opp_block is not None else frozenset()
    attacking_iids = {a.get("instance_id") for a in attacking if a.get("instance_id")}
    counter_deltas = {}
    if opp_block and any(infect_source(c) for c in (*attacking, *opponent_blockers)):
        from arenamcp.combat_infect import add_deltas

        by_id = {b.get("instance_id"): b for b in opponent_blockers}
        groups = {}
        for blocker_id, attacker_id in opp_block.assignments.items():
            if blocker_id in by_id:
                groups.setdefault(attacker_id, []).append(by_id[blocker_id])
        counter_deltas = add_deltas(
            *(_resolve_attacker(a, groups.get(a.get("instance_id"), [])).counter_deltas for a in attacking)
        )
    died = True if (atk_lost_mat > 0 or blk_killed_mat > 0) else creature_died_this_turn
    crackers = [
        future_protection(card)
        for card in opponent_attackers_next_turn
        if not (card.get("instance_id") and card.get("instance_id") in killed)
        and can_attack_next_turn(card, creature_died=died)
    ]
    defenders = [
        future_protection(card)
        for card in our_defenders
        if not leaves_at_our_end_step(card)
        and not (
            card.get("instance_id")
            and (card in attacking or card.get("instance_id") in attacking_iids)
            and card.get("instance_id") in lost
        )
    ]
    if counter_deltas:
        from arenamcp.combat_infect import apply_deltas

        crackers = apply_deltas(crackers, counter_deltas)
        defenders = apply_deltas(defenders, counter_deltas)
    from arenamcp.combat_strategy import guarded_block_plan

    drain = 0
    if state is not None:
        survivors = [
            c
            for c in opponent_attackers_next_turn
            if not (c.get("instance_id") and c.get("instance_id") in killed)
        ]
        crackers, drain = next_turn_engines(state, crackers, survivors)
    post_drain_life = your_life + life_gained - drain
    if drain > 0 and post_drain_life <= 0:
        crack_block = None
        crackback = drain
    else:
        crack_block = guarded_block_plan(crackers, defenders, post_drain_life, defender=loss_state(state))
        # Our blockers' deaths in their crackback drain us too (Vein Ripper, ledger #184).
        crackback = (
            max(0, crack_block.net_life_lost) if crack_block else sum(_pt(a)[0] for a in crackers)
        ) + drain

    plan = AttackPlan(
        attacker_ids=[int(a.get("instance_id") or 0) for a in attacking],
        attacker_names=[a.get("name", "?") for a in attacking],
        damage_through=damage_through,
        worst_case_crackback=crackback,
        attackers_lost_material=atk_lost_mat,
        blockers_killed_material=blk_killed_mat,
        life_gained=life_gained,
        opponent_death_loss=opponent_death_loss,
        opponent_life_gained=opp_block.blocker_life_gained if opp_block else 0,
        opponent_loses=bool(opp_block and (opp_block.player_loses or opp_block.draw_loss_pending)),
        lose_to_crackback=bool(crack_block and (crack_block.player_loses or crack_block.draw_loss_pending)),
        _evaluated=(opp_block.evaluated if opp_block else 0) + (crack_block.evaluated if crack_block else 0),
    )
    plan.score = _score_attack_plan(plan, your_life, opponent_life)
    walker_cost = walker_crackback_cost(crackback, your_life + life_gained, our_walker_loyalties)
    if walker_cost and plan.score > -1_000.0:
        plan.score -= walker_cost
        plan.walker_crackback_cost = walker_cost
    plan.explanation = (
        f"attack with {', '.join(plan.attacker_names) or 'nobody'}; "
        f"{damage_through} through, crackback {crackback} "
        f"(lose material {atk_lost_mat}, kill {blk_killed_mat})"
    )
    if plan.opponent_loses:
        plan.explanation += "; combat-hit trigger wins the game"
    if plan.lose_to_crackback:
        plan.explanation += "; crackback combat-hit trigger loses the game"
    if plan.opponent_life_gained:
        plan.explanation += f"; their blocking lifelink gains {plan.opponent_life_gained} life"
    if opp_block is not None and (opp_block.death_drain or opp_block.attacker_death_life):
        plan.explanation += (
            f"; death triggers: them {-opp_block.death_drain:+d}, us {opp_block.attacker_death_life:+d} life"
        )
    return plan


def evaluate_attack(
    attacking: list[dict],
    our_defenders: list[dict],
    opponent_blockers: list[dict],
    opponent_life: int,
    your_life: int,
    opponent_attackers_next_turn: list[dict],
    *,
    our_walker_loyalties: tuple[int, ...] = (),
    creature_died_this_turn: bool | None = None,
    state: dict | None = None,
    own_tricks: Iterable[OwnCombatTrick] | None = None,
) -> AttackPlan:
    """Score one attack: `our_defenders` are the creatures left home to block.

    ``state`` (the snapshot): their next turn's engines count in the crackback
    (``next_turn_engines``: their creatures grow first, their drains add to it).

    ``our_walker_loyalties``: our planeswalkers' loyalty. Their crackback may
    finish one instead of hitting us (``walker_crackback_cost``).

    ``own_tricks``: our own affordable instant-speed pump/protection tricks in
    hand or on board (auto-extracted from ``state`` when ``own_tricks`` is None
    and ``state`` is provided). Evaluates minimax / post-blocks outcomes and
    lethal reach without breaking callers that pass no hand/mana info.

    The crackback is their next attack as we would really meet it: defenders
    that leave at our end step (``leaves_at_our_end_step``) and attackers of
    ours that die in this combat do not block; their creatures that die in it,
    or cannot attack next turn (``can_attack_next_turn``: a tapped "doesn't
    untap" creature unless a morbid untap applies; ``creature_died_this_turn``
    None means unknown), do not attack; and we do not chump where the chump
    guard would refuse to (``combat_strategy.guarded_block_plan``).
    """
    eff_attacking = [_with_turn_indestructible(a) for a in attacking]
    bf = state.get("battlefield") if isinstance(state, dict) else None
    if bf:
        from arenamcp.combat_keywords import with_attached_keywords

        eff_attacking = with_attached_keywords(eff_attacking, bf)
        our_defenders = with_attached_keywords(our_defenders, bf)
        opponent_blockers = with_attached_keywords(opponent_blockers, bf)
        opponent_attackers_next_turn = with_attached_keywords(opponent_attackers_next_turn, bf)
    opp_defender = loss_state(state, opponent=True)
    # Opponent blocks optimally — from THEIR perspective, lower
    # "damage_through" is good; we invert by using their life.
    opp_block = _search_blocks(
        eff_attacking, opponent_blockers, opponent_life, symmetric=True, defender=opp_defender
    )
    base_plan = _build_attack_plan(
        eff_attacking,
        our_defenders,
        opponent_blockers,
        opponent_life,
        your_life,
        opponent_attackers_next_turn,
        opp_block,
        our_walker_loyalties=our_walker_loyalties,
        creature_died_this_turn=creature_died_this_turn,
        state=state,
    )
    if not eff_attacking or base_plan.score >= 10_000.0:
        return base_plan

    non_vigilant_ids = {int(a.get("instance_id") or 0) for a in eff_attacking if not _has(a, "vigilance")}
    if own_tricks is not None:
        tricks = tuple(own_tricks)
    elif state is not None:
        tricks = own_combat_tricks(state, attacking_ids=non_vigilant_ids)
    else:
        tricks = ()
    if not tricks:
        return base_plan

    best = base_plan
    for trick in tricks[:3]:
        if trick.only_blocking:
            continue
        candidates: list[tuple[list[dict], set[int]]] = []
        if trick.affects_all:
            if not (trick.uses_tap and trick.source_instance_id in non_vigilant_ids):
                candidates.append(
                    (
                        [apply_own_trick(a, trick) for a in eff_attacking],
                        {int(a.get("instance_id") or 0) for a in eff_attacking},
                    )
                )
        elif trick.self_only or trick.bound_target_id is not None:
            for idx, atk in enumerate(eff_attacking):
                if _trick_applies_to_creature(trick, atk, attacking_ids=non_vigilant_ids, role="attacking"):
                    pumped = list(eff_attacking)
                    pumped[idx] = apply_own_trick(atk, trick)
                    candidates.append((pumped, {int(atk.get("instance_id") or 0)}))
                    break
        else:
            # Try pumping up to 4 highest-impact attackers (blocked/trample/evasive/power).
            blocked_ids = set((opp_block.assignments or {}).values()) if opp_block else set()
            ranked = sorted(
                range(len(eff_attacking)),
                key=lambda i: (
                    int(eff_attacking[i].get("instance_id") or 0) in blocked_ids,
                    _has(eff_attacking[i], "trample") or _has(eff_attacking[i], "double strike"),
                    _pt(eff_attacking[i])[0],
                ),
                reverse=True,
            )[:4]
            for idx in ranked:
                atk = eff_attacking[idx]
                if _trick_applies_to_creature(trick, atk, attacking_ids=non_vigilant_ids, role="attacking"):
                    pumped = list(eff_attacking)
                    pumped[idx] = apply_own_trick(atk, trick)
                    candidates.append((pumped, {int(atk.get("instance_id") or 0)}))

        card_cost = _OWN_TRICK_HAND_CARD_COST if trick.source_kind == "hand" else _OWN_TRICK_BOARD_TIEBREAK
        for pumped_attacking, target_ids in candidates:
            # Minimax branch: opponent sees/anticipates the pumped attacker(s) and blocks optimally.
            minimax_block = _search_blocks(
                pumped_attacking, opponent_blockers, opponent_life, symmetric=True, defender=opp_defender
            )
            minimax_plan = _build_attack_plan(
                pumped_attacking,
                our_defenders,
                opponent_blockers,
                opponent_life,
                your_life,
                opponent_attackers_next_turn,
                minimax_block,
                our_walker_loyalties=our_walker_loyalties,
                creature_died_this_turn=creature_died_this_turn,
                state=state,
            )
            if minimax_plan.score >= 10_000.0:
                minimax_plan.trick_used = trick.name
                minimax_plan.trick_lethal = True
                minimax_plan.explanation += f" [with {trick.name} -> LETHAL]"
                return minimax_plan

            if trick.source_kind == "board":
                cand = minimax_plan
                cand.score -= card_cost
            else:
                # Hand trick: compare opponent's two responses (block unpumped board -> walk into trick,
                # vs dodge trick by not blocking our target -> we keep our card and deal unpumped damage).
                minimax_blocked_targets = bool(
                    minimax_block and any(aid in target_ids for aid in minimax_block.assignments.values())
                )
                if minimax_blocked_targets:
                    dodge_plan = minimax_plan
                    dodge_plan.score -= card_cost
                else:
                    # Opponent declined to block the threatened target: evaluate keeping our trick in hand.
                    dodge_choice = (
                        _choice_from_assignments(eff_attacking, opponent_blockers, minimax_block.assignments)
                        if minimax_block
                        else tuple(None for _ in opponent_blockers)
                    )
                    dodge_opp_block = (
                        _rebuild_block_plan(
                            eff_attacking,
                            opponent_blockers,
                            dodge_choice,
                            opponent_life,
                            defender=opp_defender,
                        )
                        if opponent_blockers
                        else None
                    )
                    keep_card_plan = _build_attack_plan(
                        eff_attacking,
                        our_defenders,
                        opponent_blockers,
                        opponent_life,
                        your_life,
                        opponent_attackers_next_turn,
                        dodge_opp_block,
                        our_walker_loyalties=our_walker_loyalties,
                        creature_died_this_turn=creature_died_this_turn,
                        state=state,
                    )
                    spend_card_plan = minimax_plan
                    spend_card_plan.score -= card_cost
                    dodge_plan = (
                        spend_card_plan if spend_card_plan.score > keep_card_plan.score else keep_card_plan
                    )

                if opp_block is not None and any(aid in target_ids for aid in opp_block.assignments.values()):
                    post_choice = _choice_from_assignments(
                        pumped_attacking, opponent_blockers, opp_block.assignments
                    )
                    post_opp_block = _rebuild_block_plan(
                        pumped_attacking,
                        opponent_blockers,
                        post_choice,
                        opponent_life,
                        defender=opp_defender,
                    )
                    post_plan = _build_attack_plan(
                        pumped_attacking,
                        our_defenders,
                        opponent_blockers,
                        opponent_life,
                        your_life,
                        opponent_attackers_next_turn,
                        post_opp_block,
                        our_walker_loyalties=our_walker_loyalties,
                        creature_died_this_turn=creature_died_this_turn,
                        state=state,
                    )
                    if post_plan.score < 10_000.0:
                        post_plan.score -= card_cost
                    cand = dodge_plan if dodge_plan.score <= post_plan.score else post_plan
                    cand.worst_case_crackback = max(
                        dodge_plan.worst_case_crackback, post_plan.worst_case_crackback
                    )
                else:
                    cand = dodge_plan

            if cand.score > best.score + 0.25:
                cand.trick_used = trick.name
                cand.explanation += f" [backed by {trick.name}]"
                best = cand

    return best


def _attack_subsets(n: int) -> Iterable[tuple[int, ...]]:
    """Attacker subsets, most informative first.

    No attack, all-in, each solo, all-but-one; then (N <= 8) every other
    subset in bitmask order. The attack budget may stop the walk early.
    """
    everyone = tuple(range(n))
    seen: set[tuple[int, ...]] = set()
    firsts = [(), everyone, *((i,) for i in range(n)), *(everyone[:i] + everyone[i + 1 :] for i in range(n))]
    for subset in firsts:
        if subset not in seen:
            seen.add(subset)
            yield subset
    if n > 8:
        return
    for mask in range(1 << n):
        subset = tuple(i for i in range(n) if mask & (1 << i))
        if subset not in seen:
            yield subset


def walker_value(loyalty: int) -> float:
    """A planeswalker on the battlefield, on combat_strategy's scale for removing theirs."""
    return 9.0 + min(loyalty, 6)


def walker_crackback_cost(crackback: int, your_life: int, loyalties: Iterable[int]) -> float:
    """How much worse ``crackback`` is when it can finish one of our planeswalkers.

    The opponent sends what kills the walker at it and the rest at us, when
    that costs us more than all of it at our face (2026-10-18 pro game, match 1
    turn 13: the Beast stayed home to keep Garruk, Curse Breaker alive).
    0 when no walker of ours is within reach.
    """

    def face(damage: int) -> float:
        return damage * 5.0 / max(1, your_life - damage)

    base = face(crackback)
    worst = base
    for loyalty in loyalties:
        if 0 < loyalty <= crackback:
            worst = max(worst, walker_value(loyalty) + face(crackback - loyalty))
    return worst - base


def _score_attack_plan(plan: AttackPlan, your_life: int, opponent_life: int) -> float:
    """Attack: damage to opponent is great; dying to crackback is worst."""
    # Their life lost this swing: combat damage plus the death triggers of its deaths
    # (``opponent_death_loss``; negative when their Vein Ripper gains them life).
    dealt = plan.damage_through + plan.opponent_death_loss - plan.opponent_life_gained
    # Lethal this swing is the best possible outcome.
    if plan.opponent_loses or dealt >= opponent_life:
        return 10_000.0

    # Lifelink damage this swing is life we have for their crackback (Dina, Flesh Sower).
    your_life += plan.life_gained
    # Dying to crackback is the worst.
    if plan.lose_to_crackback or plan.worst_case_crackback >= your_life:
        return -1_000.0

    # Weight damage dealt by how close it gets us to lethal.
    opp_pressure = dealt * (5.0 / max(1, opponent_life - dealt))
    our_pressure = -plan.worst_case_crackback * (5.0 / max(1, your_life - plan.worst_case_crackback))
    material = plan.blockers_killed_material - plan.attackers_lost_material
    # Penalize attacking with creatures that deal 0 damage and kill 0 material (wastes blocker/taps mana dork)
    waste_penalty = 0.0
    if plan.attacker_names and plan.damage_through == 0 and plan.blockers_killed_material == 0:
        waste_penalty = -2.0 * len(plan.attacker_names)
    return opp_pressure + our_pressure + material + waste_penalty


# --- Game-state adapters -----------------------------------------------


def blocker_allowed_attackers_map(
    raw_blockers: list[dict],
) -> dict[int, set[int]]:
    """Map blocker_instance_id -> allowed attacker_instance_id set."""
    out: dict[int, set[int]] = {}
    for blk in raw_blockers or []:
        bid = blk.get("blockerInstanceId") or blk.get("instanceId")
        try:
            bid = int(bid)
        except (TypeError, ValueError):
            continue
        ids = set()
        for aid in blk.get("attackerInstanceIds") or []:
            try:
                ids.add(int(aid))
            except (TypeError, ValueError):
                continue
        out[bid] = ids
    return out


def selected_blocks(raw_blockers: list[dict]) -> dict[int, set[int]]:
    """Blocks the request already shows selected, as blocker_instance_id -> attacker ids."""
    out: dict[int, set[int]] = {}
    for blk in raw_blockers or []:
        if not isinstance(blk, dict):
            continue
        try:
            bid = int(blk.get("blockerInstanceId") or blk.get("instanceId"))
            ids = {int(aid) for aid in blk.get("selectedAttackerInstanceIds") or []}
        except (TypeError, ValueError):
            continue
        if ids:
            out[bid] = ids
    return out


def blocker_options(raw_blockers: list[dict], remembered: dict | None = None) -> dict[int, set[int]]:
    """Every attacker each blocker may block in this declaration, its current selection included.

    A selected blocker at maxAttackers lists no attackerInstanceIds (Player.log
    2026-10-19 gsid 224: Rabbit 484 kept on 468 after a rejected declaration;
    gsid 225: all seven blockers). Read as-is, "nobody can block" (the 07:35:15
    watchdog declared "[No Blocks]" and committed seven blockers). Its options
    are what it blocks plus what this combat's earlier requests listed for it
    (``remembered``: decision_context["blocker_options"], kept by the log
    parser); a selection can be withdrawn or moved like Arena's own UI does.
    """
    out = blocker_allowed_attackers_map(raw_blockers)
    remembered = remembered or {}
    for bid, selection in selected_blocks(raw_blockers).items():
        earlier = remembered.get(bid, remembered.get(str(bid))) or ()
        out[bid] = out.get(bid, set()) | selection | {int(aid) for aid in earlier}
    return out
