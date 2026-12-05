"""Priority play and line-search fallback picks without an LLM response."""

from __future__ import annotations

import logging
import re
from typing import Any

from arenamcp.action_types import (
    FALLBACK_LLM_UNAVAILABLE,
    ActionPlan,
    ActionType,
    GameAction,
    _as_int,
)
from arenamcp.cast_notes import unpayable_graveyard_flashback
from arenamcp.decisions import SELECT_N_DECLINE
from arenamcp.mulligan_policy import hand_card
from arenamcp.play_safety import unsafe_play_reason
from arenamcp.ward import untapped_land_drop

logger = logging.getLogger("arenamcp.action_planner")

# Cast roles that need a target or a moment only the model would pick
# (counterspells, combat tricks): never cast blind on our own main phase.
_REACTIVE_CAST_ROLES = frozenset({"counter", "pump"})
_REACTIVE_UNMODELLED_ROLES = frozenset({"counter", "pump", "removal", "bounce"})


def _has_mandatory_cast_or_etb_target(card: dict[str, Any]) -> bool:
    """True when non-activated, non-equip cast/ETB rules text requires a target."""
    text = re.sub(r"<[^>]*>", " ", str(card.get("oracle_text") or ""))
    text = re.sub(r"\([^)]*\)", " ", text)
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or ":" in line or line.lower().startswith("equip"):
            continue
        low = line.lower()
        if re.search(r"\btarget\b", low) and "up to" not in low:
            return True
    return False


def _legal_payable(game_state: dict[str, Any], legal_actions: list[str]) -> dict[int, bool | None]:
    """Hand instance id -> Arena's [OK] verdict for each "Cast X" in the legacy legal-action strings."""
    by_name: dict[str, int] = {}
    for card in game_state.get("hand") or []:
        if isinstance(card, dict) and card.get("name") and isinstance(card.get("instance_id"), int):
            by_name.setdefault(str(card["name"]).casefold(), card["instance_id"])
    verdicts: dict[int, bool | None] = {}
    for entry in legal_actions:
        text = str(entry or "").strip()
        if not text.lower().startswith("cast "):
            continue
        name = re.sub(r"\s*\[[^\]]*\]", "", text[5:]).strip().casefold()
        iid = by_name.get(name)
        if iid is not None:
            verdicts[iid] = "[ok]" in text.lower()
    return verdicts


def _option_prints(decision: Any, game_state: dict[str, Any] | None = None) -> tuple[list[int], bool]:
    """Keep all offered prints; only known non-card buttons or resolved targets can omit one."""
    out: list[int] = []
    all_bound = True
    zone_by_iid: dict[int, dict[str, Any]] = {}
    if isinstance(game_state, dict):
        for zone_name in ("battlefield", "stack", "graveyard", "exile", "hand", "command"):
            for card in game_state.get(zone_name) or ():
                if isinstance(card, dict) and type(card.get("instance_id")) is int:
                    zone_by_iid.setdefault(card["instance_id"], card)
    for option in getattr(decision, "options", ()) or ():
        meta = getattr(option, "meta", None) or {}
        oid = str(getattr(option, "option_id", "") or "")
        bound = oid in {"pass", "cancel", "done", SELECT_N_DECLINE} or oid.startswith(("mull:", "optional:"))
        for key in ("grpId", "grp_id", "card_grp_id"):
            value = meta.get(key)
            if type(value) is int and value > 4:
                bound = True
                if value not in out:
                    out.append(value)
        if not bound and (tgt_match := re.fullmatch(r"tgt:(\d+)", oid)) is not None:
            obj = zone_by_iid.get(int(tgt_match.group(1)))
            if obj is not None:
                if obj.get("is_token"):
                    bound = True
                else:
                    gid = obj.get("grp_id")
                    if type(gid) is int and gid > 4:
                        bound = True
                        if gid not in out:
                            out.append(gid)
            elif oid in {"tgt:1", "tgt:2"}:
                bound = True
        all_bound = all_bound and bound
    return out, all_bound


def _local_seat(state: dict[str, Any]) -> Any:
    seat = state.get("local_seat_id")
    if seat is None:
        seat = next(
            (
                player.get("seat_id")
                for player in state.get("players") or []
                if isinstance(player, dict) and player.get("is_local")
            ),
            None,
        )
    return seat


def _opponent_tapped_out(state: dict[str, Any]) -> bool:
    """Every land the opponent controls is tapped (they hold no mana for a trick or a flash blocker)."""
    local = _local_seat(state)
    lands = [
        card
        for card in state.get("battlefield") or []
        if local is not None
        and _controller_seat(card) not in (None, local)
        and (
            "land" in str(card.get("type_line") or "").lower()
            or "CardType_Land" in (card.get("card_types") or [])
        )
    ]
    return bool(lands) and all(card.get("is_tapped") for card in lands)


def _model_reasoning(plan: ActionPlan, action: GameAction) -> str:
    """What the plan said for ``action`` before a guard rewrites it: its reasoning and the plan's strategy."""
    if action.model_reasoning:
        return action.model_reasoning
    parts = [str(action.reasoning or "").strip(), str(plan.overall_strategy or "").strip()]
    return " | ".join(dict.fromkeys(part for part in parts if part))


def _lethal_this_turn(state: dict[str, Any]) -> bool | None:
    """Whether the board math finds our kill this turn; None when the board cannot be assessed."""
    try:
        from arenamcp import board_assessment

        facts = board_assessment.assess(state)
    except Exception as error:
        logger.debug("lethal check: no assessment (%s)", error)
        return None
    if facts is None:
        return None
    best = facts.lines[0] if getattr(facts, "lines", None) else None
    return bool(
        getattr(facts, "lethal_now", False)
        or getattr(facts, "posture", None) == "lethal"
        or (best is not None and getattr(best, "win_at", None) == 1)
    )


