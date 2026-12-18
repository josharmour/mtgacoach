"""Conservative recognition of a creature's printed combat keywords."""

import re
from functools import lru_cache

_KEYWORDS = frozenset(
    {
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
    }
)


@lru_cache(maxsize=2048)
def printed_combat_keywords(oracle: str) -> frozenset[str]:
    """Read keyword lines, excluding grants, conditions, tokens, and reminder text.

    Text such as "another creature gains indestructible" does not make the
    source indestructible. Unmodeled continuous effects must not be invented
    from a keyword appearing somewhere in the source's rules text.
    """
    text = re.sub(r"<[^>]*>", "", oracle).lower()
    while re.search(r"\([^()]*\)", text):
        text = re.sub(r"\([^()]*\)", "", text)
    found = set()
    for line in re.split(r"[\n.;]", text):
        for phrase in re.split(r",|\band\b", line):
            keyword = phrase.strip()
            if keyword not in _KEYWORDS:
                break
            found.add(keyword)
    return frozenset(found)


# Arena's keyword ability grpIds, as GRE game objects list them in
# uniqueAbilities (printed and granted alike).
ABILITY_KEYWORDS = {
    1: "deathtouch",
    2: "defender",
    3: "double strike",
    6: "first strike",
    8: "flying",
    9: "haste",
    10: "hexproof",
    12: "lifelink",
    13: "reach",
    14: "trample",
    15: "vigilance",
    104: "indestructible",
    142: "menace",
}


def ability_keywords(ability_ids) -> list[str]:
    """The combat keywords among a game object's ability grpIds."""
    found = []
    for ability_id in ability_ids or []:
        keyword = ABILITY_KEYWORDS.get(ability_id)
        if keyword and keyword not in found:
            found.append(keyword)
    return found


_MODIFIED_KW_RE = re.compile(
    r"(?:^(?:this creature|~|cardname) (?:gets [+-]\d+/[+-]\d+ and )?has (?P<kws>[a-z, ]+) "
    r"(?:as long as|while) (?:it's|it is|this creature is) modified\.?$|"
    r"^(?:as long as|while) (?:this creature|~|cardname|it) is modified,\s*"
    r"(?:it|this creature|~|cardname) (?:gets [+-]\d+/[+-]\d+ and )?has (?P<kws2>[a-z, ]+)\.?$)"
)
_MODIFIED_COND_RE = re.compile(
    r"\b(?:as long as|while) (?:it's|it is|this creature is|~ is|cardname is) modified\b"
)
_MULTI_BLOCK = re.compile(
    r"can block any number of creatures|can block an additional|can block (?:two|three|four|\d+) "
    r"(?:additional )?creatures"
)


@lru_cache(maxsize=2048)
def modified_conditional_keywords(oracle: str) -> frozenset[str]:
    """Combat keywords this creature has only while it is modified."""
    found: set[str] = set()
    for line in _text_lines(oracle):
        match = _MODIFIED_KW_RE.match(line)
        if not match:
            continue
        raw_kws = match.group("kws") or match.group("kws2") or ""
        for phrase in re.split(r",|\band\b", raw_kws):
            kw = phrase.strip()
            if kw in _KEYWORDS:
                found.add(kw)
    return frozenset(found)


@lru_cache(maxsize=2048)
def has_modified_condition(oracle: str) -> bool:
    """Whether this creature's rules text has a 'while/as long as it's modified' condition."""
    return any(_MODIFIED_COND_RE.search(line) for line in _text_lines(oracle))


