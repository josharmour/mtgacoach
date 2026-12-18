"""Shared deck knowledge for tactical advice and background strategy.

Resolve rules locally, cache card lookups, and put immutable deck facts before
the changing decision. No LLM call, network lookup, or history replay is needed
to prepare a request. Library composition is an estimate, never a known order.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import Any

from arenamcp.coaching_hooks import live_actions_or_none, live_request_info
from arenamcp.library_counts import observed_library_count
from arenamcp.situational_rules import SUBJECTS as SITUATIONAL_SUBJECTS
from arenamcp.situational_rules import compose as compose_rules

logger = logging.getLogger(__name__)
_ZONES = ("hand", "battlefield", "graveyard", "exile", "stack", "command")
_resolved_cards: OrderedDict[tuple[int, int], tuple[Any, dict]] = OrderedDict()
_cache_lock = threading.Lock()

# 2026-10-10 Brawl: the deck reference quoted the rules of all 99 cards in every
# call (~7k tokens of a 24k-token plan prompt, ~15k-token decision prompts).
# The reference now lists the whole deck compactly (name, cost, type) and quotes
# full rules only for cards seen this game. The seen list is kept per match in
# first-seen order, so the rules section only ever grows: within a turn every
# call shares the same prefix for the server's prefix cache.
_seen_lock = threading.Lock()
# A match owns both the first-seen order and each print's first verified
# summary. An empty string pins the original Oracle wording instead.
_seen_rules: tuple[Any, list[int], dict[int, str]] = (None, [], {})


def reset_seen_rules() -> None:
    """Forget which cards' rules have been quoted (a test hook: a new match id resets it anyway)."""
    global _seen_rules
    with _seen_lock:
        _seen_rules = (None, [], {})


# Subject-tagged like the decision rules (situational_rules): always-applicable
# core rules lead so ``STRATEGIC_POLICY_CORE`` is a byte-identical prefix even
# when optional subjects (e.g. ``"library"``) are active.
STRATEGIC_POLICY_PARTS: tuple[tuple[str | None, str], ...] = (
    (
        None,
        "Follow the deck's win conditions and current game plan, but reassess every decision against "
        "the live board, stack, mana and legal options. A plan is conditional, not a forced script. "
        "Survival, a changed threat, new information or an immediate winning line can override it. "
        "For removal, budget ward costs with development mana and weigh acting now against target impact and timing. "
        "Count lethal lines, crack-back exposure and open mana before committing permanent resources. ",
    ),
    (
        None,
        "Do not tutor a habitual favorite or spend removal merely "
        "because it is payable. Library composition does not reveal draw order or guarantee a draw. "
        "Unknown library counts do not mean the library is empty; judge search options when shown. "
        "Track opponent revealed cards, open colors and combat tricks before overextending into sweepers or blowouts. ",
    ),
    (
        None,
        "Compare preserving an ongoing engine with replaying a trigger using live mana, commander tax, "
        "summoning sickness and timing. Neither commanders nor tokens are automatically expendable. "
        "Before choosing, compare the strongest alternative and name the decisive constraint or mechanism. "
        "Cast, enter, attack, death and zone changes are distinct Oracle events.",
    ),
    (
        "library",
        "\nFor tutors and library searches, pick an available target matching the current need "
        "(stabilizing against lethal pressure, hitting an urgent land drop or missing color, assembling a "
        "two-card synergy, finding protection for an engine, or closing the game), accounting for whether "
        "the card enters the battlefield, hand or top of library, enters tapped or untapped, and whether "
        "its mana value fits this turn's remaining mana and timing window. ",
    ),
    (
        "library",
        "A fetch land that sacrifices itself replaces a land drop on board rather than accelerating total mana; "
        "evaluate life total, untapped-land life cost, fixing needs, deck thinning and landfall triggers before cracking it, "
        "hold the fetch when holding up instant interaction, hiding color information, or waiting for opponent's end step, "
        "and time it around topdeck manipulation, brainstorm effects, or shuffling.",
    ),
)
STRATEGIC_POLICY_CORE = compose_rules(STRATEGIC_POLICY_PARTS, frozenset())
STRATEGIC_POLICY = compose_rules(STRATEGIC_POLICY_PARTS)

# Universal MTG tactical rules shared identically across decision.* and
# background.game_plan inside shared_match_system_prompt so models retain
# authoritative system-role instruction compliance without per-window drift.
SHARED_TACTICAL_RULES_PARTS: tuple[tuple[str | None, str], ...] = (
    (
        "commander",
        "A commander in the command zone is an available engine: compare deploying it against other setup spells and explain that tradeoff. ",
    ),
    (
        None,
        "Prefer establishing a real engine over redundant setup unless survival or a stronger concrete line requires waiting. ",
    ),
    (
        "library",
        "Searching lands into hand funds future land drops, not immediate mana acceleration. ",
    ),
    (
        "vehicle",
        "Crew activates a Vehicle already in play; it does not retrigger enters or grant haste. "
        "Crew only for a concrete attack, block, or synergy when the Vehicle isn't already a creature. ",
    ),
    (
        "animation",
        "Animating an artifact or land does not untap it, give haste, or retrigger entering. Check current card types before assuming it is a creature. ",
    ),
    (None, "Payable does not mean free. "),
    (
        "animation",
        "Until-end-of-turn animation expires this turn and cannot block or discount spells on future turns. ",
    ),
    (
        "equipment",
        "For haste-granting equipment, weigh equipping summoning-sick creatures for attacks or tap abilities; "
        "equip only when offered and avoid shuffling equipment without concrete gain (note shroud blocks targeting), "
        "except when a target-trigger engine rewards cheap/free re-equips across creatures. ",
    ),
    (
        "mana_float",
        "Before casting mass-bounce/mass-sacrifice spells or mass land-untappers, consider floating excess mana first so it carries across resolution. ",
    ),
    (
        "hand_size",
        "Respect exact hand-size engine thresholds (hold to reach 7 on draw step, or drop from 8 to 7 before activating). ",
    ),
    (
        "burst_mana",
        "Hold consumable zero-mana burst rocks when you have no immediate payoff unless emptying your hand for a symmetrical reset or hand-size threshold. ",
    ),
    (
        "cantrip",
        "Prefer scry/look cantrips before draw-then-put-back cantrips; hold draw-then-put-back cantrips to pair with shuffle/fetch effects unless forced. ",
    ),
    (
        "free_cast",
        "When an effect lets you cast spells without paying mana costs, prefer the free alternate cast over tapping mana. ",
    ),
    (
        None,
        "Evaluate every spell clause: unconditional card draw can justify cycling a buff early, "
        "but Never buff an opposing creature merely to draw. ",
    ),
    (
        "library",
        "For library searches, compare offered cards and pick a complementary set up to max_select. ",
    ),
    (
        None,
        "Putting a creature onto the battlefield does not trigger 'when you cast' abilities. "
        "Account for cost/timing of cards sent to hand. "
        "TEMPORARY EFFECTS: 'until end of turn' -X/-Y or +X/+Y expires at end of turn, "
        "so outside combat use it only when it kills now. "
        "SEQUENCING: casting one spell can leave another unpayable; "
        "cast payable landfall permanents before your land drop. "
        "Pass when your own spell is on the stack so it resolves before discarding a missing sorcery-speed card. "
        "Never discard a castable card for an effect that kills nothing.",
    ),
)