def _local_turn(state: dict[str, Any]) -> bool:
    turn = state.get("turn") or {}
    local = _local_seat(state)
    return local is not None and turn.get("active_player") == local


def _own_main_phase_with_empty_stack(state: dict[str, Any]) -> bool:
    turn = state.get("turn") or {}
    local = _local_seat(state)
    if local is None or turn.get("active_player") != local:
        return False
    return "main" in str(turn.get("phase") or "").lower() and not (state.get("stack") or [])


def own_stack_only(decision: Any, state: dict[str, Any]) -> str:
    """The name of our spell on top when everything on the stack is ours; '' otherwise."""
    import arenamcp.action_planner as _ap
    from arenamcp.mulligan_policy import hand_card

    local = _local_seat(state)
    stack = state.get("stack") or []
    if local is None or not stack:
        return ""
    if any(not isinstance(entry, dict) or _controller_seat(entry) != local for entry in stack):
        return ""
    for option in getattr(decision, "options", ()) or ():
        meta = option.meta or {}
        kind = str(meta.get("actionType") or "").removeprefix("ActionType_")
        if kind == "Play":
            return ""
        if kind == "Cast":
            card = _ap.find_source(state, meta)
            if card.get("type_line") and not hand_card(card).instant_speed:
                return ""
    return str(stack[0].get("name") or "spell")


def _controller_seat(card: dict[str, Any]) -> Any:
    return card.get("controller_seat_id") or card.get("owner_seat_id")


def _no_board_math_reason(decision: Any, state: dict[str, Any]) -> str:
    """Why the board-math fallback only drops a land or passes in this window."""
    turn = state.get("turn") or {}
    local = _local_seat(state)
    main = "main" in str(turn.get("phase") or "").lower()
    if local is not None and turn.get("active_player") == local and main:
        own = own_stack_only(decision, state)
        if own:
            return f"our own {own} is on the stack, so pass and let it resolve"
        if state.get("stack"):
            return "with a spell on the stack only a pass is safe"
    return "outside our main phase only a land drop or a pass is safe"


def _line_text(step: Any) -> str:
    """Speakable board-math line for this turn ("plays Island, then casts A and B")."""
    parts = []
    if step.land:
        parts.append(f"plays {step.land}")
    casts = list(step.casts)
    if casts:
        parts.append("casts " + (", ".join(casts[:-1]) + " and " + casts[-1] if len(casts) > 1 else casts[0]))
    return "the board-math line " + (", then ".join(parts) if parts else "casts nothing payable this turn")


def _is_instant_noncreature(card: dict[str, Any], role: str) -> bool:
    """True when ``card`` is an instant-speed noncreature/nonplaneswalker spell that creates no body."""
    from arenamcp.target_effects import resolves_to_creature

    if role in ("creature", "planeswalker") or resolves_to_creature(card):
        return False
    types_low = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    if "creature" in types_low or "planeswalker" in types_low:
        return False
    return bool(card.get("type_line") or card.get("card_types")) and hand_card(card).instant_speed


_COMBAT_KEYWORD_RE = re.compile(
    r"\b(?:flying|first strike|double strike|deathtouch|lifelink|menace|trample|vigilance|haste|ward|hexproof|indestructible)\b",
    re.IGNORECASE,
)
_PURE_MANA_TAP_COST_RE = re.compile(r"^(?:\{(?:(?:o?[0-9wubrgcWUBRGC/])+?|o?T)\}[\s,]*)+$")
_TEAM_P1P1_EFFECT_RE = re.compile(
    r"^put (?:a|\d+|one|two|three) \+1/\+1 counters? on each (?P<other>other )?creature you control\.$",
    re.IGNORECASE,
)
_OPP_COUNTER_PREVENTION_RE = re.compile(
    r"can't have \+1/\+1 counters|can't have counters put on them"
    r"|opponents? would put one or more counters",
    re.IGNORECASE,
)
_SYMMETRIC_COUNTER_PREVENTION_RE = re.compile(
    r"players can't get counters|counters can't be put on",
    re.IGNORECASE,
)
_DESTRUCTIVE_LABEL_RE = re.compile(r"\b(?:sacrifice|exile|discard|pay \d+ life)\b", re.IGNORECASE)
_MANA_SYMBOL_IN_COST_RE = re.compile(r"\{(?:o?[0-9xXwubrgcWUBRGC/]+)+\}")


def _is_land_card(card: dict[str, Any]) -> bool:
    types_low = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    return "land" in types_low.split("—")[0]


def _has_other_instant_mana_sink(
    battlefield: list[dict[str, Any]], local_seat: Any, exclude_id: Any, exclude_name: str = ""
) -> bool:
    """True when another friendly permanent has a non-mana instant-speed activated mana sink."""
    for perm in battlefield:
        if _controller_seat(perm) != local_seat or perm.get("instance_id") == exclude_id:
            continue
        if exclude_name and str(perm.get("name") or "") == exclude_name:
            continue
        if perm.get("is_face_down"):
            return True
        types_low = str(perm.get("type_line") or "").lower()
        if "treasure" in types_low:
            continue
        oracle_low = str(perm.get("oracle_text") or "").lower()
        for line in oracle_low.splitlines():
            if ":" not in line or "only as a sorcery" in line:
                continue
            cost_part, effect_part = line.split(":", 1)
            if not _MANA_SYMBOL_IN_COST_RE.search(cost_part):
                continue
            if perm.get("is_tapped") and re.search(r"\{o?t\}", cost_part):
                continue
            if re.match(r"^\s*add\s+(?:\{|one\s+mana|two\s+mana|three\s+mana)", effect_part.strip()):
                continue
            return True
    return False


