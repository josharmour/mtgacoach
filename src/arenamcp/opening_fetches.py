"""Typed fetch lands, mulligan source math, and live fetch-timing / Surveil-dual heuristics."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from arenamcp.card_facts.source_identity import single_face_source

LAND_PIPS = {"plains": "W", "island": "U", "swamp": "B", "mountain": "R", "forest": "G"}
TYPE = r"(plains|island|swamp|mountain|forest)"
FETCH = re.compile(
    rf"\{{o?t\}}, pay 1 life, sacrifice [^:\n]+: search your library for an? {TYPE} or {TYPE} card, "
    r"put it onto the battlefield, then shuffle\.",
    re.I,
)
_GENERIC_FETCH = re.compile(
    r"sacrifice [^:\n]+:\s*search your library for an? [^.\n]*land card,\s*put it onto the battlefield",
    re.I,
)
_SURVEIL_LAND = re.compile(r"\bwhen [^.\n]*enters(?: the battlefield)?,\s*surveil \d+\.", re.I)
_LANDFALL_TRIGGER = re.compile(
    r"\bwhenever a land (?:you control enters|enters the battlefield under your control)\b",
    re.I,
)
_FLASH_RE = re.compile(r"\bflash\b", re.I)
SHOCK = re.compile(
    r"as (?:this land|[^.\n]+) enters(?: the battlefield)?, you may pay 2 life\. "
    r"if you (?:don't|do not), (?:it|[^.\n]+) enters(?: the battlefield)? tapped\.",
    re.I,
)


@dataclass(frozen=True)
class FetchTarget:
    grp_id: int
    name: str
    count: int
    colors: frozenset[str]
    entry_life: int | None  # Extra to use immediately; None means a previous land drop is needed.
    in_hand: tuple[int, ...]


def opening_cards(state, raw, cards):
    """Attach physical target choices to opening hand evaluations, using only submitted prints."""
    searches = [
        FETCH.fullmatch(str(c.get("oracle_text") or "").strip()) if h.is_land else None
        for c, h in zip(raw, cards, strict=True)
    ]
    if (
        not any(searches)
        or state.get("game_number") != 1
        or (state.get("turn") or {}).get("turn_number") != 0
    ):
        return cards
    if any(state.get(zone) for zone in ("battlefield", "graveyard", "exile", "stack")):
        return cards
    deck = state.get("deck_cards")
    if not isinstance(deck, list) or not deck or any(type(g) is not int or g <= 0 for g in deck):
        return cards
    # Only a complete opening hand can be subtracted from the submitted list.
    if len(raw) != 7 or any(type(c.get("grp_id")) is not int or c["grp_id"] <= 0 for c in raw):
        return cards
    ids = [c.get("instance_id") for c in raw]
    if any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
        return cards
    outside = Counter(c["grp_id"] for c in raw)
    remaining = Counter(deck)
    if outside - remaining:
        return cards
    remaining.subtract(outside)
    for c in state.get("command") or []:
        if c.get("owner_seat_id") == state.get("local_seat_id"):
            remaining[c.get("grp_id")] -= 1

    from arenamcp.deck_profile import _resolve

    targets = []
    for grp, count in remaining.items():
        face = _resolve(grp)
        types, _, subtypes = str(face.get("type_line") or "").lower().partition("—")
        if "land" not in types.split() or "creature" in types.split() or not single_face_source(face):
            continue
        pips = frozenset(LAND_PIPS[t] for t in subtypes.split() if t in LAND_PIPS)
        if not pips:
            continue
        rules = str(face.get("oracle_text") or "").lower()
        shock = SHOCK.search(rules)
        # Recognize a known entry cost or delay, including the optional shock payment.
        extra = SHOCK.sub("", rules)
        tapped = re.search(
            r"(?:this land|"
            + re.escape(str(face.get("name") or "").lower())
            + r") enters(?: the battlefield)? tapped\.",
            extra,
        )
        if tapped:
            extra = extra[: tapped.start()] + extra[tapped.end() :]
        extra = re.sub(
            r"when (?:this land|"
            + re.escape(str(face.get("name") or "").lower())
            + r") enters(?: the battlefield)?,\s*surveil \d+\.(?: \([^)]*\))?",
            "",
            extra,
        )
        extra = re.sub(r"(?m)^cycling \{o?\d+\}(?: \([^\n]*\))?[.]?$", "", extra)
        # Only intrinsic/basic mana abilities and reminder text can accompany
        # a verified source. Lands with replacement effects or additional
        # restrictions need their own treatment before promising usable mana.
        extra = re.sub(r"\(?\{o?t\}: add \{o?[wubrg]\}(?:(?:, |,? or )\{o?[wubrg]\})*\.\)?", "", extra)
        if extra.strip() or (not rules.strip() and "basic" not in types.split()):
            continue
        held = tuple(c["instance_id"] for c in raw if c["grp_id"] == grp)
        if count > 0 or held:
            targets.append(
                FetchTarget(
                    grp, face.get("name") or "land", count, pips, 2 if shock else None if tapped else 0, held
                )
            )
    local = state.get("local_seat_id")
    life = next((p.get("life_total") for p in state.get("players") or [] if p.get("seat_id") == local), None)
    if type(life) is not int or life <= 0:
        return cards
    result = []
    for card, match, original in zip(cards, searches, raw, strict=True):
        if match:
            allowed = {LAND_PIPS[t.lower()] for t in match.groups()}
            choices = tuple(t for t in targets if t.colors & allowed and life > 1)
            card = _with_returned(replace(card, fetch_pool=choices, fetch_life=life), set())
        elif card.is_land:
            text = str(original.get("oracle_text") or "").lower()
            entry_life = 2 if SHOCK.search(text) else None if "tapped" in text and "enter" in text else 0
            card = replace(card, entry_life=entry_life)
        result.append(card)
    return result


def _with_returned(card, returned):
    choices = []
    for target in card.fetch_pool:
        count = target.count + sum(i in returned for i in target.in_hand)
        if count > 0:
            choices.append(replace(target, count=count))
    return replace(
        card, fetch_targets=tuple(choices), produces=frozenset().union(*(t.colors for t in choices))
    )


def after_bottom(kept, returned):
    if not returned or not any(card.fetch_pool for card in kept):
        return kept
    return [_with_returned(card, returned) if card.fetch_pool else card for card in kept]


def can_pay(pips, value, lands):
    """Assign both colored and generic payments to distinct lands and available target copies."""
    requirements = sorted(pips, key=len) + [None] * (value - len(pips))
    taken = Counter()

    life = next(land.fetch_life for land in lands if land.fetch_targets is not None)

    def assign(index, used, life_paid, cheapest_entry):
        if index == len(requirements):
            # All but the final land drop can untap before paying on curve.
            return not requirements or (cheapest_entry is not None and life_paid + cheapest_entry < life)
        need = requirements[index]
        for n, land in enumerate(lands):
            if n in used or (need and not land.produces & need):
                continue
            if land.fetch_targets is None:
                cheapest = _cheaper_entry(cheapest_entry, land.entry_life)
                if assign(index + 1, used | {n}, life_paid, cheapest):
                    return True
                continue
            for target in land.fetch_targets:
                if taken[target.grp_id] >= target.count or (need and not target.colors & need):
                    continue
                cost = life_paid + 1
                if cost >= life:
                    continue
                taken[target.grp_id] += 1
                paid = assign(index + 1, used | {n}, cost, _cheaper_entry(cheapest_entry, target.entry_life))
                taken[target.grp_id] -= 1
                if paid:
                    return True
        return False

    return assign(0, set(), 0, None)


def _cheaper_entry(a, b):
    if a is None:
        return b
    return a if b is None else min(a, b)


def _card_type_text(card: dict[str, Any]) -> str:
    tl = str(card.get("type_line") or "")
    ct = " ".join(str(t).removeprefix("CardType_") for t in (card.get("card_types") or ()))
    sub = " ".join(str(s).removeprefix("SubType_") for s in (card.get("subtypes") or ()))
    return f"{tl} {ct} {sub}".lower()


def _clean_oracle(card: dict[str, Any]) -> str:
    from arenamcp.rules_engine import _normalize_mana_symbols

    return _normalize_mana_symbols(re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")))


def is_fetchland(card: dict[str, Any]) -> bool:
    """True for fetchlands that sacrifice themselves to put a searched land onto the battlefield."""
    if not isinstance(card, dict) or "land" not in _card_type_text(card):
        return False
    text = _clean_oracle(card).strip()
    return bool(FETCH.search(text) or _GENERIC_FETCH.search(text))


def is_surveil_land(card: dict[str, Any]) -> bool:
    """True for lands with an enters-the-battlefield Surveil trigger (e.g. Surveil duals)."""
    if not isinstance(card, dict) or "land" not in _card_type_text(card):
        return False
    return bool(_SURVEIL_LAND.search(_clean_oracle(card)))


def _fetch_colors(card: dict[str, Any]) -> frozenset[str]:
    text = _clean_oracle(card)
    match = FETCH.search(text)
    if match:
        return frozenset(LAND_PIPS[t.lower()] for t in match.groups())
    types = {LAND_PIPS[t] for t in LAND_PIPS if re.search(rf"\b{t}\b", text, re.I)}
    return frozenset(types) if types else frozenset("WUBRG")


def _is_instant_speed(card: dict[str, Any]) -> bool:
    type_line = _card_type_text(card)
    if "instant" in type_line:
        return True
    if "land" in type_line:
        return False
    text = re.sub(r"\([^)]*\)", "", _clean_oracle(card))
    return bool(_FLASH_RE.search(text))


def _spell_pips(card: dict[str, Any]) -> tuple[int, set[str]]:
    from arenamcp.mana import mana_cost_to_cmc
    from arenamcp.rules_engine import _normalize_mana_symbols

    cost = _normalize_mana_symbols(str(card.get("mana_cost") or "")).upper()
    cmc = card.get("cmc")
    mv = int(cmc) if isinstance(cmc, (int, float)) else (mana_cost_to_cmc(cost) if cost else 0)
    pips = set(re.findall(r"\{([WUBRG])\}", cost))
    return mv, pips


def _own_permanents(state: dict[str, Any], local: int) -> list[dict[str, Any]]:
    return [
        c
        for c in state.get("battlefield") or []
        if isinstance(c, dict)
        and not c.get("is_phased_out")
        and (c.get("controller_seat_id") or c.get("owner_seat_id")) == local
    ]


def should_hold_fetchland(state: dict[str, Any], fetch_card: dict[str, Any] | None = None) -> str:
    """Return a concise hold reason when an uncracked fetchland should wait on our Main phase.

    Holds fetchlands uncracked on our own Main phase (empty stack, no active Landfall
    trigger) when either:
    - We hold instant-speed interaction (e.g. countermagic, removal, Brainstorm) and no
      main-phase sorcery-speed spell requires cracking the fetchland this turn, or
    - No main-phase spell needs the fetchland's mana this turn (preserving life, hiding
      colors, and keeping an EOT Surveil-dual fetch open).

    Returns ``""`` on opponent's turn, with spells on the stack, with an active Landfall
    trigger, or when a main-phase spell in hand needs the fetchland's mana right now.
    """
    from arenamcp.land_mana import land_colors
    from arenamcp.mana import get_local_seat_id

    local = get_local_seat_id(state)
    turn = state.get("turn") or {}
    phase = str(turn.get("phase") or "").lower()
    if local is None or turn.get("active_player") != local or "main" not in phase or state.get("stack"):
        return ""
    own = _own_permanents(state, local)
    if any(_LANDFALL_TRIGGER.search(_clean_oracle(c)) for c in own if not c.get("removed_abilities")):
        return ""
    if fetch_card is not None:
        if not is_fetchland(fetch_card) or fetch_card.get("is_tapped") or fetch_card.get("is_phased_out"):
            return ""
        fetches = [fetch_card]
    else:
        fetches = [c for c in own if is_fetchland(c) and not c.get("is_tapped")]
    if not fetches:
        return ""

    own_lands = [c for c in own if "land" in _card_type_text(c)]
    untapped_non_fetch = [c for c in own_lands if not c.get("is_tapped") and not is_fetchland(c)]
    non_fetch_colors: set[str] = set()
    for land in untapped_non_fetch:
        non_fetch_colors.update(land_colors(land, own_lands))
    fetch_colors: set[str] = set()
    for fetch in fetches:
        fetch_colors.update(_fetch_colors(fetch))

    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    instants: list[dict[str, Any]] = []
    sorcery_needs_fetch = False
    max_mana = len(untapped_non_fetch) + len(fetches)
    for card in hand:
        if "land" in _card_type_text(card):
            continue
        if _is_instant_speed(card):
            instants.append(card)
            continue
        mv, pips = _spell_pips(card)
        if mv <= 0 or mv > max_mana:
            continue
        missing_pips = pips - non_fetch_colors
        if mv > len(untapped_non_fetch) or (missing_pips and bool(missing_pips & fetch_colors)):
            sorcery_needs_fetch = True
            break

    if sorcery_needs_fetch:
        return ""

    fetch_name = fetches[0].get("name") or "fetchland"
    if instants:
        held_names = ", ".join(dict.fromkeys(str(c.get("name") or "instant") for c in instants[:3]))
        return (
            f"Hold {fetch_name} uncracked: holding instant interaction ({held_names}) with no main-phase "
            "mana requirement; wait for opponent's turn/end step to preserve life, hide colors, pair with "
            "Brainstorm shuffles, or fetch a Surveil dual."
        )
    return (
        f"Hold {fetch_name} uncracked: no main-phase spell needs its mana this turn; crack on opponent's "
        "end step (favoring a Surveil dual when digging) to preserve life and conceal color information."
    )


def _needs_untapped_mana_now(state: dict[str, Any], local: int | None) -> bool:
    if local is None:
        return False
    from arenamcp.land_mana import land_colors

    turn = state.get("turn") or {}
    own = _own_permanents(state, local)
    own_lands = [c for c in own if "land" in _card_type_text(c)]
    untapped_non_fetch = [c for c in own_lands if not c.get("is_tapped") and not is_fetchland(c)]
    non_fetch_colors: set[str] = set()
    for land in untapped_non_fetch:
        non_fetch_colors.update(land_colors(land, own_lands))
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]

    # Responding to a spell/ability on the stack: check whether an instant-speed play needs mana now.
    if state.get("stack"):
        for card in hand:
            if not _is_instant_speed(card):
                continue
            mv, pips = _spell_pips(card)
            if 0 < mv <= len(untapped_non_fetch) + 1 and (
                mv > len(untapped_non_fetch) or bool(pips - non_fetch_colors)
            ):
                return True
        return False

    # Opponent's turn with an empty stack (e.g. opponent's End Step): digging window, no immediate mana needed.
    if turn.get("active_player") not in (None, local):
        return False

    # Our turn with empty stack: check if any spell in hand needs the extra untapped land now.
    for card in hand:
        if "land" in _card_type_text(card):
            continue
        mv, pips = _spell_pips(card)
        if 0 < mv <= len(untapped_non_fetch) + 1 and (
            mv > len(untapped_non_fetch) or bool(pips - non_fetch_colors)
        ):
            return True
    return False


def rank_fetch_targets(
    candidates: Sequence[dict[str, Any]],
    state: dict[str, Any],
    *,
    need_untapped_mana: bool | None = None,
) -> list[dict[str, Any]]:
    """Order candidate fetchland targets for the live timing window.

    - On an empty-mana turn / opponent's end step (``need_untapped_mana=False``),
      favors **Surveil duals** (``Surveil 1``) for free card selection without shock life.
    - When immediate untapped mana is needed (main-phase cast or stack response),
      ranks untapped lands first (preferring 0-life basics/duals over 2-life shocklands
      once color needs are met) and places unconditionally tapped lands last.
    """
    from arenamcp.land_mana import basic_types, enters_tapped, land_colors
    from arenamcp.mana import get_local_seat_id

    local = get_local_seat_id(state)
    need_untapped = (
        _needs_untapped_mana_now(state, local) if need_untapped_mana is None else bool(need_untapped_mana)
    )
    own = _own_permanents(state, local) if local is not None else []
    own_lands = [c for c in own if "land" in _card_type_text(c)]
    controlled_colors: set[str] = set()
    controlled_types: set[str] = set()
    for land in own_lands:
        controlled_colors.update(land_colors(land, own_lands))
        controlled_types.update(basic_types(land))

    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    wanted_colors: set[str] = set()
    for card in hand:
        _, pips = _spell_pips(card)
        wanted_colors.update(pips)
    missing_colors = wanted_colors - controlled_colors
    has_domain = any(
        re.search(r"\bdomain\b|for each basic land type among lands you control", _clean_oracle(c), re.I)
        for c in (*hand, *own)
    )

    def _entry_profile(card: dict[str, Any]) -> tuple[bool, int]:
        text = _clean_oracle(card)
        if SHOCK.search(text):
            return True, 2
        if enters_tapped(card, own_lands):
            return False, 0
        return True, 0

    def _sort_key(card: dict[str, Any]) -> tuple[int, int, int, int, int, int, str]:
        colors = set(land_colors(card, own_lands))
        btypes = basic_types(card)
        surveil = int(is_surveil_land(card))
        can_enter_untapped, life_cost = _entry_profile(card)
        fixes_missing = len(colors & missing_colors)
        covers_wanted = len(colors & wanted_colors)
        adds_domain = len(btypes - controlled_types) if has_domain else 0
        if not need_untapped:
            # Empty-mana / EOT digging: favor Surveil duals, then missing colors / Domain / duals, save shock life.
            return (
                -surveil,
                -fixes_missing,
                -adds_domain,
                -len(colors),
                -covers_wanted,
                life_cost,
                str(card.get("name") or ""),
            )
        # Immediate mana needed: must enter untapped; prefer 0-life entry when color needs are satisfied.
        return (
            0 if can_enter_untapped else 1,
            -fixes_missing,
            -covers_wanted,
            life_cost,
            -adds_domain,
            -len(colors),
            str(card.get("name") or ""),
        )

    return sorted(candidates, key=_sort_key)


def prefer_surveil_fetch_target(
    candidates: Sequence[dict[str, Any]],
    state: dict[str, Any],
    *,
    need_untapped_mana: bool | None = None,
) -> dict[str, Any] | None:
    """Return the top Surveil dual when EOT/empty-mana digging favors Surveil over an untapped land."""
    from arenamcp.mana import get_local_seat_id

    local = get_local_seat_id(state)
    need_untapped = (
        _needs_untapped_mana_now(state, local) if need_untapped_mana is None else bool(need_untapped_mana)
    )
    if need_untapped:
        return None
    ranked = rank_fetch_targets(candidates, state, need_untapped_mana=False)
    if ranked and is_surveil_land(ranked[0]):
        return ranked[0]
    return None