def strategic_policy(subjects: Iterable[str] = SITUATIONAL_SUBJECTS) -> str:
    """The strategic policy for the rule subjects in play (situational_rules.subjects_in_play)."""
    return compose_rules(STRATEGIC_POLICY_PARTS, subjects)


def dynamic_strategic_policy(subjects: Iterable[str]) -> str:
    """Situational strategic-policy clauses for ``subjects`` only (excluding core rules)."""
    wanted = set(subjects)
    return "".join(
        subj_text for subj, subj_text in STRATEGIC_POLICY_PARTS if subj is not None and subj in wanted
    ).strip()


def dedicated_strategy_hardware(separate_strategy_planning: bool) -> bool:
    """Only explicit isolation selects separate hardware, regardless of model alias."""
    force_preempt = os.environ.get("ARENAMCP_PREEMPT_GAME_PLAN", "").strip().lower()
    if force_preempt in ("1", "true", "yes", "on"):
        return False
    if separate_strategy_planning:
        return True
    iso_env = os.environ.get("ARENAMCP_ISOLATED_STRATEGIC_GPU", "").strip().lower()
    return iso_env in ("1", "true", "yes", "on")


def shared_match_system_prompt(
    state: dict | None = None,
    *,
    reference_head: str = "",
    playbook_core: str = "",
) -> str:
    """Match-immutable system prompt shared across ``decision.*`` and ``background.game_plan``."""
    from arenamcp.situational_rules import deck_subjects

    subjects = deck_subjects(state)
    base = strategic_policy(subjects) + "\n" + compose_rules(SHARED_TACTICAL_RULES_PARTS, subjects)
    return "\n\n".join(part for part in (base, reference_head, playbook_core) if part)


def prepared_card(grp_id: int) -> dict[str, Any] | None:
    """Read previously resolved local rules without loading a source on the gameplay thread."""
    from arenamcp.card_db import initialized_card_database

    source = initialized_card_database()
    if source is None:
        return None
    with _cache_lock:
        entry = _resolved_cards.get((id(source), grp_id))
        return entry[1] if entry is not None else None


@lru_cache(maxsize=4096)
def _local_card(grp_id: int, epoch: int) -> dict[str, Any]:
    # Refresh periodically so startup's asynchronously loaded databases can
    # replace unresolved entries; warm decisions reuse the same local facts.
    from arenamcp.card_db import FallbackCardDatabase, ScryfallAdapter, get_card_database

    source_database = get_card_database()
    cache_key = (id(source_database), grp_id)
    with _cache_lock:
        if cache_key in _resolved_cards:
            _resolved_cards.move_to_end(cache_key)
            return _resolved_cards[cache_key][1]
    database = FallbackCardDatabase(
        [source for source in source_database.sources if not isinstance(source, ScryfallAdapter)]
    )
    native = database.get_raw_mtgadb()
    native_pending = native is not None and not native.available
    card = database.get_card_by_arena_id(grp_id)
    if card is None:
        return {"name": f"Unknown({grp_id})"}
    result = {
        key: getattr(card, key, "")
        for key in ("name", "type_line", "mana_cost", "cmc", "power", "toughness", "oracle_text")
    }
    result["related_faces"] = getattr(card, "related_faces", [])
    result["linked_face_ids"] = getattr(card, "linked_face_ids", [])
    result["card_faces"] = getattr(card, "card_faces", [])
    provisional = native_pending and card.source == "mtgjson"
    if provisional or getattr(card, "single_face_source", True) is not True:
        result["single_face_source"] = False
    if getattr(card, "layout", None) is not None:
        result["layout"] = card.layout
    if not provisional and card.name and card.type_line and card.oracle_text:
        with _cache_lock:
            # Retain the source object so its identity cannot be reused while cached.
            _resolved_cards[cache_key] = (source_database, result)
            if len(_resolved_cards) > 2048:
                _resolved_cards.popitem(last=False)
    return result


_MARKUP = re.compile(r"<[^>]*>")


def oracle_lines(text: Any) -> list[str]:
    """Rules text as prompt lines: markup stripped, Arena's repeated renderings dropped.

    MTGA's card data stores many abilities two or three times (plain, then
    ``<nobr>``/``<i>``/``<indent>`` variants), and a modal ability repeats with
    its "•" modes: 2026-10-18 prompts quoted Yuriko's and Divining Duelist's
    triggers three times each, and the cached Brawl playbooks quoted every
    "+1/+1 counter" rule three times. An ability (a line plus the "•" lines
    under it) equal to an earlier one is dropped; two different abilities keep
    their own modes even when a mode reads the same.
    """
    lines = [plain_rule(raw) for raw in str(text or "").replace("\r", "\n").split("\n")]
    return [lines[index] for index in unique_abilities(lines)]


def plain_rule(line: Any) -> str:
    """One rules line without markup or runs of whitespace."""
    return " ".join(_MARKUP.sub("", str(line or "")).split())


def unique_abilities(lines: list[str]) -> list[int]:
    """Indices of the non-empty ``lines`` (markup-free) that are not a repeat of an earlier ability."""
    blocks: list[list[int]] = []
    for index, line in enumerate(lines):
        if not line:
            continue
        if line.startswith("•") and blocks:
            blocks[-1].append(index)
        else:
            blocks.append([index])
    seen: set[tuple[str, ...]] = set()
    keep: list[int] = []
    for block in blocks:
        key = tuple(lines[index] for index in block)
        if key not in seen:
            seen.add(key)
            keep.extend(block)
    return keep


def _ids(values: Any) -> list[int]:
    return [value for value in values or [] if isinstance(value, int) and value > 4]


def _zone(state: dict, name: str) -> list[dict]:
    if name in state:
        return state[name] or []
    zones = state.get("zones") or {}
    return zones.get(name) or (zones.get("my_hand") if name == "hand" else []) or []


def _compact_line(
    info: dict, count: int, grp_id: int, *, table: bool = False, include_type: bool = True
) -> str:
    """One line per deck card without rules: count, name, cost, type, printed stats."""
    name = info.get("name") or f"Unknown({grp_id})"
    fields = [
        f"{grp_id} {count}x {name}" if table else f"{count}x {name} [grp:{grp_id}]",
        str(info.get("mana_cost") or ""),
        str(info.get("type_line") or "") if include_type else "",
    ]
    if info.get("power") not in (None, "") and info.get("toughness") not in (None, ""):
        fields.append(f"{info['power']}/{info['toughness']}")
    return " ".join(" ".join(part.split()) for part in fields if part)