def _has_instant_speed_hold(decision: Any, game_state: dict[str, Any]) -> bool:
    """True when we have an instant-speed spell/ability we may be holding mana for."""
    import arenamcp.action_planner as _ap
    from arenamcp.burn_timing import instant_speed

    def _card_instant(card: dict[str, Any]) -> bool:
        if instant_speed(card):
            return True
        return any(
            isinstance(face, dict) and instant_speed(face) for face in (card.get("related_faces") or ())
        )

    local_seat = _local_seat(game_state)
    for card in game_state.get("hand") or []:
        if not isinstance(card, dict):
            continue
        oracle_low = str(card.get("oracle_text") or "").lower()
        if _card_instant(card) or re.search(r"\b(?:cycling|channel)\b", oracle_low):
            return True
    for card in game_state.get("graveyard") or []:
        if not isinstance(card, dict) or card.get("owner_seat_id", local_seat) != local_seat:
            continue
        oracle_low = str(card.get("oracle_text") or "").lower()
        if _card_instant(card) and re.search(r"\b(?:flashback|jump-start)\b", oracle_low):
            return True
    for card in game_state.get("exile") or []:
        if not isinstance(card, dict) or card.get("owner_seat_id", local_seat) != local_seat:
            continue
        if card.get("is_face_down") or (
            _card_instant(card)
            and re.search(
                r"\b(?:plot|foretell|adventure|may cast|you may play)\b",
                str(card.get("oracle_text") or ""),
                re.I,
            )
        ):
            return True
    for option in getattr(decision, "options", ()) or ():
        meta = option.meta or {}
        if option.payable is False or meta.get("actionType") != "ActionType_Cast":
            continue
        card = _ap.find_source(game_state, meta)
        if card and _card_instant(card):
            return True
    return False


def pure_team_counter_activation(decision: Any, game_state: dict[str, Any]) -> tuple[Any, str] | None:
    """Return ``(option, reason)`` for a pure-upside team +1/+1 counter activation to prefer over passing.

    BUG-114FA0AF (2026-12-03, T24): with 0 cards in hand, 7 open mana, a chump-blocked 19/17
    Optimistic Scavenger, and an unmodified 2/2 Skyward Spider ("has flying as long as it's
    modified"), Autopilot repeatedly passed past ``Abandoned Air Temple`` ("{3}{W}, {T}: Put a
    +1/+1 counter on each creature you control.").

    Only triggers on our turn (Main 1, DeclareAttack before blockers, or Main 2) with empty
    stack, no playable land drop, no instant-speed spell to hold mana for, no counter prevention
    on the opponent's board, at least one friendly creature benefiting, and no proven lethal
    already on board.
    """
    import arenamcp.action_planner as _ap
    from arenamcp.combat_keywords import is_creature_now
    from arenamcp.decision_memory import _TURN_STEPS, turn_window

    if getattr(decision, "request_type", "") != "ActionsAvailable" or game_state.get("stack"):
        return None
    if not _local_turn(game_state):
        return None
    window = turn_window(game_state)
    allowed_windows = (
        _TURN_STEPS.index("main1"),
        _TURN_STEPS.index("declareattack"),
        _TURN_STEPS.index("main2"),
    )
    if window not in allowed_windows:
        return None
    if game_state.get("hand_complete") is False:
        return None
    if _lethal_this_turn(game_state) is True:
        return None
    options = [o for o in getattr(decision, "options", ()) or () if o.payable is not False]
    if any((o.meta or {}).get("actionType") == "ActionType_Play" for o in options):
        return None
    if window in (_TURN_STEPS.index("main1"), _TURN_STEPS.index("declareattack")):
        # Do not tap out before Main 2 when a nonland card is waiting in hand (e.g. a deferred cast).
        if any(isinstance(c, dict) and not _is_land_card(c) for c in game_state.get("hand") or ()):
            return None
    elif any((o.meta or {}).get("actionType") == "ActionType_Cast" and o.payable is True for o in options):
        # In Main 2, let the model / _main2_pass_concern decide cast-vs-pass rather than overriding casts.
        return None
    if _has_instant_speed_hold(decision, game_state):
        return None
    local_seat = _local_seat(game_state)
    battlefield = [c for c in game_state.get("battlefield") or [] if isinstance(c, dict)]
    for c in battlefield:
        oracle = str(c.get("oracle_text") or "")
        if _SYMMETRIC_COUNTER_PREVENTION_RE.search(oracle):
            return None
        if _controller_seat(c) != local_seat and _OPP_COUNTER_PREVENTION_RE.search(oracle):
            return None
    our_creatures = [c for c in battlefield if _controller_seat(c) == local_seat and is_creature_now(c)]
    if not our_creatures:
        return None
    attached_targets = {
        c.get("attached_to_id") or c.get("attached_to")
        for c in battlefield
        if (c.get("attached_to_id") or c.get("attached_to")) is not None
    }
    unmodified_payoffs = [
        str(c.get("name") or "")
        for c in our_creatures
        if not (c.get("counters") or {})
        and c.get("instance_id") not in attached_targets
        and re.search(r"\bmodified\b", str(c.get("oracle_text") or ""), re.I)
    ]
    for option in options:
        meta = option.meta or {}
        if option.payable is not True or meta.get("actionType") != "ActionType_Activate":
            continue
        if meta.get("targets"):
            continue
        card = _ap.find_source(game_state, meta)
        if not card or _controller_seat(card) != local_seat:
            continue
        if _has_other_instant_mana_sink(
            battlefield, local_seat, card.get("instance_id"), str(card.get("name") or "")
        ):
            continue
        raw = re.sub(r"<[^>]*>", " ", str(card.get("oracle_text") or ""))
        raw = re.sub(r"\([^)]*\)", " ", raw)
        non_mana_activated: list[tuple[str, str]] = []
        for raw_line in raw.splitlines():
            line = " ".join(raw_line.split())
            if ":" not in line:
                continue
            cost_part, effect_part = [p.strip() for p in line.split(":", 1)]
            if re.match(r"^add\b", effect_part, re.I):
                continue
            non_mana_activated.append((cost_part, effect_part))
        if not non_mana_activated:
            continue
        matched: list[tuple[str, re.Match[str]]] = []
        for cost_part, effect_part in non_mana_activated:
            m = _TEAM_P1P1_EFFECT_RE.match(effect_part)
            if m and _PURE_MANA_TAP_COST_RE.match(cost_part):
                matched.append((cost_part, m))
        if len(matched) != len(non_mana_activated):
            # Multi-ability permanent with another non-mana ability: only allow if label disambiguates
            # and names no destructive cost.
            label = str(option.label or "")
            if (
                not matched
                or not re.search(r"\+1/\+1 counter on each", label, re.I)
                or _DESTRUCTIVE_LABEL_RE.search(label)
            ):
                continue
        cost_part, m = matched[0]
        is_other_only = bool(m.group("other"))
        beneficiaries = [
            c for c in our_creatures if not is_other_only or c.get("instance_id") != card.get("instance_id")
        ]
        if not beneficiaries:
            continue
        if is_creature_now(card) and re.search(r"\{o?T\}", cost_part, re.I):
            continue  # Do not tap a creature that could attack or block.
        name = str(card.get("name") or _option_text(decision, option.option_id))
        extra = f" and modifies {', '.join(unmodified_payoffs)}" if unmodified_payoffs else ""
        return (
            option,
            f"activating {name} with open mana and no instant-speed play to permanently put a +1/+1 counter "
            f"on our {len(beneficiaries)} creature(s){extra}",
        )
    return None


