"""Strategy, playbook validation, and tactical coaching guidance for Caldera Breaker combo decks.

Works for any deck (any commander, printing, land base, or sacrifice draw spell)
that pairs Caldera Breaker with a creature-sacrifice spell (such as Village Rites,
Corrupted Conviction, Deadly Dispute, etc.) and optionally Crucias, Titan of the Waves.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

_SAC_ADDITIONAL_COST_RE = re.compile(
    r"as an additional cost to cast this spell,\s*sacrifice a creature",
    re.I,
)
_RACE_OR_ETB_DIRECT_FACE_RE = re.compile(
    r"caldera breaker[^.]*\b(?:etb|enters)\b[^.]*(?:deals?\s+(?:\d+|that much)\s+damage\s+to\s+"
    r"(?:a\s+player|the\s+opponent|opponent(?:'s)?\s+face|any\s+target|a\s+target(?!(?:\s+creature|\s+planeswalker))))|"
    r"deal\s+\d+\s+damage\s+to\s+a\s+target(?!(?:\s+creature|\s+planeswalker))\b[^.]*\betb\b",
    re.I,
)
_SECOND_COPY_RE = re.compile(
    r"\b(?:second|another|extra)\s+copy\s+of\s+(?:the\s+)?(?:caldera\s+)?breaker\b",
    re.I,
)
_OPPONENT_BURN_BLOCK_RE = re.compile(
    r"you have (?:hexproof|shroud)"
    r"|protection from (?:everything|red)"
    r"|can't lose the game"
    r"|prevent all damage"
    r"|damage can't reduce your life"
    r"|can't be dealt damage",
    re.I,
)
_SORCERY_LOCK_RE = re.compile(
    r"cast spells only any time they could cast a sorcery"
    r"|opponents? can't cast spells during your turn"
    r"|can't cast spells during your turn"
    r"|teferi,\s*time raveler"
    r"|grand abolisher"
    r"|myrel,\s*shield of argive"
    r"|kutzil,\s*malamet exemplar",
    re.I,
)
_DAMAGE_IMMUNE_RE = re.compile(
    r"\bindestructible\b"
    r"|protection from (?:red|everything|creatures)"
    r"|prevent all damage that would be dealt to (?:this|it|creatures)",
    re.I,
)
_BRACE_NORM_RE = re.compile(r"\{o([^}]+)\}", re.I)


def _norm_text(value: Any) -> str:
    return _BRACE_NORM_RE.sub(lambda m: "{" + m.group(1).upper() + "}", str(value or ""))


def _local_seat(state: Mapping[str, Any]) -> int | None:
    seat = state.get("local_seat_id")
    if isinstance(seat, int) and not isinstance(seat, bool):
        return seat
    for player in state.get("players") or ():
        if isinstance(player, Mapping) and player.get("is_local"):
            sid = player.get("seat_id")
            if isinstance(sid, int) and not isinstance(sid, bool):
                return sid
    return None


def _zone(state: Mapping[str, Any], name: str) -> list[dict[str, Any]]:
    direct = state.get(name)
    if isinstance(direct, list):
        return [c for c in direct if isinstance(c, dict)]
    zones = state.get("zones")
    if isinstance(zones, Mapping):
        raw = zones.get("my_hand") or zones.get("hand") if name == "hand" else zones.get(name)
        if isinstance(raw, list):
            return [c for c in raw if isinstance(c, dict)]
    return []


def _is_ours(card: Mapping[str, Any], local: int | None, *, by_owner: bool = False) -> bool:
    if local is None:
        return True
    if by_owner:
        owner = card.get("owner_seat_id")
        if owner is not None:
            return owner == local
    ctrl = card.get("controller_seat_id")
    if ctrl is not None:
        return ctrl == local
    owner = card.get("owner_seat_id")
    return owner in (None, local)


def _opp_life(state: Mapping[str, Any]) -> int | None:
    local = _local_seat(state)
    opp_seat = state.get("opponent_seat_id")
    for player in state.get("players") or ():
        if not isinstance(player, Mapping):
            continue
        sid = player.get("seat_id")
        if player.get("is_local") or (local is not None and sid == local):
            continue
        if opp_seat is not None and sid != opp_seat:
            continue
        life = player.get("life_total")
        if isinstance(life, (int, float)) and not isinstance(life, bool):
            return int(life)
    return None


def is_caldera_breaker(card: Mapping[str, Any] | None) -> bool:
    if not isinstance(card, Mapping):
        return False
    name = str(card.get("name") or "").strip().casefold()
    if name == "caldera breaker":
        return True
    oracle = _norm_text(card.get("oracle_text")).casefold()
    return (
        "exile all mountain cards from your library" in oracle
        and "conjure four cards named volcanic geyser" in oracle
    )


def is_volcanic_geyser(card: Mapping[str, Any] | None) -> bool:
    if not isinstance(card, Mapping):
        return False
    name = str(card.get("name") or "").strip().casefold()
    if name == "volcanic geyser":
        return True
    cost = _norm_text(card.get("mana_cost")).upper()
    oracle = _norm_text(card.get("oracle_text")).casefold()
    return "{X}{R}{R}" in cost and "deals x damage to any target" in oracle


def is_crucias(card: Mapping[str, Any] | None) -> bool:
    if not isinstance(card, Mapping):
        return False
    return str(card.get("name") or "").strip().casefold() == "crucias, titan of the waves"


def is_creature_sac_spell(card: Mapping[str, Any] | None) -> bool:
    if not isinstance(card, Mapping):
        return False
    tline = str(card.get("type_line") or "").lower()
    if tline and "instant" not in tline and "sorcery" not in tline:
        return False
    oracle = _norm_text(card.get("oracle_text"))
    if _SAC_ADDITIONAL_COST_RE.search(oracle):
        return True
    low = oracle.lower()
    return "sacrifice a creature" in low and "draw" in low and bool(tline)


def is_creature_sac_draw_spell(card: Mapping[str, Any] | None) -> bool:
    if not is_creature_sac_spell(card):
        return False
    return "draw" in _norm_text(card.get("oracle_text")).lower()


def _catalog_entries(catalog: Any) -> list[tuple[int, dict[str, Any]]]:
    if not isinstance(catalog, Mapping):
        return []
    out: list[tuple[int, dict[str, Any]]] = []
    for raw_gid, card in catalog.items():
        if not isinstance(card, Mapping):
            continue
        try:
            gid = int(raw_gid)
        except (TypeError, ValueError):
            continue
        out.append((gid, dict(card)))
    return out


def has_caldera_breaker_combo_catalog(
    catalog: Any,
    commanders: Iterable[int] = (),
    deck_cards: Iterable[int] = (),
) -> bool:
    """True when the deck catalog pairs Caldera Breaker with a creature-sacrifice spell."""
    del commanders, deck_cards
    entries = _catalog_entries(catalog)
    has_breaker = any(is_caldera_breaker(card) for _, card in entries)
    has_sac = any(is_creature_sac_spell(card) for _, card in entries)
    return has_breaker and has_sac


def _card_for_gid(
    state: Mapping[str, Any], gid: Any, *, catalog: Mapping[Any, Any] | None = None
) -> dict[str, Any]:
    if isinstance(catalog, Mapping):
        found = catalog.get(gid) or catalog.get(str(gid))
        if isinstance(found, Mapping):
            return dict(found)
    deck_cat = state.get("deck_catalog")
    if isinstance(deck_cat, Mapping):
        found = deck_cat.get(gid) or deck_cat.get(str(gid))
        if isinstance(found, Mapping):
            return dict(found)
    return {}


def _option_card(
    state: Mapping[str, Any], meta: Mapping[str, Any], *, catalog: Mapping[Any, Any] | None = None
) -> dict[str, Any]:
    from arenamcp.play_safety import find_source

    card = find_source(dict(state), dict(meta))
    if card:
        return card
    gid = meta.get("grpId")
    return _card_for_gid(state, gid, catalog=catalog)


def _our_exiled_mountains_count(state: Mapping[str, Any]) -> int:
    local = _local_seat(state)
    count = 0
    for card in _zone(state, "exile"):
        if not _is_ours(card, local, by_owner=True):
            continue
        name = str(card.get("name") or "").lower()
        tline = str(card.get("type_line") or "").lower()
        if "mountain" in name or "mountain" in tline:
            count += 1
    return count


def _our_controlled_breakers(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    local = _local_seat(state)
    return [
        card for card in _zone(state, "battlefield") if _is_ours(card, local) and is_caldera_breaker(card)
    ]


def _breaker_etb_on_stack(state: Mapping[str, Any]) -> bool:
    breakers = _our_controlled_breakers(state)
    breaker_iids = {c.get("instance_id") for c in breakers if c.get("instance_id") is not None}
    for item in _zone(state, "stack"):
        oracle = _norm_text(item.get("oracle_text")).lower()
        if (
            "exile all mountain cards from your library" in oracle
            or "deals that much damage to target creature or planeswalker" in oracle
        ):
            return True
        kind = str(item.get("object_kind") or "").upper()
        if kind != "ABILITY":
            continue
        name = str(item.get("name") or "").lower()
        src_id = item.get("source_id") or item.get("source_instance_id") or item.get("sourceId")
        if ("caldera breaker" in name or (src_id is not None and src_id in breaker_iids)) and (
            "dies" not in oracle and "graveyard" not in oracle
        ):
            return True
    return False


def _breaker_ready_to_sacrifice(state: Mapping[str, Any]) -> dict[str, Any] | None:
    breakers = _our_controlled_breakers(state)
    if not breakers:
        return None
    if _breaker_etb_on_stack(state):
        return None
    if _our_exiled_mountains_count(state) < 5:
        return None
    return next((c for c in breakers if not c.get("is_token")), breakers[0])


def _max_volcanic_geyser_x(state: Mapping[str, Any], card: Mapping[str, Any] | None = None) -> int:
    from arenamcp.play_safety import exact_mana_total
    from arenamcp.rules_engine import RulesEngine

    local = _local_seat(state)
    if local is None:
        return 0
    pool = RulesEngine._get_mana_pool(dict(state), local)
    if not RulesEngine._can_afford("{R}{R}", pool):
        return 0
    exact_total = exact_mana_total(dict(state))
    pool_total = int(pool.get("total") or 0)
    total = exact_total if isinstance(exact_total, int) else pool_total
    # Also respect explicit player mana_pool if provided directly in state
    for player in state.get("players") or ():
        if isinstance(player, Mapping) and (player.get("is_local") or player.get("seat_id") == local):
            pmp = player.get("mana_pool")
            if isinstance(pmp, Mapping):
                p_total = sum(v for v in pmp.values() if isinstance(v, int) and v > 0)
                if p_total > total:
                    total = p_total
    del card
    return max(0, int(total) - 2)


def _opponent_burn_blocked(state: Mapping[str, Any]) -> bool:
    local = _local_seat(state)
    for zone_name in ("battlefield", "command", "exile"):
        for card in _zone(state, zone_name):
            if _is_ours(card, local):
                continue
            blob = f"{card.get('name') or ''}\n{_norm_text(card.get('oracle_text'))}"
            if _OPPONENT_BURN_BLOCK_RE.search(blob):
                return True
    for player in state.get("players") or ():
        if not isinstance(player, Mapping):
            continue
        if player.get("is_local") or (local is not None and player.get("seat_id") == local):
            continue
        for key in ("designations", "statuses", "effects"):
            raw = player.get(key)
            if raw and _OPPONENT_BURN_BLOCK_RE.search(str(raw)):
                return True
    return False


def _sac_spell_names(catalog: Any) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for _, card in _catalog_entries(catalog):
        if is_creature_sac_spell(card):
            name = str(card.get("name") or "").strip()
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                names.append(name)
    return names


def analysis_note(
    catalog: Any,
    commanders: Iterable[int] = (),
    deck_cards: Iterable[int] = (),
) -> str:
    """Return oracle-grounded combo facts for playbook generation, or '' if inapplicable."""
    if not has_caldera_breaker_combo_catalog(catalog, commanders, deck_cards):
        return ""
    entries = _catalog_entries(catalog)
    counts = Counter(gid for gid in deck_cards if isinstance(gid, int) and gid > 4)
    total_cards = sum(counts.values())
    land_count = 0
    mountain_count = 0
    breaker_count = 0
    for gid, card in entries:
        n = counts.get(gid, 1)
        tline = str(card.get("type_line") or "").lower()
        name = str(card.get("name") or "").lower()
        if "land" in tline:
            land_count += n
        if "mountain" in tline or "mountain" in name:
            mountain_count += n
        if is_caldera_breaker(card):
            breaker_count += n if counts else 1

    sac_names = _sac_spell_names(catalog) or ["the creature-sacrifice draw spell"]
    sac_list = ", ".join(sac_names)
    has_crucias = any(is_crucias(card) for _, card in entries)

    parts: list[str] = []
    if total_cards:
        parts.append(
            f"Starting-list facts: {total_cards} main-deck cards, {land_count} lands "
            f"({mountain_count} Mountain-typed)."
        )
    if breaker_count == 1:
        parts.append("Singleton Caldera Breaker (only 1 copy in library; never assume a second copy).")
    parts.append(
        f"Combo rules: Caldera Breaker's ETB exiles all Mountain cards from your library and deals "
        f"damage ONLY to target creature or planeswalker an opponent controls (never a player or opponent's face). "
        f"Once Caldera Breaker's ETB resolves, IMMEDIATELY cast {sac_list} sacrificing Caldera Breaker "
        f"(never sacrifice Crucias or another creature instead when Caldera Breaker is ready). "
        f"Stack order: sacrificing Caldera Breaker as the additional cost puts its death trigger ABOVE "
        f"{sac_list} on the stack, returning all exiled Mountains untapped and conjuring four Volcanic Geysers "
        f"({{X}}{{R}}{{R}}, Instant) into the thinned library BEFORE {sac_list} draws two cards. "
        f"Immediately cast Volcanic Geyser for lethal X targeting the opponent's face directly."
    )
    if has_crucias:
        parts.append(
            "Crucias synergy: discard a land (MV 0) and choose ambitious to seek Caldera Breaker or "
            f"{sac_list}. If {sac_list} draws only lands after Caldera Breaker dies, recast Crucias with "
            "the returned Mountains before End Step and discard a land + choose ambitious to guarantee "
            "seeking Volcanic Geyser (MV 2 > 0) for an immediate instant-speed kill. "
            "Never attack with Crucias into any untapped blocker that can kill it unless the attack is lethal — "
            "surviving to the End Step to seek Caldera Breaker, the sacrifice spell, or Volcanic Geyser is "
            "strictly more important than 3 combat damage."
        )
    return " ".join(parts)


def validate_generated_plan(playbook: Any) -> None:
    """Reject known Caldera Breaker combo hallucinations in generated or cached playbooks."""
    catalog = getattr(playbook, "catalog", None)
    commanders = getattr(playbook, "commanders", ())
    if not has_caldera_breaker_combo_catalog(catalog, commanders):
        return
    data = getattr(playbook, "data", None)
    if not isinstance(data, Mapping):
        return

    claims: list[str] = [
        str(data.get(key) or "") for key in ("primary_plan", "backup_plan", "spoken_summary", "archetype")
    ]
    phases = data.get("phases")
    if isinstance(phases, Mapping):
        claims.extend(str(v or "") for v in phases.values())
    roles = data.get("card_roles")
    if isinstance(roles, Mapping):
        claims.extend(str(v or "") for v in roles.values())
    for mech in data.get("mechanisms") or ():
        if isinstance(mech, Mapping):
            claims.append(str(mech.get("effect") or ""))
    for rule in data.get("decision_rules") or ():
        if isinstance(rule, Mapping):
            claims.extend(str(rule.get(k) or "") for k in ("when", "prefer", "unless"))

    full_text = "\n".join(claims)
    for claim in claims:
        if _RACE_OR_ETB_DIRECT_FACE_RE.search(claim):
            raise ValueError(analysis_note(catalog, commanders))
        if commanders and _SECOND_COPY_RE.search(claim):
            raise ValueError(analysis_note(catalog, commanders))

    low = full_text.lower()
    if "volcanic geyser" not in low or "sacrifice" not in low:
        raise ValueError(analysis_note(catalog, commanders))

    study = data.get("study")
    if isinstance(study, Mapping):
        for row in study.get("cards") or ():
            if not isinstance(row, Mapping):
                continue
            gid = row.get("card")
            card = _card_for_gid({}, gid, catalog=catalog)
            if is_caldera_breaker(card) and str(row.get("role") or "").strip().lower() == "ramp":
                raise ValueError(analysis_note(catalog, commanders))

    chapters = data.get("study_chapters")
    if isinstance(chapters, Mapping):
        seq = chapters.get("sequencing")
        seq_rows = seq.get("sequencing") if isinstance(seq, Mapping) else seq
        if isinstance(seq_rows, list):
            for row in seq_rows:
                if not isinstance(row, Mapping):
                    continue
                row_id = row.get("id")
                try:
                    gid = int(row_id)
                except (TypeError, ValueError):
                    gid = 0
                card = _card_for_gid({}, gid, catalog=catalog)
                if is_caldera_breaker(card) and str(row.get("turn_window") or "").strip() == "1-3":
                    raise ValueError(analysis_note(catalog, commanders))


def _stack_top_sac_spell(state: Mapping[str, Any]) -> dict[str, Any] | None:
    local = _local_seat(state)
    stack = _zone(state, "stack")
    for item in reversed(stack):
        if _is_ours(item, local) and is_creature_sac_spell(item):
            return item
    return None


def _is_creature_sacrifice_select_n(decision: Any, state: Mapping[str, Any]) -> bool:
    """Verify SelectN is genuinely choosing a battlefield creature to sacrifice (not discard/etc.)."""
    options = list(getattr(decision, "options", ()) or ())
    if not options:
        return False
    local = _local_seat(state)
    bf_by_iid = {
        c.get("instance_id"): c
        for c in _zone(state, "battlefield")
        if c.get("instance_id") is not None and _is_ours(c, local)
    }
    hand_iids = {c.get("instance_id") for c in _zone(state, "hand") if c.get("instance_id") is not None}
    non_decline_ids: list[int] = []
    for opt in options:
        oid = str(getattr(opt, "option_id", "") or "")
        if oid == "select_n:decline":
            continue
        if not oid.startswith("sel:"):
            return False
        try:
            iid = int(oid[4:])
        except ValueError:
            return False
        if iid in hand_iids or iid not in bf_by_iid:
            return False
        non_decline_ids.append(iid)
    if not non_decline_ids:
        return False

    if _stack_top_sac_spell(state) is not None:
        return True

    context = state.get("decision_context") or {}
    text_blob = " ".join(
        str(v or "")
        for v in (
            getattr(decision, "prompt_text", ""),
            getattr(decision, "source_label", ""),
            context.get("type"),
            context.get("context"),
            state.get("pending_decision"),
        )
    ).lower()
    if "discard" in text_blob:
        return False
    if "sacrifice" in text_blob:
        return True

    source_label = str(getattr(decision, "source_label", "") or "").strip().casefold()
    if source_label:
        for zone_name in ("stack", "graveyard", "hand"):
            for card in _zone(state, zone_name):
                if str(card.get("name") or "").strip().casefold() == source_label and is_creature_sac_spell(
                    card
                ):
                    return True
    return False


def _casting_source_is_geyser(decision: Any, state: Mapping[str, Any]) -> bool:
    label = str(getattr(decision, "source_label", "") or "").strip().casefold()
    if label == "volcanic geyser":
        return True
    for opt in getattr(decision, "options", ()) or ():
        meta = getattr(opt, "meta", None) or {}
        src = _option_card(state, {"instanceId": meta.get("sourceId"), "grpId": meta.get("grpId")})
        if is_volcanic_geyser(src):
            return True
    return any(is_volcanic_geyser(item) for item in reversed(_zone(state, "stack")))


def _target_source_is_geyser(decision: Any, state: Mapping[str, Any]) -> bool:
    label = str(getattr(decision, "source_label", "") or "").strip().casefold()
    if label == "volcanic geyser":
        return True
    ctx = state.get("decision_context") or {}
    src_id = ctx.get("source_id") or ctx.get("sourceId")
    if src_id:
        for item in _zone(state, "stack"):
            if item.get("instance_id") == src_id and is_volcanic_geyser(item):
                return True
    stack = _zone(state, "stack")
    if stack and is_volcanic_geyser(stack[-1]):
        return True
    return False


def _target_source_is_breaker_etb(decision: Any, state: Mapping[str, Any]) -> bool:
    """True when SelectTargets is specifically for our Caldera Breaker's ETB damage trigger."""
    label = str(getattr(decision, "source_label", "") or "").strip().casefold()
    if label:
        if "caldera breaker" in label:
            return True
        if not label.startswith(("ability", "card #", "select")):
            return False
    ctx = state.get("decision_context") or {}
    ctx_name = str(ctx.get("source_card") or ctx.get("source_name") or "").strip().casefold()
    if ctx_name:
        if "caldera breaker" in ctx_name:
            return True
        if not ctx_name.startswith(("ability", "card #")):
            return False
    ctx_oracle = _norm_text(ctx.get("source_oracle_text") or ctx.get("source_card_oracle_text")).lower()
    if ctx_oracle:
        return (
            "exile all mountain cards from your library" in ctx_oracle
            or "deals that much damage to target creature or planeswalker" in ctx_oracle
        )
    breakers = _our_controlled_breakers(state)
    breaker_iids = {c.get("instance_id") for c in breakers if c.get("instance_id") is not None}
    stack = _zone(state, "stack")
    src_id = ctx.get("source_id") or ctx.get("sourceId")
    if src_id is not None:
        if src_id in breaker_iids:
            return True
        for item in stack:
            if item.get("instance_id") == src_id:
                item_oracle = _norm_text(item.get("oracle_text")).lower()
                item_src = item.get("source_id") or item.get("source_instance_id") or item.get("sourceId")
                return bool(
                    "exile all mountain cards from your library" in item_oracle
                    or "deals that much damage to target creature or planeswalker" in item_oracle
                    or (item_src is not None and item_src in breaker_iids)
                    or (is_caldera_breaker(item) and _is_ours(item, _local_seat(state)))
                )
        return False
    if stack:
        top = stack[-1]
        top_oracle = _norm_text(top.get("oracle_text")).lower()
        top_src = top.get("source_id") or top.get("source_instance_id") or top.get("sourceId")
        return bool(
            "exile all mountain cards from your library" in top_oracle
            or "deals that much damage to target creature or planeswalker" in top_oracle
            or (top_src is not None and top_src in breaker_iids)
            or (is_caldera_breaker(top) and _is_ours(top, _local_seat(state)))
        )
    return False


