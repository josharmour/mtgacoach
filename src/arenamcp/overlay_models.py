"""Unified Visual Coaching Overlay data models, validation, and draft frame builder.

Pure, zero-UI Shared Core contract exchanged between coaching engines and the
desktop overlay renderer across Draft, Match, and Limited Deckbuilder screens.
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from arenamcp.draft_grades import (
    compute_distribution,
    format_grade_wr,
    grade_rank,
    normalize_grade,
    resolve_card_grade,
)

VALID_MODES: frozenset[str] = frozenset({"none", "draft", "match", "deckbuild"})
VALID_GEOMETRY_SOURCES: frozenset[str] = frozenset({"bridge", "grid", "callout"})
VALID_BANNER_ACCENTS: frozenset[str] = frozenset({"gold", "cyan", "green", "amber", "crimson"})
VALID_BANNER_KINDS: frozenset[str] = frozenset({"", "play", "alert"})
VALID_STATUS_STATES: frozenset[str] = frozenset({"thinking", "active", "paused", "idle", "warning"})
VALID_STATUS_POSITIONS: frozenset[str] = frozenset({"top_left", "top_right", "bottom_left"})
VALID_DECISION_KINDS: frozenset[str] = frozenset(
    {"pass", "mulligan", "modal", "land_entry", "warning", "decision"}
)
VALID_DECISION_PLACEMENTS: frozenset[str] = frozenset({"bottom_right", "top_center"})
VALID_DECKBUILD_VARIANTS: frozenset[str] = frozenset({"limited", "sideboard", "constructed"})
VALID_LANE_FITS: frozenset[str] = frozenset({"on_color", "splash", "off_color", "open"})
VALID_HIGHLIGHT_ROLES: frozenset[str] = frozenset(
    {"play", "activate", "attack", "block", "target", "keep", "cut", "mention"}
)
VALID_ARROW_KINDS: frozenset[str] = frozenset({"target", "attack", "block"})
VALID_ARROW_ANCHORS: frozenset[str] = frozenset({"", "opponent_face", "local_face"})
VALID_DECKBUILD_ACTIONS: frozenset[str] = frozenset({"add", "cut", "keep"})
VALID_DECKBUILD_ZONES: frozenset[str] = frozenset({"sideboard", "main_deck"})

_COLOR_ORDER = "WUBRG"
_MANA_PIP_RE = re.compile(r"\{([^}]+)\}")

# Concise HUD overrides for verbose mechanic descriptions.
_SHORT_MECHANIC_LABELS: dict[str, str] = {
    "artifact_presence": "Artifacts",
    "equipment_card": "Equipment",
    "spell_recursion": "Spell Recursion",
    "off_hand": "Exile/GY Cast",
    "prepared": "Prepared",
}
_GENERIC_SYNERGY_MECHANICS: frozenset[str] = frozenset({"creature_entry", "noncreature_spell"})


def _clamp01_default(value: Any, default: float = 1.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    if parsed <= 0.0:
        return 0.0
    if parsed >= 1.0:
        return 1.0
    return round(parsed, 6)


def _clamp01(value: Any) -> float:
    return _clamp01_default(value, default=0.0)


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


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


def normalize_cue_source(source: Any) -> str:
    """Normalize a cue source label strictly to ``"coach"`` or ``"auto"``."""
    raw = str(source or "").strip().lower()
    if raw.startswith("auto"):
        return "auto"
    return "coach"


def _normalize_color_set(raw: Any) -> set[str]:
    if isinstance(raw, (list, tuple, set, frozenset)):
        chars = {str(item).strip().upper() for item in raw}
    else:
        chars = set(str(raw or "").strip().upper())
    return {ch for ch in chars if ch in _COLOR_ORDER}


def _normalize_screen_size(raw: Any) -> tuple[int, int] | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        w = _safe_int(raw[0], 0)
        h = _safe_int(raw[1], 0)
        if w > 0 and h > 0:
            return (w, h)
    return None


@dataclass(frozen=True)
class OverlayRect:
    """Normalized top-left screen rectangle inside ``[0.0, 1.0]^2``."""

    nx: float
    ny: float
    nw: float
    nh: float

    def __post_init__(self) -> None:
        x = _clamp01(self.nx)
        y = _clamp01(self.ny)
        w = _clamp01(self.nw)
        h = _clamp01(self.nh)
        if x + w > 1.0:
            w = round(max(0.0, 1.0 - x), 6)
        if y + h > 1.0:
            h = round(max(0.0, 1.0 - y), 6)
        object.__setattr__(self, "nx", x)
        object.__setattr__(self, "ny", y)
        object.__setattr__(self, "nw", w)
        object.__setattr__(self, "nh", h)

    @property
    def right(self) -> float:
        return round(min(1.0, self.nx + self.nw), 6)

    @property
    def bottom(self) -> float:
        return round(min(1.0, self.ny + self.nh), 6)

    @property
    def center(self) -> OverlayPoint:
        return OverlayPoint(self.nx + self.nw * 0.5, self.ny + self.nh * 0.5)

    @property
    def is_empty(self) -> bool:
        return self.nw <= 0.0 or self.nh <= 0.0

    def to_dict(self) -> dict[str, float]:
        return {"nx": self.nx, "ny": self.ny, "nw": self.nw, "nh": self.nh}

    @classmethod
    def from_dict(cls, data: Any) -> OverlayRect | None:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            return None
        if not all(key in data for key in ("nx", "ny", "nw", "nh")):
            return None
        return cls(
            nx=data.get("nx", 0.0),
            ny=data.get("ny", 0.0),
            nw=data.get("nw", 0.0),
            nh=data.get("nh", 0.0),
        )


@dataclass(frozen=True)
class OverlayPoint:
    """Normalized top-left screen point inside ``[0.0, 1.0]^2``."""

    nx: float
    ny: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "nx", _clamp01(self.nx))
        object.__setattr__(self, "ny", _clamp01(self.ny))

    def to_dict(self) -> dict[str, float]:
        return {"nx": self.nx, "ny": self.ny}

    @classmethod
    def from_dict(cls, data: Any) -> OverlayPoint | None:
        if isinstance(data, cls):
            return data
        if isinstance(data, (list, tuple)) and len(data) == 2:
            return cls(nx=data[0], ny=data[1])
        if not isinstance(data, Mapping):
            return None
        if "nx" not in data or "ny" not in data:
            return None
        return cls(nx=data.get("nx", 0.0), ny=data.get("ny", 0.0))


@dataclass(frozen=True)
class OverlayBanner:
    """Slim top-edge HUD summary pill inside Arena's client rect."""

    title: str
    subtitle: str = ""
    accent: str = "gold"
    kind: str = ""

    def __post_init__(self) -> None:
        accent = str(self.accent or "gold").strip().lower()
        if accent not in VALID_BANNER_ACCENTS:
            accent = "gold"
        kind = str(self.kind or "").strip().lower()
        if kind not in VALID_BANNER_KINDS:
            kind = ""
        object.__setattr__(self, "title", str(self.title or "").strip())
        object.__setattr__(self, "subtitle", str(self.subtitle or "").strip())
        object.__setattr__(self, "accent", accent)
        object.__setattr__(self, "kind", kind)

    def to_dict(self) -> dict[str, str]:
        out = {"title": self.title, "subtitle": self.subtitle, "accent": self.accent}
        if self.kind:
            out["kind"] = self.kind
        return out

    @classmethod
    def from_dict(cls, data: Any) -> OverlayBanner | None:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            return None
        title = str(data.get("title") or "").strip()
        subtitle = str(data.get("subtitle") or "").strip()
        if not title and not subtitle:
            return None
        return cls(
            title=title,
            subtitle=subtitle,
            accent=str(data.get("accent") or "gold"),
            kind=str(data.get("kind") or ""),
        )


