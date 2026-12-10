"""Compare hand/library commander replacements without treating either choice as automatic."""

from __future__ import annotations

import re
from dataclasses import dataclass

from arenamcp.optional_prompts import _ZONES, _int, _local_seat, _prompt_str, _same_request


@dataclass(frozen=True)
class Replacement:
    card: dict
    destination: str
    casts: int | None
    printed: str
    command_cost: str
    top: bool


def replacement_facts(decision, state) -> Replacement | None:
    context = state.get("decision_context") or {}
    if decision.request_type != "OptionalAction":
        return None
    request_id = tuple(getattr(decision, "request_id", ()) or ())
    if len(request_id) != 2 or not all(value and value > 0 for value in request_id):
        return None
    same_ctx = _same_request(decision, context)
    if context and not same_ctx:
        return None
    accept = decision.find("optional:accept")
    if accept is None or decision.find("optional:decline") is None:
        return None
    meta = accept.meta or {}
    if not any("ZoneTransfer" in str(m) for m in meta.get("mechanics") or []):
        return None
    recipients = {_int(i) for i in meta.get("recipients") or []}
    if len(recipients) != 1 or recipients & {None, 0}:
        return None
    if same_ctx and recipients != {_int(i) for i in context.get("recipient_ids") or []}:
        return None
    iid = next(iter(recipients))
    local = _local_seat(state)
    if local is None:
        return None
    known_ids = {
        _int(i)
        for p in state.get("players") or []
        if p.get("seat_id") == local
        for i in p.get("commander_ids") or []
    }
    known_grps = {_int(i) for i in state.get("commander_grp_ids") or []} - {None}
    found = [
        (z, c)
        for z in _ZONES
        for c in state.get(z) or []
        if isinstance(c, dict) and _int(c.get("instance_id")) == iid
    ]
    if len(found) > 1:
        return None
    if len(found) == 1:
        zone, card = found[0]
        if (
            zone not in {"battlefield", "stack", "hand"}
            or _int(card.get("owner_seat_id")) != local
            or str(card.get("object_kind") or "").lower() not in {"card", "gameobjecttype_card"}
            or card.get("is_token")
        ):
            return None
        if iid not in known_ids and not (
            {_int(card.get("grp_id")), _int(card.get("base_grp_id"))} & known_grps
        ):
            return None
    else:
        # Moving from a hidden zone (e.g., library -> hand) has no visible zone entry,
        # but the matching request's prompt_cards + commander_ids identify the commander.
        if not same_ctx:
            return None
        p_cards = [
            c
            for c in context.get("prompt_cards") or []
            if isinstance(c, dict) and _int(c.get("instance_id")) == iid
        ]
        if len(p_cards) != 1:
            return None
        card = p_cards[0]
        owner = _int(card.get("owner_seat_id") or card.get("controller_seat_id"))
        if not (owner == local or (owner is None and iid in known_ids)):
            return None
        kind = str(card.get("object_kind") or "").lower()
        if card.get("is_token") or (kind and kind not in {"card", "gameobjecttype_card"}):
            return None
        if iid not in known_ids and not (
            {_int(card.get("grp_id")), _int(card.get("base_grp_id"))} & known_grps
        ):
            return None
        zone = "library"
    question = (
        (_prompt_str(context.get("prompt")) if same_ctx else "")
        or _prompt_str(getattr(decision, "prompt_text", ""))
        or _prompt_str(meta.get("promptText"))
    )
    # Use the current rendered Arena question, not an inferred destination from an old spell.
    match = re.fullmatch(r"Put (.+) in the command zone or in your (hand|library)\?", question.strip(), re.I)
    if not match or match.group(1).casefold() != str(card.get("name") or "").casefold():
        return None
    from arenamcp.board_model import _casts_so_far, _with_generic

    casts = _casts_so_far(state, card)
    printed = str(card.get("mana_cost") or "")
    if not printed:
        catalog = state.get("deck_catalog")
        if isinstance(catalog, dict):
            for gid in (_int(card.get("grp_id")), _int(card.get("base_grp_id"))):
                if gid is None:
                    continue
                entry = catalog.get(gid) or catalog.get(str(gid))
                if isinstance(entry, dict) and entry.get("mana_cost"):
                    printed = str(entry["mana_cost"])
                    break
    cost = _with_generic(printed, 2 * casts) if printed and casts is not None else ""
    # A single other counter on the stack with this exact instruction establishes top.
    # Other library movements retain unknown placement rather than inventing the next draw.
    others = [c for c in state.get("stack") or [] if c.get("instance_id") != iid]
    top = (
        match.group(2).lower() == "library"
        and zone == "stack"
        and len(others) == 1
        and bool(
            re.search(
                r"counter target spell\.\s*if that spell is countered this way, put it on top of its owner's library",
                str(others[0].get("oracle_text") or "").replace("’", "'"),
                re.I,
            )
        )
    )
    return Replacement(card, match.group(2).lower(), casts, printed, cost, top)


