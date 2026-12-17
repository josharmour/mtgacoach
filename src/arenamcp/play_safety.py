"""Shared preflight checks for plays, independent of planner transport."""

import logging
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from arenamcp.combat_keywords import has_combat_keyword, is_creature_now
from arenamcp.mana import has_autotap_solution, mana_cost_to_cmc
from arenamcp.rules_engine import RulesEngine, _normalize_mana_symbols

logger = logging.getLogger(__name__)


def find_source(state: dict, metadata: dict, name: str = "") -> dict:
    instance_id = metadata.get("instanceId")
    for zone in ("hand", "battlefield", "command", "graveyard", "exile", "stack"):
        for card in state.get(zone, []) or []:
            if instance_id:
                if card.get("instance_id") == instance_id:
                    return card
            elif name and str(card.get("name", "")).casefold() == name.casefold():
                return card
    return {}


def _local_seat(state: dict) -> int | None:
    seat = state.get("local_seat_id")
    if seat is not None and not isinstance(seat, bool) and seat != "":
        return seat
    return next(
        (player.get("seat_id") for player in state.get("players", []) if player.get("is_local")), None
    )


def aura_waits_for_creature(state: dict, card: dict) -> bool:
    """Hold a beneficial creature Aura while our first creature is still a spell."""
    from arenamcp.target_effects import (
        creature_aura_scope,
        enchant_effect_text,
        resolves_to_creature,
        target_effect_is_harmful,
    )

    local = _local_seat(state)
    if local is None or "battlefield" not in state:
        return False
    scope = creature_aura_scope(card)
    if scope not in ("either", "self"):
        return False
    oracle = str(card.get("oracle_text") or "")
    if (
        scope == "either"
        and target_effect_is_harmful(enchant_effect_text("Enchant creature", oracle)) is not False
    ):
        return False

    # Unknown controllers may be ours: do not infer the lack of a target.
    if any(
        is_creature_now(obj) and obj.get("controller_seat_id") in (None, local)
        for obj in state.get("battlefield") or []
    ):
        return False
    stack = state.get("stack") or []
    return (
        bool(stack)
        and all(obj.get("controller_seat_id") == local for obj in stack)
        and any(resolves_to_creature(obj) for obj in stack)
    )


def _norm_plan_text(text: str) -> str:
    """Casefold and collapse punctuation/whitespace for GamePlan text matching."""
    cleaned = str(text or "").casefold().replace("’", "'").replace("'", "")
    return re.sub(r"[^a-z0-9]+", " ", cleaned).strip()


def _plan_name_candidates(card_name: str) -> tuple[tuple[str, bool], ...]:
    """Pairs of ``(normalized_name, is_single_word_split_face)`` for full and ``//`` faces."""
    raw = str(card_name or "").strip()
    if not raw:
        return ()
    seen: dict[str, bool] = {}
    full = _norm_plan_text(raw)
    if full:
        seen[full] = False
    if "//" in raw:
        for face in raw.split("//"):
            norm_face = _norm_plan_text(face)
            if norm_face and norm_face not in seen:
                seen[norm_face] = len(norm_face.split()) == 1
    return tuple(seen.items())


def _name_match_keys(card_name: str) -> set[str]:
    """Full normalized name plus any split/MDFC ``//`` faces."""
    return {name for name, _single in _plan_name_candidates(card_name)}


def _strip_cast_entry_note(entry: str) -> str:
    """Strip trailing parenthetical notes and ``landcycle `` prefix from a planned cast."""
    cleaned = re.sub(r"\s*\([^()]*\)\s*$", "", str(entry or "").strip())
    if cleaned.lower().startswith("landcycle "):
        cleaned = cleaned[len("landcycle ") :].strip()
    return _norm_plan_text(cleaned)


_CLAUSE_HOLD_VERB_RE = re.compile(
    r"^(?:keep|hold|holding|save|saving|keeping|reserve|reserving|leave|leaving)\b"
)
_EXPLICIT_SPLIT_HOLD_RE = re.compile(
    r"\b(?:hold|holding|save|saving|keep|keeping|reserve|reserving)\s+"
    r"(?:up\s+)?(?:the\s+|our\s+|(?:[0-9]*[wubrgc]+\s+|mana\s+)(?:up\s+)?(?:for|to\s+(?:cast|play))\s+)?__card__\b"
)
_EXCLUDED_CARD_CONTEXT_RE = re.compile(
    r"\b(?:instead of|rather than|not|without|except|after|before|unless|"
    r"to protect|protect|protecting|defend|defending|against|onto|targeting|target)\s+"
    r"(?:the\s+|our\s+|your\s+|their\s+)?__card__\b"
    r"|\bfor\s+(?:their|opposing|opponent|opponents)\s+(?:attacking\s+|blocking\s+)?__card__\b"
)
_CAST_PREFIX_RE = re.compile(r"\b(?:cast|casting|play|playing|resolve|resolving)\b")
_AFFIRMATIVE_HOLD_TO_CAST_RE = re.compile(
    r"\b(?:hold|holding|save|saving|keep|keeping|wait|waiting|reserve|reserving)\b.*\bto\s+(?:cast|play)\b"
)


def card_held_by_plan(card_name: str, hold_text: str, *, planned_casts: Iterable[str] = ()) -> bool:
    """Whether a GamePlan ``hold:`` line reserves ``card_name`` rather than casting it now."""
    candidates = _plan_name_candidates(card_name)
    if not candidates or not str(hold_text or "").strip():
        return False
    card_keys = {name for name, _ in candidates}
    for entry in planned_casts or ():
        raw_entry = str(entry or "").strip()
        if not raw_entry or "✓" in raw_entry or "⏳" in raw_entry:
            continue
        cleaned_entry = re.sub(r"\s*\([^()]*\)\s*$", "", raw_entry)
        if cleaned_entry.lower().startswith("landcycle "):
            cleaned_entry = cleaned_entry[len("landcycle ") :].strip()
        if _name_match_keys(cleaned_entry) & card_keys:
            return False
    clauses = [c for c in re.split(r"[;\n]+|(?:\.\s+)", str(hold_text)) if c.strip()]
    held_match = False
    for clause in clauses:
        norm_clause = _norm_plan_text(clause)
        if not norm_clause:
            continue
        clause_starts_hold = bool(_CLAUSE_HOLD_VERB_RE.match(norm_clause))
        for cand, is_single_split_face in candidates:
            if not re.search(rf"\b{re.escape(cand)}\b", norm_clause):
                continue
            cand_pat = r"\b" + r"[, ]+".join(re.escape(part) for part in cand.split()) + r"\b"
            paren_target = re.search(
                rf"\([^)]*\b(?:for|to protect|against|targeting)\b[^)]*{cand_pat}[^)]*\)",
                clause.casefold().replace("’", "'").replace("'", ""),
            )
            stripped_parens = re.sub(
                r"\([^)]*\)",
                " ",
                clause.casefold().replace("’", "'").replace("'", ""),
            )
            outside_parens = (
                stripped_parens if paren_target else clause.casefold().replace("’", "'").replace("'", "")
            )
            if not re.search(cand_pat, _norm_plan_text(outside_parens)):
                continue
            # Keep commas outside card names so "Hold Jace, the Mind Sculptor, don't hold Opt"
            # splits cleanly across comma-separated directives.
            comma_clause = re.sub(r"[^a-z0-9,]+", " ", outside_parens)
            marked_clause = re.sub(cand_pat, " __card__ ", comma_clause)
            for sub in marked_clause.split(","):
                if "__card__" not in sub:
                    continue
                norm_sub = re.sub(r"\s+", " ", sub).strip()
                if re.search(r"\b(?:dont|do not|never|stop)\s+hold(?:ing)?\b", norm_sub):
                    return False
                if re.search(r"\bcast\s+(?:the\s+)?__card__\s+now\b", norm_sub):
                    return False
                if _EXCLUDED_CARD_CONTEXT_RE.search(norm_sub):
                    continue
                before_card = norm_sub.split("__card__", 1)[0].strip()
                if _CAST_PREFIX_RE.search(before_card) and not _AFFIRMATIVE_HOLD_TO_CAST_RE.search(
                    before_card
                ):
                    continue
                if is_single_split_face and not (
                    norm_clause == "__card__"
                    or (clause_starts_hold and norm_sub == "__card__")
                    or _EXPLICIT_SPLIT_HOLD_RE.search(norm_sub)
                ):
                    continue
                held_match = True
    return held_match


def _extract_plan_step_details(
    plan_step: dict | None,
    plan_text: str,
    state: dict,
    *,
    step_source_active: bool = False,
) -> tuple[str, list[str]]:
    """Return ``(hold_text, raw_casts)`` from ``plan_step`` or the current-turn ``THIS TURN`` line."""
    if isinstance(plan_step, dict):
        hold = str(plan_step.get("hold") or "").strip()
        raw_casts = plan_step.get("cast") or []
        if isinstance(raw_casts, str):
            casts = [
                part.strip() for part in re.split(r"\s*\+\s*|\s*;\s*|\s+and\s+", raw_casts) if part.strip()
            ]
        else:
            casts = [str(part).strip() for part in raw_casts if str(part).strip()]
        if hold or casts or "hold" in plan_step:
            return hold, casts

    if step_source_active and plan_step is None:
        return "", []

    text = str(plan_text or "")
    if not text:
        return "", []
    turn_num = (state.get("turn") or {}).get("turn_number")
    body = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("THIS TURN"):
            colon = stripped.find("):")
            if colon >= 0:
                header = stripped[:colon]
                turn_match = re.search(r"\bT(\d+)\b", header)
                if (
                    turn_match is not None
                    and isinstance(turn_num, int)
                    and not isinstance(turn_num, bool)
                    and int(turn_match.group(1)) != turn_num
                ):
                    continue
                body = stripped[colon + 2 :].strip()
                break
    if not body and turn_num is not None:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("Turn plan:"):
                prefix = f"T{turn_num}:"
                for seg in stripped[len("Turn plan:") :].split("|"):
                    seg_s = seg.strip()
                    if seg_s.startswith(prefix):
                        body = seg_s[len(prefix) :].strip()
                        break
                break
    if not body:
        return "", []
    body = re.sub(r"\s*\[game plan[^\]]*\]\s*$", "", body).strip()
    hold_match = re.search(r"(?:^|;\s*)hold:\s*(.+)$", body, re.IGNORECASE)
    hold = hold_match.group(1).strip() if hold_match else ""
    cast_match = re.search(r"(?:^|;\s*)cast\s+(.+?)(?=;\s*(?:attack|hold):|$)", body, re.IGNORECASE)
    casts = [c.strip() for c in cast_match.group(1).split(" + ") if c.strip()] if cast_match else []
    return hold, casts


def _consume_name_keys(pool: list[set[str]], target_keys: set[str]) -> bool:
    for idx, keys in enumerate(pool):
        if keys & target_keys:
            pool.pop(idx)
            return True
    return False


def _uncast_planned_casts(raw_casts: list[str], state: dict, local: Any) -> list[str]:
    """Filter out planned casts already resolved this turn or currently on our stack."""
    if not raw_casts:
        return []
    turn_info = state.get("turn") or {}
    try:
        turn_num = int(turn_info.get("turn_number"))
    except (TypeError, ValueError):
        turn_num = -1
    entered_pool: list[set[str]] = []
    for card in state.get("battlefield") or []:
        if (
            not isinstance(card, dict)
            or (card.get("controller_seat_id") or card.get("owner_seat_id")) != local
        ):
            continue
        try:
            etb_turn = int(card.get("turn_entered_battlefield"))
        except (TypeError, ValueError):
            etb_turn = -2
        if turn_num >= 0 and etb_turn == turn_num:
            keys = _name_match_keys(str(card.get("name") or ""))
            if keys:
                entered_pool.append(keys)
    stack_pool: list[set[str]] = []
    for item in state.get("stack") or []:
        if (
            not isinstance(item, dict)
            or (item.get("controller_seat_id") or item.get("owner_seat_id")) != local
            or str(item.get("object_kind") or "").upper() == "ABILITY"
            or item.get("countered")
        ):
            continue
        keys = _name_match_keys(str(item.get("name") or ""))
        if keys:
            stack_pool.append(keys)
    uncast: list[str] = []
    for entry in raw_casts:
        text = str(entry or "").strip()
        if not text or "✓" in text or "⏳" in text:
            continue
        cleaned = re.sub(r"\s*\([^()]*\)\s*$", "", text)
        if cleaned.lower().startswith("landcycle "):
            cleaned = cleaned[len("landcycle ") :].strip()
        entry_keys = _name_match_keys(cleaned)
        if entry_keys and _consume_name_keys(entered_pool, entry_keys):
            continue
        if entry_keys and _consume_name_keys(stack_pool, entry_keys):
            continue
        uncast.append(text)
    return uncast


_STACK_INTERACTION_RE = re.compile(
    r"\b(?:counter target|copy target|choose new targets"
    r"|target(?: [^.\n]*){0,4}\bspells?\b"
    r"|exile (?:all|each) (?:other )?spells?\b"
    r"|return target(?: [^.\n]*){0,4}\bspells?\b)",
    re.IGNORECASE,
)
_OWN_STACK_SYNC_ACTIVATION_RE = re.compile(
    r"\b(?:becomes? (?:a|an) [^.\n]*\bcreature\b"
    r"|create\b[^.\n]*\btokens?\b"
    r"|crew\b|saddle\b"
    r"|untap\b|hexproof\b|indestructible\b|protection\b"
    r"|phase[sd]? out\b|shroud\b|regenerate\b)",
    re.IGNORECASE,
)


def _interacts_with_stack_spell(card: dict, effect_text: str = "") -> bool:
    """Whether a spell or activation intentionally targets/alters spells on the stack."""
    raw = effect_text or str(card.get("oracle_text") or "")
    cleaned = re.sub(r"<[^>]*>", "", raw)
    return bool(_STACK_INTERACTION_RE.search(cleaned))


def _offered_ability_from_option(card: dict, option: Any) -> tuple[str, str]:
    meta = getattr(option, "meta", None) or {}
    label = str(getattr(option, "label", "") or "")
    selected = re.search(r"\[([^\[\]]+)\]$", label)
    ability_text = str(meta.get("ability_text") or (selected[1] if selected else "")).strip()
    if not ability_text and ":" in label:
        paren = re.search(r"\(([^()]+\{[^()]+\}[^()]*:[^()]+)\)\s*$", label)
        if paren:
            ability_text = paren[1].strip()
    return _offered_ability(card, {**meta, "ability_text": ability_text})


def _activation_spends_mana(cost: str) -> bool:
    """True when an activation cost requires spending at least one non-zero mana or {X}."""
    norm = _normalize_mana_symbols(re.sub(r"<[^>]*>", "", str(cost or ""))).strip()
    if not norm:
        return False
    if "{x}" in norm.lower():
        return True
    return mana_cost_to_cmc(norm) > 0


def own_stack_reserved_option(
    option: Any,
    card: dict,
    state: dict,
    *,
    plan_step: dict | None = None,
    plan_text: str = "",
    step_source_active: bool = False,
) -> str:
    """Return a non-empty hold reason when ``option`` should wait for our own stack to resolve."""
    from arenamcp.burn_timing import damage_only, face_damage, instant_speed, their_life
    from arenamcp.decision_memory import _TURN_STEPS, turn_window
    from arenamcp.target_effects import (
        creature_aura_scope,
        enchant_effect_text,
        target_effect_is_harmful,
    )

    if not isinstance(state, dict) or not isinstance(card, dict):
        return ""
    meta = getattr(option, "meta", None) or {}
    action_type = meta.get("actionType")
    if (
        action_type not in ("ActionType_Cast", "ActionType_Activate")
        or getattr(option, "payable", None) is False
    ):
        return ""
    local = _local_seat(state)
    stack = state.get("stack") or []
    if local is None or not stack:
        return ""
    if any(
        not isinstance(obj, dict) or (obj.get("controller_seat_id") or obj.get("owner_seat_id")) != local
        for obj in stack
    ):
        return ""
    if any(
        isinstance(c, dict) and (c.get("is_attacking") or c.get("is_blocking"))
        for c in state.get("battlefield") or []
    ):
        return ""
    turn = state.get("turn") or {}
    phase = str(turn.get("phase") or "").lower()
    step = str(turn.get("step") or "").lower()
    window = turn_window(state)
    own_resolving_spell = any(str(obj.get("object_kind") or "").upper() != "ABILITY" for obj in stack)
    in_empty_begin_combat = window == _TURN_STEPS.index("begincombat") and own_resolving_spell
    if not in_empty_begin_combat and (
        "combat" in phase
        or ("main" not in phase and any(tok in step for tok in ("combat", "attack", "block", "damage")))
    ):
        return ""

    card_name = str(card.get("name") or "").strip()
    if action_type == "ActionType_Cast":
        hold_text, raw_casts = _extract_plan_step_details(
            plan_step, plan_text, state, step_source_active=step_source_active
        )
        if card_name and hold_text:
            uncast = _uncast_planned_casts(raw_casts, state, local)
            if card_held_by_plan(card_name, hold_text, planned_casts=uncast):
                return f"held by game plan ({card_name})"

    if not own_resolving_spell:
        return ""
    in_own_stack_window = "main" in phase or in_empty_begin_combat or "end" in phase or "end" in step
    if not in_own_stack_window:
        return ""

    if action_type == "ActionType_Cast":
        if _interacts_with_stack_spell(card):
            return ""
        if turn.get("active_player") == local and ("main" in phase or in_empty_begin_combat):
            scope = creature_aura_scope(card)
            oracle = str(card.get("oracle_text") or "")
            if scope == "self" or (
                scope == "either"
                and target_effect_is_harmful(enchant_effect_text("Enchant creature", oracle)) is False
            ):
                return "waiting for our spell on stack to resolve before casting beneficial Aura"
        if instant_speed(card) and damage_only(card, state):
            life = their_life(state)
            if life is not None and face_damage(card) >= life:
                return ""
            return "waiting for our spell on stack to resolve before casting damage-only instant"
        return ""

    cost, effect = _offered_ability_from_option(card, option)
    if not cost or not effect:
        return ""
    clean_effect = re.sub(r"<[^>]*>", "", effect)
    if re.search(r"^\s*add\b", clean_effect, re.IGNORECASE):
        return ""
    if _interacts_with_stack_spell(card, clean_effect):
        return ""
    if _OWN_STACK_SYNC_ACTIVATION_RE.search(clean_effect):
        return ""
    if _activation_spends_mana(cost):
        return "waiting for our spell on stack to resolve before spending mana on side activation"
    return ""


def _tutor_requirement(card: dict) -> re.Match | None:
    return re.search(
        r"search your library for (?:a |an )?(?:(green|white|blue|black|red) )?"
        r"creature card with (?:mana value|converted mana cost) x( or less)?\b",
        str(card.get("oracle_text") or "").lower(),
    )


def tutor_has_target(state: dict, card: dict, value: int) -> bool | None:
    """Whether a known remaining creature satisfies this simple X-tutor clause."""
    requirement = _tutor_requirement(card)
    if requirement is None or not state.get("deck_cards"):
        return None
    remaining = Counter(state["deck_cards"])
    local_seat = _local_seat(state)
    for zone in ("hand", "battlefield", "graveyard", "exile", "stack", "command"):
        for visible in state.get(zone, []) or []:
            if visible.get("owner_seat_id") == local_seat and visible.get("object_kind") != "ABILITY":
                remaining[visible.get("grp_id")] -= 1
    unknown = False
    try:
        from arenamcp.card_db import get_card_database

        database = get_card_database()
        for grp_id, count in remaining.items():
            if count <= 0:
                continue
            info = database.get_card_by_arena_id(grp_id)
            if info is None or not info.type_line:
                unknown = True
                continue
            if "creature" not in info.type_line.lower():
                continue
            color = requirement.group(1)
            if (
                color
                and {"white": "W", "blue": "U", "black": "B", "red": "R", "green": "G"}[color]
                not in info.colors
            ):
                continue
            if (info.cmc <= value) if requirement.group(2) else (info.cmc == value):
                return True
    except Exception as exc:
        logger.debug("Cannot establish X-tutor targets: %s", exc)
        return None
    return None if unknown else False


def _effective_cost(card: dict, metadata: dict) -> str:
    from arenamcp.offered_casts import offered_cost

    free = offered_cost(metadata, card)
    if free is not None:
        return free
    raw_cost = metadata.get("manaCost")
    if not isinstance(raw_cost, list) or not raw_cost:
        return _normalize_mana_symbols(str(card.get("mana_cost") or ""))
    symbols = {"white": "W", "blue": "U", "black": "B", "red": "R", "green": "G", "colorless": "C", "x": "X"}
    cost = ""
    for part in raw_cost:
        colors = re.findall(r"[A-Za-z]+", str(part.get("color", "")).replace("ManaColor_", ""))
        count = int(part.get("count") or 0)
        if len(colors) != 1:
            return ""
        color = colors[0].lower()
        if color in ("generic", "any"):
            cost += f"{{{count}}}"
        elif color in symbols:
            cost += f"{{{symbols[color]}}}" * count
        else:
            return ""
    return cost


def useful_tutor_x(state: dict, card: dict, value: int) -> bool:
    """Keep useful zero-X plays without treating an unverified empty tutor as useful."""
    if _tutor_requirement(card) is None:
        return True
    target = tutor_has_target(state, card, value)
    return target is not False and (value > 0 or target is True)


def pending_x_source(state: dict) -> dict:
    from arenamcp.coaching_hooks import live_request_info

    context = state.get("decision_context") or {}
    live_req = live_request_info(state)
    payload = live_req.get("request_payload") or context.get("raw") or {}
    requests = payload.get("castingTimeOptionReq") or []
    if not isinstance(requests, list):
        requests = [requests]
    for request in [payload, *requests]:
        if not isinstance(request, dict):
            continue
        numeric = request.get("numericInputReq") or request
        if not any(
            str(kind or "").endswith("ChooseX")
            for kind in (
                request.get("castingTimeOptionType"),
                numeric.get("numericInputType"),
                live_req.get("numeric_input_type"),
            )
        ):
            continue
        source_id = request.get("affectedId") or numeric.get("sourceId") or context.get("source_id")
        return find_source(state, {"instanceId": source_id})
    return {}


# 2026-10-12 23:13:57 (recorded game): turn 2 with one Forest, Arena offered
# "Cast Goldvein Hydra [OK]" ({X}{G}: payable at X=0 only), the model chose X=1 ("~2
# mana available"), PayCosts had no autotap solution and was cancelled, and the
# cast / X=1 / cancel loop ran until the turn ended. At X=0 the 0/0 just dies.
#
# Our mana count is one per untapped source, so it is exact only without these:
# variable/complex multi-mana sources (Rofellos, Notary Hobbits, Kami of
# Whispered Hopes), extra-mana auras (Utopia Sprawl) and cost reducers (Emerald
# Medallion). With any of them the X cap is unknown and the choice stays open.
# Unconditional tap abilities with explicit fixed symbols are counted below.
_INEXACT_MANA = re.compile(
    r"\badd (?:\{[^}]+\}){2,}"
    r"|\badd (?:two|three|four|five|six|seven|eight|nine|ten|x\b|that much|an amount|mana equal)"
    r"|\badd [^.]*\bfor each\b"
    r"|\badditional\b[^.]*\bmana\b"
    r"|\bcosts? (?:\{[^}]+\}|x|\d+|one|two|three) less\b"
    r"|\btwice\b|\bthree times\b"
    r"|\{[0-9]+\},\s*\{t\}:\s*add\b"
)
_ENTERS_WITH_X = re.compile(r"\benters (?:the battlefield )?with x\b[^.]*\+1/\+1 counters?")
_ACTIVATE_ONLY_MANA_LINE = re.compile(
    r"\{t\}[^:\n]*:\s*add\b[^\n]*\bspend (?:this|that) mana only to activate abilities\b[^\n]*",
    re.IGNORECASE,
)


def _strip_activate_only_mana_lines(text: str) -> str:
    """Drop tap-for-mana lines usable only for activated abilities (not spell casting)."""
    kept = []
    for line in str(text or "").splitlines():
        low = line.lower()
        if _ACTIVATE_ONLY_MANA_LINE.search(low) and not re.search(r"\bcast\b", low):
            continue
        kept.append(line)
    return "\n".join(kept)


def _enrich_card_for_facts(card: dict, state: dict | None = None) -> dict[str, Any] | None:
    """Fill missing printed fields from ``deck_catalog`` without mutating ``card``."""
    if not isinstance(card, dict) or not card.get("name"):
        return None
    if (
        card.get("mana_cost") is not None
        and card.get("type_line") is not None
        and card.get("oracle_text") is not None
    ):
        return card
    catalog = (state or {}).get("deck_catalog")
    gid = card.get("grp_id")
    cat = catalog.get(gid) if isinstance(catalog, dict) and type(gid) is int else None
    if not isinstance(cat, dict):
        return card
    merged = dict(card)
    for key in (
        "mana_cost",
        "type_line",
        "oracle_text",
        "single_face_source",
        "layout",
        "card_faces",
        "related_faces",
        "linked_face_ids",
    ):
        if merged.get(key) is None and cat.get(key) is not None:
            merged[key] = cat[key]
    return merged