@dataclass(frozen=True)
class OverlayStatusPill:
    """Compact floating HUD status pill (e.g. thinking, active, paused, warning)."""

    label: str
    detail: str = ""
    accent: str = "cyan"
    state: str = "thinking"
    position: str = "top_left"

    def __post_init__(self) -> None:
        accent = str(self.accent or "cyan").strip().lower()
        if accent not in VALID_BANNER_ACCENTS:
            accent = "cyan"
        state = str(self.state or "thinking").strip().lower()
        if state not in VALID_STATUS_STATES:
            state = "thinking"
        position = str(self.position or "top_left").strip().lower()
        if position not in VALID_STATUS_POSITIONS:
            position = "top_left"
        object.__setattr__(self, "label", str(self.label or "").strip())
        object.__setattr__(self, "detail", str(self.detail or "").strip())
        object.__setattr__(self, "accent", accent)
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "position", position)

    def to_dict(self) -> dict[str, str]:
        return {
            "label": self.label,
            "detail": self.detail,
            "accent": self.accent,
            "state": self.state,
            "position": self.position,
        }

    @classmethod
    def from_dict(cls, data: Any) -> OverlayStatusPill | None:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            return None
        label = str(data.get("label") or "").strip()
        detail = str(data.get("detail") or "").strip()
        if not label and not detail:
            return None
        return cls(
            label=label,
            detail=detail,
            accent=str(data.get("accent") or "cyan"),
            state=str(data.get("state") or "thinking"),
            position=str(data.get("position") or "top_left"),
        )


@dataclass(frozen=True)
class OverlayDecisionChip:
    """Compact HUD chip for non-board decisions, prompts, or danger warnings."""

    kind: str = "decision"
    label: str = ""
    detail: str = ""
    accent: str = "gold"
    placement: str = "top_center"

    def __post_init__(self) -> None:
        kind = str(self.kind or "decision").strip().lower()
        if kind not in VALID_DECISION_KINDS:
            kind = "decision"
        accent = str(self.accent or "gold").strip().lower()
        if accent not in VALID_BANNER_ACCENTS:
            accent = "gold"
        placement = str(self.placement or "top_center").strip().lower()
        if placement not in VALID_DECISION_PLACEMENTS:
            placement = "top_center"
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "label", str(self.label or "").strip())
        object.__setattr__(self, "detail", str(self.detail or "").strip())
        object.__setattr__(self, "accent", accent)
        object.__setattr__(self, "placement", placement)

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "label": self.label,
            "detail": self.detail,
            "accent": self.accent,
            "placement": self.placement,
        }

    @classmethod
    def from_dict(cls, data: Any) -> OverlayDecisionChip | None:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            return None
        label = str(data.get("label") or "").strip()
        detail = str(data.get("detail") or "").strip()
        raw_kind = str(data.get("kind") or "").strip()
        if not label and not detail and not raw_kind:
            return None
        return cls(
            kind=raw_kind or "decision",
            label=label,
            detail=detail,
            accent=str(data.get("accent") or "gold"),
            placement=str(data.get("placement") or "top_center"),
        )


def _normalize_curve(raw: Any) -> tuple[tuple[str, int], ...]:
    if not raw:
        return ()
    items: list[tuple[str, int]] = []
    if isinstance(raw, Mapping):
        for bucket, count in raw.items():
            b = str(bucket or "").strip()
            if b:
                items.append((b, max(0, _safe_int(count, 0))))
        return tuple(items)
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for entry in raw:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                b = str(entry[0] or "").strip()
                if b:
                    items.append((b, max(0, _safe_int(entry[1], 0))))
    return tuple(items)


def _normalize_needs(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, (str, bytes)):
        text = str(raw).strip()
        return (text,) if text else ()
    if isinstance(raw, Sequence):
        return tuple(str(item).strip() for item in raw if str(item or "").strip())
    return ()


@dataclass(frozen=True)
class DraftPoolPulse:
    """Compact draft pool snapshot: lane, type split, mana curve, and inferred needs."""

    lane: str = ""
    creatures: int = 0
    spells: int = 0
    lands: int = 0
    total_picked: int = 0
    curve: tuple[tuple[str, int], ...] = ()
    needs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "lane", str(self.lane or "").strip())
        object.__setattr__(self, "creatures", max(0, _safe_int(self.creatures, 0)))
        object.__setattr__(self, "spells", max(0, _safe_int(self.spells, 0)))
        object.__setattr__(self, "lands", max(0, _safe_int(self.lands, 0)))
        object.__setattr__(self, "total_picked", max(0, _safe_int(self.total_picked, 0)))
        object.__setattr__(self, "curve", _normalize_curve(self.curve))
        object.__setattr__(self, "needs", _normalize_needs(self.needs))

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane": self.lane,
            "creatures": self.creatures,
            "spells": self.spells,
            "lands": self.lands,
            "total_picked": self.total_picked,
            "curve": [[bucket, count] for bucket, count in self.curve],
            "needs": list(self.needs),
        }

    @classmethod
    def from_dict(cls, data: Any) -> DraftPoolPulse | None:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            return None
        return cls(
            lane=data.get("lane", ""),
            creatures=data.get("creatures", 0),
            spells=data.get("spells", 0),
            lands=data.get("lands", 0),
            total_picked=data.get("total_picked", 0),
            curve=data.get("curve") or (),
            needs=data.get("needs") or (),
        )


@dataclass(frozen=True)
class DraftCardBadge:
    """Overlay tier badge for one visible card in a draft pack."""

    grp_id: int
    slot_index: int
    name: str
    grade: str = ""
    gih_wr: float | None = None
    alsa: float | None = None
    iwd: float | None = None
    play_rate: float | None = None
    role_tag: str = ""
    rank: int = 0
    is_recommended: bool = False
    pick_badge: str = ""
    lane_fit: str = "open"
    reason: str = ""
    rect: OverlayRect | None = None
    synergy_tag: str = ""
    likely_wheels: bool = False

    def __post_init__(self) -> None:
        lane_fit = str(self.lane_fit or "open").strip().lower()
        if lane_fit not in VALID_LANE_FITS:
            lane_fit = "open"
        rect = OverlayRect.from_dict(self.rect) if self.rect is not None else None
        object.__setattr__(self, "grp_id", _safe_int(self.grp_id, 0))
        object.__setattr__(self, "slot_index", max(0, _safe_int(self.slot_index, 0)))
        object.__setattr__(self, "name", str(self.name or "").strip())
        object.__setattr__(self, "grade", normalize_grade(self.grade))
        object.__setattr__(self, "gih_wr", _opt_float(self.gih_wr))
        object.__setattr__(self, "alsa", _opt_float(self.alsa))
        object.__setattr__(self, "iwd", _opt_float(self.iwd))
        object.__setattr__(self, "play_rate", _opt_float(self.play_rate))
        object.__setattr__(self, "role_tag", str(self.role_tag or "").strip())
        object.__setattr__(self, "rank", max(0, _safe_int(self.rank, 0)))
        object.__setattr__(self, "is_recommended", bool(self.is_recommended))
        object.__setattr__(self, "pick_badge", str(self.pick_badge or "").strip())
        object.__setattr__(self, "lane_fit", lane_fit)
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(self, "rect", rect)
        object.__setattr__(self, "synergy_tag", str(self.synergy_tag or "").strip())
        object.__setattr__(self, "likely_wheels", bool(self.likely_wheels))

    def to_dict(self) -> dict[str, Any]:
        return {
            "grp_id": self.grp_id,
            "slot_index": self.slot_index,
            "name": self.name,
            "grade": self.grade,
            "gih_wr": self.gih_wr,
            "alsa": self.alsa,
            "iwd": self.iwd,
            "play_rate": self.play_rate,
            "role_tag": self.role_tag,
            "rank": self.rank,
            "is_recommended": self.is_recommended,
            "pick_badge": self.pick_badge,
            "lane_fit": self.lane_fit,
            "reason": self.reason,
            "rect": self.rect.to_dict() if self.rect is not None else None,
            "synergy_tag": self.synergy_tag,
            "likely_wheels": self.likely_wheels,
        }

    @classmethod
    def from_dict(cls, data: Any) -> DraftCardBadge:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for DraftCardBadge, got {type(data).__name__}")
        return cls(
            grp_id=data.get("grp_id", 0),
            slot_index=data.get("slot_index", 0),
            name=data.get("name", ""),
            grade=data.get("grade", ""),
            gih_wr=data.get("gih_wr"),
            alsa=data.get("alsa"),
            iwd=data.get("iwd"),
            play_rate=data.get("play_rate"),
            role_tag=data.get("role_tag", ""),
            rank=data.get("rank", 0),
            is_recommended=bool(data.get("is_recommended", False)),
            pick_badge=data.get("pick_badge", ""),
            lane_fit=data.get("lane_fit", "open"),
            reason=data.get("reason", ""),
            rect=OverlayRect.from_dict(data.get("rect")),
            synergy_tag=data.get("synergy_tag", ""),
            likely_wheels=bool(data.get("likely_wheels", False)),
        )


