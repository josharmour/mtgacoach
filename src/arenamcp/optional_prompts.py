"""What an optional-action prompt is asking, and when to refuse a life payment without a model.

2026-10-11 Historic Brawl (recorded game, turn 10, 5 life): Witch-Blessed
Meadow asked "pay 3 life, or it enters tapped". The bridge's source id was a
trigger object that named nothing and the prompt's CardId parameter was never
read, so the model saw only "Accept the optional effect". It answered accept,
reasoning "banks another free Shrine", carried over from Hei Bai's prompt five
seconds earlier. The player declined first; the tactical coach would have gone to 2.

This module is deterministic. It names the prompting cards with their rules
text (from the log's decision context when it is this exact request, else from
the bridge's prompt parameters) and declines paying life for our own optional
effect when the payment would leave us within reach of their board.
"""

from __future__ import annotations

import re
from typing import Any

# The life total at or below which a voluntary life payment is refused, whatever
# their board shows (their hand and draws can still reach it).
LOW_LIFE_FLOOR = 5

_PAY_LIFE = re.compile(r"\byou may pay (\d+) life\b", re.IGNORECASE)
_COMBAT_SAC_PROLIFERATE_RE = re.compile(
    r"whenever (?:this creature|[a-z0-9,' -]+) deals combat damage to a player,\s*you may sacrifice it\.\s*if you do,\s*proliferate",
    re.IGNORECASE,
)
_DEATH_PING_POWER_RE = re.compile(
    r"when (?:this creature|[a-z0-9,' -]+) dies,\s*it deals damage equal to its power to any target",
    re.IGNORECASE,
)
_ZONES = ("battlefield", "hand", "stack", "graveyard", "exile", "command")


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _prompt_str(value: Any) -> str:
    """Return a non-empty prompt string; ignore raw GRE prompt dicts."""
    return value.strip() if isinstance(value, str) else ""


