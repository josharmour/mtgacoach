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

_ACTIONABLE_HIGHLIGHT_ROLES = frozenset({"play", "activate", "attack", "block", "target", "keep", "cut"})
_ACTIONABLE_CALLOUT_KINDS = frozenset(
    {
        "play",
        "activate",
        "attack",
        "block",
        "target",
        "keep",
        "cut",
        "mulligan",
        "scry",
        "surveil",
        "discard",
        "bottom",
        "select",
        "counter",
        "equip",
        "cycle",
        "respond",
        "play_land",
        "cast",
    }
)

_DEFERRED_SUBCLAUSE_SPLIT_RE = re.compile(
    r"(?:"
    r"(?:,\s*|\s+(?:and|but)\s+)(?="
    r"(?:don['’]?t|do\s+not|never)\s+(?:cast|play|drop|slam|activate|attack|block|use|equip|cycle)\b"
    r"|avoid\s+(?:casting|playing|dropping|activating|attacking|blocking|using)\b"
    r"|(?:hold|holding|save|saving)\b"
    r"|pass\b"
    r"|(?:cast|play|drop|slam|activate|attack|block)\b.*\b(?:next\s+turn|for\s+later)\b"
    r")"
    r"|(?:,\s*|\s+)(?=(?:instead\s+of|rather\s+than)\s+(?:casting|playing|dropping|activating|attacking|blocking|using)\b)"
    r")",
    re.IGNORECASE,
)

_FUTURE_PURPOSE_SPLIT_RE = re.compile(
    r"\s+(?=(?:so\s+(?:you|we)\s+(?:can|could|will|'ll)|in\s+order\s+to|to\s+[a-z]+)\b.*\b(?:next\s+turn|for\s+later)\b)",
    re.IGNORECASE,
)

_LEADING_DEFERRED_PREFIX_RE = re.compile(
    r"^\s*(?:hold(?:ing)?|sav(?:e|ing)|wait(?:ing)?|don['’]?t|do\s+not|never|avoid)\b",
    re.IGNORECASE,
)

_DEFERRED_OR_NEGATED_CLAUSE_RE = re.compile(
    r"\b(?:"
    r"(?:don['’]?t|do\s+not|never)\s+(?:cast|play|drop|slam|activate|attack|block|use|equip|cycle|target|spend|waste)"
    r"|avoid\s+(?:casting|playing|dropping|activating|attacking|blocking|using)"
    r"|(?:instead\s+of|rather\s+than)\s+(?:casting|playing|dropping|activating|attacking|blocking|using)"
    r"|no\s+(?:attacks?|blocks?)"
    r"|(?:hold(?:ing)?|sav(?:e|ing))\b.*\b(?:for|until|back|open|up)\b"
    r"|wait\s+to\s+(?:cast|play|drop|activate|attack|use)"
    r"|next\s+turn"
    r"|for\s+later"
    r")\b",
    re.IGNORECASE,
)

_OPPONENT_FACE_WORDS = frozenset({"opponent", "opponent_face", "opp", "face", "them", "player", "their face"})
_LOCAL_FACE_WORDS = frozenset({"self", "local_face", "you", "yourself", "your face"})