def is_creature_modified(
    card: dict,
    attached: list[dict] | tuple[dict, ...] | None = None,
    battlefield: list[dict] | None = None,
    controller_seat: int | None = None,
) -> bool:
    """MTG CR 700.9: A creature is modified if it has counters, is equipped,
    or is enchanted by an Aura its controller also controls.
    """
    counters = card.get("counters") or {}
    if isinstance(counters, dict):
        for count in counters.values():
            if not isinstance(count, bool) and isinstance(count, (int, float)) and count > 0:
                return True
    elif isinstance(counters, (list, tuple)) and len(counters) > 0:
        return True

    seat = controller_seat if controller_seat is not None else _controller(card)
    inst_id = _int_stat(card, "instance_id")
    attachments = list(attached or ())
    if not attachments and battlefield and inst_id is not None:
        for perm in battlefield:
            if not isinstance(perm, dict) or perm is card or perm.get("is_phased_out"):
                continue
            att_id = _int_stat(perm, "attached_to_id")
            if att_id is None:
                att_id = _int_stat(perm, "parent_instance_id")
            if att_id == inst_id:
                attachments.append(perm)

    for att in attachments:
        if not isinstance(att, dict) or att.get("is_phased_out"):
            continue
        types = (
            f"{att.get('type_line') or ''} {att.get('card_types') or ''} {att.get('subtypes') or ''}".lower()
        )
        if "equipment" in types:
            return True
        if "aura" in types:
            att_ctrl = _controller(att)
            if seat is None or att_ctrl is None or att_ctrl == seat:
                return True
    return False


def unmet_modified_flag(
    card: dict,
    attached: list[dict] | tuple[dict, ...] | None = None,
    battlefield: list[dict] | None = None,
    controller_seat: int | None = None,
) -> str:
    """Explicit prompt flag when a creature's 'modified' condition is NOT met.

    Returns e.g. 'NOT MODIFIED — NO FLYING' for an unmodified Skyward Spider
    ('This creature has flying as long as it\\'s modified.'), or '' when the
    creature has no modified condition or is currently modified.
    """
    oracle = str(card.get("oracle_text") or "")
    if not oracle:
        return ""
    cond_kws = modified_conditional_keywords(oracle)
    if not cond_kws and not has_modified_condition(oracle):
        return ""
    if is_creature_modified(
        card, attached=attached, battlefield=battlefield, controller_seat=controller_seat
    ):
        return ""
    active_kws = {str(k).lower() for k in (card.get("keywords") or ())} | set(printed_combat_keywords(oracle))
    missing = sorted(k.upper() for k in (cond_kws - active_kws))
    if missing:
        return f"NOT MODIFIED — NO {'/'.join(missing)}"
    if not cond_kws:
        return "NOT MODIFIED"
    return ""


def attachment_combat_limits(attachments) -> tuple[bool, bool]:
    """Unconditional attack/block bans imposed by the attachments on one host."""
    attack = block = False
    for attachment in attachments:
        if attachment.get("is_phased_out"):
            continue
        text = re.sub(r"<[^>]+>", "", str(attachment.get("oracle_text") or "")).lower().replace("’", "'")
        for match in re.finditer(
            r"(?:^|(?<=[.\n]))\s*(?:enchanted|equipped) (?:creature|permanent) (?:can't|cannot) "
            r"(attack or block|block or attack|attack|block)(?=[.]|, and |$)",
            text,
            re.MULTILINE,
        ):
            attack |= "attack" in match[1]
            block |= "block" in match[1]
    return attack, block


def attachments_by_host(battlefield: list[dict]) -> dict[int, list[dict]]:
    """Resolve the attachment's host ID, or the host's reverse link if the source omitted it."""
    reverse = {}
    for host in battlefield:
        for iid in host.get("attached_with_ids") or ():
            # Conflicting reverse links can't identify the current wearer.
            host_id = host.get("instance_id")
            reverse[iid] = host_id if reverse.get(iid, host_id) == host_id else None
    by_host = {}
    for attachment in battlefield:
        host_id = attachment.get("attached_to_id", reverse.get(attachment.get("instance_id")))
        if host_id and not attachment.get("is_phased_out"):
            by_host.setdefault(host_id, []).append(attachment)
    return by_host


def attached_combat_limits(battlefield: list[dict]) -> dict[int, tuple[bool, bool]]:
    return {host: attachment_combat_limits(cards) for host, cards in attachments_by_host(battlefield).items()}


def is_creature_now(card: dict) -> bool:
    """A creature on the battlefield now: the GRE object's card types decide when it has them,
    the printed type line only without them.

    Heliod, Sun-Crowned below devotion five is "Legendary Enchantment Creature
    — God" in print but ``["CardType_Enchantment"]`` in the game. 2026-10-19
    14:22 and 14:25 (match 2bb162d7 T9/T11) the losing-attack guard held back a
    27/3 Leonardo because "Heliod 5/5 can block" it, with no creature of theirs
    untapped; the attack would have taken them from 30 to 3.
    """
    types = card.get("card_types")
    if isinstance(types, list) and types:
        return any(str(t).removeprefix("CardType_") == "Creature" for t in types)
    return "creature" in str(card.get("type_line") or "").lower()


