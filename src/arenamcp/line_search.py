"""Bounded, deterministic multi-turn line search over a ``BoardModel``.

The board assessment used to project one greedy line (``_schedule`` plus
``_project``) that never modelled our attacks, the opponent's life, which land
to play or a modal card's mode. This module compares candidate lines instead.
A line is our turn T (land, casts and modes, attack), their attack, our turn
T+1, their attack, a greedy T+2 and their third attack. T is expanded
exhaustively until the soft deadline (one child per action key first), T+1
with a beam (``groups`` T steps, the top ``k_next`` cast sets, ``width``
continuations kept), T+2 greedily. Today's greedy line (no attacks) always runs
as the pinned baseline: another line replaces it only when it is better in
outcome class or death/win timing, or by at least ``LINE_TOL`` in value.

The opponent (``line_search_moves.ParanoidOpponent``) is paranoid but
uninventive: if ANY of its attack policies kills us the line is dead there (a
lethal attack is never filtered out); otherwise it takes the non-suicidal one
worst for us. It deploys nothing, draws nothing and casts no tricks (v1), but
plays a land each turn for its landfall creatures (since 2026-10-19), and its
creatures grow on its life gain and draws and its drain engines hit us
(``line_search_moves.TheirEngines``, since 2026-10-19); an
unparsed or 'other' mode of a modal card is worth 0; no unknown card is ever
invented. ``proxy_outcome`` replays a line with +2/+0 on their biggest attacker
as a robustness check.

Combat goes through ``board_assessment._combat_life`` (the combat solver's
best blocks), so flying/reach, menace, trample, deathtouch and "can't be
blocked" are the solver's, and so are its known gaps: first strike counts on
both sides, double-strike blockers and marked combat damage are not
modelled. Lifelink is: attackers and blockers heal their side with the combat
damage (since 2026-10-19, match 41753907: a 4/4 lifelink flier the lines
raced as if it gained nothing).

Scores are (class, timing, V): WIN 2 (sooner is better), ALIVE 1, DEAD 0
(later is better), then V = u(life) - 0.6 opp life + material + 0.3 hand + a
race term on the top leaves. The constants are hand-tuned (no learned model).
Lines are ranked by ``Line.ranked``: the score, except that a distant win (on
our third turn, T+2, which is greedy and blind to their new cards, or one
finished by greedy rollout) ranks as an alive line valued with only the damage
dealt on T (ledger #158, match be1a945f T10: "hold, lethal on T14" beat
attacking them from 12 to 5). And when none of our creatures can block any of
their creatures that threaten us (all fliers), holding back buys nothing: the
posture is to attack (``_posture``).

Pure and deterministic: no I/O, no LLM, nothing logged above DEBUG; it reads
only planner-snapshot facts. The soft limit is a deterministic work budget
(``budget``: combat solves plus node expansions, ``line_search_moves.WORK_BUDGET``):
past it the remaining T steps are finished by greedy rollout (``bounded``),
so the same board always gives the same lines. Only the hard cap is a clock
(``time.perf_counter`` before every node expansion): past ``hard_ms`` the best
line so far is returned, the baseline at worst (``truncated``: callers keep
today's greedy facts).
"""

from __future__ import annotations

import dataclasses
import logging
import re
import time
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from arenamcp.board_assessment import (
    ClockEngines,
    TurnProjection,
    _body,
    _budget_turns,
    _cast_text,
    _controller,
    _enters_tapped,
    _int,
    _is_creature,
    _kills,
    _line_search_enabled,
    _mana_source,
    _name,
    _reach_or_flying,
    _schedule,
    _seats,
    _simulate_attacks,
    _source_card,
    _text,
    _threats,
    _types,
    face_damage,
    life_loss,
    lifelink_drain,
    search_hints,
)
from arenamcp.board_model import BoardModel, build_board_model
from arenamcp.combat_keywords import (
    ability_keywords,
    attached_granted_keywords,
    attachments_by_host,
    has_combat_keyword,
    is_creature_modified,
    is_creature_now,
    modified_conditional_keywords,
    printed_abilities_suppressed,
    printed_combat_keywords,
)
from arenamcp.combat_loss import infect_source
from arenamcp.combat_protection import (
    damage_is_unpreventable,
    protected_from_source,
    protection_qualities,
    source_colors,
)
from arenamcp.cost_reduction import _STATIC_REDUCER, _reduction_for, _static_reducers, reduced_mana_value
from arenamcp.line_search_moves import (
    ALIVE,
    DEAD,
    LABELS,
    NOTHING,
    WIN,
    Deadline,
    HandSpell,
    Moves,
    Node,
    OpponentModel,
    ParanoidOpponent,
    Step,
    Variant,
    _bodies,
    bullets,
    classify,
    hand_info,
    hold_punishers,
    make_tokens,
    mode_label,
    mode_sweep,
    swept_now,
    token_specs,
    unmodelled_effect,
)
from arenamcp.mulligan_policy import _pip_matching

logger = logging.getLogger(__name__)

# The baseline (or its T step) stays the pick within this value band.
LINE_TOL = 1.5
# Attack vs hold posture needs this value gap (same class and timing).
POSTURE_MARGIN = 3.0
_RACE_HORIZON = 4
_RACE = 15.0
# compare_modes: instance ids of the tokens a forced mode makes before T.
_ROOT_TOKEN_IDS = 800_000_000

_COMBAT_KEYWORD_BITS: dict[str, int] = {
    kw: 1 << idx
    for idx, kw in enumerate(
        (
            "deathtouch",
            "defender",
            "double strike",
            "first strike",
            "flying",
            "haste",
            "hexproof",
            "indestructible",
            "lifelink",
            "menace",
            "reach",
            "shroud",
            "trample",
            "vigilance",
            "infect",
        )
    )
}
_FLAG_UNBLOCKABLE = 1 << 15
_FLAG_CAN_ATTACK = 1 << 16
_FLAG_CAN_BLOCK = 1 << 17
_FLAG_SICK = 1 << 18


def _norm_counter_name(kind: Any) -> str:
    low = str(kind).lower().removeprefix("countertype_")
    if low in ("p1p1", "+1/+1"):
        return "p1p1"
    if low in ("m1m1", "-1/-1"):
        return "m1m1"
    return low


def canonical_counters(body: dict) -> tuple:
    """Return a canonical, sortable, hashable representation of a body's counters."""
    counters = body.get("counters")
    if counters is None:
        raw = body.get("_card")
        if isinstance(raw, dict):
            counters = raw.get("counters")
    if not counters:
        return ()
    if isinstance(counters, dict):
        numeric: dict[str, int | float] = {}
        other: list[tuple[str, int, str]] = []
        for k, v in counters.items():
            if not v:
                continue
            name = _norm_counter_name(k)
            if isinstance(v, int) and not isinstance(v, bool):
                numeric[name] = numeric.get(name, 0) + v
            elif isinstance(v, float):
                val = int(v) if v.is_integer() else v
                numeric[name] = numeric.get(name, 0) + val
            else:
                other.append((name, 1, str(v)))
        items: list[tuple] = [(name, 0, val) for name, val in numeric.items() if val]
        items.extend(other)
        items.sort()
        return tuple(items)
    if isinstance(counters, (list, tuple)):
        return tuple(sorted(str(x) for x in counters))
    return (str(counters),)


def effective_keyword_mask(body: dict, *, has_counters: bool | None = None) -> tuple[int, tuple[str, ...]]:
    """Compact bitmask of effective combat keywords & capabilities, plus extra keywords."""
    raw = body.get("_card")
    raw = raw if isinstance(raw, dict) else body
    oracle_val = body.get("oracle_text")
    if oracle_val is None and raw is not body:
        oracle_val = raw.get("oracle_text")
    suppressed = printed_abilities_suppressed(body) or (raw is not body and printed_abilities_suppressed(raw))
    oracle = "" if suppressed else str(oracle_val or "")
    mask = 0
    for kw in printed_combat_keywords(oracle):
        bit = _COMBAT_KEYWORD_BITS.get(kw)
        if bit:
            mask |= bit
    mod_kws = modified_conditional_keywords(oracle)
    if mod_kws:
        modified = has_counters if has_counters is not None else bool(canonical_counters(body))
        if modified or is_creature_modified(body):
            for kw in mod_kws:
                bit = _COMBAT_KEYWORD_BITS.get(kw)
                if bit:
                    mask |= bit
    raw_keywords = body.get("keywords")
    if raw_keywords is None and raw is not body:
        raw_keywords = raw.get("keywords")
    extra: set[str] | None = None
    for raw_kw in raw_keywords or ():
        kw = str(raw_kw).lower()
        bit = _COMBAT_KEYWORD_BITS.get(kw)
        if bit:
            mask |= bit
        elif kw:
            if extra is None:
                extra = set()
            extra.add(kw)
    if (
        not suppressed
        and not (mask & _COMBAT_KEYWORD_BITS["infect"])
        and infect_source(body if body.get("oracle_text") is not None else raw)
    ):
        mask |= _COMBAT_KEYWORD_BITS["infect"]
    if body.get("_unblockable") or body.get("cant_be_blocked"):
        mask |= _FLAG_UNBLOCKABLE
    if body.get("_can_attack", True):
        mask |= _FLAG_CAN_ATTACK
    if body.get("_can_block", True):
        mask |= _FLAG_CAN_BLOCK
    if body.get("_sick"):
        mask |= _FLAG_SICK
    return mask, (tuple(sorted(extra)) if extra else ())


def active_protection_key(body: dict) -> tuple:
    """Canonical key for active protection qualities, source colors, and prevention flags."""
    raw = body.get("_card")
    raw = raw if isinstance(raw, dict) else body
    colors = source_colors(body)
    color_key = (False, ()) if colors is None else (True, tuple(sorted(colors)))
    prot_players = body.get("protection_from_players")
    if prot_players is None and raw is not body:
        prot_players = raw.get("protection_from_players")
    player_key = tuple(sorted(str(p) for p in prot_players)) if prot_players else ()
    removed = body.get("removed_abilities")
    if removed is None and raw is not body:
        removed = raw.get("removed_abilities")
    removed_key = tuple(sorted(str(r).lower() for r in removed)) if removed else ()
    return (
        bool(body.get("_protection_future")),
        color_key,
        tuple(sorted(protection_qualities(body))),
        bool(damage_is_unpreventable(body)),
        player_key,
        removed_key,
    )


def body_search_key(body: dict) -> tuple:
    """Canonical immutable combat/search identity for one body dict."""
    power = body.get("power")
    toughness = body.get("toughness")
    power_key = (power is not None, int(power) if power is not None else 0)
    toughness_key = (toughness is not None, int(toughness) if toughness is not None else 0)
    counters_key = canonical_counters(body)
    return (
        body["instance_id"],
        power_key,
        toughness_key,
        int(body.get("_counter_shift") or 0),
        counters_key,
        effective_keyword_mask(body, has_counters=bool(counters_key)),
        active_protection_key(body),
        int(body.get("_ward") or 0),
        int(body.get("_combat_damage") or 0),
    )


def _source_attr(source: Any, name: str, default: Any = None) -> Any:
    if isinstance(source, dict):
        return source.get(name, default)
    return getattr(source, name, default)


def _canonical_source_field(value: Any) -> tuple:
    """Normalize an optional mana-source attribute into a homogeneous sortable tuple."""
    if value is None or value == "" or value == () or value == [] or value == {} or value is False:
        return ()
    if isinstance(value, bool):
        return ("bool", int(value))
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        return ("float", value)
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, (set, frozenset)):
        return ("set", tuple(sorted(_canonical_source_field(v) for v in value)))
    if isinstance(value, (list, tuple)):
        return ("seq", tuple(_canonical_source_field(v) for v in value))
    if isinstance(value, dict):
        return ("dict", tuple(sorted((str(k), _canonical_source_field(v)) for k, v in value.items())))
    return ("other", str(value))


def rock_search_key(rock: Any) -> tuple:
    """Canonical immutable identity for one modeled mana rock / mana source."""
    produces = _source_attr(rock, "produces")
    if produces is None:
        produces = _source_attr(rock, "colors")
    colors = tuple(sorted(str(c) for c in produces)) if produces else ()
    quantity = _source_attr(rock, "quantity")
    if quantity is None:
        quantity = _source_attr(rock, "amount", 1)
    try:
        quantity_int = int(quantity)
    except (TypeError, ValueError):
        quantity_int = 1
    creature_iid = _source_attr(rock, "creature_iid")
    creature_key = (creature_iid is not None, int(creature_iid) if creature_iid is not None else 0)
    tapped = bool(_source_attr(rock, "tapped", False) or _source_attr(rock, "is_tapped", False))
    consumed = bool(_source_attr(rock, "consumed", False))
    restrictions = _source_attr(rock, "activation_restrictions")
    if restrictions is None:
        restrictions = _source_attr(rock, "restrictions")
    if restrictions is None:
        restrictions = _source_attr(rock, "restriction")
    sacrifice = bool(_source_attr(rock, "sacrifice", False) or _source_attr(rock, "sacrifices", False))
    cost = _source_attr(rock, "usage_cost")
    if cost is None:
        cost = _source_attr(rock, "sacrifice_cost")
    if cost is None:
        cost = _source_attr(rock, "cost")
    return (
        str(_source_attr(rock, "name", "") or ""),
        colors,
        quantity_int,
        creature_key,
        tapped,
        consumed,
        _canonical_source_field(restrictions),
        sacrifice,
        _canonical_source_field(cost),
    )


def played_search_key(played: Iterable[Any]) -> tuple:
    """Canonical immutable identity for lands played earlier in the line."""
    return tuple(
        sorted(
            (
                str(_source_attr(s, "name", "") or ""),
                tuple(sorted(str(c) for c in (_source_attr(s, "produces") or ()))),
            )
            for s in played
        )
    )