def _starting_rows(deck, catalog, *, group_types):
    """Use the same print fields, naming a repeated exact type once above its rows."""
    full = {gid: _compact_line(catalog[gid], deck[gid], gid) for gid in sorted(deck)}
    if not group_types:
        return list(full.values())
    groups = {}
    for gid in full:
        printed = " ".join(str(catalog[gid].get("type_line") or "").split())
        if printed:
            groups.setdefault(printed, []).append(gid)
    grouped = []
    grouped_ids = set()
    for printed, gids in groups.items():
        heading = f"Printed type: {printed}"
        # Each member loses its copy of the type and one separating space.
        if len(gids) * (len(printed) + 1) <= len(heading) + 1:
            continue
        grouped.append(heading)
        for gid in gids:
            grouped_ids.add(gid)
            grouped.append(_compact_line(catalog[gid], deck[gid], gid, table=True, include_type=False))
    table = ["Rows start with grp ID, then copies, name, mana cost, type and printed P/T if present."]
    table.extend(
        _compact_line(catalog[gid], deck[gid], gid, table=True) for gid in full if gid not in grouped_ids
    )
    table.extend(grouped)
    return (
        table
        if sum(len(row) + 1 for row in table) < sum(len(row) + 1 for row in full.values())
        else list(full.values())
    )


_GY_EXILE_PLAY_RE = re.compile(
    r"\b(?:flashback|escape|unearth|disturb|harmonize|embalm|eternalize|jump-start|retrace|"
    r"aftermath|encore|plot|foretell|adventure|airbend|warp|dredge)\b"
    r"|\bfrom (?:your|a) graveyard\b|\bin your graveyard\b|\bfrom exile\b|\bexiled with\b",
    re.I,
)
_GY_EXILE_CARE_RE = re.compile(
    r"\b(?:graveyard|exiled with|exile[sd]? card|delirium|threshold|descend|undergrowth|"
    r"escape|flashback|unearth)\b",
    re.I,
)


def _is_basic_mana_land(info: dict | None) -> bool:
    """True for a Basic Land with only reminder/basic mana text."""
    if not isinstance(info, dict):
        return False
    tline = str(info.get("type_line") or "").lower()
    if "basic" not in tline or "land" not in tline:
        return False
    stripped = re.sub(r"\([^)]*\)", "", str(info.get("oracle_text") or "")).strip()
    if not stripped:
        return True
    return bool(re.fullmatch(r"(?:\{o?[T]\}:\s*Add\s+\{o?[WUBRGC]\}\.?\s*)+", stripped, re.I))


def _has_graveyard_or_exile_play(info: dict | None) -> bool:
    """True when the card's own text grants or references graveyard/exile use."""
    if not isinstance(info, dict):
        return False
    if info.get("castable_from_exile"):
        return True
    texts = [str(info.get("oracle_text") or ""), str(info.get("type_line") or "")]
    for face in info.get("related_faces") or ():
        if isinstance(face, dict):
            texts.append(str(face.get("oracle_text") or ""))
            texts.append(str(face.get("type_line") or ""))
    joined = "\n".join(texts)
    return bool(joined and _GY_EXILE_PLAY_RE.search(joined))


def _state_uses_graveyard_or_exile(
    state: dict, catalog: dict[int, dict] | None = None, offered: Iterable[int] = ()
) -> bool:
    """True when the live window or an active card references graveyards or exile."""
    context = state.get("decision_context")
    context = context if isinstance(context, dict) else {}
    raw_ctx = context.get("raw") if isinstance(context.get("raw"), dict) else {}
    header = " ".join(
        str(v or "")
        for v in (
            context.get("type"),
            context.get("context"),
            raw_ctx.get("groupContext"),
            state.get("pending_decision"),
            live_request_info(state).get("request_type"),
        )
    )
    if re.search(r"\b(?:graveyard|exile)\b", header, re.I):
        return True
    cat = catalog or state.get("deck_catalog") or {}
    for gid in offered or ():
        info = cat.get(gid) or cat.get(str(gid)) or {}
        if _GY_EXILE_CARE_RE.search(str(info.get("oracle_text") or "")):
            return True
    for zone_name in ("hand", "battlefield", "stack", "command"):
        for card in _zone(state, zone_name):
            text = str(card.get("oracle_text") or "")
            if text and _GY_EXILE_CARE_RE.search(text):
                return True
    return any(card.get("castable_from_exile") for card in _zone(state, "exile"))


def _visible_grp_ids(
    state: dict,
    catalog: dict[int, dict],
    *,
    exclude_inert: bool = False,
    uses_gy_exile: bool = True,
) -> list[int]:
    """Deck cards in a visible zone now (either side's copy), in zone order."""
    out: list[int] = []
    for zone_name in _ZONES:
        for card in _zone(state, zone_name):
            for key in ("grp_id", "original_grp_id", "base_grp_id"):
                gid = card.get(key)
                if isinstance(gid, int) and gid in catalog and gid not in out:
                    if exclude_inert:
                        info = catalog[gid]
                        if _is_basic_mana_land(info):
                            continue
                        if (
                            zone_name in ("graveyard", "exile")
                            and not uses_gy_exile
                            and not _has_graveyard_or_exile_play(info)
                        ):
                            continue
                    out.append(gid)
    return out


def _rules_order(
    state: dict, catalog: dict[int, dict], visible: list[int]
) -> tuple[list[int], dict[int, str]]:
    """Cards whose rules the reference quotes: everything seen so far this match, first-seen first."""
    match_id = state.get("match_id")
    if match_id is None:
        return sorted(visible), {}
    global _seen_rules
    with _seen_lock:
        key, seen, pinned = _seen_rules
        if key != match_id:
            seen, pinned = [], {}
        seen = seen + [gid for gid in visible if gid not in seen]
        _seen_rules = (match_id, seen, pinned)
    # Keep the matching generation even if another game starts during lookup.
    return [gid for gid in seen if gid in catalog], pinned


def _stable_summaries(seen: list[int], pinned: dict[int, str], verified: dict[int, str]) -> dict[int, str]:
    """Do not promote a cold print mid-game or reuse a summary that lost validation."""
    with _seen_lock:
        for gid in seen:
            current = verified.get(gid, "")
            if pinned.setdefault(gid, current) != current:
                pinned[gid] = ""
        return {gid: pinned[gid] for gid in seen if pinned[gid]}