def printed_abilities_suppressed(card: dict) -> bool:
    """Only an explicit all-abilities loss suppresses the entire printed text."""
    if card.get("lost_all_abilities") or card.get("abilities_removed"):
        return True
    return any(
        str(value).strip().lower() in {"all", "all abilities", "*"}
        for value in (card.get("removed_abilities") or ())
    )


def ability_removed(card: dict, keyword: str) -> bool:
    """True when ``card`` lost all abilities or explicitly lost ``keyword``."""
    if printed_abilities_suppressed(card):
        return True
    target = str(keyword or "").strip().lower()
    if not target:
        return False
    for value in card.get("removed_abilities") or ():
        if isinstance(value, int) and not isinstance(value, bool):
            if ABILITY_KEYWORDS.get(value) == target:
                return True
            continue
        text = str(value).strip().lower()
        if text == target:
            return True
        if text.isdigit() and ABILITY_KEYWORDS.get(int(text)) == target:
            return True
    return False


def has_combat_keyword(card: dict, keyword: str) -> bool:
    """Printed keywords, plus keywords the game object currently has.

    2026-10-05: Titanbones wore an opponent's Medic's Kitesail. Its rules
    text says only reach, so the solver let 2/2s "chump" a 13-power flyer
    and sent both of our flyers into a lethal crackback.
    """
    keyword = keyword.lower()
    if any(str(kw).lower() == keyword for kw in (card.get("keywords") or ())):
        return True
    if ability_removed(card, keyword):
        return False
    oracle = card.get("oracle_text") or ""
    if keyword in printed_combat_keywords(oracle):
        return True
    if keyword in modified_conditional_keywords(oracle) and is_creature_modified(card):
        return True
    return False


_ATTACH_GRANT_KWS = (
    "trample",
    "flying",
    "first strike",
    "double strike",
    "lifelink",
    "deathtouch",
    "vigilance",
    "reach",
    "menace",
    "haste",
    "indestructible",
    "defender",
)
_ATTACH_GRANT_KW_PATTERNS = tuple((kw, re.compile(rf"\b{re.escape(kw)}\b")) for kw in _ATTACH_GRANT_KWS)
_ATTACH_GRANT_RE = re.compile(
    r"(?:^|(?<=[.\n]))\s*(?:enchanted|equipped)\s+creature\b[^.:\n]*?\bhas\s+([^.\n]+)",
    re.IGNORECASE,
)
_ATTACH_TAG_RE = re.compile(r"<[^>]*>")
_ATTACH_REMINDER_RE = re.compile(r"\([^()]*\)")
_ATTACH_LOSES_ALL_RE = re.compile(r"\bloses all abilities\b", re.IGNORECASE)


def _strip_attach_text(oracle: str) -> str:
    cleaned = _ATTACH_TAG_RE.sub("", oracle)
    return _ATTACH_REMINDER_RE.sub("", cleaned)


def attached_granted_keywords(attachments: list[dict] | tuple[dict, ...] | None) -> list[str]:
    """Return static combat keywords granted by non-phased *attachments* on one host."""
    if not attachments:
        return []
    live_atts = [att for att in attachments if isinstance(att, dict) and not att.get("is_phased_out")]
    if not live_atts:
        return []
    if any(
        _ATTACH_LOSES_ALL_RE.search(_strip_attach_text(str(att.get("oracle_text") or "")))
        for att in live_atts
    ):
        return []
    granted: list[str] = []
    for att in live_atts:
        oracle = _strip_attach_text(str(att.get("oracle_text") or ""))
        for match in _ATTACH_GRANT_RE.finditer(oracle):
            clause = match.group(1).lower()
            if '"' in clause or "until end of turn" in clause or "as long as" in clause or "loses " in clause:
                continue
            for kw, pat in _ATTACH_GRANT_KW_PATTERNS:
                if pat.search(clause) and kw not in granted:
                    granted.append(kw)
    return granted