def _build_node_sig(
    node: Node,
    *,
    ours_key: tuple,
    theirs_key: tuple,
    rocks_key: tuple,
    returning_key: tuple,
) -> tuple:
    return (
        node.k,
        node.our_life,
        node.opp_life,
        ours_key,
        theirs_key,
        node.our_tapped,
        node.their_tapped,
        node.entered,
        node.hand,
        tuple(x.iid for x in node.lands),
        tuple(c.get("instance_id") for c in node.persistent),
        played_search_key(node.played),
        rocks_key,
        returning_key,
        node.dead_at,
        node.win_at,
        node.overkill,
        node.block,
        node.walkers,
        node.our_loss,
        node.opponent_loss,
        node.opponent_discards,
        node.draws,
        bool(node.history and node.history[0].cast_trigger_lethal),
        node.fact_permanents,
        round(node.risk_penalty, 4),
    )


# ('land', (colors, enters_tapped)), ('cast', iid, mode), ('cycle', iid),
# ('nocast',), ('attack', frozenset(ids)), ('noattack',), ('block', variant).
# Cast and cycle ids are the lowest instance id of that card name in hand (a
# commander's: its own command-zone id); a cast carries both its mode key and
# ('cast', iid, None).
ActionKey = tuple


@dataclass(frozen=True)
class Line:
    """Our next turns, their attacks between them, and the outcome."""

    steps: tuple[Step, ...]
    cls: int
    timing: int
    v: float
    dead_at: int | None = None  # their attack that kills us, counted like dead_in
    dead_turn: int | None = None
    win_at: int | None = None  # our attack that kills them (1 = T)
    win_turn: int | None = None
    now_life: int | None = None  # our life after their attack already under way
    block: str = ""  # root block variant when their attackers were declared
    baseline: bool = False
    complete: bool = True  # False: finished by greedy rollout past the soft deadline
    aliases: frozenset = frozenset()  # keys of other T steps reaching the same board
    # A distant or greedy-tail win (``distant_win``) valued as alive with only T's damage (#158).
    distant_v: float | None = None
    _leaf: Any = field(default=None, repr=False, compare=False)
    unsupported: tuple[str, ...] = ()

    @property
    def score(self) -> tuple[int, int, float]:
        return (self.cls, self.timing, self.v)

    @property
    def ranked(self) -> tuple[int, int, float]:
        """The key lines are ranked by: ``score``, but a distant win ranks as alive (#158)."""
        if self.cls != DEAD and self.steps and self.steps[0].cast_trigger_lethal:
            # Keep the observed-board outcome, but prefer a surviving line
            # whose next combat survives a single opposing cast trigger too.
            if self.cls == WIN and self.distant_v is None:
                return (ALIVE, -1, self.timing)
            return (ALIVE, -2, self.distant_v if self.distant_v is not None else self.v)
        if self.distant_v is not None:
            return (ALIVE, 0, self.distant_v)
        return self.score

    @property
    def outcome(self) -> str:
        if self.unsupported:
            return "unknown"
        if any(s.public_response for s in self.steps) and not (self.cls == WIN and self.win_at == 1):
            return "unknown"  # response choice used one-turn value, not horizon minimax
        return {WIN: "win", ALIVE: "alive", DEAD: "dead"}[self.cls]

    @property
    def first_sig(self) -> tuple:
        """The root block variant and T step: lines with the same one start alike."""
        return (self.block, self.steps[0].sig if self.steps else None)

    @property
    def first_actions(self) -> frozenset:
        keys = set(self.steps[0].keys if self.steps else ()) | set(self.aliases)
        if self.block:
            keys.add(("block", self.block))
        return frozenset(keys)

    def lives(self) -> list[int]:
        """Our life after each of their attacks in this line, the one under way first."""
        lives = [self.now_life] if self.now_life is not None else []
        return lives + [s.life_after for s in self.steps if s.life_after is not None]

    def outcome_text(self) -> str:
        prefix = ""
        if any(s.public_response for s in self.steps) and not (self.cls == WIN and self.win_at == 1):
            prefix = "conditional on the one-turn response policy: "
        if self.steps and self.steps[0].cast_trigger_lethal:
            prefix += "one opposing noncreature cast threatens lethal first; otherwise "
        return prefix + self._outcome_text()

    def _outcome_text(self) -> str:
        """'lethal on T15' / 'dead on T15' / 'survives (life 7, 5, 8; opponent at 17)'."""
        if self.unsupported:
            return "unsupported forecast: " + "; ".join(self.unsupported)
        if self.cls == WIN:
            if self._leaf is not None and self._leaf.opp_life > 0:
                cause = (
                    "poison"
                    if self._leaf.opponent_loss.lost
                    else ("failed draw" if self._leaf.opponent_loss.draw_loses else "combat-hit trigger")
                )
                return f"win by {cause} on T{self.win_turn}"
            return f"lethal on T{self.win_turn}"
        if self.cls == DEAD:
            if self._leaf is not None and self._leaf.our_life > 0:
                cause = (
                    "poison"
                    if self._leaf.our_loss.lost
                    else ("failed draw" if self._leaf.our_loss.draw_loses else "combat-hit trigger")
                )
                return f"dead to {cause} on T{self.dead_turn}"
            return f"dead on T{self.dead_turn}"
        lives = ", ".join(str(life) for life in self.lives())
        opp = next((s.opp_life_after for s in reversed(self.steps) if s.opp_life_after is not None), None)
        return f"survives (life {lives}" + (f"; opponent at {opp})" if opp is not None else ")")

    def summary(self, max_chars: int = 110) -> str:
        """'<T step>; then <T+1 step> — <outcome>', short enough for narration."""
        outcome = self.outcome_text()
        if not self.steps:
            head = "no blocks" if self.block == "none" else "their attack now"
        else:
            head = self.steps[0].text()
            if len(self.steps) > 1 and (self.steps[1].casts or self.steps[1].attack or self.steps[1].cycles):
                head += f"; then {self.steps[1].text()}"
        room = max_chars - len(outcome) - 3
        if len(head) > room:
            head = head[: max(0, room - 1)].rstrip(" ,;+") + "…"
        return f"{head} — {outcome}"

    def as_payload(self) -> dict[str, Any]:
        return {
            "summary": self.summary(),
            "outcome": self.outcome,
            "dead_at": self.dead_at,
            "win_at": self.win_at,
            "now_life": self.now_life,
            "complete": self.complete,
            "distant": self.distant_v is not None,
            "unsupported": list(self.unsupported),
            "block": self.block,
            "value": round(float(self.v), 2),
            "steps": [
                {
                    "turn": s.turn,
                    "label": s.label,
                    "land": s.land,
                    "casts": list(s.casts),
                    "modes": dict(s.modes),
                    "cycles": list(s.cycles),
                    "attack": list(s.attack),
                    "held": list(s.held),
                    "targets": dict(s.targets),
                    "public_response": s.public_response,
                    "cast_trigger_lethal": s.cast_trigger_lethal,
                    "opponent_discards": s.opponent_discards,
                    "life_after": s.life_after,
                    "opp_life_after": s.opp_life_after,
                }
                for s in self.steps
            ],
        }


def _unmodelled_mark(line: Line, unmodelled: Collection[str]) -> str:
    """' (X not modelled)' for the casts of ``line`` named in ``unmodelled``, else ''."""
    names = sorted({name for step in line.steps for name in step.casts if name in unmodelled})
    return f" ({', '.join(names)} not modelled)" if names else ""


def _deployment(line: Line) -> tuple[int, int, int, int]:
    """The T step's (creature bodies cast, colours available, instants kept, mana left unspent):
    the tie-break behind the score.

    Two lines with exactly the same outcome class, timing and value differ
    only in what T puts on the board and keeps in reserve: the one that casts
    more creature bodies, then the one that spends fewer instant-speed spells
    (the same kill with a sorcery keeps the instant for their turn), then the
    one that leaves more mana open (the dearer spell stays castable next
    turn, the mana answers their turn), wins. Before this (2026-10-08,
    recorded game T10 with the model down) "Codie + Necromancer" and
    "Geist + Necromancer" tied at 43.6 and the summary text decided: the
    6-mana pair over the 5-mana pair. 2026-10-19 (match 17a32d51 T5, ledger
    #124): "Shock (on Emberheart Challenger)" and "Iroh's Demonstration (on
    Emberheart Challenger)" tied to within float noise, and the cheaper Shock
    led on mana left.
    """
    step = line.steps[0] if line.steps else None
    if step is None or not step.plays:
        return (0, 0)
    _land, casts, _ids = step.plays
    bodies = sum(1 for var, _target in casts if var.kind == "cast" and (var.body is not None or var.tokens))
    spent = sum(var.mana_value for var, _target in casts if var.kind == "cast")
    instants = sum(1 for var, _target in casts if var.kind == "cast" and var.instant and var.body is None)
    # A land drop that adds a colour (more distinct colours among T's sources)
    # beats a repeat of one we have: bug 2026-10-09 07:58 played a fifth
    # Forest over the Mountain and stranded a {U/R} spell on a tie.
    colours = len(set(step.colors) - {"C"})
    return (bodies, colours, -instants, step.mana - spent)


def _order(line: Line) -> tuple:
    """Sort key, higher is better: the ranked score, WIN over ALIVE on a tie, the T step's
    deployment, then a stable text tiebreak."""
    return (
        *line.ranked,
        1 if line.cls == WIN else 0,
        _deployment(line),
        tuple(-ord(c) for c in line.summary()),
    )


def distant_win(node: Node) -> bool:
    """A win the search can't vouch for: on our third turn (T+2, played greedily, their new cards
    and tricks unmodelled) or later, or one finished by greedy rollout (ledger #158)."""
    return node.win_at is not None and (node.win_at >= 3 or node.rolled)


@dataclass
class LineSearchResult:
    """The search's lines and the facts the strategic layer derives from them."""

    best: Line
    baseline: Line
    lines: list[Line]  # top 5 with distinct T steps, best first
    first_action: dict  # ActionKey -> best line whose T step has it
    now_life: int | None
    dead_now: bool
    dead_in: int | None  # the best line's dead_at (their attacks until we die)
    dead_in_greedy: int | None  # the baseline's, through the same transition
    all_dead_at_first: bool  # every T step dies to their very next attack
    exact_first_attack: bool  # root complete, every first-attack block search exhaustive
    only_survivor: bool  # exactly one T step survives (exact root) while others die
    only_first_attack_survivor: bool
    posture: str  # lethal / attack / hold / either
    posture_reason: str
    nodes: int
    combats: int
    elapsed_ms: float
    bounded: bool
    truncated: bool
    model: BoardModel = field(repr=False, compare=False)
    _search: Any = field(default=None, repr=False, compare=False)
    # The greedy line dies but the best line survives, and it is not the only survivor.
    greedy_dies: bool = False
    unsupported: tuple[str, ...] = ()
    choice_caveats: tuple[str, ...] = ()
    cast_trigger_risk: bool = False  # at least one first-turn choice exposes us to lethal

    def stats(self) -> dict[str, Any]:
        return {
            "nodes": self.nodes,
            "combats": self.combats,
            "ms": round(self.elapsed_ms, 1),
            "bounded": self.bounded,
            "truncated": self.truncated,
        }

    def prompt_line(
        self, max_chars: int = 320, *, unmodelled: Collection[str] = (), pending: Collection[str] = ()
    ) -> str:
        """One 'LINES ...' line for a per-decision prompt.

        ``unmodelled`` (card names): a line casting one of them is marked
        "(X not modelled)", its outcome undervalues that cast. ``pending`` (our
        stack objects, ``board_assessment._our_pending``): the lines read the
        board before they resolve, which the line says.
        """
        if self.unsupported:
            return ("LINES UNSUPPORTED: " + "; ".join(self.unsupported))[:max_chars]
        head = "LINES (2-turn search, greedy 3rd; their new cards/tricks not modelled): "
        if self.cast_trigger_risk:
            head = "LINES (one opposing noncreature spell could pump their attackers to lethal): "
        if self.choice_caveats:
            head = "LINES (bounded public sacrifice choices; advisory): "
        label = "best"
        if self.truncated:
            head = head.replace("LINES (", "LINES (search interrupted; ", 1)
            label = "greedy line" if self.best is self.baseline else "best completed line"
        parts = [f"{label} {self.best.summary()}{_unmodelled_mark(self.best, unmodelled)}"]
        parts += [
            f"alt {line.summary(90)}{_unmodelled_mark(line, unmodelled)}"
            for line in self.lines
            if line.first_sig != self.best.first_sig
        ][:2]
        if self.baseline.first_sig != self.best.first_sig:
            parts.append(f"greedy {self.baseline.outcome_text()}")
        tail = f" — before our pending {', '.join(pending)} resolves" if pending else ""
        text = head + " | ".join(parts) + tail
        while len(text) > max_chars and len(parts) > 1:
            parts.pop()
            text = head + " | ".join(parts) + tail
        return text if len(text) <= max_chars else text[: max_chars - 1] + "…"

    def to_projections(self) -> list[TurnProjection]:
        """The best line as the assessment's lookahead rows (T, T+1, T+2)."""
        steps = list(self.best.steps)
        if (
            self._search is not None
            and self.best._leaf is not None
            and len(steps) < len(LABELS)
            and not getattr(self._search, "_sacrifice_enabled", False)
        ):
            steps += self._search.fill_steps(self.best._leaf, len(steps), len(LABELS) - len(steps))
        names = {f.name for f in dataclasses.fields(TurnProjection)}
        rows = []
        for index, step in enumerate(steps[: len(LABELS)]):
            values = {
                "label": step.label,
                "turn": step.turn,
                "mana": step.mana,
                "colors": step.colors,
                "land": step.land,
                "casts": list(step.casts),
                "castable": list(step.castable),
                "life_after": step.life_after,
                "opponent_creatures_after": step.their_creatures_after,
                "source_colors": list(step.source_colors),
                # Defaulted fields the assessment adds for the line search.
                "attack": list(step.attack),
                "opp_life_after": step.opp_life_after,
                "modes": dict(step.modes),
                "held": ", ".join(step.held),
                "posture": self.posture if index == 0 else "",
                "post_combat": list(step.post_combat),
            }
            rows.append(TurnProjection(**{k: v for k, v in values.items() if k in names}))
        return rows


