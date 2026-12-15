"""Mana reachable this turn by sequencing the land drop, enablers and creature taps.

2026-10-11 turn 10 (The Notary Hobbits vs. angels): Arena's legal list
offered "Cast Emrakul, the World Anew" without [OK] because only ten mana
could be tapped at that moment. Playing the Forest, casting Badgermole Cub
first ({G} more per creature tapped for mana; its earthbend turns a land
into a creature) and tapping the Hobbits last reached thirteen, and
Emrakul's cast trigger takes every creature the opponent controls. The
planner, reading the missing [OK] as "unavailable", cast Vaultborn Tyrant
and the Cub instead and the game was lost to the angels next turn.

The [OK] tag counts only mana tappable right now. This note states the
total that ordering unlocks and the order that reaches it, from the same
Oracle-derived tap abilities the combat recovery forecast uses. It is a
lower bound (costly, restricted and conditional activations are omitted)
and it never makes a spell legal: Arena still has to confirm the cast.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from arenamcp.combat_recovery import _cost, _payable, _text, mana_options
from arenamcp.rules_engine import _normalize_mana_symbols, card_has_haste

_COLOUR_INDEX = {"W": 0, "U": 1, "B": 2, "R": 3, "G": 4, "C": 5}
_DEVOTION_COLORS = ("W", "U", "B", "R", "G")
_COLOUR_NAMES = {
    "white": "W",
    "blue": "U",
    "black": "B",
    "red": "R",
    "green": "G",
    "colorless": "C",
}
_SAC_MANA_RE = re.compile(
    r"^Sacrifice (?:this (?:token|creature|artifact|permanent)|~): Add ((?:\{[WUBRGC]\})+)\.?$", re.I | re.M
)
_TAP_BONUS_RE = re.compile(
    r"Whenever (?:you tap a creature(?: you control)?|a creature you control is tapped|you tap a creature) "
    r"for mana, add an additional ((?:\{[WUBRGC]\})+)",
    re.I,
)
_AURA_BONUS_RE = re.compile(
    r"Whenever enchanted \w+ is tapped for mana, its controller adds an additional "
    r"(one mana of the chosen color|one mana of any color|(?:\{[WUBRGC]\})+)",
    re.I,
)
_EXTRA_LAND_RE = re.compile(r"you may play an additional land", re.I)
_EARTHBEND_RE = re.compile(r"\bearthbend\b", re.I)
_DEVOTION_CHOSEN_RE = re.compile(
    r"^(?:\{(\d+)\},\s*)?\{T\}:\s*Choose a colou?r\.\s*Add an amount of mana of that colou?r "
    r"equal to your devotion to that colou?r\.?$",
    re.I,
)
_DEVOTION_COLOR_RE = re.compile(
    r"^(?:\{(\d+)\},\s*)?\{T\}:\s*Add an amount of \{([WUBRG])\} equal to your devotion to "
    r"(?:white|blue|black|red|green)\.?$",
    re.I,
)
_LAND_MULTIMANA_BLOCK_RE = re.compile(
    r"if a land is tapped for two or more mana,\s*it produces \{C\} instead",
    re.I,
)
_ENTERS_TAPPED_RE = re.compile(
    r"enters(?: the battlefield)? tapped\.",
    re.I,
)
_NON_PERMANENT_KINDS = frozenset({"ABILITY", "EMBLEM", "BOON", "TRIGGER_HOLDER", "REVEALED_CARD"})

Options = tuple[tuple[int, ...], ...]


def devotion_by_color(permanents: list[dict]) -> dict[str, int]:
    """Return single-color devotion totals across controlled battlefield permanents (CR 700.5).

    Each mana symbol in a permanent's ``mana_cost`` that contains a color (including
    hybrid symbols like ``{G/W}`` and Phyrexian symbols like ``{G/P}``) adds 1 to
    devotion to that color. Phased-out, face-down, and non-permanent objects are skipped.
    """
    totals = {color: 0 for color in _DEVOTION_COLORS}
    for card in permanents:
        if (
            not isinstance(card, dict)
            or card.get("is_phased_out")
            or card.get("face_down")
            or card.get("is_face_down")
        ):
            continue
        kind = str(card.get("object_kind") or "").upper().removeprefix("GAMEOBJECTTYPE_")
        if kind in _NON_PERMANENT_KINDS:
            continue
        cost = _normalize_mana_symbols(card.get("mana_cost") or "")
        if not cost:
            continue
        for raw_sym in re.findall(r"\{([^}]+)\}", cost):
            parts = {p.strip().upper() for p in raw_sym.split("/")}
            for color in _DEVOTION_COLORS:
                if color in parts:
                    totals[color] += 1
    return totals


def _source_blocked(card: dict) -> bool:
    oracle = _text(card)
    return bool(
        card.get("is_phased_out")
        or card.get("face_down")
        or card.get("is_face_down")
        or card.get("removed_abilities")
        or any("stun" in str(k).lower() and v for k, v in (card.get("counters") or {}).items())
        or re.search(r"(?:doesn't|don't|cannot|can't) untap|loses? all abilities", oracle, re.I)
    )


def _devotion_mana_activation(
    card: dict,
    devotion: dict[str, int],
    *,
    land_multimana_blocked: bool = False,
) -> tuple[int, str, int] | None:
    """Return ``(generic_cost, color, amount)`` for a tap-for-devotion ability, else None."""
    if not devotion or _source_blocked(card):
        return None
    oracle = _text(card)
    best: tuple[int, str, int] | None = None
    for raw_line in oracle.splitlines():
        line = re.sub(r"\s*\([^)]*\)", "", raw_line).strip()
        if not line:
            continue
        cost_n: int
        color: str
        amount: int
        m_chosen = _DEVOTION_CHOSEN_RE.fullmatch(line)
        if m_chosen:
            cost_n = int(m_chosen.group(1) or 0)
            color, amount = max(devotion.items(), key=lambda kv: (kv[1], kv[0]))
        else:
            m_color = _DEVOTION_COLOR_RE.fullmatch(line)
            if not m_color:
                continue
            cost_n = int(m_color.group(1) or 0)
            color = m_color.group(2).upper()
            amount = devotion.get(color, 0)
        if amount <= 0:
            continue
        if _is_land(card) and land_multimana_blocked and amount >= 2:
            continue
        if best is None or (amount - cost_n) > (best[2] - best[0]):
            best = (cost_n, color, amount)
    return best


def _single_color_options(color: str, amount: int) -> Options:
    idx = _COLOUR_INDEX[color]
    vec = tuple(amount if i == idx else 0 for i in range(6))
    return (vec,)


def _deduct_generic(
    entries: list[tuple[str, Options, int | None]],
    cost: int,
    *,
    prefer_save_color: int | None = None,
) -> tuple[list[tuple[str, Options, int | None]], int] | None:
    """Deduct ``cost`` generic mana from ``entries`` (``(tag, options, lid)``).

    Returns ``(remaining_entries, creatures_spent)`` or ``None`` if insufficient mana.
    Prefers spending non-creature sources first so creature taps remain available for
    follow-up tap-bonus sequencing, and preserves ``lid`` on untouched lands.
    """
    if cost <= 0:
        return list(entries), 0

    def _priority(item: tuple[int, tuple[str, Options, int | None]]) -> tuple[int, int, int, int]:
        _, (tag, opts, _lid) = item
        is_cre = 1 if tag in ("creature", "land_cre") else 0
        yield_max = _max(opts)
        uses_pref = (
            1 if prefer_save_color is not None and any(opt[prefer_save_color] > 0 for opt in opts) else 0
        )
        return (is_cre, uses_pref, yield_max, len(opts))

    indexed = list(enumerate(entries))
    order = [idx for idx, _ in sorted(indexed, key=_priority)]
    spent_indices: set[int] = set()
    partial_remainders: dict[int, Options] = {}
    need = cost
    creatures_spent = 0

    for idx in order:
        if need <= 0:
            break
        tag, opts, _lid = entries[idx]
        amt = _max(opts)
        if amt <= 0:
            continue
        if amt <= need:
            spent_indices.add(idx)
            need -= amt
            if tag in ("creature", "land_cre"):
                creatures_spent += 1
        else:
            best_opt = max(opts, key=sum)
            rem_list = list(best_opt)
            to_cut = need
            for ci in (5, 0, 1, 2, 3, 4):
                take = min(rem_list[ci], to_cut)
                rem_list[ci] -= take
                to_cut -= take
                if to_cut == 0:
                    break
            partial_remainders[idx] = (tuple(rem_list),)
            need = 0
            if tag in ("creature", "land_cre"):
                creatures_spent += 1

    if need > 0:
        return None
    remaining: list[tuple[str, Options, int | None]] = []
    for idx, (tag, opts, lid) in enumerate(entries):
        if idx in spent_indices:
            continue
        if idx in partial_remainders:
            remaining.append(("pool", partial_remainders[idx], None))
        else:
            remaining.append((tag, opts, lid))
    return remaining, creatures_spent


def _cut_generic_options(vec: tuple[int, ...], generic: int) -> Options:
    """Return all distinct remaining mana vectors after paying ``generic`` from ``vec``."""
    if generic <= 0:
        return (vec,) if sum(vec) > 0 else ()
    states: set[tuple[int, ...]] = {vec}
    for _ in range(generic):
        nxt: set[tuple[int, ...]] = set()
        for cur in states:
            for ci in range(6):
                if cur[ci] > 0:
                    lst = list(cur)
                    lst[ci] -= 1
                    nxt.add(tuple(lst))
                    if len(nxt) >= 128:
                        break
            if len(nxt) >= 128:
                break
        states = nxt
        if not states:
            return ()
    return tuple(sorted(s for s in states if sum(s) > 0))


def _pay_cost_remaining(
    sources: list[Options],
    cost: tuple[int, tuple[int, ...]],
) -> tuple[list[Options], int] | None:
    """Pay ``cost`` using the fewest entries in ``sources`` and return ``(remaining_sources, spent_count)``.

    Exact bounded DP that preserves per-source exclusive color choices and retains
    only genuine surplus floating mana from partially spent multi-mana sources.
    """
    total, pips = cost
    generic = total - sum(pips)
    dp: dict[tuple[int, tuple[int, ...]], tuple[int, int, tuple[int, ...], tuple[int, ...]]] = {
        (0, (0,) * 6): (0, 0, (), (0,) * 6)
    }
    for idx, opts in enumerate(sources):
        if not opts:
            continue
        flex = len(opts)
        updates: dict[tuple[int, tuple[int, ...]], tuple[int, int, tuple[int, ...], tuple[int, ...]]] = {}
        for (have, colors), (sc, fp, used, raw_vec) in dp.items():
            for opt in opts:
                nh = min(total, have + sum(opt))
                nc = tuple(min(need, old + new) for need, old, new in zip(pips, colors, opt, strict=True))
                key = (nh, nc)
                cand = (
                    sc + 1,
                    fp + flex,
                    used + (idx,),
                    tuple(a + b for a, b in zip(raw_vec, opt, strict=True)),
                )
                prev = updates.get(key) or dp.get(key)
                if prev is None or (cand[0], cand[1]) < (prev[0], prev[1]):
                    updates[key] = cand
        for key, cand in updates.items():
            prev = dp.get(key)
            if prev is None or (cand[0], cand[1]) < (prev[0], prev[1]):
                dp[key] = cand
        if len(dp) > 4096:
            dp = dict(sorted(dp.items(), key=lambda kv: (kv[1][0], kv[1][1]))[:2048])

    sol = dp.get((total, pips))
    if sol is None:
        return None
    spent_count, _fp, used_indices, raw_vec = sol
    used_set = set(used_indices)
    after_pips = tuple(raw_vec[i] - pips[i] for i in range(6))
    surplus = _cut_generic_options(after_pips, generic)
    remaining = [opts for i, opts in enumerate(sources) if i not in used_set]
    if surplus:
        remaining.append(surplus)
    return remaining, spent_count


def _symbols(text: str) -> tuple[int, ...]:
    out = [0] * 6
    for symbol in re.findall(r"\{([WUBRGC])\}", text.upper()):
        out[_COLOUR_INDEX[symbol]] += 1
    return tuple(out)


def _colour_options(names: list | None) -> Options:
    options = set()
    for name in names or []:
        symbol = _COLOUR_NAMES.get(str(name).lower())
        if symbol:
            option = [0] * 6
            option[_COLOUR_INDEX[symbol]] = 1
            options.add(tuple(option))
    return tuple(sorted(options))


def _is_land(card: dict) -> bool:
    return (
        "Land" in (card.get("card_types") or [])
        or "land" in str(card.get("type_line", "")).lower().split("—")[0]
    )


def _is_creature(card: dict) -> bool:
    return (
        "Creature" in (card.get("card_types") or []) or "creature" in str(card.get("type_line", "")).lower()
    )


def _land_options(card: dict, own: list[dict]) -> Options:
    return mana_options(card, own) or _colour_options(card.get("color_production"))


def _bump(options: Options, bonus: tuple[int, ...]) -> Options:
    return tuple(tuple(a + b for a, b in zip(option, bonus, strict=True)) for option in options)


def _max(options: Options) -> int:
    return max((sum(option) for option in options), default=0)


def _ready(card: dict, turn: int) -> bool:
    entered = card.get("turn_entered_battlefield")
    if isinstance(entered, int) and turn:
        return entered < turn or card_has_haste(card)
    return not card.get("summoning_sickness") or card_has_haste(card)


@dataclass
class ManaPotential:
    base_total: int
    base_sources: list[Options]
    land_sources: list[Options]
    parts: list[str]
    steps: list[str]
    enabler: dict | None = None
    enabler_cost: tuple[int, tuple[int, ...]] | None = None
    enabler_sources: list[Options] = field(default_factory=list)
    enabler_post_sources: list[Options] = field(default_factory=list)
    enabler_part: str = ""
    enabler_steps: list[str] = field(default_factory=list)

    @property
    def total_with_enabler(self) -> int:
        if self.enabler_cost is None:
            return self.base_total
        return self.base_total + sum(_max(s) for s in self.enabler_sources) - self.enabler_cost[0]


def _our_main_phase(state: dict) -> int | None:
    turn = state.get("turn") or {}
    local = state.get("local_seat_id")
    if local is None:
        local = next((p.get("seat_id") for p in state.get("players", []) if p.get("is_local")), None)
    if local is None or turn.get("active_player") != local:
        return None
    phase = str(turn.get("phase") or "").lower()
    if "main" not in phase:
        return None
    return int(turn.get("turn_number") or 0)


def turn_mana_potential(state: dict) -> ManaPotential | None:
    """Supported mana this turn if the land drop and tap sources are sequenced, or None off our main phase."""
    turn = _our_main_phase(state)
    if turn is None:
        return None
    local = next((p for p in state.get("players", []) if p.get("is_local")), {})
    seat = local.get("seat_id") or state.get("local_seat_id")
    all_battlefield = [c for c in state.get("battlefield", []) if isinstance(c, dict)]
    own = [c for c in all_battlefield if (c.get("controller_seat_id") or c.get("owner_seat_id")) == seat]
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    devotion = devotion_by_color(own)
    land_multimana_blocked = any(
        not (
            c.get("is_phased_out")
            or c.get("face_down")
            or c.get("is_face_down")
            or c.get("removed_abilities")
        )
        and _LAND_MULTIMANA_BLOCK_RE.search(_text(c))
        for c in all_battlefield
    )
    parts: list[str] = []
    steps: list[str] = []

    # Lands on the battlefield, plus auras that add mana when their land is tapped.
    aura_bonus: dict[int, tuple[int, ...]] = {}
    for card in own:
        match = _AURA_BONUS_RE.search(_text(card))
        if match and card.get("attached_to_id"):
            bonus = _symbols(match[1]) if match[1].startswith("{") else (0, 0, 0, 0, 0, 1)
            aura_bonus[int(card["attached_to_id"])] = bonus
    land_entries: list[tuple[dict, Options]] = []
    untapped_lands = [c for c in own if _is_land(c) and not c.get("is_tapped")]
    aura_total = 0
    for card in untapped_lands:
        options = _land_options(card, own)
        if not options:
            continue
        bonus = aura_bonus.get(card.get("instance_id"))
        if bonus:
            options = _bump(options, bonus)
            aura_total += sum(bonus)
        land_entries.append((card, options))
    land_mana = sum(_max(s) for _, s in land_entries)

    # Creatures that can tap for mana now (not summoning sick), with per-type scaling
    # and 0-cost devotion taps (e.g., Karametra's Acolyte).
    creature_sources: list[Options] = []
    creature_names: list[str] = []
    for card in own:
        if not _is_creature(card) or _is_land(card) or card.get("is_tapped") or not _ready(card, turn):
            continue
        options = mana_options(card, own)
        dev_act = _devotion_mana_activation(card, devotion, land_multimana_blocked=land_multimana_blocked)
        if dev_act is not None and dev_act[0] == 0:
            dev_opt = _single_color_options(dev_act[1], dev_act[2])
            if _max(dev_opt) > _max(options):
                options = dev_opt
        if options:
            creature_sources.append(options)
            creature_names.append(f"{card.get('name', 'creature')} {_max(options)}")

    # Nonland, noncreature permanents with a 0-cost devotion tap (e.g., Nyx Lotus).
    other_devotion_sources: list[Options] = []
    other_devotion_names: list[str] = []
    for card in own:
        if _is_land(card) or _is_creature(card) or card.get("is_tapped"):
            continue
        dev_act = _devotion_mana_activation(card, devotion, land_multimana_blocked=land_multimana_blocked)
        if dev_act is not None and dev_act[0] == 0:
            dev_opt = _single_color_options(dev_act[1], dev_act[2])
            other_devotion_sources.append(dev_opt)
            other_devotion_names.append(f"{card.get('name', 'permanent')} {dev_act[2]}")

    # Tokens and permanents that sacrifice for mana.
    sac_sources: list[Options] = []
    sac_names: list[str] = []
    for card in own:
        match = _SAC_MANA_RE.search(_text(card))
        if match:
            sac_sources.append((_symbols(match[1]),))
            sac_names.append(str(card.get("name") or "token"))

    # A creature-tap bonus already on the battlefield applies to every creature tap
    # (including lands that are already animated into creatures). Fold it directly into
    # each creature/animated-land source so Nykthos / enabler deduction cannot spend the
    # bonus independently without tapping the creature.
    board_bonus = [_symbols(m[1]) for c in own for m in [_TAP_BONUS_RE.search(_text(c))] if m]
    total_board_bonus = tuple(sum(bb[i] for bb in board_bonus) for i in range(6))
    animated_land_creatures = sum(1 for card, _ in land_entries if _is_creature(card) and _ready(card, turn))
    creature_tap_count = len(creature_sources) + animated_land_creatures
    bonus_total_display = sum(_max((bb,)) for bb in board_bonus) * creature_tap_count

    pool_sources: list[Options] = []
    pool = local.get("mana_pool") or {}
    if isinstance(pool, dict):
        floating = [0] * 6
        for key, value in pool.items():
            symbol = _COLOUR_NAMES.get(str(key).lower(), str(key).upper())
            if symbol in _COLOUR_INDEX and isinstance(value, int) and value > 0:
                floating[_COLOUR_INDEX[symbol]] += value
        if sum(floating):
            pool_sources.append((tuple(floating),))

    # The land drop(s) still available from hand. Rank devotion lands (e.g. Nykthos) by their
    # reachable net devotion output when existing sources can pay the activation cost.
    allowed = 1 + sum(1 for c in own if _EXTRA_LAND_RE.search(_text(c)))
    drops = max(0, allowed - int(local.get("lands_played") or 0))
    pre_drop_mana = (
        land_mana
        + sum(_max(s) for s in creature_sources)
        + sum(_max(s) for s in other_devotion_sources)
        + sum(_max(s) for s in sac_sources)
        + bonus_total_display
        + sum(_max(s) for s in pool_sources)
    )

    def _hand_land_rank(card: dict, base_opts: Options) -> int:
        rank = _max(base_opts)
        if _ENTERS_TAPPED_RE.search(_text(card)):
            return 0
        dev_act = _devotion_mana_activation(card, devotion, land_multimana_blocked=land_multimana_blocked)
        if dev_act is not None and pre_drop_mana >= dev_act[0]:
            rank = max(rank, dev_act[2] - dev_act[0])
        return rank

    hand_lands = sorted(
        ((c, _land_options(c, own)) for c in hand if _is_land(c)),
        key=lambda pair: -_hand_land_rank(pair[0], pair[1]),
    )
    dropped: list[str] = []
    for card, options in hand_lands[:drops]:
        if not options:
            continue
        if _ENTERS_TAPPED_RE.search(_text(card)):
            continue
        land_entries.append((card, options))
        land_mana += _max(options)
        dropped.append(str(card.get("name") or "land"))
        steps.append(f"Play Land: {card.get('name')}")
    land_part = f"lands {land_mana}"
    details = []
    if dropped:
        details.append("incl. " + ", ".join(f"Play Land: {name}" for name in dropped))
    if aura_total:
        details.append(f"aura bonus +{aura_total}")
    if details:
        land_part += f" ({'; '.join(details)})"
    if land_mana:
        parts.append(land_part)
    if creature_sources:
        parts.append(f"creature taps {sum(_max(s) for s in creature_sources)} ({', '.join(creature_names)})")
    if other_devotion_sources:
        parts.append(
            f"devotion taps {sum(_max(s) for s in other_devotion_sources)} ({', '.join(other_devotion_names)})"
        )
    if sac_sources:
        parts.append(f"sacrifice {', '.join(sac_names)} +{sum(_max(s) for s in sac_sources)}")
    if bonus_total_display:
        parts.append(f"tap bonus +{bonus_total_display} (one per creature tapped for mana)")
    if pool_sources:
        parts.append(f"floating {sum(_max(s) for s in pool_sources)}")

    # Costly devotion-mana activations (e.g., Nykthos, Shrine to Nyx: {2}, {T}).
    # Creature & animated-land sources carry their bundled board_bonus atomically.
    tagged_sources: list[tuple[str, Options, int | None]] = []
    for idx, (card, opts) in enumerate(land_entries):
        if _is_creature(card) and _ready(card, turn):
            eff = _bump(opts, total_board_bonus) if board_bonus else opts
            tagged_sources.append(("land_cre", eff, idx))
        else:
            tagged_sources.append(("land", opts, idx))
    for opts in creature_sources:
        eff = _bump(opts, total_board_bonus) if board_bonus else opts
        tagged_sources.append(("creature", eff, None))
    tagged_sources.extend(("other", opts, None) for opts in other_devotion_sources)
    tagged_sources.extend(("sac", opts, None) for opts in sac_sources)
    tagged_sources.extend(("pool", opts, None) for opts in pool_sources)

    for land_idx, (card, _base_opts) in enumerate(land_entries):
        dev_act = _devotion_mana_activation(card, devotion, land_multimana_blocked=land_multimana_blocked)
        if dev_act is None or dev_act[0] <= 0:
            continue
        cost_n, col, amount = dev_act
        slot = next(
            (
                i
                for i, (t, _o, lid) in enumerate(tagged_sources)
                if t in ("land", "land_cre") and lid == land_idx
            ),
            None,
        )
        if slot is None:
            continue
        slot_opts = tagged_sources[slot][1]
        net_gain = amount - cost_n - _max(slot_opts)
        if net_gain <= 0:
            continue
        without_self = tagged_sources[:slot] + tagged_sources[slot + 1 :]
        deducted = _deduct_generic(without_self, cost_n, prefer_save_color=_COLOUR_INDEX[col])
        if deducted is None:
            continue
        rem_tagged, _cre_spent = deducted
        dev_opt = _single_color_options(col, amount)
        tagged_sources = rem_tagged + [("devotion", dev_opt, None)]
        parts.append(f"{card.get('name')} devotion {amount} {{{col}}} (net +{net_gain} after {{{cost_n}}})")
        steps.append(f"Activate {card.get('name')} for {amount} {{{col}}}")

    base_sources = [opts for _, opts, _ in tagged_sources]
    plain_land_sources = [opts for tag, opts, _ in tagged_sources if tag == "land"]
    non_land_pay_sources = [opts for tag, opts, _ in tagged_sources if tag in ("pool", "devotion")]
    mode_a_pay_sources = plain_land_sources + non_land_pay_sources
    avail_cre_sources = [opts for tag, opts, _ in tagged_sources if tag in ("creature", "land_cre")]
    other_non_pay_sources = [opts for tag, opts, _ in tagged_sources if tag in ("other", "sac")]

    potential = ManaPotential(
        base_total=sum(_max(s) for s in base_sources),
        base_sources=base_sources,
        land_sources=mode_a_pay_sources,
        parts=parts,
        steps=steps,
    )

    # An enabler in hand (e.g., Badgermole Cub): evaluate both paying from non-creature land/pool
    # mana (Mode A) and paying with creature mana first so a plain untapped mana land stays
    # available to earthbend into a creature (Mode B).
    avail_creature_taps = len(avail_cre_sources)
    best_gain = 0
    for card in hand:
        match = _TAP_BONUS_RE.search(_text(card))
        if not match or _is_land(card):
            continue
        cost = _cost(card, 0)
        if cost is None:
            continue
        bonus = _symbols(match[1])
        has_earthbend = bool(_EARTHBEND_RE.search(_text(card)))

        # Mode A: pay strictly from non-creature land/pool/devotion sources (keeps all creatures untapped).
        best_mode: tuple[int, list[Options], list[Options], str, list[str]] | None = None
        earthbend_a = False
        rem_a_sources: list[Options] | None = None
        if has_earthbend and plain_land_sources:
            res_reserved = _pay_cost_remaining(plain_land_sources[1:] + non_land_pay_sources, cost)
            if res_reserved is not None:
                earthbend_a = True
                rem_a_sources = [plain_land_sources[0]] + res_reserved[0]
        if rem_a_sources is None:
            res_plain = _pay_cost_remaining(mode_a_pay_sources, cost)
            if res_plain is not None:
                rem_a_sources = res_plain[0]
        if rem_a_sources is not None:
            extra_a = [(bonus,) for _ in range(avail_creature_taps + (1 if earthbend_a else 0))]
            if earthbend_a and board_bonus:
                extra_a.extend((bb,) for bb in board_bonus)
            gain_a = sum(_max(s) for s in extra_a) - cost[0]
            if gain_a > 0:
                post_a = rem_a_sources + avail_cre_sources + other_non_pay_sources + extra_a
                part_a = (
                    f"{card.get('name')} cast first ({card.get('mana_cost')} from land mana): "
                    f"+{sum(_max(s) for s in extra_a)}, one per creature tapped for mana"
                    + (
                        ", plus one if it earthbends an UNTAPPED land (it then taps as a creature)"
                        if earthbend_a
                        else ""
                    )
                )
                steps_a = [f"Cast {card.get('name')} (pay with lands)"] + (
                    ["earthbend an untapped land"] if earthbend_a else []
                )
                best_mode = (gain_a, extra_a, post_a, part_a, steps_a)

        # Mode B: pay with creature mana first to preserve an untapped mana land for earthbend
        # (or when non-creature land mana alone cannot pay the enabler's cost).
        if avail_cre_sources:
            reserve_land = has_earthbend and bool(plain_land_sources)
            reserved_list = [plain_land_sources[0]] if reserve_land else []
            spare_helpers = (
                plain_land_sources[1:] + non_land_pay_sources if reserve_land else list(mode_a_pay_sources)
            )
            cre_ordered = sorted(avail_cre_sources, key=lambda o: (-_max(o), len(o)))
            for k in range(1, len(cre_ordered) + 1):
                res_b = _pay_cost_remaining(cre_ordered[:k] + spare_helpers, cost)
                if res_b is None:
                    continue
                rem_paid_b, _spent_b = res_b
                rem_cre_b = cre_ordered[k:]
                rem_taps = len(rem_cre_b)
                earthbend_b = reserve_land
                extra_b = [(bonus,) for _ in range(rem_taps + (1 if earthbend_b else 0))]
                if earthbend_b and board_bonus:
                    extra_b.extend((bb,) for bb in board_bonus)
                gain_b = sum(_max(s) for s in extra_b) - cost[0]
                if gain_b > 0 and (best_mode is None or gain_b > best_mode[0]):
                    post_b = reserved_list + rem_paid_b + rem_cre_b + other_non_pay_sources + extra_b
                    part_b = (
                        f"{card.get('name')} cast first ({card.get('mana_cost')} from creature mana): "
                        f"+{sum(_max(s) for s in extra_b)}"
                        + (
                            ", keeping an untapped land to earthbend into a creature"
                            if earthbend_b
                            else ", one per remaining creature tapped for mana"
                        )
                    )
                    steps_b = [f"Cast {card.get('name')} (pay with creature mana first)"] + (
                        ["earthbend an untapped land"] if earthbend_b else []
                    )
                    best_mode = (gain_b, extra_b, post_b, part_b, steps_b)
                break

        if best_mode is None or best_mode[0] <= best_gain:
            continue
        best_gain = best_mode[0]
        potential.enabler = card
        potential.enabler_cost = cost
        potential.enabler_sources = best_mode[1]
        potential.enabler_post_sources = best_mode[2]
        potential.enabler_part = best_mode[3]
        potential.enabler_steps = best_mode[4]
    return potential


def _joint(a: tuple[int, tuple[int, ...]], b: tuple[int, tuple[int, ...]]) -> tuple[int, tuple[int, ...]]:
    return a[0] + b[0], tuple(x + y for x, y in zip(a[1], b[1], strict=True))


def mana_reach_note(state: dict, payable: dict[int, bool | None] | None = None) -> str:
    """The sequencing note when a hand card Arena does not yet mark [OK] is reachable this turn, else ''.

    ``payable`` maps hand instance ids to Arena's autotap verdict for this
    window; cards already [OK] need no note.
    """
    potential = turn_mana_potential(state)
    if potential is None or not potential.base_sources:
        return ""
    payable = payable or {}
    plain: list[str] = []
    enabled: list[str] = []
    for card in state.get("hand") or []:
        if not isinstance(card, dict) or _is_land(card) or payable.get(card.get("instance_id")) is True:
            continue
        if potential.enabler is not None and card is potential.enabler:
            continue
        cost = _cost(card, 0)
        if cost is None or cost[0] == 0:
            continue
        label = f"{card.get('name')} {card.get('mana_cost')}"
        if _payable(potential.base_sources, cost):
            # Arena said not now: the land drop, creature taps or sacrifices close the gap.
            plain.append(label)
        elif potential.enabler is not None and (
            _payable(potential.enabler_post_sources, cost)
            if potential.enabler_post_sources
            else _payable(
                potential.base_sources + potential.enabler_sources,
                _joint(cost, potential.enabler_cost),
            )
        ):
            enabled.append(label)
    if not plain and not enabled:
        return ""
    with_enabler = bool(enabled)
    total = potential.total_with_enabler if with_enabler else potential.base_total
    parts = list(potential.parts) + ([potential.enabler_part] if with_enabler else [])
    steps = list(potential.steps) + (potential.enabler_steps if with_enabler else [])
    lines = [
        "MANA REACHABLE THIS TURN (deterministic sequencing; Arena's [OK] tags count only mana tappable "
        f"right now): up to {total} = " + " + ".join(parts) + ".",
    ]
    unlocked = plain + enabled
    lines.append("  Unlocks (not [OK] in this window): " + "; ".join(unlocked) + ".")
    order = (
        steps
        + ["tap creatures and sacrifice last"]
        + [f"Cast {name.rsplit(' {', 1)[0]}" for name in unlocked[:1]]
    )
    lines.append("  Order: " + " -> ".join(order) + ". Spending mana on any other spell first forfeits this.")
    return "\n".join(lines)