def _lookup_facts_memory(cards: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    from arenamcp.card_facts import client

    try:
        return client.facts_for(cards, memory_only=True)
    except TypeError:
        return client.facts_for(cards)


def _record_for(card: Any, state: dict | None = None):
    """Return an authenticated ``CardFacts`` record from memory when complete, else ``None``."""
    from arenamcp.card_facts.prompt_render import (
        _unknown,
        candidate_fact_hashes,
        normalized_scryfall_card,
    )
    from arenamcp.card_facts.schema import card_facts_from_dict

    enriched = _enrich_card_for_facts(card, state)
    if not isinstance(enriched, dict):
        return None
    if any(not isinstance(enriched.get(k), str) for k in ("name", "mana_cost", "type_line", "oracle_text")):
        return None
    hashes = candidate_fact_hashes(enriched)
    if not hashes:
        return None
    norm = normalized_scryfall_card(enriched)
    query_cards = [enriched, norm] if norm is not None else [enriched]
    try:
        results = _lookup_facts_memory(query_cards)
    except Exception:
        return None
    if not isinstance(results, dict):
        return None
    raw = next((results[h] for h in hashes if h in results), None)
    if not isinstance(raw, dict):
        return None
    try:
        record = card_facts_from_dict(raw)
    except Exception:
        return None
    if record.rules_hash not in hashes:
        return None
    if not isinstance(record.name, str) or record.name.casefold() != enriched["name"].casefold():
        return None
    if record.confidence not in ("", "high") or _unknown(record) or record.notes:
        return None
    return record


def _record_has_unknown_effect(record: Any) -> bool:
    return any(getattr(e.effect, "effect_type", "") in ("", "Unknown") for e in record.effects)


def record_for_card(card: Any, state: dict | None = None):
    """Public record-first ``CardFacts`` lookup for callers outside ``play_safety``."""
    return _record_for(card, state)


def record_is_complete(record: Any) -> bool:
    """True when ``record`` is an authenticated ``CardFacts`` record with no ``UnknownEffect``."""
    return record is not None and not _record_has_unknown_effect(record)


def _plain_text(card: dict) -> str:
    return re.sub(r"<[^>]*>", "", _normalize_mana_symbols(str(card.get("oracle_text") or ""))).lower()


def _add_mana_count(raw_mana: Any, amount: Any = 1) -> int | None:
    """Count mana units produced by one ``AddMana`` or ``ManaProduced`` entry, or ``None`` if variable."""
    raw = str(raw_mana or "").strip().upper()
    if not raw:
        return None
    parts = [p.strip() for p in re.split(r"\s+OR\s+", raw) if p.strip()]
    if len(parts) > 1:
        counts = [_add_mana_count(part, 1) for part in parts]
        if any(c is None for c in counts) or len(set(counts)) != 1:
            return None
        each = counts[0]
        if each == 1 and type(amount) is int and amount >= 1:
            return amount
        return each if amount in (None, 1) else None
    if raw in ("{ANY}", "ANY COLOR", "ANY", "ONE MANA OF ANY COLOR"):
        return amount if (type(amount) is int and amount >= 1) else None
    pips = re.findall(r"\{([WUBRGC])\}", raw)
    if pips and "".join(f"{{{p}}}" for p in pips) == raw:
        if len(pips) == 1 and type(amount) is int and amount >= 1:
            return amount
        if len(pips) >= 2 and amount in (None, 1, len(pips)):
            return len(pips)
    return None


def _mana_delta_from_record(card: dict, state: dict, record: Any) -> int | None:
    """Extra/filter mana delta from verified ``CardFacts``, or ``None`` if non-trivial/unexact."""
    from arenamcp.ability_synthesizer import AddMana

    turn_num = (state.get("turn") or {}).get("turn_number")
    has_haste = any(str(k).lower() == "haste" for k in record.body.keywords) or has_combat_keyword(
        card, "haste"
    )
    sick = (
        "creature" in str(card.get("type_line") or "").lower()
        and bool(card.get("summoning_sickness") or card.get("turn_entered_battlefield") == turn_num)
        and not has_haste
    )
    add_effs = [e for e in record.effects if isinstance(e.effect, AddMana)]
    act_adds = [
        e for e in add_effs if str(e.trigger or "").strip().casefold() in ("", "activate", "activated")
    ]
    non_act_adds = [e for e in add_effs if e not in act_adds]
    if any(
        "tap" in str(e.trigger or "").lower() or "additional" in str(e.effect.mana or "").lower()
        for e in non_act_adds
    ):
        return None
    act_modes = [m for m in record.modes if str(m.name or "").strip().casefold() == "activate"]
    if not act_adds:
        if not record.mana and not non_act_adds:
            return 0
        if non_act_adds and not record.mana and not any(m.cost.tap for m in act_modes):
            return 0
        mana_amounts = [_add_mana_count(mp.mana) for mp in record.mana]
        if (
            record.mana
            and all(a == 1 for a in mana_amounts)
            and any(m.cost.tap is True and not m.cost.mana and m.cost.sacrifice is None for m in act_modes)
            and all(not mp.condition for mp in record.mana)
        ):
            return 0
        return None

    # A tapped or summoning-sick permanent with tap-only activated abilities cannot add mana now.
    if (card.get("is_tapped") or sick) and act_modes and all(m.cost.tap is True for m in act_modes):
        return 0

    eff_amounts = [_add_mana_count(e.effect.mana, e.effect.amount) for e in act_adds]
    mana_amounts = [_add_mana_count(mp.mana) for mp in record.mana]
    if any(a is None for a in eff_amounts) or any(a is None for a in mana_amounts):
        return None

    free_tap = [
        m
        for m in act_modes
        if m.cost.tap is True
        and not m.cost.mana
        and m.cost.sacrifice is None
        and not m.cost.life
        and not m.cost.discard
        and not m.cost.exile_from_graveyard
    ]
    if all(a == 1 for a in eff_amounts) and all(a == 1 for a in mana_amounts):
        if (
            len(act_modes) == 1
            and act_modes[0].cost.tap is True
            and act_modes[0].cost.sacrifice is None
            and not act_modes[0].cost.life
            and not act_modes[0].cost.discard
            and not act_modes[0].cost.exile_from_graveyard
            and act_modes[0].cost.mana
            and mana_cost_to_cmc(_normalize_mana_symbols(act_modes[0].cost.mana)) >= 1
        ):
            return -1
        if free_tap and any(
            not e.conditions or "color identity" in " ".join(str(c) for c in e.conditions).lower()
            for e in act_adds
        ):
            return 0
        return None

    if len(set(eff_amounts)) == 1 and len(act_modes) == 1 and len(free_tap) == 1:
        produced = eff_amounts[0]
        if (
            produced >= 2
            and all(a == produced for a in mana_amounts)
            and all(not e.conditions for e in act_adds)
        ):
            allowed_cond = {"", "{T}", str(free_tap[0].cost_text or "").strip().upper()}
            if all(str(mp.condition or "").strip().upper() in allowed_cond for mp in record.mana):
                return produced - 1
    return None


def exact_mana_total(state: dict) -> int | None:
    """Mana we can make right now, or None when one-per-untapped-source is not exact."""
    local = _local_seat(state)
    if local is None:
        return None
    fixed_extra = 0
    for card in state.get("battlefield") or []:
        if (card.get("controller_seat_id") or card.get("owner_seat_id")) != local:
            continue
        rec = _record_for(card, state)
        if rec is not None and not _record_has_unknown_effect(rec):
            delta = _mana_delta_from_record(card, state, rec)
            if delta is None:
                plain = _plain_text(card)
                stripped = _strip_activate_only_mana_lines(plain)
                if (
                    stripped != plain
                    and not _INEXACT_MANA.search(stripped)
                    and not re.search(r"costs? .*less|additional|twice|three times", stripped)
                    and RulesEngine._mana_restriction(
                        _normalize_mana_symbols(str(card.get("oracle_text") or ""))
                    )
                    == "only"
                ):
                    delta = 0
                else:
                    return None
            fixed_extra += delta
            continue
        text = _strip_activate_only_mana_lines(_plain_text(card))
        # A Channel ability's self-discount does not reduce the cost of a
        # spell being cast. In particular, battlefield Boseiju must not make
        # an otherwise exact X budget unknown because its discard ability
        # costs less. Keep other sentences (including global reducers).
        if re.search(r"\bchannel\s*[—–-]", text):
            text = re.sub(r"\bthis ability costs?[^.]*\bless\b[^.]*\.", "", text)
        if not _INEXACT_MANA.search(text):
            continue
        # A tapped producer or a sick mana creature cannot enlarge this turn's
        # budget. Static reducers/multipliers remain relevant even when tapped.
        static = re.search(r"costs? .*less|additional|twice|three times", text)
        if "{t}" in text and not static:
            sick = (
                "creature" in str(card.get("type_line") or "").lower()
                and (
                    card.get("summoning_sickness")
                    or card.get("turn_entered_battlefield") == (state.get("turn") or {}).get("turn_number")
                )
                and not has_combat_keyword(card, "haste")
            )
            if card.get("is_tapped") or sick:
                continue
        # A single tap ability with output tied to a visible subtype count
        # is exact when every controlled object's current type is known.
        # Other variable/conditional or multiple mana abilities stay unknown.
        counted = re.search(
            r"(?:^|\n)\{t\}: add \{([wubrgc])\} for each ([a-z]+) you control\.(?:$|\n)", text
        )
        if counted and len(re.findall(r"\badd\b", text)) == 1:
            subtype = counted[2]
            controlled = [
                obj
                for obj in state.get("battlefield") or []
                if (obj.get("controller_seat_id") or obj.get("owner_seat_id")) == local
            ]
            if any(not obj.get("type_line") for obj in controlled):
                return None
            count = sum(
                bool(re.search(rf"\b{re.escape(subtype)}\b", str(obj["type_line"]).lower()))
                for obj in controlled
            )
            # Changeling / type-changing effects need richer subtype evidence
            # than this narrow counter; do not silently undercount them.
            if any(
                "creature" in str(obj["type_line"]).lower()
                and ("changeling" in _plain_text(obj) or "all creature types" in _plain_text(obj))
                for obj in controlled
            ):
                return None
            fixed_extra += count - 1
            continue
        if "enchanted" in text and "tapped for mana" in text:
            attached = find_source(state, {"instanceId": card.get("attached_to_id")})
            if attached.get("is_tapped"):
                continue
        return None
    return int(RulesEngine._get_mana_pool(state, local).get("total") or 0) + fixed_extra


def affordable_x(state: dict, card: dict) -> int | None:
    """The largest X our mana pays for ``card``, or None (no X, split cost, or mana not exactly known)."""
    cost = str(card.get("mana_cost") or "")
    if "//" in cost:
        return None
    x_count = cost.upper().count("{X}")
    if not x_count:
        return None
    total = exact_mana_total(state)
    if total is None:
        return None
    return max(0, (total - RulesEngine._parse_cmc(cost)) // x_count)


def _creature_has_haste(card: dict) -> bool:
    """Whether ``card`` currently has haste (printed, keyword list, or granted)."""
    return has_combat_keyword(card, "haste") or any(
        "haste" in str(grant).lower() for grant in (card.get("granted_abilities") or ())
    )


_EXTERNAL_TAP_GRANT_RE = re.compile(
    r"(?:creatures you control|each creature you control|(?:enchanted|equipped) creature)\s+"
    r"(?:have|has)\b[^.\n]*\{o?t\}",
    re.IGNORECASE,
)


def _haste_grant_has_value(state: dict) -> bool:
    """Whether granting haste until end of turn to creatures you control adds value now.

    Conservative: returns True (do not block) if the board is missing, local seat
    is unknown, or any summoning-sick untapped creature without haste has unreadable
    oracle text or could attack / activate a ``{T}`` ability this turn.
    """
    if "battlefield" not in state:
        return True
    local = _local_seat(state)
    if local is None:
        return True
    turn = state.get("turn") or {}
    turn_number = turn.get("turn_number")
    active = turn.get("active_player")
    phase = str(turn.get("phase") or "").removeprefix("Phase_")
    step = str(turn.get("step") or "").removeprefix("Step_")
    pre_combat_attack_window = active in (None, local) and (
        phase in ("", "Beginning", "Main1")
        or (
            phase == "Combat"
            and step not in ("DeclareBlock", "CombatDamage", "FirstStrikeDamage", "EndCombat")
        )
    )
    board = state.get("battlefield") or []
    board_grants_tap = False
    for perm in board:
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        pseat = perm.get("controller_seat_id")
        if pseat is None:
            pseat = perm.get("owner_seat_id")
        if pseat != local:
            continue
        raw_oracle = perm.get("oracle_text")
        if raw_oracle is None:
            board_grants_tap = True
            break
        if _EXTERNAL_TAP_GRANT_RE.search(_normalize_mana_symbols(str(raw_oracle))):
            board_grants_tap = True
            break

    for card in board:
        if not isinstance(card, dict) or card.get("is_phased_out"):
            continue
        seat = card.get("controller_seat_id")
        if seat is None:
            seat = card.get("owner_seat_id")
        if seat != local:
            continue
        if not is_creature_now(card) or _creature_has_haste(card) or card.get("is_tapped"):
            continue
        sick_flag = card.get("summoning_sickness")
        entered = card.get("turn_entered_battlefield")
        possibly_sick = (
            sick_flag is True
            or (turn_number is not None and entered == turn_number)
            or (sick_flag is None and (entered is None or turn_number is None))
        )
        if not possibly_sick:
            continue
        if card.get("oracle_text") is None:
            return True
        text = _plain_text(card)
        has_tap_ability = (
            board_grants_tap
            or "{t}" in text
            or any(
                "{t}" in str(grant).lower() or "{ot}" in str(grant).lower()
                for grant in (card.get("granted_abilities") or ())
            )
        )
        can_attack = (
            pre_combat_attack_window
            and not has_combat_keyword(card, "defender")
            and "can't attack" not in text
        )
        if can_attack or has_tap_ability:
            return True
    return False


_CAST_PAYOFF_KEYWORDS = frozenset({"prowess", "storm", "flurry", "magecraft", "opus", "increment", "cascade"})
_CAST_PAYOFF_KEYWORD_RE = re.compile(r"\b(?:prowess|storm|flurry|magecraft|opus|increment|cascade)\b")
_OWN_CAST_CLAUSE_RE = re.compile(r"\bwhen(?:ever)? (?:you|a player) casts? (?:or cop(?:y|ies) )?([^.,;\n]+)")


def _clean_oracle_for_x(text: str) -> str:
    cleaned = re.sub(r"<[^>]*>", "", _normalize_mana_symbols(text)).lower()
    while re.search(r"\([^()]*\)", cleaned):
        cleaned = re.sub(r"\([^()]*\)", "", cleaned)
    return cleaned


def _has_spell_cast_payoff(state: dict, card: dict) -> bool:
    """Whether casting ``card`` (even at X=0) triggers a visible spell-cast payoff."""
    card_text = _clean_oracle_for_x(str(card.get("oracle_text") or ""))
    if re.search(r"\bwhen(?:ever)? you cast\b|\b(?:storm|cascade|discover|rebound|paradigm)\b", card_text):
        return True
    types = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    is_instant = "instant" in types
    is_sorcery = "sorcery" in types
    local = _local_seat(state)
    if local is None or "battlefield" not in state:
        return True
    from arenamcp.cast_triggers import has_cast_trigger

    for perm in state.get("battlefield") or []:
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        seat = perm.get("controller_seat_id")
        if seat is None:
            seat = perm.get("owner_seat_id")
        if seat != local:
            continue
        if has_cast_trigger(perm):
            return True
        if any(str(kw).lower() in _CAST_PAYOFF_KEYWORDS for kw in (perm.get("keywords") or ())):
            return True
        raw_oracle = perm.get("oracle_text")
        if raw_oracle is None:
            return True
        ptext = _clean_oracle_for_x(str(raw_oracle))
        if _CAST_PAYOFF_KEYWORD_RE.search(ptext):
            return True
        for match in _OWN_CAST_CLAUSE_RE.finditer(ptext):
            clause = match.group(1)
            if re.search(r"\bcreature spell\b", clause) and "noncreature" not in clause:
                continue
            if re.search(r"\binstant spell\b", clause) and "sorcery" not in clause and not is_instant:
                continue
            if re.search(r"\bsorcery spell\b", clause) and "instant" not in clause and not is_sorcery:
                continue
            return True
    for gy in state.get("graveyard") or []:
        if not isinstance(gy, dict) or gy.get("owner_seat_id") != local:
            continue
        gtext = _clean_oracle_for_x(str(gy.get("oracle_text") or ""))
        if re.search(r"\bcast\b", gtext) and re.search(r"\bthis turn\b", gtext):
            return True
    return False


_X_ZERO_TOKEN_RE = re.compile(
    r"^create (?:twice )?x (?:[a-z0-9/+-]+\s+){0,6}(?:creature )?tokens?"
    r"(?:\s+(?:that are\s+)?tapped(?:\s+and\s+attacking)?)?$"
)
_X_ZERO_SIMPLE_SCALAR_RE = re.compile(
    r"^(?:you )?(?:gain (?:twice )?x life|draw (?:twice )?x cards?|scry x|surveil x|mill (?:twice )?x cards?)$"
)
_X_ZERO_DAMAGE_OR_LOSS_RE = re.compile(
    r"^(?:this spell|~|[a-z0-9', -]+) deals (?:twice )?x damage to each (?:opponent|player|creature(?: [^.;]*)?)$"
    r"|^each (?:opponent|player) loses (?:twice )?x life$"
)
_X_ZERO_BUFF_RE = re.compile(
    r"^(?:each creature|creatures) you control gets? \+x/\+(?:x|0) until end of turn$"
    r"|^put x \+1/\+1 counters? on (?:each )?creatures? you control$"
)
_X_THRESHOLD_RE = re.compile(r"^if x is ([1-9]\d*) or more\b")
_TEAM_HASTE_GRANT_RE = re.compile(
    r"^(?:each creature|(?:other )?creatures) you control gains? haste(?: until end of turn)?$"
)


def x_spell_worthless_at_zero(state: dict, card: dict) -> str:
    """Return a reason when a non-permanent X spell at X=0 produces zero value, else ''.

    Strict allowlist: abstains (returns '') on missing/unrecognized clauses,
    targeted spells, or any visible cast trigger / haste beneficiary.
    """
    if not isinstance(card, dict) or "{X}" not in str(card.get("mana_cost") or "").upper():
        return ""
    types = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    if not ("instant" in types or "sorcery" in types) or any(
        perm in types for perm in ("creature", "artifact", "enchantment", "planeswalker", "land", "battle")
    ):
        return ""
    cleaned = _clean_oracle_for_x(str(card.get("oracle_text") or ""))
    cleaned = re.sub(
        r'(?:\s+with)?\s*"[^"]*"',
        lambda m: "." if m.group(0).rstrip('"').endswith((".", "!", "?")) else "",
        cleaned,
    ).strip()
    if not cleaned or "target" in cleaned:
        return ""
    if _has_spell_cast_payoff(state, card):
        return ""
    sentences = [s.strip() for s in re.split(r"[.;\n]+", cleaned) if s.strip()]
    if not sentences:
        return ""
    has_zero_x_clause = False
    saw_redundant_haste = False
    for sentence in sentences:
        if (
            _X_ZERO_TOKEN_RE.match(sentence)
            or _X_ZERO_SIMPLE_SCALAR_RE.match(sentence)
            or _X_ZERO_DAMAGE_OR_LOSS_RE.match(sentence)
            or _X_ZERO_BUFF_RE.match(sentence)
            or _X_THRESHOLD_RE.match(sentence)
        ):
            has_zero_x_clause = True
        elif _TEAM_HASTE_GRANT_RE.match(sentence):
            if _haste_grant_has_value(state):
                return ""
            saw_redundant_haste = True
        else:
            return ""
    if not has_zero_x_clause:
        return ""
    name = card.get("name") or "this X spell"
    if saw_redundant_haste:
        return f"{name} at X=0 has no X effect and haste adds no value on the current board"
    return f"{name} at X=0 has no effect"


def x_body_dies_at(card: dict, value: int) -> bool:
    """A 0/0 creature that enters with X +1/+1 counters dies at X=0."""
    return (
        value == 0
        and "creature" in str(card.get("type_line") or "").lower()
        and str(card.get("toughness")) == "0"
        and bool(_ENTERS_WITH_X.search(_plain_text(card)))
    )


def x_spell_dead_at_affordable_x(state: dict, card: dict) -> str:
    """Withhold an X creature whose only affordable X leaves it a dying 0/0, or a worthless X=0 spell."""
    maximum = affordable_x(state, card)
    if maximum == 0:
        if x_body_dies_at(card, 0):
            return f"{card.get('name') or 'this X creature'} would enter as a 0/0 at the affordable X=0"
        return x_spell_worthless_at_zero(state, card)
    return ""


def x_choice_reason(state: dict, card: dict, value: int) -> str:
    """Why an X value for ``card`` cannot or should not be chosen ('' when it can)."""
    maximum = affordable_x(state, card)
    if maximum is not None and value > maximum:
        return f"X={value} is more than our mana pays for (largest affordable X is {maximum})"
    if x_body_dies_at(card, value):
        return f"{card.get('name') or 'the creature'} would enter as a 0/0 and die"
    if value == 0:
        if reason := x_spell_worthless_at_zero(state, card):
            return reason
    return ""


def numeric_option_source(state: dict, decision: Any) -> dict:
    """The X spell a casting-time numeric choice belongs to: its sourceId, the ChooseX request, or our X spell on the stack."""
    local = _local_seat(state)
    for option in decision.options:
        source_id = (option.meta or {}).get("sourceId")
        if (option.meta or {}).get("numericValue") is not None and source_id:
            card = find_source(state, {"instanceId": source_id})
            if card:
                return card
    card = pending_x_source(state)
    if card:
        return card
    return next(
        (
            card
            for card in state.get("stack") or []  # the topmost first (arenamcp.stack_order)
            if "{X}" in str(card.get("mana_cost") or "").upper()
            and (card.get("controller_seat_id") or card.get("owner_seat_id")) == local
        ),
        {},
    )


def _has_permanent_entry_payoff(card: dict, state: dict) -> bool:
    """Whether casting a noncreature artifact/enchantment triggers a visible payoff we control."""
    norm_state = _state_with_normalized_basic_lands(state)
    if _has_spell_cast_payoff(norm_state, card):
        return True
    local = _local_seat(norm_state)
    if local is None or "battlefield" not in norm_state:
        return True
    types = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    is_ench = "enchantment" in types
    is_art = "artifact" in types
    if not (is_ench or is_art):
        return False
    for perm in norm_state.get("battlefield") or []:
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        seat = perm.get("controller_seat_id")
        if seat is None:
            seat = perm.get("owner_seat_id")
        if seat != local:
            continue
        raw_oracle = perm.get("oracle_text")
        if raw_oracle is None:
            if perm.get("is_token") and not perm.get("keywords"):
                continue
            return True
        ptext = _clean_oracle_for_x(str(raw_oracle))
        if is_ench and re.search(
            r"\beerie\b|\bconstellation\b"
            r"|\bwhenever (?:an|another) (?:artifact or )?enchantment (?:you control )?enters\b"
            r"|\bfor each (?:artifact (?:and/or|or) )?enchantment\b",
            ptext,
        ):
            return True
        if is_art and re.search(
            r"\bwhenever (?:an|another) artifact(?: or enchantment)? (?:you control )?enters\b"
            r"|\bfor each artifact\b",
            ptext,
        ):
            return True
    return False


def _is_pure_etb_removal_permanent(card: dict, oracle: str) -> bool:
    """True when a noncreature, non-aura permanent's sole role is a mandatory ETB destroy/exile."""
    types = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    if "creature" in types or "aura" in types:
        return False
    if "enchantment" not in types and "artifact" not in types:
        return False
    if ":" in oracle:
        return False
    cleaned = _clean_oracle_for_x(oracle)
    sentences = [s.strip() for s in re.split(r"[.\n]+", cleaned) if s.strip()]
    if len(sentences) != 1:
        return False
    return bool(
        re.match(r"^when\b[^,.\n]{0,60}\benters\b[^,.\n]*,\s*(?:exile|destroy) target\b", sentences[0])
    )


_ETB_RECORD_TRIGGERS = frozenset(
    {"etb", "enters_the_battlefield", "enters", "enters_the_battlefield_or_evoke"}
)


def _removal_target_missing(
    card: dict,
    state: dict,
    *,
    activation: bool = False,
    allow_entry_payoff_bypass: bool = True,
    check_hexproof: bool = False,
) -> bool:
    """Shared target-legality check for mandatory removal spells and ETB-removal permanents."""
    from arenamcp.ability_synthesizer import Destroy, Exile

    oracle_raw = str(card.get("oracle_text") or "").lower()
    pure_etb_perm = (not activation) and _is_pure_etb_removal_permanent(card, oracle_raw)
    if allow_entry_payoff_bypass and pure_etb_perm and _has_permanent_entry_payoff(card, state):
        return False

    rec = _record_for(card, state)
    if rec is not None and not _record_has_unknown_effect(rec):
        has_kicker = any(str(m.name or "").strip().casefold() == "kicker" for m in rec.modes)
        if not has_kicker:
            wanted_triggers = ("activate", "activated") if activation else ("", "cast")
            matching = [e for e in rec.effects if str(e.trigger or "").strip().casefold() in wanted_triggers]
            if not matching and pure_etb_perm:
                matching = [
                    e for e in rec.effects if str(e.trigger or "").strip().casefold() in _ETB_RECORD_TRIGGERS
                ]
            if not any(isinstance(e.effect, (Destroy, Exile)) for e in matching):
                return False
            if (
                len(matching) == 1
                and not matching[0].conditions
                and isinstance(matching[0].effect, (Destroy, Exile))
            ):
                target = str(matching[0].effect.target or "").strip().lower()
                if not target or any(
                    phrase in target for phrase in ("up to", "any target", "target player", "choose ")
                ):
                    return False
                if "mana value" in oracle_raw and "mana value" not in target:
                    return _lacks_opposing_target(oracle_raw, state, check_hexproof=check_hexproof)
                verb = "destroy" if isinstance(matching[0].effect, Destroy) else "exile"
                clause = f"{verb} {target if 'target' in target else 'target ' + target}."
                return _lacks_opposing_target(clause, state, check_hexproof=check_hexproof)
    oracle = oracle_raw
    if activation:
        abilities = [line.split(":", 1)[1] for line in oracle.splitlines() if ":" in line]
        if len(abilities) != 1:
            return False
        oracle = abilities[0]
    else:
        if not pure_etb_perm and (
            "creature" in str(card.get("type_line") or "").lower()
            or "aura" in str(card.get("type_line") or "").lower()
        ):
            return False
        if not pure_etb_perm:
            oracle = "\n".join(line for line in oracle.splitlines() if ":" not in line)
        kicked = _kicked_clauses(oracle)
        if kicked:
            # Tear Asunder (2026-10-11 T8): unkicked it exiles an artifact or
            # enchantment, kicked any nonland permanent. The kicked reading
            # counts when base cost plus kicker fits our untapped mana.
            base = re.sub(_KICKED_SENTENCE, " ", oracle)
            if not _lacks_opposing_target(base, state, check_hexproof=check_hexproof):
                return False
            return _lacks_opposing_target(
                " ".join(kicked), state, check_hexproof=check_hexproof
            ) or not _kicker_affordable(card, state)
    return _lacks_opposing_target(oracle, state, check_hexproof=check_hexproof)


def removal_lacks_opponent_target(card: dict, state: dict, *, activation: bool = False) -> bool:
    """Reject simple mandatory removal with no plausible opposing target (respects entry payoffs)."""
    return _removal_target_missing(
        card,
        state,
        activation=activation,
        allow_entry_payoff_bypass=True,
        check_hexproof=False,
    )


def removal_has_legal_opponent_target(card: dict, state: dict, *, activation: bool = False) -> bool:
    """Whether a removal spell/ETB permanent currently has at least one legal opposing target.

    Unlike :func:`removal_lacks_opponent_target` (which keeps ETB enchantments like
    Seam Rip castable when a constellation/eerie payoff is on board), this pure
    removal-availability check returns ``False`` whenever zero opposing permanents
    satisfy the removal's MV/type/targetability restrictions — so targetless removal
    does NOT trigger ``removal available: ...`` pivotal escalation.
    """
    if not isinstance(card, dict) or not isinstance(state, dict):
        return True
    return not _removal_target_missing(
        card,
        state,
        activation=activation,
        allow_entry_payoff_bypass=False,
        check_hexproof=True,
    )


_KICKED_SENTENCE = re.compile(r"[^.\n]*\b(?:if|when) (?:this spell|it) was kicked\b[^.\n]*\.?", re.IGNORECASE)
_KICKER_COST = re.compile(r"\bkicker ((?:\{[^}]+\})+)", re.IGNORECASE)


def _kicked_clauses(oracle: str) -> list[str]:
    return [match.group(0) for match in _KICKED_SENTENCE.finditer(oracle)]


def _kicker_affordable(card: dict, state: dict) -> bool:
    """Whether base cost plus kicker fits our untapped mana (True when either cost is unknown)."""
    from arenamcp.ward import available_mana

    cost = str(card.get("mana_cost") or "")
    kicker_mana = ""
    if (rec := _record_for(card, state)) is not None:
        kicker_mode = next(
            (m for m in rec.modes if str(m.name or "").strip().casefold() == "kicker" and m.cost.mana),
            None,
        )
        if kicker_mode is not None:
            kicker_mana = str(kicker_mode.cost.mana)
    if not kicker_mana:
        kicker = _KICKER_COST.search(str(card.get("oracle_text") or ""))
        if kicker:
            kicker_mana = kicker.group(1)
    if not kicker_mana or not cost:
        return True
    try:
        needed = mana_cost_to_cmc(_normalize_mana_symbols(cost)) + mana_cost_to_cmc(
            _normalize_mana_symbols(kicker_mana)
        )
    except Exception:
        return True
    return available_mana(state) >= needed


def _is_untargetable_by_opponent(permanent: dict) -> bool:
    """Whether an opposing permanent has unconditional Hexproof or Shroud."""
    for kw in permanent.get("keywords") or ():
        norm = str(kw).strip().lower().removeprefix("keyword_")
        if norm in ("hexproof", "shroud"):
            return True
    text = _clean_oracle_for_x(str(permanent.get("oracle_text") or ""))
    if not text:
        return False
    if "can't be the target of spells or abilities" in text:
        return True
    for line in text.splitlines():
        stripped = line.strip().rstrip(".")
        if re.match(r"^(?:.*, )?(?:hexproof|shroud)(?:, .*)?$", stripped) and "hexproof from" not in stripped:
            return True
    return False


def _normalized_target_view(permanent: dict) -> dict:
    """Normalize live type_line and Arena-dialect mana_cost -> cmc for target restriction checks."""
    view = _effective_type_line_view(permanent)
    cmc_raw = view.get("cmc")
    if not (isinstance(cmc_raw, (int, float)) and not isinstance(cmc_raw, bool)):
        raw_cost = str(view.get("mana_cost") or "").strip()
        if raw_cost:
            try:
                norm_cost = _normalize_mana_symbols(raw_cost)
                parsed_mv = mana_cost_to_cmc(norm_cost)
                view = {**view, "cmc": parsed_mv, "mana_cost": norm_cost}
            except Exception:
                pass
    return view


def _normalize_mv_restriction_text(oracle: str) -> str:
    text = re.sub(r"\bconverted mana cost\b", "mana value", oracle)
    text = re.sub(r"\bmana value\s+less than or equal to\s+(\d+)\b", r"mana value \1 or less", text)
    text = re.sub(r"\bmana value\s+(\d+)\s+or\s+fewer\b", r"mana value \1 or less", text)
    text = re.sub(r"\bmana value\s+greater than or equal to\s+(\d+)\b", r"mana value \1 or greater", text)
    return text


def _lacks_opposing_target(oracle: str, state: dict, *, check_hexproof: bool = False) -> bool:
    """The body of :func:`removal_lacks_opponent_target` for one reading of the text."""
    oracle_norm = _normalize_mv_restriction_text(_clean_oracle_for_x(oracle))
    if not re.search(r"\b(?:exile|destroy) target\b", oracle_norm):
        return False
    if any(
        phrase in oracle_norm
        for phrase in (
            "choose ",
            "you may",
            "up to",
            "any target",
            "target player",
            "return it",
            "return that",
        )
    ):
        return False
    requirements = RulesEngine._infer_target_requirements(oracle_norm)
    if requirements["player_target"] or requirements["must_control"] == "you":
        return False
    if requirements["zones"] - {"battlefield"} or not (
        requirements["types"] or requirements["permanent_target"]
    ):
        return False
    local_seat = _local_seat(state)
    if local_seat is None:
        return False
    opposing = []
    for permanent in state.get("battlefield", []) or []:
        if not isinstance(permanent, dict) or permanent.get("is_phased_out"):
            continue
        ctrl = permanent.get("controller_seat_id")
        if ctrl is None:
            ctrl = permanent.get("owner_seat_id")
        if ctrl is None or ctrl == local_seat:
            continue
        if check_hexproof and _is_untargetable_by_opponent(permanent):
            continue
        opposing.append(_normalized_target_view(permanent))
    if any(not permanent.get("type_line") for permanent in opposing):
        return False
    return not RulesEngine._match_battlefield_targets(opposing, local_seat, None, requirements)


def _animation_has_visible_payoff(state: dict, card: dict, metadata: dict) -> bool:
    # Creature status may matter outside combat (sacrifices, untap tricks,
    # activation triggers, or responding to a targeted spell). Only payable
    # hand spells establish an immediate payoff when Arena supplies a menu.
    from arenamcp.coaching_hooks import live_actions_or_none

    local = _local_seat(state)
    available = live_actions_or_none(state)
    payable_ids = {
        action.get("instanceId")
        for action in available or []
        if has_autotap_solution(action)
        and str(action.get("actionType", "")).removeprefix("ActionType_") == "Cast"
    }

    # Becoming every creature type can increase a tribal mana engine even
    # when the animated land is tapped. Newly entered/tapped Hobbits cannot
    # cash in that benefit before the animation expires.
    current_creature = any(
        str(kind).removeprefix("CardType_") == "Creature" for kind in card.get("card_types") or []
    )
    if not current_creature and "with all creature types" in str(card.get("oracle_text") or "").lower():
        creature_subtypes = {
            str(subtype).lower()
            for permanent in state.get("battlefield") or []
            if any(
                str(kind).removeprefix("CardType_") == "Creature"
                for kind in permanent.get("card_types") or []
            )
            for subtype in permanent.get("subtypes") or []
        }
        turn_number = (state.get("turn") or {}).get("turn_number")
        payment_taps = {payment.get("instanceId") for payment in metadata.get("autoTapActions") or []}
        for producer in state.get("battlefield") or []:
            if (
                local is None
                or (producer.get("controller_seat_id") or producer.get("owner_seat_id")) != local
            ):
                continue
            if producer.get("is_tapped") or producer.get("instance_id") in payment_taps:
                continue
            sick = producer.get("summoning_sickness") or (
                isinstance(turn_number, int)
                and turn_number > 0
                and producer.get("turn_entered_battlefield") == turn_number
            )
            if sick and not has_combat_keyword(producer, "haste"):
                continue
            tribal_mana = re.search(
                r"\badd\b[^.\n]*\bfor each (?:other )?(\w+) you control",
                str(producer.get("oracle_text") or ""),
                re.I,
            )
            if tribal_mana and tribal_mana[1].lower() in creature_subtypes:
                return True

    def ongoing_text(other: dict) -> str:
        lines = []
        for line in str(other.get("oracle_text") or "").splitlines():
            # Animation/crew does not enter the battlefield. A spent ETB or
            # another creature's enter trigger is not a payoff for animating.
            condition = line.split(",", 1)[0]
            if (
                re.match(r"(?:when|whenever)\b", condition.strip(), re.I)
                and re.search(r"\benters?\b", condition, re.I)
                and not re.search(r"\b(?:crew\w*|activat\w*|becomes)\b", condition, re.I)
            ):
                continue
            lines.append(line)
        return "\n".join(lines)

    relevant = (
        [
            str(other.get("oracle_text") or "")
            for other in state.get("stack") or []
            if not other.get("targeting") or card.get("instance_id") in other["targeting"]
        ]
        + [
            "\n".join(
                line
                for line in ongoing_text(card).splitlines()
                if line.lower().startswith(("whenever", "at the beginning"))
            )
        ]
        + [
            ongoing_text(other)
            for other in state.get("battlefield") or []
            if other.get("instance_id") != card.get("instance_id")
            and (other.get("controller_seat_id") or other.get("owner_seat_id")) == local
        ]
        + [
            str(other.get("oracle_text") or "")
            for other in state.get("hand") or []
            if available is None or other.get("instance_id") in payable_ids
        ]
    )
    return any(
        re.search(
            r"\b(?:untap|haste)\b|\bsacrifice\b[^.]*\bcreature\b|\btarget\b[^.]*\b(?:noncreature|creature)\b"
            r"|\bwhenever\b[^.]*\b(?:activat\w*|becomes|crew\w*)\b"
            r"|number of creatures|for each (?:other )?creature|creatures you control (?:get|have)"
            r"|greatest power|total power|creatures? (?:you control )?with power",
            other.lower(),
        )
        for other in relevant
    )


def pointless_self_animation(state: dict, card: dict, metadata: dict) -> str:
    """Withhold simple temporary animation/crew with no visible use for its body.

    Ambiguous abilities and additional effects remain model decisions. This
    checks for wasted resources, not whether Arena legally allows activation.
    """
    text = re.sub(r"<[^>]*>", "", card.get("oracle_text") or "").lower()
    ability = str(metadata.get("ability_text") or "").lower()
    if not ability:
        abilities = list(
            dict.fromkeys(
                line.strip()
                for line in text.splitlines()
                if (":" in line and not re.search(r":\s*add\b", line))
                or re.match(r"crew\s+\d+\b", line.strip())
            )
        )
        if len(abilities) != 1:
            return ""
        ability = abilities[0]
    crew = re.fullmatch(r"crew\s+\d+(?:\s*\([^\n]*\))?\.?", ability) is not None
    effect = ability.split(":", 1)[-1].strip()
    name = re.escape(str(card.get("name") or "").lower())
    # Selected-ability metadata quotes Arena's rules dialect, where the animated
    # permanent is the bare pronoun ("this becomes a 4/4 creature"); oracle text
    # names the kind ("this artifact becomes ..."). Both describe the same
    # temporary animation, so recognize either subject.
    match = re.fullmatch(
        rf"(?:this(?: (?:artifact|land|permanent))?|cardname|{name}) becomes (?:a|an) "
        r"(\d+)/(\d+) (?:[\w-]+ )*creature(?: with all creature types)? until end of turn\.?"
        r"(?:\s+it['’]s still (?:a|an) (?:land|artifact)\.?)?",
        effect,
    )
    if not crew and not match:
        return ""
    from arenamcp.pending_animation import pending_animation_reason, repeat_animation_has_payoff

    creature_now = any(
        str(kind).removeprefix("CardType_") == "Creature" for kind in card.get("card_types") or []
    )
    if match and not repeat_animation_has_payoff(state, ability, metadata):
        pending = pending_animation_reason(state, card, metadata)
        if pending:
            return pending
        # A pending Finale/creature buff justifies becoming a creature once.
        # It must not bypass redundancy after that animation has resolved.
        power, toughness = card.get("power"), card.get("toughness")
        if creature_now and isinstance(power, int) and isinstance(toughness, int):
            if power >= int(match[1]) and toughness >= int(match[2]):
                return "already a creature with at least the animation's power and toughness"
    if _animation_has_visible_payoff(state, card, metadata):
        return ""

    if any(str(kind).removeprefix("CardType_") == "Creature" for kind in card.get("card_types") or []):
        if crew:
            return "Vehicle is already a creature, with no visible benefit to crewing again"
        power, toughness = card.get("power"), card.get("toughness")
        if match and isinstance(power, int) and isinstance(toughness, int):
            if power >= int(match[1]) and toughness >= int(match[2]):
                return "already a creature with at least the animation's power and toughness"
    taps_source = any(
        payment.get("instanceId") == card.get("instance_id")
        for payment in metadata.get("autoTapActions") or []
    )
    if card.get("is_tapped") or taps_source:
        return "temporary animation leaves this source tapped, with no visible attack, block, or other payoff"
    turn = state.get("turn") or {}
    turn_number = turn.get("turn_number")
    if (
        _local_seat(state) is not None
        and turn.get("active_player") == _local_seat(state)
        and str(turn.get("phase") or "").removeprefix("Phase_") in {"Main2", "Ending"}
    ):
        return "temporary animation expires this turn, with no remaining combat or other visible payoff"
    if (
        _local_seat(state) is not None
        and turn.get("active_player") == _local_seat(state)
        and isinstance(turn_number, int)
        and turn_number > 0
        and card.get("turn_entered_battlefield") == turn_number
        and not has_combat_keyword(card, "haste")
        and not any("haste" in str(grant).lower() for grant in card.get("granted_abilities") or [])
    ):
        return "entered this turn without visible haste; temporary animation cannot enable an attack and has no other visible payoff"
    return ""


_FIXED_DAMAGE = re.compile(
    r"\bdeals (\d+) damage to (?:another )?target (creature or planeswalker|creature|planeswalker)\b"
)
_VARIABLE_DAMAGE = ("x damage", "where x", "for each", "instead", "divided", "any target", "choose ", "up to")


_TARGET_DAMAGE_RE = re.compile(
    r"^(?:another )?target (?:attacking or blocking |attacking |blocking |tapped )?"
    r"(?:creature or planeswalker|creature|planeswalker)$"
)
_EACH_CREATURE_DAMAGE_TARGETS = frozenset(
    {
        "each creature",
        "each other creature",
        "each creature they control",
        "each creature your opponents control",
        "each opponent and each creature",
        "each opponent and each creature they control",
    }
)


def _typed_cast_damage(record: Any, *, allow_permanent: bool = True) -> tuple[int, str, int] | None:
    """Resolve ``(damage_to_targets, scope, each_opponent_damage)`` from clean ``CardFacts``."""
    from arenamcp.ability_synthesizer import Damage

    if not allow_permanent:
        tl = str(record.type_line or "").lower()
        if tl and not any(k in tl for k in ("instant", "sorcery")):
            return None
    if _record_has_unknown_effect(record):
        return None
    if any(str(m.name or "").strip().casefold() != "cast" for m in record.modes):
        return None
    if any(e.conditions for e in record.effects):
        return None
    cast_entries = [e for e in record.effects if str(e.trigger or "").strip().casefold() in ("", "cast")]
    if len(cast_entries) != len(record.effects) or not cast_entries:
        return None
    if not all(
        isinstance(e.effect, Damage) and type(e.effect.amount) is int and e.effect.amount > 0
        for e in cast_entries
    ):
        return None
    each_opp = sum(
        e.effect.amount for e in cast_entries if "each opponent" in str(e.effect.target or "").lower()
    )
    if len(cast_entries) == 1:
        eff = cast_entries[0].effect
        t = str(eff.target or "").strip().lower()
        if t == "any target":
            return eff.amount, "any", each_opp
        if t in _EACH_CREATURE_DAMAGE_TARGETS:
            return eff.amount, "each", each_opp
        if _TARGET_DAMAGE_RE.fullmatch(t):
            return eff.amount, "target", each_opp
        if t == "each opponent":
            return 0, "face", eff.amount
        return None
    if len(cast_entries) == 2:
        targets = {str(e.effect.target or "").strip().lower(): e.effect.amount for e in cast_entries}
        opp_amt = targets.get("each opponent")
        if opp_amt is not None:
            for t, amt in targets.items():
                if t != "each opponent" and t in _EACH_CREATURE_DAMAGE_TARGETS and amt == opp_amt:
                    return amt, "each", opp_amt
    return None


def fixed_damage_removal(card: dict) -> tuple[int, bool] | None:
    """(damage, may target planeswalkers) for plain fixed-damage removal; None otherwise."""
    from arenamcp.ability_synthesizer import Damage

    rec = _record_for(card)
    if rec is not None and not _record_has_unknown_effect(rec):
        if any(str(m.name or "").strip().casefold() != "cast" for m in rec.modes):
            return None
        if len(rec.effects) != 1 or rec.effects[0].conditions:
            return None
        e = rec.effects[0]
        if (
            str(e.trigger or "").strip().casefold() in ("", "cast")
            and isinstance(e.effect, Damage)
            and type(e.effect.amount) is int
            and e.effect.amount > 0
        ):
            t = str(e.effect.target or "").strip().lower()
            if re.fullmatch(r"(?:another )?target (?:creature or planeswalker|creature|planeswalker)", t):
                return e.effect.amount, "planeswalker" in t
        return None
    oracle = "\n".join(
        line for line in str(card.get("oracle_text") or "").lower().splitlines() if ":" not in line
    )
    match = _FIXED_DAMAGE.search(oracle)
    if not match or any(phrase in oracle for phrase in _VARIABLE_DAMAGE):
        return None
    return int(match.group(1)), "planeswalker" in match.group(2)


_X_DAMAGE = re.compile(
    r"\bdeals (twice )?x damage to (?:another )?target (creature or planeswalker|creature|planeswalker)\b"
)
# X counts something else, or the damage is split or scaled.
_X_NOT_CHOSEN = ("where x", "divided", "for each", "instead")


def x_damage_removal(card: dict, x: int) -> tuple[int, bool] | None:
    """(damage, may target planeswalkers) for "deals [twice] X damage to target ..." at
    the X chosen while casting; None when X is defined by the text or the damage varies.

    2026-10-18 21:42 (recorded game): Purphoros's Intervention, "deals twice X
    damage", was cast with X=1 at a 1/3; the 2 damage killed nothing and the
    fixed-damage check (which skips "x damage") never looked.
    """
    oracle = "\n".join(
        line for line in str(card.get("oracle_text") or "").lower().splitlines() if ":" not in line
    )
    match = _X_DAMAGE.search(oracle)
    if not match or x < 0 or any(phrase in oracle for phrase in _X_NOT_CHOSEN):
        return None
    return x * (2 if match.group(1) else 1), "planeswalker" in match.group(2)


# One damage clause: at a target creature or planeswalker, at any target, or at
# every creature ("each opponent and each creature they control").
_DAMAGE_CLAUSE = re.compile(
    r"\bdeals (\d+) damage to (?P<scope>any target"
    r"|(?:another )?target (?:attacking or blocking |attacking |blocking |tapped )?"
    r"(?:creature or planeswalker|creature|planeswalker)"
    r"|(?:each opponent and )?each (?:other )?creature)\b"
)
_KICKED_DAMAGE = re.compile(r"\b(?:this spell|it) was kicked\b[^.\n]*\bdeals (\d+) damage\b")
_NOT_ONE_AMOUNT = ("x damage", "where x", "for each", "instead", "divided", "choose ", "up to")


def damage_effect(
    card: dict,
    state: dict | None = None,
    *,
    activation: bool = False,
    metadata: dict | None = None,
    kicked: bool | None = None,
) -> tuple[int, str] | None:
    """(damage, scope) when a play's whole effect is one fixed damage clause; None otherwise.

    scope is "target" (target creature or planeswalker), "any" (any target: a
    creature, a planeswalker or a player) or "each" (every creature they
    control). Kicker damage ("if this spell was kicked, it deals 4 damage
    instead") counts when ``kicked`` says so, or (``kicked`` None) when base
    cost plus kicker fits our untapped mana or no ``state`` is given: the
    larger reach never calls a kill false.

    2026-10-19 09:01:42 (match 41753907 T5): Tectonic Hazard, "1 damage to each
    opponent and each creature they control", was cast because it "kills their
    only creature, the flying Dawnwing Marshal" — a 2/2. :func:`fixed_damage_removal`
    reads only "target creature" damage, so neither it nor Shock, Lightning
    Strike or Burst Lightning ("any target") was ever checked.
    """
    if activation:
        cost, text = _offered_ability(card, metadata)
        from arenamcp.activation_damage import creature_count_damage

        counted = creature_count_damage(card, state, cost, text, metadata)
        if counted is not None:
            return counted
    else:
        rec = _record_for(card, state)
        if rec is not None and not _record_has_unknown_effect(rec):
            tl = str(rec.type_line or "").lower()
            if tl and not any(kind in tl for kind in ("instant", "sorcery")):
                return None
            if not any(str(m.name or "").strip().casefold() != "cast" for m in rec.modes) and not any(
                e.conditions for e in rec.effects
            ):
                parsed = _typed_cast_damage(rec, allow_permanent=False)
                if parsed is None or parsed[1] == "face":
                    return None
                return parsed[0], parsed[1]
        type_line = str(card.get("type_line") or "").lower()
        if type_line and not any(kind in type_line for kind in ("instant", "sorcery")):
            return None
        text = " ".join(line for line in _rules_lines(card.get("oracle_text")) if ":" not in line)
    text = re.sub(r"\([^)]*\)", " ", text.lower())
    upgrade = _KICKED_DAMAGE.search(text)
    base = _KICKED_SENTENCE.sub(" ", text) if upgrade else text
    clauses = list(_DAMAGE_CLAUSE.finditer(base))
    if len(clauses) != 1 or any(phrase in base for phrase in _NOT_ONE_AMOUNT):
        return None
    damage = int(clauses[0].group(1))
    if kicked is None:
        kicked = state is None or _kicker_affordable(card, state)
    if upgrade and kicked:
        damage = max(damage, int(upgrade.group(1)))
    scope = clauses[0].group("scope")
    return damage, "any" if scope == "any target" else "each" if scope.startswith("each") else "target"


_FACE_DAMAGE_TARGETS = frozenset(
    {
        "any",
        "any_target",
        "creature_or_player",
        "target_creature_or_player",
        "opponent",
        "each_opponent",
        "opponents",
        "player",
        "target_player",
        "target_opponent",
        "player_or_planeswalker",
    }
)
_ATTACK_DAMAGE_TRIGGERS = frozenset(
    {"ATTACK", "ATTACKS", "ON_ATTACK", "WHENEVER_ATTACKS", "CREATURE_ATTACKS"}
)
_OPPOSING_ATTACK_DAMAGE_TARGETS = _FACE_DAMAGE_TARGETS | frozenset({"defending_player"})


def _normalized_target_token(raw_target: Any) -> str:
    return str(raw_target or "").strip().lower().replace("-", "_").replace(" ", "_")


def _resolve_damage_entries(entries: list[tuple[Any, int]]) -> int:
    """Resolve matching ``(entry, amount)`` pairs without summing mutually exclusive conditions."""
    if not entries:
        return 0
    uncond_total = sum(amt for entry, amt in entries if not getattr(entry, "conditions", ()))
    cond_amounts = [amt for entry, amt in entries if getattr(entry, "conditions", ())]
    if not cond_amounts:
        return uncond_total
    return max(uncond_total, max(cond_amounts))


def _has_cast_mode_when_modes_present(record: Any) -> bool:
    modes = getattr(record, "modes", ()) or ()
    return (not modes) or any(
        str(getattr(m, "name", "") or "").strip().casefold() in ("", "cast") for m in modes
    )


def each_opponent_damage(card: dict, state: dict | None = None) -> int:
    """Cast damage dealt directly to each opponent (record-first, regex fallback)."""
    from arenamcp.ability_synthesizer import Damage
    from arenamcp.combat_protection import damage_to_player_prevented

    if isinstance(state, dict) and damage_to_player_prevented(
        state, _opponent_seat(state), card, confirmed_only=True
    ):
        return 0
    rec = record_for_card(card, state)
    if record_is_complete(rec):
        if not _has_cast_mode_when_modes_present(rec):
            return 0
        matched: list[tuple[Any, int]] = []
        for entry in rec.effects:
            if (
                str(entry.trigger or "").strip().casefold() in ("", "cast")
                and isinstance(entry.effect, Damage)
                and type(entry.effect.amount) is int
                and entry.effect.amount > 0
            ):
                tok = _normalized_target_token(entry.effect.target)
                if "each_opponent" in tok or tok == "opponents":
                    matched.append((entry, int(entry.effect.amount)))
        return _resolve_damage_entries(matched)
    oracle = str(card.get("oracle_text") or "")
    match = re.search(r"deals (\d+) damage to each opponent", oracle, re.IGNORECASE)
    return int(match.group(1)) if match else 0


def face_burn_damage(card: dict, state: dict | None = None) -> int:
    """Cast burn damage reachable at an opponent's life total (record-first, regex fallback)."""
    from arenamcp.ability_synthesizer import Damage
    from arenamcp.combat_protection import damage_to_player_prevented

    if isinstance(state, dict) and damage_to_player_prevented(
        state, _opponent_seat(state), card, confirmed_only=True
    ):
        return 0
    rec = record_for_card(card, state)
    if record_is_complete(rec):
        if not _has_cast_mode_when_modes_present(rec):
            return 0
        matched: list[tuple[Any, int]] = []
        for entry in rec.effects:
            if (
                str(entry.trigger or "").strip().casefold() in ("", "cast")
                and isinstance(entry.effect, Damage)
                and type(entry.effect.amount) is int
                and entry.effect.amount > 0
            ):
                tok = _normalized_target_token(entry.effect.target)
                if tok in _FACE_DAMAGE_TARGETS or any(
                    k in tok
                    for k in (
                        "each_opponent",
                        "target_opponent",
                        "target_player",
                        "target_creature_or_player",
                        "any_target",
                    )
                ):
                    matched.append((entry, int(entry.effect.amount)))
        return _resolve_damage_entries(matched)
    parsed = damage_effect(card, state) if isinstance(card, dict) else None
    text = str((card or {}).get("oracle_text") or "").lower()
    if parsed and (parsed[1] == "any" or "opponent" in text or "target player" in text):
        return int(parsed[0])
    face = re.search(
        r"deals? (\d+) damage to (?:each opponent|target opponent|target player|any target)", text
    )
    return int(face.group(1)) if face else 0


def attack_trigger_damage(card: dict, state: dict | None = None) -> int:
    """Direct combat-trigger ping damage to an opponent/player/any target (record-first)."""
    from arenamcp.ability_synthesizer import Damage

    rec = record_for_card(card, state)
    if record_is_complete(rec):
        matched: list[tuple[Any, int]] = []
        for entry in rec.effects:
            trig = str(entry.trigger or "").strip().upper().replace(" ", "_")
            if (
                trig in _ATTACK_DAMAGE_TRIGGERS
                and isinstance(entry.effect, Damage)
                and type(entry.effect.amount) is int
                and entry.effect.amount > 0
            ):
                tok = _normalized_target_token(entry.effect.target)
                if tok in _OPPOSING_ATTACK_DAMAGE_TARGETS or any(
                    k in tok
                    for k in (
                        "each_opponent",
                        "target_opponent",
                        "target_player",
                        "target_creature_or_player",
                        "defending_player",
                        "any_target",
                    )
                ):
                    matched.append((entry, int(entry.effect.amount)))
        return _resolve_damage_entries(matched)
    text = str((card or {}).get("oracle_text") or "").lower()
    ping = re.search(r"whenever [^.]*attack[^.]*deals? (\d+) damage", text)
    return int(ping.group(1)) if ping else 0


_GRAVEYARD_EXILE_COND_RE = re.compile(r"\bfrom\b[^.\n]*\bgraveyard\b|\bgraveyard card\b", re.I)


def exiles_graveyard_card(card: dict | None, oracle: str, state: dict | None = None) -> bool:
    """Whether a card exiles a card from a graveyard (record-first, regex fallback)."""
    from arenamcp.ability_synthesizer import Exile

    rec = record_for_card(card, state) if isinstance(card, dict) and card else None
    if record_is_complete(rec):
        if any(getattr(mode.cost, "exile_from_graveyard", 0) > 0 for mode in rec.modes):
            return True
        for entry in rec.effects:
            if isinstance(entry.effect, Exile) and (
                "graveyard" in str(entry.effect.target or "").lower()
                or any(_GRAVEYARD_EXILE_COND_RE.search(str(cond)) for cond in entry.conditions)
            ):
                return True
        return False
    return bool(
        re.search(
            r"\bexile (?:up to \w+ )?target (?:[a-z-]+ )*cards? from "
            r"(?:a|any|your|an opponent's|target player's) graveyard\b",
            str(oracle or ""),
            re.IGNORECASE,
        )
    )


def damage_would_kill(creature: dict, damage: int) -> bool | None:
    """True/False when the board proves it; None when damage already marked or combat could change it."""
    from arenamcp.combat_keywords import has_combat_keyword

    toughness = creature.get("toughness")
    if type(toughness) is not int:
        return None
    if has_combat_keyword(creature, "indestructible"):
        return False
    if toughness <= damage:
        return True
    marked = creature.get("damage")
    if type(marked) is int and marked > 0:
        if toughness - marked <= damage:
            return True
        if creature.get("is_attacking") or creature.get("is_blocking"):
            return None
        return False
    if creature.get("is_attacking") or creature.get("is_blocking"):
        return None
    if creature.get("damaged_this_turn"):
        # Marked damage count is unknown (e.g. damaged_this_turn flag without integer damage).
        return None
    return False


def lethal_damage(creature: dict) -> int | None:
    """Damage that kills this creature now: its current toughness minus marked damage.

    None when damage cannot kill it (indestructible) or its toughness is
    unknown. 2026-10-19 (match f9e0ec3b T8): the model said Burst Lightning's
    2 "kills neither Overseer nor anything else" with Inspiring Overseer a 3/2.
    """
    toughness = creature.get("modified_toughness")
    if type(toughness) is not int:
        toughness = creature.get("toughness")
    if type(toughness) is not int or has_combat_keyword(creature, "indestructible"):
        return None
    damage = creature.get("damage") if type(creature.get("damage")) is int else 0
    return max(1, toughness - damage)


_EACH_OPPONENT_DAMAGE = re.compile(r"\bdeals (\d+) damage to each opponent\b")
_ONLY_EACH_OPPONENT = re.compile(r"[^.]*\bdeals \d+ damage to each opponent\.?")


class StackDamage:
    """What our own spells on the stack deal when they resolve (:func:`our_stack_damage`)."""

    __slots__ = ("doomed", "face", "settled", "by_target")

    def __init__(
        self,
        doomed: frozenset = frozenset(),
        face: int = 0,
        settled: frozenset = frozenset(),
        by_target: dict | None = None,
    ):
        self.doomed = doomed  # instance ids of their creatures the damage kills
        self.face = face  # damage to the opponent
        self.settled = settled  # our stack objects whose whole effect the two above count
        self.by_target = dict(by_target or {})  # pending, not already marked damage (#335)


def our_stack_damage(state: dict, *, exclude: Any = None) -> StackDamage:
    """Their creatures our own pending damage kills, and the damage it deals the opponent.

    2026-10-19 12:54:13 (match 17a32d51 T5, ledger #122): our Shock was on
    the stack aimed at Emberheart Challenger (2/2) when Lightning Strike was
    offered; the effort gate and the #80 instant hold still counted the
    Emberheart as Strike's kill, so Strike went to the face at low effort
    instead of waiting, and the line search offered Iroh's Demonstration on
    the already-dying creature. Each of our spells on the stack (``exclude``:
    the one whose targets are being chosen) is read with
    :func:`damage_effect` unkicked (a kicked spell only kills more), at the
    targets it has (``targeting``, the log's TargetSpec or the bridge's
    TargetIds); damage to one creature from several spells adds up, marked
    damage counts (:func:`damage_would_kill`). A creature whose ward trigger
    is still on the stack (the spell may yet be countered), or that a spell
    or ability of theirs targets (a response may save it), is not counted.
    Who controls an object and what it targets decide, never its stack position.
    """
    from arenamcp.coaching_hooks import live_request_info

    local = _local_seat(state)
    stack = [entry for entry in state.get("stack") or [] if isinstance(entry, dict)]
    if (
        local is None
        or not stack
        or (
            live_request_info(state).get("request_type") == "ActionsAvailable"
            and menu_proves_empty_stack(state)
        )
    ):
        return StackDamage()
    opponents = {
        player.get("seat_id")
        for player in state.get("players") or []
        if not player.get("is_local") and player.get("seat_id") is not None and player.get("seat_id") != local
    }
    theirs = {
        card.get("instance_id"): card
        for card in _opposing_creatures(state)
        if card.get("instance_id") is not None
    }
    # Their ward triggers waiting on the stack (the spell they answer may still be countered),
    # and creatures their own spells or abilities target (a response may save them).
    contested: set = set()
    for entry in stack:
        if (entry.get("controller_seat_id") or entry.get("owner_seat_id")) != local:
            contested.add(entry.get("parent_instance_id"))
            contested.update(entry.get("targeting") or ())
    damage: Counter = Counter()
    face = 0
    effects: list[tuple[Any, str, list, bool]] = []  # (object id, scope, its creature targets, whole effect)
    for entry in stack:
        if (entry.get("controller_seat_id") or entry.get("owner_seat_id")) != local:
            continue
        iid = entry.get("instance_id")
        if (exclude is not None and iid == exclude) or iid in contested:
            continue  # a counter/answer aimed at this spell makes its damage uncertain
        from arenamcp.combat_protection import damage_to_player_prevented

        unprotected_opps = {
            opp for opp in opponents if not damage_to_player_prevented(state, opp, entry, confirmed_only=True)
        }
        rec = _record_for(entry, state)
        typed_entry = _typed_cast_damage(rec, allow_permanent=False) if rec is not None else None
        if typed_entry is not None:
            amt, scope, each_opponent = typed_entry
            if scope == "face":
                if unprotected_opps:
                    face += each_opponent
                effects.append((iid, "face", [], True))
                continue
            parsed = (amt, scope)
            exact = True
        else:
            lines = [line.lower() for line in _rules_lines(entry.get("oracle_text")) if ":" not in line]
            each_opponent = sum(
                int(m.group(1)) for line in lines for m in _EACH_OPPONENT_DAMAGE.finditer(line)
            )
            parsed = damage_effect(entry, kicked=False)
            if parsed is None:
                if each_opponent and len(lines) == 1 and _ONLY_EACH_OPPONENT.fullmatch(lines[0]):
                    if unprotected_opps:
                        face += each_opponent  # "deals 3 damage to each opponent." (Boltwave)
                    effects.append((iid, "face", [], True))
                continue
            exact = damage_effect(entry, kicked=True) == parsed  # no kicker that could have added damage
        amount, scope = parsed
        if unprotected_opps:
            face += each_opponent
        if scope == "each":
            hit = [
                target
                for target, card in theirs.items()
                if target not in contested and not _damage_protected(card, targeted=False)
            ]
            for target in hit:
                damage[target] += amount
            effects.append((iid, scope, hit, exact and len(hit) == len(theirs)))
            continue
        targets = [target for target in entry.get("targeting") or [] if target is not None]
        hit = [
            target
            for target in targets
            if target in theirs
            and target not in contested
            and not _damage_protected(theirs[target], targeted=True)
        ]
        for target in hit:
            damage[target] += amount
        at_face = [target for target in targets if target in opponents]
        if scope == "any":
            face += amount * sum(1 for target in at_face if target in unprotected_opps)
        whole = exact and bool(targets) and len(hit) + len(at_face) == len(targets)
        effects.append((iid, scope, hit, whole))
    doomed = frozenset(
        target for target, amount in damage.items() if damage_would_kill(theirs[target], amount) is True
    )
    settled = frozenset(
        iid for iid, _scope, hit, whole in effects if whole and all(target in doomed for target in hit)
    )
    return StackDamage(doomed, face, settled, dict(damage))


def _damage_protected(card: dict, *, targeted: bool) -> bool:
    """Conservatively omit damage whose visible protection we cannot resolve.

    Protection can prevent damage as well as targeting. Without a complete
    source/color model, do not credit even conditional protection as a kill.
    Untargeted damage still gets through hexproof/shroud.
    """
    keywords = " ".join(str(k).lower() for k in card.get("keywords") or ())
    if "protection" in keywords:
        return True
    if targeted and any(has_combat_keyword(card, k) for k in ("hexproof", "shroud")):
        return True
    rec = _record_for(card)
    if rec is not None:
        rec_kw = " ".join(str(k).lower() for k in rec.body.keywords)
        if "protection" in rec_kw:
            return True
        if targeted and any(w in rec_kw for w in ("hexproof", "shroud")):
            return True
        unknown_txt = " ".join(
            str(getattr(e.effect, "text", "") or "").lower()
            for e in rec.effects
            if getattr(e.effect, "effect_type", "") == "Unknown"
        )
        return "protection" in unknown_txt or (
            targeted and any(w in unknown_txt for w in ("hexproof", "shroud"))
        )
    text = _plain_text(card).lower()
    return "protection" in text


def doomed_by_our_stack(state: dict, *, exclude: Any = None) -> frozenset:
    """Instance ids of their creatures our own spells on the stack kill (:func:`our_stack_damage`)."""
    try:
        return our_stack_damage(state, exclude=exclude).doomed
    except Exception as error:  # a reading aid: never break a decision on it
        logger.debug("stack damage not read: %s", error)
        return frozenset()


def creature_state_facts(creature: dict, *, mine: bool) -> dict[str, Any]:
    """A battlefield creature's current P/T, tapped state, marked damage and the damage that kills it.

    2026-10-19 08:08:10 (match a74bbc90): two Virulent Emissary targets were
    offered as bare names; Lightning Strike hit the one tapped from attacking
    "to clear the ground blocker", and the untapped copy blocked Hired Claw.
    """
    facts: dict[str, Any] = {}
    power = creature.get("modified_power")
    power = power if type(power) is int else creature.get("power")
    toughness = creature.get("modified_toughness")
    toughness = toughness if type(toughness) is int else creature.get("toughness")
    if type(power) is int and type(toughness) is int:
        facts["pt"] = f"{power}/{toughness}"
    if creature.get("is_attacking"):
        tapped_note = ", tapped from attacking" if creature.get("is_tapped") else ""
        is_blocked = creature.get("is_blocked")
        if is_blocked is False:
            facts["status"] = f"attacking now (unblocked{tapped_note})"
        elif is_blocked is True:
            facts["status"] = f"attacking now (blocked{tapped_note})"
        else:
            facts["status"] = (
                "attacking now (tapped from attacking)" if creature.get("is_tapped") else "attacking now"
            )
    elif creature.get("is_blocking"):
        facts["status"] = "blocking now"
    elif creature.get("is_tapped"):
        facts["status"] = (
            "tapped: can't attack or block until your next untap"
            if mine
            else "tapped: can't block until their next untap"
        )
    else:
        facts["status"] = "untapped"
    damage = creature.get("damage") if type(creature.get("damage")) is int else 0
    if damage > 0:
        facts["marked_damage"] = damage
    dies_to = lethal_damage(creature)
    if dies_to is not None:
        facts["dies_to_damage"] = dies_to
    elif type(toughness) is int:
        facts["dies_to_damage"] = "never (indestructible)"
    if not mine:
        engine = engine_fact(creature)
        if engine:
            facts["engine"] = engine
    return facts


def engine_fact(card: dict) -> str:
    """What one of their creatures does every turn beyond combat, from its own text: a drain
    ("2 damage to you whenever they sacrifice an artifact") and growth ("+1/+1 counter whenever
    they gain life"); "" without one. Ledger #132 (match 16ed84d0 T7: Iroh's Demonstration's
    4 damage went to The Sackville-Bagginses; Biotech Specialist's drain dealt 13 of our 20)."""
    try:
        from arenamcp.line_search_moves import counted_drain_engine, draw_growth, lifegain_growth
    except Exception:  # a reading aid: never break a decision on it
        return ""

    def theirs(event: str) -> str:
        return re.sub(r"\byour\b", "their", re.sub(r"\byou\b", "they", event))

    parts = [
        f"{amount} damage to you {theirs(event)}"
        if not kind
        else f"{amount if amount > 1 else ''}X damage to you {theirs(event)} (X = the {kind}s they control)"
        for amount, event, kind in counted_drain_engine(card)
    ]
    own, _loyal, team, first = lifegain_growth(card)
    when = "whenever they gain life" + (" (once a turn)" if first else "")
    if own:
        parts.append(f"+{own}/+{own} counter {when}")
    parts += [f"+{n}/+{n} counter on each {kind} they control {when}" for kind, n in team]
    each, second = draw_growth(card)
    if each:
        parts.append(f"+{each}/+{each} counter whenever they draw a card")
    if second:
        parts.append(f"+{second}/+{second} counter on their second card drawn each turn")
    return "; ".join(parts)


def planeswalker_state_facts(walker: dict) -> dict[str, Any]:
    """A battlefield planeswalker's loyalty, and the damage that kills it (all of its loyalty).

    #130 (2026-10-19, match 3e545401): target options carried facts for
    creatures only, so Ajani Resolute at loyalty 1 was offered as a bare name.
    Damage to a planeswalker removes that many loyalty counters; at 0 it dies.
    A creature that is also a planeswalker dies to the smaller of the two.
    Unknown loyalty says nothing.
    """
    from arenamcp.combat_strategy import loyalty

    remaining = loyalty(walker)
    if remaining is None:
        return {}
    facts: dict[str, Any] = {"loyalty": remaining, "dies_to_damage": max(0, remaining)}
    creature = lethal_damage(walker) if "creature" in str(walker.get("type_line") or "").lower() else None
    if creature is not None:
        facts["dies_to_damage"] = min(facts["dies_to_damage"], creature)
    return facts


# Its own "when this dies" ability: "When this creature dies, ...", "When Callous Inspector dies, ...".
_OWN_DEATH_TRIGGER = re.compile(
    r"^when(?:ever)? (?P<who>this creature|this permanent|this token|this|it|~|cardname|[^,.]+?) "
    r"(?:dies|is put into a graveyard from the battlefield),\s*(?P<effect>.+)$"
)
# What a death trigger gives its controller (an effect only on them, like "deals 1 damage to you",
# gives nothing).
_DEATH_BENEFIT = re.compile(
    r"\b(?:create|creates|investigate|draws?|return|returns|search|scry|surveil|amass|proliferate"
    r"|connive|mill)\b"
    r"|\byou gain \d+ life\b|\bput (?:a|an|one|two|three|\w+) [^.]*?counters? on\b"
    r"|\bdeals? (?:\d+|x) damage to (?:any target|target|each (?:opponent|other creature|creature)"
    r"|that player|defending player)\b"
    r"|\b(?:each opponent|target opponent|target player) (?:loses|discards|sacrifices)\b"
    r"|\b(?:destroy|exile|tap) target\b"
)
_DEATH_KEYWORDS = re.compile(r"\b(?:undying|persist|afterlife)\b")


def death_trigger_benefit(card: dict) -> str:
    """The card's own "when this dies" ability when it gives its controller something, else "".

    #126 (2026-10-19 13:14:15): the line search wanted Burst Lightning on a
    1/1 Callous Inspector ("When this creature dies, it deals 1 damage to
    you. Create a Clue token."); the model had sent it face because killing
    the Inspector "only feeds its death trigger and gives a Clue". The line
    search does not model death triggers, so its preference for that kill
    misses what the kill gives back. Reminder text is ignored; a trigger
    that only hurts its controller is no benefit.
    """
    from arenamcp.ability_synthesizer import (
        Bounce,
        CreateToken,
        Damage,
        Destroy,
        Draw,
        Exile,
        GainLife,
        PutCounters,
        ReturnFromGraveyard,
    )

    rec = _record_for(card)
    if rec is not None:
        for kw in rec.body.keywords:
            if _DEATH_KEYWORDS.search(str(kw).lower()):
                return str(kw).lower()
        name_low = rec.name.lower()
        own_triggers = {
            "dies",
            "when this creature dies",
            "when this permanent dies",
            "when this token dies",
            "when it dies",
            *({f"when {name_low} dies", f"when {name_low.split(',')[0]} dies"} if name_low else ()),
        }
        has_unknown = False
        for entry in rec.effects:
            eff = entry.effect
            if getattr(eff, "effect_type", "") == "Unknown":
                has_unknown = True
            trig = str(entry.trigger or "").strip().lower()
            if trig not in own_triggers:
                continue
            if isinstance(
                eff, (CreateToken, Draw, GainLife, PutCounters, ReturnFromGraveyard, Destroy, Exile, Bounce)
            ):
                return f"{trig}: {getattr(eff, 'effect_type', 'effect')}"
            if isinstance(eff, Damage) and str(eff.target or "").strip().lower() not in (
                "you",
                "its controller",
                "that player",
            ):
                return f"{trig}: damage {eff.target}"
            if getattr(eff, "effect_type", "") == "Unknown" and _DEATH_BENEFIT.search(
                str(getattr(eff, "text", "") or "").lower()
            ):
                return str(eff.text).lower()
        if not has_unknown:
            return ""
    text = re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")).lower()
    text = re.sub(r"\([^()]*\)", "", text)
    name = str(card.get("name") or "").lower()
    for line in text.splitlines():
        line = line.strip()
        if _DEATH_KEYWORDS.search(line):
            return line
        found = _OWN_DEATH_TRIGGER.match(line)
        if found is None:
            continue
        who = found.group("who")
        if who not in ("this creature", "this permanent", "this token", "this", "it", "~", "cardname") and (
            not name or who not in (name, name.split(",")[0])
        ):
            continue  # "When enchanted creature dies", "When another creature dies": not its own
        if _DEATH_BENEFIT.search(found.group("effect")):
            return line
    return ""


def damage_removal_kills_nothing(card: dict, state: dict) -> str:
    """Withhold fixed-damage removal when no opposing target would die.

    2026-10-05 Arena Direct: Wrath of the Bloodmane (4 damage) was cast at a
    5/5 Uldaros Theorix; it survived and its flying damage was lethal next turn.
    """
    parsed = fixed_damage_removal(card)
    type_line = str(card.get("type_line") or "").lower()
    local_seat = _local_seat(state)
    if not parsed or local_seat is None or not any(kind in type_line for kind in ("instant", "sorcery")):
        return ""
    damage, hits_walkers = parsed
    opposing = [
        permanent
        for permanent in state.get("battlefield", []) or []
        if (permanent.get("controller_seat_id") or permanent.get("owner_seat_id")) != local_seat
    ]
    if hits_walkers and any("planeswalker" in str(p.get("type_line") or "").lower() for p in opposing):
        return ""
    creatures = [p for p in opposing if "creature" in str(p.get("type_line") or "").lower()]
    if not creatures or any(damage_would_kill(creature, damage) is not False for creature in creatures):
        return ""
    toughness = sorted(creature["toughness"] for creature in creatures)
    return f"{damage} damage kills no opposing creature (toughness {toughness})"


def _face_damage_available(card: dict, state: dict, targets: set[str]) -> bool:
    """Only confirmed restrictions can rule out player damage in a no-value veto."""
    from arenamcp.combat_protection import damage_to_player_prevented
    from arenamcp.player_protection import player_protected_from_source

    opponent = _opponent_seat(state)
    if opponent is None:
        return True
    if "each opponent" in targets:
        return not damage_to_player_prevented(state, opponent, card, confirmed_only=True)
    if player_protected_from_source(state, opponent, card, confirmed_only=True):
        return False  # Protection still prohibits targeting if damage can't be prevented.
    if any(
        p.get("seat_id") == opponent and _is_untargetable_by_opponent(p) for p in state.get("players") or []
    ):
        return False
    # A conditional grant or a reminder about hexproof is not evidence it is active.
    return not any(
        (p.get("controller_seat_id") or p.get("owner_seat_id")) == opponent
        and not p.get("is_phased_out")
        and not _permanent_lost_all_abilities(p)
        and re.search(
            r"(?im)^\s*you have (?:hexproof|shroud)\.?\s*$", _clean_text_no_parens(p.get("oracle_text"))
        )
        for p in state.get("battlefield") or []
    )


def card_facts_removal_reason(card: dict, state: dict, metadata: dict) -> str:
    """A2: bounded, record-backed no-value removal; unknown effects never veto.

    recorded game evoked a damage-only creature at a surviving flyer,
    incorrectly expecting the body to remain. The offered alternative cost,
    not the card name or its presence in the hand, selects the lifecycle.
    """
    from arenamcp.ability_synthesizer import Damage, Destroy, Exile

    record = _record_for(card, state)
    if record is None:
        return ""
    permanent = not any(t in str(card.get("type_line", "")).lower() for t in ("instant", "sorcery"))
    alternative = str(metadata.get("alternativeCostText") or "").strip().casefold()
    if permanent:
        # No body is lost on a hard cast. Unknown alternative modes also keep
        # the play; never infer evoke from a zero mana cost alone.
        modes = [
            m
            for m in record.modes
            if isinstance(m.name, str) and m.name and alternative.startswith(m.name.casefold() + "—")
        ]
        if len(modes) != 1 or modes[0].stays_on_battlefield is not False:
            return ""
    elif alternative:
        return ""  # unsupported alternate spell lifecycle
    entries = record.effects
    if not entries or any(
        e.conditions
        or not isinstance(e.trigger, str)
        or e.trigger.upper()
        not in ("", "CAST", "ETB", "ENTERS_THE_BATTLEFIELD", "ENTERS_THE_BATTLEFIELD_OR_EVOKE")
        for e in entries
    ):
        return ""
    # Do not erase card flow, tokens, life gain, death/reanimation value or
    # unknown clauses merely because the same record also contains damage.
    if any(not isinstance(e.effect, (Damage, Destroy, Exile)) for e in entries):
        return ""
    if record.mana or death_trigger_benefit(card) or state.get("stack"):
        return ""
    local = _local_seat(state)
    if local is None:
        return ""
    for permanent_card in state.get("battlefield", []) or []:
        text = str(permanent_card.get("oracle_text") or "").lower()
        # Replacement/prevention/reflection effects may apply globally, even
        # from an opponent's permanent. Do not certify a printed damage total
        # as harmless in their presence; leave those interactions unevaluated.
        if re.search(r"\bdamage\b", text):
            return ""
        if (permanent_card.get("controller_seat_id") or permanent_card.get("owner_seat_id")) != local:
            continue
        # A triggered/static engine can make the cast, entry, damage or death
        # valuable independently. A safety veto requires absence of such value.
        if re.search(
            r"whenever|when (?:a|another|one or more|you)|damage|deathtouch|lifelink|(?:return|sacrifice|exile)[^.]*creature",
            text,
        ):
            return ""
    if (
        any(str(k).lower() in ("lifelink", "deathtouch") for k in record.body.keywords)
        or has_combat_keyword(card, "lifelink")
        or has_combat_keyword(card, "deathtouch")
    ):
        return ""
    damages = [e.effect for e in entries if isinstance(e.effect, Damage)]
    if not damages:
        # Reuse the established mandatory-target guard without loosening its
        # optional/target/type exceptions. Mixed removal effects remain unknown.
        if len(entries) != 1:
            return ""
        effect = entries[0].effect
        if not isinstance(effect.target, str):
            return ""
        target = effect.target.strip().lower()
        if target not in (
            "creature",
            "target creature",
            "artifact",
            "target artifact",
            "enchantment",
            "target enchantment",
            "planeswalker",
            "target planeswalker",
        ):
            return ""
        verb = "Destroy" if isinstance(effect, Destroy) else "Exile"
        pseudo = {
            **card,
            "type_line": "Sorcery",
            "oracle_text": f"{verb} target {target.removeprefix('target ')}.",
        }
        return (
            "record-backed mandatory removal has no opposing target"
            if removal_lacks_opponent_target(pseudo, state)
            else ""
        )
    if len(damages) != len(entries):
        return ""
    allowed = {
        "target creature",
        "target creature or planeswalker",
        "any target",
        "target player",
        "target opponent",
        "each opponent",
        "divided among any number of target creatures and/or planeswalkers",
    }
    if any(
        type(e.amount) is not int
        or e.amount <= 0
        or not isinstance(e.target, str)
        or e.target.lower() not in allowed
        for e in damages
    ):
        return ""
    total = sum(e.amount for e in damages)  # optimistic combined damage: never understate a possible kill
    targets = {e.target.lower() for e in damages}
    if targets & {"any target", "target player", "target opponent", "each opponent"}:
        # Nonlethal burn still advances a race or combines with another spell.
        # Leave timing to the planner. If face is blocked, check other targets below.
        if _face_damage_available(card, state, targets):
            return ""
    opposing = [
        p
        for p in state.get("battlefield", []) or []
        if (p.get("controller_seat_id") or p.get("owner_seat_id")) != local
    ]
    if any(not p.get("type_line") for p in opposing):
        return ""
    if any(e.target.lower() == "any target" for e in damages) and any(
        "battle" in str(p.get("type_line", "")).lower() for p in opposing
    ):
        return ""
    hits_walkers = any(
        "planeswalker" in e.target.lower() or e.target.lower() == "any target" for e in damages
    )
    if hits_walkers and any("planeswalker" in str(p.get("type_line", "")).lower() for p in opposing):
        return ""
    hits_creatures = any("creature" in e.target.lower() or e.target.lower() == "any target" for e in damages)
    creatures = (
        [p for p in opposing if "creature" in str(p.get("type_line", "")).lower()] if hits_creatures else []
    )
    if any(damage_would_kill(p, total) is not False for p in creatures):
        return ""
    return f"record-backed {total} damage kills no opposing creature and leaves no permanent behind"


POWER_ONLY_DEBUFF = re.compile(r"\bgets? [-\u2212]\d+/[-\u2212]0\b", re.IGNORECASE)
_COUNTER_MODE = re.compile(r"^\W*counter target\b[^.]*\bspell\b", re.IGNORECASE)
_POWER_ONLY_MODE = re.compile(
    r"^target creature(?: an opponent controls| you don't control)? gets? [-\u2212]\d+/[-\u2212]0"
    r" until end of turn\.?$",
    re.IGNORECASE,
)


def _live_menu(state: dict) -> list[dict]:
    """The current request's legal actions."""
    from arenamcp.coaching_hooks import live_actions

    return [action for action in live_actions(state) if isinstance(action, dict)]


def menu_proves_empty_stack(state: dict) -> bool:
    """The live request offers a land play, which is legal only in a main phase with an empty stack.

    Snapshots can trail the request. 2026-10-06 13:52:06 (match 3da54de9 G1
    T10): Theoretical Necromancer was cast and resolved in one log batch; the
    coach fired "stack_spell_opponent" on a board still showing it on the
    stack while Arena's turn-10 request already offered Play:Island. Icy
    Reception was cast "to counter" it, the counter mode was gone, and its
    -5/-0 was spent in our own main phase.
    """
    return any(
        str(action.get("actionType") or "").removeprefix("ActionType_").startswith("Play")
        for action in _live_menu(state)
    )


def _is_spell(entry: dict) -> bool:
    kind = str(entry.get("object_kind") or "").upper()
    return kind != "ABILITY" and "ability" not in str(entry.get("type_line") or "").lower()


def opponent_spell_on_stack(state: dict) -> bool:
    """An opposing spell (not an ability) is on the stack in the current state."""
    if menu_proves_empty_stack(state):
        return False
    local_seat = _local_seat(state)
    return any(
        (entry.get("controller_seat_id") or entry.get("owner_seat_id")) not in (None, local_seat)
        and _is_spell(entry)
        for entry in state.get("stack", []) or []
    )


def power_debuff_has_combat_use(state: dict) -> bool:
    """A -N/-0 this turn can matter: we are in combat and an opposing creature attacks or blocks.

    Unknown phase falls back to the combat flags alone. A land play on the
    live menu means a main phase, whatever stale flags the snapshot holds.
    """
    if menu_proves_empty_stack(state):
        return False
    phase = str((state.get("turn") or {}).get("phase") or "")
    if phase and "combat" not in phase.lower():
        return False
    local_seat = _local_seat(state)
    return any(
        (creature.get("is_attacking") or creature.get("is_blocking"))
        and (
            local_seat is None
            or (creature.get("controller_seat_id") or creature.get("owner_seat_id")) != local_seat
        )
        for creature in state.get("battlefield", []) or []
    )


def power_only_debuff_wasted(card: dict, state: dict) -> str:
    """Withhold a spell whose only effects are -N/-0 (or a counter with nothing to counter) outside combat.

    2026-10-05 Premier Draft: Icy Reception's "-5/-0 until end of turn" was
    cast in main phase 1 "to kill" Carnivorous Cultivator. Power-only
    shrinking never kills, and nothing attacked that turn. 2026-10-06: the
    counter mode needs an opposing spell on the stack NOW (see
    ``menu_proves_empty_stack``), not in a snapshot that trails the request.
    """
    from arenamcp.ability_synthesizer import CounterSpell, Pump

    def _evaluate_power_debuff(has_counter: bool) -> str:
        if has_counter and opponent_spell_on_stack(state):
            return ""
        if power_debuff_has_combat_use(state):
            return ""
        if has_counter and menu_proves_empty_stack(state):
            return (
                "the stack is empty (a land play is on offer), so there is nothing to counter, and -N/-0 "
                "outside combat never kills; hold it until a spell is cast or creatures attack or block"
            )
        return "-N/-0 only shrinks power for this turn's combat (it never kills); hold it until creatures attack or block"

    type_line = str(card.get("type_line") or "").lower()
    raw_oracle = str(card.get("oracle_text") or "")
    rec = _record_for(card, state)
    if (
        rec is not None
        and not _record_has_unknown_effect(rec)
        and "next turn" not in raw_oracle.lower()
        and any(kind in str(rec.type_line or "").lower() for kind in ("instant", "sorcery"))
    ):
        counters = [
            e
            for e in rec.effects
            if isinstance(e.effect, CounterSpell) and "spell" in str(e.effect.target or "").lower()
        ]
        others = [e for e in rec.effects if e not in counters]
        if not others or any(
            e.conditions or not isinstance(e.effect, Pump) or e.effect.power >= 0 or e.effect.toughness != 0
            for e in others
        ):
            return ""
        return _evaluate_power_debuff(bool(counters))

    text = re.sub(r"<[^>]*>", "", raw_oracle)
    if not any(kind in type_line for kind in ("instant", "sorcery")) or not POWER_ONLY_DEBUFF.search(text):
        return ""
    effects = []
    for line in re.split(r"\n|•", text):
        line = line.strip(" \t-—")
        if line and line not in effects and not re.match(r"^choose (?:one|two|up to)", line, re.IGNORECASE):
            effects.append(line)
    counters = [line for line in effects if _COUNTER_MODE.search(line)]
    others = [line for line in effects if line not in counters]
    if not others or any(not _POWER_ONLY_MODE.match(line) for line in others):
        return ""  # another effect (draw, damage, a second clause) may be the point
    return _evaluate_power_debuff(bool(counters))


def power_only_mode_label(label: str) -> bool:
    """A casting-time mode label ("Mode 2: Target creature gets -5/-0 until end of turn.") that only shrinks power."""
    text = re.sub(r"<[^>]*>", "", str(label or "")).strip()
    text = re.sub(r"^(?:mode \d+|modal)\s*:\s*", "", text, flags=re.IGNORECASE)
    return bool(_POWER_ONLY_MODE.match(text))


# --- temporary -X/-Y shrinks and discard-for-effect ---------------------------
#
# 2026-10-07 18:33 (recorded game, Pick-Two FRA, our T16 at 3 life vs 34):
# with "Cast Proft, Sinister Mastermind [OK]" (threshold live, a 5/5 menace)
# on the menu, the model cast Void Extrapolator first, then — Proft's cast gone
# while our own spell sat on the stack — activated "{B}, Discard this card:
# Target creature gets -3/-1 until end of turn" "to kill" Hallway Heckler
# (a 2/3: -1/2, alive), and aimed it at the 6/4 Apex Witchstalker "to remove
# the crackback threat". The shrink wore off at our end step, before their
# attack; the castable 5/5 was thrown away for nothing.

_TEMP_SHRINK = re.compile(
    r"^(?:up to one |another )?target creature(?: an opponent controls| you don['’]t control)? gets? "
    r"[-−](?P<p>\d+)/[-−](?P<t>\d+) until end of turn\.?$",
    re.IGNORECASE,
)
_DISCARD_COST = re.compile(r"\bdiscard (?:this card|~|cardname)\b", re.IGNORECASE)
_SORCERY_SPEED = re.compile(r"\bactivate only as a sorcery\b", re.IGNORECASE)
_KILL_CLAIM = re.compile(r"\b(?:kill\w*|finish\w* off|destroy\w*|dies|die)\b", re.IGNORECASE)


def _rules_lines(text: Any) -> list[str]:
    """Rules lines with Arena's tags removed and its repeated formatting variants collapsed."""
    lines: list[str] = []
    for raw in re.sub(r"<[^>]*>", "", str(text or "")).splitlines():
        line = " ".join(raw.split())
        if line and line not in lines:
            lines.append(line)
    return lines


def _activated_abilities(card: dict) -> list[tuple[str, str]]:
    """(cost, effect) of each non-mana activated ability line of the card's rules text."""
    found = []
    for line in _rules_lines(card.get("oracle_text")):
        if ":" not in line or re.search(r":\s*add\b", line, re.IGNORECASE):
            continue
        cost, effect = line.split(":", 1)
        found.append((cost.strip(), effect.strip()))
    return found


def _offered_ability(card: dict, metadata: dict | None) -> tuple[str, str]:
    """(cost, effect) of the activation on offer: the menu's ability text, else the card's only one."""
    ability = str((metadata or {}).get("ability_text") or "").strip()
    if ability:
        cost, _, effect = ability.partition(":") if ":" in ability else ("", "", ability)
        return cost.strip(), effect.strip()
    abilities = _activated_abilities(card)
    return abilities[0] if len(abilities) == 1 else ("", "")


def empty_team_activation(option, state: dict) -> bool:
    """A pure team enhancement has no recipients. Keep uncertain boards and other costs/effects."""
    meta = option.meta or {}
    if meta.get("actionType") != "ActionType_Activate" or "battlefield" not in state:
        return False
    card = find_source(state, meta)
    if not card:
        return False
    # The label contains the resolved ability, including for multi-ability sources.
    selected = re.search(r"\[([^\[\]]+)\]$", option.label or "")
    cost, effect = _offered_ability(
        card, {**meta, "ability_text": meta.get("ability_text") or (selected[1] if selected else "")}
    )
    if not re.fullmatch(r"(?:\s*\{o?(?:[WUBRGCT]|\d+)\}\s*,?)+", cost, re.I):
        return False
    if not re.fullmatch(
        r"(?:put (?:a|one|two|three|\d+) \+\d+/\+\d+ counters? on each creature you control"
        r"|creatures you control get \+\d+/\+\d+ until end of turn)\.?",
        effect,
        re.I,
    ):
        return False
    local = _local_seat(state)
    if local is None:
        return False
    for permanent in state["battlefield"]:
        if not (permanent.get("type_line") or permanent.get("card_types")):
            return False
        if is_creature_now(permanent) and (
            permanent.get("controller_seat_id") or permanent.get("owner_seat_id")
        ) in (local, None):
            return False
        # Paying the tap cost or activating can itself trigger another permanent.
        if re.search(
            r"\bwhen(?:ever)? [^.\n]*(?:becomes? tapped|you (?:tap|activate))",
            permanent.get("oracle_text") or "",
            re.I,
        ):
            return False
    return True


_MANA_ONLY_COST_RE = re.compile(
    r"(?:\{(?:\d+|[WUBRGCSX]|(?:2|[WUBRG])/[WUBRG])\})+",
    re.IGNORECASE,
)
_NON_STAT_EFFECT_RE = re.compile(
    r"\b(?:target|another|each|gains?|has|have|loses?|draw|scry|surveil|damage|token|exile|"
    r"destroy|sacrifice|tap|untap|mill|discard|return|search|copy|life|flying|trample|"
    r"first strike|double strike|deathtouch|lifelink|menace|haste|vigilance|hexproof|"
    r"indestructible|reach|shroud|and|then)\b",
    re.IGNORECASE,
)
_POWER_DIES_RE = re.compile(
    r"\bdie[sd]?\b[^.\n]*\bpower\b|\bpower\b[^.\n]*\bdie[sd]?\b|\bequal to (?:its|that creature's) power\b",
    re.IGNORECASE,
)
_SELF_WORD_COUNTS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3}


def _mana_only_activation_cost(cost: str) -> str | None:
    """Normalized mana cost string when ``cost`` spends only mana (>0 or {X}), else None."""
    norm = _normalize_mana_symbols(re.sub(r"<[^>]*>", "", str(cost or ""))).strip()
    cleaned = re.sub(r"[\s,]+", "", norm)
    if not cleaned or cleaned == "{0}":
        return None
    if not _MANA_ONLY_COST_RE.fullmatch(cleaned):
        return None
    return cleaned


def _pure_self_stat_pump_delta(effect: str, card_name: str = "") -> tuple[int, int] | None:
    """(dp, dt) when ``effect`` solely buffs this permanent's power/toughness, else None."""
    text = re.sub(r"\([^)]*\)", " ", re.sub(r"<[^>]*>", "", str(effect or "")))
    text = " ".join(text.split())
    if not text or _SORCERY_SPEED.search(text):
        return None
    sentences = [s.strip(" .") for s in text.split(".") if s.strip(" .")]
    main_clauses = [
        s
        for s in sentences
        if not re.match(r"^(?:activate only|do this only|play this ability only)\b", s, re.I)
    ]
    if len(main_clauses) != 1:
        return None
    main = main_clauses[0]
    if _NON_STAT_EFFECT_RE.search(main):
        return None
    name_alt = f"|{re.escape(card_name.strip())}" if card_name and card_name.strip() else ""
    self_subj = (
        rf"(?:this(?:\s+(?:creature|permanent|token|(?!spell\b|player\b|turn\b|ability\b|card\b)[a-z]+))?"
        rf"|~|cardname{name_alt})"
    )
    eot = re.fullmatch(rf"{self_subj} gets? \+(?P<dp>\d+)/\+(?P<dt>\d+) until end of turn", main, re.I)
    if eot:
        dp, dt = int(eot.group("dp")), int(eot.group("dt"))
        return (dp, dt) if (dp > 0 or dt > 0) else None
    ctr = re.fullmatch(rf"put (?P<n>a|an|one|two|three|\d+) \+1/\+1 counters? on {self_subj}", main, re.I)
    if ctr:
        token = ctr.group("n").lower()
        count = _SELF_WORD_COUNTS.get(token) if token in _SELF_WORD_COUNTS else int(token)
        return (count, count) if count > 0 else None
    return None


def _stack_targets_set(entry: dict) -> set[int]:
    raw = entry.get("targeting") or entry.get("target_ids") or ()
    out: set[int] = set()
    for val in raw:
        try:
            out.add(int(val))
        except (TypeError, ValueError):
            continue
    return out


def _safe_int(val: Any) -> int | None:
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _stack_removal_threatens_card(card: dict, state: dict) -> tuple[bool, bool]:
    """Return ``(targeted_or_swept, guaranteed_lethal_or_hard_removal)`` from opposing stack entries."""
    local = _local_seat(state)
    card_iid = _safe_int(card.get("instance_id"))
    if local is None or card_iid is None:
        return False, False
    stack = [s for s in state.get("stack") or [] if isinstance(s, dict)]
    if not stack:
        return False, False
    indestructible = has_combat_keyword(card, "indestructible")
    any_threat = False
    lethal_or_hard = False
    for entry in stack:
        if (entry.get("controller_seat_id") or entry.get("owner_seat_id")) == local:
            continue
        targets = _stack_targets_set(entry)
        entry_iid = _safe_int(entry.get("instance_id"))
        contested = any(
            other is not entry
            and (other.get("controller_seat_id") or other.get("owner_seat_id")) == local
            and (
                card_iid in _stack_targets_set(other)
                or (entry_iid is not None and entry_iid in _stack_targets_set(other))
            )
            for other in stack
        )
        txt = re.sub(r"<[^>]*>", "", str(entry.get("oracle_text") or ""))
        mass_destroy = bool(re.search(r"\bdestroy all creatures\b", txt, re.IGNORECASE))
        mass_exile = bool(re.search(r"\bexile all creatures\b", txt, re.IGNORECASE))
        parsed = damage_effect(entry, state, kicked=False)
        direct_target = card_iid in targets
        swept = parsed is not None and parsed[1] == "each"
        if not (direct_target or mass_destroy or mass_exile or swept):
            continue
        any_threat = True
        if contested or re.search(r"\bpower\b", txt, re.IGNORECASE):
            continue
        if mass_exile or (mass_destroy and not indestructible):
            lethal_or_hard = True
            continue
        if parsed is not None:
            dmg, scope = parsed
            if direct_target or (scope == "each" and not _damage_protected(card, targeted=False)):
                req = lethal_damage(card)
                if req is not None and dmg >= req:
                    lethal_or_hard = True
                    continue
        if direct_target:
            if re.search(r"\bexile target\b", txt, re.IGNORECASE) or re.search(
                r"\breturn target\b[^.\n]*\bto (?:its|their) owner['\u2019]s (?:hand|library)\b",
                txt,
                re.IGNORECASE,
            ):
                lethal_or_hard = True
                continue
            if not indestructible and re.search(r"\bdestroy target\b", txt, re.IGNORECASE):
                lethal_or_hard = True
                continue
            shrink = temporary_shrink(_cast_effects(entry))
            if shrink is not None:
                chk_card = (
                    {**card, "toughness": card["modified_toughness"]}
                    if type(card.get("modified_toughness")) is int
                    else card
                )
                if shrink_would_kill(chk_card, shrink[1]) is True:
                    lethal_or_hard = True
    return any_threat, lethal_or_hard


def pre_block_pump_hold(option: Any, card: dict, state: dict) -> str:
    """Wait until Declare Blockers before activating a mana-only pure self-pump in Declare Attackers."""
    from arenamcp.decision_memory import _TURN_STEPS, turn_window

    if not isinstance(state, dict) or not isinstance(card, dict):
        return ""
    meta = getattr(option, "meta", None) or {}
    if meta.get("actionType") != "ActionType_Activate" or getattr(option, "payable", None) is False:
        return ""
    if turn_window(state) != _TURN_STEPS.index("declareattack"):
        return ""
    local = _local_seat(state)
    our_turn = local is not None and (state.get("turn") or {}).get("active_player") == local
    if not (card.get("is_attacking") or (not our_turn and is_creature_now(card))):
        return ""
    if local is not None:
        player = next(
            (p for p in state.get("players") or [] if isinstance(p, dict) and p.get("seat_id") == local),
            None,
        )
        pool = (player or {}).get("mana_pool") or {}
        if isinstance(pool, dict) and any(type(v) is int and v > 0 for v in pool.values()):
            # Floating mana empties at end of Declare Attackers (CR 500.4); spend before it evaporates.
            return ""
    cost, effect = _offered_ability_from_option(card, option)
    if not _mana_only_activation_cost(cost):
        return ""
    delta = _pure_self_stat_pump_delta(effect, str(card.get("name") or ""))
    if delta is None:
        return ""
    if delta[1] > 0 and _stack_removal_threatens_card(card, state)[0]:
        return ""
    name = str(card.get("name") or "creature")
    return f"wait until Declare Blockers before activating {name}'s mana-only pump"


def _blockers_for_attacker(card: dict, state: dict) -> list[dict]:
    """Return known blocking creatures for ``card``, failing closed when multi-attacker blocks are unmapped."""
    card_iid = _safe_int(card.get("instance_id"))
    if card_iid is None:
        return []
    opp_creatures = _opposing_creatures(state)
    opp_by_id: dict[int, dict] = {}
    for perm in opp_creatures:
        if (pid := _safe_int(perm.get("instance_id"))) is not None:
            opp_by_id[pid] = perm

    raw_ids = card.get("blocked_by_ids")
    if raw_ids:
        assigned = []
        for bid in raw_ids:
            bid_int = _safe_int(bid)
            blk = opp_by_id.get(bid_int) if bid_int is not None else None
            if blk is None:
                return []
            assigned.append(blk)
        return assigned

    block_info = state.get("block_info")
    if isinstance(block_info, dict) and block_info:
        attacker_val = block_info.get(str(card_iid))
        if attacker_val is None:
            attacker_val = block_info.get(card_iid)
        if isinstance(attacker_val, (list, tuple)) and attacker_val:
            assigned = []
            for bid in attacker_val:
                bid_int = _safe_int(bid)
                blk = opp_by_id.get(bid_int) if bid_int is not None else None
                if blk is None:
                    return []
                assigned.append(blk)
            return assigned
        # Windows Plugin.GameState.cs keys block_info as blocker_id -> [attacker_ids].
        if any(_safe_int(k) in opp_by_id for k in block_info):
            assigned = []
            for k, vals in block_info.items():
                bid = _safe_int(k)
                if bid in opp_by_id and isinstance(vals, (list, tuple)):
                    if card_iid in {_safe_int(v) for v in vals}:
                        assigned.append(opp_by_id[bid])
            return assigned
        return []

    local = _local_seat(state)
    possible_blocked_attackers = sum(
        1
        for perm in state.get("battlefield") or []
        if isinstance(perm, dict)
        and local is not None
        and (perm.get("controller_seat_id") or perm.get("owner_seat_id")) == local
        and perm.get("is_attacking")
        and perm.get("is_blocked") is not False
    )
    if possible_blocked_attackers != 1:
        return []
    return [b for b in opp_creatures if b.get("is_blocking")]


def _unbounded_combat_mana(state: dict, ours: list[dict], *, main_phase: bool) -> bool:
    """True when our battlefield has non-land mana sources or multi-mana lands not safely bounded."""
    for perm in ours:
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        text = re.sub(r"<[^>]*>", "", str(perm.get("oracle_text") or ""))
        if re.search(r"\bactivated abilities\b[^.\n]*\bcost\b[^.\n]*\bless\b", text, re.I):
            return True
        if main_phase or perm.get("is_tapped"):
            continue
        types = " ".join(str(t) for t in (perm.get("card_types") or perm.get("types") or [])).lower()
        types += " " + str(perm.get("type_line") or "").lower()
        is_land = "land" in types
        if not is_land and (": add" in text.lower() or "treasure" in types):
            return True
        if (
            is_land
            and text
            and (
                re.search(
                    r"\b(?:for each|twice|additional)\b|\badd (?:two|three|four|five|\d+) mana\b",
                    text,
                    re.I,
                )
                or (len(re.findall(r"\{[WUBRGCM\d]+\}", text, re.I)) > 1 and " or " not in text.lower())
            )
        ):
            return True
    return False


def _combat_mana_available(state: dict, local: int | None, *, main_phase: bool) -> int | None:
    from arenamcp.decision_memory import mana_available

    have = mana_available(state)
    if type(have) is not int:
        return None
    if not main_phase and local is not None:
        player = next(
            (p for p in state.get("players") or [] if isinstance(p, dict) and p.get("seat_id") == local),
            None,
        )
        pool = (player or {}).get("mana_pool") or {}
        if isinstance(pool, dict):
            have += sum(v for v in pool.values() if type(v) is int and v > 0)
    return have


def dead_power_pump_activation(option: Any, card: dict, state: dict) -> str:
    """Hold a pure +X/+0 mana-only pump that cannot save the creature or kill any blocker."""
    from arenamcp.decision_memory import _TURN_STEPS, turn_window

    if not isinstance(state, dict) or not isinstance(card, dict):
        return ""
    meta = getattr(option, "meta", None) or {}
    if meta.get("actionType") != "ActionType_Activate" or getattr(option, "payable", None) is False:
        return ""
    if not is_creature_now(card):
        return ""
    cost, effect = _offered_ability_from_option(card, option)
    mana_cost = _mana_only_activation_cost(cost)
    if not mana_cost:
        return ""
    delta = _pure_self_stat_pump_delta(effect, str(card.get("name") or ""))
    if delta is None:
        return ""
    dp, dt = delta
    if dp <= 0 or dt > 0:
        return ""
    if any(has_combat_keyword(card, kw) for kw in ("trample", "lifelink", "deathtouch")):
        return ""
    if _POWER_DIES_RE.search(str(card.get("oracle_text") or "")):
        return ""
    local = _local_seat(state)
    if local is None:
        return ""
    ours = [
        p
        for p in state.get("battlefield") or []
        if isinstance(p, dict) and (p.get("controller_seat_id") or p.get("owner_seat_id")) == local
    ]
    for perm in ours:
        if _POWER_DIES_RE.search(str(perm.get("oracle_text") or "")):
            return ""
    for held in state.get("hand") or []:
        if isinstance(held, dict) and re.search(
            r"\bequal to\b[^.\n]*\bpower\b", str(held.get("oracle_text") or ""), re.IGNORECASE
        ):
            return ""

    name = str(card.get("name") or "creature")
    if _stack_removal_threatens_card(card, state)[1]:
        return f"{name} faces lethal removal on stack; +{dp}/+0 cannot save it"

    if not (
        card.get("is_attacking")
        and card.get("is_blocked") is True
        and turn_window(state) == _TURN_STEPS.index("declareblock")
    ):
        return ""
    for perm in ours:
        ptxt = str(perm.get("oracle_text") or "").lower()
        if "combat damage" in ptxt and any(w in ptxt for w in ("twice", "double", "additional", "toughness")):
            return ""
    blockers = _blockers_for_attacker(card, state)
    if not blockers:
        return ""

    phase = str((state.get("turn") or {}).get("phase") or "").lower()
    main_phase = "main" in phase
    if "activate only once each turn" in effect.lower():
        max_acts = 1
    else:
        if "{x}" in mana_cost.lower():
            return ""
        per_cost = mana_cost_to_cmc(mana_cost)
        if per_cost <= 0 or _unbounded_combat_mana(state, ours, main_phase=main_phase):
            return ""
        have = _combat_mana_available(state, local, main_phase=main_phase)
        if have is None or have < per_cost:
            return ""
        max_acts = have // per_cost

    cur_power = card.get("modified_power") if type(card.get("modified_power")) is int else card.get("power")
    if type(cur_power) is not int:
        return ""
    has_ds = has_combat_keyword(card, "double strike")
    mult = 2 if has_ds else 1
    cur_first = max(0, cur_power)
    max_first = max(0, cur_power + dp * max_acts)
    cur_dmg = cur_first * mult
    max_dmg = max_first * mult

    rem_costs: list[int] = []
    for blk in blockers:
        if has_combat_keyword(blk, "indestructible"):
            continue
        req = lethal_damage(blk)
        if req is None:
            return ""
        rem_costs.append(req)
    rem_costs.sort()

    def _max_killed(budget: int) -> int:
        spent, kills = 0, 0
        for req in rem_costs:
            if spent + req <= budget:
                spent += req
                kills += 1
            else:
                break
        return kills

    if _max_killed(max_dmg) > _max_killed(cur_dmg):
        return ""
    if has_ds and _max_killed(max_first) > _max_killed(cur_first):
        # First-strike damage can kill a blocker before it deals regular combat damage back.
        return ""
    return f"{name} is blocked and +{dp}/+0 (up to +{dp * max_acts}/+0) kills no additional blocker"


def _cast_effects(card: dict) -> list[str]:
    """An instant's or sorcery's effects, one per line or mode (costs and 'choose one' headers aside)."""
    type_line = str(card.get("type_line") or "").lower()
    if not any(kind in type_line for kind in ("instant", "sorcery")):
        return []
    effects: list[str] = []
    for line in _rules_lines(card.get("oracle_text")):
        if ":" in line:
            continue
        for part in line.split("•"):
            part = part.strip(" \t-—")
            if part and not re.match(r"^choose (?:one|two|up to)", part, re.IGNORECASE):
                effects.append(part)
    return effects


def temporary_shrink(effects: list[str]) -> tuple[int, int] | None:
    """(power loss, toughness loss) when the whole effect is one 'target creature gets -X/-Y until end of turn'."""
    if len(effects) != 1:
        return None
    match = _TEMP_SHRINK.match(effects[0].strip())
    return (int(match.group("p")), int(match.group("t"))) if match else None


def shrink_would_kill(creature: dict, toughness_loss: int) -> bool | None:
    """True/False when the board proves it (marked damage counted); None when combat could still change it."""
    toughness = creature.get("toughness")
    if type(toughness) is not int:
        return None
    damage = creature.get("damage") if type(creature.get("damage")) is int else 0
    if toughness - damage <= toughness_loss:
        return True
    if (
        (creature.get("damaged_this_turn") and not damage)
        or creature.get("is_attacking")
        or creature.get("is_blocking")
    ):
        return None
    return False


def _opposing_creatures(state: dict) -> list[dict]:
    local_seat = _local_seat(state)
    return [
        permanent
        for permanent in state.get("battlefield", []) or []
        if local_seat is not None
        and (permanent.get("controller_seat_id") or permanent.get("owner_seat_id")) != local_seat
        and is_creature_now(permanent)
    ]


def kill_verdict(reach: tuple[str, int], creature: dict) -> bool | None:
    """Whether a ("shrink", Y) / ("damage", N) effect kills this creature; None when unproven."""
    kind, amount = reach
    if kind == "shrink":
        return shrink_would_kill(creature, amount)
    if kind == "damage":
        return damage_would_kill(creature, amount)
    return None


def play_kill_reach(card: dict, *, activation: bool, metadata: dict | None = None) -> tuple[str, int] | None:
    """("shrink", toughness loss) or ("damage", N) for a play whose whole effect is that one clause."""
    effects = [_offered_ability(card, metadata)[1]] if activation else _cast_effects(card)
    effects = [effect for effect in effects if effect]
    shrink = temporary_shrink(effects)
    if shrink is not None:
        return "shrink", shrink[1]
    if len(effects) == 1:
        parsed = fixed_damage_removal({"oracle_text": effects[0]})
        if parsed:
            return "damage", parsed[0]
    return None


def claim_kill_reach(
    card: dict, state: dict, *, activation: bool, metadata: dict | None = None
) -> tuple[str, int] | None:
    """:func:`play_kill_reach` plus "any target" and "each creature" damage, for checking a stated kill.

    Burn that can go face is no wasted card when it kills nothing, so the
    menu guards keep :func:`play_kill_reach`; a kill the reasoning claims is
    checked against every damage spell (:func:`damage_effect`).
    """
    reach = play_kill_reach(card, activation=activation, metadata=metadata)
    if reach is not None:
        return reach
    parsed = damage_effect(card, state, activation=activation, metadata=metadata)
    return ("damage", parsed[0]) if parsed else None


def named_burn_damage(reasoning: str, state: dict, played: dict) -> int:
    """Damage of the other burn spells in our hand that the reasoning names.

    "Strike the Marshal, then Burst finishes it" claims a kill for two spells
    together; the claim is checked against their sum, not the first spell's
    damage alone. Names count in full or by a word the played card's own name
    lacks ("Burst" for Burst Lightning beside Lightning Strike); another copy
    of the played card counts only when the reasoning explicitly names a
    second copy ("needs both Bursts", "two Bursts", "second Burst", #146) and
    our mana pays for both (review 2026-10-20: "double strike" beside Lightning
    Strike, or the card's name written twice, is no second copy).
    """

    def words(value: Any) -> list[str]:
        return re.findall(r"[a-z0-9']+", str(value or "").lower())

    text = f" {' '.join(words(reasoning))} "
    if not text.strip():
        return 0
    own_list = words(played.get("name"))
    own_words = set(own_list)
    own_stems = "|".join(re.escape(w) + "s?" for w in sorted(own_words, key=len, reverse=True) if len(w) >= 4)
    same_card_multi = bool(
        own_stems
        and re.search(
            rf"\b(?:both|two|2x?|second|2nd|another|other|pair of)(?:\s+(?:of|our|the|my))*?\s+"
            rf"(?:cop(?:y|ies)\s+of\s+(?:(?:our|the|my)\s+)?)?(?:{own_stems})\b",
            text,
        )
    )
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    on_stack = any(
        isinstance(s, dict) and set(words(s.get("name"))) == own_words for s in state.get("stack") or []
    )
    skip_unidentified_own = (
        played.get("instance_id") is None and not any(c is played for c in hand) and not on_stack
    )
    total = 0
    for card in hand:
        if card is played:
            continue
        if card.get("instance_id") is not None and card.get("instance_id") == played.get("instance_id"):
            continue
        name = words(card.get("name"))
        if not name:
            continue
        if set(name) == own_words:
            if skip_unidentified_own:
                skip_unidentified_own = False
                continue
            if not same_card_multi or not _copies_payable(card, state, 1 if on_stack else 2):
                continue
        else:
            distinct = [word for word in name if len(word) >= 4 and word not in own_words]
            if not (f" {' '.join(name)} " in text or any(f" {word} " in text for word in distinct)):
                continue
        parsed = damage_effect(card, state)
        if parsed and parsed[1] != "each":
            total += parsed[0]
    return total


def _copies_payable(card: dict, state: dict, copies: int) -> bool:
    """Our mana pays for ``copies`` casts of ``card`` (its printed cost); False when unknown."""
    cost = str(card.get("mana_cost") or "")
    if not cost:
        return False
    try:
        from arenamcp.ward import available_mana

        return available_mana(state) >= copies * mana_cost_to_cmc(cost)
    except Exception:
        return False


def _combat_in_progress(state: dict) -> bool:
    """Attackers or blockers are declared in the current combat, on either side."""
    if menu_proves_empty_stack(state):
        return False
    phase = str((state.get("turn") or {}).get("phase") or "")
    if phase and "combat" not in phase.lower():
        return False
    return any(
        creature.get("is_attacking") or creature.get("is_blocking")
        for creature in state.get("battlefield", []) or []
    )


def shrink_has_use_without_kill(state: dict) -> bool:
    """A survivor's -X/-Y still matters: their turn (their attackers and blockers), or our combat under way.

    On our own turn outside combat it expires at our end step, before their attack.
    """
    local_seat = _local_seat(state)
    turn = state.get("turn") or {}
    if local_seat is None or turn.get("active_player") != local_seat:
        return True
    return _combat_in_progress(state)


def _sorcery_speed_shrink_before_our_attack(state: dict, sorcery_speed: bool) -> bool:
    """A sorcery-speed shrink in our first main phase may be for this turn's attack: leave it to the model."""
    if not sorcery_speed:
        return False
    local_seat = _local_seat(state)
    turn = state.get("turn") or {}
    phase = str(turn.get("phase") or "").lower()
    if local_seat is None or turn.get("active_player") != local_seat or "main1" not in phase:
        return False
    turn_number = turn.get("turn_number")
    attackers = [
        creature
        for creature in state.get("battlefield", []) or []
        if (creature.get("controller_seat_id") or creature.get("owner_seat_id")) == local_seat
        and "creature" in str(creature.get("type_line") or "").lower()
        and not creature.get("is_tapped")
        and (creature.get("turn_entered_battlefield") != turn_number or has_combat_keyword(creature, "haste"))
    ]
    blockers = [creature for creature in _opposing_creatures(state) if not creature.get("is_tapped")]
    return bool(attackers and blockers)


def temporary_shrink_wasted(
    card: dict, state: dict, *, activation: bool = False, metadata: dict | None = None
) -> str:
    """Withhold a lone 'target creature gets -X/-Y until end of turn' that kills nothing when no combat can use it.

    On our own turn outside combat the effect wears off at our end step,
    before the opponent's attack (recorded game, above). On their turn
    it shrinks an attacker or blocker, and inside our combat a blocker, so
    those stay with the model. A -N/-0 never kills: the cast path has
    :func:`power_only_debuff_wasted`; an activation needs the same combat.
    """
    cost, effect = _offered_ability(card, metadata) if activation else ("", "")
    effects = [effect] if activation else _cast_effects(card)
    shrink = temporary_shrink([e for e in effects if e])
    if shrink is None:
        return ""
    power_loss, toughness_loss = shrink
    if toughness_loss == 0:
        if not activation or power_debuff_has_combat_use(state):
            return ""
        return "-N/-0 only shrinks power for this turn's combat (it never kills); hold it until creatures attack or block"
    opposing = _opposing_creatures(state)
    if any(shrink_would_kill(creature, toughness_loss) is not False for creature in opposing):
        return ""
    if shrink_has_use_without_kill(state):
        return ""
    sorcery_speed = (
        bool(_SORCERY_SPEED.search(effect))
        if activation
        else ("sorcery" in str(card.get("type_line") or "").lower())
    )
    if _sorcery_speed_shrink_before_our_attack(state, sorcery_speed):
        return ""
    survivors = sorted(
        creature["toughness"] for creature in opposing if type(creature.get("toughness")) is int
    )
    return (
        f"-{power_loss}/-{toughness_loss} until end of turn kills no opposing creature (toughness {survivors}) "
        "and wears off at our end step, before their turn; no combat this turn can use it"
    )


def _castable_now(state: dict, card: dict) -> bool:
    """Arena offers the card's cast now, or would once our own spell on the stack resolves."""
    instance_id = card.get("instance_id")
    for action in _live_menu(state):
        if (
            instance_id
            and action.get("instanceId") == instance_id
            and str(action.get("actionType") or "").removeprefix("ActionType_") == "Cast"
            and has_autotap_solution(action)
        ):
            return True
    local_seat = _local_seat(state)
    turn = state.get("turn") or {}
    if local_seat is None or turn.get("active_player") != local_seat:
        return False
    if "main" not in str(turn.get("phase") or "").lower():
        return False
    stack = state.get("stack") or []
    if not stack or any(
        (entry.get("controller_seat_id") or entry.get("owner_seat_id")) != local_seat for entry in stack
    ):
        return False
    cost = _normalize_mana_symbols(str(card.get("mana_cost") or ""))
    if not cost:
        return False
    return RulesEngine._can_afford(cost, RulesEngine._get_mana_pool(state, local_seat))


def _all_in(state: dict) -> bool:
    """board_assessment's verdict that no defensive line survives their next attack."""
    try:
        from arenamcp.board_assessment import assess

        assessment = assess(state)
    except Exception as exc:
        logger.debug("No board assessment for the discard guard: %s", exc)
        return False
    return bool(assessment is not None and assessment.all_in)


def castable_discard_for_minor_effect(card: dict, state: dict, metadata: dict | None = None) -> str:
    """Withhold discarding a card we can cast for a lone shrink or burn effect that kills nothing.

    Dead to their next attack whatever we do (board_assessment ``all_in``),
    the discard is left to the model.
    """
    cost, effect = _offered_ability(card, metadata)
    if not cost or not _DISCARD_COST.search(cost):
        return ""
    reach = play_kill_reach(card, activation=True, metadata=metadata)
    if reach is None:
        return ""
    if any(kill_verdict(reach, creature) is not False for creature in _opposing_creatures(state)):
        return ""
    if not _castable_now(state, card) or _all_in(state):
        return ""
    name = str(card.get("name") or "this card")
    return (
        f"{name} is castable now (or once our spell on the stack resolves); discarding it for "
        f"'{effect}' that kills nothing throws the card away"
    )


def _kill_claim_patterns(creature: dict) -> list[str]:
    """Regexes (on lowercased, space-normalised text) for a claim that ``creature`` dies."""
    full = str(creature.get("name") or "").lower().strip()
    short = full.split(",")[0].strip()
    last = short.split()[-1] if short else ""  # "the Heckler dies", "finish off the Witchstalker"
    names = [n for n in dict.fromkeys((full, short, last if len(last) >= 5 else "")) if len(n) >= 4]
    return [
        rf"\b(?:kill\w*|finish\w* off|destroy\w*)\s+(?:(?:the|their|that|a|an|its|his|her)\s+)?"
        rf"(?:[\w'’/+-]+\s+){{0,3}}"
        rf"(?:[\w'’/+-]+,\s+(?:the|their|that|its)\s+(?:[\w'’/+-]+\s+){{0,3}})?{re.escape(name)}\b"
        rf"|\b{re.escape(name)}\b[^.;]{{0,40}}\b(?:dies|die)\b"
        for name in names
    ]


def _kill_claim_spans(text: str, creature: dict) -> list[tuple[int, int]]:
    """Where ``text`` (lowercased, space-normalised) claims ``creature`` dies, negated clauses skipped."""
    spans: list[tuple[int, int]] = []
    for pattern in _kill_claim_patterns(creature):
        for match in re.finditer(pattern, text):
            if not _negated_claim(text, match.start()) and not _NEGATION.search(match.group(0)):
                spans.append(match.span())
        if spans:
            break
    return spans


def claimed_kills(reasoning: str, creatures: list[dict]) -> list[dict]:
    """The creatures a model's reasoning says die: "kills Hallway Heckler", "the Heckler dies".

    One appositive counts: "kills their only creature, the flying Dawnwing
    Marshal" (2026-10-19 09:01:42, match 41753907 T5). A negated claim does
    not ("Neither spell kills the 7/7 Gearhulk", "the Gearhulk won't die").
    """
    text = " ".join(str(reasoning or "").lower().split())
    if not text or not _KILL_CLAIM.search(text):
        return []
    return [
        creature
        for creature in creatures
        if _kill_claim_spans(text, creature) or _contextual_kill_spans(text, creature, creatures)
    ]


def _contextual_kill_spans(text: str, creature: dict, creatures: list[dict]) -> list[tuple[int, int]]:
    # A unique shortened name plus its exact P/T can identify a creature even
    # when the kill clause calls it "the 6/6 threat" (#84 Headliner/Hexhaven).
    # Bind both facts within one sentence; never guess between namesakes or
    # equal-sized opposing bodies, or across an unrelated earlier mention.
    words = str(creature.get("name") or "").lower().split()
    prefix = words[0] if words else ""
    power, toughness = creature.get("power"), creature.get("toughness")
    if len(prefix) < 5 or type(power) is not int or type(toughness) is not int:
        return []
    if sum(str(c.get("name") or "").lower().split()[0:1] == [prefix] for c in creatures) != 1:
        return []
    if sum(c.get("power") == power and c.get("toughness") == toughness for c in creatures) != 1:
        return []
    spans = []
    for sentence in re.finditer(r"[^.;!?]+", text):
        if not re.search(r"\b" + re.escape(prefix) + r"\b", sentence[0]):
            continue
        for claim in re.finditer(
            rf"\bkill\w*\s+(?:(?:the|their|that|a|an)\s+)?{power}/{toughness}\s+"
            rf"(?:{re.escape(prefix)}|creature|threat|blocker|engine)\b",
            sentence[0],
        ):
            if not _negated_claim(sentence[0], claim.start()) and not _NEGATION.search(claim[0]):
                spans.append((sentence.start() + claim.start(), sentence.start() + claim.end()))
    return spans


def strip_kill_claims(reasoning: str, creatures: list[dict]) -> str:
    """``reasoning`` without its claims that ``creatures`` die (ledger #86).

    "Casting Tectonic Hazard pings opponent and kills Konstrari Improviser while
    triggering Slickshot's +2/+0" keeps "Casting Tectonic Hazard pings opponent
    while triggering Slickshot's +2/+0". A "<name> dies" sentence goes whole.
    """
    text = " ".join(str(reasoning or "").split())
    lower = text.lower()
    spans = sorted(
        {
            span
            for creature in creatures
            for span in _kill_claim_spans(lower, creature)
            + _contextual_kill_spans(lower, creature, creatures)
        },
        reverse=True,
    )
    limit = len(text)
    for start, end in spans:
        if end > limit:
            continue  # inside a sentence already removed
        if re.search(r"\bdies?$", lower[start:end]):
            begin = max(lower.rfind(mark, 0, start) for mark in (". ", "; ", "! ", "? "))
            start = 0 if begin < 0 else begin + 2
            stops = [i for i in (lower.find(mark, end) for mark in (".", ";", "!", "?")) if i >= 0]
            end = min(stops) + 1 if stops else len(text)
        else:
            connector = re.search(r"(?:,\s*(?:and\s+)?|\s+and\s+|\s+to\s+)$", lower[:start])
            if connector:
                start = connector.start()
            else:  # "for {R} kills their only creature, the Marshal, and pings" -> "for {R} and pings"
                start = len(lower[:start].rstrip())
                follow = re.match(r"\s*,", lower[end:])
                end += follow.end() if follow else 0
        text, lower = text[:start] + " " + text[end:], lower[:start] + " " + lower[end:]
        limit = start
    text = re.sub(r"\s+([,.;!?])", r"\1", " ".join(text.split())).strip(" ,;")
    # A stub left by the cut ("Hazard.") says nothing.
    text = " ".join(part for part in re.split(r"(?<=[.!?])\s+", text) if len(part.split()) >= 2)
    return text[:1].upper() + text[1:] if text else ""


# 2026-10-19 12:21:42 / 12:30:34 (ledger #86b): "Neither spell kills the 7/7
# Gearhulk" and "Strike can't kill a 4/5 Elemental, so aim it at the face" were
# read as kill claims, and correct face burn was thrown out three times in a game.
# "Without killing", "rather than killing" and "instead of killing" negate too.
_NEGATION = re.compile(
    r"\b(?:neither|nor|not|no|never|cannot|can't|can’t|won't|won’t|doesn't|doesn’t|don't|don’t|"
    r"isn't|isn’t|wouldn't|wouldn’t|couldn't|couldn’t|fails? to|unable to|too small to|short of|"
    r"without|rather than|instead of)\b"
)


def _negated_claim(text: str, start: int) -> bool:
    """The kill claim starting at ``start`` sits in a negated clause."""
    clause = re.split(r"[.;:!?,—–]|\bso\b|\bbut\b|\bwhile\b|\binstead\b(?!\s+of)", text[:start])[-1]
    return bool(_NEGATION.search(clause[-40:]))


def shrink_note(state: dict, card: dict, *, activation: bool, metadata: dict | None = None) -> str:
    """A prompt fact for a lone -X/-Y play: whom it kills now, or that it wears off before their turn."""
    reach = play_kill_reach(card, activation=activation, metadata=metadata)
    if reach is None or reach[0] != "shrink":
        return ""
    opposing = _opposing_creatures(state)
    dying = [
        str(c.get("name") or c.get("instance_id")) for c in opposing if shrink_would_kill(c, reach[1]) is True
    ]
    if dying:
        return f"  [-X/-{reach[1]} until end of turn kills now: {', '.join(dying)}]"
    survivors = sorted(c["toughness"] for c in opposing if type(c.get("toughness")) is int)
    when = (
        "this turn's combat only"
        if shrink_has_use_without_kill(state)
        else "wears off at end of turn, before their attack"
    )
    return f"  [-X/-{reach[1]} until end of turn kills nothing now (toughness {survivors}); {when}]"


def pump_before_blocks_wasted(card: dict, state: dict, metadata: dict | None = None) -> str:
    """Withhold an attacking creature's self-pump before blocks while it is still eaten (#78).

    ``combat_strategy.pump_before_blocks_wasted`` judges the offered ability's effect.
    """
    cost, effect = _offered_ability(card, metadata)
    if not effect:
        return ""
    from arenamcp.combat_strategy import pump_before_blocks_wasted as wasted

    try:
        return wasted(state, card, effect, cost)
    except Exception as error:  # a safety rule never blocks a play on its own failure
        logger.debug("pump-before-blocks rule failed: %s", error)
        return ""


def pending_ward_reserve_reason(state: dict, card: dict, action_type: str, metadata: dict) -> str:
    """Do not spend a payable ward tax on another spell while removal is pending.

    Scan below unrelated triggers too: payment-context lookup deliberately only
    considers the request at the top, whereas a reserve must survive priority.
    Unknown mana/costs stay advisory; free plays and land drops remain available.
    """
    from arenamcp.ward import _as_ward_trigger

    seat = _local_seat(state)
    battlefield = state.get("battlefield") or []
    stack = state.get("stack") or []
    ours = [s for s in stack if (s.get("controller_seat_id") or s.get("owner_seat_id")) == seat]
    targets = {iid for spell in ours for iid in spell.get("targeting") or []}
    reserve = sum(
        trigger.ward.mana or 0
        for entry in stack
        if (trigger := _as_ward_trigger(entry, battlefield, seat)) is not None
        and (trigger.permanent or {}).get("instance_id") in targets
    )
    if not reserve:
        return ""
    # Responses that interact with the ward/source need a tactical choice, not
    # a blanket ban (a counterspell may save the threatened spell itself).
    from arenamcp.ability_synthesizer import CounterSpell

    rec = _record_for(card, state)
    if rec is not None and any(isinstance(e.effect, CounterSpell) for e in rec.effects):
        return ""
    if (rec is None or _record_has_unknown_effect(rec)) and "counter target" in _plain_text(card):
        return ""
    if action_type == "cast":
        from arenamcp.board_assessment import face_damage

        aimed, each = face_damage(card)
        opponents = [p for p in state.get("players") or [] if p.get("seat_id") not in (None, seat)]
        if len(opponents) == 1 and 0 < (opponents[0].get("life_total") or 0) <= aimed + each:
            # Let the planner take immediate lethal above the ward trigger.
            return ""
    cost = _effective_cost(card if action_type == "cast" else {}, metadata)
    total = exact_mana_total(state)
    if cost and total is not None and total >= reserve:
        spend = RulesEngine._parse_cmc(cost)
        if spend and total - spend < reserve:
            return f"Reserve {reserve} mana for pending ward; removal has not resolved"
    return ""


def beneficial_aura_only_opposing_host(card: dict, state: dict) -> str:
    """Withhold a beneficial ``Enchant creature`` Aura when only opposing creatures exist.

    An Aura with an entry payoff (e.g. draw a card) is still allowed as a desperation
    play when opposing power on board represents lethal against our life total.
    """
    from arenamcp.target_effects import (
        aura_entry_payoff,
        creature_aura_scope,
        enchant_effect_text,
        target_effect_is_harmful,
    )

    if creature_aura_scope(card) != "either":
        return ""
    oracle = str(card.get("oracle_text") or "")
    if target_effect_is_harmful(enchant_effect_text("Enchant creature", oracle)) is not False:
        return ""
    local = _local_seat(state)
    if local is None:
        return ""
    opp_creatures: list[dict] = []
    for obj in state.get("battlefield") or []:
        if not isinstance(obj, dict) or not is_creature_now(obj) or obj.get("is_phased_out"):
            continue
        seat = obj.get("controller_seat_id") or obj.get("owner_seat_id")
        if seat is None or seat == local:
            return ""
        opp_creatures.append(obj)
    if not opp_creatures:
        return ""
    payoff = aura_entry_payoff(card)
    if not payoff:
        return "beneficial Aura has only opposing creatures to enchant"
    our_life = next(
        (
            p.get("life_total")
            for p in state.get("players") or []
            if isinstance(p, dict) and p.get("seat_id") == local and type(p.get("life_total")) is int
        ),
        None,
    )
    opp_power = sum(
        max(
            0,
            int(
                c.get("modified_power")
                if type(c.get("modified_power")) is int
                else (c.get("power") if type(c.get("power")) is int else 0)
            ),
        )
        for c in opp_creatures
    )
    if our_life is not None and our_life > 0 and opp_power >= our_life:
        return ""
    return (
        f"beneficial Aura ({payoff} on entry) has only opposing creatures "
        "to enchant and we are not facing lethal"
    )


_OWN_CRE_TARGET_SPELL_RE = re.compile(r"\btarget creature you control\b", re.IGNORECASE)


def own_creature_target_missing(card: dict, state: dict) -> str:
    """Block casting instant/sorcery spells requiring ``target creature you control`` on an empty board."""
    from arenamcp.target_effects import has_mandatory_target_pattern, resolves_to_creature

    types = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    if not ("instant" in types or "sorcery" in types) or any(
        perm in types for perm in ("creature", "artifact", "enchantment", "planeswalker", "land", "battle")
    ):
        return ""
    if resolves_to_creature(card) or "battlefield" not in state:
        return ""
    if not has_mandatory_target_pattern(str(card.get("oracle_text") or ""), _OWN_CRE_TARGET_SPELL_RE):
        return ""
    local = _local_seat(state)
    if local is None:
        return ""
    for obj in state.get("battlefield") or []:
        if not isinstance(obj, dict) or not is_creature_now(obj) or obj.get("is_phased_out"):
            continue
        seat = (
            obj.get("controller_seat_id")
            if obj.get("controller_seat_id") is not None
            else obj.get("owner_seat_id")
        )
        if seat is None or seat == local:
            return ""
    return "spell requires a target creature you control, but we control no creatures"


_ETB_SACRIFICE_TAP_TYPES_RE = re.compile(
    r"^tap an untapped (artifact|creature|enchantment|land)"
    r"(?: or (artifact|creature|enchantment|land))? you control$"
)
_ETB_SACRIFICE_PAY_MANA_RE = re.compile(r"^pay \{(\d+)\}$")
_ETB_SACRIFICE_RETURN_BASIC_RE = re.compile(
    r"^return an untapped (plains|island|swamp|mountain|forest) you control to its owner's hand$"
)
_ETB_SACRIFICE_GLOBAL_SUPPRESS_RE = re.compile(
    r"don't cause abilities to trigger|do not cause abilities to trigger|nonbasic lands are",
    re.IGNORECASE,
)
_ETB_SACRIFICE_UNTAP_SUPPRESS_RE = re.compile(
    r"(?:lands?|permanents?)[^.\n]*\benter(?:s| the battlefield)? untapped"
    r"|whenever a (?:permanent|land) enters[^.\n]*tapped[^.\n]*untap it",
    re.IGNORECASE,
)
_ETB_SACRIFICE_SELF_ONLY_UNTAP_RE = re.compile(
    r"(?:lands?|permanents?) you control[^.\n]*\benter(?:s| the battlefield)? untapped",
    re.IGNORECASE,
)
_ETB_SACRIFICE_OWN_PAYOFF_RE = re.compile(
    r"\blandfall\b"
    r"|\bwhenever (?:a|an|another|one or more) (?:other |basic |nonbasic |snow )?lands? "
    r"(?:you control )?enters?\b"
    r"|\bwhenever you sacrifice\b"
    r"|\bwhenever (?:a|one or more) land cards? (?:is|are) put into your graveyard\b",
    re.IGNORECASE,
)
_HAND_FREE_MANA_RE = re.compile(r"exile [^:\n]*from your hand[^:\n]*:\s*add\b", re.IGNORECASE)


def _clean_oracle(card: dict) -> str:
    return _normalize_mana_symbols(re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or ""))).replace(
        "’", "'"
    )


