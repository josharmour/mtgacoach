"""Heuristic tactical hints for MTGA Coach (named "MCTS" historically; no tree search runs).

On our own open main phase it scores a handful of candidate plays (casts, a
land drop then a cast, attacks, holding mana up) with rules of thumb — life,
power and hand deltas plus fixed bonuses — flags combat-solver blunder traps,
and adds the OpponentModel's archetype warnings. The prompt labels the result
"rules of thumb, not a simulation" (coach_prompts.py), and the line search
(line_search.py) replaces its suggested line whenever it has lines.
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from arenamcp.combat_solver import display_deadline, optimal_attacks, optimal_blocks
from arenamcp.mulligan_policy import hand_card
from arenamcp.opponent_model import OpponentModel, OpponentProfile

logger = logging.getLogger(__name__)


def _freeze(value: Any, _depth: int = 0) -> Any:
    """Recursively freeze JSON-like data into an immutable, hashable, sortable form.

    Scalars are type-tagged so mixed optional fields (``None`` vs ``int`` vs
    ``str``) always compare and hash cleanly; lists/tuples/dicts nest as
    tuples. Lists preserve order; dicts sort by key. Cyclic or overly deep
    structures terminate at a depth guard.
    """
    if _depth > 16:
        return ("depth-guard",)
    if value is None:
        return ("z",)
    if isinstance(value, bool):
        return ("b", value)
    if isinstance(value, (int, float)):
        return ("n", round(float(value), 9))
    if isinstance(value, str):
        return ("s", value)
    if isinstance(value, dict):
        return ("m", tuple(sorted((str(k), _freeze(v, _depth + 1)) for k, v in value.items())))
    if isinstance(value, (list, tuple)):
        return ("l", tuple(_freeze(v, _depth + 1) for v in value))
    return ("o", repr(value))


@dataclass
class MCTSBranch:
    """A single simulated action branch or sequence in the tactical lookahead search tree."""

    action: str
    action_type: str  # "cast", "attack", "block", "ability", "pass", "land", "sequence"
    mana_cost: str = ""
    sequence_steps: list[str] = field(default_factory=list)
    win_probability: float = 0.50  # Normalized score in [0.0, 1.0]
    value_delta: float = 0.0  # Normalized delta vs baseline root win probability (calibrated)
    raw_value: float = 0.0  # Raw value in [-1.0, 1.0]
    normalized_score: float = 0.50  # Normalized score in [0.0, 1.0]
    raw_value_delta: float = 0.0  # Raw delta vs baseline root raw value
    score_provenance: str = "heuristic_lookahead"
    simulated_visits: int = 0  # Simulation count (0 for 1-ply / heuristic; no fabricated visit counts)
    prior_probability: float = 0.0  # Heuristic action prior
    tag: str = "NORMAL"  # "⭐ BEST LINE", "🛡️ SAFE", "⚡ TEMPO", "⚠️ BLUNDER TRAP"
    outcome_summary: str = ""
    simulated_counterplay: str = ""
    worst_case_reaction: str = ""
    projected_state: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.normalized_score == 0.50 and self.win_probability != 0.50:
            self.normalized_score = self.win_probability
        if (
            self.raw_value == 0.0
            and self.score_provenance == "heuristic_lookahead"
            and self.normalized_score != 0.50
        ):
            self.raw_value = round((self.normalized_score * 2.0) - 1.0, 3)
        if (
            self.raw_value_delta == 0.0
            and self.value_delta != 0.0
            and self.score_provenance == "heuristic_lookahead"
        ):
            self.raw_value_delta = round(self.value_delta * 2.0, 3)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MCTSTreePayload:
    """Complete tactical decision packet, position evaluation, and candidate lines."""

    root_win_probability: float = 0.50
    total_simulations: int = 0
    turn_number: int = 1
    phase: str = ""
    best_action: str = ""
    hero_life: int = 20
    opp_life: int = 20
    available_mana: int = 0
    eval_source: str = "Tactical Heuristic Lookahead"
    opponent_threat_summary: str = ""
    opponent_profile: OpponentProfile = field(default_factory=OpponentProfile)
    format_summary: str = ""
    branches: list[MCTSBranch] = field(default_factory=list)
    blunder_traps: list[MCTSBranch] = field(default_factory=list)
    # The line search's top lines as branches (best first), set by
    # ``MCTSEvaluator.evaluate`` on every call; empty when the search has
    # nothing. ``to_dict`` (the sidebar) shows them instead of ``branches``,
    # which stay the heuristic ones.
    line_branches: list[MCTSBranch] = field(default_factory=list)
    # The line search result ``line_branches`` came from (None: none).
    _lines_source: Any = field(default=None, repr=False, compare=False)
    # Real search stats & hybrid belief-sampled opponent stress report (advisory/UI).
    search_stats: dict[str, Any] = field(default_factory=dict)
    belief_stress: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """JSON for the sidebar's tactical line: the searched lines, when there are any.

        With ``line_branches`` they replace the heuristic branches (provenance
        'line_search', eval source 'Line search (N lines)'), so the sidebar
        never shows a heuristic line that contradicts the search; blunder
        traps and the position stay.
        """
        searched = list(self.line_branches)
        branches = searched or self.branches
        count = len(searched)
        out: dict[str, Any] = {
            "root_win_probability": round(self.root_win_probability, 3),
            "total_simulations": count if searched else self.total_simulations,
            "turn_number": self.turn_number,
            "phase": self.phase,
            "best_action": searched[0].action if searched else self.best_action,
            "hero_life": self.hero_life,
            "opp_life": self.opp_life,
            "available_mana": self.available_mana,
            "eval_source": (
                f"Line search ({count} line{'' if count == 1 else 's'})" if searched else self.eval_source
            ),
            "opponent_threat_summary": self.opponent_threat_summary,
            "opponent_profile": self.opponent_profile.to_dict(),
            "format_summary": self.format_summary,
            "branches": [b.to_dict() for b in branches],
            "blunder_traps": [b.to_dict() for b in self.blunder_traps],
        }
        if searched and self.search_stats:
            out["search_stats"] = dict(self.search_stats)
        if searched and self.belief_stress:
            out["belief_stress"] = dict(self.belief_stress)
        return out

    def format_for_llm_prompt(self, *, include_suggested_line: bool = True) -> str:
        """Render the hints for the LLM as what they are: rules of thumb.

        2026-09-24: this block was headed "MCTS MULTI-PLY TACTICAL SEARCH" with
        a "Root Win Expectancy" and per-line "tactical score" percentages, and
        the system prompts told the model to base its action on it. Nothing
        here is simulated: the position score is a weighted life/power/hand
        difference and the lines are ranked by fixed bonuses.

        ``include_suggested_line=False`` (the line search has lines, which the
        prompt already carries as LINES / CANDIDATE LINES) leaves out the
        heuristic 'Suggested line' and 'Other candidates', which can
        contradict them (G1_T12: "Island, Countersculpt, hold" against the
        searched "Island + Undulating Witness"). The position, life/mana,
        format and opponent lines and every BLUNDER TRAP stay.
        """
        root = self.root_win_probability
        position = "favorable" if root >= 0.6 else ("unfavorable" if root <= 0.4 else "even")
        lines = [
            "=== HEURISTIC HINTS (rules of thumb, not a simulation) ===",
            f"• Board position: {position} · T{self.turn_number} {self.phase}",
            f"• HERO: {self.hero_life} Life | OPP: {self.opp_life} Life | Mana Available: {self.available_mana}",
        ]
        if self.format_summary:
            lines.append(f"• Format: {self.format_summary}")
        # With no signature card seen the classifier's answer is its default
        # ("Standard Midrange (40% confidence)", every Limited and Brawl game
        # of 2026-10-10..18): it says nothing about this opponent.
        profile = self.opponent_profile
        classified = profile is None or profile.signature_matches > 0
        if classified and profile and profile.revealed_cards:
            lines.append(f"• Opponent Archetype: {profile.format_summary()}")
        elif classified and self.opponent_threat_summary:
            lines.append(f"• Opponent Threat Candidates (Hypothesized Pool): {self.opponent_threat_summary}")
        lines.append("")

        if self.branches and include_suggested_line:
            best = self.branches[0]
            lines.append("Suggested line:")
            if best.sequence_steps:
                for idx, step in enumerate(best.sequence_steps, start=1):
                    lines.append(f"  {idx}. {step}")
            else:
                lines.append(f"  • {best.action}")
            if best.outcome_summary:
                lines.append(f"  ↳ Why: {best.outcome_summary}")
            lines.append("")

            if len(self.branches) > 1:
                lines.append("Other candidates:")
                for b in self.branches[1:3]:
                    lines.append(f"  • {b.action}: {b.outcome_summary}")
                lines.append("")

        if self.blunder_traps:
            lines.append("⚠️ BLUNDER TRAP (combat solver):")
            for trap in self.blunder_traps[:2]:
                lines.append(f"  • Line: {trap.action}")
                if trap.outcome_summary:
                    lines.append(f"  • Trap Warning: {trap.outcome_summary}")
            lines.append("")

        lines.append("======================================")
        return "\n".join(lines)


# Open priority windows: the only place these hints apply. Attacks, blocks,
# targets and selections have their own exact sections — 2026-09-24 the
# block offered "Pass Priority" as its best line at a declare-attackers
# decision, because the attack branch only ran when the phase name held
# "main" or "attack" (combat is Phase_Combat / Step_DeclareAttack).
_OPEN_PRIORITY_DECISIONS = {"", "Action Required", "Priority", "Priority (Pass Only)", "Choose Action"}


def _hints_apply(game_state: dict[str, Any], local_seat: Any, phase: str) -> bool:
    """Our own main phase, with priority open (no structured decision)."""
    if phase not in ("Main1", "Main2"):
        return False
    active = (game_state.get("turn") or {}).get("active_player")
    if active not in (None, 0) and active != local_seat:
        return False
    pending = game_state.get("pending_decision")
    # Live states carry a label string (or None); other shapes aren't gated.
    return not isinstance(pending, str) or pending in _OPEN_PRIORITY_DECISIONS


# --- the line search replaces the heuristic suggestion ---------------------
# board_assessment.assess() runs line_search: whole lines over our next turns
# and two of their attacks. When it has lines, the prompts carry them (LINES /
# CANDIDATE LINES) and the heuristic "Suggested line" above, which can
# contradict them, is left out of the prompt and replaced in the sidebar.

_LINE_COUNTERPLAY = (
    "they attack each turn with their worst-for-us attack; their new cards and tricks are not modelled"
)


def _searched(game_state: Any) -> tuple[Any, list]:
    """(the line search, its top lines best first) for this snapshot, or (None, [])."""
    if not isinstance(game_state, dict):
        return None, []
    try:
        from arenamcp.board_assessment import assess

        assessment = assess(game_state)
    except Exception as error:  # never break the hints on the strategic layer
        logger.debug(f"line search unavailable for the hints: {error}")
        return None, []
    search = getattr(assessment, "line_search", None)
    lines = list(getattr(assessment, "lines", None) or [])
    if search is None or getattr(search, "truncated", True) or not lines:
        return None, []
    return search, lines


def searched_lines(game_state: Any) -> list:
    """The line search's top lines (best first) for this snapshot, or [].

    Empty when there is no assessment (``assess`` returned None), the search
    is switched off (ARENAMCP_LINE_SEARCH=0), failed or was truncated: the
    heuristic hints then keep their 'Suggested line'. ``assess`` is cached per
    board signature, so once the board was assessed this is a lookup.
    """
    return _searched(game_state)[1]


def _line_end(line: Any, hero_life: int, opp_life: int) -> tuple[int, int]:
    """Our life after their last modelled attack and theirs after our last attack in ``line``."""
    lives = line.lives()
    ours = lives[-1] if lives else hero_life
    theirs = next((s.opp_life_after for s in reversed(line.steps) if s.opp_life_after is not None), opp_life)
    return ours, theirs


def _line_branch(line: Any, *, best: bool, hero_life: int, opp_life: int) -> MCTSBranch:
    """One searched line as a sidebar branch: a step per turn and its outcome."""
    ours, theirs = _line_end(line, hero_life, opp_life)
    if line.outcome == "win":
        outcome = f"lethal on T{line.win_turn}"
    elif line.outcome == "dead":
        outcome = f"dead on T{line.dead_turn}"
    else:
        outcome = f"life {ours} vs {theirs} by {line.steps[-1].label if line.steps else 'T'}"
    return MCTSBranch(
        action=line.summary(),
        action_type="sequence",
        sequence_steps=[f"T{step.turn}: {step.text()}" for step in line.steps] or [line.summary()],
        score_provenance="line_search",
        tag="⭐ BEST LINE" if best else "NORMAL",
        outcome_summary=outcome,
        simulated_counterplay=_LINE_COUNTERPLAY,
        projected_state={"hero_life": ours, "opp_life": theirs},
        details={
            "outcome": line.outcome,
            "value": round(float(line.v), 2),
            "dead_at": line.dead_at,
            "win_at": line.win_at,
            "greedy": bool(line.baseline),
            "lives": list(line.lives()),
        },
    )


class MCTSEvaluator:
    """Simulates and scores forward decision trees for live MTGA game states."""

    _last_sig: tuple[Any, ...] | None = None
    _last_payload: MCTSTreePayload | None = None
    _last_payload_at: float = 0.0

    # Cached heuristic evaluations expire so a stale tactical payload is not
    # retained forever if serving state changes underneath it. Override the
    # class attribute (or monkeypatch it in tests) to tune. TTL=0 disables
    # expiry only — the payload cache itself stays active (use force=True or
    # reset_cache() to bypass/clear it).
    CACHE_TTL_SECONDS: float = 15.0

    @classmethod
    def reset_cache(cls) -> None:
        """Reset the cached evaluation state."""
        cls._last_sig = None
        cls._last_payload = None
        cls._last_payload_at = 0.0

    @classmethod
    def _cache_fresh(cls) -> bool:
        """True while the cached payload is inside its bounded expiry window."""
        ttl = cls.CACHE_TTL_SECONDS
        if ttl <= 0.0:
            return True
        return (time.monotonic() - cls._last_payload_at) < ttl

    @classmethod
    def _resolve_opponent_hand_count(cls, game_state: dict[str, Any], local_seat: Any) -> tuple[Any, str]:
        """Single source of truth for opponent-hand-count resolution.

        SHARED by the cache signature and the evaluation body, so their
        precedence rules cannot drift. Precedence (mirroring evaluate):
        top-level ``opponent_hand_count`` -> ``zones.opponent_hand_count`` ->
        the non-local player row, using ``or`` fallback semantics where a
        present-but-None ``hand_count`` falls through to ``cards_in_hand``.
        Real zero is preserved (0 is a known count, distinct from unknown).
        Returns ``(count_or_None, tier)`` — tier is the fallback level that
        produced the value ('top_level'|'zones'|'player'|'unknown'), so the
        cache can distinguish unknown from any known count including 0.
        """
        count = game_state.get("opponent_hand_count")
        if count is not None:
            return cls._coerce_hand_count(count), "top_level"
        zones = game_state.get("zones") or {}
        if isinstance(zones, dict):
            count = zones.get("opponent_hand_count")
            if count is not None:
                return cls._coerce_hand_count(count), "zones"
        players = game_state.get("players") or []
        for p in players:
            if not isinstance(p, dict):
                continue
            if p.get("is_local") or p.get("seat_id") == local_seat:
                continue
            for key in ("hand_count", "hand_size", "cards_in_hand"):
                val = p.get(key)
                if val is not None:
                    return cls._coerce_hand_count(val), "player"
        return None, "unknown"

    @staticmethod
    def _coerce_hand_count(value: Any) -> int | None:
        """Coerce a producer hand-count field to a non-negative int, else None."""
        if isinstance(value, bool):
            return None
        try:
            count = int(value)
        except (TypeError, ValueError):
            return None
        return max(0, count)

    @staticmethod
    def _zone_identity(zone: Any, *, ordered: bool = False) -> tuple:
        """Semantically complete identity of a zone's cards, as a hashable tuple.

        Every entry is built from type-tagged, scalar-normalized values, so
        mixed or missing optional fields (e.g. one Forest with an integer
        instance_id and another without) can never raise during comparison.

        Covers name, instance id, controller/owner seat, tapped AND attacking
        state, summoning-sickness-signal (turn_entered_battlefield), power and
        toughness, mana cost, type line, and oracle text — the card facts that
        candidate generation and afterstate construction consume.

        ``ordered=False`` (default) treats the zone as a multiset (hand/board
        order is not semantically consumed); ``ordered=True`` preserves card
        sequence — required for the stack, where the top spell is what a
        response interacts with.
        """
        if not isinstance(zone, (list, tuple)):
            return ()
        entries: list[tuple] = []
        # Every variant (canonical card tuple, untyped raw value) shares one
        # outer representation — a 2-tuple starting with a string tag — so the
        # sort below can never compare a str against a tuple.
        for c in zone:
            if not isinstance(c, dict):
                entries.append(("raw", 0, _freeze(c)))
                continue
            name = c.get("name")
            if not name:
                continue
            entries.append(
                (
                    "card",
                    1,
                    (
                        ("name", str(name)),
                        ("id", _freeze(c.get("instance_id"))),
                        ("ctrl", _freeze(c.get("controller_seat_id"))),
                        ("owner", _freeze(c.get("owner_seat_id"))),
                        ("tapped", bool(c.get("is_tapped"))),
                        ("attacking", bool(c.get("is_attacking"))),
                        ("sick", bool(c.get("is_summoning_sick"))),
                        ("etb", _freeze(c.get("turn_entered_battlefield"))),
                        (
                            "pt",
                            _freeze(
                                (
                                    c.get("power") if "power" in c else None,
                                    c.get("toughness") if "toughness" in c else None,
                                )
                            ),
                        ),
                        ("cost", str(c.get("mana_cost") or "")),
                        ("types", str(c.get("type_line") or "")),
                        ("oracle", str(c.get("oracle_text") or "")),
                    ),
                )
            )
        if not ordered:
            entries.sort()
        return tuple(entries)

    @classmethod
    def _decision_signature(cls, game_state: dict[str, Any], local_seat: Any) -> tuple:
        """Immutable semantic fingerprint of the fields consumed by evaluation.

        Includes actor/phase context, full card identity of all zones (with
        controller and tapped state), mana pool, life totals, opponent hand
        count, stack identity, pending decision, and match identity scoped to
        the current game. Cached payloads must never be reused across different
        decisions merely because zone *lengths* agree.
        """
        turn = game_state.get("turn") or {}
        players = game_state.get("players") or []
        zones = game_state.get("zones") or {}

        mana: tuple = ()
        for p in players:
            if not isinstance(p, dict):
                continue
            is_local = p.get("is_local") or p.get("seat_id") == local_seat
            if is_local:
                mana = tuple(sorted((k, _freeze(v)) for k, v in (p.get("mana_pool") or {}).items()))

        # Opponent-hand count through the SHARED helper with the EXACT same
        # precedence and or-semantics as the evaluation body. The (count,
        # tier) pair is the semantic input: unknown counts are distinguished
        # from every known value (including 0) via the tier, not by baking a
        # default into the signature.
        opp_hand_count, opp_hand_tier = cls._resolve_opponent_hand_count(game_state, local_seat)

        opp_life = next(
            (
                p.get("life_total")
                for p in players
                if isinstance(p, dict)
                and not (p.get("is_local") or p.get("seat_id") == local_seat)
                and p.get("life_total") is not None
            ),
            None,
        )

        hero_player = next((p for p in players if isinstance(p, dict) and p.get("is_local")), None)
        hero_life = next(
            (
                p.get("life_total")
                for p in players
                if isinstance(p, dict) and (p.get("is_local") or p.get("seat_id") == local_seat)
            ),
            None,
        )
        hero_lands_played = hero_player.get("lands_played") if hero_player else None

        # Format identity: resolve_format is a semantic consumer (numerical
        # config, visible output). Fingerprint the RESOLVED
        # profile plus the raw inputs used to derive it, so both an explicit
        # format_profile/format field change and an underlying board-shape
        # change that flips detection produce fresh evaluations.
        from arenamcp.format_profile import detect_format_profile

        raw_fmt = game_state.get("format_profile") or game_state.get("format")
        fmt_fingerprint = _freeze(
            {
                "resolved": (
                    {
                        "family": getattr(raw_fmt, "family", None),
                        "variant": getattr(raw_fmt, "variant", None),
                        "deck_size": getattr(raw_fmt, "deck_size", None),
                        "singleton": getattr(raw_fmt, "singleton", None),
                        "commander": getattr(raw_fmt, "commander_names", None),
                        "has_command_zone": getattr(raw_fmt, "has_command_zone", None),
                    }
                    if hasattr(raw_fmt, "family")
                    else raw_fmt
                    if isinstance(raw_fmt, dict)
                    else None
                ),
                "detected": _freeze(detect_format_profile(game_state).__dict__)
                if not (isinstance(raw_fmt, dict) and raw_fmt.get("family"))
                and not hasattr(raw_fmt, "family")
                else None,
            }
        )

        return (
            # Actor / decision context
            turn.get("turn_number"),
            str(turn.get("phase") or game_state.get("phase", "")),
            turn.get("step"),
            turn.get("active_player"),
            turn.get("priority_player"),
            # pending_decision is nested semantic state; deep-freeze so an
            # in-place options mutation above (e.g. options.append) invalidates.
            _freeze(game_state.get("pending_decision")),
            # Actor + actor-level state
            local_seat,
            hero_life,
            opp_life,
            mana,
            hero_lands_played,
            # Opponent information — (count, tier) pair: unknown ≠ 0 ≠ N
            opp_hand_count,
            opp_hand_tier,
            # Match identity
            game_state.get("match_id") or game_state.get("arena_match_id") or None,
            # Format identity (resolved + detection inputs)
            fmt_fingerprint,
            # Zone identities (semantic card facts, fully). The stack is the
            # one order-sensitive zone: the top spell is what a response
            # interacts with, so its sequence is preserved.
            cls._zone_identity(game_state.get("hand")),
            cls._zone_identity(game_state.get("battlefield")),
            cls._zone_identity(game_state.get("stack"), ordered=True),
            cls._zone_identity(game_state.get("graveyard")),
            cls._zone_identity(game_state.get("exile")),
            cls._zone_identity(game_state.get("command")),
            cls._zone_identity(zones.get("command") if isinstance(zones, dict) else None),
        )

    @classmethod
    def evaluate(cls, game_state: dict[str, Any], force: bool = False) -> MCTSTreePayload:
        """Run multi-ply outcome evaluation on the current game state snapshot."""
        if not isinstance(game_state, dict):
            return MCTSTreePayload()

        turn = game_state.get("turn") or {}
        turn_num = turn.get("turn_number") or game_state.get("turn_number", 1)
        phase = str(turn.get("phase") or game_state.get("phase", "Main1")).replace("Phase_", "")

        # Resolve local seat reliably
        local_seat = game_state.get("local_seat_id")
        players = game_state.get("players") or []
        if local_seat is None:
            for p in players:
                if isinstance(p, dict) and p.get("is_local"):
                    local_seat = p.get("seat_id")
                    break
        if local_seat is None:
            local_seat = 1

        if not _hints_apply(game_state, local_seat, phase):
            return MCTSTreePayload(turn_number=int(turn_num or 0), phase=phase)

        hand = game_state.get("hand") or []
        battlefield = game_state.get("battlefield") or []
        stack = game_state.get("stack") or []
        sig = cls._decision_signature(game_state, local_seat)
        if not force and cls._last_sig == sig and cls._last_payload is not None and cls._cache_fresh():
            return cls._with_searched_lines(cls._last_payload, game_state)

        hero_life, opp_life = 20, 20
        hero_mana_dict: dict[str, int] = {}
        for p in players:
            if isinstance(p, dict):
                if p.get("is_local") or p.get("seat_id") == local_seat:
                    hero_life = int(p.get("life_total") if p.get("life_total") is not None else 20)
                    hero_mana_dict = p.get("mana_pool") or {}
                else:
                    opp_life = int(p.get("life_total") if p.get("life_total") is not None else 20)

        # Count untapped lands / mana sources / board objects
        battlefield = game_state.get("battlefield") or []
        hand = game_state.get("hand") or []

        untapped_lands = 0
        opp_untapped_lands = 0
        hero_mana_dorks = 0
        hero_mana_rocks = 0
        hero_creatures = []
        opp_creatures = []

        for obj in battlefield:
            if not isinstance(obj, dict):
                continue
            controller = obj.get("controller_seat_id") or obj.get("owner_seat_id")
            is_hero = controller == local_seat
            is_tapped = bool(obj.get("is_tapped"))
            t_line = str(obj.get("type_line") or "").lower()
            oracle = str(obj.get("oracle_text") or "").lower()

            if is_hero:
                if "land" in t_line and not is_tapped:
                    untapped_lands += 1
                elif "creature" in t_line:
                    hero_creatures.append(obj)
                    has_haste = "haste" in oracle
                    is_sick = obj.get("turn_entered_battlefield") == turn_num and not has_haste
                    has_mana = (
                        "add {" in oracle
                        or "add one mana" in oracle
                        or "{ot}: add" in oracle
                        or "taps for" in oracle
                    )
                    if not is_tapped and has_mana and not is_sick:
                        hero_mana_dorks += 1
                elif "artifact" in t_line and not is_tapped:
                    if (
                        "add {" in oracle
                        or "add one mana" in oracle
                        or "{ot}: add" in oracle
                        or "treasure" in t_line
                    ):
                        hero_mana_rocks += 1
            else:
                if "land" in t_line and not is_tapped:
                    opp_untapped_lands += 1
                elif "creature" in t_line:
                    opp_creatures.append(obj)

        # Total available mana accounting for lands, dorks, rocks, and floated mana pool
        perm_mana = untapped_lands + hero_mana_dorks + hero_mana_rocks
        pool_mana = sum(hero_mana_dict.values()) if hero_mana_dict else 0
        available_mana = max(perm_mana, pool_mana)

        # Opponent-hand count via the SHARED normalization helper, so the
        # signature and the evaluation can never drift apart again.
        # Returns the raw (possibly None) resolved count plus the fallback tier
        # that produced it — both are semantic inputs (a synthesized default
        # for unknown is NOT the same state as a known count).
        zones = game_state.get("zones") or {}
        opp_hand_count, opp_hand_count_tier = cls._resolve_opponent_hand_count(game_state, local_seat)
        if opp_hand_count is None:
            # Evaluation synthesizes 4 for unknown; the signature tiers on the
            # (count, tier) pair so the cache distinguishes unknown from any
            # known value including 0.
            opp_hand_count = 4

        # Resolve format evaluator config
        from arenamcp.format_profile import FormatEvaluatorConfig, FormatProfile, detect_format_profile

        raw_fmt = game_state.get("format_profile") or game_state.get("format")
        if hasattr(raw_fmt, "family"):
            fmt_profile = raw_fmt
        elif isinstance(raw_fmt, dict) and raw_fmt.get("family"):
            fmt_profile = FormatProfile(
                **{k: v for k, v in raw_fmt.items() if k in FormatProfile.__annotations__}
            )
        else:
            fmt_profile = detect_format_profile(game_state)

        fmt_config = FormatEvaluatorConfig.from_profile(fmt_profile)

        # Non-linear MTG Root State Value Function V(s) in [0.05, 0.95]
        hero_power = sum(int(c.get("power") or 0) for c in hero_creatures)
        opp_power = sum(int(c.get("power") or 0) for c in opp_creatures)

        # 1. Life Advantage with non-linear lethal threshold pressure
        life_delta = (hero_life - opp_life) / float(fmt_config.life_norm)
        life_adv = max(-1.0, min(1.0, life_delta)) * 0.22
        if opp_life <= fmt_config.lethal_zone:
            life_adv += max(0.0, ((fmt_config.lethal_zone + 1) - opp_life) * 0.04)
        if hero_life <= fmt_config.lethal_zone and opp_power >= hero_life:
            life_adv -= 0.15

        # 2. Board Power & Presence Advantage
        power_delta = (hero_power - opp_power) / float(fmt_config.board_norm)
        board_adv = max(-1.0, min(1.0, power_delta)) * 0.25
        count_delta = (len(hero_creatures) - len(opp_creatures)) / 5.0
        board_adv += max(-0.10, min(0.10, count_delta * 0.08))

        # 3. Card Advantage (Hero hand vs Opponent hand)
        card_delta = (len(hand) - int(opp_hand_count)) / float(fmt_config.hand_norm)
        hand_adv = max(-1.0, min(1.0, card_delta)) * 0.12

        heuristic_val = 0.50 + life_adv + board_adv + hand_adv
        heuristic_val = max(0.05, min(0.95, heuristic_val))

        # Phase 4: Position Value Evaluation (Heuristic Baseline)
        eval_source = "Tactical Heuristic Lookahead"
        base_val = heuristic_val

        # Phase 5: Opponent Metagame Classifier & Hand Belief State
        opp_profile = OpponentModel.classify(game_state)
        opp_threat = opp_profile.format_summary()

        branches: list[MCTSBranch] = []
        blunder_traps: list[MCTSBranch] = []

        # Find playable lands (only if land drop has not been used this turn)
        hero_player = next((p for p in game_state.get("players", []) if p.get("is_local")), None)
        hero_lands_played = hero_player.get("lands_played", 0) if hero_player else 0
        current_turn = int(game_state.get("turn", {}).get("turn_number") or 1)
        hero_seat = int(hero_player.get("seat_id") or 1) if hero_player else 1
        lands_entered_this_turn = sum(
            1
            for c in (game_state.get("battlefield") or [])
            if isinstance(c, dict)
            and c.get("owner_seat_id") == hero_seat
            and c.get("turn_entered_battlefield") == current_turn
            and "land" in str(c.get("type_line") or "").lower()
        )

        playable_lands = []
        if hero_lands_played == 0 and lands_entered_this_turn == 0:
            playable_lands = [
                c for c in hand if isinstance(c, dict) and "land" in str(c.get("type_line") or "").lower()
            ]

        # Find playable spells in hand and command zone
        playable_spells: list[dict[str, Any]] = []
        command = (
            game_state.get("command")
            or game_state.get("zones", {}).get("command")
            or game_state.get("command_zone")
            or []
        )
        command_spells = [
            c
            for c in command
            if isinstance(c, dict)
            and (
                c.get("owner_seat_id") in (hero_seat, None, 0)
                or c.get("controller_seat_id") in (hero_seat, None, 0)
                or c.get("is_local")
            )
        ]

        # Check GRE legal actions for directly confirmed castable cards
        legal_actions = game_state.get("legal_actions") or game_state.get("raw_legal_actions") or []
        # GRE lists every card it would let you *start* casting; only the
        # "[OK]" tag means MTGA found an autotap payment (or the rules engine
        # did). Treating a bare "Cast X" as confirmed let the search rank a
        # 5-mana commander as BEST LINE with 1 mana open (recorded game),
        # which the prompt then told the LLM to follow.
        legal_cast_names: set[str] = set()
        payable_cast_names: set[str] = set()
        for act in legal_actions:
            act_str = str(act.get("name") if isinstance(act, dict) else act).strip()
            if act_str.startswith("Cast "):
                clean_name = act_str[5:].split("[")[0].strip().lower()
                if clean_name:
                    legal_cast_names.add(clean_name)
                    if "[ok]" in act_str.lower():
                        payable_cast_names.add(clean_name)
        gre_lists_casts = bool(legal_cast_names)

        all_candidate_cards = [(c, False) for c in hand] + [(c, True) for c in command_spells]
        for card, is_commander in all_candidate_cards:
            if not isinstance(card, dict):
                continue
            t_line = str(card.get("type_line") or "").lower()
            name = str(card.get("name") or "").strip()
            if "land" not in t_line:
                cost_str = str(card.get("mana_cost") or card.get("cost") or "")
                cmc = 0
                for sym in cost_str.replace("{", " ").replace("}", " ").split():
                    if sym.isdigit():
                        cmc += int(sym)
                    elif sym.upper() in {"W", "U", "B", "R", "G", "C"}:
                        cmc += 1
                if is_commander:
                    casts = int(card.get("commander_casts") or 0)
                    cmc += casts * fmt_config.commander_tax_step

                is_gre_legal = name.lower() in payable_cast_names
                # With a live GRE cast list, a spell GRE doesn't offer at all
                # (wrong timing, no targets, commander in library...) is not a
                # candidate no matter what the local cmc estimate says.
                if gre_lists_casts and name.lower() not in legal_cast_names:
                    continue
                playable_spells.append(
                    {
                        "card": card,
                        "cmc": cmc,
                        "cost_str": cost_str,
                        "is_commander": is_commander,
                        "is_gre_legal": is_gre_legal,
                        # Listed by GRE but no payment found right now.
                        "gre_unpayable": name.lower() in legal_cast_names and not is_gre_legal,
                    }
                )

        # 1. Evaluate Combat Attacks (with 2-ply crackback lookahead) — before
        # combat only; after it (Main2) there is nothing left to declare.
        if phase == "Main1":

            def _sick(card: dict) -> bool:
                # Snapshots say "summoning_sickness" / turn_entered_battlefield, not
                # "has_summoning_sickness" (2026-10-19 15:50:24: a fresh Hare and its
                # Rabbits made the search 17 attackers instead of 13).
                if card.get("has_summoning_sickness") or card.get("summoning_sickness"):
                    return True
                text = str(card.get("oracle_text") or "").lower()
                return card.get("turn_entered_battlefield") == turn_num and "haste" not in text

            ready_attackers = [c for c in hero_creatures if not c.get("is_tapped") and not _sick(c)]
            if ready_attackers:
                opp_blockers = [c for c in opp_creatures if not c.get("is_tapped")]
                # The tactical line only shows the pick, on the coaching thread at every state
                # change of our main 1: a big board gets the short deadline (#162/#182, 15:50).
                from arenamcp.attack_tax import AttackBudget

                attack_plan = optimal_attacks(
                    candidate_attackers=ready_attackers,
                    opponent_blockers=opp_blockers,
                    opponent_life=opp_life,
                    your_life=hero_life,
                    opponent_attackers_next_turn=opp_creatures,
                    your_remaining_blockers=[c for c in hero_creatures if c not in ready_attackers],
                    deadline_s=display_deadline(len(ready_attackers)),
                    caller="tactical line",
                    attack_budget=AttackBudget(game_state),
                )
                if attack_plan:
                    atk_names = (
                        ", ".join(attack_plan.attacker_names)
                        if attack_plan.attacker_names
                        else "Hold Blockers"
                    )
                    atk_val = base_val + (attack_plan.score / 20.0)
                    atk_val = max(0.05, min(0.98, atk_val))
                    v_delta = atk_val - base_val

                    tag = (
                        "⭐ BEST LINE"
                        if attack_plan.damage_through >= opp_life
                        else ("⚡ TEMPO" if attack_plan.damage_through > 0 else "🛡️ SAFE")
                    )

                    branches.append(
                        MCTSBranch(
                            action=f"Declare Attacks: {atk_names}",
                            action_type="attack",
                            win_probability=round(atk_val, 3),
                            value_delta=round(v_delta, 3),
                            simulated_visits=0,
                            prior_probability=0.35,
                            tag=tag,
                            outcome_summary=f"{attack_plan.damage_through} dmg through; crackback risk {attack_plan.worst_case_crackback} dmg",
                            simulated_counterplay=f"Opponent blocks {len(attack_plan.attacker_names)} attackers; crackback with {len(opp_creatures)} creatures next turn",
                            projected_state={
                                "hero_life": max(0, hero_life - attack_plan.worst_case_crackback),
                                "opp_life": max(0, opp_life - attack_plan.damage_through),
                                "hero_power": hero_power,
                            },
                            details={
                                "damage_through": attack_plan.damage_through,
                                "crackback": attack_plan.worst_case_crackback,
                            },
                        )
                    )

                # Check if an all-out / reckless attack is a lethal blunder trap
                all_atk_names = ", ".join(c.get("name", "?") for c in ready_attackers)
                opp_block = optimal_blocks(ready_attackers, opp_blockers, opp_life)
                all_dmg_through = (
                    opp_block.damage_through
                    if opp_block
                    else sum(int(c.get("power") or 0) for c in ready_attackers)
                )
                crack_block = optimal_blocks(
                    opp_creatures, [c for c in hero_creatures if c not in ready_attackers], hero_life
                )
                all_crackback = (
                    crack_block.damage_through
                    if crack_block
                    else sum(int(c.get("power") or 0) for c in opp_creatures)
                )

                if (
                    all_crackback >= hero_life
                    and all_dmg_through < opp_life
                    and (
                        not attack_plan
                        or set(attack_plan.attacker_names) != set(c.get("name") for c in ready_attackers)
                    )
                ):
                    blunder_traps.append(
                        MCTSBranch(
                            action=f"All-out Attack: {all_atk_names}",
                            action_type="attack",
                            win_probability=round(max(0.05, base_val - 0.35), 3),
                            value_delta=round(-0.35, 3),
                            simulated_visits=0,
                            prior_probability=0.05,
                            tag="⚠️ BLUNDER TRAP",
                            outcome_summary=f"Attacking with all defenders leaves Hero open to {all_crackback} lethal crackback damage next turn.",
                            simulated_counterplay=f"Opponent blocks profitably and swings back for lethal ({all_crackback} dmg) on their turn.",
                            projected_state={
                                "hero_life": max(0, hero_life - all_crackback),
                                "opp_life": max(0, opp_life - all_dmg_through),
                                "hero_power": 0,
                            },
                        )
                    )

        from arenamcp.afterstate import (
            ActivateAbility,
            AfterstateSimulator,
            BoardState,
            CastSpell,
            PlayLand,
            score_board_state,
        )

        board_view = BoardState.from_game_state(game_state, config=fmt_config)

        # Afterstates are scored by score_board_state while the root (and the
        # Pass branch) use base_val, a different formula. Comparing them
        # directly turned any offset between the two into a fake gain or loss
        # for every action (a land drop scored -6.7% vs Pass). Score each
        # afterstate as base_val + its change under ONE function.
        root_board_val = score_board_state(board_view)

        def _afterstate_val(board: BoardState) -> float:
            return max(0.05, min(0.95, base_val + score_board_state(board) - root_board_val))

        def _effect_bonus(t_line: str, oracle: str, is_cmd: bool) -> float:
            """Value the 1-ply simulator can't see (it models bodies, not effects).

            Shared by single casts and land->cast sequences so both stay on
            one scale — previously single casts discarded the simulated value
            for a flat guess, so "Cast Birds" outscored "Play Forest -> Cast Birds".
            """
            o = oracle.lower()
            if "creature" in t_line:
                return 0.08 if is_cmd else 0.0
            if any(w in o for w in ("destroy", "exile", "deals", "return target")):
                return 0.12
            if "counter target" in o:
                return 0.09
            return 0.05

        # 2. Evaluate Multi-Step Sequences (Land Drop + Primary Spell + Interaction Hold)
        for land in playable_lands:
            land_name = land.get("name") or "Land"
            mana_after_land = available_mana + 1

            # Find all spells affordable after the land drop (or confirmed legal by GRE)
            afford_after_land = [
                s for s in playable_spells if s["cmc"] <= mana_after_land or s["is_gre_legal"]
            ]
            if afford_after_land:
                # Prioritize commanders, power, and CMC
                afford_after_land.sort(
                    key=lambda s: (
                        10 if s["is_commander"] else 0,
                        s["cmc"],
                        int(s["card"].get("power") or 0),
                    ),
                    reverse=True,
                )
                for top_entry in afford_after_land[:3]:
                    top_spell = top_entry["card"]
                    spell_cmc = top_entry["cmc"]
                    cost_str = top_entry["cost_str"]
                    is_cmd = top_entry["is_commander"]
                    spell_name = top_spell.get("name") or "Spell"
                    power_add = int(top_spell.get("power") or 0)
                    tough_add = int(top_spell.get("toughness") or 0)
                    oracle = str(top_spell.get("oracle_text") or "")

                    # Simulate 1-ply afterstate through AfterstateSimulator
                    land_act = PlayLand(land_name=land_name)
                    land_after = AfterstateSimulator.apply(board_view, land_act)
                    spell_act = CastSpell(
                        card_name=spell_name,
                        from_zone="command" if is_cmd else "hand",
                        cmc=spell_cmc,
                        is_commander=is_cmd,
                        oracle_text=oracle,
                    )
                    seq_after = AfterstateSimulator.apply(land_after.board, spell_act)
                    seq_val = _afterstate_val(seq_after.board)
                    seq_val = max(
                        0.05,
                        min(
                            0.95,
                            seq_val
                            + _effect_bonus(str(top_spell.get("type_line") or "").lower(), oracle, is_cmd),
                        ),
                    )
                    v_delta = seq_val - base_val
                    power_add = seq_after.delta.power_added or power_add

                    rem_mana = max(0, mana_after_land - spell_cmc)
                    cast_label = f"Cast Commander: {spell_name}" if is_cmd else f"Cast: {spell_name}"
                    steps = [
                        f"Play Land: {land_name}",
                        f"{cast_label} [{cost_str}]",
                    ]
                    if rem_mana > 0:
                        steps.append(f"Hold Priority with {rem_mana} open mana")

                    # Factor in Opponent archetype counterplay prediction
                    counterplay_note = "Opponent must respect development; priority passes to opponent."
                    if opp_profile and opp_profile.open_mana_threats:
                        counterplay_note = (
                            f"Playing around {opp_profile.open_mana_threats[0]} with {rem_mana} mana up."
                        )

                    tag = "⭐ BEST LINE" if is_cmd or power_add >= 3 else "⚡ TEMPO"
                    action_title = f"Sequence: Play {land_name} -> {cast_label}"
                    outcome_msg = (
                        " → ".join(seq_after.trigger_trace)
                        if seq_after.trigger_trace
                        else f"Curves mana smoothly; develops {spell_name} while maintaining {rem_mana} open mana."
                    )
                    branches.append(
                        MCTSBranch(
                            action=action_title,
                            action_type="sequence",
                            mana_cost=cost_str,
                            sequence_steps=steps,
                            win_probability=round(seq_val, 3),
                            value_delta=round(v_delta, 3),
                            simulated_visits=0,
                            prior_probability=0.45 if is_cmd else 0.35,
                            tag=tag,
                            outcome_summary=outcome_msg,
                            simulated_counterplay=counterplay_note,
                            projected_state={
                                "hero_life": hero_life,
                                "opp_life": opp_life,
                                "hero_power": hero_power + power_add,
                            },
                        )
                    )

            # Standalone land drop candidate
            land_act = PlayLand(land_name=land_name)
            land_after = AfterstateSimulator.apply(board_view, land_act)
            land_val = _afterstate_val(land_after.board)
            land_delta = land_val - base_val
            branches.append(
                MCTSBranch(
                    action=f"Play Land: {land_name}",
                    action_type="land",
                    sequence_steps=[f"Play Land: {land_name}"],
                    win_probability=round(land_val, 3),
                    value_delta=round(land_delta, 3),
                    simulated_visits=0,
                    prior_probability=0.25,
                    tag="NORMAL",
                    outcome_summary=f"Plays {land_name}; develops mana base.",
                    simulated_counterplay="Opponent receives priority.",
                    projected_state={
                        "hero_life": hero_life,
                        "opp_life": opp_life,
                        "hero_power": hero_power,
                    },
                )
            )

        # 3. Evaluate Individual Spells Castable Now
        for entry in playable_spells:
            card = entry["card"]
            cmc = entry["cmc"]
            cost_str = entry["cost_str"]
            is_cmd = entry["is_commander"]
            is_gre_legal = entry["is_gre_legal"]

            name = card.get("name") or "Card"
            t_line = str(card.get("type_line") or "").lower()
            oracle = str(card.get("oracle_text") or "")

            if is_gre_legal or (cmc <= available_mana and not entry["gre_unpayable"]):
                power_add = int(card.get("power") or 0)
                tough_add = int(card.get("toughness") or 0)

                # Simulate spell afterstate
                spell_act = CastSpell(
                    card_name=name,
                    from_zone="command" if is_cmd else "hand",
                    cmc=cmc,
                    is_commander=is_cmd,
                    oracle_text=oracle,
                )
                spell_after = AfterstateSimulator.apply(board_view, spell_act)
                spell_val = _afterstate_val(spell_after.board)
                v_delta = spell_val - base_val
                power_add = spell_after.delta.power_added or power_add

                if spell_after.trigger_trace:
                    outcome_msg = " → ".join(spell_after.trigger_trace)
                else:
                    outcome_msg = f"Casts {name}; leaves {max(0, available_mana - cmc)} open mana."

                is_removal = any(w in oracle.lower() for w in ("destroy", "exile", "deals", "return target"))
                is_counter = "counter target" in oracle.lower()

                if "creature" in t_line:
                    outcome_msg = f"Adds {power_add}/{tough_add} creature presence; leaves {max(0, available_mana - cmc)} mana open"
                elif is_removal:
                    outcome_msg = "Removes top opponent threat; swings board power delta"
                elif is_counter:
                    outcome_msg = "Holds counterspell permission for opponent's key threat"
                else:
                    outcome_msg = f"Resolves spell effect; utilizes {cmc} mana"

                spell_val = max(0.05, min(0.95, spell_val + _effect_bonus(t_line, oracle, is_cmd)))
                v_delta = spell_val - base_val

                # Check if tapping out creates a blunder trap
                if available_mana - cmc == 0 and opp_power >= hero_life and hero_life <= 10:
                    blunder_traps.append(
                        MCTSBranch(
                            action=f"Tap Out: Cast {name}",
                            action_type="cast",
                            mana_cost=cost_str,
                            win_probability=round(max(0.05, base_val - 0.25), 3),
                            value_delta=round(-0.25, 3),
                            simulated_visits=0,
                            prior_probability=0.08,
                            tag="⚠️ BLUNDER TRAP",
                            outcome_summary=f"Tapping out for {name} leaves zero defensive mana against opponent's {opp_power} lethal board power.",
                            simulated_counterplay="Opponent swings with full board on their turn for lethal.",
                            projected_state={
                                "hero_life": max(0, hero_life - opp_power),
                                "opp_life": opp_life,
                                "hero_power": hero_power + power_add,
                            },
                        )
                    )

                cast_action = f"Cast Commander: {name}" if is_cmd else f"Cast: {name}"
                tag = "👑 COMMANDER" if is_cmd else ("⚡ TEMPO" if v_delta > 0.05 else "NORMAL")

                branches.append(
                    MCTSBranch(
                        action=cast_action,
                        action_type="cast",
                        mana_cost=cost_str,
                        sequence_steps=[f"{cast_action} [{cost_str}]"],
                        win_probability=round(spell_val, 3),
                        value_delta=round(v_delta, 3),
                        simulated_visits=0,
                        prior_probability=0.40 if is_cmd else 0.20,
                        tag=tag,
                        outcome_summary=outcome_msg,
                        simulated_counterplay="Opponent considers priority window; potential counter or removal response",
                        projected_state={
                            "hero_life": hero_life,
                            "opp_life": opp_life,
                            "hero_power": hero_power + power_add,
                        },
                    )
                )

        # 3b. Evaluate Activated Abilities (e.g. Food sacrifice)
        if board_view.token_counts.get("Food", 0) > 0 and available_mana >= 2:
            food_act = ActivateAbility(permanent_name="Food", is_food_sacrifice=True)
            food_after = AfterstateSimulator.apply(board_view, food_act)
            food_val = _afterstate_val(food_after.board)
            food_delta = food_val - base_val
            branches.append(
                MCTSBranch(
                    action="Sacrifice Food: Gain 3 Life",
                    action_type="activate",
                    sequence_steps=["Pay {2}, {T}, Sacrifice Food → Gain 3 Life"],
                    win_probability=round(food_val, 3),
                    value_delta=round(food_delta, 3),
                    simulated_visits=0,
                    prior_probability=0.25,
                    tag="🛡️ RECOVERY" if hero_life <= fmt_config.lethal_zone else "NORMAL",
                    outcome_summary=f"Gains 3 life (Hero life {hero_life} -> {hero_life + 3}); hedges against lethal crackback.",
                    simulated_counterplay="Opponent responds to lifegain trigger or receives priority.",
                    projected_state={
                        "hero_life": hero_life + 3,
                        "opp_life": opp_life,
                        "hero_power": hero_power,
                    },
                )
            )

        # 4. Evaluate Pass Priority / Hold Open Mana
        # An instant or a Flash card (Teyo: "Flash" on its own line; "Flashback"
        # is not flash) we could cast with the mana we would hold.
        held_infos = [hand_card({**c, "rarity": c.get("rarity") or "-"}) for c in hand if isinstance(c, dict)]
        has_instants_or_flashes = any(
            info.instant_speed and not info.is_land and info.mana_value <= available_mana
            for info in held_infos
        )
        if available_mana > 0 and has_instants_or_flashes:
            pass_val = base_val + fmt_config.hold_mana_value
            branches.append(
                MCTSBranch(
                    action=f"Pass Priority (Hold {available_mana} Open Mana)",
                    action_type="pass",
                    sequence_steps=[f"Pass Priority / Hold {available_mana} open mana"],
                    win_probability=round(min(0.95, pass_val), 3),
                    value_delta=round(pass_val - base_val, 3),
                    simulated_visits=0,
                    prior_probability=0.20,
                    tag="🛡️ SAFE",
                    outcome_summary=f"Bluffs/holds interaction ({available_mana} mana up); forces opponent to play around open mana",
                    simulated_counterplay="Opponent must decide whether to cast into open mana or pass",
                    projected_state={
                        "hero_life": hero_life,
                        "opp_life": opp_life,
                        "hero_power": hero_power,
                    },
                )
            )
        else:
            pass_val = base_val - (0.05 if available_mana >= 3 else 0.0)
            branches.append(
                MCTSBranch(
                    action="Pass Priority",
                    action_type="pass",
                    sequence_steps=["Pass Priority"],
                    win_probability=round(max(0.05, pass_val), 3),
                    value_delta=round(pass_val - base_val, 3),
                    simulated_visits=0,
                    prior_probability=0.10,
                    tag="NORMAL",
                    outcome_summary="Yields priority without action; passes turn step",
                    simulated_counterplay="Opponent receives priority.",
                    projected_state={
                        "hero_life": hero_life,
                        "opp_life": opp_life,
                        "hero_power": hero_power,
                    },
                )
            )

        branches.sort(key=lambda b: b.win_probability, reverse=True)

        # Mark top branch as Best Line
        if branches:
            branches[0].tag = "⭐ BEST LINE"
            best_action = branches[0].action
        else:
            best_action = "Pass Priority"

        payload = MCTSTreePayload(
            root_win_probability=round(base_val, 3),
            total_simulations=len(branches),
            turn_number=turn_num,
            phase=phase,
            best_action=best_action,
            hero_life=hero_life,
            opp_life=opp_life,
            available_mana=available_mana,
            eval_source=eval_source,
            opponent_threat_summary=opp_threat,
            opponent_profile=opp_profile,
            format_summary=fmt_profile.format_summary(),
            branches=branches,
            blunder_traps=blunder_traps,
        )
        cls._last_sig = sig
        cls._last_payload = payload
        cls._last_payload_at = time.monotonic()
        return cls._with_searched_lines(payload, game_state)

    @staticmethod
    def _with_searched_lines(payload: MCTSTreePayload, game_state: dict[str, Any]) -> MCTSTreePayload:
        """Set ``payload.line_branches`` from this snapshot's line search (the sidebar adapter).

        Checked on every call rather than cached with the heuristics: the
        assessment has its own per-board cache, and the kill switch or a
        truncated search must take effect without waiting for this cache.
        Any failure leaves the heuristic branches (empty ``line_branches``).
        """
        search, lines = _searched(game_state)
        if search is payload._lines_source:
            return payload
        search_stats: dict[str, Any] = {}
        belief_stress_dict: dict[str, Any] = {}
        try:
            branches = [
                _line_branch(line, best=index == 0, hero_life=payload.hero_life, opp_life=payload.opp_life)
                for index, line in enumerate(lines)
            ]
            if search is not None and branches:
                search_stats = {
                    "nodes": int(getattr(search, "nodes", 0) or 0),
                    "combats": int(getattr(search, "combats", 0) or 0),
                    "elapsed_ms": round(float(getattr(search, "elapsed_ms", 0.0) or 0.0), 1),
                    "lines_ranked": len(branches),
                    "posture": str(getattr(search, "posture", "") or ""),
                    "only_survivor": bool(getattr(search, "only_survivor", False)),
                    "bounded": bool(getattr(search, "bounded", False)),
                    "truncated": bool(getattr(search, "truncated", False)),
                }
                try:
                    from arenamcp.line_belief_stress import stress_test_lines

                    report = stress_test_lines(search, game_state)
                    belief_stress_dict = report.to_dict()
                    if report.active:
                        for ls in report.lines:
                            if 0 <= ls.line_index < len(branches):
                                branches[ls.line_index].details["belief_resilience_pct"] = ls.resilience_pct
                                branches[ls.line_index].details["blowout_pct"] = ls.blowout_pct
                                branches[ls.line_index].details["worst_response"] = ls.worst_response
                                branches[ls.line_index].details["stress_note"] = ls.note
                except Exception as stress_err:
                    logger.debug(f"belief stress test skipped: {stress_err}")
        except Exception as error:
            logger.debug(f"line search branches unavailable: {error}")
            branches, search, search_stats, belief_stress_dict = [], None, {}, {}
        payload.line_branches = branches
        payload._lines_source = search
        payload.search_stats = search_stats
        payload.belief_stress = belief_stress_dict
        return payload


def score_branches_with_evaluator(
    payload: MCTSTreePayload,
    state_snapshot: dict[str, Any],
    evaluator: Any,
    *,
    play_or_draw: str = "unknown",
    archetype: str = "",
) -> dict[str, Any]:
    """Optionally rescore candidate branches with an external calibrated value evaluator.

    Accepts any object exposing ``predict_action_value(snapshot, branch_dict, ...)``
    or ``predict_value(snapshot, ...)`` (or a plain callable). Returns candidate
    score mapping, top-two ambiguity margin, and value spread without mutating
    heuristic branch tags unless the caller applies the returned scores.
    """
    active_branches = list(payload.line_branches) or list(payload.branches)
    scores: dict[str, float] = {}
    root_val = payload.root_win_probability

    if hasattr(evaluator, "predict_value"):
        try:
            root_val = float(
                evaluator.predict_value(state_snapshot, play_or_draw=play_or_draw, archetype=archetype)
            )
        except Exception:
            root_val = payload.root_win_probability

    for branch in active_branches:
        b_dict = branch.to_dict()
        score: float
        if hasattr(evaluator, "predict_action_value"):
            score = float(
                evaluator.predict_action_value(
                    state_snapshot,
                    b_dict,
                    play_or_draw=play_or_draw,
                    archetype=archetype,
                )
            )
        elif callable(evaluator):
            score = float(evaluator(state_snapshot, b_dict))
        else:
            score = float(branch.win_probability)
        scores[branch.action] = round(max(0.0, min(1.0, score)), 5)

    ordered = sorted(scores.items(), key=lambda kv: -kv[1])
    top_margin = round(ordered[0][1] - ordered[1][1], 5) if len(ordered) >= 2 else 1.0
    spread = round(ordered[0][1] - ordered[-1][1], 5) if len(ordered) >= 2 else 0.0
    return {
        "root_value": round(max(0.0, min(1.0, root_val)), 5),
        "branch_scores": scores,
        "ranked_actions": [action for action, _ in ordered],
        "top_margin": top_margin,
        "score_spread": spread,
    }