@dataclass(frozen=True)
class MatchHighlight:
    """Card highlight ring and action pill for live match coaching."""

    instance_id: int
    grp_id: int
    name: str
    zone: str
    role: str
    label: str
    source: str = "coach"
    hand_index: int | None = None
    hand_total: int | None = None
    rect: OverlayRect | None = None
    step_index: int = 0
    is_active_step: bool = True

    def __post_init__(self) -> None:
        role = str(self.role or "mention").strip().lower()
        if role not in VALID_HIGHLIGHT_ROLES:
            role = "mention"
        rect = OverlayRect.from_dict(self.rect) if self.rect is not None else None
        h_idx = _opt_int(self.hand_index)
        h_tot = _opt_int(self.hand_total)
        if h_idx is not None and h_idx < 0:
            h_idx = None
        if h_tot is not None and h_tot <= 0:
            h_tot = None
        object.__setattr__(self, "instance_id", max(0, _safe_int(self.instance_id, 0)))
        object.__setattr__(self, "grp_id", max(0, _safe_int(self.grp_id, 0)))
        object.__setattr__(self, "name", str(self.name or "").strip())
        object.__setattr__(self, "zone", str(self.zone or "Battlefield").strip() or "Battlefield")
        object.__setattr__(self, "role", role)
        object.__setattr__(self, "label", str(self.label or "").strip())
        object.__setattr__(self, "source", normalize_cue_source(self.source))
        object.__setattr__(self, "hand_index", h_idx)
        object.__setattr__(self, "hand_total", h_tot)
        object.__setattr__(self, "rect", rect)
        object.__setattr__(self, "step_index", max(0, _safe_int(self.step_index, 0)))
        object.__setattr__(self, "is_active_step", bool(self.is_active_step))

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "grp_id": self.grp_id,
            "name": self.name,
            "zone": self.zone,
            "role": self.role,
            "label": self.label,
            "source": self.source,
            "hand_index": self.hand_index,
            "hand_total": self.hand_total,
            "rect": self.rect.to_dict() if self.rect is not None else None,
            "step_index": self.step_index,
            "is_active_step": self.is_active_step,
        }

    @classmethod
    def from_dict(cls, data: Any) -> MatchHighlight:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for MatchHighlight, got {type(data).__name__}")
        raw_active = data.get("is_active_step")
        return cls(
            instance_id=data.get("instance_id", 0),
            grp_id=data.get("grp_id", 0),
            name=data.get("name", ""),
            zone=data.get("zone", "Battlefield"),
            role=data.get("role", "mention"),
            label=data.get("label", ""),
            source=data.get("source", "coach"),
            hand_index=data.get("hand_index"),
            hand_total=data.get("hand_total"),
            rect=OverlayRect.from_dict(data.get("rect")),
            step_index=data.get("step_index", 0),
            is_active_step=True if raw_active is None else bool(raw_active),
        )


@dataclass(frozen=True)
class BoardArrow:
    """Directed Bezier cue arrow between battlefield/hand objects or player avatars."""

    kind: str
    from_instance_id: int = 0
    to_instance_id: int = 0
    to_anchor: str = ""
    label: str = ""
    source: str = "coach"
    from_rect: OverlayRect | None = None
    to_rect: OverlayRect | None = None
    to_point: OverlayPoint | None = None
    step_index: int = 0
    is_active_step: bool = True

    def __post_init__(self) -> None:
        kind = str(self.kind or "target").strip().lower()
        if kind not in VALID_ARROW_KINDS:
            kind = "target"
        to_anchor = str(self.to_anchor or "").strip().lower()
        if to_anchor not in VALID_ARROW_ANCHORS:
            to_anchor = ""
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "from_instance_id", max(0, _safe_int(self.from_instance_id, 0)))
        object.__setattr__(self, "to_instance_id", max(0, _safe_int(self.to_instance_id, 0)))
        object.__setattr__(self, "to_anchor", to_anchor)
        object.__setattr__(self, "label", str(self.label or "").strip())
        object.__setattr__(self, "source", normalize_cue_source(self.source))
        object.__setattr__(
            self, "from_rect", OverlayRect.from_dict(self.from_rect) if self.from_rect is not None else None
        )
        object.__setattr__(
            self, "to_rect", OverlayRect.from_dict(self.to_rect) if self.to_rect is not None else None
        )
        object.__setattr__(
            self, "to_point", OverlayPoint.from_dict(self.to_point) if self.to_point is not None else None
        )
        object.__setattr__(self, "step_index", max(0, _safe_int(self.step_index, 0)))
        object.__setattr__(self, "is_active_step", bool(self.is_active_step))

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "from_instance_id": self.from_instance_id,
            "to_instance_id": self.to_instance_id,
            "to_anchor": self.to_anchor,
            "label": self.label,
            "source": self.source,
            "from_rect": self.from_rect.to_dict() if self.from_rect is not None else None,
            "to_rect": self.to_rect.to_dict() if self.to_rect is not None else None,
            "to_point": self.to_point.to_dict() if self.to_point is not None else None,
            "step_index": self.step_index,
            "is_active_step": self.is_active_step,
        }

    @classmethod
    def from_dict(cls, data: Any) -> BoardArrow:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for BoardArrow, got {type(data).__name__}")
        raw_active = data.get("is_active_step")
        return cls(
            kind=data.get("kind", "target"),
            from_instance_id=data.get("from_instance_id", 0),
            to_instance_id=data.get("to_instance_id", 0),
            to_anchor=data.get("to_anchor", ""),
            label=data.get("label", ""),
            source=data.get("source", "coach"),
            from_rect=OverlayRect.from_dict(data.get("from_rect")),
            to_rect=OverlayRect.from_dict(data.get("to_rect")),
            to_point=OverlayPoint.from_dict(data.get("to_point")),
            step_index=data.get("step_index", 0),
            is_active_step=True if raw_active is None else bool(raw_active),
        )


@dataclass(frozen=True)
class MatchCallout:
    """Compact callout chip for log-only attention strip and fallback display."""

    kind: str
    card: str
    target: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", str(self.kind or "mention").strip().lower() or "mention")
        object.__setattr__(self, "card", str(self.card or "").strip())
        object.__setattr__(self, "target", str(self.target or "").strip())
        object.__setattr__(self, "detail", str(self.detail or "").strip())

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "card": self.card,
            "target": self.target,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Any) -> MatchCallout:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for MatchCallout, got {type(data).__name__}")
        return cls(
            kind=data.get("kind", "mention"),
            card=data.get("card", ""),
            target=data.get("target", ""),
            detail=data.get("detail", ""),
        )


@dataclass(frozen=True)
class DeckBuildBadge:
    """Add / Cut / Keep overlay badge for a card in the deckbuilder."""

    grp_id: int
    name: str
    action: str
    delta: int = 0
    zone: str = "sideboard"
    grade: str = ""
    gih_wr: float | None = None
    reason: str = ""
    rect: OverlayRect | None = None
    role_tag: str = ""

    def __post_init__(self) -> None:
        action = str(self.action or "keep").strip().lower()
        if action not in VALID_DECKBUILD_ACTIONS:
            action = "keep"
        zone = str(self.zone or "sideboard").strip().lower()
        if zone not in VALID_DECKBUILD_ZONES:
            zone = "main_deck" if action in ("cut", "keep") else "sideboard"
        rect = OverlayRect.from_dict(self.rect) if self.rect is not None else None
        object.__setattr__(self, "grp_id", max(0, _safe_int(self.grp_id, 0)))
        object.__setattr__(self, "name", str(self.name or "").strip())
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "delta", _safe_int(self.delta, 0))
        object.__setattr__(self, "zone", zone)
        object.__setattr__(self, "grade", normalize_grade(self.grade))
        object.__setattr__(self, "gih_wr", _opt_float(self.gih_wr))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(self, "rect", rect)
        object.__setattr__(self, "role_tag", str(self.role_tag or "").strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "grp_id": self.grp_id,
            "name": self.name,
            "action": self.action,
            "delta": self.delta,
            "zone": self.zone,
            "grade": self.grade,
            "gih_wr": self.gih_wr,
            "reason": self.reason,
            "rect": self.rect.to_dict() if self.rect is not None else None,
            "role_tag": self.role_tag,
        }

    @classmethod
    def from_dict(cls, data: Any) -> DeckBuildBadge:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for DeckBuildBadge, got {type(data).__name__}")
        return cls(
            grp_id=data.get("grp_id", 0),
            name=data.get("name", ""),
            action=data.get("action", "keep"),
            delta=data.get("delta", 0),
            zone=data.get("zone", "sideboard"),
            grade=data.get("grade", ""),
            gih_wr=data.get("gih_wr"),
            reason=data.get("reason", ""),
            rect=OverlayRect.from_dict(data.get("rect")),
            role_tag=data.get("role_tag", ""),
        )