_DAMAGE_NUM_RE = re.compile(r"\b(\d+)\s*(?:dmg|damage)\b", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(
    r"(?:(?<=[.!?;\n])\s+|(?:,\s*|\s+)(?:and\s+)?then\b[\s,:;-]*)",
    re.IGNORECASE,
)

_TARGET_VERB_RE = re.compile(
    r"\b(?:"
    r"target(?:s|ing)?|kill(?:s|ing)?|destroy(?:s|ing)?|exile(?:s|ing)?|remove(?:s|ing)?|"
    r"bounce(?:s|ing)?|bolt(?:s|ing)?|burn(?:s|ing)?|shoot(?:s|ing)?|point(?:s|ing)?|"
    r"clear(?:s|ing)?|answer(?:s|ing)?|deal(?:s|ing)?|ping(?:s|ing)?|hit(?:s|ting)?|"
    r"shock(?:s|ing)?|finish(?:es|ing)?|snipe(?:s|ing)?|handle(?:s|ing)?|pressure(?:s|ing)?|"
    r"pick\s+off|take\s+out"
    r")\b",
    re.IGNORECASE,
)

_OBJECT_FIRST_TARGET_VERB_RE = re.compile(
    r"\b(?:"
    r"target(?:s|ing)?|kill(?:s|ing)?|destroy(?:s|ing)?|exile(?:s|ing)?|remove(?:s|ing)?|"
    r"bounce(?:s|ing)?|bolt(?:s|ing)?|burn(?:s|ing)?|shoot(?:s|ing)?|"
    r"clear(?:s|ing)?|answer(?:s|ing)?|ping(?:s|ing)?|hit(?:s|ting)?|"
    r"shock(?:s|ing)?|finish(?:es|ing)?|snipe(?:s|ing)?|handle(?:s|ing)?|pressure(?:s|ing)?|"
    r"pick\s+off|take\s+out"
    r")\b",
    re.IGNORECASE,
)

_FACE_TARGET_RE = re.compile(r"\b(?:opponent(?:'s)?|opp(?:'s)?|face|their\s+face|them)\b", re.IGNORECASE)

_SHORT_NAME_STOPWORDS = frozenset(
    {
        "about",
        "above",
        "after",
        "again",
        "also",
        "always",
        "another",
        "attack",
        "away",
        "back",
        "been",
        "before",
        "below",
        "best",
        "block",
        "bolt",
        "both",
        "bounce",
        "burn",
        "card",
        "cast",
        "clear",
        "counter",
        "dark",
        "dead",
        "deal",
        "deck",
        "done",
        "down",
        "draw",
        "each",
        "early",
        "even",
        "every",
        "evil",
        "exile",
        "face",
        "fast",
        "fire",
        "first",
        "five",
        "four",
        "free",
        "from",
        "full",
        "gain",
        "good",
        "great",
        "half",
        "hand",
        "have",
        "here",
        "high",
        "hold",
        "into",
        "just",
        "keep",
        "kill",
        "land",
        "large",
        "last",
        "late",
        "less",
        "life",
        "little",
        "long",
        "lose",
        "main",
        "mana",
        "many",
        "mill",
        "more",
        "most",
        "much",
        "never",
        "next",
        "nine",
        "none",
        "once",
        "only",
        "open",
        "other",
        "over",
        "pass",
        "play",
        "pure",
        "real",
        "scry",
        "second",
        "seven",
        "shock",
        "short",
        "slow",
        "small",
        "some",
        "still",
        "stop",
        "such",
        "take",
        "target",
        "than",
        "that",
        "them",
        "then",
        "there",
        "they",
        "third",
        "this",
        "time",
        "true",
        "turn",
        "under",
        "very",
        "wait",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "wild",
        "will",
        "with",
        "your",
        "zero",
    }
)


def _extract_short_legendary_name(name: str) -> str:
    """Return pre-comma short name (e.g. ``Crucias`` from ``Crucias, Titan of the Waves``)."""
    if "," not in name:
        return ""
    prefix = name.split(",", 1)[0].strip()
    if len(prefix) < 4:
        return ""
    if prefix.lower() in _SHORT_NAME_STOPWORDS:
        return ""
    return prefix


_BASIC_LAND_NAMES = frozenset(
    {
        "plains",
        "island",
        "swamp",
        "mountain",
        "forest",
        "wastes",
        "snow-covered plains",
        "snow-covered island",
        "snow-covered swamp",
        "snow-covered mountain",
        "snow-covered forest",
    }
)

_NON_LAND_SPELL_TYPES = (
    "instant",
    "sorcery",
    "creature",
    "artifact",
    "enchantment",
    "planeswalker",
    "battle",
    "kindred",
    "tribal",
)


def _is_land_card(ref: _CardRef | None, fallback_name: str = "") -> bool:
    """Return True when ``ref`` (or an unresolved basic land name) is a land."""
    if ref is not None:
        return ref.is_land
    return str(fallback_name or "").strip().lower() in _BASIC_LAND_NAMES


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
        front_tl = self.type_line.split("//", 1)[0].lower()
        if "land" in front_tl:
            return True
        if any("land" in ct.lower() for ct in self.card_types):
            return True
        if self.name.strip().lower() in _BASIC_LAND_NAMES:
            has_non_land_type = any(tok in front_tl for tok in _NON_LAND_SPELL_TYPES) or any(
                any(tok in ct.lower() for tok in _NON_LAND_SPELL_TYPES) for ct in self.card_types
            )
            if not has_non_land_type:
                return True
        return False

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
        self.decision_source_id: int = 0
        self.decision_source_name: str = ""
        self.stack_nonempty: bool = False

        if not isinstance(game_state, Mapping):
            return

        self.pending_decision = str(game_state.get("pending_decision") or "").strip()
        dec_ctx = game_state.get("decision_context")
        if isinstance(dec_ctx, Mapping):
            for key in ("source_instance_id", "source_id", "instance_id"):
                val = _safe_int(dec_ctx.get(key), 0)
                if val > 0:
                    self.decision_source_id = val
                    break
            if self.decision_source_id <= 0 and isinstance(dec_ctx.get("raw"), Mapping):
                self.decision_source_id = _safe_int(dec_ctx["raw"].get("sourceId"), 0)
            src_nm = str(dec_ctx.get("source_card") or "").strip()
            if src_nm and not src_nm.lower().startswith("ability #") and src_nm.lower() != "spell":
                self.decision_source_name = src_nm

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
            ("graveyard", "Graveyard"),
            ("exile", "Exile"),
        ):
            raw_list = zones_map.get(key) or []
            if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
                for obj in raw_list:
                    if isinstance(obj, Mapping):
                        self._add_obj(obj, zone_label)

        # Index Command Zone cards cleanly across standard snapshot layouts
        # ("command", "command_zone", "commanders") in zones_map or top-level state.
        seen_cmd: set[tuple[int, str]] = set()
        cmd_sources = (zones_map, game_state) if zones_map is not game_state else (zones_map,)
        for src_map in cmd_sources:
            for cmd_key in ("command", "command_zone", "commanders"):
                raw_cmd = src_map.get(cmd_key)
                if isinstance(raw_cmd, Sequence) and not isinstance(raw_cmd, (str, bytes)):
                    for obj in raw_cmd:
                        if not isinstance(obj, Mapping):
                            continue
                        iid = max(0, _safe_int(obj.get("instance_id"), 0))
                        nm = str(obj.get("name") or obj.get("modified_name") or "").strip().lower()
                        dedup_key = (iid, "" if iid > 0 else nm)
                        if dedup_key in seen_cmd:
                            continue
                        seen_cmd.add(dedup_key)
                        self._add_obj(obj, "Command")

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
        merged_types: list[str] = []
        for field_name in ("card_types", "types", "modified_types"):
            raw_types = obj.get(field_name)
            if isinstance(raw_types, Sequence) and not isinstance(raw_types, (str, bytes)):
                for t in raw_types:
                    ts = str(t).strip()
                    if ts and ts not in merged_types:
                        merged_types.append(ts)
            elif isinstance(raw_types, str) and raw_types.strip():
                ts = raw_types.strip()
                if ts not in merged_types:
                    merged_types.append(ts)
        card_types = tuple(merged_types)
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
        short = _extract_short_legendary_name(name)
        if short:
            s_key = short.lower()
            s_bucket = self.by_name.setdefault(s_key, [])
            if ref not in s_bucket:
                s_bucket.append(ref)

    def find_decision_source(self) -> _CardRef | None:
        """Resolve the spell/ability source for an active Select Targets decision."""
        if self.decision_source_id > 0 or self.decision_source_name:
            found = self.find(
                instance_id=self.decision_source_id,
                name=self.decision_source_name,
                prefer_zones=("Stack", "Battlefield", "Hand", "Command", "Exile", "Graveyard"),
                prefer_local=True,
            )
            if found is not None:
                return found
        stack_refs = [r for r in self.refs if r.zone == "Stack"]
        if stack_refs:
            for sr in stack_refs:
                if sr.is_local:
                    return sr
            return stack_refs[0]
        return None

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

        def _record(label: str) -> None:
            low = label.lower()
            if len(low) >= 2 and low not in seen:
                seen[low] = label
            short = _extract_short_legendary_name(label)
            if short:
                s_low = short.lower()
                if s_low not in seen:
                    seen[s_low] = short

        for ref in self.refs:
            if ref.zone in ("Hand", "Battlefield", "Stack", "Selection", "Command", "Graveyard", "Exile"):
                _record(ref.name)
                if " // " in ref.name:
                    for face in ref.name.split(" // "):
                        f_clean = face.strip()
                        if f_clean:
                            _record(f_clean)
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
        has_actionable = (
            bool(self.arrows)
            or any(hl.role in _ACTIONABLE_HIGHLIGHT_ROLES for hl in self.highlights)
            or any(c.kind in _ACTIONABLE_CALLOUT_KINDS for c in self.callouts)
        )

        # Deduplicate highlights keeping highest-priority role per (instance_id or name, zone).
        # Drop passive "mention" highlights whenever at least one concrete actionable cue exists.
        best_hl: dict[tuple[int, str, str], MatchHighlight] = {}
        order_hl: list[tuple[int, str, str]] = []
        for hl in self.highlights:
            if has_actionable and hl.role == "mention":
                continue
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

        # Deduplicate callouts cleanly, dropping passive "mention" chips when actions exist.
        seen_callouts: set[tuple[str, str, str]] = set()
        dedup_callouts: list[MatchCallout] = []
        for callout in self.callouts:
            if has_actionable and callout.kind == "mention":
                continue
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
            prefer_zones=("Hand", "Command", "Exile", "Graveyard", "Battlefield"),
            prefer_local=True,
        )
        is_land = (raw_type == "play_land") or _is_land_card(ref, card_name)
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
        elif _is_land_card(ref, card_name):
            label = "PLAY LAND"
            role = "play"
            callout_kind = "play_land"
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
        src_id = _safe_int(_get_field(action, "source_instance_id", "source_id", default=0), 0)
        src_name = (
            str(_get_field(action, "source_card", "source_name", default="") or "").strip() or card_name
        )
        src_ref = (
            index.find(
                instance_id=src_id,
                name=src_name,
                prefer_zones=("Stack", "Battlefield", "Hand", "Command"),
                prefer_local=True,
            )
            if (src_id or src_name)
            else None
        )
        if src_ref is None:
            src_ref = index.find_decision_source()
        effective_src_id = (
            src_ref.instance_id
            if src_ref is not None and src_ref.instance_id > 0
            else (src_id or index.decision_source_id)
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
                if src_ref is not None or effective_src_id > 0:
                    acc.add_arrow(
                        kind="target",
                        from_ref=src_ref,
                        from_instance_id=effective_src_id,
                        to_anchor="opponent_face",
                        label=dmg_tag,
                    )
                acc.add_callout("target", "Opponent", detail=dmg_tag or short_detail)
                continue
            if _is_local_face_target(tid or tname, index):
                if src_ref is not None or effective_src_id > 0:
                    acc.add_arrow(
                        kind="target",
                        from_ref=src_ref,
                        from_instance_id=effective_src_id,
                        to_anchor="local_face",
                        label=dmg_tag,
                    )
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
            t_iid = t_ref.instance_id if t_ref is not None else max(0, tid)
            if (src_ref is not None or effective_src_id > 0) and (t_ref is not None or t_iid > 0):
                if effective_src_id <= 0 or effective_src_id != t_iid:
                    acc.add_arrow(
                        kind="target",
                        from_ref=src_ref,
                        from_instance_id=effective_src_id,
                        to_ref=t_ref,
                        to_instance_id=t_iid,
                        label=dmg_tag,
                    )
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


def _split_advice_clauses(text: str, visible_names: list[str]) -> list[str]:
    """Split advice into actionable subclauses while keeping card names intact."""
    primary_clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c.strip()]
    if not primary_clauses:
        primary_clauses = [text]

    def _split_outside_mentions(segment: str, pattern: re.Pattern[str]) -> list[str]:
        mentions = _find_mentions_in_clause(segment, visible_names)
        cut_spans: list[tuple[int, int]] = []
        for match in pattern.finditer(segment):
            start, end = match.span()
            if any(m.start <= end < m.end or m.start < start < m.end for m in mentions):
                continue
            cut_spans.append((start, end))
        if not cut_spans:
            return [segment]
        parts: list[str] = []
        cursor = 0
        for start, end in cut_spans:
            part = segment[cursor:start].strip()
            if part:
                parts.append(part)
            cursor = end
        tail = segment[cursor:].strip()
        if tail:
            parts.append(tail)
        return parts or [segment]

    clauses: list[str] = []
    for base in primary_clauses:
        for sub in _split_outside_mentions(base, _DEFERRED_SUBCLAUSE_SPLIT_RE):
            if _LEADING_DEFERRED_PREFIX_RE.search(sub):
                clauses.append(sub)
            else:
                clauses.extend(_split_outside_mentions(sub, _FUTURE_PURPOSE_SPLIT_RE))
    return clauses


