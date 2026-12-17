"""London-mulligan policy for live coaching prompts.

2026-10-06, FRA traditional draft, match 3da54de9: both games began on five
cards. The typed-decision LLM mulliganed two clear six-card keeps (three lands
with Unsummon and Tam's Resistance; three lands with Living Library and Sphinx
of False Conclusions) because its prompt had no mulligan policy, no mulligan
count or resulting hand size, and no per-card costs ("two redundant 4-drops"
were five-drops with Basic landcycling {2}).

Arena always shows seven cards. After N mulligans you keep 7-N and put N on
the bottom, so every mulligan costs a card and the bar for a keep drops:
seven cards must be functional, six need a reasonable land count and a play,
five are kept unless unplayable, and four are always kept.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, replace
from itertools import combinations
from typing import Any

from arenamcp import opening_fetches

COLORS = "WUBRG"
_COLOR_NAMES = {
    "white": "W",
    "blue": "U",
    "black": "B",
    "red": "R",
    "green": "G",
    "w": "W",
    "u": "U",
    "b": "B",
    "r": "R",
    "g": "G",
}
_BASIC_TYPES = {"plains": "W", "island": "U", "swamp": "B", "mountain": "R", "forest": "G"}
# The i-th kept land's worth when choosing which cards to bottom.
_LAND_VALUES = (3.0, 3.0, 2.0, 1.0, 0.3, 0.0, 0.0)
# Keeping 6, the third land outweighs any spell (at most 4.0: a cheap castable rare), as the
# bottom prompt says ("3 when keeping 6"). Ledger #101 (match 18b1601a, 2026-10-19): the
# suggestion bottomed the third Mountain of Slickshot x2, Burst, Iroh's Demonstration and
# three Mountains, and the 20-land deck sat on three lands T5-T9.
_SIX_CARD_LAND_VALUES = (3.0, 3.0, 4.5, 1.0, 0.3, 0.0, 0.0)

MULLIGAN_POLICY = (
    "MULLIGAN POLICY (London): Arena shows 7 cards; after N mulligans you keep 7-N and bottom N. "
    "Each mulligan costs a card, so compare this hand with a random hand ONE CARD SMALLER, "
    "and lower the bar as the hand shrinks. "
    "Keeping 7: demand a functional hand: 3-4 lands with spells your lands can cast early keep; "
    "2 lands keep on the draw only when they can develop (a mana maker, a land finder, or two cheap "
    "permanents); 5 lands with castable spells is usually a keep, "
    "especially on the draw; mulligan 0-1 or 6-7 lands. "
    "Keeping 6: keep any 2-4 lander with a play castable by turn 3. "
    "Keeping 5: keep unless unplayable (0 lands, all lands, or 1 land with no cheap plays). "
    "Never go to 4 except for 0-land or near-all-land hands. "
    "Read each card's real mana value below; landcycling cards are extra land drops once you have "
    "the mana (count them as about half a land). Auras and protective tricks need their targets; "
    "count them as development only when this hand can deploy a compatible creature early. "
    "Do not mulligan a functional hand for a better curve or for one awkward color."
)


@dataclass(frozen=True)
class HandCard:
    instance_id: int
    name: str
    is_land: bool
    produces: frozenset[str]
    mana_value: int
    # Each colored pip as the set of colors that can pay it.
    pips: tuple[frozenset[str], ...]
    landcycling: int | None
    instant_speed: bool
    type_line: str
    mana_cost: str
    rarity: str
    # What the spell does, for ties the land/curve score leaves (see _role_value).
    role: float = 0.0
    needs_carrier: bool = False
    makes_carrier: bool = False
    # Q1 2026-11-08/09 (matches b55e160b, a4ca1d46): grows this hand's mana —
    # taps for mana without eating another hand card, or puts a land onto the
    # battlefield. Reactive burn does not qualify.
    makes_mana_or_finds_land: bool = False
    fetch_targets: tuple[opening_fetches.FetchTarget, ...] | None = None
    fetch_life: int = 0
    entry_life: int | None = 0
    fetch_pool: tuple[opening_fetches.FetchTarget, ...] = ()
    alt_costs: tuple[tuple[int, tuple[frozenset[str], ...]], ...] = ()
    fetches_basic: bool = False
    one_drop_needs_carrier: bool = False
    # Non-creature, non-planeswalker removal permanent (e.g. Seam Rip / Portable Hole):
    # reactive ETB exile/destroy rather than proactive board development.
    is_reactive_permanent: bool = False
    etb_sac_requirement: str = ""
    # Pre-game opening-hand permanent (e.g. Leyline of Resonance): enters for {0} before Turn 1.
    starts_on_battlefield: bool = False
    # Mana produced per tap for lands / fast-mana sources (e.g. 2 for Ancient Tomb).
    mana_amount: int = 1
    produces_colorless: bool = False
    # Modal double-faced card whose back face is a playable land (e.g. Pinnacle Monk // Mystic Peak).
    is_mdfc_land: bool = False
    mdfc_land_name: str = ""
    # 0-mana artifact that taps for mana by imprinting a colored card from hand (e.g. Chrome Mox).
    imprint_fast_mana: bool = False
    card_colors: frozenset[str] = frozenset()
    # Ordinary cycling draws a card. It neither fetches a land nor casts the spell.
    cycling_cost: str = ""


# A spell that can kill or stop a creature: damage it can aim at one (or at
# each creature), destroy/exile, -N/-N, fight, or a counterspell.
_HITS_CREATURES = re.compile(
    r"\bdeals? (?:\d+|x|twice x) damage to (?:any target|each (?:other )?creature"
    r"|(?:up to \w+ )?(?:another |other )?target (?:[\w-]+ )*?(?:creature|planeswalker))"
    r"|\b(?:destroy|exile) (?:up to \w+ )?(?:another )?target (?:[\w-]+ )*?"
    r"(?:creature|permanent|planeswalker)\b"
    r"|\btarget creature[^.]*\bgets? [-−]\d+/[-−][1-9]"
    r"|\bfights?\b|\bcounter target\b"
)
# Burn that only reaches players ("deals 3 damage to each opponent").
_FACE_ONLY = re.compile(r"\bdeals? \d+ damage to (?:each opponent|target (?:player|opponent))\b")


def _role_value(text: str, type_line: str, instant_speed: bool) -> float:
    """Tie-break worth of a spell for bottoming: what it does, not what it costs.

    2026-10-19 09:30 (match 92c09c7a): keeping Shock or Boltwave both scored
    19.0, and list position bottomed Shock. Instant-speed removal (3) beats
    creatures and sorcery-speed removal (2), other spells (1.5) and burn that
    only hits players (1); a kicker that scales the effect adds 0.25 (Burst
    Lightning over Shock: 08:47, match 7efad315, the model bottomed a Burst).
    """
    types = type_line.lower()
    if "creature" in types or "planeswalker" in types:
        value = 2.0
    elif _HITS_CREATURES.search(text):
        value = 3.0 if instant_speed else 2.0
    elif _FACE_ONLY.search(text):
        value = 1.0
    else:
        value = 1.5
    if re.search(r"\b(?:multi)?kicker\b", text):
        value += 0.25
    return value


def _symbols(cost: str) -> list[str]:
    """Mana symbols; Arena may pack several in one brace ("{o1o(U/R)o(U/R)}")."""
    out = []
    for group in re.findall(r"\{([^}]*)\}", cost or ""):
        for token in re.split(r"o", group) if re.search(r"o", group) else [group]:
            token = token.strip().strip("()").upper()
            if token:
                out.append(token)
    return out


def _mana_value(cost: str) -> int:
    value = 0
    for symbol in _symbols(cost):
        if symbol.isdigit():
            value += int(symbol)
        elif symbol in ("X", "Y", "Z", "T", "Q"):
            continue
        elif "/" in symbol and symbol.split("/")[0].isdigit():
            value += int(symbol.split("/")[0])
        else:
            value += 1
    return value


def _pips(cost: str) -> tuple[frozenset[str], ...]:
    pips = []
    for symbol in _symbols(cost):
        parts = symbol.split("/")
        if "P" in parts or any(part.isdigit() for part in parts):
            continue  # Phyrexian or 2/W hybrid: payable without that color
        colors = frozenset(part for part in parts if part in COLORS)
        if colors:
            pips.append(colors)
    return tuple(pips)


def _clean(text: str) -> str:
    return re.sub(r"<[^>]*>", "", text or "")


# "If this land has a luck counter on it, instead add one mana of any color."
_COUNTER_MANA = re.compile(r"\bif [^.]*\bhas an? (\w+) counter on it, instead add [^.]*\.")

# Q1 2026-11-08/09 (matches b55e160b, a4ca1d46): a two-land keep needs a way to
# develop its mana, not just cheap reactive spells — those keeps won 38% vs 60%
# for comparable three-landers. A spell develops when it taps for mana itself
# without consuming another hand card (Chrome Mox exiles one), or puts a land
# onto the battlefield (ramp and land-fetch spells).
_TAPS_FOR_MANA = re.compile(r"\{o?t\}:\s*add\b|:\s*add\b", re.IGNORECASE)
_EATS_A_HAND_CARD = re.compile(r"exile [^.]*card from your hand")
_FINDS_A_LAND = re.compile(
    r"search your library[^.]*\bland\b|\bland\b[^.]*onto the battlefield", re.IGNORECASE
)


def _develops_mana(text: str) -> bool:
    return bool(
        (_TAPS_FOR_MANA.search(text) and not _EATS_A_HAND_CARD.search(text)) or _FINDS_A_LAND.search(text)
    )


def _is_permanent(card: HandCard) -> bool:
    """Stays on the battlefield: not an instant or sorcery."""
    return not re.search(r"\binstant\b|\bsorcery\b", card.type_line.lower())


_REACTIVE_PERMANENT_REMOVAL_RE = re.compile(
    r"\b(?:exile|destroy) target (?:[\w-]+ )*?"
    r"(?:creature|nonland permanent|permanent|artifact|enchantment|planeswalker)\b",
    re.IGNORECASE,
)


def _is_reactive_permanent(types: str, text: str, *, makes_carrier: bool, develops_mana: bool) -> bool:
    """True for non-creature/non-planeswalker ETB-removal permanents (e.g. Seam Rip, Portable Hole)."""
    if makes_carrier or develops_mana:
        return False
    if any(t in types for t in ("instant", "sorcery", "creature", "planeswalker", "land", "battle")):
        return False
    if "enchantment" not in types and "artifact" not in types:
        return False
    stripped = re.sub(r"\([^()]*\)", " ", str(text or ""))
    return bool(_REACTIVE_PERMANENT_REMOVAL_RE.search(stripped))


_PERMANENT_NEEDS_CARRIER_RE = re.compile(
    r"\beach creature you control deals damage\b|\btarget creature you control deals damage\b",
    re.IGNORECASE,
)


def _permanent_needs_carrier(types: str, text: str, *, makes_carrier: bool) -> bool:
    """True for non-aura permanents (e.g. Case of the Gateway Express) requiring our creatures to function."""
    if makes_carrier or any(t in types for t in ("creature", "instant", "sorcery", "land")):
        return False
    if "enchantment" not in types and "artifact" not in types:
        return False
    stripped = re.sub(r"\([^()]*\)", " ", str(text or ""))
    return bool(_PERMANENT_NEEDS_CARRIER_RE.search(stripped))


_BASIC_FETCH_LAND = re.compile(
    r"(?:^|\n)\s*(?:\{o?t\}\s*,\s*)?(?:pay \d+ life\s*,\s*)?sacrifice [^:\n]*:\s*"
    r"search your library for a basic land card[^.\n]*onto the battlefield",
    re.IGNORECASE,
)

_OWN_CREATURE_TARGET_RE = re.compile(r"\btarget creature you control\b", re.IGNORECASE)
_STARTS_ON_BATTLEFIELD_RE = re.compile(
    r"if this card is in your opening hand,\s*you may begin the game with it on the battlefield",
    re.IGNORECASE,
)
_PUMP_TRICK_RE = re.compile(
    r"\btarget creature\b[^.]*?(?:\bgets? \+|\bgains? "
    r"(?:hexproof|indestructible|flying|lifelink|vigilance|trample|haste|first strike|double strike|deathtouch|menace)\b"
    r"|\bput [^.]*\+1/\+1 counter)"
    r"|\bput [^.]*\+1/\+1 counters? (?:on|onto) [^.]*\btarget creature\b",
    re.IGNORECASE,
)


def _text_needs_carrier(text: str) -> bool:
    """True when spell rules text mandates a friendly or pumpable creature target."""
    from arenamcp.target_effects import has_mandatory_target_pattern, target_effect_is_harmful

    if has_mandatory_target_pattern(text, _OWN_CREATURE_TARGET_RE):
        return True
    stripped = re.sub(r"\([^()]*\)", " ", str(text or ""))
    return bool(
        has_mandatory_target_pattern(text, _PUMP_TRICK_RE) and target_effect_is_harmful(stripped) is False
    )


def _spell_needs_carrier(card: dict, types: str, text: str) -> bool:
    """True when an instant/sorcery spell requires a friendly or pumpable creature to do anything."""
    if "instant" not in types and "sorcery" not in types:
        return False
    from arenamcp.target_effects import resolves_to_creature

    if resolves_to_creature(card):
        return False
    name = str(card.get("name") or "")
    cost = str(card.get("mana_cost") or "")
    if "//" in name or " // " in cost:
        spell_faces = [
            face
            for face in (card.get("related_faces") or ())
            if isinstance(face, dict)
            and (
                "instant" in str(face.get("type_line") or "").lower()
                or "sorcery" in str(face.get("type_line") or "").lower()
            )
            and (resolves_to_creature(face) or str(face.get("oracle_text") or "").strip())
        ]
        if len(spell_faces) >= 2:
            return all(
                not resolves_to_creature(face) and _text_needs_carrier(str(face.get("oracle_text") or ""))
                for face in spell_faces
            )
    return _text_needs_carrier(text)


def _cast_costs(
    card: dict, cost: str, type_line: str
) -> tuple[int, tuple[frozenset[str], ...], tuple[tuple[int, tuple[frozenset[str], ...]], ...]]:
    """Return ``(primary_mv, primary_pips, alt_costs)`` from castable faces.

    Split/Room cards concatenate both halves' costs at top level in MTGA DB
    (e.g., ``{1}{R}{3}{U}{U}``); drop the concatenated cost when both faces are
    explicit (`` // `` in cost, or >=2 split/Room faces in ``related_faces``).
    Adventure/Omen and MDFC cards preserve the front face ``cost`` as primary
    while including alternate castable faces in ``alt_costs``. Empty-cost
    transforming back faces are ignored.
    """
    name = str(card.get("name") or "")
    types_lower = type_line.lower()
    faces = [f for f in (card.get("related_faces") or ()) if isinstance(f, dict)]

    if " // " in cost:
        slash_costs = [
            (_mana_value(p.strip()), _pips(p.strip())) for p in cost.split(" // ") if _symbols(p.strip())
        ]
        if slash_costs:
            deduped = tuple(dict.fromkeys(slash_costs))
            primary_mv, primary_pips = min(deduped, key=lambda item: (item[0], len(item[1])))
            return primary_mv, primary_pips, deduped

    primary_mv, primary_pips = _mana_value(cost), _pips(cost)
    is_adventure_or_omen = any(
        (
            "adventure" in str(f.get("type_line") or "").lower()
            or "omen" in str(f.get("type_line") or "").lower()
        )
        for f in faces
    )

    if not is_adventure_or_omen and ("//" in name or "room" in types_lower):
        split_names = {p.strip().lower() for p in re.split(r"\s*///?\s*", name) if p.strip()}
        face_costs: list[tuple[int, tuple[frozenset[str], ...]]] = []
        for face in faces:
            fc = str(face.get("mana_cost") or "")
            if not _symbols(fc):
                continue
            ftl = str(face.get("type_line") or "").lower()
            fname = str(face.get("name") or "").strip().lower()
            if "room" in types_lower or "room" in ftl or (split_names and fname in split_names):
                face_costs.append((_mana_value(fc), _pips(fc)))
        if len(face_costs) >= 2 or (
            "room" in types_lower and face_costs and primary_mv > max(mv for mv, _ in face_costs)
        ):
            deduped = tuple(dict.fromkeys(face_costs))
            split_mv, split_pips = min(deduped, key=lambda item: (item[0], len(item[1])))
            return split_mv, split_pips, deduped
        if face_costs:
            deduped = tuple(dict.fromkeys([(primary_mv, primary_pips), *face_costs]))
            return primary_mv, primary_pips, deduped if len(deduped) > 1 else ()

    alts: list[tuple[int, tuple[frozenset[str], ...]]] = [(primary_mv, primary_pips)]
    for face in faces:
        ftl = str(face.get("type_line") or "").lower()
        if "adventure" not in ftl and "omen" not in ftl:
            continue
        fc = str(face.get("mana_cost") or "")
        if _symbols(fc):
            alts.append((_mana_value(fc), _pips(fc)))
    deduped = tuple(dict.fromkeys(alts))
    return primary_mv, primary_pips, deduped if len(deduped) > 1 else ()


def _without_unmet_counter_mana(card: dict, text: str) -> tuple[str, bool]:
    """Rules text minus mana that needs a counter the card lacks, and whether any was cut.

    2026-11-08 21:26 (match b55e160b): Gemstone Caverns, played as a land drop with no
    luck counter, counted as a five-colour source. The line search's best line was
    "Gemstone Caverns + Chrome Mox + Delighted Halfling" with a Mountain as the only
    other land, the model played it "to cast Delighted Halfling now", and the Halfling
    stayed in hand.
    """
    held = {
        str(kind).lower().removeprefix("countertype_")
        for kind, count in (card.get("counters") or {}).items()
        if isinstance(count, (int, float)) and count > 0
    }
    cut = False

    def drop(match: re.Match) -> str:
        nonlocal cut
        if match.group(1) in held:
            return match.group(0)
        cut = True
        return ""

    return _COUNTER_MANA.sub(drop, text), cut


_CONDITIONAL_MANA_GATES = (
    "activate only if",
    "if you control",
    "for each",
    "equal to",
    "only to cast",
    "only to activate",
    "unless you",
)
_TRANSFORM_DFC_RE = re.compile(r"\b(?:transform|transformed|meld|convert)\b", re.IGNORECASE)


def _mdfc_land_face(card: dict, front_text: str, front_types: str) -> dict | None:
    """Return the playable land back face of an MDFC spell-land, or None."""
    if _TRANSFORM_DFC_RE.search(front_text) or any(tag in front_types for tag in ("saga", "battle", "siege")):
        return None
    for face in card.get("related_faces") or ():
        if not isinstance(face, dict):
            continue
        face_cost = str(face.get("mana_cost") or "").strip()
        if face_cost:
            continue
        face_type = str(face.get("type_line") or "").lower()
        face_supertypes = re.split(r"\s[—-]\s", face_type)[0]
        face_card_types = {str(t).lower() for t in (face.get("card_types") or ())}
        if "land" in face_card_types or bool(re.search(r"\bland\b", face_supertypes)):
            return face
    return None


def _land_mana_profile(card: dict) -> tuple[int, bool]:
    """Return (unconditional_mana_per_tap, produces_colorless) for a land face."""
    text, _ = _without_unmet_counter_mana(card, _clean(card.get("oracle_text") or "").lower())
    best = 1
    produces_colorless = False
    for line in text.splitlines():
        match = re.search(r"^\s*\{o?t\}\s*:\s*add\s+(.+)$", line.strip())
        if not match:
            continue
        full_clause = match.group(1)
        if any(gate in full_clause for gate in _CONDITIONAL_MANA_GATES):
            continue
        add_part = re.split(r"[.,;]", full_clause, maxsplit=1)[0]
        syms = [s for s in _symbols(add_part.upper().replace("O", "o")) if s in COLORS or s == "C"]
        if "C" in syms:
            produces_colorless = True
        if " or " not in add_part and "one mana" not in add_part and len(syms) > best:
            best = len(syms)
    return best, produces_colorless


def _card_colors(card: dict, pips: tuple[frozenset[str], ...]) -> frozenset[str]:
    """Return the card's WUBRG color set from Arena metadata and mana pips."""
    found: set[str] = set()
    for raw in card.get("colors") or ():
        key = str(raw).strip().lower()
        if key in _COLOR_NAMES:
            found.add(_COLOR_NAMES[key])
        elif len(key) == 1 and key.upper() in COLORS:
            found.add(key.upper())
    for pip in pips:
        found.update(c for c in pip if c in COLORS)
    return frozenset(found)


def _is_imprint_fast_mana(
    types: str, text: str, mana_value: int, pips: tuple[frozenset[str], ...], cost: str
) -> bool:
    """True for 0-mana mana rocks that exile a colored hand card to make mana (Chrome Mox)."""
    return (
        "artifact" in types
        and mana_value == 0
        and not pips
        and "{x}" not in cost.lower()
        and bool(_TAPS_FOR_MANA.search(text))
        and bool(_EATS_A_HAND_CARD.search(text))
    )


def _fast_mana_sources(cards: list[HandCard]) -> list[HandCard]:
    """Return synthetic mana sources for active 0-mana imprint fast mana in ``cards``."""
    moxen = [c for c in cards if c.imprint_fast_mana]
    if not moxen:
        return []
    # Imprint requires a nonartifact, nonland colored card from hand; MDFC spell-lands
    # have their nonland front face in hand under CR 712.8a.
    imprint_targets = [
        c
        for c in cards
        if not c.imprint_fast_mana
        and (not c.is_land or c.is_mdfc_land)
        and "artifact" not in c.type_line.lower()
        and bool(c.card_colors)
    ]
    non_mox_spells = [c for c in cards if not c.is_land and not c.imprint_fast_mana]
    if not imprint_targets or len(non_mox_spells) < 2:
        return []
    imprint_colors = frozenset().union(*(c.card_colors for c in imprint_targets))
    out: list[HandCard] = []
    for mox in moxen[: len(imprint_targets)]:
        out.append(
            HandCard(
                instance_id=mox.instance_id,
                name=mox.name,
                is_land=True,
                produces=imprint_colors,
                mana_value=0,
                pips=(),
                landcycling=None,
                instant_speed=False,
                type_line=mox.type_line,
                mana_cost=mox.mana_cost,
                rarity=mox.rarity,
                mana_amount=1,
            )
        )
    return out


def _land_colors(card: dict) -> frozenset[str]:
    colors = set()
    text, conditional = _without_unmet_counter_mana(card, _clean(card.get("oracle_text") or "").lower())
    # Card data lists every colour the card can ever make; with its counter missing that overstates.
    for name in () if conditional else card.get("color_production") or []:
        color = _COLOR_NAMES.get(str(name).strip().lower())
        if color:
            colors.add(color)
    words = " ".join([str(card.get("type_line") or ""), *[str(s) for s in card.get("subtypes") or []]])
    for word in re.findall(r"[a-z]+", words.lower()):
        if word in _BASIC_TYPES:
            colors.add(_BASIC_TYPES[word])
    if re.search(r"mana of any (?:one )?colou?r|mana of the chosen colou?r|any colou?r", text):
        colors.update(COLORS)
    for clause in re.findall(r"\badd\b([^.]*)", text):
        for symbol in _symbols(clause.upper().replace("O", "o")):
            colors.update(part for part in symbol.split("/") if part in COLORS)
    return frozenset(colors)


def _rarity(card: dict) -> str:
    rarity = str(card.get("rarity") or "").lower()
    if rarity:
        return rarity
    try:  # only an already-initialized card DB: never load one inside a timed window
        from arenamcp import card_db

        # A missing ID can otherwise trigger a remote card lookup for ID 0
        # while the planner is waiting to dispatch a timed decision.
        arena_id = int(card.get("grp_id") or 0)
        if arena_id <= 0:
            return ""
        db = card_db._card_db
        info = db.get_card_by_arena_id(arena_id) if db is not None else None
        return str(getattr(info, "rarity", "") or "").lower()
    except Exception:
        return ""


def hand_card(card: dict) -> HandCard:
    type_line = str(card.get("type_line") or "")
    card_types = {str(t).lower() for t in card.get("card_types") or []}
    supertypes = re.split(r"\s[—-]\s", type_line.lower())[0]
    text = _clean(card.get("oracle_text") or "")
    landcycling = re.search(
        r"\b(?:basic landcycling|landcycling|plainscycling|islandcycling|swampcycling|mountaincycling"
        r"|forestcycling|wastescycling)\s*(\{[^}]*\}(?:\{[^}]*\})*)",
        text,
        re.I,
    )
    # Match an ability of this card, excluding granted abilities and typed landcycling.
    cycling = re.search(r"(?im)^\s*cycling\s*((?:\{[^}]+\})+)(?=\s*(?:$|\())", text)
    flash = "flash" in (card.get("keywords") or ()) or re.search(r"(?mi)^\s*flash\b", text)
    front_is_land = "land" in card_types or bool(re.search(r"\bland\b", supertypes))
    types = f"{type_line} {' '.join(card_types)}".lower()
    mdfc_face = None if front_is_land else _mdfc_land_face(card, text, types)
    is_mdfc_land = mdfc_face is not None
    is_land = front_is_land or is_mdfc_land
    cost = str(card.get("mana_cost") or "")
    from arenamcp.target_effects import (
        creature_aura_scope,
        enchant_effect_text,
        resolves_to_creature,
        target_effect_is_harmful,
    )

    instant_speed = "instant" in types or bool(flash)
    scope = creature_aura_scope(card)
    makes_carrier = resolves_to_creature(card)
    needs_carrier = (
        scope == "self"
        or (
            scope == "either"
            and target_effect_is_harmful(enchant_effect_text("Enchant creature", text)) is False
        )
        or (not is_land and _spell_needs_carrier(card, types, text))
        or (not is_land and _permanent_needs_carrier(types, text, makes_carrier=makes_carrier))
    )
    land_source = mdfc_face if is_mdfc_land else card
    land_text = _clean(land_source.get("oracle_text") or "") if is_land else ""
    fetches_basic = is_land and bool(_BASIC_FETCH_LAND.search(land_text))
    if front_is_land:
        mana_value, pips, alt_costs = (0, (), ())
    else:
        mana_value, pips, alt_costs = _cast_costs(card, cost, type_line)
    one_drop_needs_carrier = False
    if not is_land and alt_costs and mana_value > 1:
        adv_faces = [
            face
            for face in (card.get("related_faces") or ())
            if isinstance(face, dict)
            and (
                "adventure" in str(face.get("type_line") or "").lower()
                or "omen" in str(face.get("type_line") or "").lower()
            )
            and _symbols(str(face.get("mana_cost") or ""))
            and _mana_value(str(face.get("mana_cost") or "")) <= 1
        ]
        if adv_faces and all(
            _spell_needs_carrier(
                face,
                str(face.get("type_line") or "").lower(),
                _clean(face.get("oracle_text") or ""),
            )
            for face in adv_faces
        ):
            one_drop_needs_carrier = True
    develops_mana = False if is_land else _develops_mana(text)
    starts_on_battlefield = (not is_land) and bool(_STARTS_ON_BATTLEFIELD_RE.search(text))
    etb_sac_requirement = ""
    if is_land:
        from arenamcp.play_safety import etb_sacrifice_land_requirement

        etb_sac_requirement = etb_sacrifice_land_requirement(land_source)
    produces = _land_colors(land_source) if is_land else frozenset()
    mana_amount, produces_colorless = _land_mana_profile(land_source) if is_land else (1, False)
    imprint_fast_mana = False if is_land else _is_imprint_fast_mana(types, text, mana_value, pips, cost)
    card_colors = frozenset() if front_is_land else _card_colors(card, pips)
    return HandCard(
        instance_id=int(card.get("instance_id") or 0),
        name=str(card.get("name") or "?"),
        is_land=is_land,
        produces=produces,
        mana_value=mana_value,
        pips=pips,
        landcycling=_mana_value(landcycling.group(1)) if landcycling else None,
        cycling_cost=cycling.group(1) if cycling else "",
        instant_speed=instant_speed,
        type_line=type_line,
        mana_cost=cost,
        rarity=_rarity(card),
        role=0.0 if is_land else _role_value(text.lower(), types, instant_speed),
        needs_carrier=needs_carrier,
        makes_carrier=makes_carrier,
        makes_mana_or_finds_land=develops_mana,
        alt_costs=alt_costs,
        fetches_basic=fetches_basic,
        one_drop_needs_carrier=one_drop_needs_carrier,
        is_reactive_permanent=(
            False
            if is_land
            else _is_reactive_permanent(types, text, makes_carrier=makes_carrier, develops_mana=develops_mana)
        ),
        etb_sac_requirement=etb_sac_requirement,
        starts_on_battlefield=starts_on_battlefield,
        mana_amount=mana_amount,
        produces_colorless=produces_colorless,
        is_mdfc_land=is_mdfc_land,
        mdfc_land_name=str(mdfc_face.get("name") or "") if is_mdfc_land else "",
        imprint_fast_mana=imprint_fast_mana,
        card_colors=card_colors,
    )


def _card_cost_options(card: HandCard) -> tuple[tuple[int, tuple[frozenset[str], ...]], ...]:
    """Castable (mana_value, pips) options for ``card``."""
    return card.alt_costs or ((card.mana_value, card.pips),)


def _mulligan_produces(land: Any) -> frozenset[str]:
    """Colors this land can provide in mulligan evaluation (including basic fetchlands)."""
    if getattr(land, "fetches_basic", False):
        return frozenset(COLORS)
    return land.produces


def _pip_matching(pips: tuple[frozenset[str], ...], lands: list[HandCard]) -> bool:
    """Distinct lands can pay every colored pip (one land per pip)."""
    order = sorted(pips, key=len)

    def assign(index: int, used: frozenset[int]) -> bool:
        if index == len(order):
            return True
        for position, land in enumerate(lands):
            if position not in used and _mulligan_produces(land) & order[index]:
                if assign(index + 1, used | {position}):
                    return True
        return False

    return assign(0, frozenset())


def colors_reachable(card: HandCard, lands: list[HandCard]) -> bool:
    """Every colored pip of at least one castable face has a source among these lands."""
    sources = frozenset().union(*(_mulligan_produces(land) for land in lands)) if lands else frozenset()
    return any(all(pip & sources for pip in opt_pips) for _mv, opt_pips in _card_cost_options(card))


def _cost_castable(mv: int, pips: tuple[frozenset[str], ...], lands: list[HandCard]) -> bool:
    total_mana = sum(max(1, int(getattr(land, "mana_amount", 1))) for land in lands)
    if mv > total_mana:
        return False
    if any(getattr(land, "fetch_targets", None) is not None for land in lands):
        norm_lands: list[HandCard] = []
        for land in lands:
            base = (
                replace(land, produces=frozenset(COLORS))
                if getattr(land, "fetches_basic", False) and getattr(land, "fetch_targets", None) is None
                else land
            )
            norm_lands.append(base)
            extra = max(1, int(getattr(land, "mana_amount", 1))) - 1
            for _ in range(extra):
                norm_lands.append(
                    replace(base, produces=frozenset(), fetch_targets=None, fetches_basic=False)
                )
        return opening_fetches.can_pay(pips, mv, norm_lands)
    return _pip_matching(pips, lands)


def castable_with(card: HandCard, lands: list[HandCard]) -> bool:
    """Castable using only these lands (land drops on curve, no draws)."""
    return any(_cost_castable(mv, pips, lands) for mv, pips in _card_cost_options(card))


def _can_cycle_for_one(card: HandCard, lands: list[HandCard]) -> bool:
    """A known single-mana redraw from the retained lands, independent of spell targets."""
    if card.is_land or not card.cycling_cost:
        return False
    symbols = _symbols(card.cycling_cost)
    if len(symbols) != 1 or not re.fullmatch(r"1|[WUBRG](?:/[WUBRG])?", symbols[0]):
        return False
    sources = [
        land
        for land in lands
        if land.produces or land.produces_colorless or land.fetches_basic or land.fetch_targets
    ]
    return _cost_castable(1, _pips(card.cycling_cost), sources)


def _card_value(card: HandCard, lands: list[HandCard], copies: int, *, opening_hand: bool = True) -> float:
    if opening_hand and card.starts_on_battlefield:
        # Pre-game opening-hand permanents (e.g. Leylines) enter for {0} before Turn 1
        # and should not be penalized as uncastable 4-drops (only in opening hands, not mid-game discards).
        value = 2.5
        if card.rarity in ("rare", "mythic"):
            value += 1.0
        if copies >= 2:
            value -= 0.5
        return value
    count = len(lands)
    value = 1.0
    if card.mana_value <= 2:
        value += 0.5
    if castable_with(card, lands):
        value += 1.0
    elif card.mana_value <= count + 1 and colors_reachable(card, lands):
        value += 0.5
    if card.mana_value > 4:
        value -= 0.3 * (card.mana_value - 4)
    if not colors_reachable(card, lands):
        value -= 1.0
    elif not any(_pip_matching(opt_pips, lands) for _mv, opt_pips in _card_cost_options(card)):
        value -= 0.3
    if card.landcycling is not None:
        value = max(value, 1.5 if count >= 2 else 1.0)
    if card.rarity in ("rare", "mythic"):
        value += 1.5
    if copies and card.mana_value >= 4:
        value -= 0.5
    return value


def _keep_land_values(keep: int, cards: list[HandCard] | None = None) -> tuple[float, ...]:
    """The kept lands' worths (``hand_score``) for an opening hand of ``keep`` cards.

    A 6-card keep normally boosts the 3rd land (``_SIX_CARD_LAND_VALUES``) so mid-curve
    hands keep 3 lands. When the hand includes a pre-game opening-hand permanent
    (``starts_on_battlefield``, e.g. a Leyline) that enters before Turn 1, the Turn-1
    hand effectively has ``<= 5`` cards, so keeping 3 lands leaves only 2 spells; use
    ``_LAND_VALUES`` so a cheap castable spell beats a redundant 3rd land while still
    keeping the 3rd land when higher-cost spells need it.
    """
    if keep != 6:
        return _LAND_VALUES
    if cards and any(card.starts_on_battlefield for card in cards):
        return _LAND_VALUES
    return _SIX_CARD_LAND_VALUES


def _usable_opening_lands(cards: list[HandCard]) -> list[HandCard]:
    """Return lands in ``cards`` that can actually survive ETB onto the board."""
    all_lands = [card for card in cards if card.is_land]
    usable = [card for card in all_lands if not card.etb_sac_requirement]
    pending = [card for card in all_lands if card.etb_sac_requirement]
    if not pending:
        return usable

    def _is_free_permanent(card: HandCard) -> bool:
        return (
            not card.is_land
            and _is_permanent(card)
            and bool(card.mana_cost.strip())
            and card.mana_value == 0
            and not card.pips
            and "{x}" not in card.mana_cost.lower()
            and not card.needs_carrier
        )

    changed = True
    while changed:
        changed = False
        still_pending: list[HandCard] = []
        for land in pending:
            req = land.etb_sac_requirement
            satisfied = False
            if req == "tap_permanent":
                satisfied = bool(usable) or any(_is_free_permanent(card) for card in cards)
            elif req.startswith("tap_types:"):
                allowed = set(req.split(":", 1)[1].split(","))
                satisfied = ("land" in allowed and bool(usable)) or any(
                    _is_free_permanent(card) and any(t in card.type_line.lower() for t in allowed)
                    for card in cards
                )
            elif req.startswith("pay_mana:"):
                need = int(req.split(":", 1)[1])
                satisfied = (
                    len(usable)
                    + sum(1 for card in cards if _is_free_permanent(card) and card.makes_mana_or_finds_land)
                    >= need
                )
            elif req == "return_non_lair_land":
                satisfied = any("lair" not in u.type_line.lower() for u in usable)
            elif req.startswith("return_untapped_basic:"):
                btype = req.split(":", 1)[1]
                satisfied = any(re.search(rf"\b{re.escape(btype)}\b", u.type_line.lower()) for u in usable)
            if satisfied:
                usable.append(land)
                changed = True
            else:
                still_pending.append(land)
        pending = still_pending

    usable_ids = {id(land) for land in usable}
    return [land for land in all_lands if id(land) in usable_ids]


def hand_score(
    kept: list[HandCard],
    land_values: tuple[float, ...] = _LAND_VALUES,
    *,
    opening_hand: bool = True,
) -> float:
    lands = _usable_opening_lands(kept)
    score = sum(land_values[index] for index in range(min(len(lands), len(land_values))))
    carrier = any(card.makes_carrier and card.mana_value <= 3 and castable_with(card, lands) for card in kept)
    seen: Counter = Counter()
    for card in kept:
        if card.is_land:
            continue
        value = _card_value(card, lands, seen[card.name], opening_hand=opening_hand)
        if card.needs_carrier and not carrier:
            value = min(value, 1.0)
        # Preserve a cheap redraw through London bottoming even when the spell
        # itself is stranded. It does not add to the land or castable-play count.
        if opening_hand and len(kept) == 5 and _can_cycle_for_one(card, lands):
            value = max(value, 1.5)
        score += value
        seen[card.name] += 1
    return score


def best_keep(cards: list[HandCard], keep: int) -> tuple[list[HandCard], list[HandCard]]:
    """The keep-card subset with the best land count and curve; ties keep the better
    role (:func:`_role_value`), then cheaper cards, and only then the earlier ones."""
    keep = max(0, min(keep, len(cards)))
    land_values = _keep_land_values(keep, cards)
    best_key, best = None, None
    for chosen in combinations(range(len(cards)), keep):
        kept = [cards[i] for i in chosen]
        kept = opening_fetches.after_bottom(
            kept, {card.instance_id for i, card in enumerate(cards) if i not in chosen}
        )
        kept_usable_lands = _usable_opening_lands(kept)
        kept_color_count = len({color for card in kept_usable_lands for color in _mulligan_produces(card)})
        direct_color_count = len({color for card in kept_usable_lands for color in card.produces})
        key = (
            round(hand_score(kept, land_values), 6),
            sum(card.role for card in kept),
            -sum(card.mana_value for card in kept),
            kept_color_count,
            direct_color_count,
            [-i for i in chosen],
        )
        if best_key is None or key > best_key:
            best_key, best = key, chosen
    kept = [cards[i] for i in best or ()]
    bottom = [card for i, card in enumerate(cards) if i not in set(best or ())]
    return opening_fetches.after_bottom(kept, {card.instance_id for card in bottom}), bottom


def dominated_bottom(state: dict, instance_ids: list[int], bottomed: list[int]) -> tuple[str, str] | None:
    """(bottomed spell, kept spell) when a bottomed spell does what a kept one does and more:
    the same kind of card (role class, speed, creature or not), at least as good on every count
    the policy has (land/curve value with the kept lands, role, mana value) and better on one.
    Keeping it instead is strictly better. None otherwise; trading one kind of card for
    another stays a judgement call.

    2026-10-19 08:47 (match 7efad315): the model bottomed a Burst Lightning and
    kept Shock, which Burst does everything of; within the score tolerance it
    stood.
    """
    by_id = {
        int(card.get("instance_id") or 0): card for card in state.get("hand") or [] if isinstance(card, dict)
    }
    if any(i not in by_id for i in instance_ids):
        return None
    out = set(bottomed)
    cards = {c.instance_id: c for c in _opening_cards(state, list(by_id.values()))}
    lands = opening_fetches.after_bottom(
        [card for i, card in cards.items() if card.is_land and i not in out], out
    )

    def worth(card: HandCard) -> tuple[float, float, int]:
        return (round(_card_value(card, lands, 0), 6), card.role, -card.mana_value)

    def kind(card: HandCard) -> tuple[int, bool, bool]:
        types = card.type_line.lower()
        return int(card.role), card.instant_speed, "creature" in types or "planeswalker" in types

    gone = [cards[i] for i in bottomed if i in cards and not cards[i].is_land]
    kept = [card for i, card in cards.items() if i not in out and not card.is_land]
    for bottom in gone:
        for keeper in kept:
            if bottom.name == keeper.name or kind(bottom) != kind(keeper):
                continue
            ours, theirs = worth(bottom), worth(keeper)
            if ours != theirs and all(a >= b for a, b in zip(ours, theirs, strict=True)):
                return bottom.name, keeper.name
    return None


@dataclass
class MulliganSituation:
    cards: list[HandCard]
    mulligans: int | None
    on_play: bool | None
    free_mulligans: int = 0
    exile_enabler: str = ""
    land_heavy_deck: bool = False
    deck_land_fraction: float = 0.0
    land_heavy_commander_status: str = ""

    @property
    def bottom_count(self) -> int | None:
        if self.mulligans is None:
            return None
        return max(0, self.mulligans - max(0, self.free_mulligans))

    @property
    def keep_size(self) -> int | None:
        return None if self.bottom_count is None else max(0, len(self.cards) - self.bottom_count)


def local_seat(state: dict) -> int | None:
    seat = state.get("local_seat_id")
    if seat is None:
        seat = next((p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")), None)
    return seat


def mulligans_from_state(state: dict) -> int | None:
    """Mulligans already taken this game, when the state carries them."""
    value = state.get("_mulligans_taken")
    if value is None:
        seat = local_seat(state)
        player = next((p for p in state.get("players") or [] if p.get("seat_id") == seat), {})
        value = player.get("mulligan_count")
    if value is None:
        # Log-only or bridge request path: MulliganReq's mulliganCount.
        ctx = state.get("decision_context") or {}
        value = ctx.get("mulligan_count")
        if value is None:
            value = ctx.get("mulliganCount")
    if value is None:
        from arenamcp.coaching_hooks import live_request_info

        value = (live_request_info(state).get("request_payload") or {}).get("mulliganCount")
    if isinstance(value, bool):
        return None
    try:
        return max(0, int(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def free_mulligans_from_state(state: dict) -> int:
    """Use explicit game evidence; a format name does not grant free mulligans."""
    value = state.get("_free_mulligans")
    if value is None:
        ctx = state.get("decision_context") or {}
        value = ctx.get("free_mulligan_count")
        if value is None:
            value = ctx.get("freeMulliganCount")
    if value is None:
        from arenamcp.coaching_hooks import live_request_info

        value = (live_request_info(state).get("request_payload") or {}).get("freeMulliganCount")
    if value is None:
        seat = local_seat(state)
        player = next((p for p in state.get("players") or [] if p.get("seat_id") == seat), {})
        value = player.get("free_mulligan_count")
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value)) if value is not None else 0
    except (TypeError, ValueError):
        return 0


def on_the_play(state: dict) -> bool | None:
    """During mulligans the GRE's active player is the starting player."""
    seat = local_seat(state)
    active = (state.get("turn") or {}).get("active_player")
    if not seat or not active:
        return None
    return active == seat


_LAELIA_PAYOFF_NAMES = {
    "Etali's Favor",
    "Meteoric Mace",
    "Throes of Chaos",
    "Volcanic Torrent",
    "Daring Discovery",
    "Trumpeting Carnosaur",
    "Hidden Volcano",
    "Geological Appraiser",
    "A-Geological Appraiser",
}


def _laelia_enabler(state: dict, hand: list[dict]) -> str:
    """Recognize the land-heavy Laelia plan from the starting list and this hand."""
    from arenamcp.deck_strategy import commander_ids

    # Arena group 83081 is Laelia, the Blade Reforged.
    if 83081 not in commander_ids(state):
        return ""
    deck = state.get("deck_cards") or []
    mountains = [c for c in hand if c.get("name") == "Mountain"]
    if len(mountains) < 3:
        return ""
    # The opening snapshot can have names before it has Oracle text.
    from arenamcp.laelia_strategy import is_laelia_list

    if is_laelia_list(state):
        return next((c["name"] for c in hand if c.get("name") in _LAELIA_PAYOFF_NAMES), "")
    basic_ids = {c.get("grp_id") for c in mountains if c.get("grp_id")}
    if len(deck) < 60 or sum(gid in basic_ids for gid in deck) < len(deck) * 0.8:
        return ""
    for card in hand:
        if re.search(r"\b(?:cascade|discover \d+)\b", str(card.get("oracle_text") or ""), re.I):
            if colors_reachable(hand_card(card), [hand_card(land) for land in mountains]):
                return str(card.get("name") or "")
    return ""


def _is_front_face_land_meta(meta: dict) -> bool:
    tline = str(meta.get("type_line") or "").lower()
    if tline:
        front = tline.split("//", 1)[0].split("—", 1)[0].split("-", 1)[0]
        return bool(re.search(r"\bland\b", front))
    ctypes = meta.get("card_types")
    if isinstance(ctypes, list):
        return any("land" in str(ct).lower() for ct in ctypes)
    return "land" in str(ctypes or "").lower()


def _deck_land_fraction(state: dict, hand: list[dict]) -> float:
    """Conservative lower-bound land fraction from ``deck_cards`` / ``deck_catalog``."""
    deck = state.get("deck_cards") or []
    if not isinstance(deck, list) or len(deck) < 35:
        return 0.0
    catalog = state.get("deck_catalog") if isinstance(state.get("deck_catalog"), dict) else {}
    hand_land_keys: set[str] = {
        str(c.get("grp_id"))
        for c in hand
        if isinstance(c, dict) and hand_card(c).is_land and c.get("grp_id") is not None
    }
    confirmed_lands = 0
    for gid in deck:
        meta = catalog.get(gid) or catalog.get(str(gid))
        if isinstance(meta, dict):
            if _is_front_face_land_meta(meta):
                confirmed_lands += 1
        elif gid is not None and str(gid) in hand_land_keys:
            confirmed_lands += 1
    return confirmed_lands / len(deck)


def _opening_cards(state, hand):
    return opening_fetches.opening_cards(state, hand, [hand_card(card) for card in hand])


def _max_pip_matches(pips: tuple[frozenset[str], ...], lands: list[HandCard]) -> int:
    """Maximum number of colored pips satisfiable by distinct lands."""
    match_land: dict[int, int] = {}

    def augment(pip_idx: int, seen: set[int]) -> bool:
        for land_idx, land in enumerate(lands):
            if land_idx not in seen and _mulligan_produces(land) & pips[pip_idx]:
                seen.add(land_idx)
                if land_idx not in match_land or augment(match_land[land_idx], seen):
                    match_land[land_idx] = pip_idx
                    return True
        return False

    matched = 0
    for pip_idx in range(len(pips)):
        if augment(pip_idx, set()):
            matched += 1
    return matched


def _land_heavy_option_covered(
    opt_mv: int,
    opt_pips: tuple[frozenset[str], ...],
    opening_lands: list[HandCard],
    effective_keep: int,
    src_set: frozenset[str],
) -> bool:
    """True when ``opening_lands`` can cover this commander cost option within ``effective_keep`` cards."""
    if not all(pip & src_set for pip in opt_pips):
        return False
    if len(opening_lands) < min(opt_mv, effective_keep):
        return False
    needed_pips = min(len(opt_pips), effective_keep)
    if _max_pip_matches(opt_pips, opening_lands) < needed_pips:
        return False
    if len(opt_pips) <= effective_keep and any(
        getattr(land, "fetch_targets", None) is not None for land in opening_lands
    ):
        norm_lands = [
            replace(land, produces=frozenset(COLORS))
            if getattr(land, "fetches_basic", False) and getattr(land, "fetch_targets", None) is None
            else land
            for land in opening_lands
        ]
        return opening_fetches.can_pay(opt_pips, min(opt_mv, effective_keep), norm_lands)
    return True


def _land_heavy_commander_status(
    state: dict,
    opening: list[HandCard],
    keep_size: int | None,
) -> str:
    """For land-heavy (>=60% lands) commander decks, classify whether the opening lands cover commander colors.

    Evaluates the full opening hand's usable lands (rather than commander-blind ``best_keep``) so
    multi-color/utility hands are never falsely flagged as missing a color that is present in hand,
    while verifying that up to ``keep_size`` kept lands can satisfy every colored pip of a single
    castable cost option for each colored commander.

    Returns ``"covered:<name> (<colors>)"`` when every colored commander in the command zone
    is covered, ``"missing:<colors>"`` when required commander color(s) are absent from all usable
    lands in the opening hand, or ``""`` when no colored commander is present or coverage is partial.
    """
    if keep_size is not None and keep_size <= 0:
        return ""
    try:
        from arenamcp.board_model import our_commanders
    except Exception:
        return ""
    commanders = [cmd for cmd in our_commanders(state) if hand_card(cmd.card).pips]
    if not commanders:
        return ""
    opening_lands = _usable_opening_lands(opening)
    if not opening_lands:
        return ""
    effective_keep = len(opening) if keep_size is None else min(keep_size, len(opening))
    src_set = frozenset().union(*(_mulligan_produces(land) for land in opening_lands))
    covered_names: list[str] = []
    missing_all: list[str] = []
    for cmd in commanders:
        cmd_hc = hand_card(cmd.card)
        if any(
            _land_heavy_option_covered(opt_mv, opt_pips, opening_lands, effective_keep, src_set)
            for opt_mv, opt_pips in _card_cost_options(cmd_hc)
        ):
            covered_names.append(cmd.name)
            continue
        best_unsat: list[str] | None = None
        for _mv, opt_pips in _card_cost_options(cmd_hc):
            unsat = ["/".join(sorted(pip, key=COLORS.find)) for pip in opt_pips if not (pip & src_set)]
            if best_unsat is None or len(unsat) < len(best_unsat):
                best_unsat = unsat
        for item in best_unsat or ():
            if item not in missing_all:
                missing_all.append(item)
    if missing_all:
        return "missing:" + ", ".join(missing_all)
    if len(covered_names) == len(commanders):
        colors = ", ".join(sorted(src_set, key=COLORS.find))
        return f"covered:{', '.join(covered_names)} ({colors})"
    return ""


def situation(state: dict, mulligans: int | None = None) -> MulliganSituation:
    hand = [card for card in state.get("hand") or [] if isinstance(card, dict)]
    land_frac = _deck_land_fraction(state, hand)
    opening = _opening_cards(state, hand)
    mull_val = mulligans if mulligans is not None else mulligans_from_state(state)
    free_mulls = free_mulligans_from_state(state)
    keep_size = None if mull_val is None else max(0, len(opening) - max(0, mull_val - max(0, free_mulls)))
    is_land_heavy = land_frac >= 0.60
    cmd_status = _land_heavy_commander_status(state, opening, keep_size) if is_land_heavy else ""
    return MulliganSituation(
        cards=opening,
        mulligans=mull_val,
        on_play=on_the_play(state),
        free_mulligans=free_mulls,
        exile_enabler=_laelia_enabler(state, hand),
        land_heavy_deck=is_land_heavy,
        deck_land_fraction=land_frac,
        land_heavy_commander_status=cmd_status,
    )


def _plays(kept: list[HandCard]) -> tuple[list[HandCard], list[HandCard], list[HandCard]]:
    lands = _usable_opening_lands(kept)
    fast_mana = _fast_mana_sources(kept)
    mana_sources = lands + fast_mana
    spells = [card for card in kept if not card.is_land and not card.imprint_fast_mana]
    sources = (
        frozenset().union(*(_mulligan_produces(land) for land in mana_sources))
        if mana_sources
        else frozenset()
    )
    carrier = any(
        card.makes_carrier
        and any(mv <= 3 and _cost_castable(mv, pips, mana_sources) for mv, pips in _card_cost_options(card))
        for card in spells
    )
    spells = [card for card in spells if not card.needs_carrier or carrier]
    early = [
        card
        for card in spells
        if any(mv <= 3 and _cost_castable(mv, pips, mana_sources) for mv, pips in _card_cost_options(card))
    ]
    cheap = [
        card
        for card in spells
        if any(mv <= 2 and all(pip & sources for pip in pips) for mv, pips in _card_cost_options(card))
    ]
    covered = [card for card in spells if colors_reachable(card, mana_sources)]
    return early, cheap, covered


def _names(cards: list[HandCard]) -> str:
    return ", ".join(card.name for card in cards) or "none"


def mulligan_verdict(found: MulliganSituation) -> tuple[str, str] | None:
    """("keep" | "mulligan", reason) for clear cases, else None for the LLM.

    Unknown mulligan count only ever keeps: the keeps below are keeps at any
    hand size, while a forced mulligan needs to know what it leads to.
    """
    cards = found.cards
    if len(cards) != 7:
        return None
    raw_lands = sum(card.is_land for card in cards)
    non_mdfc_lands = sum(card.is_land and not card.is_mdfc_land for card in cards)
    usable_opening = _usable_opening_lands(cards)
    usable_lands = len(usable_opening)
    usable_ids = {id(card) for card in usable_opening}
    unplayable_lands = [card for card in cards if card.is_land and id(card) not in usable_ids]
    keep_size = found.keep_size
    where = {True: "on the play", False: "on the draw", None: "play/draw unknown"}[found.on_play]
    if found.exile_enabler:
        return "keep", f"Mountains cast Laelia and {found.exile_enabler} supplies the exile payoff"
    if found.land_heavy_deck and raw_lands >= 6 and found.land_heavy_commander_status:
        if found.land_heavy_commander_status.startswith("covered:"):
            detail = found.land_heavy_commander_status.split(":", 1)[1]
            return (
                "keep",
                f"land-heavy commander deck (~{found.deck_land_fraction:.0%} lands): hand covers {detail}",
            )
        if (
            found.land_heavy_commander_status.startswith("missing:")
            and keep_size is not None
            and keep_size >= 3
        ):
            missing = found.land_heavy_commander_status.split(":", 1)[1]
            return (
                "mulligan",
                f"land-heavy commander deck (~{found.deck_land_fraction:.0%} lands): missing required commander color(s) ({missing})",
            )
    if keep_size is not None and keep_size <= 4:
        return "keep", f"keeping {keep_size}: never mulligan to {keep_size - 1}"
    kept, _bottom = best_keep(cards, keep_size or 7)
    kept_lands = _usable_opening_lands(kept)
    fast_mana = _fast_mana_sources(kept)
    mana_sources = kept_lands + fast_mana
    total_mana = sum(max(1, int(getattr(src, "mana_amount", 1))) for src in mana_sources)
    early, cheap, covered = _plays(kept)
    landish = len(kept_lands) + 0.5 * sum(card.landcycling is not None for card in kept if not card.is_land)
    # The keep never names the bottom card: the bottom step decides it with
    # the whole hand in view. 2026-10-19 09:30 (match 92c09c7a): "(bottom
    # Shock)" here, from a tie broken by list position, and the bottom step's
    # model followed it "consistent with my earlier keep decision".

    if keep_size == 7:
        next_bottom = max(0, (found.mulligans or 0) + 1 - max(0, found.free_mulligans))
        next_keep = max(0, len(cards) - next_bottom)
        if usable_lands <= 1:
            if usable_lands == 1 and not unplayable_lands:
                # Sol land + 0-mana fast mana (e.g. Ancient Tomb + Chrome Mox) producing >=3 mana
                # with castable early plays should not be auto-mulliganed as a 1-land hand.
                if total_mana >= 3 and early:
                    return None
                # Require a genuine Turn-1 creature face (exclude 2-MV Adventure creatures like Callous Sell-Sword // Burn Together).
                one_drop_creatures = [
                    c
                    for c in kept
                    if not c.is_land
                    and not c.starts_on_battlefield
                    and c.makes_carrier
                    and not c.one_drop_needs_carrier
                    and c.mana_value <= 1
                    and _cost_castable(c.mana_value, c.pips, mana_sources)
                ]
                one_drop_playable = [
                    c
                    for c in kept
                    if not c.is_land
                    and not c.starts_on_battlefield
                    and any(
                        mv <= 1 and _cost_castable(mv, pips, mana_sources)
                        for mv, pips in _card_cost_options(c)
                    )
                ]
                has_free_leyline = any(c.starts_on_battlefield for c in kept)
                non_leyline_spells = [c for c in kept if not c.is_land and not c.starts_on_battlefield]
                all_low_curve = bool(non_leyline_spells) and all(
                    c.mana_value <= 2 for c in non_leyline_spells
                )
                if (
                    one_drop_creatures
                    and all_low_curve
                    and ((has_free_leyline and len(one_drop_playable) >= 2) or len(one_drop_playable) >= 4)
                ):
                    return None
            if unplayable_lands:
                return (
                    "mulligan",
                    f"{usable_lands} playable standalone land(s) in 7 cards ({_names(unplayable_lands)} cannot stay on an empty board); a {next_keep}-card hand is better",
                )
            return "mulligan", f"{usable_lands} land(s) in 7 cards; a {next_keep}-card hand is better"
        if non_mdfc_lands >= 6:
            if found.land_heavy_deck:
                return (
                    None  # High-land combo/commander deck: let deck-aware LLM check commander colors/combo.
                )
            return "mulligan", f"{non_mdfc_lands} lands in 7 cards; a {next_keep}-card hand is better"
    if keep_size == 6 and (usable_lands == 0 or non_mdfc_lands == 7):
        if non_mdfc_lands == 7 and found.land_heavy_deck:
            return None
        if usable_lands == 0 and unplayable_lands:
            return (
                "mulligan",
                f"0 playable standalone lands in the 7 shown ({_names(unplayable_lands)} cannot stay on an empty board): unkeepable even at 6",
            )
        return "mulligan", f"{raw_lands if raw_lands == 7 else 0} lands in the 7 shown: unkeepable even at 6"

    has_early_carrier = any(card.makes_carrier for card in early)
    if keep_size in (7, None) and any(card.needs_carrier for card in kept) and not has_early_carrier:
        return None  # carrier-less auras/tricks on 7 need strategic LLM evaluation
    if keep_size == 6 and sum(card.needs_carrier for card in kept) >= 2 and not has_early_carrier:
        return None  # dependent payoffs need strategic evaluation, not a mana-only auto-keep
    if keep_size in (7, None):
        meaningful_early = [card for card in early if not card.is_reactive_permanent]
        early_mv2 = [
            card
            for card in meaningful_early
            if any(mv <= 2 and _cost_castable(mv, pips, kept_lands) for mv, pips in _card_cost_options(card))
        ]
        free_mulligan_available = keep_size == 7 and found.free_mulligans > max(0, found.mulligans or 0)
        if free_mulligan_available:
            # Brawl / free-mulligan opening 7: the first mulligan is free (new 7, bottom 0).
            # Never blindly auto-keep mediocre hands; auto-keep only clearly strong hands
            # with ramp or 2+ proactive early plays + strong color coverage, and defer
            # borderline hands to the deck-aware pivotal LLM.
            proactive_early = [
                card
                for card in meaningful_early
                if card.makes_carrier
                or (_is_permanent(card) and not card.needs_carrier and not card.is_reactive_permanent)
            ]
            ramp_early = [card for card in early if card.makes_mana_or_finds_land]
            ramp_mv2 = [
                card
                for card in ramp_early
                if any(
                    mv <= 2 and _cost_castable(mv, pips, kept_lands) for mv, pips in _card_cost_options(card)
                )
            ]
            spells_count = sum(not card.is_land for card in kept)
            strong_coverage = len(covered) >= min(3, spells_count)
            if (
                3 <= usable_lands <= 4
                and len(meaningful_early) >= 2
                and bool(early_mv2)
                and strong_coverage
                and (bool(ramp_early) or len(proactive_early) >= 2)
            ):
                return (
                    "keep",
                    f"{usable_lands} lands with strong early plays ({_names(meaningful_early)}) on free-mulligan 7, {where}",
                )
            if usable_lands == 2 and bool(ramp_mv2) and len(meaningful_early) >= 2 and strong_coverage:
                return (
                    "keep",
                    f"2 lands with ramp and early plays ({_names(meaningful_early)}) on free-mulligan 7, {where}",
                )
            return None

        # Standard 7-card hand (no free mulligan):
        # Stop auto-keeping 4-land flood hands (only 3 spells) and on-the-draw 3-landers
        # lacking a castable MV<=2 play — defer both to the pivotal LLM.
        if usable_lands == 3 and meaningful_early and len(covered) >= 2:
            if found.on_play is False and not early_mv2:
                return None
            return "keep", f"{usable_lands} lands with early plays ({_names(meaningful_early)}) on 7, {where}"
        if usable_lands == 2 and found.on_play is True and cheap:
            # Low-curve aggro/tempo 2-land hands on the play (e.g. 2 Mountains +
            # Hired Claw + Slickshot + burn): keep when we have >=2 castable
            # MV<=2 plays including >=1 proactive developing permanent/threat
            # and a low nonland curve (avg MV <= 2.5). Zero-creature aura/burn-
            # only hands and high-curve midrange hands still defer to the LLM.
            castable_play = [
                card
                for card in kept
                if not card.is_land
                and not card.imprint_fast_mana
                and (not card.needs_carrier or has_early_carrier)
                and castable_with(card, mana_sources)
            ]
            proactive_play_mv2 = [
                card
                for card in castable_play
                if card.mana_value <= 2
                and (
                    card.makes_carrier
                    or (
                        _is_permanent(card)
                        and not card.is_reactive_permanent
                        and ("equipment" not in card.type_line.lower() or has_early_carrier)
                    )
                )
            ]
            nonlands = [card for card in kept if not card.is_land and not card.starts_on_battlefield]
            avg_nonland_mv = (
                sum(float(card.mana_value) for card in nonlands) / len(nonlands) if nonlands else 99.0
            )
            castable_mv2_count = sum(1 for card in castable_play if card.mana_value <= 2)
            has_ramp_play = any(card.makes_mana_or_finds_land for card in castable_play) or (
                bool(fast_mana) and any(card.makes_carrier and card.mana_value <= 3 for card in castable_play)
            )
            if has_ramp_play and len(covered) >= 2:
                return "keep", f"2 lands on the play with mana ramp/fixing ({_names(castable_play[:3])})"
            if len(proactive_play_mv2) >= 1 and castable_mv2_count >= 2 and avg_nonland_mv <= 2.5:
                return (
                    "keep",
                    f"2 lands on the play with low-curve proactive plays ({_names(castable_play[:3])})",
                )
        if usable_lands == 2 and found.on_play is False and cheap:
            # Q1 2026-11-08/09 (matches b55e160b, a4ca1d46): reactive burn alone
            # stalls on two lands (logged keeps won 38% vs 60% for comparable
            # three-landers). Keep only hands that can develop: a spell that
            # makes mana or finds a land, or two cheap castable non-reactive
            # developing permanents/carriers (carrier-dependent auras excluded
            # unless an early carrier is present).
            castable = [
                card
                for card in kept
                if not card.is_land
                and not card.imprint_fast_mana
                and (not card.needs_carrier or has_early_carrier)
                and castable_with(card, mana_sources)
            ]
            if (
                any(card.makes_mana_or_finds_land for card in castable)
                or sum(
                    card.mana_value <= 2
                    and (card.makes_carrier or (_is_permanent(card) and not card.is_reactive_permanent))
                    for card in castable
                )
                >= 2
            ):
                return "keep", f"2 lands on the draw with cheap plays ({_names(cheap)})"
        return None
    if keep_size == 6:
        if 2 <= len(kept_lands) <= 4 and landish <= 4.5 and early:
            if any(card.needs_carrier for card in kept) and not has_early_carrier:
                proactive_early = [
                    card for card in early if not card.is_reactive_permanent and not card.needs_carrier
                ]
                if not proactive_early:
                    return None
            return (
                "keep",
                f"keeping 6 with {len(kept_lands)} lands and early plays ({_names(early)}); "
                "a random 5 is worse",
            )
        return None
    # keep_size == 5
    if usable_lands == 0:
        if unplayable_lands:
            return (
                "mulligan",
                f"0 playable standalone lands ({_names(unplayable_lands)} cannot stay on an empty board): unplayable even at 5",
            )
        return "mulligan", "0 lands: unplayable even at 5"
    if non_mdfc_lands >= 6:
        if found.land_heavy_deck:
            return None
        return "mulligan", f"{non_mdfc_lands} lands of 7: keeping 5 leaves at most one spell"
    if len(kept_lands) == 1 and not cheap:
        redraw = next((c for c in kept if _can_cycle_for_one(c, kept_lands)), None)
        if redraw:
            return (
                "keep",
                f"keeping 5 with one land {where}: cycle {redraw.name} for a draw toward a second land",
            )
        return "mulligan", f"1 land and no cheap plays among {_names(kept)}"
    return "keep", f"keeping 5 with {len(kept_lands)} land(s); a random 4 is worse"


def mulligan_fallback_choice(found: MulliganSituation) -> tuple[str, str]:
    """Fallback keep/mulligan verdict when ``mulligan_verdict`` left it to the model and the model failed."""
    if found.keep_size == 7 and len(found.cards) == 7:
        kept, _bottom = best_keep(found.cards, 7)
        kept_lands = _usable_opening_lands(kept)
        early, _cheap, covered = _plays(kept)
        has_basic_fetch = any(land.fetches_basic for land in kept_lands)
        has_affordable_landcycler = any(
            card.landcycling is not None and card.landcycling <= len(kept_lands)
            for card in kept
            if not card.is_land
        )
        if not kept_lands or (
            not found.land_heavy_deck
            and not early
            and len(covered) <= 1
            and not has_affordable_landcycler
            and not has_basic_fetch
        ):
            return "mulligan", "no early plays or color coverage in 7 cards; a 6-card hand is better"
    elif found.keep_size == 6 and len(found.cards) == 7:
        kept, _bottom = best_keep(found.cards, 6)
        kept_lands = _usable_opening_lands(kept)
        if not kept_lands:
            return "mulligan", "0 lands in 6 cards; a 5-card hand is better"
        if len(kept_lands) == 1:
            has_one_drop = any(
                not card.is_land
                and not card.needs_carrier
                and not card.one_drop_needs_carrier
                and castable_with(card, kept_lands)
                for card in kept
            )
            has_basic_fetch = any(land.fetches_basic for land in kept_lands)
            has_affordable_landcycler = any(
                card.landcycling is not None and card.landcycling <= 1 for card in kept if not card.is_land
            )
            if not has_one_drop and not has_basic_fetch and not has_affordable_landcycler:
                return "mulligan", "1 land with no castable 1-drop in 6 cards; a 5-card hand is better"
    return "keep", "fallback keep"


def _earliest_cast_turn(mana_value: int, lands: list[HandCard], fast_mana: list[HandCard]) -> int:
    """Earliest turn ``mana_value`` is reachable using ``lands`` (1 drop/turn) + 0-mana ``fast_mana``."""
    fast_total = sum(max(1, int(getattr(src, "mana_amount", 1))) for src in fast_mana)
    if mana_value <= fast_total:
        return 1
    needed = mana_value - fast_total
    amounts = sorted((max(1, int(getattr(land, "mana_amount", 1))) for land in lands), reverse=True)
    acc = 0
    for idx, amt in enumerate(amounts, start=1):
        acc += amt
        if acc >= needed:
            return idx
    return max(1, mana_value)


def _turn_note(card: HandCard, lands: list[HandCard], fast_mana: list[HandCard] | None = None) -> str:
    if card.starts_on_battlefield:
        return "free pre-game placement on the battlefield from opening hand (0 mana)"
    fast_list = list(fast_mana or ())
    mana_sources = list(lands) + fast_list
    total_mana = sum(max(1, int(getattr(src, "mana_amount", 1))) for src in mana_sources)
    if castable_with(card, mana_sources):
        turn = _earliest_cast_turn(card.mana_value, lands, fast_list)
        if fast_list and (
            not castable_with(card, lands) or turn < _earliest_cast_turn(card.mana_value, lands, [])
        ):
            return f"castable turn {turn} with these lands and fast mana"
        return f"castable turn {turn} with these lands"
    if not colors_reachable(card, mana_sources):
        sources = (
            frozenset().union(*(_mulligan_produces(land) for land in mana_sources))
            if mana_sources
            else frozenset()
        )
        missing = sorted(
            {color for _mv, opt_pips in _card_cost_options(card) for pip in opt_pips for color in pip}
            - sources
        )
        if any(land.fetch_targets is not None for land in lands):
            return "no verified opening route to " + "/".join(missing)
        return "needs " + "/".join(missing) + " mana this hand cannot make yet"
    if any(land.fetch_targets is not None for land in lands) and card.mana_value <= total_mana:
        return "no verified payment with distinct available land sources"
    if not any(_pip_matching(opt_pips, mana_sources) for _mv, opt_pips in _card_cost_options(card)):
        return "needs more sources of its color than this hand has"
    return f"needs {max(1, card.mana_value - total_mana)} more land(s)"


def _cached_playbook_present(state: dict, coach=None, playbook_fn=None) -> bool:
    """True when a strategic playbook is already available for this deck.

    The playbook supersedes the static deck profile, so the profile's keep
    guide is only seeded before the first playbook arrives (playbook wins).

    Availability mirrors what the coach actually serves, not just the
    disposable on-disk cache file: a playbook the coach still holds in
    memory (or a live playbook source provides) stays valid after the cache
    file is cleared, and an unreadable cache file must not mask the profile.
    Without a coach or playbook source, fall back to the on-disk cache path.
    """
    try:
        if playbook_fn is not None:
            return playbook_fn() is not None
        from arenamcp.deck_strategy import deck_identity

        identity = deck_identity(state)
        if coach is not None and callable(getattr(coach, "_cached_playbook", None)):
            return coach._cached_playbook(identity, state) is not None
        from arenamcp.coach import CoachEngine

        path = CoachEngine._playbook_cache_path(identity)
        return bool(path and path.exists())
    except Exception:  # the guide is advisory
        return False


def _deck_keep_guide(state: dict, coach=None, playbook_fn=None) -> list[str]:
    """The deck profile's keep criteria, when the deck list can be profiled.

    Suppressed once a playbook is available for the deck: the playbook's own
    guidance wins and the static profile must not contradict it.

    Deferred import: deck_profile imports this module's helpers, so the
    dependency is resolved at call time to keep module load acyclic.
    """
    if _cached_playbook_present(state, coach=coach, playbook_fn=playbook_fn):
        return []
    try:
        from arenamcp.deck_profile import profile_for_state

        profile = profile_for_state(state)
    except Exception as error:  # the guide is advisory
        logging.getLogger(__name__).debug("deck keep guide unavailable: %s", error)
        return []
    if profile is None:
        return []
    return profile.keep_criteria_lines()


def describe(
    state: dict,
    mulligans: int | None = None,
    coach=None,
    playbook_fn=None,
) -> list[str]:
    """Prompt lines: hand size consequences, play/draw, and per-card castability.

    ``coach``/``playbook_fn`` let the caller declare where a saved playbook
    lives, so the static profile keep guide yields to it (playbook wins).
    """
    found = situation(state, mulligans)
    if not found.cards:
        return ["Waiting for hand..."]
    n = found.mulligans
    lines = []
    if n is None:
        lines.append(
            "MULLIGAN STATUS: London mulligan; mulligans taken this game unknown (if this is your first "
            "look, KEEP keeps all 7). Each mulligan bottoms one more card."
        )
    else:
        bottom = found.bottom_count or 0
        keep_size = max(0, len(found.cards) - bottom)
        next_bottom = max(0, n + 1 - max(0, found.free_mulligans))
        next_keep = max(0, len(found.cards) - next_bottom)
        free_note = f" ({found.free_mulligans} free)" if found.free_mulligans > 0 else ""
        lines.append(
            f"MULLIGAN STATUS: London mulligan; mulligans taken this game: {n}{free_note}. "
            f"KEEP → you keep {keep_size} of these {len(found.cards)}"
            + (f" and bottom {bottom}" if bottom else "")
            + f". MULLIGAN → you will see a new 7, keep {next_keep}"
            + (f" and bottom {next_bottom}." if next_bottom else " (free mulligan, bottom 0).")
        )
    lines.append(
        "You are "
        + {
            True: "ON THE PLAY (no draw on turn 1)",
            False: "ON THE DRAW (extra card turn 1)",
            None: "play/draw unknown",
        }[found.on_play]
        + "."
    )
    lands = [card for card in found.cards if card.is_land]
    usable_lands = _usable_opening_lands(found.cards)
    usable_ids = {id(card) for card in usable_lands}
    unplayable_lands = [card for card in lands if id(card) not in usable_ids]
    fast_mana = _fast_mana_sources(found.cards)
    mana_sources = usable_lands + fast_mana
    sources = sorted({color for src in mana_sources for color in src.produces}, key=COLORS.find)
    cyclers = [card for card in found.cards if card.landcycling is not None]
    mdfc_lands = [card for card in lands if card.is_mdfc_land]
    sol_lands = [card for card in usable_lands if card.mana_amount > 1]
    hand_extras = []
    if mdfc_lands:
        hand_extras.append(f"{len(mdfc_lands)} MDFC land-face")
    if sol_lands:
        hand_extras.append(f"{len(sol_lands)} two-mana land(s)")
    if fast_mana:
        hand_extras.append(f"+{len(fast_mana)} fast-mana source(s)")
    extra_summary = f"; {', '.join(hand_extras)}" if hand_extras else ""
    lines.append(
        f"HAND: {len(lands)} lands (colors: {', '.join(sources) or 'none'}{extra_summary}), "
        f"{len(found.cards) - len(lands)} spells; land-ish total {len(lands) + 0.5 * len(cyclers):g} "
        "(each landcycling card counts as half a land)."
    )
    if unplayable_lands:
        lines.append(
            f"ETB-SACRIFICE LANDS: {_names(unplayable_lands)} sacrifice themselves on entry unless enabled "
            f"and cannot stay on an empty board ({len(usable_lands)} playable standalone land(s))."
        )
    if found.land_heavy_deck:
        lines.append(
            f"LAND-HEAVY DECK (~{found.deck_land_fraction:.0%} lands in library): do NOT mulligan solely "
            "for high land count — evaluate whether this hand produces the colors/pieces needed to cast your "
            "commander and execute the deck playbook."
        )
        try:
            from arenamcp.board_model import our_commanders

            for cmd in our_commanders(state):
                cmd_hc = hand_card(cmd.card)
                if not cmd_hc.pips:
                    continue
                if castable_with(cmd_hc, usable_lands):
                    lines.append(
                        f"COMMANDER MANA: {cmd.name} ({cmd.cost}) — all required colors COVERED by this hand "
                        f"({', '.join(sources)}). Preserve at least one source of each color if bottoming."
                    )
                else:
                    src_set = (
                        frozenset().union(*(_mulligan_produces(land) for land in usable_lands))
                        if usable_lands
                        else frozenset()
                    )
                    missing_pips: list[str] = []
                    for _mv, opt_pips in _card_cost_options(cmd_hc):
                        unsat = [
                            "/".join(sorted(pip, key=COLORS.find)) for pip in opt_pips if not (pip & src_set)
                        ]
                        if not missing_pips or len(unsat) < len(missing_pips):
                            missing_pips = unsat
                    dedup_missing = list(dict.fromkeys(missing_pips))
                    if dedup_missing:
                        reason = ", ".join(dedup_missing)
                    elif len(usable_lands) < max(1, cmd_hc.mana_value):
                        reason = "enough lands"
                    else:
                        reason = "enough color sources"
                    lines.append(
                        f"COMMANDER MANA: {cmd.name} ({cmd.cost}) — NOT castable from this hand "
                        f"(missing {reason})."
                    )
        except Exception:
            pass
    # Exact hypergeometric draw odds (remaining library) + optional Mulligan EV.
    try:
        import math

        from arenamcp.coaching_hooks import get_value_model_provider

        def _hypergeom_at_least_one(pop: int, successes: int, draws: int) -> float:
            if pop <= 0 or successes <= 0 or draws <= 0:
                return 0.0
            if successes >= pop or draws > pop - successes:
                return 1.0
            return 1.0 - math.comb(pop - successes, draws) / math.comb(pop, draws)

        deck_cards = state.get("deck_cards") if isinstance(state.get("deck_cards"), list) else None
        zones_dict = state.get("zones") if isinstance(state.get("zones"), dict) else {}
        lib_raw = zones_dict.get("library_count")
        if deck_cards and len(deck_cards) >= 35:
            deck_size_total = len(deck_cards)
        elif isinstance(lib_raw, int) and lib_raw >= 25:
            deck_size_total = lib_raw + len(found.cards)
        else:
            deck_size_total = 100 if found.free_mulligans > 0 else 60
        rem_lib = max(1, deck_size_total - len(found.cards))
        draws_by_t3 = 3 if found.on_play is False else 2
        est_deck_lands = None
        if deck_cards and len(deck_cards) >= 35:
            dict_cards = [c for c in deck_cards if isinstance(c, dict)]
            if len(dict_cards) >= 35:
                land_cnt = sum(1 for c in dict_cards if _is_front_face_land_meta(c))
                if land_cnt > 0:
                    est_deck_lands = land_cnt
            else:
                # Live state["deck_cards"] stores int grp_ids resolved via state["deck_catalog"].
                frac = _deck_land_fraction(
                    state, [c for c in (state.get("hand") or []) if isinstance(c, dict)]
                )
                if frac > 0.0:
                    est_deck_lands = round(frac * len(deck_cards))
        if est_deck_lands is None:
            if deck_size_total >= 90:
                est_deck_lands = 40
            elif deck_size_total <= 45:
                est_deck_lands = 17
            else:
                est_deck_lands = 23
        rem_lands = max(0, est_deck_lands - len(lands))
        if len(lands) <= 3:
            p_land = _hypergeom_at_least_one(rem_lib, rem_lands, draws_by_t3)
            lines.append(
                f"DRAW ODDS (est. {rem_lib} left, {draws_by_t3} draws by T3): "
                f"P(next land by T3) ≈ {p_land:.0%}."
            )
        vm_provider = get_value_model_provider()
        vm = vm_provider() if vm_provider is not None else None
        if vm is not None:
            raw_hand = [c for c in (state.get("hand") or []) if isinstance(c, dict)]
            if raw_hand:
                ev = vm.predict_mulligan_ev(
                    raw_hand,
                    mulligan_count=int(found.mulligans or 0),
                    keep_size=max(1, len(found.cards) - int(found.bottom_count or 0)),
                    on_play=found.on_play,
                    is_brawl=(found.free_mulligans > 0),
                )
                if ev is not None:
                    lines.append(
                        f"FLEET MULLIGAN EV: calibrated fleet keep win-probability ≈ {ev:.0%} "
                        "(compare against a random hand with one fewer card)."
                    )
    except Exception:
        pass
    lines.extend(_deck_keep_guide(state, coach=coach, playbook_fn=playbook_fn))
    early, _, _ = _plays(found.cards)
    dependent = [c for c in found.cards if c.needs_carrier]
    if dependent and not any(c.makes_carrier for c in early):
        lines.append(
            f"No early carrier in this hand for {_names(dependent)}. Compare a mulligan with its independent plays and any available commander."
        )
    for card in found.cards:
        if card.fetch_targets is not None:
            routes = []
            for t in card.fetch_targets:
                entry = {0: "untapped", 2: "tapped or pay 2 more life for untapped", None: "tapped"}[
                    t.entry_life
                ]
                routes.append(
                    f"{t.name} ({'/'.join(sorted(t.colors, key=COLORS.find))}, {t.count} in library, {entry})"
                )
            lines.append(
                f"  - {card.name}: pay 1 life to fetch; verified choices: "
                + (", ".join(routes) or "none verified")
                + ". Each physical target can be fetched only once."
            )
            continue
        if card.is_land:
            extra = (
                f" [ETB sacrifice unless {card.etb_sac_requirement.replace('_', ' ')}]"
                if card.etb_sac_requirement
                else ""
            )
            if card.produces:
                taps_str = "/".join(sorted(card.produces, key=COLORS.find))
            elif card.produces_colorless:
                taps_str = "{C}" * card.mana_amount
            else:
                taps_str = "?"
            mana_note = f" ({card.mana_amount} mana)" if card.mana_amount > 1 else ""
            if card.is_mdfc_land:
                face_label = f"{card.name} // {card.mdfc_land_name}" if card.mdfc_land_name else card.name
                lines.append(
                    f"  - {face_label}: MDFC land/spell ({card.mana_cost or '(no cost)'}), "
                    f"land face taps for {taps_str}{mana_note}{extra}"
                )
            else:
                lines.append(f"  - {card.name}: land, taps for {taps_str}{mana_note}{extra}")
            continue
        tags = []
        if card.imprint_fast_mana and fast_mana:
            fm_colors = "/".join(sorted({c for fm in fast_mana for c in fm.produces}, key=COLORS.find))
            tags.append(f"0-mana fast mana: taps for {fm_colors} by imprinting a colored card")
        if card.instant_speed:
            tags.append("instant speed")
        if card.instant_speed and card.mana_value <= 2 and not card.needs_carrier:
            tags.append("cheap interaction")
        if card.landcycling is not None:
            tags.append(
                f"landcycling {{{card.landcycling}}}: fetches a land once you have {card.landcycling} mana"
            )
        if card.cycling_cost:
            tags.append(f"Cycling {card.cycling_cost}: draw a card, no guaranteed land")
        if card.rarity in ("rare", "mythic"):
            tags.append(card.rarity)
        lines.append(
            f"  - {card.name} {card.mana_cost or '(no cost)'}: {card.type_line or 'spell'}, "
            f"mana value {card.mana_value}, {_turn_note(card, usable_lands, fast_mana)}"
            + (f" [{'; '.join(tags)}]" if tags else "")
        )
    if found.bottom_count:
        kept, bottom = best_keep(found.cards, max(0, len(found.cards) - found.bottom_count))
        lines.append(
            f"If you keep: best {len(kept)} by lands and curve keeps {_names(kept)}; bottom {_names(bottom)}."
        )
    return lines


def laelia_bottom_choice(state: dict, instance_ids: list[int], count: int, offered_names=None) -> list[int]:
    if not 0 < count < len(instance_ids):
        return []
    hand = state.get("hand") or []
    names = {card.get("instance_id"): card.get("name") for card in hand}
    names.update({iid: name for iid, name in (offered_names or {}).items() if name})
    if not _laelia_enabler(state, hand):
        from arenamcp.laelia_strategy import is_laelia_list

        if not is_laelia_list(state):
            return []
        # Every non-Mountain card in this exact starting library is an enabler.
        # Unknown or incomplete group data cannot prove a payoff.
        if not any(names.get(i) in _LAELIA_PAYOFF_NAMES for i in instance_ids):
            return []
    eligible = [i for i in instance_ids if names.get(i) == "Mountain"]
    return eligible[-count:] if len(eligible) - count >= 2 else []


def bottom_choice(state: dict, instance_ids: list[int], count: int) -> list[int]:
    """Instance ids to bottom: keep lands toward 2-3, cheap plays and rares; bottom the expensive."""
    by_id = {
        int(card.get("instance_id") or 0): card for card in state.get("hand") or [] if isinstance(card, dict)
    }
    priced = {c.instance_id: c for c in _opening_cards(state, list(by_id.values()))}
    cards = [priced.get(i) for i in instance_ids]
    if any(card is None for card in cards) or not 0 < count < len(cards):
        return []
    protected = laelia_bottom_choice(state, instance_ids, count)
    if protected:
        return protected
    kept, bottom = best_keep(cards, len(cards) - count)
    return [card.instance_id for card in bottom]


# Subsets tried when choosing several cards to lose at once (C(10, 3) = 120).
_MAX_LOSS_SUBSETS = 2000


def hand_loss_choice(state: dict, instance_ids: list[int], count: int) -> list[int]:
    """Which ``count`` of these hand cards to give up mid-game (discard, exile, put on the bottom).

    The bottoming score (``hand_score``) of what we keep, counted with our
    lands in play: an extra land beyond what the hand can use goes first, a
    land we still need stays. Ties give up a second copy before a card's last
    one, then the weaker role (``_role_value``), then the costlier card.
    Instance ids, [] when a card is unknown or the count does not fit.

    Ledger #79 (match 772233af, 2026-10-19 11:35:23): Unscrupulous Agent made
    us exile a card from Hazard, Strike, Hazard, Mountain, Shock, Effigy with
    one land in play; the model exiled Shock, the second Hazard was the card
    to lose.
    """
    hand_dicts = [card for card in state.get("hand") or [] if isinstance(card, dict)]
    by_id = {int(card.get("instance_id") or 0): card for card in hand_dicts}
    wanted = list(dict.fromkeys(int(i) for i in instance_ids))
    if not wanted or any(i not in by_id for i in wanted) or not 0 < count <= len(wanted):
        return []
    if count == len(wanted):
        return wanted
    hand = [hand_card(card) for card in hand_dicts]
    seat = local_seat(state)
    in_play = [
        hand_card(card)
        for card in state.get("battlefield") or []
        if isinstance(card, dict) and (card.get("controller_seat_id") or card.get("owner_seat_id")) == seat
    ]
    lands_in_play = [card for card in in_play if card.is_land]
    options = [card for card in hand if card.instance_id in set(wanted)]
    subsets = list(combinations(range(len(options)), count))
    if len(subsets) > _MAX_LOSS_SUBSETS:
        return []
    best_key, best = None, None
    for gone in subsets:
        lost = {options[i].instance_id for i in gone}
        kept = [card for card in hand if card.instance_id not in lost]
        key = (
            round(hand_score(kept + lands_in_play, opening_hand=False), 6),
            len({card.name for card in kept}),
            sum(card.role for card in kept),
            -sum(card.mana_value for card in kept),
            [-i for i in range(len(options)) if i not in gone],
        )
        if best_key is None or key > best_key:
            best_key, best = key, gone
    return [options[i].instance_id for i in best or ()]


def kept_score(state: dict, instance_ids: list[int], bottomed: list[int]) -> float | None:
    by_id = {
        int(card.get("instance_id") or 0): card for card in state.get("hand") or [] if isinstance(card, dict)
    }
    if any(i not in by_id for i in instance_ids):
        return None
    priced = {c.instance_id: c for c in _opening_cards(state, list(by_id.values()))}
    all_cards = [priced[i] for i in instance_ids]
    kept = [priced[i] for i in instance_ids if i not in set(bottomed)]
    kept = opening_fetches.after_bottom(kept, set(bottomed))
    if len(kept) == 5 and len(all_cards) == 7:
        lands = _usable_opening_lands(kept)
        # Do not let a near-tie bottom remove the redraw that justified keeping five.
        if (
            len(lands) == 1
            and any(_can_cycle_for_one(priced[i], lands) for i in bottomed if i in priced)
            and not any(_can_cycle_for_one(card, lands) for card in kept)
            and not _plays(kept)[1]
        ):
            return None
    return hand_score(kept, _keep_land_values(len(kept), all_cards))


def kept_land_count(state: dict, instance_ids: list[int], bottomed: list[int]) -> int:
    by_id = {
        int(card.get("instance_id") or 0): card for card in state.get("hand") or [] if isinstance(card, dict)
    }
    return sum(hand_card(by_id[i]).is_land for i in instance_ids if i in by_id and i not in set(bottomed))


def card_names(state: dict, instance_ids: list[int]) -> str:
    by_id = {
        int(card.get("instance_id") or 0): card for card in state.get("hand") or [] if isinstance(card, dict)
    }
    return ", ".join(str(by_id.get(i, {}).get("name") or i) for i in instance_ids) or "none"


_BOTTOM_CLAUSE_SPLIT_RE = re.compile(
    r"[.;!\n]+"
    r"|,\s*(?=(?:not|never|don't|do\s+not|can't|cannot|rather\s+than|instead\s+of|but|and|while|since|because|so|"
    r"although|though|even\s+though|keep(?:ing)?|bottom(?:ing)?|put(?:ting)?|send(?:ing)?|"
    r"tuck(?:ing)?|protect(?:ing)?|preserv(?:e|ing))\b)"
    r"|\b(?:but|while|whereas|since|because|even\s+though|although|though)\b"
    r"|\band\s+(?=(?:keep(?:ing)?|bottom(?:ing)?|put(?:ting)?|send(?:ing)?|tuck(?:ing)?|"
    r"protect(?:ing)?|preserv(?:e|ing)|don't|do\s+not|never|not)\b)"
    r"|\bso\s+(?=(?:bottom(?:ing)?|put(?:ting)?|send(?:ing)?|tuck(?:ing)?|keep(?:ing)?|we|i|you)\b)",
    re.IGNORECASE,
)

_BOTTOM_NEGATION_RE = re.compile(
    r"\b(?:not|never|no|don't|do\s+not|didn't|did\s+not|doesn't|does\s+not|"
    r"can't|cannot|couldn't|could\s+not|shouldn't|should\s+not|wouldn't|would\s+not|"
    r"won't|will\s+not|avoid(?:ing)?|refus(?:e|ing)|without|instead\s+of|rather\s+than|nor|neither)\b",
    re.IGNORECASE,
)

_BOTTOM_DELIBERATION_RE = re.compile(
    r"\b(?:could|might|may|whether|either|between|versus|vs\.?)\b",
    re.IGNORECASE,
)

_PROTECTION_TEXT_RE = re.compile(
    r"\b(?:hexproof|indestructible|shroud|ward|protection\s+from|phases?\s+out)\b"
    r"|can't\s+be\s+the\s+target"
    r"|prevent\s+all\s+damage\s+that\s+would\s+be\s+dealt\s+to",
    re.IGNORECASE,
)

_BOTTOM_DET_PREFIX = (
    r"(?:(?:the|a|an|one|our|this|that|extra|spare|redundant|excess|second|duplicate|other)\s+){0,3}"
    r"(?:copy\s+of\s+)?"
)

_BOTTOM_VERB_RE = re.compile(
    r"\b(?:bottom(?:ing|ed)?|tuck(?:ing|ed)?)\b"
    r"|\b(?:put(?:ting)?|send(?:ing)?|sent|ship(?:ping)?|shipped|plac(?:e|ing)|placed|mov(?:e|ing)|moved)\b"
    r"[^.;\n]*\b(?:on|onto|to)\s+(?:the\s+)?bottom\b",
    re.IGNORECASE,
)


def _normalize_reasoning_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("’", "'").replace("“", '"').replace("”", '"')).strip()


def _safe_int_id(value: Any) -> int:
    try:
        return int(value) if value is not None else 0
    except (TypeError, ValueError):
        return 0


def _build_bottom_option_map(decision: Any, state: dict) -> dict[str, tuple[str, dict[str, Any]]]:
    """Map ``grp:<iid>`` option IDs to ``(card_name, merged_card_dict)``."""
    hand_by_id: dict[int, dict[str, Any]] = {}
    for zone_cards in (state.get("hand") or (), (state.get("zones") or {}).get("my_hand") or ()):
        for card in zone_cards:
            if isinstance(card, dict):
                iid = _safe_int_id(card.get("instance_id"))
                if iid and iid not in hand_by_id:
                    hand_by_id[iid] = card

    catalog = state.get("deck_catalog") if isinstance(state.get("deck_catalog"), dict) else {}
    catalog_by_name: dict[str, dict[str, Any]] = {}
    for entry in catalog.values():
        if isinstance(entry, dict):
            ename = str(entry.get("name") or "").strip().lower()
            if ename and ename not in catalog_by_name:
                catalog_by_name[ename] = entry

    loaded_db = None
    try:
        from arenamcp import card_db

        loaded_db = card_db._card_db
    except Exception:
        loaded_db = None

    option_map: dict[str, tuple[str, dict[str, Any]]] = {}
    for option in getattr(decision, "options", None) or ():
        oid = str(getattr(option, "option_id", "") or "")
        if not oid:
            continue
        meta = getattr(option, "meta", None) or {}
        iid = _safe_int_id(meta.get("instance_id"))
        if not iid and oid.startswith("grp:") and oid[4:].isdigit():
            iid = int(oid[4:])
        hand_entry = hand_by_id.get(iid) if iid else None
        label_name = str(getattr(option, "label", "") or "").removeprefix("Bottom ").strip()
        if label_name.startswith("card #"):
            label_name = ""
        card_name = (
            str(meta.get("card_name") or "").strip()
            or label_name
            or str((hand_entry or {}).get("name") or "").strip()
        )

        card_dict: dict[str, Any] = {}
        grp_id = (hand_entry or {}).get("grp_id") or meta.get("grp_id")
        cat_entry = (catalog.get(grp_id) or catalog.get(str(grp_id))) if grp_id is not None else None
        if not isinstance(cat_entry, dict) and card_name:
            cat_entry = catalog_by_name.get(card_name.lower())
        if isinstance(cat_entry, dict):
            for key, val in cat_entry.items():
                if val not in (None, "", [], {}):
                    card_dict[key] = val
        if isinstance(hand_entry, dict):
            for key, val in hand_entry.items():
                if val not in (None, "", [], {}) or key not in card_dict:
                    card_dict[key] = val
        if card_name and not card_dict.get("name"):
            card_dict["name"] = card_name
        if not card_name:
            card_name = str(card_dict.get("name") or "").strip()

        if loaded_db is not None and (not card_dict.get("oracle_text") or not card_dict.get("type_line")):
            try:
                info = None
                if grp_id:
                    info = loaded_db.get_card_by_arena_id(int(grp_id))
                if info is None and card_name:
                    info = loaded_db.get_card_by_name(card_name)
                if info is not None:
                    if not card_dict.get("type_line") and getattr(info, "type_line", ""):
                        card_dict["type_line"] = info.type_line
                    if not card_dict.get("oracle_text") and getattr(info, "oracle_text", ""):
                        card_dict["oracle_text"] = info.oracle_text
            except Exception:
                pass

        option_map[oid] = (card_name, card_dict)
    return option_map


def _split_reasoning_clauses(norm_reasoning: str) -> list[str]:
    """Split normalized reasoning into declarative sub-clauses, skipping questions."""
    clauses: list[str] = []
    for sentence in re.split(r"(?<=[.?!;\n])\s*", norm_reasoning):
        sentence = sentence.strip()
        if not sentence or sentence.endswith("?"):
            continue
        for part in _BOTTOM_CLAUSE_SPLIT_RE.split(sentence):
            cleaned = part.strip(" ,;:\t")
            if cleaned:
                clauses.append(cleaned)
    return clauses


def _is_protection_spell(card_dict: dict[str, Any]) -> bool:
    types = " ".join(
        [str(card_dict.get("type_line") or ""), *(str(t) for t in (card_dict.get("card_types") or ()))]
    ).lower()
    text = _clean(str(card_dict.get("oracle_text") or ""))
    flash = "flash" in (card_dict.get("keywords") or ()) or bool(re.search(r"(?mi)^\s*flash\b", text))
    if "instant" not in types and not flash and "sorcery" not in types:
        return False
    return bool(_PROTECTION_TEXT_RE.search(text))


def _is_pump_or_trick_spell(card_dict: dict[str, Any]) -> bool:
    types = " ".join(
        [str(card_dict.get("type_line") or ""), *(str(t) for t in (card_dict.get("card_types") or ()))]
    ).lower()
    text = _clean(str(card_dict.get("oracle_text") or ""))
    flash = "flash" in (card_dict.get("keywords") or ()) or bool(re.search(r"(?mi)^\s*flash\b", text))
    if "instant" not in types and not flash:
        return False
    return bool(_PROTECTION_TEXT_RE.search(text) or _PUMP_TRICK_RE.search(text))


def _is_land_card(card_dict: dict[str, Any]) -> bool:
    if not card_dict:
        return False
    return hand_card(card_dict).is_land


def _extract_positive_bottom_names(
    clauses: list[str], alias_to_canonical: dict[str, str], name_union_pat: str
) -> list[str]:
    """Return ordered unique canonical lowercased card names explicitly chosen to bottom."""
    if not name_union_pat:
        return []
    direct_re = re.compile(
        r"\b(?:bottom(?:ing|ed)?|tuck(?:ing|ed)?)\s+"
        + _BOTTOM_DET_PREFIX
        + r"(?P<card>"
        + name_union_pat
        + r")",
        re.IGNORECASE,
    )
    put_prefix_re = re.compile(
        r"\b(?:put(?:ting)?|send(?:ing)?|sent|ship(?:ping)?|shipped|plac(?:e|ing)|placed|mov(?:e|ing)|moved)\s+"
        + _BOTTOM_DET_PREFIX
        + r"(?P<card>"
        + name_union_pat
        + r")\s+(?:on|onto|to)\s+(?:the\s+)?bottom\b",
        re.IGNORECASE,
    )
    put_after_re = re.compile(
        r"\b(?:put(?:ting)?|send(?:ing)?|sent|ship(?:ping)?|shipped)\s+"
        r"(?:on|onto|to)\s+(?:the\s+)?bottom\s+" + _BOTTOM_DET_PREFIX + r"(?P<card>" + name_union_pat + r")",
        re.IGNORECASE,
    )
    goes_re = re.compile(
        r"(?P<card>"
        + name_union_pat
        + r")\s+(?:goes|going|is\s+going)\s+(?:on|onto|to)\s+(?:the\s+)?bottom\b",
        re.IGNORECASE,
    )

    found: list[str] = []
    for clause in clauses:
        for pat in (direct_re, put_prefix_re, put_after_re, goes_re):
            for match in pat.finditer(clause):
                prefix = clause[: match.start()]
                if _BOTTOM_NEGATION_RE.search(prefix) or _BOTTOM_DELIBERATION_RE.search(prefix):
                    continue
                suffix = clause[match.end() :]
                if re.match(r"^\s+or\b", suffix, re.IGNORECASE):
                    continue
                if re.search(r"\bor\s+(?:the\s+|a\s+)?$", clause[: match.start("card")], re.IGNORECASE):
                    continue
                matched_alias = _normalize_reasoning_text(match.group("card")).lower()
                canonical = alias_to_canonical.get(matched_alias)
                if canonical and canonical not in found:
                    found.append(canonical)
    return found


def _protects_chosen_card(clauses: list[str], chosen_patterns: list[str]) -> bool:
    """True when a non-negated clause explicitly keeps, protects, or praises ``chosen`` as key/wincon."""
    if not chosen_patterns:
        return False
    chosen_alt = "|".join(chosen_patterns)
    keep_re = re.compile(
        r"\bkeep(?:ing)?\b"
        r"(?!\s+(?:5|6|7|four|five|six|seven)\b)"
        r"(?:(?!(?:\bnot\b|\bnever\b|\bdon't\b|\bdo\s+not\b|\bbottom|\btuck|\bmulligan)).)*?"
        r"(?:" + chosen_alt + r")",
        re.IGNORECASE,
    )
    noun_keep_prefix_re = re.compile(r"\b(?:a|an|the|this|that|our|my|your)\s+$", re.IGNORECASE)
    protect_re = re.compile(
        r"\b(?:preserve|preserving|protect|protecting)\b"
        r"(?:(?!(?:\bnot\b|\bnever\b|\bdon't\b|\bdo\s+not\b|\bbottom|\btuck)).)*?"
        r"(?:" + chosen_alt + r")",
        re.IGNORECASE,
    )
    wincon_re = re.compile(
        r"(?:" + chosen_alt + r")\s+(?:is|remains|acts\s+as|serves\s+as)\s+"
        r"(?:a\s+|an\s+|the\s+|our\s+)?"
        r"(?:(?:key|main|primary|core|essential|critical|only|important|best)\s+)*"
        r"(?:wincon|win[\s-]?condition|combo\s+piece|finisher|payoff)\b",
        re.IGNORECASE,
    )
    for clause in clauses:
        for pat in (keep_re, protect_re, wincon_re):
            for match in pat.finditer(clause):
                prefix = clause[: match.start()]
                if pat is keep_re and noun_keep_prefix_re.search(prefix):
                    continue
                if not _BOTTOM_NEGATION_RE.search(prefix):
                    return True
    return False


def _match_category_bottom_target(
    clauses: list[str],
    option_map: dict[str, tuple[str, dict[str, Any]]],
    chosen_oid: str,
    chosen_name: str,
    state: dict,
) -> tuple[str, str] | None:
    """Resolve an explicit category bottom phrase (protection/land/duplicate) to a single option."""
    chosen_lower = _normalize_reasoning_text(chosen_name).lower()
    non_chosen = [
        (oid, name, card_dict)
        for oid, (name, card_dict) in option_map.items()
        if oid != chosen_oid and _normalize_reasoning_text(name).lower() != chosen_lower
    ]
    if not non_chosen:
        return None

    name_counts = Counter(_normalize_reasoning_text(name).lower() for name, _ in option_map.values() if name)

    for clause in clauses:
        bottom_match = _BOTTOM_VERB_RE.search(clause)
        if not bottom_match or _BOTTOM_NEGATION_RE.search(clause[: bottom_match.start()]):
            continue

        # 1) Protection / hexproof / indestructible / ward / trick / pump spell
        prot_kw = re.search(
            r"\b(protection|hexproof|indestructible|ward|trick|pump)\b", clause, re.IGNORECASE
        )
        if prot_kw:
            kw = prot_kw.group(1).lower()
            if kw in ("protection", "hexproof", "indestructible", "ward"):
                matches = [(oid, name) for oid, name, cdict in non_chosen if _is_protection_spell(cdict)]
            else:
                matches = [(oid, name) for oid, name, cdict in non_chosen if _is_pump_or_trick_spell(cdict)]
            distinct = {_normalize_reasoning_text(name).lower() for _, name in matches}
            if len(distinct) == 1:
                oid, name = matches[0]
                return oid, f"Reasoning explicitly protects/keeps {chosen_name} and chooses to bottom {name}."

        # 2) Extra / excess / spare / redundant land (or named basic)
        land_kw = re.search(
            r"\b(?:extra|excess|spare|redundant)\s+(land|forest|island|swamp|mountain|plains)\b",
            clause,
            re.IGNORECASE,
        )
        if land_kw:
            kind = land_kw.group(1).lower()
            land_matches = [
                (oid, name, cdict)
                for oid, name, cdict in non_chosen
                if _is_land_card(cdict)
                and (
                    kind == "land"
                    or kind in str(cdict.get("type_line") or "").lower()
                    or name.lower() == kind
                )
            ]
            if land_matches:
                distinct = {_normalize_reasoning_text(name).lower() for _, name, _ in land_matches}
                if len(distinct) == 1:
                    oid, name, _ = land_matches[0]
                    return oid, (
                        f"Reasoning explicitly protects/keeps {chosen_name} and chooses to bottom extra land {name}."
                    )
                # Multiple distinct lands match: pick the one with highest kept_score when bottomed.
                all_ids = [
                    _safe_int_id(
                        (option_map[oid][1]).get("instance_id") or (oid[4:] if oid.startswith("grp:") else 0)
                    )
                    for oid in option_map
                ]
                if all(all_ids):
                    best_oid, best_name, _ = max(
                        land_matches,
                        key=lambda item: (
                            kept_score(
                                state,
                                all_ids,
                                [
                                    _safe_int_id(
                                        item[2].get("instance_id")
                                        or (item[0][4:] if item[0].startswith("grp:") else 0)
                                    )
                                ],
                            )
                            or float("-inf")
                        ),
                    )
                    return best_oid, (
                        f"Reasoning explicitly protects/keeps {chosen_name} and chooses to bottom extra land {best_name}."
                    )

        # 3) Duplicate <card/category>
        dup_kw = re.search(r"\bduplicate\s+([a-z0-9' -]+)", clause, re.IGNORECASE)
        if dup_kw:
            phrase = _normalize_reasoning_text(dup_kw.group(1)).lower()
            dup_matches = []
            for oid, name, cdict in non_chosen:
                nlow = _normalize_reasoning_text(name).lower()
                if name_counts.get(nlow, 0) < 2:
                    continue
                tline = str(cdict.get("type_line") or "").lower()
                if (
                    nlow in phrase
                    or ("land" in phrase and _is_land_card(cdict))
                    or ("creature" in phrase and "creature" in tline)
                    or ("protection" in phrase and _is_protection_spell(cdict))
                    or ("spell" in phrase and not _is_land_card(cdict))
                ):
                    dup_matches.append((oid, name))
            distinct = {_normalize_reasoning_text(name).lower() for _, name in dup_matches}
            if len(distinct) == 1:
                oid, name = dup_matches[0]
                return oid, (
                    f"Reasoning explicitly protects/keeps {chosen_name} and chooses to bottom duplicate {name}."
                )

    return None


def bottom_reasoning_conflict(
    decision: Any, state: dict, chosen: list[str], reasoning: str
) -> tuple[list[str], str] | None:
    """Detect when LondonMulligan single-card bottom ``chosen`` contradicts ``reasoning``.

    Returns ``(replacement_ids, reason)`` where ``replacement_ids`` is ``[other_oid]``
    for an unambiguous alternative card, or ``[]`` when ``chosen`` is explicitly kept/protected
    and should fall back to ``bottom_choice``. Returns ``None`` when consistent or inapplicable.
    """
    options = list(getattr(decision, "options", None) or ())
    if (
        getattr(decision, "request_type", "") != "Group"
        or len(chosen) != 1
        or getattr(decision, "min_select", 0) != 1
        or getattr(decision, "max_select", 0) != 1
        or not (
            "LondonMulligan" in str(getattr(decision, "source_label", "") or "")
            or any((getattr(o, "meta", None) or {}).get("london_mulligan") for o in options)
        )
    ):
        return None
    norm_reasoning = _normalize_reasoning_text(reasoning)
    if not norm_reasoning:
        return None

    option_map = _build_bottom_option_map(decision, state)
    chosen_oid = chosen[0]
    if chosen_oid not in option_map:
        return None
    chosen_name, _ = option_map[chosen_oid]
    if not chosen_name:
        return None
    chosen_lower = _normalize_reasoning_text(chosen_name).lower()

    # Build alias -> canonical lower name (including split front faces when unambiguous).
    all_canonicals = {_normalize_reasoning_text(n).lower() for n, _ in option_map.values() if n}
    alias_to_canonical: dict[str, str] = {c: c for c in all_canonicals}
    for name, _ in option_map.values():
        if " // " in name:
            canonical = _normalize_reasoning_text(name).lower()
            front = _normalize_reasoning_text(name.split(" // ", 1)[0]).lower()
            if front and front not in alias_to_canonical:
                alias_to_canonical[front] = canonical

    aliases_desc = sorted(alias_to_canonical.keys(), key=len, reverse=True)
    if not aliases_desc:
        return None
    name_union_pat = "|".join(
        r"(?<![A-Za-z0-9_])" + re.escape(alias) + r"(?![A-Za-z0-9_])" for alias in aliases_desc
    )

    clauses = _split_reasoning_clauses(norm_reasoning)
    if not clauses:
        return None

    positive_bottom = _extract_positive_bottom_names(clauses, alias_to_canonical, name_union_pat)
    other_bottom = [name for name in positive_bottom if name != chosen_lower]

    # Pattern 1: Explicit named alternative bottom target (outside negated clauses).
    if len(other_bottom) == 1 and chosen_lower not in positive_bottom:
        target_lower = other_bottom[0]
        matching_oids = [
            oid
            for oid, (name, _) in option_map.items()
            if oid != chosen_oid and _normalize_reasoning_text(name).lower() == target_lower
        ]
        if matching_oids:
            target_oid = matching_oids[0]
            other_name = option_map[target_oid][0]
            return [target_oid], f"Reasoning explicitly chose to bottom {other_name}, not {chosen_name}."

    # If reasoning explicitly says to bottom chosen_name (or duplicate chosen_name), do not reject.
    if chosen_lower in positive_bottom:
        return None
    chosen_count = sum(
        1 for _, (name, _) in option_map.items() if _normalize_reasoning_text(name).lower() == chosen_lower
    )
    chosen_aliases = [alias for alias, canon in alias_to_canonical.items() if canon == chosen_lower]
    chosen_pats = [r"(?<![A-Za-z0-9_])" + re.escape(alias) + r"(?![A-Za-z0-9_])" for alias in chosen_aliases]
    if chosen_count >= 2 and any(
        _BOTTOM_VERB_RE.search(c)
        and not _BOTTOM_NEGATION_RE.search(c[: _BOTTOM_VERB_RE.search(c).start()])
        and re.search(r"\bduplicate\b", c, re.IGNORECASE)
        and any(re.search(pat, c, re.IGNORECASE) for pat in chosen_pats)
        for c in clauses
    ):
        return None

    # Pattern 2: Chosen card explicitly protected/kept as wincon without saying to bottom it.
    if _protects_chosen_card(clauses, chosen_pats):
        category_match = _match_category_bottom_target(clauses, option_map, chosen_oid, chosen_name, state)
        if category_match is not None:
            matched_oid, reason = category_match
            return [matched_oid], reason
        return [], f"Reasoning explicitly protects/keeps {chosen_name}; refusing contradicted bottom pick."

    return None


def counterfactual_mulligan_profile(
    cards: list[dict[str, Any]],
    *,
    mulligan_count: int = 0,
    on_play: bool = True,
) -> dict[str, Any]:
    """Extract structured counterfactual opening-hand metrics for keep-vs-redraw scoring.

    Uses the shared ``hand_card()`` parser so pip availability, early turn
    castability, carrier-dependent spells, landcycling, and mana development are
    represented consistently between heuristic guidance and learned evaluators.
    """
    parsed = [hand_card(c) for c in (cards or ()) if isinstance(c, dict)]
    lands = [c for c in parsed if c.is_land]
    spells = [c for c in parsed if not c.is_land]

    land_colors: set[str] = set()
    for land in lands:
        land_colors.update(land.produces)

    total_pips = 0
    covered_pips = 0
    color_screw_spells = 0
    t1_castable = 0
    t2_castable = 0
    t3_castable = 0
    t4_castable = 0
    carrier_spells = 0
    early_carriers = 0
    mana_developers = 0
    landcyclers = 0
    reactive_permanents = 0
    starts_on_bf = 0

    n_lands = len(lands)
    for sp in spells:
        if sp.makes_mana_or_finds_land:
            mana_developers += 1
        if sp.landcycling is not None:
            landcyclers += 1
        if sp.needs_carrier:
            carrier_spells += 1
        if sp.makes_carrier and sp.mana_value <= 2:
            early_carriers += 1
        if sp.is_reactive_permanent:
            reactive_permanents += 1
        if sp.starts_on_battlefield:
            starts_on_bf += 1

        cost_options = sp.alt_costs or ((sp.mana_value, sp.pips),)
        best_mv = min(mv for mv, _ in cost_options)
        # Measure pip coverage on primary cost
        spell_screwed = False
        for pip_set in sp.pips:
            total_pips += 1
            if pip_set & land_colors:
                covered_pips += 1
            else:
                spell_screwed = True
        if spell_screwed:
            color_screw_spells += 1

        can_pay_colors = any(all(bool(p & land_colors) for p in pips) for _, pips in cost_options)
        if n_lands >= 1 and can_pay_colors:
            if best_mv <= 1:
                t1_castable += 1
            if best_mv <= 2 and n_lands >= min(2, max(1, best_mv)):
                t2_castable += 1
            if best_mv <= 3 and n_lands >= min(3, max(1, best_mv)):
                t3_castable += 1
            if best_mv <= 4 and n_lands >= min(4, max(1, best_mv)):
                t4_castable += 1

    pip_coverage = (covered_pips / total_pips) if total_pips > 0 else 1.0
    kept_size = max(1, min(len(parsed) or 7, 7 - max(0, int(mulligan_count))))
    stranded_carrier = carrier_spells > 0 and early_carriers == 0
    names = [sp.name.casefold() for sp in spells if sp.name]
    duplicate_nonlands = len(names) - len(set(names))

    return {
        "mulligan_count": max(0, int(mulligan_count)),
        "kept_hand_size": kept_size,
        "on_play": bool(on_play),
        "land_count": n_lands,
        "spell_count": len(spells),
        "colored_sources": len(land_colors),
        "color_pip_coverage_ratio": round(pip_coverage, 4),
        "color_screw_spells": color_screw_spells,
        "t1_castable_count": t1_castable,
        "t2_castable_count": t2_castable,
        "t3_castable_count": t3_castable,
        "t4_castable_count": t4_castable,
        "mana_developer_count": mana_developers,
        "landcycling_count": landcyclers,
        "carrier_dependent_spell_count": carrier_spells,
        "early_carrier_count": early_carriers,
        "stranded_carrier_spell": stranded_carrier,
        "reactive_permanent_count": reactive_permanents,
        "starts_on_battlefield_count": starts_on_bf,
        "duplicate_nonland_count": duplicate_nonlands,
    }
