"""Live Limited, BO3 Sideboard, and Constructed deckbuilder diff engine.

Compares the player's live maindeck and sideboard/pool against a target
build and emits an :class:`arenamcp.overlay_models.OverlayFrame` with
per-card badges, basic land adjustments, role-prioritized ordering, and
a progress summary banner.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Mapping, Sequence
from typing import Any

from arenamcp.draft_grades import grade_rank, normalize_grade
from arenamcp.overlay_models import (
    VALID_DECKBUILD_VARIANTS,
    DeckBuildBadge,
    DeckBuildSummary,
    OverlayBanner,
    OverlayFrame,
    OverlayRect,
)

BASIC_LAND_ORDER: tuple[str, ...] = ("Plains", "Island", "Swamp", "Mountain", "Forest")
_BOMB_GRADES: frozenset[str] = frozenset({"A+", "A", "A-"})

_BASIC_LAND_ALIASES: dict[str, str] = {
    "w": "Plains",
    "plains": "Plains",
    "snow-covered plains": "Plains",
    "u": "Island",
    "island": "Island",
    "islands": "Island",
    "snow-covered island": "Island",
    "b": "Swamp",
    "swamp": "Swamp",
    "swamps": "Swamp",
    "snow-covered swamp": "Swamp",
    "r": "Mountain",
    "mountain": "Mountain",
    "mountains": "Mountain",
    "snow-covered mountain": "Mountain",
    "g": "Forest",
    "forest": "Forest",
    "forests": "Forest",
    "snow-covered forest": "Forest",
}


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_basic_land_name(raw: Any) -> str | None:
    """Normalize a basic land name or color letter to canonical WUBRG singular name."""
    key = str(raw or "").strip().lower()
    return _BASIC_LAND_ALIASES.get(key)


def _normalize_zone_name(raw: Any) -> str:
    low = str(raw or "").strip().lower()
    if low in ("main", "maindeck", "main_deck", "deck"):
        return "main_deck"
    return "sideboard"


def _normalize_role_tag(raw: Any) -> str:
    clean = str(raw or "").strip()
    if not clean:
        return ""
    low = clean.lower()
    if low == "bomb":
        return "Bomb"
    if low == "removal":
        return "Removal"
    return clean


def _to_counter_names_and_roles(
    source: Any,
) -> tuple[Counter[int], dict[int, str], dict[int, str]]:
    """Coerce a mapping, grp_id list, or ``[{"grp_id", "count"}]`` list into counts, names, roles."""
    counts: Counter[int] = Counter()
    names: dict[int, str] = {}
    roles: dict[int, str] = {}
    if source is None:
        return counts, names, roles

    if isinstance(source, Mapping):
        for raw_gid, raw_cnt in source.items():
            gid = _safe_int(raw_gid, 0)
            cnt = _safe_int(raw_cnt, 0)
            if gid > 0 and cnt > 0:
                counts[gid] += cnt
        return counts, names, roles

    if isinstance(source, Sequence) and not isinstance(source, (str, bytes)):
        for item in source:
            if isinstance(item, int) and not isinstance(item, bool):
                if item > 0:
                    counts[item] += 1
            elif isinstance(item, Mapping):
                gid = _safe_int(item.get("grp_id") or item.get("id") or item.get("card_id"), 0)
                cnt = _safe_int(item.get("count") if "count" in item else item.get("quantity", 1), 1)
                if gid > 0 and cnt > 0:
                    counts[gid] += cnt
                    raw_name = str(item.get("name") or "").strip()
                    if raw_name and gid not in names:
                        names[gid] = raw_name
                    raw_role = _normalize_role_tag(item.get("role_tag") or item.get("role"))
                    if raw_role and gid not in roles:
                        roles[gid] = raw_role
    return counts, names, roles


def _to_counter_and_names(source: Any) -> tuple[Counter[int], dict[int, str]]:
    """Coerce a mapping, grp_id list, or ``[{"grp_id", "count"}]`` list into ``Counter[int]``."""
    counts, names, _roles = _to_counter_names_and_roles(source)
    return counts, names


def _unpack_tile_positions(
    positions: Any,
) -> tuple[dict[tuple[int, str], deque[OverlayRect]], tuple[int, int] | None]:
    """Group visible deckbuilder tile rects by ``(grp_id, zone)`` preserving copy order."""
    by_key: dict[tuple[int, str], deque[OverlayRect]] = {}
    screen_size: tuple[int, int] | None = None

    if positions is None:
        return by_key, screen_size

    raw_cards: Any = positions
    if isinstance(positions, Mapping) and "cards" in positions:
        sw = _safe_int(positions.get("screen_w") or positions.get("width"), 0)
        sh = _safe_int(positions.get("screen_h") or positions.get("height"), 0)
        if sw > 0 and sh > 0:
            screen_size = (sw, sh)
        raw_cards = positions.get("cards")

    if isinstance(raw_cards, Sequence) and not isinstance(raw_cards, (str, bytes)):
        for entry in raw_cards:
            if not isinstance(entry, Mapping):
                continue
            gid = _safe_int(entry.get("grp_id"), 0)
            if gid <= 0:
                continue
            rect = OverlayRect.from_dict(entry)
            if rect is None or rect.is_empty:
                continue
            zone = _normalize_zone_name(entry.get("zone"))
            by_key.setdefault((gid, zone), deque()).append(rect)

    return by_key, screen_size


def _assign_delta_badges(
    *,
    grp_id: int,
    name: str,
    action: str,
    count: int,
    sign: int,
    zone: str,
    grade: str,
    gih_wr: float | None,
    role_tag: str,
    reason: str,
    tile_queue: deque[OverlayRect],
) -> tuple[list[DeckBuildBadge], bool]:
    """Attach available tile rects to an add/cut delta, handling stacked and unstacked copies."""
    if count <= 0:
        return [], False

    if not tile_queue:
        return [
            DeckBuildBadge(
                grp_id=grp_id,
                name=name,
                action=action,
                delta=sign * count,
                zone=zone,
                grade=grade,
                gih_wr=gih_wr,
                reason=reason,
                rect=None,
                role_tag=role_tag,
            )
        ], False

    if len(tile_queue) == 1:
        rect = tile_queue.popleft()
        return [
            DeckBuildBadge(
                grp_id=grp_id,
                name=name,
                action=action,
                delta=sign * count,
                zone=zone,
                grade=grade,
                gih_wr=gih_wr,
                reason=reason,
                rect=rect,
                role_tag=role_tag,
            )
        ], True

    badges: list[DeckBuildBadge] = []
    if len(tile_queue) >= count:
        for _ in range(count):
            rect = tile_queue.popleft()
            badges.append(
                DeckBuildBadge(
                    grp_id=grp_id,
                    name=name,
                    action=action,
                    delta=sign,
                    zone=zone,
                    grade=grade,
                    gih_wr=gih_wr,
                    reason=reason,
                    rect=rect,
                    role_tag=role_tag,
                )
            )
    else:
        slots = len(tile_queue)
        remaining = count
        for idx in range(slots):
            rect = tile_queue.popleft()
            take = 1 if idx < slots - 1 else remaining
            remaining -= take
            badges.append(
                DeckBuildBadge(
                    grp_id=grp_id,
                    name=name,
                    action=action,
                    delta=sign * take,
                    zone=zone,
                    grade=grade,
                    gih_wr=gih_wr,
                    reason=reason,
                    rect=rect,
                    role_tag=role_tag,
                )
            )
    return badges, True


def _add_priority_rank(badge: DeckBuildBadge) -> int:
    """Sort key tier: Bombs (0) -> Removal (1) -> other cards (2)."""
    role_low = badge.role_tag.lower()
    if role_low == "bomb" or badge.grade in _BOMB_GRADES:
        return 0
    if role_low == "removal":
        return 1
    return 2


def _format_land_subtitle(land_deltas: Sequence[dict[str, Any]]) -> str:
    if not land_deltas:
        return ""
    targets = [f"{item['target']} {item['name']}" for item in land_deltas if item["target"] > 0]
    changes: list[str] = []
    for item in land_deltas:
        diff = item["target"] - item["current"]
        if diff > 0:
            changes.append(f"+{diff} {item['name']}")
        elif diff < 0:
            changes.append(f"{diff} {item['name']}")
    target_str = " / ".join(targets) if targets else "0 basics"
    if changes:
        return f"Lands: {target_str} ({', '.join(changes)})"
    return f"Lands: {target_str}"


def _format_swap_summary(
    add_totals: Sequence[tuple[str, int]],
    cut_totals: Sequence[tuple[str, int]],
    land_deltas: Sequence[dict[str, Any]],
    *,
    empty_text: str,
    max_items_per_side: int = 3,
) -> str:
    """Format a compact ``+2 Cut Down, −2 Stock Up`` swap summary from actual card deltas."""
    adds: list[tuple[str, int]] = [(name, cnt) for name, cnt in add_totals if cnt > 0]
    cuts: list[tuple[str, int]] = [(name, cnt) for name, cnt in cut_totals if cnt > 0]
    for item in land_deltas:
        diff = item["target"] - item["current"]
        if diff > 0:
            adds.append((item["name"], diff))
        elif diff < 0:
            cuts.append((item["name"], -diff))

    if not adds and not cuts:
        return empty_text

    parts: list[str] = []
    shown_adds = adds[:max_items_per_side]
    shown_cuts = cuts[:max_items_per_side]
    for name, cnt in shown_adds:
        parts.append(f"+{cnt} {name}")
    for name, cnt in shown_cuts:
        parts.append(f"−{cnt} {name}")

    overflow = (len(adds) - len(shown_adds)) + (len(cuts) - len(shown_cuts))
    if overflow > 0:
        parts.append(f"+{overflow} more")
    return ", ".join(parts)


def _format_matchup_label(
    *,
    game_number: int = 2,
    opponent_archetype: str = "",
    play_draw: str = "",
) -> str:
    game_num = _safe_int(game_number, 0)
    opp = str(opponent_archetype or "").strip()
    pd_raw = str(play_draw or "").strip()
    pd_low = pd_raw.lower()
    if pd_low in ("play", "on play", "on the play"):
        pd_tag = "(On Play)"
    elif pd_low in ("draw", "on draw", "on the draw"):
        pd_tag = "(On Draw)"
    elif pd_raw:
        pd_tag = f"({pd_raw})"
    else:
        pd_tag = ""

    if game_num > 0 and opp:
        base = f"Game {game_num} vs {opp}"
    elif game_num > 0:
        base = f"Game {game_num} Sideboard"
    elif opp:
        base = f"vs {opp}"
    else:
        base = "Sideboard Plan"
    return f"{base} {pd_tag}".strip()


def _prepare_archetype_options(
    archetype_options: Sequence[Mapping[str, Any]] | None,
    selected_option: int,
) -> tuple[dict[str, Any], ...]:
    if not archetype_options:
        return ()
    raw_items = [dict(opt) for opt in archetype_options if isinstance(opt, Mapping)]
    if not raw_items:
        return ()
    has_explicit_selected = any("selected" in item for item in raw_items)
    if not has_explicit_selected:
        sel = selected_option if 0 <= selected_option < len(raw_items) else 0
        for idx, item in enumerate(raw_items):
            item["selected"] = idx == sel
    return tuple(raw_items)


def build_deckbuild_overlay_frame(
    recommended_main: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    recommended_lands: Mapping[str, int] | None,
    current_main: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    current_sideboard: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    *,
    card_names: Mapping[int, str] | None = None,
    card_grades: Mapping[int, str] | None = None,
    card_gih_wr: Mapping[int, float | None] | None = None,
    card_roles: Mapping[int, str] | None = None,
    cut_reasons: Mapping[int, str] | None = None,
    add_reasons: Mapping[int, str] | None = None,
    basic_land_grp_ids: Mapping[int, str] | None = None,
    event: str = "",
    archetype: str = "",
    target_total: int = 40,
    selected_option: int = 0,
    option_labels: Sequence[str] = (),
    variant: str = "limited",
    matchup_label: str = "",
    swap_summary: str = "",
    archetype_options: Sequence[Mapping[str, Any]] | None = None,
    bridge_positions: Any = None,
    screen_size: tuple[int, int] | None = None,
    seq: int = 0,
) -> OverlayFrame:
    """Compute live ADD / CUT / KEEP badges, basic land deltas, and deckbuilder progress."""
    rec_raw, rec_embedded_names, rec_embedded_roles = _to_counter_names_and_roles(recommended_main)
    cur_main_raw, main_embedded_names, main_embedded_roles = _to_counter_names_and_roles(current_main)
    cur_sb_raw, sb_embedded_names, sb_embedded_roles = _to_counter_names_and_roles(current_sideboard)

    names_map: dict[int, str] = {}
    names_map.update(sb_embedded_names)
    names_map.update(main_embedded_names)
    names_map.update(rec_embedded_names)
    if card_names:
        for gid, cname in card_names.items():
            clean_id = _safe_int(gid, 0)
            if clean_id > 0 and str(cname or "").strip():
                names_map[clean_id] = str(cname).strip()

    roles_map: dict[int, str] = {}
    roles_map.update(sb_embedded_roles)
    roles_map.update(main_embedded_roles)
    roles_map.update(rec_embedded_roles)
    if card_roles:
        for gid, raw_role in card_roles.items():
            clean_id = _safe_int(gid, 0)
            norm_role = _normalize_role_tag(raw_role)
            if clean_id > 0 and norm_role:
                roles_map[clean_id] = norm_role

    basic_id_map: dict[int, str] = {}
    if basic_land_grp_ids:
        for gid, bname in basic_land_grp_ids.items():
            clean_id = _safe_int(gid, 0)
            norm_b = normalize_basic_land_name(bname)
            if clean_id > 0 and norm_b:
                basic_id_map[clean_id] = norm_b

    def _basic_for_gid(gid: int) -> str | None:
        if gid in basic_id_map:
            return basic_id_map[gid]
        return normalize_basic_land_name(names_map.get(gid))

    # Separate basic lands from nonbasic spells/lands.
    rec_nonbasic: Counter[int] = Counter()
    rec_basics_from_main: Counter[str] = Counter()
    for gid, cnt in rec_raw.items():
        bname = _basic_for_gid(gid)
        if bname:
            rec_basics_from_main[bname] += cnt
        else:
            rec_nonbasic[gid] += cnt

    target_basics: Counter[str] = Counter()
    if recommended_lands:
        for raw_key, raw_cnt in recommended_lands.items():
            bname = normalize_basic_land_name(raw_key)
            cnt = _safe_int(raw_cnt, 0)
            if bname and cnt > 0:
                target_basics[bname] += cnt
    for bname, cnt in rec_basics_from_main.items():
        if bname not in target_basics and cnt > 0:
            target_basics[bname] = cnt

    cur_main_nonbasic: Counter[int] = Counter()
    current_basics: Counter[str] = Counter()
    for gid, cnt in cur_main_raw.items():
        bname = _basic_for_gid(gid)
        if bname:
            current_basics[bname] += cnt
        else:
            cur_main_nonbasic[gid] += cnt

    cur_sb_nonbasic: Counter[int] = Counter()
    for gid, cnt in cur_sb_raw.items():
        if not _basic_for_gid(gid):
            cur_sb_nonbasic[gid] += cnt

    grades_map = card_grades or {}
    wr_map = card_gih_wr or {}
    cut_reasons_map = cut_reasons or {}
    add_reasons_map = add_reasons or {}

    tiles_by_key, pos_screen_size = _unpack_tile_positions(bridge_positions)
    effective_screen = screen_size or pos_screen_size
    matched_any_rect = False

    add_badges: list[DeckBuildBadge] = []
    cut_badges: list[DeckBuildBadge] = []
    keep_badges: list[DeckBuildBadge] = []
    add_card_totals: list[tuple[int, str, int, DeckBuildBadge]] = []
    cut_card_totals: list[tuple[int, str, int, DeckBuildBadge]] = []

    nonbasic_to_add = 0
    nonbasic_to_cut = 0

    all_nonbasic_ids = sorted(set(rec_nonbasic) | set(cur_main_nonbasic) | set(cur_sb_nonbasic))
    for gid in all_nonbasic_ids:
        target = rec_nonbasic.get(gid, 0)
        in_main = cur_main_nonbasic.get(gid, 0)
        cname = names_map.get(gid, f"Card {gid}")
        grade = normalize_grade(grades_map.get(gid, ""))
        gih_wr = wr_map.get(gid)
        role_tag = roles_map.get(gid, "")
        if not role_tag and (grade in _BOMB_GRADES or (gih_wr is not None and gih_wr >= 0.60)):
            role_tag = "Bomb"

        add_count = max(0, target - in_main)
        cut_count = max(0, in_main - target)
        keep_count = min(in_main, target)

        nonbasic_to_add += add_count
        nonbasic_to_cut += cut_count

        if add_count > 0:
            raw_add_reason = str(add_reasons_map.get(gid) or "").strip()
            short_add_reason = raw_add_reason[:48].strip()
            sb_queue = tiles_by_key.get((gid, "sideboard"), deque())
            emitted, hit = _assign_delta_badges(
                grp_id=gid,
                name=cname,
                action="add",
                count=add_count,
                sign=1,
                zone="sideboard",
                grade=grade,
                gih_wr=gih_wr,
                role_tag=role_tag,
                reason=short_add_reason,
                tile_queue=sb_queue,
            )
            add_badges.extend(emitted)
            if emitted:
                add_card_totals.append((gid, cname, add_count, emitted[0]))
            matched_any_rect = matched_any_rect or hit

        if cut_count > 0:
            raw_reason = str(cut_reasons_map.get(gid) or "").strip()
            if not raw_reason and gih_wr is not None and gih_wr < 0.52:
                raw_reason = "low WR"
            short_reason = raw_reason[:48].strip()
            main_queue = tiles_by_key.get((gid, "main_deck"), deque())
            emitted, hit = _assign_delta_badges(
                grp_id=gid,
                name=cname,
                action="cut",
                count=cut_count,
                sign=-1,
                zone="main_deck",
                grade=grade,
                gih_wr=gih_wr,
                role_tag=role_tag,
                reason=short_reason,
                tile_queue=main_queue,
            )
            cut_badges.extend(emitted)
            if emitted:
                cut_card_totals.append((gid, cname, cut_count, emitted[0]))
            matched_any_rect = matched_any_rect or hit

        if keep_count > 0:
            main_queue = tiles_by_key.get((gid, "main_deck"), deque())
            if main_queue:
                while main_queue:
                    rect = main_queue.popleft()
                    matched_any_rect = True
                    keep_badges.append(
                        DeckBuildBadge(
                            grp_id=gid,
                            name=cname,
                            action="keep",
                            delta=0,
                            zone="main_deck",
                            grade=grade,
                            gih_wr=gih_wr,
                            reason="",
                            rect=rect,
                            role_tag=role_tag,
                        )
                    )
            elif cut_count == 0:
                keep_badges.append(
                    DeckBuildBadge(
                        grp_id=gid,
                        name=cname,
                        action="keep",
                        delta=0,
                        zone="main_deck",
                        grade=grade,
                        gih_wr=gih_wr,
                        reason="",
                        rect=None,
                        role_tag=role_tag,
                    )
                )

    # Sort badges cleanly: Bombs -> Removal -> highest grade -> highest GIH WR -> name for adds;
    # weakest cuts first; strongest keeps first.
    add_badges.sort(
        key=lambda b: (
            _add_priority_rank(b),
            -grade_rank(b.grade),
            -(b.gih_wr if b.gih_wr is not None else -1.0),
            b.name.lower(),
        )
    )
    cut_badges.sort(
        key=lambda b: (grade_rank(b.grade), b.gih_wr if b.gih_wr is not None else 2.0, b.name.lower())
    )
    keep_badges.sort(
        key=lambda b: (
            _add_priority_rank(b),
            -grade_rank(b.grade),
            -(b.gih_wr if b.gih_wr is not None else -1.0),
            b.name.lower(),
        )
    )
    all_badges = tuple(add_badges + cut_badges + keep_badges)

    land_deltas: list[dict[str, Any]] = []
    land_to_add = 0
    land_to_cut = 0
    for bname in BASIC_LAND_ORDER:
        cur = current_basics.get(bname, 0)
        tgt = target_basics.get(bname, 0)
        if cur > 0 or tgt > 0:
            land_deltas.append({"name": bname, "current": cur, "target": tgt})
            if tgt > cur:
                land_to_add += tgt - cur
            elif cur > tgt:
                land_to_cut += cur - tgt

    current_spells = sum(cur_main_nonbasic.values())
    target_spells = sum(rec_nonbasic.values())
    current_lands = sum(current_basics.values())
    target_lands = sum(target_basics.values())

    current_total = current_spells + current_lands
    to_add = nonbasic_to_add + land_to_add
    to_cut = nonbasic_to_cut + land_to_cut
    safe_target = max(1, _safe_int(target_total, 40))

    norm_variant = str(variant or "limited").strip().lower()
    if norm_variant not in VALID_DECKBUILD_VARIANTS:
        norm_variant = "limited"

    resolved_swap_summary = str(swap_summary or "").strip()
    if not resolved_swap_summary and norm_variant in ("sideboard", "constructed"):
        sorted_add_totals = [
            (name, cnt)
            for _gid, name, cnt, _b in sorted(
                add_card_totals,
                key=lambda item: (
                    _add_priority_rank(item[3]),
                    -item[2],
                    -grade_rank(item[3].grade),
                    item[1].lower(),
                ),
            )
        ]
        sorted_cut_totals = [
            (name, cnt)
            for _gid, name, cnt, _b in sorted(
                cut_card_totals,
                key=lambda item: (-item[2], grade_rank(item[3].grade), item[1].lower()),
            )
        ]
        empty_label = (
            f"No swaps — Keep current {safe_target}"
            if norm_variant == "sideboard"
            else f"No changes — Matches target {safe_target}"
        )
        resolved_swap_summary = _format_swap_summary(
            sorted_add_totals,
            sorted_cut_totals,
            land_deltas,
            empty_text=empty_label,
        )

    prepared_options = _prepare_archetype_options(archetype_options, selected_option)

    summary = DeckBuildSummary(
        event=event,
        archetype=archetype,
        current_total=current_total,
        target_total=safe_target,
        to_add=to_add,
        to_cut=to_cut,
        land_deltas=tuple(land_deltas),
        selected_option=selected_option,
        option_labels=tuple(option_labels),
        variant=norm_variant,
        matchup_label=matchup_label,
        swap_summary=resolved_swap_summary,
        current_spells=current_spells,
        target_spells=target_spells,
        current_lands=current_lands,
        target_lands=target_lands,
        archetype_options=prepared_options,
    )

    is_ready = to_add == 0 and to_cut == 0 and current_total == safe_target
    if norm_variant == "sideboard":
        prefix = matchup_label.strip() or archetype.strip() or event.strip() or "Sideboard Plan"
        if is_ready:
            title = f"{prefix} · {current_total}/{safe_target} · Ready"
            accent = "green"
        else:
            title_parts = [prefix, f"{current_total}/{safe_target}"]
            if to_add > 0:
                title_parts.append(f"In {to_add}")
            if to_cut > 0:
                title_parts.append(f"Out {to_cut}")
            title = " · ".join(title_parts)
            accent = "amber" if to_cut > 0 else "cyan"
        subtitle = resolved_swap_summary or _format_land_subtitle(land_deltas)
    elif norm_variant == "constructed":
        prefix = archetype.strip() or event.strip() or "Constructed Deck"
        if is_ready:
            title = f"{prefix} · {current_total}/{safe_target} · Ready"
            accent = "green"
        else:
            title_parts = [prefix, f"{current_total}/{safe_target}"]
            if to_add > 0:
                title_parts.append(f"+{to_add}")
            if to_cut > 0:
                title_parts.append(f"−{to_cut}")
            title = " · ".join(title_parts)
            accent = "amber" if to_cut > 0 else "cyan"
        subtitle = resolved_swap_summary or _format_land_subtitle(land_deltas)
    else:
        prefix = archetype.strip() or event.strip() or "Limited Deck"
        if is_ready:
            title = f"{prefix} · {current_total}/{safe_target} · Ready"
            accent = "green"
        else:
            title_parts = [prefix, f"{current_total}/{safe_target}"]
            if to_add > 0:
                title_parts.append(f"Add {to_add}")
            if to_cut > 0:
                title_parts.append(f"Cut {to_cut}")
            title = " · ".join(title_parts)
            accent = "amber" if to_cut > 0 else "cyan"
        subtitle = _format_land_subtitle(land_deltas)

    banner = OverlayBanner(title=title, subtitle=subtitle, accent=accent)

    geometry_source = "bridge" if matched_any_rect else "callout"
    return OverlayFrame(
        mode="deckbuild",
        seq=seq,
        geometry_source=geometry_source,
        screen_size=effective_screen,
        banner=banner,
        deckbuild_badges=all_badges,
        deckbuild_summary=summary,
    )


def build_sideboard_overlay_frame(
    recommended_main: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    current_main: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    current_sideboard: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    *,
    card_names: Mapping[int, str] | None = None,
    card_grades: Mapping[int, str] | None = None,
    card_gih_wr: Mapping[int, float | None] | None = None,
    card_roles: Mapping[int, str] | None = None,
    cut_reasons: Mapping[int, str] | None = None,
    add_reasons: Mapping[int, str] | None = None,
    basic_land_grp_ids: Mapping[int, str] | None = None,
    opponent_archetype: str = "",
    game_number: int = 2,
    play_draw: str = "",
    reason: str = "",
    bridge_positions: Any = None,
    screen_size: tuple[int, int] | None = None,
    seq: int = 0,
) -> OverlayFrame:
    """Build a BO3 sideboarding overlay frame with ``+IN`` / ``−OUT`` diffs and matchup summary."""
    rec_counts, _rec_names, _rec_roles = _to_counter_names_and_roles(recommended_main)
    target_total = max(1, sum(rec_counts.values()))
    matchup = _format_matchup_label(
        game_number=game_number,
        opponent_archetype=opponent_archetype,
        play_draw=play_draw,
    )
    frame = build_deckbuild_overlay_frame(
        recommended_main,
        None,
        current_main,
        current_sideboard,
        card_names=card_names,
        card_grades=card_grades,
        card_gih_wr=card_gih_wr,
        card_roles=card_roles,
        cut_reasons=cut_reasons,
        add_reasons=add_reasons,
        basic_land_grp_ids=basic_land_grp_ids,
        archetype=opponent_archetype.strip(),
        target_total=target_total,
        variant="sideboard",
        matchup_label=matchup,
        bridge_positions=bridge_positions,
        screen_size=screen_size,
        seq=seq,
    )
    clean_reason = " ".join(str(reason or "").split()).strip()
    if clean_reason and frame.banner is not None:
        banner = OverlayBanner(
            title=frame.banner.title,
            subtitle=clean_reason[:120].strip(),
            accent=frame.banner.accent,
        )
        return OverlayFrame(
            mode=frame.mode,
            seq=frame.seq,
            geometry_source=frame.geometry_source,
            expires_at=frame.expires_at,
            screen_size=frame.screen_size,
            banner=banner,
            deckbuild_badges=frame.deckbuild_badges,
            deckbuild_summary=frame.deckbuild_summary,
        )
    return frame


def build_constructed_diff_overlay_frame(
    target_main: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    current_main: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    current_sideboard: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]] = (),
    *,
    deck_name: str = "",
    card_names: Mapping[int, str] | None = None,
    card_roles: Mapping[int, str] | None = None,
    swap_reasons: Mapping[int, str] | None = None,
    bridge_positions: Any = None,
    screen_size: tuple[int, int] | None = None,
    seq: int = 0,
) -> OverlayFrame:
    """Build a Constructed flex-slot tuning diff overlay frame (60-card or 100-card decks)."""
    target_counts, _target_names, _target_roles = _to_counter_names_and_roles(target_main)
    target_total = max(1, sum(target_counts.values()))
    return build_deckbuild_overlay_frame(
        target_main,
        None,
        current_main,
        current_sideboard,
        card_names=card_names,
        card_roles=card_roles,
        cut_reasons=swap_reasons,
        add_reasons=swap_reasons,
        archetype=deck_name.strip() or "Constructed Deck",
        target_total=target_total,
        variant="constructed",
        bridge_positions=bridge_positions,
        screen_size=screen_size,
        seq=seq,
    )