def _lethal_instant_cast(decision: Any, game_state: dict[str, Any]) -> tuple[Any, str] | None:
    """Return ``(option, reason)`` for a proven immediate non-combat lethal cast on our turn outside main phase."""
    import arenamcp.action_planner as _ap

    if getattr(decision, "request_type", "") != "ActionsAvailable" or game_state.get("stack"):
        return None
    if not _local_turn(game_state):
        return None
    try:
        from arenamcp.board_assessment import assess

        assessment = assess(game_state)
    except Exception:
        return None
    source = getattr(assessment, "line_search", None) if assessment is not None else None
    best = getattr(source, "best", None) if source is not None else None
    if (
        best is None
        or not getattr(getattr(source, "model", None), "our_turn", False)
        or getattr(best, "win_at", None) != 1
        or getattr(source, "posture", "") != "lethal"
    ):
        return None
    steps = getattr(best, "steps", None) or ()
    if not steps or not getattr(steps[0], "casts", None) or getattr(steps[0], "attack", None):
        return None
    options = list(getattr(decision, "options", ()) or ())
    if getattr(steps[0], "land", "") and any(
        (o.meta or {}).get("actionType") == "ActionType_Play" and o.payable is not False for o in options
    ):
        return None
    scheduled = set(steps[0].casts)
    for option in options:
        meta = option.meta or {}
        if option.payable is not True or meta.get("actionType") != "ActionType_Cast":
            continue
        card = _ap.find_source(game_state, meta)
        name = str(card.get("name") or "")
        if name and name in scheduled and not unsafe_play_reason(game_state, card, "ActionType_Cast", meta):
            return option, f"the board-math line wins this turn by casting {name}"
    return None


def _is_holdable_flash_creature(card: dict[str, Any], role: str) -> bool:
    """True for a Flash creature without Haste that gains ambush/mana-flexibility by waiting."""
    types_low = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    if role != "creature" and "creature" not in types_low:
        return False
    if not (bool(card.get("type_line") or card.get("card_types")) and hand_card(card).instant_speed):
        return False
    rules = re.sub(r"\([^)]*\)", " ", str(card.get("oracle_text") or "")).lower()
    return not bool(re.search(r"\bhaste\b", rules))


def _creature_stat_tiebreak(card: dict[str, Any]) -> int:
    """Deterministic tie-breaker for same-CMC creatures (power + toughness + keyword count)."""
    if card.get("power") is None or card.get("toughness") is None:
        return 0
    p = _as_int(card.get("power"))
    t = _as_int(card.get("toughness"))
    rules = re.sub(r"\([^)]*\)", " ", str(card.get("oracle_text") or ""))
    kw_bonus = len(set(m.group(0).lower() for m in _COMBAT_KEYWORD_RE.finditer(rules)))
    return p + t + kw_bonus


