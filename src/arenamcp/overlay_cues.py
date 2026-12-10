"""Match coaching cue extractor: structured actions and free-form advice text.

Converts structured turn/decision actions or natural-language coaching advice
against a live ``GameState`` snapshot into a compact, clutter-capped
:class:`arenamcp.overlay_models.OverlayFrame` with card highlights, directed
combat/targeting arrows, and log-only callout chips.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from arenamcp.overlay_models import (
    BoardArrow,
    MatchCallout,
    MatchHighlight,
    OverlayBanner,
    OverlayFrame,
    OverlayPoint,
    OverlayRect,
    empty_overlay_frame,
    normalize_cue_source,
)

DEFAULT_OPPONENT_FACE = OverlayPoint(0.50, 0.11)
DEFAULT_LOCAL_FACE = OverlayPoint(0.50, 0.85)

_ROLE_PRIORITY: dict[str, int] = {
    "attack": 6,
    "block": 6,
    "play": 5,
    "activate": 5,
    "target": 4,
    "keep": 3,
    "cut": 3,
    "mention": 1,
}

_OPPONENT_FACE_WORDS = frozenset({"opponent", "opponent_face", "opp", "face", "them", "player", "their face"})
_LOCAL_FACE_WORDS = frozenset({"self", "local_face", "you", "yourself", "your face"})

_DAMAGE_NUM_RE = re.compile(r"\b(\d+)\s*(?:dmg|damage)\b", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"(?:(?<=[.!?;\n])\s+|\bthen\b)", re.IGNORECASE)


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _get_field(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return default


def _enum_str(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "value"):
        return str(value.value).strip().lower()
    return str(value).strip().lower()


@dataclass(frozen=True)
class _CardRef:
    instance_id: int
    grp_id: int
    name: str
    zone: str
    controller_seat_id: int | None
    owner_seat_id: int | None
    is_local: bool
    power: int | None
    toughness: int | None
    damage: int
    keywords: tuple[str, ...]
    card_types: tuple[str, ...]
    type_line: str
    is_attacking: bool
    hand_index: int | None
    hand_total: int | None

    @property
    def is_land(self) -> bool:
        if "land" in self.type_line.lower():
            return True
        return any("land" in ct.lower() for ct in self.card_types)

    @property
    def is_planeswalker_or_battle(self) -> bool:
        tl = self.type_line.lower()
        if "planeswalker" in tl or "battle" in tl:
            return True
        return any(
            ct.lower() in ("planeswalker", "battle", "cardtype_planeswalker", "cardtype_battle")
            for ct in self.card_types
        )

    @property
    def has_deathtouch(self) -> bool:
        return any("deathtouch" in kw for kw in self.keywords)

    @property
    def has_indestructible(self) -> bool:
        return any("indestructible" in kw for kw in self.keywords)

    @property
    def has_first_strike(self) -> bool:
        return any("first strike" in kw or "double strike" in kw for kw in self.keywords)


class _BoardIndex:
    """Indexed snapshot of visible match objects for fast ID & name lookup."""

    def __init__(self, game_state: Mapping[str, Any] | None) -> None:
        self.refs: list[_CardRef] = []
        self.by_instance: dict[int, _CardRef] = {}
        self.by_name: dict[str, list[_CardRef]] = {}
        self.by_grp: dict[int, list[_CardRef]] = {}
        self.local_seat_id: int | None = None
        self.opponent_seat_id: int | None = None
        self.opponent_life: int | None = None
        self.pending_decision: str = ""
        self.stack_nonempty: bool = False

        if not isinstance(game_state, Mapping):
            return

        self.pending_decision = str(game_state.get("pending_decision") or "").strip()

        # Resolve local/opponent seat IDs and opponent life.
        self.local_seat_id = _opt_int(game_state.get("local_seat_id"))
        players = game_state.get("players") or []
        if isinstance(players, Sequence):
            for player in players:
                if not isinstance(player, Mapping):
                    continue
                seat = _opt_int(player.get("seat_id") or player.get("system_seat_id"))
                is_local = bool(player.get("is_local") or player.get("is_self"))
                if is_local and seat is not None and self.local_seat_id is None:
                    self.local_seat_id = seat
            for player in players:
                if not isinstance(player, Mapping):
                    continue
                seat = _opt_int(player.get("seat_id") or player.get("system_seat_id"))
                is_local = bool(player.get("is_local") or player.get("is_self")) or (
                    self.local_seat_id is not None and seat == self.local_seat_id
                )
                if not is_local:
                    if seat is not None and self.opponent_seat_id is None:
                        self.opponent_seat_id = seat
                    life = _opt_int(
                        player.get("life_total") if "life_total" in player else player.get("life")
                    )
                    if life is not None:
                        self.opponent_life = life

        zones_map = game_state.get("zones") if isinstance(game_state.get("zones"), Mapping) else game_state
        hand_objs = zones_map.get("my_hand") or zones_map.get("hand") or []
        if self.local_seat_id is None and isinstance(hand_objs, Sequence):
            for obj in hand_objs:
                if isinstance(obj, Mapping):
                    seat = _opt_int(obj.get("owner_seat_id") or obj.get("controller_seat_id"))
                    if seat is not None:
                        self.local_seat_id = seat
                        break

        hand_list = (
            [obj for obj in hand_objs if isinstance(obj, Mapping)] if isinstance(hand_objs, Sequence) else []
        )
        hand_total = len(hand_list)
        for idx, obj in enumerate(hand_list):
            self._add_obj(obj, "Hand", hand_index=idx, hand_total=hand_total)

        for key, zone_label in (
            ("battlefield", "Battlefield"),
            ("stack", "Stack"),
            ("command", "Command"),
            ("graveyard", "Graveyard"),
            ("exile", "Exile"),
        ):
            raw_list = zones_map.get(key) or []
            if isinstance(raw_list, Sequence):
                for obj in raw_list:
                    if isinstance(obj, Mapping):
                        self._add_obj(obj, zone_label)

        pending_sel = game_state.get("pending_selection_objects") or []
        if isinstance(pending_sel, Sequence):
            for obj in pending_sel:
                if isinstance(obj, Mapping):
                    self._add_obj(obj, "Selection")

        self.stack_nonempty = any(ref.zone == "Stack" for ref in self.refs)

    def _add_obj(
        self,
        obj: Mapping[str, Any],
        zone: str,
        *,
        hand_index: int | None = None,
        hand_total: int | None = None,
    ) -> None:
        iid = max(0, _safe_int(obj.get("instance_id"), 0))
        gid = max(0, _safe_int(obj.get("grp_id"), 0))
        name = str(obj.get("name") or obj.get("modified_name") or "").strip()
        if not name and isinstance(obj.get("source_card"), Mapping):
            name = str(obj["source_card"].get("name") or "").strip()
        if not name:
            return

        ctrl = _opt_int(obj.get("controller_seat_id"))
        owner = _opt_int(obj.get("owner_seat_id"))
        if zone == "Hand":
            is_local = True
        elif self.local_seat_id is not None:
            seat = ctrl if ctrl is not None else owner
            is_local = seat == self.local_seat_id
        else:
            is_local = bool(obj.get("is_local", False))

        power = _opt_int(obj.get("modified_power"))
        if power is None:
            power = _opt_int(obj.get("power"))
        toughness = _opt_int(obj.get("modified_toughness"))
        if toughness is None:
            toughness = _opt_int(obj.get("toughness"))
        damage = max(0, _safe_int(obj.get("damage"), 0))
        raw_kws = obj.get("keywords") or ()
        keywords = (
            tuple(str(k).strip().lower() for k in raw_kws if str(k).strip())
            if isinstance(raw_kws, Sequence) and not isinstance(raw_kws, str)
            else ()
        )
        raw_types = obj.get("card_types") or ()
        card_types = (
            tuple(str(t).strip() for t in raw_types if str(t).strip())
            if isinstance(raw_types, Sequence) and not isinstance(raw_types, str)
            else ()
        )
        type_line = str(obj.get("type_line") or "").strip()

        ref = _CardRef(
            instance_id=iid,
            grp_id=gid,
            name=name,
            zone=zone,
            controller_seat_id=ctrl,
            owner_seat_id=owner,
            is_local=is_local,
            power=power,
            toughness=toughness,
            damage=damage,
            keywords=keywords,
            card_types=card_types,
            type_line=type_line,
            is_attacking=bool(obj.get("is_attacking", False)),
            hand_index=hand_index,
            hand_total=hand_total,
        )
        self.refs.append(ref)
        if iid > 0 and iid not in self.by_instance:
            self.by_instance[iid] = ref
        if gid > 0:
            self.by_grp.setdefault(gid, []).append(ref)
        self._register_name(name, ref)
        if " // " in name:
            for face in name.split(" // "):
                face_clean = face.strip()
                if face_clean:
                    self._register_name(face_clean, ref)

    def _register_name(self, name: str, ref: _CardRef) -> None:
        key = name.lower()
        bucket = self.by_name.setdefault(key, [])
        if ref not in bucket:
            bucket.append(ref)

    def find(
        self,
        *,
        instance_id: int = 0,
        name: str = "",
        prefer_zones: tuple[str, ...] = (),
        prefer_local: bool | None = None,
        prefer_attacking: bool | None = None,
        exclude_ids: set[int] | None = None,
    ) -> _CardRef | None:
        if instance_id > 0 and instance_id in self.by_instance:
            return self.by_instance[instance_id]
        clean = str(name or "").strip().lower()
        if not clean:
            return None
        candidates = list(self.by_name.get(clean) or ())
        if not candidates and " // " in clean:
            candidates = list(self.by_name.get(clean.split(" // ", 1)[0].strip()) or ())
        if not candidates:
            return None

        excluded = exclude_ids or set()
        zone_rank = {z: idx for idx, z in enumerate(prefer_zones)}

        def _sort_key(ref: _CardRef) -> tuple[int, int, int, int]:
            exc_pen = 1 if (ref.instance_id and ref.instance_id in excluded) else 0
            z_pen = zone_rank.get(ref.zone, len(prefer_zones) + 1)
            local_pen = 0 if (prefer_local is None or ref.is_local == prefer_local) else 1
            atk_pen = 0 if (prefer_attacking is None or ref.is_attacking == prefer_attacking) else 1
            return (exc_pen, z_pen, local_pen, atk_pen)

        candidates.sort(key=_sort_key)
        return candidates[0]

    def visible_match_names(self) -> list[str]:
        """Return unique visible card names sorted longest-first for safe regex matching."""
        seen: dict[str, str] = {}
        for ref in self.refs:
            if ref.zone in ("Hand", "Battlefield", "Stack", "Selection", "Command", "Graveyard", "Exile"):
                low = ref.name.lower()
                if len(low) >= 2 and low not in seen:
                    seen[low] = ref.name
                if " // " in ref.name:
                    for face in ref.name.split(" // "):
                        f_clean = face.strip()
                        f_low = f_clean.lower()
                        if len(f_low) >= 2 and f_low not in seen:
                            seen[f_low] = f_clean
        return sorted(seen.values(), key=len, reverse=True)


def _unpack_card_positions(
    card_positions: Any,
    explicit_anchors: Mapping[str, Any] | None,
) -> tuple[
    dict[int, OverlayRect],
    dict[tuple[int, str], list[OverlayRect]],
    dict[str, OverlayPoint],
    tuple[int, int] | None,
]:
    """Normalize match position payloads into lookup dicts, anchor points, and screen_size."""
    by_instance: dict[int, OverlayRect] = {}
    by_grp_zone: dict[tuple[int, str], list[OverlayRect]] = {}
    anchor_points: dict[str, OverlayPoint] = {}
    screen_size: tuple[int, int] | None = None

    raw_cards: Any = card_positions
    embedded_anchors: Any = None
    if isinstance(card_positions, Mapping) and "cards" in card_positions:
        sw = _safe_int(card_positions.get("screen_w") or card_positions.get("width"), 0)
        sh = _safe_int(card_positions.get("screen_h") or card_positions.get("height"), 0)
        if sw > 0 and sh > 0:
            screen_size = (sw, sh)
        embedded_anchors = card_positions.get("anchors")
        raw_cards = card_positions.get("cards")

    for src_anchors in (embedded_anchors, explicit_anchors):
        if isinstance(src_anchors, Mapping):
            for key in ("local_face", "opponent_face"):
                pt = OverlayPoint.from_dict(src_anchors.get(key))
                if pt is not None:
                    anchor_points[key] = pt

    if isinstance(raw_cards, Mapping):
        for raw_id, raw_rect in raw_cards.items():
            iid = _safe_int(raw_id, 0)
            rect = OverlayRect.from_dict(raw_rect)
            if iid > 0 and rect is not None and not rect.is_empty:
                by_instance[iid] = rect
    elif isinstance(raw_cards, Sequence) and not isinstance(raw_cards, (str, bytes)):
        for entry in raw_cards:
            if not isinstance(entry, Mapping):
                continue
            rect = OverlayRect.from_dict(entry)
            if rect is None or rect.is_empty:
                continue
            iid = _safe_int(entry.get("instance_id"), 0)
            gid = _safe_int(entry.get("grp_id"), 0)
            zone = str(entry.get("zone") or "").strip().lower()
            if iid > 0:
                by_instance[iid] = rect
            if gid > 0:
                by_grp_zone.setdefault((gid, zone), []).append(rect)

    return by_instance, by_grp_zone, anchor_points, screen_size


def _classify_block_tag(blocker: _CardRef | None, attacker: _CardRef | None) -> str:
    """Classify a single block pairing as ``EAT``, ``TRADE``, or ``CHUMP`` when P/T are known."""
    if blocker is None or attacker is None:
        return ""
    if (
        blocker.power is None
        or blocker.toughness is None
        or attacker.power is None
        or attacker.toughness is None
    ):
        return ""

    b_rem_t = max(1, blocker.toughness - blocker.damage)
    a_rem_t = max(1, attacker.toughness - attacker.damage)

    blocker_kills = (
        not attacker.has_indestructible
        and blocker.power > 0
        and (blocker.has_deathtouch or blocker.power >= a_rem_t)
    )
    attacker_kills = (
        not blocker.has_indestructible
        and attacker.power > 0
        and (attacker.has_deathtouch or attacker.power >= b_rem_t)
    )

    if blocker_kills and blocker.has_first_strike and not attacker.has_first_strike:
        attacker_kills = False
    elif attacker_kills and attacker.has_first_strike and not blocker.has_first_strike:
        blocker_kills = False

    if blocker_kills and not attacker_kills:
        return "EAT"
    if blocker_kills and attacker_kills:
        return "TRADE"
    if attacker_kills and not blocker_kills:
        return "CHUMP"
    return "BLOCK"


def _is_opponent_face_target(value: Any, index: _BoardIndex) -> bool:
    if isinstance(value, int) and not isinstance(value, bool):
        return index.opponent_seat_id is not None and value == index.opponent_seat_id
    low = str(value or "").strip().lower()
    return low in _OPPONENT_FACE_WORDS


def _is_local_face_target(value: Any, index: _BoardIndex) -> bool:
    if isinstance(value, int) and not isinstance(value, bool):
        return index.local_seat_id is not None and value == index.local_seat_id
    low = str(value or "").strip().lower()
    return low in _LOCAL_FACE_WORDS


class _CueAccumulator:
    """Collects highlights, arrows, and callouts with deduplication and rect attachment."""

    def __init__(
        self,
        index: _BoardIndex,
        source: str,
        pos_by_instance: dict[int, OverlayRect],
        pos_by_grp_zone: dict[tuple[int, str], list[OverlayRect]],
        anchor_points: dict[str, OverlayPoint],
    ) -> None:
        self.index = index
        self.source = normalize_cue_source(source)
        self.pos_by_instance = pos_by_instance
        self.pos_by_grp_zone = pos_by_grp_zone
        self.anchor_points = anchor_points
        self.highlights: list[MatchHighlight] = []
        self.arrows: list[BoardArrow] = []
        self.callouts: list[MatchCallout] = []
        self.matched_any_rect = False

    def _lookup_rect(self, instance_id: int, grp_id: int = 0, zone: str = "") -> OverlayRect | None:
        if instance_id > 0 and instance_id in self.pos_by_instance:
            self.matched_any_rect = True
            return self.pos_by_instance[instance_id]
        if grp_id > 0:
            rects = self.pos_by_grp_zone.get((grp_id, zone.lower()))
            if rects and len(rects) == 1:
                self.matched_any_rect = True
                return rects[0]
        return None

    def _resolve_anchor_point(self, anchor: str, has_from_rect: bool) -> OverlayPoint | None:
        if not anchor:
            return None
        if anchor in self.anchor_points:
            return self.anchor_points[anchor]
        if has_from_rect:
            if anchor == "opponent_face":
                return DEFAULT_OPPONENT_FACE
            if anchor == "local_face":
                return DEFAULT_LOCAL_FACE
        return None

    def add_highlight(
        self,
        ref: _CardRef | None,
        *,
        role: str,
        label: str,
        fallback_name: str = "",
        fallback_zone: str = "Battlefield",
        fallback_instance_id: int = 0,
        fallback_grp_id: int = 0,
    ) -> None:
        iid = ref.instance_id if ref is not None else max(0, fallback_instance_id)
        gid = ref.grp_id if ref is not None else max(0, fallback_grp_id)
        name = ref.name if ref is not None else fallback_name.strip()
        zone = ref.zone if ref is not None else fallback_zone
        if not name and iid <= 0:
            return
        rect = self._lookup_rect(iid, gid, zone)
        self.highlights.append(
            MatchHighlight(
                instance_id=iid,
                grp_id=gid,
                name=name or f"Card#{iid}",
                zone=zone,
                role=role,
                label=label,
                source=self.source,
                hand_index=ref.hand_index if ref is not None else None,
                hand_total=ref.hand_total if ref is not None else None,
                rect=rect,
            )
        )

    def add_arrow(
        self,
        *,
        kind: str,
        from_ref: _CardRef | None = None,
        from_instance_id: int = 0,
        to_ref: _CardRef | None = None,
        to_instance_id: int = 0,
        to_anchor: str = "",
        label: str = "",
    ) -> None:
        f_id = from_ref.instance_id if from_ref is not None else max(0, from_instance_id)
        t_id = to_ref.instance_id if to_ref is not None else max(0, to_instance_id)
        if not to_anchor and t_id <= 0 and to_ref is None:
            return
        from_rect = self._lookup_rect(
            f_id,
            from_ref.grp_id if from_ref is not None else 0,
            from_ref.zone if from_ref is not None else "",
        )
        to_rect = (
            self._lookup_rect(
                t_id,
                to_ref.grp_id if to_ref is not None else 0,
                to_ref.zone if to_ref is not None else "",
            )
            if not to_anchor
            else None
        )
        to_point = self._resolve_anchor_point(to_anchor, from_rect is not None) if to_anchor else None
        self.arrows.append(
            BoardArrow(
                kind=kind,
                from_instance_id=f_id,
                to_instance_id=0 if to_anchor else t_id,
                to_anchor=to_anchor,
                label=label,
                source=self.source,
                from_rect=from_rect,
                to_rect=to_rect,
                to_point=to_point,
            )
        )

    def add_callout(self, kind: str, card: str, target: str = "", detail: str = "") -> None:
        clean_card = str(card or "").strip()
        if not clean_card:
            return
        self.callouts.append(
            MatchCallout(
                kind=kind, card=clean_card, target=str(target or "").strip(), detail=str(detail or "").strip()
            )
        )

    def finalize(
        self,
        *,
        max_highlights: int,
        max_arrows: int,
        max_callouts: int,
    ) -> tuple[tuple[MatchHighlight, ...], tuple[BoardArrow, ...], tuple[MatchCallout, ...]]:
        # Deduplicate highlights keeping highest-priority role per (instance_id or name, zone).
        best_hl: dict[tuple[int, str, str], MatchHighlight] = {}
        order_hl: list[tuple[int, str, str]] = []
        for hl in self.highlights:
            key = (hl.instance_id, "" if hl.instance_id > 0 else hl.name.lower(), hl.zone.lower())
            existing = best_hl.get(key)
            if existing is None:
                best_hl[key] = hl
                order_hl.append(key)
            elif _ROLE_PRIORITY.get(hl.role, 0) > _ROLE_PRIORITY.get(existing.role, 0):
                best_hl[key] = hl

        dedup_hl = tuple(best_hl[k] for k in order_hl[: max(0, max_highlights)])

        # Deduplicate arrows cleanly.
        seen_arrows: set[tuple[str, int, int, str]] = set()
        dedup_arrows: list[BoardArrow] = []
        for arrow in self.arrows:
            akey = (arrow.kind, arrow.from_instance_id, arrow.to_instance_id, arrow.to_anchor)
            if akey in seen_arrows:
                continue
            seen_arrows.add(akey)
            dedup_arrows.append(arrow)
            if len(dedup_arrows) >= max(0, max_arrows):
                break

        # Deduplicate callouts cleanly.
        seen_callouts: set[tuple[str, str, str]] = set()
        dedup_callouts: list[MatchCallout] = []
        for callout in self.callouts:
            ckey = (callout.kind, callout.card.lower(), callout.target.lower())
            if ckey in seen_callouts:
                continue
            seen_callouts.add(ckey)
            dedup_callouts.append(callout)
            if len(dedup_callouts) >= max(0, max_callouts):
                break

        return dedup_hl, tuple(dedup_arrows), tuple(dedup_callouts)


def _extract_structured_action(action: Any, acc: _CueAccumulator) -> None:
    """Convert one structured action dict or object into overlay cues."""
    index = acc.index
    raw_type = _enum_str(_get_field(action, "action_type", "type", "kind", "action", default=""))
    if not raw_type:
        return

    card_name = str(_get_field(action, "card_name", "card", "source_name", "name", default="") or "").strip()
    instance_id = _safe_int(
        _get_field(action, "instance_id", "source_instance_id", "card_instance_id", default=0), 0
    )
    reasoning = str(_get_field(action, "reasoning", "detail", "reason", default="") or "").strip()
    short_detail = reasoning.split(".", 1)[0][:64].strip() if reasoning else ""
    dmg_match = _DAMAGE_NUM_RE.search(reasoning) if reasoning else None
    dmg_tag = f"{dmg_match.group(1)} dmg" if dmg_match else ""

    if raw_type in ("play_land", "play"):
        ref = index.find(
            instance_id=instance_id,
            name=card_name,
            prefer_zones=("Hand", "Command", "Exile", "Graveyard"),
            prefer_local=True,
        )
        is_land = (raw_type == "play_land") or (ref is not None and ref.is_land)
        label = "PLAY LAND" if is_land else "CAST"
        acc.add_highlight(
            ref,
            role="play",
            label=label,
            fallback_name=card_name,
            fallback_zone="Hand",
            fallback_instance_id=instance_id,
        )
        acc.add_callout(
            "play_land" if is_land else "cast", ref.name if ref else card_name, detail=short_detail
        )
        return

    if raw_type in ("cast_spell", "cast", "activate_ability", "activate", "equip", "cycle", "crew", "saddle"):
        is_activate = raw_type in ("activate_ability", "activate", "equip", "cycle", "crew", "saddle")
        prefer_zones = (
            ("Hand",)
            if raw_type == "cycle"
            else (
                ("Battlefield", "Hand", "Graveyard", "Command")
                if is_activate
                else ("Hand", "Command", "Exile", "Graveyard", "Battlefield")
            )
        )
        ref = index.find(
            instance_id=instance_id,
            name=card_name,
            prefer_zones=prefer_zones,
            prefer_local=True,
        )
        raw_targets_ids = _get_field(action, "target_instance_ids", "target_ids", default=None)
        raw_targets_names = _get_field(action, "target_names", "targets", default=None)
        single_tid = _safe_int(_get_field(action, "target_instance_id", "target_id", default=0), 0)
        single_tname = str(_get_field(action, "target_name", "target", default="") or "").strip()

        target_entries: list[tuple[int, str]] = []
        if isinstance(raw_targets_ids, Sequence) and not isinstance(raw_targets_ids, (str, bytes)):
            for tid in raw_targets_ids:
                target_entries.append((_safe_int(tid, 0), ""))
        if isinstance(raw_targets_names, Sequence) and not isinstance(raw_targets_names, (str, bytes)):
            for idx_t, tname in enumerate(raw_targets_names):
                t_str = str(tname or "").strip()
                if idx_t < len(target_entries):
                    target_entries[idx_t] = (target_entries[idx_t][0], t_str)
                elif t_str:
                    target_entries.append((0, t_str))
        if not target_entries and (single_tid > 0 or single_tname):
            target_entries.append((single_tid, single_tname))

        # Determine pill label.
        resolved_targets: list[tuple[_CardRef | None, str, str]] = []
        targeting_stack = False
        for tid, tname in target_entries:
            if _is_opponent_face_target(tid or tname, index):
                resolved_targets.append((None, "opponent_face", "Opponent"))
            elif _is_local_face_target(tid or tname, index):
                resolved_targets.append((None, "local_face", "You"))
            else:
                t_ref = index.find(
                    instance_id=tid,
                    name=tname,
                    prefer_zones=("Stack", "Battlefield", "Graveyard", "Exile"),
                    prefer_local=False,
                )
                if t_ref is not None and t_ref.zone == "Stack":
                    targeting_stack = True
                resolved_targets.append((t_ref, "", t_ref.name if t_ref else tname))

        low_reason = reasoning.lower()
        if raw_type == "equip" or "equip" in low_reason:
            label = "EQUIP"
            role = "activate"
            callout_kind = "equip"
        elif raw_type == "cycle" or "cycling" in low_reason or "cycle " in low_reason:
            label = "CYCLE"
            role = "activate"
            callout_kind = "cycle"
        elif is_activate:
            label = "ACTIVATE"
            role = "activate"
            callout_kind = "activate"
        elif targeting_stack or "counter " in low_reason:
            label = "COUNTER"
            role = "play"
            callout_kind = "counter"
        elif index.stack_nonempty and ("respond" in low_reason or "in response" in low_reason):
            label = "RESPOND"
            role = "play"
            callout_kind = "respond"
        else:
            label = "CAST"
            role = "play"
            callout_kind = "cast"

        acc.add_highlight(
            ref,
            role=role,
            label=label,
            fallback_name=card_name,
            fallback_zone="Battlefield" if is_activate else "Hand",
            fallback_instance_id=instance_id,
        )

        target_labels: list[str] = []
        for t_ref, anchor, t_label in resolved_targets:
            if anchor:
                acc.add_arrow(
                    kind="target",
                    from_ref=ref,
                    from_instance_id=instance_id,
                    to_anchor=anchor,
                    label=dmg_tag,
                )
                target_labels.append(t_label)
            elif t_ref is not None:
                acc.add_highlight(t_ref, role="target", label="TARGET")
                acc.add_arrow(
                    kind="target",
                    from_ref=ref,
                    from_instance_id=instance_id,
                    to_ref=t_ref,
                    label=dmg_tag,
                )
                target_labels.append(t_ref.name)
            elif t_label:
                target_labels.append(t_label)

        acc.add_callout(
            callout_kind,
            ref.name if ref else card_name,
            target=", ".join(target_labels[:2]),
            detail=dmg_tag or short_detail,
        )
        return

    if raw_type in ("declare_attackers", "attack"):
        att_ids = _get_field(action, "attacker_instance_ids", "attacker_ids", default=None) or ()
        att_names = _get_field(action, "attacker_names", "attackers", default=None) or ()
        att_targets = _get_field(action, "attacker_targets", default=None) or {}
        if not isinstance(att_targets, Mapping):
            att_targets = {}

        resolved_attackers: list[tuple[_CardRef | None, int, str, Any]] = []
        used_ids: set[int] = set()
        if isinstance(att_ids, Sequence) and not isinstance(att_ids, (str, bytes)) and len(att_ids) > 0:
            for idx_a, raw_aid in enumerate(att_ids):
                aid = _safe_int(raw_aid, 0)
                aname = str(att_names[idx_a]) if idx_a < len(att_names) else ""
                ref = index.find(
                    instance_id=aid,
                    name=aname,
                    prefer_zones=("Battlefield",),
                    prefer_local=True,
                    exclude_ids=used_ids,
                )
                if ref is not None and ref.instance_id:
                    used_ids.add(ref.instance_id)
                tgt = (
                    att_targets.get(aid)
                    or att_targets.get(str(aid))
                    or (att_targets.get(ref.name) if ref else None)
                    or att_targets.get(aname)
                )
                resolved_attackers.append((ref, aid, ref.name if ref else aname, tgt))
        elif isinstance(att_names, Sequence) and not isinstance(att_names, (str, bytes)):
            for raw_aname in att_names:
                aname = str(raw_aname or "").strip()
                if not aname:
                    continue
                ref = index.find(
                    name=aname,
                    prefer_zones=("Battlefield",),
                    prefer_local=True,
                    exclude_ids=used_ids,
                )
                if ref is not None and ref.instance_id:
                    used_ids.add(ref.instance_id)
                tgt = att_targets.get(aname) or (att_targets.get(ref.instance_id) if ref else None)
                resolved_attackers.append(
                    (ref, ref.instance_id if ref else 0, ref.name if ref else aname, tgt)
                )

        total_face_power = 0
        for ref, _aid, _aname, tgt in resolved_attackers:
            if (
                (tgt is None or _is_opponent_face_target(tgt, index))
                and ref is not None
                and ref.power is not None
                and ref.power > 0
            ):
                total_face_power += ref.power
        is_lethal = (
            index.opponent_life is not None
            and index.opponent_life > 0
            and total_face_power >= index.opponent_life
        )

        for ref, aid, aname, tgt in resolved_attackers:
            acc.add_highlight(
                ref,
                role="attack",
                label="ATTACK",
                fallback_name=aname,
                fallback_zone="Battlefield",
                fallback_instance_id=aid,
            )
            pwr = ref.power if ref is not None and ref.power is not None and ref.power > 0 else 0
            arrow_label = (
                "LETHAL"
                if (is_lethal and (tgt is None or _is_opponent_face_target(tgt, index)))
                else (f"{pwr} dmg" if pwr > 0 else "")
            )
            if tgt is None or _is_opponent_face_target(tgt, index):
                acc.add_arrow(
                    kind="attack",
                    from_ref=ref,
                    from_instance_id=aid,
                    to_anchor="opponent_face",
                    label=arrow_label,
                )
                acc.add_callout("attack", aname, target="Opponent", detail=arrow_label)
            else:
                tgt_id = _safe_int(tgt, 0) if isinstance(tgt, (int, str)) and str(tgt).isdigit() else 0
                tgt_name = "" if tgt_id else str(tgt)
                t_ref = index.find(
                    instance_id=tgt_id, name=tgt_name, prefer_zones=("Battlefield",), prefer_local=False
                )
                if t_ref is not None:
                    acc.add_highlight(t_ref, role="target", label="TARGET")
                    acc.add_arrow(
                        kind="attack",
                        from_ref=ref,
                        from_instance_id=aid,
                        to_ref=t_ref,
                        label=arrow_label,
                    )
                    acc.add_callout("attack", aname, target=t_ref.name, detail=arrow_label)
                else:
                    acc.add_arrow(
                        kind="attack",
                        from_ref=ref,
                        from_instance_id=aid,
                        to_anchor="opponent_face",
                        label=arrow_label,
                    )
                    acc.add_callout("attack", aname, target=str(tgt) or "Opponent", detail=arrow_label)
        return

    if raw_type in ("declare_blockers", "block"):
        id_map = _get_field(action, "blocker_instance_assignments", default=None)
        name_map = _get_field(action, "blocker_assignments", default=None)
        block_list = _get_field(action, "blocks", default=None)

        pairs: list[tuple[int, str, int, str]] = []
        if isinstance(id_map, Mapping) and id_map:
            for b_id, a_id in id_map.items():
                pairs.append((_safe_int(b_id, 0), "", _safe_int(a_id, 0), ""))
        elif isinstance(name_map, Mapping) and name_map:
            for b_name, a_name in name_map.items():
                pairs.append((0, str(b_name or "").strip(), 0, str(a_name or "").strip()))
        elif isinstance(block_list, Sequence) and not isinstance(block_list, (str, bytes)):
            for entry in block_list:
                if isinstance(entry, Mapping):
                    pairs.append(
                        (
                            _safe_int(entry.get("blocker_instance_id") or entry.get("blocker_id"), 0),
                            str(entry.get("blocker_name") or entry.get("blocker") or "").strip(),
                            _safe_int(entry.get("attacker_instance_id") or entry.get("attacker_id"), 0),
                            str(entry.get("attacker_name") or entry.get("attacker") or "").strip(),
                        )
                    )

        used_blockers: set[int] = set()
        for b_id, b_name, a_id, a_name in pairs:
            b_ref = index.find(
                instance_id=b_id,
                name=b_name,
                prefer_zones=("Battlefield",),
                prefer_local=True,
                exclude_ids=used_blockers,
            )
            if b_ref is not None and b_ref.instance_id:
                used_blockers.add(b_ref.instance_id)
            a_ref = index.find(
                instance_id=a_id,
                name=a_name,
                prefer_zones=("Battlefield",),
                prefer_local=False,
                prefer_attacking=True,
            )
            tag = _classify_block_tag(b_ref, a_ref)
            acc.add_highlight(
                b_ref,
                role="block",
                label="BLOCK",
                fallback_name=b_name,
                fallback_zone="Battlefield",
                fallback_instance_id=b_id,
            )
            if a_ref is not None or a_id > 0:
                acc.add_arrow(
                    kind="block",
                    from_ref=b_ref,
                    from_instance_id=b_id,
                    to_ref=a_ref,
                    to_instance_id=a_id,
                    label=tag,
                )
            acc.add_callout(
                "block",
                b_ref.name if b_ref else b_name,
                target=a_ref.name if a_ref else a_name,
                detail=tag,
            )
        return

    if raw_type in ("select_targets", "select_target", "target"):
        t_ids = (
            _get_field(action, "target_instance_ids", "target_ids", "select_instance_ids", default=None) or ()
        )
        t_names = _get_field(action, "target_names", "targets", "select_card_names", default=None) or ()
        src_id = _safe_int(_get_field(action, "source_instance_id", default=0), 0)
        src_ref = (
            index.find(instance_id=src_id, name=card_name, prefer_zones=("Stack", "Battlefield", "Hand"))
            if (src_id or card_name)
            else None
        )

        entries: list[tuple[int, str]] = []
        if isinstance(t_ids, Sequence) and not isinstance(t_ids, (str, bytes)):
            for tid in t_ids:
                entries.append((_safe_int(tid, 0), ""))
        if isinstance(t_names, Sequence) and not isinstance(t_names, (str, bytes)):
            for idx_t, tname in enumerate(t_names):
                t_str = str(tname or "").strip()
                if idx_t < len(entries):
                    entries[idx_t] = (entries[idx_t][0], t_str)
                elif t_str:
                    entries.append((0, t_str))
        if not entries and (instance_id or card_name):
            entries.append((instance_id, card_name))

        for tid, tname in entries:
            if _is_opponent_face_target(tid or tname, index):
                if src_ref is not None:
                    acc.add_arrow(kind="target", from_ref=src_ref, to_anchor="opponent_face", label=dmg_tag)
                acc.add_callout("target", "Opponent", detail=dmg_tag or short_detail)
                continue
            if _is_local_face_target(tid or tname, index):
                if src_ref is not None:
                    acc.add_arrow(kind="target", from_ref=src_ref, to_anchor="local_face", label=dmg_tag)
                acc.add_callout("target", "You", detail=dmg_tag or short_detail)
                continue
            t_ref = index.find(
                instance_id=tid,
                name=tname,
                prefer_zones=("Battlefield", "Stack", "Selection", "Graveyard", "Exile"),
            )
            acc.add_highlight(
                t_ref, role="target", label="TARGET", fallback_name=tname, fallback_instance_id=tid
            )
            if src_ref is not None and t_ref is not None and src_ref.instance_id != t_ref.instance_id:
                acc.add_arrow(kind="target", from_ref=src_ref, to_ref=t_ref, label=dmg_tag)
            acc.add_callout("target", t_ref.name if t_ref else tname, detail=dmg_tag or short_detail)
        return

    if raw_type in ("mulligan", "mulligan_keep", "mulligan_mull"):
        decision = _enum_str(_get_field(action, "decision", "choice", default=""))
        keep = raw_type == "mulligan_keep" or (
            raw_type == "mulligan" and decision in ("keep", "true", "1", "")
        )
        if raw_type == "mulligan_mull" or decision in ("mulligan", "mull", "false", "0"):
            keep = False
        bottom_names = _get_field(action, "bottom_cards", "select_card_names", default=None) or ()
        if keep:
            for bname in (
                bottom_names
                if isinstance(bottom_names, Sequence) and not isinstance(bottom_names, str)
                else ()
            ):
                b_ref = index.find(name=str(bname), prefer_zones=("Hand", "Selection"), prefer_local=True)
                acc.add_highlight(
                    b_ref, role="cut", label="BOTTOM", fallback_name=str(bname), fallback_zone="Hand"
                )
            if not bottom_names:
                for ref in index.refs:
                    if ref.zone == "Hand":
                        acc.add_highlight(ref, role="keep", label="KEEP")
            acc.add_callout("mulligan", "Keep Hand", detail=short_detail)
        else:
            acc.add_callout("mulligan", "Mulligan", detail=short_detail)
        return

    if raw_type in ("scry", "surveil", "discard", "select_n"):
        pos = _enum_str(_get_field(action, "scry_position", "position", "destination", default=""))
        pending_low = index.pending_decision.lower()
        sel_ids = _get_field(action, "select_instance_ids", "instance_ids", default=None) or ()
        sel_names = _get_field(action, "select_card_names", "cards", "names", default=None) or ()

        entries_s: list[tuple[int, str]] = []
        if isinstance(sel_ids, Sequence) and not isinstance(sel_ids, (str, bytes)):
            for sid in sel_ids:
                entries_s.append((_safe_int(sid, 0), ""))
        if isinstance(sel_names, Sequence) and not isinstance(sel_names, (str, bytes)):
            for idx_s, sname in enumerate(sel_names):
                s_str = str(sname or "").strip()
                if idx_s < len(entries_s):
                    entries_s[idx_s] = (entries_s[idx_s][0], s_str)
                elif s_str:
                    entries_s.append((0, s_str))
        if not entries_s and (instance_id or card_name):
            entries_s.append((instance_id, card_name))

        if raw_type == "discard" or "discard" in pending_low:
            role, label, c_kind = "cut", "DISCARD", "discard"
        elif raw_type == "surveil" or "surveil" in pending_low:
            if pos in ("graveyard", "gy", "bin", "bottom"):
                role, label, c_kind = "cut", "SURVEIL GY", "surveil"
            else:
                role, label, c_kind = "keep", "SURVEIL TOP", "surveil"
        elif raw_type == "scry" or "scry" in pending_low:
            if pos in ("bottom", "cut"):
                role, label, c_kind = "cut", "BOTTOM", "scry"
            else:
                role, label, c_kind = "keep", "KEEP", "scry"
        elif "bottom" in pending_low or pos == "bottom":
            role, label, c_kind = "cut", "BOTTOM", "bottom"
        else:
            role, label, c_kind = "keep", "KEEP", "select"

        used_sel: set[int] = set()
        for sid, sname in entries_s:
            s_ref = index.find(
                instance_id=sid,
                name=sname,
                prefer_zones=("Selection", "Hand", "Battlefield"),
                exclude_ids=used_sel,
            )
            if s_ref is not None and s_ref.instance_id:
                used_sel.add(s_ref.instance_id)
            acc.add_highlight(
                s_ref,
                role=role,
                label=label,
                fallback_name=sname,
                fallback_zone="Selection",
                fallback_instance_id=sid,
            )
            acc.add_callout(c_kind, s_ref.name if s_ref else sname, detail=label)


@dataclass(frozen=True)
class _TextMention:
    name: str
    start: int
    end: int


def _find_mentions_in_clause(clause: str, visible_names: list[str]) -> list[_TextMention]:
    """Longest-match-first, case-insensitive, word-boundary-safe card mention finder."""
    if not clause or not visible_names:
        return []
    occupied: list[tuple[int, int]] = []
    found: list[_TextMention] = []

    for name in visible_names:
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", re.IGNORECASE)
        for match in pattern.finditer(clause):
            start, end = match.span()
            if any(not (end <= o_start or start >= o_end) for o_start, o_end in occupied):
                continue
            occupied.append((start, end))
            found.append(_TextMention(name=name, start=start, end=end))

    found.sort(key=lambda m: m.start)
    return found


def _extract_from_advice_text(advice_text: str, acc: _CueAccumulator) -> None:
    """Parse free-form advice text against visible cards in ``game_state``."""
    text = str(advice_text or "").strip()
    if not text:
        return

    index = acc.index
    visible_names = index.visible_match_names()
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c.strip()]
    if not clauses:
        clauses = [text]

    pending_low = index.pending_decision.lower()

    for clause in clauses:
        low = clause.lower()
        mentions = _find_mentions_in_clause(clause, visible_names)

        # Standalone Mulligan advice (guarded so normal mid-game advice like
        # "Keep Lightning Strike in hand for their threat" never fires Mulligan).
        is_mulligan_context = (
            "mulligan" in pending_low
            or "mulligan" in low
            or bool(re.search(r"\b(?:keep|mulligan)\s+(?:this|the)\s+hand\b", low))
            or (not mentions and "hand" in low and bool(re.search(r"^keep\b", low)))
        )
        if is_mulligan_context:
            if re.search(
                r"\b(?:should\s+mulligan|mulligan\s+(?:this|the|it)|take\s+a\s+mulligan|^mulligan\b)", low
            ):
                acc.add_callout("mulligan", "Mulligan", detail=clause[:64])
                continue
            if "bottom" not in low and (
                re.search(r"\bkeep\s+(?:this|the)\s+hand\b", low)
                or (
                    ("mulligan" in pending_low or "mulligan" in low)
                    and re.search(r"\b(?:should\s+keep|^keep\b)", low)
                )
                or (not mentions and re.search(r"^keep\b", low))
            ):
                for ref in index.refs:
                    if ref.zone == "Hand":
                        acc.add_highlight(ref, role="keep", label="KEEP")
                acc.add_callout("mulligan", "Keep Hand", detail=clause[:64])
                if not mentions:
                    continue

        if not mentions:
            continue

        dmg_m = _DAMAGE_NUM_RE.search(clause)
        dmg_tag = f"{dmg_m.group(1)} dmg" if dmg_m else ""

        # 1. Block context: "block <attacker> with <blocker>" or "<blocker> blocks <attacker>"
        if re.search(r"\bblocks?\b|\bblocking\b", low):
            if len(mentions) >= 2:
                between = low[mentions[0].end : mentions[1].start]
                if re.search(r"\b(?:with|using)\b", between):
                    # "block [attacker] with [blocker]"
                    a_name, b_name = mentions[0].name, mentions[1].name
                else:
                    # "[blocker] blocks [attacker]"
                    b_name, a_name = mentions[0].name, mentions[1].name
                b_ref = index.find(name=b_name, prefer_zones=("Battlefield",), prefer_local=True)
                a_ref = index.find(
                    name=a_name, prefer_zones=("Battlefield",), prefer_local=False, prefer_attacking=True
                )
                tag = _classify_block_tag(b_ref, a_ref)
                acc.add_highlight(
                    b_ref, role="block", label="BLOCK", fallback_name=b_name, fallback_zone="Battlefield"
                )
                if a_ref is not None:
                    acc.add_arrow(kind="block", from_ref=b_ref, to_ref=a_ref, label=tag)
                acc.add_callout(
                    "block",
                    b_ref.name if b_ref else b_name,
                    target=a_ref.name if a_ref else a_name,
                    detail=tag,
                )
                continue
            only = index.find(name=mentions[0].name, prefer_zones=("Battlefield",), prefer_local=True)
            acc.add_highlight(
                only, role="block", label="BLOCK", fallback_name=mentions[0].name, fallback_zone="Battlefield"
            )
            acc.add_callout("block", only.name if only else mentions[0].name)
            continue

        # 2. Attack context: "attack with X and Y", "swing with X", "send X at <pw/opponent>"
        if re.search(r"\b(?:attacks?|attacking|swing|send)\b", low):
            attackers: list[_CardRef] = []
            defender_ref: _CardRef | None = None
            used: set[int] = set()
            for mention in mentions:
                # Check if this mention is an opponent planeswalker/battle named after "at" / "into"
                before_m = low[: mention.start]
                cand_def = index.find(name=mention.name, prefer_zones=("Battlefield",), prefer_local=False)
                if (
                    cand_def is not None
                    and not cand_def.is_local
                    and cand_def.is_planeswalker_or_battle
                    and re.search(r"\b(?:at|into|kill|pressure)\s+$", before_m)
                ):
                    defender_ref = cand_def
                    continue
                att_ref = index.find(
                    name=mention.name,
                    prefer_zones=("Battlefield",),
                    prefer_local=True,
                    exclude_ids=used,
                )
                if att_ref is not None:
                    if att_ref.instance_id:
                        used.add(att_ref.instance_id)
                    attackers.append(att_ref)
                else:
                    acc.add_highlight(
                        None,
                        role="attack",
                        label="ATTACK",
                        fallback_name=mention.name,
                        fallback_zone="Battlefield",
                    )
                    acc.add_callout("attack", mention.name, target="Opponent")

            total_power = sum(a.power for a in attackers if a.power is not None and a.power > 0)
            is_lethal = (
                defender_ref is None
                and index.opponent_life is not None
                and index.opponent_life > 0
                and total_power >= index.opponent_life
            )
            for att in attackers:
                pwr = att.power if att.power is not None and att.power > 0 else 0
                a_label = "LETHAL" if is_lethal else (f"{pwr} dmg" if pwr > 0 else "")
                acc.add_highlight(att, role="attack", label="ATTACK")
                if defender_ref is not None:
                    acc.add_highlight(defender_ref, role="target", label="TARGET")
                    acc.add_arrow(kind="attack", from_ref=att, to_ref=defender_ref, label=a_label)
                    acc.add_callout("attack", att.name, target=defender_ref.name, detail=a_label)
                else:
                    acc.add_arrow(kind="attack", from_ref=att, to_anchor="opponent_face", label=a_label)
                    acc.add_callout("attack", att.name, target="Opponent", detail=a_label)
            continue

        # 3. Counterspell context: "counter <stack_spell> with <counterspell>" or "counter <stack_spell>"
        if re.search(r"\bcounter\b", low):
            if len(mentions) >= 2:
                between = low[mentions[0].end : mentions[1].start]
                if re.search(r"\b(?:with|using)\b", between):
                    t_name, s_name = mentions[0].name, mentions[1].name
                else:
                    s_name, t_name = mentions[0].name, mentions[1].name
                s_ref = index.find(name=s_name, prefer_zones=("Hand", "Battlefield"), prefer_local=True)
                t_ref = index.find(name=t_name, prefer_zones=("Stack", "Battlefield"), prefer_local=False)
                acc.add_highlight(
                    s_ref, role="play", label="COUNTER", fallback_name=s_name, fallback_zone="Hand"
                )
                acc.add_highlight(
                    t_ref, role="target", label="TARGET", fallback_name=t_name, fallback_zone="Stack"
                )
                if s_ref is not None and t_ref is not None:
                    acc.add_arrow(kind="target", from_ref=s_ref, to_ref=t_ref)
                acc.add_callout(
                    "counter", s_ref.name if s_ref else s_name, target=t_ref.name if t_ref else t_name
                )
                continue
            only_ref = index.find(name=mentions[0].name, prefer_zones=("Stack", "Hand"))
            if only_ref is not None and only_ref.zone == "Stack":
                acc.add_highlight(only_ref, role="target", label="COUNTER")
            else:
                acc.add_highlight(
                    only_ref,
                    role="play",
                    label="COUNTER",
                    fallback_name=mentions[0].name,
                    fallback_zone="Hand",
                )
            acc.add_callout("counter", only_ref.name if only_ref else mentions[0].name)
            continue

        # 4. Equip context: "equip <equipment> to <creature>"
        if re.search(r"\bequip\b", low):
            eq_ref = index.find(name=mentions[0].name, prefer_zones=("Battlefield",), prefer_local=True)
            acc.add_highlight(
                eq_ref,
                role="activate",
                label="EQUIP",
                fallback_name=mentions[0].name,
                fallback_zone="Battlefield",
            )
            if len(mentions) >= 2:
                tgt_ref = index.find(name=mentions[1].name, prefer_zones=("Battlefield",), prefer_local=True)
                acc.add_highlight(
                    tgt_ref,
                    role="target",
                    label="TARGET",
                    fallback_name=mentions[1].name,
                    fallback_zone="Battlefield",
                )
                if eq_ref is not None and tgt_ref is not None:
                    acc.add_arrow(kind="target", from_ref=eq_ref, to_ref=tgt_ref)
                acc.add_callout(
                    "equip",
                    eq_ref.name if eq_ref else mentions[0].name,
                    target=tgt_ref.name if tgt_ref else mentions[1].name,
                )
            else:
                acc.add_callout("equip", eq_ref.name if eq_ref else mentions[0].name)
            continue

        # 5. Cycle context
        if re.search(r"\bcycl(?:e|ing)\b", low):
            c_ref = index.find(name=mentions[0].name, prefer_zones=("Hand",), prefer_local=True)
            acc.add_highlight(
                c_ref, role="activate", label="CYCLE", fallback_name=mentions[0].name, fallback_zone="Hand"
            )
            acc.add_callout("cycle", c_ref.name if c_ref else mentions[0].name)
            continue

        # 6. Targeted spell / removal / ability:
        #    "target/burn/kill Y with X" vs "cast X targeting/to kill Y"
        if re.search(
            r"\b(?:target(?:ing)?|kill|destroy|exile|remove|bounce|bolt|burn|shoot|point)\b", low
        ) or (
            len(mentions) >= 2
            and re.search(r"\b(?:on|at|with|using)\b", low)
            and re.search(r"\b(?:cast|play|activate|use)\b", low)
        ):
            if len(mentions) >= 2:
                before_first = low[: mentions[0].start]
                between = low[mentions[0].end : mentions[1].start]
                if re.search(
                    r"\b(?:target|kill|destroy|exile|remove|bounce|bolt|burn|shoot)\b", before_first
                ) and re.search(r"\b(?:with|using)\b", between):
                    t_name, s_name = mentions[0].name, mentions[1].name
                else:
                    s_name, t_name = mentions[0].name, mentions[1].name
                is_act = bool(re.search(r"\bactivate\b", low))
                s_ref = index.find(
                    name=s_name,
                    prefer_zones=("Battlefield", "Hand")
                    if is_act
                    else ("Hand", "Command", "Battlefield", "Graveyard", "Exile"),
                    prefer_local=True,
                )
                t_ref = index.find(
                    name=t_name,
                    prefer_zones=("Battlefield", "Stack", "Graveyard"),
                    prefer_local=False,
                )
                s_role = "activate" if is_act else "play"
                s_label = (
                    "ACTIVATE"
                    if is_act
                    else ("RESPOND" if index.stack_nonempty and "respond" in low else "CAST")
                )
                acc.add_highlight(
                    s_ref, role=s_role, label=s_label, fallback_name=s_name, fallback_zone="Hand"
                )
                acc.add_highlight(
                    t_ref, role="target", label="TARGET", fallback_name=t_name, fallback_zone="Battlefield"
                )
                if s_ref is not None and t_ref is not None:
                    acc.add_arrow(kind="target", from_ref=s_ref, to_ref=t_ref, label=dmg_tag)
                acc.add_callout(
                    "activate" if is_act else "cast",
                    s_ref.name if s_ref else s_name,
                    target=t_ref.name if t_ref else t_name,
                    detail=dmg_tag,
                )
                continue

            # Single card + face target ("cast Lightning Strike at opponent's face")
            s_ref = index.find(name=mentions[0].name, prefer_zones=("Hand", "Battlefield", "Stack"))
            if (
                re.search(r"\b(?:opponent|face|their face|them)\b", low)
                and s_ref is not None
                and s_ref.is_local
            ):
                acc.add_highlight(s_ref, role="play", label="CAST")
                acc.add_arrow(kind="target", from_ref=s_ref, to_anchor="opponent_face", label=dmg_tag)
                acc.add_callout("cast", s_ref.name, target="Opponent", detail=dmg_tag)
            else:
                acc.add_highlight(s_ref, role="target", label="TARGET", fallback_name=mentions[0].name)
                acc.add_callout("target", s_ref.name if s_ref else mentions[0].name, detail=dmg_tag)
            continue

        # 7. Surveil / Scry / Bottom / Discard selection verbs
        if re.search(r"\bsurveil\b", low):
            to_gy = bool(re.search(r"\b(?:graveyard|gy|bin|yard|mill)\b", low))
            label = "SURVEIL GY" if to_gy else "SURVEIL TOP"
            role = "cut" if to_gy else "keep"
            for mention in mentions:
                ref = index.find(name=mention.name, prefer_zones=("Selection", "Hand", "Battlefield"))
                acc.add_highlight(
                    ref, role=role, label=label, fallback_name=mention.name, fallback_zone="Selection"
                )
                acc.add_callout("surveil", ref.name if ref else mention.name, detail=label)
            continue

        if re.search(r"\b(?:bottom|put\b.*\bon\s+(?:the\s+)?bottom)\b", low):
            for mention in mentions:
                ref = index.find(name=mention.name, prefer_zones=("Selection", "Hand"))
                acc.add_highlight(
                    ref, role="cut", label="BOTTOM", fallback_name=mention.name, fallback_zone="Hand"
                )
                acc.add_callout("bottom", ref.name if ref else mention.name, detail="BOTTOM")
            continue

        if re.search(r"\bdiscard\b", low):
            for mention in mentions:
                ref = index.find(name=mention.name, prefer_zones=("Hand", "Selection"), prefer_local=True)
                acc.add_highlight(
                    ref, role="cut", label="DISCARD", fallback_name=mention.name, fallback_zone="Hand"
                )
                acc.add_callout("discard", ref.name if ref else mention.name, detail="DISCARD")
            continue

        if re.search(r"\bkeep\b", low) and ("top" in low or "scry" in low or "mulligan" in pending_low):
            for mention in mentions:
                ref = index.find(name=mention.name, prefer_zones=("Selection", "Hand"))
                acc.add_highlight(
                    ref, role="keep", label="KEEP", fallback_name=mention.name, fallback_zone="Selection"
                )
                acc.add_callout("keep", ref.name if ref else mention.name, detail="KEEP")
            continue

        # 8. Cast / Play / Activate / Respond verbs
        if re.search(r"\bactivate\b", low):
            for mention in mentions:
                ref = index.find(
                    name=mention.name, prefer_zones=("Battlefield", "Hand", "Graveyard"), prefer_local=True
                )
                acc.add_highlight(
                    ref,
                    role="activate",
                    label="ACTIVATE",
                    fallback_name=mention.name,
                    fallback_zone="Battlefield",
                )
                acc.add_callout("activate", ref.name if ref else mention.name)
            continue

        if re.search(r"\b(?:cast|play|drop|slam|respond)\b", low):
            is_respond = "respond" in low and index.stack_nonempty
            for mention in mentions:
                ref = index.find(
                    name=mention.name,
                    prefer_zones=("Hand", "Command", "Exile", "Graveyard", "Battlefield"),
                    prefer_local=True,
                )
                if ref is not None and ref.is_land and "cast" not in low:
                    label, kind = "PLAY LAND", "play_land"
                elif is_respond:
                    label, kind = "RESPOND", "respond"
                else:
                    label, kind = "CAST", "cast"
                acc.add_highlight(
                    ref, role="play", label=label, fallback_name=mention.name, fallback_zone="Hand"
                )
                acc.add_callout(kind, ref.name if ref else mention.name)
            continue

        # 9. Generic visible card mention (keeps log-only callout strip informative)
        for mention in mentions:
            ref = index.find(name=mention.name, prefer_zones=("Hand", "Battlefield", "Stack", "Selection"))
            label = "RESPOND" if (ref is not None and ref.zone == "Stack") else "CARD"
            acc.add_highlight(ref, role="mention", label=label, fallback_name=mention.name)
            acc.add_callout("mention", ref.name if ref else mention.name)


def build_match_overlay_frame(
    game_state: Mapping[str, Any] | None,
    *,
    advice_text: str = "",
    structured_actions: Any = None,
    source: str = "coach",
    card_positions: Any = None,
    anchors: Mapping[str, Any] | None = None,
    seq: int = 0,
    expires_at: float | None = None,
    banner_title: str = "",
    banner_subtitle: str = "",
    max_highlights: int = 8,
    max_arrows: int = 6,
    max_callouts: int = 6,
) -> OverlayFrame:
    """Build a clutter-capped ``OverlayFrame(mode="match")`` from actions or advice text.

    Structured actions are extracted first; if none yield cues, free-form
    ``advice_text`` is parsed against cards currently visible in ``game_state``.
    """
    norm_source = normalize_cue_source(source)
    index = _BoardIndex(game_state)
    pos_by_instance, pos_by_grp_zone, anchor_points, screen_size = _unpack_card_positions(
        card_positions, anchors
    )
    acc = _CueAccumulator(index, norm_source, pos_by_instance, pos_by_grp_zone, anchor_points)

    # 1. Structured-first cue extraction
    if structured_actions is not None:
        if (
            isinstance(structured_actions, Mapping)
            or not isinstance(structured_actions, Sequence)
            or isinstance(structured_actions, (str, bytes))
        ):
            action_items: Sequence[Any] = (structured_actions,)
        else:
            action_items = structured_actions
        for action in action_items:
            if action is not None:
                _extract_structured_action(action, acc)

    # 2. Free-form advice fallback when structured actions produced no cues
    if not acc.highlights and not acc.arrows and not acc.callouts and advice_text:
        _extract_from_advice_text(advice_text, acc)

    highlights, arrows, callouts = acc.finalize(
        max_highlights=max_highlights,
        max_arrows=max_arrows,
        max_callouts=max_callouts,
    )

    banner: OverlayBanner | None = None
    if banner_title.strip() or banner_subtitle.strip():
        accent = "cyan" if norm_source == "auto" else "gold"
        banner = OverlayBanner(title=banner_title, subtitle=banner_subtitle, accent=accent)

    if not highlights and not arrows and not callouts and banner is None:
        return empty_overlay_frame(seq=seq)

    geometry_source = "bridge" if acc.matched_any_rect else "callout"
    return OverlayFrame(
        mode="match",
        seq=seq,
        geometry_source=geometry_source,
        expires_at=expires_at,
        screen_size=screen_size,
        banner=banner,
        match_highlights=highlights,
        match_arrows=arrows,
        match_callouts=callouts,
    )