def _is_damage_killable(card: Mapping[str, Any]) -> bool:
    kws = {str(k or "").strip().lower() for k in (card.get("keywords") or ())}
    if "indestructible" in kws:
        return False
    oracle = _norm_text(card.get("oracle_text"))
    return not bool(_DAMAGE_IMMUNE_RE.search(oracle))


def _breaker_etb_hate_target(decision: Any, state: Mapping[str, Any]) -> tuple[str, str] | None:
    """Return (option_id, reason) when Breaker ETB can kill an opponent combo-hate permanent."""
    if not _target_source_is_breaker_etb(decision, state):
        return None
    local = _local_seat(state)
    bf_by_id: dict[int, dict[str, Any]] = {}
    for card in _zone(state, "battlefield"):
        iid = card.get("instance_id")
        if isinstance(iid, int) and not isinstance(iid, bool):
            bf_by_id[iid] = card

    sorcery_locks: list[tuple[str, str]] = []
    burn_blocks: list[tuple[str, str]] = []
    for opt in getattr(decision, "options", ()) or ():
        oid = str(getattr(opt, "option_id", "") or "")
        if not oid.startswith("tgt:") or not decision.selection_is_valid([oid]):
            continue
        try:
            tid = int(oid[4:])
        except ValueError:
            continue
        card = bf_by_id.get(tid)
        if not card or _is_ours(card, local):
            continue
        if not _is_damage_killable(card):
            continue
        name = str(card.get("name") or getattr(opt, "label", "") or "opponent permanent").strip()
        blob = f"{name}\n{_norm_text(card.get('oracle_text'))}"
        if _SORCERY_LOCK_RE.search(blob):
            sorcery_locks.append(
                (
                    oid,
                    f"Target {name} with Caldera Breaker's ETB damage to remove its instant-speed "
                    "casting restriction so Volcanic Geyser can win immediately when sought.",
                )
            )
        elif _OPPONENT_BURN_BLOCK_RE.search(blob):
            burn_blocks.append(
                (
                    oid,
                    f"Target {name} with Caldera Breaker's ETB damage to remove its burn/loss prevention "
                    "before firing lethal Volcanic Geyser.",
                )
            )
    if sorcery_locks:
        return sorcery_locks[0]
    if burn_blocks:
        return burn_blocks[0]
    return None