def board_math_option_pick(decision: Any, game_state: dict[str, Any]) -> tuple[list[str], str]:
    """A priority-window choice without the model: land drop, then the board-math line."""
    import arenamcp.action_planner as _ap
    from arenamcp.board_assessment import has_unmodelled_additional_cost
    from arenamcp.mana import mana_cost_to_cmc

    fallback = _ap.ActionPlanner.deterministic_option_pick(decision)
    if decision.request_type != "ActionsAvailable" or not _ap._own_main_phase_with_empty_stack(game_state):
        if decision.request_type == "ActionsAvailable":
            team_act = pure_team_counter_activation(decision, game_state)
            if team_act is not None:
                return [team_act[0].option_id], team_act[1]
            lethal_cast = _lethal_instant_cast(decision, game_state)
            if lethal_cast is not None:
                return [lethal_cast[0].option_id], lethal_cast[1]
        return fallback, _no_board_math_reason(decision, game_state)
    assessment, option_role = None, None
    step, plan_text, scheduled = None, "", set()
    greedy: set[str] = set()
    assess_unmodelled: set[str] = set()
    try:
        from arenamcp.board_assessment import assess, option_role

        assessment = assess(game_state)
        if assessment is not None and assessment.our_turn and assessment.lookahead:
            first = assessment.lookahead[0]
            plan_text, scheduled = _line_text(first), set(first.casts)
            step = first
            assess_unmodelled = set(getattr(assessment, "unmodelled", ()) or ())
            if not scheduled:
                baseline = getattr(getattr(assessment, "line_search", None), "baseline", None)
                steps = getattr(baseline, "steps", None) or ()
                greedy = set(getattr(steps[0], "casts", ()) or ()) if steps else set()
    except Exception as error:
        logger.debug("board-math fallback: no assessment: %s", error)
        assessment = None
    options = [option for option in decision.options if option.payable is not False]
    deferred: set[str] = set()
    phase = str((game_state.get("turn") or {}).get("phase") or "")
    if step is not None and getattr(step, "attack", None) and "main1" in phase.lower().replace("_", ""):
        deferred = set(getattr(step, "post_combat", None) or ())

    def name_of(option: Any) -> str:
        return str(_ap.find_source(game_state, option.meta or {}).get("name") or "")

    from arenamcp.landfall_order import landfall_first, superfluous_bluff_land

    lands = [
        option
        for option in options
        if (option.meta or {}).get("actionType") == "ActionType_Play"
        and not superfluous_bluff_land(option, game_state)
    ]
    if lands:
        wanted = str(step.land or "") if step is not None else ""
        pick = (
            next((option for option in lands if wanted and name_of(option) == wanted), None)
            or next((option for option in lands if untapped_land_drop(game_state, [option])), None)
            or lands[0]
        )

        first = landfall_first(decision, game_state, pick.option_id, planned_names=scheduled | greedy)
        if first is not None:
            return [first.option_id], first.reason
        return [pick.option_id], plan_text or "no board assessment, so the land drop comes first"

    castable_attr = getattr(step, "castable", None) if step is not None else None
    step_castable = set(castable_attr) if castable_attr is not None else set()
    picks: list[tuple[tuple[bool, bool, int, int], Any]] = []
    backup_picks: list[tuple[tuple[bool, int, int], Any]] = []
    unseen_threats: list[tuple[tuple[bool, int, int], Any]] = []
    proactive_unmodelled: list[tuple[int, Any]] = []
    greedy_standin_names: list[str] = []
    held_greedy_instant = False
    for option in options:
        meta = option.meta or {}
        if option.payable is not True or meta.get("actionType") != "ActionType_Cast":
            continue
        card = _ap.find_source(game_state, meta)
        name = str(card.get("name") or "")
        from arenamcp.rules_engine import _normalize_mana_symbols

        cost = _normalize_mana_symbols(str(card.get("mana_cost") or ""))
        if not name:
            continue
        try:
            from arenamcp.line_search_moves import unmodelled_effect
        except Exception:
            unmodelled_effect = None
        if "{x}" in cost.lower():
            if not (
                step is not None
                and name in scheduled
                and unmodelled_effect is not None
                and unmodelled_effect(card) == ""
            ):
                continue
        try:
            role = option_role(option, game_state) if option_role is not None else "other"
        except Exception:
            role = "other"
        if role in _REACTIVE_CAST_ROLES or name in deferred:
            continue
        if (
            "flash" in re.sub(r"\([^()]*\)", "", str(card.get("oracle_text") or "")).lower()
            and unpayable_graveyard_flashback(game_state, card, meta) is not None
        ):
            continue
        if has_unmodelled_additional_cost(card):
            continue
        cmc = mana_cost_to_cmc(cost)
        is_inst_noncre = _is_instant_noncreature(card, role)
        is_flash_cre = _is_holdable_flash_creature(card, role)
        stat_score = _creature_stat_tiebreak(card)
        if role in ("creature", "planeswalker"):
            backup_picks.append(((not is_flash_cre, cmc, stat_score), option))
        is_safe_fallback = not unsafe_play_reason(game_state, card, str(meta.get("actionType") or ""), meta)
        if is_safe_fallback and step is not None and castable_attr is not None:
            if role in ("creature", "planeswalker") and name not in step_castable:
                unseen_threats.append(((not is_flash_cre, cmc, stat_score), option))
            elif role not in _REACTIVE_UNMODELLED_ROLES:
                types_low = (
                    f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}"
                ).lower()
                is_proactive_perm = (
                    ("artifact" in types_low or "enchantment" in types_low)
                    and "aura" not in types_low
                    and "creature" not in types_low
                    and not (
                        (card.get("type_line") or card.get("card_types")) and hand_card(card).instant_speed
                    )
                )
                is_unmodelled_perm = (
                    (bool(unmodelled_effect(card)) if unmodelled_effect is not None else False)
                    or (name in assess_unmodelled)
                    or (name not in step_castable)
                )
                if is_proactive_perm and is_unmodelled_perm and not _has_mandatory_cast_or_etb_target(card):
                    proactive_unmodelled.append((cmc, option))
        if step is not None:
            if name not in scheduled:
                if name in greedy and (is_inst_noncre or is_flash_cre):
                    held_greedy_instant = True
                    continue
                if name not in greedy:
                    continue
                greedy_standin_names.append(name)
        elif assessment is not None or role not in ("creature", "planeswalker"):
            continue
        picks.append(((not is_inst_noncre, not is_flash_cre, cmc, stat_score), option))
    if picks:
        _, option = max(picks, key=lambda item: item[0])
        if step is not None and not scheduled:
            casts = sorted(set(greedy_standin_names) or greedy)
            plan_text = (
                "the best searched line holds this turn, so the greedy schedule's cast stands in: "
                + (", ".join(casts[:-1]) + " and " + casts[-1] if len(casts) > 1 else casts[0])
            )
        return [option.option_id], plan_text or "no board assessment, so the biggest payable creature"
    if (
        backup_picks
        and step is not None
        and (scheduled or (greedy and not held_greedy_instant))
        and not deferred
    ):
        _, option = max(backup_picks, key=lambda item: item[0])
        return [option.option_id], (
            f"{plan_text}; scheduled cast unavailable in menu, deploying biggest payable threat instead"
        )
    if unseen_threats and not deferred:
        _, option = max(unseen_threats, key=lambda item: item[0])
        return [option.option_id], (f"{plan_text}; deploying payable threat not modelled in board-math mana")
    if (
        proactive_unmodelled
        and step is not None
        and not scheduled
        and (not greedy or held_greedy_instant)
        and not deferred
    ):
        _, option = max(proactive_unmodelled, key=lambda item: item[0])
        return [option.option_id], (f"{plan_text}; deploying proactive permanent unmodelled by board math")
    if not deferred:
        team_act = pure_team_counter_activation(decision, game_state)
        if team_act is not None:
            return [team_act[0].option_id], team_act[1]
    if any(option.option_id == "pass" for option in options):
        if deferred:
            later = ", ".join(sorted(deferred))
            return ["pass"], f"{plan_text}; attack first, {later} after combat"
        return ["pass"], "passing: no safe payable cast from the searched line is available in this menu"
    return fallback, "no pass option, so the first legal option"