@dataclass
class PlanEvaluation:
    line: Line | None
    budgets: list[dict]  # [{turn, label, mana, colors, source_colors}] for the planned turns
    issues: list[str]
    # Planned casts whose effect (or noted mode) the search does not model, as
    # "T: Elemental Uprising (its tokens)" / "T: Archive Arbiter (choose: destroy …): mode
    # not modelled": the replayed line undervalues them, so it is no verdict on the plan.
    unmodelled: list[str] = field(default_factory=list)


@dataclass
class ModeComparison:
    source: str
    lines: dict[str, Line]  # option_id -> best line with that mode
    results: dict[str, LineSearchResult]
    modes: dict[str, str]  # option_id -> 'gain 4 life' / removal text / 'other'
    contingent: list[str]  # what an unmodelled 'other' mode might answer
    # option_id -> names of their creatures a removal or sweep mode kills as it resolves, in its
    # best line's run (a removal mode's target, a sweep mode's every victim: ledger #87).
    kills: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        """Every mode got a line and no search hit its hard deadline."""
        return len(self.lines) == len(self.modes) and not any(r.truncated for r in self.results.values())


@dataclass(eq=False)
class _Group:
    """One T step (after any root block variant) and what the search learned past it."""

    order: int
    node: Node  # after the T step and their attack
    keys: frozenset
    text: str
    attacks: bool  # the T step attacks
    aliases: set = field(default_factory=set)
    leaves: list = field(default_factory=list)
    line: Line | None = None


def _after_our_pending(model: BoardModel) -> BoardModel:
    """``model`` with our own pending stack damage resolved: the board the search's root starts from.

    2026-10-19 12:54:13 (match 17a32d51 T5, ledger #122): with our Shock on
    the stack aimed at Emberheart Challenger, the lines still offered Iroh's
    Demonstration and Lightning Strike "on Emberheart Challenger", a creature
    already dying. Their creatures the damage kills (``our_stack_doomed``)
    are gone and its damage to the opponent (``our_stack_face``) is dealt,
    unless that alone is lethal (the spell ends the game; nothing to plan).
    Our creature spells on the stack already enter at the root
    (``our_stack_bodies``). The result has both fields cleared, so resolving
    it again changes nothing.
    """
    doomed, face = model.our_stack_doomed, model.our_stack_face
    if not doomed and not face:
        return model
    face = face if face < model.opp_life else 0

    def alive(bodies):
        return None if bodies is None else tuple(b for b in bodies if b["instance_id"] not in doomed)

    return dataclasses.replace(
        model,
        opp_life=model.opp_life - face,
        battlefield=tuple(c for c in model.battlefield if _int(c.get("instance_id")) not in doomed)
        + model.our_stack_returns,
        theirs=alive(model.theirs),
        untapped_theirs=alive(model.untapped_theirs),
        first_their_attackers=alive(model.first_their_attackers),
        our_stack_doomed=frozenset(),
        our_stack_face=0,
        our_stack_returns=(),
    )