def _mask_mentions(low: str, mentions: list[_TextMention]) -> str:
    mask_chars = list(low)
    for m in mentions:
        for idx_c in range(m.start, m.end):
            mask_chars[idx_c] = " "
    return "".join(mask_chars)


def _extract_from_advice_text(advice_text: str, acc: _CueAccumulator) -> None:
    """Parse free-form advice text against visible cards in ``game_state``."""
    text = str(advice_text or "").strip()
    if not text:
        return

    index = acc.index
    visible_names = index.visible_match_names()
    clauses = _split_advice_clauses(text, visible_names)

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

        verbs_low = _mask_mentions(low, mentions)

        # Skip clauses that explicitly defer or negate a play so cards mentioned as
        # "don't cast", "hold for next turn", "save for later", or "instead of casting"
        # never emit spurious play/card overlays.
        if _DEFERRED_OR_NEGATED_CLAUSE_RE.search(verbs_low):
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
        #    "target/burn/kill/clear/answer/snipe Y with X", "cast X on Y",
        #    bare "<SpellInHand> <TargetPermanent>", or single-card "<Spell> opponent/face".
        has_non_target_selection_verb = bool(
            re.search(r"\b(?:discard|bottom|surveil|scry|keep|mulligan|hold|save)\b", verbs_low)
        )
        # Exclude non-targeting Magic idioms ("hit four mana", "hit your land drop")
        # before testing _TARGET_VERB_RE.
        target_verbs_low = re.sub(
            r"\bhit(?:s|ting)?\s+(?:(?:your|their|our|the|a|every)\s+)?"
            r"(?:land(?:\s+drops?)?|lands|mana|curve|board|"
            r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:mana|lands?))\b",
            " ",
            verbs_low,
        )
        has_target_verb = bool(_TARGET_VERB_RE.search(target_verbs_low))
        has_prep_and_play = (
            len(mentions) >= 2
            and bool(re.search(r"\b(?:on|at|with|using|into|against)\b", verbs_low))
            and bool(re.search(r"\b(?:cast|play|activate|use|drop|slam)\b", verbs_low))
        )

        # Bare "<SpellInHand/Command> <TargetPermanent/Stack>" (e.g. "Burst Lightning their Optimistic Scavenger", "Shock Najeela")
        bare_pair_targeted = False
        if len(mentions) >= 2 and not has_non_target_selection_verb:
            pair_start = 0
            if len(mentions) >= 3 and re.search(r"\b(?:play|drop)\b", verbs_low[: mentions[0].start]):
                lead_check = index.find(
                    name=mentions[0].name,
                    prefer_zones=("Hand", "Graveyard", "Exile"),
                    prefer_local=True,
                )
                if lead_check is not None and lead_check.is_land and lead_check.is_local:
                    pair_start = 1
            if pair_start + 1 < len(mentions):
                cand_src = index.find(
                    name=mentions[pair_start].name,
                    prefer_zones=("Hand", "Command", "Exile", "Graveyard"),
                    prefer_local=True,
                )
                cand_tgt = index.find(
                    name=mentions[pair_start + 1].name,
                    prefer_zones=("Battlefield", "Stack"),
                    prefer_local=False,
                )
                between_pair = verbs_low[mentions[pair_start].end : mentions[pair_start + 1].start]
                if (
                    cand_src is not None
                    and cand_src.is_local
                    and not cand_src.is_land
                    and cand_src.zone in ("Hand", "Command", "Exile", "Graveyard")
                    and cand_tgt is not None
                    and not cand_tgt.is_local
                    and cand_tgt.zone in ("Battlefield", "Stack")
                    and not re.search(r"\b(?:and\s+cast|and\s+play|or\s+cast|or\s+play)\b", between_pair)
                ):
                    bare_pair_targeted = True

        # Single-card spell aimed at opponent face ("Cast Boltwave at opponent", "Shock face", "Burst Lightning them", "Boltwave opponent")
        single_face_targeted = False
        if len(mentions) == 1 and not has_non_target_selection_verb and _FACE_TARGET_RE.search(verbs_low):
            face_ref = index.find(
                name=mentions[0].name,
                prefer_zones=("Hand", "Command", "Exile", "Graveyard", "Battlefield"),
                prefer_local=True,
            )
            if (
                face_ref is not None
                and face_ref.is_local
                and not face_ref.is_land
                and face_ref.zone in ("Hand", "Command", "Exile", "Graveyard")
            ):
                single_face_targeted = True

        if has_target_verb or has_prep_and_play or bare_pair_targeted or single_face_targeted:
            if len(mentions) >= 3:
                before_lead = verbs_low[: mentions[0].start]
                if not _OBJECT_FIRST_TARGET_VERB_RE.search(before_lead) and re.search(
                    r"\b(?:play|drop)\b", before_lead
                ):
                    lead_ref = index.find(
                        name=mentions[0].name,
                        prefer_zones=("Hand", "Graveyard", "Exile", "Battlefield"),
                        prefer_local=True,
                    )
                    if (
                        lead_ref is not None
                        and lead_ref.is_land
                        and lead_ref.is_local
                        and lead_ref.zone in ("Hand", "Graveyard", "Exile")
                    ):
                        acc.add_highlight(
                            lead_ref,
                            role="play",
                            label="PLAY LAND",
                            fallback_name=mentions[0].name,
                            fallback_zone="Hand",
                        )
                        acc.add_callout("play_land", lead_ref.name)
                        mentions = mentions[1:]

            if len(mentions) >= 2:
                before_first = verbs_low[: mentions[0].start]
                between = verbs_low[mentions[0].end : mentions[1].start]
                if _OBJECT_FIRST_TARGET_VERB_RE.search(before_first) and re.search(
                    r"\b(?:with|using)\b", between
                ):
                    t_name, s_name = mentions[0].name, mentions[1].name
                else:
                    s_name, t_name = mentions[0].name, mentions[1].name
                is_act = bool(re.search(r"\bactivate\b", verbs_low))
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
                s_is_land = (not is_act) and _is_land_card(s_ref, s_name)
                s_role = "activate" if is_act else "play"
                if is_act:
                    s_label = "ACTIVATE"
                    s_kind = "activate"
                elif s_is_land:
                    s_label = "PLAY LAND"
                    s_kind = "play_land"
                elif index.stack_nonempty and "respond" in verbs_low:
                    s_label = "RESPOND"
                    s_kind = "respond"
                else:
                    s_label = "CAST"
                    s_kind = "cast"
                acc.add_highlight(
                    s_ref, role=s_role, label=s_label, fallback_name=s_name, fallback_zone="Hand"
                )
                acc.add_highlight(
                    t_ref, role="target", label="TARGET", fallback_name=t_name, fallback_zone="Battlefield"
                )
                if s_ref is not None and t_ref is not None:
                    acc.add_arrow(kind="target", from_ref=s_ref, to_ref=t_ref, label=dmg_tag)
                acc.add_callout(
                    s_kind,
                    s_ref.name if s_ref else s_name,
                    target=t_ref.name if t_ref else t_name,
                    detail=dmg_tag,
                )
                continue

            # Single card + face target ("Cast Boltwave at opponent", "Shock face", "Burst Lightning them")
            s_ref = index.find(
                name=mentions[0].name,
                prefer_zones=("Hand", "Command", "Exile", "Graveyard", "Battlefield", "Stack"),
            )
            if _FACE_TARGET_RE.search(verbs_low) and s_ref is not None and s_ref.is_local:
                if _is_land_card(s_ref, mentions[0].name):
                    acc.add_highlight(s_ref, role="play", label="PLAY LAND")
                    acc.add_callout("play_land", s_ref.name, detail=dmg_tag)
                else:
                    is_act = bool(re.search(r"\bactivate\b", verbs_low)) or s_ref.zone == "Battlefield"
                    acc.add_highlight(
                        s_ref,
                        role="activate" if is_act else "play",
                        label="ACTIVATE" if is_act else "CAST",
                    )
                    acc.add_arrow(kind="target", from_ref=s_ref, to_anchor="opponent_face", label=dmg_tag)
                    acc.add_callout(
                        "activate" if is_act else "cast", s_ref.name, target="Opponent", detail=dmg_tag
                    )
                continue

            t_ref = index.find(
                name=mentions[0].name,
                prefer_zones=("Battlefield", "Stack", "Graveyard", "Hand"),
                prefer_local=False,
            )
            if t_ref is None or t_ref.zone != "Hand":
                acc.add_highlight(t_ref, role="target", label="TARGET", fallback_name=mentions[0].name)
                dec_src = index.find_decision_source()
                eff_src_id = (
                    dec_src.instance_id
                    if dec_src is not None and dec_src.instance_id > 0
                    else index.decision_source_id
                )
                t_iid = t_ref.instance_id if t_ref is not None else 0
                if (dec_src is not None or eff_src_id > 0) and t_ref is not None and eff_src_id != t_iid:
                    acc.add_arrow(
                        kind="target",
                        from_ref=dec_src,
                        from_instance_id=eff_src_id,
                        to_ref=t_ref,
                        label=dmg_tag,
                    )
                acc.add_callout("target", t_ref.name if t_ref else mentions[0].name, detail=dmg_tag)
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
                if _is_land_card(ref, mention.name):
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