def _is_land_card(card: dict) -> bool:
    card_types = {str(t).lower().removeprefix("cardtype_") for t in (card.get("card_types") or ())}
    if "land" in card_types:
        return True
    front = re.split(r"\s[—-]\s|//", str(card.get("type_line") or "").lower())[0]
    return bool(re.search(r"\bland\b", front))


def etb_sacrifice_land_requirement(card: dict) -> str:
    """Return canonical ETB self-sacrifice-unless requirement for a land, or ``''``."""
    if not isinstance(card, dict) or not _is_land_card(card):
        return ""
    name = str(card.get("name") or "").strip()
    subject_alts = ["this land", "cardname", "~"]
    if name:
        subject_alts.append(re.escape(name))
    subject = "(?:" + "|".join(subject_alts) + ")"
    text = _clean_oracle(card)
    pattern = re.compile(
        rf"when {subject} enters(?: the battlefield)?,\s*"
        rf"sacrifice (?:it|this land|{re.escape(name) if name else 'this land'}) unless you (?P<cond>[^.\n]+)",
        re.IGNORECASE,
    )
    match = pattern.search(text)
    if not match:
        return ""
    cond = re.sub(r"\s+", " ", match.group("cond")).strip().lower().rstrip(".")
    if cond == "tap an untapped permanent you control":
        return "tap_permanent"
    tap_types = _ETB_SACRIFICE_TAP_TYPES_RE.fullmatch(cond)
    if tap_types:
        allowed = sorted({g for g in tap_types.groups() if g})
        return "tap_types:" + ",".join(allowed)
    pay_mana = _ETB_SACRIFICE_PAY_MANA_RE.fullmatch(cond)
    if pay_mana:
        return f"pay_mana:{int(pay_mana.group(1))}"
    ret_basic = _ETB_SACRIFICE_RETURN_BASIC_RE.fullmatch(cond)
    if ret_basic:
        return f"return_untapped_basic:{ret_basic.group(1)}"
    if cond == "return a non-lair land you control to its owner's hand":
        return "return_non_lair_land"
    return ""


