"""Protection from a chosen player and player protection-from-everything state.

The chosen-player link is attached to the object, not its current controller.
Ability IDs are from Arena's card database: 90240 chooses a player on entry,
and 101226 / 45307 grant protection from that chosen player. Ability ID 266
grants a player protection from everything via ``AnnotationType_AddAbility``.
"""

from __future__ import annotations

import re
from typing import Any

PLAYER_PROTECTION_ABILITIES = {90240: frozenset({101226, 45307})}
# Verified in Arena GRE AnnotationType_AddAbility + AnnotationType_LayeredEffect
# targeting a player seat when an "until your next turn" protection-from-everything
# trigger resolves.
PROTECTION_FROM_EVERYTHING_ABILITY_GRP_IDS = frozenset({266})
_RING_ETB_ABILITY_GRP_IDS = frozenset({167141})

_STATIC_PLAYER_PRO_EVERYTHING_RE = re.compile(
    r"(?:^|\n)\s*you have protection from everything\b",
)
_ETB_UNTIL_NEXT_TURN_PRO_EVERYTHING_RE = re.compile(
    r"\bwhen\b[^.\n]*?\benters(?: the battlefield)?,\s*"
    r"(?:(?P<if_cast>if you cast (?:it|this [^,\n]+)),\s*)?"
    r"you gain protection from everything until your next turn\b",
)
_ETB_UNTIL_EOT_PRO_EVERYTHING_RE = re.compile(
    r"\bwhen\b[^.\n]*?\benters(?: the battlefield)?,\s*"
    r"(?:(?P<if_cast>if you cast (?:it|this [^,\n]+)),\s*)?"
    r"you gain protection from everything until end of turn\b",
)


def active_player_protection(links: dict, ability_ids: list[int]) -> list[int]:
    abilities = set(ability_ids)
    return sorted(
        {
            int(player)
            for choice, player in links.items()
            if PLAYER_PROTECTION_ABILITIES.get(int(choice), frozenset()) & abilities and int(player) > 0
        }
    )


def source_controller(card: dict) -> int | None:
    """Current controller of a source, including a projected spell/ETB mode."""
    inner = card.get("_card")
    for candidate in (card, inner if isinstance(inner, dict) else {}):
        for key in ("_source_controller_seat_id", "controller_seat_id"):
            if candidate.get(key):
                return int(candidate[key])
    # Missing control is unknown, not proof the source is uncontrolled.
    # Ownership alone cannot establish whose protection applies to a permanent.
    return None


def protected_players(card: dict) -> tuple[int, ...]:
    inner = card.get("_card")
    value = card.get("protection_from_players")
    if value is None and isinstance(inner, dict):
        value = inner.get("protection_from_players")
    if not value:
        return ()
    return tuple(sorted(int(player) for player in value if int(player) > 0))


def protected_from_player_source(protected: dict, source: dict) -> bool:
    players = protected_players(protected)
    if not players:
        return False
    controller = source_controller(source)
    return controller is not None and controller in players


def _clean_oracle_for_protection(text: str) -> str:
    cleaned = re.sub(r"<[^>]*>", "", str(text or "")).replace("’", "'").lower()
    while re.search(r"\([^()]*\)", cleaned):
        cleaned = re.sub(r"\([^()]*\)", "", cleaned)
    return cleaned


def _local_seat(state: dict[str, Any]) -> int | None:
    seat = state.get("local_seat_id")
    if seat is not None and not isinstance(seat, bool) and seat != "":
        try:
            return int(seat)
        except (TypeError, ValueError):
            return None
    for player in state.get("players") or []:
        if isinstance(player, dict) and player.get("is_local") and player.get("seat_id") is not None:
            try:
                return int(player["seat_id"])
            except (TypeError, ValueError):
                return None
    return None


def _opponent_seat(state: dict[str, Any]) -> int | None:
    local = _local_seat(state)
    opp = state.get("opponent_seat_id")
    if opp is not None and not isinstance(opp, bool) and opp != "":
        try:
            opp_int = int(opp)
            if opp_int != local:
                return opp_int
        except (TypeError, ValueError):
            pass
    for player in state.get("players") or []:
        if not isinstance(player, dict):
            continue
        seat = player.get("seat_id")
        if seat is None or isinstance(seat, bool):
            continue
        try:
            seat_int = int(seat)
        except (TypeError, ValueError):
            continue
        if local is not None:
            if seat_int != local:
                return seat_int
        elif player.get("is_local") is False:
            return seat_int
    return None