_TUTOR_RE = re.compile(r"search your library for", re.I)
_LAND_SEARCH_RE = re.compile(
    r"search your library for (?:an? |up to \w+ |two |three )?(?:basic )?"
    r"(?:lands?|(?:forest|plains|island|swamp|mountain)(?: or (?:forest|plains|island|swamp|mountain))?)"
    r"(?: cards?)?(?=\.|, (?:reveal (?:it|them)|put (?:it|them)|shuffle|then shuffle)\b)",
    re.I,
)


_TYPED_SEARCH = re.compile(
    r"search your library for an? (?:(?:white|blue|black|red|green|colorless) )?"
    r"(artifact|creature|enchantment|instant|planeswalker|sorcery) card"
    r"(?: with mana value (?:x|[0-9]+) or less)?(?=\.|, (?:reveal it|put it|shuffle|then shuffle)\b)",
    re.I,
)


def _tutor_types_in_hand(state: dict) -> set[str] | None:
    """Known search types, or None when any nonland search has a broader or unknown scope."""
    types = set()
    local = state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players", []) if p.get("is_local")), None
    )
    for card in _zone(state, "hand"):
        if local is not None and card.get("owner_seat_id") not in (None, local):
            continue
        text = str(card.get("oracle_text") or "")
        for match in _TUTOR_RE.finditer(text):
            if _LAND_SEARCH_RE.match(text, match.start()):
                continue
            typed = _TYPED_SEARCH.match(text, match.start())
            if typed is None:
                return None
            types.add(typed.group(1).lower())
    if types:
        # Static abilities can change the types of cards in a library (e.g.
        # Encroaching Mycosynth). Prefer the unrestricted reference in that case.
        for permanent in _zone(state, "battlefield"):
            text = str(permanent.get("oracle_text") or "").lower()
            if (
                "cards" in text
                and ("are" in text or "in addition" in text)
                and any(word in text for word in (*types, "card type", "permanent type"))
            ):
                return None
    return types


def _possible_tutor_type(card: dict, types: set[str]) -> bool:
    from arenamcp.card_facts.source_identity import single_face_source

    line = str(card.get("type_line") or "").lower().split("—", 1)[0]
    printed_types = set(line.split())
    if not single_face_source(card) or not printed_types.intersection(
        {
            "land",
            "artifact",
            "creature",
            "enchantment",
            "instant",
            "sorcery",
            "planeswalker",
            "battle",
            "kindred",
            "tribal",
        }
    ):
        return True
    # A characteristic-defining ability can make a planeswalker a creature
    # card in the library. Keep its rules whenever they could matter.
    rules = str(card.get("oracle_text") or "").lower()
    return (
        bool(types & printed_types)
        or not rules
        or any(word in rules for word in (*types, "card type", "permanent type"))
    )


# Effects whose outcome depends on what is left in the library: searches
# (tutors, fetches, ramp, typecycling), looking at or revealing its top
# (scry, surveil, explore, seek, discover, cascade) and milling.
_COUNT = r"(?:a|an|one|two|three|four|five|six|seven|x|\d+)"
_LIBRARY_EFFECT_RE = re.compile(
    r"search (?:your|their|its owner's|that player's) library|\b\w+cycling\b"
    rf"|\b(?:scry|surveil|discover) (?:\d+|x)\b|\bmills? {_COUNT}\b|\bseeks? {_COUNT}\b"
    r"|\bexplores?\b|\bcascade\b"
    r"|top (?:\w+ )?cards? of (?:your|their|his or her|its owner's) library"
    r"|(?:look at|reveal|exile) the top",
    re.I,
)
LIBRARY_DECISIONS = frozenset({"search", "scry", "surveil", "mill", "explore"})
LIBRARY_POINTER = (
    "MY LIBRARY: the DECK REFERENCE minus the cards seen this game; its inventory is listed when a "
    "search, scry, surveil, mill or top-of-library effect is in play."
)


def library_in_play(state: dict) -> bool:
    """Whether the remaining library's composition can matter right now.

    True for a library decision (search, scry, surveil, mill, explore), and
    when one of our cards that could act now reaches the library: a card in
    hand or the command zone, our object on the stack, or a permanent of ours
    with a library ability that is not a one-time enters trigger. Otherwise
    the inventory (up to ~1.2k tokens in Brawl) only restates the deck
    reference minus the visible zones (2026-10-18 prompt audit). A snapshot
    it cannot read lists the inventory.
    """
    try:
        return _library_in_play(state)
    except Exception as error:
        logger.debug("library relevance unknown, listing the inventory: %s", error)
        return True


def _library_in_play(state: dict) -> bool:
    context = state.get("decision_context")
    context = context if isinstance(context, dict) else {}
    request = f"{context.get('type') or ''} {live_request_info(state).get('request_type') or ''}".lower()
    if any(kind in request for kind in LIBRARY_DECISIONS):
        return True
    local = state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players", []) if isinstance(p, dict) and p.get("is_local")),
        None,
    )

    def ours(card: Any) -> bool:
        if not isinstance(card, dict):
            return False
        side = card.get("controller_seat_id") or card.get("owner_seat_id")
        return local is None or side in (None, local)

    for zone_name in ("hand", "command", "stack"):
        for card in _zone(state, zone_name):
            if ours(card) and _LIBRARY_EFFECT_RE.search(" ".join(oracle_lines(card.get("oracle_text")))):
                return True
    for card in _zone(state, "battlefield"):
        if not ours(card):
            continue
        resolved = False
        for line in oracle_lines(card.get("oracle_text")):
            if not line.startswith("•"):  # a "•" mode belongs to the ability above it
                resolved = _one_time_enters(line)
            if not resolved and _LIBRARY_EFFECT_RE.search(line):
                return True
    return False


def _one_time_enters(line: str) -> bool:
    """A permanent's "When ... enters" trigger: it resolved when the permanent arrived."""
    head = line.split(",", 1)[0].lower()
    return head.startswith(("when ", "as ")) and "enter" in head and not re.search(r"\b(?:or|and)\b", head)


def _mana_value(value: Any) -> str:
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)