def _stack_geyser_x(state: Mapping[str, Any]) -> int | None:
    local = _local_seat(state)
    for item in reversed(_zone(state, "stack")):
        if _is_ours(item, local) and is_volcanic_geyser(item):
            for key in ("x_value", "chosen_x", "xValue"):
                val = item.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    return val
    return None


def _opponent_face_target_option(decision: Any, state: Mapping[str, Any]) -> str:
    local = _local_seat(state)
    opp_seats = {
        p.get("seat_id")
        for p in state.get("players") or ()
        if isinstance(p, Mapping)
        and isinstance(p.get("seat_id"), int)
        and not isinstance(p.get("seat_id"), bool)
        and not p.get("is_local")
        and p.get("seat_id") != local
    }
    if not opp_seats:
        opp_seat = state.get("opponent_seat_id")
        if isinstance(opp_seat, int) and not isinstance(opp_seat, bool) and opp_seat != local:
            opp_seats = {opp_seat}
    for opt in getattr(decision, "options", ()) or ():
        oid = str(getattr(opt, "option_id", "") or "")
        if not oid.startswith("tgt:"):
            continue
        try:
            tid = int(oid[4:])
        except ValueError:
            continue
        if tid in opp_seats and decision.selection_is_valid([oid]):
            return oid
    return ""