def with_attached_keywords(cards: list[dict], battlefield: list[dict] | None) -> list[dict]:
    """Return shallow copies of *cards* with static keywords granted by attached Auras/Equipment merged in.

    Fixes crackback/combat evaluation when Arena GRE omits Aura-granted keywords
    (e.g. trample/flying/first strike on an enchanted Optimistic Scavenger) from
    the host's ``keywords`` array. Ignores activated/temporary ``gains`` clauses,
    reminder text, and hosts suppressed by a ``loses all abilities`` attachment.
    """
    if not cards or not battlefield:
        return list(cards)
    by_host = attachments_by_host(battlefield)
    if not by_host:
        return list(cards)
    out: list[dict] = []
    for card in cards:
        iid = _int_stat(card, "instance_id")
        atts = by_host.get(iid) if iid is not None else None
        if not atts:
            out.append(card)
            continue
        existing = {str(k).lower() for k in (card.get("keywords") or ())}
        extra = [kw for kw in attached_granted_keywords(atts) if kw not in existing]
        if not extra:
            out.append(card)
        else:
            merged = dict(card)
            merged["keywords"] = [*list(card.get("keywords") or ()), *extra]
            out.append(merged)
    return out


# --- "Can't be blocked" -------------------------------------------------------
#
# recorded game: Tetsuko Umezawa, Fugitive ("Creatures you control with
# power or toughness 1 or less can't be blocked.") made Rank Rat, Yuriko,
# Theoretical Necromancer (4/1) and Tetsuko herself unblockable, yet the combat
# solver, the prompt's "If X blocks Y" lines and the losing-attack guard all
# treated them as blockable: T24 the guard held Yuriko back because "Cadet 2/2
# can block" it, and the T20 prompt computed "attack with nobody".
#
# Arena records the result as a Qualification annotation (QualificationType 32,
# CantBeBlocked) that the log parser does not keep yet, so this reads the grant
# from the visible board: rules text plus current power/toughness. Only
# unconditional text, or a condition the board can check, counts. "As long
# as ..." conditions, "this turn" effects and "except by two or more
# creatures" stay as rules text for the model to read.

_UNBLOCKABLE_TAIL = r"(?: gets [+-]\d+/[+-]\d+ and| has [a-z, ]+ and| can't block and)? can't be blocked\.?"
_GRANT = re.compile(
    r"^(?P<other>other )?creatures you control"
    r"(?: with (?P<stat>power or toughness|power|toughness) (?P<n>\d+) or (?P<dir>less|greater))?"
    r" can't be blocked\.?$"
)
_ATTACHED_GRANT = re.compile(r"^(?:enchanted|equipped) creature" + _UNBLOCKABLE_TAIL + "$")
_COLORS = ("white", "blue", "black", "red", "green")


@lru_cache(maxsize=2048)
def _text_lines(oracle: str) -> tuple[str, ...]:
    text = re.sub(r"<[^>]*>", "", oracle).lower().replace("’", "'")
    while re.search(r"\([^()]*\)", text):
        text = re.sub(r"\([^()]*\)", "", text)
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def _rules_lines(card: dict) -> tuple[str, ...]:
    """Lower-case rules-text lines without markup or reminder text."""
    return _text_lines(str(card.get("oracle_text") or ""))


@lru_cache(maxsize=2048)
def _own_evasion(name: str, oracle: str) -> tuple[bool, tuple[tuple[bool, str], ...]]:
    """(unconditionally unblockable, ((is "except by", blocker descriptor), ...)) from own text."""
    names = {"this creature", "~", "cardname"}
    if name:
        names.update({name, name.split(",")[0].strip()})
    subject = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True) if n)
    unblockable = re.compile(rf"^(?:{subject}){_UNBLOCKABLE_TAIL}$")
    restriction = re.compile(rf"^(?:{subject}) can't be blocked (except )?by (.+?)\.?$")
    whole, partial = False, []
    for line in _text_lines(oracle):
        if unblockable.match(line):
            whole = True
            continue
        match = restriction.match(line)
        if match and not re.search(r"\bthis turn\b|\bas long as\b|\bif\b|\bmore\b", match.group(2)):
            partial.append((bool(match.group(1)), match.group(2)))
    return whole, tuple(partial)