def replacement_note(decision, state) -> str:
    facts = replacement_facts(decision, state)
    if facts is None:
        return ""
    name = facts.card["name"]
    destination = "top of your library" if facts.top else "your " + facts.destination
    note = (
        f"COMMANDER REPLACEMENT COMPARISON: {name} [instance {facts.card['instance_id']}]. "
        f"Accept sends this card to the command zone; decline sends it to {destination}. "
        "Neither choice casts it or pays mana now; relocation does not itself increase commander tax. "
    )
    if facts.printed and facts.command_cost:
        note += (
            f"Base recast from hand: {facts.printed}; from command: {facts.command_cost} "
            f"({facts.casts} previous command-zone cast(s), +{{{2 * facts.casts}}} tax). "
            "These are base mana costs plus commander tax; apply any current cost modifiers separately. "
        )
    else:
        note += "Commander cast count or printed cost is unknown; do not assume a two-mana difference. "
    if facts.destination == "hand":
        note += (
            "Hand preserves access without paying commander tax. When hand is cheaper, prefer that recast unless a concrete "
            "hand-risk, casting restriction, or other benefit justifies command-zone access. "
        )
    elif facts.top:
        note += (
            "This is top-library, not a return to hand. The commander must be drawn/recovered before a hand cast. "
            "Compare drawing it for a tax-free hand recast with command-zone access plus drawing another card; "
            "account for turn order, draw replacement/denial, milling and current mana. "
            "A normal draw trigger applies in either branch; top-library does not itself add an extra draw. "
        )
    else:
        note += (
            "This is library, not hand; placement/recovery timing is not established here. "
            "Weigh reliable command-zone access against actual library recovery and any tax saved on a hand recast. "
        )
    return (
        note
        + "Explain the concrete tradeoff; do not choose command automatically merely because it is the commander."
    )


def replacement_concern(decision, state, chosen, reason) -> str:
    facts = replacement_facts(decision, state)
    if facts is None:
        return ""
    reason_text = str(reason or "")
    if chosen == ["optional:accept"]:
        if not facts.command_cost or not facts.casts:
            return ""
        # Both choices remain legal. Only ask for a comparison when accepting the
        # more expensive recast with no cost/recovery/risk tradeoff at all.
        if re.search(
            r"\b(?:tax|mana|cost|cheaper|draw|drawing|discard|mill|lock|denial|restrict\w*)\b",
            reason_text,
            re.I,
        ):
            return ""
        return replacement_note(decision, state)
    if chosen == ["optional:decline"]:
        # Catch declining a commander replacement when the model misreads it as an
        # unrelated card trigger/ability, or declines into library with no recovery/cost tradeoff.
        misread_trigger = bool(re.search(r"\b(?:end[- ]step|trigger|ability)\b", reason_text, re.I))
        zone_recast_tradeoff = bool(
            re.search(
                r"\b(?:command\s+zone|commander\s+tax|recast|replacement|"
                r"top of (?:my |our |your |the )?library|"
                r"return(?:ing)? (?:it |him |her |the commander )?to (?:my |our |your )?hand)\b",
                reason_text,
                re.I,
            )
        )
        if misread_trigger and not zone_recast_tradeoff:
            return replacement_note(decision, state)
        lib_tradeoff = bool(
            re.search(
                r"\b(?:library|top|bottom|draw|drawing|seek|tutor|tax|mana|cost|cheaper|recast)\b",
                reason_text,
                re.I,
            )
        )
        if facts.destination == "library" and not lib_tradeoff:
            return replacement_note(decision, state)
    return ""
