"""Evaluate repeated global-damage modes, symmetrical resets, and multi-land sacrifice choices."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from arenamcp.combat_keywords import is_creature_now
from arenamcp.damage_decisions import hit_reward
from arenamcp.land_mana import basic_types, land_colors
from arenamcp.loyalty_removal import _POWER_DRAW, RemovalLine, _draw_fodder, _enough_library
from arenamcp.mana import get_local_seat_id
from arenamcp.play_safety import _damage_protected, find_source, lethal_damage
from arenamcp.rules_engine import _normalize_mana_symbols
from arenamcp.ward import attached_to, ward_of

_SWEEP = re.compile(r"\bdeals (\d+) damage to each creature\.", re.I)
_FACE = re.compile(r"\bdeals (\d+) damage to each opponent\.", re.I)
_BALANCE_RE = re.compile(
    r"each player chooses a number of lands they control equal to the number of lands controlled by the player who controls the fewest,\s*then sacrifices the rest",
    re.I,
)
_CATACLYSM_RE = re.compile(
    r"each player chooses from among the permanents they control an artifact,\s*a creature,\s*an enchantment,\s*and a land,\s*then sacrifices the rest",
    re.I,
)
_POX_RE = re.compile(
    r"each player [^.\n]*discards [^.\n]*sacrifices a creature[^.\n]*sacrifices a land",
    re.I,
)
_MULTI_MANA_LAND_RE = re.compile(
    r"add (?:\{[WUBRGC]\}\{[WUBRGC]\}|two mana|three mana|one mana of any color for each|(?:\{[WUBRGC]\}) for each)",
    re.I,
)
_DOMAIN_RE = re.compile(r"\bdomain\b|for each basic land type among lands you control", re.I)
_TAP_ABILITY_RE = re.compile(r"(?:^|\n)\s*\{T\}(?:[^:\n]*)?:\s*(?!add\b)", re.I)


def _card_type_text(card: dict[str, Any]) -> str:
    tl = str(card.get("type_line") or "")
    ct = " ".join(str(t).removeprefix("CardType_") for t in (card.get("card_types") or ()))
    st = " ".join(str(s).removeprefix("SuperType_") for s in (card.get("supertypes") or ()))
    return f"{tl} {ct} {st}".lower()


def _bodies(state):
    return [c for c in state.get("battlefield") or [] if is_creature_now(c) and not c.get("is_phased_out")]


def _dies(c, damage):
    need = lethal_damage(c)
    return need is not None and need <= damage and not _damage_protected(c, targeted=False)


def _opponent_life(state, local):
    return next(
        (p.get("life_total") for p in state.get("players") or [] if p.get("seat_id") not in (None, local)),
        None,
    )


def repeat_sweep(decision, state, chosen):
    """Swap redundant face modes for additional kills, without sacrificing an additional friendly body."""
    if not 1 < decision.min_select == decision.max_select <= 5 or not decision.selection_is_valid(chosen):
        return None
    labels = [(o.option_id, o.label) for o in decision.options if o.meta.get("repeatedSelectAllowed")]
    sweep = [
        (oid, int(m[1]))
        for oid, label in labels
        if (m := _SWEEP.search(label)) and label.rstrip().endswith(m[0])
    ]
    face = [
        (oid, int(m[1]))
        for oid, label in labels
        if (m := _FACE.search(label)) and label.rstrip().endswith(m[0])
    ]
    if len(sweep) != 1 or len(face) != 1:
        return None
    (sid, amount), (fid, face_dmg) = sweep[0], face[0]
    if sid not in chosen or fid not in chosen or set(chosen) - {sid, fid}:
        return None
    local = get_local_seat_id(state)
    life = _opponent_life(state, local)
    if local is None or life is None or life <= face_dmg * chosen.count(fid):
        return None
    base = chosen.count(sid) * amount
    board = _bodies(state)
    if any(hit_reward(c) for c in board if c.get("controller_seat_id") != local):
        return None
    best = None
    most_kills = 0
    for more in range(1, chosen.count(fid) + 1):
        dmg = base + more * amount
        extra = [c for c in board if _dies(c, dmg) and not _dies(c, base)]
        if any(c.get("controller_seat_id") in (None, local) for c in extra):
            break
        if extra and len(extra) > most_kills:
            # Preserve all unneeded face damage.
            ids = [sid] * (chosen.count(sid) + more) + [fid] * (chosen.count(fid) - more)
            if decision.selection_is_valid(ids):
                most_kills = len(extra)
                best = (
                    ids,
                    f"Use {dmg} damage on each creature; {base} misses {', '.join(c['name'] for c in extra)}. No additional friendly creature dies.",
                )
    return best


def before_selected_sweep(decision, state, chosen, reason=""):
    """Sequence an offered power-sacrifice before a chosen sweeper if it completes an extra kill and draw."""
    from arenamcp.combat_strategy import loyalty

    local = get_local_seat_id(state)
    if (
        local is None
        or state.get("stack")
        or (state.get("turn") or {}).get("active_player") != local
        or len(chosen) != 1
    ):
        return None
    cast = decision.find(chosen[0])
    if not cast or cast.meta.get("actionType") != "ActionType_Cast" or cast.payable is False:
        return None
    text = re.sub(r"<[^>]+>", "", find_source(state, cast.meta).get("oracle_text") or "")
    match = _SWEEP.search(text)
    if not match:
        return None
    count = _repeat_count(text)
    if not count:
        return None
    if count > 1 and not re.search(
        r"damage (?:to )?each creature|\bsweep(?:s|ing|er)?\b|(?:clear|wipe)(?:s|ing)? (?:their|the) board",
        str(reason),
        re.I,
    ):
        return None  # The same card can be cast solely for a different mode.
    dmg = int(match[1]) * count
    board = _bodies(state)
    life = _opponent_life(state, local)
    if life is None or (face := _FACE.search(text)) and life <= int(face[1]) * count:
        return None
    for o in decision.options:
        ability = _POWER_DRAW.search(o.label)
        if not ability or o.meta.get("actionType") != "ActionType_Activate" or o.payable is False:
            continue
        walker = find_source(state, o.meta)
        if walker.get("controller_seat_id") != local or (loyalty(walker) or 0) < int(ability[1]):
            continue
        for food in board:
            if (
                not _draw_fodder(food, local, ability[2])
                or not _dies(food, dmg)
                or not _enough_library(state, food["power"])
            ):
                continue
            for enemy in sorted(board, key=lambda c: c.get("power") or 0, reverse=True):
                if (
                    enemy.get("controller_seat_id") in (None, local)
                    or hit_reward(enemy)
                    or _damage_protected(enemy, targeted=True)
                    or ward_of(enemy, attached_to(enemy, state["battlefield"]))
                ):
                    continue
                spends_walker = loyalty(walker) == int(ability[1])
                if spends_walker and not (
                    re.search(r"\b(?:when|whenever)\b[^.]*\battacks?\b", enemy.get("oracle_text") or "", re.I)
                    and any(
                        c is not enemy
                        and c.get("controller_seat_id") == enemy.get("controller_seat_id")
                        and _dies(c, dmg)
                        for c in board
                    )
                ):
                    continue
                if (
                    (need := lethal_damage(enemy)) is not None
                    and dmg < need <= dmg + food["power"]
                    and life > food["power"]
                ):
                    why = (
                        f"Before sweeping, sacrifice {food['name']} to {walker['name']} for {food['power']} damage "
                        f"to {enemy['name']} and draw {food['power']} {'card' if food['power'] == 1 else 'cards'}. The planned sweep would kill {food['name']}; "
                        f"{dmg} damage then finishes {enemy['name']} if both effects resolve."
                    )
                    if spends_walker:
                        why += " This uses its last loyalty to remove their attack engine."
                    return o.option_id, RemovalLine(
                        walker["name"], food["instance_id"], enemy["instance_id"], why
                    )
    return None


def sweep_plan_note(state):
    """Show the global damage threshold to the planner before it spends a doomed body."""
    board = _bodies(state)
    local = get_local_seat_id(state)
    if local is None:
        return ""
    for c in state.get("hand") or []:
        text = re.sub(r"<[^>]+>", "", c.get("oracle_text") or "")
        match = _SWEEP.search(text)
        if not match:
            continue
        count = _repeat_count(text)
        if not count:
            continue
        damage = count * int(match[1])
        ours = [x["name"] for x in board if x.get("controller_seat_id") == local and _dies(x, damage)]
        theirs = [
            x["name"] for x in board if x.get("controller_seat_id") not in (local, None) and _dies(x, damage)
        ]
        if ours or theirs:
            return (
                f"{c['name']}: {count} global damage mode(s) deal {damage} to each creature. "
                f"Ours that die: {', '.join(ours) or 'none'}; theirs: {', '.join(theirs) or 'none'}. "
                "Compare using a creature that would die for a legal sacrifice ability first; "
                "marked damage can finish a larger creature in the sweep."
            )
    return symmetrical_reset_note(state)


def _repeat_count(text):
    repeat = re.match(r"Choose (two|three)\. You may choose the same mode more than once\.", text, re.I)
    if repeat:
        return {"two": 2, "three": 3}[repeat[1].lower()]
    return int(
        not re.search(r"\bchoose\b", text, re.I)
        and len(text.strip().splitlines()) == 1
        and bool((match := _SWEEP.search(text)) and match.end() == len(text.strip()))
    )


def fallback_sweep(decision, state):
    """Rate known repeatable damage modes if no non-damage mode has an opposing target."""
    local = get_local_seat_id(state)
    life = _opponent_life(state, local)
    count = decision.min_select
    if local is None or not isinstance(life, int) or not 1 < count == decision.max_select <= 5:
        return None
    artifacts = []
    sweep = face = None
    for o in decision.options:
        if not o.meta.get("repeatedSelectAllowed"):
            return None
        if (m := _SWEEP.search(o.label)) and o.label.endswith(m[0]):
            sweep = o.option_id, int(m[1])
        elif (m := _FACE.search(o.label)) and o.label.endswith(m[0]):
            face = o.option_id, int(m[1])
        elif o.label.endswith("Destroy target artifact."):
            artifacts = [
                c
                for c in state.get("battlefield") or []
                if "artifact" in _card_type_text(c) and c.get("controller_seat_id") != local
            ]
        else:
            return None
    if not sweep or not face:
        return None
    board = _bodies(state)
    best = None
    for n in range(count + 1):
        ids = [sweep[0]] * n + [face[0]] * (count - n)
        if not decision.selection_is_valid(ids):
            continue
        dmg, burn = n * sweep[1], (count - n) * face[1]
        dead = [c for c in board if _dies(c, dmg)]
        value = sum(
            (1 if c.get("controller_seat_id") not in (None, local) else -1)
            * (2 + max(0, c.get("power") or 0))
            for c in dead
        )
        if dmg and any(hit_reward(c) and c.get("controller_seat_id") != local for c in board):
            continue
        score = (burn >= life, value, burn)
        if best is None or score > best[0]:
            best = (
                score,
                ids,
                f"{dmg} damage to each creature ({', '.join(c['name'] for c in dead) or 'none'} die), {burn} to the opponent",
            )
    if (
        best
        and best[0][0] is False
        and any(not _dies(c, best[1].count(sweep[0]) * sweep[1]) for c in artifacts)
    ):
        return None  # An artifact mode has independent value; defer to the normal chooser.
    return best[1:] if best else None


@dataclass(frozen=True)
class SymmetricalResetDelta:
    """Net resource impact of casting a symmetrical land/creature/hand reset."""

    card_name: str
    our_lands_lost: int
    opp_lands_lost: int
    our_creatures_lost: int
    opp_creatures_lost: int
    our_cards_discarded: int
    opp_cards_discarded: int
    our_untouched_planeswalkers: tuple[str, ...]
    opp_untouched_planeswalkers: tuple[str, ...]
    net_delta: int
    favorable: bool
    warning: str
    setup_suggestions: tuple[str, ...]


def _clean_oracle(card: dict[str, Any]) -> str:
    return _normalize_mana_symbols(re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")))


def _reset_kind(card: dict[str, Any]) -> str:
    if not isinstance(card, dict):
        return ""
    text = _clean_oracle(card)
    if _BALANCE_RE.search(text):
        return "balance"
    if _CATACLYSM_RE.search(text):
        return "cataclysm"
    if _POX_RE.search(text):
        return "pox"
    return ""


def is_symmetrical_reset(card: dict[str, Any]) -> bool:
    """True for Balance-, Cataclysm-, or Smallpox-class symmetrical land/creature/hand resets."""
    return bool(_reset_kind(card))


def _opponent_hand_count(state: dict[str, Any], local: int) -> int:
    zones = state.get("zones") or {}
    if isinstance(zones, dict) and isinstance(zones.get("opponent_hand_count"), int):
        return max(0, zones["opponent_hand_count"])
    if isinstance(state.get("opponent_hand_count"), int):
        return max(0, state["opponent_hand_count"])
    for player in state.get("players") or []:
        if isinstance(player, dict) and player.get("seat_id") not in (None, local):
            for key in ("hand_count", "cards_in_hand"):
                if isinstance(player.get(key), int):
                    return max(0, player[key])
    return 0


def evaluate_symmetrical_reset(card: dict[str, Any], state: dict[str, Any]) -> SymmetricalResetDelta | None:
    """Evaluate a Balance/Cataclysm/Smallpox reset across lands, creatures, hand, and planeswalkers."""
    kind = _reset_kind(card)
    local = get_local_seat_id(state)
    if not kind or local is None:
        return None
    board = [c for c in state.get("battlefield") or [] if isinstance(c, dict) and not c.get("is_phased_out")]
    mine = [c for c in board if (c.get("controller_seat_id") or c.get("owner_seat_id")) == local]
    theirs = [
        c for c in board if (c.get("controller_seat_id") or c.get("owner_seat_id")) not in (None, local)
    ]

    our_lands = [c for c in mine if "land" in _card_type_text(c)]
    opp_lands = [c for c in theirs if "land" in _card_type_text(c)]
    our_creatures = [c for c in mine if is_creature_now(c)]
    opp_creatures = [c for c in theirs if is_creature_now(c)]
    our_pws = tuple(
        str(c.get("name") or "Planeswalker") for c in mine if "planeswalker" in _card_type_text(c)
    )
    opp_pws = tuple(
        str(c.get("name") or "Planeswalker") for c in theirs if "planeswalker" in _card_type_text(c)
    )

    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    card_iid = card.get("instance_id")
    in_hand = any((card_iid is not None and c.get("instance_id") == card_iid) or c is card for c in hand)
    our_hand_after = max(0, len(hand) - (1 if in_hand else 0))
    opp_hand = _opponent_hand_count(state, local)

    if kind == "balance":
        our_lands_lost = max(0, len(our_lands) - len(opp_lands))
        opp_lands_lost = max(0, len(opp_lands) - len(our_lands))
        our_creatures_lost = max(0, len(our_creatures) - len(opp_creatures))
        opp_creatures_lost = max(0, len(opp_creatures) - len(our_creatures))
        our_cards_discarded = max(0, our_hand_after - opp_hand)
        opp_cards_discarded = max(0, opp_hand - our_hand_after)
        untouched_our_pws, untouched_opp_pws = our_pws, opp_pws
    elif kind == "cataclysm":
        our_lands_lost = max(0, len(our_lands) - 1)
        opp_lands_lost = max(0, len(opp_lands) - 1)
        our_creatures_lost = max(0, len(our_creatures) - 1)
        opp_creatures_lost = max(0, len(opp_creatures) - 1)
        our_cards_discarded = 0
        opp_cards_discarded = 0
        # Cataclysm forces sacrificing planeswalkers (not in the four kept types).
        untouched_our_pws, untouched_opp_pws = (), ()
    else:  # pox / smallpox
        our_lands_lost = min(1, len(our_lands))
        opp_lands_lost = min(1, len(opp_lands))
        our_creatures_lost = min(1, len(our_creatures))
        opp_creatures_lost = min(1, len(opp_creatures))
        our_cards_discarded = min(1, our_hand_after)
        opp_cards_discarded = min(1, opp_hand)
        untouched_our_pws, untouched_opp_pws = our_pws, opp_pws

    net_delta = (
        (opp_lands_lost - our_lands_lost)
        + (opp_creatures_lost - our_creatures_lost)
        + (opp_cards_discarded - our_cards_discarded)
    )
    opp_ahead_pws = len(untouched_opp_pws) > len(untouched_our_pws)
    name = str(card.get("name") or "Reset")

    warning = ""
    favorable = True
    if (
        opp_ahead_pws
        and our_lands_lost > 0
        and (net_delta <= 0 or our_lands_lost >= opp_creatures_lost + opp_cards_discarded)
    ):
        favorable = False
        warning = (
            f"Hold {name}: leaves opponent ahead on untouched planeswalker(s) "
            f"({', '.join(untouched_opp_pws)}) while sacrificing {our_lands_lost} of your land(s) "
            f"(net delta {net_delta:+d})."
        )
    elif opp_ahead_pws and net_delta <= 0:
        favorable = False
        warning = (
            f"Hold {name}: leaves opponent ahead on untouched planeswalker(s) "
            f"({', '.join(untouched_opp_pws)}) without a winning board/hand swing (net delta {net_delta:+d})."
        )
    elif net_delta < 0:
        favorable = False
        warning = (
            f"Hold {name}: unfavorable reset delta (you lose {our_lands_lost} land(s), "
            f"{our_creatures_lost} creature(s), {our_cards_discarded} card(s) vs opponent "
            f"{opp_lands_lost} land(s), {opp_creatures_lost} creature(s), {opp_cards_discarded} card(s); "
            f"net {net_delta:+d})."
        )

    suggestions: list[str] = []
    if kind == "balance":
        player = next(
            (p for p in state.get("players") or [] if isinstance(p, dict) and p.get("seat_id") == local),
            {},
        )
        other_hand = [
            c for c in hand if not ((card_iid is not None and c.get("instance_id") == card_iid) or c is card)
        ]
        if other_hand and opp_hand > 0:
            has_zero_drop = any(
                "land" not in _card_type_text(c)
                and _normalize_mana_symbols(str(c.get("mana_cost") or "")).strip() == "{0}"
                for c in other_hand
            )
            has_land_drop = (player.get("lands_played") or 0) == 0 and any(
                "land" in _card_type_text(c) for c in other_hand
            )
            if has_zero_drop or (has_land_drop and len(our_lands) < len(opp_lands)):
                suggestions.append(
                    "Deploy free artifacts/lands from hand first so Balance strips more cards from opponent."
                )
        if our_creatures and opp_creatures:
            suggestions.append(
                "Trade creatures in combat and cash dying tap abilities before casting Balance."
            )
        elif any(_TAP_ABILITY_RE.search(_clean_oracle(c)) and not c.get("is_tapped") for c in our_creatures):
            suggestions.append("Cash untapped creature abilities before casting Balance.")

    return SymmetricalResetDelta(
        card_name=name,
        our_lands_lost=our_lands_lost,
        opp_lands_lost=opp_lands_lost,
        our_creatures_lost=our_creatures_lost,
        opp_creatures_lost=opp_creatures_lost,
        our_cards_discarded=our_cards_discarded,
        opp_cards_discarded=opp_cards_discarded,
        our_untouched_planeswalkers=untouched_our_pws,
        opp_untouched_planeswalkers=untouched_opp_pws,
        net_delta=net_delta,
        favorable=favorable,
        warning=warning,
        setup_suggestions=tuple(suggestions),
    )


def _land_utility_tier(card: dict[str, Any]) -> int:
    """2 = multi-mana land (Workshop/Tomb/Cradle), 1 = non-mana utility land, 0 = plain mana land."""
    text = re.sub(r"\([^)]*\)", "", _clean_oracle(card))
    if _MULTI_MANA_LAND_RE.search(text):
        return 2
    type_line = _card_type_text(card)
    if "basic" in type_line and not text.strip():
        return 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if re.fullmatch(
            r"\{T\}(?:,\s*Pay \d+ life)?:\s*Add [^.]+\.(?:\s*Activate only if you control [^.]+\.)?",
            stripped,
            re.I,
        ):
            continue
        if re.search(r"enters(?: the battlefield)? tapped", stripped, re.I):
            continue
        if re.search(r"you may pay \d+ life", stripped, re.I):
            continue
        if re.match(r"^activate only if you control\b", stripped, re.I):
            continue
        if re.match(r"^cycling\b", stripped, re.I):
            continue
        # Any remaining activated, triggered, or static text (draw, hideaway, animation, tutor, saga).
        return 1
    return 0


def _hand_color_demand(
    hand: Sequence[dict[str, Any]], battlefield: Sequence[dict[str, Any]]
) -> dict[str, int]:
    demand = {c: 0 for c in "WUBRG"}
    for card in hand:
        if not isinstance(card, dict):
            continue
        cost = _normalize_mana_symbols(str(card.get("mana_cost") or "")).upper()
        for c in "WUBRG":
            demand[c] += cost.count(f"{{{c}}}")
    for card in battlefield:
        if not isinstance(card, dict) or card.get("is_phased_out") or card.get("removed_abilities"):
            continue
        text = re.sub(r"\([^)]*\)", "", _clean_oracle(card))
        for line in text.splitlines():
            if ":" not in line:
                continue
            cost_part = line.split(":", 1)[0].upper()
            for c in "WUBRG":
                demand[c] += cost_part.count(f"{{{c}}}")
    return demand


def rank_lands_to_keep(
    lands: Sequence[dict[str, Any]],
    keep_count: int,
    *,
    hand: Sequence[dict[str, Any]] = (),
    battlefield: Sequence[dict[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split ``lands`` into ``(keep, sacrifice)`` preserving unique colors, duals, and utility lands.

    Uses iterative marginal-loss removal so sacrificing one copy of a duplicated
    color automatically protects the remaining sole source of that color.
    """
    remaining = list(lands)
    keep_count = max(0, min(keep_count, len(remaining)))
    sacrificed: list[dict[str, Any]] = []
    if keep_count == len(remaining):
        return remaining, sacrificed
    if keep_count == 0:
        return [], remaining

    has_domain = any(
        isinstance(c, dict) and _DOMAIN_RE.search(_clean_oracle(c)) for c in (*hand, *battlefield)
    )
    demand = _hand_color_demand(hand, battlefield)

    def _board_colors(pool: Sequence[dict[str, Any]]) -> set[str]:
        colors: set[str] = set()
        for land in pool:
            colors.update(c for c in land_colors(land, pool) if c in "WUBRG")
        return colors

    def _board_basic_types(pool: Sequence[dict[str, Any]]) -> set[str]:
        types: set[str] = set()
        for land in pool:
            types.update(basic_types(land))
        return types

    def _marginal_loss(
        idx: int,
        all_colors: set[str],
        all_types: set[str],
    ) -> tuple[int, int, int, int, int, int, int, int, int]:
        land = remaining[idx]
        others = remaining[:idx] + remaining[idx + 1 :]
        colors_lost = len(all_colors - _board_colors(others))
        types_lost = len(all_types - _board_basic_types(others))
        utility = _land_utility_tier(land)
        own_colors = {c for c in land_colors(land, remaining) if c in "WUBRG"}
        nonbasic = 0 if "basic" in _card_type_text(land) else 1
        pip_demand = sum(demand[c] for c in own_colors)
        untapped = 0 if land.get("is_tapped") else 1
        return (
            colors_lost,
            types_lost if has_domain else 0,
            utility,
            len(own_colors),
            nonbasic,
            types_lost,
            pip_demand,
            untapped,
            idx,
        )

    while len(remaining) > keep_count:
        all_colors = _board_colors(remaining)
        all_types = _board_basic_types(remaining)
        drop_idx = min(range(len(remaining)), key=lambda i: _marginal_loss(i, all_colors, all_types))
        sacrificed.append(remaining.pop(drop_idx))

    return remaining, sacrificed


