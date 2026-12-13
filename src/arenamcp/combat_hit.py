"""Terminal combat-hit abilities and combat-damage post-combat finisher reach."""

from __future__ import annotations

import re
from dataclasses import dataclass

from arenamcp.combat_keywords import has_combat_keyword
from arenamcp.combat_protection import (
    board_prevents_damage_prevention,
    prevents_damage,
    protected_from_source,
)

_COUNT_WORDS: dict[str, int] = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
}

_COUNTER_TRIGGER_RE = re.compile(
    r"whenever (?P<who>[^,.\n]+?) deals? combat damage"
    r"(?: to (?P<to>[^,.\n]+))?,\s*"
    r"put (?P<n>a|an|one|two|three|four|five|six|\d+) "
    r"(?P<kind>[a-z0-9+/\- ]+?) counters? on ",
    re.IGNORECASE,
)

_DIRECT_SHRINK_TRIGGER_RE = re.compile(
    r"whenever (?P<who>[^,.\n]+?) deals? combat damage"
    r"(?: to (?P<to>[^,.\n]+))?,\s*"
    r"[^.\n]*?target (?:[a-z]+ )*?creature gets? [\-−](?P<shrink_p>\d+)/[\-−](?P<shrink_t>\d+)",
    re.IGNORECASE,
)

_DIRECT_DAMAGE_TRIGGER_RE = re.compile(
    r"whenever (?P<who>[^,.\n]+?) deals? combat damage"
    r"(?: to (?P<to>[^,.\n]+))?,\s*"
    r"[^.\n]*?deals? (?P<dmg>\d+) damage to (?:any target|target (?:[a-z]+ )*?creature)",
    re.IGNORECASE,
)

_REMOVE_COUNTER_RE = re.compile(
    r"remove (?P<n>a|an|one|two|three|four|five|six|\d+) "
    r"(?P<kind>[a-z0-9+/\- ]+?) counters? from ",
    re.IGNORECASE,
)

_SHRINK_EFFECT_RE = re.compile(
    r"target (?:[a-z]+ )*?creature gets? [\-−](\d+)/[\-−](\d+)",
    re.IGNORECASE,
)