def decision_library_in_play(
    state: dict, *, offered: Iterable[int] = (), catalog: dict[int, dict] | None = None
) -> bool:
    """Whether a compact decision window can actively inspect or search the library right now."""
    try:
        from arenamcp.mana import SPELL_CAST_TYPES

        context = state.get("decision_context")
        context = context if isinstance(context, dict) else {}
        raw_ctx = context.get("raw") if isinstance(context.get("raw"), dict) else {}
        request = " ".join(
            str(part)
            for part in (
                context.get("type"),
                context.get("context"),
                raw_ctx.get("groupContext"),
                live_request_info(state).get("request_type"),
            )
            if part
        ).lower()
        if "mulligan" in request:
            return False
        if any(kind in request for kind in LIBRARY_DECISIONS):
            return True
        local = state.get("local_seat_id") or next(
            (p.get("seat_id") for p in state.get("players", []) if isinstance(p, dict) and p.get("is_local")),
            None,
        )

        def ours(card: Any) -> bool:
            if not isinstance(card, dict):
                return False
            side = card.get("controller_seat_id") or card.get("owner_seat_id")
            return local is None or side in (None, local)

        def has_library_rule(text: Any) -> bool:
            return bool(text and _LIBRARY_EFFECT_RE.search(" ".join(oracle_lines(text))))

        if any(ours(card) and has_library_rule(card.get("oracle_text")) for card in _zone(state, "stack")):
            return True

        offered_set = {gid for gid in offered if isinstance(gid, int)}
        active_ids: set[int] = set(offered_set)
        active_instances: set[int] = set()
        raw_actions = live_actions_or_none(state)
        if raw_actions is None:
            raw_actions = state.get("legal_actions_raw")
        allowed_atypes = SPELL_CAST_TYPES | {"Activate", "Activate_Mana", "Play", "PlayMDFC"}
        for action in raw_actions or ():
            if not isinstance(action, dict):
                continue
            atype = str(action.get("actionType") or "").removeprefix("ActionType_")
            if atype not in allowed_atypes:
                continue
            if action.get("hasAutoTap") is False or action.get("_unaffordable"):
                continue
            gid = action.get("grpId")
            iid = action.get("instanceId")
            if isinstance(gid, int) and gid > 4:
                active_ids.add(gid)
            if isinstance(iid, int):
                active_instances.add(iid)

        if catalog and any(
            has_library_rule((catalog.get(gid) or {}).get("oracle_text")) for gid in offered_set
        ):
            return True

        for zone_name in ("hand", "command", "battlefield"):
            for card in _zone(state, zone_name):
                if not ours(card):
                    continue
                gid = card.get("grp_id")
                iid = card.get("instance_id")
                in_window = (
                    (iid in active_instances)
                    or (gid in active_ids)
                    or (raw_actions is None and not offered_set and zone_name in ("hand", "command"))
                )
                if not in_window:
                    continue
                if zone_name == "battlefield":
                    resolved = False
                    for line in oracle_lines(card.get("oracle_text")):
                        if not line.startswith("•"):
                            resolved = _one_time_enters(line)
                        if not resolved and _LIBRARY_EFFECT_RE.search(line):
                            return True
                elif has_library_rule(card.get("oracle_text")):
                    return True
        return False
    except Exception as error:
        logger.debug("decision library relevance unknown, listing the inventory: %s", error)
        return True


def _card_line(
    info: dict,
    count: int,
    grp_id: int,
    *,
    listed: bool = False,
    verified_keywords: str = "",
    compact_oracle: str = "",
    conjured_summary: str = "",
) -> str:
    """A card's rules line. ``listed``: the deck list above already gives its count, cost, type and stats."""
    name = info.get("name") or f"Unknown({grp_id})"
    if listed:
        fields = [f"[grp:{grp_id}]" if verified_keywords else f"{name} [grp:{grp_id}]"]
    else:
        fields = [
            f"{count}x {name} [grp:{grp_id}]",
            str(info.get("mana_cost") or ""),
            str(info.get("type_line") or ""),
        ]
    if info.get("cmc") is not None and info.get("cmc") != "":
        fields.append(f"MV {_mana_value(info['cmc'])}")
    if not listed and info.get("power") not in (None, "") and info.get("toughness") not in (None, ""):
        fields.append(f"printed {info['power']}/{info['toughness']}")
    fields.append(
        verified_keywords
        or compact_oracle
        or " ".join(oracle_lines(info.get("oracle_text")))
        or "Rules text unavailable; do not invent abilities."
    )
    for face in info.get("related_faces") or []:
        if isinstance(face, dict) and face.get("oracle_text"):
            fields.append(
                f"Other face {face.get('name', '?')}: {face.get('mana_cost', '')} "
                f"{face.get('type_line', '')} — {' '.join(oracle_lines(face['oracle_text']))}"
            )
    if conjured_summary:
        fields.append(conjured_summary)
    return " | ".join(" ".join(part.split()) for part in fields if part)