def _should_fire_sac_now(state: Mapping[str, Any], card: Mapping[str, Any]) -> bool:
    local = _local_seat(state)
    turn = state.get("turn") or {}
    active = turn.get("active_player")
    if local is not None and active in (None, local):
        return True
    # Opponent's turn: Instant-speed only if responding to stack OR during Combat/Ending.
    tline = str(card.get("type_line") or "").lower()
    if "instant" not in tline and "flash" not in _norm_text(card.get("oracle_text")).lower():
        return False
    if _zone(state, "stack"):
        return True
    phase = str(turn.get("phase") or "").removeprefix("Phase_").lower()
    return phase in {"combat", "ending"}


def _post_breaker_crucias_recovery_option(decision: Any, state: Mapping[str, Any]) -> tuple[str, str] | None:
    local = _local_seat(state)
    turn = state.get("turn") or {}
    if local is not None and turn.get("active_player") not in (None, local):
        return None
    phase = str(turn.get("phase") or "").removeprefix("Phase_").lower()
    if phase not in {"main1", "main2"}:
        return None
    if _zone(state, "stack"):
        return None
    if _our_controlled_breakers(state):
        return None
    if not any(
        _is_ours(c, local, by_owner=True) and is_caldera_breaker(c) for c in _zone(state, "graveyard")
    ):
        return None
    bf = _zone(state, "battlefield")
    land_count = sum(1 for c in bf if _is_ours(c, local) and "land" in str(c.get("type_line") or "").lower())
    if land_count < 20:
        return None
    hand = _zone(state, "hand")
    if any(is_volcanic_geyser(c) for c in hand):
        return None
    if not any("land" in str(c.get("type_line") or "").lower() for c in hand):
        return None
    zones = state.get("zones") if isinstance(state.get("zones"), Mapping) else {}
    lib_count = zones.get("library_count") if isinstance(zones, Mapping) else None
    if isinstance(lib_count, int) and lib_count <= 0:
        return None
    if any(_is_ours(c, local) and is_crucias(c) for c in bf):
        return None
    cmd_iids = {
        c.get("instance_id")
        for c in _zone(state, "command")
        if _is_ours(c, local, by_owner=True) and is_crucias(c)
    }
    if not cmd_iids:
        return None
    for opt in getattr(decision, "options", ()) or ():
        meta = getattr(opt, "meta", None) or {}
        if (
            getattr(opt, "payable", None) is True
            and meta.get("actionType") == "ActionType_Cast"
            and meta.get("instanceId") in cmd_iids
            and decision.selection_is_valid([opt.option_id])
        ):
            return (
                opt.option_id,
                "Cast Crucias before End Step with the returned Mountains to discard a land and choose "
                "ambitious, guaranteeing a Volcanic Geyser seek for instant-speed lethal.",
            )
    return None


