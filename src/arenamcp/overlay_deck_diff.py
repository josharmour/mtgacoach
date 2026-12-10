"""Live Limited deckbuilder diff engine (ADD / CUT / KEEP and basic land deltas).

Compares the player's live maindeck and sideboard/pool against a recommended
40-card build and emits an :class:`arenamcp.overlay_models.OverlayFrame` with
per-card badges, basic land adjustments, and a progress summary banner.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Mapping, Sequence
from typing import Any

from arenamcp.draft_grades import grade_rank, normalize_grade
from arenamcp.overlay_models import (
    DeckBuildBadge,
    DeckBuildSummary,
    OverlayBanner,
    OverlayFrame,
    OverlayRect,
)

BASIC_LAND_ORDER: tuple[str, ...] = ("Plains", "Island", "Swamp", "Mountain", "Forest")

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


def _to_counter_and_names(source: Any) -> tuple[Counter[int], dict[int, str]]:
    """Coerce a mapping, grp_id list, or ``[{"grp_id", "count"}]`` list into ``Counter[int]``."""
    counts: Counter[int] = Counter()
    names: dict[int, str] = {}
    if source is None:
        return counts, names

    if isinstance(source, Mapping):
        for raw_gid, raw_cnt in source.items():
            gid = _safe_int(raw_gid, 0)
            cnt = _safe_int(raw_cnt, 0)
            if gid > 0 and cnt > 0:
                counts[gid] += cnt
        return counts, names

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
                )
            )
    return badges, True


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


def build_deckbuild_overlay_frame(
    recommended_main: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    recommended_lands: Mapping[str, int] | None,
    current_main: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    current_sideboard: Mapping[int, int] | Sequence[int] | Sequence[Mapping[str, Any]],
    *,
    card_names: Mapping[int, str] | None = None,
    card_grades: Mapping[int, str] | None = None,
    card_gih_wr: Mapping[int, float | None] | None = None,
    cut_reasons: Mapping[int, str] | None = None,
    basic_land_grp_ids: Mapping[int, str] | None = None,
    event: str = "",
    archetype: str = "",
    target_total: int = 40,
    selected_option: int = 0,
    option_labels: Sequence[str] = (),
    bridge_positions: Any = None,
    screen_size: tuple[int, int] | None = None,
    seq: int = 0,
) -> OverlayFrame:
    """Compute live ADD / CUT / KEEP badges, basic land deltas, and deckbuilder progress."""
    rec_raw, rec_embedded_names = _to_counter_and_names(recommended_main)
    cur_main_raw, main_embedded_names = _to_counter_and_names(current_main)
    cur_sb_raw, sb_embedded_names = _to_counter_and_names(current_sideboard)

    names_map: dict[int, str] = {}
    names_map.update(sb_embedded_names)
    names_map.update(main_embedded_names)
    names_map.update(rec_embedded_names)
    if card_names:
        for gid, cname in card_names.items():
            clean_id = _safe_int(gid, 0)
            if clean_id > 0 and str(cname or "").strip():
                names_map[clean_id] = str(cname).strip()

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
    reasons_map = cut_reasons or {}

    tiles_by_key, pos_screen_size = _unpack_tile_positions(bridge_positions)
    effective_screen = screen_size or pos_screen_size
    matched_any_rect = False

    add_badges: list[DeckBuildBadge] = []
    cut_badges: list[DeckBuildBadge] = []
    keep_badges: list[DeckBuildBadge] = []

    nonbasic_to_add = 0
    nonbasic_to_cut = 0

    all_nonbasic_ids = sorted(set(rec_nonbasic) | set(cur_main_nonbasic) | set(cur_sb_nonbasic))
    for gid in all_nonbasic_ids:
        target = rec_nonbasic.get(gid, 0)
        in_main = cur_main_nonbasic.get(gid, 0)
        cname = names_map.get(gid, f"Card {gid}")
        grade = normalize_grade(grades_map.get(gid, ""))
        gih_wr = wr_map.get(gid)

        add_count = max(0, target - in_main)
        cut_count = max(0, in_main - target)
        keep_count = min(in_main, target)

        nonbasic_to_add += add_count
        nonbasic_to_cut += cut_count

        if add_count > 0:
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
                reason="",
                tile_queue=sb_queue,
            )
            add_badges.extend(emitted)
            matched_any_rect = matched_any_rect or hit

        if cut_count > 0:
            raw_reason = str(reasons_map.get(gid) or "").strip()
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
                reason=short_reason,
                tile_queue=main_queue,
            )
            cut_badges.extend(emitted)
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
                    )
                )

    # Sort badges cleanly: strongest adds first, weakest cuts first, then keeps.
    add_badges.sort(
        key=lambda b: (-grade_rank(b.grade), -(b.gih_wr if b.gih_wr is not None else -1.0), b.name.lower())
    )
    cut_badges.sort(
        key=lambda b: (grade_rank(b.grade), b.gih_wr if b.gih_wr is not None else 2.0, b.name.lower())
    )
    keep_badges.sort(
        key=lambda b: (-grade_rank(b.grade), -(b.gih_wr if b.gih_wr is not None else -1.0), b.name.lower())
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

    current_total = sum(cur_main_nonbasic.values()) + sum(current_basics.values())
    to_add = nonbasic_to_add + land_to_add
    to_cut = nonbasic_to_cut + land_to_cut
    safe_target = max(1, _safe_int(target_total, 40))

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
    )

    prefix = archetype.strip() or event.strip() or "Limited Deck"
    is_ready = to_add == 0 and to_cut == 0 and current_total == safe_target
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