def etb_sacrifice_land_unmet(card: dict, state: dict) -> str:
    """Return a non-empty reason when playing ``card`` would immediately sacrifice it for nothing."""
    req = etb_sacrifice_land_requirement(card)
    if not req or not isinstance(state, dict):
        return ""
    local = _local_seat(state)
    battlefield = state.get("battlefield")
    if local is None or "battlefield" not in state or not isinstance(battlefield, list) or state.get("stack"):
        return ""
    untap_helps = req == "tap_permanent" or req.startswith(("tap_types:", "pay_mana:"))
    our_board: list[dict] = []
    for obj in battlefield:
        if not isinstance(obj, dict):
            return ""
        ctrl = obj.get("controller_seat_id")
        owner = obj.get("owner_seat_id")
        if ctrl is None and owner is None:
            return ""
        if obj.get("is_phased_out"):
            continue
        obj_text = _clean_oracle(obj)
        if _ETB_SACRIFICE_GLOBAL_SUPPRESS_RE.search(obj_text):
            return ""
        seat = ctrl if ctrl is not None else owner
        if untap_helps and _ETB_SACRIFICE_UNTAP_SUPPRESS_RE.search(obj_text):
            if seat == local or not _ETB_SACRIFICE_SELF_ONLY_UNTAP_RE.search(obj_text):
                return ""
        if seat == local:
            if _ETB_SACRIFICE_OWN_PAYOFF_RE.search(obj_text):
                return ""
            our_board.append(obj)

    name = str(card.get("name") or "this land")
    if req == "tap_permanent":
        if any(not obj.get("is_tapped") for obj in our_board):
            return ""
        return (
            f"{name} sacrifices itself on entry unless you tap an untapped permanent you control, "
            "and you control none"
        )
    if req.startswith("tap_types:"):
        allowed = set(req.split(":", 1)[1].split(","))
        for obj in our_board:
            if obj.get("is_tapped"):
                continue
            tl = str(obj.get("type_line") or "").lower()
            cts = {str(t).lower().removeprefix("cardtype_") for t in (obj.get("card_types") or ())}
            if (not tl and not cts) or any(t in tl or t in cts for t in allowed):
                return ""
        kinds = " or ".join(sorted(allowed))
        return (
            f"{name} sacrifices itself on entry unless you tap an untapped {kinds} you control, "
            "and you control none"
        )
    if req.startswith("pay_mana:"):
        need = int(req.split(":", 1)[1])
        for hcard in state.get("hand") or []:
            if not isinstance(hcard, dict):
                continue
            if _HAND_FREE_MANA_RE.search(_clean_oracle(hcard)):
                return ""
        total = exact_mana_total(state)
        if total is None or total >= need:
            return ""
        return (
            f"{name} sacrifices itself on entry unless you pay {{{need}}}, and only {total} mana is available"
        )
    if req.startswith("return_untapped_basic:"):
        btype = req.split(":", 1)[1]
        from arenamcp.land_mana import basic_types

        for obj in our_board:
            if obj.get("is_tapped"):
                continue
            tl = str(obj.get("type_line") or "").lower()
            subs = obj.get("subtypes") or ()
            if (not tl and not subs) or btype in basic_types(obj):
                return ""
        return (
            f"{name} sacrifices itself on entry unless you return an untapped {btype.capitalize()} "
            "you control to its owner's hand, and you control none"
        )
    if req == "return_non_lair_land":
        for obj in our_board:
            tl = str(obj.get("type_line") or "").lower()
            cts = obj.get("card_types") or ()
            subs = {str(s).lower().removeprefix("subtype_") for s in (obj.get("subtypes") or ())}
            if not tl and not cts and not subs:
                return ""
            if not _is_land_card(obj):
                continue
            if not tl or ("lair" not in tl and "lair" not in subs):
                return ""
        return (
            f"{name} sacrifices itself on entry unless you return a non-Lair land "
            "you control to its owner's hand, and you control none"
        )
    return ""