def _annotation_grants_protection_from_everything(ann: dict[str, Any], seat_id: int) -> bool:
    if not isinstance(ann, dict):
        return False
    raw_types = ann.get("type") or ann.get("types") or ()
    types = {str(t) for t in (raw_types if isinstance(raw_types, (list, tuple, set)) else (raw_types,))}
    if "AnnotationType_AddAbility" not in types:
        return False
    affected = ann.get("affectedIds")
    if affected is None:
        affected = ann.get("affected_ids")
    if not isinstance(affected, (list, tuple, set)):
        return False
    if seat_id not in {int(x) for x in affected if isinstance(x, int) and not isinstance(x, bool)}:
        return False
    for detail in ann.get("details") or ():
        if not isinstance(detail, dict):
            continue
        if str(detail.get("key") or "").lower() not in ("grpid", "abilitygrpid"):
            continue
        vals = detail.get("valueInt32")
        if vals is None:
            vals = detail.get("value")
        if isinstance(vals, int) and not isinstance(vals, bool):
            vals = [vals]
        if isinstance(vals, (list, tuple, set)):
            if any(
                isinstance(v, int)
                and not isinstance(v, bool)
                and v in PROTECTION_FROM_EVERYTHING_ABILITY_GRP_IDS
                for v in vals
            ):
                return True
    return False


def _perm_lost_all_abilities(perm: dict[str, Any]) -> bool:
    if perm.get("lost_all_abilities") or perm.get("abilities_removed"):
        return True
    removed = {str(r).strip().lower() for r in (perm.get("removed_abilities") or ())}
    if removed & {"all abilities", "all", "*"}:
        return True
    has_printed_text = bool(str(perm.get("oracle_text") or "").strip())
    if (
        "ability_grp_ids" in perm
        and not perm.get("ability_grp_ids")
        and not perm.get("granted_abilities")
        and not perm.get("keywords")
        and not perm.get("native_abilities_incomplete")
        and has_printed_text
    ):
        return True
    return False


def _seat_had_turn_after(state: dict[str, Any], seat: int, etb_turn: int, turn_num: int) -> bool | None:
    """Check optional turn history for whether ``seat`` began a turn in ``(etb_turn, turn_num]``."""
    turn = state.get("turn") or state.get("turn_info") or {}
    history = (
        state.get("turn_history")
        or state.get("recent_turns")
        or turn.get("turn_history")
        or turn.get("recent_turns")
    )
    if not isinstance(history, (list, tuple)) or not history:
        return None
    active_by_turn: dict[int, int] = {}
    for entry in history:
        if not isinstance(entry, dict):
            continue
        t = entry.get("turn_number", entry.get("turn"))
        ap = entry.get("active_player")
        if (
            isinstance(t, int)
            and not isinstance(t, bool)
            and isinstance(ap, int)
            and not isinstance(ap, bool)
        ):
            active_by_turn[t] = ap
    if not active_by_turn:
        return None
    for t in range(etb_turn + 1, turn_num + 1):
        if active_by_turn.get(t) == seat:
            return True
    if all(t in active_by_turn for t in range(etb_turn + 1, turn_num + 1)):
        return False
    return None


def _until_next_turn_window_active(
    state: dict[str, Any],
    turn: dict[str, Any],
    seat: int,
    etb_turn: int,
    turn_num: int,
    active_player: int | None,
) -> bool:
    """Whether an 'until your next turn' ETB window from ``etb_turn`` is still active."""
    if turn_num < etb_turn:
        return False
    if turn_num == etb_turn:
        return True
    # Controller is currently taking a turn after etb_turn -> their next turn has begun.
    if active_player == seat:
        return False
    if active_player is None:
        return False
    had_turn = _seat_had_turn_after(state, seat, etb_turn, turn_num)
    if had_turn is True:
        return False
    if had_turn is False:
        return True
    # Immediately following turn with another active player: seat cannot have started a turn yet.
    if turn_num == etb_turn + 1:
        return True
    # Extra turn immediately following etb_turn + 1 by a non-controller player.
    if turn_num == etb_turn + 2 and bool(turn.get("is_extra_turn") or turn.get("extra_turn")):
        return True
    return False


def _etb_protection_unresolved_on_stack(
    perm: dict[str, Any], state: dict[str, Any], turn_num: int | None
) -> bool:
    iid = perm.get("instance_id")
    if iid is None:
        return False
    etb_turn = perm.get("turn_entered_battlefield")
    if isinstance(turn_num, int) and isinstance(etb_turn, int) and etb_turn != turn_num:
        return False
    for obj in state.get("stack") or []:
        if not isinstance(obj, dict):
            continue
        if obj.get("parent_instance_id") != iid:
            continue
        kind = str(obj.get("object_kind") or "").strip().upper().removeprefix("GAMEOBJECTTYPE_")
        if (
            kind
            and kind not in ("ABILITY", "TRIGGER_HOLDER", "TRIGGERHOLDER", "UNKNOWN")
            and "ability" not in str(obj.get("type_line") or "").lower()
        ):
            continue
        if obj.get("grp_id") in _RING_ETB_ABILITY_GRP_IDS:
            return True
        text = _clean_oracle_for_protection(str(obj.get("oracle_text") or obj.get("ability_text") or ""))
        if "protection from everything" in text:
            return True
    return False


