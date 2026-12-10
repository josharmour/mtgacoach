"""Unified Visual Coaching Overlay data models, validation, and draft frame builder.

Pure, zero-UI Shared Core contract exchanged between coaching engines and the
desktop overlay renderer across Draft, Match, and Limited Deckbuilder screens.
"""

from __future__ import annotations

import math
import time
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
VALID_BANNER_ACCENTS: frozenset[str] = frozenset({"gold", "cyan", "green", "amber"})
VALID_LANE_FITS: frozenset[str] = frozenset({"on_color", "splash", "off_color", "open"})
VALID_HIGHLIGHT_ROLES: frozenset[str] = frozenset(
    {"play", "activate", "attack", "block", "target", "keep", "cut", "mention"}
)
VALID_ARROW_KINDS: frozenset[str] = frozenset({"target", "attack", "block"})
VALID_ARROW_ANCHORS: frozenset[str] = frozenset({"", "opponent_face", "local_face"})
VALID_DECKBUILD_ACTIONS: frozenset[str] = frozenset({"add", "cut", "keep"})
VALID_DECKBUILD_ZONES: frozenset[str] = frozenset({"sideboard", "main_deck"})

_COLOR_ORDER = "WUBRG"


def _clamp01(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(parsed):
        return 0.0
    if parsed <= 0.0:
        return 0.0
    if parsed >= 1.0:
        return 1.0
    return round(parsed, 6)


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

    def __post_init__(self) -> None:
        accent = str(self.accent or "gold").strip().lower()
        if accent not in VALID_BANNER_ACCENTS:
            accent = "gold"
        object.__setattr__(self, "title", str(self.title or "").strip())
        object.__setattr__(self, "subtitle", str(self.subtitle or "").strip())
        object.__setattr__(self, "accent", accent)

    def to_dict(self) -> dict[str, str]:
        return {"title": self.title, "subtitle": self.subtitle, "accent": self.accent}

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
        return cls(title=title, subtitle=subtitle, accent=str(data.get("accent") or "gold"))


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
        }

    @classmethod
    def from_dict(cls, data: Any) -> MatchHighlight:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for MatchHighlight, got {type(data).__name__}")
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
        }

    @classmethod
    def from_dict(cls, data: Any) -> BoardArrow:
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for BoardArrow, got {type(data).__name__}")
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
    """Add / Cut / Keep overlay badge for a card in the Limited deckbuilder."""

    grp_id: int
    name: str
    action: str
    delta: int = 0
    zone: str = "sideboard"
    grade: str = ""
    gih_wr: float | None = None
    reason: str = ""
    rect: OverlayRect | None = None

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


@dataclass(frozen=True)
class DeckBuildSummary:
    """Live progress and land recommendations for the Limited deckbuilder HUD."""

    event: str = ""
    archetype: str = ""
    current_total: int = 0
    target_total: int = 40
    to_add: int = 0
    to_cut: int = 0
    land_deltas: tuple[dict[str, Any], ...] = ()
    selected_option: int = 0
    option_labels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized_lands: list[dict[str, Any]] = []
        for entry in self.land_deltas or ():
            norm = _normalize_land_delta(entry)
            if norm is not None:
                normalized_lands.append(norm)
        labels = tuple(str(lbl).strip() for lbl in (self.option_labels or ()) if str(lbl).strip())
        sel = max(0, _safe_int(self.selected_option, 0))
        if labels and sel >= len(labels):
            sel = 0
        object.__setattr__(self, "event", str(self.event or "").strip())
        object.__setattr__(self, "archetype", str(self.archetype or "").strip())
        object.__setattr__(self, "current_total", max(0, _safe_int(self.current_total, 0)))
        object.__setattr__(self, "target_total", max(1, _safe_int(self.target_total, 40)))
        object.__setattr__(self, "to_add", max(0, _safe_int(self.to_add, 0)))
        object.__setattr__(self, "to_cut", max(0, _safe_int(self.to_cut, 0)))
        object.__setattr__(self, "land_deltas", tuple(normalized_lands))
        object.__setattr__(self, "selected_option", sel)
        object.__setattr__(self, "option_labels", labels)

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
        sub_parts: list[str] = []
        if archetype_label:
            sub_parts.append(archetype_label.strip())
        elif lane_colors:
            sub_parts.append(f"Lane: {lane_colors.strip().upper()}")
        if not pick_two and second_badge is not None:
            s2 = format_grade_wr(second_badge.grade, second_badge.gih_wr, style="compact")
            sub_parts.append(f"Alt: {second_badge.name} ({s2})" if s2 else f"Alt: {second_badge.name}")
        subtitle = " · ".join(sub_parts)

    banner = OverlayBanner(title=title, subtitle=subtitle, accent="gold") if (title or subtitle) else None

    return OverlayFrame(
        mode="draft",
        seq=seq,
        geometry_source=geometry_source,
        screen_size=effective_screen,
        banner=banner,
        draft_badges=tuple(badges),
    )