# ── Multipart Turn Step-Advancement & Position Re-attachment ──────────

_PRIMARY_STEP_ROLES = frozenset({"play", "activate"})
_GENERIC_PRIORITY_PROMPTS = frozenset({"", "action required", "actions available"})


def _normalize_step_decision(pending: Any) -> str:
    raw = str(pending or "").strip().lower()
    return "" if raw in _GENERIC_PRIORITY_PROMPTS else raw


def _same_step_window(
    previous_state: Mapping[str, Any] | None,
    current_state: Mapping[str, Any] | None,
) -> bool:
    """True when both snapshots belong to the same match/turn/phase/step window."""
    if not isinstance(previous_state, Mapping) or not isinstance(current_state, Mapping):
        return False
    if current_state.get("game_over") or current_state.get("match_ended"):
        return False
    if current_state.get("last_game_result") and not current_state.get("pending_decision"):
        if current_state.get("last_game_result") != previous_state.get("last_game_result"):
            return False

    prev_match = str(previous_state.get("match_id") or "")
    cur_match = str(current_state.get("match_id") or "")
    if prev_match != cur_match:
        return False

    prev_game = previous_state.get("game_number")
    cur_game = current_state.get("game_number")
    if prev_game is not None and cur_game is not None and prev_game != cur_game:
        return False

    prev_turn = previous_state.get("turn") if isinstance(previous_state.get("turn"), Mapping) else {}
    cur_turn = current_state.get("turn") if isinstance(current_state.get("turn"), Mapping) else {}
    if _safe_int(prev_turn.get("turn_number"), 0) != _safe_int(cur_turn.get("turn_number"), 0):
        return False
    if str(prev_turn.get("phase") or "") != str(cur_turn.get("phase") or ""):
        return False
    if str(prev_turn.get("step") or "") != str(cur_turn.get("step") or ""):
        return False

    prev_dec = _normalize_step_decision(previous_state.get("pending_decision"))
    cur_dec = _normalize_step_decision(current_state.get("pending_decision"))
    if cur_dec != prev_dec and cur_dec != "":
        return False
    return True