def unsafe_play_reason(state: dict, card: dict, action_type: str, metadata: dict | None = None) -> str:
    """Return a reason to withhold a play, not a claim of full MTG legality."""
    action_type = action_type.removeprefix("ActionType_").lower()
    if action_type in ("cast", "castomen", "activate", "special"):
        reason = pending_ward_reserve_reason(state, card, action_type, metadata or {})
        if reason:
            return reason
    if action_type in ("castomen", "special"):
        # The front face's printed cost and effect are not the Omen's.
        # Trust a real Arena payment solution, otherwise reject a cost that
        # exceeds even our exact total before it reaches PayCosts.
        metadata = metadata or {}
        cost = _effective_cost({}, metadata)
        total = exact_mana_total(state)
        if cost and not has_autotap_solution(metadata) and total is not None:
            if RulesEngine._parse_cmc(cost) > total:
                kind = "Omen" if action_type == "castomen" else "Special action"
                return f"{kind} costs {cost} but only {total} mana is available"
        return ""
    if action_type == "play":
        return etb_sacrifice_land_unmet(card, state) if card else ""
    if action_type not in ("cast", "activate") or not card:
        return ""
    from arenamcp.coaching_hooks import live_actions_or_none

    metadata = metadata or next(
        (
            entry
            for entry in live_actions_or_none(state) or []
            if card.get("instance_id")
            and entry.get("instanceId") == card["instance_id"]
            and str(entry.get("actionType", "")).removeprefix("ActionType_").lower() == action_type
        ),
        {},
    )
    if removal_lacks_opponent_target(card, state, activation=action_type == "activate"):
        return "mandatory removal has no opposing target"
    if action_type == "cast":
        from arenamcp.legend_rule import redundant_legend_cast

        reason = (
            redundant_legend_cast(state, card)
            or cascade_counter_wasted(card, state, strict_veto_only=True)
            or destroy_removal_targets_indestructible_only(card, state, activation=False, metadata=metadata)
            or protected_player_damage_wasted(card, state, activation=False, metadata=metadata)
            or empty_hand_looting_wasted(card, state)
            or damage_removal_kills_nothing(card, state)
            or card_facts_removal_reason(card, state, metadata)
            or power_only_debuff_wasted(card, state)
            or temporary_shrink_wasted(card, state)
            or counter_tax_payable_wasted(card, state)
            or x_spell_dead_at_affordable_x(state, card)
            or beneficial_aura_only_opposing_host(card, state)
            or own_creature_target_missing(card, state)
        )
        if reason:
            return reason
    if action_type == "activate":
        from arenamcp.activation_payment import activation_payment_reason

        return (
            activation_payment_reason(state, card, metadata)
            or destroy_removal_targets_indestructible_only(card, state, activation=True, metadata=metadata)
            or protected_player_damage_wasted(card, state, activation=True, metadata=metadata)
            or temporary_shrink_wasted(card, state, activation=True, metadata=metadata)
            or castable_discard_for_minor_effect(card, state, metadata)
            or pointless_self_animation(state, card, metadata)
            or pump_before_blocks_wasted(card, state, metadata)
        )
    if action_type != "cast" or _tutor_requirement(card) is None:
        return ""
    type_line = str(card.get("type_line") or "").lower()
    if type_line and not any(card_type in type_line for card_type in ("instant", "sorcery")):
        return ""
    cost = _effective_cost(card, metadata)
    x_count = cost.upper().count("{X}")
    local_seat = _local_seat(state)
    if not x_count or local_seat is None:
        return ""
    pool = RulesEngine._get_mana_pool(state, local_seat)
    maximum = max(0, (pool["total"] - RulesEngine._parse_cmc(cost)) // x_count)
    target = tutor_has_target(state, card, maximum)
    if target is False or (maximum == 0 and target is not True):
        return f"X tutor has no confirmed creature to find at affordable X={maximum}"
    return ""


def filter_play_options(decision: Any, state: dict) -> Any:
    """Use the same safe option set for model selection and fallback."""
    from dataclasses import replace

    if decision.request_type == "CastingTimeOptions":
        source = numeric_option_source(state, decision)
        kept_options = []
        fallback_zero_options = []
        for option in decision.options:
            value = option.meta.get("numericValue")
            if value is None:
                kept_options.append(option)
                continue
            int_val = int(value)
            why = x_choice_reason(state, source, int_val) if source else ""
            if why:
                if (
                    not decision.can_cancel
                    and int_val == 0
                    and source
                    and not x_body_dies_at(source, 0)
                    and useful_tutor_x(state, source, 0)
                ):
                    fallback_zero_options.append((option, why))
                else:
                    logger.info("Withholding %s: %s", option.label, why)
            elif useful_tutor_x(state, source, int_val):
                kept_options.append(option)
        if not kept_options and fallback_zero_options:
            kept_options = [option for option, _why in fallback_zero_options]
        else:
            for option, why in fallback_zero_options:
                logger.info("Withholding %s: %s", option.label, why)
        options = tuple(kept_options)
        # A -N/-0 mode with no attacker or blocker to shrink wastes the card;
        # with nothing left, the planner declines and the cast is cancelled.
        if decision.can_cancel and not power_debuff_has_combat_use(state):
            wasted = [
                option
                for option in options
                if option.meta.get("choiceKind") == "modal" and power_only_mode_label(option.label)
            ]
            for option in wasted:
                logger.info("Withholding %s: -N/-0 outside combat never kills", option.label)
            options = tuple(option for option in options if option not in wasted)
        if decision.can_cancel:
            from arenamcp.coaching_hooks import get_casting_filter_hook

            hook = get_casting_filter_hook()
            if hook is not None:
                options = hook(
                    decision,
                    options,
                    state,
                    counter_tax_payable_fn=counter_tax_payable,
                    mode_text_fn=_mode_text,
                )
        return replace(decision, options=options)
    if decision.request_type != "ActionsAvailable":
        return decision
    from arenamcp.coaching_hooks import with_live_actions

    state = with_live_actions(state, [option.meta for option in decision.options if option.meta])
    kept = []
    for option in decision.options:
        metadata = option.meta or {}
        source = find_source(state, metadata)
        reason = unsafe_play_reason(state, source, metadata.get("actionType", ""), metadata)
        if (
            not reason
            and str(metadata.get("actionType", "")).removeprefix("ActionType_").lower() == "activate"
        ):
            from arenamcp.equipment_opportunities import defer_attack_equip

            reason = (
                defer_attack_equip(option, source, state)
                or tap_forfeits_free_attack(option.label, source, state)
                or loyalty_minus_exposes_walker(option.label, source, state)
            )
        if option.payable is not False and not reason:
            kept.append(option)
        elif reason:
            logger.info("Withholding %s: %s", option.label, reason)
    return replace(decision, options=tuple(kept))


_TAP_COST = re.compile(r"^\s*\{o?T\}")
_NO_PRECOMBAT_WITHHOLD = re.compile(
    r"\badd\b[^.]*(?:\bmana\b|\{[wubrgc]\})|\bdamage\b|\bdestroy\b|\bexile\b|\b(?:gets?|gains?) \+|\bfight\b|\bsacrifice\b"
    r"|\bcan't block\b|\btap target\b|\bcounter target\b|\breturn target\b",
    re.IGNORECASE,
)
# Below this many points of free damage the loot/scry may be worth more.
FREE_ATTACK_MIN_DAMAGE = 2


def tap_forfeits_free_attack(label: str, source: dict, state: dict) -> str:
    """Withhold a {T} ability of a creature whose free attack is worth more this turn.

    2026-10-08 game 2 (match 3288cb65): Arni, Humble Scribe looted before
    combat on T8, T10, T12, T14, T16 and T18 and never attacked; on T8 the
    opposing board was empty and the loot cost 3 free damage. Fires only in
    our own precombat main phase, for a tap ability whose text is a loot,
    scry, surveil or similar value effect (never mana, damage, removal,
    pumps or taps), when :func:`combat_strategy.free_attackers` counts the
    creature in a free attack worth at least FREE_ATTACK_MIN_DAMAGE more
    than the same attack without it. After combat the ability is offered
    again (Arni untaps when another creature enters).
    """
    if not source or "creature" not in str(source.get("type_line") or "").lower():
        return ""
    turn = state.get("turn") or {}
    local = _local_seat(state)
    if local is None or turn.get("active_player") != local:
        return ""
    phase = str(turn.get("phase") or "").lower()
    if "main1" not in phase and "main_1" not in phase and phase not in ("main",):
        return ""
    if state.get("decision_context", {}).get("type") == "declare_attackers":
        return ""
    detail = label.split("[", 1)[1] if "[" in label else ""
    if not _TAP_COST.search(detail):
        return ""
    effect = detail.split(":", 1)[1] if ":" in detail else detail
    if _NO_PRECOMBAT_WITHHOLD.search(effect):
        return ""
    from arenamcp.combat_strategy import free_attackers

    try:
        with_creature = free_attackers(state)
    except Exception:  # the rule never blocks an activation on its own failure
        return ""
    identity = source.get("instance_id")
    if with_creature is None or identity not in with_creature.attacker_ids:
        return ""
    others = [i for i in with_creature.attacker_ids if i != identity]
    without = free_attackers(state, candidate_ids=others) if others else None
    gain = with_creature.damage - (without.damage if without else 0)
    if gain < FREE_ATTACK_MIN_DAMAGE:
        return ""
    logger.info(
        "Free attack: %s attacks for %d unopposed this turn — holding its tap ability until after combat",
        source.get("name"),
        gain,
    )
    return (
        f"Free attack: {source.get('name')} attacks for {gain} through their best blocks this turn "
        f"({with_creature.explanation}); tapping it now forfeits that damage"
    )


# --- counter-unless-pay and the planeswalker loyalty floor ----------------------
#
# 2026-10-08 game 1 (match 07c043d8), from the post-match review:
#
# * 17:10:23, their T12: Icy Reception was cast to "counter the resolving
#   Fblthp (opponent has only ~2 open mana, can't pay the {3})" with four of
#   their lands untapped. They paid; the card and two mana went for nothing.
# * 17:08:39, our T9: Jace went from 5 to 2 loyalty for a card into Tetsuko
#   Umezawa's board — Tetsuko, Geist and Traxos, three power, every one of
#   them unblockable — and was attacked down to nothing.

_COUNTER_UNLESS = re.compile(
    r"\bcounter target (?P<what>[^.•\n]*?\bspell\b[^.•\n]*?) unless (?:its controller|that player|they) pays?"
    r" \{o?(?P<n>\d+)\}",
    re.IGNORECASE,
)
_LOYALTY_MINUS = re.compile(r"\[(?:from [^\]:]+: )?[-\u2212](?P<n>\d+): ")


def _mode_text(label: str) -> str:
    """A casting-time mode label without its "Mode 2:" prefix and Arena's tags."""
    text = re.sub(r"<[^>]*>", "", str(label or "")).strip()
    return re.sub(r"^(?:mode \d+|modal)\s*:\s*", "", text, flags=re.IGNORECASE)


def _opponent_seat(state: dict) -> int | None:
    local = _local_seat(state)
    seat = state.get("opponent_seat_id")
    if seat is None:
        seat = next(
            (p.get("seat_id") for p in state.get("players") or [] if p.get("seat_id") not in (None, local)),
            None,
        )
    return seat if seat != local else None


def opponent_open_mana(state: dict) -> int | None:
    """Mana the opponent can pay right now: their untapped lands, rocks and mana creatures that
    can tap (``opponent_tricks._mana_sources``) plus their floating pool, restricted mana
    ("spend only to cast ...") left out. None when the snapshot shows no land of theirs at all,
    i.e. their board is unknown rather than empty."""
    opponent = _opponent_seat(state)
    if opponent is None:
        return None
    theirs = [
        card
        for card in state.get("battlefield") or []
        if isinstance(card, dict)
        and (card.get("controller_seat_id") or card.get("owner_seat_id")) == opponent
    ]
    if not any(
        "land" in str(card.get("type_line") or "").lower()
        or any("land" in str(kind).lower() for kind in card.get("card_types") or [])
        for card in theirs
    ):
        return None
    from arenamcp.opponent_tricks import _mana_sources

    return sum(1 for source in _mana_sources(state, opponent) if not getattr(source, "restricted", False))


def counter_tax_payable(text: str, state: dict) -> str:
    """Why a 'counter target ... spell unless its controller pays {N}' in ``text`` counters nothing:
    the opposing spell's controller has N or more mana open. '' when the clause is absent, no
    opposing spell is on the stack, their open mana is unknown, or they are short."""
    taxes = [int(match.group("n")) for match in _COUNTER_UNLESS.finditer(str(text or ""))]
    if not taxes or not opponent_spell_on_stack(state):
        return ""
    open_mana = opponent_open_mana(state)
    if open_mana is None:
        return ""
    tax = max(taxes)
    if open_mana < tax:
        return ""
    return (
        f"'counter unless its controller pays {{{tax}}}' counters nothing: the opponent has "
        f"{open_mana} mana open and pays"
    )


def counter_tax_payable_wasted(card: dict, state: dict) -> str:
    """Withhold casting a counter-unless-pay spell when the opponent can pay the tax and no other
    mode of the card does anything now (a -N/-0 mode outside combat: ``power_only_debuff_wasted``).
    A mode that may still be the point (draw, damage, a -X/-Y) leaves the cast with the model."""
    effects = _cast_effects(card)
    counters = [effect for effect in effects if _COUNTER_UNLESS.search(effect)]
    if not counters:
        return ""
    why = counter_tax_payable("\n".join(counters), state)
    if not why:
        return ""
    others = [effect for effect in effects if effect not in counters]
    for effect in others:
        if _POWER_ONLY_MODE.match(effect) and not power_debuff_has_combat_use(state):
            continue
        return ""
    return why + ("; its -N/-0 mode outside combat never kills" if others else "")


def evasive_power_next_turn(state: dict) -> tuple[int, list[str]]:
    """(power, names) of their creatures that can attack next turn and that our board can't block:
    marked "can't be blocked" (``annotate_cant_be_blocked``: Tetsuko Umezawa's grant, auras, own
    text), flyers while we have no flying or reach blocker, or everything while we have no creature
    that can block. Our creatures all count as blockers (none has attacked yet)."""
    from copy import deepcopy

    from arenamcp.combat_keywords import annotate_cant_be_blocked

    local = _local_seat(state)
    if local is None:
        return 0, []
    battlefield = [deepcopy(card) for card in state.get("battlefield") or [] if isinstance(card, dict)]
    annotate_cant_be_blocked(battlefield)  # marks the copies, never the live snapshot
    creatures = [c for c in battlefield if "creature" in str(c.get("type_line") or "").lower()]

    def controller(card: dict) -> Any:
        return card.get("controller_seat_id") or card.get("owner_seat_id")

    def rules(card: dict) -> str:
        return re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")).lower()

    blockers = [
        c for c in creatures if controller(c) == local and not re.search(r"can(?:'|no)t block\b", rules(c))
    ]
    air = any(has_combat_keyword(c, "flying") or has_combat_keyword(c, "reach") for c in blockers)
    total, names = 0, []
    for card in creatures:
        if controller(card) == local:
            continue
        power = card.get("power")
        if isinstance(power, bool) or not isinstance(power, int) or power <= 0:
            continue
        if has_combat_keyword(card, "defender") or re.search(
            r"(?m)^(?:this creature )?can't attack\b", rules(card)
        ):
            continue
        evasive = (
            bool(card.get("cant_be_blocked"))
            or not blockers
            or (has_combat_keyword(card, "flying") and not air)
        )
        if evasive:
            total += power
            names.append(str(card.get("name") or "a creature"))
    return total, names


# Cheap instant burn at a planeswalker (Sparks Ablaze: 2 to a creature or planeswalker).
OPEN_BURN = 2


def open_burn_reach(state: dict) -> int:
    """Burn the opponent can point at our walker before our next turn: OPEN_BURN while they have
    an untapped red source and a card in hand (2026-10-18 pro game, match 4 turn 9: Garruk -3 to 2
    with red open; Sparks Ablaze exiled him at end of turn), else 0."""
    from arenamcp.mulligan_policy import _land_colors

    local = _local_seat(state)
    hand = (state.get("zones") or {}).get("opponent_hand_count")
    if local is None or (isinstance(hand, int) and not isinstance(hand, bool) and hand <= 0):
        return 0
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict) or card.get("is_tapped"):
            continue
        if (card.get("controller_seat_id") or card.get("owner_seat_id")) == local:
            continue
        if "land" in str(card.get("type_line") or "").lower() and "R" in _land_colors(card):
            return OPEN_BURN
    return 0


