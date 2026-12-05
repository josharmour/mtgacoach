"""Synergy-driven deck brewing and collection-aware netdeck adaptation.

Provides deterministic mechanical tagging, role classification, collection-aware
candidate retrieval, Brawl/60-card deck brewing (via EDHREC + strategic thinking
LLM + deterministic verification/repair), and netdeck-to-collection adaptation.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from typing import Any

from arenamcp.deck_candidates import (
    RARITIES,
    UNLIMITED_COPY_CARDS,
    arena_export,
    parse_deck,
)
from arenamcp.deck_legality import (
    BASIC_LAND_NAMES,
    COMPETITIVE_BRAWL_BANNED_AS_COMMANDER,
    COMPETITIVE_BRAWL_BANNED_CARDS,
    _is_legal_brawl_commander_candidate,
    _is_unlimited_copy_card,
    canonical_format,
    check_deck_legality,
    format_display_name,
    normalize_card_name,
)
from arenamcp.deck_tuner import apply_tune_changes, tune_deck
from arenamcp.edhrec import (
    _ARENA_NOT_BRAWL_LEGAL,
    EDHRECClient,
    _extract_edhrec_pool,
    assemble_brawl_deck_from_edhrec,
    commander_slug,
)

logger = logging.getLogger(__name__)

ALL_ROLES: tuple[str, ...] = ("Lands", "Ramp", "Interaction", "Threats", "Synergy")
_VALID_RARITIES: frozenset[str] = frozenset(RARITIES)
_BRAWL_FORMATS: frozenset[str] = frozenset({"competitive_brawl", "brawl", "standardbrawl"})
_WUBRG: tuple[str, ...] = ("W", "U", "B", "R", "G")
_COLOR_TO_BASIC: dict[str, str] = {
    "W": "Plains",
    "U": "Island",
    "B": "Swamp",
    "R": "Mountain",
    "G": "Forest",
}
_BASIC_SYNTHETIC_IDS: dict[str, int] = {
    "Plains": 900001,
    "Island": 900002,
    "Swamp": 900003,
    "Mountain": 900004,
    "Forest": 900005,
    "Wastes": 900006,
}

_KNOWN_MECHANICAL_TAGS: frozenset[str] = frozenset(
    {
        "landfall",
        "counters",
        "sacrifice",
        "lifegain",
        "artifacts",
        "enchantments",
        "graveyard",
        "spellslinger",
        "tokens",
        "ramp",
        "removal",
        "burn",
        "blink",
        "draw",
    }
)

_ARCHETYPE_COLOR_HINTS: dict[str, set[str]] = {
    "azorius": {"W", "U"},
    "dimir": {"U", "B"},
    "rakdos": {"B", "R"},
    "gruul": {"R", "G"},
    "selesnya": {"W", "G"},
    "orzhov": {"W", "B"},
    "izzet": {"U", "R"},
    "golgari": {"B", "G"},
    "boros": {"W", "R"},
    "simic": {"U", "G"},
    "esper": {"W", "U", "B"},
    "grixis": {"U", "B", "R"},
    "jund": {"B", "R", "G"},
    "naya": {"W", "R", "G"},
    "bant": {"W", "U", "G"},
    "abzan": {"W", "B", "G"},
    "jeskai": {"W", "U", "R"},
    "sultai": {"U", "B", "G"},
    "mardu": {"W", "B", "R"},
    "temur": {"U", "R", "G"},
}

_SCRYFALL_FMT_MAP: dict[str, str] = {
    "standard": "standard",
    "alchemy": "alchemy",
    "historic": "historic",
    "pioneer": "pioneer",
    "timeless": "timeless",
    "brawl": "brawl",
    "standardbrawl": "standardbrawl",
    "competitive_brawl": "",
}

_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")
_SET_SUFFIX_RE = re.compile(r"\s+\([A-Za-z0-9]+\)\s+\S+$")

BREW_SYSTEM_PROMPT = """You are an expert Magic: The Gathering Arena deckbuilder.
Given seed card(s), format rules, target land/curve structure, and a list of legal candidate cards,
build a cohesive, winning decklist strictly from the supplied legal cards and on-color basic lands.