class _Search(Moves):
    def __init__(
        self,
        model: BoardModel,
        *,
        groups: int,
        width: int,
        k_next: int,
        live_synergies: Iterable[Iterable[int]] = (),
        **kwargs: Any,
    ) -> None:
        from arenamcp.entry_draw_projection import model_reasons as entry_draw_reasons
        from arenamcp.sacrifice_continuation import UnsupportedContinuation

        # Check before aggregate pending damage removes a draw punisher without
        # resolving its order relative to a creature entering from the stack.
        if reasons := entry_draw_reasons(model):
            raise UnsupportedContinuation("; ".join(reasons))
        model = _after_our_pending(model)
        super().__init__(model, **kwargs)
        self.groups, self.width, self.k_next = max(1, groups), max(1, width), max(0, k_next)
        explicit_syn = tuple(
            tuple(sorted({int(g) for g in grp if type(g) is int and g > 4}))
            for grp in (live_synergies or ())
            if grp
        )
        self.synergy_groups = tuple(
            grp for grp in (explicit_syn or getattr(model, "synergy_groups", ())) if len(grp) >= 2
        )
        self._race_memo: dict = {}
        self._body_key_memo: dict[int, tuple[dict, tuple]] = {}
        self._rock_key_memo: dict[int, tuple[Any, tuple]] = {}
        # Their growth and drains count in their clock (ledger #128-#133, #143); ours in ours.
        self._race_engines = (
            ClockEngines(self.engines.static_drain, outlet=self.outlet)
            if (self.growers or self.drains or self.token_engines or self.outlet)
            else None
        )
        ours_engines = getattr(self.model, "our_engines", None)
        self._race_our_engines = (
            ClockEngines(ours_engines.static_drain)
            if ours_engines is not None
            and (
                ours_engines.static_drain or any(b.get("_drain") or b.get("_growth") for b in self.model.ours)
            )
            else None
        )

    def baseline(self, root: Node) -> Node:
        """Today's greedy line (``_budget_turns`` + ``_schedule``, no attacks) through this transition."""
        model = self.model
        budgets = _budget_turns(
            model.our_turn, model.turn, list(model.sources_now), list(model.sources_all),
            list(model.hand_lands), model.land_drop_now and not model.t_instant_only,
            list(model.our_permanents),
        )  # fmt: skip
        # In the search's own (name) order, so the pick never depends on the hand's order.
        copies = [self.spells[i].spell for i in self.hand0]
        schedule = _schedule(
            copies, budgets, survival=self.survival, theirs=list(model.theirs), ours=list(model.ours),
            instant_only_first=self.our_turn and model.t_instant_only,
        )  # fmt: skip
        index_of = {id(self.spells[i].spell): i for i in self.hand0}
        node = root
        for k, (budget, casts) in enumerate(zip(budgets, schedule, strict=False)):
            if node.terminal:
                break
            land = next((x for x in node.lands if x.name == budget.get("land")), None)
            if None in self.land_options(node):
                land = None
            choice = []
            life = node.our_life
            taken: set = set()  # as _project: each removal takes the best target the earlier ones left
            for spell in casts:
                hs = self.spells[index_of[id(spell)]]
                var = hs.plain
                if var is None or hs.index not in node.hand or var.loss >= life:
                    continue
                if self.banned(hs, self.bans(node)):
                    continue  # "you can't cast permanent spells" from a body cast earlier in the line
                if k == 0 and self.our_turn and model.t_instant_only and not var.instant:
                    continue
                target = None
                if var.reach is not None:
                    killable = [
                        b
                        for b in node.theirs
                        if b["instance_id"] not in taken and self.kills(var.reach, b, node.ours)
                    ]
                    if killable:
                        target = max(killable, key=lambda b: (b["power"], b["toughness"]))
                        taken.add(target["instance_id"])
                    elif var.body is None:
                        continue  # nothing left to remove: kept in hand (the search holds it too)
                life -= var.loss
                choice.append((var, target))
            # Cast order as the search enumerates it (creatures/non-requiring spells before
            # targeted Auras/pumps), then drop unplayable targeted casts before begin().
            choice.sort(
                key=lambda item: (bool(item[0].requires_our_creature), node.hand.index(item[0].spell))
            )
            if choice and not self._legal_cast_order(node.ours, tuple(choice)):
                choice = [item for item in choice if not item[0].requires_our_creature]
            if not self.supported_casts(node, tuple(choice)):
                choice = []
            mid = self.begin(node, land, tuple(choice))
            options, _possible = self.attack_choices(mid)
            node = self.finish(mid, options[0] if options[0][0] == "declared" else ("none", ()), greedy=True)
        return node

    def race(self, node: Node) -> float:
        """R: +15/our clock when it is no slower than theirs, else -15/their clock (horizon 4)."""
        key = (
            self._bodies_key(node.ours),
            self._bodies_key(node.theirs),
            node.their_tapped,
            node.our_life,
            node.opp_life,
        )
        found = self._race_memo.get(key)
        if found is None:
            open_blockers = [b for b in node.theirs if b["instance_id"] not in node.their_tapped]
            # Each side's lifelink attacks heal it between the other side's attacks.
            ours, _ = _simulate_attacks(
                list(node.ours), list(node.theirs), node.opp_life,
                first_attackers=None, first_blockers=open_blockers, horizon=_RACE_HORIZON,
                drain=lifelink_drain(list(node.theirs), list(node.ours), node.our_life),
                engines=self._race_our_engines,
            )  # fmt: skip
            theirs, _ = _simulate_attacks(
                list(node.theirs), list(node.ours), node.our_life,
                first_attackers=None, first_blockers=None, horizon=_RACE_HORIZON,
                drain=lifelink_drain(list(node.ours), list(node.theirs), node.opp_life),
                engines=self._race_engines,
            )  # fmt: skip
            if ours is not None and (theirs is None or ours <= theirs):
                found = _RACE / ours
            else:
                found = -_RACE / theirs if theirs is not None else 0.0
            self._race_memo[key] = found
        return found

    def _t0_opp(self, node: Node) -> int:
        """Opponent life after the first turn pair (k=0), falling back to ``model.opp_life``."""
        first = node.history[0] if node.history else None
        if first is not None:
            if first.opp_life_end is not None:
                return first.opp_life_end
            if first.opp_life_after is not None:
                return first.opp_life_after
        return self.model.opp_life

    def distant_value(self, node: Node) -> float | None:
        """A distant win's value as an alive line that dealt only T's damage (``distant_win``):
        the leaf's board and life, their life after T (``_t0_opp``), the race term from there."""
        if not distant_win(node):
            return None
        opp_now = self._t0_opp(node)
        if opp_now <= 0:
            return None  # (not distant: T itself kills)
        alive = dataclasses.replace(node, opp_life=opp_now, win_at=None, win_turn=None, overkill=0)
        value = self._alive_base_value(alive)
        race = 0.0 if self.past_soft() or self.truncated else self.race(alive)
        return float(value + race)

    def line(
        self,
        node: Node,
        *,
        race: float = 0.0,
        baseline=False,
        aliases=frozenset(),
        _v_override: float | None = None,
        _distant_v: float | None = None,
        _has_distant_v: bool = False,
    ) -> Line:
        cls, timing, v = self.score(node)
        line_v = (
            float(_v_override)
            if (_v_override is not None and cls == ALIVE)
            else (float(v + race) if cls == ALIVE else float(v))
        )
        return Line(
            distant_v=_distant_v if _has_distant_v else self.distant_value(node),
            steps=tuple(node.history),
            cls=cls,
            timing=timing,
            v=line_v,
            dead_at=node.dead_at,
            dead_turn=node.dead_turn,
            win_at=node.win_at,
            win_turn=node.win_turn,
            now_life=node.now_life,
            block=node.block,
            baseline=baseline,
            complete=not node.rolled and not self.public_unmodelled and not self.public_responses,
            aliases=frozenset(aliases),
            _leaf=node,
        )

    # -- driver -----------------------------------------------------------------------------

    def run(self) -> LineSearchResult:
        self.free = True  # their attack under way and the baseline always finish
        roots = self.roots()
        if roots[0][1].dead_at is not None:
            return self._dead_now(roots[0][1])
        base_leaf = self.baseline(roots[0][1])
        self.free = False
        groups: list[_Group] = []
        root_complete = False
        survived_on_cutoff = 0
        try:
            root_complete = self._root_groups(roots, groups)
            chosen, extra = self._pick(groups, base_leaf)
            self._expand(chosen, extra)
        except Deadline as cutoff:
            self.truncated = True
            survived_on_cutoff = cutoff.survived_attacks
        result = self._result(groups, base_leaf, root_complete, survived_on_cutoff)
        self.free = True  # later calls (to_projections) must never raise Deadline
        return result

    def _synergy_keys(self, node: Node, casts: tuple) -> set:
        if not getattr(self, "synergy_groups", ()) or not casts:
            return set()
        cast_gids = {
            gid
            for var, _ in casts
            if (
                gid := (
                    self.spells[var.spell].spell.card.get("original_grp_id")
                    or self.spells[var.spell].spell.card.get("base_grp_id")
                    or self.spells[var.spell].spell.card.get("grp_id")
                )
            )
            and type(gid) is int
        }
        if not cast_gids:
            return set()
        board_gids = {
            gid
            for b in node.ours
            if type(gid := (b.get("original_grp_id") or b.get("base_grp_id") or b.get("grp_id"))) is int
        }
        combined = board_gids | cast_gids
        return {
            ("synergy", idx)
            for idx, group in enumerate(self.synergy_groups)
            if set(group) <= combined and bool(set(group) & cast_gids)
        }

    def _root_groups(self, roots, groups: list[_Group]) -> bool:
        """Every T step after each root: one per action key first, then by spell value."""
        pairs = []
        for block, node in roots:
            extra = {("block", block)} if block else set()
            if node.terminal:
                pairs.append((-1e9, block, node, None, (), frozenset(extra)))
                continue
            instant_only = self.our_turn and self.model.t_instant_only
            for land in self.land_options(node):
                _base, sources = self.sources(node, land)
                for casts in self.cast_sets(node, sources, instant_only=instant_only):
                    keys = frozenset(self.play_keys(land, casts) | self._synergy_keys(node, casts) | extra)
                    value = self.choice_value(
                        casts, node.theirs, self.gained_at_start(node), node.ours, estimate_risk=(node.k == 0)
                    )
                    pairs.append((value, block, node, land, casts, keys))
        pairs.sort(key=lambda pair: (-round(pair[0], 6), self._pair_text(pair)))
        covered: set = set()
        first, rest = [], []
        for pair in pairs:  # coverage: the best pair for each key not yet seen goes first
            (first if not pair[5] <= covered else rest).append(pair)
            covered |= pair[5]
        by_sig: dict = {}
        for order, pair in enumerate(first + rest):
            if order and self.past_soft():
                self.bounded = True
                return False
            _value, _block, node, land, casts, keys = pair
            if node.terminal:
                children = [(keys, False, node)]
            else:
                mid = self.begin(node, land, casts)
                children = (
                    (
                        keys | {("attack", frozenset(ids)) if ids else ("noattack",)},
                        bool(ids),
                        self.finish(mid, (n, ids)),
                    )
                    for n, ids in self.attack_choices(mid)[0]
                )
            for child_keys, attacks, child in children:
                if child.history and child.history[0].public_response:
                    child_keys = keys | child.history[0].keys
                    attacks = bool(child.history[0].attack)
                sig = self._node_sig(child) if type(self)._sig is _Search._sig else self._sig(child)
                if sig in by_sig:  # a transposition: same board, other T step
                    by_sig[sig].aliases |= child_keys
                    continue
                text = f"{self._pair_text(pair)}|{child.history[0].attack if child.history else ''}"
                by_sig[sig] = _Group(len(groups), child, frozenset(child_keys), text, attacks)
                groups.append(by_sig[sig])
        return True

    def _pair_text(self, pair) -> str:
        _value, block, _node, land, casts, _keys = pair
        return f"{block}|{land.name if land else ''}|{self.choice_text(casts)}"

    def _bodies_key(self, bodies) -> tuple:
        if not bodies:
            return ()
        memo = self._body_key_memo
        keys = []
        for body in bodies:
            bid = id(body)
            cached = memo.get(bid)
            if cached is not None and cached[0] is body:
                keys.append(cached[1])
            else:
                key = body_search_key(body)
                memo[bid] = (body, key)
                keys.append(key)
        keys.sort()
        return tuple(keys)

    def _rocks_key(self, rocks) -> tuple:
        if not rocks:
            return ()
        memo = self._rock_key_memo
        keys = []
        for rock in rocks:
            rid = id(rock)
            cached = memo.get(rid)
            if cached is not None and cached[0] is rock:
                keys.append(cached[1])
            else:
                key = rock_search_key(rock)
                memo[rid] = (rock, key)
                keys.append(key)
        keys.sort()
        return tuple(keys)

    def _node_sig(self, node: Node) -> tuple:
        return _build_node_sig(
            node,
            ours_key=self._bodies_key(node.ours),
            theirs_key=self._bodies_key(node.theirs),
            rocks_key=self._rocks_key(node.rocks),
            returning_key=self._bodies_key(node.returning),
        )

    @staticmethod
    def _sig(node: Node) -> tuple:
        return _build_node_sig(
            node,
            ours_key=tuple(sorted(body_search_key(b) for b in node.ours)),
            theirs_key=tuple(sorted(body_search_key(b) for b in node.theirs)),
            rocks_key=tuple(sorted(rock_search_key(r) for r in node.rocks)),
            returning_key=tuple(sorted(body_search_key(b) for b in node.returning)),
        )

    def _rank(self, group: _Group) -> tuple:
        cls, timing, v = self.score(group.node)
        return (-cls, -timing, -round(v, 6), group.text, group.order)

    def _pick(self, groups: list[_Group], base_leaf: Node) -> tuple[list[_Group], list[_Group]]:
        """Up to ``groups`` T steps: the baseline's, the best per action key, then by 1-ply score."""
        ordered: list[_Group] = []
        if base_leaf.history:
            sig = (base_leaf.block, base_leaf.history[0].sig)
            ordered += [g for g in groups if g.node.history and (g.node.block, g.node.history[0].sig) == sig][
                :1
            ]
        # The solver's own blocks first: the facts come from them (other block variants are advisory).
        main = [g for g in groups if g.node.block in ("", "best")]
        keyed: list[_Group] = []
        for subset in (main, [g for g in groups if g.node.block not in ("", "best")]):
            best_per_key: dict = {}
            for group in subset:
                for key in group.keys | group.aliases:
                    if key not in best_per_key or self._rank(group) < self._rank(best_per_key[key]):
                        best_per_key[key] = group
            keyed += sorted({id(g): g for g in best_per_key.values()}.values(), key=self._rank)
        for group in keyed + sorted(main, key=self._rank) + sorted(groups, key=self._rank):
            if group not in ordered:
                ordered.append(group)
        chosen = ordered[: self.groups]
        return chosen, [g for g in keyed if g not in chosen]  # keys past the cap: greedy rollout

    def _expand(self, chosen: list[_Group], extra: list[_Group]) -> None:
        for index, group in enumerate((*chosen, *extra)):
            kids = []
            rolled = False
            try:
                if group.node.terminal:
                    group.leaves = [group.node]
                elif index >= len(chosen) or self.past_soft():
                    rolled = True
                    cheap = self.past_soft()
                    if index < len(chosen):
                        self.bounded = True
                    leaf = self.rollout(group.node, cheap=cheap)
                    group.leaves = [dataclasses.replace(leaf, rolled=True)]
                else:
                    kids.extend(self._next(group.node))
                    kids.sort(key=lambda item: (tuple(-x for x in self.score(item[1])), item[0]))
                    for _text, kid in kids[: self.width]:
                        group.leaves.append(self.rollout(kid, cheap=self.past_soft()))
            except Deadline as cutoff:
                # Only a returned finish() has resolved the opponent's policy.
                # Keep its terminal/horizon evidence if a later sibling expires.
                for _text, kid in kids:
                    cutoff.observe(kid)
                group.leaves.extend(
                    dataclasses.replace(leaf, rolled=True) if rolled else leaf for leaf in cutoff.completed
                )
                raise

    def _next(self, node: Node) -> Iterator[tuple[str, Node]]:
        """T+1: land classes x (the top ``k_next`` cast sets + none) x attacks."""
        for land in self.land_options(node):
            _base, sources = self.sources(node, land)
            sets = self.cast_sets(node, sources, instant_only=False)
            for casts in [c for c in sets if c][: self.k_next] + [()]:
                mid = self.begin(node, land, casts)
                for attack in self.attack_choices(mid)[0]:
                    text = f"{land.name if land else ''}|{self.choice_text(casts)}|{attack[1]}"
                    yield text, self.finish(mid, attack)

    def _result(
        self, groups: list[_Group], base_leaf: Node, root_complete: bool, survived_on_cutoff: int
    ) -> LineSearchResult:
        if self.truncated:
            for group in groups:
                if group.node.terminal and not group.leaves:
                    group.leaves = [group.node]
        expanded = [g for g in groups if g.leaves]
        all_leaves = [leaf for g in expanded for leaf in g.leaves] + [base_leaf]
        # When any distant_win (evaluated at k=0 opp life without empirical tiebreak) competes with
        # ALIVE leaves, keep any ALIVE leaf (including baseline) from leapfrogging or tie-breaking
        # ahead of distant_floor unless that ALIVE leaf strictly beats distant_floor on k=0 opp life.
        distant_values: dict[int, float | None] = {}
        distant_floor: float | None = None
        for leaf in all_leaves:
            if distant_win(leaf):
                dv = self.distant_value(leaf)
                distant_values[id(leaf)] = dv
                if dv is not None and not (leaf.history and leaf.history[0].cast_trigger_lethal):
                    if distant_floor is None or dv > distant_floor:
                        distant_floor = dv
        can_race = not self.truncated and not self.past_soft()
        eval_nodes: dict[int, Node] = {}
        cap_bases: dict[int, float] = {}
        pre_races: dict[int, float] = {}
        for leaf in all_leaves:
            if leaf.terminal:
                continue
            eval_node = leaf
            if distant_floor is not None:
                opp0 = self._t0_opp(leaf)
                t0_node = dataclasses.replace(leaf, opp_life=opp0) if leaf.opp_life < opp0 else leaf
                t0_base = self._alive_base_value(t0_node)
                if not can_race:
                    if t0_base <= distant_floor:
                        eval_node = t0_node
                        cap_bases[id(leaf)] = t0_base
                elif t0_base + 15.0 <= distant_floor:
                    eval_node = t0_node
                    cap_bases[id(leaf)] = t0_base
                elif t0_base - 15.0 <= distant_floor:
                    r0 = self.race(t0_node)
                    if t0_base + r0 <= distant_floor:
                        eval_node = t0_node
                        cap_bases[id(leaf)] = t0_base
                        pre_races[id(leaf)] = r0
            eval_nodes[id(leaf)] = eval_node
        alive = sorted(
            (leaf for leaf in all_leaves if not leaf.terminal),
            key=lambda leaf: (
                -(cap_bases[id(leaf)] if id(leaf) in cap_bases else self.score(eval_nodes[id(leaf)])[2]),
            ),
        )
        races: dict[int, float] = {}
        if can_race:
            # The race term needs two horizon-4 clocks per leaf: top leaves only.
            for leaf in alive[: 2 * self.width] + ([] if base_leaf.terminal else [base_leaf]):
                if self.past_soft():
                    self.bounded = True
                    break
                lid = id(leaf)
                races[lid] = pre_races[lid] if lid in pre_races else self.race(eval_nodes[lid])
        floor = min(races.values()) if races else 0.0  # leaves without R get the worst one seen

        def _build_line(node: Node, *, is_baseline: bool = False, aliases=frozenset()) -> Line:
            lid = id(node)
            race_val = races.get(lid, pre_races.get(lid, floor))
            v_override: float | None = None
            if lid in cap_bases:
                cap_base = cap_bases[lid]
                if node.opp_life == self._t0_opp(node):
                    cap_base = min(cap_base, float(self.score(node)[2]))
                v_override = float(cap_base + race_val)
            return self.line(
                node,
                race=race_val,
                baseline=is_baseline,
                aliases=aliases,
                _v_override=v_override,
                _distant_v=distant_values.get(lid),
                _has_distant_v=(lid in distant_values),
            )

        baseline = _build_line(base_leaf, is_baseline=True)
        for group in expanded:
            group.line = max(
                (_build_line(leaf, aliases=group.aliases) for leaf in group.leaves),
                key=_order,
            )
        ranked = sorted((g.line for g in expanded), key=_order, reverse=True)
        # Block variants are advisory: the facts come from the solver's own blocks.
        main = [g for g in groups if g.node.block in ("", "best")]
        best = self._pick_best([line for line in ranked if line.block in ("", "best")], baseline)
        lines, seen = [best], {best.first_sig}
        for line in ranked + [baseline]:
            if len(lines) < 5 and line.first_sig not in seen:
                seen.add(line.first_sig)
                lines.append(line)
        first_action: dict = {}
        for line in [baseline] + ranked:
            for key in line.first_actions:
                if key not in first_action or line.ranked > first_action[key].ranked:
                    first_action[key] = line
        dead_in = best.dead_at
        if self.truncated and dead_in is not None:
            # A completed losing line is still useful. Its death turn cannot
            # represent the search when only the baseline was evaluated, or
            # another unfinished line has already survived that attack.
            only_baseline = best is baseline and not any(
                group.line and group.line.first_sig != baseline.first_sig for group in main
            )
            survived = max(
                (group.node.attacks for group in main if group.node.dead_at is None),
                default=0,
            )
            if only_baseline or max(survived_on_cutoff, survived) >= dead_in:
                dead_in = None
        exact_root = root_complete and not self.truncated
        # A T step's node has seen their first attack after T (or died to the one under way).
        dead_first = [g for g in main if g.node.dead_at is not None]
        survive_first = {self._content(g) for g in main if g.node.dead_at is None}
        # Each T step's best line, or its 1-ply node when the beam never expanded it.
        lives = {id(g): (g.line.cls != DEAD) if g.leaves else g.node.dead_at is None for g in main}
        survivors = {self._content(g) for g in main if lives[id(g)]}
        some_die = not all(lives.values())
        only = best.cls != DEAD and exact_root and some_die and len(survivors) == 1
        posture, reason = self._posture([g for g in main if g.leaves], best)
        return LineSearchResult(
            best=best,
            baseline=baseline,
            lines=lines,
            first_action=first_action,
            now_life=best.now_life,
            dead_now=False,
            dead_in=None if self.public_responses or self.public_unmodelled else dead_in,
            dead_in_greedy=None if self.public_responses or self.public_unmodelled else baseline.dead_at,
            all_dead_at_first=exact_root and bool(main) and all(g.node.dead_at == 1 for g in main),
            exact_first_attack=exact_root and self.exact_first,
            only_survivor=only,
            greedy_dies=best.cls != DEAD and baseline.cls == DEAD and not only,
            only_first_attack_survivor=exact_root and len(survive_first) == 1 and bool(dead_first),
            posture=posture,
            posture_reason=reason,
            nodes=self.nodes,
            combats=self.combats,
            elapsed_ms=(time.perf_counter() - self.started) * 1000,
            bounded=self.bounded,
            truncated=self.truncated,
            model=self.model,
            _search=self,
            choice_caveats=tuple(sorted(self.choice_caveats)),
            cast_trigger_risk=any(g.node.history and g.node.history[0].cast_trigger_lethal for g in main),
        )

    def _pick_best(self, ranked: list[Line], baseline: Line) -> Line:
        """The top line, unless it edges out the baseline's T step (then the baseline) by < LINE_TOL.

        The greedy line is pinned: another T step must beat the best line
        starting with the baseline's T step in outcome class or timing, or by
        LINE_TOL in value; that line in turn must beat the baseline the same
        way. Close calls (G1_T8: Theorix Metamage or Tetsuko first) keep
        today's pick.
        """
        from arenamcp.combat_keywords import has_combat_keyword

        def dominates(a: Line, b: Line) -> bool:
            # Keep hysteresis for real tradeoffs, not redundant burn or strictly better
            # cast-order permutations of the same turn-T spell set (#263, NN7).
            x, y = a._leaf, b._leaf
            if x is None or y is None or a.cls != ALIVE or b.cls != ALIVE:
                return False
            if len(a.steps) != len(b.steps) or not a.steps:
                return False
            if x.risk_penalty > y.risk_penalty:
                return False
            equal = (
                "k",
                "abs_turn",
                "theirs",
                "our_tapped",
                "their_tapped",
                "lands",
                "played",
                "rocks",
                "returning",
                "walkers",
                "our_loss",
                "opponent_loss",
                "persistent",
            )
            if any(getattr(x, field) != getattr(y, field) for field in equal):
                return False
            if not set(x.hand).issuperset(y.hand):
                return False

            def _kw_tuple(body):
                return (
                    *(
                        has_combat_keyword(body, kw)
                        for kw in (
                            "flying",
                            "lifelink",
                            "deathtouch",
                            "trample",
                            "first strike",
                            "double strike",
                            "menace",
                            "reach",
                            "vigilance",
                            "indestructible",
                            "haste",
                        )
                    ),
                    bool(body.get("_unblockable")),
                    bool(body.get("_can_attack", True)),
                    bool(body.get("_can_block", True)),
                )

            def _bodies_dominate(xs, ys, x_entered, y_entered):
                if len(xs) < len(ys):
                    return False
                by_kw: dict[tuple[bool, ...], list[tuple[int, int, int, int, int]]] = {}
                for idx, bx in enumerate(xs):
                    fid = bx.get("_fact_iid", bx.get("instance_id"))
                    by_kw.setdefault(_kw_tuple(bx), []).append(
                        (idx, fid, bx["power"], bx["toughness"], x_entered.get(bx["instance_id"], -1))
                    )
                y_items = []
                for by in ys:
                    kw = _kw_tuple(by)
                    fid = by.get("_fact_iid", by.get("instance_id"))
                    y_ent = y_entered.get(by["instance_id"], -1)
                    needs_fid = fid in self._fact_triggers
                    candidates = [
                        (0 if bx_fid == fid else 1, (p - by["power"]) + (t - by["toughness"]), idx)
                        for idx, bx_fid, p, t, bx_ent in by_kw.get(kw, ())
                        if p >= by["power"]
                        and t >= by["toughness"]
                        and bx_ent <= y_ent
                        and (not needs_fid or bx_fid == fid)
                    ]
                    if not candidates:
                        return False
                    candidates.sort()
                    y_items.append([idx for _, _, idx in candidates])
                y_items.sort(key=len)
                match_x: dict[int, int] = {}

                def _dfs(yi, seen):
                    for xi in y_items[yi]:
                        if xi in seen:
                            continue
                        seen.add(xi)
                        prev = match_x.get(xi)
                        if prev is None or _dfs(prev, seen):
                            match_x[xi] = yi
                            return True
                    return False

                return all(_dfs(yi, set()) for yi in range(len(y_items)))

            same_t_perm = (
                a.steps[0].casts != b.steps[0].casts
                and sorted(a.steps[0].casts) == sorted(b.steps[0].casts)
                and len(x.ours) >= len(y.ours)
                and sum(b["power"] for b in x.ours) >= sum(b["power"] for b in y.ours)
                and sum(b["toughness"] for b in x.ours) >= sum(b["toughness"] for b in y.ours)
                and _bodies_dominate(x.ours, y.ours, dict(x.entered), dict(y.entered))
            )
            if same_t_perm:
                if not {s_idx for s_idx, _ in x.fact_permanents}.issuperset(
                    {s_idx for s_idx, _ in y.fact_permanents}
                ):
                    return False
            elif x.entered != y.entered or x.fact_permanents != y.fact_permanents:
                return False
            if x.ours != y.ours and not same_t_perm:
                return False
            for k_idx, (left, right) in enumerate(zip(a.steps, b.steps, strict=True)):
                if (
                    left.life_after is None
                    or right.life_after is None
                    or left.life_after < right.life_after
                    or left.their_creatures_after != right.their_creatures_after
                    or ((not same_t_perm or k_idx > 0) and left.attack != right.attack)
                    or (
                        right.opp_life_after is not None
                        and (left.opp_life_after is None or left.opp_life_after > right.opp_life_after)
                    )
                ):
                    return False
            x_pt = sum(b["power"] + b["toughness"] for b in x.ours)
            y_pt = sum(b["power"] + b["toughness"] for b in y.ours)
            return (
                x.our_life >= y.our_life
                and x.opp_life <= y.opp_life
                and x.draws >= y.draws
                and (
                    x.our_life > y.our_life
                    or x.opp_life < y.opp_life
                    or x.draws > y.draws
                    or set(x.hand) > set(y.hand)
                    or len(x.ours) > len(y.ours)
                    or x_pt > y_pt
                )
            )

        def close(a: Line, b: Line) -> bool:
            return (
                a.ranked[:2] == b.ranked[:2] and a.ranked[2] - b.ranked[2] < LINE_TOL and not dominates(a, b)
            )

        top = ranked[0] if ranked else baseline
        anchor = max(
            [baseline] + [line for line in ranked if line.first_sig == baseline.first_sig], key=_order
        )
        if top.first_sig != anchor.first_sig and close(top, anchor):
            top = anchor
        return baseline if top.ranked[:2] < baseline.ranked[:2] or close(top, baseline) else top

    @staticmethod
    def _content(group: _Group) -> tuple:
        """A T step's plays without its land drop or attack: lines that differ only in those count
        as one (which land and whether to attack are the posture's and the lookahead's facts)."""
        return tuple(
            sorted(repr(k) for k in group.keys | group.aliases if k[0] not in ("land", "attack", "noattack"))
        )

    def _posture(self, groups: list[_Group], best: Line) -> tuple[str, str]:
        if self.lethal_now or (best.cls == WIN and best.win_at == 1):
            who = ", ".join(best.steps[0].attack) if best.steps else ""
            return "lethal", f"attack{f' with {who}' if who else ''} for lethal"
        if self.truncated:
            return "either", "Search stopped before comparing all attack lines."
        attacking = [g.line for g in groups if g.attacks]
        holding = [g.line for g in groups if not g.attacks]
        if not attacking or not holding:
            return "either", "" if attacking else "no attack available"
        top, hold = max(attacking, key=_order), max(holding, key=_order)
        reason = (
            f"attack with {', '.join(top.steps[0].attack)}: {top.outcome_text()}; hold: {hold.outcome_text()}"
        )
        # Ledger #180 (c0af235f T8/T12): Faramir draws them a card on each turn we hold (and makes
        # three 1/1s on each we attack): what holding costs, net, weighs on lines that end alike.
        cost, punished = hold_punishers(self.model)
        if punished:
            reason += f"; {punished}"
        unblockable = self._holding_worthless(top)
        if (
            unblockable
            and top.cls != DEAD
            and not (hold.ranked[0] == WIN and hold.ranked[:2] > top.ranked[:2])
        ):
            # Ledger #158 (be1a945f T10): their Lathliss and Ureni fly and nothing of ours blocks
            # either; the creatures kept home only waited while the attack dealt 7.
            return "attack", f"{reason}; holding back blocks nothing ({unblockable})"
        if top.ranked[:2] != hold.ranked[:2]:
            posture = "attack" if top.ranked[:2] > hold.ranked[:2] else "hold"
        elif abs(top.ranked[2] - (hold.ranked[2] - cost)) >= POSTURE_MARGIN:
            posture = "attack" if top.ranked[2] > hold.ranked[2] - cost else "hold"
        else:
            return "either", "attacking and holding end alike"
        return posture, reason

    def _holding_worthless(self, top: Line) -> str:
        """Why keeping creatures home buys nothing for their next attack, or ''.

        Their creatures that threaten us (power 2 or more, able to attack) are
        all ones no creature of ours can block (fliers against no flier or
        reach, "can't be blocked"), and the attack ``top`` deals damage now.
        """
        from arenamcp.combat_keywords import can_be_blocked_by, has_combat_keyword

        def blocks(attacker: dict, blocker: dict) -> bool:
            if attacker["_unblockable"]:
                return False
            if has_combat_keyword(attacker, "flying") and not _reach_or_flying(blocker):
                return False
            return can_be_blocked_by(attacker, blocker)

        model = self.model
        step = top.steps[0] if top.steps else None
        if step is None or step.opp_life_after is None or step.opp_life_after >= model.opp_life:
            return ""
        threats = [b for b in model.theirs if b["power"] >= 2 and b["_can_attack"]]
        blockers = [b for b in model.ours if b["_can_block"]]
        if not threats or not blockers:
            return ""
        try:
            if any(blocks(a, b) for a in threats for b in blockers):
                return ""
        except Exception:
            return ""
        return f"none of ours can block {', '.join(sorted({a['name'] for a in threats}))}"

    def _dead_now(self, node: Node) -> LineSearchResult:
        line = self.line(node, baseline=True)
        return LineSearchResult(
            best=line,
            baseline=line,
            lines=[],
            first_action={},
            now_life=node.now_life,
            dead_now=True,
            dead_in=1,
            dead_in_greedy=1,
            all_dead_at_first=True,
            exact_first_attack=True,
            only_survivor=False,
            only_first_attack_survivor=False,
            posture="either",
            posture_reason="their attack under way is lethal",
            nodes=self.nodes,
            combats=self.combats,
            elapsed_ms=(time.perf_counter() - self.started) * 1000,
            bounded=False,
            truncated=False,
            model=self.model,
            _search=self,
            choice_caveats=tuple(sorted(self.choice_caveats)),
        )