def _evasion(card: dict) -> tuple[bool, tuple[tuple[bool, str], ...]]:
    name = str(card.get("modified_name") or card.get("name") or "").lower().strip()
    return _own_evasion(name, str(card.get("oracle_text") or ""))


def _int_stat(card: dict, key: str) -> int | None:
    value = card.get(key)
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_creature(card: dict) -> bool:
    kinds = " ".join(str(kind) for kind in card.get("card_types") or [])
    return "creature" in f"{kinds} {card.get('type_line') or ''}".lower()


def _controller(card: dict):
    return card.get("controller_seat_id") or card.get("owner_seat_id")


def own_text_unblockable(card: dict) -> bool:
    """The creature's own rules text says, unconditionally, that it can't be blocked."""
    return _evasion(card)[0]


def _granted_by(source: dict, creature: dict) -> bool:
    """`source`'s static ability makes `creature` (same controller) unblockable now."""
    for line in _rules_lines(source):
        match = _GRANT.match(line)
        if not match:
            continue
        if match.group("other") and source is creature:
            continue
        if not match.group("stat"):
            return True
        limit = int(match.group("n"))
        stats = [_int_stat(creature, key) for key in ("power", "toughness")]
        wanted = {"power": stats[:1], "toughness": stats[1:], "power or toughness": stats}[
            match.group("stat")
        ]
        if any(value is None for value in wanted):
            continue  # unknown stat: the condition can't be checked
        if any(value <= limit if match.group("dir") == "less" else value >= limit for value in wanted):
            return True
    return False


def grants_minimum_blocker_power(source: dict) -> bool:
    """Whether this active creature has the printed team-wide power restriction."""
    text = source.get("oracle_text") or ""
    if "power less than" not in text.lower():
        return False
    if source.get("is_phased_out") or source.get("face_down") or source.get("removed_abilities"):
        return False
    if not is_creature_now(source):
        return False
    names = ("this creature", str(source.get("name") or "").lower().strip())
    return any(
        line == f"creatures with power less than {name}'s power can't block creatures you control."
        for line in _rules_lines(source)
        for name in names
        if name
    )


def projected_blocker_power(attackers: list[dict], side: list[dict]) -> list[dict]:
    """Apply surviving sources on this side using their power at block declaration.

    A held or tapped source still applies. An attacking source may have been
    pumped since the roster was built. Keep sibling simulations independent.
    """
    powers = {b["instance_id"]: b["power"] for b in side if b.get("_grants_blocker_power")}
    powers.update({b["instance_id"]: b["power"] for b in attackers if b.get("_grants_blocker_power")})
    minimum = max(powers.values(), default=None)
    return [
        b if b.get("minimum_blocker_power") == minimum else dict(b, minimum_blocker_power=minimum)
        for b in attackers
    ]


def annotate_cant_be_blocked(battlefield: list | None) -> dict[int, str]:
    """Mark creatures that can't be blocked right now; return {instance_id: why}.

    Sets ``card["cant_be_blocked"]`` to the source's name (or "its own rules
    text") and removes a stale mark, so it is safe to call again on the same
    board. Covers the creature's own unconditional text, "creatures you control
    [with power/toughness N or less] can't be blocked" from any permanent its
    controller controls (the creature itself included), and an attached Aura or
    Equipment that says "enchanted/equipped creature ... can't be blocked".
    """
    cards = [card for card in battlefield or [] if isinstance(card, dict)]
    # A team-wide restriction depends on the granting permanent's current power.
    # Store a minimum on each attacker, separate from unconditional evasion.
    minimum_by_controller: dict[int, int] = {}
    for source in cards:
        controller = _controller(source)
        if controller is None or not grants_minimum_blocker_power(source):
            continue
        power = _int_stat(source, "power")
        if power is not None:
            minimum_by_controller[controller] = max(power, minimum_by_controller.get(controller, power))

    found: dict[int, str] = {}
    for creature in cards:
        minimum = minimum_by_controller.get(_controller(creature))
        if minimum is not None and is_creature_now(creature) and not creature.get("is_phased_out"):
            creature["minimum_blocker_power"] = minimum
        else:
            creature.pop("minimum_blocker_power", None)
        if not _is_creature(creature):
            continue
        identity = _int_stat(creature, "instance_id")
        why = "its own rules text" if own_text_unblockable(creature) else ""
        for source in cards:
            if why:
                break
            if source.get("is_phased_out"):
                continue
            if _controller(source) == _controller(creature) and _granted_by(source, creature):
                why = str(source.get("name") or "a permanent you control")
                continue
            attached_to = _int_stat(source, "attached_to_id")
            types = f"{source.get('type_line') or ''} {source.get('card_types') or ''}".lower()
            if attached_to is None and re.search(r"\b(?:aura|equipment)\b", types):
                attached_to = _int_stat(source, "parent_instance_id")
            if (
                identity is not None
                and attached_to == identity
                and any(_ATTACHED_GRANT.match(line) for line in _rules_lines(source))
            ):
                why = str(source.get("name") or "an attached permanent")
        if why:
            creature["cant_be_blocked"] = why
            if identity is not None:
                found[identity] = why
        else:
            creature.pop("cant_be_blocked", None)
    return found