def player_protection_sources(
    state: dict[str, Any],
    seat_id: int | None,
    *,
    confirmed_only: bool = False,
) -> list[str]:
    """Active sources granting ``seat_id`` protection from everything in ``state``.

    Reads explicit player fields (Path A), GRE ``AnnotationType_AddAbility``
    annotations with ability grpId 266 (Path B), and active battlefield
    permanents whose Oracle text grants their controller protection from
    everything (Path C: static or bounded ETB "until your next turn" / "until
    end of turn" window).

    When ``confirmed_only=True``, unconfirmed ``if you cast`` Path C fallbacks
    (where ``entered_from_cast`` is not explicitly ``True``) are excluded so
    hard-blocks never fire on put-into-play or unknown-origin permanents.
    Permanents with ``entered_from_cast is False`` or
    ``entered_without_cast is True`` are NEVER treated as active protection.
    Never matches card names.
    """
    if not isinstance(state, dict) or seat_id is None or isinstance(seat_id, bool):
        return []
    try:
        seat = int(seat_id)
    except (TypeError, ValueError):
        return []

    sources: list[str] = []

    for player in state.get("players") or []:
        if not isinstance(player, dict) or player.get("seat_id") != seat:
            continue
        if player.get("protection_from_everything") is True:
            sources.append("player protection from everything")
        for ability_id in player.get("ability_grp_ids") or ():
            if (
                isinstance(ability_id, int)
                and not isinstance(ability_id, bool)
                and ability_id in PROTECTION_FROM_EVERYTHING_ABILITY_GRP_IDS
            ):
                sources.append("GRE player protection from everything")
                break
        for field in ("protection_from", "granted_abilities", "keywords", "designations"):
            raw = player.get(field)
            if isinstance(raw, str):
                raw = [raw]
            for val in raw or ():
                low = str(val or "").strip().lower()
                if low == "everything" or "protection from everything" in low:
                    sources.append("player protection from everything")
                    break

    for key in ("persistent_annotations", "persistentAnnotations", "annotations"):
        for ann in state.get(key) or ():
            if _annotation_grants_protection_from_everything(ann, seat):
                sources.append("GRE protection from everything effect")
                break

    turn = state.get("turn") or state.get("turn_info") or {}
    turn_num = turn.get("turn_number")
    if isinstance(turn_num, bool) or not isinstance(turn_num, int):
        turn_num = None
    active_player = turn.get("active_player")
    if isinstance(active_player, bool) or not isinstance(active_player, int):
        active_player = None

    for perm in state.get("battlefield") or []:
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        if ctrl != seat:
            continue
        removed = {str(r).strip().lower() for r in (perm.get("removed_abilities") or ())}
        if removed & {"all abilities", "all", "*"}:
            continue
        text = _clean_oracle_for_protection(str(perm.get("oracle_text") or ""))
        if "protection from everything" not in text:
            continue
        name = str(perm.get("name") or "permanent")
        if _STATIC_PLAYER_PRO_EVERYTHING_RE.search(text):
            if not _perm_lost_all_abilities(perm):
                sources.append(name)
            continue
        etb_turn = perm.get("turn_entered_battlefield")
        if isinstance(etb_turn, bool) or not isinstance(etb_turn, int) or etb_turn < 0:
            continue
        match_next = _ETB_UNTIL_NEXT_TURN_PRO_EVERYTHING_RE.search(text)
        match_eot = None if match_next else _ETB_UNTIL_EOT_PRO_EVERYTHING_RE.search(text)
        match = match_next or match_eot
        if not match:
            continue
        requires_cast = bool(match.group("if_cast")) or "if you cast" in text
        entered_from_cast = perm.get("entered_from_cast")
        if requires_cast:
            if entered_from_cast is False or perm.get("entered_without_cast") is True:
                continue
            if confirmed_only and entered_from_cast is not True:
                continue
        if _etb_protection_unresolved_on_stack(perm, state, turn_num):
            continue
        if match_next and turn_num is not None:
            if _until_next_turn_window_active(state, turn, seat, etb_turn, turn_num, active_player):
                sources.append(name)
        elif match_eot and turn_num is not None:
            if turn_num == etb_turn:
                sources.append(name)

    return list(dict.fromkeys(sources))


def player_has_protection_from_everything(
    state: dict[str, Any],
    seat_id: int | None,
    *,
    confirmed_only: bool = False,
) -> bool:
    """Whether ``seat_id`` currently has protection from everything."""
    return bool(player_protection_sources(state, seat_id, confirmed_only=confirmed_only))


def opponent_has_protection_from_everything(
    state: dict[str, Any],
    *,
    confirmed_only: bool = False,
) -> bool:
    """Whether the opposing seat currently has protection from everything."""
    return player_has_protection_from_everything(state, _opponent_seat(state), confirmed_only=confirmed_only)


def player_protected_from_source(
    state: dict[str, Any],
    seat_id: int | None,
    source: dict[str, Any] | None = None,
    *,
    confirmed_only: bool = False,
) -> bool:
    """Whether ``seat_id`` has protection from ``source`` (currently: protection from everything)."""
    del source
    return player_has_protection_from_everything(state, seat_id, confirmed_only=confirmed_only)