def _option_text(decision: Any, option_id: str) -> str:
    """An option's label for logs, without the ability text in brackets or a final period."""
    option = decision.find(option_id)
    label = str(getattr(option, "label", "") or option_id)
    return label.split(" [", 1)[0].strip().rstrip(".") or option_id


def _unmodelled_options(result: Any, decision: Any, state: dict[str, Any]) -> dict[str, str]:
    """Payable casts whose effect the line search drops: option id -> "card (why)"."""
    from arenamcp.line_guard import unmodelled_cast

    found: dict[str, str] = {}
    for option in getattr(decision, "options", ()) or ():
        meta = option.meta or {}
        if option.payable is False or "cast" not in str(meta.get("actionType") or "").lower():
            continue
        why = unmodelled_cast(result, option, state)
        if why:
            found[option.option_id] = why
    return found


def _kill_names(names: tuple[str, ...]) -> str:
    """' (kills Healer's Hawk, Soldier ×2)' / ' (kills nothing)' for a mode's ``ModeComparison.kills``."""
    counts: dict[str, int] = {}
    for name in names:
        counts[name] = counts.get(name, 0) + 1
    shown = [name if n == 1 else f"{name} ×{n}" for name, n in counts.items()]
    if len(shown) > 4:
        shown = [*shown[:3], f"+{sum(list(counts.values())[3:])} more"]
    return f" (kills {', '.join(shown)})" if shown else " (kills nothing)"


def _modes_line(comparison: Any, decision: Any, max_chars: int = 400) -> str:
    """The 'MODES ...' line for a modal menu: each mode's searched outcome, or ''."""
    try:
        from arenamcp.line_guard import _life_parts

        if comparison is None or not getattr(comparison, "complete", False):
            return ""
        head = (
            "MODES (each searched with this choice resolved; the role and board facts below were "
            "computed before it resolves): "
        )
        parts = []
        for option in decision.options:
            line = comparison.lines.get(option.option_id)
            if line is None:
                continue
            kind = comparison.modes.get(option.option_id) or _option_text(decision, option.option_id)
            if kind == "other":
                kind = _option_text(decision, option.option_id).split(": ", 1)[-1][:48] + " (not modelled)"
            killed = (getattr(comparison, "kills", None) or {}).get(option.option_id)
            if killed is not None:
                kind += _kill_names(tuple(killed))
            outcome = ", ".join(_life_parts(line, modal=True)) or line.outcome_text()
            parts.append(f"{kind} — {outcome}")
        if len(parts) < 2:
            return ""
        text = head + " | ".join(parts)
        return text if len(text) <= max_chars else text[: max_chars - 1] + "…"
    except Exception as error:
        logger.debug("modes line skipped: %s", error)
        return ""