Rules:
1. NEVER invent card names. Only use exact card names from the seed cards, the supplied candidate list, or basic lands.
2. Strictly obey format rules (copy limits, color identity, banlists, exact deck size).
3. Include the seed card(s) in appropriate counts (up to 4x in 60-card, 1x in Brawl).
4. Balance lands, early interaction, ramp/mana, threats, and synergy payoffs.
5. Return ONLY a single valid JSON object with this exact schema:
{
  "deck_name": "Concise evocative deck name",
  "how_it_wins": "2-3 sentences explaining the core combo/synergy plan and how it closes games.",
  "cards": [
    {"name": "Exact Card Name", "count": 4}
  ]
}"""


def _card_attr(card: Any, key: str, default: Any = None) -> Any:
    if card is None:
        return default
    if isinstance(card, dict):
        return card.get(key, default)
    return getattr(card, key, default)


def _card_color_identity(card: Any) -> set[str]:
    """Return WUBRG color identity set for a card, falling back to colors when unset."""
    if card is None:
        return set()
    ci = _card_attr(card, "color_identity")
    if ci:
        return {str(c).upper() for c in ci if str(c).upper() in _WUBRG}
    source = str(_card_attr(card, "source", "") or "").lower()
    if source == "scryfall" and isinstance(ci, list):
        return set()
    cols = _card_attr(card, "colors") or []
    return {str(c).upper() for c in cols if str(c).upper() in _WUBRG}


def _card_oracle_text(card: Any) -> str:
    text = str(_card_attr(card, "oracle_text", "") or "")
    faces = _card_attr(card, "card_faces") or []
    if faces and isinstance(faces, list):
        parts = [text] if text else []
        for face in faces:
            if isinstance(face, dict):
                ft = str(face.get("oracle_text") or "")
                if ft and ft not in text:
                    parts.append(ft)
        text = "\n".join(parts)
    return text


def _card_type_line(card: Any) -> str:
    tl = str(_card_attr(card, "type_line", "") or "")
    if tl:
        return tl
    faces = _card_attr(card, "card_faces") or []
    if faces and isinstance(faces, list):
        parts = [str(f.get("type_line") or "") for f in faces if isinstance(f, dict) and f.get("type_line")]
        return " // ".join(parts)
    return ""


def _parse_power_number(card: Any) -> float | None:
    raw = str(_card_attr(card, "power", "") or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _is_basic_land(card: Any, norm_name: str = "") -> bool:
    norm = norm_name or normalize_card_name(str(_card_attr(card, "name", "") or ""))
    if norm in BASIC_LAND_NAMES:
        return True
    tl = _card_type_line(card).lower()
    return "basic" in tl and "land" in tl


def _is_card_legal_in_format(card: Any, format_key: str) -> bool:
    """Check banlists and Scryfall legalities for a card in ``format_key``."""
    name = str(_card_attr(card, "name", "") or "")
    norm = normalize_card_name(name)
    if not norm:
        return False

    if format_key == "competitive_brawl":
        if norm in COMPETITIVE_BRAWL_BANNED_CARDS or norm in _ARENA_NOT_BRAWL_LEGAL:
            return False
        legalities = _card_attr(card, "legalities") or {}
        if isinstance(legalities, dict) and legalities:
            if str(legalities.get("brawl") or "").lower() == "not_legal":
                return False
        return True

    if format_key in {"brawl", "standardbrawl"} and norm in _ARENA_NOT_BRAWL_LEGAL:
        return False
    if format_key == "standard" and norm in _ARENA_NOT_BRAWL_LEGAL:
        return False

    scryfall_fmt = _SCRYFALL_FMT_MAP.get(format_key, format_key)
    legalities = _card_attr(card, "legalities") or {}
    if scryfall_fmt and isinstance(legalities, dict) and legalities:
        status = str(legalities.get(scryfall_fmt) or "").lower()
        if status in ("banned", "not_legal"):
            return False
    return True


def _extract_tags_from_text(text: str, type_line: str, keywords: list[str] | None = None) -> set[str]:
    low = text.lower()
    type_low = type_line.lower()
    kw_low = {str(k).strip().lower() for k in (keywords or []) if str(k).strip()}
    is_land = "land" in type_low.split("//")[0]

    tags: set[str] = set()

    if "landfall" in kw_low or re.search(
        r"\blandfall\b|whenever a land (?:you control )?enters|lands you control enter", low
    ):
        tags.add("landfall")

    if "proliferate" in kw_low or re.search(
        r"[+-]\d+/[+-]\d+\s+counter|\bcounters?\s+on\b|\bput\b.*?\bcounters?\b"
        r"|\bwith\b.*?\bcounters?\b|\bproliferate\b|\bloyalty counter|\boil counter"
        r"|\bshield counter|\bstun counter|\bmodified\b",
        low,
    ):
        tags.add("counters")

    if re.search(
        r"\bsacrifice\b|whenever (?:a|another) creature (?:you control )?dies"
        r"|when .*? dies\b|\bbargain\b|\bcasualty\b|\bexploit\b",
        low,
    ):
        tags.add("sacrifice")

    if "lifelink" in kw_low or re.search(
        r"\blifelink\b|you gain\b.*?\blife\b|\bgains?\s+(?:\d+|x|that much)\s+life\b"
        r"|whenever you gain life",
        low,
    ):
        tags.add("lifegain")

    if "artifact" in type_low or re.search(
        r"\b(?:artifact|artifacts|treasure|clue|food|blood|powerstone|equipment|vehicle)\b", low
    ):
        tags.add("artifacts")

    if "enchantment" in type_low or re.search(
        r"\b(?:enchantment|enchantments|aura|auras|saga|constellation|eerie)\b", low
    ):
        tags.add("enchantments")

    if re.search(
        r"\b(?:graveyard|mill|mills|delve|escape|flashback|unearth|encore|reanimate"
        r"|threshold|delirium|descend|disturb|embalm|eternalize)\b",
        low,
    ):
        tags.add("graveyard")

    if "prowess" in kw_low or re.search(
        r"\b(?:instant or sorcery|instants and sorceries|noncreature spell|prowess"
        r"|magecraft|cast an instant|cast a sorcery|storm)\b",
        low,
    ):
        tags.add("spellslinger")

    if re.search(
        r"\bcreate\b.*?\btoken|\btokens? you control|\bpopulate\b|\boffspring\b"
        r"|\bmobilize\b|\bincubate\b|\bamass\b",
        low,
    ):
        tags.add("tokens")

    if not is_land and re.search(
        r"\badds?\s+\{|\badd one mana|\bmana of any color"
        r"|\bsearch your library for (?:a|up to .*?) (?:basic )?land"
        r"|\bplay an additional land|\bput a land card from",
        low,
    ):
        tags.add("ramp")

    if re.search(
        r"\bdestroy target\b|\bexile target\b|\bcounter target\b"
        r"|\breturn target .*? to its owner's hand|\bgets -\d+/-\d+"
        r"|\bdeals? (?:\d+|x) damage to target (?:creature|planeswalker)"
        r"|\bfights? target|\bdestroy all\b|\bexile all\b|\beach creature gets -"
        r"|\bsacrifices? a creature\b",
        low,
    ):
        tags.add("removal")

    if re.search(
        r"\bdeals? (?:\d+|x) damage to (?:any target|each opponent|target player|target opponent|each player)"
        r"|\bloses? (?:\d+|x) life\b",
        low,
    ):
        tags.add("burn")

    if re.search(
        r"\bexile (?:target|another|up to|it)\b.*?\breturn (?:it|that card|them) to the battlefield"
        r"|\bflicker\b",
        low,
    ):
        tags.add("blink")

    if re.search(
        r"\bdraws? (?:a|two|three|four|five|x|\d+) cards?\b|\binvestigate\b|\bconnive\b"
        r"|\bscry \d+|\bsurveil \d+|\bexile the top .*? you may (?:play|cast)\b",
        low,
    ):
        tags.add("draw")

    return tags


def extract_mechanical_tags(card_info: Any, card_facts: dict[str, Any] | None = None) -> set[str]:
    """Extract mechanical themes and creature subtypes from a card and optional card_facts."""
    if card_info is None and not card_facts:
        return set()

    oracle = _card_oracle_text(card_info)
    type_line = _card_type_line(card_info)
    keywords = list(_card_attr(card_info, "keywords") or [])

    tags = _extract_tags_from_text(oracle, type_line, keywords)

    # Creature / Kindred subtypes after em-dash (or --)
    for face_tl in type_line.split("//"):
        sep = "—" if "—" in face_tl else "--" if "--" in face_tl else None
        if sep is None:
            continue
        left, right = face_tl.split(sep, 1)
        left_low = left.lower()
        if "creature" in left_low or "kindred" in left_low or "tribal" in left_low:
            for token in right.strip().split():
                clean = re.sub(r"[^a-z0-9'-]", "", token.lower())
                if clean:
                    tags.add(clean)

    # Optional structured card_facts enrichment
    if isinstance(card_facts, dict):
        for key in ("tags", "themes", "mechanics", "synergies", "roles"):
            val = card_facts.get(key)
            if isinstance(val, (list, tuple, set)):
                for item in val:
                    norm_item = str(item or "").strip().lower()
                    if norm_item in _KNOWN_MECHANICAL_TAGS:
                        tags.add(norm_item)
        fact_chunks: list[str] = []
        for key in ("summary", "notes", "text", "oracle_text"):
            if isinstance(card_facts.get(key), str):
                fact_chunks.append(card_facts[key])
        if card_facts.get("effect_types") or card_facts.get("modes") or card_facts.get("triggers"):
            fact_chunks.append(json.dumps(card_facts, default=str))
        if fact_chunks:
            tags |= _extract_tags_from_text("\n".join(fact_chunks), type_line, keywords)

    return tags


def classify_card_role(card_info: Any) -> str:
    """Classify a card into Lands, Ramp, Interaction, Threats, or Synergy."""
    type_line = _card_type_line(card_info)
    front_type = type_line.split("//", 1)[0].lower()
    if "land" in front_type:
        return "Lands"

    tags = extract_mechanical_tags(card_info)
    oracle_low = _card_oracle_text(card_info).lower()
    cmc = float(_card_attr(card_info, "cmc", 0.0) or 0.0)
    is_creature = "creature" in front_type
    power_num = _parse_power_number(card_info)

    if "ramp" in tags:
        if not is_creature or (cmc <= 3.0 and (power_num is None or power_num <= 2.0)):
            return "Ramp"

    if (
        "removal" in tags
        or ("burn" in tags and not is_creature)
        or re.search(r"\btarget (?:opponent|player) discards?\b|\bcounter target\b", oracle_low)
    ):
        return "Interaction"

    if "planeswalker" in front_type or "battle" in front_type:
        return "Threats"

    if is_creature:
        synergy_markers = tags & {
            "landfall",
            "counters",
            "sacrifice",
            "lifegain",
            "artifacts",
            "enchantments",
            "graveyard",
            "spellslinger",
            "tokens",
            "blink",
            "draw",
        }
        if cmc <= 2.0 and (power_num is None or power_num <= 2.0) and synergy_markers:
            return "Synergy"
        return "Threats"

    return "Synergy"


def _iter_card_db(card_db: Any, collection: dict[int, int] | None = None) -> list[Any]:
    """Defensively gather distinct Arena-indexed cards from any CardDatabase shape."""
    if card_db is None:
        return []

    raw_items: list[Any] = []
    seen_ids: set[int] = set()

    def _add_card(c: Any) -> None:
        if c is None:
            return
        aid = int(_card_attr(c, "arena_id", 0) or _card_attr(c, "grp_id", 0) or 0)
        if aid > 0:
            if aid in seen_ids:
                return
            seen_ids.add(aid)
        raw_items.append(c)

    all_fn = getattr(card_db, "all_cards", None)
    if callable(all_fn):
        try:
            for c in all_fn() or ():
                _add_card(c)
        except Exception:
            logger.debug("card_db.all_cards() iteration failed", exc_info=True)

    for attr in ("_cards", "cards", "by_id", "_arena_index"):
        container = getattr(card_db, attr, None)
        if isinstance(container, dict):
            for c in container.values():
                _add_card(c)
        elif isinstance(container, (list, tuple, set)):
            for c in container:
                _add_card(c)

    # FallbackCardDatabase sources (ScryfallCache / MTGJSONDatabase)
    sources = getattr(card_db, "sources", None)
    if isinstance(sources, (list, tuple)):
        for src in sources:
            cache = getattr(src, "_cache", None) or getattr(src, "_db", None)
            arena_idx = getattr(cache, "_arena_index", None) if cache is not None else None
            if isinstance(arena_idx, dict):
                to_card = getattr(cache, "_card_dict_to_scryfall_card", None)
                for val in arena_idx.values():
                    if isinstance(val, dict) and callable(to_card):
                        try:
                            _add_card(to_card(val))
                        except Exception:
                            continue
                    else:
                        _add_card(val)

    # Also ensure every card in the player's collection is visible even on lookup-only DBs.
    if collection:
        getter = getattr(card_db, "get_card_by_arena_id", None)
        if callable(getter):
            for raw_gid, qty in collection.items():
                try:
                    gid = int(raw_gid)
                    if int(qty) <= 0 or gid in seen_ids:
                        continue
                    c = getter(gid)
                    if c is not None:
                        _add_card(c)
                except Exception:
                    continue

    return raw_items


def _resolve_card(card_db: Any, name: str) -> Any:
    """Resolve a card name via card_db with front-face and set-suffix normalization."""
    if card_db is None:
        return None
    clean = " ".join(str(name or "").strip().split())
    clean = _SET_SUFFIX_RE.sub("", clean).strip()
    if not clean:
        return None
    getter = getattr(card_db, "get_card_by_name", None)
    if not callable(getter):
        return None
    card = getter(clean)
    if card is None and "//" in clean:
        card = getter(clean.split("//", 1)[0].strip())
    return card


def _build_owned_index(
    collection: dict[int, int] | None,
    card_db: Any,
) -> tuple[dict[str, int], dict[str, int]]:
    """Map normalized card name -> total owned copies, and -> best owned arena_id."""
    counts: dict[str, int] = {}
    best_gid: dict[str, int] = {}
    best_qty: dict[str, int] = {}
    if not collection or card_db is None:
        return counts, best_gid
    getter = getattr(card_db, "get_card_by_arena_id", None)
    if not callable(getter):
        return counts, best_gid

    for raw_gid, raw_qty in collection.items():
        try:
            gid = int(raw_gid)
            qty = int(raw_qty)
        except (TypeError, ValueError):
            continue
        if gid <= 0 or qty <= 0:
            continue
        info = getter(gid)
        if info is None:
            continue
        name = str(_card_attr(info, "name", "") or "")
        norm = normalize_card_name(name)
        if not norm:
            continue
        counts[norm] = counts.get(norm, 0) + qty
        if qty > best_qty.get(norm, 0):
            best_qty[norm] = qty
            best_gid[norm] = gid
    return counts, best_gid


def _rarity_rank(rarity: str) -> int:
    try:
        return RARITIES.index(rarity)
    except ValueError:
        return 99


def retrieve_synergy_candidates(
    seed_infos: list[Any],
    *,
    format_key: str,
    commander_colors: set[str] | list[str] | tuple[str, ...] | None = None,
    wildcard_budget: str = "owned_only",
    collection: dict[int, int] | None = None,
    wildcards: dict[str, int] | None = None,
    card_db: Any = None,
    max_candidates: int = 150,
    exclude_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Retrieve and rank collectible Arena cards by synergy, role balance, and ownership."""
    if card_db is None or max_candidates <= 0:
        return []

    fmt = canonical_format(format_key) or format_key
    budget = str(wildcard_budget or "owned_only").strip().lower()
    if budget not in {"owned_only", "within_balance", "unlimited"}:
        budget = "owned_only"

    allowed_ci: set[str] | None = None
    if commander_colors is not None:
        allowed_ci = {str(c).upper() for c in commander_colors if str(c).upper() in _WUBRG}

    seed_tags: set[str] = set()
    seed_colors: set[str] = set()
    for info in seed_infos or ():
        seed_tags |= extract_mechanical_tags(info)
        seed_colors |= _card_color_identity(info)

    excluded = {normalize_card_name(n) for n in (exclude_names or set()) if n}
    owned_counts, owned_gids = _build_owned_index(collection, card_db)
    wc_map = {r: max(0, int((wildcards or {}).get(r) or 0)) for r in RARITIES}

    dedup: dict[str, dict[str, Any]] = {}
    for card in _iter_card_db(card_db, collection):
        aid = int(_card_attr(card, "arena_id", 0) or _card_attr(card, "grp_id", 0) or 0)
        if aid <= 0:
            continue
        if bool(_card_attr(card, "is_token", False)):
            continue
        type_line = _card_type_line(card)
        if "token" in type_line.lower():
            continue
        rarity = str(_card_attr(card, "rarity", "") or "").lower()
        if rarity not in _VALID_RARITIES:
            continue

        name = str(_card_attr(card, "name", "") or "").strip()
        if not name:
            continue
        norm = normalize_card_name(name)
        if not norm or norm in excluded or _is_basic_land(card, norm):
            continue

        if not _is_card_legal_in_format(card, fmt):
            continue

        card_ci = _card_color_identity(card)
        if allowed_ci is not None and not card_ci.issubset(allowed_ci):
            continue

        owned_qty = owned_counts.get(norm, 0)
        if collection is not None:
            if budget == "owned_only" and owned_qty <= 0:
                continue
            if budget == "within_balance" and owned_qty <= 0 and wc_map.get(rarity, 0) <= 0:
                continue

        tags = extract_mechanical_tags(card)
        role = classify_card_role(card)
        overlap = len(tags & seed_tags)
        cmc = float(_card_attr(card, "cmc", 0.0) or 0.0)

        color_bonus = 0.0
        if allowed_ci is None and seed_colors:
            if card_ci.issubset(seed_colors):
                color_bonus = 2.0
            else:
                color_bonus = -4.0

        owned_bonus = 2.5 if owned_qty > 0 else 0.0
        rarity_bonus = (3 - _rarity_rank(rarity)) * 0.15 if owned_qty <= 0 else 0.0
        curve_bonus = 0.4 if (role != "Lands" and 1.0 <= cmc <= 3.0) else 0.0
        score = overlap * 3.0 + owned_bonus + color_bonus + rarity_bonus + curve_bonus

        preferred_aid = owned_gids.get(norm) or aid
        prev = dedup.get(norm)
        if prev is None or score > prev["score"]:
            dedup[norm] = {
                "card_info": card,
                "name": name,
                "norm": norm,
                "arena_id": int(preferred_aid),
                "rarity": rarity,
                "cmc": cmc,
                "type_line": type_line,
                "color_identity": sorted(card_ci),
                "colors": sorted(_card_attr(card, "colors") or []),
                "role": role,
                "tags": sorted(tags),
                "owned_count": owned_qty,
                "overlap": overlap,
                "score": round(score, 3),
            }

    ranked = sorted(
        dedup.values(),
        key=lambda c: (-c["score"], -c["overlap"], -c["owned_count"], c["cmc"], c["name"]),
    )

    if len(ranked) <= max_candidates:
        return ranked

    # Ensure role diversity across the top max_candidates slice so lands/ramp/interaction aren't squeezed out.
    selected: list[dict[str, Any]] = []
    seen_norms: set[str] = set()
    role_quotas = {
        "Interaction": max(8, max_candidates // 6),
        "Ramp": max(6, max_candidates // 8),
        "Lands": max(6, max_candidates // 8),
        "Threats": max(10, max_candidates // 5),
        "Synergy": max(10, max_candidates // 5),
    }
    for role, quota in role_quotas.items():
        taken = 0
        for item in ranked:
            if item["role"] != role or item["norm"] in seen_norms:
                continue
            selected.append(item)
            seen_norms.add(item["norm"])
            taken += 1
            if taken >= quota or len(selected) >= max_candidates:
                break

    for item in ranked:
        if len(selected) >= max_candidates:
            break
        if item["norm"] not in seen_norms:
            selected.append(item)
            seen_norms.add(item["norm"])

    selected.sort(key=lambda c: (-c["score"], -c["overlap"], c["cmc"], c["name"]))
    return selected[:max_candidates]


class _LegalityCardDBProxy:
    """Wraps card_db so synthetic fallback basic lands still resolve during legality checks."""

    def __init__(self, base_db: Any, extra_cards: dict[int, Any]) -> None:
        self._base = base_db
        self._extra_by_id = dict(extra_cards)

    def get_card_by_arena_id(self, arena_id: int) -> Any:
        aid = int(arena_id)
        if aid in self._extra_by_id:
            return self._extra_by_id[aid]
        getter = getattr(self._base, "get_card_by_arena_id", None)
        return getter(aid) if callable(getter) else None

    def get_card_by_name(self, name: str) -> Any:
        getter = getattr(self._base, "get_card_by_name", None)
        res = getter(name) if callable(getter) else None
        if res is not None:
            return res
        want = name.strip().lower()
        for card in self._extra_by_id.values():
            if str(_card_attr(card, "name", "")).lower() == want:
                return card
        return None


class _SyntheticBasicCard:
    def __init__(self, name: str, arena_id: int, color_identity: list[str]) -> None:
        self.name = name
        self.arena_id = arena_id
        self.type_line = f"Basic Land — {name}" if name != "Wastes" else "Basic Land"
        self.cmc = 0.0
        self.colors = []
        self.color_identity = list(color_identity)
        self.rarity = "common"
        self.oracle_text = ""
        self.legalities = {}
        self.source = "scryfall"


def _resolve_basic_land(name: str, card_db: Any, extra_basics: dict[int, Any]) -> tuple[int, Any]:
    card = _resolve_card(card_db, name)
    if card is not None and int(_card_attr(card, "arena_id", 0) or 0) > 0:
        return int(_card_attr(card, "arena_id", 0)), card
    aid = _BASIC_SYNTHETIC_IDS.get(name, 900099)
    ci = [c for c, b in _COLOR_TO_BASIC.items() if b == name]
    synth = _SyntheticBasicCard(name, aid, ci)
    extra_basics[aid] = synth
    return aid, synth


def _extract_json_object(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK_RE.search(raw)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _call_strategic_llm(llm_backend: Any, system_prompt: str, user_prompt: str) -> str:
    """Invoke the strategic thinking backend with AGENTS.md-mandated parameters."""
    options: dict[str, Any] = {
        "call_class": "background.deck_study",
        "background": False,
        "interactive": True,
        "enable_thinking": True,
        "thinking_token_budget": 1536,
        "max_tokens": 3500,
        "temperature": 0.2,
    }
    try:
        return str(llm_backend.complete(system_prompt, user_prompt, **options) or "")
    except TypeError:
        return str(llm_backend.complete(system_prompt, user_prompt) or "")


def _infer_archetype_colors(seed_infos: list[Any], archetype_hint: str) -> set[str] | None:
    colors: set[str] = set()
    for info in seed_infos:
        colors |= _card_color_identity(info)

    hint_low = str(archetype_hint or "").lower()
    for label, cols in _ARCHETYPE_COLOR_HINTS.items():
        if re.search(rf"\b{re.escape(label)}\b", hint_low):
            colors |= cols

    return colors if colors else None


def _meta_deck_priors(
    meta_decks: list[dict[str, Any]] | None,
    seed_infos: list[Any],
    archetype_hint: str,
    card_db: Any,
) -> tuple[int, dict[str, int]]:
    """Derive target land count and curve priors from matching meta_decks or defaults."""
    seed_norms = {normalize_card_name(str(_card_attr(s, "name", "") or "")) for s in seed_infos}
    hint_low = str(archetype_hint or "").strip().lower()

    for md in meta_decks or ():
        if not isinstance(md, dict):
            continue
        md_name = str(md.get("name") or "").lower()
        md_cards: Counter[str] = Counter()
        if md.get("mainboard"):
            try:
                md_cards = parse_deck(list(md["mainboard"]))
            except ValueError:
                md_cards = Counter()
        elif md.get("main"):
            for entry in md["main"]:
                if isinstance(entry, dict):
                    gid = int(entry.get("grp_id") or entry.get("cardId") or 0)
                    qty = int(entry.get("count") or entry.get("quantity") or 1)
                    info = card_db.get_card_by_arena_id(gid) if (card_db and gid) else None
                    if info:
                        md_cards[str(_card_attr(info, "name", ""))] += qty

        md_norms = {normalize_card_name(n) for n in md_cards}
        if (seed_norms & md_norms) or (hint_low and hint_low in md_name):
            lands = 0
            curve = {"0-1": 0, "2": 0, "3": 0, "4": 0, "5+": 0}
            for cname, qty in md_cards.items():
                info = _resolve_card(card_db, cname)
                tl = _card_type_line(info).lower()
                if "land" in tl or normalize_card_name(cname) in BASIC_LAND_NAMES:
                    lands += qty
                else:
                    cmc = float(_card_attr(info, "cmc", 2.0) or 2.0)
                    bucket = (
                        "0-1"
                        if cmc <= 1
                        else "2"
                        if cmc <= 2
                        else "3"
                        if cmc <= 3
                        else "4"
                        if cmc <= 4
                        else "5+"
                    )
                    curve[bucket] += qty
            if lands > 0:
                return max(20, min(27, lands)), curve

    avg_seed_mv = sum(float(_card_attr(s, "cmc", 2.0) or 2.0) for s in seed_infos) / max(1, len(seed_infos))
    if "aggro" in hint_low or avg_seed_mv <= 2.1:
        return 22, {"0-1": 14, "2": 14, "3": 7, "4": 3, "5+": 0}
    if "control" in hint_low or avg_seed_mv >= 4.0:
        return 26, {"0-1": 6, "2": 10, "3": 8, "4": 6, "5+": 4}
    return 24, {"0-1": 10, "2": 12, "3": 8, "4": 4, "5+": 2}


def _compute_deck_stats(
    piles: dict[str, list[dict[str, Any]]],
    infos_by_gid: dict[int, Any],
) -> tuple[dict[str, int], dict[str, int]]:
    curve = {"0-1": 0, "2": 0, "3": 0, "4": 0, "5+": 0}
    roles = {role: 0 for role in ALL_ROLES}
    for pile_key in ("command_zone", "main"):
        for entry in piles.get(pile_key) or ():
            gid = int(entry["grp_id"])
            qty = int(entry["count"])
            info = infos_by_gid.get(gid)
            role = classify_card_role(info) if info is not None else "Synergy"
            roles[role] = roles.get(role, 0) + qty
            if role != "Lands":
                cmc = float(_card_attr(info, "cmc", 2.0) or 2.0)
                bucket = (
                    "0-1" if cmc <= 1 else "2" if cmc <= 2 else "3" if cmc <= 3 else "4" if cmc <= 4 else "5+"
                )
                curve[bucket] += qty
    return curve, roles


def _compute_wildcard_delta(
    piles: dict[str, list[dict[str, Any]]],
    infos_by_gid: dict[int, Any],
    collection: dict[int, int] | None,
    wildcards: dict[str, int] | None,
    card_db: Any,
) -> dict[str, Any]:
    if collection is None:
        return {
            "spend": {},
            "missing": {},
            "shortfall_wildcards": {},
            "unknown": [],
            "owned": False,
            "affordable": False,
        }

    owned_counts, _ = _build_owned_index(collection, card_db)
    required: Counter[str] = Counter()
    info_by_norm: dict[str, Any] = {}
    display_by_norm: dict[str, str] = {}

    for pile_key in ("command_zone", "main", "sideboard"):
        for entry in piles.get(pile_key) or ():
            gid = int(entry["grp_id"])
            qty = int(entry["count"])
            info = infos_by_gid.get(gid)
            name = str(entry.get("name") or _card_attr(info, "name", "") or f"#{gid}")
            norm = normalize_card_name(name)
            required[norm] += qty
            display_by_norm.setdefault(norm, name)
            if info is not None:
                info_by_norm.setdefault(norm, info)

    spend: Counter[str] = Counter()
    missing: dict[str, int] = {}
    unknown: list[str] = []

    for norm, count in required.items():
        info = info_by_norm.get(norm)
        if _is_basic_land(info, norm):
            continue
        unlimited = (
            _is_unlimited_copy_card(info, norm) or display_by_norm.get(norm, "") in UNLIMITED_COPY_CARDS
        )
        effective_count = min(count, 4) if (count > 4 and unlimited) else count
        shortfall = max(0, effective_count - owned_counts.get(norm, 0))
        if shortfall <= 0:
            continue
        disp = display_by_norm.get(norm, norm)
        missing[disp] = shortfall
        rarity = str(_card_attr(info, "rarity", "") or "").lower()
        if rarity in _VALID_RARITIES:
            spend[rarity] += shortfall
        else:
            unknown.append(disp)

    wc = wildcards or {}
    shortfall_wc = {r: spend[r] - int(wc.get(r) or 0) for r in RARITIES if spend[r] > int(wc.get(r) or 0)}
    return {
        "spend": dict(spend),
        "missing": missing,
        "shortfall_wildcards": shortfall_wc,
        "unknown": unknown,
        "owned": bool(required) and not missing,
        "affordable": bool(required) and not unknown and not shortfall_wc,
    }


def _build_export_text(
    deck_name: str,
    piles: dict[str, list[dict[str, Any]]],
    format_key: str,
) -> str:
    clean_name = " ".join(str(deck_name or "Brewed Deck").split())[:80] or "Brewed Deck"
    deck_dict = {
        "name": clean_name,
        "commander": [f"{e['count']} {e['name']}" for e in piles.get("command_zone", ())],
        "companion": [f"{e['count']} {e['name']}" for e in piles.get("companions", ())],
        "mainboard": [f"{e['count']} {e['name']}" for e in piles.get("main", ())],
        "sideboard": [f"{e['count']} {e['name']}" for e in piles.get("sideboard", ())],
    }
    # Use "brawl" only for 100-card Brawl; Standard Brawl uses 59+1 which arena_export allows when format_name="".
    export_fmt = "brawl" if format_key in {"competitive_brawl", "brawl"} else ""
    text = arena_export(deck_dict, format_name=export_fmt)
    if not text.startswith("About\nName "):
        return f"About\nName {clean_name}\n\n{text}"
    return text


def _verify_and_repair_deck(
    *,
    deck_name: str,
    proposed_main: list[tuple[str, int]],
    commander_names: list[str],
    seed_infos: list[Any],
    format_key: str,
    allowed_colors: set[str] | None,
    wildcard_budget: str,
    collection: dict[int, int] | None,
    wildcards: dict[str, int] | None,
    card_db: Any,
    candidates: list[dict[str, Any]],
    target_lands: int,
) -> dict[str, Any]:
    """Deterministically enforce legality, copy limits, color identity, budget, and exact deck size."""
    is_brawl = format_key in _BRAWL_FORMATS
    expected_total = 60 if format_key == "standardbrawl" else (100 if is_brawl else 60)
    cmd_count_target = 1 if is_brawl else 0
    expected_main = expected_total - cmd_count_target
    max_copies = 1 if is_brawl else 4

    owned_counts, owned_gids = _build_owned_index(collection, card_db)
    enforce_ownership = collection is not None and wildcard_budget != "unlimited"

    remaining_wc = (
        {r: 0 for r in RARITIES}
        if wildcard_budget == "owned_only"
        else {r: max(0, int((wildcards or {}).get(r) or 0)) for r in RARITIES}
    )

    infos_by_gid: dict[int, Any] = {}
    extra_basics: dict[int, Any] = {}
    cmd_entries: list[dict[str, Any]] = []
    cmd_norms: set[str] = set()

    # 1. Validate commander(s)
    for cname in commander_names:
        info = _resolve_card(card_db, cname)
        if info is None:
            return {"ok": False, "error": f"Commander not found in card database: {cname}"}
        aid = int(_card_attr(info, "arena_id", 0) or 0)
        if aid <= 0:
            return {"ok": False, "error": f"Commander is not available on MTG Arena: {cname}"}
        norm = normalize_card_name(str(_card_attr(info, "name", cname)))
        if format_key == "competitive_brawl" and norm in COMPETITIVE_BRAWL_BANNED_AS_COMMANDER:
            return {"ok": False, "error": f"{cname} is banned as commander in Competitive Brawl."}
        if not _is_card_legal_in_format(info, format_key):
            return {"ok": False, "error": f"{cname} is not legal in {format_display_name(format_key)}."}
        if not _is_legal_brawl_commander_candidate(info):
            return {"ok": False, "error": f"{cname} cannot be a Brawl commander."}

        pref_aid = owned_gids.get(norm) or aid
        rarity = str(_card_attr(info, "rarity", "") or "").lower()
        if enforce_ownership and owned_counts.get(norm, 0) < 1:
            if wildcard_budget == "owned_only":
                return {
                    "ok": False,
                    "error": (
                        f"Seed commander {info.name} is not owned under owned_only budget "
                        f"(requires 1 {rarity or 'card'} wildcard)."
                    ),
                }
            if remaining_wc.get(rarity, 0) < 1:
                return {
                    "ok": False,
                    "error": f"Insufficient {rarity} wildcards for commander {info.name}.",
                }
            remaining_wc[rarity] -= 1

        infos_by_gid[pref_aid] = info
        cmd_norms.add(norm)
        cmd_entries.append({"grp_id": pref_aid, "count": 1, "name": str(_card_attr(info, "name", cname))})

    # 2. Track validated mainboard entries
    counts_by_norm: dict[str, int] = {}
    gid_by_norm: dict[str, int] = {}
    name_by_norm: dict[str, str] = {}
    info_by_norm: dict[str, Any] = {}

    def _try_add(info: Any, want_qty: int, *, force_gid: int = 0) -> int:
        if info is None or want_qty <= 0:
            return 0
        raw_name = str(_card_attr(info, "name", "") or "").strip()
        norm = normalize_card_name(raw_name)
        if not norm or norm in cmd_norms:
            return 0
        if bool(_card_attr(info, "is_token", False)) or "token" in _card_type_line(info).lower():
            return 0

        is_basic = _is_basic_land(info, norm)
        aid = force_gid or owned_gids.get(norm) or int(_card_attr(info, "arena_id", 0) or 0)
        if aid <= 0:
            return 0

        rarity = str(_card_attr(info, "rarity", "") or "").lower()
        if not is_basic and rarity not in _VALID_RARITIES:
            return 0
        if not _is_card_legal_in_format(info, format_key):
            return 0

        card_ci = _card_color_identity(info)
        if allowed_colors is not None and not card_ci.issubset(allowed_colors):
            return 0

        unlimited = is_basic or _is_unlimited_copy_card(info, norm)
        cur = counts_by_norm.get(norm, 0)
        cap = want_qty if unlimited else max(0, max_copies - cur)
        can_add = min(want_qty, cap)
        if can_add <= 0:
            return 0

        if enforce_ownership and not is_basic:
            owned_qty = owned_counts.get(norm, 0)
            already_free = min(cur, owned_qty)
            free_avail = max(0, owned_qty - already_free)
            if wildcard_budget == "owned_only":
                can_add = min(can_add, free_avail)
            else:
                need_wc = max(0, can_add - free_avail)
                avail_wc = remaining_wc.get(rarity, 0)
                if need_wc > avail_wc:
                    can_add = free_avail + avail_wc
                    need_wc = avail_wc
                if can_add <= 0:
                    return 0
                remaining_wc[rarity] = avail_wc - max(0, can_add - free_avail)

        if can_add <= 0:
            return 0

        counts_by_norm[norm] = cur + can_add
        gid_by_norm.setdefault(norm, aid)
        name_by_norm.setdefault(norm, raw_name)
        info_by_norm.setdefault(norm, info)
        infos_by_gid[aid] = info
        return can_add

    # Guarantee seed cards (non-commander) are evaluated first if they weren't in proposed_main or had low count.
    proposed_counts: dict[str, int] = {}
    for raw_name, qty in proposed_main:
        norm = normalize_card_name(raw_name)
        if norm:
            proposed_counts[norm] = proposed_counts.get(norm, 0) + max(0, int(qty))

    for seed in seed_infos:
        snorm = normalize_card_name(str(_card_attr(seed, "name", "") or ""))
        if not snorm or snorm in cmd_norms:
            continue
        want = proposed_counts.get(snorm) or (1 if is_brawl else 4)
        added = _try_add(seed, want)
        if added == 0 and enforce_ownership and wildcard_budget == "owned_only":
            rarity = str(_card_attr(seed, "rarity", "") or "").lower()
            return {
                "ok": False,
                "error": (
                    f"Seed card {_card_attr(seed, 'name', snorm)} is not in your collection under "
                    f"owned_only budget (requires {rarity or 'card'} wildcards)."
                ),
            }

    # Validate proposed mainboard cards (rejecting hallucinated, banned, off-color, >limit, unowned)
    for raw_name, qty in proposed_main:
        if qty <= 0:
            continue
        norm = normalize_card_name(raw_name)
        if not norm or norm in cmd_norms:
            continue
        if _is_basic_land(None, norm):
            canonical_basic = next(
                (b for b in _BASIC_SYNTHETIC_IDS if normalize_card_name(b) == norm), raw_name
            )
            bid, binfo = _resolve_basic_land(canonical_basic, card_db, extra_basics)
            _try_add(binfo, int(qty), force_gid=bid)
            continue
        info = _resolve_card(card_db, raw_name)
        if info is None:
            continue
        _try_add(info, int(qty))

    # 3. Trim if over expected_main (never trim non-basic seed cards unless forced)
    seed_norms = {normalize_card_name(str(_card_attr(s, "name", "") or "")) for s in seed_infos} - cmd_norms
    while sum(counts_by_norm.values()) > expected_main:
        excess = sum(counts_by_norm.values()) - expected_main
        # Trim excess basic lands first, then nonbasic lands over target, then highest-MV non-seeds
        basics_present = [n for n in counts_by_norm if _is_basic_land(info_by_norm.get(n), n)]
        if basics_present:
            pick = max(basics_present, key=lambda n: counts_by_norm[n])
            drop = min(excess, counts_by_norm[pick])
            counts_by_norm[pick] -= drop
            if counts_by_norm[pick] <= 0:
                del counts_by_norm[pick]
            continue
        non_seeds = [n for n in counts_by_norm if n not in seed_norms] or list(counts_by_norm)
        pick = max(
            non_seeds,
            key=lambda n: (
                1 if classify_card_role(info_by_norm[n]) == "Lands" else 0,
                float(_card_attr(info_by_norm[n], "cmc", 0.0) or 0.0),
                counts_by_norm[n],
            ),
        )
        counts_by_norm[pick] -= 1
        if counts_by_norm[pick] <= 0:
            del counts_by_norm[pick]

    # 4. Fill remaining nonland spell slots from synergy candidates, then fill lands with basics.
    def _current_land_count() -> int:
        return sum(
            qty for n, qty in counts_by_norm.items() if classify_card_role(info_by_norm.get(n)) == "Lands"
        )

    def _current_nonland_count() -> int:
        return sum(counts_by_norm.values()) - _current_land_count()

    target_spells = expected_main - target_lands
    # If basic lands exceed target_lands while spell slots are unfilled, trim surplus basics first.
    if _current_nonland_count() < target_spells and _current_land_count() > target_lands:
        surplus_lands = _current_land_count() - target_lands
        basics_present = [n for n in counts_by_norm if _is_basic_land(info_by_norm.get(n), n)]
        while surplus_lands > 0 and basics_present:
            pick = max(basics_present, key=lambda n: counts_by_norm.get(n, 0))
            cur_b = counts_by_norm.get(pick, 0)
            if cur_b <= 0:
                basics_present.remove(pick)
                continue
            drop = min(surplus_lands, cur_b)
            counts_by_norm[pick] = cur_b - drop
            if counts_by_norm[pick] <= 0:
                del counts_by_norm[pick]
                basics_present.remove(pick)
            surplus_lands -= drop
    # First add non-basic lands from candidates if we have fewer lands than target_lands (keep >=10 basics in Brawl, >=8 in 60-card)
    min_basics = 10 if is_brawl else 8
    max_nonbasics = max(0, target_lands - min_basics)
    nonbasic_lands_count = sum(
        qty
        for n, qty in counts_by_norm.items()
        if classify_card_role(info_by_norm.get(n)) == "Lands" and not _is_basic_land(info_by_norm.get(n), n)
    )

    if _current_nonland_count() < target_spells:
        for cand in candidates:
            if _current_nonland_count() >= target_spells or sum(counts_by_norm.values()) >= expected_main:
                break
            if cand["role"] == "Lands":
                continue
            info = cand["card_info"]
            desired = 1 if is_brawl else min(4, max(2, cand.get("owned_count") or 4))
            room = min(
                desired,
                target_spells - _current_nonland_count(),
                expected_main - sum(counts_by_norm.values()),
            )
            if room > 0:
                _try_add(info, room, force_gid=int(cand["arena_id"]))

    if nonbasic_lands_count < max_nonbasics and sum(counts_by_norm.values()) < expected_main:
        for cand in candidates:
            if nonbasic_lands_count >= max_nonbasics or sum(counts_by_norm.values()) >= expected_main:
                break
            if cand["role"] != "Lands":
                continue
            room = min(
                1 if is_brawl else 4,
                max_nonbasics - nonbasic_lands_count,
                expected_main - sum(counts_by_norm.values()),
            )
            if room > 0:
                added = _try_add(cand["card_info"], room, force_gid=int(cand["arena_id"]))
                nonbasic_lands_count += added

    # If still short (e.g. small pool of non-lands), top up any remaining non-lands, then basics.
    basics_needed = expected_main - sum(counts_by_norm.values())
    if basics_needed > 0:
        color_set = set(allowed_colors or ())
        if not color_set:
            for n in counts_by_norm:
                color_set |= _card_color_identity(info_by_norm.get(n))
        ordered_colors = [c for c in _WUBRG if c in color_set]
        basic_names = [_COLOR_TO_BASIC[c] for c in ordered_colors] or ["Wastes"]
        per, rem = divmod(basics_needed, len(basic_names))
        for idx, bname in enumerate(basic_names):
            qty = per + (1 if idx < rem else 0)
            if qty <= 0:
                continue
            bid, binfo = _resolve_basic_land(bname, card_db, extra_basics)
            _try_add(binfo, qty, force_gid=bid)

    main_entries = [
        {"grp_id": gid_by_norm[n], "count": qty, "name": name_by_norm[n]}
        for n, qty in counts_by_norm.items()
        if qty > 0
    ]
    main_entries.sort(
        key=lambda e: (1 if classify_card_role(infos_by_gid[e["grp_id"]]) == "Lands" else 0, e["name"])
    )

    piles = {
        "command_zone": cmd_entries,
        "main": main_entries,
        "sideboard": [],
        "companions": [],
    }
    bridge_deck = {
        "name": deck_name,
        "format": format_key,
        "command_zone": [{"grp_id": e["grp_id"], "count": e["count"]} for e in cmd_entries],
        "main": [{"grp_id": e["grp_id"], "count": e["count"]} for e in main_entries],
        "sideboard": [],
        "companions": [],
    }
    legality_db = _LegalityCardDBProxy(card_db, extra_basics) if extra_basics else card_db
    legality = check_deck_legality(bridge_deck, format_name=format_key, card_db=legality_db)
    curve, roles = _compute_deck_stats(piles, infos_by_gid)
    wc_delta = _compute_wildcard_delta(piles, infos_by_gid, collection, wildcards, legality_db)
    export_text = _build_export_text(deck_name, piles, format_key)

    return {
        "ok": legality.legal,
        "name": deck_name,
        "format_key": format_key,
        "format_label": format_display_name(format_key),
        "piles": piles,
        "curve": curve,
        "role_breakdown": roles,
        "legality": {
            "legal": legality.legal,
            "format_key": legality.format_key,
            "format_label": legality.format_label,
            "issues": legality.summary_lines(),
        },
        "wildcard_delta": wc_delta,
        "export_text": export_text,
        "error": "" if legality.legal else "; ".join(legality.summary_lines()),
    }


def _find_suggested_commanders(
    primary_seed: Any,
    *,
    card_db: Any,
    collection: dict[int, int] | None,
) -> list[str]:
    """Return legal Arena Competitive Brawl commanders matching primary_seed's color identity."""
    target_ci = _card_color_identity(primary_seed)
    owned_counts, _ = _build_owned_index(collection, card_db)
    exact: list[tuple[int, str]] = []
    superset: list[tuple[int, str]] = []
    seen: set[str] = set()

    for card in _iter_card_db(card_db, collection):
        aid = int(_card_attr(card, "arena_id", 0) or 0)
        if aid <= 0 or not _is_legal_brawl_commander_candidate(card):
            continue
        name = str(_card_attr(card, "name", "") or "").strip()
        norm = normalize_card_name(name)
        if not name or norm in seen:
            continue
        if norm in COMPETITIVE_BRAWL_BANNED_AS_COMMANDER or norm in COMPETITIVE_BRAWL_BANNED_CARDS:
            continue
        if not _is_card_legal_in_format(card, "competitive_brawl"):
            continue
        ci = _card_color_identity(card)
        seen.add(norm)
        owned_flag = 0 if owned_counts.get(norm, 0) > 0 else 1
        if ci == target_ci:
            exact.append((owned_flag, name))
        elif target_ci.issubset(ci):
            superset.append((owned_flag, name))

    exact.sort()
    superset.sort()
    combined = [name for _, name in exact] + [name for _, name in superset]
    return combined[:10]


def _build_brew_user_prompt(
    *,
    seed_infos: list[Any],
    format_label: str,
    expected_total: int,
    target_lands: int,
    archetype_hint: str,
    candidates: list[dict[str, Any]],
    curve_prior: dict[str, int],
    wildcard_budget: str,
) -> str:
    lines = [
        f"Format: {format_label} ({expected_total} cards total, target ~{target_lands} lands)",
        f"Budget mode: {wildcard_budget}",
        f"Target curve prior (spells): {curve_prior}",
    ]
    if archetype_hint.strip():
        lines.append(f"Archetype / Strategy Hint: {archetype_hint.strip()}")
    lines.append("\nSeed Card(s):")
    for s in seed_infos:
        lines.append(
            f"- {s.name} | {_card_type_line(s)} | MV {float(_card_attr(s, 'cmc', 0.0) or 0.0):g} | "
            f"{_card_oracle_text(s).replace(chr(10), ' ')}"
        )
    lines.append("\nLegal Synergy Candidate Pool:")
    for cand in candidates[:120]:
        tags_str = ",".join(cand["tags"][:6])
        lines.append(
            f"- {cand['name']} | {cand['role']} | MV {cand['cmc']:g} | "
            f"Owned:{cand['owned_count']} | {tags_str}"
        )
    return "\n".join(lines)


def _llm_or_deterministic_brew(
    *,
    seed_infos: list[Any],
    format_key: str,
    allowed_colors: set[str] | None,
    wildcard_budget: str,
    archetype_hint: str,
    collection: dict[int, int] | None,
    wildcards: dict[str, int] | None,
    card_db: Any,
    candidates: list[dict[str, Any]],
    target_lands: int,
    curve_prior: dict[str, int],
    commander_names: list[str],
    llm_backend: Any,
    extra_seed_lines: list[tuple[str, int]] | None = None,
) -> tuple[str, str, list[tuple[str, int]], str]:
    """Run strategic LLM brew if provided, falling back to deterministic synergy assembly."""
    is_brawl = format_key in _BRAWL_FORMATS
    expected_total = 60 if format_key == "standardbrawl" else (100 if is_brawl else 60)
    default_name = (
        f"{seed_infos[0].name} ({format_display_name(format_key)})"
        if len(seed_infos) == 1
        else f"{seed_infos[0].name} & {seed_infos[1].name} Brew"
    )
    seed_tags = sorted(set().union(*(extract_mechanical_tags(s) for s in seed_infos)))
    default_how = (
        f"Built around {', '.join(s.name for s in seed_infos)} leveraging "
        f"{', '.join(seed_tags[:5]) or 'core synergy'}, curved with {target_lands} lands and role-balanced support."
    )

    proposed_cards: list[tuple[str, int]] = list(extra_seed_lines or [])
    deck_name = default_name
    how_it_wins = default_how
    warning = ""

    if llm_backend is not None:
        user_prompt = _build_brew_user_prompt(
            seed_infos=seed_infos,
            format_label=format_display_name(format_key),
            expected_total=expected_total,
            target_lands=target_lands,
            archetype_hint=archetype_hint,
            candidates=candidates,
            curve_prior=curve_prior,
            wildcard_budget=wildcard_budget,
        )
        try:
            from arenamcp.backend_health import is_backend_error_text

            raw = _call_strategic_llm(llm_backend, BREW_SYSTEM_PROMPT, user_prompt)
            if is_backend_error_text(raw):
                warning = f"LLM brew unavailable ({raw[:120]}); used deterministic synergy builder."
            else:
                parsed = _extract_json_object(raw)
                if parsed is not None:
                    if str(parsed.get("deck_name") or "").strip():
                        deck_name = " ".join(str(parsed["deck_name"]).split())[:80]
                    if str(parsed.get("how_it_wins") or "").strip():
                        how_it_wins = " ".join(str(parsed["how_it_wins"]).split())[:600]
                    raw_cards = parsed.get("cards")
                    if isinstance(raw_cards, list):
                        for item in raw_cards:
                            if isinstance(item, dict) and item.get("name"):
                                try:
                                    cnt = max(1, int(item.get("count") or 1))
                                except (TypeError, ValueError):
                                    cnt = 1
                                proposed_cards.append((str(item["name"]).strip(), cnt))
                            elif isinstance(item, str) and item.strip():
                                parsed_line = parse_deck([item.strip()])
                                for n, cnt in parsed_line.items():
                                    proposed_cards.append((n, cnt))
                else:
                    warning = "LLM returned unreadable brew JSON; used deterministic synergy builder."
        except Exception as exc:
            logger.warning("LLM brew failed: %s", exc)
            warning = f"LLM brew failed ({exc}); used deterministic synergy builder."

    if not proposed_cards:
        # Deterministic synergy-curve assembly
        for s in seed_infos:
            if s.name not in commander_names:
                proposed_cards.append((s.name, 1 if is_brawl else 4))

        target_spells = (expected_total - len(commander_names)) - target_lands
        nonland_picked = sum(c for _, c in proposed_cards)
        # Ensure balanced mix across roles before filling remaining slots by synergy score
        for role_target, min_slots in (("Interaction", 6), ("Ramp", 4), ("Threats", 8), ("Synergy", 8)):
            role_added = 0
            for cand in candidates:
                if nonland_picked >= target_spells or role_added >= min_slots:
                    break
                if cand["role"] != role_target:
                    continue
                cnt = 1 if is_brawl else min(4, max(2, cand.get("owned_count") or 4))
                cnt = min(cnt, target_spells - nonland_picked)
                if cnt > 0:
                    proposed_cards.append((cand["name"], cnt))
                    nonland_picked += cnt
                    role_added += cnt

    return deck_name, how_it_wins, proposed_cards, warning


def brew_deck(
    seed_cards: list[str],
    *,
    format_name: str = "standard",
    wildcard_budget: str = "owned_only",
    archetype_hint: str = "",
    collection: dict[int, int] | None = None,
    wildcards: dict[str, int] | None = None,
    card_db: Any = None,
    edhrec_client: Any = None,
    meta_decks: list[dict[str, Any]] | None = None,
    llm_backend: Any = None,
) -> dict[str, Any]:
    """Brew a format-legal, collection-aware deck from 1-3 seed cards."""
    format_key = canonical_format(format_name or "standard") or "standard"
    format_label = format_display_name(format_key)
    budget = str(wildcard_budget or "owned_only").strip().lower()
    if budget not in {"owned_only", "within_balance", "unlimited"}:
        budget = "owned_only"

    cleaned_seeds = [" ".join(str(s or "").split()) for s in (seed_cards or ()) if str(s or "").strip()]
    if not cleaned_seeds:
        return {
            "ok": False,
            "error": "Please provide 1 to 3 seed card names.",
            "format_key": format_key,
            "format_label": format_label,
        }
    if len(cleaned_seeds) > 3:
        return {
            "ok": False,
            "error": "Please provide at most 3 seed cards.",
            "format_key": format_key,
            "format_label": format_label,
        }

    if card_db is None:
        from arenamcp.card_db import get_card_database

        card_db = get_card_database()

    seed_infos: list[Any] = []
    for raw_seed in cleaned_seeds:
        info = _resolve_card(card_db, raw_seed)
        if info is None:
            return {
                "ok": False,
                "error": f"Could not resolve seed card: {raw_seed}",
                "format_key": format_key,
                "format_label": format_label,
            }
        if int(_card_attr(info, "arena_id", 0) or 0) <= 0:
            return {
                "ok": False,
                "error": f"Seed card is not available on MTG Arena: {info.name}",
                "format_key": format_key,
                "format_label": format_label,
            }
        seed_infos.append(info)

    is_brawl = format_key in _BRAWL_FORMATS
    if is_brawl:
        primary_seed = seed_infos[0]
        primary_norm = normalize_card_name(primary_seed.name)

        if not _is_legal_brawl_commander_candidate(primary_seed):
            return {
                "ok": False,
                "error": f"{primary_seed.name} cannot be a commander in {format_label}.",
                "format_key": format_key,
                "format_label": format_label,
                "seed_cards": [s.name for s in seed_infos],
            }

        if format_key == "competitive_brawl" and (
            primary_norm in COMPETITIVE_BRAWL_BANNED_AS_COMMANDER
            or primary_norm in COMPETITIVE_BRAWL_BANNED_CARDS
        ):
            suggested = _find_suggested_commanders(
                primary_seed,
                card_db=card_db,
                collection=collection,
            )
            return {
                "ok": False,
                "banned_commander_warning": True,
                "alternative_format": "brawl",
                "suggested_commanders": suggested,
                "format_key": format_key,
                "format_label": format_label,
                "seed_cards": [s.name for s in seed_infos],
                "error": (
                    f"{primary_seed.name} is banned as a commander in Competitive Brawl "
                    "(still legal in the 99, or as commander in Brawl)."
                ),
            }

        cmd_colors = _card_color_identity(primary_seed)
        owned_counts_by_norm, _ = _build_owned_index(collection, card_db)
        owned_by_name: Counter[str] = Counter()
        for card in _iter_card_db(card_db, collection):
            cname = str(_card_attr(card, "name", "") or "")
            qty = owned_counts_by_norm.get(normalize_card_name(cname), 0)
            if qty > 0:
                owned_by_name[cname] = qty
        if owned_counts_by_norm.get(primary_norm, 0) > 0:
            owned_by_name[primary_seed.name] = owned_counts_by_norm[primary_norm]

        # Query EDHREC for ANY searched commander (not restricted to top 100)
        cli = edhrec_client if edhrec_client is not None else EDHRECClient()
        page = None
        try:
            page = cli.get_commander_page(commander_slug(primary_seed.name))
        except Exception as exc:
            logger.debug("EDHREC lookup failed for %s: %s", primary_seed.name, exc)

        edhrec_deck = None
        if page and format_key in {"competitive_brawl", "brawl"}:
            eff_wc = {} if budget == "owned_only" else dict(wildcards or {})
            respect_budget = collection is not None and budget != "unlimited"
            edhrec_deck = assemble_brawl_deck_from_edhrec(
                page,
                owned_counts=owned_by_name,
                wildcards=eff_wc,
                database=card_db,
                prefer_owned=True,
                respect_budget=respect_budget,
            )

        candidates = retrieve_synergy_candidates(
            seed_infos,
            format_key=format_key,
            commander_colors=cmd_colors,
            wildcard_budget=budget,
            collection=collection,
            wildcards=wildcards,
            card_db=card_db,
            max_candidates=150,
            exclude_names={primary_seed.name},
        )
        target_lands = 24 if format_key == "standardbrawl" else 37

        if edhrec_deck is not None:
            parsed_main = list(parse_deck(edhrec_deck.get("mainboard") or []).items())
            deck_name = f"{primary_seed.name} ({format_label})"
            seed_tags = sorted(set().union(*(extract_mechanical_tags(s) for s in seed_infos)))
            how_it_wins = (
                f"EDHREC-grounded {format_label} list led by {primary_seed.name}, "
                f"prioritizing owned cards and {', '.join(seed_tags[:4]) or 'commander synergy'}."
            )
            verified = _verify_and_repair_deck(
                deck_name=deck_name,
                proposed_main=parsed_main,
                commander_names=[primary_seed.name],
                seed_infos=seed_infos,
                format_key=format_key,
                allowed_colors=cmd_colors,
                wildcard_budget=budget,
                collection=collection,
                wildcards=wildcards,
                card_db=card_db,
                candidates=candidates,
                target_lands=target_lands,
            )
            if not verified.get("ok"):
                return verified
            return {
                **verified,
                "how_it_wins": how_it_wins,
                "seed_cards": [s.name for s in seed_infos],
                "warning": "",
            }

        # Sparse/missing EDHREC page or Standard Brawl or tight owned_only pool: combine any EDHREC hints + card_db + optional LLM.
        edhrec_seed_lines: list[tuple[str, int]] = []
        if page:
            _cmd, raw_spells, raw_lands = _extract_edhrec_pool(page)
            for item in sorted(raw_spells + raw_lands, key=lambda x: -x["score"]):
                info = _resolve_card(card_db, item["name"])
                if info is not None:
                    edhrec_seed_lines.append((str(_card_attr(info, "name", item["name"])), 1))

        deck_name, how_it_wins, proposed, warning = _llm_or_deterministic_brew(
            seed_infos=seed_infos,
            format_key=format_key,
            allowed_colors=cmd_colors,
            wildcard_budget=budget,
            archetype_hint=archetype_hint,
            collection=collection,
            wildcards=wildcards,
            card_db=card_db,
            candidates=candidates,
            target_lands=target_lands,
            curve_prior={"0-1": 10, "2": 18, "3": 16, "4": 10, "5+": 8},
            commander_names=[primary_seed.name],
            llm_backend=llm_backend,
            extra_seed_lines=edhrec_seed_lines if llm_backend is None and edhrec_seed_lines else None,
        )
        verified = _verify_and_repair_deck(
            deck_name=deck_name,
            proposed_main=proposed,
            commander_names=[primary_seed.name],
            seed_infos=seed_infos,
            format_key=format_key,
            allowed_colors=cmd_colors,
            wildcard_budget=budget,
            collection=collection,
            wildcards=wildcards,
            card_db=card_db,
            candidates=candidates,
            target_lands=target_lands,
        )
        if not verified.get("ok"):
            return verified
        return {
            **verified,
            "how_it_wins": how_it_wins,
            "seed_cards": [s.name for s in seed_infos],
            "warning": warning,
        }

    # 60-Card / 2-Card Combo Path
    allowed_colors = _infer_archetype_colors(seed_infos, archetype_hint)
    target_lands, curve_prior = _meta_deck_priors(meta_decks, seed_infos, archetype_hint, card_db)
    candidates = retrieve_synergy_candidates(
        seed_infos,
        format_key=format_key,
        commander_colors=allowed_colors,
        wildcard_budget=budget,
        collection=collection,
        wildcards=wildcards,
        card_db=card_db,
        max_candidates=150,
    )
    deck_name, how_it_wins, proposed, warning = _llm_or_deterministic_brew(
        seed_infos=seed_infos,
        format_key=format_key,
        allowed_colors=allowed_colors,
        wildcard_budget=budget,
        archetype_hint=archetype_hint,
        collection=collection,
        wildcards=wildcards,
        card_db=card_db,
        candidates=candidates,
        target_lands=target_lands,
        curve_prior=curve_prior,
        commander_names=[],
        llm_backend=llm_backend,
    )
    verified = _verify_and_repair_deck(
        deck_name=deck_name,
        proposed_main=proposed,
        commander_names=[],
        seed_infos=seed_infos,
        format_key=format_key,
        allowed_colors=allowed_colors,
        wildcard_budget=budget,
        collection=collection,
        wildcards=wildcards,
        card_db=card_db,
        candidates=candidates,
        target_lands=target_lands,
    )
    if not verified.get("ok"):
        return verified
    return {
        **verified,
        "how_it_wins": how_it_wins,
        "seed_cards": [s.name for s in seed_infos],
        "warning": warning,
    }


def _normalize_input_piles(deck: dict[str, Any], card_db: Any) -> dict[str, dict[int, int]]:
    """Convert either bridge/editor pile shape or mainboard/commander string-line shape into {pile: {gid: count}}."""
    piles: dict[str, dict[int, int]] = {
        "command_zone": {},
        "main": {},
        "sideboard": {},
        "companions": {},
    }
    has_id_piles = any(deck.get(k) for k in ("main", "command_zone", "sideboard", "companions"))
    if has_id_piles:
        for key in piles:
            for entry in deck.get(key) or ():
                if isinstance(entry, dict):
                    gid = int(entry.get("grp_id") or entry.get("cardId") or 0)
                    qty = int(entry.get("count") or entry.get("quantity") or 1)
                elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
                    gid, qty = int(entry[0]), int(entry[1])
                else:
                    gid, qty = int(entry or 0), 1
                if gid > 0 and qty > 0:
                    piles[key][gid] = piles[key].get(gid, 0) + qty
        return piles

    line_map = (
        ("commander", "command_zone"),
        ("mainboard", "main"),
        ("sideboard", "sideboard"),
        ("companion", "companions"),
    )
    for src_key, dst_key in line_map:
        lines = deck.get(src_key) or []
        if not lines:
            continue
        parsed = parse_deck(list(lines))
        for cname, qty in parsed.items():
            info = _resolve_card(card_db, cname)
            gid = int(_card_attr(info, "arena_id", 0) or 0) if info is not None else 0
            if gid <= 0 and normalize_card_name(cname) in BASIC_LAND_NAMES:
                canonical_basic = next(
                    (b for b in _BASIC_SYNTHETIC_IDS if normalize_card_name(b) == normalize_card_name(cname)),
                    cname,
                )
                gid = _BASIC_SYNTHETIC_IDS.get(canonical_basic, 0)
            if gid > 0 and qty > 0:
                piles[dst_key][gid] = piles[dst_key].get(gid, 0) + qty
    return piles


def adapt_netdeck_to_collection(
    deck: dict[str, Any],
    *,
    format_name: str = "",
    collection: dict[int, int] | None = None,
    wildcards: dict[str, int] | None = None,
    card_db: Any = None,
    llm_backend: Any = None,
) -> dict[str, Any]:
    """Adapt a netdeck to the player's collection, replacing unowned cards with owned same-role cards."""
    if card_db is None:
        from arenamcp.card_db import get_card_database

        card_db = get_card_database()

    piles = _normalize_input_piles(deck, card_db)
    fmt_input = format_name or str(deck.get("format") or "")
    format_key = canonical_format(fmt_input)
    if not format_key:
        format_key = "brawl" if piles["command_zone"] else "standard"
    format_label = format_display_name(format_key)

    original_name = str(deck.get("name") or "Netdeck").strip() or "Netdeck"
    adapted_name = original_name if original_name.endswith("(Adapted)") else f"{original_name} (Adapted)"
    is_brawl = format_key in _BRAWL_FORMATS
    max_copies = 1 if is_brawl else 4

    owned_counts, owned_gids = _build_owned_index(collection, card_db)
    extra_basics: dict[int, Any] = {}

    def _lookup(gid: int) -> Any:
        if gid in extra_basics:
            return extra_basics[gid]
        getter = getattr(card_db, "get_card_by_arena_id", None)
        res = getter(int(gid)) if callable(getter) else None
        if res is None:
            for bname, bid in _BASIC_SYNTHETIC_IDS.items():
                if bid == gid:
                    _, synth = _resolve_basic_land(bname, card_db, extra_basics)
                    return synth
        return res

    # Track deck color identity
    deck_colors: set[str] = set()
    for gid in piles["command_zone"]:
        deck_colors |= _card_color_identity(_lookup(gid))
    if not deck_colors:
        for gid in piles["main"]:
            deck_colors |= _card_color_identity(_lookup(gid))

    swaps: list[dict[str, Any]] = []

    def _find_unowned_cards() -> list[tuple[str, int, str, Any, int]]:
        """Return [(pile, gid, norm, info, unowned_qty)] across command_zone, main, sideboard."""
        used: dict[str, int] = {}
        out: list[tuple[str, int, str, Any, int]] = []
        for pkey in ("command_zone", "main", "sideboard"):
            for gid, qty in piles[pkey].items():
                info = _lookup(gid)
                name = str(_card_attr(info, "name", "") or f"#{gid}")
                norm = normalize_card_name(name)
                if _is_basic_land(info, norm):
                    continue
                unlimited = _is_unlimited_copy_card(info, norm)
                owned_qty = owned_counts.get(norm, 0)
                if unlimited and owned_qty >= 4:
                    continue
                already = used.get(norm, 0)
                free_rem = max(0, owned_qty - already)
                used[norm] = already + qty
                missing_qty = max(0, qty - free_rem)
                if missing_qty > 0:
                    out.append((pkey, gid, norm, info, missing_qty))
        return out

    # Optional strategic LLM pass via deck_tuner.tune_deck
    if llm_backend is not None and collection is not None:
        unowned_before = _find_unowned_cards()
        if unowned_before:
            unowned_names = ", ".join(
                f"{qty}x {str(_card_attr(info, 'name', norm))}"
                for _, _, norm, info, qty in unowned_before[:10]
            )
            tuner_input = {
                "deck_id": str(deck.get("deck_id") or ""),
                "name": original_name,
                "format": format_key,
                "command_zone": [{"grp_id": g, "count": c} for g, c in piles["command_zone"].items()],
                "main": [{"grp_id": g, "count": c} for g, c in piles["main"].items()],
                "sideboard": [{"grp_id": g, "count": c} for g, c in piles["sideboard"].items()],
                "companions": [{"grp_id": g, "count": c} for g, c in piles["companions"].items()],
            }
            tune_res = tune_deck(
                tuner_input,
                format_name=format_key,
                goal=f"Replace unowned cards using only owned cards: {unowned_names}",
                owned_only=True,
                card_db=_LegalityCardDBProxy(card_db, extra_basics) if extra_basics else card_db,
                collection=collection,
                wildcards=wildcards,
                llm_backend=llm_backend,
            )
            unowned_norms = {norm for _, _, norm, _, _ in unowned_before}
            accepted_changes: list[dict[str, Any]] = []
            for ch in tune_res.get("changes") or ():
                if ch.get("kind") not in {"swap", "swap_commander"}:
                    continue
                if not ch.get("owned") or int(ch.get("wildcard_cost") or 0) > 0:
                    continue
                if normalize_card_name(ch.get("cut_card") or "") not in unowned_norms:
                    continue
                accepted_changes.append(ch)
            if accepted_changes:
                piles = apply_tune_changes(piles, accepted_changes)
                for ch in accepted_changes:
                    swaps.append(
                        {
                            "pile": ch.get("pile") or "main",
                            "cut_card": ch.get("cut_card") or "",
                            "cut_grp_id": int(ch.get("cut_grp_id") or 0),
                            "add_card": ch.get("add_card") or "",
                            "add_grp_id": int(ch.get("add_grp_id") or 0),
                            "count": int(ch.get("count") or 1),
                            "role": classify_card_role(_lookup(int(ch.get("add_grp_id") or 0))),
                            "reason": ch.get("reason") or "Coach-suggested owned replacement.",
                        }
                    )

    # Deterministic replacement of any remaining unowned slots
    if collection is not None:
        all_pool = _iter_card_db(card_db, collection)

        def _used_counts_by_norm() -> dict[str, int]:
            used: dict[str, int] = {}
            for pkey in ("command_zone", "main", "sideboard", "companions"):
                for gid, qty in piles[pkey].items():
                    info = _lookup(gid)
                    n = normalize_card_name(str(_card_attr(info, "name", "") or f"#{gid}"))
                    used[n] = used.get(n, 0) + qty
            return used

        for pkey, cut_gid, cut_norm, cut_info, missing_qty in _find_unowned_cards():
            cut_name = str(_card_attr(cut_info, "name", "") or f"#{cut_gid}")
            target_role = classify_card_role(cut_info) if cut_info is not None else "Synergy"
            target_colors = _card_color_identity(cut_info) if cut_info is not None else set()
            target_tags = extract_mechanical_tags(cut_info) if cut_info is not None else set()
            target_mv = float(_card_attr(cut_info, "cmc", 2.0) or 2.0)

            # Remove unowned copies first
            cur_qty = piles[pkey].get(cut_gid, 0)
            to_replace = min(cur_qty, missing_qty)
            if to_replace <= 0:
                continue
            nxt = cur_qty - to_replace
            if nxt <= 0:
                piles[pkey].pop(cut_gid, None)
            else:
                piles[pkey][cut_gid] = nxt

            if pkey == "command_zone":
                # Pick owned legal commander matching deck_colors
                best_cmd = None
                for cand in all_pool:
                    aid = int(_card_attr(cand, "arena_id", 0) or 0)
                    cname = str(_card_attr(cand, "name", "") or "")
                    cnorm = normalize_card_name(cname)
                    if aid <= 0 or owned_counts.get(cnorm, 0) < 1:
                        continue
                    if not _is_legal_brawl_commander_candidate(cand) or not _is_card_legal_in_format(
                        cand, format_key
                    ):
                        continue
                    if format_key == "competitive_brawl" and cnorm in COMPETITIVE_BRAWL_BANNED_AS_COMMANDER:
                        continue
                    ci = _card_color_identity(cand)
                    if deck_colors and not deck_colors.issubset(ci):
                        continue
                    best_cmd = (owned_gids.get(cnorm) or aid, cname, cand)
                    break
                if best_cmd is not None:
                    add_gid, add_name, _ = best_cmd
                    piles["command_zone"][add_gid] = 1
                    piles["main"].pop(add_gid, None)
                    swaps.append(
                        {
                            "pile": "command_zone",
                            "cut_card": cut_name,
                            "cut_grp_id": cut_gid,
                            "add_card": add_name,
                            "add_grp_id": add_gid,
                            "count": 1,
                            "role": "Threats",
                            "reason": f"Replaced unowned commander {cut_name} with owned {add_name}.",
                        }
                    )
                    continue

            # Replace mainboard/sideboard unowned copies with owned same-role/same-color cards
            need = to_replace
            used_norms = _used_counts_by_norm()
            candidates_scored: list[tuple[float, int, str, Any, int]] = []
            for cand in all_pool:
                aid = int(_card_attr(cand, "arena_id", 0) or 0)
                if aid <= 0 or bool(_card_attr(cand, "is_token", False)):
                    continue
                if "token" in _card_type_line(cand).lower():
                    continue
                cname = str(_card_attr(cand, "name", "") or "").strip()
                cnorm = normalize_card_name(cname)
                if not cnorm or _is_basic_land(cand, cnorm):
                    continue
                if not _is_card_legal_in_format(cand, format_key):
                    continue
                cand_ci = _card_color_identity(cand)
                if deck_colors and not cand_ci.issubset(deck_colors):
                    continue

                owned_qty = owned_counts.get(cnorm, 0)
                used_qty = used_norms.get(cnorm, 0)
                if is_brawl and used_qty >= 1:
                    continue
                cap_room = (1 if is_brawl else max_copies) - used_qty
                spare_owned = owned_qty - used_qty
                avail = min(cap_room, spare_owned)
                if avail <= 0:
                    continue

                crole = classify_card_role(cand)
                ctags = extract_mechanical_tags(cand)
                cmv = float(_card_attr(cand, "cmc", 2.0) or 2.0)

                score = 0.0
                if crole == target_role:
                    score += 10.0
                if target_role != "Lands" and crole != "Lands":
                    score += 5.0
                if target_colors and cand_ci == target_colors:
                    score += 3.0
                elif not cand_ci or (target_colors and cand_ci.issubset(target_colors)):
                    score += 2.0
                score += len(ctags & target_tags) * 2.0
                score -= 0.3 * abs(cmv - target_mv)

                pref_gid = owned_gids.get(cnorm) or aid
                candidates_scored.append((score, avail, cname, cand, pref_gid))

            candidates_scored.sort(key=lambda item: (-item[0], item[2]))
            seen_cand_norms: set[str] = set()
            for _score, avail, cname, _cand, pref_gid in candidates_scored:
                if need <= 0:
                    break
                cnorm = normalize_card_name(cname)
                if cnorm in seen_cand_norms:
                    continue
                seen_cand_norms.add(cnorm)
                take = min(need, avail)
                piles[pkey][pref_gid] = piles[pkey].get(pref_gid, 0) + take
                need -= take
                swaps.append(
                    {
                        "pile": pkey,
                        "cut_card": cut_name,
                        "cut_grp_id": cut_gid,
                        "add_card": cname,
                        "add_grp_id": pref_gid,
                        "count": take,
                        "role": target_role,
                        "reason": f"Replaced unowned {cut_name} with owned {target_role.lower()} card {cname}.",
                    }
                )

            if need > 0:
                # Fallback to on-color basic land only when no owned legal cards remain
                fallback_colors = [c for c in _WUBRG if c in (target_colors or deck_colors)]
                bname = _COLOR_TO_BASIC[fallback_colors[0]] if fallback_colors else "Wastes"
                bid, _ = _resolve_basic_land(bname, card_db, extra_basics)
                piles[pkey][bid] = piles[pkey].get(bid, 0) + need
                swaps.append(
                    {
                        "pile": pkey,
                        "cut_card": cut_name,
                        "cut_grp_id": cut_gid,
                        "add_card": bname,
                        "add_grp_id": bid,
                        "count": need,
                        "role": "Lands",
                        "reason": f"Replaced unowned {cut_name} with basic {bname} (no owned alternatives).",
                    }
                )

    # Assemble final structured response
    infos_by_gid: dict[int, Any] = {}
    out_piles: dict[str, list[dict[str, Any]]] = {}
    for pkey in ("command_zone", "main", "sideboard", "companions"):
        entries: list[dict[str, Any]] = []
        for gid, qty in piles[pkey].items():
            if qty <= 0:
                continue
            info = _lookup(gid)
            infos_by_gid[gid] = info
            entries.append(
                {
                    "grp_id": int(gid),
                    "count": int(qty),
                    "name": str(_card_attr(info, "name", "") or f"#{gid}"),
                }
            )
        out_piles[pkey] = entries

    bridge_deck = {
        "name": adapted_name,
        "format": format_key,
        "command_zone": [{"grp_id": e["grp_id"], "count": e["count"]} for e in out_piles["command_zone"]],
        "main": [{"grp_id": e["grp_id"], "count": e["count"]} for e in out_piles["main"]],
        "sideboard": [{"grp_id": e["grp_id"], "count": e["count"]} for e in out_piles["sideboard"]],
        "companions": [{"grp_id": e["grp_id"], "count": e["count"]} for e in out_piles["companions"]],
    }
    legality_db = _LegalityCardDBProxy(card_db, extra_basics) if extra_basics else card_db
    legality = check_deck_legality(bridge_deck, format_name=format_key, card_db=legality_db)
    curve, roles = _compute_deck_stats(out_piles, infos_by_gid)
    wc_delta = _compute_wildcard_delta(out_piles, infos_by_gid, collection, wildcards, legality_db)
    export_text = _build_export_text(adapted_name, out_piles, format_key)

    return {
        "ok": legality.legal,
        "name": adapted_name,
        "original_name": original_name,
        "format_key": format_key,
        "format_label": format_label,
        "piles": out_piles,
        "swaps": swaps,
        "legality": {
            "legal": legality.legal,
            "format_key": legality.format_key,
            "format_label": legality.format_label,
            "issues": legality.summary_lines(),
        },
        "wildcard_delta": wc_delta,
        "curve": curve,
        "role_breakdown": roles,
        "export_text": export_text,
        "error": "" if legality.legal else "; ".join(legality.summary_lines()),
    }


__all__ = [
    "ALL_ROLES",
    "BREW_SYSTEM_PROMPT",
    "adapt_netdeck_to_collection",
    "brew_deck",
    "classify_card_role",
    "extract_mechanical_tags",
    "retrieve_synergy_candidates",
]