def is_crucias_combo_context(state: Mapping[str, Any]) -> bool:
    """True when the current match/deck is a Caldera Breaker or land-heavy Crucias combo list."""
    catalog = state.get("deck_catalog")
    if isinstance(catalog, Mapping):
        for card in catalog.values():
            if isinstance(card, Mapping) and (is_caldera_breaker(card) or is_volcanic_geyser(card)):
                return True
    for zone_name in ("hand", "battlefield", "graveyard", "exile", "stack"):
        for card in _zone(state, zone_name):
            if is_caldera_breaker(card) or is_volcanic_geyser(card):
                return True
    deck_cards = state.get("deck_cards")
    if isinstance(deck_cards, list) and len(deck_cards) >= 50 and len(set(deck_cards)) <= 15:
        return True
    local = _local_seat(state)
    our_lands = sum(
        1
        for card in _zone(state, "battlefield")
        if _is_ours(card, local) and "land" in str(card.get("type_line") or "").lower()
    )
    return our_lands >= 20


def _opponent_has_untapped_mana(state: Mapping[str, Any], local: int | None) -> bool:
    for card in _zone(state, "battlefield"):
        if _is_ours(card, local) or card.get("is_tapped"):
            continue
        tline = str(card.get("type_line") or "").lower()
        oracle = _norm_text(card.get("oracle_text")).lower()
        if "land" in tline or ("{t}" in oracle and "add" in oracle):
            return True
    return False