_DAMAGE_EFFECT_RE = re.compile(
    r"deals? (\d+) damage to (?:any target|target (?:[a-z]+ )*?creature)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CombatDamageDebuffReach:
    """Post-combat toughness-shrink or damage unlocked when an attacker deals combat damage."""

    source_name: str
    source_id: int | None
    counters_gained: int = 0
    existing_counters: int = 0
    counters_per_activation: int = 1
    toughness_reduction_per_activation: int = 0
    damage_per_activation: int = 0
    mana_cost_per_activation: int = 0
    flat_toughness_reduction: int = 0
    flat_damage: int = 0
    triggers_on_any_combat_damage: bool = True
    counter_kind: str = ""
    requires_source_survival: bool = False
    targets_creature: bool = True


@dataclass(frozen=True)
class TriggerKillLine:
    """Combat-damage trigger finisher allowing an attacker to kill a larger blocker post-combat."""

    attacker_id: int | None
    attacker_name: str
    blocker_id: int | None
    blocker_name: str
    source_name: str
    combat_damage: int
    counters_gained: int
    toughness_reduction: int
    post_damage: int
    advisory: str
    mana_spent: int = 0


def _clean_text(raw: str) -> str:
    text = re.sub(r"<[^>]*>", "", str(raw or "")).replace("’", "'").replace("−", "-").replace("–", "-")
    # Preserve brace mana symbols while stripping parenthetical reminder text.
    symbols = re.findall(r"\{[^}]*\}", text)
    masked = re.sub(r"\{[^}]*\}", lambda _m, n=iter(range(len(symbols))): f"\x00{next(n)}\x00", text)
    while re.search(r"\([^()]*\)", masked):
        masked = re.sub(r"\([^()]*\)", "", masked)
    return re.sub(r"\x00(\d+)\x00", lambda m: symbols[int(m.group(1))], masked).lower()


def _parse_count(token: str | None) -> int:
    if not token:
        return 1
    low = token.strip().lower()
    if low.isdigit():
        return int(low)
    return _COUNT_WORDS.get(low, 1)


def _mana_cost_value(cost_part: str) -> int:
    total = 0
    for group in re.findall(r"\{([^}]*)\}", cost_part.lower()):
        for tok in re.split(r"[o\s]+", group):
            if not tok or tok in ("t", "q", "x"):
                continue
            total += int(tok) if tok.isdigit() else 1
    return total


def _existing_counter_count(card: dict, kind: str) -> int:
    counters = card.get("counters") or {}
    if not isinstance(counters, dict) or not kind:
        return 0
    wanted = kind.strip().lower()
    total = 0
    for key, val in counters.items():
        if isinstance(val, bool):
            continue
        k = str(key).lower().removeprefix("countertype_")
        if k == wanted or k.endswith(wanted) or wanted in k:
            try:
                total += max(0, int(val))
            except (TypeError, ValueError):
                continue
    return total


def _ability_blocks(text: str) -> list[str]:
    """Group modal bullet lines (• / - / *) with their preceding ability header."""
    blocks: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if blocks and (line.startswith(("•", "-", "*")) or blocks[-1].rstrip().endswith(("—", "-"))):
            blocks[-1] = f"{blocks[-1]}\n{line}"
        else:
            blocks.append(line)
    return blocks


def _subject_matches(who: str, source: dict, *, attached: bool) -> bool:
    subject = who.strip().lower()
    if attached:
        return any(tok in subject for tok in ("equipped creature", "enchanted creature", "this creature"))
    name = str(source.get("name") or "").strip().lower()
    short = name.split(",", 1)[0].strip() if name else ""
    allowed = {"this creature", "~", "cardname"}
    if name:
        allowed.add(name)
    if short:
        allowed.add(short)
    return subject in allowed


def _triggers_on_any(target_clause: str | None) -> bool:
    if not target_clause:
        return True
    t = target_clause.strip().lower()
    if "creature" in t:
        return True
    return not any(word in t for word in ("player", "opponent", "planeswalker", "battle"))


def _is_equipment(card: dict) -> bool:
    types = f"{card.get('type_line') or ''} {' '.join(str(s) for s in (card.get('subtypes') or ()))}".lower()
    return "equipment" in types


def _attached_permanents(attacker: dict, battlefield: list[dict] | None) -> list[dict]:
    if not battlefield:
        return []
    host_id = attacker.get("instance_id")
    if host_id is None:
        return []
    reverse = set(attacker.get("attached_with_ids") or ())
    attached: list[dict] = []
    for perm in battlefield:
        if not isinstance(perm, dict) or perm is attacker or perm.get("is_phased_out"):
            continue
        pid = perm.get("attached_to_id")
        if pid is None:
            pid = perm.get("parent_instance_id")
        if pid == host_id or (perm.get("instance_id") in reverse and pid in (None, host_id)):
            attached.append(perm)
    return attached


def _parse_source_debuff_reach(source: dict, *, attached: bool) -> list[CombatDamageDebuffReach]:
    text = _clean_text(source.get("oracle_text") or "")
    if "combat damage" not in text:
        return []
    name = str(source.get("name") or "combat-damage source")
    sid = source.get("instance_id")
    blocks = _ability_blocks(text)
    found: list[CombatDamageDebuffReach] = []

    # 1. Counter-loading combat damage trigger paired with counter-removal debuff/damage ability
    # (e.g. Umezawa's Jitte: put two charge counters; remove a charge counter: target creature gets -1/-1).
    for match in _COUNTER_TRIGGER_RE.finditer(text):
        if not _subject_matches(match.group("who"), source, attached=attached):
            continue
        gained = _parse_count(match.group("n"))
        kind = match.group("kind").strip().lower()
        any_dmg = _triggers_on_any(match.group("to"))
        existing = _existing_counter_count(source, kind)
        # Equipment remains on the battlefield after the equipped creature dies; an Aura or the creature itself does not.
        needs_survival = not (attached and _is_equipment(source))
        for block in blocks:
            header = block.splitlines()[0]
            if ":" not in header or re.match(r"(?:when|whenever|at the beginning)\b", header):
                continue
            cost_part, effect_part = block.split(":", 1)
            rem = _REMOVE_COUNTER_RE.search(cost_part)
            if not rem:
                continue
            rem_kind = rem.group("kind").strip().lower()
            if rem_kind != kind and kind not in rem_kind and rem_kind not in kind:
                continue
            shrink_vals = [int(m.group(2)) for m in _SHRINK_EFFECT_RE.finditer(effect_part)]
            dmg_vals = [int(m.group(1)) for m in _DAMAGE_EFFECT_RE.finditer(effect_part)]
            best_shrink = max(shrink_vals, default=0)
            best_dmg = max(dmg_vals, default=0)
            if best_shrink <= 0 and best_dmg <= 0:
                continue
            found.append(
                CombatDamageDebuffReach(
                    source_name=name,
                    source_id=sid,
                    counters_gained=gained,
                    existing_counters=existing,
                    counters_per_activation=max(1, _parse_count(rem.group("n"))),
                    toughness_reduction_per_activation=best_shrink,
                    damage_per_activation=best_dmg,
                    mana_cost_per_activation=_mana_cost_value(cost_part),
                    triggers_on_any_combat_damage=any_dmg,
                    counter_kind=kind,
                    requires_source_survival=needs_survival,
                )
            )

    # 2. Direct combat-damage debuff or damage trigger without intermediate counters.
    for match in _DIRECT_SHRINK_TRIGGER_RE.finditer(text):
        if not _subject_matches(match.group("who"), source, attached=attached):
            continue
        found.append(
            CombatDamageDebuffReach(
                source_name=name,
                source_id=sid,
                flat_toughness_reduction=int(match.group("shrink_t")),
                triggers_on_any_combat_damage=_triggers_on_any(match.group("to")),
                requires_source_survival=False,
            )
        )
    for match in _DIRECT_DAMAGE_TRIGGER_RE.finditer(text):
        if not _subject_matches(match.group("who"), source, attached=attached):
            continue
        found.append(
            CombatDamageDebuffReach(
                source_name=name,
                source_id=sid,
                flat_damage=int(match.group("dmg")),
                triggers_on_any_combat_damage=_triggers_on_any(match.group("to")),
                requires_source_survival=False,
            )
        )
    return found


_ATTACH_PROTECT_KW_RE = re.compile(
    r"(?:enchanted|equipped)\s+creature\b[^.:\n]*?\b(?:has|gains)\b[^.\n]*?\b(?P<kw>shroud|hexproof)\b",
    re.IGNORECASE,
)


def _live_stat(card: dict, mod_key: str, base_key: str) -> int | None:
    """Read live modified stat first, falling back to base printed/current stat."""
    for key in (mod_key, base_key):
        val = card.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
    return None


def _removed_all_abilities(card: dict) -> bool:
    if card.get("lost_all_abilities") or card.get("abilities_removed"):
        return True
    removed = card.get("removed_abilities")
    if removed:
        tokens = {str(item).strip().lower() for item in removed}
        if tokens & {"all", "all abilities", "*"}:
            return True
    return False


def _controller(card: dict) -> int | None:
    for key in ("controller_seat_id", "owner_seat_id"):
        val = card.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
    return None


def _blocker_untargetable_by(
    blocker: dict,
    trigger_source: dict,
    battlefield: list[dict] | None,
) -> bool:
    """True when ``trigger_source`` cannot legally target ``blocker``."""
    if protected_from_source(blocker, trigger_source):
        return True

    blk_ctrl = _controller(blocker)
    src_ctrl = _controller(trigger_source)
    opposing_source = src_ctrl is None or blk_ctrl is None or src_ctrl != blk_ctrl

    removed = {str(item).strip().lower() for item in (blocker.get("removed_abilities") or ())}
    attached = _attached_permanents(blocker, battlefield)
    suppressed_by_attach = any(
        not _removed_all_abilities(att) and "loses all abilities" in _clean_text(att.get("oracle_text") or "")
        for att in attached
    )
    own_lost = _removed_all_abilities(blocker) or suppressed_by_attach

    if not own_lost:
        if "shroud" not in removed and has_combat_keyword(blocker, "shroud"):
            return True
        if opposing_source and "hexproof" not in removed:
            if has_combat_keyword(blocker, "hexproof") or 10 in (blocker.get("ability_grp_ids") or ()):
                return True

    # Attachments (e.g. Lightning Greaves / Swiftfoot Boots) can grant shroud/hexproof even when
    # the host's keywords list has not been enriched yet.
    for att in attached:
        if _removed_all_abilities(att):
            continue
        text = _clean_text(att.get("oracle_text") or "")
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or ":" in stripped or "until end of turn" in stripped or "loses " in stripped:
                continue
            for match in _ATTACH_PROTECT_KW_RE.finditer(stripped):
                kw = match.group("kw").lower()
                if kw == "shroud":
                    return True
                if kw == "hexproof" and opposing_source:
                    return True
    return False


def _combat_damage_debuff_sources_with_cards(
    attacker: dict,
    battlefield: list[dict] | None = None,
    *,
    attacker_dies: bool = True,
) -> list[tuple[CombatDamageDebuffReach, dict]]:
    """Return ``(reach, source_card)`` pairs attached to or printed on ``attacker``."""
    sources: list[tuple[CombatDamageDebuffReach, dict]] = []
    # Check if the attacker itself lost its abilities (attachments like Equipment keep theirs).
    if not _removed_all_abilities(attacker):
        for reach in _parse_source_debuff_reach(attacker, attached=False):
            sources.append((reach, attacker))
    for perm in _attached_permanents(attacker, battlefield):
        if _removed_all_abilities(perm):
            continue
        for reach in _parse_source_debuff_reach(perm, attached=True):
            sources.append((reach, perm))
    if attacker_dies:
        sources = [(s, card) for s, card in sources if not s.requires_source_survival]
    return sources


def combat_damage_debuff_sources(
    attacker: dict,
    battlefield: list[dict] | None = None,
    *,
    attacker_dies: bool = True,
) -> list[CombatDamageDebuffReach]:
    """Return combat-damage debuff/ping reach attached to or printed on ``attacker``."""
    return [
        src
        for src, _card in _combat_damage_debuff_sources_with_cards(
            attacker, battlefield, attacker_dies=attacker_dies
        )
    ]


def combat_damage_trigger_kill(
    attacker: dict,
    blocker: dict,
    battlefield: list[dict] | None = None,
    *,
    available_mana: int = 0,
) -> TriggerKillLine | None:
    """Detect when an attacker trades into a larger blocker and finishes it via a combat-damage trigger.

    For example, a 2/2 equipped with Umezawa's Jitte attacking into a 3/4 blocker deals 2 combat
    damage, loads 2 charge counters, and removes both post-combat for -2/-2 (3/4 -> 1/2 with 2
    damage marked -> dead), turning an apparent chump attack into a favorable trade.
    """
    atk_p = _live_stat(attacker, "modified_power", "power")
    atk_t = _live_stat(attacker, "modified_toughness", "toughness")
    blk_p = _live_stat(blocker, "modified_power", "power")
    blk_t = _live_stat(blocker, "modified_toughness", "toughness")
    if atk_p is None or atk_t is None or blk_p is None or blk_t is None:
        return None
    if atk_p <= 0 or blk_t <= 0:
        return None

    # Protection from the attacker prevents all combat damage -> 0 damage dealt, 0 combat-damage triggers.
    if prevents_damage(blocker, attacker) and not board_prevents_damage_prevention(
        {"battlefield": battlefield or []}, attacker
    ):
        return None

    atk_first = has_combat_keyword(attacker, "first strike") or has_combat_keyword(attacker, "double strike")
    blk_first = has_combat_keyword(blocker, "first strike") or has_combat_keyword(blocker, "double strike")
    atk_indestructible = has_combat_keyword(attacker, "indestructible")
    blk_indestructible = has_combat_keyword(blocker, "indestructible")
    atk_deathtouch = has_combat_keyword(attacker, "deathtouch")
    blk_deathtouch = has_combat_keyword(blocker, "deathtouch")

    # If blocker kills attacker in first-strike damage before attacker can strike, 0 combat damage is dealt.
    blocker_kills_attacker = not atk_indestructible and (blk_p >= atk_t or (blk_deathtouch and blk_p > 0))
    if blk_first and not atk_first and blocker_kills_attacker:
        return None

    prior_damage = 0
    raw_dmg = blocker.get("damage")
    if isinstance(raw_dmg, int) and not isinstance(raw_dmg, bool) and raw_dmg > 0:
        prior_damage = raw_dmg
    combat_dmg = atk_p * (
        2 if has_combat_keyword(attacker, "double strike") and not blocker_kills_attacker else 1
    )

    # Already a normal combat kill without needing any post-combat trigger.
    already_kills = not blk_indestructible and (
        prior_damage + combat_dmg >= blk_t or (atk_deathtouch and combat_dmg > 0)
    )
    if already_kills:
        return None

    sources = [
        src
        for src, src_card in _combat_damage_debuff_sources_with_cards(
            attacker, battlefield, attacker_dies=blocker_kills_attacker
        )
        if src.triggers_on_any_combat_damage
        and not (src.targets_creature and _blocker_untargetable_by(blocker, src_card, battlefield))
    ]
    if not sources:
        return None

    initial_mana = max(0, int(available_mana))
    mana_left = initial_mana
    total_shrink = 0
    total_post_damage = 0
    total_counters_gained = 0
    used_names: list[str] = []
    marked = prior_damage + combat_dmg

    def _is_lethal() -> bool:
        eff_t = blk_t - total_shrink
        return eff_t <= 0 or (not blk_indestructible and marked + total_post_damage >= eff_t)

    # First apply all 0-mana triggers and 0-mana counter activations.
    paid_sources: list[CombatDamageDebuffReach] = []
    for src in sources:
        used = False
        if src.flat_toughness_reduction > 0:
            total_shrink += src.flat_toughness_reduction
            used = True
        if src.flat_damage > 0:
            total_post_damage += src.flat_damage
            used = True
        if src.counters_gained > 0 and (
            src.toughness_reduction_per_activation > 0 or src.damage_per_activation > 0
        ):
            if src.mana_cost_per_activation > 0:
                paid_sources.append(src)
            else:
                total_counters = src.existing_counters + src.counters_gained
                activations = total_counters // max(1, src.counters_per_activation)
                if activations > 0:
                    if src.toughness_reduction_per_activation >= src.damage_per_activation:
                        total_shrink += activations * src.toughness_reduction_per_activation
                    else:
                        total_post_damage += activations * src.damage_per_activation
                    total_counters_gained += src.counters_gained
                    used = True
        if used and src.source_name not in used_names:
            used_names.append(src.source_name)

    # Only spend mana if free sources did not already finish the blocker; spend minimum mana needed.
    if not _is_lethal() and paid_sources and mana_left > 0:
        paid_sources.sort(
            key=lambda s: (
                s.mana_cost_per_activation
                / max(1, max(s.toughness_reduction_per_activation, s.damage_per_activation))
            )
        )
        for src in paid_sources:
            if _is_lethal() or mana_left < src.mana_cost_per_activation:
                break
            total_counters = src.existing_counters + src.counters_gained
            max_acts = min(
                total_counters // max(1, src.counters_per_activation),
                mana_left // src.mana_cost_per_activation,
            )
            if max_acts <= 0:
                continue
            acts_used = 0
            for _ in range(max_acts):
                if src.toughness_reduction_per_activation >= src.damage_per_activation:
                    total_shrink += src.toughness_reduction_per_activation
                else:
                    total_post_damage += src.damage_per_activation
                mana_left -= src.mana_cost_per_activation
                acts_used += 1
                if _is_lethal():
                    break
            if acts_used > 0:
                total_counters_gained += src.counters_gained
                if src.source_name not in used_names:
                    used_names.append(src.source_name)

    if total_shrink <= 0 and total_post_damage <= 0:
        return None

    if not _is_lethal():
        return None

    mana_spent = initial_mana - mana_left
    atk_name = str(attacker.get("name") or f"creature [{attacker.get('instance_id')}]")
    blk_name = str(blocker.get("name") or f"blocker [{blocker.get('instance_id')}]")
    src_label = ", ".join(used_names) or "combat-damage trigger"
    parts: list[str] = [f"{combat_dmg} combat damage"]
    if total_shrink > 0:
        parts.append(f"-{total_shrink}/-{total_shrink} post-combat")
    if total_post_damage > 0:
        parts.append(f"{total_post_damage} post-combat trigger damage")
    advisory = (
        f"{atk_name} ({atk_p}/{atk_t}) with {src_label} can attack into {blk_name} ({blk_p}/{blk_t}): "
        f"{' + '.join(parts)} finishes {blk_name} post-combat"
        + (" even if the attacker dies." if blocker_kills_attacker else ".")
    )
    return TriggerKillLine(
        attacker_id=attacker.get("instance_id"),
        attacker_name=atk_name,
        blocker_id=blocker.get("instance_id"),
        blocker_name=blk_name,
        source_name=src_label,
        combat_damage=combat_dmg,
        counters_gained=total_counters_gained,
        toughness_reduction=total_shrink,
        post_damage=total_post_damage,
        advisory=advisory,
        mana_spent=mana_spent,
    )


def loses_on_combat_hit(card: dict) -> bool:
    """Recognize unconditional player-loss hits and permanent Saga chapter grants.

    Do not treat printed future chapters or conditional abilities (Vraska's
    finisher, for example) as ordinary damage. A Saga's lore must have reached
    the grant; temporary/activated grants require live ability evidence.
    """
    # Arena's live granted ability for Zantetsuken (ledger #247).
    abilities = [*(card.get("ability_grp_ids") or []), *(card.get("granted_abilities") or [])]
    if any(str(a) == "19443" for a in abilities):
        return True
    text = str(card.get("oracle_text") or "").lower()
    if "loses the game" not in text:
        return False
    text = re.sub(r"<[^>]*>", "", text)
    trigger = (
        r"whenever (?:this creature|"
        + re.escape(str(card.get("name") or "").lower())
        + r") deals combat damage to a player, that player loses the game\."
    )
    for line in text.splitlines():
        if not re.search(trigger, line):
            continue
        chapter = re.match(r"\s*(i{1,3}|iv|v)\s*[—-]", line)
        if chapter:
            if 'this creature gains "whenever' not in line or "until" in line:
                continue
            lore = next(
                (v for k, v in (card.get("counters") or {}).items() if str(k).lower().endswith("lore")), 0
            )
            try:
                if int(lore) >= {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5}[chapter[1]]:
                    return True
            except (TypeError, ValueError):
                pass
        elif re.match(trigger, line.strip()):
            return True
    return False