def _blocker_matches(descriptor: str, blocker: dict) -> bool | None:
    """Whether a blocker fits "creatures with flying", "Walls", ...; None when unreadable."""
    source = blocker.get("_card") if isinstance(blocker.get("_card"), dict) else blocker
    match = re.fullmatch(r"creatures with power (\d+) or (less|greater)", descriptor)
    if match:
        power = _int_stat(blocker, "power")
        if power is None:
            return None
        limit = int(match.group(1))
        return power <= limit if match.group(2) == "less" else power >= limit
    match = re.fullmatch(r"creatures with ([a-z ]+)", descriptor)
    if match and match.group(1) in _KEYWORDS:
        return has_combat_keyword(blocker, match.group(1))
    match = re.fullmatch(rf"({'|'.join(_COLORS)}) creatures", descriptor)
    if match:
        colors = source.get("modified_colors") or source.get("colors")
        if not colors:
            return None
        return any(match.group(1) in str(color).lower() for color in colors)
    if descriptor == "artifact creatures":
        return "artifact" in f"{source.get('type_line') or ''} {source.get('card_types') or ''}".lower()
    if descriptor == "creature tokens":
        kind = f"{source.get('object_kind') or ''} {source.get('type_line') or ''}".lower()
        return "token" in kind or bool(blocker.get("is_token"))
    words = [word.strip() for word in re.split(r",? or |, ", descriptor) if word.strip()]
    if words and all(re.fullmatch(r"[a-z]+s", word) for word in words):
        subtypes = {str(kind).lower().removeprefix("subtype_") for kind in source.get("subtypes") or []}
        if not subtypes and source.get("type_line"):
            subtypes = set(str(source["type_line"]).lower().partition("—")[2].split())
        return any(word in (sub + "s", sub + "es") for word in words for sub in subtypes)
    return None


def can_be_blocked_by(attacker: dict, blocker: dict) -> bool:
    """False when the attacker's evasion stops this blocker; True otherwise.

    Reads the ``cant_be_blocked`` mark (see ``annotate_cant_be_blocked``), the
    attacker's own unconditional "can't be blocked", and its own static
    per-blocker restrictions ("can't be blocked by creatures with power 2 or
    greater", "... except by Spirits"). A restriction that can't be checked
    against this blocker allows the block.
    """
    from arenamcp.combat_protection import protected_from_source

    if protected_from_source(attacker, blocker):
        return False
    if attacker.get("cant_be_blocked"):
        return False
    minimum = attacker.get("minimum_blocker_power")
    if attacker.get("_grants_blocker_power") and (own_power := _int_stat(attacker, "power")) is not None:
        minimum = own_power if minimum is None else max(minimum, own_power)
    if minimum is not None:
        power = _int_stat(blocker, "power")
        if power is not None and power < minimum:
            return False
    whole, restrictions = _evasion(attacker)
    if whole:
        return False
    for only_these, descriptor in restrictions:
        fits = _blocker_matches(descriptor, blocker)
        if fits is not None and fits != only_these:
            return False
    return True