# --- public API ----------------------------------------------------------------------


def search_lines(
    model: BoardModel,
    *,
    survival: bool,
    lethal_now: bool,
    soft_ms: float | None = None,
    hard_ms: float = 350.0,
    groups: int = 16,
    width: int = 2,
    k_next: int = 4,
    opponent: OpponentModel | None = None,
    budget: int | None = None,
    live_synergies: Iterable[Iterable[int]] = (),
) -> LineSearchResult:
    """Search our lines over T, T+1 (and a greedy T+2) against the paranoid opponent.

    ``budget`` (work units, default ``WORK_BUDGET``) is the deterministic soft
    limit; ``soft_ms`` is its legacy form (120 ms = the default budget).
    """
    from arenamcp.attack_tax import UnsupportedAttackTaxProjection
    from arenamcp.sacrifice_continuation import UnsupportedContinuation

    search = None
    started = time.perf_counter()
    try:
        search = _Search(
            model, survival=survival, lethal_now=lethal_now, soft_ms=soft_ms, hard_ms=hard_ms, groups=groups,
            width=width, k_next=k_next, opponent=opponent, budget=budget, live_synergies=live_synergies,
        )  # fmt: skip
        result = search.run()
    except (UnsupportedContinuation, UnsupportedAttackTaxProjection) as error:
        reasons = (str(error),)
        line = Line((), ALIVE, 0, 0.0, complete=False, unsupported=reasons)
        return LineSearchResult(
            best=line,
            baseline=line,
            lines=[],
            first_action={},
            now_life=None,
            dead_now=False,
            dead_in=None,
            dead_in_greedy=None,
            all_dead_at_first=False,
            exact_first_attack=False,
            only_survivor=False,
            only_first_attack_survivor=False,
            posture="either",
            posture_reason="public forecast unsupported",
            nodes=getattr(search, "nodes", 0),
            combats=getattr(search, "combats", 0),
            elapsed_ms=(time.perf_counter() - started) * 1000,
            bounded=True,
            truncated=True,
            model=model,
            unsupported=reasons,
        )
    logger.debug(
        "line search: %s (nodes=%d, combats=%d, %.1f ms%s%s)", result.best.summary(), result.nodes,
        result.combats, result.elapsed_ms, ", bounded" if result.bounded else "",
        ", truncated" if result.truncated else "",
    )  # fmt: skip
    return result


def _hand_key(card: dict, state: dict) -> int:
    ids = [
        _int(c.get("instance_id")) or 0
        for c in state.get("hand") or []
        if isinstance(c, dict) and c.get("name") == card.get("name")
    ]
    return min(ids) if ids else _int(card.get("instance_id")) or 0