def _local_lands_played(game_state: Mapping[str, Any] | None) -> int | None:
    if not isinstance(game_state, Mapping):
        return None
    turn = game_state.get("turn")
    if isinstance(turn, Mapping):
        lp = _opt_int(turn.get("lands_played"))
        if lp is not None:
            return lp
    lp_top = _opt_int(game_state.get("lands_played"))
    if lp_top is not None:
        return lp_top
    players = game_state.get("players")
    if isinstance(players, Sequence):
        for p in players:
            if isinstance(p, Mapping) and (p.get("is_local") or p.get("is_self")):
                lp_p = _opt_int(p.get("lands_played"))
                if lp_p is not None:
                    return lp_p
    return None


def _count_local_in_zone(index: _BoardIndex, name: str, zone: str) -> int:
    name_low = name.strip().lower()
    zone_low = zone.strip().lower()
    return sum(
        1
        for ref in index.refs
        if ref.is_local and ref.zone.lower() == zone_low and ref.name.lower() == name_low
    )


def _local_battlefield_land_count(index: _BoardIndex) -> int:
    return sum(1 for ref in index.refs if ref.is_local and ref.zone == "Battlefield" and ref.is_land)


def _is_primary_step_completed(
    hl: MatchHighlight,
    prev_index: _BoardIndex,
    cur_index: _BoardIndex,
    *,
    land_drop_used: bool,
) -> bool:
    label_up = str(hl.label or "").strip().upper()
    zone_low = str(hl.zone or "").strip().lower()
    if label_up == "PLAY LAND":
        if land_drop_used:
            return True
        if hl.instance_id > 0:
            cur_ref = cur_index.by_instance.get(hl.instance_id)
            if cur_ref is None or cur_ref.zone.lower() != zone_low:
                return True
        if _count_local_in_zone(cur_index, hl.name, hl.zone) < _count_local_in_zone(
            prev_index, hl.name, hl.zone
        ):
            return True
        return False

    if label_up in ("CAST", "RESPOND", "COUNTER", "CYCLE"):
        if hl.instance_id > 0:
            cur_ref = cur_index.by_instance.get(hl.instance_id)
            if cur_ref is None or cur_ref.zone.lower() != zone_low:
                return True
        else:
            cur_ref = cur_index.find(name=hl.name, prefer_zones=(hl.zone,), prefer_local=True)
            if cur_ref is None or cur_ref.zone.lower() != zone_low:
                return True
        if _count_local_in_zone(cur_index, hl.name, hl.zone) < _count_local_in_zone(
            prev_index, hl.name, hl.zone
        ):
            return True
        return False

    if label_up in ("ACTIVATE", "EQUIP"):
        if hl.instance_id > 0:
            cur_ref = cur_index.by_instance.get(hl.instance_id)
            if cur_ref is None or cur_ref.zone.lower() != zone_low:
                return True
        else:
            cur_ref = cur_index.find(name=hl.name, prefer_zones=(hl.zone,), prefer_local=True)
            if cur_ref is None or cur_ref.zone.lower() != zone_low:
                return True
        return False

    return False