def _normalize_land_delta(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    name = str(entry.get("name") or "").strip()
    if not name:
        return None
    return {
        "name": name,
        "current": max(0, _safe_int(entry.get("current"), 0)),
        "target": max(0, _safe_int(entry.get("target"), 0)),
    }


def _normalize_archetype_option(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    label = str(entry.get("label") or "").strip()
    if not label:
        return None
    bombs_raw = entry.get("bombs") if "bombs" in entry else entry.get("bomb_count")
    removal_raw = entry.get("removal") if "removal" in entry else entry.get("removal_count")
    return {
        "label": label,
        "avg_gih_wr": _opt_float(entry.get("avg_gih_wr")),
        "bombs": max(0, _safe_int(bombs_raw, 0)),
        "removal": max(0, _safe_int(removal_raw, 0)),
        "lands": max(0, _safe_int(entry.get("lands"), 0)),
        "selected": bool(entry.get("selected", False)),
    }


@dataclass(frozen=True)
class DeckBuildSummary:
    """Live progress and land recommendations for the deckbuilder HUD."""

    event: str = ""
    archetype: str = ""
    current_total: int = 0
    target_total: int = 40
    to_add: int = 0
    to_cut: int = 0
    land_deltas: tuple[dict[str, Any], ...] = ()
    selected_option: int = 0
    option_labels: tuple[str, ...] = ()
    variant: str = "limited"
    matchup_label: str = ""
    swap_summary: str = ""
    current_spells: int = 0
    target_spells: int = 0
    current_lands: int = 0
    target_lands: int = 0
    archetype_options: tuple[dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        normalized_lands: list[dict[str, Any]] = []
        for entry in self.land_deltas or ():
            norm = _normalize_land_delta(entry)
            if norm is not None:
                normalized_lands.append(norm)
        normalized_options: list[dict[str, Any]] = []
        for entry in self.archetype_options or ():
            norm_opt = _normalize_archetype_option(entry)
            if norm_opt is not None:
                normalized_options.append(norm_opt)
        labels = tuple(str(lbl).strip() for lbl in (self.option_labels or ()) if str(lbl).strip())
        sel = max(0, _safe_int(self.selected_option, 0))
        if (labels and sel >= len(labels)) or (
            not labels and normalized_options and sel >= len(normalized_options)
        ):
            sel = 0
        variant = str(self.variant or "limited").strip().lower()
        if variant not in VALID_DECKBUILD_VARIANTS:
            variant = "limited"
        object.__setattr__(self, "event", str(self.event or "").strip())
        object.__setattr__(self, "archetype", str(self.archetype or "").strip())
        object.__setattr__(self, "current_total", max(0, _safe_int(self.current_total, 0)))
        object.__setattr__(self, "target_total", max(1, _safe_int(self.target_total, 40)))
        object.__setattr__(self, "to_add", max(0, _safe_int(self.to_add, 0)))
        object.__setattr__(self, "to_cut", max(0, _safe_int(self.to_cut, 0)))
        object.__setattr__(self, "land_deltas", tuple(normalized_lands))
        object.__setattr__(self, "selected_option", sel)
        object.__setattr__(self, "option_labels", labels)
        object.__setattr__(self, "variant", variant)
        object.__setattr__(self, "matchup_label", str(self.matchup_label or "").strip())
        object.__setattr__(self, "swap_summary", str(self.swap_summary or "").strip())
        object.__setattr__(self, "current_spells", max(0, _safe_int(self.current_spells, 0)))
        object.__setattr__(self, "target_spells", max(0, _safe_int(self.target_spells, 0)))
        object.__setattr__(self, "current_lands", max(0, _safe_int(self.current_lands, 0)))
        object.__setattr__(self, "target_lands", max(0, _safe_int(self.target_lands, 0)))
        object.__setattr__(self, "archetype_options", tuple(normalized_options))

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "archetype": self.archetype,
            "current_total": self.current_total,
            "target_total": self.target_total,
            "to_add": self.to_add,
            "to_cut": self.to_cut,
            "land_deltas": [dict(item) for item in self.land_deltas],
            "selected_option": self.selected_option,
            "option_labels": list(self.option_labels),
            "variant": self.variant,
            "matchup_label": self.matchup_label,
            "swap_summary": self.swap_summary,
            "current_spells": self.current_spells,
            "target_spells": self.target_spells,
            "current_lands": self.current_lands,
            "target_lands": self.target_lands,
            "archetype_options": [dict(item) for item in self.archetype_options],
        }

    @classmethod
    def from_dict(cls, data: Any) -> DeckBuildSummary | None:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            return None
        return cls(
            event=data.get("event", ""),
            archetype=data.get("archetype", ""),
            current_total=data.get("current_total", 0),
            target_total=data.get("target_total", 40),
            to_add=data.get("to_add", 0),
            to_cut=data.get("to_cut", 0),
            land_deltas=tuple(data.get("land_deltas") or ()),
            selected_option=data.get("selected_option", 0),
            option_labels=tuple(data.get("option_labels") or ()),
            variant=data.get("variant", "limited"),
            matchup_label=data.get("matchup_label", ""),
            swap_summary=data.get("swap_summary", ""),
            current_spells=data.get("current_spells", 0),
            target_spells=data.get("target_spells", 0),
            current_lands=data.get("current_lands", 0),
            target_lands=data.get("target_lands", 0),
            archetype_options=tuple(data.get("archetype_options") or ()),
        )


@dataclass(frozen=True)
class OverlayFrame:
    """Wholesale-replace frame describing every active cue on the coaching HUD."""

    mode: str = "none"
    seq: int = 0
    geometry_source: str = "callout"
    expires_at: float | None = None
    screen_size: tuple[int, int] | None = None
    banner: OverlayBanner | None = None
    draft_badges: tuple[DraftCardBadge, ...] = ()
    match_highlights: tuple[MatchHighlight, ...] = ()
    match_arrows: tuple[BoardArrow, ...] = ()
    match_callouts: tuple[MatchCallout, ...] = ()
    deckbuild_badges: tuple[DeckBuildBadge, ...] = ()
    deckbuild_summary: DeckBuildSummary | None = None
    cue_opacity: float = 1.0
    status_pill: OverlayStatusPill | None = None
    decision_chip: OverlayDecisionChip | None = None
    danger_chip: OverlayDecisionChip | None = None
    draft_pool_pulse: DraftPoolPulse | None = None
    draft_spotlight: bool = False

    def __post_init__(self) -> None:
        mode = str(self.mode or "none").strip().lower()
        if mode not in VALID_MODES:
            mode = "none"
        geo = str(self.geometry_source or "callout").strip().lower()
        if geo not in VALID_GEOMETRY_SOURCES:
            geo = "callout"
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "seq", max(0, _safe_int(self.seq, 0)))
        object.__setattr__(self, "geometry_source", geo)
        object.__setattr__(self, "expires_at", _opt_float(self.expires_at))
        object.__setattr__(self, "screen_size", _normalize_screen_size(self.screen_size))
        object.__setattr__(
            self, "banner", OverlayBanner.from_dict(self.banner) if self.banner is not None else None
        )
        object.__setattr__(
            self,
            "draft_badges",
            tuple(DraftCardBadge.from_dict(item) for item in (self.draft_badges or ())),
        )
        object.__setattr__(
            self,
            "match_highlights",
            tuple(MatchHighlight.from_dict(item) for item in (self.match_highlights or ())),
        )
        object.__setattr__(
            self,
            "match_arrows",
            tuple(BoardArrow.from_dict(item) for item in (self.match_arrows or ())),
        )
        object.__setattr__(
            self,
            "match_callouts",
            tuple(MatchCallout.from_dict(item) for item in (self.match_callouts or ())),
        )
        object.__setattr__(
            self,
            "deckbuild_badges",
            tuple(DeckBuildBadge.from_dict(item) for item in (self.deckbuild_badges or ())),
        )
        object.__setattr__(
            self,
            "deckbuild_summary",
            DeckBuildSummary.from_dict(self.deckbuild_summary)
            if self.deckbuild_summary is not None
            else None,
        )
        object.__setattr__(self, "cue_opacity", _clamp01_default(self.cue_opacity, default=1.0))
        object.__setattr__(
            self,
            "status_pill",
            OverlayStatusPill.from_dict(self.status_pill) if self.status_pill is not None else None,
        )
        object.__setattr__(
            self,
            "decision_chip",
            OverlayDecisionChip.from_dict(self.decision_chip) if self.decision_chip is not None else None,
        )
        object.__setattr__(
            self,
            "danger_chip",
            OverlayDecisionChip.from_dict(self.danger_chip) if self.danger_chip is not None else None,
        )
        object.__setattr__(
            self,
            "draft_pool_pulse",
            DraftPoolPulse.from_dict(self.draft_pool_pulse) if self.draft_pool_pulse is not None else None,
        )
        object.__setattr__(self, "draft_spotlight", bool(self.draft_spotlight))

    def is_empty(self) -> bool:
        if self.mode == "none":
            return True
        return not (
            self.banner
            or self.draft_badges
            or self.match_highlights
            or self.match_arrows
            or self.match_callouts
            or self.deckbuild_badges
            or self.deckbuild_summary
            or self.status_pill
            or self.decision_chip
            or self.danger_chip
            or self.draft_pool_pulse
        )

    def is_expired(self, now: float | None = None) -> bool:
        if self.expires_at is None:
            return False
        current = time.time() if now is None else float(now)
        return current >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "seq": self.seq,
            "geometry_source": self.geometry_source,
            "expires_at": self.expires_at,
            "screen_size": list(self.screen_size) if self.screen_size is not None else None,
            "banner": self.banner.to_dict() if self.banner is not None else None,
            "draft_badges": [badge.to_dict() for badge in self.draft_badges],
            "match_highlights": [item.to_dict() for item in self.match_highlights],
            "match_arrows": [arrow.to_dict() for arrow in self.match_arrows],
            "match_callouts": [callout.to_dict() for callout in self.match_callouts],
            "deckbuild_badges": [badge.to_dict() for badge in self.deckbuild_badges],
            "deckbuild_summary": (
                self.deckbuild_summary.to_dict() if self.deckbuild_summary is not None else None
            ),
            "cue_opacity": self.cue_opacity,
            "status_pill": self.status_pill.to_dict() if self.status_pill is not None else None,
            "decision_chip": self.decision_chip.to_dict() if self.decision_chip is not None else None,
            "danger_chip": self.danger_chip.to_dict() if self.danger_chip is not None else None,
            "draft_pool_pulse": (
                self.draft_pool_pulse.to_dict() if self.draft_pool_pulse is not None else None
            ),
            "draft_spotlight": self.draft_spotlight,
        }

    @classmethod
    def from_dict(cls, data: Any) -> OverlayFrame:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            return empty_overlay_frame()
        return cls(
            mode=data.get("mode", "none"),
            seq=data.get("seq", 0),
            geometry_source=data.get("geometry_source", "callout"),
            expires_at=data.get("expires_at"),
            screen_size=data.get("screen_size"),
            banner=OverlayBanner.from_dict(data.get("banner")),
            draft_badges=tuple(DraftCardBadge.from_dict(item) for item in (data.get("draft_badges") or ())),
            match_highlights=tuple(
                MatchHighlight.from_dict(item) for item in (data.get("match_highlights") or ())
            ),
            match_arrows=tuple(BoardArrow.from_dict(item) for item in (data.get("match_arrows") or ())),
            match_callouts=tuple(MatchCallout.from_dict(item) for item in (data.get("match_callouts") or ())),
            deckbuild_badges=tuple(
                DeckBuildBadge.from_dict(item) for item in (data.get("deckbuild_badges") or ())
            ),
            deckbuild_summary=DeckBuildSummary.from_dict(data.get("deckbuild_summary")),
            cue_opacity=data.get("cue_opacity", 1.0),
            status_pill=OverlayStatusPill.from_dict(data.get("status_pill")),
            decision_chip=OverlayDecisionChip.from_dict(data.get("decision_chip")),
            danger_chip=OverlayDecisionChip.from_dict(data.get("danger_chip")),
            draft_pool_pulse=DraftPoolPulse.from_dict(data.get("draft_pool_pulse")),
            draft_spotlight=bool(data.get("draft_spotlight", False)),
        )


