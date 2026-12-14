"""Click-through Qt visual coaching HUD drawn directly over MTG Arena.

Pure ``QPainter`` renderer supporting all three Arena coaching modes:
- **Draft:** Top-edge grade/GIH WR pills, lane-fit dots, optional detailed
  sub-row (ALSA / IWD / role), `#1 BEST PICK` gold glow ring (plus dual gold +
  cyan rings in ``PickTwoDraft``), `#2` runner-up marker, and top banner.
- **Match:** Glowing card outlines with action pills (`CAST`, `PLAY LAND`,
  `ACTIVATE`, `ATTACK`, `BLOCK`, `TARGET`, `KEEP`, `BOTTOM`, `DISCARD`,
  `SURVEIL TOP/GY`) + `AUTO` follow-along tag, smooth quadratic Bezier arrows
  with dark halos and midpoint damage/trade chips, top Board Callout Strip, and
  bottom hand-slot indicator bars.
- **Deckbuilder:** On-card `+ADD` / `−CUT` / `✓` badges with cut reasons, top
  progress & basic-land delta bar, and a docked scroll-safe Add / Cut Checklist
  strip so off-screen Sealed pool cards are never missed.

Zero hard dependency on ``overlay_models.py`` or ``overlay_grid.py``:
:meth:`VisualOverlayWindow.set_frame` consumes plain dicts matching the frozen
``OverlayFrame`` schema and falls back to a local 16:9 3x5 / 2x7 grid helper
when ``arenamcp.overlay_grid`` is not yet importable.
"""

from __future__ import annotations

import contextlib
import math
import sys
import time
from typing import Any

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from arenamcp.settings import (
    clamp_overlay_opacity,
    get_settings,
    normalize_overlay_draft_detail,
    normalize_overlay_grid_custom_rect,
    normalize_overlay_grid_layout,
)

from . import theme
from .window_tracking import (
    apply_click_through,
    get_mtga_client_rect,
    is_mtga_or_coach_foreground,
    physical_rect_to_logical,
)

# ---------------------------------------------------------------------------
# Color & font helpers harmonized with theme.py tokens
# ---------------------------------------------------------------------------


def _col(r: int, g: int, b: int, a: int = 255) -> QColor:
    return QColor.fromRgb(r, g, b, a)


def _with_alpha(color: QColor, alpha: int) -> QColor:
    out = QColor.fromRgb(color.red(), color.green(), color.blue(), max(0, min(255, int(alpha))))
    return out


def _hud_font(scale: str = "caption", *, bold: bool = False, mono: bool = False) -> QFont:
    font = theme.mono_font(scale) if mono else theme.ui_font(scale)
    if bold:
        font.setWeight(QFont.Weight.Bold)
    return font


# Dark obsidian / Arena gold-slate HUD palette harmonized with theme.THEME_DARK.
_HUD_BG = _col(14, 18, 26, 234)
_HUD_BG_STRONG = _col(11, 15, 22, 244)
_HUD_BG_SUBTLE = _col(16, 21, 30, 216)
_HUD_BORDER = _col(62, 75, 94, 220)
_HUD_DIVIDER = _col(58, 70, 88, 155)
_HUD_TEXT = _col(240, 245, 252, 255)
_HUD_MUTED = _col(166, 180, 198, 255)
_HUD_DARK_INK = _col(16, 14, 8, 255)
_HUD_HALO = _col(6, 9, 14, 200)

_ACCENT_GOLD = _col(245, 198, 72, 255)
_ACCENT_GOLD_DEEP = _col(210, 154, 42, 255)
_ACCENT_GOLD_BG = _col(48, 38, 14, 238)

_ACCENT_CYAN = _col(56, 208, 238, 255)
_ACCENT_CYAN_BG = _col(14, 44, 56, 238)

_ACCENT_GREEN = _col(52, 212, 132, 255)
_ACCENT_GREEN_BG = _col(14, 46, 32, 238)

_ACCENT_AMBER = _col(242, 174, 56, 255)
_ACCENT_AMBER_BG = _col(50, 34, 14, 238)

_ACCENT_CRIMSON = _col(242, 84, 88, 255)
_ACCENT_CRIMSON_BG = _col(54, 18, 24, 238)

_ACCENT_BLUE = _col(88, 166, 255, 255)
_ACCENT_BLUE_BG = _col(18, 38, 62, 238)

_LANE_ON_COLOR = _col(52, 216, 132, 255)
_LANE_SPLASH = _col(242, 174, 56, 255)
_LANE_OFF_COLOR = _col(114, 124, 138, 230)
_LANE_OPEN = _col(148, 162, 180, 185)

_BANNER_ACCENTS: dict[str, QColor] = {
    "gold": _ACCENT_GOLD,
    "cyan": _ACCENT_CYAN,
    "green": _ACCENT_GREEN,
    "amber": _ACCENT_AMBER,
    "crimson": _ACCENT_CRIMSON,
}

_ACCENT_PAIRS: dict[str, tuple[QColor, QColor]] = {
    "gold": (_ACCENT_GOLD, _ACCENT_GOLD_BG),
    "cyan": (_ACCENT_CYAN, _ACCENT_CYAN_BG),
    "green": (_ACCENT_GREEN, _ACCENT_GREEN_BG),
    "amber": (_ACCENT_AMBER, _ACCENT_AMBER_BG),
    "crimson": (_ACCENT_CRIMSON, _ACCENT_CRIMSON_BG),
    "blue": (_ACCENT_BLUE, _ACCENT_BLUE_BG),
}

_STATUS_STATE_COLORS: dict[str, QColor] = {
    "thinking": _ACCENT_CYAN,
    "active": _ACCENT_GREEN,
    "paused": _ACCENT_AMBER,
    "warning": _ACCENT_CRIMSON,
    "idle": _HUD_MUTED,
}

# Standard Arena player avatar anchors (fallback when live geometry omits explicit points).
_DEFAULT_OPPONENT_FACE = (0.50, 0.11)
_DEFAULT_LOCAL_FACE = (0.50, 0.85)