def _label_to_callout_kind(label: str) -> str:
    low = str(label or "").strip().lower()
    if low == "play land":
        return "play_land"
    if low in ("cast", "respond", "counter", "activate", "equip", "cycle"):
        return low
    return "cast"


def advance_match_overlay_frame(
    previous_frame: OverlayFrame | Mapping[str, Any] | None,
    previous_state: Mapping[str, Any] | None,
    current_state: Mapping[str, Any] | None,
    *,
    card_positions: Any = None,
    anchors: Mapping[str, Any] | None = None,
    seq: int = 0,
    expires_at: float | None = None,
    max_highlights: int = 8,
    max_arrows: int = 6,
    max_callouts: int = 6,
) -> OverlayFrame | None:
    """Prune completed step(s) from a multipart match cue and return the remaining frame.

    Returns an updated ``OverlayFrame(mode="match")`` ONLY when:
    1. ``current_state`` is in the same match/turn/phase/step window as ``previous_state``,
    2. At least one actionable step in ``previous_frame`` was just completed, AND
    3. At least one actionable step in ``previous_frame`` still remains uncompleted.

    Returns ``None`` when the cue is single-step, fully completed, diverged from,
    or the turn/phase/step/decision moved on (signaling the caller to clear).
    """
    if previous_frame is None:
        return None
    frame = (
        previous_frame
        if isinstance(previous_frame, OverlayFrame)
        else OverlayFrame.from_dict(dict(previous_frame))
    )
    if frame.mode != "match" or not frame.match_highlights:
        return None
    if not _same_step_window(previous_state, current_state):
        return None

    primaries = [hl for hl in frame.match_highlights if hl.role in _PRIMARY_STEP_ROLES]
    if len(primaries) < 2:
        return None

    prev_index = _BoardIndex(previous_state)
    cur_index = _BoardIndex(current_state)

    prev_lp = _local_lands_played(previous_state)
    cur_lp = _local_lands_played(current_state)
    land_drop_used = (
        prev_lp is not None and cur_lp is not None and cur_lp > prev_lp
    ) or _local_battlefield_land_count(cur_index) > _local_battlefield_land_count(prev_index)

    completed_count = 0
    remaining_primaries: list[MatchHighlight] = []
    for hl in primaries:
        if _is_primary_step_completed(hl, prev_index, cur_index, land_drop_used=land_drop_used):
            completed_count += 1
        else:
            remaining_primaries.append(hl)

    if completed_count == 0 or not remaining_primaries:
        return None

    norm_source = normalize_cue_source(remaining_primaries[0].source)
    pos_by_instance, pos_by_grp_zone, anchor_points, screen_size = _unpack_card_positions(
        card_positions, anchors
    )
    acc = _CueAccumulator(cur_index, norm_source, pos_by_instance, pos_by_grp_zone, anchor_points)

    kept_keys: set[tuple[str, str]] = set()
    kept_primaries: list[tuple[MatchHighlight, _CardRef | None, list[str]]] = []

    for hl in remaining_primaries:
        cur_ref = cur_index.find(
            instance_id=hl.instance_id,
            name=hl.name,
            prefer_zones=(hl.zone, "Hand", "Command", "Exile", "Graveyard", "Battlefield"),
            prefer_local=True,
        )
        if cur_ref is None:
            continue

        # Attach any arrows originating from this remaining primary step.
        step_arrows = [
            arr for arr in frame.match_arrows if hl.instance_id > 0 and arr.from_instance_id == hl.instance_id
        ]
        perm_arrows = [arr for arr in step_arrows if not arr.to_anchor and arr.to_instance_id > 0]
        resolved_perm_targets: list[tuple[BoardArrow, _CardRef]] = []
        for arr in perm_arrows:
            t_ref = cur_index.find(
                instance_id=arr.to_instance_id,
                prefer_zones=("Battlefield", "Stack", "Graveyard", "Exile"),
            )
            if t_ref is not None:
                resolved_perm_targets.append((arr, t_ref))
        # If this step exclusively targeted permanent(s) that are all gone, drop it as stale.
        if perm_arrows and not resolved_perm_targets and not any(arr.to_anchor for arr in step_arrows):
            continue

        acc.add_highlight(
            cur_ref,
            role=hl.role,
            label=hl.label,
            fallback_name=hl.name,
            fallback_zone=hl.zone,
            fallback_instance_id=hl.instance_id,
            fallback_grp_id=hl.grp_id,
        )
        target_names: list[str] = []
        for arr in step_arrows:
            if arr.to_anchor:
                acc.add_arrow(
                    kind=arr.kind,
                    from_ref=cur_ref,
                    from_instance_id=cur_ref.instance_id,
                    to_anchor=arr.to_anchor,
                    label=arr.label,
                )
                target_names.append("Opponent" if arr.to_anchor == "opponent_face" else "You")
        for arr, t_ref in resolved_perm_targets:
            acc.add_highlight(t_ref, role="target", label="TARGET")
            acc.add_arrow(
                kind=arr.kind,
                from_ref=cur_ref,
                from_instance_id=cur_ref.instance_id,
                to_ref=t_ref,
                label=arr.label,
            )
            target_names.append(t_ref.name)

        c_kind = _label_to_callout_kind(hl.label)
        kept_keys.add((cur_ref.name.lower(), c_kind))
        kept_keys.add((hl.name.lower(), c_kind))
        kept_primaries.append((hl, cur_ref, target_names))

    if not kept_primaries:
        return None

    matched_callouts = [c for c in frame.match_callouts if (c.card.lower(), c.kind.lower()) in kept_keys]
    if matched_callouts:
        for c in matched_callouts:
            acc.add_callout(c.kind, c.card, target=c.target, detail=c.detail)
    else:
        for hl, cur_ref, target_names in kept_primaries:
            acc.add_callout(
                _label_to_callout_kind(hl.label),
                cur_ref.name if cur_ref is not None else hl.name,
                target=", ".join(target_names[:2]),
            )

    highlights, arrows, callouts = acc.finalize(
        max_highlights=max_highlights,
        max_arrows=max_arrows,
        max_callouts=max_callouts,
    )
    if not highlights and not arrows and not callouts:
        return None

    geometry_source = "bridge" if acc.matched_any_rect else "callout"
    return OverlayFrame(
        mode="match",
        seq=seq,
        geometry_source=geometry_source,
        expires_at=expires_at if expires_at is not None else frame.expires_at,
        screen_size=screen_size,
        banner=frame.banner,
        match_highlights=highlights,
        match_arrows=arrows,
        match_callouts=callouts,
    )