def empty_overlay_frame(seq: int = 0) -> OverlayFrame:
    """Return an empty ``mode="none"`` frame that clears all rendered cues."""
    return OverlayFrame(mode="none", seq=seq)


# ---------------------------------------------------------------------------
# Draft overlay frame builder
# ---------------------------------------------------------------------------


def _attr_or_key(obj: Any, *names: str, default: Any = None) -> Any:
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


def _compute_lane_fit(card_colors: set[str], lane_set: set[str], splash_set: set[str]) -> str:
    if not lane_set:
        return "open"
    if not card_colors or card_colors <= lane_set:
        return "on_color"
    if splash_set and card_colors <= (lane_set | splash_set):
        return "splash"
    if len(lane_set) == 2 and len(card_colors - lane_set) == 1 and (card_colors & lane_set):
        return "splash"
    return "off_color"


def _unpack_draft_positions(
    positions: Any,
) -> tuple[dict[int, OverlayRect], dict[int, deque[OverlayRect]], tuple[int, int] | None]:
    """Normalize position payloads into ``(by_slot_index, by_grp_id_queues, screen_size)``."""
    by_index: dict[int, OverlayRect] = {}
    by_grp: dict[int, deque[OverlayRect]] = {}
    screen_size: tuple[int, int] | None = None

    if positions is None:
        return by_index, by_grp, screen_size

    # Unwrap response envelope: {"ok": True, "screen_w": W, "screen_h": H, "cards": [...]}
    if isinstance(positions, Mapping) and "cards" in positions and isinstance(positions["cards"], Sequence):
        sw = _safe_int(positions.get("screen_w") or positions.get("width"), 0)
        sh = _safe_int(positions.get("screen_h") or positions.get("height"), 0)
        if sw > 0 and sh > 0:
            screen_size = (sw, sh)
        positions = positions["cards"]

    if isinstance(positions, Mapping):
        for raw_key, raw_val in positions.items():
            gid = _safe_int(raw_key, 0)
            if gid <= 0:
                continue
            if isinstance(raw_val, (list, tuple)) and not isinstance(raw_val, Mapping):
                for item in raw_val:
                    rect = OverlayRect.from_dict(item)
                    if rect is not None and not rect.is_empty:
                        by_grp.setdefault(gid, deque()).append(rect)
            else:
                rect = OverlayRect.from_dict(raw_val)
                if rect is not None and not rect.is_empty:
                    by_grp.setdefault(gid, deque()).append(rect)
    elif isinstance(positions, Sequence) and not isinstance(positions, (str, bytes)):
        for pos_i, entry in enumerate(positions):
            rect = OverlayRect.from_dict(entry)
            if rect is None or rect.is_empty:
                continue
            if isinstance(entry, Mapping):
                gid = _safe_int(entry.get("grp_id"), 0)
                idx = _opt_int(entry.get("index"))
                if idx is None:
                    idx = _opt_int(entry.get("slot_index"))
                if gid > 0:
                    by_grp.setdefault(gid, deque()).append(rect)
                elif idx is not None and idx >= 0:
                    by_index[idx] = rect
                else:
                    by_index[pos_i] = rect
            else:
                by_index[pos_i] = rect

    return by_index, by_grp, screen_size


def _mana_value_from_cost(mana_cost: str) -> float | None:
    front = str(mana_cost or "").split(" // ", 1)[0].strip()
    if not front:
        return None
    pips = _MANA_PIP_RE.findall(front)
    if not pips:
        return None
    total = 0
    for raw_pip in pips:
        pip = raw_pip.strip()
        if pip.startswith(("o", "O")) and len(pip) > 1 and not pip.isdigit():
            pip = pip[1:]
        upper = pip.upper()
        if upper.isdigit():
            total += int(upper)
        elif upper in {"X", "Y", "Z"}:
            continue
        elif "/" in upper:
            parts = upper.split("/")
            total += 2 if any(part == "2" for part in parts) else 1
        else:
            total += 1
    return float(total)