def choose_lands_to_sacrifice(
    lands: Sequence[dict[str, Any]],
    sacrifice_count: int,
    *,
    hand: Sequence[dict[str, Any]] = (),
    battlefield: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Choose ``sacrifice_count`` lands to sacrifice while retaining unique colors, duals, and utility lands."""
    keep_count = max(0, len(lands) - max(0, sacrifice_count))
    _, sacrificed = rank_lands_to_keep(lands, keep_count, hand=hand, battlefield=battlefield)
    return sacrificed


def symmetrical_reset_note(state: dict[str, Any]) -> str:
    """Return a concise advisory note for any Balance/Cataclysm/Smallpox reset in hand."""
    for card in state.get("hand") or []:
        delta = evaluate_symmetrical_reset(card, state)
        if delta is None:
            continue
        parts = []
        if delta.warning:
            parts.append(delta.warning)
        else:
            parts.append(
                f"{delta.card_name}: favorable reset (you lose {delta.our_lands_lost}L/"
                f"{delta.our_creatures_lost}C/{delta.our_cards_discarded}H vs opp "
                f"{delta.opp_lands_lost}L/{delta.opp_creatures_lost}C/{delta.opp_cards_discarded}H; "
                f"net {delta.net_delta:+d})."
            )
            if delta.opp_untouched_planeswalkers:
                parts.append(
                    f"Note untouched opposing planeswalker(s): {', '.join(delta.opp_untouched_planeswalkers)}."
                )
        if delta.our_lands_lost > 0:
            parts.append(
                "On land sacrifices, retain unique colors, dual/triome lands, and utility/multi-mana lands over duplicate basics."
            )
        if delta.setup_suggestions:
            parts.extend(delta.setup_suggestions)
        return " ".join(parts)
    return ""
