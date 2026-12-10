"""When our burn waits and when it goes: the holds, and the release at their end step.

Mono-Red Burn, 2026-10-19 (tactical coaching-improvements.md #80, #136, #137, #139,
#140). b720163 (12:42) added the #80 hold: in our main phase, a non-lethal
instant burn spell that kills nothing came off the menu, to be cast at the
opponent's end step or in response. The holds helped tactically (9 of 11
later killed a creature), but the release never happened: Arena offered five
opponent end-step windows with a held instant castable (56fc394b T7, T9, T11
twice; 59064e41 T2), and all five passed, by the model's choice or through
the outage fallback, which only drops a land or passes outside our main
phase. Instant burn at the face fell from 63% to 12% of casts (3 of 26), the
opponent's life after our fifth turn rose from 7.1 to 10.1, and the record
went 4-7 against 10-6 before.

Everything here is deterministic (no model), so it also decides while the
model is down:

- :func:`end_step_release` (#137): at the opponent's end step with an empty
  stack, the burn to cast with mana that untaps unused otherwise. A kill the
  line search makes with it on our next turn goes first, then the most face
  damage the mana pays for. A spell stays in hand when the best line for our
  next turn needs it (a kill it aims at, or a win), or when it can kill a
  creature the line does not aim it at.
- :func:`hold_overrides` (#80 re-scoped): a main-phase hold does not apply
  when a cast now pumps an attacker this turn, their life is within reach
  over this turn and the next, or we have more mana than the end step can
  spend on the held spells.
- :func:`sweeper_hold` (#136): a sorcery that damages each of their
  creatures, kills nothing now and pumps nothing waits.
- :func:`own_stack_line_waits` (#139): with only our own spell on the stack,
  the best line's sorcery-speed plays that wait for it to resolve.
- :func:`upkeep_holds` (#140): damage-only instants wait for our main phase;
  :func:`combat_holds`: in our combat they wait for their end step unless
  they kill a creature that matters in this combat (633f56bd T7).
- :class:`HoldFates`: logs what became of each hold ("hold-fate: Shock (held
  T4) -> released at end step at face"), so the policy can be measured.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any

logger = logging.getLogger(__name__)

# Damage a spell can deal to the opponent's face (the unkicked amount).
_FACE_RE = re.compile(
    r"deals? (\d+) damage to (?:any target|target player or planeswalker|target player|target opponent"
    r"|each opponent)",
    re.IGNORECASE,
)
# Damage to each of their creatures: Tectonic Hazard, Iroh's Demonstration's first mode.
_SWEEP_RE = re.compile(
    r"deals? \d+ damage to (?:each opponent and )?each creature"
    r"(?: (?:they control|your opponents control|an opponent controls))?",
    re.IGNORECASE,
)
# Anything a spell does besides damage (a damage-only instant has none of it).
_OTHER_EFFECT_RE = re.compile(
    r"\b(?:draw|create|counter target|return|search|exile|destroy|gain control|untap|"
    r"gets? [+-]\d|gains?|discard|sacrifice|copy)\b",
    re.IGNORECASE,
)
_REMINDER_RE = re.compile(r"\([^)]*\)")
_KICKER_LINE_RE = re.compile(r"\bkicker\b[^\n.]*", re.IGNORECASE)


# --- card facts -----------------------------------------------------------------------------------


def _text(card: dict) -> str:
    return _REMINDER_RE.sub(" ", str(card.get("oracle_text") or ""))


def _types(card: dict) -> str:
    types = " ".join(str(t) for t in (card.get("card_types") or card.get("types") or []))
    return f"{types} {card.get('type_line') or ''}".lower()


def _cost(card: dict) -> int:
    from arenamcp.decision_memory import _cmc

    return _cmc(card.get("mana_cost"))


_KICKER_MANA_RE = re.compile(r"\bkicker\s*((?:\{[^}]+\})+)", re.IGNORECASE)


def _full_spell_cost(card: dict) -> int:
    """Base mana cost plus mana kicker cost when present (e.g. Burst Lightning = 5)."""
    from arenamcp.decision_memory import _cmc

    cost = _cost(card)
    match = _KICKER_MANA_RE.search(_text(card))
    return cost + (_cmc(match.group(1)) if match else 0)


def _x_spell(card: dict) -> bool:
    return "{x}" in str(card.get("mana_cost") or "").lower()


def instant_speed(card: dict) -> bool:
    """An instant or a flash card (``mulligan_policy.hand_card``)."""
    from arenamcp.mulligan_policy import hand_card

    try:
        return bool(card.get("type_line") or card.get("card_types")) and hand_card(card).instant_speed
    except Exception:
        return False


def face_damage(card: dict) -> int:
    """The damage this spell can deal to the opponent (unkicked), 0 when it cannot reach them."""
    return max((int(n) for n in _FACE_RE.findall(_text(card))), default=0)


def is_sweeper(card: dict) -> bool:
    """Damage to each of their creatures (Tectonic Hazard)."""
    return bool(_SWEEP_RE.search(_text(card)))


_SWEEP_AMOUNT_RE = re.compile(r"deals? (\d+) damage to (?:each opponent and )?each creature", re.IGNORECASE)


def sweep_chip(card: dict, creatures: int) -> int:
    """The sweep half's chip weight (#228): its damage to each of their creatures times how many
    they control. Chipping their board down is race progress like face damage is — it was invisible
    to the hold math (Tectonic Hazard's 1, Iroh's Demonstration's mode 1), so the holds froze while
    their board escalated. 0 without their creatures (an empty board is #136's face-only waste)."""
    if creatures <= 0:
        return 0
    amount = max((int(n) for n in _SWEEP_AMOUNT_RE.findall(_text(card))), default=0)
    return amount * creatures


def chip_damage(card: dict, state: dict) -> int:
    """Damage one cast of ``card`` deals right now even though it kills nothing (#228): its face
    half plus its sweep half on each of their creatures."""
    creatures = sum(1 for c in _theirs(state) if "creature" in _types(c))
    return face_damage(card) + sweep_chip(card, creatures)


def damage_only(card: dict, state: dict) -> bool:
    """A noncreature spell whose whole effect is damage (Shock, Lightning Strike, Burst Lightning)."""
    from arenamcp.decision_memory import burn_reach

    if "creature" in _types(card) or _x_spell(card):
        return False
    text = _KICKER_LINE_RE.sub(" ", _text(card))
    if _OTHER_EFFECT_RE.search(text):
        return False
    return face_damage(card) > 0 or burn_reach(str(card.get("oracle_text") or ""), card, state) is not None


# --- seats and turn -------------------------------------------------------------------------------


def _local_seat(state: dict) -> Any:
    seat = state.get("local_seat_id")
    if seat is None:
        seat = next(
            (
                p.get("seat_id")
                for p in state.get("players") or []
                if isinstance(p, dict) and p.get("is_local")
            ),
            None,
        )
    return seat


def _controller(card: dict) -> Any:
    return card.get("controller_seat_id") or card.get("owner_seat_id")


def _our_turn(state: dict) -> bool:
    local = _local_seat(state)
    return local is not None and (state.get("turn") or {}).get("active_player") == local


def their_life(state: dict) -> int | None:
    for player in state.get("players") or []:
        if isinstance(player, dict) and not player.get("is_local") and type(player.get("life_total")) is int:
            return player["life_total"]
    return None


def _theirs(state: dict) -> list[dict]:
    local = _local_seat(state)
    return [
        c
        for c in state.get("battlefield") or []
        if isinstance(c, dict) and local is not None and _controller(c) not in (None, local)
    ]


def _ours(state: dict) -> list[dict]:
    local = _local_seat(state)
    return [
        c
        for c in state.get("battlefield") or []
        if isinstance(c, dict) and local is not None and _controller(c) == local
    ]


_PURE_LIFEGAIN_RE = re.compile(
    r"\bgains?\s+(?:\d+|one|two|three|four|five|x)\s+life\b|\bgains?\s+life\s+equal\b",
    re.IGNORECASE,
)
_PURE_LIFEGAIN_DISQUALIFIER_RE = re.compile(
    r"\b(?:draw|draws|create|creates|counter|counters|gets?\s+[+-]|destroy|exile|damage|"
    r"discard|prevent|hexproof|shroud|protection|indestructible|regenerate|"
    r"can['’]t cast|search|put|return|sacrifice|tap (?:target|up to|each|all|an?)|"
    r"untap|lose|loses|if you have \d+ or more life|life total becomes|win the game)\b",
    re.IGNORECASE,
)
_PURE_LAND_SEARCH_RE = re.compile(
    r"search your library for (?:a |an |up to \w+ )?(?:basic )?"
    r"(?:land|plains|island|swamp|mountain|forest)\b",
    re.IGNORECASE,
)
_PURE_LAND_SEARCH_DISQUALIFIER_RE = re.compile(
    r"\b(?:creature|token|damage|destroy|exile|discard|draw|counters?|gets?\s+[+-]|"
    r"hexproof|shroud|protection|indestructible|prevent|can['’]t cast|lose|loses|"
    r"gains?\s+[^.\n]*\blife)\b",
    re.IGNORECASE,
)


def is_benign_stack_entry(entry: dict) -> bool:
    """True for a pure lifegain or pure land-search opposing ABILITY that non-lethal burn should ignore."""
    if not isinstance(entry, dict) or str(entry.get("object_kind") or "").upper() != "ABILITY":
        return False
    text = _text(entry).strip().lower()
    if not text:
        return False
    if _PURE_LIFEGAIN_RE.search(text) and not _PURE_LIFEGAIN_DISQUALIFIER_RE.search(text):
        return True
    if _PURE_LAND_SEARCH_RE.search(text) and not _PURE_LAND_SEARCH_DISQUALIFIER_RE.search(text):
        return True
    return False


def stack_is_ours(state: dict) -> bool:
    """Whether everything on the stack (possibly nothing) is ours."""
    local = _local_seat(state)
    return all(isinstance(entry, dict) and _controller(entry) == local for entry in state.get("stack") or [])


def stack_is_ours_or_benign(state: dict) -> bool:
    """True when every stack entry is ours or a benign opposing ability (pure lifegain/land-fetch)."""
    local = _local_seat(state)
    return all(
        isinstance(entry, dict) and (_controller(entry) == local or is_benign_stack_entry(entry))
        for entry in state.get("stack") or []
    )


def _window(state: dict) -> str:
    from arenamcp.decision_memory import _TURN_STEPS, turn_window

    index = turn_window(state)
    return _TURN_STEPS[index] if index is not None else ""


def _option_card(option: Any, state: dict) -> dict:
    from arenamcp.decision_memory import _source_card

    return _source_card(option, state)


def _casts(decision: Any, state: dict, *, confirmed: bool = False) -> list[tuple[Any, dict]]:
    """(option, card) for the menu's casts: payable (Arena's autotap; ``confirmed`` requires it) and known."""
    found = []
    for option in getattr(decision, "options", ()) or ():
        meta = getattr(option, "meta", None) or {}
        if meta.get("actionType") != "ActionType_Cast":
            continue
        if option.payable is False or (confirmed and option.payable is not True):
            continue
        card = _option_card(option, state)
        if card:
            found.append((option, card))
    return found


# --- cast pumps and reach -------------------------------------------------------------------------


def _pump_bonus(card: dict) -> int:
    """+N power a noncreature cast gives this creature: Slickshot Show-Off's +2, prowess +1."""
    from arenamcp.decision_memory import _CAST_PUMP_RE

    text = f"{_text(card)} {' '.join(map(str, card.get('keywords') or []))}"
    return sum(int(n) for n in _CAST_PUMP_RE.findall(text)) + (
        1 if re.search(r"\bprowess\b", text, re.I) else 0
    )


def _power(card: dict) -> int:
    power = card.get("modified_power")
    power = power if type(power) is int else card.get("power")
    return power if type(power) is int and power > 0 else 0


def _toughness(card: dict) -> int:
    toughness = card.get("modified_toughness")
    toughness = toughness if type(toughness) is int else card.get("toughness")
    return toughness if type(toughness) is int and toughness > 0 else 0


def _normalize_solver_group(
    cards: list[dict],
    used_ids: set[int],
    next_id: int,
    *,
    bonus_fn: Any = None,
    untapped: bool = False,
) -> tuple[list[dict], dict[int, dict], int]:
    """Copy creature dicts with distinct integer ids and resolved P/T for ``combat_solver``."""
    out: list[dict] = []
    by_id: dict[int, dict] = {}
    for card in cards:
        raw_id = card.get("instance_id")
        if type(raw_id) is int and raw_id > 0 and raw_id not in used_ids:
            cid = raw_id
        else:
            while next_id in used_ids:
                next_id += 1
            cid = next_id
            next_id += 1
        used_ids.add(cid)
        pwr = _power(card)
        tgh = _toughness(card)
        if bonus_fn is not None:
            p_add, t_add = bonus_fn(card)
            pwr += p_add
            tgh += t_add
        copy_card = {**card, "instance_id": cid, "power": pwr, "toughness": tgh}
        if untapped:
            copy_card["is_tapped"] = False
        out.append(copy_card)
        by_id[cid] = card
    return out, by_id, next_id


def cast_pumped_attackers(state: dict) -> list[str]:
    """Our creatures a noncreature cast now pumps for an attack still to come this turn.

    Our turn before attackers are declared, creatures that can attack
    (``combat_strategy.able_attackers``) with prowess or "whenever you cast a
    noncreature spell, this creature gets +N/+0", excluding creatures strictly
    stonewalled for zero damage and zero blocker kills by untapped blockers.
    """
    from arenamcp.combat_keywords import attached_combat_limits, is_creature_now
    from arenamcp.combat_solver import optimal_blocks
    from arenamcp.combat_strategy import _CANT_BLOCK, able_attackers
    from arenamcp.decision_memory import _TURN_STEPS, turn_window

    if not _our_turn(state):
        return []
    window = turn_window(state)
    if window is None or window > _TURN_STEPS.index("declareattack"):
        return []
    able = list(able_attackers(state))
    pumped = [c for c in able if _pump_bonus(c)]
    if not pumped:
        return []

    limits = attached_combat_limits(state.get("battlefield") or [])
    untapped_blockers = [
        b
        for b in _theirs(state)
        if is_creature_now(b)
        and not b.get("is_tapped")
        and not b.get("is_phased_out")
        and not _CANT_BLOCK.search(_text(b))
        and not limits.get(b.get("instance_id"), (False, False))[1]
    ]
    if untapped_blockers:
        try:
            used_ids: set[int] = set()
            next_id = 10_000_000

            def _pump_delta(c: dict) -> tuple[int, int]:
                b = _pump_bonus(c)
                if not b:
                    return (0, 0)
                text = f"{_text(c)} {' '.join(map(str, c.get('keywords') or []))}"
                t_add = 1 if re.search(r"\bprowess\b", text, re.I) else 0
                return (b, t_add)

            norm_atk, atk_map, next_id = _normalize_solver_group(
                able, used_ids, next_id, bonus_fn=_pump_delta
            )
            norm_blk, _blk_map, _next_id = _normalize_solver_group(untapped_blockers, used_ids, next_id)
            life = their_life(state)
            plan = optimal_blocks(
                norm_atk,
                norm_blk,
                your_life=max(1, life if life is not None else 20),
                deadline_s=0.05,
                caller="cast_pumped_attackers",
            )
            if plan is not None and plan.damage_through <= 0 and not plan.blockers_lost_ids:
                blocked_ids = {aid for aid in (plan.assignments or {}).values() if aid}
                stonewalled_ids = set(plan.attackers_killed_ids) | blocked_ids
                stonewalled = {id(atk_map[cid]) for cid in stonewalled_ids if cid in atk_map}
                pumped = [c for c in pumped if id(c) not in stonewalled]
        except Exception as error:
            logger.debug("cast_pumped_attackers solver check skipped: %s", error)

    return [str(c.get("name") or c.get("instance_id")) for c in pumped]


def two_turn_reach(state: dict) -> str:
    """Their life within our most damage over this turn and the next (a cheap overestimate), or ''.

    Our turn: the creatures that can still attack this turn, all our creatures
    again next turn, and the face damage of the burn in hand the two turns'
    mana pays for, each spell with the cast pumps of our creatures. A sweeper's
    damage to each of their creatures counts at that weight too (#228): chipping
    their board down is race progress, and it was invisible to the hold math.
    When an eligible blocker has lifelink, net combat life loss is capped via
    ``combat_solver.optimal_blocks`` so a large lifelink wall stops false reach.
    """
    life = their_life(state)
    if life is None or life <= 0 or not _our_turn(state):
        return ""
    from arenamcp.combat_keywords import attached_combat_limits, has_combat_keyword, is_creature_now
    from arenamcp.combat_solver import optimal_blocks
    from arenamcp.combat_strategy import _CANT_BLOCK, able_attackers
    from arenamcp.decision_memory import _TURN_STEPS, mana_available, turn_window

    window = turn_window(state)
    limits = attached_combat_limits(state.get("battlefield") or [])
    creatures = [
        c
        for c in _ours(state)
        if is_creature_now(c)
        and not c.get("is_phased_out")
        and not limits.get(c.get("instance_id"), (False, False))[0]
    ]
    able_now: list[dict] = []
    now = 0
    if window is not None and window <= _TURN_STEPS.index("declareattack"):
        able_now = list(able_attackers(state))
        now = sum(_power(c) for c in able_now)
    later = sum(_power(c) for c in creatures)

    all_blockers = [
        b
        for b in _theirs(state)
        if is_creature_now(b)
        and not b.get("is_phased_out")
        and not _CANT_BLOCK.search(_text(b))
        and not limits.get(b.get("instance_id"), (False, False))[1]
    ]
    untapped_blockers = [b for b in all_blockers if not b.get("is_tapped")]
    if now > 0 and any(has_combat_keyword(b, "lifelink") for b in untapped_blockers):
        try:
            used: set[int] = set()
            norm_a, _amap, nid = _normalize_solver_group(able_now, used, 20_000_000)
            norm_b, _bmap, _nid = _normalize_solver_group(untapped_blockers, used, nid)
            plan_now = optimal_blocks(
                norm_a, norm_b, your_life=life, deadline_s=0.05, caller="two_turn_reach_now"
            )
            if plan_now is not None:
                now = min(now, max(0, plan_now.net_life_lost))
        except Exception as error:
            logger.debug("two_turn_reach now solver check skipped: %s", error)
    if later > 0 and any(has_combat_keyword(b, "lifelink") for b in all_blockers):
        try:
            used = set()
            norm_a, _amap, nid = _normalize_solver_group(creatures, used, 30_000_000)
            norm_b, _bmap, _nid = _normalize_solver_group(all_blockers, used, nid, untapped=True)
            plan_later = optimal_blocks(
                norm_a, norm_b, your_life=life, deadline_s=0.05, caller="two_turn_reach_later"
            )
            if plan_later is not None:
                later = min(later, max(0, plan_later.net_life_lost))
        except Exception as error:
            logger.debug("two_turn_reach later solver check skipped: %s", error)

    per_spell = sum(_pump_bonus(c) for c in creatures)
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    lands = sum(1 for c in _ours(state) if "land" in _types(c))
    budget = mana_available(state) + lands + (1 if any("land" in _types(c) for c in hand) else 0)
    their_creatures = sum(1 for c in _theirs(state) if "creature" in _types(c))
    spells = [
        (_cost(c), face_damage(c) + sweep_chip(c, their_creatures) + per_spell)
        for c in hand
        if "creature" not in _types(c)
        and "land" not in _types(c)
        and not _x_spell(c)
        and (face_damage(c) or sweep_chip(c, their_creatures))
    ]
    best = [0] * (budget + 1)
    for cost, damage in spells:
        for spend in range(budget, cost - 1, -1):
            best[spend] = max(best[spend], best[spend - cost] + damage)
    burn = best[budget] if budget >= 0 else 0
    total = now + later + burn
    if total < life:
        return ""
    return (
        f"up to {total} damage this turn and next (attacks {now} + {later}, burn and cast pumps {burn}) "
        f"against their {life} life"
    )


def planned_mana(decision: Any, state: dict, exclude: set[str]) -> int:
    """Mana this turn's other plays need: the searched line's casts this turn, else the menu's sorcery-speed casts."""
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    try:
        from arenamcp.board_assessment import assess

        assessment = assess(state)
        if assessment is not None and assessment.our_turn and assessment.lookahead:
            need, used = 0, set()
            for name in assessment.lookahead[0].casts:
                if name in exclude:
                    continue
                card = next(
                    (
                        c
                        for c in hand
                        if c.get("name") == name and id(c) not in used and "land" not in _types(c)
                    ),
                    None,
                )
                if card is not None:
                    used.add(id(card))
                    need += _cost(card)
            return need
    except Exception as error:  # the strategic layer never blocks a decision
        logger.debug("planned mana: no assessment (%s)", error)
    return sum(
        _cost(card)
        for option, card in _casts(decision, state)
        if str(card.get("name") or "") not in exclude and not instant_speed(card)
    )


def hold_overrides(decision: Any, state: dict, held: list[tuple[Any, dict]]) -> str:
    """Why the #80 hold does not apply to ``held`` (option, card) in our main phase, or ''.

    - a noncreature cast now pumps an attacker this turn (Slickshot Show-Off's
      +2/+0, prowess): the cast trigger is the value;
    - their life is within reach over this turn and the next
      (:func:`two_turn_reach`): every point of face damage now counts;
    - we have more mana than the end step can spend: the mana left after this
      turn's other plays (:func:`planned_mana`) is more than the held spells
      cost, so casting one now still leaves the rest castable there — when the
      board is creatureless and opponent holds fewer than 2 open lands.
    """
    stack = [entry for entry in (state.get("stack") or []) if isinstance(entry, dict)]
    if stack and _our_turn(state) and not stack_is_ours(state) and stack_is_ours_or_benign(state):
        return ""
    pumped = cast_pumped_attackers(state)
    if pumped:
        return f"a cast now pumps {', '.join(pumped)} for this turn's attack"
    reach = two_turn_reach(state)
    if reach:
        return f"their life is within reach over two turns ({reach})"
    if held:
        from arenamcp.combat_keywords import is_creature_now
        from arenamcp.decision_memory import mana_available

        names = {str(card.get("name") or "") for _option, card in held}
        cost = sum(
            _full_spell_cost(card) for _option, card in {id(card): (o, card) for o, card in held}.values()
        )
        spare = mana_available(state) - planned_mana(decision, state, names)
        opp_has_creatures = any(is_creature_now(c) for c in _theirs(state))
        opp_open_lands = sum(1 for c in _theirs(state) if "land" in _types(c) and not c.get("is_tapped"))
        if spare > cost and not opp_has_creatures and opp_open_lands < 2:
            return (
                f"we have more mana than the end step can spend on them ({spare} left after this turn's "
                f"other plays, {cost} for the held spells)"
            )
    return ""


# The game plan tells us to chip (#228): "Chip with Hazard now", "chip their life with Iroh's
# mode 1 each turn". Match f5169733 T8-T12: GamePlan T11 said "Chip with Hazard now" and the
# hold kept Tectonic Hazard (and both Iroh's Demonstrations) off the menu three turns running —
# the frozen rationale never faced the plan.
_CHIP_WORD_RE = re.compile(r"\bchip(?:s|ping|ped)?\b", re.IGNORECASE)
_CHIP_TEMPORAL_RE = re.compile(r"\b(?:now|this turn|each turn|every turn|main phase|main)\b", re.IGNORECASE)
_CONDITIONAL_LINE_RE = re.compile(r"^(?:if|when|unless|switch|otherwise)\b", re.IGNORECASE)
_NAME_TOKEN_RE = re.compile(r"[a-z]{4,}")


def plan_chip_release(plan_text: str | None, held: list[tuple[Any, dict]]) -> tuple[list[str], str]:
    """((the held cards' names the game plan's chip directive releases), why), or ([], '').

    A chip line naming a held card releases it. When no chip line names a held
    card but an unconditional one demands chipping now / this turn / each turn,
    every held damage spell is that chip. Recomputed against the CURRENT plan
    each window: a hold never outlives the plan that justified it (#228).
    """
    text = str(plan_text or "")
    if not text or not held:
        return [], ""
    chip_lines = [line.strip() for line in text.splitlines() if _CHIP_WORD_RE.search(line)]
    if not chip_lines:
        return [], ""
    named: list[str] = []
    for line in chip_lines:
        low = line.lower()
        for _option, card in held:
            name = str(card.get("name") or "")
            if name and (
                name.lower() in low or any(tok in low for tok in _NAME_TOKEN_RE.findall(name.lower()))
            ):
                named.append(name)
    if not named:
        imperative = [line for line in chip_lines if not _CONDITIONAL_LINE_RE.search(line)]
        if any(_CHIP_TEMPORAL_RE.search(line) for line in imperative):
            named = list(dict.fromkeys(str(card.get("name") or "") for _option, card in held))
    named = [name for name in dict.fromkeys(named) if name]
    if not named:
        return [], ""
    return named, f"the game plan says chip ({chip_lines[0][:120]})"


def line_gain_is_face_only(result: Any, face: int) -> bool:
    """Whether the searched best line beats holding (its best line that casts nothing now) only by
    ``face`` damage to their face: same outcome and timing, our life no higher at any step, and
    their final life at most ``face`` lower (ledger #136: Tectonic Hazard's "[LINE best]" at T1).
    True when holding is the best line itself: a cast rated "~best" then gains nothing over it
    (the held-removal floor, ledger #147, rates holding Hazard above its 1 face damage at T1)."""
    try:
        best = getattr(result, "best", None)
        hold = (getattr(result, "first_action", None) or {}).get(("nocast",))
        if best is None or hold is None or face <= 0:
            return False
        if hold is best:
            return True
        if (hold.cls, hold.timing) != (best.cls, best.timing):
            return False
        if any(ours > held for ours, held in zip(best.lives(), hold.lives(), strict=False)):
            return False

        def opp(line: Any) -> int | None:
            return next(
                (s.opp_life_after for s in reversed(line.steps) if s.opp_life_after is not None), None
            )

        best_opp, hold_opp = opp(best), opp(hold)
        return best_opp is not None and hold_opp is not None and hold_opp - best_opp <= face
    except Exception:  # the strategic layer never blocks a decision
        return False


def sweeper_hold(card: dict, state: dict) -> bool:
    """A sorcery that damages each of their creatures and kills nothing now (ledger #136).

    2026-10-19 13:18:48 (e917434f T1): Tectonic Hazard ("1 damage to each
    opponent and each creature they control") went face into an empty board;
    the line search tied it with Burst Lightning at the face. Held, it killed
    Frantic Scapegoat on T5 and pumped Slickshot Show-Off. The caller checks
    the pumps and the reach (:func:`hold_overrides`'s first two reasons).
    """
    from arenamcp.decision_memory import burn_kills_nothing

    if instant_speed(card) or "creature" in _types(card) or not is_sweeper(card):
        return False
    return burn_kills_nothing(str(card.get("oracle_text") or ""), state, castable=card)


# --- #139: our own spell on the stack -------------------------------------------------------------


@dataclass(frozen=True)
class LineWait:
    """The best line's sorcery-speed casts that wait for our own spell on the stack to resolve."""

    pending: tuple[str, ...]
    casts: tuple[str, ...]
    need: int


def own_stack_line_waits(state: dict, result: Any = None) -> LineWait | None:
    """With only our own spell on the stack in our main phase: the best line's next casts, when all
    of them are sorcery-speed (they wait for it to resolve), and the mana they need; else None.

    2026-10-19 13:28:25 (d9a33232 T4, ledger #139): Boltwave on the stack, the
    line "Hired Claw; then Mountain + Shock (on Jace) + Slickshot Show-Off";
    no option was tagged (tags need an empty stack) and Shock went at a
    3-loyalty Jace, spending the mana the line kept for Hired Claw.
    """
    stack = [entry for entry in state.get("stack") or [] if isinstance(entry, dict)]
    if not stack or not stack_is_ours(state) or not _our_turn(state):
        return None
    if _window(state) not in ("main1", "main2"):
        return None
    if result is None:
        try:
            from arenamcp.board_assessment import assess

            result = getattr(assess(state), "line_search", None)
        except Exception as error:  # the strategic layer never blocks a decision
            logger.debug("own-stack line: no assessment (%s)", error)
            return None
    if result is None or getattr(result, "truncated", True) or getattr(result, "dead_now", False):
        return None
    best = result.best
    step = best.steps[0] if best is not None and best.steps else None
    if step is None or not step.casts:
        return None
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    used: set[int] = set()
    need = 0
    for name in step.casts:
        card = next((c for c in hand if c.get("name") == name and id(c) not in used), None)
        if card is None or instant_speed(card):
            return None  # an instant in the line's first step may go now; an unknown card says nothing
        used.add(id(card))
        need += _cost(card)
    pending = tuple(str(entry.get("name") or "spell") for entry in stack)
    return LineWait(pending, tuple(step.casts), need)


def own_stack_holds(decision: Any, state: dict, wait: LineWait) -> list[tuple[Any, dict]]:
    """Instant casts that would leave ``wait``'s plays unpaid (not one of them, too dear for the rest)."""
    from arenamcp.decision_memory import mana_available

    mana = mana_available(state)
    return [
        (option, card)
        for option, card in _casts(decision, state)
        if instant_speed(card)
        and str(card.get("name") or "") not in wait.casts
        and mana - _cost(card) < wait.need
    ]


# --- #140: our upkeep and draw step ---------------------------------------------------------------


def upkeep_holds(decision: Any, state: dict) -> list[tuple[Any, dict]]:
    """Damage-only instants on the menu in our upkeep or draw step with nothing of theirs on the stack.

    2026-10-19 13:28:47 (d9a33232 T6, ledger #140): Shock in our upkeep (at a
    Jace with 2 loyalty), with two Mountains untapped; in main 1 the Mountain
    came down, Slickshot Show-Off was cast and Hired Claw was stranded for
    want of the mana Shock took, and Slickshot's +2/+0 from Shock was lost.
    Cast in main 1 it does the same, after the land drop and our creatures.
    """
    if not _our_turn(state) or _window(state) not in ("upkeep", "draw") or not stack_is_ours_or_benign(state):
        return []
    return [
        (option, card)
        for option, card in _casts(decision, state)
        if instant_speed(card) and damage_only(card, state)
    ]


_COMBAT_STEPS = (
    "begincombat",
    "declareattack",
    "declareblock",
    "firststrikedamage",
    "combatdamage",
    "endcombat",
)


def combat_kills(card: dict, state: dict) -> list[str]:
    """Their creatures that matter in this combat of ours which ``card``'s damage may kill now.

    Before blocks (beginning of combat, declare attackers) an untapped creature
    of theirs that could block; once blocks are declared, a creature blocking
    us (combat damage counts toward it, ``decision_memory._damage_may_kill``).
    Its ward is paid within our mana.
    """
    from arenamcp.decision_memory import _damage_may_kill, _reachable, burn_reach, mana_available

    burn = burn_reach(str(card.get("oracle_text") or ""), card, state)
    if burn is None or not burn.creatures:
        return []
    before_blocks = _window(state) in ("begincombat", "declareattack")
    mana = mana_available(state)
    found = []
    for creature in _theirs(state):
        if "creature" not in _types(creature):
            continue
        matters = not creature.get("is_tapped") if before_blocks else bool(creature.get("is_blocking"))
        if matters and any(
            _damage_may_kill(creature, damage) for damage in _reachable(burn, creature, state, mana)
        ):
            found.append(str(creature.get("name") or creature.get("instance_id")))
    return found


_COMBAT_OR_ATTACK_TRIGGER_RE = re.compile(
    r"\bwhenever\b[^.\n]*\battack(?:s|ed|ing)?\b"
    r"|\bat the beginning of (?:each )?combat\b"
    r"|\b(?:exert|mentor|training|battalion|annihilator|melee|myriad|mobilize|enlist|boast)\b",
    re.IGNORECASE,
)
_BURN_WINDOW_THREAT_RE = re.compile(
    r"\bgains?\b[^.\n]*\blife\b|\blifelink\b|\blife total becomes\b"
    r"|\b(?:hexproof|shroud|protection from|indestructible|regenerate)\b"
    r"|\bprevent (?:all|that|the next)\b[^.\n]*\bdamage\b|\bdamage can['’]t be dealt\b"
    r"|\bdiscards?\b"
    r"|\bexiles?\s+[^.\n]*\bfrom\s+(?:it|(?:their|that player'?s?|your) hand)\b"
    r"|\b(?:reveals?\s+(?:their|his or her|your)\s+hand|looks?\s+at\s+[^.\n]*?\bhand)\b"
    r"|\bcan['’]t cast spells\b|\bcan['’]t play\b[^.\n]*\bspells\b"
    r"|\bgets? [+-](?:\d+|x)/\+(?:[1-9]\d*|x)\b|\b\+\d+/\+\d+ counters?\b",
    re.IGNORECASE,
)


def _has_combat_or_attack_trigger(card: dict) -> bool:
    """Whether ``card`` has an attack or beginning-of-combat trigger."""
    keywords = " ".join(str(k) for k in (card.get("keywords") or []) if k)
    return bool(_COMBAT_OR_ATTACK_TRIGGER_RE.search(f"{_text(card)} {keywords}"))


def _able_to_attack_with_combat_trigger(card: dict, limits: dict, current_turn: Any) -> bool:
    """True when an opposing creature can legally attack this turn and triggers on combat/attack."""
    from arenamcp.combat_keywords import has_combat_keyword, is_creature_now

    if not ("creature" in _types(card) or is_creature_now(card)):
        return False
    if card.get("is_tapped") or has_combat_keyword(card, "defender"):
        return False
    if limits.get(card.get("instance_id"), (False, False))[0]:
        return False
    if (
        type(current_turn) is int
        and card.get("turn_entered_battlefield") == current_turn
        and not has_combat_keyword(card, "haste")
    ):
        return False
    return _has_combat_or_attack_trigger(card)


def _stack_threatens_burn_window(state: dict) -> bool:
    """Whether anything opposing on the stack threatens life gain, protection, prevention, or discard."""
    local = _local_seat(state)
    for entry in state.get("stack") or []:
        if not isinstance(entry, dict):
            continue
        if local is not None and _controller(entry) == local:
            continue
        if is_benign_stack_entry(entry):
            continue
        if _BURN_WINDOW_THREAT_RE.search(_text(entry)):
            return True
    return False


def opponent_early_window_holds(decision: Any, state: dict) -> list[tuple[Any, dict]]:
    """Damage-only instant burn on the opponent's turn before Declare Attackers waits.

    In their upkeep, draw, or main 1 with zero opposing creatures, or in
    begin-combat when no able attacker has a combat/attack trigger, firing
    burn early discards targeting flexibility unless the stack threatens
    life gain, protection, damage prevention, discard, or cast lockouts.
    """
    local = _local_seat(state)
    active = (state.get("turn") or {}).get("active_player")
    if local is None or active is None or active == local:
        return []
    window = _window(state)
    if window not in ("upkeep", "draw", "main1", "begincombat"):
        return []
    if _stack_threatens_burn_window(state):
        return []
    theirs = _theirs(state)
    if window in ("upkeep", "draw", "main1"):
        from arenamcp.combat_keywords import is_creature_now

        if any("creature" in _types(c) or is_creature_now(c) for c in theirs):
            return []
    else:
        from arenamcp.combat_keywords import attached_combat_limits

        limits = attached_combat_limits(state.get("battlefield") or [])
        current_turn = (state.get("turn") or {}).get("turn_number")
        if any(_able_to_attack_with_combat_trigger(c, limits, current_turn) for c in theirs):
            return []
    return [
        (option, card)
        for option, card in _casts(decision, state)
        if instant_speed(card) and damage_only(card, state)
    ]


def combat_holds(decision: Any, state: dict) -> list[tuple[Any, dict]]:
    """Damage-only instants on the menu in our own combat that kill nothing that matters in it.

    2026-10-19 13:59:03 (633f56bd T7, ledger #140): Lightning Strike, held at
    13:58:33 for their end step, went to the face in our declare-blockers step
    (tagged "-7 vs best"; the line kept it for Leonin Vanguard). In combat it
    goes now only to kill a blocker (or a creature that could block, before
    blocks) or when it is lethal (the caller's check); nothing threatening of
    theirs is on the stack.
    """
    if not _our_turn(state) or _window(state) not in _COMBAT_STEPS or not stack_is_ours_or_benign(state):
        return []
    return [
        (option, card)
        for option, card in _casts(decision, state)
        if instant_speed(card) and damage_only(card, state) and not combat_kills(card, state)
    ]


def combat_face_reach(state: dict, holds: list[tuple[Any, dict]]) -> int:
    """Face damage this combat at most: our attacking creatures, the held burn, and its cast pumps on them."""
    attacking = [c for c in _ours(state) if "creature" in _types(c) and c.get("is_attacking")]
    pumps = sum(_pump_bonus(c) for c in attacking) * len(holds)
    return sum(_power(c) for c in attacking) + pumps + sum(face_damage(card) for _option, card in holds)


# --- #137: the release at their end step ----------------------------------------------------------


@dataclass(frozen=True)
class Release:
    """One held spell to cast now, and where."""

    option_id: str
    name: str
    target: str  # "opponent", or the name of the creature / planeswalker it kills
    target_id: int
    damage: int
    why: str
    kick: bool = False


@dataclass
class EndStepPlan:
    pick: Release | None
    kept: list[tuple[str, str, str]] = field(default_factory=list)  # (option id, card, why)
    face_total: int = 0


def _kills_now(burn: Any, victim: dict, state: dict, mana: int) -> bool:
    """The spell's unkicked damage, its ward paid, kills this creature or planeswalker now."""
    from arenamcp.combat_strategy import loyalty
    from arenamcp.decision_memory import ward_tax
    from arenamcp.play_safety import lethal_damage

    plain_cost, plain = burn.variants[0]
    if plain_cost + ward_tax(victim, state) > mana:
        return False
    types = _types(victim)
    needs = []
    if "creature" in types and burn.creatures:
        needs.append(lethal_damage(victim))
    if "planeswalker" in types and burn.walkers:
        needs.append(loyalty(victim))
    return any(need is not None and plain >= need for need in needs)


def _most_face(options: list[tuple[Any, dict, int]], mana: int) -> list[tuple[Any, dict, int]]:
    """The spells that deal the most face damage together within ``mana`` (fewest mana on a tie)."""
    best: tuple[tuple[int, int], list] = ((0, 0), [])
    for size in range(1, len(options) + 1):
        for subset in combinations(options, size):
            spent = sum(_cost(card) for _option, card, _damage in subset)
            if spent > mana:
                continue
            key = (sum(damage for _o, _c, damage in subset), -spent)
            if key > best[0]:
                best = (key, list(subset))
    return best[1]


_KICKER_MANA_LINE_RE = re.compile(r"\bkicker\s+((?:\{[^}]+\})+)", re.IGNORECASE)
_GENERIC_PIP_RE = re.compile(r"^\{o?\d+\}$", re.IGNORECASE)
_KICKED_FACE_DMG_RE = re.compile(
    r"\bif this spell was kicked\b[^.;\n]*?\bdeals?\s+(\d+)\s+damage"
    r"(?:\s+to\s+(?:any target|target player or planeswalker|target player|target opponent|each opponent))?"
    r"\s+instead\b",
    re.IGNORECASE,
)


def _kicked_face_variant(card: dict, mana: int, base_face: int) -> tuple[int, int] | None:
    """Return ``(total_cost, kicked_damage)`` for a generic-kicker face-burn spell when affordable.

    Only explicit ``Kicker {N}`` (generic mana only, so Arena's ``payable=True``
    on the base cast already proves colored pips) paired with an explicit
    ``if this spell was kicked ... deals N damage instead`` clause qualifies.
    Non-kicker conditional ``instead`` spells (Galvanic Blast, Slaying Fire,
    Brimstone Volley) and colored kickers whose extra pips aren't verified here
    are excluded.
    """
    if base_face <= 0:
        return None
    oracle = _text(card)
    kicker_match = _KICKER_MANA_LINE_RE.search(oracle)
    if kicker_match is None:
        return None
    symbols = re.findall(r"\{[^}]+\}", kicker_match.group(1))
    if not symbols or not all(_GENERIC_PIP_RE.match(sym) for sym in symbols):
        return None
    kicked_dmgs = [int(n) for n in _KICKED_FACE_DMG_RE.findall(oracle)]
    if not kicked_dmgs:
        return None
    kicked_dmg = max(kicked_dmgs)
    if kicked_dmg <= base_face:
        return None
    from arenamcp.decision_memory import _cmc

    total_cost = _cost(card) + _cmc(kicker_match.group(1))
    if total_cost > mana:
        return None
    return (total_cost, kicked_dmg)


def _most_face_with_kicker(
    options: list[tuple[Any, dict, int]], mana: int
) -> list[tuple[Any, dict, int, int, bool]]:
    """Like :func:`_most_face`, including affordable generic-kicker face-burn variants.

    Uses O(n * mana) 0/1 multiple-choice knapsack DP so large hands never blow up.
    Returns ``[(option, card, cost_used, damage, kicked), ...]``.
    """
    # dp[spent] = (total_dmg, picked)
    dp: dict[int, tuple[int, list[tuple[Any, dict, int, int, bool]]]] = {0: (0, [])}
    for option, card, face in options:
        variants: list[tuple[int, int, bool]] = [(_cost(card), face, False)]
        kicked = _kicked_face_variant(card, mana, face)
        if kicked is not None:
            variants.append((kicked[0], kicked[1], True))
        next_dp = dict(dp)
        for spent, (dmg_so_far, picked) in dp.items():
            for need, dmg, is_kicked in variants:
                new_spent = spent + need
                if new_spent > mana:
                    continue
                new_dmg = dmg_so_far + dmg
                prev = next_dp.get(new_spent)
                if prev is None or new_dmg > prev[0]:
                    next_dp[new_spent] = (new_dmg, [*picked, (option, card, need, dmg, is_kicked)])
        dp = next_dp

    best_key = (0, 0)
    best_picked: list[tuple[Any, dict, int, int, bool]] = []
    for spent, (total_dmg, picked) in dp.items():
        if not picked:
            continue
        key = (total_dmg, -spent)
        if key > best_key:
            best_key = key
            best_picked = picked
    return best_picked


def end_step_release(decision: Any, state: dict) -> EndStepPlan | None:
    """At the opponent's end step (or cleanup) with an empty stack: our burn to cast now, or None.

    The mana untaps unused at our untap step, so held burn goes now, one cast
    per window (Arena gives another window after it resolves):

    1. a spell the searched best line for our next turn aims at a creature or
       planeswalker it kills now, at that target (the same kill, with free mana);
    2. else the face damage the mana pays for: the subset dealing the most,
       its most expensive spell first.

    A spell stays in hand when the best line needs it on our next turn (aimed
    at something it does not kill alone now, or in a line that wins then), or
    when it can kill a creature or planeswalker the line does not aim it at.
    Their face damage that is lethal now overrides every keep. A cast pump on
    our turn is no reason to keep it: the line search does not value the pump
    (ledger #94), and a spell kept for one would wait at every end step while
    the pumped creature lives. Casts need Arena's autotap (payable); X spells
    and creatures never go. None outside this window.
    """
    if getattr(decision, "request_type", "") != "ActionsAvailable":
        return None
    local = _local_seat(state)
    if local is None or _our_turn(state) or (state.get("turn") or {}).get("active_player") is None:
        return None
    if _window(state) not in ("end", "cleanup") or state.get("stack"):
        return None
    life = their_life(state)
    if life is None:
        return None
    from arenamcp.decision_memory import burn_kills_nothing, burn_reach, mana_available

    candidates = []
    for option, card in _casts(decision, state, confirmed=True):
        if _x_spell(card) or "creature" in _types(card) or not instant_speed(card):
            continue
        oracle = str(card.get("oracle_text") or "")
        burn = burn_reach(oracle, card, state, check_kicker=False)
        face = face_damage(card)
        if face or burn is not None:
            candidates.append((option, card, str(card.get("name") or option.label), face, burn))
    if not candidates:
        return None
    mana = mana_available(state)
    lethal = _most_face_with_kicker([(o, c, f) for o, c, _n, f, _b in candidates if f], mana)
    if lethal and sum(d for _o, _c, _u, d, _k in lethal) >= life:
        total = sum(d for _o, _c, _u, d, _k in lethal)
        option, card, _used, damage, kick = max(lethal, key=lambda item: (item[2], item[3]))
        name = str(card.get("name") or option.label)
        why = f"{total} face damage now is lethal (they are at {life})"
        return EndStepPlan(Release(option.option_id, name, "opponent", 0, damage, why, kick=kick), [], total)

    step, best = None, None
    try:
        from arenamcp.board_assessment import assess
        from arenamcp.line_search_moves import WIN

        result = getattr(assess(state), "line_search", None)
        if result is not None and not result.truncated and not result.dead_now:
            best = result.best
            step = best.steps[0] if best is not None and best.steps else None
            win_next = best is not None and best.cls == WIN and best.win_at == 1
        else:
            win_next = False
    except Exception as error:  # the strategic layer never blocks a decision
        logger.debug("end-step release: no line search (%s)", error)
        win_next = False
    casts = list(step.casts) if step is not None else []
    targets = dict(step.targets) if step is not None else {}
    removal: list[tuple[int, Release]] = []
    face_options: list[tuple[Any, dict, int]] = []
    kept: list[tuple[str, str, str]] = []
    for option, card, name, face, burn in candidates:
        aimed = targets.get(name) if name in casts else None
        if aimed and aimed != "opponent":
            victims = [c for c in _theirs(state) if c.get("name") == aimed]
            killed = [v for v in victims if burn is not None and _kills_now(burn, v, state, mana)]
            if killed:
                victim = max(killed, key=lambda v: (_power(v), -int(v.get("instance_id") or 0)))
                removal.append(
                    (
                        _power(victim),
                        Release(
                            option.option_id,
                            name,
                            aimed,
                            int(victim.get("instance_id") or 0),
                            burn.variants[0][1],
                            f"the searched line kills {aimed} with it on our next turn; it dies to it now, "
                            "with mana that untaps unused otherwise",
                        ),
                    )
                )
            else:
                kept.append(
                    (option.option_id, name, f"the searched line aims it at {aimed} on our next turn")
                )
            continue
        if win_next and name in casts:
            kept.append((option.option_id, name, "the searched line wins on our next turn with it"))
            continue
        if burn is not None and not burn_kills_nothing(
            str(card.get("oracle_text") or ""), state, castable=card
        ):
            kept.append(
                (
                    option.option_id,
                    name,
                    "it can kill a creature or planeswalker of theirs now, which the line does not aim it at",
                )
            )
            continue
        if not face:
            continue  # removal-only burn with nothing to kill: nothing to cast it at
        face_options.append((option, card, face))
    if removal:
        _power_of, pick = max(removal, key=lambda item: item[0])
        return EndStepPlan(pick, kept)
    chosen = _most_face(face_options, mana)
    if not chosen:
        return EndStepPlan(None, kept)
    option, card, damage = max(chosen, key=lambda item: (_cost(item[1]), item[2]))
    total = sum(f for _o, _c, f in chosen)
    name = str(card.get("name") or option.label)
    why = (
        f"burn held for this window goes at their face ({total} damage this end step, they are at {life}); "
        "the mana untaps unused otherwise"
    )
    return EndStepPlan(Release(option.option_id, name, "opponent", 0, damage, why), kept, total)


# --- each hold's fate -----------------------------------------------------------------------------


@dataclass
class _Held:
    name: str
    turn: int
    why: str


class HoldFates:
    """What became of each held burn spell, logged as 'hold-fate: <card> (held T<n>) -> <fate>'.

    Fates: "released at end step at face", "used as removal on <X>" (at the
    end step or later), "cast at face on T<n>", "kept at their end step: <why>"
    (the release chose to keep it), and "stranded" (our next turn began with it
    still in hand, unreleased). One record per card name; a new game drops the
    old records as stranded.
    """

    def __init__(self) -> None:
        self._held: dict[str, _Held] = {}
        self._pending: tuple[str, bool, str] | None = None  # (card, released, window) awaiting its target
        self._turn: int | None = None

    @staticmethod
    def _turn_of(state: dict) -> int:
        try:
            return int((state.get("turn") or {}).get("turn_number") or 0)
        except (TypeError, ValueError):
            return 0

    def _resolve(self, name: str, fate: str) -> None:
        held = self._held.pop(name, None)
        if held is not None:
            logger.info("hold-fate: %s (held T%d: %s) -> %s", name, held.turn, held.why, fate)

    def tick(self, state: dict) -> None:
        """A new game, or our turn after the one we held on: what is still held was stranded."""
        turn = self._turn_of(state)
        if self._turn is not None and turn and turn < self._turn:
            for name in list(self._held):
                self._resolve(name, "stranded (the game ended with it in hand)")
            self._pending = None
        self._turn = turn or self._turn
        if not _our_turn(state):
            return
        for name, held in list(self._held.items()):
            if turn > held.turn + 1:
                self._resolve(name, f"stranded (our turn {turn} began with it unreleased)")

    def held(self, state: dict, names: list[str], why: str) -> None:
        turn = self._turn_of(state)
        for name in names:
            known = self._held.get(name)
            if known is None or known.turn != turn:
                self._held[name] = _Held(name, turn, why)

    def kept(self, name: str, why: str) -> None:
        self._resolve(name, f"kept at their end step: {why}")

    def observe(self, decision: Any, state: dict, chosen: list[str], *, released: str = "") -> None:
        """Follow a decision: a held card cast now, and the target its target step chose."""
        try:
            self._observe(decision, state, chosen, released)
        except Exception as error:  # the log never blocks a decision
            logger.debug("hold fates skipped: %s", error)

    def _observe(self, decision: Any, state: dict, chosen: list[str], released: str) -> None:
        self.tick(state)
        request = str(getattr(decision, "request_type", "") or "")
        turn = self._turn_of(state)
        if request == "SelectTargets" and self._pending is not None:
            name, release, window = self._pending
            if str(getattr(decision, "source_label", "") or "").strip().casefold() == name.casefold():
                self._pending = None
                self._resolve(name, self._target_fate(state, chosen, release, window, turn))
                return
        if self._pending is not None:
            name, release, window = self._pending
            self._pending = None
            self._resolve(name, f"cast on T{turn} ({window})")
        if request != "ActionsAvailable" or len(chosen or []) != 1:
            return
        option = decision.find(chosen[0])
        meta = (option.meta if option is not None else None) or {}
        if meta.get("actionType") != "ActionType_Cast":
            return
        name = str(_option_card(option, state).get("name") or "")
        if name in self._held:
            window = ("their " if not _our_turn(state) else "our ") + (_window(state) or "turn")
            self._pending = (name, name == released, window)

    @staticmethod
    def _target_fate(state: dict, chosen: list[str], release: bool, window: str, turn: int) -> str:
        seats = {p.get("seat_id") for p in state.get("players") or [] if isinstance(p, dict)}
        local = _local_seat(state)
        by_id = {c.get("instance_id"): c for c in state.get("battlefield") or []}
        for option_id in chosen or []:
            if not str(option_id).startswith("tgt:"):
                continue
            try:
                target = int(str(option_id)[4:])
            except ValueError:
                continue
            if target in seats and target != local:
                return "released at end step at face" if release else f"cast at face on T{turn} ({window})"
            card = by_id.get(target)
            if card is not None and _controller(card) != local:
                where = "at end step" if release else f"on T{turn} ({window})"
                return f"used as removal on {card.get('name') or target} {where}"
        return f"cast on T{turn} ({window}) at {', '.join(map(str, chosen or [])) or 'no target'}"


__all__ = [
    "EndStepPlan",
    "HoldFates",
    "LineWait",
    "Release",
    "cast_pumped_attackers",
    "combat_face_reach",
    "combat_holds",
    "combat_kills",
    "damage_only",
    "end_step_release",
    "face_damage",
    "hold_overrides",
    "instant_speed",
    "is_benign_stack_entry",
    "is_sweeper",
    "line_gain_is_face_only",
    "opponent_early_window_holds",
    "own_stack_holds",
    "own_stack_line_waits",
    "planned_mana",
    "stack_is_ours",
    "stack_is_ours_or_benign",
    "sweeper_hold",
    "their_life",
    "two_turn_reach",
    "upkeep_holds",
]
