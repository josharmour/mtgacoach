"""A deterministic "how is the game going" number for the sidebar and the match ledger.

Not a calibrated win probability: a 0-100 outlook from the board facts the
strategic layer already computes (life, clocks, board and card advantage,
lethal flags). It exists so the player can see at a glance whether the game
is going well and which way it is trending, and so the ledger can record a
trend across turns. The weights are hand-set and documented here.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

LABELS = (
    (70, "winning", "good"),
    (55, "ahead", "good"),
    (45, "even", "muted"),
    (30, "behind", "warn"),
    (0, "losing", "bad"),
)


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _dedupe_outs(items: Sequence[str] | None, *, limit: int = 3) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in items or ():
        text = str(raw or "").strip()
        key = text.casefold()
        if not text or key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
        if len(cleaned) >= limit:
            break
    return cleaned


def remaining_outs(
    assessment: Any,
    *,
    extra_outs: Sequence[str] | None = None,
    low_outlook: bool = False,
) -> list[str]:
    """Summarize public-information remaining outs for behind, losing, or stack-threat boards."""
    if assessment is None:
        return []
    stack_threat = getattr(assessment, "oracle_stack_threat", None)
    if stack_threat is not None:
        # Generic combat outs (e.g. Fog) do not answer an alternate-win stack trigger;
        # keep stack-threat outs strictly tied to the public Oracle/Pact state.
        if not stack_threat.is_active:
            return ["verify library count and stack order before committing"]
        if stack_threat.status == "pending_pact_over_oracle":
            return ["disrupt on the stack, or survive if Pact stops early or hits a duplicate"]
        library = getattr(stack_threat, "opponent_library_count", None)
        devotion = getattr(stack_threat, "opponent_blue_devotion", None)
        if (library or 0) > 0 and (devotion or 0) > 0:
            return ["counter the trigger, lower blue devotion below library count, or force a draw"]
        return ["counter the trigger or force a draw before it resolves"]

    named = _dedupe_outs(extra_outs, limit=3)
    opp_lethal = bool(getattr(assessment, "opp_lethal_on_board", False))
    dead_in = getattr(assessment, "dead_in", None)
    if not (low_outlook or opp_lethal or dead_in in (1, 2)):
        return []

    outs: list[str] = list(named)
    lines = getattr(assessment, "lines", None) or ()
    has_surviving_line = any(getattr(line, "outcome", None) in ("win", "alive") for line in lines)
    if (opp_lethal or dead_in in (1, 2)) and has_surviving_line:
        if "surviving line available" not in {o.casefold() for o in outs}:
            outs.append("surviving line available")
    if outs:
        return outs[:3]

    our_hand = getattr(assessment, "our_hand", None)
    if extra_outs is not None:
        return ["no visible board or hand outs"]
    if opp_lethal or dead_in == 1:
        if our_hand == 0:
            return ["no cards in hand; rely on board or topdecks"]
        return ["check hand or board responses"]
    if our_hand is not None and our_hand == 0:
        return ["topdeck outs remain"]
    return ["hand and draw-step outs remain"]


def outlook(assessment: Any, *, outs: Sequence[str] | None = None) -> dict[str, Any]:
    """{"pct": 0-100 | None, "label": winning/ahead/even/behind/losing, "tone": theme tone, "why": [...]}"""
    if assessment is None:
        return {}
    why: list[str] = []
    score = 50.0
    our_life = int(getattr(assessment, "our_life", 0) or 0)
    opp_life = int(getattr(assessment, "opp_life", 0) or 0)
    life = _clip(our_life - opp_life, -20, 20)
    if life:
        score += 1.2 * life
        why.append(f"life {our_life} vs {opp_life}")
    board = _clip(int(getattr(assessment, "board_advantage", 0) or 0), -4, 4)
    if board:
        score += 4 * board
        why.append(f"board {int(board):+d}")
    cards = getattr(assessment, "card_advantage", None)
    if cards is not None and cards:
        score += 3 * _clip(int(cards), -3, 3)
        why.append(f"cards {int(cards):+d}")
    ours, theirs = getattr(assessment, "our_clock", None), getattr(assessment, "their_clock", None)
    if ours and theirs:
        score += 5 * _clip(theirs - ours, -3, 3)
        why.append(f"clocks {ours} vs {theirs}")
    elif ours and not theirs:
        score += 16 / max(1, ours)
        why.append(f"we have a clock ({ours}), they have none")
    elif theirs and not ours:
        score -= 16 / max(1, theirs)
        why.append(f"they have a clock ({theirs}), we have none")
    stack_threat = getattr(assessment, "oracle_stack_threat", None)
    if stack_threat is not None:
        # Combat clocks cannot price a pending alternate win. Keep a losing
        # board pessimistic without inventing numeric odds or conceding.
        if not stack_threat.is_active:
            label, tone = "uncertain", "warn"
        elif (
            stack_threat.status == "known_low_library"
            or getattr(assessment, "opp_lethal_on_board", False)
            or getattr(assessment, "dead_in", None) == 1
            or round(score) < 30
        ):
            label, tone = "losing", "bad"
        else:
            label, tone = "behind", "warn"
        out_notes = remaining_outs(assessment, extra_outs=outs, low_outlook=True)
        return {
            "pct": None,
            "label": label,
            "tone": tone,
            "why": [stack_threat.summary],
            "outs": out_notes,
            "stack_threat": stack_threat.status,
            "pct_withheld": True,
        }
    # Search wins include burn and deployment and respect simulated turn order.
    # Board clocks alone omit those plays. A future winning line is not lethal now.
    best = next(iter(getattr(assessment, "lines", None) or ()), None)
    win_at = getattr(best, "win_at", None)
    line_wins = getattr(best, "outcome", None) == "win" and win_at in (1, 2)
    immediate = bool(getattr(assessment, "lethal_now", False)) or bool(
        line_wins and win_at == 1 and getattr(assessment, "our_turn", False)
    )
    if immediate:
        score = max(score, 95)
        why.insert(0, "lethal available in the modelled position")
    elif line_wins:
        score = max(score, 80)
        why.insert(0, "winning line within our next two turns")
    else:
        if getattr(assessment, "lethal_next_turn", False):
            score = max(score, 80)
            why.insert(0, "lethal next turn if the board holds")
        if getattr(assessment, "opp_lethal_on_board", False):
            score = min(score, 8)
            why.insert(0, "they have lethal on board")
        dead_in = getattr(assessment, "dead_in", None)
        if dead_in == 1:
            score = min(score, 12)
            why.insert(0, "dead next attack")
        elif dead_in == 2:
            score = min(score, 30)
            why.insert(0, "dead in 2 attacks")
    pct = int(round(_clip(score, 3, 97)))
    label, tone = next((name, tone) for floor, name, tone in LABELS if pct >= floor)
    final_label = "lethal available" if immediate else label
    payload: dict[str, Any] = {"pct": pct, "label": final_label, "tone": tone, "why": why[:4]}
    if final_label in ("behind", "losing"):
        out_notes = remaining_outs(assessment, extra_outs=outs, low_outlook=True)
        if out_notes:
            payload["outs"] = out_notes
            outs_line = "outs: " + ", ".join(out_notes[:2])
            if len(payload["why"]) < 4:
                payload["why"] = [*payload["why"], outs_line]
            else:
                payload["why"] = [*payload["why"][:3], outs_line]
    return payload