def _card_front_types(card: Any) -> str:
    type_line = str(_attr_or_key(card, "type_line", default="") or "")
    if type_line:
        return type_line.lower().split("//", 1)[0]
    raw_types = _attr_or_key(card, "types")
    if isinstance(raw_types, (list, tuple, set, frozenset)):
        return " ".join(str(item).lower() for item in raw_types if item)
    return str(raw_types or "").lower().split("//", 1)[0]


def _is_picked_card_removal(card: Any) -> bool:
    if isinstance(card, Mapping):
        reviewed = card.get("limited_role")
        if isinstance(reviewed, Mapping):
            if reviewed.get("interaction"):
                return reviewed.get("interaction") == "removal"
            if reviewed.get("removal") == "none":
                return False
    if _attr_or_key(card, "is_removal") is True:
        return True
    role_tag = str(_attr_or_key(card, "role_tag", "role", default="") or "").strip().lower()
    if "removal" in role_tag:
        return True
    tags = _attr_or_key(card, "tags")
    if isinstance(tags, (list, tuple, set, frozenset)):
        if any(str(tag).strip().lower() == "removal" for tag in tags):
            return True
    oracle_text = str(_attr_or_key(card, "oracle_text", "oracle", default="") or "").strip()
    if not oracle_text:
        return False
    from arenamcp.draft_guidance import is_removal

    return bool(is_removal(SimpleNamespace(oracle=oracle_text)))