def line_fallback_option_pick(
    decision: Any, game_state: dict[str, Any], board_pick: list[str]
) -> tuple[list[str], str] | None:
    """The best searched line's first play when the model gave no usable answer, or None."""
    import arenamcp.action_planner as _ap

    if decision.request_type != "ActionsAvailable" or not _ap._own_main_phase_with_empty_stack(game_state):
        return None
    try:
        from arenamcp.board_assessment import assess, card_role
        from arenamcp.line_guard import line_fallback_pick
        from arenamcp.line_search import WIN, action_key

        assessment = assess(game_state)
        result = getattr(assessment, "line_search", None)
        if assessment is None or result is None:
            return None
        picked = line_fallback_pick(result, decision, game_state)
        if not picked or len(picked) != 1 or picked == board_pick:
            return None
        option = decision.find(picked[0])
        if option is None:
            return None
        meta = option.meta or {}
        if meta.get("actionType") != "ActionType_Play" and option.payable is not True:
            return None
        if meta.get("actionType") == "ActionType_Cast":
            fb_card = _ap.find_source(game_state, meta)
            if (
                "flash" in re.sub(r"\([^()]*\)", "", str(fb_card.get("oracle_text") or "")).lower()
                and unpayable_graveyard_flashback(game_state, fb_card, meta) is not None
            ):
                return None
        best = result.best
        aimed = dict(best.steps[0].targets) if best.steps else {}
        pick_card = _ap.find_source(game_state, meta)
        line_aimed = str(pick_card.get("name") or "") in aimed
        current = decision.find(board_pick[0]) if len(board_pick) == 1 else None
        if current is not None and current.option_id != "pass":
            key = action_key(current, game_state)
            if key is not None and key in best.first_actions:
                cur_meta = current.meta or {}
                cur_card = (
                    _ap.find_source(game_state, cur_meta)
                    if cur_meta.get("actionType") == "ActionType_Cast"
                    else {}
                )
                urgent = bool(
                    getattr(assessment, "survival_mode", False)
                    or (best.cls == WIN and best.win_at == 1)
                    or (best.steps and best.steps[0].attack)
                    or result.only_survivor
                    or result.only_first_attack_survivor
                    or result.dead_in_greedy is not None
                )
                if (
                    cur_meta.get("actionType") == "ActionType_Play"
                    or not line_aimed
                    or (
                        not urgent
                        and cur_card
                        and pick_card
                        and meta.get("actionType") == "ActionType_Cast"
                        and not _is_instant_noncreature(cur_card, card_role(cur_card))
                        and _is_instant_noncreature(pick_card, card_role(pick_card))
                    )
                ):
                    return None
        return picked, f"the best searched line is {best.summary()}"
    except Exception as error:
        logger.debug("line fallback pick skipped: %s", error)
        return None


def line_casts_option(decision: Any, game_state: dict[str, Any], option_id: str, reasoning: str = "") -> str:
    """Why the searched line casts ``option_id``'s spell this turn, or "" (ledger #86)."""
    import arenamcp.action_planner as _ap

    if decision.request_type != "ActionsAvailable" or not _ap._own_main_phase_with_empty_stack(game_state):
        return ""
    option = decision.find(option_id)
    meta = (option.meta if option is not None else None) or {}
    if option is None or option.payable is not True or meta.get("actionType") != "ActionType_Cast":
        return ""
    name = str(_ap.find_source(game_state, meta).get("name") or "")
    if not name:
        return ""
    try:
        from arenamcp.board_assessment import assess

        assessment = assess(game_state)
        if assessment is None or not assessment.our_turn or not assessment.lookahead:
            return ""
        first = assessment.lookahead[0]
        casts, why = set(first.casts), f"the searched line casts {name} this turn"
        if not casts:
            baseline = getattr(getattr(assessment, "line_search", None), "baseline", None)
            steps = getattr(baseline, "steps", None) or ()
            casts = set(getattr(steps[0], "casts", ()) or ()) if steps else set()
            why = f"the searched line holds, and the greedy schedule casts {name} this turn"
    except Exception as error:
        logger.debug("line cast check skipped: %s", error)
        return ""
    if name not in casts:
        return ""
    target = _ap.ActionPlanner._searched_line_target(game_state, name)[0]
    if target and not _reasoning_names_target(reasoning, target):
        return ""
    return why


def board_math_agreement(
    decision: Any, game_state: dict[str, Any], chosen: list[str], reasoning: str = ""
) -> str:
    """Why the board-math fallback would play exactly ``chosen`` here, or ""."""
    import arenamcp.action_planner as _ap

    chosen = [str(option_id) for option_id in chosen or []]
    if decision.request_type != "ActionsAvailable" or len(chosen) != 1 or chosen == ["pass"]:
        return ""
    if not _ap._own_main_phase_with_empty_stack(game_state):
        return ""
    picked, why = _ap.board_math_option_pick(decision, game_state)
    line = _ap.line_fallback_option_pick(decision, game_state, picked)
    if line is not None:
        picked, why = line
    if picked != chosen:
        return ""
    option = decision.find(chosen[0])
    card = _ap.find_source(game_state, (option.meta if option is not None else None) or {})
    name = str(card.get("name") or "")
    target, target_id = _ap.ActionPlanner._searched_line_target(game_state, name) if name else ("", 0)
    if target and not _reasoning_names_target(reasoning, target, target_id=target_id, game_state=game_state):
        logger.info(
            "typed-decision: the low answer casts the line's %s but not at its target (%s): %r",
            name,
            "the opponent" if target == "opponent" else target,
            str(reasoning or "")[:160],
        )
        return ""
    modal = "•" in str(card.get("oracle_text") or "")
    mode = _ap.ActionPlanner._searched_line_mode(game_state, name) if name and modal else ""
    if mode:
        try:
            from arenamcp.mode_claims import other_modes_named

            others = other_modes_named(reasoning, card, mode)
        except Exception as error:
            logger.debug("line mode check failed: %s", error)
            return ""
        if others:
            logger.info(
                "typed-decision: the low answer casts the line's %s but names %s, "
                "not the line's mode (%s): %r",
                name,
                ", ".join(others),
                mode,
                str(reasoning or "")[:160],
            )
            return ""
    return why or "the board-math play"