def crucias_combo_hold_attackers(
    state: Mapping[str, Any],
    attackers: Iterable[Mapping[str, Any]],
    blockers: Iterable[Mapping[str, Any]],
    *,
    opp_life: int = 20,
    forced: Iterable[int] = (),
) -> dict[int, str]:
    """Hold Crucias back in combo decks when attacking risks losing the End Step seek."""
    if not state or not is_crucias_combo_context(state):
        return {}
    hand = _zone(state, "hand")
    if not hand:
        return {}
    zones = state.get("zones") if isinstance(state.get("zones"), Mapping) else {}
    lib_count = zones.get("library_count") if isinstance(zones, Mapping) else None
    if isinstance(lib_count, int) and lib_count <= 0:
        return {}

    from arenamcp.combat_solver import _can_block, _resolve_attacker

    local = _local_seat(state)
    forced_set = set(forced)
    blocker_list = [dict(b) for b in blockers]

    our_lands = sum(
        1
        for card in _zone(state, "battlefield")
        if _is_ours(card, local) and "land" in str(card.get("type_line") or "").lower()
    )
    breaker_in_gy = any(
        _is_ours(card, local, by_owner=True) and is_caldera_breaker(card)
        for card in _zone(state, "graveyard")
    )
    guaranteed_geyser_setup = (
        breaker_in_gy
        and our_lands >= 20
        and not any(is_volcanic_geyser(c) for c in hand)
        and any("land" in str(c.get("type_line") or "").lower() for c in hand)
    )
    opp_hand_count = zones.get("opponent_hand_count") if isinstance(zones, Mapping) else None
    opp_has_hidden_cards = opp_hand_count is None or (isinstance(opp_hand_count, int) and opp_hand_count > 0)
    opp_open_mana = _opponent_has_untapped_mana(state, local)

    holds: dict[int, str] = {}
    for raw_attacker in attackers:
        attacker = dict(raw_attacker)
        iid = attacker.get("instance_id")
        if not isinstance(iid, int) or isinstance(iid, bool) or iid in forced_set:
            continue
        if not is_crucias(attacker):
            continue

        legal = [b for b in blocker_list if _can_block(attacker, b)]
        if legal and _resolve_attacker(attacker, legal).attacker_died:
            single_killers = [b for b in legal if _resolve_attacker(attacker, [b]).attacker_died]
            named = single_killers[:1] or legal[:2]
            blocker_names = ", ".join(str(b.get("name") or "blocker") for b in named)
            holds[iid] = f"Preserve Crucias for the end-step seek (would die to a block by {blocker_names})"
            continue

        power = attacker.get("power")
        atk_power = int(power) if isinstance(power, (int, float)) and not isinstance(power, bool) else 3
        if guaranteed_geyser_setup and opp_life > atk_power and opp_open_mana and opp_has_hidden_cards:
            holds[iid] = (
                "Preserve Crucias for the guaranteed end-step Volcanic Geyser seek instead of risking "
                "flash blockers or combat tricks"
            )
    return holds