def build_draft_pool_pulse(
    picked_cards: Sequence[Any],
    *,
    lane: str = "",
    needs: Sequence[str] | None = None,
) -> DraftPoolPulse | None:
    """Compute a compact :class:`DraftPoolPulse` summary from drafted cards."""
    if not picked_cards:
        return None

    creatures = 0
    spells = 0
    lands = 0
    total_picked = 0
    removal_count = 0
    curve_counts: dict[str, int] = {"1": 0, "2": 0, "3": 0, "4": 0, "5+": 0}

    for card in picked_cards:
        qty = 1
        if isinstance(card, Mapping) and "count" in card:
            qty = max(0, _safe_int(card.get("count"), 1))
        elif not isinstance(card, (int, float, str, bytes)):
            raw_cnt = getattr(card, "count", None)
            if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool):
                qty = max(0, raw_cnt)
        if qty <= 0:
            continue

        total_picked += qty
        if isinstance(card, int) and not isinstance(card, bool):
            continue

        front_types = _card_front_types(card)
        is_land = (_attr_or_key(card, "is_land", "land") is True) or ("land" in front_types)
        if is_land:
            lands += qty
            continue

        is_creature = (_attr_or_key(card, "is_creature") is True) or ("creature" in front_types)
        if is_creature:
            creatures += qty
        else:
            spells += qty

        mv = _opt_float(_attr_or_key(card, "cmc", "mv", "mana_value"))
        if mv is None:
            mv = _mana_value_from_cost(str(_attr_or_key(card, "mana_cost", "cost", default="") or ""))
        if mv is not None:
            mv_int = int(mv)
            if mv_int <= 1:
                bucket = "1"
            elif mv_int == 2:
                bucket = "2"
            elif mv_int == 3:
                bucket = "3"
            elif mv_int == 4:
                bucket = "4"
            else:
                bucket = "5+"
            curve_counts[bucket] += qty

        if _is_picked_card_removal(card):
            removal_count += qty

    if total_picked == 0:
        return None

    curve = (
        ("1", curve_counts["1"]),
        ("2", curve_counts["2"]),
        ("3", curve_counts["3"]),
        ("4", curve_counts["4"]),
        ("5+", curve_counts["5+"]),
    )

    if needs is not None:
        resolved_needs = _normalize_needs(needs)
    else:
        inferred: list[str] = []
        if total_picked >= 4:
            if curve_counts["2"] < max(2, creatures // 3):
                inferred.append("2-drops")
            if creatures < spells:
                inferred.append("creatures")
            if removal_count < 2:
                inferred.append("removal")
            if (curve_counts["4"] + curve_counts["5+"]) == 0 and total_picked >= 10:
                inferred.append("top-end")
        resolved_needs = tuple(inferred[:2])

    return DraftPoolPulse(
        lane=str(lane or "").strip(),
        creatures=creatures,
        spells=spells,
        lands=lands,
        total_picked=total_picked,
        curve=curve,
        needs=resolved_needs,
    )


def _card_for_synergy(
    card: Any,
    *,
    fallback_stat: Any = None,
    fallback_id: int = 0,
) -> dict[str, Any] | None:
    if isinstance(card, int) and not isinstance(card, bool):
        if fallback_stat is None:
            return None
        card = fallback_stat
    type_line = str(_attr_or_key(card, "type_line", default="") or "")
    if not type_line:
        raw_types = _attr_or_key(card, "types")
        if isinstance(raw_types, (list, tuple)):
            type_line = " ".join(str(t) for t in raw_types if t)
        elif raw_types:
            type_line = str(raw_types)
    if not type_line and fallback_stat is not None:
        type_line = str(_attr_or_key(fallback_stat, "type_line", default="") or "")
        if not type_line:
            raw_fb_types = _attr_or_key(fallback_stat, "types")
            if isinstance(raw_fb_types, (list, tuple)):
                type_line = " ".join(str(t) for t in raw_fb_types if t)
            elif raw_fb_types:
                type_line = str(raw_fb_types)

    oracle_text = str(_attr_or_key(card, "oracle_text", "oracle", default="") or "")
    if not oracle_text and fallback_stat is not None:
        oracle_text = str(_attr_or_key(fallback_stat, "oracle_text", "oracle", default="") or "")

    if not type_line and not oracle_text:
        return None
    grp_id = _safe_int(_attr_or_key(card, "grp_id", "mtga_id", default=fallback_id), fallback_id)
    name = str(_attr_or_key(card, "name", default="") or "")
    if not name and fallback_stat is not None:
        name = str(_attr_or_key(fallback_stat, "name", default="") or "")
    return {
        "grp_id": grp_id,
        "name": name,
        "type_line": type_line,
        "oracle_text": oracle_text,
    }


def _infer_synergy_tag(
    pack_card: dict[str, Any] | None,
    picked_cards: Sequence[dict[str, Any]],
) -> str:
    if pack_card is None or not picked_cards:
        return ""
    from arenamcp.limited_rules import MECHANIC_LABELS, synergy_evidence

    direct_specific: list[str] = []
    direct_generic: list[str] = []
    indirect_specific: list[str] = []
    indirect_generic: list[str] = []

    for picked in picked_cards:
        edges = synergy_evidence(pack_card, picked)
        for edge in edges:
            mech = str(edge.get("mechanic") or "").strip()
            if not mech:
                continue
            is_indirect = bool(edge.get("indirect"))
            is_generic = mech in _GENERIC_SYNERGY_MECHANICS
            if not is_indirect and not is_generic:
                direct_specific.append(mech)
            elif not is_indirect:
                direct_generic.append(mech)
            elif not is_generic:
                indirect_specific.append(mech)
            else:
                indirect_generic.append(mech)

    chosen = (
        (direct_specific[0] if direct_specific else "")
        or (direct_generic[0] if direct_generic else "")
        or (indirect_specific[0] if indirect_specific else "")
        or (indirect_generic[0] if indirect_generic else "")
    )
    if not chosen:
        return ""
    if chosen in _SHORT_MECHANIC_LABELS:
        return _SHORT_MECHANIC_LABELS[chosen]
    label = MECHANIC_LABELS.get(chosen, chosen.replace("_", " ").title()).strip()
    return label or "Synergy"


def _truncate_text(text: str, max_len: int) -> str:
    clean = " ".join(str(text or "").split())
    if max_len <= 0:
        return ""
    if len(clean) <= max_len:
        return clean
    if max_len == 1:
        return "…"
    cut = clean[: max_len - 1]
    last_space = cut.rfind(" ")
    if last_space >= max_len // 2:
        cut = cut[:last_space]
    return cut.rstrip(" ,;:-·") + "…"


def _build_draft_banner_subtitle(
    *,
    archetype_label: str,
    lane_colors: str,
    pick_two: bool,
    best_badge: DraftCardBadge | None,
    second_badge: DraftCardBadge | None,
    max_len: int = 120,
) -> str:
    lane_part = archetype_label.strip() or (f"Lane: {lane_colors.strip().upper()}" if lane_colors else "")
    best_reason = " ".join(best_badge.reason.split()) if best_badge and best_badge.reason else ""

    if not best_reason:
        sub_parts: list[str] = []
        if lane_part:
            sub_parts.append(lane_part)
        if not pick_two and second_badge is not None:
            s2 = format_grade_wr(second_badge.grade, second_badge.gih_wr, style="compact")
            sub_parts.append(f"Alt: {second_badge.name} ({s2})" if s2 else f"Alt: {second_badge.name}")
        return " · ".join(sub_parts)

    sep = " · "
    vs_part = ""
    if not pick_two and second_badge is not None:
        s2 = format_grade_wr(second_badge.grade, second_badge.gih_wr, style="compact")
        vs_part = f"vs #2 {second_badge.name} ({s2})" if s2 else f"vs #2 {second_badge.name}"
        if len(vs_part) > 44:
            if s2:
                name_cap = max(8, 44 - len("vs #2  ()") - len(s2))
                vs_part = f"vs #2 {_truncate_text(second_badge.name, name_cap)} ({s2})"
            else:
                vs_part = f"vs #2 {_truncate_text(second_badge.name, 38)}"

    if vs_part:
        if lane_part:
            avail_with_lane = max_len - len(lane_part) - len(vs_part) - 2 * len(sep)
            if avail_with_lane >= 32:
                return sep.join((lane_part, _truncate_text(best_reason, avail_with_lane), vs_part))
        avail = max(16, max_len - len(vs_part) - len(sep))
        return sep.join((_truncate_text(best_reason, avail), vs_part))

    if lane_part:
        avail = max_len - len(lane_part) - len(sep)
        if avail >= 32:
            return sep.join((lane_part, _truncate_text(best_reason, avail)))
    return _truncate_text(best_reason, max_len)


def build_draft_overlay_frame(
    pack_cards: Sequence[Any],
    *,
    stats_by_card: Mapping[int | str, Any] | None = None,
    positions: Any = None,
    recommended_ids: Sequence[int] | None = None,
    runner_up_id: int | None = None,
    pick_reasons: Mapping[int, str] | None = None,
    pick_two: bool = False,
    lane_colors: str = "",
    splash_colors: str = "",
    archetype_label: str = "",
    set_code: str = "",
    pack_number: int = 0,
    pick_number: int = 0,
    layout: str = "deck_right",
    aspect_ratio: float = 16.0 / 9.0,
    custom_bounds: tuple[float, float, float, float] | None = None,
    screen_size: tuple[int, int] | None = None,
    seq: int = 0,
    banner_title: str = "",
    banner_subtitle: str = "",
    picked_cards: Sequence[Any] | None = None,
    pool_pulse: DraftPoolPulse | Mapping[str, Any] | None = None,
    draft_spotlight: bool = False,
) -> OverlayFrame:
    """Build a complete ``OverlayFrame(mode="draft")`` for a visible booster pack.

    Supports pixel-accurate client card rects when ``positions`` are supplied
    (``geometry_source="bridge"``) and deterministically falls back to
    :mod:`arenamcp.overlay_grid` (``geometry_source="grid"``) otherwise.
    """
    if not pack_cards:
        return empty_overlay_frame(seq=seq)

    from arenamcp.overlay_grid import compute_draft_grid_rects

    stats_lookup = stats_by_card or {}
    reasons_lookup = pick_reasons or {}
    lane_set = _normalize_color_set(lane_colors)
    splash_set = _normalize_color_set(splash_colors)

    picked_synergy_dicts: list[dict[str, Any]] = []
    if picked_cards:
        for p_idx, p_card in enumerate(picked_cards, 1):
            if isinstance(p_card, int) and not isinstance(p_card, bool):
                p_stat = stats_lookup.get(p_card)
            else:
                p_gid = _safe_int(_attr_or_key(p_card, "grp_id", "mtga_id", default=0), 0)
                p_stat = stats_lookup.get(p_gid) if p_gid > 0 else None
                if p_stat is None:
                    p_name = str(_attr_or_key(p_card, "name", default="") or "").strip()
                    if p_name:
                        p_stat = stats_lookup.get(p_name.lower()) or stats_lookup.get(p_name)
            syn_dict = _card_for_synergy(p_card, fallback_stat=p_stat, fallback_id=10_000_000 + p_idx)
            if syn_dict is not None:
                picked_synergy_dicts.append(syn_dict)

    # Compute fallback distribution across stats_by_card (deduped) + any unindexed pack cards.
    dist_wrs: list[float | None] = []
    seen_stat_objs: set[int] = set()
    for stat_obj in stats_lookup.values():
        obj_id = id(stat_obj)
        if obj_id in seen_stat_objs:
            continue
        seen_stat_objs.add(obj_id)
        wr = _opt_float(_attr_or_key(stat_obj, "gih_wr", "ever_drawn_win_rate"))
        if wr is not None:
            dist_wrs.append(wr)

    resolved_cards: list[dict[str, Any]] = []
    for slot_index, raw in enumerate(pack_cards):
        if isinstance(raw, int) and not isinstance(raw, bool):
            grp_id = raw
            stat = stats_lookup.get(grp_id)
            name = str(_attr_or_key(stat, "name", default=f"Card {grp_id}") or f"Card {grp_id}")
            raw_obj: Any = stat or {}
        else:
            grp_id = _safe_int(_attr_or_key(raw, "grp_id", "mtga_id", default=0), 0)
            name = str(_attr_or_key(raw, "name", default="") or "")
            stat = stats_lookup.get(grp_id) if grp_id else None
            if stat is None and name:
                stat = stats_lookup.get(name.lower()) or stats_lookup.get(name)
            if not name and stat is not None:
                name = str(_attr_or_key(stat, "name", default="") or "")
            raw_obj = raw

        gih_wr = _opt_float(_attr_or_key(raw_obj, "gih_wr", "ever_drawn_win_rate"))
        if gih_wr is None and stat is not None:
            gih_wr = _opt_float(_attr_or_key(stat, "gih_wr", "ever_drawn_win_rate"))
        explicit_grade = normalize_grade(_attr_or_key(raw_obj, "grade"))
        if not explicit_grade and stat is not None:
            explicit_grade = normalize_grade(_attr_or_key(stat, "grade"))
        explicit_z = _opt_float(_attr_or_key(raw_obj, "z_score", "baseline"))
        if explicit_z is None and stat is not None:
            explicit_z = _opt_float(_attr_or_key(stat, "z_score", "baseline"))

        alsa = _opt_float(_attr_or_key(raw_obj, "alsa", "avg_seen"))
        if alsa is None and stat is not None:
            alsa = _opt_float(_attr_or_key(stat, "alsa", "avg_seen"))
        iwd = _opt_float(_attr_or_key(raw_obj, "iwd", "drawn_improvement_win_rate"))
        if iwd is None and stat is not None:
            iwd = _opt_float(_attr_or_key(stat, "iwd", "drawn_improvement_win_rate"))
        play_rate = _opt_float(_attr_or_key(raw_obj, "play_rate"))
        if play_rate is None and stat is not None:
            play_rate = _opt_float(_attr_or_key(stat, "play_rate"))
        role_tag = str(_attr_or_key(raw_obj, "role_tag", "role", default="") or "")
        if not role_tag and stat is not None:
            role_tag = str(_attr_or_key(stat, "role_tag", "role", default="") or "")

        synergy_tag = str(_attr_or_key(raw_obj, "synergy_tag", default="") or "").strip()
        if not synergy_tag and stat is not None:
            synergy_tag = str(_attr_or_key(stat, "synergy_tag", default="") or "").strip()
        if not synergy_tag and picked_synergy_dicts:
            pack_syn = _card_for_synergy(raw_obj, fallback_stat=stat, fallback_id=grp_id or (slot_index + 1))
            synergy_tag = _infer_synergy_tag(pack_syn, picked_synergy_dicts)

        explicit_wheels = _attr_or_key(raw_obj, "likely_wheels")
        if isinstance(explicit_wheels, bool):
            likely_wheels = explicit_wheels
        else:
            likely_wheels = bool(
                1 <= pick_number <= 6 and alsa is not None and alsa >= max(9.5, pick_number + 6.5)
            )

        colors_raw = _attr_or_key(raw_obj, "colors", "color")
        if not colors_raw and stat is not None:
            colors_raw = _attr_or_key(stat, "colors", "color")
        card_colors = _normalize_color_set(colors_raw)

        explicit_fit = str(_attr_or_key(raw_obj, "lane_fit", default="") or "").strip().lower()
        lane_fit = (
            explicit_fit
            if explicit_fit in VALID_LANE_FITS
            else _compute_lane_fit(card_colors, lane_set, splash_set)
        )

        reason = str(reasons_lookup.get(grp_id) or _attr_or_key(raw_obj, "reason", default="") or "")
        inline_rect = OverlayRect.from_dict(_attr_or_key(raw_obj, "rect"))

        stat_has_wr = (
            stat is not None and _opt_float(_attr_or_key(stat, "gih_wr", "ever_drawn_win_rate")) is not None
        )
        if gih_wr is not None and not stat_has_wr:
            dist_wrs.append(gih_wr)

        resolved_cards.append(
            {
                "grp_id": grp_id,
                "slot_index": slot_index,
                "name": name or f"Card {grp_id}",
                "gih_wr": gih_wr,
                "explicit_grade": explicit_grade,
                "explicit_z": explicit_z,
                "alsa": alsa,
                "iwd": iwd,
                "play_rate": play_rate,
                "role_tag": role_tag,
                "lane_fit": lane_fit,
                "reason": reason,
                "inline_rect": inline_rect,
                "synergy_tag": synergy_tag,
                "likely_wheels": likely_wheels,
            }
        )

    mean_wr, std_wr = compute_distribution(dist_wrs)

    # Unpack provided rects (supports dict by grp_id, indexed list, or full response dict).
    pos_by_index, pos_by_grp, pos_screen_size = _unpack_draft_positions(positions)
    effective_screen = _normalize_screen_size(screen_size) or pos_screen_size
    if effective_screen is not None and aspect_ratio == 16.0 / 9.0:
        aspect_ratio = effective_screen[0] / effective_screen[1]

    # Match card rects per slot (preserving duplicate-copy ordering cleanly).
    slot_rects: list[OverlayRect | None] = []
    any_bridge_rect = False
    for entry in resolved_cards:
        rect: OverlayRect | None = entry["inline_rect"]
        gid = entry["grp_id"]
        slot_index = entry["slot_index"]
        if rect is None and gid > 0 and pos_by_grp.get(gid):
            rect = pos_by_grp[gid].popleft()
        elif rect is None and slot_index in pos_by_index:
            rect = pos_by_index[slot_index]
        if rect is not None and not rect.is_empty:
            any_bridge_rect = True
            slot_rects.append(rect)
        else:
            slot_rects.append(None)

    if any_bridge_rect:
        geometry_source = "bridge"
        # Fill any missing slots with grid rects so no card in pack loses its badge.
        if any(r is None for r in slot_rects):
            fallback_grid = compute_draft_grid_rects(
                len(resolved_cards),
                layout=layout,
                aspect_ratio=aspect_ratio,
                custom_bounds=custom_bounds,
            )
            slot_rects = [r if r is not None else fallback_grid[i] for i, r in enumerate(slot_rects)]
    else:
        geometry_source = "grid"
        slot_rects = compute_draft_grid_rects(
            len(resolved_cards),
            layout=layout,
            aspect_ratio=aspect_ratio,
            custom_bounds=custom_bounds,
        )

    # Map recommendations (handles single-pick, runner-up, PickTwoDraft, and duplicate grp_ids).
    rec_list = [_safe_int(gid, 0) for gid in (recommended_ids or ()) if _safe_int(gid, 0) > 0]
    primary_counts: Counter[int] = Counter()
    pick_slots: list[tuple[int, int, bool, str]] = []  # (grp_id, rank, is_recommended, badge)
    if pick_two:
        for idx, gid in enumerate(rec_list[:2], 1):
            pick_slots.append((gid, idx, True, f"PICK #{idx}"))
            primary_counts[gid] += 1
    else:
        if rec_list:
            pick_slots.append((rec_list[0], 1, True, "BEST PICK"))
            primary_counts[rec_list[0]] += 1
        alt_gid = (
            _safe_int(runner_up_id, 0)
            if runner_up_id is not None
            else (rec_list[1] if len(rec_list) >= 2 else 0)
        )
        if alt_gid > 0:
            pick_slots.append((alt_gid, 2, False, "#2"))

    # Assign each pick_slot to the first unclaimed matching card in resolved_cards.
    assigned_rec: dict[int, tuple[int, bool, str]] = {}
    for target_gid, rank_num, is_rec, badge_label in pick_slots:
        for idx, entry in enumerate(resolved_cards):
            if idx in assigned_rec:
                continue
            if entry["grp_id"] == target_gid:
                assigned_rec[idx] = (rank_num, is_rec, badge_label)
                break

    badges: list[DraftCardBadge] = []
    for idx, entry in enumerate(resolved_cards):
        grade, _z = resolve_card_grade(
            entry["gih_wr"],
            explicit_grade=entry["explicit_grade"],
            explicit_z=entry["explicit_z"],
            mean_wr=mean_wr,
            std_wr=std_wr,
        )
        rank_num, is_rec, pick_badge = assigned_rec.get(idx, (0, False, ""))
        badges.append(
            DraftCardBadge(
                grp_id=entry["grp_id"],
                slot_index=entry["slot_index"],
                name=entry["name"],
                grade=grade,
                gih_wr=entry["gih_wr"],
                alsa=entry["alsa"],
                iwd=entry["iwd"],
                play_rate=entry["play_rate"],
                role_tag=entry["role_tag"],
                rank=rank_num,
                is_recommended=is_rec,
                pick_badge=pick_badge,
                lane_fit=entry["lane_fit"],
                reason=entry["reason"],
                rect=slot_rects[idx],
                synergy_tag=entry["synergy_tag"],
                likely_wheels=entry["likely_wheels"],
            )
        )

    # Auto-build top banner when caller did not provide custom banner text.
    best_badge = next((b for b in badges if b.rank == 1), None)
    second_badge = next((b for b in badges if b.rank == 2), None)
    if best_badge is None and badges:
        rated_badges = [b for b in badges if b.grade or b.gih_wr is not None]
        if rated_badges:
            best_badge = max(
                rated_badges,
                key=lambda b: (b.gih_wr if b.gih_wr is not None else -1.0, grade_rank(b.grade)),
            )

    title = banner_title.strip()
    subtitle = banner_subtitle.strip()
    if not title:
        prefix_parts: list[str] = []
        if set_code:
            prefix_parts.append(set_code.strip().upper())
        if pack_number > 0 and pick_number > 0:
            prefix_parts.append(f"P{pack_number}P{pick_number}")
        prefix = " ".join(prefix_parts)
        if best_badge is not None:
            stat_text = format_grade_wr(best_badge.grade, best_badge.gih_wr, style="compact")
            best_str = f"{best_badge.name} ({stat_text})" if stat_text else best_badge.name
            if pick_two and second_badge is not None:
                s2 = format_grade_wr(second_badge.grade, second_badge.gih_wr, style="compact")
                second_str = f"{second_badge.name} ({s2})" if s2 else second_badge.name
                headline = f"Picks: {best_str} + {second_str}"
            else:
                headline = f"Best: {best_str}"
            title = f"{prefix} · {headline}" if prefix else headline
        elif prefix:
            title = f"{prefix} · Draft Pack"

    if not subtitle:
        subtitle = _build_draft_banner_subtitle(
            archetype_label=archetype_label,
            lane_colors=lane_colors,
            pick_two=pick_two,
            best_badge=best_badge,
            second_badge=second_badge,
        )

    banner = OverlayBanner(title=title, subtitle=subtitle, accent="gold") if (title or subtitle) else None

    resolved_pulse: DraftPoolPulse | None = None
    if pool_pulse is not None:
        resolved_pulse = DraftPoolPulse.from_dict(pool_pulse)
    if resolved_pulse is None and picked_cards:
        resolved_pulse = build_draft_pool_pulse(picked_cards, lane=lane_colors.strip().upper())

    return OverlayFrame(
        mode="draft",
        seq=seq,
        geometry_source=geometry_source,
        screen_size=effective_screen,
        banner=banner,
        draft_badges=tuple(badges),
        draft_pool_pulse=resolved_pulse,
        draft_spotlight=bool(draft_spotlight),
    )