def action_key(option: Any, state: dict) -> ActionKey | None:
    """The search's key for one ActionsAvailable option; None for pass and the unmodelled."""
    meta = getattr(option, "meta", None) or {}
    action = str(meta.get("actionType") or "").removeprefix("ActionType_").lower()
    if getattr(option, "option_id", "") == "pass" or action == "pass":
        return None
    source, zone = _source_card(state, meta)
    if not source:
        return None
    if action in ("play", "playland"):
        from arenamcp.land_mana import land_colors

        local = state.get("local_seat_id") or next(
            (p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")), None
        )
        board = [
            c
            for c in state.get("battlefield") or []
            if c.get("controller_seat_id", c.get("owner_seat_id")) == local
        ]
        known_board = board if local is not None and isinstance(state.get("battlefield"), list) else None
        return ("land", (land_colors(source, board), _enters_tapped(source, known_board)))
    if action == "cast" and str(meta.get("alternative") or "").lower() == "sneak":
        # The Sneak cast after blocks (ledger #156): not the card's ordinary cast.
        if zone == "command":
            return ("sneak", _int(source.get("instance_id")) or 0)
        return ("sneak", _hand_key(source, state)) if zone == "hand" else None
    if zone == "command":
        # Our commander, cast from the command zone: the search keys it by its own instance id.
        return ("cast", _int(source.get("instance_id")) or 0, None) if action == "cast" else None
    if zone == "exile" and action == "cast":
        from arenamcp.offered_casts import offered_cost

        return (
            ("cast", _int(source.get("instance_id")) or 0, None)
            if offered_cost(meta, source) is not None
            else None
        )
    if zone != "hand":
        return None
    if action == "cast":
        return ("cast", _hand_key(source, state), None)
    label = str(getattr(option, "label", "") or "").lower()
    if action == "activate" and "cycling" in label and hand_info(source).landcycling is not None:
        return ("cycle", _hand_key(source, state))
    return None


def _sibling(result: LineSearchResult, **kwargs: Any) -> _Search:
    """A fresh search on ``result``'s board with the same settings, free of deadlines."""
    base = result._search
    search = _Search(
        result.model, survival=base.survival, lethal_now=base.lethal_now, budget=10**9, hard_ms=1e9,
        groups=base.groups, width=base.width, k_next=base.k_next, opponent=base.opponent,
        root_effect=base.root_effect, **kwargs,
    )  # fmt: skip
    search.free = True
    search.replay = True
    return search


def _root(search: _Search, block: str = "") -> Node:
    roots = dict(search.roots())
    return roots.get(block) or roots.get("best") or next(iter(roots.values()))


def proxy_outcome(result: LineSearchResult | None, line: Line | None) -> Line | None:
    """``line``'s own choices replayed with +2/+0 on their biggest attacker each attack.

    The boost applies only while their hand may hold a trick (hand >= 1 or
    unknown); later turns the line never reached play greedily. None when no
    replay is possible.
    """
    if result is None or line is None or result._search is None:
        return None
    try:
        search = _sibling(result, proxy=True)
        node = _root(search, line.block)
        for step in line.steps:
            if node.terminal:
                break
            land, casts, ids = step.plays
            land = next((x for x in node.lands if land is not None and x.iid == land.iid), None)
            playable = []
            for var, target in casts:
                if var.spell not in node.hand:
                    continue
                if var.walker:  # burn at a planeswalker: the same one, at its loyalty in this replay
                    found = next((w for w in node.walkers if w[0] == target["instance_id"]), None)
                    if found is not None:
                        playable.append((var, search.walker_body(*found)))
                    continue
                if target is not None:
                    same = [b for b in node.theirs if b["instance_id"] == target["instance_id"]]
                    target = (
                        same or search.targets(var.reach, node.theirs, node.their_tapped, node.ours) or [None]
                    )[0]
                    if target is None and var.body is None:
                        continue  # a creature still enters when its trigger finds no target
                playable.append((var, target))
            mid = search.begin(node, land, tuple(playable))
            allowed = {i for _n, option in search.attack_choices(mid)[0] for i in option}
            # A planeswalker attack keeps its split ("at:<walker>:<attackers>").
            replay = step.walker_attack or "replay"
            node = search.finish(mid, (replay, tuple(i for i in ids if i in allowed)))
        return search.line(search.rollout(node))
    except Exception:  # never let the robustness check break a decision
        logger.debug("proxy replay failed", exc_info=True)
        return None


def _plan_index(raw: dict, position: int, first_turn: int) -> int:
    label = str(raw.get("label") or raw.get("turn") or "").replace(" ", "").upper()
    if label in LABELS:
        return LABELS.index(label)
    turn = _int(raw.get("turn"))
    if turn is not None and turn >= first_turn and (turn - first_turn) % 2 == 0:
        return (turn - first_turn) // 2
    return position


def _plain(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


_SWEEP_MODAL_RE = re.compile(r"•|\bchoose (?:one|two|three|x|up to)\b")
_SWEEP_RETURN_RE = re.compile(r"\breturns?\b[^.\n]*\b(?:to|onto) the battlefield\b")
_SWEEP_OWN_ETB_RE = re.compile(r"^when (?:~|this [a-z]+|cardname) enters(?: the battlefield)?,\s*")
_SWEEP_EXILE_RE = re.compile(
    r"^(?:then\s+)?exile\s+(?:all|each)\s+creatures?"
    r"(?:\s+and\s+(?:all\s+|each\s+)?(?:planeswalkers?|battles?))?\.?$"
)
_SWEEP_DESTROY_RE = re.compile(
    r"^(?:then\s+)?destroy\s+(?:all|each)\s+creatures?"
    r"(?:\s+and\s+(?:all\s+|each\s+)?(?:planeswalkers?|battles?))?\.?$"
)
_SWEEP_BOUNCE_RE = re.compile(
    r"^(?:then\s+)?return\s+(?:all|each)\s+creatures?\s+to\s+(?:their|its)\s+owners?['’]?s?\s+hands?\.?$"
)
_SWEEP_DAMAGE_RE = re.compile(
    r"^(?:then\s+)?(?:~|this spell|cardname)\s+deals?\s+(?P<n>\d+)\s+damage\s+to\s+each\s+creature"
    r"(?:\s+and\s+each\s+(?:planeswalker|player|opponent))?\.?$"
)
_SWEEP_SHRINK_RE = re.compile(
    r"^(?:then\s+)?(?:all|each)\s+creatures?\s+gets?\s+[-−–]\d+/[-−–](?P<n>\d+)\s+until\s+end\s+of\s+turn\.?$"
)


def _creature_sweeper_effects(card: dict, mode: str = "") -> tuple[tuple[str, int | None], ...]:
    """Narrowly classify unconditional whole-board creature sweeper cast effects.

    Returns a tuple of ``(kind, amount)`` pairs where ``kind`` is ``'exile'``,
    ``'destroy'``, ``'damage'``, or ``'shrink'``, or ``()`` when the spell does
    not unconditionally sweep all creatures (abstaining on one-sided, targeted,
    conditional, subset, blink/return, or unchosen modal spells).
    """
    if not isinstance(card, dict):
        return ()
    text = _cast_text(card)
    if not text or _SWEEP_RETURN_RE.search(text):
        return ()
    if _SWEEP_MODAL_RE.search(text):
        mode_bullets = [part.strip() for part in text.split("•")[1:] if part.strip()]
        if not mode or not mode_bullets:
            return ()
        parts = [mode] + [part.strip() for part in re.split(r"[,;]", mode) if part.strip()]
        matched = [b for b in mode_bullets if any(_same_text(part, b) for part in parts)]
        if len(matched) != 1:
            return ()
        text = matched[0]
        if _SWEEP_RETURN_RE.search(text):
            return ()
    effects: list[tuple[str, int | None]] = []
    for raw_sentence in re.split(r"[.\n;]", text):
        sentence = _SWEEP_OWN_ETB_RE.sub("", " ".join(raw_sentence.split())).strip()
        if not sentence:
            continue
        if _SWEEP_EXILE_RE.match(sentence) or _SWEEP_BOUNCE_RE.match(sentence):
            effects.append(("exile", None))
        elif _SWEEP_DESTROY_RE.match(sentence):
            effects.append(("destroy", None))
        elif (match := _SWEEP_DAMAGE_RE.match(sentence)) is not None:
            effects.append(("damage", int(match.group("n"))))
        elif (match := _SWEEP_SHRINK_RE.match(sentence)) is not None:
            effects.append(("shrink", int(match.group("n"))))
    return tuple(effects)


def _creature_swept_by(
    card: dict,
    spell: dict,
    effects: tuple[tuple[str, int | None], ...],
    *,
    phased_out_now: bool = False,
    attached_indestructible: bool = False,
) -> bool:
    """Whether ``card`` (one of our battlefield creatures) is removed by ``effects``."""
    if not effects or phased_out_now or not is_creature_now(card):
        return False
    indestructible = (
        attached_indestructible
        or has_combat_keyword(card, "indestructible")
        or ("indestructible" in ability_keywords(card.get("ability_grp_ids")))
    )
    toughness = _int(card.get("toughness"))
    for kind, amount in effects:
        if kind == "exile":
            return True
        if kind == "destroy":
            if not indestructible:
                return True
        elif kind == "damage" and amount is not None:
            if toughness is None or toughness > amount:
                continue
            if indestructible and not infect_source(spell):
                continue
            if protected_from_source(card, spell) and not damage_is_unpreventable(spell):
                continue
            return True
        elif kind == "shrink" and amount is not None:
            if toughness is not None and toughness <= amount:
                return True
    return False


def _simple_creature_output(card: dict) -> frozenset[str]:
    if not _is_creature(card):
        return frozenset()
    text = str(card.get("oracle_text") or "").strip().lower()
    match = re.fullmatch(r"\{o?t\}:\s*add (one mana of any color|\{o?([wubrgc])\})\.", text)
    if not match:
        return frozenset()
    return frozenset(match[2].upper() if match[2] else "WUBRG")


def _our_creature_mana_sources(
    our_permanents: Iterable[dict],
    turn: int,
    *,
    battlefield: Iterable[dict] | None = None,
) -> list[tuple[dict, frozenset[str], bool]]:
    """Our battlefield creatures that contribute a mana source on ``turn + 1``.

    Uses the exact ``board_assessment._mana_source(..., turn + 1, ...)`` check
    that populates ``BoardModel.sources_all``, so subtracting swept creatures
    removes only sources the forecast actually counted — including creatures
    that were tapped or summoning-sick on ``turn``.
    """
    perms = [c for c in our_permanents if isinstance(c, dict)]
    all_cards = [c for c in (battlefield if battlefield is not None else perms) if isinstance(c, dict)]
    attached = attachments_by_host(all_cards)
    found: list[tuple[dict, frozenset[str], bool]] = []
    for card in perms:
        if not _is_creature(card):
            continue
        source = _mana_source(card, turn + 1, perms)
        if source is None:
            continue
        iid = _int(card.get("instance_id"))
        card_att = attached.get(iid, []) if iid is not None else []
        att_indestructible = any(kw.lower() == "indestructible" for kw in attached_granted_keywords(card_att))
        found.append((card, frozenset(source.produces), att_indestructible))
    return found


def _swept_creature_ids(
    spell: dict,
    mode: str,
    permanents: list[dict],
    attachments: dict,
    *,
    check_phased: bool,
) -> set[int]:
    """Python identities of projected creatures removed, including cards without Arena IDs."""
    effects = _creature_sweeper_effects(spell, mode)
    if not effects:
        return set()
    return {
        id(card) for card in permanents if _swept_on_board(card, spell, effects, attachments, check_phased)
    }


def _swept_on_board(card, spell, effects, attachments, check_phased):
    return _creature_swept_by(
        card,
        spell,
        effects,
        phased_out_now=bool(check_phased and card.get("is_phased_out")),
        attached_indestructible=any(
            kw.lower() == "indestructible"
            for kw in attached_granted_keywords(attachments.get(_int(card.get("instance_id")), []))
        ),
    )


def _after_replay_sweep(bodies, spell_card, effects, later, attachments, check_phased):
    return [
        body
        for body in bodies
        if body["instance_id"] in later
        or not _swept_on_board(body.get("_card") or body, spell_card, effects, attachments, check_phased)
    ]


def _subtract_source_colors(source_colors: list[str], dropped: Iterable[frozenset[str]]) -> list[str]:
    """Remove one matching source-color entry per swept creature mana source."""
    remaining = list(source_colors)
    for colors in dropped:
        for pos, entry in enumerate(remaining):
            if frozenset(entry) == colors:
                remaining.pop(pos)
                break
    return remaining


def _subtract_mana_sources(sources: list, dropped: Iterable[frozenset[str]]) -> list:
    """Remove one matching ``produces`` source object per swept creature mana source."""
    remaining = list(sources)
    for colors in dropped:
        pos = next(
            (
                i
                for i, src in enumerate(remaining)
                if getattr(src, "land_card", None) is None
                and frozenset(getattr(src, "produces", ())) == colors
            ),
            None,
        )
        if pos is None:
            pos = next(
                (i for i, src in enumerate(remaining) if frozenset(getattr(src, "produces", ())) == colors),
                None,
            )
        if pos is not None:
            remaining.pop(pos)
    return remaining


def evaluate_plan(
    result: LineSearchResult | None,
    steps: list[dict],
    state: dict | None = None,
    *,
    apply_sweeps: bool = True,
) -> PlanEvaluation:
    """A game plan's turns replayed through the search: its line, each turn's mana and the issues.

    Names map to hand instances, first unused copy first (our commander: the
    command-zone card, until a planned turn casts it). A cast may carry a
    note, as the plan's own text writes it: "Archive Arbiter (choose: gain 4
    life)", "Archive Arbiter (gain 4 life)" (CANDIDATE LINES), "Shock (on
    Cadet)", "Shock (choose: …, on opponent)"; or a step may map card names to
    modes in ``modes``. A noted mode is replayed (matched against the mode's
    label or its text); without one, the mode worth most on that board. A
    noted target is preferred when the cast can hit it. Issues: a card not in
    hand, a cast the line's own mana (its land drops and rocks) can't pay, an
    attacker that is summoning-sick. ``unmodelled`` lists the planned casts
    whose effect or noted mode the search can't value (``unmodelled_effect``).
    Turns the plan leaves out play greedily. ``state`` is accepted for
    symmetry; the result's board is used.
    """
    if result is not None and result.unsupported:
        return PlanEvaluation(None, [], [], list(result.unsupported))
    if result is None or result._search is None:
        return PlanEvaluation(None, [], [])
    try:
        return _evaluate_plan(result, steps, state=state, apply_sweeps=apply_sweeps)
    except Exception as error:  # never let plan checking break the plan
        from arenamcp.sacrifice_continuation import UnsupportedContinuation

        if isinstance(error, UnsupportedContinuation):
            return PlanEvaluation(None, [], [], [str(error)])
        logger.debug("plan evaluation failed", exc_info=True)
        return PlanEvaluation(None, [], [])


def _evaluate_plan(
    result: LineSearchResult,
    steps: list[dict],
    *,
    state: dict | None = None,
    apply_sweeps: bool = True,
) -> PlanEvaluation:
    search = _sibling(result)
    planned: dict[int, dict] = {}
    for position, raw in enumerate(steps[: len(LABELS)]):
        if isinstance(raw, dict):
            planned.setdefault(_plan_index(raw, position, search.first_turn), raw)
    bf = state.get("battlefield") if isinstance(state, dict) else None
    creature_mana = (
        _our_creature_mana_sources(search.model.our_permanents, search.model.turn, battlefield=bf)
        if apply_sweeps
        else []
    )
    swept_at: dict[int, int] = {}
    swept_cast_iids: set[int] = set()
    # A replayed wipe can be outside combat search's effect vocabulary.
    # Even then it retires a discount, including for later casts this turn.
    attachments = attachments_by_host(bf or [])
    discount_sources = [c for c in search.model.our_permanents if _static_reducers([c])]
    consumed: set[int] = set()

    def record_sweep(card, mode, effects):
        nonlocal reducers, discount_sources
        turn_sweeps.append((len(casts), card, effects))
        if discount_sources:
            removed = _swept_creature_ids(
                card, mode, discount_sources, attachments, check_phased=node.k == 0 and search.our_turn
            )
            if removed:
                discount_sources = [c for c in discount_sources if id(c) not in removed]
                reducers = _static_reducers([c for c in discount_sources if id(c) in active])

    node = _root(search)
    budgets: list[dict] = []
    issues: list[str] = []
    unmodelled: list[str] = []
    while not node.terminal and node.k < len(LABELS):
        raw = planned.get(node.k)
        if raw is None:
            node = search.greedy_step(node)
            continue
        label = LABELS[node.k]
        land = None
        if _plain(raw.get("land")):
            land = next((x for x in node.lands if _plain(x.name) == _plain(raw.get("land"))), None)
            if land is None or None in search.land_options(node):
                issues.append(f"{label}: land {raw.get('land')} is not playable from hand")
                land = None
        _base, sources = search.sources(node, land)
        dropped_colors = (
            [
                produces
                for cid, (_card, produces, _att_ind) in enumerate(creature_mana)
                if swept_at.get(cid, len(LABELS)) < node.k
            ]
            if apply_sweeps
            else []
        )
        if dropped_colors:
            _base = _subtract_mana_sources(_base, dropped_colors)
            sources = _subtract_mana_sources(sources, dropped_colors)
        if swept_cast_iids:
            sources = [s for s in sources if getattr(s, "creature_iid", None) not in swept_cast_iids]
        casts: list = []
        hand = [i for i in node.hand if i not in consumed]
        unmodelled_mv = 0
        unmodelled_pips: tuple = ()
        turn_sweeps: list[tuple[int, dict, tuple[tuple[str, int | None], ...]]] = []
        # Take the replay's surviving creatures at turn start. A new reducer
        # counts next turn, matching the planner's conservative schedule.
        if discount_sources:
            live = {(body.get("_card") or body).get("instance_id") for body in node.ours}
            discount_sources = [
                c for c in discount_sources if not is_creature_now(c) or c.get("instance_id") in live
            ]
        active = {id(c) for c in discount_sources}
        reducers = _static_reducers(discount_sources)
        names = raw.get("cast") or []
        noted_modes = raw.get("modes") if isinstance(raw.get("modes"), dict) else {}
        for entry in [names] if isinstance(names, str) else names:
            name, mode, aim = _cast_entry(str(entry), {_plain(search.spells[i].name) for i in hand})
            index = next((i for i in hand if _plain(search.spells[i].name) == _plain(name)), None)
            if index is None:
                commander = any(
                    hs.spell.zone == "command" and _plain(hs.name) == _plain(name) for hs in search.spells
                )
                where = "in the command zone (cast earlier)" if commander else "in hand"
                issues.append(f"{label}: {name} is not {where}")
                continue
            hs = search.spells[index]
            if hs.spell.zone != "hand" and search.zone_banned(node.ours, node.theirs):
                issues.append(
                    f"{label}: {hs.name} cannot cast from {hs.spell.zone} "
                    "while an outside-hand restriction remains"
                )
                continue
            mode = mode or next((str(m) for k, m in noted_modes.items() if _plain(k) == _plain(hs.name)), "")
            var, mode_why = _noted_variant(search, hs, node, mode, aim)
            if var is None:
                issues.append(f"{label}: {name} is not modelled")
                # Not cast by the replay (an X spell, a cast that does nothing it values): the plan's
                # line leaves out what the card does, so it can't be judged on it.
                why = unmodelled_effect(hs.spell.card, result)
                if why:
                    unmodelled.append(f"{label}: {hs.name} ({why})")
                if apply_sweeps:
                    effects = _creature_sweeper_effects(hs.spell.card, mode)
                    # A plain Medallion may have no combat variant. Require
                    # its entire rules text to be the unconditional grant.
                    medallion = (
                        "artifact" in str(hs.spell.card.get("type_line") or "").lower()
                        and not is_creature_now(hs.spell.card)
                        and _STATIC_REDUCER.fullmatch(
                            str(hs.spell.card.get("oracle_text") or "").lower().strip()
                        )
                    )
                    if effects or medallion:
                        mv = reduced_mana_value(
                            hs.spell.mana_value,
                            len(hs.spell.pips),
                            _reduction_for(hs.spell.card, hs.spell.pips, reducers),
                        )
                        trial_mv = search.set_cost(node.ours, casts) + unmodelled_mv + mv
                        trial_pips = (
                            tuple(p for v, _ in casts for p in v.pips) + unmodelled_pips + hs.spell.pips
                        )
                        if trial_mv <= len(sources) and (
                            not trial_pips or _pip_matching(trial_pips, sources)
                        ):
                            hand.remove(index)
                            unmodelled_mv += mv
                            unmodelled_pips += hs.spell.pips
                            consumed.add(index)
                            if effects:
                                record_sweep(hs.spell.card, mode, effects)
                            elif medallion:
                                discount_sources.append(hs.spell.card)
                continue
            taken = {t["instance_id"] for _v, t in casts if t is not None}
            options = (
                search.targets(var.reach, node.theirs, node.their_tapped, node.ours)
                if var.reach is not None
                else []
            )
            options = [t for t in options if t["instance_id"] not in taken]
            named = [t for t in options if aim and _plain(t["name"]) == _plain(aim)]
            walker = next((w for w in node.walkers if aim and _plain(w[1]) == _plain(aim)), None)
            burn = next((v for v in hs.walker_vars if v.mode == var.mode), None)
            target = (named or options or [None])[0]
            if walker is not None and burn is not None and not named:
                var, target = burn, search.walker_body(*walker)
            elif aim and not named and var.reach is not None:
                # A piece of a combined kill: each targeted spell pays ward,
                # even when it cannot kill the creature by itself.
                chip = next((c for c in hs.chips if c.mode == var.mode), None)
                body = next((b for b in node.theirs if _plain(b["name"]) == _plain(aim)), None)
                if chip is not None and body is not None and search.burn(chip, body, len(sources)):
                    var, target = chip, body
            if var.kind == "cast" and (discount := _reduction_for(hs.spell.card, var.pips, reducers)):
                # A replay-local variant keeps pips, ward and the spell's own
                # reduction in set_cost without changing the shared candidate.
                var = dataclasses.replace(
                    var, mana_value=reduced_mana_value(var.mana_value, len(var.pips), discount)
                )
            trial = casts + [(var, target)]
            if sum(v.loss for v, _ in trial) >= node.our_life:
                issues.append(f"{label}: {name} costs the life we have left")
                continue
            pips = tuple(p for v, _ in trial for p in v.pips) + unmodelled_pips
            ward = sum(search.ward(t) for _, t in trial if t is not None)
            if search.set_cost(node.ours, trial) + unmodelled_mv > len(sources) or (
                pips and not _pip_matching(pips, sources)
            ):
                colors = "".join(sorted({c for s in sources for c in s.produces if c != "C"})) or "no colours"
                tax = f", including {ward} ward mana" if ward else ""
                issues.append(
                    f"{label}: {name} is unpayable with this line's {len(sources)} mana ({colors}){tax}"
                )
                continue
            hand.remove(index)
            why = unmodelled_effect(hs.spell.card, result)
            if why:
                unmodelled.append(f"{label}: {hs.name} ({why})")
            elif mode_why:
                unmodelled.append(f"{label}: {hs.name} (choose: {mode}): {mode_why}")
            if apply_sweeps and var.body is not None and var.kind == "cast" and not var.rock:
                # Replay vanilla tap abilities even without a compiled card record.
                # The search ties each source to its creature's survival.
                colors = _simple_creature_output(hs.spell.card)
                if colors:
                    var = dataclasses.replace(var, rock=True, rock_produces=colors)
            casts.append((var, target))
            if var.kind == "cast" and not var.ephemeral and _static_reducers([hs.spell.card]):
                discount_sources.append(hs.spell.card)
            if apply_sweeps and var.kind == "cast":
                effects = _creature_sweeper_effects(hs.spell.card, mode)
                if effects:
                    record_sweep(hs.spell.card, mode, effects)
        mid = search.begin(node, land, tuple(casts))
        if dropped_colors:
            mid.base_sources = _subtract_mana_sources(mid.base_sources, dropped_colors)
            mid.sources = _subtract_mana_sources(mid.sources, dropped_colors)
        if swept_cast_iids:
            mid.sources = [s for s in mid.sources if getattr(s, "creature_iid", None) not in swept_cast_iids]
        if turn_sweeps:
            check_phased = node.k == 0 and search.our_turn
            rock_iids = {iid for r in mid.rocks if (iid := getattr(r, "creature_iid", None)) is not None}
            for resolved, spell_card, effects in turn_sweeps:
                # begin() plays the full turn. Creatures cast after this wipe
                # were never in its affected set.
                later = {body["instance_id"] for v, _ in casts[resolved:] for body in _bodies(v)}
                for cid, (card, _produces, att_indestructible) in enumerate(creature_mana):
                    if _creature_swept_by(
                        card,
                        spell_card,
                        effects,
                        phased_out_now=bool(check_phased and card.get("is_phased_out")),
                        attached_indestructible=att_indestructible,
                    ):
                        swept_at.setdefault(cid, node.k)
                # With no attack declared, the wipe resolves before the
                # opponent's next attack. A swept enemy cannot force a
                # post-wipe reducer to trade as a blocker. Preserve explicit
                # attacks here: they can precede the wipe.
                if _plain(raw.get("attack")) in ("", "none", "no attack", "hold") and not mid.responses:
                    mid.ours = _after_replay_sweep(
                        mid.ours, spell_card, effects, later, attachments, check_phased
                    )
                    mid.theirs = _after_replay_sweep(
                        mid.theirs, spell_card, effects, set(), attachments, check_phased
                    )
                if rock_iids:
                    for body in mid.ours:
                        iid = body.get("instance_id")
                        if (
                            iid in rock_iids
                            and iid not in later
                            and _creature_swept_by(body.get("_card") or body, spell_card, effects)
                        ):
                            swept_cast_iids.add(iid)
        options, possible = search.attack_choices(mid)
        ids = _plan_attackers(search, mid, str(raw.get("attack") or ""), label, issues) if possible else ()
        allowed = {i for _n, option in options for i in option}
        budgets.append(
            {
                "turn": node.abs_turn,
                "label": label,
                "mana": len(mid.sources),
                "colors": "".join(sorted({c for s in mid.sources for c in s.produces if c != "C"})),
                "source_colors": ["".join(sorted(s.produces)) for s in mid.base_sources],
            }
        )
        node = search.finish(mid, ("plan", tuple(i for i in ids if i in allowed)))
    return PlanEvaluation(search.line(search.rollout(node)), budgets, issues, unmodelled)


_NOTE = re.compile(r"\s*\(([^()]*)\)\s*$")


def _cast_entry(entry: str, in_hand: set[str]) -> tuple[str, str, str]:
    """(card name, noted mode, noted target) of a plan cast entry such as "X (choose: gain 4 life)".

    The note is split off only when the entry is not itself a card in hand.
    "on Y" names the target ("on opponent" the face-damage variant); the rest
    of the note, without "choose:", is the mode (which may contain commas).
    """
    text = entry.strip()
    match = _NOTE.search(text)
    if _plain(text) in in_hand or match is None:
        return text, "", ""
    note = re.sub(r"^\s*choose:\s*", "", match.group(1), flags=re.I).strip()
    mode, aim = note, ""
    on = re.search(r"(?:^|,\s*)on (?P<aim>[^,]+)$", note)
    if on:
        mode, aim = note[: on.start()].strip(" ,"), on.group("aim").strip()
    return text[: match.start()].strip(), mode, aim


def _same_text(note: str, text: str) -> bool:
    """A noted mode and a mode's label or text agree (either is a prefix of the other)."""
    a, b = _plain(note), _plain(str(text).rstrip("…"))
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def _noted_variant(
    search: _Search, hs: HandSpell, node: Node, mode: str, aim: str
) -> tuple[Variant | None, str]:
    """(the variant a plan's cast replays, why its noted mode can't be judged, or '').

    A noted mode (``_mode_index``) picks the variant of that mode (its
    face-damage variant for "on opponent"); a mode the search dropped (a
    noncreature's 'other' mode) replays as a cast that does nothing: 'mode
    not modelled'. A note naming no mode of a modal card replays
    ``_default_variant`` but is reported ('mode not recognised'): the plan
    may mean a mode the replay did not cast. Without a note, or on a card
    without modes: ``_default_variant``.
    """
    casts = [v for v in hs.variants if v.kind == "cast"]
    texts = bullets(str(hs.spell.card.get("oracle_text") or ""))
    if not mode or not casts or not texts:
        return _default_variant(search, hs, node, aim), ""
    index = _mode_index(hs, texts, mode)
    if index is None:
        return _default_variant(search, hs, node, aim), "mode not recognised"
    kind = classify(hs.name, texts[index])[0]
    matching = [v for v in casts if v.mode == index]
    if not matching and kind != "other":  # a duplicate of another mode's effect: that variant
        matching = [v for v in casts if v.mode is not None and classify(hs.name, texts[v.mode])[0] == kind]
    if matching:
        why = "mode not modelled" if kind == "other" else ""
        return _default_variant(search, hs, node, aim, matching), why
    # A mode the search dropped: it does nothing it can value (a creature keeps its body).
    blank = dataclasses.replace(
        casts[0], mode=index, mode_text=mode_label(kind, 0, texts[index], hs.name), reach=None, gain=0,
        bounce=False, rock=False, face=0, aim="", tokens=(), sweep=0,
    )  # fmt: skip
    return blank, "mode not modelled"


# Words a plan's mode note uses for a kind of mode ("gain life", "+3 life", "kill it", "make a token").
_MODE_WORDS = (
    ("lifegain", r"\b(?:gain|gains|life|lifegain|heal)\b"),
    ("removal", r"\b(?:destroy|exile|kill|removal|remove|damage|burn)\b"),
    ("sweep", r"\b(?:sweep|sweeps|sweeper|wipe|each creature)\b"),
    ("bounce", r"\b(?:return|bounce)\b"),
    ("tokens", r"\b(?:create|token|tokens)\b"),
)


def _mode_index(hs: HandSpell, texts: list[str], mode: str) -> int | None:
    """The mode a plan's note names, or None.

    In order: the note and a mode's text or label agree (``_same_text``);
    "Mode 2" / "Mode 2: You gain 3 life." (the menu's labels); the one mode
    starting with the note's first word ("destroy Splinter Twin"); the one
    mode of the kind the note's words name ("gain life", "lifegain", "+3
    life").
    """

    def agrees(note: str) -> int | None:
        return next(
            (
                i
                for i, text in enumerate(texts)
                if _same_text(note, text) or _same_text(note, mode_label(*_kind(hs, text), text, hs.name))
            ),
            None,
        )

    found = agrees(mode)
    if found is not None:
        return found
    numbered = re.match(r"^\s*mode\s*(\d+)\b\s*[:.)-]?\s*(.*)$", mode, flags=re.I)
    if numbered:
        rest = numbered.group(2).strip()
        found = agrees(rest) if rest else None
        if found is not None:
            return found
        number = int(numbered.group(1)) - 1
        return number if 0 <= number < len(texts) else None
    words = _plain(mode).split()
    first = [i for i, text in enumerate(texts) if words and _plain(text).split()[:1] == words[:1]]
    if len(first) == 1:
        return first[0]
    kinds = {kind for kind, pattern in _MODE_WORDS if re.search(pattern, _plain(mode))}
    if "removal" in kinds and "sweep" not in kinds:
        kinds.add("sweep")  # "damage"/"kill" names a sweep as well as targeted removal
    named = [i for i, text in enumerate(texts) if classify(hs.name, text)[0] in kinds]
    return named[0] if len(named) == 1 else None


def _kind(hs: HandSpell, text: str) -> tuple[str, int]:
    kind, gain, _reach, _bounce = classify(hs.name, text)
    return kind, gain


def _default_variant(
    search: _Search, hs: HandSpell, node: Node, aim: str = "", variants: list | None = None
) -> Variant | None:
    """A plan names cards, not modes: the variant worth most against the node's board.

    ``variants`` limits the choice (a noted mode's); ``aim`` 'opponent' prefers
    the face-damage variant, any other aim the variants that hit creatures.
    """
    casts = variants if variants is not None else [v for v in hs.variants if v.kind == "cast"]
    if aim:
        face = _plain(aim) in ("opponent", "the opponent", "them", "player", "face")
        preferred = [v for v in casts if (v.aim == "opponent") == face]
        casts = preferred or casts

    def worth(var: Variant) -> float:
        target = (
            (search.targets(var.reach, node.theirs, node.their_tapped, node.ours) or [None])[0]
            if var.reach
            else None
        )
        # A sweep mode is worth the creatures it kills, as in ``choice_value`` (#87).
        return search.item_value(var, target, node.theirs) + search.sweep_value(var, node.theirs)

    return max(casts, key=worth) if casts else None


def _plan_attackers(search: _Search, mid: Any, text: str, label: str, issues: list[str]) -> tuple:
    plain = _plain(text)
    if not plain or plain in ("none", "no attack", "nobody", "no one", "hold") or plain.startswith("none "):
        return ()
    node = mid.node
    everyone = bool(re.search(r"\b(?:all|everything|everyone|all in)\b", plain))
    named = list(mid.ours) if everyone else [
        b for b in mid.ours if _plain(b["name"]) in plain or _plain(b["name"].split(",")[0]) in plain
    ]  # fmt: skip
    ids = []
    sick_bodies = []
    ready_names = set()
    for body in named:
        if body["instance_id"] in mid.our_tapped or not body["_can_attack"]:
            continue
        if search.sick(body, node.k, node.abs_turn, mid.entered, getattr(mid, "haste_ids", ())):
            sick_bodies.append(body)
            continue
        ids.append(body["instance_id"])
        ready_names.add(_plain(body["name"]))
    # A plan names a creature, not a specific copy. A ready copy fulfills that
    # attack; still exclude every sick instance from the simulated attackers.
    if not everyone:
        for body in sick_bodies:
            if _plain(body["name"]) not in ready_names:
                cast_now = mid.entered.get(body["instance_id"]) == node.abs_turn
                why = "can't attack the turn it is cast" if cast_now else "is summoning-sick"
                issue = f"{label}: {body['name']} {why}"
                if issue not in issues:
                    issues.append(issue)
    return tuple(sorted(ids))


def _mode_source(state: dict, options: list) -> tuple[dict | None, dict | None, bool]:
    """(card whose modes these are, object holding the mode text, already on the battlefield).

    The instance id changes from hand to stack to battlefield: the option's
    sourceId names the stack object (a cast spell, or a triggered ability
    whose parent is on the battlefield); otherwise the card is found by its
    modes' text.
    """
    source_id = _int((options[0].meta or {}).get("sourceId"))
    battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
    for obj in state.get("stack") or []:
        if not isinstance(obj, dict) or source_id is None or _int(obj.get("instance_id")) != source_id:
            continue
        parent = _int(obj.get("parent_instance_id"))
        if parent and "ability" in str(obj.get("object_kind") or obj.get("type_line") or "").lower():
            host = next((c for c in battlefield if _int(c.get("instance_id")) == parent), None)
            return host or obj, obj, True  # a trigger: its source already entered (or left)
        return obj, obj, False
    labels = [_plain(re.sub(r"^mode \d+:\s*", "", str(o.label), flags=re.I)) for o in options]
    for zone, on_battlefield in (("stack", False), ("battlefield", True), ("hand", False)):
        for card in state.get(zone) or []:
            found = (
                {_plain(b) for b in bullets(str(card.get("oracle_text") or ""))}
                if isinstance(card, dict)
                else set()
            )
            if found and all(label in found for label in labels):
                return card, card, on_battlefield
    return None, None, False


def compare_modes(
    state: dict, decision: Any, *, soft_ms: float = 60.0, hard_ms: float = 200.0
) -> ModeComparison | None:
    """One forced-root search per mode of a modal CastingTimeOptions decision.

    Each mode is applied before T (a creature still on the stack enters with
    it), removal modes on each of the top two killable targets (and an 'any
    target' mode on the opponent too), a sweep mode on every creature of
    theirs it kills (``ModeComparison.kills`` names them); the best line per
    mode is kept.
    ``contingent`` names what an unmodelled 'other' mode might do (hit their
    creatures or combat, answer an engine or anthem): such a verdict must
    never be applied. ``soft_ms``/``hard_ms`` bound the whole comparison, split
    evenly over its searches. None when ARENAMCP_LINE_SEARCH=0.
    """
    if not _line_search_enabled():
        return None
    try:
        return _compare_modes(state, decision, soft_ms, hard_ms)
    except Exception:  # never let the mode check break a decision
        logger.debug("mode comparison failed", exc_info=True)
        return None


def _compare_modes(state: dict, decision: Any, soft_ms: float, hard_ms: float) -> ModeComparison | None:
    if getattr(decision, "request_type", "") != "CastingTimeOptions":
        return None
    modal = [o for o in decision.options if (o.meta or {}).get("choiceKind") == "modal"]
    if not modal:
        return None
    modal = [o for o in modal if o.meta.get("childIndex") == modal[0].meta.get("childIndex")]
    source, holder, on_battlefield = _mode_source(state, modal)
    texts = bullets(str((holder or {}).get("oracle_text") or "")) or bullets(
        str((source or {}).get("oracle_text") or "")
    )
    if source is None or not texts:
        return None
    model = build_board_model({**state, "stack": [c for c in state.get("stack") or [] if c is not holder]})
    if model is None:
        return None
    # The same hints the assessment gives its search, from board clocks: no search runs here.
    survival, lethal_now = search_hints(model)
    body = _body(source, model.turn, model.our_rules) if not on_battlefield and _is_creature(source) else None
    name = _name(source)
    kinds: dict[str, str] = {}
    other: list[str] = []
    runs: list[tuple[str, dict]] = []
    for option in modal:
        label = _plain(re.sub(r"^mode \d+:\s*", "", str(option.label), flags=re.I))
        index = next(
            (i for i, b in enumerate(texts) if _plain(b) == label), _int(option.meta.get("optionIndex"))
        )
        if index is None or not 0 <= index < len(texts):
            continue
        text = texts[index]
        kind, gain, reach, bounce = classify(name, text)
        pseudo = {"name": name, "oracle_text": text, "type_line": ""}
        alt, each = face_damage(pseudo)
        kinds[option.option_id] = "other" if kind == "other" else mode_label(kind, gain, text, name)
        other += [text] if kind == "other" and not (alt or each) else []
        # A mode's creature tokens enter with it (an id range apart from the search's own tokens).
        tokens = make_tokens(
            token_specs(_cast_text(pseudo)) or [], model.turn, model.our_rules, _ROOT_TOKEN_IDS
        )
        # Damage to each of their creatures: every one it kills dies before T (#87).
        sweep = mode_sweep(name, text)
        effect = {
            "body": body,
            "gain": gain - life_loss(pseudo),
            "bounce": bounce,
            "face": each,
            "tokens": tokens,
            "sweep": sweep,
            "source": source,
        }
        swept = [b for b in model.theirs if swept_now(b, sweep, source)] if sweep else []
        targets: list = [None]
        if reach is not None:
            killable = sorted(
                (
                    b
                    for b in model.theirs
                    if _kills(reach, b, ours=model.ours, ward_mana=len(model.sources_now))
                ),
                key=lambda b: (-b["power"], -b["toughness"], b["instance_id"]),
            )
            targets = killable[:2] or [None]
        # What the mode kills as it resolves (None: it kills nothing by its kind; a bounce returns).
        removes = (reach is not None and not bounce) or bool(sweep)
        for target in targets:
            killed = [target] if target is not None and not bounce else []
            killed += [b for b in swept if b is not target]
            names = tuple(_name(b) for b in killed) if removes else None
            runs.append((option.option_id, {**effect, "target": target}, names))
        if alt:
            names = tuple(_name(b) for b in swept) if removes else None
            runs.append((option.option_id, {**effect, "target": None, "face": each + alt}, names))
    lines: dict[str, Line] = {}
    results: dict[str, LineSearchResult] = {}
    kills: dict[str, tuple[str, ...]] = {}
    started = time.perf_counter()
    for position, (option_id, effect, killed) in enumerate(runs):
        left = hard_ms - (time.perf_counter() - started) * 1000
        if left <= 0 and option_id in results:
            continue
        share = max(0.0, left) / (len(runs) - position)
        result = _Search(
            model, survival=survival, lethal_now=lethal_now, soft_ms=soft_ms / len(runs), hard_ms=share,
            groups=16, width=2, k_next=4, opponent=None, root_effect=effect,
        ).run()  # fmt: skip
        if option_id not in results or _order(result.best) > _order(results[option_id].best):
            results[option_id], lines[option_id] = result, result.best
            if killed is not None:
                kills[option_id] = killed
    if not lines:
        return None
    return ModeComparison(name, lines, results, kinds, _contingent(state, model, other), kills)


# An 'other' mode whose text touches their creatures or combat: the search can't value it.
_COMBAT_MODE = re.compile(
    r"\bcreatures? (?:your opponents control|target opponent controls|an opponent controls|you don't control)"
    r"|\b(?:each|all) (?:other )?creatures?\b|\bgets? [-−–]\d+/|\btap\b|\bdoesn't untap\b"
    r"|\bcan't (?:attack|block)\b|\bprevent\b|\bexile target\b|\bsacrifices?\b|\breturn target\b"
    r"|\bfights?\b|\bdamage to\b"
)
_ATTACHMENT_GRANT = re.compile(r"\b(?:enchanted|equipped) creature (?:gets|has)\b")


def _contingent(state: dict, model: BoardModel, other_modes: list[str]) -> list[str]:
    """What an unmodelled ('other') mode could do that the search can't see.

    The mode's own text hitting their creatures or combat (a -1/-1 sweep, a
    tap, "can't attack"); every engine and anthem of theirs (all of
    ``_threats``' noncreature reasons, not only its top five); their auras and
    equipment pumping a creature of theirs.
    """
    if not other_modes:
        return []
    notes = [
        f"'{mode}' affects their creatures or combat; not modelled"
        for mode in other_modes
        if _COMBAT_MODE.search(mode.lower())
    ]
    battlefield = [c for c in state.get("battlefield") or [] if isinstance(c, dict)]
    our_air = any(_reach_or_flying(b) for b in model.ours)
    threats = _threats(battlefield, model.opponent, list(model.theirs), our_air, len(model.ours), limit=None)
    for threat in threats:
        if "token/copy engine" in threat.why or "anthem" in threat.why:
            notes += [
                f"'{mode}' could answer {threat.name} ({threat.why}); not modelled" for mode in other_modes
            ]
    theirs = {b["instance_id"] for b in model.theirs}
    for card in battlefield:
        if _controller(card) != model.opponent or _is_creature(card):
            continue
        attached = _int(card.get("attached_to_id"))
        if (
            attached in theirs
            and ("aura" in _types(card) or "equipment" in _types(card))
            and _ATTACHMENT_GRANT.search(_text(card))
        ):
            notes += [
                f"'{mode}' could answer {_name(card)} (on their creature); not modelled"
                for mode in other_modes
            ]
    return notes


def is_result_usable(result: LineSearchResult | None) -> bool:
    """Whether a line search result is complete and free of fatal caveats."""
    return (
        result is not None
        and not result.truncated
        and not result.dead_now
        and not getattr(result, "unsupported", ())
        and not getattr(result, "choice_caveats", ())
    )


def is_our_turn(state: dict) -> bool:
    """Whether the local player is the active player in ``state``."""
    local, _opponent = _seats(state)
    active = _int((state.get("turn") or {}).get("active_player"))
    return local is not None and active == _int(local)


def line_attack_ids(line: Line | None) -> frozenset[int] | None:
    """The attacker instance ids of the line's T step; None if ambiguous."""
    if line is None or not line.steps:
        return None
    step = line.steps[0]
    ids = frozenset(_int(i) for i in (step.plays[2] if len(step.plays) == 3 else ()) or ())
    return ids if len(ids) == len(step.attack) else None


__all__ = [
    "ALIVE",
    "DEAD",
    "LINE_TOL",
    "NOTHING",
    "POSTURE_MARGIN",
    "WIN",
    "ActionKey",
    "Line",
    "LineSearchResult",
    "ModeComparison",
    "OpponentModel",
    "ParanoidOpponent",
    "PlanEvaluation",
    "Step",
    "action_key",
    "compare_modes",
    "evaluate_plan",
    "is_our_turn",
    "is_result_usable",
    "line_attack_ids",
    "proxy_outcome",
    "search_lines",
    "unmodelled_effect",
]