def prepare_match_context(
    state: dict,
    *,
    card_lookup: Callable[[int], Any] | None = None,
    reveal: Iterable[int] = (),
    full_rules: bool = False,
    library: bool | None = None,
    compact_decision: bool = False,
    compact_starting_deck: bool = False,
    source_ids_complete: bool = False,
) -> dict:
    """Return a shallow snapshot with the deck reference, catalog and remaining inventory.

    The reference lists the whole deck compactly and quotes rules for the
    cards seen this game (plus ``reveal``: grp ids a pending decision offers,
    such as tutor candidates, quoted for this call only). ``full_rules=True``
    quotes every card (the library inspection and win-in-N paths).
    ``library_listed`` on the result says whether a prompt lists the
    remaining inventory (``library_summary``) or only points to the deck
    reference: ``library=True`` always lists it (strategy prompts),
    ``None`` lists it when :func:`library_in_play` (tactical prompts).
    Ownership (not controller) determines library membership. Tokens/abilities
    and duplicated instance records do not consume deck copies. Hidden, copied,
    transformed or generated cards can make this estimate incomplete; report
    that uncertainty instead of pretending the draw probabilities are exact.
    ``card_lookup`` is a local resolver hook for offline renders and tests.
    ``deck_rules_grp_ids`` on the result names the cards whose rules are quoted.
    """
    result = dict(state)
    observed = observed_library_count(state)
    if observed is None:
        # Some consumers send structured state alongside the rendered prompt.
        # Do not leave a contradictory legacy zero in that JSON representation.
        if "library_count" in result:
            result["library_count"] = "?"
            result["library_count_source"] = "unknown"
        zones = state.get("zones")
        if isinstance(zones, dict) and "library_count" in zones:
            result["zones"] = {**zones, "library_count": "?", "library_count_source": "unknown"}
    deck = Counter(_ids(state.get("deck_cards")))
    if not deck:
        count_text = f"Arena library count {observed}" if observed is not None else "count UNKNOWN"
        result["library_summary"] = (
            f"MY LIBRARY ({count_text}): starting deck inventory unavailable; composition unknown. "
            "Missing inventory does not mean empty. Actual search options are authoritative."
        )
        return result
    local = state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players", []) if p.get("is_local")), None
    )
    from arenamcp.conjured_cards import format_inline_conjured_summary, resolve_conjured_cards_for_card
    from arenamcp.deck_strategy import commander_ids

    commanders = Counter(commander_ids(state))
    lookup = card_lookup or (lambda grp_id: _local_card(grp_id, int(time.monotonic() // 30)))
    catalog: dict[int, dict] = {}
    for grp_id in sorted(deck.keys() | commanders.keys()):
        try:
            info = lookup(grp_id)
            catalog[grp_id] = dict(info) if isinstance(info, dict) else vars(info).copy() if info else {}
        except Exception as exc:
            logger.debug("Local deck lookup failed for %s: %s", grp_id, exc)
            catalog[grp_id] = {}
    catalog_names = {
        str(card.get("name") or "").strip().casefold()
        for card in catalog.values()
        if isinstance(card, dict) and str(card.get("name") or "").strip()
    }
    conjured_summary_cache: dict[int, str] = {}

    def _conjured_summary(gid: int) -> str:
        if gid in conjured_summary_cache:
            return conjured_summary_cache[gid]
        entries = resolve_conjured_cards_for_card(
            gid,
            catalog[gid],
            allow_init_db=False,
            include_spellbook=False,
        )
        filtered = [entry for entry in entries if entry["name"].casefold() not in catalog_names]
        summary = format_inline_conjured_summary(filtered)
        conjured_summary_cache[gid] = summary
        return summary

    reference = [
        "DECK REFERENCE (starting composition: count, name, cost, type; current locations and modified stats are below)",
        "Printed facts, not evidence that a card is in hand or currently castable.",
    ]
    reference.extend(_starting_rows(deck, catalog, group_types=compact_decision or compact_starting_deck))
    if commanders:
        reference.append("COMMANDER REFERENCE (availability and command tax depend on live state)")
        reference.extend(
            _card_line(catalog[gid], count, gid, conjured_summary=_conjured_summary(gid))
            for gid, count in sorted(commanders.items())
        )
    explicit_full_rules = bool(full_rules)
    tutor_types = _tutor_types_in_hand(state)
    tutor_full_rules = not explicit_full_rules and (
        tutor_types is None or (bool(tutor_types) and not (compact_decision and source_ids_complete))
    )
    full_rules = explicit_full_rules or tutor_full_rules
    scope = set()
    if tutor_types and not full_rules:
        scope = {gid for gid in deck if _possible_tutor_type(catalog[gid], tutor_types)}
    candidate_gids: list[int] = []
    offered = {g for g in reveal if type(g) is int and g in deck}
    seen_quoted: list[int] = []
    pinned: dict[int, str] = {}
    visible_now: list[int] = []
    if explicit_full_rules:
        quoted = sorted(deck)
    else:
        compact_inert = bool(compact_decision and source_ids_complete)
        uses_gy_exile = _state_uses_graveyard_or_exile(state, catalog, offered) if compact_inert else True
        visible_now = _visible_grp_ids(
            state, catalog, exclude_inert=compact_inert, uses_gy_exile=uses_gy_exile
        )
        seen_quoted, pinned = _rules_order(state, catalog, visible_now)
        seen_quoted = [gid for gid in seen_quoted if gid not in commanders]
        if tutor_full_rules:
            quoted = sorted(deck)
            candidate_gids = sorted(set(deck) - set(seen_quoted) - set(commanders))
        else:
            quoted = seen_quoted
            candidate_gids = sorted((offered | scope) - set(quoted) - set(commanders))
    quoted = [gid for gid in quoted if gid not in commanders]
    stable_reference_lines = list(reference)
    candidate_lines: list[str] = []
    if quoted or candidate_gids:
        # Each card's count, cost, type and printed stats are on its deck-list
        # line above; its rules line adds only MV and rules (2026-10-18: every
        # seen card's facts were sent twice in the same reference).
        title = "RULES OF THE CARDS SEEN THIS GAME (hand, battlefield, graveyards, exile, stack"
        detail = (
            "; cost, type and printed stats as listed above; the rest of the library is listed above "
            "by name only: do not invent its rules)"
        )
        full_header = (
            "RULES (every card in the deck: a tutor in hand or a library inspection can reach any of them; "
            "cost, type and printed stats as listed above)"
        )
        if explicit_full_rules:
            header = stable_header = full_header
        elif tutor_full_rules:
            header = full_header
            stable_header = title + detail
        else:
            stable_header = title + detail
            header = (
                title
                + (", and the pending decision's candidates" if candidate_gids else "")
                + (", plus potential " + "/".join(sorted(tutor_types)) + " search targets" if scope else "")
                + detail
            )
        reference.append(header)
        stable_reference_lines.append(stable_header)
        compact_rules: dict[int, str] = {}
        stable_rules: dict[int, str] = {}
        inactive: set[int] = set()
        history_gids = seen_quoted if tutor_full_rules else ([] if explicit_full_rules else quoted)
        if compact_decision and not explicit_full_rules and history_gids:
            from arenamcp.card_facts.prompt_render import compact_history_rules

            # Include seen offers in validation. The split prompt keeps their
            # usual named line and quotes exact rules separately for this call.
            # If a source cannot be identified, preserve every exact rule.
            # Only prior compact lines need verification in that window.
            targets = history_gids
            if not source_ids_complete:
                with _seen_lock:
                    targets = [gid for gid in history_gids if pinned.get(gid)]
            if targets:
                compact_rules = compact_history_rules({gid: catalog[gid] for gid in targets}, warm=True)
            stable_rules = _stable_summaries(history_gids, pinned, compact_rules)
            if not tutor_full_rules:
                inactive = set(history_gids) - set(visible_now)

        def rule_line(gid: int, summary: str = "", indexed: bool = False) -> str:
            return _card_line(
                catalog[gid],
                deck[gid],
                gid,
                listed=True,
                verified_keywords=summary if indexed else "",
                compact_oracle="" if indexed else summary,
                conjured_summary=_conjured_summary(gid),
            )

        if tutor_full_rules:
            # Unsplit deck_reference quotes every deck card in sorted order;
            # split deck_reference_stable stays append-only on seen history so
            # drawing/casting an untyped tutor never wipes the KV prefix cache.
            for gid in quoted:
                reference.append(rule_line(gid))
            for gid in seen_quoted:
                raw_line = rule_line(gid)
                stable_summary = stable_rules.get(gid, "")
                stable_line = rule_line(gid, stable_summary) if stable_summary else raw_line
                stable_reference_lines.append(stable_line)
                if raw_line != stable_line:
                    candidate_lines.append(raw_line)
            for gid in candidate_gids:
                candidate_lines.append(rule_line(gid))
        else:
            for gid in quoted:
                # Unsplit consumers retain a single authoritative line per print.
                exact = not source_ids_complete or gid in offered or gid in scope
                summary = "" if exact else compact_rules.get(gid, "")
                indexed = bool(summary and gid in inactive)
                line = rule_line(gid, summary, indexed)
                reference.append(line)
                stable_summary = stable_rules.get(gid, "")
                stable_line = (
                    line if not indexed and stable_summary == summary else rule_line(gid, stable_summary)
                )
                stable_reference_lines.append(stable_line)
                if exact and line != stable_line:
                    candidate_lines.append(line)
            for gid in candidate_gids:
                line = rule_line(gid)
                reference.append(line)
                candidate_lines.append(line)
    result["deck_reference"] = "\n".join(reference)
    result["decision_candidate_rules"] = "\n".join(candidate_lines)
    result["deck_reference_stable"] = "\n".join(stable_reference_lines)
    result["deck_catalog"] = catalog
    result["deck_rules_grp_ids"] = sorted(set(quoted) | set(candidate_gids) | set(commanders))
    result["library_listed"] = bool(
        library
        or full_rules
        or (
            decision_library_in_play(state, offered=offered, catalog=catalog)
            if compact_decision and library is None
            else library_in_play(state)
        )
    )

    remaining = deck.copy()
    seen: set[int] = set()
    uncertain = local is None
    for zone_name in _ZONES:
        for card in _zone(state, zone_name):
            if card.get("owner_seat_id") is None:
                uncertain = True
            if local is None or card.get("owner_seat_id") != local:
                continue
            kind = str(card.get("object_kind") or card.get("object_type") or "").lower()
            if card.get("is_token") or "token" in kind or "ability" in kind:
                continue
            identity = card.get("instance_id")
            if identity is not None:
                if identity in seen:
                    continue
                seen.add(identity)
            if card.get("face_down"):
                uncertain = True
                continue
            grp_id = card.get("original_grp_id") or card.get("base_grp_id") or card.get("grp_id")
            if card.get("is_copy") or card.get("copied_from_grp_id"):
                if not card.get("original_grp_id") and not card.get("base_grp_id"):
                    uncertain = True
                    continue
            if remaining[grp_id] > 0:
                remaining[grp_id] -= 1
            elif grp_id not in commanders:
                uncertain = True
    total = sum(remaining.values())
    if observed is None or observed != total:
        uncertain = True
    label = f"MY LIBRARY ({total} cards left by starting-deck-minus-visible estimate"
    if isinstance(observed, int):
        label += f"; Arena library count {observed}"
    else:
        label += "; observed count UNKNOWN, not evidence of an empty library"
    label += "):"
    lines = [label]
    if uncertain:
        lines.append(
            "Composition uncertain: hidden/transformed/copied/generated cards or count mismatch; "
            "do not treat these as exact draw odds. Actual search options are authoritative."
        )
    else:
        lines.append(
            "Draw chances below assume this inventory is complete and the library is randomized; "
            "order is unknown. Conjure, seek, transforms and hidden moves may change the estimate."
        )
    # Keep every remaining print individually visible to search and scry decisions.
    # Identical copy counts have identical odds, so state those odds once when shorter.
    listed = []
    with_odds = []
    for gid, count in sorted(remaining.items()):
        if count <= 0:
            continue
        row = f"{count}x {catalog[gid].get('name') or f'Unknown({gid})'} [grp:{gid}]"
        listed.append(row)
        odds = f" ({count / total:.1%} per random draw)" if not uncertain else ""
        with_odds.append(row + odds)
    if compact_decision and total and not uncertain:
        counts = sorted({count for count in remaining.values() if count})
        listed.append("Per random draw: " + ", ".join(f"{n}x = {n / total:.1%}" for n in counts))
        if sum(len(row) + 1 for row in listed) < sum(len(row) + 1 for row in with_odds):
            with_odds = listed
    lines.extend(with_odds)
    if not total:
        lines.append("No original-deck cards remain in this estimate.")
    result["library_summary"] = "\n".join(lines)
    result["library_outs_compact"] = compact_library_outs_summary(
        result,
        remaining=remaining,
        catalog=catalog,
        uncertain=uncertain,
    )
    return result


def with_deck_reference(prompt: str, state: dict) -> str:
    """Keep stable deck text before volatile board/options for prefix caching."""
    reference = state.get("deck_reference")
    return f"{reference}\n\n{prompt}" if reference else prompt


def split_deck_reference(reference: str) -> tuple[str, str]:
    """Split a deck reference into ``(head, rules section)``.

    The head (deck list and commanders) is byte-identical for the whole
    match. When splitting ``deck_reference_stable``, append the separate
    ``decision_candidate_rules`` after the history for the current window.
    The unsplit ``deck_reference`` already contains all current rules.
    """
    lines = reference.split("\n")
    for index, line in enumerate(lines):
        if line.startswith("RULES"):
            return "\n".join(lines[:index]).rstrip("\n"), "\n".join(lines[index:])
    return reference, ""


def library_outs_summary(
    state: dict[str, Any],
    game: Any = None,
    *,
    allow_private: bool = False,
    card_lookup: Any = None,
) -> dict[str, Any] | None:
    """Count exact remaining local library outs against the biggest opposing creature.

    Private local library only when ``allow_private is True``; never estimates
    the opponent's library. Returns ``None`` when incomplete or withheld.
    """
    if allow_private is not True or not isinstance(state, dict):
        return None
    from arenamcp.commentary.private_outs import private_removal_fact

    return private_removal_fact(
        state,
        game,
        allow_private=True,
        card_lookup=card_lookup or (lambda grp_id: _local_card(grp_id, int(time.monotonic() // 30))),
    )


_SWEEPER_OUT_RE = re.compile(
    r"\b(?:destroy|exile|return) all (?:other )?(?:nonland )?(?:creatures?|permanents?)\b"
    r"|\ball (?:other )?creatures get -\d+/-\d+"
    r"|\beach (?:other )?creature gets -\d+/-\d+"
    r"|\bdeals? (?:\d+|x) damage to each (?:other )?creature\b",
    re.I,
)
_REMOVAL_INTERACTION_OUT_RE = re.compile(
    r"\b(?:destroy|exile) target (?:[a-z-]+ )*?(?:creature|permanent|nonland permanent|planeswalker|artifact|enchantment)\b"
    r"|\bcounter target (?:[a-z-]+ )*?spell\b"
    r"|\bdeals? (?:\d+|x) damage to (?:any target|target (?:creature|planeswalker|opponent|player))\b"
    r"|\btarget (?:[a-z-]+ )*?creature gets -\d+/-\d+"
    r"|\breturn target (?:[a-z-]+ )*?(?:creature|nonland permanent|permanent) to its owner's hand\b"
    r"|\bfight target creature\b"
    r"|\benchanted creature (?:can't attack|loses all abilities)\b",
    re.I,
)
_WINCON_OUT_RE = re.compile(r"\byou win the game\b|\bextra turn\b|\bextra combat\b", re.I)


def _classify_library_card(info: dict[str, Any]) -> tuple[str, bool, bool]:
    """Return ``(primary_bucket, is_sweeper, is_wincon)`` for one catalog card."""
    type_line = str(info.get("type_line") or "").split("//", 1)[0].lower()
    oracle = " ".join(oracle_lines(info.get("oracle_text") or "")).lower()
    if "land" in type_line and "creature" not in type_line:
        return "land", False, False
    is_sweeper = bool(_SWEEPER_OUT_RE.search(oracle))
    is_removal = not is_sweeper and bool(_REMOVAL_INTERACTION_OUT_RE.search(oracle))
    is_creature = "creature" in type_line
    is_pw = "planeswalker" in type_line
    power = info.get("power")
    try:
        power_int = int(power) if power not in (None, "") else 0
    except (TypeError, ValueError):
        power_int = 0
    cmc = info.get("cmc")
    try:
        cmc_val = float(cmc) if cmc not in (None, "") else 0.0
    except (TypeError, ValueError):
        cmc_val = 0.0
    is_wincon = (
        is_pw
        or bool(_WINCON_OUT_RE.search(oracle))
        or (not is_sweeper and (power_int >= 5 or cmc_val >= 6.0))
    )
    if is_removal:
        return "removal", is_sweeper, is_wincon
    if is_creature:
        return "creature", is_sweeper, is_wincon
    return "other", is_sweeper, is_wincon


def _format_library_outs_fact_line(state: dict[str, Any]) -> str:
    outs_fact = state.get("_library_outs_fact")
    if not (isinstance(outs_fact, dict) and outs_fact.get("threat")):
        return ""
    rem_total = outs_fact.get("remaining")
    direct = outs_fact.get("direct_removal_total")
    answers = outs_fact.get("answers") or {}
    threat_name = str(outs_fact["threat"])
    if isinstance(direct, int) and isinstance(rem_total, int) and rem_total > 0:
        pct = round(100 * direct / rem_total)
        names = ", ".join(f"{cnt}x {nm}" for nm, cnt in list(answers.items())[:3])
        suffix = f" ({names})" if names else ""
        return f"Direct outs vs {threat_name}: {direct}/{rem_total} ({pct}%){suffix}."
    return ""


def compact_library_outs_summary(
    state: dict[str, Any] | None,
    *,
    remaining: Counter[int] | None = None,
    catalog: dict[int, dict[str, Any]] | None = None,
    uncertain: bool | None = None,
    card_lookup: Callable[[int], Any] | None = None,
) -> str:
    """Build a compact 1–2 line summary of remaining local library outs for tactical prompts.

    Volatile per-turn tactical information — intended strictly for user-message
    game context, never for match-immutable system prompts.
    """
    if not isinstance(state, dict):
        return ""
    precomputed = state.get("library_outs_compact")
    if isinstance(precomputed, str) and precomputed.strip() and remaining is None:
        base = precomputed.strip()
        fact_line = _format_library_outs_fact_line(state)
        if fact_line and fact_line not in base:
            return f"{base}\n{fact_line}"
        return base

    if remaining is None or catalog is None:
        deck = Counter(_ids(state.get("deck_cards")))
        if not deck:
            return ""
        local = state.get("local_seat_id") or next(
            (p.get("seat_id") for p in state.get("players", []) if isinstance(p, dict) and p.get("is_local")),
            None,
        )
        from arenamcp.deck_strategy import commander_ids

        commanders = Counter(commander_ids(state))
        cat_raw = catalog if catalog is not None else state.get("deck_catalog")
        cat: dict[int, dict[str, Any]] = {}
        if isinstance(cat_raw, dict) and cat_raw:
            for gid in deck:
                entry = cat_raw.get(gid) or cat_raw.get(str(gid))
                if isinstance(entry, dict):
                    cat[gid] = entry
        if len(cat) < len(deck):
            lookup = card_lookup or (lambda grp_id: _local_card(grp_id, int(time.monotonic() // 30)))
            for gid in deck:
                if gid in cat:
                    continue
                try:
                    info = lookup(gid)
                    cat[gid] = dict(info) if isinstance(info, dict) else vars(info).copy() if info else {}
                except Exception:
                    cat[gid] = {}
        rem = deck.copy()
        seen_ids: set[int] = set()
        est_uncertain = local is None
        for zone_name in _ZONES:
            for card in _zone(state, zone_name):
                if card.get("owner_seat_id") is None:
                    est_uncertain = True
                if local is None or card.get("owner_seat_id") != local:
                    continue
                kind = str(card.get("object_kind") or card.get("object_type") or "").lower()
                if card.get("is_token") or "token" in kind or "ability" in kind:
                    continue
                identity = card.get("instance_id")
                if identity is not None:
                    if identity in seen_ids:
                        continue
                    seen_ids.add(identity)
                if card.get("face_down"):
                    est_uncertain = True
                    continue
                grp_id = card.get("original_grp_id") or card.get("base_grp_id") or card.get("grp_id")
                if (card.get("is_copy") or card.get("copied_from_grp_id")) and not (
                    card.get("original_grp_id") or card.get("base_grp_id")
                ):
                    est_uncertain = True
                    continue
                if rem[grp_id] > 0:
                    rem[grp_id] -= 1
                elif grp_id not in commanders:
                    est_uncertain = True
        observed = observed_library_count(state)
        if observed is None or observed != sum(rem.values()):
            est_uncertain = True
        remaining = rem
        catalog = cat
        if uncertain is None:
            uncertain = est_uncertain

    total = sum(c for c in remaining.values() if c > 0)
    if total <= 0:
        return ""
    is_uncertain = bool(uncertain)

    lands = creatures = removal = sweepers = wincons = 0
    for gid, count in remaining.items():
        if count <= 0:
            continue
        info = catalog.get(gid) or catalog.get(str(gid)) or {}
        bucket, is_sweeper, is_wincon = _classify_library_card(info)
        if bucket == "land":
            lands += count
        elif bucket == "removal":
            removal += count
        elif bucket == "creature":
            creatures += count
        if is_sweeper:
            sweepers += count
        if is_wincon:
            wincons += count

    if is_uncertain:
        parts = [
            f"~{lands} lands",
            f"~{creatures} creatures",
            f"~{removal} removal/interaction",
        ]
        if sweepers:
            parts.append(f"~{sweepers} sweepers")
        if wincons:
            parts.append(f"~{wincons} finishers")
        lines = [f"Library outs (~{total} est., uncertain): {', '.join(parts)}."]
    else:

        def _pct(n: int) -> str:
            return f"{n} ({round(100 * n / total)}%)"

        parts = [
            f"lands {_pct(lands)}",
            f"creatures {_pct(creatures)}",
            f"removal/interaction {_pct(removal)}",
        ]
        if sweepers:
            parts.append(f"sweepers {_pct(sweepers)}")
        if wincons:
            parts.append(f"finishers {_pct(wincons)}")
        lines = [f"Library outs ({total} left): {', '.join(parts)}."]

    # Optional verified direct-removal outs line from private library_outs_summary fact.
    fact_line = _format_library_outs_fact_line(state)
    if fact_line:
        lines.append(fact_line)
    return "\n".join(lines)