def priority_note(decision: Any, state: Mapping[str, Any], playbook: Any = None) -> str:
    """Concise live prompt guidance for Caldera Breaker combo windows."""
    if decision is None or not state:
        return ""
    catalog = getattr(playbook, "catalog", None) if playbook is not None else state.get("deck_catalog")
    req_type = getattr(decision, "request_type", "")
    if req_type not in {
        "ActionsAvailable",
        "SelectN",
        "CastingTimeOptions",
        "SelectTargets",
        "DeclareAttackers",
    }:
        return ""

    opp_life = _opp_life(state)
    local = _local_seat(state)
    hand = _zone(state, "hand")
    bf = _zone(state, "battlefield")
    has_geyser_hand = any(is_volcanic_geyser(c) for c in hand)
    has_geyser_stack = any(_is_ours(c, local) and is_volcanic_geyser(c) for c in _zone(state, "stack"))
    sac_in_hand = [c for c in hand if is_creature_sac_draw_spell(c)]
    breaker = _breaker_ready_to_sacrifice(state)

    if req_type == "DeclareAttackers":
        if hand and is_crucias_combo_context(state) and any(_is_ours(c, local) and is_crucias(c) for c in bf):
            return (
                "Caldera Breaker combo: do NOT attack with Crucias into any blocker that can kill it "
                "(or into open mana when waiting to seek Volcanic Geyser at End Step) — keeping Crucias "
                "alive for its End Step seek is critical."
            )
        return ""

    if req_type == "SelectTargets":
        hate = _breaker_etb_hate_target(decision, state)
        if hate is not None:
            return f"Caldera Breaker combo: {hate[1]}"

    if req_type in {"CastingTimeOptions", "SelectTargets"} and has_geyser_stack:
        if opp_life is not None and opp_life > 0:
            return (
                f"Caldera Breaker combo: Volcanic Geyser is lethal right now (opponent at {opp_life} life). "
                "Choose X >= opponent's life and target the opponent's face directly."
            )

    if req_type == "ActionsAvailable" and has_geyser_hand and opp_life is not None and opp_life > 0:
        if _max_volcanic_geyser_x(state) >= opp_life and not _opponent_burn_blocked(state):
            return (
                f"Caldera Breaker combo: cast Volcanic Geyser immediately for X >= {opp_life} "
                "targeting the opponent's face for lethal."
            )

    if req_type == "SelectN" and breaker is not None and _is_creature_sacrifice_select_n(decision, state):
        return (
            "Caldera Breaker combo: ALWAYS sacrifice Caldera Breaker right away (never Crucias or another "
            "creature) so its death trigger returns all exiled Mountains and conjures four Volcanic Geysers "
            "before the draw resolves."
        )

    if req_type == "ActionsAvailable" and breaker is not None and sac_in_hand:
        sac_name = str(sac_in_hand[0].get("name") or "the sacrifice draw spell")
        return (
            f"Caldera Breaker combo: Caldera Breaker has already exiled Mountains. Cast {sac_name} right away "
            "sacrificing Caldera Breaker (do NOT hold it as a blocker) to return all Mountains untapped, "
            "conjure Volcanic Geysers, and draw two cards."
        )

    if req_type == "ActionsAvailable" and _post_breaker_crucias_recovery_option(decision, state) is not None:
        return (
            "Caldera Breaker combo recovery: Caldera Breaker is in the graveyard and Mountains are on board. "
            "Cast Crucias before End Step, then discard a land (MV 0) and choose ambitious to guarantee "
            "seeking Volcanic Geyser."
        )

    if (
        req_type == "ActionsAvailable"
        and breaker is None
        and sac_in_hand
        and any(_is_ours(c, local) and is_crucias(c) for c in bf)
        and (
            (isinstance(catalog, Mapping) and has_caldera_breaker_combo_catalog(catalog))
            or any(is_caldera_breaker(c) for c in hand)
        )
    ):
        sac_name = str(sac_in_hand[0].get("name") or "the sacrifice draw spell")
        return (
            f"Caldera Breaker combo: preserve Crucias and save {sac_name} to sacrifice Caldera Breaker "
            "once its ETB resolves — NEVER sacrifice Crucias to draw. Crucias's seek is an End Step "
            "trigger (NOT an ETB trigger), so Elesh Norn, Mother of Machines / Hushbringer do not stop it."
        )

    return ""