def _local_seat(state: dict) -> int | None:
    seat = state.get("local_seat_id")
    if seat is None:
        seat = next((p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")), None)
    return _int(seat)


def _same_request(decision: Any, context: dict) -> bool:
    """Whether the log's decision context describes this very request."""
    request_id = tuple(getattr(decision, "request_id", ()) or ())
    raw = context.get("raw") or {}
    if len(request_id) != 2 or not all(value and value > 0 for value in request_id):
        return False
    return (_int(raw.get("gameStateId")), _int(raw.get("msgId"))) == request_id


def _raw_find_card(state: dict, instance_id: int) -> dict:
    for zone in _ZONES:
        for card in state.get(zone) or []:
            if not isinstance(card, dict):
                continue
            if _int(card.get("instance_id")) == instance_id:
                return card
            src = card.get("source_card")
            if isinstance(src, dict) and _int(src.get("instance_id")) == instance_id:
                merged = dict(src)
                own_oracle = str(card.get("oracle_text") or "").strip()
                src_oracle = str(src.get("oracle_text") or "").strip()
                if own_oracle and own_oracle not in src_oracle:
                    merged["oracle_text"] = (
                        f"{own_oracle} ({src_oracle})".strip() if src_oracle else own_oracle
                    )
                return merged
    return {}


def _find_card(state: dict, instance_id: int) -> dict:
    card = _raw_find_card(state, instance_id)
    if not card:
        return {}
    parent = card.get("source_card") if isinstance(card.get("source_card"), dict) else {}
    if not parent and _int(card.get("parent_instance_id")):
        parent = _raw_find_card(state, _int(card.get("parent_instance_id")) or 0)
    if not parent:
        return card
    merged = dict(card)
    raw_name = str(merged.get("name") or "").strip()
    if (not raw_name or raw_name.startswith(("Ability", "Card #"))) and parent.get("name"):
        merged["name"] = parent.get("name")
    own_oracle = str(merged.get("oracle_text") or "").strip()
    parent_oracle = str(parent.get("oracle_text") or "").strip()
    if parent_oracle and parent_oracle not in own_oracle:
        merged["oracle_text"] = f"{own_oracle} ({parent_oracle})".strip() if own_oracle else parent_oracle
    if not merged.get("controller_seat_id"):
        merged["controller_seat_id"] = parent.get("controller_seat_id") or parent.get("owner_seat_id")
    if merged.get("power") is None and parent.get("power") is not None:
        merged["power"] = parent.get("power")
    if merged.get("toughness") is None and parent.get("toughness") is not None:
        merged["toughness"] = parent.get("toughness")
    return merged


def prompt_cards(decision: Any, state: dict) -> list[dict[str, Any]]:
    """Cards the optional prompt names: instance_id, name, oracle_text, controller_seat_id."""
    context = state.get("decision_context") or {}
    same_ctx = context.get("type") == "optional_action" and _same_request(decision, context)
    if same_ctx:
        cards = [dict(card) for card in context.get("prompt_cards") or [] if isinstance(card, dict)]
        if cards:
            return cards
    accept = decision.find("optional:accept") if hasattr(decision, "find") else None
    meta = getattr(accept, "meta", None) or {}
    names = list(meta.get("promptCards") or [])
    cards = []
    for index, instance_id in enumerate(meta.get("promptCardIds") or []):
        card = _find_card(state, _int(instance_id) or 0)
        cards.append(
            {
                "instance_id": instance_id,
                "name": card.get("name") or (names[index] if index < len(names) else ""),
                "oracle_text": card.get("oracle_text") or "",
                "controller_seat_id": card.get("controller_seat_id") or card.get("owner_seat_id"),
            }
        )
    resolved = [card for card in cards if card.get("name") or card.get("oracle_text")]
    if resolved:
        return resolved
    source_id = _int(meta.get("sourceId")) or (
        _int(context.get("prompt_source_id") or context.get("source_id")) if same_ctx else None
    )
    found = _find_card(state, source_id) if source_id else {}
    ctx_name = str(context.get("source_card") or "") if same_ctx else ""
    ctx_oracle = (
        str(context.get("source_oracle_text") or context.get("source_card_oracle_text") or "")
        if same_ctx
        else ""
    )
    name = found.get("name") or ctx_name or str(getattr(decision, "source_label", "") or "")
    oracle = found.get("oracle_text") or ctx_oracle
    if name or oracle:
        return [
            {
                "instance_id": source_id or 0,
                "name": name,
                "oracle_text": oracle,
                "controller_seat_id": found.get("controller_seat_id") or found.get("owner_seat_id"),
            }
        ]
    return []


def prompt_note(decision: Any, state: dict) -> str:
    """The OPTIONAL PROMPT lines for the typed-decision prompt."""
    from arenamcp.commander_choice import commander_zone_note

    context = state.get("decision_context") or {}
    same_ctx = context.get("type") == "optional_action" and _same_request(decision, context)
    accept = decision.find("optional:accept") if hasattr(decision, "find") else None
    meta = getattr(accept, "meta", None) or {}
    question = ""
    if same_ctx:
        question = _prompt_str(context.get("prompt"))
    if not question:
        question = _prompt_str(getattr(decision, "prompt_text", "")) or _prompt_str(meta.get("promptText"))
    if not question:
        mechanics = list(
            meta.get("mechanics") or (context.get("optional_action_types") if same_ctx else []) or []
        )
        if any("ZoneTransfer" in str(m) for m in mechanics):
            recipient_names = list(
                meta.get("recipientCards") or (context.get("recipient_names") if same_ctx else []) or []
            )
            if not recipient_names:
                for rid in meta.get("recipients") or []:
                    rname = _find_card(state, _int(rid) or 0).get("name")
                    if rname:
                        recipient_names.append(rname)
            if recipient_names:
                question = f"Move {', '.join(recipient_names)} (zone transfer)?"
    local = _local_seat(state)
    cards = prompt_cards(decision, state)
    zone_note = commander_zone_note(decision, state)
    recipient_ids = {
        _int(i) for i in (meta.get("recipients") or (context.get("recipient_ids") if same_ctx else []) or [])
    } - {None, 0}
    lines = [f"OPTIONAL PROMPT: {question or 'accept or decline the effect described below'}"]
    for card in cards:
        side = ""
        controller = _int(card.get("controller_seat_id"))
        if controller is not None and local is not None:
            side = " (yours)" if controller == local else " (opponent's)"
        card_iid = _int(card.get("instance_id"))
        if zone_note and (not recipient_ids or card_iid in recipient_ids):
            lines.append(
                f"  Commander subject: {card.get('name') or 'unknown card'}{side} "
                "(this is a commander zone-change choice, not a triggered ability of this card)"
            )
            continue
        oracle = re.sub(r"\s+", " ", str(card.get("oracle_text") or "")).strip()
        lines.append(
            f"  Asked by {card.get('name') or 'unknown card'}{side}: {oracle or 'rules text unknown'}"
        )
    if len(cards) == 1 and local is not None and cards[0].get("controller_seat_id") == local:
        from arenamcp.opening_fetches import SHOCK

        offered = str(getattr(decision, "prompt_text", "") or meta.get("promptText") or question).strip()
        if offered.casefold().rstrip("?") == "pay 2 life" and SHOCK.search(
            str(cards[0].get("oracle_text") or "")
        ):
            other_lands = [
                c
                for c in state.get("battlefield") or []
                if c.get("controller_seat_id") == local
                and c.get("instance_id") != cards[0].get("instance_id")
                and (
                    "CardType_Land" in (c.get("card_types") or [])
                    or "land" in str(c.get("type_line") or "").lower().partition("—")[0].split()
                )
            ]
            tapped = sum(c.get("is_tapped") is True for c in other_lands)
            untapped = len(other_lands) - tapped
            shock_msg = (
                f"{tapped} of {len(other_lands)} other visible lands are tapped. Paying 2 life allows "
                "this land to enter untapped. Compare what you could cast or activate before your next "
                "untap after accounting for mana already spent, floating mana and other sources."
            )
            if _shockland_untapped_covers_hand(state, other_lands, untapped):
                shock_msg += (
                    f" {untapped} of {len(other_lands)} other land(s) are already untapped, which already "
                    f"covers any single <= {untapped}-mana spell in hand; DECLINE (enter tapped, save 2 life) "
                    f"unless you concretely plan to cast multiple spells totaling >= {untapped + 1} mana "
                    "before your next untap."
                )
            lines.append(shock_msg)
        sac_note = _combat_damage_sac_note(cards[0], state, local, offered)
        if sac_note:
            lines.append(sac_note)
    if not cards and not question:
        lines.append(
            "  The card asking is not identified. Do not assume it is the same effect as an earlier "
            "prompt; accept only if accepting is safe whatever the effect is."
        )
    if zone_note:
        lines.append(zone_note)
    return "\n".join(lines)


def _opp_life(state: dict, local: int | None) -> int | None:
    for player in state.get("players") or []:
        if not isinstance(player, dict):
            continue
        if player.get("is_local") or (local is not None and _int(player.get("seat_id")) == local):
            continue
        return _int(player.get("life_total"))
    return None


def _combat_damage_sac_note(card: dict, state: dict, local: int | None, offered: str) -> str:
    """Grounded guidance for Cacophony Scamp-style combat-damage optional sacrifice triggers."""
    oracle = str(card.get("oracle_text") or "")
    if not (_COMBAT_SAC_PROLIFERATE_RE.search(oracle) and _DEATH_PING_POWER_RE.search(oracle)):
        return ""
    if offered and "sacrifice" not in offered.casefold():
        return ""
    iid = _int(card.get("instance_id"))
    full = _find_card(state, iid) if iid else card
    raw_power = full.get("power") if (full and full.get("power") is not None) else card.get("power")
    power = _int(raw_power)
    if power is None:
        return ""
    power = max(0, power)
    opp_life = _opp_life(state, local)
    name = str(card.get("name") or "this creature").strip()
    if opp_life is not None and opp_life > 0 and power >= opp_life:
        return (
            f"  Sacrificing {name} now deals {power} lethal death-trigger damage to the opponent "
            f"(at {opp_life} life) — ACCEPT to win immediately."
        )
    has_counters = False
    for perm in state.get("battlefield") or []:
        if not isinstance(perm, dict) or _int(perm.get("instance_id")) == iid:
            continue
        if _int(perm.get("controller_seat_id") or perm.get("owner_seat_id")) == local:
            counters = perm.get("counters") or {}
            if isinstance(counters, dict) and any((_int(v) or 0) > 0 for v in counters.values()):
                has_counters = True
                break
    if not has_counters:
        for player in state.get("players") or []:
            if not isinstance(player, dict):
                continue
            counters = player.get("counters") or {}
            if isinstance(counters, dict) and any((_int(v) or 0) > 0 for v in counters.values()):
                has_counters = True
                break
    if power <= 2 and not has_counters:
        life_part = f" (opponent at {opp_life} life)" if opp_life is not None else ""
        return (
            f"  Sacrificing {name} now only deals {power} non-lethal damage{life_part} and there are no "
            "counters on board/players to proliferate. Keeping it alive preserves a repeatable attacker and "
            "pump target — DECLINE unless that death ping kills an important creature/planeswalker."
        )
    return ""


def _our_life(state: dict, local: int | None) -> int | None:
    for player in state.get("players") or []:
        if player.get("seat_id") == local or (local is None and player.get("is_local")):
            return _int(player.get("life_total"))
    return None


def _their_power(state: dict, local: int | None) -> int:
    total = 0
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict):
            continue
        controller = _int(card.get("controller_seat_id") or card.get("owner_seat_id"))
        types = (
            " ".join(str(t) for t in card.get("card_types") or []) + " " + str(card.get("type_line") or "")
        )
        if controller is None or controller == local or "Creature" not in types:
            continue
        total += max(0, _int(card.get("power")) or 0)
    return total


def life_payment_decline(decision: Any, state: dict) -> str:
    """Why to decline paying life for our own optional effect now, or ""."""
    if getattr(decision, "request_type", "") != "OptionalAction" or decision.find("optional:decline") is None:
        return ""
    local = _local_seat(state)
    life = _our_life(state, local)
    if life is None:
        return ""
    power = _their_power(state, local)
    for card in prompt_cards(decision, state):
        controller = _int(card.get("controller_seat_id"))
        if controller is not None and local is not None and controller != local:
            continue  # an opponent's ward or tax: the ward policy owns it
        match = _PAY_LIFE.search(str(card.get("oracle_text") or ""))
        if not match:
            continue
        cost = int(match.group(1))
        after = life - cost
        if after <= max(LOW_LIFE_FLOOR, power):
            reason = (
                f"within reach of the {power} power on their board"
                if power >= after
                else "too low to spend on tempo"
            )
            return (
                f"Decline paying {cost} life for {card.get('name') or 'this effect'}: at {life} life it "
                f"would leave us at {after}, {reason}."
            )
    from arenamcp.land_entry_payment import unused_entry_life_payment

    return unused_entry_life_payment(decision, state, prompt_cards(decision, state))


# "Its owner may put it on top of their library. If they do, Clash of Elements deals 2
# damage to them. If they didn't ..., they put it on the bottom."
_TOP_OR_BOTTOM = re.compile(
    r"\bowner may put it on (?:the )?top of (?:their|his or her) library\b.*?\bif they do\b[^.]*?"
    r"\bdeals? (\d+) damage to them\b",
    re.IGNORECASE | re.DOTALL,
)
_COST_SYMBOL = re.compile(r"\{([^}]+)\}")
_SUBTYPE_COLOR = {"plains": "W", "island": "U", "swamp": "B", "mountain": "R", "forest": "G"}
_ADD_MANA_RE = re.compile(r"\badd\b([^.\n]+)", re.IGNORECASE)
_ANY_COLOR_RE = re.compile(r"\b(?:one mana of any color|mana of any type)\b", re.IGNORECASE)
_ALL_COLORS = frozenset("WUBRG")


def _is_land_card(card: dict) -> bool:
    if any("land" in str(t).lower() for t in (card.get("card_types") or [])):
        return True
    raw_tline = str(card.get("type_line") or "").lower()
    if "//" in raw_tline:
        raw_tline = raw_tline.split("//", 1)[0]
    return "land" in raw_tline.partition("—")[0].split()


def _land_colors(card: dict) -> frozenset[str] | None:
    """Colors this land can tap to produce without spell-type restrictions, or None when unknown."""
    subtypes = str(card.get("type_line") or "").lower().partition("—")[2].split()
    colors = {_SUBTYPE_COLOR[s] for s in subtypes if s in _SUBTYPE_COLOR}
    oracle = str(card.get("oracle_text") or "")
    has_add = bool(colors)
    if re.search(r"\bspend this mana only\b", oracle, re.IGNORECASE):
        return None
    if _ANY_COLOR_RE.search(oracle):
        colors |= _ALL_COLORS
        has_add = True
    for match in _ADD_MANA_RE.finditer(oracle):
        has_add = True
        for sym in _COST_SYMBOL.findall(match.group(1)):
            s = sym.lstrip("oO").upper()
            if s in _ALL_COLORS:
                colors.add(s)
    return frozenset(colors) if has_add else None


def _pips_covered(pips: list[frozenset[str]], land_colors: list[frozenset[str]]) -> bool:
    """Whether distinct untapped lands can satisfy every colored pip requirement."""
    if len(pips) > len(land_colors):
        return False

    def _assign(idx: int, used: int) -> bool:
        if idx == len(pips):
            return True
        req = pips[idx]
        for land_idx, avail in enumerate(land_colors):
            if not (used & (1 << land_idx)) and (req & avail):
                if _assign(idx + 1, used | (1 << land_idx)):
                    return True
        return False

    return _assign(0, 0)


def _shockland_untapped_covers_hand(state: dict, other_lands: list[dict], untapped: int) -> bool:
    """True when >=1 existing untapped lands already cover every single non-land spell in hand."""
    if untapped < 1 or state.get("hand_complete") is False:
        return False
    hand = state.get("hand")
    if not isinstance(hand, list) or not hand:
        return False
    if state.get("hand_count") is not None and state.get("hand_count") != len(hand):
        return False
    non_lands = [c for c in hand if isinstance(c, dict) and not _is_land_card(c)]
    if not non_lands:
        return False
    untapped_lands = [c for c in other_lands if c.get("is_tapped") is not True]
    land_colors = [_land_colors(c) for c in untapped_lands]
    if any(lc is None or not lc for lc in land_colors):
        return False
    for card in non_lands:
        raw_cost = str(card.get("mana_cost") or "").strip()
        if not raw_cost or "//" in raw_cost:
            return False
        symbols = [s.lstrip("oO") for s in _COST_SYMBOL.findall(raw_cost)]
        if not symbols or any(s.upper() == "X" for s in symbols):
            return False
        if _mana_value(card) > untapped:
            return False
        pips: list[frozenset[str]] = []
        for sym in symbols:
            upper = sym.upper()
            if upper.isdigit():
                continue
            if upper == "C":
                return False
            if "/" in upper:
                parts = upper.split("/")
                if "P" in parts or any(p.isdigit() for p in parts):
                    continue
                choices = frozenset(p for p in parts if p in _ALL_COLORS)
                if choices:
                    pips.append(choices)
            elif upper in _ALL_COLORS:
                pips.append(frozenset({upper}))
        if pips and not _pips_covered(pips, [lc for lc in land_colors if lc is not None]):
            return False
    return True


def _mana_value(card: dict) -> int:
    total = 0
    for symbol in _COST_SYMBOL.findall(str(card.get("mana_cost") or "")):
        symbol = symbol.lstrip("oO")
        total += int(symbol) if symbol.isdigit() else (0 if symbol.upper() == "X" else 1)
    return total


def _is_token(card: dict) -> bool:
    kind = str(card.get("object_kind") or "").upper()
    return kind == "TOKEN" or "token" in str(card.get("type_line") or "").lower().split("—")[0]


def top_or_bottom_choice(decision: Any, state: dict) -> tuple[str, str]:
    """(option id, reason) for "put your permanent on top of your library and take N damage,
    or on the bottom"; ("", "") when no rule applies.

    Pro YFRA game 2026-10-18, match 1: Clash of Elements on Garruk (turn 12) -
    top, take 2, redraw and recast him; on the Beast token (turn 14) - bottom,
    since a token leaves the library at once. Top is taken only for a nontoken
    planeswalker or a permanent of mana value 3 or more, and only when the
    damage leaves us out of reach of their board.
    """
    if getattr(decision, "request_type", "") != "OptionalAction" or not hasattr(decision, "find"):
        return "", ""
    accept, decline = decision.find("optional:accept"), decision.find("optional:decline")
    if accept is None or decline is None:
        return "", ""
    local = _local_seat(state)
    cards = prompt_cards(decision, state)
    damage = None
    for card in cards:
        match = _TOP_OR_BOTTOM.search(str(card.get("oracle_text") or ""))
        if match:
            damage = int(match.group(1))
            break
    if damage is None:
        return "", ""
    recipients = {_int(i) for i in (getattr(accept, "meta", None) or {}).get("recipients") or []}
    ours = []
    for card in cards:
        iid = _int(card.get("instance_id"))
        full = _find_card(state, iid or 0) or card
        if (recipients and iid not in recipients) or _TOP_OR_BOTTOM.search(
            str(full.get("oracle_text") or "")
        ):
            continue
        controller = _int(full.get("controller_seat_id") or full.get("owner_seat_id"))
        if local is not None and controller == local:
            ours.append(full)
    if len(ours) != 1:
        return "", ""
    target = ours[0]
    name = target.get("name") or "our permanent"
    if _is_token(target):
        return "optional:decline", (
            f"Put {name} on the bottom: a token leaves the library at once, so the top only costs "
            f"{damage} life."
        )
    types = (
        " ".join(str(t) for t in target.get("card_types") or []) + " " + str(target.get("type_line") or "")
    )
    valuable = "planeswalker" in types.lower() or _mana_value(target) >= 3
    life = _our_life(state, local)
    if not valuable or life is None:
        return "", ""
    after = life - damage
    if after <= max(LOW_LIFE_FLOOR, _their_power(state, local)):
        return "", ""
    return "optional:accept", (
        f"Put {name} on top of the library and take {damage}: we redraw it next turn (at {life} life, "
        f"{after} after) instead of losing it to the bottom."
    )