def _clamp_cue_opacity(value: Any) -> float:
    """Return a finite cue opacity multiplier clamped to ``[0.0, 1.0]``."""
    if value is None or isinstance(value, bool):
        return 1.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(parsed):
        return 1.0
    return max(0.0, min(1.0, parsed))


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _format_wr_pct(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    try:
        wr_val = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(wr_val):
        return ""
    wr_pct = wr_val * 100.0 if wr_val <= 1.0 else wr_val
    return f"{wr_pct:.1f}%"


def _grade_colors(grade: str) -> tuple[QColor, QColor, QColor]:
    """Return ``(chip_fill, chip_border, chip_text)`` for a letter grade ``A+``..``F``."""
    g = str(grade or "").strip().upper()
    if g.startswith("A"):
        if g == "A+":
            return (_col(20, 86, 62, 250), _col(248, 206, 82, 255), _col(255, 234, 140, 255))
        return (_col(16, 76, 56, 248), _col(110, 224, 154, 240), _col(186, 255, 214, 255))
    if g.startswith("B"):
        return (_col(16, 62, 88, 248), _col(58, 198, 232, 235), _col(170, 238, 255, 255))
    if g.startswith("C"):
        return (_col(56, 48, 28, 248), _col(214, 168, 76, 225), _col(248, 218, 144, 255))
    if g.startswith("D"):
        return (_col(74, 26, 32, 248), _col(220, 94, 100, 225), _col(255, 182, 186, 255))
    if g == "F":
        return (_col(52, 26, 32, 244), _col(158, 88, 96, 215), _col(224, 154, 160, 255))
    return (_col(34, 40, 50, 240), _col(92, 104, 122, 210), _HUD_MUTED)


def _role_colors(role: str) -> tuple[QColor, QColor]:
    """Return ``(stroke_color, pill_fill)`` for a match highlight role."""
    r = str(role or "").strip().lower()
    if r == "attack":
        return (_ACCENT_CRIMSON, _ACCENT_CRIMSON_BG)
    if r == "block":
        return (_ACCENT_CYAN, _ACCENT_CYAN_BG)
    if r == "keep":
        return (_ACCENT_GREEN, _ACCENT_GREEN_BG)
    if r in ("cut", "discard", "bottom"):
        return (_ACCENT_CRIMSON, _ACCENT_CRIMSON_BG)
    if r == "mention":
        return (_ACCENT_BLUE, _ACCENT_BLUE_BG)
    # play / cast / activate / target
    return (_ACCENT_GOLD, _ACCENT_GOLD_BG)


def _arrow_color(kind: str) -> QColor:
    k = str(kind or "").strip().lower()
    if k == "attack":
        return _ACCENT_CRIMSON
    if k == "block":
        return _ACCENT_CYAN
    return _ACCENT_GOLD


def _callout_color(kind: str) -> tuple[QColor, QColor]:
    k = str(kind or "").strip().lower()
    if k in ("attack", "cut", "discard", "bottom"):
        return (_ACCENT_CRIMSON, _ACCENT_CRIMSON_BG)
    if k == "block":
        return (_ACCENT_CYAN, _ACCENT_CYAN_BG)
    if k == "keep":
        return (_ACCENT_GREEN, _ACCENT_GREEN_BG)
    if k == "mention":
        return (_ACCENT_BLUE, _ACCENT_BLUE_BG)
    return (_ACCENT_GOLD, _ACCENT_GOLD_BG)


# ---------------------------------------------------------------------------
# 16:9 letterboxed safe area & draft/hand fallback geometry
# ---------------------------------------------------------------------------


def _local_safe_area_16_9(aspect_ratio: float) -> tuple[float, float, float, float]:
    """Return normalized ``(sx, sy, sw, sh)`` 16:9 letterboxed safe area inside ``[0, 1]^2``."""
    target = 16.0 / 9.0
    if not math.isfinite(aspect_ratio) or aspect_ratio <= 0.0:
        return (0.0, 0.0, 1.0, 1.0)
    if aspect_ratio > target + 1e-4:
        sw = target / aspect_ratio
        return ((1.0 - sw) * 0.5, 0.0, sw, 1.0)
    if aspect_ratio < target - 1e-4:
        sh = aspect_ratio / target
        return (0.0, (1.0 - sh) * 0.5, 1.0, sh)
    return (0.0, 0.0, 1.0, 1.0)


def _local_draft_grid_rects(
    count: int,
    *,
    layout: str = "deck_right",
    aspect_ratio: float = 16.0 / 9.0,
    custom_bounds: list[float] | tuple[float, float, float, float] | None = None,
) -> list[dict[str, float]]:
    """Deterministic fallback grid for draft cards when live rects are unavailable."""
    if count <= 0:
        return []
    sx, sy, sw, sh = _local_safe_area_16_9(aspect_ratio)
    norm_layout = normalize_overlay_grid_layout(layout)
    if norm_layout == "deck_bottom":
        cols = 8 if count >= 15 else 7
        rows = max(2, math.ceil(count / cols))
        bx, by, bw, bh = (0.06, 0.16, 0.88, 0.50)
        gx, gy = 0.011, 0.024
    else:
        cols = 5
        rows = max(3, math.ceil(count / cols))
        bx, by, bw, bh = (0.145, 0.19, 0.580, 0.67)
        gx, gy = 0.012, 0.022

    if custom_bounds and len(custom_bounds) == 4:
        try:
            bx, by, bw, bh = (float(v) for v in custom_bounds)
        except (TypeError, ValueError):
            pass
    else:
        bx = sx + bx * sw
        by = sy + by * sh
        bw = bw * sw
        bh = bh * sh

    cell_w = max(0.02, (bw - gx * max(0, cols - 1)) / cols)
    cell_h = max(0.04, (bh - gy * max(0, rows - 1)) / rows)
    rects: list[dict[str, float]] = []
    for idx in range(count):
        r = idx // cols
        c = idx % cols
        rects.append(
            {
                "nx": bx + c * (cell_w + gx),
                "ny": by + r * (cell_h + gy),
                "nw": cell_w,
                "nh": cell_h,
            }
        )
    return rects


def _local_hand_slot_rect(
    hand_index: int,
    hand_total: int,
    *,
    aspect_ratio: float = 16.0 / 9.0,
) -> dict[str, float]:
    """Subtle bottom hand-arc indicator bar rect when hand order is known."""
    total = max(1, int(hand_total))
    idx = max(0, min(total - 1, int(hand_index)))
    sx, sy, sw, sh = _local_safe_area_16_9(aspect_ratio)
    span_w = min(0.54, 0.082 * total)
    start_x = 0.50 - span_w * 0.5
    slot_w = span_w / total
    pad = min(0.006, slot_w * 0.10)
    return {
        "nx": sx + (start_x + idx * slot_w + pad) * sw,
        "ny": sy + 0.915 * sh,
        "nw": max(0.02, (slot_w - 2 * pad) * sw),
        "nh": 0.042 * sh,
    }


def _rect_obj_to_dict(obj: Any) -> dict[str, float] | None:
    """Convert an ``OverlayRect`` dataclass or plain dict into ``{nx, ny, nw, nh}``."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        try:
            nx = float(obj["nx"])
            ny = float(obj["ny"])
            nw = float(obj["nw"])
            nh = float(obj["nh"])
        except (KeyError, TypeError, ValueError):
            return None
    else:
        try:
            nx = float(obj.nx)
            ny = float(obj.ny)
            nw = float(obj.nw)
            nh = float(obj.nh)
        except (AttributeError, TypeError, ValueError):
            return None
    if not all(math.isfinite(v) for v in (nx, ny, nw, nh)) or nw <= 0.0 or nh <= 0.0:
        return None
    return {"nx": nx, "ny": ny, "nw": nw, "nh": nh}


def _compute_draft_grid_rects(
    count: int,
    *,
    layout: str,
    aspect_ratio: float,
    custom_bounds: list[float] | None,
) -> list[dict[str, float]]:
    """Prefer ``arenamcp.overlay_grid`` when available, degrading cleanly to local fallback."""
    try:
        from arenamcp.overlay_grid import compute_draft_grid_rects  # type: ignore[import-not-found]

        raw = compute_draft_grid_rects(
            count,
            layout=layout,
            aspect_ratio=aspect_ratio,
            custom_bounds=tuple(custom_bounds) if custom_bounds else None,
        )
        converted = [r for r in (_rect_obj_to_dict(item) for item in raw) if r is not None]
        if len(converted) == count:
            return converted
    except Exception:
        pass
    return _local_draft_grid_rects(
        count,
        layout=layout,
        aspect_ratio=aspect_ratio,
        custom_bounds=custom_bounds,
    )


def _compute_hand_slot_rect(hand_index: int, hand_total: int, *, aspect_ratio: float) -> dict[str, float]:
    try:
        from arenamcp.overlay_grid import compute_hand_slot_rect  # type: ignore[import-not-found]

        converted = _rect_obj_to_dict(
            compute_hand_slot_rect(hand_index, hand_total, aspect_ratio=aspect_ratio)
        )
        if converted is not None:
            return converted
    except Exception:
        pass
    return _local_hand_slot_rect(hand_index, hand_total, aspect_ratio=aspect_ratio)


def _norm_rect_to_qrectf(rect: Any, width: float, height: float) -> QRectF | None:
    d = _rect_obj_to_dict(rect)
    if d is None or width <= 0 or height <= 0:
        return None
    return QRectF(d["nx"] * width, d["ny"] * height, d["nw"] * width, d["nh"] * height)


def _norm_point_to_qpointf(point: Any, width: float, height: float) -> QPointF | None:
    if point is None or width <= 0 or height <= 0:
        return None
    try:
        nx = float(point["nx"] if isinstance(point, dict) else point.nx)
        ny = float(point["ny"] if isinstance(point, dict) else point.ny)
    except (KeyError, AttributeError, TypeError, ValueError):
        return None
    if not (math.isfinite(nx) and math.isfinite(ny)):
        return None
    return QPointF(nx * width, ny * height)


def _edge_anchor(rect: QRectF, towards: QPointF, inset_factor: float = 0.34) -> QPointF:
    """Nudge a card center slightly toward ``towards`` so arrows launch cleanly off the rim."""
    center = rect.center()
    dx = towards.x() - center.x()
    dy = towards.y() - center.y()
    dist = math.hypot(dx, dy)
    if dist < 1e-3:
        return center
    ux = dx / dist
    uy = dy / dist
    rx = rect.width() * 0.5 * inset_factor
    ry = rect.height() * 0.5 * inset_factor
    return QPointF(center.x() + ux * rx, center.y() + uy * ry)


# ---------------------------------------------------------------------------
# VisualOverlayWindow — frameless, transparent, OS click-through Qt canvas
# ---------------------------------------------------------------------------


class VisualOverlayWindow(QWidget):
    """Frameless, click-through transparent HUD window locked to Arena's client rect."""

    _POLL_STATIONARY_MS = 250  # 4 Hz when stationary
    _POLL_MOVING_MS = 50  # 20 Hz while rect is moving
    _MOVING_HOLD_S = 0.65

    def __init__(
        self,
        *,
        settings: Any = None,
        mtga_title: str = "MTGA",
        allow_guessed_hand_slots: bool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings if settings is not None else get_settings()
        self._mtga_title = mtga_title
        self._allow_guessed_hand_slots_override: bool | None = allow_guessed_hand_slots
        self._frame: dict[str, Any] = {"mode": "none", "seq": 0}
        self._tracked_rect: tuple[int, int, int, int] | None = None
        self._moving_until: float = 0.0
        self._click_through_applied: bool = False

        # Overlay preference snapshot (kept in sync via reload_settings)
        self._enabled: bool = True
        self._mode_enabled: dict[str, bool] = {
            "draft": True,
            "match": True,
            "deckbuild": True,
        }
        self._match_banner_enabled: bool = True
        self._only_when_mtga_active: bool = True
        self._opacity: float = 0.92
        self._draft_detail: str = "compact"
        self._grid_layout: str = "deck_right"
        self._grid_custom_rect: list[float] | None = None
        self._guessed_hand_slots: bool = False

        # Transient per-paint layout state (preserves helper method signatures)
        self._hand_pill_rects: dict[int, QRectF] = {}
        self._active_draft_spotlight: bool = False

        self.setObjectName("visualCoachingOverlay")
        self.setWindowTitle("MTGA Coach Visual Overlay")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        if hasattr(Qt.WidgetAttribute, "WA_MacAlwaysShowToolWindow"):
            self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow, True)

        self._track_timer = QTimer(self)
        self._track_timer.setInterval(self._POLL_STATIONARY_MS)
        self._track_timer.timeout.connect(self._poll_window_tracking)

        self._ttl_timer = QTimer(self)
        self._ttl_timer.setSingleShot(True)
        self._ttl_timer.timeout.connect(self._on_frame_expired)

        self.reload_settings()

    # -- Properties & settings ------------------------------------------------

    @property
    def current_frame(self) -> dict[str, Any]:
        return dict(self._frame)

    @property
    def tracking_interval_ms(self) -> int:
        return self._track_timer.interval()

    @property
    def is_tracking_active(self) -> bool:
        return self._track_timer.isActive()

    def reload_settings(self) -> None:
        """Refresh overlay preferences from ``Settings`` and re-evaluate visibility."""
        s = self._settings
        self._enabled = bool(s.get("overlay_enabled", True))
        self._mode_enabled = {
            "draft": bool(s.get("overlay_draft", True)),
            "match": bool(s.get("overlay_match", True)),
            "deckbuild": bool(s.get("overlay_deckbuild", True)),
        }
        self._match_banner_enabled = bool(s.get("overlay_match_banner", True))
        self._only_when_mtga_active = bool(s.get("overlay_only_when_mtga_active", True))
        self._opacity = clamp_overlay_opacity(s.get("overlay_opacity", 0.92))
        self._draft_detail = normalize_overlay_draft_detail(s.get("overlay_draft_detail", "compact"))
        self._grid_layout = normalize_overlay_grid_layout(s.get("overlay_grid_layout", "deck_right"))
        self._grid_custom_rect = normalize_overlay_grid_custom_rect(s.get("overlay_grid_custom_rect"))
        self._guessed_hand_slots = (
            bool(self._allow_guessed_hand_slots_override)
            if self._allow_guessed_hand_slots_override is not None
            else bool(s.get("overlay_guessed_hand_slots", False))
        )

        self.setWindowOpacity(self._opacity)
        if not self._enabled:
            self._track_timer.stop()
            self.hide()
            return
        if self._has_active_mode():
            self._poll_window_tracking()
            if self._tracked_rect is not None and not self._track_timer.isActive():
                self._track_timer.start(self._POLL_STATIONARY_MS)
        else:
            self._track_timer.stop()
            self.hide()
        self.update()

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable the overlay immediately and persist to settings."""
        self._settings.set("overlay_enabled", bool(enabled))
        self.reload_settings()

    def set_frame(self, frame: Any) -> None:
        """Replace the active overlay frame dict and refresh geometry/visibility."""
        if frame is None:
            normalized: dict[str, Any] = {"mode": "none", "seq": 0}
        elif hasattr(frame, "to_dict") and callable(frame.to_dict):
            normalized = dict(frame.to_dict())
        elif isinstance(frame, dict):
            normalized = dict(frame)
        else:
            normalized = {"mode": "none", "seq": 0}

        self._frame = normalized
        self._arm_ttl_timer()

        if not self._enabled or not self._has_active_mode():
            self._track_timer.stop()
            self.hide()
            return

        self._poll_window_tracking()
        if self._tracked_rect is not None and not self._track_timer.isActive():
            self._track_timer.start(self._POLL_STATIONARY_MS)
        self.update()

    def clear_frame(self) -> None:
        """Clear any rendered overlay cues and hide the window."""
        self.set_frame({"mode": "none", "seq": 0})

    # -- Auto-hide & adaptive tracking ----------------------------------------

    def _effective_match_banner(self) -> dict[str, Any] | None:
        """Return the active match banner, gating synthesized play banners on ``overlay_match_banner``."""
        banner = self._frame.get("banner")
        if not isinstance(banner, dict):
            return None
        if not (str(banner.get("title") or "").strip() or str(banner.get("subtitle") or "").strip()):
            return None
        kind = str(banner.get("kind") or "").strip().lower()
        accent = str(banner.get("accent") or "gold").strip().lower()
        if not self._match_banner_enabled and kind == "play" and accent not in ("amber", "crimson"):
            return None
        return banner

    def _frame_has_cues(self) -> bool:
        """True when the current frame carries at least one visible HUD cue."""
        mode = str(self._frame.get("mode") or "none").strip().lower()
        if mode == "none":
            return False
        banner = self._effective_match_banner() if mode == "match" else self._frame.get("banner")
        if isinstance(banner, dict) and (
            str(banner.get("title") or "").strip() or str(banner.get("subtitle") or "").strip()
        ):
            return True
        status_pill = self._frame.get("status_pill")
        if isinstance(status_pill, dict) and (
            str(status_pill.get("label") or "").strip() or str(status_pill.get("detail") or "").strip()
        ):
            return True
        for chip_key in ("decision_chip", "danger_chip"):
            chip = self._frame.get(chip_key)
            if isinstance(chip, dict) and (
                str(chip.get("label") or "").strip() or str(chip.get("detail") or "").strip()
            ):
                return True
        if mode == "draft":
            return bool(self._frame.get("draft_badges") or self._frame.get("draft_pool_pulse"))
        if mode == "match":
            return bool(
                self._frame.get("match_highlights")
                or self._frame.get("match_arrows")
                or self._frame.get("match_callouts")
            )
        if mode == "deckbuild":
            return bool(self._frame.get("deckbuild_badges") or self._frame.get("deckbuild_summary"))
        return False

    def _has_active_mode(self) -> bool:
        mode = str(self._frame.get("mode") or "none").strip().lower()
        if mode not in ("draft", "match", "deckbuild"):
            return False
        if not bool(self._mode_enabled.get(mode, False)):
            return False
        return self._frame_has_cues()

    def _is_frame_expired(self, now: float | None = None) -> bool:
        expires_at = self._frame.get("expires_at")
        if expires_at is None:
            return False
        try:
            exp = float(expires_at)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(exp):
            return False
        ts = time.time() if now is None else float(now)
        return ts >= exp

    def _arm_ttl_timer(self) -> None:
        self._ttl_timer.stop()
        expires_at = self._frame.get("expires_at")
        if expires_at is None:
            return
        try:
            remaining_s = float(expires_at) - time.time()
        except (TypeError, ValueError):
            return
        if not math.isfinite(remaining_s):
            return
        if remaining_s <= 0.0:
            self.hide()
            return
        delay_ms = max(25, min(int(math.ceil(remaining_s * 1000.0)), 3_600_000))
        self._ttl_timer.start(delay_ms)

    def _on_frame_expired(self) -> None:
        if self._is_frame_expired():
            self.hide()
            self._track_timer.stop()

    def should_be_visible(self, *, now: float | None = None) -> bool:
        """Evaluate every auto-hide guardrail for the current frame & OS state."""
        if not self._enabled:
            return False
        if not self._has_active_mode():
            return False
        if self._is_frame_expired(now=now):
            return False
        if self._tracked_rect is None:
            return False
        if self._only_when_mtga_active and not is_mtga_or_coach_foreground(self._mtga_title):
            return False
        return True

    def _poll_window_tracking(self) -> None:
        """Sync overlay bounds with MTGA's client rect; adapt polling cadence."""
        if not self._enabled or not self._has_active_mode() or self._is_frame_expired():
            self._track_timer.stop()
            self.hide()
            return

        screen_size = self._frame.get("screen_size")
        raw_rect = get_mtga_client_rect(self._mtga_title, screen_size=screen_size)
        if raw_rect is None:
            self._tracked_rect = None
            self.hide()
            # Pause tracking completely while MTGA is closed/minimized.
            self._track_timer.stop()
            return

        rect = physical_rect_to_logical(raw_rect)
        now_mono = time.monotonic()
        moved = rect != self._tracked_rect
        self._tracked_rect = rect
        if moved:
            self._moving_until = now_mono + self._MOVING_HOLD_S
            x, y, w, h = rect
            target = QRect(int(x), int(y), max(1, int(w)), max(1, int(h)))
            if self.geometry() != target:
                self.setGeometry(target)
                self.update()

        desired_ms = self._POLL_MOVING_MS if now_mono < self._moving_until else self._POLL_STATIONARY_MS
        if self._track_timer.interval() != desired_ms:
            self._track_timer.setInterval(desired_ms)
        if not self._track_timer.isActive():
            self._track_timer.start(desired_ms)

        if self.should_be_visible():
            if not self.isVisible():
                self.show()
                # On macOS, Qt's QWidget.raise_() activates the owning app and steals
                # keyboard/mouse focus even when WA_ShowWithoutActivating is set;
                # apply_click_through() uses NSWindow.orderFrontRegardless() instead.
                if sys.platform != "darwin":
                    self.raise_()
                self._click_through_applied = apply_click_through(self)
            elif moved:
                # Re-assert floating front order after cross-display/resize moves.
                self._click_through_applied = apply_click_through(self)
        else:
            if self.isVisible():
                self.hide()

    # -- Qt event hooks -------------------------------------------------------

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        self._click_through_applied = apply_click_through(self)

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        self._track_timer.stop()
        self._ttl_timer.stop()
        super().closeEvent(event)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        del event
        if not self._has_active_mode() or self._is_frame_expired():
            return
        w = float(self.width())
        h = float(self.height())
        if w <= 1.0 or h <= 1.0:
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            self.paint_frame(painter, w, h)
        finally:
            painter.end()

    # -- Offscreen render helper ----------------------------------------------

    def render_to_image(
        self,
        width: int = 1600,
        height: int = 900,
        background_color: QColor | None = None,
    ) -> QImage:
        """Render the current frame offscreen onto a ``QImage`` (tests & visual previews)."""
        img = QImage(max(1, int(width)), max(1, int(height)), QImage.Format.Format_ARGB32_Premultiplied)
        if background_color is not None:
            img.fill(background_color)
        else:
            img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.setOpacity(self._opacity)
            self.paint_frame(painter, float(width), float(height))
        finally:
            painter.end()
        return img

    # -- Core QPainter dispatch -----------------------------------------------

    def paint_frame(self, painter: QPainter, width: float, height: float) -> None:
        """Paint the active ``OverlayFrame`` onto ``painter`` in logical ``width x height`` space."""
        mode = str(self._frame.get("mode") or "none").strip().lower()
        if mode == "draft":
            self._paint_draft(painter, width, height)
        elif mode == "match":
            self._paint_match(painter, width, height)
        elif mode == "deckbuild":
            self._paint_deckbuild(painter, width, height)
        else:
            return

        # Crisp corner cockpit status pill stays 100% opaque regardless of cue_opacity.
        status_pill = self._frame.get("status_pill")
        if isinstance(status_pill, dict):
            self._paint_status_pill(painter, width, height, status_pill)

    # -- Shared drawing primitives --------------------------------------------

    @staticmethod
    def _draw_rounded_pill(
        painter: QPainter,
        rect: QRectF,
        *,
        fill: QColor,
        border: QColor | None = None,
        border_width: float = 1.2,
        radius: float = 6.0,
    ) -> None:
        path = QPainterPath()
        r = min(radius, rect.width() * 0.5, rect.height() * 0.5)
        path.addRoundedRect(rect, r, r)
        painter.fillPath(path, QBrush(fill))
        if border is not None and border_width > 0.0:
            pen = QPen(border, border_width)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)

    @staticmethod
    def _draw_card_glow(
        painter: QPainter,
        rect: QRectF,
        color: QColor,
        *,
        inner_width: float = 2.2,
        radius: float = 8.0,
        fill_tint: int = 0,
        soft: bool = False,
    ) -> None:
        if fill_tint > 0:
            tint_path = QPainterPath()
            tint_path.addRoundedRect(rect, radius, radius)
            painter.fillPath(tint_path, QBrush(_with_alpha(color, fill_tint)))
        rings = ((2.4, 4.0, 35), (1.1, 2.2, 85)) if soft else ((3.0, 5.5, 58), (1.4, 3.0, 128))
        for pad, stroke_w, alpha in rings:
            glow_rect = rect.adjusted(-pad, -pad, pad, pad)
            pen = QPen(_with_alpha(color, alpha), stroke_w)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(glow_rect, radius + pad * 0.6, radius + pad * 0.6)
        inner_pen = QPen(color, inner_width)
        inner_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(inner_pen)
        painter.drawRoundedRect(rect, radius, radius)

    def _paint_banner(self, painter: QPainter, width: float, banner: dict[str, Any] | None) -> float:
        """Render the sleek top-center Arena banner; returns its bottom Y coordinate."""
        if not isinstance(banner, dict):
            return 10.0
        title = str(banner.get("title") or "").strip()
        subtitle = str(banner.get("subtitle") or "").strip()
        if not title and not subtitle:
            return 10.0

        accent_key = str(banner.get("accent") or "gold").strip().lower()
        accent = _BANNER_ACCENTS.get(accent_key, _ACCENT_GOLD)
        high_alert = accent_key in ("amber", "crimson")
        title_font = _hud_font("emphasis", bold=True)
        sub_font = _hud_font("caption", bold=False)
        fm_title = QFontMetricsF(title_font)
        fm_sub = QFontMetricsF(sub_font)

        max_banner_w = min(width * 0.72, 920.0)
        text_w = max(fm_title.horizontalAdvance(title), fm_sub.horizontalAdvance(subtitle))
        banner_w = max(280.0, min(max_banner_w, text_w + 52.0))
        banner_h = 52.0 if subtitle else 34.0
        bx = (width - banner_w) * 0.5
        by = 12.0
        rect = QRectF(bx, by, banner_w, banner_h)

        # Subtle drop halo + obsidian card (with unmistakable border & wash for amber/crimson alerts)
        self._draw_rounded_pill(
            painter,
            rect.adjusted(-1.5, -1.5, 1.5, 2.5),
            fill=_with_alpha(accent, 42) if high_alert else _col(4, 6, 10, 120),
            border=None,
            radius=11.0,
        )
        self._draw_rounded_pill(
            painter,
            rect,
            fill=_HUD_BG_STRONG,
            border=_with_alpha(accent, 245 if high_alert else 185),
            border_width=2.1 if high_alert else 1.4,
            radius=9.5,
        )

        if high_alert:
            wash = QLinearGradient(rect.topLeft(), rect.topRight())
            wash.setColorAt(0.0, _with_alpha(accent, 52))
            wash.setColorAt(0.65, _with_alpha(accent, 24))
            wash.setColorAt(1.0, _with_alpha(accent, 12))
            wash_path = QPainterPath()
            wash_path.addRoundedRect(rect.adjusted(1.0, 1.0, -1.0, -1.0), 8.5, 8.5)
            painter.fillPath(wash_path, QBrush(wash))

        # Left accent stripe
        stripe_w = 5.5 if high_alert else 4.0
        stripe = QRectF(bx + 1.5, by + 5.0, stripe_w, banner_h - 10.0)
        self._draw_rounded_pill(painter, stripe, fill=accent, border=None, radius=2.5)

        content_x = bx + (18.0 if high_alert else 16.0)
        content_w = banner_w - 32.0
        title_pen = (
            _col(255, 232, 186, 255)
            if accent_key == "amber"
            else (_col(255, 224, 226, 255) if accent_key == "crimson" else _HUD_TEXT)
        )
        if subtitle:
            painter.setFont(title_font)
            painter.setPen(title_pen)
            title_elided = fm_title.elidedText(title, Qt.TextElideMode.ElideRight, content_w)
            painter.drawText(
                QRectF(content_x, by + 6.0, content_w, 22.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                title_elided,
            )
            painter.setFont(sub_font)
            painter.setPen(_col(236, 218, 198, 245) if high_alert else _HUD_MUTED)
            sub_elided = fm_sub.elidedText(subtitle, Qt.TextElideMode.ElideRight, content_w)
            painter.drawText(
                QRectF(content_x, by + 28.0, content_w, 18.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                sub_elided,
            )
        else:
            painter.setFont(title_font)
            painter.setPen(title_pen)
            title_elided = fm_title.elidedText(title, Qt.TextElideMode.ElideRight, content_w)
            painter.drawText(
                QRectF(content_x, by, content_w, banner_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                title_elided,
            )
        return rect.bottom()

    def _paint_status_pill(
        self,
        painter: QPainter,
        width: float,
        height: float,
        status_pill: dict[str, Any],
    ) -> QRectF | None:
        """Render the slim corner cockpit status pill at full cue opacity."""
        label = str(status_pill.get("label") or "").strip()
        detail = str(status_pill.get("detail") or "").strip()
        if not label and not detail:
            return None

        state = str(status_pill.get("state") or "thinking").strip().lower()
        accent_key = str(status_pill.get("accent") or "").strip().lower()
        dot_color = _STATUS_STATE_COLORS.get(state) or _BANNER_ACCENTS.get(accent_key, _ACCENT_CYAN)
        accent_color = _BANNER_ACCENTS.get(accent_key, dot_color)
        position = str(status_pill.get("position") or "top_left").strip().lower()

        lbl_font = _hud_font("caption", bold=True)
        det_font = _hud_font("caption", bold=False)
        fm_lbl = QFontMetricsF(lbl_font)
        fm_det = QFontMetricsF(det_font)

        lbl_w = fm_lbl.horizontalAdvance(label) if label else 0.0
        sep_text = " · " if (label and detail) else ""
        sep_w = fm_det.horizontalAdvance(sep_text) if sep_text else 0.0
        det_w = fm_det.horizontalAdvance(detail) if detail else 0.0

        max_w = min(width * 0.34, 380.0)
        pill_w = max(92.0, min(max_w, 28.0 + lbl_w + sep_w + det_w + 14.0))
        pill_h = 28.0
        margin = 14.0

        if position == "top_right":
            px = max(margin, width - pill_w - margin)
            py = margin
        elif position == "bottom_left":
            px = margin
            py = max(margin, height - pill_h - margin)
        else:
            px = margin
            py = margin

        rect = QRectF(px, py, pill_w, pill_h)
        self._draw_rounded_pill(
            painter,
            rect.adjusted(-1.5, -1.5, 1.5, 2.0),
            fill=_col(4, 6, 10, 130),
            border=None,
            radius=14.0,
        )
        self._draw_rounded_pill(
            painter,
            rect,
            fill=_HUD_BG_STRONG,
            border=_with_alpha(accent_color, 210),
            border_width=1.4,
            radius=14.0,
        )

        # Glowing status dot
        dot_cx = px + 14.0
        dot_cy = py + pill_h * 0.5
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(_with_alpha(dot_color, 72)))
        painter.drawEllipse(QPointF(dot_cx, dot_cy), 6.2, 6.2)
        painter.setBrush(QBrush(dot_color))
        painter.drawEllipse(QPointF(dot_cx, dot_cy), 3.4, 3.4)

        tx = px + 26.0
        rem_w = max(12.0, rect.right() - tx - 10.0)
        if label:
            painter.setFont(lbl_font)
            painter.setPen(accent_color)
            drawn_lbl = fm_lbl.elidedText(label, Qt.TextElideMode.ElideRight, rem_w)
            lw = fm_lbl.horizontalAdvance(drawn_lbl)
            painter.drawText(
                QRectF(tx, py, lw + 2.0, pill_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                drawn_lbl,
            )
            tx += lw
            rem_w = max(0.0, rect.right() - tx - 10.0)

        if detail and rem_w > 12.0:
            full_det = f"{sep_text}{detail}"
            painter.setFont(det_font)
            painter.setPen(_HUD_MUTED)
            drawn_det = fm_det.elidedText(full_det, Qt.TextElideMode.ElideRight, rem_w)
            painter.drawText(
                QRectF(tx, py, rem_w, pill_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                drawn_det,
            )
        return rect

    # -- Draft Mode Renderer --------------------------------------------------

    def _paint_draft(self, painter: QPainter, width: float, height: float) -> None:
        badges = [b for b in (self._frame.get("draft_badges") or []) if isinstance(b, dict)]
        top_reason = ""
        for b in badges:
            if b.get("is_recommended") and str(b.get("reason") or "").strip():
                top_reason = str(b.get("reason") or "").strip()
                break

        raw_banner = self._frame.get("banner")
        banner_to_paint = raw_banner
        if isinstance(raw_banner, dict) and top_reason:
            sub = str(raw_banner.get("subtitle") or "").strip()
            if top_reason.lower() not in sub.lower():
                banner_to_paint = dict(raw_banner)
                banner_to_paint["subtitle"] = f"{sub} · {top_reason}" if sub else top_reason

        banner_bottom = self._paint_banner(painter, width, banner_to_paint)

        if badges:
            geometry_source = str(self._frame.get("geometry_source") or "").strip().lower()
            aspect = width / max(1.0, height)
            fallback_rects = _compute_draft_grid_rects(
                len(badges),
                layout=self._grid_layout,
                aspect_ratio=aspect,
                custom_bounds=self._grid_custom_rect,
            )

            # Pair each badge with its resolved QRectF. When geometry_source is
            # "grid", dynamically project against live window aspect ratio and
            # the active layout preset so resizing or switching 3x5 / 2x7 reflows live.
            resolved: list[tuple[dict[str, Any], QRectF]] = []
            for idx, badge in enumerate(badges):
                qrect: QRectF | None = None
                if geometry_source != "grid":
                    qrect = _norm_rect_to_qrectf(badge.get("rect"), width, height)
                if qrect is None:
                    slot = badge.get("slot_index")
                    grid_idx = int(slot) if isinstance(slot, int) and 0 <= slot < len(fallback_rects) else idx
                    if 0 <= grid_idx < len(fallback_rects):
                        qrect = _norm_rect_to_qrectf(fallback_rects[grid_idx], width, height)
                if qrect is not None:
                    resolved.append((badge, qrect))

            recommended_count = sum(1 for b, _ in resolved if b.get("is_recommended"))
            pick_two_dual = recommended_count >= 2 or any(
                bool(b.get("is_recommended")) and "2" in str(b.get("pick_badge") or "") for b, _ in resolved
            )
            self._active_draft_spotlight = bool(self._frame.get("draft_spotlight", False)) and (
                recommended_count > 0
            )
            try:
                # Paint normal cards first, then recommended cards on top so gold/cyan rings shine cleanly.
                ordered = sorted(resolved, key=lambda pair: 1 if pair[0].get("is_recommended") else 0)
                rec_seen = 0
                for badge, card_rect in ordered:
                    is_rec = bool(badge.get("is_recommended"))
                    if is_rec:
                        rec_seen += 1
                    self._paint_draft_card(
                        painter,
                        badge,
                        card_rect,
                        banner_bottom=banner_bottom,
                        pick_two_dual=pick_two_dual,
                        rec_ordinal=rec_seen if is_rec else 0,
                    )
            finally:
                self._active_draft_spotlight = False

        # Compact bottom-left Pool Pulse HUD (clear of 3x5 pack grid and right Deck pane)
        pool_pulse = self._frame.get("draft_pool_pulse")
        if isinstance(pool_pulse, dict) and pool_pulse:
            self._paint_draft_pool_pulse(painter, width, height, pool_pulse)

    def _paint_draft_card(
        self,
        painter: QPainter,
        badge: dict[str, Any],
        card_rect: QRectF,
        *,
        banner_bottom: float,
        pick_two_dual: bool,
        rec_ordinal: int,
    ) -> None:
        is_rec = bool(badge.get("is_recommended"))
        rank = _safe_int(badge.get("rank"), 0)
        lane_fit = str(badge.get("lane_fit") or "open").strip().lower()
        grade = str(badge.get("grade") or "").strip().upper()
        pick_badge_raw = str(badge.get("pick_badge") or "").strip().upper()
        reason = str(badge.get("reason") or "").strip()
        synergy_tag = str(badge.get("synergy_tag") or "").strip()
        likely_wheels = bool(badge.get("likely_wheels", False))
        spotlight_dim = self._active_draft_spotlight and not is_rec

        if spotlight_dim:
            scrim_path = QPainterPath()
            scrim_path.addRoundedRect(card_rect, 8.0, 8.0)
            painter.fillPath(scrim_path, QBrush(_col(6, 10, 16, 115)))

        painter.save()
        if spotlight_dim:
            painter.setOpacity(painter.opacity() * 0.72)

        # 1. Best Pick / PickTwoDual glow ring + crown badge
        ring_color = _ACCENT_GOLD
        if is_rec:
            is_pick2 = "2" in pick_badge_raw or (
                pick_two_dual and rec_ordinal == 2 and "1" not in pick_badge_raw
            )
            ring_color = _ACCENT_CYAN if is_pick2 else _ACCENT_GOLD
            ring_deep = _col(28, 166, 198, 255) if is_pick2 else _ACCENT_GOLD_DEEP
            self._draw_card_glow(
                painter,
                card_rect,
                ring_color,
                inner_width=2.8 if self._active_draft_spotlight else 2.5,
                radius=8.5,
                fill_tint=22 if self._active_draft_spotlight else 18,
            )

            if is_pick2:
                crown_text = "★ PICK 2"
            elif pick_two_dual or "1" in pick_badge_raw:
                crown_text = "★ PICK 1"
            elif pick_badge_raw:
                crown_text = f"★ {pick_badge_raw}"
            else:
                crown_text = "★ BEST PICK"

            crown_font = _hud_font("caption", bold=True)
            fm_crown = QFontMetricsF(crown_font)
            crown_w = min(card_rect.width() + 12.0, max(82.0, fm_crown.horizontalAdvance(crown_text) + 18.0))
            crown_h = 20.0
            crown_x = card_rect.center().x() - crown_w * 0.5
            crown_y = max(banner_bottom + 4.0, card_rect.top() - crown_h - 3.0)
            crown_rect = QRectF(crown_x, crown_y, crown_w, crown_h)

            grad = QLinearGradient(crown_rect.topLeft(), crown_rect.bottomLeft())
            grad.setColorAt(0.0, ring_color)
            grad.setColorAt(1.0, ring_deep)
            cpath = QPainterPath()
            cpath.addRoundedRect(crown_rect, 6.0, 6.0)
            painter.fillPath(cpath, QBrush(grad))
            painter.setPen(QPen(_HUD_DARK_INK, 1.0))
            painter.drawPath(cpath)
            painter.setFont(crown_font)
            painter.setPen(_HUD_DARK_INK)
            painter.drawText(crown_rect, Qt.AlignmentFlag.AlignCenter, crown_text)
        elif rank == 2 and not pick_two_dual:
            # Subtle #2 runner-up accent + mini pill
            runner_border = _with_alpha(_ACCENT_CYAN, 170)
            painter.setPen(QPen(runner_border, 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(card_rect, 7.5, 7.5)
            r_rect = QRectF(
                card_rect.right() - 32.0,
                max(banner_bottom + 4.0, card_rect.top() - 19.0),
                30.0,
                17.0,
            )
            self._draw_rounded_pill(
                painter, r_rect, fill=_ACCENT_CYAN_BG, border=_ACCENT_CYAN, border_width=1.1, radius=5.0
            )
            painter.setFont(_hud_font("caption", bold=True))
            painter.setPen(_ACCENT_CYAN)
            painter.drawText(r_rect, Qt.AlignmentFlag.AlignCenter, "#2")

        # 2. Compact top-edge badge pill tucked over card title bar (~24 px tall)
        pill_h = 24.0
        inset = min(5.0, card_rect.width() * 0.04)
        pill_rect = QRectF(
            card_rect.left() + inset,
            card_rect.top() + 4.0,
            max(48.0, card_rect.width() - inset * 2.0),
            pill_h,
        )
        muted_off = lane_fit == "off_color" and not is_rec
        pill_fill = _col(14, 18, 25, 206) if muted_off else _HUD_BG
        chip_fill, chip_border, chip_text = _grade_colors(grade)
        pill_border = (
            _with_alpha(ring_color, 215)
            if is_rec
            else (_col(66, 74, 88, 170) if muted_off else _with_alpha(chip_border, 165))
        )
        self._draw_rounded_pill(
            painter, pill_rect, fill=pill_fill, border=pill_border, border_width=1.2, radius=6.0
        )

        # Left grade chip
        grade_text = grade or "—"
        grade_font = _hud_font("caption", bold=True)
        fm_grade = QFontMetricsF(grade_font)
        chip_w = max(28.0, min(38.0, fm_grade.horizontalAdvance(grade_text) + 12.0))
        chip_rect = QRectF(pill_rect.left() + 3.0, pill_rect.top() + 3.0, chip_w, pill_h - 6.0)
        self._draw_rounded_pill(
            painter,
            chip_rect,
            fill=_with_alpha(chip_fill, 195 if muted_off else 248),
            border=_with_alpha(chip_border, 160 if muted_off else 240),
            border_width=1.0,
            radius=4.5,
        )
        painter.setFont(grade_font)
        painter.setPen(_with_alpha(chip_text, 195 if muted_off else 255))
        painter.drawText(chip_rect, Qt.AlignmentFlag.AlignCenter, grade_text)

        # Far-right lane fit dot
        dot_d = 7.5
        dot_cx = pill_rect.right() - 8.5
        dot_cy = pill_rect.center().y()
        dot_rect = QRectF(dot_cx - dot_d * 0.5, dot_cy - dot_d * 0.5, dot_d, dot_d)
        if lane_fit == "on_color":
            painter.setBrush(QBrush(_LANE_ON_COLOR))
            painter.setPen(QPen(_HUD_DARK_INK, 0.9))
            painter.drawEllipse(dot_rect)
        elif lane_fit == "splash":
            painter.setBrush(QBrush(_LANE_SPLASH))
            painter.setPen(QPen(_HUD_DARK_INK, 0.9))
            painter.drawEllipse(dot_rect)
        elif lane_fit == "off_color":
            painter.setBrush(QBrush(_LANE_OFF_COLOR))
            painter.setPen(QPen(_HUD_DARK_INK, 0.9))
            painter.drawEllipse(dot_rect)
        else:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(_LANE_OPEN, 1.3))
            painter.drawEllipse(dot_rect)

        # Middle-right GIH WR%
        wr_str = _format_wr_pct(badge.get("gih_wr")) or "—"
        wr_rect = QRectF(
            chip_rect.right() + 4.0,
            pill_rect.top(),
            max(16.0, (dot_rect.left() - 5.0) - (chip_rect.right() + 4.0)),
            pill_h,
        )
        wr_font = _hud_font("caption", bold=True)
        fm_wr = QFontMetricsF(wr_font)
        painter.setFont(wr_font)
        painter.setPen(_HUD_MUTED if muted_off else _HUD_TEXT)
        painter.drawText(
            wr_rect,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            fm_wr.elidedText(wr_str, Qt.TextElideMode.ElideRight, wr_rect.width()),
        )

        # 3. Optional detailed secondary sub-row (ALSA, IWD, role_tag)
        next_y = pill_rect.bottom() + 3.0
        if self._draft_detail == "detailed":
            parts: list[str] = []
            alsa = badge.get("alsa")
            if alsa is not None:
                with contextlib.suppress(TypeError, ValueError):
                    if math.isfinite(float(alsa)):
                        parts.append(f"ALSA {float(alsa):.1f}")
            iwd = badge.get("iwd")
            if iwd is not None:
                with contextlib.suppress(TypeError, ValueError):
                    iwd_f = float(iwd)
                    if math.isfinite(iwd_f):
                        iwd_pp = iwd_f * 100.0 if abs(iwd_f) <= 1.0 else iwd_f
                        parts.append(f"IWD {iwd_pp:+.1f}")
            role_tag = str(badge.get("role_tag") or "").strip()
            if role_tag:
                parts.append(role_tag)
            if parts:
                sub_rect = QRectF(pill_rect.left(), next_y, pill_rect.width(), 18.0)
                self._draw_rounded_pill(
                    painter,
                    sub_rect,
                    fill=_HUD_BG_SUBTLE,
                    border=_col(58, 70, 88, 175),
                    border_width=0.9,
                    radius=4.5,
                )
                sub_font = _hud_font("caption", bold=False)
                fm_sub = QFontMetricsF(sub_font)
                text_area = sub_rect.adjusted(5.0, 0.0, -5.0, 0.0)
                joined = " · ".join(parts)
                painter.setFont(sub_font)
                painter.setPen(_HUD_MUTED)
                painter.drawText(
                    text_area,
                    Qt.AlignmentFlag.AlignCenter,
                    fm_sub.elidedText(joined, Qt.TextElideMode.ElideRight, text_area.width()),
                )
                next_y = sub_rect.bottom() + 3.0

        # 4. Compact 1-line rationale chip right under top pill on recommended pick(s)
        #    (stays in upper rim so card rules text in the lower half stays readable)
        if is_rec and reason and (rec_ordinal == 1 or self._active_draft_spotlight):
            if next_y + 18.0 <= card_rect.top() + card_rect.height() * 0.48:
                rat_rect = QRectF(pill_rect.left(), next_y, pill_rect.width(), 18.0)
                self._draw_rounded_pill(
                    painter,
                    rat_rect,
                    fill=_HUD_BG_STRONG,
                    border=_with_alpha(ring_color, 195),
                    border_width=1.0,
                    radius=4.5,
                )
                rat_font = _hud_font("caption", bold=False)
                fm_rat = QFontMetricsF(rat_font)
                painter.setFont(rat_font)
                painter.setPen(_col(252, 238, 192, 255) if ring_color == _ACCENT_GOLD else _HUD_TEXT)
                painter.drawText(
                    rat_rect.adjusted(5.0, 0.0, -5.0, 0.0),
                    Qt.AlignmentFlag.AlignCenter,
                    fm_rat.elidedText(reason, Qt.TextElideMode.ElideRight, rat_rect.width() - 10.0),
                )

        # 5. Bottom-edge Synergy & Wheel micro-chips (keeps card artwork clean)
        if synergy_tag or likely_wheels:
            micro_font = _hud_font("caption", bold=True)
            fm_micro = QFontMetricsF(micro_font)
            chip_h = 17.0
            gap = 4.0
            inner_x = card_rect.left() + inset
            inner_w = max(48.0, card_rect.width() - inset * 2.0)
            bottom_y = card_rect.bottom() - chip_h - 4.0

            syn_txt = f"⚡ {synergy_tag}" if synergy_tag else ""
            whl_txt = "↻ Wheels" if likely_wheels else ""
            syn_w = (fm_micro.horizontalAdvance(syn_txt) + 12.0) if syn_txt else 0.0
            whl_w = (fm_micro.horizontalAdvance(whl_txt) + 12.0) if whl_txt else 0.0

            def _paint_micro(rect: QRectF, text: str, fill: QColor, border: QColor, ink: QColor) -> None:
                self._draw_rounded_pill(painter, rect, fill=fill, border=border, border_width=0.9, radius=4.5)
                painter.setFont(micro_font)
                painter.setPen(ink)
                painter.drawText(
                    rect.adjusted(4.0, 0.0, -4.0, 0.0),
                    Qt.AlignmentFlag.AlignCenter,
                    fm_micro.elidedText(text, Qt.TextElideMode.ElideRight, max(8.0, rect.width() - 8.0)),
                )

            if syn_txt and whl_txt:
                if syn_w + gap + whl_w <= inner_w:
                    syn_rect = QRectF(inner_x, bottom_y, syn_w, chip_h)
                    whl_rect = QRectF(inner_x + inner_w - whl_w, bottom_y, whl_w, chip_h)
                else:
                    # Stack cleanly on narrow cards without overlapping
                    whl_clamped = min(inner_w, whl_w)
                    syn_clamped = min(inner_w, syn_w)
                    whl_rect = QRectF(inner_x + inner_w - whl_clamped, bottom_y, whl_clamped, chip_h)
                    syn_rect = QRectF(inner_x, bottom_y - chip_h - 3.0, syn_clamped, chip_h)
                _paint_micro(
                    syn_rect,
                    syn_txt,
                    _col(16, 38, 52, 236),
                    _with_alpha(_ACCENT_CYAN, 200),
                    _col(176, 240, 255, 255),
                )
                _paint_micro(
                    whl_rect,
                    whl_txt,
                    _col(16, 44, 34, 236),
                    _with_alpha(_ACCENT_GREEN, 195),
                    _col(162, 244, 204, 255),
                )
            elif syn_txt:
                sw = min(inner_w, syn_w)
                _paint_micro(
                    QRectF(inner_x, bottom_y, sw, chip_h),
                    syn_txt,
                    _col(16, 38, 52, 236),
                    _with_alpha(_ACCENT_CYAN, 200),
                    _col(176, 240, 255, 255),
                )
            elif whl_txt:
                ww = min(inner_w, whl_w)
                _paint_micro(
                    QRectF(inner_x + inner_w - ww, bottom_y, ww, chip_h),
                    whl_txt,
                    _col(16, 44, 34, 236),
                    _with_alpha(_ACCENT_GREEN, 195),
                    _col(162, 244, 204, 255),
                )

        painter.restore()

    def _paint_draft_pool_pulse(
        self,
        painter: QPainter,
        width: float,
        height: float,
        pulse: dict[str, Any],
    ) -> QRectF:
        """Render the compact bottom-left Draft Pool Pulse HUD."""
        lane = str(pulse.get("lane") or "").strip().upper() or "OPEN"
        creatures = max(0, _safe_int(pulse.get("creatures"), 0))
        spells = max(0, _safe_int(pulse.get("spells"), 0))
        lands = max(0, _safe_int(pulse.get("lands"), 0))
        total_picked = max(0, _safe_int(pulse.get("total_picked"), creatures + spells + lands))
        raw_curve = pulse.get("curve") or []
        curve: list[tuple[str, int]] = []
        for item in raw_curve:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                curve.append((str(item[0]).strip(), max(0, _safe_int(item[1], 0))))
        if not curve:
            curve = [("1", 0), ("2", 0), ("3", 0), ("4", 0), ("5+", 0)]
        needs = [str(n).strip() for n in (pulse.get("needs") or []) if str(n).strip()]

        panel_w = min(214.0, max(186.0, width * 0.135))
        has_needs = bool(needs)
        panel_h = 114.0 if has_needs else 92.0
        px = 14.0
        py = max(14.0, height - panel_h - 14.0)
        rect = QRectF(px, py, panel_w, panel_h)

        self._draw_rounded_pill(
            painter,
            rect.adjusted(-1.5, -1.5, 1.5, 2.5),
            fill=_col(4, 6, 10, 128),
            border=None,
            radius=11.0,
        )
        self._draw_rounded_pill(
            painter,
            rect,
            fill=_HUD_BG_STRONG,
            border=_with_alpha(_ACCENT_GOLD, 165),
            border_width=1.2,
            radius=9.5,
        )

        bold_font = _hud_font("caption", bold=True)
        sub_font = _hud_font("caption", bold=False)
        fm_bold = QFontMetricsF(bold_font)
        fm_sub = QFontMetricsF(sub_font)

        # Row 1: Lane badge + Cr/Sp split
        lane_w = max(36.0, min(68.0, fm_bold.horizontalAdvance(lane) + 14.0))
        lane_rect = QRectF(px + 10.0, py + 8.0, lane_w, 20.0)
        self._draw_rounded_pill(
            painter,
            lane_rect,
            fill=_ACCENT_GOLD_BG,
            border=_ACCENT_GOLD,
            border_width=1.0,
            radius=5.0,
        )
        painter.setFont(bold_font)
        painter.setPen(_ACCENT_GOLD)
        painter.drawText(lane_rect, Qt.AlignmentFlag.AlignCenter, lane)

        split_txt = f"{creatures} Cr / {spells} Sp"
        if lands > 0:
            split_txt = f"{split_txt} / {lands}L"
        elif total_picked > 0 and creatures == 0 and spells == 0:
            split_txt = f"{total_picked} picked"
        split_rect = QRectF(lane_rect.right() + 6.0, py + 8.0, rect.right() - lane_rect.right() - 16.0, 20.0)
        painter.setFont(bold_font)
        painter.setPen(_HUD_TEXT)
        painter.drawText(
            split_rect,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            fm_bold.elidedText(split_txt, Qt.TextElideMode.ElideRight, split_rect.width()),
        )

        # Divider
        div_y = py + 33.0
        painter.setPen(QPen(_HUD_DIVIDER, 1.0))
        painter.drawLine(QPointF(px + 10.0, div_y), QPointF(rect.right() - 10.0, div_y))

        # Row 2: Proportional mini mana-curve bars with counts
        buckets = curve[:6]
        n_cols = max(1, len(buckets))
        chart_x = px + 12.0
        chart_w = panel_w - 24.0
        col_gap = 6.0
        bar_w = max(12.0, (chart_w - col_gap * max(0, n_cols - 1)) / n_cols)
        max_cnt = max([cnt for _, cnt in buckets] + [1])

        count_y = div_y + 3.0
        bar_top = count_y + 13.0
        bar_max_h = 22.0
        bar_bottom = bar_top + bar_max_h
        lbl_y = bar_bottom + 2.0

        for idx, (bucket, cnt) in enumerate(buckets):
            bx = chart_x + idx * (bar_w + col_gap)
            # Count label above bar
            painter.setFont(bold_font if cnt > 0 else sub_font)
            painter.setPen(_HUD_TEXT if cnt > 0 else _col(112, 124, 142, 200))
            painter.drawText(
                QRectF(bx, count_y, bar_w, 13.0),
                Qt.AlignmentFlag.AlignCenter,
                str(cnt),
            )
            # Track backdrop
            track_rect = QRectF(bx + 2.0, bar_top, max(6.0, bar_w - 4.0), bar_max_h)
            self._draw_rounded_pill(painter, track_rect, fill=_col(28, 36, 48, 190), border=None, radius=3.0)
            # Proportional fill bar
            if cnt > 0:
                fill_h = max(4.0, bar_max_h * (cnt / float(max_cnt)))
                fill_rect = QRectF(track_rect.left(), bar_bottom - fill_h, track_rect.width(), fill_h)
                bar_col = _ACCENT_GOLD if bucket in ("2", "3") else _ACCENT_CYAN
                self._draw_rounded_pill(painter, fill_rect, fill=bar_col, border=None, radius=3.0)
            # Bucket axis label
            painter.setFont(sub_font)
            painter.setPen(_HUD_MUTED)
            painter.drawText(
                QRectF(bx, lbl_y, bar_w, 13.0),
                Qt.AlignmentFlag.AlignCenter,
                bucket,
            )

        # Row 3: Needs footer
        if has_needs:
            need_y = lbl_y + 16.0
            prefix = "Need: "
            prefix_w = fm_bold.horizontalAdvance(prefix)
            painter.setFont(bold_font)
            painter.setPen(_ACCENT_AMBER)
            painter.drawText(
                QRectF(px + 10.0, need_y, prefix_w + 2.0, 17.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                prefix,
            )
            needs_str = ", ".join(needs)
            rem_w = max(20.0, rect.right() - (px + 10.0 + prefix_w) - 10.0)
            painter.setFont(sub_font)
            painter.setPen(_HUD_TEXT)
            painter.drawText(
                QRectF(px + 10.0 + prefix_w, need_y, rem_w, 17.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm_sub.elidedText(needs_str, Qt.TextElideMode.ElideRight, rem_w),
            )

        return rect

    # -- Match Play Mode Renderer ---------------------------------------------

    _CALLOUT_FACE_TARGETS: frozenset[str] = frozenset(
        {"opp", "opponent", "you", "face", "self", "opponent_face", "local_face"}
    )

    @staticmethod
    def _should_show_match_callout_strip(
        geometry_source: str,
        highlights: list[dict[str, Any]],
        callouts: list[dict[str, Any]],
    ) -> bool:
        """Show the top Board Callout Strip only when card rects are unavailable or off-board."""
        if not callouts:
            return False
        if geometry_source != "bridge" or not highlights:
            return True

        positioned_names: set[str] = set()
        positioned_ids: set[int] = set()
        for hl in highlights:
            if _rect_obj_to_dict(hl.get("rect")) is None:
                return True
            inst = _safe_int(hl.get("instance_id"), 0)
            if inst > 0:
                positioned_ids.add(inst)
            name = str(hl.get("name") or "").strip().lower()
            if name:
                positioned_names.add(name)

        def _is_positioned_name(name: str) -> bool:
            return name in positioned_names or any(pn.startswith(f"{name},") for pn in positioned_names)

        for item in callouts:
            cid = _safe_int(item.get("instance_id"), 0)
            card_name = str(item.get("card") or "").strip().lower()
            card_positioned = (cid > 0 and cid in positioned_ids) or (
                bool(card_name) and _is_positioned_name(card_name)
            )
            if not card_positioned:
                return True
            target_name = str(item.get("target") or "").strip().lower()
            if (
                target_name
                and target_name not in VisualOverlayWindow._CALLOUT_FACE_TARGETS
                and not _is_positioned_name(target_name)
            ):
                return True
        return False

    @staticmethod
    def _measure_match_highlight_pill(hl: dict[str, Any]) -> tuple[float, float, float, float]:
        """Return ``(pill_w, pill_h, step_w, auto_w)`` for a match highlight action pill."""
        role = str(hl.get("role") or "play").strip().lower()
        label = str(hl.get("label") or role).strip().upper()
        is_auto = str(hl.get("source") or "coach").strip().lower() == "auto"
        step_index = max(0, _safe_int(hl.get("step_index"), 0))

        lbl_font = _hud_font("caption", bold=True)
        fm = QFontMetricsF(lbl_font)
        label_w = fm.horizontalAdvance(label)
        step_w = max(17.0, fm.horizontalAdvance(str(step_index)) + 9.0) if step_index > 0 else 0.0
        auto_w = (fm.horizontalAdvance("AUTO") + 9.0) if is_auto else 0.0
        extra_step = (step_w + 8.0) if step_index > 0 else 0.0
        extra_auto = (auto_w + 6.0) if is_auto else 0.0
        pill_w = max(54.0, label_w + 18.0 + extra_step + extra_auto)
        pill_h = 22.0
        return (pill_w, pill_h, step_w, auto_w)

    @staticmethod
    def _layout_hand_pills(
        specs: list[dict[str, float]],
        *,
        viewport_w: float,
        min_y: float,
        min_gap: float = 6.0,
    ) -> list[QRectF]:
        """De-overlap positioned hand-card pills cleanly above Arena's hand arc."""
        if not specs:
            return []
        margin = 6.0
        max_right = max(margin + 20.0, viewport_w - margin)
        order = sorted(range(len(specs)), key=lambda i: (specs[i]["center_x"], specs[i]["y"]))

        placed: list[QRectF] = [QRectF() for _ in specs]
        for idx in order:
            spec = specs[idx]
            w = spec["w"]
            h = spec["h"]
            x = max(margin, min(max_right - w, spec["center_x"] - w * 0.5))
            y = max(min_y, spec["y"])
            placed[idx] = QRectF(x, y, w, h)

        # Pass 1: sweep left-to-right pushing overlapping pills right, then recenter
        # pushed clusters toward their original midpoint so hand pills stay balanced.
        pushed = False
        orig_mid = (placed[order[0]].left() + placed[order[-1]].right()) * 0.5
        for pos in range(1, len(order)):
            prev_r = placed[order[pos - 1]]
            curr_i = order[pos]
            curr_r = placed[curr_i]
            if curr_r.left() < prev_r.right() + min_gap:
                placed[curr_i] = QRectF(
                    prev_r.right() + min_gap, curr_r.top(), curr_r.width(), curr_r.height()
                )
                pushed = True

        if pushed and len(order) > 1:
            new_mid = (placed[order[0]].left() + placed[order[-1]].right()) * 0.5
            shift = new_mid - orig_mid
            if shift > 0.5:
                max_left_shift = max(0.0, placed[order[0]].left() - margin)
                actual_shift = min(shift, max_left_shift)
                if actual_shift > 0.5:
                    for idx in order:
                        r = placed[idx]
                        placed[idx] = QRectF(r.left() - actual_shift, r.top(), r.width(), r.height())

        # Pass 2: if right edge overflowed viewport, pull back right-to-left
        last_i = order[-1]
        if placed[last_i].right() > max_right:
            r_last = placed[last_i]
            placed[last_i] = QRectF(
                max(margin, max_right - r_last.width()), r_last.top(), r_last.width(), r_last.height()
            )
            for pos in range(len(order) - 2, -1, -1):
                curr_i = order[pos]
                next_r = placed[order[pos + 1]]
                curr_r = placed[curr_i]
                if curr_r.right() + min_gap > next_r.left():
                    new_x = max(margin, next_r.left() - min_gap - curr_r.width())
                    placed[curr_i] = QRectF(new_x, curr_r.top(), curr_r.width(), curr_r.height())

        # Pass 3: vertical stagger fallback if still tight horizontally
        settled: list[QRectF] = []
        for idx in order:
            rect = QRectF(placed[idx])
            attempts = 0
            while attempts < 4 and any(
                rect.intersects(other.adjusted(-2.0, -1.0, 2.0, 1.0)) for other in settled
            ):
                next_y = max(min_y, rect.top() - rect.height() - 5.0)
                if abs(next_y - rect.top()) < 0.5:
                    break
                rect.moveTop(next_y)
                attempts += 1
            placed[idx] = rect
            settled.append(rect)

        return placed

    def _paint_match(self, painter: QPainter, width: float, height: float) -> None:
        callouts = [c for c in (self._frame.get("match_callouts") or []) if isinstance(c, dict)]
        highlights = [h for h in (self._frame.get("match_highlights") or []) if isinstance(h, dict)]
        arrows = [a for a in (self._frame.get("match_arrows") or []) if isinstance(a, dict)]
        geometry_source = str(self._frame.get("geometry_source") or "callout").strip().lower()
        cue_opacity = _clamp_cue_opacity(self._frame.get("cue_opacity", 1.0))

        eff_banner = self._effective_match_banner()
        banner_is_play = (
            isinstance(eff_banner, dict)
            and str(eff_banner.get("kind") or "").strip().lower() == "play"
            and str(eff_banner.get("accent") or "").strip().lower() not in ("amber", "crimson")
        )
        if banner_is_play:
            if cue_opacity > 0.0:
                painter.save()
                painter.setOpacity(painter.opacity() * cue_opacity)
                banner_bottom = self._paint_banner(painter, width, eff_banner)
                painter.restore()
            else:
                banner_bottom = 10.0
        else:
            banner_bottom = self._paint_banner(painter, width, eff_banner)

        danger_chip = self._frame.get("danger_chip")
        has_danger = isinstance(danger_chip, dict) and bool(
            str(danger_chip.get("label") or "").strip() or str(danger_chip.get("detail") or "").strip()
        )
        decision_chip = self._frame.get("decision_chip")
        has_decision = isinstance(decision_chip, dict) and bool(
            str(decision_chip.get("label") or "").strip() or str(decision_chip.get("detail") or "").strip()
        )
        decision_placement = (
            str(decision_chip.get("placement") or "top_center").strip().lower()
            if isinstance(decision_chip, dict)
            else "top_center"
        )

        show_callouts = self._should_show_match_callout_strip(geometry_source, highlights, callouts)

        callout_bottom = banner_bottom
        if show_callouts and cue_opacity > 0.0:
            painter.save()
            painter.setOpacity(painter.opacity() * cue_opacity)
            callout_bottom = self._paint_match_callout_strip(painter, width, banner_bottom + 6.0, callouts)
            painter.restore()

        # Reserve top-center vertical band for danger_chip / top_center decision_chip
        top_chips_y = callout_bottom + 8.0
        pills_min_y = callout_bottom + 4.0
        if has_danger:
            pills_min_y += 40.0
        if has_decision and decision_placement != "bottom_right":
            pills_min_y += 40.0

        if cue_opacity > 0.0 and (highlights or arrows):
            aspect = width / max(1.0, height)
            rect_by_instance: dict[int, QRectF] = {}
            card_pills: list[tuple[dict[str, Any], QRectF]] = []
            hand_fallbacks: list[tuple[dict[str, Any], QRectF]] = []

            painter.save()
            painter.setOpacity(painter.opacity() * cue_opacity)
            try:
                # Layer 1: Card glow outlines so arrows sweep cleanly over borders
                for hl in highlights:
                    inst = _safe_int(hl.get("instance_id"), 0)
                    qrect = _norm_rect_to_qrectf(hl.get("rect"), width, height)
                    if qrect is not None:
                        if inst > 0:
                            rect_by_instance[inst] = qrect
                        stroke, _fill = _role_colors(str(hl.get("role") or "play"))
                        is_auto = str(hl.get("source") or "coach").strip().lower() == "auto"
                        is_active = bool(hl.get("is_active_step", True))
                        if not is_active:
                            painter.save()
                            painter.setOpacity(painter.opacity() * 0.50)
                            self._draw_card_glow(
                                painter, qrect, stroke, inner_width=1.3, radius=8.5, fill_tint=8, soft=True
                            )
                            painter.restore()
                        elif is_auto:
                            self._draw_card_glow(
                                painter, qrect, stroke, inner_width=1.4, radius=8.5, fill_tint=8, soft=True
                            )
                        else:
                            self._draw_card_glow(
                                painter, qrect, stroke, inner_width=1.8, radius=8.5, fill_tint=18, soft=False
                            )
                        card_pills.append((hl, qrect))
                    else:
                        hand_idx = hl.get("hand_index")
                        hand_total = hl.get("hand_total")
                        total_int = _safe_int(hand_total, 0)
                        # Log-only hand order is objectInstanceIds draw order, not Arena's
                        # visual left-to-right hand order. Only place an estimated bottom
                        # hand-slot bar when the hand has 1 card (unambiguous) or the user
                        # explicitly opted in; otherwise rely on the top Board Callout Strip.
                        if (
                            hand_idx is not None
                            and total_int > 0
                            and (total_int == 1 or self._guessed_hand_slots)
                        ):
                            slot_rect = _norm_rect_to_qrectf(
                                _compute_hand_slot_rect(int(hand_idx), total_int, aspect_ratio=aspect),
                                width,
                                height,
                            )
                            if slot_rect is not None:
                                if inst > 0:
                                    rect_by_instance[inst] = slot_rect
                                hand_fallbacks.append((hl, slot_rect))

                # Layer 2: Curved Bezier arrows with dark halos & midpoint chips
                used_label_rects: list[QRectF] = []
                for idx, arrow in enumerate(arrows):
                    self._paint_match_arrow(
                        painter,
                        arrow,
                        width=width,
                        height=height,
                        rect_by_instance=rect_by_instance,
                        arrow_index=idx,
                        used_label_rects=used_label_rects,
                    )

                # Pre-layout positioned hand-zone pills so they lift cleanly above hand
                # card headers and never overlap one another.
                hand_entries: list[tuple[dict[str, Any], QRectF]] = [
                    (hl, qrect)
                    for hl, qrect in card_pills
                    if str(hl.get("zone") or "").strip().lower() == "hand"
                ]
                self._hand_pill_rects = {}
                if hand_entries:
                    specs: list[dict[str, float]] = []
                    for hl, qrect in hand_entries:
                        pw, ph, _sw, _aw = self._measure_match_highlight_pill(hl)
                        specs.append(
                            {
                                "center_x": qrect.center().x(),
                                "w": pw,
                                "h": ph,
                                "y": max(pills_min_y, qrect.top() - ph - 6.0),
                            }
                        )
                    laid_out = self._layout_hand_pills(specs, viewport_w=width, min_y=pills_min_y)
                    for (hl, _qrect), prect in zip(hand_entries, laid_out, strict=False):
                        self._hand_pill_rects[id(hl)] = prect

                # Layer 3: Crisp card action pills & hand-slot indicators on top
                try:
                    for hl, qrect in card_pills:
                        self._paint_match_highlight_pill(
                            painter, hl, qrect, min_y=pills_min_y, viewport_w=width
                        )
                finally:
                    self._hand_pill_rects = {}

                for hl, slot_rect in hand_fallbacks:
                    self._paint_hand_slot_indicator(painter, hl, slot_rect, viewport_w=width)
            finally:
                painter.restore()

        # Layer 4: Explicit danger & non-card decision chips at crisp 100% cue opacity
        next_top_y = top_chips_y
        if has_danger and isinstance(danger_chip, dict):
            danger_rect = self._paint_danger_chip(painter, width, next_top_y, danger_chip)
            if danger_rect is not None:
                next_top_y = danger_rect.bottom() + 8.0
        if has_decision and isinstance(decision_chip, dict):
            self._paint_decision_chip(
                painter,
                width=width,
                height=height,
                top_y=next_top_y,
                chip=decision_chip,
            )

    def _paint_danger_chip(
        self,
        painter: QPainter,
        width: float,
        top_y: float,
        chip: dict[str, Any],
    ) -> QRectF | None:
        """Render a high-contrast crimson crackback/lethal danger warning pill."""
        raw_label = str(chip.get("label") or "").strip()
        detail = str(chip.get("detail") or "").strip()
        if not raw_label and not detail:
            return None

        label = raw_label if (not raw_label or raw_label.startswith("⚠")) else f"⚠ {raw_label}"
        lbl_font = _hud_font("caption", bold=True)
        det_font = _hud_font("caption", bold=False)
        fm_lbl = QFontMetricsF(lbl_font)
        fm_det = QFontMetricsF(det_font)

        sep = " — " if (label and detail) else ""
        total_txt_w = (
            fm_lbl.horizontalAdvance(label)
            + (fm_det.horizontalAdvance(sep) if sep else 0.0)
            + (fm_det.horizontalAdvance(detail) if detail else 0.0)
        )
        max_w = min(width * 0.72, 760.0)
        pill_w = max(210.0, min(max_w, total_txt_w + 38.0))
        pill_h = 30.0
        px = (width - pill_w) * 0.5
        rect = QRectF(px, top_y, pill_w, pill_h)

        self._draw_rounded_pill(
            painter,
            rect.adjusted(-1.5, -1.5, 1.5, 2.5),
            fill=_with_alpha(_ACCENT_CRIMSON, 48),
            border=None,
            radius=9.5,
        )
        self._draw_rounded_pill(
            painter,
            rect,
            fill=_col(52, 14, 20, 244),
            border=_ACCENT_CRIMSON,
            border_width=1.9,
            radius=8.5,
        )
        stripe = QRectF(px + 2.0, top_y + 4.0, 4.5, pill_h - 8.0)
        self._draw_rounded_pill(painter, stripe, fill=_ACCENT_CRIMSON, border=None, radius=2.0)

        tx = px + 14.0
        rem_w = max(24.0, rect.right() - tx - 12.0)
        if label:
            painter.setFont(lbl_font)
            painter.setPen(_col(255, 214, 216, 255))
            drawn_lbl = fm_lbl.elidedText(label, Qt.TextElideMode.ElideRight, rem_w)
            lw = fm_lbl.horizontalAdvance(drawn_lbl)
            painter.drawText(
                QRectF(tx, top_y, lw + 2.0, pill_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                drawn_lbl,
            )
            tx += lw
            rem_w = max(0.0, rect.right() - tx - 12.0)
        if detail and rem_w > 12.0:
            painter.setFont(det_font)
            painter.setPen(_col(252, 232, 234, 245))
            drawn_det = fm_det.elidedText(f"{sep}{detail}", Qt.TextElideMode.ElideRight, rem_w)
            painter.drawText(
                QRectF(tx, top_y, rem_w, pill_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                drawn_det,
            )
        return rect

    def _paint_decision_chip(
        self,
        painter: QPainter,
        *,
        width: float,
        height: float,
        top_y: float,
        chip: dict[str, Any],
    ) -> QRectF | None:
        """Render an explicit non-card decision chip (Pass, Mulligan, Modal, Land Entry)."""
        label = str(chip.get("label") or "").strip()
        detail = str(chip.get("detail") or "").strip()
        if not label and not detail:
            return None

        kind = str(chip.get("kind") or "decision").strip().lower()
        default_accent = {
            "pass": "cyan",
            "mulligan": "gold",
            "modal": "cyan",
            "land_entry": "amber",
            "warning": "crimson",
        }.get(kind, "gold")
        accent_key = str(chip.get("accent") or default_accent).strip().lower()
        accent, accent_bg = _ACCENT_PAIRS.get(accent_key, (_ACCENT_GOLD, _ACCENT_GOLD_BG))
        placement = str(chip.get("placement") or "top_center").strip().lower()

        lbl_font = _hud_font("caption", bold=True)
        det_font = _hud_font("caption", bold=False)
        fm_lbl = QFontMetricsF(lbl_font)
        fm_det = QFontMetricsF(det_font)

        sep = " · " if (label and detail) else ""
        content_w = (
            fm_lbl.horizontalAdvance(label)
            + (fm_det.horizontalAdvance(sep) if sep else 0.0)
            + (fm_det.horizontalAdvance(detail) if detail else 0.0)
        )
        max_w = min(width * 0.44, 420.0) if placement == "bottom_right" else min(width * 0.68, 660.0)
        pill_w = max(112.0, min(max_w, content_w + 34.0))
        pill_h = 30.0

        if placement == "bottom_right":
            px = max(14.0, width - pill_w - 24.0)
            py = max(top_y, height - 88.0 - pill_h)
        else:
            px = (width - pill_w) * 0.5
            py = top_y

        rect = QRectF(px, py, pill_w, pill_h)
        self._draw_rounded_pill(
            painter,
            rect.adjusted(-1.5, -1.5, 1.5, 2.5),
            fill=_col(4, 6, 10, 130),
            border=None,
            radius=9.5,
        )
        self._draw_rounded_pill(
            painter,
            rect,
            fill=_HUD_BG_STRONG,
            border=_with_alpha(accent, 225),
            border_width=1.6,
            radius=8.5,
        )

        # Left accent badge dot/bar
        dot_cx = px + 12.0
        dot_cy = py + pill_h * 0.5
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(_with_alpha(accent_bg, 255)))
        painter.drawEllipse(QPointF(dot_cx, dot_cy), 5.5, 5.5)
        painter.setBrush(QBrush(accent))
        painter.drawEllipse(QPointF(dot_cx, dot_cy), 3.0, 3.0)

        tx = px + 23.0
        rem_w = max(16.0, rect.right() - tx - 10.0)
        if label:
            painter.setFont(lbl_font)
            painter.setPen(accent)
            drawn_lbl = fm_lbl.elidedText(label, Qt.TextElideMode.ElideRight, rem_w)
            lw = fm_lbl.horizontalAdvance(drawn_lbl)
            painter.drawText(
                QRectF(tx, py, lw + 2.0, pill_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                drawn_lbl,
            )
            tx += lw
            rem_w = max(0.0, rect.right() - tx - 10.0)
        if detail and rem_w > 12.0:
            painter.setFont(det_font)
            painter.setPen(_HUD_TEXT)
            drawn_det = fm_det.elidedText(f"{sep}{detail}", Qt.TextElideMode.ElideRight, rem_w)
            painter.drawText(
                QRectF(tx, py, rem_w, pill_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                drawn_det,
            )
        return rect

    def _paint_match_callout_strip(
        self,
        painter: QPainter,
        width: float,
        top_y: float,
        callouts: list[dict[str, Any]],
    ) -> float:
        """Render the sleek click-through top-center Board Callout Strip."""
        shown = callouts[:3]
        if not shown:
            return top_y

        tag_font = _hud_font("caption", bold=True)
        card_font = _hud_font("body", bold=True)
        detail_font = _hud_font("caption", bold=False)
        fm_tag = QFontMetricsF(tag_font)
        fm_card = QFontMetricsF(card_font)
        fm_detail = QFontMetricsF(detail_font)

        # Measure each callout item cleanly
        item_specs: list[dict[str, Any]] = []
        gap = 10.0
        for item in shown:
            raw_kind = str(item.get("kind") or "play").strip()
            kind = raw_kind.upper().replace("_", " ")
            card = str(item.get("card") or "").strip()
            target = str(item.get("target") or "").strip()
            detail = str(item.get("detail") or "").strip()
            stroke, fill = _callout_color(raw_kind)
            tag_w = max(44.0, fm_tag.horizontalAdvance(kind) + 14.0)
            card_w = fm_card.horizontalAdvance(card) if card else 0.0
            target_text = f"→ {target}" if target else ""
            target_w = (fm_card.horizontalAdvance(target_text) + 8.0) if target_text else 0.0
            detail_text = f"· {detail}" if detail else ""
            detail_w = (fm_detail.horizontalAdvance(detail_text) + 8.0) if detail_text else 0.0
            total_w = 10.0 + tag_w + (8.0 + card_w if card_w else 0.0) + target_w + detail_w + 10.0
            item_specs.append(
                {
                    "kind": kind,
                    "card": card,
                    "target_text": target_text,
                    "detail_text": detail_text,
                    "stroke": stroke,
                    "fill": fill,
                    "tag_w": tag_w,
                    "card_w": card_w,
                    "target_w": target_w,
                    "detail_w": detail_w,
                    "w": total_w,
                }
            )

        max_strip_w = min(width - 40.0, 1280.0)
        strip_w = sum(s["w"] for s in item_specs) + gap * max(0, len(item_specs) - 1) + 18.0
        scale_down = 1.0
        if strip_w > max_strip_w:
            avail = max_strip_w - 18.0 - gap * max(0, len(item_specs) - 1)
            raw_sum = max(1.0, sum(s["w"] for s in item_specs))
            scale_down = avail / raw_sum
            for s in item_specs:
                s["w"] = max(120.0, s["w"] * scale_down)
            strip_w = sum(s["w"] for s in item_specs) + gap * max(0, len(item_specs) - 1) + 18.0

        strip_h = 34.0
        sx = (width - strip_w) * 0.5
        strip_rect = QRectF(sx, top_y, strip_w, strip_h)
        self._draw_rounded_pill(
            painter,
            strip_rect.adjusted(-1.5, -1.5, 1.5, 2.5),
            fill=_col(4, 6, 10, 120),
            border=None,
            radius=10.0,
        )
        self._draw_rounded_pill(
            painter,
            strip_rect,
            fill=_HUD_BG_STRONG,
            border=_HUD_BORDER,
            border_width=1.2,
            radius=9.0,
        )

        cx = sx + 9.0
        for idx, spec in enumerate(item_specs):
            item_rect = QRectF(cx, top_y + 4.0, spec["w"], strip_h - 8.0)
            self._draw_rounded_pill(
                painter,
                item_rect,
                fill=_col(20, 26, 36, 232),
                border=_with_alpha(spec["stroke"], 135),
                border_width=1.0,
                radius=6.0,
            )
            tx = item_rect.left() + 4.0
            tag_rect = QRectF(tx, item_rect.top() + 3.0, spec["tag_w"], item_rect.height() - 6.0)
            self._draw_rounded_pill(
                painter,
                tag_rect,
                fill=spec["fill"],
                border=spec["stroke"],
                border_width=1.0,
                radius=4.5,
            )
            painter.setFont(tag_font)
            painter.setPen(spec["stroke"])
            painter.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, spec["kind"])

            tx = tag_rect.right() + 7.0
            rem_w = max(0.0, item_rect.right() - tx - 6.0)
            if spec["card"] and rem_w > 10.0:
                painter.setFont(card_font)
                painter.setPen(_HUD_TEXT)
                c_w = min(spec["card_w"], rem_w)
                c_txt = fm_card.elidedText(spec["card"], Qt.TextElideMode.ElideRight, c_w)
                painter.drawText(
                    QRectF(tx, item_rect.top(), c_w, item_rect.height()),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    c_txt,
                )
                tx += fm_card.horizontalAdvance(c_txt) + 6.0
                rem_w = max(0.0, item_rect.right() - tx - 6.0)

            if spec["target_text"] and rem_w > 14.0:
                painter.setFont(card_font)
                painter.setPen(spec["stroke"])
                t_w = min(spec["target_w"], rem_w)
                t_txt = fm_card.elidedText(spec["target_text"], Qt.TextElideMode.ElideRight, t_w)
                painter.drawText(
                    QRectF(tx, item_rect.top(), t_w, item_rect.height()),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    t_txt,
                )
                tx += fm_card.horizontalAdvance(t_txt) + 6.0
                rem_w = max(0.0, item_rect.right() - tx - 6.0)

            if spec["detail_text"] and rem_w > 16.0:
                painter.setFont(detail_font)
                painter.setPen(_HUD_MUTED)
                d_txt = fm_detail.elidedText(spec["detail_text"], Qt.TextElideMode.ElideRight, rem_w)
                painter.drawText(
                    QRectF(tx, item_rect.top(), rem_w, item_rect.height()),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    d_txt,
                )

            cx += spec["w"] + gap
            if idx < len(item_specs) - 1:
                sep_x = cx - gap * 0.5
                painter.setPen(QPen(_HUD_DIVIDER, 1.0))
                painter.drawLine(QPointF(sep_x, top_y + 8.0), QPointF(sep_x, top_y + strip_h - 8.0))

        return strip_rect.bottom()

    def _paint_match_highlight_pill(
        self,
        painter: QPainter,
        hl: dict[str, Any],
        card_rect: QRectF,
        *,
        min_y: float,
        viewport_w: float,
    ) -> None:
        role = str(hl.get("role") or "play").strip().lower()
        label = str(hl.get("label") or role).strip().upper()
        source = str(hl.get("source") or "coach").strip().lower()
        is_auto = source == "auto"
        step_index = max(0, _safe_int(hl.get("step_index"), 0))
        is_active = bool(hl.get("is_active_step", True))
        is_hand = str(hl.get("zone") or "").strip().lower() == "hand"
        stroke, fill = _role_colors(role)

        lbl_font = _hud_font("caption", bold=True)
        pill_w, pill_h, step_w, auto_w = self._measure_match_highlight_pill(hl)

        override_rect = self._hand_pill_rects.get(id(hl))
        if override_rect is not None:
            pill_rect = QRectF(override_rect)
        else:
            px = max(6.0, min(viewport_w - pill_w - 6.0, card_rect.center().x() - pill_w * 0.5))
            if is_hand:
                py = max(min_y, card_rect.top() - pill_h - 6.0)
            else:
                py = max(min_y, card_rect.top() - pill_h * 0.65)
            pill_rect = QRectF(px, py, pill_w, pill_h)

        painter.save()
        if not is_active:
            painter.setOpacity(painter.opacity() * 0.52)

        # Subtle stem back to card header when a hand pill was pushed/staggered away
        if is_hand and (
            abs(pill_rect.center().x() - card_rect.center().x()) > 12.0
            or pill_rect.bottom() < card_rect.top() - 10.0
        ):
            stem_pen = QPen(_with_alpha(stroke, 150), 1.2, Qt.PenStyle.DotLine)
            painter.setPen(stem_pen)
            painter.drawLine(
                QPointF(pill_rect.center().x(), pill_rect.bottom()),
                QPointF(card_rect.center().x(), card_rect.top()),
            )

        self._draw_rounded_pill(
            painter,
            pill_rect.adjusted(-1.0, -1.0, 1.0, 1.5),
            fill=_HUD_HALO,
            border=None,
            radius=7.0,
        )
        self._draw_rounded_pill(
            painter,
            pill_rect,
            fill=_with_alpha(fill, 214) if is_auto else fill,
            border=_with_alpha(stroke, 200) if is_auto else stroke,
            border_width=1.1 if (is_auto or not is_active) else 1.5,
            radius=6.0,
        )

        content_left = pill_rect.left() + 5.0
        if step_index > 0:
            step_rect = QRectF(pill_rect.left() + 3.0, pill_rect.top() + 3.0, step_w, pill_h - 6.0)
            self._draw_rounded_pill(
                painter,
                step_rect,
                fill=stroke if is_active else _col(110, 122, 140, 235),
                border=None,
                radius=(pill_h - 6.0) * 0.5,
            )
            painter.setFont(lbl_font)
            painter.setPen(_HUD_DARK_INK)
            painter.drawText(step_rect, Qt.AlignmentFlag.AlignCenter, str(step_index))
            content_left = step_rect.right() + 5.0

        content_right = (pill_rect.right() - auto_w - 6.0) if is_auto else (pill_rect.right() - 5.0)
        text_w = max(14.0, content_right - content_left)
        painter.setFont(lbl_font)
        painter.setPen(_HUD_TEXT)
        painter.drawText(
            QRectF(content_left, pill_rect.top(), text_w, pill_h),
            Qt.AlignmentFlag.AlignCenter,
            label,
        )

        if is_auto:
            auto_rect = QRectF(pill_rect.right() - auto_w - 3.0, pill_rect.top() + 3.0, auto_w, pill_h - 6.0)
            self._draw_rounded_pill(painter, auto_rect, fill=_ACCENT_GOLD, border=None, radius=3.5)
            painter.setFont(lbl_font)
            painter.setPen(_HUD_DARK_INK)
            painter.drawText(auto_rect, Qt.AlignmentFlag.AlignCenter, "AUTO")

        painter.restore()

    def _paint_hand_slot_indicator(
        self,
        painter: QPainter,
        hl: dict[str, Any],
        slot_rect: QRectF,
        *,
        viewport_w: float,
    ) -> None:
        role = str(hl.get("role") or "play").strip().lower()
        label = str(hl.get("label") or role).strip().upper()
        name = str(hl.get("name") or "").strip()
        step_index = max(0, _safe_int(hl.get("step_index"), 0))
        is_active = bool(hl.get("is_active_step", True))
        stroke, fill = _role_colors(role)

        painter.save()
        if not is_active:
            painter.setOpacity(painter.opacity() * 0.52)

        # Glowing indicator bar along bottom hand arc
        bar_rect = QRectF(slot_rect.left(), slot_rect.bottom() - 8.0, slot_rect.width(), 6.0)
        self._draw_rounded_pill(
            painter,
            bar_rect.adjusted(-2.0, -2.0, 2.0, 2.0),
            fill=_with_alpha(stroke, 70),
            border=None,
            radius=4.0,
        )
        self._draw_rounded_pill(painter, bar_rect, fill=stroke, border=None, radius=3.0)

        # Pill above indicator bar
        prefix = f"{step_index} · " if step_index > 0 else ""
        caption = f"{prefix}{label} · {name}" if name else f"{prefix}{label}"
        font = _hud_font("caption", bold=True)
        fm = QFontMetricsF(font)
        pw = min(210.0, max(76.0, fm.horizontalAdvance(caption) + 18.0))
        ph = 22.0
        px = max(8.0, min(viewport_w - pw - 8.0, slot_rect.center().x() - pw * 0.5))
        py = bar_rect.top() - ph - 5.0
        pill_rect = QRectF(px, py, pw, ph)
        self._draw_rounded_pill(painter, pill_rect, fill=fill, border=stroke, border_width=1.4, radius=6.0)
        painter.setFont(font)
        painter.setPen(_HUD_TEXT)
        painter.drawText(
            pill_rect.adjusted(6.0, 0.0, -6.0, 0.0),
            Qt.AlignmentFlag.AlignCenter,
            fm.elidedText(caption, Qt.TextElideMode.ElideRight, pw - 12.0),
        )
        painter.restore()

    def _paint_match_arrow(
        self,
        painter: QPainter,
        arrow: dict[str, Any],
        *,
        width: float,
        height: float,
        rect_by_instance: dict[int, QRectF],
        arrow_index: int,
        used_label_rects: list[QRectF],
    ) -> None:
        from_id = _safe_int(arrow.get("from_instance_id"), 0)
        to_id = _safe_int(arrow.get("to_instance_id"), 0)
        to_anchor = str(arrow.get("to_anchor") or "").strip().lower()
        is_auto = str(arrow.get("source") or "coach").strip().lower() == "auto"
        is_active = bool(arrow.get("is_active_step", True))

        from_rect = _norm_rect_to_qrectf(arrow.get("from_rect"), width, height) or rect_by_instance.get(
            from_id
        )
        to_rect = _norm_rect_to_qrectf(arrow.get("to_rect"), width, height) or rect_by_instance.get(to_id)
        to_pt = _norm_point_to_qpointf(arrow.get("to_point"), width, height)

        is_face_anchor = False
        if to_rect is not None:
            raw_end = to_rect.center()
        elif to_pt is not None:
            raw_end = to_pt
            is_face_anchor = to_anchor in ("opponent_face", "local_face")
        elif to_anchor == "opponent_face":
            raw_end = QPointF(_DEFAULT_OPPONENT_FACE[0] * width, _DEFAULT_OPPONENT_FACE[1] * height)
            is_face_anchor = True
        elif to_anchor == "local_face":
            raw_end = QPointF(_DEFAULT_LOCAL_FACE[0] * width, _DEFAULT_LOCAL_FACE[1] * height)
            is_face_anchor = True
        else:
            return

        if from_rect is None:
            return
        start = _edge_anchor(from_rect, raw_end, inset_factor=0.38)
        end = _edge_anchor(to_rect, start, inset_factor=0.38) if to_rect is not None else raw_end

        dx = end.x() - start.x()
        dy = end.y() - start.y()
        dist = math.hypot(dx, dy)
        if dist < 12.0:
            return

        color = _arrow_color(str(arrow.get("kind") or "target"))

        # Perpendicular curvature: arch gently outward away from board center
        # so left-lane arrows sweep left and right-lane arrows sweep right,
        # avoiding central creatures and separating parallel lines cleanly.
        nx = -dy / dist
        ny = dx / dist
        outward_x = -1.0 if start.x() < width * 0.5 else 1.0
        sign = 1.0 if (nx * outward_x >= 0.0) else -1.0
        bend = max(28.0, min(88.0, dist * 0.19 + (arrow_index % 3) * 8.0)) * sign
        ctrl = QPointF((start.x() + end.x()) * 0.5 + nx * bend, (start.y() + end.y()) * 0.5 + ny * bend)

        # Tangent at t = 1.0 points along (end - ctrl)
        tdx = end.x() - ctrl.x()
        tdy = end.y() - ctrl.y()
        tdist = math.hypot(tdx, tdy) or 1.0
        ux, uy = tdx / tdist, tdy / tdist

        if not is_active:
            head_len, head_half_w = 11.5, 5.8
            halo_w, shaft_w, core_w, origin_r = 4.8, 2.2, 0.0, 3.2
            pen_style = Qt.PenStyle.DashLine
        elif is_auto:
            head_len, head_half_w = 12.5, 6.2
            halo_w, shaft_w, core_w, origin_r = 5.8, 2.6, 0.9, 3.6
            pen_style = Qt.PenStyle.SolidLine
        else:
            head_len, head_half_w = 15.0, 7.5
            halo_w, shaft_w, core_w, origin_r = 8.0, 3.6, 1.2, 4.5
            pen_style = Qt.PenStyle.SolidLine

        shaft_end = QPointF(end.x() - ux * (head_len * 0.68), end.y() - uy * (head_len * 0.68))

        curve = QPainterPath(start)
        curve.quadTo(ctrl, shaft_end)

        painter.save()
        if not is_active:
            painter.setOpacity(painter.opacity() * 0.48)

        # Optional glowing face-anchor reticle
        if is_face_anchor:
            reticle = QRectF(end.x() - 18.0, end.y() - 18.0, 36.0, 36.0)
            painter.setPen(QPen(_with_alpha(color, 130), 2.5 if is_active else 1.6))
            painter.setBrush(QBrush(_with_alpha(color, 32)))
            painter.drawEllipse(reticle)

        # 1. Dark semi-transparent halo for readability over any Arena playmat
        halo_pen = QPen(_HUD_HALO, halo_w, pen_style, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(halo_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(curve)

        # 2. Crisp colored shaft
        shaft_pen = QPen(color, shaft_w, pen_style, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(shaft_pen)
        painter.drawPath(curve)

        # 3. Subtle bright core line (active arrows)
        if core_w > 0.0:
            core_color = _col(
                min(255, color.red() + 45),
                min(255, color.green() + 45),
                min(255, color.blue() + 45),
                165,
            )
            painter.setPen(QPen(core_color, core_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawPath(curve)

        # 4. Origin anchor dot
        painter.setPen(QPen(_HUD_HALO, 1.8))
        painter.setBrush(QBrush(color))
        painter.drawEllipse(start, origin_r, origin_r)

        # 5. Filled triangular arrowhead with dark halo outline
        px, py = -uy, ux
        base_pt = QPointF(end.x() - ux * head_len, end.y() - uy * head_len)
        left_wing = QPointF(base_pt.x() + px * head_half_w, base_pt.y() + py * head_half_w)
        right_wing = QPointF(base_pt.x() - px * head_half_w, base_pt.y() - py * head_half_w)
        notch = QPointF(end.x() - ux * (head_len * 0.78), end.y() - uy * (head_len * 0.78))
        head_poly = QPolygonF([end, left_wing, notch, right_wing])
        painter.setPen(
            QPen(_HUD_HALO, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        )
        painter.setBrush(QBrush(color))
        painter.drawPolygon(head_poly)

        # 6. Optional midpoint label chip (e.g. "3 dmg", "LETHAL", "TRADE", "CHUMP", "EAT")
        label = str(arrow.get("label") or "").strip()
        if label:
            mid_x = 0.25 * start.x() + 0.5 * ctrl.x() + 0.25 * end.x()
            mid_y = 0.25 * start.y() + 0.5 * ctrl.y() + 0.25 * end.y()
            font = _hud_font("caption", bold=True)
            fm = QFontMetricsF(font)
            cw = max(42.0, fm.horizontalAdvance(label) + 16.0)
            ch = 21.0
            chip_rect = QRectF(mid_x - cw * 0.5, mid_y - ch * 0.5, cw, ch)
            # Nudge cleanly away from any already-placed arrow midpoint chip
            for prev in used_label_rects:
                if chip_rect.intersects(prev.adjusted(-4.0, -4.0, 4.0, 4.0)):
                    chip_rect.translate(0.0, -(ch + 6.0))
            used_label_rects.append(chip_rect)
            self._draw_rounded_pill(
                painter,
                chip_rect.adjusted(-1.0, -1.0, 1.0, 1.5),
                fill=_HUD_HALO,
                border=None,
                radius=7.0,
            )
            self._draw_rounded_pill(
                painter,
                chip_rect,
                fill=_HUD_BG_STRONG,
                border=color,
                border_width=1.4 if is_active else 1.0,
                radius=6.0,
            )
            painter.setFont(font)
            painter.setPen(_HUD_TEXT)
            painter.drawText(chip_rect, Qt.AlignmentFlag.AlignCenter, label)

        painter.restore()

    # -- Deckbuilder Mode Renderer --------------------------------------------

    def _paint_deckbuild(self, painter: QPainter, width: float, height: float) -> None:
        summary = self._frame.get("deckbuild_summary")
        summary_dict = summary if isinstance(summary, dict) and summary else None
        banner = self._frame.get("banner")
        badges = [b for b in (self._frame.get("deckbuild_badges") or []) if isinstance(b, dict)]

        raw_variant = str((summary_dict or {}).get("variant") or "limited").strip().lower()
        variant = raw_variant if raw_variant in ("limited", "sideboard", "constructed") else "limited"

        if summary_dict is not None:
            has_remaining_deltas = (
                _safe_int(summary_dict.get("to_add"), 0) > 0 or _safe_int(summary_dict.get("to_cut"), 0) > 0
            )
            top_bottom = self._paint_deckbuild_summary_bar(painter, width, summary_dict)
            arch_options = [
                opt for opt in (summary_dict.get("archetype_options") or []) if isinstance(opt, dict)
            ]
            if len(arch_options) >= 2:
                top_bottom = self._paint_deckbuild_archetype_strip(
                    painter, width, top_bottom + 6.0, arch_options
                )
        else:
            has_remaining_deltas = any(
                str(b.get("action") or "").strip().lower() in ("add", "cut") for b in badges
            )
            top_bottom = self._paint_banner(painter, width, banner)

        # 1. On-card badges for visible pool & maindeck tiles
        for badge in badges:
            qrect = _norm_rect_to_qrectf(badge.get("rect"), width, height)
            if qrect is not None:
                self._paint_deckbuild_card_badge(
                    painter,
                    badge,
                    qrect,
                    variant=variant,
                    has_remaining_deltas=has_remaining_deltas,
                )

        # 2. Docked scroll-safe Add / Cut Checklist Strip (right margin)
        self._paint_deckbuild_checklist(
            painter,
            width=width,
            height=height,
            top_y=top_bottom + 14.0,
            badges=badges,
            summary=summary_dict,
            variant=variant,
        )

    @staticmethod
    def _compute_limited_two_step_status(summary: dict[str, Any]) -> tuple[bool, bool]:
        """Return ``(spells_done, lands_ready)`` for the two-step Limited progress bar."""
        to_add = _safe_int(summary.get("to_add"), 0)
        to_cut = _safe_int(summary.get("to_cut"), 0)
        cur_spells = _safe_int(summary.get("current_spells"), 0)
        tgt_spells = _safe_int(summary.get("target_spells"), 0)
        cur_lands = _safe_int(summary.get("current_lands"), 0)
        tgt_lands = _safe_int(summary.get("target_lands"), 0)
        land_deltas = [ld for ld in (summary.get("land_deltas") or []) if isinstance(ld, dict)]

        land_to_add = sum(
            max(0, _safe_int(ld.get("target"), 0) - _safe_int(ld.get("current"), 0)) for ld in land_deltas
        )
        land_to_cut = sum(
            max(0, _safe_int(ld.get("current"), 0) - _safe_int(ld.get("target"), 0)) for ld in land_deltas
        )
        nonbasic_to_add = max(0, to_add - land_to_add)
        nonbasic_to_cut = max(0, to_cut - land_to_cut)
        spells_done = cur_spells == tgt_spells and nonbasic_to_add == 0 and nonbasic_to_cut == 0
        land_deltas_done = all(
            _safe_int(ld.get("current"), 0) == _safe_int(ld.get("target"), 0) for ld in land_deltas
        )
        lands_ready = land_deltas_done and (tgt_lands <= 0 or cur_lands == tgt_lands)
        return (spells_done, lands_ready)

    def _paint_deckbuild_summary_bar(
        self,
        painter: QPainter,
        width: float,
        summary: dict[str, Any],
    ) -> float:
        raw_variant = str(summary.get("variant") or "limited").strip().lower()
        variant = raw_variant if raw_variant in ("limited", "sideboard", "constructed") else "limited"
        archetype = str(summary.get("archetype") or summary.get("event") or "Limited Deck").strip()
        matchup_label = str(summary.get("matchup_label") or "").strip()
        swap_summary = str(summary.get("swap_summary") or "").strip()
        cur_total = _safe_int(summary.get("current_total"), 0)
        tgt_total = _safe_int(summary.get("target_total"), 40)
        to_add = _safe_int(summary.get("to_add"), 0)
        to_cut = _safe_int(summary.get("to_cut"), 0)
        cur_spells = _safe_int(summary.get("current_spells"), 0)
        tgt_spells = _safe_int(summary.get("target_spells"), 0)
        land_deltas = [ld for ld in (summary.get("land_deltas") or []) if isinstance(ld, dict)]
        is_ready = to_add == 0 and to_cut == 0 and cur_total == tgt_total

        title = matchup_label if (variant == "sideboard" and matchup_label) else archetype
        accent = _ACCENT_GREEN if is_ready else (_ACCENT_CYAN if variant == "sideboard" else _ACCENT_GOLD)
        title_font = _hud_font("emphasis", bold=True)
        chip_font = _hud_font("caption", bold=True)
        land_font = _hud_font("caption", bold=False)
        fm_title = QFontMetricsF(title_font)
        fm_chip = QFontMetricsF(chip_font)
        fm_land = QFontMetricsF(land_font)

        # Build Row 1 chips cleanly for limited / sideboard / constructed
        row1_chips: list[tuple[str, QColor, QColor, QColor, bool]] = []
        # Tuple: (text, stroke, fill, text_col, is_arrow_separator)
        use_two_step = variant == "limited" and tgt_spells > 0
        if use_two_step:
            spells_done, lands_ready = self._compute_limited_two_step_status(summary)
            step1_txt = f"Step 1: {cur_spells}/{tgt_spells} Spells"
            if spells_done:
                row1_chips.append((step1_txt, _ACCENT_GREEN, _ACCENT_GREEN_BG, _ACCENT_GREEN, False))
            else:
                row1_chips.append((step1_txt, _ACCENT_GOLD, _ACCENT_GOLD_BG, _ACCENT_GOLD, False))
            row1_chips.append(("→", _HUD_MUTED, _HUD_BG, _HUD_MUTED, True))
            step2_txt = "Step 2: Set Basics"
            if lands_ready:
                row1_chips.append((step2_txt, _ACCENT_GREEN, _ACCENT_GREEN_BG, _ACCENT_GREEN, False))
            elif spells_done:
                row1_chips.append((step2_txt, _ACCENT_GOLD, _ACCENT_GOLD_BG, _ACCENT_GOLD, False))
            else:
                row1_chips.append((step2_txt, _HUD_BORDER, _col(26, 32, 42, 215), _HUD_MUTED, False))
        else:
            progress_str = f"{cur_total}/{tgt_total} · Ready" if is_ready else f"{cur_total}/{tgt_total}"
            row1_chips.append(
                (
                    progress_str,
                    _ACCENT_GREEN if is_ready else _ACCENT_GOLD,
                    _ACCENT_GREEN_BG if is_ready else _ACCENT_GOLD_BG,
                    _ACCENT_GREEN if is_ready else _ACCENT_GOLD,
                    False,
                )
            )

        if variant == "sideboard":
            add_str = f"+{to_add} In" if to_add > 0 else ""
            cut_str = f"−{to_cut} Out" if to_cut > 0 else ""
        elif variant == "constructed":
            add_str = f"+{to_add} In" if to_add > 0 else ""
            cut_str = f"−{to_cut} Cut" if to_cut > 0 else ""
        else:
            add_str = f"+{to_add} Add" if to_add > 0 else ""
            cut_str = f"−{to_cut} Cut" if to_cut > 0 else ""

        if add_str:
            row1_chips.append((add_str, _ACCENT_GREEN, _ACCENT_GREEN_BG, _ACCENT_GREEN, False))
        if cut_str:
            row1_chips.append((cut_str, _ACCENT_CRIMSON, _ACCENT_CRIMSON_BG, _ACCENT_CRIMSON, False))

        chips_w = 0.0
        for txt, _st, _fl, _tc, is_sep in row1_chips:
            if is_sep:
                chips_w += fm_chip.horizontalAdvance(txt) + 10.0
            else:
                chips_w += fm_chip.horizontalAdvance(txt) + 24.0
        title_w = fm_title.horizontalAdvance(title)
        row1_w = 28.0 + title_w + 14.0 + chips_w

        # Build Row 2 content: sideboard swap summary chip OR basic land deltas OR constructed matchup note
        land_segments: list[tuple[str, QColor]] = []
        show_swap_chip = variant == "sideboard" and bool(swap_summary)
        if not show_swap_chip:
            if land_deltas:
                land_segments.append(("Lands: ", _HUD_MUTED))
                for idx, ld in enumerate(land_deltas):
                    name = str(ld.get("name") or "").strip()
                    if not name:
                        continue
                    cur = _safe_int(ld.get("current"), 0)
                    tgt = _safe_int(ld.get("target"), 0)
                    diff = tgt - cur
                    if idx > 0:
                        land_segments.append(("  ·  ", _HUD_MUTED))
                    if diff > 0:
                        land_segments.append((f"+{diff} {name} ({cur}→{tgt})", _ACCENT_GREEN))
                    elif diff < 0:
                        land_segments.append((f"−{abs(diff)} {name} ({cur}→{tgt})", _ACCENT_CRIMSON))
                    else:
                        land_segments.append((f"{name} {tgt}/{tgt}", _HUD_MUTED))
            elif swap_summary:
                land_segments.append((swap_summary, _ACCENT_CYAN))
            elif variant == "constructed" and matchup_label:
                land_segments.append((matchup_label, _HUD_MUTED))

        has_row2 = show_swap_chip or bool(land_segments)
        if show_swap_chip:
            row2_w = 34.0 + fm_chip.horizontalAdvance(f"Swaps: {swap_summary}") + 22.0
        else:
            row2_w = 24.0 + sum(fm_land.horizontalAdvance(txt) for txt, _ in land_segments) + 16.0

        bar_w = max(360.0, min(width * 0.86, max(row1_w, row2_w) + 18.0))
        bar_h = 58.0 if has_row2 else 36.0
        bx = (width - bar_w) * 0.5
        by = 12.0
        rect = QRectF(bx, by, bar_w, bar_h)

        self._draw_rounded_pill(
            painter,
            rect.adjusted(-1.5, -1.5, 1.5, 2.5),
            fill=_col(4, 6, 10, 125),
            border=None,
            radius=11.0,
        )
        self._draw_rounded_pill(
            painter,
            rect,
            fill=_HUD_BG_STRONG,
            border=_with_alpha(accent, 195),
            border_width=1.4,
            radius=9.5,
        )
        stripe = QRectF(bx + 1.5, by + 5.0, 4.0, bar_h - 10.0)
        self._draw_rounded_pill(painter, stripe, fill=accent, border=None, radius=2.0)

        # Paint Row 1
        cx = bx + 16.0
        row1_y = by + 7.0
        max_title_w = max(84.0, bar_w - 32.0 - chips_w)
        drawn_title = fm_title.elidedText(title, Qt.TextElideMode.ElideRight, max_title_w)
        actual_title_w = fm_title.horizontalAdvance(drawn_title)
        painter.setFont(title_font)
        painter.setPen(_HUD_TEXT)
        painter.drawText(
            QRectF(cx, row1_y, actual_title_w + 4.0, 22.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            drawn_title,
        )
        cx += actual_title_w + 12.0

        for txt, stroke, fill, text_col, is_sep in row1_chips:
            if is_sep:
                sw = fm_chip.horizontalAdvance(txt)
                if cx + sw <= rect.right() - 10.0:
                    painter.setFont(chip_font)
                    painter.setPen(text_col)
                    painter.drawText(
                        QRectF(cx, row1_y + 1.0, sw + 4.0, 20.0),
                        Qt.AlignmentFlag.AlignCenter,
                        txt,
                    )
                cx += sw + 8.0
                continue
            cw = fm_chip.horizontalAdvance(txt) + 16.0
            if cx + cw > rect.right() - 10.0:
                break
            crect = QRectF(cx, row1_y + 1.0, cw, 20.0)
            self._draw_rounded_pill(painter, crect, fill=fill, border=stroke, border_width=1.1, radius=5.0)
            painter.setFont(chip_font)
            painter.setPen(text_col)
            painter.drawText(crect, Qt.AlignmentFlag.AlignCenter, txt)
            cx += cw + 8.0

        # Paint Row 2
        if show_swap_chip:
            swap_txt = f"Swaps: {swap_summary}"
            avail_w = max(60.0, rect.right() - (bx + 16.0) - 12.0)
            chip_w = min(avail_w, fm_chip.horizontalAdvance(swap_txt) + 18.0)
            srect = QRectF(bx + 16.0, by + 32.0, chip_w, 19.0)
            self._draw_rounded_pill(
                painter,
                srect,
                fill=_ACCENT_CYAN_BG,
                border=_with_alpha(_ACCENT_CYAN, 190),
                border_width=1.0,
                radius=5.0,
            )
            painter.setFont(chip_font)
            painter.setPen(_col(196, 244, 255, 255))
            painter.drawText(
                srect.adjusted(7.0, 0.0, -7.0, 0.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm_chip.elidedText(swap_txt, Qt.TextElideMode.ElideRight, max(20.0, chip_w - 14.0)),
            )
        elif land_segments:
            lx = bx + 16.0
            ly = by + 33.0
            max_lx = rect.right() - 12.0
            painter.setFont(land_font)
            for txt, col in land_segments:
                tw = fm_land.horizontalAdvance(txt)
                if lx + tw > max_lx:
                    elided = fm_land.elidedText(txt, Qt.TextElideMode.ElideRight, max(0.0, max_lx - lx))
                    painter.setPen(col)
                    painter.drawText(
                        QRectF(lx, ly, max(0.0, max_lx - lx), 18.0),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        elided,
                    )
                    break
                painter.setPen(col)
                painter.drawText(
                    QRectF(lx, ly, tw + 2.0, 18.0),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    txt,
                )
                lx += tw

        return rect.bottom()

    def _paint_deckbuild_archetype_strip(
        self,
        painter: QPainter,
        width: float,
        top_y: float,
        options: list[dict[str, Any]],
    ) -> float:
        """Render the Sealed Top-3 Archetype Comparison strip directly under the summary bar."""
        shown = options[:3]
        if len(shown) < 2:
            return top_y

        gap = 10.0
        max_strip_w = min(width * 0.64, 710.0)
        card_w = max(160.0, min(228.0, (max_strip_w - gap * (len(shown) - 1)) / len(shown)))
        card_h = 44.0
        total_w = card_w * len(shown) + gap * (len(shown) - 1)
        start_x = (width - total_w) * 0.5

        title_font = _hud_font("caption", bold=True)
        meta_font = _hud_font("caption", bold=False)
        fm_title = QFontMetricsF(title_font)
        fm_meta = QFontMetricsF(meta_font)

        for idx, opt in enumerate(shown):
            cx = start_x + idx * (card_w + gap)
            crect = QRectF(cx, top_y, card_w, card_h)
            selected = bool(opt.get("selected", False))
            label = str(opt.get("label") or f"Build {idx + 1}").strip()
            wr_txt = _format_wr_pct(opt.get("avg_gih_wr"))
            bombs = max(0, _safe_int(opt.get("bombs"), 0))
            removal = max(0, _safe_int(opt.get("removal"), 0))
            lands = max(0, _safe_int(opt.get("lands"), 0))

            self._draw_rounded_pill(
                painter,
                crect.adjusted(-1.0, -1.0, 1.0, 2.0),
                fill=_col(4, 6, 10, 118),
                border=None,
                radius=9.0,
            )
            self._draw_rounded_pill(
                painter,
                crect,
                fill=_col(42, 34, 14, 238) if selected else _HUD_BG_STRONG,
                border=_ACCENT_GOLD if selected else _HUD_BORDER,
                border_width=1.8 if selected else 1.1,
                radius=8.0,
            )

            # Row 1: Build label + Avg GIH WR%
            wr_w = (fm_title.horizontalAdvance(wr_txt) + 6.0) if wr_txt else 0.0
            lbl_text = f"★ {label}" if selected and not label.startswith("★") else label
            lbl_w = max(40.0, card_w - 18.0 - wr_w)
            painter.setFont(title_font)
            painter.setPen(_ACCENT_GOLD if selected else _HUD_TEXT)
            painter.drawText(
                QRectF(cx + 9.0, top_y + 4.0, lbl_w, 18.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm_title.elidedText(lbl_text, Qt.TextElideMode.ElideRight, lbl_w),
            )
            if wr_txt:
                wr_num = 0.0
                with contextlib.suppress(ValueError):
                    wr_num = float(wr_txt.rstrip("%"))
                wr_col = _ACCENT_GREEN if wr_num >= 57.0 else (_ACCENT_GOLD if wr_num >= 54.0 else _HUD_TEXT)
                painter.setPen(wr_col)
                painter.drawText(
                    QRectF(crect.right() - wr_w - 8.0, top_y + 4.0, wr_w, 18.0),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    wr_txt,
                )

            # Row 2: Bombs / Removal / Lands stats
            stat_x = cx + 9.0
            stat_y = top_y + 23.0
            stats: list[tuple[str, QColor]] = [
                (f"{bombs}★", _ACCENT_GOLD if bombs > 0 else _HUD_MUTED),
                (" · ", _HUD_MUTED),
                (f"{removal} Rem", _ACCENT_CYAN if removal > 0 else _HUD_MUTED),
            ]
            if lands > 0:
                stats.extend([(" · ", _HUD_MUTED), (f"{lands}L", _HUD_MUTED)])
            painter.setFont(meta_font)
            for txt, col in stats:
                tw = fm_meta.horizontalAdvance(txt)
                if stat_x + tw > crect.right() - 8.0:
                    break
                painter.setPen(col)
                painter.drawText(
                    QRectF(stat_x, stat_y, tw + 2.0, 16.0),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    txt,
                )
                stat_x += tw

        return top_y + card_h

    def _paint_deckbuild_card_badge(
        self,
        painter: QPainter,
        badge: dict[str, Any],
        card_rect: QRectF,
        *,
        variant: str = "limited",
        has_remaining_deltas: bool = False,
    ) -> None:
        action = str(badge.get("action") or "keep").strip().lower()
        delta = _safe_int(badge.get("delta"), 0)
        grade = str(badge.get("grade") or "").strip().upper()
        reason = str(badge.get("reason") or "").strip()
        role_tag = str(badge.get("role_tag") or "").strip()

        if action == "keep":
            # Quieter KEEP: suppress checkmarks while add/cut deltas remain so actionable
            # cards pop immediately; show ultra-subtle muted checks once build is complete.
            if has_remaining_deltas:
                return
            check_rect = QRectF(card_rect.right() - 22.0, card_rect.top() + 5.0, 17.0, 17.0)
            self._draw_rounded_pill(
                painter,
                check_rect,
                fill=_col(18, 30, 26, 132),
                border=_col(78, 122, 98, 118),
                border_width=0.9,
                radius=4.5,
            )
            painter.setFont(_hud_font("caption", bold=True))
            painter.setPen(_col(130, 184, 152, 168))
            painter.drawText(check_rect, Qt.AlignmentFlag.AlignCenter, "✓")
            return

        is_add = action == "add"
        accent = _ACCENT_GREEN if is_add else _ACCENT_CRIMSON
        pill_bg = _ACCENT_GREEN_BG if is_add else _ACCENT_CRIMSON_BG
        qty = abs(delta)
        if variant == "sideboard":
            if is_add:
                tag = f"+{qty} IN" if qty > 1 else "+IN"
            else:
                tag = f"−{qty} OUT" if qty > 1 else "−OUT"
        elif variant == "constructed":
            count = max(1, qty)
            tag = f"+{count} IN" if is_add else f"−{count} CUT"
        else:
            if is_add:
                tag = f"+{qty} ADD" if qty > 1 else "+ADD"
            else:
                tag = f"−{qty} CUT" if qty > 1 else "−CUT"

        self._draw_card_glow(
            painter,
            card_rect,
            accent,
            inner_width=2.2,
            radius=8.0,
            fill_tint=24 if not is_add else 16,
        )

        # Top-edge corner ribbon / pill
        inset = min(4.0, card_rect.width() * 0.04)
        pill_h = 22.0
        pill_rect = QRectF(
            card_rect.left() + inset,
            card_rect.top() + 4.0,
            max(54.0, card_rect.width() - inset * 2.0),
            pill_h,
        )
        self._draw_rounded_pill(painter, pill_rect, fill=pill_bg, border=accent, border_width=1.4, radius=5.5)
        tag_font = _hud_font("caption", bold=True)
        painter.setFont(tag_font)
        painter.setPen(accent)
        if grade and pill_rect.width() >= 84.0:
            fm = QFontMetricsF(tag_font)
            gw = max(24.0, fm.horizontalAdvance(grade) + 10.0)
            g_rect = QRectF(pill_rect.right() - gw - 2.5, pill_rect.top() + 2.5, gw, pill_h - 5.0)
            g_fill, g_border, g_text = _grade_colors(grade)
            self._draw_rounded_pill(
                painter, g_rect, fill=g_fill, border=g_border, border_width=0.9, radius=4.0
            )
            painter.setPen(g_text)
            painter.drawText(g_rect, Qt.AlignmentFlag.AlignCenter, grade)
            painter.setPen(accent)
            painter.drawText(
                QRectF(
                    pill_rect.left() + 6.0, pill_rect.top(), g_rect.left() - pill_rect.left() - 8.0, pill_h
                ),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                tag,
            )
        else:
            painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, tag)

        # Optional short role/reason chip right under the pill
        sub_note = reason
        if role_tag and (not sub_note or role_tag.lower() not in sub_note.lower()):
            sub_note = f"{role_tag} · {sub_note}" if sub_note else role_tag
        if sub_note:
            r_rect = QRectF(pill_rect.left(), pill_rect.bottom() + 3.0, pill_rect.width(), 17.0)
            self._draw_rounded_pill(
                painter,
                r_rect,
                fill=_HUD_BG_STRONG,
                border=_with_alpha(accent, 145),
                border_width=0.9,
                radius=4.5,
            )
            r_font = _hud_font("caption", bold=False)
            fm_r = QFontMetricsF(r_font)
            painter.setFont(r_font)
            painter.setPen(_HUD_TEXT if is_add else _col(255, 198, 200, 255))
            painter.drawText(
                r_rect.adjusted(5.0, 0.0, -5.0, 0.0),
                Qt.AlignmentFlag.AlignCenter,
                fm_r.elidedText(sub_note, Qt.TextElideMode.ElideRight, r_rect.width() - 10.0),
            )

    @staticmethod
    def _aggregate_deckbuild_checklist_items(
        badges: list[dict[str, Any]], action: str
    ) -> list[dict[str, Any]]:
        """Deduplicate multi-copy card tiles into one checklist entry per card."""
        target = action.strip().lower()
        grouped: dict[tuple[str, Any], dict[str, Any]] = {}
        order: list[tuple[str, Any]] = []
        for badge in badges:
            if str(badge.get("action") or "").strip().lower() != target:
                continue
            gid = _safe_int(badge.get("grp_id"), 0)
            name = str(badge.get("name") or "Unknown").strip()
            key: tuple[str, Any] = ("gid", gid) if gid > 0 else ("name", name.lower())
            qty = max(1, abs(_safe_int(badge.get("delta"), 1)))
            if key not in grouped:
                order.append(key)
                grouped[key] = {
                    "grp_id": gid,
                    "name": name,
                    "action": target,
                    "delta": qty if target == "add" else -qty,
                    "grade": str(badge.get("grade") or "").strip(),
                    "reason": str(badge.get("reason") or "").strip(),
                    "role_tag": str(badge.get("role_tag") or "").strip(),
                }
            else:
                entry = grouped[key]
                cur_qty = abs(int(entry["delta"])) + qty
                entry["delta"] = cur_qty if target == "add" else -cur_qty
                if not entry["grade"] and badge.get("grade"):
                    entry["grade"] = str(badge.get("grade") or "").strip()
                if not entry["reason"] and badge.get("reason"):
                    entry["reason"] = str(badge.get("reason") or "").strip()
                if not entry["role_tag"] and badge.get("role_tag"):
                    entry["role_tag"] = str(badge.get("role_tag") or "").strip()
        return [grouped[k] for k in order]

    def _paint_deckbuild_checklist(
        self,
        painter: QPainter,
        *,
        width: float,
        height: float,
        top_y: float,
        badges: list[dict[str, Any]],
        summary: dict[str, Any] | None,
        variant: str = "limited",
    ) -> None:
        """Docked right-margin Add / Cut Checklist Strip (scroll-safe for Sealed & Sideboarding)."""
        adds = self._aggregate_deckbuild_checklist_items(badges, "add")
        cuts = self._aggregate_deckbuild_checklist_items(badges, "cut")

        if variant == "sideboard":
            header_title = "SIDEBOARD PLAN"
            add_section_title = "BRING IN"
            cut_section_title = "TAKE OUT"
            complete_text = "✓ Sideboard plan complete"
        elif variant == "constructed":
            header_title = "DECK TUNING DIFF"
            add_section_title = "BRING IN"
            cut_section_title = "CUT FROM DECK"
            complete_text = "✓ Deck matches tuned list"
        else:
            header_title = "ADD / CUT CHECKLIST"
            add_section_title = "ADD TO DECK"
            cut_section_title = "CUT FROM DECK"
            complete_text = "✓ Deck matches recommended build"

        panel_w = min(252.0, max(206.0, width * 0.165))
        px = width - panel_w - 14.0
        max_rows = 6
        shown_adds = adds[:max_rows]
        shown_cuts = cuts[:max_rows]

        # Compute clean vertical height
        header_h = 30.0
        section_hdr_h = 20.0
        row_h = 22.0
        extra_h = 16.0
        body_h = 0.0
        if not adds and not cuts:
            body_h = 34.0
        else:
            if shown_adds:
                body_h += (
                    section_hdr_h + len(shown_adds) * row_h + (extra_h if len(adds) > max_rows else 0.0) + 6.0
                )
            if shown_adds and shown_cuts:
                body_h += 8.0
            if shown_cuts:
                body_h += (
                    section_hdr_h + len(shown_cuts) * row_h + (extra_h if len(cuts) > max_rows else 0.0) + 6.0
                )

        panel_h = min(height - top_y - 16.0, header_h + body_h + 12.0)
        panel_rect = QRectF(px, top_y, panel_w, max(64.0, panel_h))

        self._draw_rounded_pill(
            painter,
            panel_rect.adjusted(-1.5, -1.5, 1.5, 2.5),
            fill=_col(4, 6, 10, 125),
            border=None,
            radius=11.0,
        )
        self._draw_rounded_pill(
            painter,
            panel_rect,
            fill=_HUD_BG_STRONG,
            border=_HUD_BORDER,
            border_width=1.2,
            radius=9.5,
        )

        # Header
        hdr_font = _hud_font("caption", bold=True)
        row_font = _hud_font("caption", bold=False)
        fm_hdr = QFontMetricsF(hdr_font)
        fm_row = QFontMetricsF(row_font)

        painter.setFont(hdr_font)
        painter.setPen(_ACCENT_CYAN if variant == "sideboard" else _ACCENT_GOLD)
        painter.drawText(
            QRectF(px + 12.0, top_y + 6.0, panel_w - 86.0, 20.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            header_title,
        )
        total_add = _safe_int(
            (summary or {}).get("to_add"),
            sum(max(1, abs(_safe_int(b.get("delta"), 1))) for b in adds),
        )
        total_cut = _safe_int(
            (summary or {}).get("to_cut"),
            sum(max(1, abs(_safe_int(b.get("delta"), 1))) for b in cuts),
        )
        counts_txt = f"+{total_add} / −{total_cut}"
        painter.setPen(_HUD_MUTED)
        painter.drawText(
            QRectF(px + panel_w - 78.0, top_y + 6.0, 66.0, 20.0),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            counts_txt,
        )
        painter.setPen(QPen(_HUD_DIVIDER, 1.0))
        painter.drawLine(QPointF(px + 10.0, top_y + header_h), QPointF(px + panel_w - 10.0, top_y + header_h))

        cy = top_y + header_h + 6.0
        if not adds and not cuts:
            painter.setFont(hdr_font)
            if total_add > 0 or total_cut > 0:
                status_text = "✓ Spells complete — adjust basics"
                status_pen = _ACCENT_CYAN if variant == "sideboard" else _ACCENT_GOLD
            else:
                status_text = complete_text
                status_pen = _ACCENT_GREEN
            painter.setPen(status_pen)
            painter.drawText(
                QRectF(px + 12.0, cy, panel_w - 24.0, 26.0),
                Qt.AlignmentFlag.AlignCenter,
                status_text,
            )
            return

        def _paint_section(title: str, items: list[dict[str, Any]], total_len: int, *, is_add: bool) -> None:
            nonlocal cy
            accent = _ACCENT_GREEN if is_add else _ACCENT_CRIMSON
            pill_bg = _ACCENT_GREEN_BG if is_add else _ACCENT_CRIMSON_BG
            painter.setFont(hdr_font)
            painter.setPen(accent)
            painter.drawText(
                QRectF(px + 12.0, cy, panel_w - 24.0, section_hdr_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                title,
            )
            cy += section_hdr_h
            for item in items:
                if cy + row_h > panel_rect.bottom() - 6.0:
                    break
                qty = max(1, abs(_safe_int(item.get("delta"), 1)))
                qty_txt = f"+{qty}" if is_add else f"−{qty}"
                name = str(item.get("name") or "Unknown").strip()
                meta = (
                    str(item.get("grade") or "").strip().upper() or str(item.get("role_tag") or "").strip()
                    if is_add
                    else (
                        str(item.get("reason") or "").strip()
                        or str(item.get("role_tag") or "").strip()
                        or str(item.get("grade") or "").strip().upper()
                    )
                )

                # Row backdrop pill
                r_rect = QRectF(px + 10.0, cy + 1.0, panel_w - 20.0, row_h - 3.0)
                self._draw_rounded_pill(
                    painter,
                    r_rect,
                    fill=_col(20, 26, 36, 190),
                    border=_with_alpha(accent, 95),
                    border_width=0.8,
                    radius=4.5,
                )

                # Quantity badge on left
                q_rect = QRectF(r_rect.left() + 3.0, r_rect.top() + 2.0, 24.0, r_rect.height() - 4.0)
                self._draw_rounded_pill(
                    painter, q_rect, fill=pill_bg, border=accent, border_width=0.9, radius=3.5
                )
                painter.setFont(hdr_font)
                painter.setPen(accent)
                painter.drawText(q_rect, Qt.AlignmentFlag.AlignCenter, qty_txt)

                # Optional meta tag on right (grade/role for ADD, short reason for CUT)
                right_limit = r_rect.right() - 6.0
                if meta:
                    meta_w = min(68.0, fm_hdr.horizontalAdvance(meta) + 10.0)
                    m_rect = QRectF(
                        r_rect.right() - meta_w - 3.0, r_rect.top() + 2.0, meta_w, r_rect.height() - 4.0
                    )
                    if is_add and item.get("grade"):
                        gf, gb, gt = _grade_colors(meta)
                        self._draw_rounded_pill(
                            painter, m_rect, fill=gf, border=gb, border_width=0.8, radius=3.5
                        )
                        painter.setFont(hdr_font)
                        painter.setPen(gt)
                        painter.drawText(m_rect, Qt.AlignmentFlag.AlignCenter, meta)
                    else:
                        painter.setFont(row_font)
                        painter.setPen(_col(245, 168, 172, 235) if not is_add else _HUD_MUTED)
                        painter.drawText(
                            m_rect,
                            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                            fm_row.elidedText(meta, Qt.TextElideMode.ElideRight, m_rect.width()),
                        )
                    right_limit = m_rect.left() - 5.0

                # Card name
                name_x = q_rect.right() + 6.0
                name_w = max(24.0, right_limit - name_x)
                painter.setFont(row_font)
                painter.setPen(_HUD_TEXT)
                painter.drawText(
                    QRectF(name_x, r_rect.top(), name_w, r_rect.height()),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    fm_row.elidedText(name, Qt.TextElideMode.ElideRight, name_w),
                )
                cy += row_h

            if total_len > max_rows and cy + extra_h <= panel_rect.bottom() - 4.0:
                painter.setFont(row_font)
                painter.setPen(_HUD_MUTED)
                painter.drawText(
                    QRectF(px + 14.0, cy, panel_w - 28.0, extra_h),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    f"+{total_len - max_rows} more…",
                )
                cy += extra_h

        if shown_adds:
            _paint_section(add_section_title, shown_adds, len(adds), is_add=True)
        if shown_adds and shown_cuts:
            cy += 4.0
            painter.setPen(QPen(_HUD_DIVIDER, 1.0))
            painter.drawLine(QPointF(px + 12.0, cy), QPointF(px + panel_w - 12.0, cy))
            cy += 4.0
        if shown_cuts:
            _paint_section(cut_section_title, shown_cuts, len(cuts), is_add=False)


# ---------------------------------------------------------------------------
# Interactive 2-Corner Draft Grid Calibrator Overlay (Phase 4)
# ---------------------------------------------------------------------------


class DraftGridCalibratorOverlay(QWidget):
    """Frameless semi-transparent interactive overlay for calibrating the Draft pack grid.

    Drag from top-left to bottom-right of the visible Draft pack cards to preview
    either 3x5 (``deck_right``) or 2x7 (``deck_bottom``) cells live, then press
    Enter, double-click, or click ``Save Grid`` to emit normalized ``[nx, ny, nw, nh]``.
    """

    calibrationSaved = Signal(list)
    calibrationCancelled = Signal()

    _INSTRUCTION_TEXT = (
        "Drag from top-left to bottom-right of the Draft pack grid · Enter to Save · Esc to Cancel"
    )

    def __init__(
        self,
        *,
        layout: str = "deck_right",
        initial_bounds: list[float] | tuple[float, float, float, float] | None = None,
        mtga_title: str = "MTGA",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._layout = normalize_overlay_grid_layout(layout)
        self._mtga_title = mtga_title
        self._bounds: list[float] | None = normalize_overlay_grid_custom_rect(initial_bounds)
        self._dragging: bool = False
        self._drag_origin: QPointF | None = None
        self._drag_current: QPointF | None = None
        self._finished: bool = False

        self.setObjectName("draftGridCalibratorOverlay")
        self.setWindowTitle("Calibrate Draft Pack Grid")
        self.setWindowFlags(
            Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        )
        if parent is not None and parent.isModal():
            self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        # Crisp floating action buttons below the top instruction pill
        self._controls_bar = QWidget(self)
        self._controls_bar.setObjectName("draftGridCalibratorControls")
        self._controls_bar.setCursor(Qt.CursorShape.ArrowCursor)
        bar_layout = QHBoxLayout(self._controls_bar)
        bar_layout.setContentsMargins(0, 0, 0, 0)
        bar_layout.setSpacing(8)

        t = theme.tokens()
        self.save_btn = QPushButton("Save Grid", self._controls_bar)
        self.save_btn.setObjectName("calibratorSaveGridButton")
        self.save_btn.setProperty("role", "primary")
        self.save_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.save_btn.setStyleSheet(
            f"QPushButton {{ background: {t.warn}; color: {t.on_accent}; font-weight: 700; "
            f"border: 1px solid {t.warn}; border-radius: {t.radius}px; padding: 5px 14px; }}"
            f"QPushButton:disabled {{ background: {t.surface_2}; color: {t.muted}; border-color: {t.border}; }}"
            f"QPushButton:hover:!disabled {{ background: {t.accent}; border-color: {t.accent}; }}"
        )
        self.save_btn.clicked.connect(self.confirm)
        self.save_btn.setEnabled(self._bounds is not None)

        self.cancel_btn = QPushButton("Cancel", self._controls_bar)
        self.cancel_btn.setObjectName("calibratorCancelButton")
        self.cancel_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.cancel_btn.setStyleSheet(
            f"QPushButton {{ background: {t.surface}; color: {t.text}; font-weight: 600; "
            f"border: 1px solid {t.border}; border-radius: {t.radius}px; padding: 5px 14px; }}"
            f"QPushButton:hover {{ background: {t.surface_2}; }}"
        )
        self.cancel_btn.clicked.connect(self.cancel)

        bar_layout.addWidget(self.save_btn)
        bar_layout.addWidget(self.cancel_btn)
        self._controls_bar.adjustSize()

        self._position_canvas()
        self._position_controls()

    @property
    def current_bounds(self) -> list[float] | None:
        return list(self._bounds) if self._bounds is not None else None

    @property
    def grid_layout(self) -> str:
        return self._layout

    def _position_canvas(self) -> None:
        raw_rect = get_mtga_client_rect(self._mtga_title)
        if raw_rect is not None:
            x, y, w, h = physical_rect_to_logical(raw_rect)
            self.setGeometry(int(x), int(y), max(320, int(w)), max(200, int(h)))
            return
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            cw = min(1280, max(640, avail.width() - 40))
            ch = min(720, max(360, avail.height() - 40))
            cx = avail.x() + (avail.width() - cw) // 2
            cy = avail.y() + (avail.height() - ch) // 2
            self.setGeometry(cx, cy, cw, ch)
        else:
            self.setGeometry(80, 60, 1280, 720)

    def _position_controls(self) -> None:
        self._controls_bar.adjustSize()
        bw = self._controls_bar.width()
        bh = self._controls_bar.height()
        bx = max(12, int((self.width() - bw) * 0.5))
        by = 76
        self._controls_bar.setGeometry(bx, by, bw, bh)

    def _update_bounds_from_drag(self, origin: QPointF, current: QPointF) -> None:
        w = float(max(1, self.width()))
        h = float(max(1, self.height()))
        x0 = max(0.0, min(w, min(origin.x(), current.x())))
        y0 = max(0.0, min(h, min(origin.y(), current.y())))
        x1 = max(0.0, min(w, max(origin.x(), current.x())))
        y1 = max(0.0, min(h, max(origin.y(), current.y())))
        if (x1 - x0) < 12.0 or (y1 - y0) < 12.0:
            return
        nx = round(x0 / w, 4)
        ny = round(y0 / h, 4)
        nw = round((x1 - x0) / w, 4)
        nh = round((y1 - y0) / h, 4)
        normalized = normalize_overlay_grid_custom_rect([nx, ny, nw, nh])
        if normalized is not None:
            self._bounds = normalized
            self.save_btn.setEnabled(True)

    def confirm(self) -> None:
        """Emit ``calibrationSaved`` with normalized ``[nx, ny, nw, nh]`` and close."""
        if self._finished or self._bounds is None:
            return
        normalized = normalize_overlay_grid_custom_rect(self._bounds)
        if normalized is None:
            return
        self._finished = True
        self.calibrationSaved.emit(normalized)
        self.close()

    def cancel(self) -> None:
        """Emit ``calibrationCancelled`` and close without saving."""
        if self._finished:
            return
        self._finished = True
        self.calibrationCancelled.emit()
        self.close()

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        if not self._finished:
            self._finished = True
            self.calibrationCancelled.emit()
        super().closeEvent(event)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._position_controls()

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            self._dragging = True
            self._drag_origin = QPointF(pos.x(), pos.y())
            self._drag_current = QPointF(pos.x(), pos.y())
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802
        if self._dragging and self._drag_origin is not None:
            pos = event.position()
            self._drag_current = QPointF(pos.x(), pos.y())
            self._update_bounds_from_drag(self._drag_origin, self._drag_current)
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            self._drag_current = QPointF(pos.x(), pos.y())
            if self._drag_origin is not None:
                self._update_bounds_from_drag(self._drag_origin, self._drag_current)
            self._dragging = False
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._bounds is not None:
            self.confirm()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.confirm()
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            self.cancel()
            event.accept()
            return
        super().keyPressEvent(event)

    def render_to_image(
        self,
        width: int | None = None,
        height: int | None = None,
        background_color: QColor | None = None,
    ) -> QImage:
        """Render the calibration overlay offscreen onto a ``QImage``."""
        w = max(1, int(width if width is not None else self.width()))
        h = max(1, int(height if height is not None else self.height()))
        img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        if background_color is not None:
            img.fill(background_color)
        else:
            img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            self.paint_calibration(painter, float(w), float(h))
        finally:
            painter.end()
        return img

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        del event
        w = float(self.width())
        h = float(self.height())
        if w <= 1.0 or h <= 1.0:
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            self.paint_calibration(painter, w, h)
        finally:
            painter.end()

    def paint_calibration(self, painter: QPainter, width: float, height: float) -> None:
        """Paint the semi-transparent calibration backdrop, top instruction pill, and live grid preview."""
        # Translucent scrim over Arena so calibration bounds stand out crisply
        painter.fillRect(QRectF(0.0, 0.0, width, height), QBrush(_col(8, 12, 18, 138)))

        is_bottom = self._layout == "deck_bottom"
        preview_count = 14 if is_bottom else 15
        grid_desc = "2×7 Deck Bottom" if is_bottom else "3×5 Deck Right"

        # Top instruction pill + live normalized coordinates
        title_font = _hud_font("emphasis", bold=True)
        sub_font = _hud_font("caption", bold=False, mono=True)
        fm_title = QFontMetricsF(title_font)
        fm_sub = QFontMetricsF(sub_font)
        if self._bounds is not None:
            nx, ny, nw, nh = self._bounds
            sub_text = f"Bounds: [{nx:.4f}, {ny:.4f}, {nw:.4f}, {nh:.4f}]  ·  Preview: {grid_desc}"
        else:
            sub_text = f"Drag across pack cards to calibrate  ·  Preset: {grid_desc}"

        pill_w = min(
            width - 28.0,
            max(
                460.0,
                max(fm_title.horizontalAdvance(self._INSTRUCTION_TEXT), fm_sub.horizontalAdvance(sub_text))
                + 44.0,
            ),
        )
        pill_h = 54.0
        px = (width - pill_w) * 0.5
        py = 14.0
        pill_rect = QRectF(px, py, pill_w, pill_h)
        VisualOverlayWindow._draw_rounded_pill(
            painter,
            pill_rect,
            fill=_HUD_BG_STRONG,
            border=_ACCENT_GOLD,
            border_width=1.6,
            radius=10.0,
        )
        painter.setFont(title_font)
        painter.setPen(_HUD_TEXT)
        painter.drawText(
            QRectF(px + 14.0, py + 6.0, pill_w - 28.0, 22.0),
            Qt.AlignmentFlag.AlignCenter,
            fm_title.elidedText(self._INSTRUCTION_TEXT, Qt.TextElideMode.ElideRight, pill_w - 28.0),
        )
        painter.setFont(sub_font)
        painter.setPen(_ACCENT_GOLD if self._bounds is not None else _HUD_MUTED)
        painter.drawText(
            QRectF(px + 14.0, py + 29.0, pill_w - 28.0, 18.0),
            Qt.AlignmentFlag.AlignCenter,
            fm_sub.elidedText(sub_text, Qt.TextElideMode.ElideRight, pill_w - 28.0),
        )

        # Preview grid cells (live dragged bounds, or subtle preset reference when not yet dragged)
        aspect = width / max(1.0, height)
        if self._bounds is not None:
            bx, by, bw, bh = self._bounds
            box_rect = QRectF(bx * width, by * height, bw * width, bh * height)
            painter.fillRect(box_rect, QBrush(_with_alpha(_ACCENT_GOLD, 22)))
            painter.setPen(QPen(_ACCENT_GOLD, 2.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(box_rect)

            # Corner handles
            arm = 14.0
            handle_pen = QPen(_ACCENT_GOLD, 3.0)
            painter.setPen(handle_pen)
            for cx, cy, dx, dy in (
                (box_rect.left(), box_rect.top(), 1.0, 1.0),
                (box_rect.right(), box_rect.top(), -1.0, 1.0),
                (box_rect.left(), box_rect.bottom(), 1.0, -1.0),
                (box_rect.right(), box_rect.bottom(), -1.0, -1.0),
            ):
                painter.drawLine(QPointF(cx, cy), QPointF(cx + dx * arm, cy))
                painter.drawLine(QPointF(cx, cy), QPointF(cx, cy + dy * arm))

            cells = _compute_draft_grid_rects(
                preview_count,
                layout=self._layout,
                aspect_ratio=aspect,
                custom_bounds=self._bounds,
            )
            cell_pen = QPen(_with_alpha(_ACCENT_CYAN, 220), 1.5, Qt.PenStyle.DashLine)
            cell_font = _hud_font("caption", bold=True)
            for idx, cell in enumerate(cells):
                crect = _norm_rect_to_qrectf(cell, width, height)
                if crect is None:
                    continue
                painter.setPen(cell_pen)
                painter.setBrush(QBrush(_with_alpha(_ACCENT_CYAN, 18)))
                painter.drawRoundedRect(crect, 6.0, 6.0)
                painter.setFont(cell_font)
                painter.setPen(_col(196, 240, 255, 220))
                painter.drawText(crect, Qt.AlignmentFlag.AlignCenter, str(idx + 1))
        else:
            ref_cells = _compute_draft_grid_rects(
                preview_count,
                layout=self._layout,
                aspect_ratio=aspect,
                custom_bounds=None,
            )
            ref_pen = QPen(_with_alpha(_HUD_MUTED, 110), 1.2, Qt.PenStyle.DashLine)
            painter.setPen(ref_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for cell in ref_cells:
                crect = _norm_rect_to_qrectf(cell, width, height)
                if crect is not None:
                    painter.drawRoundedRect(crect, 6.0, 6.0)


# ---------------------------------------------------------------------------
# Visual Overlay Settings Widget & Preferences Dialog
# ---------------------------------------------------------------------------


class VisualOverlaySettingsWidget(QGroupBox):
    """Reusable Visual Overlay preferences panel (embedded in Settings & standalone dialog)."""

    settingsChanged = Signal()

    def __init__(
        self,
        settings_obj: Any = None,
        parent: QWidget | None = None,
        *,
        auto_save: bool = True,
    ) -> None:
        super().__init__("Visual Overlay", parent)
        self.setObjectName("visualOverlaySettingsGroup")
        self._settings = settings_obj if settings_obj is not None else get_settings()
        self._auto_save = bool(auto_save)
        self._syncing = False
        self._calibrator: DraftGridCalibratorOverlay | None = None
        calibrator_ref: list[DraftGridCalibratorOverlay | None] = [None]
        self._calibrator_ref = calibrator_ref
        self._grid_custom_rect_dirty: bool = False
        self._pending_grid_custom_rect: list[float] | None = None

        def _cleanup_on_destroyed(
            _obj: Any = None,
            ref: list[DraftGridCalibratorOverlay | None] = calibrator_ref,
        ) -> None:
            cal = ref[0]
            ref[0] = None
            if cal is not None:
                with contextlib.suppress(RuntimeError):
                    cal.close()

        self.destroyed.connect(_cleanup_on_destroyed)

        layout = QVBoxLayout(self)
        layout.setSpacing(6)

        self.enable_cb = QCheckBox("Enable Visual Coaching Overlay")
        self.enable_cb.setObjectName("overlayEnabledCheckbox")
        self.enable_cb.setToolTip(
            "Draw click-through grades, highlights, arrows, and deckbuild cues over MTGA"
        )
        self.enable_cb.toggled.connect(self._on_changed)
        layout.addWidget(self.enable_cb)

        modes_row = QHBoxLayout()
        modes_row.setSpacing(10)
        self.draft_cb = QCheckBox("Draft")
        self.draft_cb.setObjectName("overlayDraftCheckbox")
        self.draft_cb.setToolTip("Show card grades, GIH WR%, lane cues, and best-pick glow during Draft")
        self.draft_cb.toggled.connect(self._on_changed)

        self.match_cb = QCheckBox("Match")
        self.match_cb.setObjectName("overlayMatchCheckbox")
        self.match_cb.setToolTip("Show recommended card highlights, attack/block/target arrows, and callouts")
        self.match_cb.toggled.connect(self._on_changed)

        self.deckbuild_cb = QCheckBox("Deckbuilder")
        self.deckbuild_cb.setObjectName("overlayDeckbuildCheckbox")
        self.deckbuild_cb.setToolTip("Show +ADD / −CUT badges, land deltas, and add/cut checklist in Limited")
        self.deckbuild_cb.toggled.connect(self._on_changed)

        for cb in (self.draft_cb, self.match_cb, self.deckbuild_cb):
            modes_row.addWidget(cb)
        modes_row.addStretch(1)
        layout.addLayout(modes_row)

        self.match_banner_cb = QCheckBox("Show play banner on battlefield")
        self.match_banner_cb.setObjectName("overlayMatchBannerCheckbox")
        self.match_banner_cb.setToolTip(
            "Display Coach's recommended play line as a HUD banner over the battlefield"
        )
        self.match_banner_cb.toggled.connect(self._on_changed)
        layout.addWidget(self.match_banner_cb)

        self.active_only_cb = QCheckBox("Only show when MTGA or Coach is active")
        self.active_only_cb.setObjectName("overlayActiveOnlyCheckbox")
        self.active_only_cb.setToolTip("Automatically hide the overlay when you switch to another app")
        self.active_only_cb.toggled.connect(self._on_changed)
        layout.addWidget(self.active_only_cb)

        self.constructed_diff_cb = QCheckBox("Constructed Deck Editor diff (opt-in)")
        self.constructed_diff_cb.setObjectName("overlayConstructedDiffCheckbox")
        self.constructed_diff_cb.setToolTip(
            "Show optional flex-slot tuning badges (+IN / −CUT) inside the Constructed Deck Editor"
        )
        self.constructed_diff_cb.toggled.connect(self._on_changed)
        layout.addWidget(self.constructed_diff_cb)

        form = QFormLayout()
        form.setSpacing(6)

        opacity_holder = QWidget()
        opacity_row = QHBoxLayout(opacity_holder)
        opacity_row.setContentsMargins(0, 0, 0, 0)
        opacity_row.setSpacing(8)
        self.opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.opacity_slider.setObjectName("overlayOpacitySlider")
        self.opacity_slider.setRange(50, 100)
        self.opacity_slider.setSingleStep(2)
        self.opacity_slider.setPageStep(5)
        self.opacity_slider.valueChanged.connect(self._on_changed)
        self.opacity_label = QLabel("92%")
        self.opacity_label.setFixedWidth(40)
        self.opacity_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        opacity_row.addWidget(self.opacity_slider, 1)
        opacity_row.addWidget(self.opacity_label)
        form.addRow("Opacity", opacity_holder)

        self.draft_detail_combo = QComboBox()
        self.draft_detail_combo.setObjectName("overlayDraftDetailCombo")
        self.draft_detail_combo.addItem("Compact (Grade + GIH WR)", "compact")
        self.draft_detail_combo.addItem("Detailed (+ ALSA, IWD, role)", "detailed")
        self.draft_detail_combo.currentIndexChanged.connect(self._on_changed)
        form.addRow("Draft badges", self.draft_detail_combo)

        grid_holder = QWidget()
        grid_row = QHBoxLayout(grid_holder)
        grid_row.setContentsMargins(0, 0, 0, 0)
        grid_row.setSpacing(6)
        self.grid_layout_combo = QComboBox()
        self.grid_layout_combo.setObjectName("overlayGridLayoutCombo")
        self.grid_layout_combo.addItem("Deck Right (3×5)", "deck_right")
        self.grid_layout_combo.addItem("Deck Bottom (2×7)", "deck_bottom")
        self.grid_layout_combo.currentIndexChanged.connect(self._on_changed)

        self.calibrate_grid_btn = QPushButton("Calibrate Grid…")
        self.calibrate_grid_btn.setObjectName("overlayCalibrateGridButton")
        self.calibrate_grid_btn.setToolTip(
            "Drag over the Arena Draft pack grid to save custom fallback bounds"
        )
        self.calibrate_grid_btn.clicked.connect(self._open_grid_calibrator)

        self.reset_grid_btn = QPushButton("Reset")
        self.reset_grid_btn.setObjectName("overlayResetGridButton")
        self.reset_grid_btn.setToolTip("Clear custom calibrated bounds and return to preset grid")
        self.reset_grid_btn.clicked.connect(self._reset_grid_calibration)

        self.grid_status_label = QLabel("Preset default")
        self.grid_status_label.setObjectName("overlayGridStatusLabel")

        grid_row.addWidget(self.grid_layout_combo, 1)
        grid_row.addWidget(self.calibrate_grid_btn)
        grid_row.addWidget(self.reset_grid_btn)
        grid_row.addWidget(self.grid_status_label)
        form.addRow("Fallback grid", grid_holder)

        layout.addLayout(form)
        self.sync_from_settings()

    def _has_custom_grid(self) -> bool:
        raw = (
            self._pending_grid_custom_rect
            if self._grid_custom_rect_dirty
            else self._settings.get("overlay_grid_custom_rect")
        )
        return normalize_overlay_grid_custom_rect(raw) is not None

    def _refresh_grid_status(self, master_enabled: bool) -> None:
        has_custom = self._has_custom_grid()
        self.grid_status_label.setText("Custom calibrated" if has_custom else "Preset default")
        self.reset_grid_btn.setEnabled(master_enabled and has_custom)

    def _close_calibrator(self) -> None:
        cal = self._calibrator
        self._calibrator = None
        self._calibrator_ref[0] = None
        if cal is not None:
            with contextlib.suppress(RuntimeError):
                cal.close()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        self._close_calibrator()
        super().hideEvent(event)

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        self._close_calibrator()
        super().closeEvent(event)

    def _open_grid_calibrator(self) -> DraftGridCalibratorOverlay:
        self._close_calibrator()
        layout_choice = str(self.grid_layout_combo.currentData() or "deck_right")
        raw_initial = (
            self._pending_grid_custom_rect
            if self._grid_custom_rect_dirty
            else self._settings.get("overlay_grid_custom_rect")
        )
        initial = normalize_overlay_grid_custom_rect(raw_initial)
        host_window = self.window()
        active_modal = QApplication.activeModalWidget()
        host_is_modal = host_window is not None and (host_window.isModal() or active_modal is host_window)
        is_modal_host = host_is_modal or active_modal is not None
        modal_parent = host_window if host_is_modal else active_modal
        calibrator = DraftGridCalibratorOverlay(
            layout=layout_choice,
            initial_bounds=initial,
            parent=modal_parent if is_modal_host else None,
        )
        if is_modal_host:
            calibrator.setWindowModality(Qt.WindowModality.ApplicationModal)
        calibrator.calibrationSaved.connect(self._on_grid_calibrated)
        calibrator.calibrationCancelled.connect(self._on_grid_calibration_cancelled)
        self._calibrator = calibrator
        self._calibrator_ref[0] = calibrator
        calibrator.show()
        calibrator.raise_()
        calibrator.activateWindow()
        calibrator.setFocus()
        return calibrator

    def _on_grid_calibrated(self, bounds: list[float]) -> None:
        sender = self.sender()
        if sender is None or sender is self._calibrator:
            self._calibrator = None
            self._calibrator_ref[0] = None
        normalized = normalize_overlay_grid_custom_rect(bounds)
        if normalized is None:
            return
        if self._auto_save:
            self._grid_custom_rect_dirty = False
            self._pending_grid_custom_rect = normalized
            self._settings.set("overlay_grid_custom_rect", normalized)
            self.sync_from_settings()
            self.settingsChanged.emit()
        else:
            self._grid_custom_rect_dirty = True
            self._pending_grid_custom_rect = normalized
            self._refresh_grid_status(self.enable_cb.isChecked())

    def _on_grid_calibration_cancelled(self) -> None:
        sender = self.sender()
        if sender is None or sender is self._calibrator:
            self._calibrator = None
            self._calibrator_ref[0] = None

    def _reset_grid_calibration(self) -> None:
        if self._auto_save:
            self._grid_custom_rect_dirty = False
            self._pending_grid_custom_rect = None
            self._settings.set("overlay_grid_custom_rect", None)
            self.sync_from_settings()
            self.settingsChanged.emit()
        else:
            self._grid_custom_rect_dirty = True
            self._pending_grid_custom_rect = None
            self._refresh_grid_status(self.enable_cb.isChecked())

    def sync_from_settings(self) -> None:
        """Load current persistent settings into widgets without firing redundant writes."""
        self._syncing = True
        try:
            s = self._settings
            self._grid_custom_rect_dirty = False
            self._pending_grid_custom_rect = normalize_overlay_grid_custom_rect(
                s.get("overlay_grid_custom_rect")
            )
            enabled = bool(s.get("overlay_enabled", True))
            self.enable_cb.setChecked(enabled)
            self.draft_cb.setChecked(bool(s.get("overlay_draft", True)))
            self.match_cb.setChecked(bool(s.get("overlay_match", True)))
            self.match_banner_cb.setChecked(bool(s.get("overlay_match_banner", True)))
            self.deckbuild_cb.setChecked(bool(s.get("overlay_deckbuild", True)))
            self.active_only_cb.setChecked(bool(s.get("overlay_only_when_mtga_active", True)))
            self.constructed_diff_cb.setChecked(bool(s.get("overlay_constructed_diff", False)))
            pct = int(round(clamp_overlay_opacity(s.get("overlay_opacity", 0.92)) * 100.0))
            self.opacity_slider.setValue(max(50, min(100, pct)))
            self.opacity_label.setText(f"{self.opacity_slider.value()}%")
            detail = normalize_overlay_draft_detail(s.get("overlay_draft_detail", "compact"))
            self.draft_detail_combo.setCurrentIndex(max(0, self.draft_detail_combo.findData(detail)))
            grid = normalize_overlay_grid_layout(s.get("overlay_grid_layout", "deck_right"))
            self.grid_layout_combo.setCurrentIndex(max(0, self.grid_layout_combo.findData(grid)))
            self._update_enabled_states(enabled)
        finally:
            self._syncing = False

    def save_to_settings(self, *, save: bool = True) -> None:
        """Persist current control values into the configured settings store."""
        pct = max(50, min(100, int(self.opacity_slider.value())))
        s = self._settings

        def _write(key: str, val: Any, *, flush: bool = False) -> None:
            try:
                s.set(key, val, save=flush)
            except TypeError:
                s.set(key, val)

        _write("overlay_enabled", self.enable_cb.isChecked())
        _write("overlay_draft", self.draft_cb.isChecked())
        _write("overlay_match", self.match_cb.isChecked())
        _write("overlay_match_banner", self.match_banner_cb.isChecked())
        _write("overlay_deckbuild", self.deckbuild_cb.isChecked())
        _write("overlay_only_when_mtga_active", self.active_only_cb.isChecked())
        _write("overlay_constructed_diff", self.constructed_diff_cb.isChecked())
        _write("overlay_opacity", round(pct / 100.0, 2))
        _write("overlay_draft_detail", str(self.draft_detail_combo.currentData() or "compact"))
        if self._grid_custom_rect_dirty:
            _write("overlay_grid_custom_rect", self._pending_grid_custom_rect)
            self._grid_custom_rect_dirty = False
        _write("overlay_grid_layout", str(self.grid_layout_combo.currentData() or "deck_right"), flush=save)

    def _update_enabled_states(self, master_enabled: bool) -> None:
        for widget in (
            self.draft_cb,
            self.match_cb,
            self.deckbuild_cb,
            self.active_only_cb,
            self.constructed_diff_cb,
            self.opacity_slider,
            self.draft_detail_combo,
            self.grid_layout_combo,
            self.calibrate_grid_btn,
        ):
            widget.setEnabled(master_enabled)
        self.match_banner_cb.setEnabled(master_enabled and self.match_cb.isChecked())
        self._refresh_grid_status(master_enabled)

    def _on_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        enabled = self.enable_cb.isChecked()
        self._update_enabled_states(enabled)
        pct = max(50, min(100, int(self.opacity_slider.value())))
        self.opacity_label.setText(f"{pct}%")
        if self._auto_save:
            self.save_to_settings(save=True)
            self.settingsChanged.emit()


class VisualOverlaySettingsDialog(QDialog):
    """Modal/non-modal dialog wrapper around :class:`VisualOverlaySettingsWidget`."""

    def __init__(self, settings_obj: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Visual Overlay Settings")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        self.panel = VisualOverlaySettingsWidget(settings_obj=settings_obj, parent=self, auto_save=True)
        layout.addWidget(self.panel)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.accept)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        self.panel._close_calibrator()
        super().closeEvent(event)

    def done(self, result: int) -> None:
        self.panel._close_calibrator()
        super().done(result)