_FACE_TARGET_RE = re.compile(
    r"\b(?:face|go(?:es|ing)? face|(?:at|to|into|on|target(?:ing)?) (?:the )?(?:opponent|opponent's (?:face|life)|player)"
    r"|their (?:face|life(?: total)?|head)|(?:opponent|player) directly)\b",
    re.IGNORECASE,
)


_ID_MENTION_RE = re.compile(r"(?:\[id:\s*|\bid[: ]\s*|#)(\d+)", re.IGNORECASE)
_UNDAMAGED_RE = re.compile(r"\b(?:undamaged|unhurt|unwounded)\b", re.IGNORECASE)
_DAMAGED_RE = re.compile(r"\b(?:\d+-)?(?:damaged|wounded|injured)\b", re.IGNORECASE)


def _reasoning_names_target(
    reasoning: str, target: str, *, target_id: int = 0, game_state: dict[str, Any] | None = None
) -> bool:
    """Whether ``reasoning`` aims the cast where the searched line does ("opponent" or a creature's name)."""
    text = str(reasoning or "")
    if not text:
        return False
    aimed = re.sub(r"\b(?:instead of|rather than|over|not)\b[^.;,:—–]*", " ", text, flags=re.IGNORECASE)
    face = bool(_FACE_TARGET_RE.search(aimed))
    if target == "opponent":
        return face
    folded = aimed.casefold()
    name = target.casefold()
    words = [word for word in re.findall(r"[a-z0-9']+", name.split(",")[0]) if len(word) >= 4]
    named = name in folded or any(re.search(rf"\b{re.escape(word)}\b", folded) for word in words)
    if not named or face:
        return False
    if not target_id or not isinstance(game_state, dict):
        return True
    local_seat = _local_seat(game_state)
    bodies = {
        _as_int(card.get("instance_id")): card
        for card in game_state.get("battlefield", []) or []
        if card.get("name") == target and card.get("controller_seat_id") != local_seat
    }
    if target_id not in bodies or len(bodies) == 1:
        return True
    mentioned = {int(found) for found in _ID_MENTION_RE.findall(aimed)}
    if mentioned & set(bodies):
        return target_id in mentioned
    damaged = {iid: _as_int(card.get("damage")) > 0 for iid, card in bodies.items()}
    if list(damaged.values()).count(damaged[target_id]) != 1:
        return False
    says_damaged, says_undamaged = bool(_DAMAGED_RE.search(aimed)), bool(_UNDAMAGED_RE.search(aimed))
    if says_damaged == says_undamaged:
        return False
    return says_damaged == damaged[target_id]


def board_math_legacy_plan(
    game_state: dict[str, Any],
    legal_actions: list[str] | None,
    trigger: str = "",
    *,
    lead: str = "Model unavailable",
    fallback_reason: str = FALLBACK_LLM_UNAVAILABLE,
) -> ActionPlan:
    """:func:`board_math_option_pick` for the legacy legal-action-string path."""
    import arenamcp.action_planner as _ap
    from arenamcp.decisions import DecisionOption, PendingDecision

    turn = int(((game_state.get("turn") or {}).get("turn_number")) or 0)
    plan = ActionPlan(trigger=trigger, turn_number=turn, fallback_reason=fallback_reason)
    hand: dict[str, dict] = {}
    cards = list(game_state.get("hand") or [])
    if game_state.get("command"):
        from arenamcp.board_model import our_commanders

        cards += [c.card for c in our_commanders(game_state)]
    for card in cards:
        if isinstance(card, dict) and card.get("name"):
            hand.setdefault(str(card["name"]).casefold(), card)
    options: list[Any] = []
    texts: dict[str, str] = {}
    for index, entry in enumerate(legal_actions or []):
        text = str(entry or "").strip()
        lower = text.lower()
        if lower == "pass":
            if "pass" not in texts:
                options.append(DecisionOption("pass", "Pass"))
                texts["pass"] = text
            continue
        if lower.startswith("play land:"):
            kind, rest, payable = "ActionType_Play", text.split(":", 1)[1], None
        elif lower.startswith("cast "):
            kind, rest, payable = "ActionType_Cast", text[5:], "[ok]" in lower
        else:
            continue
        card = hand.get(re.sub(r"\s*\[[^\]]*\]", "", rest).strip().casefold())
        if card is None:
            continue
        option_id = f"legal:{index}"
        meta = {"actionType": kind, "instanceId": card.get("instance_id"), "grpId": card.get("grp_id")}
        options.append(DecisionOption(option_id, text, payable=payable, meta=meta))
        texts[option_id] = text
    if not options:
        return plan
    decision = PendingDecision((0, 0), "ActionsAvailable", tuple(options), can_pass="pass" in texts)
    picked, why = _ap.board_math_option_pick(decision, game_state)
    if len(picked) != 1 or picked[0] not in texts:
        return plan
    if picked[0] == "pass":
        action = GameAction(action_type=ActionType.PASS_PRIORITY)
    else:
        action = _ap.ActionPlanner.__new__(_ap.ActionPlanner)._legal_action_to_action(texts[picked[0]])
        if action is None:
            return plan
    action.reasoning = f"{lead}; {why}."
    plan.actions = [action]
    plan.overall_strategy = f"[local-fallback] {why}"
    plan.voice_advice = plan.spoken_actions()
    logger.warning("Legacy fallback (%s): %s -> %s", lead.lower(), why, texts[picked[0]])
    return plan