def reattach_match_overlay_positions(
    frame: OverlayFrame,
    game_state: Mapping[str, Any] | None,
    *,
    card_positions: Any = None,
    anchors: Mapping[str, Any] | None = None,
    expires_at: float | None = None,
) -> OverlayFrame:
    """Refresh rect/point geometry on an existing match ``OverlayFrame`` without re-parsing text."""
    if frame.mode != "match":
        return frame
    index = _BoardIndex(game_state)
    pos_by_instance, pos_by_grp_zone, anchor_points, screen_size = _unpack_card_positions(
        card_positions, anchors
    )
    acc = _CueAccumulator(
        index,
        frame.match_highlights[0].source if frame.match_highlights else "coach",
        pos_by_instance,
        pos_by_grp_zone,
        anchor_points,
    )
    new_highlights: list[MatchHighlight] = []
    for hl in frame.match_highlights:
        rect = acc._lookup_rect(hl.instance_id, hl.grp_id, hl.zone)
        new_highlights.append(
            MatchHighlight(
                instance_id=hl.instance_id,
                grp_id=hl.grp_id,
                name=hl.name,
                zone=hl.zone,
                role=hl.role,
                label=hl.label,
                source=hl.source,
                hand_index=hl.hand_index,
                hand_total=hl.hand_total,
                rect=rect,
            )
        )
    new_arrows: list[BoardArrow] = []
    for arr in frame.match_arrows:
        f_ref = index.by_instance.get(arr.from_instance_id) if arr.from_instance_id > 0 else None
        t_ref = index.by_instance.get(arr.to_instance_id) if arr.to_instance_id > 0 else None
        from_rect = acc._lookup_rect(
            arr.from_instance_id,
            f_ref.grp_id if f_ref is not None else 0,
            f_ref.zone if f_ref is not None else "",
        )
        to_rect = (
            acc._lookup_rect(
                arr.to_instance_id,
                t_ref.grp_id if t_ref is not None else 0,
                t_ref.zone if t_ref is not None else "",
            )
            if not arr.to_anchor
            else None
        )
        to_point = acc._resolve_anchor_point(arr.to_anchor, from_rect is not None) if arr.to_anchor else None
        new_arrows.append(
            BoardArrow(
                kind=arr.kind,
                from_instance_id=arr.from_instance_id,
                to_instance_id=arr.to_instance_id,
                to_anchor=arr.to_anchor,
                label=arr.label,
                source=arr.source,
                from_rect=from_rect,
                to_rect=to_rect,
                to_point=to_point,
            )
        )
    geometry_source = "bridge" if acc.matched_any_rect else "callout"
    return OverlayFrame(
        mode="match",
        seq=frame.seq,
        geometry_source=geometry_source,
        expires_at=expires_at if expires_at is not None else frame.expires_at,
        screen_size=screen_size or frame.screen_size,
        banner=frame.banner,
        match_highlights=tuple(new_highlights),
        match_arrows=tuple(new_arrows),
        match_callouts=frame.match_callouts,
    )