_ABILITY_TEXT = re.compile(r"\[(?:from [^\]:]+: )?[-\u2212]\d+: (?P<text>[^\]]*)\]")
_DRAWS = re.compile(r"\bdraws? (a|one|two|three) cards?\b")
_DRAW_ON_ENTER = re.compile(
    r"whenever a creature you control with power (\d+) or greater enters[^.]*, draw a card"
)


def loyalty_minus_value(label: str, state: dict) -> float:
    """What a loyalty-minus ability gives, on the line search's material scale: each creature
    token's power + toughness / 2, and 2 per card drawn (its own text, or a "whenever a creature you
    control with power N or greater enters, draw a card" of ours the token meets)."""
    from arenamcp.line_search_moves import token_specs

    match = _ABILITY_TEXT.search(str(label or ""))
    if not match:
        return 0.0
    text = match.group("text").lower()
    words = {"a": 1, "one": 1, "two": 2, "three": 3}
    value = sum(2.0 * words[m.group(1)] for m in _DRAWS.finditer(text))
    local = _local_seat(state)
    thresholds = [
        int(m.group(1))
        for card in state.get("battlefield") or []
        if isinstance(card, dict) and (card.get("controller_seat_id") or card.get("owner_seat_id")) == local
        for m in _DRAW_ON_ENTER.finditer(re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")).lower())
    ]
    for count, power, toughness, _keywords, _name in token_specs(text) or []:
        value += count * (power + toughness / 2)
        value += count * 2.0 * sum(1 for n in thresholds if power >= n)
    return value


def loyalty_minus_exposes_walker(label: str, source: dict, state: dict) -> str:
    """Withhold a loyalty-minus ability that leaves the planeswalker at or below the evasive power
    the opponent can attack it with next turn (``evasive_power_next_turn``).

    Our own turn only. Not when the walker is moot anyway: we have lethal on
    board, or no defensive line survives their next attack (``all_in``,
    ``dead_in == 1`` from the board assessment — the ability may be what
    saves us, and that is the model's call). The search does not model
    loyalty abilities, so "the minus wins the game" can only mean lethal now.
    """
    if not source or "planeswalker" not in str(source.get("type_line") or "").lower():
        return ""
    match = _LOYALTY_MINUS.search(str(label or ""))
    if not match:
        return ""
    cost = int(match.group("n"))
    from arenamcp.combat_strategy import loyalty

    current = loyalty(source)
    if current is None:
        return ""
    turn = state.get("turn") or {}
    local = _local_seat(state)
    if local is None or turn.get("active_player") != local:
        return ""
    threat, names = evasive_power_next_turn(state)
    burn = open_burn_reach(state)
    if burn:
        threat += burn
        names = [*names, f"{burn} burn from open red mana"]
    after = current - cost
    # A minus to 0 spends the walker by design: nothing is left to expose.
    # recorded game: Jace at 1 loyalty (abilities -1 and -3 only) had its
    # -1 withheld every turn, so the walker could never be used again.
    if threat <= 0 or after > threat or after <= 0:
        return ""
    # Removal changes the very attack used to compute the floor. Leave that
    # activation available for strategic evaluation even when the effect is
    # outside our bounded combat forecast.
    ability = _ABILITY_TEXT.search(label)
    if (
        ability
        and re.search(r"\b(?:damage|destroy|exile|tap|return)\b", ability["text"], re.I)
        and "target" in ability["text"].lower()
    ):
        return ""
    gained = loyalty_minus_value(label, state)
    if gained > 2.0 * max(0, after):
        # A 4/4 and a card for a walker left at 2 (Garruk, Curse Breaker -3, the pro's
        # match 1 turn 11): the minus is worth more than what remains of the walker.
        logger.info(
            "Loyalty floor: %s's minus is worth %.1f, more than %d loyalty left",
            source.get("name"),
            gained,
            after,
        )
        return ""
    try:
        from arenamcp.board_assessment import assess

        assessment = assess(state)
    except Exception as exc:  # the rule never blocks an activation on its own failure
        logger.debug("No board assessment for the loyalty floor: %s", exc)
        assessment = None
    if assessment is not None and (assessment.lethal_now or assessment.all_in or assessment.dead_in == 1):
        return ""
    name = str(source.get("name") or "the planeswalker")
    reason = (
        f"{name} at {current} loyalty: -{cost} leaves {after}, within the {threat} evasive power "
        f"({', '.join(names)}) they can attack it with next turn"
    )
    logger.info("Loyalty floor: %s", reason)
    return reason


# --- Pro play stack & board safety guardrails ---------------------------------

INDESTRUCTIBLE_ABILITY_GRP_ID = 104

_PURE_SPELL_COUNTER_RE = re.compile(r"\bcounter target\b[^.\n]*?\bspell\b", re.IGNORECASE)
_ABILITY_COUNTER_RE = re.compile(
    r"\bcounter target\b[^.\n]*?\b(?:triggered |activated )?abilit(?:y|ies)\b",
    re.IGNORECASE,
)

_CREATURES_LOSE_ALL_RE = re.compile(
    r"\b(?:all\s+)?creatures\s+lose\s+all\s+abilities\b",
    re.IGNORECASE,
)
_QUALIFIED_CREATURES_LOSE_RE = re.compile(
    r"\b(?:attacking|blocking|blocked|tapped|untapped|other|non[a-z]+)\s+creatures\s+lose\s+all\s+abilities\b",
    re.IGNORECASE,
)
_OPP_CREATURES_LOSE_ALL_RE = re.compile(
    r"\bcreatures\s+your\s+opponents\s+control\s+lose\s+all\s+abilities\b",
    re.IGNORECASE,
)
_OWN_CREATURES_LOSE_ALL_RE = re.compile(
    r"\bcreatures\s+you\s+control\s+lose\s+all\s+abilities\b",
    re.IGNORECASE,
)
_STATIC_NON_TRIGGER_PREFIX_RE = re.compile(
    r"^(?:when|whenever|at the beginning|if)\b",
    re.IGNORECASE,
)
_STATIC_END_STEP_EXPIRE_LINE_RE = re.compile(
    r"^at the beginning of (?:the|each|the next) end step,\s*(?:sacrifice|exile|return)\b",
    re.IGNORECASE,
)
_UNTIL_EOT_LOSE_ALL_RE = re.compile(
    r"\blose all abilities until end of turn\b",
    re.IGNORECASE,
)
_DOWNSIDE_ETB_EFFECT_RE = re.compile(
    r"\b(?:"
    r"you lose\b"
    r"|skip your next\b"
    r"|(?:target |an |each )?opponent(?:s)?\s+(?:creates?|draws?|gains?)\b"
    r"|(?<!opponent\s)(?<!opponents\s)(?<!player\s)sacrifice\s+"
    r"(?:it|this\b|a\b|an\b|two\b|three\b|\d+\b|another\b|all\b|each\b)"
    r"|you sacrifice\b"
    r")",
    re.IGNORECASE,
)
_TRANSFORM_SUBTYPES = frozenset(
    {"elk", "frog", "toy", "fish", "ape", "boar", "insect", "legitimate businessperson"}
)
_LOSE_INDESTRUCTIBLE_TAIL = r"\blose\s+(?:[a-z, ]+\band\s+)?indestructible\b"
_OPP_PERMS_LOSE_INDESTRUCTIBLE_RE = re.compile(
    r"\bpermanents?\s+(?:your\s+opponents?|an\s+opponent)\s+controls?\s+" + _LOSE_INDESTRUCTIBLE_TAIL,
    re.IGNORECASE,
)
_OPP_CREATURES_LOSE_INDESTRUCTIBLE_RE = re.compile(
    r"\bcreatures?\s+(?:your\s+opponents?|an\s+opponent)\s+controls?\s+" + _LOSE_INDESTRUCTIBLE_TAIL,
    re.IGNORECASE,
)
_ALL_PERMS_LOSE_INDESTRUCTIBLE_RE = re.compile(
    r"\b(?:all\s+)?permanents\s+" + _LOSE_INDESTRUCTIBLE_TAIL,
    re.IGNORECASE,
)
_ALL_CREATURES_LOSE_INDESTRUCTIBLE_RE = re.compile(
    r"\b(?:all\s+)?creatures\s+" + _LOSE_INDESTRUCTIBLE_TAIL,
    re.IGNORECASE,
)
_ATTACHED_LOSES_ABILITIES_OR_INDESTRUCTIBLE_RE = re.compile(
    r"\bloses?\s+(?:all abilities|(?:[a-z, ]*\band\s+)?indestructible)\b",
    re.IGNORECASE,
)
_END_STEP_TEMP_EXPIRE_RE = re.compile(
    r"\bat the beginning of (?:the|each|the next) end step,\s*(?:sacrifice|exile|return)\b"
    r"|\blose all abilities until end of turn\b",
    re.IGNORECASE,
)
_POSITIVE_ENTERS_COUNTERS_RE = re.compile(
    r"\benters(?: the battlefield)? with (?:a|an|one|two|three|four|five|six|seven|x|\d+)\s+"
    r"(?:\+1/\+1|shield|charge|oil|loyalty|energy|divinity|time|lore)\s+counters?\b",
    re.IGNORECASE,
)

_DESTROY_CLAUSE_RE = re.compile(r"\bdestroy\s+(?:up to (?:one|two|\d+)\s+)?target\b", re.IGNORECASE)
_DESTROY_SECONDARY_VALUE_RE = re.compile(
    r"\b(?:draw (?:a|an|one|two|three|\d+) cards?|create (?:a|an|one|two|\d+)|"
    r"you gain \d+ life|deals? (?:\d+|x) damage|scry \d+|surveil \d+|exile target)\b",
    re.IGNORECASE,
)

_PLAYER_ONLY_DAMAGE_RE = re.compile(
    r"\bdeals?\s+(?:\d+|x|damage equal to [^.\n]*?)\s+damage to "
    r"(?:target opponent|target player|each opponent)\b"
    r"|\bdeals?\s+damage equal to [^.\n]*? to (?:target opponent|target player|each opponent)\b",
    re.IGNORECASE,
)
_TARGET_OPPONENT_ONLY_LOSS_RE = re.compile(
    r"\btarget (?:opponent|player) loses (?:\d+|x) life\b",
    re.IGNORECASE,
)
_ANY_TARGET_FLING_RE = re.compile(
    r"\bsacrifice a creature\b[\s\S]*?\bdeals?\s+(?:damage equal to|x damage)\b[^.\n]*\bto any target\b",
    re.IGNORECASE,
)
_NON_DAMAGE_SPELL_VALUE_RE = re.compile(
    r"\b(?:draws? (?:a|an|one|two|three|x|\d+) cards?|create (?:a|an|one|two|\d+)|"
    r"you gain (?:\d+|x) life|destroy target|exile target|scry \d+|surveil \d+|"
    r"put [^.\n]*counters? on|return [^.\n]*to (?:your|its owner'?s?) hand)\b",
    re.IGNORECASE,
)

_NUMBER_WORDS: dict[str, int] = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_LOOT_LINE_RE = re.compile(
    r"^(?:you\s+)?draw\s+(?P<draw>a|an|one|two|three|four|five|\d+)\s+cards?"
    r"(?:,\s*|\s+)then\s+discard\s+(?P<disc>a|an|one|two|three|four|five|\d+|that many)\s+cards?\.?$",
    re.IGNORECASE,
)
_LOOT_IGNORED_KEYWORD_LINE_RE = re.compile(
    r"^(?:flashback|jump-start|retrace|cycling|flash|split second|storm|cascade|buyback|overload|cleave|harmonize)\b",
    re.IGNORECASE,
)
_GRAVEYARD_FUEL_PAYOFF_RE = re.compile(
    r"\bhas escape\b"
    r"|\bescape\s*[—–-]"
    r"|\bdelve\b"
    r"|\bdelirium\b"
    r"|\bfour or more card types among cards in your graveyard\b"
    r"|\bthreshold\b"
    r"|\bseven or more cards in your graveyard\b"
    r"|\bdredge\s+\d+\b"
    r"|\bequal to the number of (?:card types among cards|[a-z ]*cards?) in (?:your graveyard|all graveyards)\b"
    r"|\bfor each [^.\n]*?\bcards? in (?:your graveyard|all graveyards)\b",
    re.IGNORECASE,
)
_GRAVEYARD_FUEL_KEYWORDS = frozenset({"escape", "delve", "delirium", "threshold", "dredge"})
_HAND_SYNERGY_KEYWORDS = frozenset(
    {"madness", "flashback", "escape", "unearth", "disturb", "embalm", "eternalize", "delve", "dredge"}
)
_OWN_DISCARD_PAYOFF_RE = re.compile(
    r"\bwhenever you (?:cycle or )?discard\b"
    r"|\bwhenever a player discards\b"
    r"|\bif you would discard\b"
    r"|\bwhenever one or more cards? (?:is|are) put into your graveyard\b"
    r"|\bwhenever you draw\b"
    r"|\bif you would draw\b"
    r"|\byou may cast\b[^.\n]*\bfrom your graveyard\b",
    re.IGNORECASE,
)
_HAND_DISCARD_SYNERGY_RE = re.compile(
    r"\bmadness\b|\bflashback\b|\bescape\s*[—–-]|\bunearth\b|\bdisturb\b|\bembalm\b|\beternalize\b"
    r"|\breturn target creature card from (?:a|your) graveyard to the battlefield\b",
    re.IGNORECASE,
)
_GY_FLASHBACK_REANIMATION_RE = re.compile(
    r"\bflashback\b[\s\S]*\breturn target creature card from (?:a|your) graveyard to the battlefield\b"
    r"|\breturn target creature card from (?:a|your) graveyard to the battlefield\b[\s\S]*\bflashback\b",
    re.IGNORECASE,
)

_DRAW_PUNISHER_FORMAT_RE = re.compile(
    r"\b(?:timeless|historic|cube|eternal|legacy|vintage|modern)\b",
    re.IGNORECASE,
)
_RAW_DRAW_RE = re.compile(
    r"\b(?:draws?)\s+(?P<n>a|an|one|two|three|four|five|six|seven|\d+|x)\s+cards?\b",
    re.IGNORECASE,
)
_NON_DRAW_SELECTION_RE = re.compile(
    r"\b(?:look at|reveal)\s+the\s+top\s+(?:two|three|four|five|six|seven|eight|nine|ten|\d+|x)\s+cards?\s+"
    r"of\s+your\s+library\b[^.\n]*\.?\s*[^.\n]*\bput\b[^.\n]*\binto your hand\b",
    re.IGNORECASE,
)
_CREATURE_UNUSABLE_MANA_RE = re.compile(
    r"\bspend this mana only to (?:activate abilities|cast (?:noncreature|instant|sorcery|artifact|enchantment))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DrawPunisherAdvisory:
    """Structured advisory when an opponent holds open {1}{B} in a draw-punisher format."""

    open_mana: int
    multi_draw_spells: tuple[str, ...]
    non_draw_selection_spells: tuple[str, ...]
    format_label: str
    opponent_passed_open: bool


def _clean_text_no_parens(text: Any) -> str:
    cleaned = _normalize_mana_symbols(re.sub(r"<[^>]*>", "", str(text or ""))).replace("’", "'")
    while re.search(r"\([^()]*\)", cleaned):
        cleaned = re.sub(r"\([^()]*\)", "", cleaned)
    return cleaned


def _self_subject_re_part(card: dict) -> str:
    alts = ["this creature", "this permanent", "this", "it", "~", "cardname"]
    name = str(card.get("name") or "").strip()
    if name:
        alts.append(re.escape(name))
        short = name.split(",", 1)[0].strip()
        if short and short != name:
            alts.append(re.escape(short))
        before_of = short.split(" of ", 1)[0].strip()
        if len(before_of) >= 3 and before_of != short:
            alts.append(re.escape(before_of))
    return "(?:" + "|".join(dict.fromkeys(alts)) + ")"


def _is_same_card(left: dict, right: dict) -> bool:
    if left is right:
        return True
    lid = left.get("instance_id")
    rid = right.get("instance_id")
    return lid is not None and rid is not None and lid == rid


def _parse_small_number(token: str) -> int | None:
    low = str(token or "").strip().lower()
    if low.isdigit():
        return int(low)
    return _NUMBER_WORDS.get(low)


# --- 1. Cascade stack countermagic (#38) -------------------------------------

_CASCADE_ONLY_PUMP_RE = re.compile(
    r"^\s*creatures you control get \+\d+/\+\d+(?: until end of turn)?\.?\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CascadeCounterConsequence:
    """Structured CR 702.85a consequence of countering a spell while its Cascade trigger is pending."""

    spell_name: str
    spell_id: Any
    trigger_id: Any
    stops_cascade: bool
    original_spell_has_independent_impact: bool
    is_hard_veto: bool
    rules_fact: str
    advisory: str


def _cascade_original_spell_has_independent_impact(spell: dict, state: dict) -> bool:
    """Whether countering the original Cascade spell itself stops a real independent effect.

    Permanent spells (e.g. Maelstrom Wanderer, Bloodbraid Elf, The First Sliver,
    Shardless Agent) and non-blank instants/sorceries have genuine strategic impact
    independent of their Cascade trigger (CR 702.85a). Only a non-permanent spell
    whose non-Cascade effect is a proven no-op on the current board (such as a
    team creature pump like Violent Outburst with zero opponent creatures in play)
    has zero independent impact.
    """
    if not isinstance(spell, dict):
        return False
    types = (
        f"{spell.get('type_line') or ''} {' '.join(str(t) for t in (spell.get('card_types') or []))}".lower()
    )
    if any(kind in types for kind in ("creature", "planeswalker", "artifact", "enchantment", "battle")):
        return True
    if (
        spell.get("power") is not None
        or spell.get("toughness") is not None
        or spell.get("loyalty") is not None
    ):
        return True

    raw_oracle = str(spell.get("oracle_text") or "")
    cleaned = re.sub(r"\([^()]*\)", "", raw_oracle)
    non_cascade_lines = [
        line.strip()
        for line in cleaned.splitlines()
        if line.strip() and not re.match(r"^cascade\.?$", line.strip(), re.IGNORECASE)
    ]
    if not non_cascade_lines:
        return False

    body = " ".join(non_cascade_lines)
    if _CASCADE_ONLY_PUMP_RE.match(body):
        ctrl = spell.get("controller_seat_id")
        if ctrl is None:
            ctrl = spell.get("owner_seat_id")
        opp_creatures = [
            c
            for c in (state.get("battlefield") or [])
            if isinstance(c, dict)
            and not c.get("is_phased_out")
            and (
                c.get("controller_seat_id")
                if c.get("controller_seat_id") is not None
                else c.get("owner_seat_id")
            )
            == ctrl
            and is_creature_now(c)
        ]
        return bool(opp_creatures)
    return True


def cascade_counter_consequence(card: dict, state: dict) -> CascadeCounterConsequence | None:
    """Return structured CR 702.85a consequence for casting a pure spell-counter while Cascade is pending.

    Separates the mechanical rules fact (countering the original spell NEVER stops
    its Cascade trigger) from whether the play is a blanket strategic veto (ONLY
    when the original Cascade spell has zero independent board/game impact).
    """
    from arenamcp.stack_responses import _is_stack_ability, cascade_stack_warnings

    if not isinstance(card, dict) or not isinstance(state, dict) or menu_proves_empty_stack(state):
        return None
    warnings = cascade_stack_warnings(state)
    if not warnings:
        return None

    types = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    if not any(kind in types for kind in ("instant", "sorcery")):
        return None

    cast_text = "\n".join(line for line in _rules_lines(card.get("oracle_text")) if ":" not in line)
    if not cast_text or not _PURE_SPELL_COUNTER_RE.search(cast_text):
        return None
    if _ABILITY_COUNTER_RE.search(cast_text):
        return None

    # If modal with another live non-counter mode, leave the choice to the player/model.
    if re.search(r"\bchoose (?:one|two|up to)\b", cast_text, re.IGNORECASE) or "•" in cast_text:
        modes = [m for m in _cast_effects(card) if m]
        non_counter_modes = [m for m in modes if not _PURE_SPELL_COUNTER_RE.search(m)]
        live_other = [
            m
            for m in non_counter_modes
            if not (_POWER_ONLY_MODE.match(m) and not power_debuff_has_combat_use(state))
        ]
        if live_other:
            return None

    local = _local_seat(state)
    cascade_ids = {w.spell_id for w in warnings if w.spell_id is not None}
    cascade_names = {w.spell.lower() for w in warnings}
    opp_spells = [
        obj
        for obj in (state.get("stack") or [])
        if isinstance(obj, dict)
        and (obj.get("controller_seat_id") or obj.get("owner_seat_id")) not in (None, local)
        and not _is_stack_ability(obj)
    ]
    matched_spell: dict | None = None
    for spell in opp_spells:
        sid = spell.get("instance_id")
        sname = str(spell.get("name") or "").lower()
        is_cascade_parent = (sid is not None and sid in cascade_ids) or (
            sid is None and sname in cascade_names
        )
        if not is_cascade_parent:
            return None
        if matched_spell is None:
            matched_spell = spell

    warning = warnings[0]
    spell_name = warning.spell
    independent_impact = (
        _cascade_original_spell_has_independent_impact(matched_spell, state)
        if matched_spell is not None
        else False
    )
    rules_fact = (
        f"CR 702.85a: Countering {spell_name} does NOT stop its Cascade triggered ability "
        "already on the stack; Cascade will still resolve."
    )
    if independent_impact:
        advisory = (
            f"{rules_fact} Only counter {spell_name} if its own effect/body is worth countering "
            "despite Cascade resolving; otherwise pass to let Cascade resolve and counter the cascaded spell."
        )
    else:
        advisory = (
            f"Do not counter {spell_name} while its Cascade trigger is still on the stack — "
            "countering it does not stop Cascade and the original spell has no independent board impact; "
            "pass to let Cascade resolve and counter the cascaded spell instead"
        )
    return CascadeCounterConsequence(
        spell_name=spell_name,
        spell_id=warning.spell_id,
        trigger_id=warning.trigger_id,
        stops_cascade=False,
        original_spell_has_independent_impact=independent_impact,
        is_hard_veto=not independent_impact,
        rules_fact=rules_fact,
        advisory=advisory,
    )


def cascade_counter_wasted(card: dict, state: dict, *, strict_veto_only: bool = False) -> str:
    """Return CR 702.85a warning or strict veto for countering a Cascade spell while Cascade is pending.

    When ``strict_veto_only=True`` (used by ``unsafe_play_reason`` / option filtering),
    only hard-vetoes countering a blank/no-op Cascade enabler while preserving
    countering dangerous original Cascade spells for strategic evaluation.
    """
    consequence = cascade_counter_consequence(card, state)
    if consequence is None:
        return ""
    if strict_veto_only and not consequence.is_hard_veto:
        return ""
    return consequence.advisory


# --- 2. Temporary ETB / ability suppression guard (#30) -----------------------


def _permanent_lost_all_abilities(permanent: dict) -> bool:
    """Whether ``permanent`` itself shows stripped/overridden abilities (e.g. Oko Elk)."""
    if not isinstance(permanent, dict):
        return False
    if permanent.get("lost_all_abilities") or permanent.get("abilities_removed"):
        return True
    removed = {str(r).strip().lower() for r in (permanent.get("removed_abilities") or ())}
    if removed & {"all abilities", "all", "*"}:
        return True
    has_printed_text = bool(str(permanent.get("oracle_text") or "").strip())
    if (
        "ability_grp_ids" in permanent
        and not permanent.get("ability_grp_ids")
        and not permanent.get("granted_abilities")
        and not permanent.get("keywords")
        and not permanent.get("native_abilities_incomplete")
        and has_printed_text
    ):
        return True
    raw_subtypes = [
        str(s).strip().lower().removeprefix("subtype_")
        for s in (permanent.get("subtypes") or ())
        if str(s).strip()
    ]
    printed_type_line = str(permanent.get("type_line") or "").lower()
    if (
        raw_subtypes
        and all(sub in _TRANSFORM_SUBTYPES and sub not in printed_type_line for sub in raw_subtypes)
        and not permanent.get("keywords")
        and not permanent.get("ability_grp_ids")
        and not permanent.get("granted_abilities")
        and (
            permanent.get("modified_power") is not None
            or permanent.get("modified_toughness") is not None
            or bool(permanent.get("modified_types"))
            or bool(permanent.get("modified_name"))
            or bool(permanent.get("card_types"))
        )
    ):
        return True
    return False


def _standalone_static_lines(text: str) -> list[str]:
    """Return non-empty lowercase lines that are standalone static abilities (no ':' or trigger/if prefix)."""
    out: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or ":" in line or '"' in line or _STATIC_NON_TRIGGER_PREFIX_RE.match(line):
            continue
        out.append(line)
    return out


def temporary_creature_ability_suppressors(state: dict) -> list[dict]:
    """Active battlefield permanents removing all creature abilities temporarily (until end step/EOT).

    Only matches standalone static ability lines (ignoring unactivated ':' abilities
    and triggered/conditional lines). Permanent static suppressors without an end-step
    sacrifice or until-end-of-turn expiration are NOT included.
    """
    if not isinstance(state, dict):
        return []
    local = _local_seat(state)
    found: list[dict] = []
    for perm in state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        if _permanent_lost_all_abilities(perm):
            continue
        text = _clean_text_no_parens(perm.get("oracle_text") or "").lower()
        if not text:
            continue
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        has_end_step_expire = any(
            ":" not in line and _STATIC_END_STEP_EXPIRE_LINE_RE.match(line) for line in lines
        )
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        affects_ours = False
        for line in _standalone_static_lines(text):
            line_affects_ours = False
            if _OPP_CREATURES_LOSE_ALL_RE.search(line):
                line_affects_ours = local is None or ctrl != local
            elif _OWN_CREATURES_LOSE_ALL_RE.search(line):
                line_affects_ours = local is None or ctrl == local
            elif _CREATURES_LOSE_ALL_RE.search(line) and not _QUALIFIED_CREATURES_LOSE_RE.search(line):
                line_affects_ours = True
            if line_affects_ours and (has_end_step_expire or _UNTIL_EOT_LOSE_ALL_RE.search(line)):
                affects_ours = True
                break
        if affects_ours:
            found.append(perm)
    return found


def creature_relies_on_entry_abilities(card: dict) -> bool:
    """Whether a creature has an ETB trigger, 'as ~ enters' replacement, or positive enters-with counters.

    Excludes vanilla/keyword-only creatures, 'enters tapped' only, pure 'enters or attacks'
    value bodies, self-sacrifice ETB drawbacks, and downside-ETB lines ('you lose',
    'skip your next', 'opponent creates', self-sacrifice).
    """
    if not isinstance(card, dict):
        return False
    types = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    if "creature" not in types:
        return False
    text = _clean_text_no_parens(card.get("oracle_text") or "")
    if not text:
        return False
    subject = _self_subject_re_part(card)
    self_sac_etb = re.compile(
        rf"\b(?:when\s+{subject}\s+enters(?: the battlefield)?|"
        rf"if\s+{subject}\s+would\s+enter(?: the battlefield)?),\s*sacrifice\s+(?:it|{subject})\b",
        re.IGNORECASE,
    )
    if self_sac_etb.search(text):
        return False
    as_enters = re.compile(
        rf"\bas\s+{subject}\s+enters(?: the battlefield)?\b"
        rf"|\byou may have\s+{subject}\s+enter(?: the battlefield)?\s+as\s+a\s+copy\b",
        re.IGNORECASE,
    )
    when_enters = re.compile(
        rf"\bwhen(?:ever)?\s+{subject}\s+enters(?: the battlefield)?,\s*(?P<effect>.+)",
        re.IGNORECASE,
    )
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or ":" in line:
            continue
        if as_enters.search(line) and not _DOWNSIDE_ETB_EFFECT_RE.search(line):
            return True
        if _POSITIVE_ENTERS_COUNTERS_RE.search(line):
            return True
        match = when_enters.search(line)
        if match and not _DOWNSIDE_ETB_EFFECT_RE.search(match.group("effect")):
            return True
    return False


def temporary_etb_suppression_reason(card: dict, state: dict) -> str:
    """Guard against casting an ETB / as-enters creature while a temporary ability suppressor is active."""
    if not creature_relies_on_entry_abilities(card):
        return ""
    suppressors = temporary_creature_ability_suppressors(state)
    if not suppressors:
        return ""
    supp_names = ", ".join(dict.fromkeys(str(p.get("name") or "ability suppressor") for p in suppressors))
    card_name = str(card.get("name") or "this creature")
    return (
        f"Temporary ability suppressor ({supp_names}) removes all creature abilities until end step — "
        f"casting {card_name} now blanks its entry abilities; wait until next turn"
    )


def temporary_etb_suppression_note(state: dict) -> str:
    """Prompt advisory when a temporary ability suppressor is on board and hand holds entry creatures."""
    suppressors = temporary_creature_ability_suppressors(state)
    if not suppressors:
        return ""
    affected = list(
        dict.fromkeys(
            str(c.get("name") or "?")
            for c in (state.get("hand") or ())
            if isinstance(c, dict) and creature_relies_on_entry_abilities(c)
        )
    )
    supp_names = ", ".join(dict.fromkeys(str(p.get("name") or "ability suppressor") for p in suppressors))
    if affected:
        return (
            f"TEMPORARY ABILITY SUPPRESSION: {supp_names} removes all creature abilities until end step. "
            f"Hold entry-ability creatures ({', '.join(affected)}) until next turn so their ETB/as-enters abilities work."
        )
    return (
        f"TEMPORARY ABILITY SUPPRESSION: {supp_names} removes all creature abilities until end step — "
        "avoid casting creatures that rely on ETB or as-enters abilities this turn."
    )


# --- 3. Player protection-from-everything & indestructible target discipline (#26) ---


def _board_strips_indestructible(permanent: dict, battlefield: list[dict] | None) -> bool:
    """Whether an active board permanent strips ``permanent``'s abilities or Indestructible."""
    if not battlefield:
        return False
    perm_ctrl = permanent.get("controller_seat_id")
    if perm_ctrl is None:
        perm_ctrl = permanent.get("owner_seat_id")
    perm_id = permanent.get("instance_id")
    perm_is_creature = is_creature_now(permanent)

    for source in battlefield:
        if not isinstance(source, dict) or source is permanent or source.get("is_phased_out"):
            continue
        if _permanent_lost_all_abilities(source):
            continue
        rules = _clean_text_no_parens(source.get("oracle_text") or "").lower()
        if not rules:
            continue
        if (
            "indestructible" not in rules
            and "lose all abilities" not in rules
            and "loses all abilities" not in rules
        ):
            continue
        src_ctrl = source.get("controller_seat_id")
        if src_ctrl is None:
            src_ctrl = source.get("owner_seat_id")

        # Attached Aura/Equipment stripping abilities or indestructible.
        att_id = source.get("attached_to_id")
        if att_id is None:
            att_id = source.get("parent_instance_id")
        if perm_id is not None and att_id == perm_id:
            if any(
                _ATTACHED_LOSES_ABILITIES_OR_INDESTRUCTIBLE_RE.search(line)
                for line in _standalone_static_lines(rules)
            ):
                return True

        # Standalone static "creatures lose all abilities" (Dress Down / Humility) — creatures only.
        if perm_is_creature:
            for line in _standalone_static_lines(rules):
                if _OPP_CREATURES_LOSE_ALL_RE.search(line):
                    if perm_ctrl is None or src_ctrl is None or perm_ctrl != src_ctrl:
                        return True
                elif _OWN_CREATURES_LOSE_ALL_RE.search(line):
                    if perm_ctrl is None or src_ctrl is None or perm_ctrl == src_ctrl:
                        return True
                elif _CREATURES_LOSE_ALL_RE.search(line) and not _QUALIFIED_CREATURES_LOSE_RE.search(line):
                    return True

        # Board "lose hexproof and indestructible" / "lose indestructible" effects (e.g. Shadowspear).
        if "indestructible" in rules:
            if _OPP_PERMS_LOSE_INDESTRUCTIBLE_RE.search(rules):
                if perm_ctrl is None or src_ctrl is None or perm_ctrl != src_ctrl:
                    return True
            if perm_is_creature and _OPP_CREATURES_LOSE_INDESTRUCTIBLE_RE.search(rules):
                if perm_ctrl is None or src_ctrl is None or perm_ctrl != src_ctrl:
                    return True
            for line in _standalone_static_lines(rules):
                if (
                    _ALL_PERMS_LOSE_INDESTRUCTIBLE_RE.search(line)
                    and "opponents control" not in line
                    and "you control" not in line
                ):
                    return True
                if (
                    perm_is_creature
                    and _ALL_CREATURES_LOSE_INDESTRUCTIBLE_RE.search(line)
                    and "opponents control" not in line
                    and "you control" not in line
                ):
                    return True
    return False


def is_permanent_indestructible(
    permanent: dict,
    battlefield: list[dict] | None = None,
) -> bool:
    """Whether ``permanent`` (creature, artifact, enchantment, planeswalker) currently has Indestructible."""
    if not isinstance(permanent, dict):
        return False
    bf = battlefield.get("battlefield") if isinstance(battlefield, dict) else battlefield
    if _board_strips_indestructible(permanent, bf):
        return False
    ability_ids = permanent.get("ability_grp_ids") or ()
    has_id = any(
        isinstance(gid, int) and not isinstance(gid, bool) and gid == INDESTRUCTIBLE_ABILITY_GRP_ID
        for gid in ability_ids
    )
    granted = any("indestructible" in str(g).lower() for g in (permanent.get("granted_abilities") or ()))
    removed = {str(r).strip().lower() for r in (permanent.get("removed_abilities") or ())}
    if (removed & {"all abilities", "all", "*", "indestructible"}) and not (has_id or granted):
        return False
    if has_id or granted:
        return True
    if _permanent_lost_all_abilities(permanent):
        return False
    return has_combat_keyword(permanent, "indestructible")


def can_destroy_permanent(
    permanent: dict,
    battlefield: list[dict] | None = None,
) -> bool:
    """Whether a 'destroy' effect can actually destroy ``permanent`` (False when Indestructible)."""
    return not is_permanent_indestructible(permanent, battlefield=battlefield)


def _state_with_normalized_basic_lands(state: dict) -> dict:
    if "battlefield" not in state:
        return state
    normalized_bf = [
        (
            {**p, "oracle_text": ""}
            if isinstance(p, dict) and p.get("oracle_text") is None and _is_basic_land(p)
            else p
        )
        for p in (state.get("battlefield") or ())
    ]
    return {**state, "battlefield": normalized_bf}


def _has_storm_card_in_hand(state: dict, *, exclude_card: dict | None = None) -> bool:
    for held in state.get("hand") or ():
        if not isinstance(held, dict):
            continue
        if exclude_card is not None and _is_same_card(held, exclude_card):
            continue
        if any(
            str(k).strip().lower().removeprefix("keyword_") == "storm" for k in (held.get("keywords") or ())
        ):
            return True
        cleaned = _clean_text_no_parens(held.get("oracle_text") or "")
        if any(re.match(r"^storm\b", line.strip(), re.IGNORECASE) for line in cleaned.splitlines()):
            return True
    return False


_SUPERTYPE_WORDS = frozenset({"legendary", "basic", "snow", "world", "ongoing"})


def _effective_type_line_view(perm: dict) -> dict:
    """Shallow view with live ``card_types`` reflected in ``type_line`` for target matching."""
    ctypes = perm.get("card_types")
    if isinstance(ctypes, list) and ctypes:
        printed = str(perm.get("type_line") or "")
        printed_left, _sep, printed_subs = printed.partition("—")
        supers = [str(s).removeprefix("SuperType_") for s in (perm.get("super_types") or ()) if s]
        if not supers and printed_left:
            supers = [tok for tok in printed_left.split() if tok.lower() in _SUPERTYPE_WORDS]
        live_types = [str(t).removeprefix("CardType_") for t in ctypes if t]
        live_left = " ".join([*supers, *live_types])
        subtypes = [str(s).removeprefix("SubType_") for s in (perm.get("subtypes") or ()) if s]
        if subtypes:
            live = f"{live_left} — {' '.join(subtypes)}"
        elif printed_subs.strip():
            live = f"{live_left} — {printed_subs.strip()}"
        else:
            live = live_left
        return {**perm, "type_line": live}
    return perm


def destroy_removal_targets_indestructible_only(
    card: dict,
    state: dict,
    *,
    activation: bool = False,
    metadata: dict | None = None,
) -> str:
    """Block pure 'destroy target ...' instant/sorcery removal or activation when every matching opposing target is Indestructible."""
    if not isinstance(card, dict) or not isinstance(state, dict):
        return ""
    local_seat = _local_seat(state)
    if local_seat is None:
        return ""
    if activation:
        _cost, effect = _offered_ability(card, metadata)
        oracle = _clean_text_no_parens(effect).lower()
        if not oracle:
            return ""
    else:
        types = f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
        if not any(kind in types for kind in ("instant", "sorcery")):
            return ""
        if any(
            perm in types
            for perm in ("creature", "artifact", "enchantment", "planeswalker", "land", "battle")
        ):
            return ""
        if _has_spell_cast_payoff(_state_with_normalized_basic_lands(state), card) or _has_storm_card_in_hand(
            state, exclude_card=card
        ):
            return ""
        oracle = _clean_text_no_parens(
            "\n".join(line for line in _rules_lines(card.get("oracle_text")) if ":" not in line)
        ).lower()
    if not _DESTROY_CLAUSE_RE.search(oracle) or re.search(r"\bexile\b", oracle):
        return ""
    if any(
        phrase in oracle
        for phrase in (
            "choose ",
            "you may",
            "up to",
            "any target",
            "target player",
            "return it",
            "return that",
        )
    ):
        return ""
    # Allow if there is an unconditional non-destroy payoff (draw, tokens, life gain, burn).
    without_if_destroyed = re.sub(r"\bif [^.\n]*destroyed this way[^.\n]*\.?", "", oracle)
    if _DESTROY_SECONDARY_VALUE_RE.search(without_if_destroyed):
        return ""

    requirements = RulesEngine._infer_target_requirements(oracle)
    if requirements["player_target"] or requirements["must_control"] == "you":
        return ""
    if requirements["zones"] - {"battlefield"} or not (
        requirements["types"] or requirements["permanent_target"]
    ):
        return ""

    bf = list(state.get("battlefield") or ())
    opposing_pairs: list[tuple[dict, dict]] = []
    for permanent in bf:
        if not isinstance(permanent, dict) or permanent.get("is_phased_out"):
            continue
        ctrl = permanent.get("controller_seat_id")
        if ctrl is None:
            ctrl = permanent.get("owner_seat_id")
        if ctrl is None or ctrl == local_seat:
            continue
        opposing_pairs.append((permanent, _effective_type_line_view(permanent)))
    if not opposing_pairs or any(not view.get("type_line") for _orig, view in opposing_pairs):
        return ""

    orig_by_view = {id(view): orig for orig, view in opposing_pairs}
    matched_views = RulesEngine._match_battlefield_targets(
        [view for _orig, view in opposing_pairs], local_seat, None, requirements
    )
    if not matched_views:
        return ""
    matched = [orig_by_view[id(v)] for v in matched_views]
    if all(is_permanent_indestructible(p, battlefield=bf) for p in matched):
        names = ", ".join(dict.fromkeys(str(p.get("name") or "permanent") for p in matched))
        return f"all matching opposing target(s) ({names}) are indestructible; 'destroy' will not remove them"
    return ""


def indestructible_destroy_target_warning(
    source: dict,
    target: dict,
    *,
    activation: bool = False,
    metadata: dict | None = None,
    battlefield: list[dict] | None = None,
) -> str:
    """Warn before targeting an Indestructible permanent with any 'destroy' ETB, mode, or removal."""
    if not isinstance(source, dict) or not isinstance(target, dict):
        return ""
    if not is_permanent_indestructible(target, battlefield=battlefield):
        return ""
    if activation:
        _cost, raw = _offered_ability(source, metadata)
    else:
        raw = str(source.get("oracle_text") or "")
    text = _clean_text_no_parens(raw).lower()
    if not _DESTROY_CLAUSE_RE.search(text):
        return ""
    # If the same sentence/effect also exiles instead of destroying, do not warn.
    destroy_sentences = [
        s for s in re.split(r"[.\n•]+", text) if _DESTROY_CLAUSE_RE.search(s) and "exile" not in s
    ]
    if not destroy_sentences:
        return ""
    tname = str(target.get("name") or "target permanent")
    sname = str(source.get("name") or "this destroy effect")
    return f"{tname} is indestructible — {sname}'s destroy effect will not destroy it"


def destroy_etb_indestructible_note(state: dict) -> str:
    """Advisory warning when hand holds a destroy ETB/modal card and all matching opposing targets are indestructible."""
    if not isinstance(state, dict):
        return ""
    local_seat = _local_seat(state)
    if local_seat is None:
        return ""
    bf = list(state.get("battlefield") or ())
    opposing_pairs = [
        (p, _effective_type_line_view(p))
        for p in bf
        if isinstance(p, dict)
        and not p.get("is_phased_out")
        and (
            p.get("controller_seat_id") if p.get("controller_seat_id") is not None else p.get("owner_seat_id")
        )
        not in (None, local_seat)
    ]
    if not opposing_pairs or any(not view.get("type_line") for _orig, view in opposing_pairs):
        return ""
    orig_by_view = {id(view): orig for orig, view in opposing_pairs}
    opposing_views = [view for _orig, view in opposing_pairs]
    notes: list[str] = []
    for card in state.get("hand") or ():
        if not isinstance(card, dict):
            continue
        text = _clean_text_no_parens(card.get("oracle_text") or "").lower()
        if not _DESTROY_CLAUSE_RE.search(text):
            continue
        destroy_clauses = [
            s.strip() for s in re.split(r"[.\n•]+", text) if _DESTROY_CLAUSE_RE.search(s) and "exile" not in s
        ]
        if not destroy_clauses:
            continue
        for clause in destroy_clauses:
            norm_clause = re.sub(r"\bdestroy\s+up to (?:one|two|\d+)\s+target\b", "destroy target", clause)
            reqs = RulesEngine._infer_target_requirements(norm_clause)
            if reqs["player_target"] or reqs["must_control"] == "you" or reqs["zones"] - {"battlefield"}:
                continue
            if not (reqs["types"] or reqs["permanent_target"]):
                continue
            matched_views = RulesEngine._match_battlefield_targets(opposing_views, local_seat, None, reqs)
            matched = [orig_by_view[id(v)] for v in matched_views]
            if matched and all(is_permanent_indestructible(p, battlefield=bf) for p in matched):
                t_names = ", ".join(dict.fromkeys(str(p.get("name") or "permanent") for p in matched))
                c_name = str(card.get("name") or "destroy effect")
                notes.append(
                    f"INDESTRUCTIBLE TARGET WARNING: Opposing {t_names} has Indestructible — "
                    f"{c_name}'s destroy effect will not destroy it."
                )
                break
    return "\n".join(dict.fromkeys(notes))


def protected_player_damage_wasted(
    card: dict,
    state: dict,
    *,
    activation: bool = False,
    metadata: dict | None = None,
) -> str:
    """Block player-only damage/burn/fling against an opponent with confirmed protection from everything.

    Never blocks:
    - unconfirmed Path C protection fallbacks (advisory-only via ``player_protection_advisory_note``),
    - untargeted life loss ('each opponent loses N life', which bypasses protection),
    - unpreventable damage ('damage can't be prevented'),
    - spells/activations with secondary non-damage payoffs (draw, tokens, life gain),
    - 'any target' damage/fling when an opposing creature or planeswalker can be targeted.
    """
    from arenamcp.combat_protection import damage_to_player_prevented, unprotected_opponent_planeswalkers
    from arenamcp.player_protection import opponent_has_protection_from_everything

    if not isinstance(card, dict) or not isinstance(state, dict):
        return ""
    opp = _opponent_seat(state)
    if opp is None or not opponent_has_protection_from_everything(state, confirmed_only=True):
        return ""
    if activation:
        _cost, raw = _offered_ability(card, metadata)
        text = _clean_text_no_parens(raw).lower()
    else:
        types = f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
        if not any(kind in types for kind in ("instant", "sorcery")):
            return ""
        text = _clean_text_no_parens(
            "\n".join(line for line in _rules_lines(card.get("oracle_text")) if ":" not in line)
        ).lower()
    if not text or _NON_DAMAGE_SPELL_VALUE_RE.search(text) or "choose " in text:
        return ""

    # Targeted opponent life loss is still illegal because protection prevents targeting.
    if _TARGET_OPPONENT_ONLY_LOSS_RE.search(text) and "any target" not in text and "creature" not in text:
        return "opponent has protection from everything and cannot be targeted"

    if not damage_to_player_prevented(state, opp, card, confirmed_only=True):
        return ""

    if _PLAYER_ONLY_DAMAGE_RE.search(text) and not re.search(
        r"\b(?:creature|planeswalker|any target)\b", text
    ):
        return "opponent has protection from everything — player-only damage deals 0 damage"

    # Sacrifice-creature fling aimed at any target with zero opposing creatures/planeswalkers.
    if _ANY_TARGET_FLING_RE.search(text):
        has_opp_target = bool(_opposing_creatures(state) or unprotected_opponent_planeswalkers(state, opp))
        if not has_opp_target:
            return (
                "opponent has protection from everything and no opposing creatures or planeswalkers — "
                "flinging at a protected player sacrifices your creature for 0 damage"
            )
    return ""


def player_protection_advisory_note(state: dict) -> str:
    """Concise prompt warning when the opponent has active protection from everything."""
    from arenamcp.combat_protection import protected_player_combat_warning

    return protected_player_combat_warning(state)


# --- 4. Exiling self-sacrificing recursive creatures on the stack (#31) -------


def target_worth_exiling_before_self_sacrifice(target: dict, state: dict) -> bool:
    """True when ``target`` has a self-sacrifice ETB on the stack AND graveyard recursion.

    Control: returns False for non-recursive self-sacrificing creatures so they
    do not receive exile-in-response urgency.
    """
    from arenamcp.stack_responses import creature_graveyard_recursion, self_sacrifice_etb_on_stack

    return bool(creature_graveyard_recursion(target)) and self_sacrifice_etb_on_stack(target, state)


def should_preserve_exile_on_stack_sacrifice(card: dict, state: dict) -> bool:
    """True when ``card`` exiles a creature/permanent and an opposing recursive self-sacrificer is on board."""
    from arenamcp.stack_responses import _can_exile_creature_at_instant_speed, recursive_sacrifice_targets

    if not isinstance(card, dict) or not isinstance(state, dict):
        return False
    targets = recursive_sacrifice_targets(state)
    if not targets:
        return False
    return any(_can_exile_creature_at_instant_speed(card, target) for target, _kind in targets)


# --- 5. Empty-hand looting guard with discard-payoff exception (#16) ----------


def looting_draw_discard_counts(card: dict) -> tuple[int, int] | None:
    """Return ``(draw_n, discard_n)`` for a pure net-negative ``draw N, discard M`` (M >= N) spell."""
    if not isinstance(card, dict):
        return None
    types = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    if not any(kind in types for kind in ("instant", "sorcery")):
        return None
    if any(
        perm in types for perm in ("creature", "artifact", "enchantment", "planeswalker", "land", "battle")
    ):
        return None
    cleaned = _clean_text_no_parens(card.get("oracle_text") or "")
    if not cleaned:
        return None
    effect_lines = [
        line.strip()
        for line in cleaned.splitlines()
        if line.strip() and ":" not in line and not _LOOT_IGNORED_KEYWORD_LINE_RE.match(line.strip())
    ]
    if len(effect_lines) != 1:
        return None
    line = effect_lines[0]
    if re.search(r"\b(?:may|unless|choose|target)\b", line, re.IGNORECASE):
        return None
    match = _LOOT_LINE_RE.fullmatch(line)
    if not match:
        return None
    draw_n = _parse_small_number(match.group("draw"))
    disc_raw = match.group("disc").strip().lower()
    disc_n = draw_n if disc_raw == "that many" else _parse_small_number(disc_raw)
    if draw_n is None or disc_n is None or draw_n < 1 or disc_n < draw_n:
        return None
    return draw_n, disc_n


def _is_basic_land(perm: dict) -> bool:
    tl = str(perm.get("type_line") or "").lower()
    if "basic" in tl and "land" in tl:
        return True
    supers = {str(s).lower().removeprefix("supertype_") for s in (perm.get("super_types") or ())}
    return "basic" in supers and _is_land_card(perm)


def has_active_discard_payoff(state: dict, *, exclude_card: dict | None = None) -> bool:
    """Whether our board, remaining hand, or graveyard provides a payoff for looting/discarding."""
    if not isinstance(state, dict):
        return False
    local = _local_seat(state)
    if local is None:
        return True
    check_state = _state_with_normalized_basic_lands(state)
    if exclude_card and _has_spell_cast_payoff(check_state, exclude_card):
        return True
    for perm in check_state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        if ctrl != local:
            continue
        if _permanent_lost_all_abilities(perm):
            continue
        if any(
            str(k).strip().lower().removeprefix("keyword_") in _GRAVEYARD_FUEL_KEYWORDS
            for k in (perm.get("keywords") or ())
        ):
            return True
        raw = perm.get("oracle_text")
        if raw is None:
            return True
        text = _clean_text_no_parens(raw)
        if _OWN_DISCARD_PAYOFF_RE.search(text) or _GRAVEYARD_FUEL_PAYOFF_RE.search(text):
            return True
    for held in state.get("hand") or ():
        if not isinstance(held, dict):
            continue
        if exclude_card is not None and _is_same_card(held, exclude_card):
            continue
        if any(
            str(k).strip().lower().removeprefix("keyword_") in _HAND_SYNERGY_KEYWORDS
            for k in (held.get("keywords") or ())
        ):
            return True
        htext = _clean_text_no_parens(held.get("oracle_text") or "")
        if _HAND_DISCARD_SYNERGY_RE.search(htext) or _GRAVEYARD_FUEL_PAYOFF_RE.search(htext):
            return True
    for gy in state.get("graveyard") or ():
        if not isinstance(gy, dict):
            continue
        owner = gy.get("owner_seat_id")
        if owner is not None and owner != local:
            continue
        if exclude_card is not None and _is_same_card(gy, exclude_card):
            continue
        if any(
            str(k).strip().lower().removeprefix("keyword_") in _GRAVEYARD_FUEL_KEYWORDS
            for k in (gy.get("keywords") or ())
        ):
            return True
        gtext = _clean_text_no_parens(gy.get("oracle_text") or "")
        if _GY_FLASHBACK_REANIMATION_RE.search(gtext) or _GRAVEYARD_FUEL_PAYOFF_RE.search(gtext):
            return True
    return False


def empty_hand_looting_wasted(card: dict, state: dict) -> str:
    """Block casting net-negative looting (draw N, discard M >= N) that empties hand with no payoff."""
    if not isinstance(card, dict) or not isinstance(state, dict) or "hand" not in state:
        return ""
    if state.get("hand_complete") is False:
        return ""
    if (state.get("hand_coverage") or {}).get("complete") is False:
        return ""
    hand_cards = state.get("hand") or ()
    hand_count = state.get("hand_count")
    if isinstance(hand_count, int) and not isinstance(hand_count, bool) and hand_count > len(hand_cards):
        return ""
    counts = looting_draw_discard_counts(card)
    if counts is None:
        return ""
    draw_n, disc_n = counts
    other_hand = [c for c in hand_cards if isinstance(c, dict) and not _is_same_card(c, card)]
    if len(other_hand) + draw_n - disc_n > 0:
        return ""
    if has_active_discard_payoff(state, exclude_card=card):
        return ""
    name = str(card.get("name") or "this looting spell")
    return (
        f"{name} draws {draw_n} and discards {disc_n} with {len(other_hand)} other card(s) in hand, "
        "leaving 0 cards in hand and no active discard payoff"
    )


# --- 6. Open {1}{B} draw-punisher warning & non-draw selection (#39) ----------


def is_draw_punisher_format(state: dict) -> bool:
    """True for Eternal/Cube/Timeless/Historic formats where flash {1}{B} draw punishers exist."""
    if not isinstance(state, dict):
        return False
    raw = " ".join(
        str(state.get(k) or "") for k in ("format_name", "event_id", "event_name", "format")
    ).strip()
    if not raw:
        return False
    if _DRAW_PUNISHER_FORMAT_RE.search(raw):
        return True
    # Also match compound Arena event IDs like "CubeDraft_Powered_20261215" or "Timeless_Ladder".
    low = raw.lower()
    return any(
        tok in low for tok in ("timeless", "historic", "cube", "eternal", "legacy", "vintage", "modern")
    )


def _format_label(state: dict) -> str:
    for key in ("format_name", "event_id", "event_name", "format"):
        val = str(state.get(key) or "").strip()
        if val:
            return val
    return ""


def opponent_has_open_1b(state: dict) -> tuple[bool, int]:
    """Return ``(has_open_1b, total_open_mana)`` for an opponent with Black sources & >=2 open mana."""
    if not isinstance(state, dict):
        return False, 0
    opp = _opponent_seat(state)
    if opp is None:
        return False, 0
    zones = state.get("zones") or {}
    opp_hand = zones.get("opponent_hand_count")
    opp_hand_src = zones.get("opponent_hand_count_source")
    if (
        isinstance(opp_hand, int)
        and not isinstance(opp_hand, bool)
        and opp_hand <= 0
        and opp_hand_src != "unknown"
    ):
        return False, 0

    from arenamcp.mulligan_policy import _land_colors

    total_open = 0
    has_black = False
    turn_num = (state.get("turn") or {}).get("turn_number")

    for player in state.get("players") or ():
        if not isinstance(player, dict) or player.get("seat_id") != opp:
            continue
        pool = player.get("mana_pool") or {}
        if isinstance(pool, dict):
            for color, amount in pool.items():
                if isinstance(amount, int) and not isinstance(amount, bool) and amount > 0:
                    total_open += amount
                    if str(color).strip().upper() in ("B", "BLACK"):
                        has_black = True

    for perm in state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out") or perm.get("is_tapped"):
            continue
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        if ctrl != opp:
            continue
        oracle = _clean_text_no_parens(perm.get("oracle_text") or "")
        if _CREATURE_UNUSABLE_MANA_RE.search(oracle):
            continue
        tline = str(perm.get("type_line") or "").lower()
        ctypes = {str(t).lower().removeprefix("cardtype_") for t in (perm.get("card_types") or ())}
        is_land = "land" in tline or "land" in ctypes
        is_creature = "creature" in tline or "creature" in ctypes
        if is_creature:
            sick = bool(
                perm.get("summoning_sickness")
                or (
                    isinstance(turn_num, int)
                    and not isinstance(turn_num, bool)
                    and perm.get("turn_entered_battlefield") == turn_num
                )
            )
            if sick and not has_combat_keyword(perm, "haste"):
                continue
        if not is_land:
            if not (re.search(r":\s*add\b", oracle, re.IGNORECASE) or perm.get("color_production")):
                continue
        colors = set(_land_colors(perm))
        for raw_c in perm.get("color_production") or ():
            tok = str(raw_c).strip().upper().removeprefix("MANACOLOR_").removeprefix("COLOR_")
            if tok in ("B", "BLACK"):
                colors.add("B")
            elif tok in ("W", "U", "R", "G", "C", "ANY"):
                colors.add(tok)
        if not colors and re.search(r"\bswamp\b|\{b\}|mana of any color", oracle, re.IGNORECASE):
            colors.add("B")
        if (
            is_land
            and not colors
            and oracle
            and not re.search(r"\badd\b|search your library", oracle, re.IGNORECASE)
        ):
            continue
        if "B" in colors or "ANY" in colors:
            has_black = True
        total_open += 1

    return (total_open >= 2 and has_black), total_open


_IMMEDIATE_PERMANENT_DRAW_LINE_RE = re.compile(
    r"^(?:when(?:ever)?\s+[^,\n]*?\b(?:enters(?: the battlefield)?|you cast)\b|i\s*[—–-])",
    re.IGNORECASE,
)
_LATER_SAGA_CHAPTER_RE = re.compile(r"^(?:ii|iii|iv|v|vi)\s*[—–-]", re.IGNORECASE)


def _line_raw_draw_count(line: str) -> int:
    total = 0
    for match in _RAW_DRAW_RE.finditer(line):
        tok = match.group("n").strip().lower()
        if tok == "x":
            total += 2
        else:
            parsed = _parse_small_number(tok)
            if parsed:
                total += parsed
    return total


def spell_raw_draw_count(card: dict) -> int:
    """Count cards explicitly drawn by casting ``card`` (0 for non-draw 'put into hand' selection).

    For permanents, never sums separate triggers across lines (e.g. an ETB draw
    plus a dies draw counts only the immediate cast/ETB draw event, not 2).
    """
    if not isinstance(card, dict):
        return 0
    lines = [
        cleaned.strip()
        for raw in _rules_lines(card.get("oracle_text"))
        if ":" not in raw and (cleaned := _clean_text_no_parens(raw)).strip()
    ]
    if not lines:
        return 0
    types = (
        f"{card.get('type_line') or ''} {' '.join(str(t) for t in (card.get('card_types') or []))}".lower()
    )
    is_permanent = any(
        perm in types for perm in ("creature", "artifact", "enchantment", "planeswalker", "land", "battle")
    )
    if is_permanent:
        immediate_counts = [
            _line_raw_draw_count(line)
            for line in lines
            if _IMMEDIATE_PERMANENT_DRAW_LINE_RE.match(line)
            or (not _STATIC_NON_TRIGGER_PREFIX_RE.match(line) and not _LATER_SAGA_CHAPTER_RE.match(line))
        ]
        return max(immediate_counts, default=0)
    bullet_counts: list[int] = []
    non_bullet_total = 0
    for line in lines:
        if line.startswith("•"):
            bullet_counts.append(_line_raw_draw_count(line))
        else:
            non_bullet_total += _line_raw_draw_count(line)
    return non_bullet_total + max(bullet_counts, default=0)


def is_non_draw_card_selection(card: dict) -> bool:
    """True when ``card`` looks at/reveals library cards and puts cards into hand WITHOUT drawing."""
    if not isinstance(card, dict) or spell_raw_draw_count(card) > 0:
        return False
    text = _clean_text_no_parens(
        "\n".join(line for line in _rules_lines(card.get("oracle_text")) if ":" not in line)
    )
    return bool(text and _NON_DRAW_SELECTION_RE.search(text))


def classify_draw_punisher_exposure(card: dict, state: dict) -> str:
    """Classify ``card`` under open {1}{B} draw-punisher risk.

    Returns ``'immune_non_draw_selection'`` for non-draw library-to-hand selection
    (immune to draw triggers), ``'multi_draw_risk'`` for raw multi-draw spells when
    an Eternal/Cube/Timeless/Historic opponent holds {1}{B} open, or ``''``.
    """
    if is_non_draw_card_selection(card):
        return "immune_non_draw_selection"
    if not is_draw_punisher_format(state):
        return ""
    has_1b, _open_mana = opponent_has_open_1b(state)
    if not has_1b:
        return ""
    if spell_raw_draw_count(card) >= 2:
        return "multi_draw_risk"
    return ""


def draw_punisher_advisory(state: dict) -> DrawPunisherAdvisory | None:
    """Return structured advisory when opponent holds {1}{B} open in a draw-punisher format and we hold multi-draw."""
    if not is_draw_punisher_format(state):
        return None
    has_1b, open_mana = opponent_has_open_1b(state)
    if not has_1b:
        return None
    hand = [c for c in (state.get("hand") or ()) if isinstance(c, dict)]
    multi_draws = tuple(
        dict.fromkeys(str(c.get("name") or "?") for c in hand if spell_raw_draw_count(c) >= 2)
    )
    if not multi_draws:
        return None
    non_draws = tuple(dict.fromkeys(str(c.get("name") or "?") for c in hand if is_non_draw_card_selection(c)))
    turn = state.get("turn") or {}
    local = _local_seat(state)
    phase = str(turn.get("phase") or "").lower()
    step = str(turn.get("step") or "").lower()
    opp_passed_open = local is not None and (
        turn.get("active_player") == local or "end" in phase or "end" in step
    )
    return DrawPunisherAdvisory(
        open_mana=open_mana,
        multi_draw_spells=multi_draws,
        non_draw_selection_spells=non_draws,
        format_label=_format_label(state),
        opponent_passed_open=opp_passed_open,
    )


def draw_punisher_warning_note(state: dict) -> str:
    """Concise advisory warning before firing raw multi-draw into open {1}{B} in Eternal/Cube/Timeless/Historic."""
    adv = draw_punisher_advisory(state)
    if adv is None:
        return ""
    draws = ", ".join(adv.multi_draw_spells)
    posture = "passed with" if adv.opponent_passed_open else "has"
    if adv.non_draw_selection_spells:
        immune = ", ".join(adv.non_draw_selection_spells)
        return (
            f"OPEN {{1}}{{B}} DRAW-PUNISHER WARNING: Opponent {posture} {{1}}{{B}} open "
            f"({adv.open_mana} open mana with Black) in {adv.format_label} — firing raw multi-draw "
            f"({draws}) risks a flash draw-punisher. Non-draw selection ({immune}) puts cards into "
            "your hand without drawing and is immune to draw triggers."
        )
    return (
        f"OPEN {{1}}{{B}} DRAW-PUNISHER WARNING: Opponent {posture} {{1}}{{B}} open "
        f"({adv.open_mana} open mana with Black) in {adv.format_label} — firing raw multi-draw "
        f"({draws}) risks a flash draw-punisher (unlike non-draw 'put into your hand' selection, "
        "raw draws trigger draw punishers)."
    )


# --- Flash-protection timing lattice & symmetric equalizer facts -------------

TIMING_CAST_NOW_MAIN = "CAST_NOW_MAIN_PHASE"
TIMING_CAST_NOW_PRECOMBAT = "CAST_NOW_PRECOMBAT"
TIMING_CAST_AFTER_BLOCKS = "CAST_AFTER_BLOCKS"
TIMING_CAST_IN_RESPONSE = "CAST_IN_RESPONSE"
TIMING_CAST_END_STEP = "CAST_END_STEP"
TIMING_HOLD_OPPONENT_TURN = "HOLD_THROUGH_OPPONENT_TURN"
TIMING_DEFER_NEXT_TURN = "DEFER_TO_NEXT_TURN"

_FLASH_PROTECTION_RE = re.compile(
    r"\b(?:hexproof|indestructible|shroud|protection from|ward|shield counter|phases? out)\b",
    re.IGNORECASE,
)
_ENCHANTED_PT_RE = re.compile(
    r"\benchanted creature gets \+(\d+)/\+(\d+)\b",
    re.IGNORECASE,
)
_PERM_COUNTER_PT_RE = re.compile(
    r"\bput (?:(?P<word>a|an|one|two|three)|(?P<num>\d+)) \+1/\+1 counters? on (?:target|that) creature\b",
    re.IGNORECASE,
)
_ROLE_BUFF_RE = re.compile(
    r"\bcreate a (?:royal|monster|hero|wicked|young hero|virtuous) role token attached to\b",
    re.IGNORECASE,
)
_ENCHANTMENT_SYNERGY_RE = re.compile(
    r"\b(?:eerie|constellation|heroic|valiant|modified)\b"
    r"|\bwhenever an enchantment (?:you control )?enters\b"
    r"|\bwhenever you cast an? (?:enchantment|aura)\b"
    r"|\bfor each enchantment\b"
    r"|\bwhenever\b[^.\n]{0,40}\bbecomes the target of a spell\b",
    re.IGNORECASE,
)
_WORD_COUNTS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3}


@dataclass(frozen=True)
class TimingAlternative:
    """One legal or deferred timing slot in a flash-buff timing lattice."""

    slot: str
    legal_now: bool
    score: float
    proactive_value: float
    reactive_hold_value: float
    rationale: str


@dataclass(frozen=True)
class DeferralMetrics:
    """Per-card deferral diagnostics tracked across turns for flash-buff decisions."""

    number_of_meaningful_deferrals: int
    mana_unused_while_holding: int
    estimated_pressure_forgone: int
    new_information_since_previous_deferral: bool
    opponent_interaction_probability: float
    remaining_target_availability: int


@dataclass(frozen=True)
class FlashBuffTimingLattice:
    """Structured proactive-vs-reactive timing evaluation for a flash protection/buff card."""

    card_name: str
    card_id: Any
    target_name: str
    target_id: Any
    power_bonus: int
    toughness_bonus: int
    is_persistent: bool
    is_aura: bool
    grants_protection: bool
    opponent_open_mana: int
    opponent_hand_count: int
    opponent_interaction_probability: float
    incoming_lethal_pressure: bool
    clock_turns_saved: int
    enchantment_synergy_count: int
    alternatives: tuple[TimingAlternative, ...]
    recommended_slot: str
    proactive_favored: bool
    deferral_metrics: DeferralMetrics
    summary: str


def _card_is_instant_speed(card: dict) -> bool:
    types = f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or ())}".lower()
    if "instant" in types:
        return True
    for kw in card.get("keywords") or ():
        if str(kw).strip().lower().removeprefix("keyword_") == "flash":
            return True
    lines = _rules_lines(card.get("oracle_text"))
    return any(re.search(r"(?:^|,\s*)flash(?:\s*,|\s*$)", line, re.IGNORECASE) for line in lines[:2])


def classify_flash_protection_buff(card: dict) -> dict[str, Any] | None:
    """Classify a flash protection/buff card by Oracle text and types (never by name alone).

    Identifies multi-role instant/flash cards that combine creature P/T buffing with
    protection or persistent Aura/counter stats (e.g., flash hexproof Auras, instant
    +1/+1 counter + hexproof spells, flash creature-buff Auras). Returns None for
    pure non-buff protection or non-flash spells.
    """
    if not isinstance(card, dict) or not _card_is_instant_speed(card):
        return None
    oracle = re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or ""))
    oracle_clean = re.sub(r"\([^)]*\)", " ", oracle).strip()
    if not oracle_clean:
        return None
    types = f"{card.get('type_line') or ''} {' '.join(str(t) for t in card.get('card_types') or ())}".lower()
    is_aura = "aura" in types and "enchant creature" in oracle_clean.lower()
    grants_protection = bool(_FLASH_PROTECTION_RE.search(oracle_clean))

    power_bonus = 0
    toughness_bonus = 0
    is_persistent = False

    if is_aura:
        m = _ENCHANTED_PT_RE.search(oracle_clean)
        if m:
            power_bonus = int(m.group(1))
            toughness_bonus = int(m.group(2))
            is_persistent = True
    if not is_persistent:
        m_cnt = _PERM_COUNTER_PT_RE.search(oracle_clean)
        if m_cnt:
            cnt = (
                int(m_cnt.group("num"))
                if m_cnt.group("num")
                else _WORD_COUNTS.get((m_cnt.group("word") or "a").lower(), 1)
            )
            power_bonus = max(power_bonus, cnt)
            toughness_bonus = max(toughness_bonus, cnt)
            is_persistent = True
        elif _ROLE_BUFF_RE.search(oracle_clean):
            power_bonus = max(power_bonus, 1)
            toughness_bonus = max(toughness_bonus, 1)
            is_persistent = True

    if not is_persistent:
        return None
    if power_bonus <= 0 and toughness_bonus <= 0:
        return None
    if not grants_protection and not is_aura:
        return None
    return {
        "power_bonus": power_bonus,
        "toughness_bonus": toughness_bonus,
        "is_persistent": is_persistent,
        "is_aura": is_aura,
        "grants_protection": grants_protection,
    }


def _opponent_hand_count(state: dict) -> int:
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    for candidate in (zones.get("opponent_hand_count"), state.get("opponent_hand_count")):
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0:
            return candidate
    local = _local_seat(state)
    for player in state.get("players") or []:
        if not isinstance(player, dict) or player.get("seat_id") == local or player.get("is_local"):
            continue
        hc = player.get("hand_count")
        if isinstance(hc, int) and not isinstance(hc, bool) and hc >= 0:
            return hc
    return 2  # conservative unknown default


def _resolved_opponent_open_mana(state: dict, opp_hand: int) -> int:
    known = opponent_open_mana(state)
    if known is not None:
        return max(0, int(known))
    if opp_hand == 0:
        return 0
    opponent = _opponent_seat(state)
    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    if opponent is not None and battlefield:
        # Battlefield is populated, opponent has zero lands (e.g., Turn 1 on the play).
        opp_mana_permanents = [
            c
            for c in battlefield
            if (c.get("controller_seat_id") or c.get("owner_seat_id")) == opponent
            and not c.get("is_tapped")
            and (
                "land" in str(c.get("type_line") or "").lower()
                or "CardType_Land" in (c.get("card_types") or ())
                or "{t}: add" in str(c.get("oracle_text") or "").lower()
            )
        ]
        if not opp_mana_permanents:
            return 0
    return 1


def _turns_to_kill(life: int, power: int) -> int | None:
    if life <= 0:
        return 0
    if power <= 0:
        return None
    return (life + power - 1) // power


def evaluate_flash_buff_timing(
    card: dict,
    state: dict,
    *,
    prior_deferrals: int = 0,
    mana_unused_while_holding: int = 0,
    estimated_pressure_forgone: int = 0,
    new_information_since_previous_deferral: bool = True,
) -> FlashBuffTimingLattice | None:
    """Evaluate proactive vs reactive timing slots for a flash protection/buff card."""
    info = classify_flash_protection_buff(card)
    if info is None or not isinstance(state, dict):
        return None
    local = _local_seat(state)
    opp_seat = _opponent_seat(state)
    if local is None:
        return None

    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    our_creatures = [
        c
        for c in battlefield
        if (
            c.get("controller_seat_id") if c.get("controller_seat_id") is not None else c.get("owner_seat_id")
        )
        == local
        and is_creature_now(c)
        and not c.get("is_phased_out")
        and not has_combat_keyword(c, "shroud")
        and "can't be the target of spells or abilities" not in str(c.get("oracle_text") or "").lower()
    ]
    if not our_creatures:
        return None

    turn = state.get("turn") or state.get("turn_info") or {}
    turn_num = turn.get("turn_number")
    active = turn.get("active_player")
    our_turn = active == local
    phase = str(turn.get("phase") or "").lower().replace("_", "")
    step = str(turn.get("step") or "").lower().replace("_", "")
    in_main1 = "main1" in phase
    in_main2 = "main2" in phase
    in_combat = "combat" in phase or "attack" in step or "block" in step
    in_end = "end" in phase or "end" in step
    stack = [s for s in (state.get("stack") or []) if isinstance(s, dict)]
    opp_on_stack = any(
        (s.get("controller_seat_id") if s.get("controller_seat_id") is not None else s.get("owner_seat_id"))
        not in (None, local)
        for s in stack
    )

    def _can_attack_now(cre: dict) -> bool:
        if cre.get("is_tapped") or has_combat_keyword(cre, "defender"):
            return False
        if (
            isinstance(turn_num, int)
            and cre.get("turn_entered_battlefield") == turn_num
            and not has_combat_keyword(cre, "haste")
        ):
            return False
        return True

    def _target_rank(cre: dict) -> tuple[int, int, int, int]:
        p = int(cre.get("power") or 0)
        t = int(cre.get("toughness") or 0)
        evasive = int(
            has_combat_keyword(cre, "flying")
            or has_combat_keyword(cre, "menace")
            or has_combat_keyword(cre, "trample")
            or has_combat_keyword(cre, "lifelink")
            or has_combat_keyword(cre, "double strike")
        )
        can_atk = int(our_turn and (in_main1 or in_combat) and _can_attack_now(cre))
        return (can_atk, evasive, p + t, p)

    best_target = max(our_creatures, key=_target_rank)
    target_name = str(best_target.get("name") or f"[{best_target.get('instance_id')}]")
    target_id = best_target.get("instance_id")

    players = [p for p in (state.get("players") or []) if isinstance(p, dict)]
    our_life = next(
        (p.get("life_total") for p in players if p.get("is_local") or p.get("seat_id") == local), 20
    )
    opp_life = next(
        (p.get("life_total") for p in players if not p.get("is_local") and p.get("seat_id") != local), 20
    )
    our_life = our_life if isinstance(our_life, int) and not isinstance(our_life, bool) else 20
    opp_life = opp_life if isinstance(opp_life, int) and not isinstance(opp_life, bool) else 20

    opp_creatures = [
        c
        for c in battlefield
        if (
            c.get("controller_seat_id") if c.get("controller_seat_id") is not None else c.get("owner_seat_id")
        )
        == opp_seat
        and is_creature_now(c)
        and not c.get("is_phased_out")
    ]
    opp_attacking_power = sum(
        max(0, int(c.get("power") or 0)) for c in opp_creatures if c.get("is_attacking")
    )
    opp_board_power = sum(max(0, int(c.get("power") or 0)) for c in opp_creatures)
    incoming_lethal_pressure = (opp_attacking_power >= our_life > 0) or (
        opp_board_power >= our_life > 0 and len(opp_creatures) > 0
    )

    opp_hand = _opponent_hand_count(state)
    opp_open = _resolved_opponent_open_mana(state, opp_hand)
    if opp_open <= 0 or opp_hand <= 0:
        interaction_prob = 0.0
    else:
        base_prob = 1.0 - (0.72 ** min(opp_hand, 5))
        mana_factor = 0.65 if opp_open == 1 else 1.0
        interaction_prob = round(min(0.85, base_prob * mana_factor), 3)

    p_bonus = int(info["power_bonus"])
    t_bonus = int(info["toughness_bonus"])
    is_aura = bool(info["is_aura"])

    our_attacking_power = sum(max(0, int(c.get("power") or 0)) for c in our_creatures if _can_attack_now(c))
    our_total_power = max(our_attacking_power, sum(max(0, int(c.get("power") or 0)) for c in our_creatures))
    before_clock = _turns_to_kill(opp_life, our_total_power)
    after_clock = _turns_to_kill(opp_life, our_total_power + p_bonus)
    clock_turns_saved = (
        max(0, before_clock - after_clock) if before_clock is not None and after_clock is not None else 0
    )

    enchantment_synergy_count = 0
    for perm in battlefield:
        ctrl = (
            perm.get("controller_seat_id")
            if perm.get("controller_seat_id") is not None
            else perm.get("owner_seat_id")
        )
        if ctrl != local or perm.get("is_phased_out"):
            continue
        ptext = str(perm.get("oracle_text") or "")
        if ptext and _ENCHANTMENT_SYNERGY_RE.search(ptext):
            if (
                is_aura
                or "enchantment" in str(card.get("type_line") or "").lower()
                or "target" in ptext.lower()
            ):
                enchantment_synergy_count += 1

    # Value components: proactive board/clock pressure vs reactive protection hold.
    immediate_attack_dmg = (
        1.6 * p_bonus if (our_turn and (in_main1 or in_combat) and _can_attack_now(best_target)) else 0.0
    )
    tapped_out_window = 2.2 if interaction_prob == 0.0 else 0.0
    deferral_pressure = (
        0.9 * min(max(0, prior_deferrals), 3)
        + 0.4 * min(max(0, mana_unused_while_holding), 4)
        + (0.8 if prior_deferrals >= 2 and not new_information_since_previous_deferral else 0.0)
    )
    proactive_value = round(
        1.5 * p_bonus
        + 0.8 * t_bonus
        + immediate_attack_dmg
        + 1.8 * min(clock_turns_saved, 2)
        + 1.6 * min(enchantment_synergy_count, 2)
        + (3.5 if incoming_lethal_pressure else 0.0)
        + tapped_out_window
        + deferral_pressure,
        2,
    )

    best_pt = int(best_target.get("power") or 0) + int(best_target.get("toughness") or 0)
    if interaction_prob == 0.0:
        reactive_hold_value = 0.8
    else:
        sole_threat_bonus = 1.5 if len(our_creatures) == 1 else 0.5
        high_value_target = 1.2 if best_pt >= 5 else 0.0
        reactive_hold_value = round(
            6.5 * interaction_prob + sole_threat_bonus + high_value_target,
            2,
        )

    now_slot = (
        TIMING_CAST_IN_RESPONSE
        if opp_on_stack
        else (
            TIMING_CAST_AFTER_BLOCKS
            if in_combat
            else (
                TIMING_CAST_NOW_PRECOMBAT
                if (our_turn and in_main1)
                else (TIMING_CAST_END_STEP if in_end else TIMING_CAST_NOW_MAIN)
            )
        )
    )

    alternatives: list[TimingAlternative] = []
    if opp_on_stack:
        alternatives.append(
            TimingAlternative(
                slot=TIMING_CAST_IN_RESPONSE,
                legal_now=True,
                score=round(proactive_value + 8.0, 2),
                proactive_value=proactive_value,
                reactive_hold_value=reactive_hold_value,
                rationale="Opposing spell/ability is on the stack — casting in response captures full protection + persistent stats.",
            )
        )
    if our_turn and in_main1:
        alternatives.append(
            TimingAlternative(
                slot=TIMING_CAST_NOW_PRECOMBAT,
                legal_now=True,
                score=proactive_value,
                proactive_value=proactive_value,
                reactive_hold_value=reactive_hold_value,
                rationale=(
                    f"Add +{p_bonus}/+{t_bonus} to {target_name} before combat"
                    + (" while opponent is tapped out" if interaction_prob == 0.0 else "")
                    + (f" (speeds clock by {clock_turns_saved}t)" if clock_turns_saved else "")
                    + "."
                ),
            )
        )
    elif in_combat:
        combat_bonus = 2.5 if (incoming_lethal_pressure or opp_attacking_power > 0) else 1.2
        alternatives.append(
            TimingAlternative(
                slot=TIMING_CAST_AFTER_BLOCKS,
                legal_now=True,
                score=round(proactive_value + combat_bonus, 2),
                proactive_value=round(proactive_value + combat_bonus, 2),
                reactive_hold_value=reactive_hold_value,
                rationale=(
                    f"Cast in combat on {target_name} for +{p_bonus}/+{t_bonus} "
                    + (
                        "against lethal combat pressure."
                        if incoming_lethal_pressure
                        else "for combat advantage + persistent stats."
                    )
                ),
            )
        )
    elif in_end:
        alternatives.append(
            TimingAlternative(
                slot=TIMING_CAST_END_STEP,
                legal_now=True,
                score=round(proactive_value + 0.6, 2),
                proactive_value=proactive_value,
                reactive_hold_value=reactive_hold_value,
                rationale=f"Cast at end step on {target_name} to untap with +{p_bonus}/+{t_bonus} and open mana.",
            )
        )
    else:
        alternatives.append(
            TimingAlternative(
                slot=TIMING_CAST_NOW_MAIN,
                legal_now=True,
                score=proactive_value,
                proactive_value=proactive_value,
                reactive_hold_value=reactive_hold_value,
                rationale=(
                    f"Cast proactively on {target_name} (+{p_bonus}/+{t_bonus})"
                    + (" while opponent has no open interaction" if interaction_prob == 0.0 else "")
                    + (" under lethal pressure" if incoming_lethal_pressure else "")
                    + "."
                ),
            )
        )

    if not in_combat:
        alternatives.append(
            TimingAlternative(
                slot=TIMING_CAST_AFTER_BLOCKS,
                legal_now=False,
                score=round(proactive_value - 0.4 + (0.6 if interaction_prob > 0 else 0.0), 2),
                proactive_value=proactive_value,
                reactive_hold_value=reactive_hold_value,
                rationale="Wait for declare blockers to ambush combat math while preserving protection flexibility.",
            )
        )
    alternatives.append(
        TimingAlternative(
            slot=TIMING_HOLD_OPPONENT_TURN,
            legal_now=True,
            score=reactive_hold_value,
            proactive_value=proactive_value,
            reactive_hold_value=reactive_hold_value,
            rationale=(
                f"Hold for reactive protection (opp open mana={opp_open}, hand={opp_hand}, "
                f"interaction_prob={interaction_prob:.2f})."
            ),
        )
    )
    alternatives.append(
        TimingAlternative(
            slot=TIMING_DEFER_NEXT_TURN,
            legal_now=True,
            score=round(max(0.0, reactive_hold_value - 0.5 - 0.5 * min(prior_deferrals, 3)), 2),
            proactive_value=proactive_value,
            reactive_hold_value=reactive_hold_value,
            rationale="Defer past this cycle (risks unused mana and forgone persistent pressure).",
        )
    )

    legal_now_alts = [alt for alt in alternatives if alt.legal_now]
    best_alt = max(legal_now_alts, key=lambda alt: alt.score)
    proactive_slots = {
        TIMING_CAST_NOW_MAIN,
        TIMING_CAST_NOW_PRECOMBAT,
        TIMING_CAST_AFTER_BLOCKS,
        TIMING_CAST_IN_RESPONSE,
        TIMING_CAST_END_STEP,
    }
    proactive_favored = best_alt.slot in proactive_slots

    metrics = DeferralMetrics(
        number_of_meaningful_deferrals=max(0, int(prior_deferrals)),
        mana_unused_while_holding=max(0, int(mana_unused_while_holding)),
        estimated_pressure_forgone=max(0, int(estimated_pressure_forgone)),
        new_information_since_previous_deferral=bool(new_information_since_previous_deferral),
        opponent_interaction_probability=interaction_prob,
        remaining_target_availability=len(our_creatures),
    )

    card_name = str(card.get("name") or "Flash buff")
    summary = (
        f"FLASH BUFF TIMING LATTICE ({card_name} on {target_name}, +{p_bonus}/+{t_bonus}"
        f"{' Aura' if is_aura else ''}): recommended={best_alt.slot} "
        f"(proactive={proactive_value:.1f} vs hold={reactive_hold_value:.1f}; "
        f"opp_open_mana={opp_open}, opp_hand={opp_hand}, interaction_prob={interaction_prob:.2f}"
        + (", incoming_lethal=True" if incoming_lethal_pressure else "")
        + (f", clock_saved={clock_turns_saved}t" if clock_turns_saved else "")
        + (f", enchant_synergy={enchantment_synergy_count}" if enchantment_synergy_count else "")
        + (
            f", prior_deferrals={metrics.number_of_meaningful_deferrals}, "
            f"mana_unused={metrics.mana_unused_while_holding}, "
            f"pressure_forgone={metrics.estimated_pressure_forgone}"
            if metrics.number_of_meaningful_deferrals > 0
            else ""
        )
        + f"). {best_alt.rationale}"
    )
    if now_slot in proactive_slots and proactive_favored and not in_main2:
        summary += " Treat as a multi-role spell (persistent clock + enchantment/combat value + protection), not protection-only."

    return FlashBuffTimingLattice(
        card_name=card_name,
        card_id=card.get("instance_id"),
        target_name=target_name,
        target_id=target_id,
        power_bonus=p_bonus,
        toughness_bonus=t_bonus,
        is_persistent=True,
        is_aura=is_aura,
        grants_protection=bool(info["grants_protection"]),
        opponent_open_mana=opp_open,
        opponent_hand_count=opp_hand,
        opponent_interaction_probability=interaction_prob,
        incoming_lethal_pressure=incoming_lethal_pressure,
        clock_turns_saved=clock_turns_saved,
        enchantment_synergy_count=enchantment_synergy_count,
        alternatives=tuple(alternatives),
        recommended_slot=best_alt.slot,
        proactive_favored=proactive_favored,
        deferral_metrics=metrics,
        summary=summary,
    )


_TACTICAL_TRIGGER_SIG_RE = re.compile(
    r"\b(?:whenever\b[^.\n]{0,60}\b(?:attacks?|deals? combat damage|dies|enters)\b"
    r"|when\b[^.\n]{0,40}\bdies\b"
    r"|exalted|mobilize|myriad|boast|battalion|raid|eerie|constellation|prowess)\b",
    re.IGNORECASE,
)


def _canonical_counters(card: dict) -> tuple[tuple[str, int], ...]:
    raw = card.get("counters")
    if isinstance(raw, dict):
        items = []
        for k, v in raw.items():
            try:
                iv = int(v)
            except (TypeError, ValueError):
                continue
            if iv:
                items.append((str(k).strip().casefold(), iv))
        return tuple(sorted(items))
    if isinstance(raw, (list, tuple)):
        counts: dict[str, int] = {}
        for item in raw:
            if isinstance(item, dict):
                ctype = (
                    str(item.get("type") or item.get("counter_type") or item.get("name") or "")
                    .strip()
                    .casefold()
                )
                try:
                    amt = int(item.get("count", item.get("amount", 1)))
                except (TypeError, ValueError):
                    amt = 1
                if ctype and amt:
                    counts[ctype] = counts.get(ctype, 0) + amt
            elif item is not None:
                ctype = str(item).strip().casefold()
                if ctype:
                    counts[ctype] = counts.get(ctype, 0) + 1
        return tuple(sorted(counts.items()))
    return ()


def _canonical_keywords(card: dict) -> tuple[str, ...]:
    kws: list[str] = []
    for kw in card.get("keywords") or ():
        s = str(kw).strip().casefold().removeprefix("keyword_")
        if s:
            kws.append(s)
    for grant in card.get("granted_abilities") or ():
        s = str(grant).strip().casefold()
        if s:
            kws.append(f"grant:{s[:60]}")
    return tuple(sorted(set(kws)))


def _canonical_damage_marked(card: dict) -> int:
    for key in ("damage", "damage_taken", "marked_damage"):
        val = card.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return 0


def normalized_flash_card_role(card: dict, info: dict[str, Any] | None = None) -> str:
    """Return a canonical strategic role identifier for a flash protection/buff card."""
    resolved = info if info is not None else classify_flash_protection_buff(card)
    name = str(card.get("name") or "").strip().casefold()
    if not resolved:
        return name
    kind = "aura" if resolved.get("is_aura") else "instant"
    role = "protection_buff" if resolved.get("grants_protection") else "combat_buff"
    p_bonus = int(resolved.get("power_bonus") or 0)
    t_bonus = int(resolved.get("toughness_bonus") or 0)
    return f"{name}|{kind}|{role}|+{p_bonus}/+{t_bonus}"


def tactical_deferral_board_signature(state: dict[str, Any]) -> tuple[Any, ...]:
    """Build a semantic tactical board signature for repeated flash-deferral detection.

    Captures creature P/T, keywords, marked damage, attached auras/equipment, counters,
    tapped/combat states, combat/attack trigger indicators, nonland noncreature permanents,
    life totals, stack items, phase/step/turn-side, and open mana — while excluding
    ``turn_number`` so genuinely unchanged consecutive turns keep the same signature.
    """
    if not isinstance(state, dict):
        return ()
    local = _local_seat(state)
    opp_hand = _opponent_hand_count(state)
    opp_open = _resolved_opponent_open_mana(state, opp_hand)

    turn = state.get("turn") or state.get("turn_info") or {}
    active = turn.get("active_player")
    active_is_local = (active == local) if (active is not None and local is not None) else None
    phase = str(turn.get("phase") or "").strip().casefold().removeprefix("phase_")
    step = str(turn.get("step") or "").strip().casefold().removeprefix("step_")

    players = [p for p in (state.get("players") or []) if isinstance(p, dict)]
    our_life = next(
        (
            p.get("life_total")
            for p in players
            if p.get("is_local") or (local is not None and p.get("seat_id") == local)
        ),
        None,
    )
    opp_life = next(
        (
            p.get("life_total")
            for p in players
            if not p.get("is_local") and (local is None or p.get("seat_id") != local)
        ),
        None,
    )

    battlefield = [
        c for c in (state.get("battlefield") or []) if isinstance(c, dict) and not c.get("is_phased_out")
    ]
    our_open = 0
    attachments_by_host: dict[Any, list[str]] = {}
    attached_ids_seen: set[Any] = set()
    for perm in battlefield:
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        types = (
            f"{perm.get('type_line') or ''} {' '.join(str(t) for t in perm.get('card_types') or ())}".lower()
        )
        if (
            ctrl == local
            and not perm.get("is_tapped")
            and ("land" in types or "{t}: add" in str(perm.get("oracle_text") or "").lower())
        ):
            our_open += 1
        host_id = perm.get("attached_to_id")
        if host_id is None:
            host_id = perm.get("attached_to")
        if host_id is not None:
            aname = str(perm.get("name") or perm.get("grp_id") or "attachment").strip().casefold()
            acounters = _canonical_counters(perm)
            attachments_by_host.setdefault(host_id, []).append(f"{aname}:{acounters}" if acounters else aname)
            if perm.get("instance_id") is not None:
                attached_ids_seen.add(perm.get("instance_id"))

    creatures_sig: list[tuple[Any, ...]] = []
    other_perms_sig: list[tuple[Any, ...]] = []
    for perm in battlefield:
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        side = "us" if (local is not None and ctrl == local) else "opp"
        name = str(perm.get("name") or "").strip().casefold()
        types = (
            f"{perm.get('type_line') or ''} {' '.join(str(t) for t in perm.get('card_types') or ())}".lower()
        )
        iid = perm.get("instance_id")
        if is_creature_now(perm):
            raw_attached = list(attachments_by_host.get(iid, ())) if iid is not None else []
            for extra_att in perm.get("attachments") or perm.get("attached_names") or ():
                if isinstance(extra_att, dict):
                    raw_attached.append(
                        str(extra_att.get("name") or extra_att.get("instance_id") or "").casefold()
                    )
                elif extra_att is not None:
                    raw_attached.append(str(extra_att).casefold())
            oracle = str(perm.get("oracle_text") or "")
            trig_matches = tuple(
                sorted(
                    re.sub(r"\s+", " ", m.group(0).strip().casefold())
                    for m in _TACTICAL_TRIGGER_SIG_RE.finditer(oracle)
                )
            )
            creatures_sig.append(
                (
                    side,
                    name,
                    perm.get("power"),
                    perm.get("toughness"),
                    _canonical_damage_marked(perm),
                    bool(perm.get("is_tapped")),
                    bool(perm.get("is_attacking")),
                    bool(perm.get("is_blocking")),
                    _canonical_keywords(perm),
                    _canonical_counters(perm),
                    tuple(sorted(raw_attached)),
                    trig_matches,
                )
            )
        elif "land" not in types and (iid is None or iid not in attached_ids_seen):
            other_perms_sig.append(
                (
                    side,
                    name,
                    perm.get("loyalty"),
                    bool(perm.get("is_tapped")),
                    _canonical_counters(perm),
                )
            )

    stack_sig: list[tuple[Any, ...]] = []
    for obj in state.get("stack") or []:
        if not isinstance(obj, dict):
            continue
        ctrl = obj.get("controller_seat_id")
        if ctrl is None:
            ctrl = obj.get("owner_seat_id")
        side = "us" if (local is not None and ctrl == local) else "opp"
        targets = tuple(sorted(str(t) for t in (obj.get("targeting") or ()) if t is not None))
        stack_sig.append(
            (
                side,
                str(obj.get("name") or "").strip().casefold(),
                str(obj.get("object_kind") or "").strip().casefold(),
                targets,
            )
        )

    return (
        active_is_local,
        phase,
        step,
        our_life,
        opp_life,
        our_open,
        opp_open,
        opp_hand,
        tuple(sorted(creatures_sig)),
        tuple(sorted(other_perms_sig)),
        tuple(stack_sig),
    )


def flash_buff_timing_notes(
    state: dict,
    *,
    deferral_map: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Build structured timing-lattice prompt lines for flash protection/buff cards in hand."""
    if not isinstance(state, dict):
        return []
    notes: list[str] = []
    seen: set[str] = set()
    for card in state.get("hand") or []:
        if not isinstance(card, dict):
            continue
        name = str(card.get("name") or "")
        key = name.casefold()
        if not key or key in seen:
            continue
        def_info = (deferral_map or {}).get(key) or {}
        lattice = evaluate_flash_buff_timing(
            card,
            state,
            prior_deferrals=int(def_info.get("number_of_meaningful_deferrals") or 0),
            mana_unused_while_holding=int(def_info.get("mana_unused_while_holding") or 0),
            estimated_pressure_forgone=int(def_info.get("estimated_pressure_forgone") or 0),
            new_information_since_previous_deferral=bool(
                def_info.get("new_information_since_previous_deferral", True)
            ),
        )
        if lattice is None:
            continue
        if lattice.proactive_favored or lattice.deferral_metrics.number_of_meaningful_deferrals >= 1:
            seen.add(key)
            notes.append(lattice.summary)
    return notes


# --- Symmetric sacrifice/discard equalizer facts (Balance-class) ------------

_EQUALIZER_LAND_SAC_RE = re.compile(
    r"\b(?:each player|players)\b[^.\n]{0,160}\blands?\b[^.\n]{0,160}\bsacrifices?\b",
    re.IGNORECASE,
)
_EQUALIZER_CREATURE_SAC_RE = re.compile(
    r"\b(?:each player|players)\b[^.\n]{0,160}\bcreatures?\b[^.\n]{0,160}\bsacrifices?\b"
    r"|\bsacrifices?\s+creatures?\s+the same way\b"
    r"|\bcreatures?\s+the same way\b",
    re.IGNORECASE,
)
_EQUALIZER_HAND_DISCARD_RE = re.compile(
    r"\b(?:each player|players)\b[^.\n]{0,160}\b(?:cards? in hand|hand)\b[^.\n]{0,160}\bdiscards?\b"
    r"|\b(?:each player|players)\s+discards?\s+cards?\b[^.\n]{0,80}\bthe same way\b",
    re.IGNORECASE,
)
_EQUALIZER_FEWEST_RE = re.compile(
    r"\b(?:controls? the fewest|has the fewest|equal to the number of|controls? more|has more cards in hand)\b",
    re.IGNORECASE,
)
_BOUNCE_EFFECT_RE = re.compile(
    r"\breturn\b[^.\n]{0,80}\bto (?:their|its) owner(?:'s|s') hands?\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class EqualizerEffectFact:
    """Authoritative mechanical fact for a symmetric sacrifice/discard equalizer spell."""

    card_name: str
    card_id: Any
    zone: str
    equalizes_lands: bool
    equalizes_hand: bool
    equalizes_creatures: bool
    own_lands_sacrificed: int
    opp_lands_sacrificed: int
    own_cards_discarded: int
    opp_cards_discarded: int
    own_creatures_sacrificed: int
    opp_creatures_sacrificed: int
    bounces_permanents: bool
    advisory: str


def is_sacrifice_discard_equalizer(card: dict) -> bool:
    """Whether ``card`` equalizes lands/creatures/hand via SACRIFICE/DISCARD (not bounce)."""
    if not isinstance(card, dict):
        return False
    oracle = re.sub(r"\([^)]*\)", " ", re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")))
    if not oracle or _BOUNCE_EFFECT_RE.search(oracle):
        return False
    if not _EQUALIZER_FEWEST_RE.search(oracle):
        return False
    return bool(
        _EQUALIZER_LAND_SAC_RE.search(oracle)
        or _EQUALIZER_CREATURE_SAC_RE.search(oracle)
        or _EQUALIZER_HAND_DISCARD_RE.search(oracle)
    )


def equalizer_effect_facts(state: dict) -> list[EqualizerEffectFact]:
    """Compute verified sacrifice/discard outcomes for Balance-class equalizers in hand or on stack."""
    if not isinstance(state, dict):
        return []
    local = _local_seat(state)
    opp_seat = _opponent_seat(state)
    if local is None:
        return []

    battlefield = [
        c for c in (state.get("battlefield") or []) if isinstance(c, dict) and not c.get("is_phased_out")
    ]

    def _is_land(c: dict) -> bool:
        return (
            "CardType_Land" in (c.get("card_types") or ()) or "land" in str(c.get("type_line") or "").lower()
        )

    def _ctrl(c: dict) -> Any:
        return (
            c.get("controller_seat_id") if c.get("controller_seat_id") is not None else c.get("owner_seat_id")
        )

    own_lands = sum(1 for c in battlefield if _ctrl(c) == local and _is_land(c))
    opp_lands = sum(1 for c in battlefield if _ctrl(c) == opp_seat and _is_land(c))
    own_creatures = sum(1 for c in battlefield if _ctrl(c) == local and is_creature_now(c))
    opp_creatures = sum(1 for c in battlefield if _ctrl(c) == opp_seat and is_creature_now(c))
    own_hand_count = len([c for c in (state.get("hand") or []) if isinstance(c, dict)])
    opp_hand_count = _opponent_hand_count(state)

    facts: list[EqualizerEffectFact] = []
    seen: set[tuple[str, str]] = set()
    for zone_name in ("stack", "hand"):
        for card in state.get(zone_name) or []:
            if not isinstance(card, dict) or not is_sacrifice_discard_equalizer(card):
                continue
            name = str(card.get("name") or "Equalizer")
            key = (zone_name, name.casefold())
            if key in seen:
                continue
            seen.add(key)
            oracle = re.sub(r"\([^)]*\)", " ", re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")))
            eq_lands = bool(_EQUALIZER_LAND_SAC_RE.search(oracle))
            eq_creatures = bool(_EQUALIZER_CREATURE_SAC_RE.search(oracle))
            eq_hand = bool(_EQUALIZER_HAND_DISCARD_RE.search(oracle))
            # If cast from our hand, the equalizer itself leaves our hand before resolving.
            eff_own_hand = max(0, own_hand_count - (1 if zone_name == "hand" else 0))

            own_land_sac = max(0, own_lands - opp_lands) if eq_lands else 0
            opp_land_sac = max(0, opp_lands - own_lands) if eq_lands else 0
            own_cre_sac = max(0, own_creatures - opp_creatures) if eq_creatures else 0
            opp_cre_sac = max(0, opp_creatures - own_creatures) if eq_creatures else 0
            own_disc = max(0, eff_own_hand - opp_hand_count) if eq_hand else 0
            opp_disc = max(0, opp_hand_count - eff_own_hand) if eq_hand else 0

            parts: list[str] = []
            if eq_lands:
                parts.append(f"lands sacrificed: you {own_land_sac}, opp {opp_land_sac}")
            if eq_hand:
                parts.append(f"cards discarded: you {own_disc}, opp {opp_disc}")
            if eq_creatures:
                parts.append(f"creatures sacrificed: you {own_cre_sac}, opp {opp_cre_sac}")
            detail = "; ".join(parts)
            advisory = (
                f"VERIFIED EFFECT FACT ({name}, in {zone_name}): {name} forces players to SACRIFICE "
                f"excess permanents and/or DISCARD excess cards to the graveyard — it does NOT bounce "
                f"or return anything to hand ({detail})."
            )
            facts.append(
                EqualizerEffectFact(
                    card_name=name,
                    card_id=card.get("instance_id"),
                    zone=zone_name,
                    equalizes_lands=eq_lands,
                    equalizes_hand=eq_hand,
                    equalizes_creatures=eq_creatures,
                    own_lands_sacrificed=own_land_sac,
                    opp_lands_sacrificed=opp_land_sac,
                    own_cards_discarded=own_disc,
                    opp_cards_discarded=opp_disc,
                    own_creatures_sacrificed=own_cre_sac,
                    opp_creatures_sacrificed=opp_cre_sac,
                    bounces_permanents=False,
                    advisory=advisory,
                )
            )
    return facts


def equalizer_rules_note(state: dict) -> str:
    """Authoritative rules note for Balance-class symmetric sacrifice/discard equalizers."""
    return "\n".join(fact.advisory for fact in equalizer_effect_facts(state))


def board_safety_advisories(state: dict) -> str:
    """Aggregated non-blocking board/hand advisories (player protection, Dress Down-class, indestructible, open {1}{B}, equalizers)."""
    notes = [
        note
        for note in (
            player_protection_advisory_note(state),
            temporary_etb_suppression_note(state),
            destroy_etb_indestructible_note(state),
            draw_punisher_warning_note(state),
            equalizer_rules_note(state),
        )
        if note
    ]
    return "\n".join(notes)
