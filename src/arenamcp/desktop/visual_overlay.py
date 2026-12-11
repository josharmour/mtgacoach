"""Click-through Qt visual coaching HUD drawn directly over MTG Arena.

Pure ``QPainter`` renderer supporting all three Arena coaching modes:
- **Draft:** Top-edge grade/GIH WR pills, lane-fit dots, optional detailed
  sub-row (ALSA / IWD / role), `#1 BEST PICK` gold glow ring (plus dual gold +
  cyan rings in ``PickTwoDraft``), `#2` runner-up marker, deterministic 3x5 /
  2x7 grid placement, and top banner.
- **Match:** Glowing card outlines with action pills (`CAST`, `PLAY LAND`,
  `ACTIVATE`, `ATTACK`, `BLOCK`, `TARGET`, `KEEP`, `BOTTOM`, `DISCARD`,
  `SURVEIL TOP/GY`), smooth quadratic Bezier arrows with dark halos and
  midpoint damage/trade chips, top Board Callout Strip, and bottom hand-slot
  indicator bars.
- **Deckbuilder:** On-card `+ADD` / `−CUT` / `✓` badges with cut reasons, top
  progress & basic-land delta bar, and a docked scroll-safe Add / Cut Checklist
  strip so off-screen Sealed pool cards are never missed.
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
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from arenamcp.overlay_grid import compute_draft_grid_rects, compute_hand_slot_rect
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
    return QColor.fromRgb(color.red(), color.green(), color.blue(), max(0, min(255, int(alpha))))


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
}

# Standard Arena player avatar anchors (fallback when explicit points are omitted).
_DEFAULT_OPPONENT_FACE = (0.50, 0.11)
_DEFAULT_LOCAL_FACE = (0.50, 0.85)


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
# Coordinate conversion helpers
# ---------------------------------------------------------------------------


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
    raw = compute_draft_grid_rects(
        count,
        layout=layout,
        aspect_ratio=aspect_ratio,
        custom_bounds=tuple(custom_bounds) if custom_bounds else None,
    )
    return [r for r in (_rect_obj_to_dict(item) for item in raw) if r is not None]


def _compute_hand_slot_rect(hand_index: int, hand_total: int, *, aspect_ratio: float) -> dict[str, float]:
    converted = _rect_obj_to_dict(compute_hand_slot_rect(hand_index, hand_total, aspect_ratio=aspect_ratio))
    if converted is not None:
        return converted
    return {"nx": 0.45, "ny": 0.90, "nw": 0.10, "nh": 0.06}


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
        self._only_when_mtga_active: bool = True
        self._opacity: float = 0.92
        self._draft_detail: str = "compact"
        self._grid_layout: str = "deck_right"
        self._grid_custom_rect: list[float] | None = None
        self._guessed_hand_slots: bool = False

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
        """Refresh overlay preferences from ``SettingsManager`` and re-evaluate visibility."""
        s = self._settings
        self._enabled = bool(s.get("overlay_enabled", True))
        self._mode_enabled = {
            "draft": bool(s.get("overlay_draft", True)),
            "match": bool(s.get("overlay_match", True)),
            "deckbuild": bool(s.get("overlay_deckbuild", True)),
        }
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

    def _has_active_mode(self) -> bool:
        mode = str(self._frame.get("mode") or "none").strip().lower()
        return mode in ("draft", "match", "deckbuild") and bool(self._mode_enabled.get(mode, False))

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
    ) -> None:
        if fill_tint > 0:
            tint_path = QPainterPath()
            tint_path.addRoundedRect(rect, radius, radius)
            painter.fillPath(tint_path, QBrush(_with_alpha(color, fill_tint)))
        for pad, stroke_w, alpha in ((3.0, 5.5, 58), (1.4, 3.0, 128)):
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

        accent = _BANNER_ACCENTS.get(str(banner.get("accent") or "gold").lower(), _ACCENT_GOLD)
        title_font = _hud_font("emphasis", bold=True)
        sub_font = _hud_font("caption", bold=False)
        fm_title = QFontMetricsF(title_font)
        fm_sub = QFontMetricsF(sub_font)

        max_banner_w = min(width * 0.72, 920.0)
        text_w = max(fm_title.horizontalAdvance(title), fm_sub.horizontalAdvance(subtitle))
        banner_w = max(280.0, min(max_banner_w, text_w + 48.0))
        banner_h = 52.0 if subtitle else 34.0
        bx = (width - banner_w) * 0.5
        by = 12.0
        rect = QRectF(bx, by, banner_w, banner_h)

        self._draw_rounded_pill(
            painter,
            rect.adjusted(-1.5, -1.5, 1.5, 2.5),
            fill=_col(4, 6, 10, 120),
            border=None,
            radius=11.0,
        )
        self._draw_rounded_pill(
            painter,
            rect,
            fill=_HUD_BG_STRONG,
            border=_with_alpha(accent, 185),
            border_width=1.4,
            radius=9.5,
        )

        stripe = QRectF(bx + 1.5, by + 5.0, 4.0, banner_h - 10.0)
        self._draw_rounded_pill(painter, stripe, fill=accent, border=None, radius=2.0)

        content_x = bx + 16.0
        content_w = banner_w - 30.0
        if subtitle:
            painter.setFont(title_font)
            painter.setPen(_HUD_TEXT)
            title_elided = fm_title.elidedText(title, Qt.TextElideMode.ElideRight, content_w)
            painter.drawText(
                QRectF(content_x, by + 6.0, content_w, 22.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                title_elided,
            )
            painter.setFont(sub_font)
            painter.setPen(_HUD_MUTED)
            sub_elided = fm_sub.elidedText(subtitle, Qt.TextElideMode.ElideRight, content_w)
            painter.drawText(
                QRectF(content_x, by + 28.0, content_w, 18.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                sub_elided,
            )
        else:
            painter.setFont(title_font)
            painter.setPen(_HUD_TEXT)
            title_elided = fm_title.elidedText(title, Qt.TextElideMode.ElideRight, content_w)
            painter.drawText(
                QRectF(content_x, by, content_w, banner_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                title_elided,
            )
        return rect.bottom()

    # -- Draft Mode Renderer --------------------------------------------------

    def _paint_draft(self, painter: QPainter, width: float, height: float) -> None:
        banner_bottom = self._paint_banner(painter, width, self._frame.get("banner"))
        badges = [b for b in (self._frame.get("draft_badges") or []) if isinstance(b, dict)]
        if not badges:
            return

        aspect = width / max(1.0, height)
        geometry_source = str(self._frame.get("geometry_source") or "").strip().lower()
        fallback_rects = _compute_draft_grid_rects(
            len(badges),
            layout=self._grid_layout,
            aspect_ratio=aspect,
            custom_bounds=self._grid_custom_rect,
        )

        # Pair each badge with its resolved QRectF. When geometry_source is
        # "grid", dynamically project against live window aspect ratio and the
        # active layout preset so resizing or switching 3x5 / 2x7 reflows live.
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
        rank = int(badge.get("rank") or 0)
        lane_fit = str(badge.get("lane_fit") or "open").strip().lower()
        grade = str(badge.get("grade") or "").strip().upper()
        pick_badge_raw = str(badge.get("pick_badge") or "").strip().upper()

        # 1. Best Pick / PickTwoDual glow ring + crown badge
        if is_rec:
            is_pick2 = "2" in pick_badge_raw or (
                pick_two_dual and rec_ordinal == 2 and "1" not in pick_badge_raw
            )
            ring_color = _ACCENT_CYAN if is_pick2 else _ACCENT_GOLD
            ring_deep = _col(28, 166, 198, 255) if is_pick2 else _ACCENT_GOLD_DEEP
            self._draw_card_glow(painter, card_rect, ring_color, inner_width=2.5, radius=8.5, fill_tint=18)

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
            _with_alpha(_ACCENT_GOLD, 210)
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
        gih_wr = badge.get("gih_wr")
        wr_str = "—"
        if gih_wr is not None:
            try:
                wr_val = float(gih_wr)
                if math.isfinite(wr_val):
                    wr_pct = wr_val * 100.0 if wr_val <= 1.0 else wr_val
                    wr_str = f"{wr_pct:.1f}%"
            except (TypeError, ValueError):
                wr_str = "—"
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
                sub_rect = QRectF(pill_rect.left(), pill_rect.bottom() + 3.0, pill_rect.width(), 18.0)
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

    # -- Match Play Mode Renderer ---------------------------------------------

    def _paint_match(self, painter: QPainter, width: float, height: float) -> None:
        banner_bottom = self._paint_banner(painter, width, self._frame.get("banner"))
        callouts = [c for c in (self._frame.get("match_callouts") or []) if isinstance(c, dict)]
        highlights = [h for h in (self._frame.get("match_highlights") or []) if isinstance(h, dict)]
        arrows = [a for a in (self._frame.get("match_arrows") or []) if isinstance(a, dict)]

        callout_bottom = (
            self._paint_match_callout_strip(painter, width, banner_bottom + 6.0, callouts)
            if callouts
            else banner_bottom
        )

        aspect = width / max(1.0, height)
        rect_by_instance: dict[int, QRectF] = {}
        card_pills: list[tuple[dict[str, Any], QRectF]] = []
        hand_fallbacks: list[tuple[dict[str, Any], QRectF]] = []

        # Layer 1: Card glow outlines so arrows sweep cleanly over borders
        for hl in highlights:
            inst = int(hl.get("instance_id") or 0)
            qrect = _norm_rect_to_qrectf(hl.get("rect"), width, height)
            if qrect is not None:
                if inst > 0:
                    rect_by_instance[inst] = qrect
                stroke, _fill = _role_colors(str(hl.get("role") or "play"))
                self._draw_card_glow(painter, qrect, stroke, inner_width=1.8, radius=8.5, fill_tint=18)
                card_pills.append((hl, qrect))
            else:
                hand_idx = hl.get("hand_index")
                hand_total = hl.get("hand_total")
                try:
                    total_int = int(hand_total) if hand_total is not None else 0
                except (TypeError, ValueError):
                    total_int = 0
                # Log-only hand order is objectInstanceIds draw order, not Arena's
                # visual left-to-right hand order. Only place an estimated bottom
                # hand-slot bar when the hand has 1 card (unambiguous) or the user
                # explicitly opted in; otherwise rely on the top Board Callout Strip.
                if hand_idx is not None and total_int > 0 and (total_int == 1 or self._guessed_hand_slots):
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

        # Layer 3: Crisp card action pills & bottom hand-slot indicators on top
        for hl, qrect in card_pills:
            self._paint_match_highlight_pill(painter, hl, qrect, min_y=callout_bottom + 4.0, viewport_w=width)
        for hl, slot_rect in hand_fallbacks:
            self._paint_hand_slot_indicator(painter, hl, slot_rect, viewport_w=width)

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

        item_specs: list[dict[str, Any]] = []
        gap = 10.0
        for item in shown:
            kind = str(item.get("kind") or "play").strip().upper().replace("_", " ")
            card = str(item.get("card") or "").strip()
            target = str(item.get("target") or "").strip()
            detail = str(item.get("detail") or "").strip()
            stroke, fill = _callout_color(str(item.get("kind") or "play"))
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
        stroke, fill = _role_colors(role)

        lbl_font = _hud_font("caption", bold=True)
        fm = QFontMetricsF(lbl_font)
        pill_w = max(54.0, fm.horizontalAdvance(label) + 18.0)
        pill_h = 22.0
        px = max(6.0, min(viewport_w - pill_w - 6.0, card_rect.center().x() - pill_w * 0.5))
        py = max(min_y, card_rect.top() - pill_h * 0.65)
        pill_rect = QRectF(px, py, pill_w, pill_h)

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
            fill=fill,
            border=stroke,
            border_width=1.5,
            radius=6.0,
        )

        painter.setFont(lbl_font)
        painter.setPen(_HUD_TEXT)
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, label)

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
        stroke, fill = _role_colors(role)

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
        caption = f"{label} · {name}" if name else label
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
        from_id = int(arrow.get("from_instance_id") or 0)
        to_id = int(arrow.get("to_instance_id") or 0)
        to_anchor = str(arrow.get("to_anchor") or "").strip().lower()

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
        nx = -dy / dist
        ny = dx / dist
        outward_x = -1.0 if start.x() < width * 0.5 else 1.0
        sign = 1.0 if (nx * outward_x >= 0.0) else -1.0
        bend = max(28.0, min(88.0, dist * 0.19 + (arrow_index % 3) * 8.0)) * sign
        ctrl = QPointF((start.x() + end.x()) * 0.5 + nx * bend, (start.y() + end.y()) * 0.5 + ny * bend)

        tdx = end.x() - ctrl.x()
        tdy = end.y() - ctrl.y()
        tdist = math.hypot(tdx, tdy) or 1.0
        ux, uy = tdx / tdist, tdy / tdist

        head_len = 15.0
        head_half_w = 7.5
        shaft_end = QPointF(end.x() - ux * (head_len * 0.68), end.y() - uy * (head_len * 0.68))

        curve = QPainterPath(start)
        curve.quadTo(ctrl, shaft_end)

        if is_face_anchor:
            reticle = QRectF(end.x() - 18.0, end.y() - 18.0, 36.0, 36.0)
            painter.setPen(QPen(_with_alpha(color, 130), 2.5))
            painter.setBrush(QBrush(_with_alpha(color, 32)))
            painter.drawEllipse(reticle)

        halo_pen = QPen(
            _HUD_HALO, 8.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin
        )
        painter.setPen(halo_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(curve)

        shaft_pen = QPen(
            color, 3.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin
        )
        painter.setPen(shaft_pen)
        painter.drawPath(curve)

        core_color = _col(
            min(255, color.red() + 45),
            min(255, color.green() + 45),
            min(255, color.blue() + 45),
            165,
        )
        painter.setPen(QPen(core_color, 1.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(curve)

        painter.setPen(QPen(_HUD_HALO, 2.0))
        painter.setBrush(QBrush(color))
        painter.drawEllipse(start, 4.5, 4.5)

        px, py = -uy, ux
        base_pt = QPointF(end.x() - ux * head_len, end.y() - uy * head_len)
        left_wing = QPointF(base_pt.x() + px * head_half_w, base_pt.y() + py * head_half_w)
        right_wing = QPointF(base_pt.x() - px * head_half_w, base_pt.y() - py * head_half_w)
        notch = QPointF(end.x() - ux * (head_len * 0.78), end.y() - uy * (head_len * 0.78))
        head_poly = QPolygonF([end, left_wing, notch, right_wing])
        painter.setPen(
            QPen(_HUD_HALO, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        )
        painter.setBrush(QBrush(color))
        painter.drawPolygon(head_poly)

        label = str(arrow.get("label") or "").strip()
        if label:
            mid_x = 0.25 * start.x() + 0.5 * ctrl.x() + 0.25 * end.x()
            mid_y = 0.25 * start.y() + 0.5 * ctrl.y() + 0.25 * end.y()
            font = _hud_font("caption", bold=True)
            fm = QFontMetricsF(font)
            cw = max(42.0, fm.horizontalAdvance(label) + 16.0)
            ch = 21.0
            chip_rect = QRectF(mid_x - cw * 0.5, mid_y - ch * 0.5, cw, ch)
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
                border_width=1.4,
                radius=6.0,
            )
            painter.setFont(font)
            painter.setPen(_HUD_TEXT)
            painter.drawText(chip_rect, Qt.AlignmentFlag.AlignCenter, label)

    # -- Deckbuilder Mode Renderer --------------------------------------------

    def _paint_deckbuild(self, painter: QPainter, width: float, height: float) -> None:
        summary = self._frame.get("deckbuild_summary")
        banner = self._frame.get("banner")
        badges = [b for b in (self._frame.get("deckbuild_badges") or []) if isinstance(b, dict)]

        if isinstance(summary, dict) and summary:
            top_bottom = self._paint_deckbuild_summary_bar(painter, width, summary)
        else:
            top_bottom = self._paint_banner(painter, width, banner)

        for badge in badges:
            qrect = _norm_rect_to_qrectf(badge.get("rect"), width, height)
            if qrect is not None:
                self._paint_deckbuild_card_badge(painter, badge, qrect)

        self._paint_deckbuild_checklist(
            painter,
            width=width,
            height=height,
            top_y=top_bottom + 14.0,
            badges=badges,
            summary=summary if isinstance(summary, dict) else None,
        )

    def _paint_deckbuild_summary_bar(
        self,
        painter: QPainter,
        width: float,
        summary: dict[str, Any],
    ) -> float:
        archetype = str(summary.get("archetype") or summary.get("event") or "Limited Deck").strip()
        cur_total = int(summary.get("current_total") or 0)
        tgt_total = int(summary.get("target_total") or 40)
        to_add = int(summary.get("to_add") or 0)
        to_cut = int(summary.get("to_cut") or 0)
        land_deltas = [ld for ld in (summary.get("land_deltas") or []) if isinstance(ld, dict)]
        is_ready = to_add == 0 and to_cut == 0 and cur_total == tgt_total

        accent = _ACCENT_GREEN if is_ready else _ACCENT_GOLD
        title_font = _hud_font("emphasis", bold=True)
        chip_font = _hud_font("caption", bold=True)
        land_font = _hud_font("caption", bold=False)
        fm_title = QFontMetricsF(title_font)
        fm_chip = QFontMetricsF(chip_font)
        fm_land = QFontMetricsF(land_font)

        progress_str = f"{cur_total}/{tgt_total} · Ready" if is_ready else f"{cur_total}/{tgt_total}"
        row1_w = (
            24.0
            + fm_title.horizontalAdvance(archetype)
            + 14.0
            + (fm_chip.horizontalAdvance(progress_str) + 18.0)
        )
        add_str = f"+{to_add} Add" if to_add > 0 else ""
        cut_str = f"−{to_cut} Cut" if to_cut > 0 else ""
        if add_str:
            row1_w += fm_chip.horizontalAdvance(add_str) + 26.0
        if cut_str:
            row1_w += fm_chip.horizontalAdvance(cut_str) + 26.0

        land_segments: list[tuple[str, QColor]] = []
        if land_deltas:
            land_segments.append(("Lands: ", _HUD_MUTED))
            for idx, ld in enumerate(land_deltas):
                name = str(ld.get("name") or "").strip()
                if not name:
                    continue
                cur = int(ld.get("current") or 0)
                tgt = int(ld.get("target") or 0)
                diff = tgt - cur
                if idx > 0:
                    land_segments.append(("  ·  ", _HUD_MUTED))
                if diff > 0:
                    land_segments.append((f"+{diff} {name} ({cur}→{tgt})", _ACCENT_GREEN))
                elif diff < 0:
                    land_segments.append((f"−{abs(diff)} {name} ({cur}→{tgt})", _ACCENT_CRIMSON))
                else:
                    land_segments.append((f"{name} {tgt}/{tgt}", _HUD_MUTED))
        row2_w = 24.0 + sum(fm_land.horizontalAdvance(txt) for txt, _ in land_segments) + 16.0

        bar_w = max(360.0, min(width * 0.78, max(row1_w, row2_w) + 18.0))
        bar_h = 56.0 if land_segments else 36.0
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

        cx = bx + 16.0
        row1_y = by + 7.0
        painter.setFont(title_font)
        painter.setPen(_HUD_TEXT)
        arch_w = fm_title.horizontalAdvance(archetype)
        painter.drawText(
            QRectF(cx, row1_y, arch_w + 4.0, 22.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            archetype,
        )
        cx += arch_w + 12.0

        def _draw_chip(text: str, stroke: QColor, fill: QColor, text_col: QColor) -> None:
            nonlocal cx
            cw = fm_chip.horizontalAdvance(text) + 16.0
            crect = QRectF(cx, row1_y + 1.0, cw, 20.0)
            self._draw_rounded_pill(painter, crect, fill=fill, border=stroke, border_width=1.1, radius=5.0)
            painter.setFont(chip_font)
            painter.setPen(text_col)
            painter.drawText(crect, Qt.AlignmentFlag.AlignCenter, text)
            cx += cw + 8.0

        _draw_chip(
            progress_str,
            _ACCENT_GREEN if is_ready else _ACCENT_GOLD,
            _ACCENT_GREEN_BG if is_ready else _ACCENT_GOLD_BG,
            _ACCENT_GREEN if is_ready else _ACCENT_GOLD,
        )
        if add_str:
            _draw_chip(add_str, _ACCENT_GREEN, _ACCENT_GREEN_BG, _ACCENT_GREEN)
        if cut_str:
            _draw_chip(cut_str, _ACCENT_CRIMSON, _ACCENT_CRIMSON_BG, _ACCENT_CRIMSON)

        if land_segments:
            lx = bx + 16.0
            ly = by + 32.0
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

    def _paint_deckbuild_card_badge(
        self,
        painter: QPainter,
        badge: dict[str, Any],
        card_rect: QRectF,
    ) -> None:
        action = str(badge.get("action") or "keep").strip().lower()
        delta = int(badge.get("delta") or 0)
        grade = str(badge.get("grade") or "").strip().upper()
        reason = str(badge.get("reason") or "").strip()

        if action == "keep":
            check_rect = QRectF(card_rect.right() - 24.0, card_rect.top() + 5.0, 19.0, 19.0)
            self._draw_rounded_pill(
                painter,
                check_rect,
                fill=_col(18, 42, 32, 212),
                border=_col(94, 166, 128, 195),
                border_width=1.1,
                radius=5.0,
            )
            painter.setFont(_hud_font("caption", bold=True))
            painter.setPen(_col(152, 224, 182, 240))
            painter.drawText(check_rect, Qt.AlignmentFlag.AlignCenter, "✓")
            return

        is_add = action == "add"
        accent = _ACCENT_GREEN if is_add else _ACCENT_CRIMSON
        pill_bg = _ACCENT_GREEN_BG if is_add else _ACCENT_CRIMSON_BG
        qty = abs(delta)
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

        if reason:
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
                fm_r.elidedText(reason, Qt.TextElideMode.ElideRight, r_rect.width() - 10.0),
            )

    @staticmethod
    def _aggregate_deckbuild_checklist_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Collapse multi-copy badges for the same card into one checklist row with summed qty."""
        grouped: dict[tuple[int, str], dict[str, Any]] = {}
        order: list[tuple[int, str]] = []
        for item in items:
            gid = int(item.get("grp_id") or 0)
            name = str(item.get("name") or "").strip()
            key = (gid, "" if gid > 0 else name.lower())
            qty = max(1, abs(int(item.get("delta") or 1)))
            existing = grouped.get(key)
            if existing is None:
                copy_item = dict(item)
                copy_item["delta"] = qty
                grouped[key] = copy_item
                order.append(key)
            else:
                existing["delta"] = int(existing.get("delta") or 0) + qty
                if not existing.get("reason") and item.get("reason"):
                    existing["reason"] = item["reason"]
                if not existing.get("grade") and item.get("grade"):
                    existing["grade"] = item["grade"]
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
    ) -> None:
        """Docked right-margin Add / Cut Checklist Strip (scroll-safe for Sealed pools)."""
        adds = self._aggregate_deckbuild_checklist_items(
            [b for b in badges if str(b.get("action") or "").lower() == "add"]
        )
        cuts = self._aggregate_deckbuild_checklist_items(
            [b for b in badges if str(b.get("action") or "").lower() == "cut"]
        )

        panel_w = min(252.0, max(206.0, width * 0.165))
        px = width - panel_w - 14.0
        max_rows = 6
        shown_adds = adds[:max_rows]
        shown_cuts = cuts[:max_rows]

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

        hdr_font = _hud_font("caption", bold=True)
        row_font = _hud_font("caption", bold=False)
        fm_hdr = QFontMetricsF(hdr_font)
        fm_row = QFontMetricsF(row_font)

        painter.setFont(hdr_font)
        painter.setPen(_ACCENT_GOLD)
        painter.drawText(
            QRectF(px + 12.0, top_y + 6.0, panel_w - 86.0, 20.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "ADD / CUT CHECKLIST",
        )
        total_add = int(
            (summary or {}).get("to_add") or sum(max(1, abs(int(b.get("delta") or 1))) for b in adds)
        )
        total_cut = int(
            (summary or {}).get("to_cut") or sum(max(1, abs(int(b.get("delta") or 1))) for b in cuts)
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
            painter.setPen(_ACCENT_GREEN)
            painter.drawText(
                QRectF(px + 12.0, cy, panel_w - 24.0, 26.0),
                Qt.AlignmentFlag.AlignCenter,
                "✓ Deck matches recommended build",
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
                qty = max(1, abs(int(item.get("delta") or 1)))
                qty_txt = f"+{qty}" if is_add else f"−{qty}"
                name = str(item.get("name") or "Unknown").strip()
                meta = (
                    str(item.get("grade") or "").strip().upper()
                    if is_add
                    else (
                        str(item.get("reason") or "").strip() or str(item.get("grade") or "").strip().upper()
                    )
                )

                r_rect = QRectF(px + 10.0, cy + 1.0, panel_w - 20.0, row_h - 3.0)
                self._draw_rounded_pill(
                    painter,
                    r_rect,
                    fill=_col(20, 26, 36, 190),
                    border=_with_alpha(accent, 95),
                    border_width=0.8,
                    radius=4.5,
                )

                q_rect = QRectF(r_rect.left() + 3.0, r_rect.top() + 2.0, 24.0, r_rect.height() - 4.0)
                self._draw_rounded_pill(
                    painter, q_rect, fill=pill_bg, border=accent, border_width=0.9, radius=3.5
                )
                painter.setFont(hdr_font)
                painter.setPen(accent)
                painter.drawText(q_rect, Qt.AlignmentFlag.AlignCenter, qty_txt)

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
            _paint_section("ADD TO DECK", shown_adds, len(adds), is_add=True)
        if shown_adds and shown_cuts:
            cy += 4.0
            painter.setPen(QPen(_HUD_DIVIDER, 1.0))
            painter.drawLine(QPointF(px + 12.0, cy), QPointF(px + panel_w - 12.0, cy))
            cy += 4.0
        if shown_cuts:
            _paint_section("CUT FROM DECK", shown_cuts, len(cuts), is_add=False)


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

        layout = QVBoxLayout(self)
        layout.setSpacing(6)

        self.enable_cb = QCheckBox("Enable Visual Coaching Overlay")
        self.enable_cb.setObjectName("overlayEnabledCheckbox")
        self.enable_cb.setToolTip(
            "Draw click-through grades, callout strips, hand-slot markers, and deckbuild checklists over MTGA"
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
        self.match_cb.setToolTip("Show match Board Callout Strip and bottom hand-slot markers")
        self.match_cb.toggled.connect(self._on_changed)

        self.deckbuild_cb = QCheckBox("Deckbuilder")
        self.deckbuild_cb.setObjectName("overlayDeckbuildCheckbox")
        self.deckbuild_cb.setToolTip("Show Add / Cut Checklist, progress counter, and basic land deltas")
        self.deckbuild_cb.toggled.connect(self._on_changed)

        for cb in (self.draft_cb, self.match_cb, self.deckbuild_cb):
            modes_row.addWidget(cb)
        modes_row.addStretch(1)
        layout.addLayout(modes_row)

        self.active_only_cb = QCheckBox("Only show when MTGA or Coach is active")
        self.active_only_cb.setObjectName("overlayActiveOnlyCheckbox")
        self.active_only_cb.setToolTip("Automatically hide the overlay when you switch to another app")
        self.active_only_cb.toggled.connect(self._on_changed)
        layout.addWidget(self.active_only_cb)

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

        self.grid_layout_combo = QComboBox()
        self.grid_layout_combo.setObjectName("overlayGridLayoutCombo")
        self.grid_layout_combo.addItem("Deck Right (3×5)", "deck_right")
        self.grid_layout_combo.addItem("Deck Bottom (2×7)", "deck_bottom")
        self.grid_layout_combo.currentIndexChanged.connect(self._on_changed)
        form.addRow("Draft grid layout", self.grid_layout_combo)

        layout.addLayout(form)
        self.sync_from_settings()

    def sync_from_settings(self) -> None:
        """Load current persistent settings into widgets without firing redundant writes."""
        self._syncing = True
        try:
            s = self._settings
            enabled = bool(s.get("overlay_enabled", True))
            self.enable_cb.setChecked(enabled)
            self.draft_cb.setChecked(bool(s.get("overlay_draft", True)))
            self.match_cb.setChecked(bool(s.get("overlay_match", True)))
            self.deckbuild_cb.setChecked(bool(s.get("overlay_deckbuild", True)))
            self.active_only_cb.setChecked(bool(s.get("overlay_only_when_mtga_active", True)))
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
        s.set("overlay_enabled", self.enable_cb.isChecked(), save=False)
        s.set("overlay_draft", self.draft_cb.isChecked(), save=False)
        s.set("overlay_match", self.match_cb.isChecked(), save=False)
        s.set("overlay_deckbuild", self.deckbuild_cb.isChecked(), save=False)
        s.set("overlay_only_when_mtga_active", self.active_only_cb.isChecked(), save=False)
        s.set("overlay_opacity", round(pct / 100.0, 2), save=False)
        s.set("overlay_draft_detail", str(self.draft_detail_combo.currentData() or "compact"), save=False)
        s.set("overlay_grid_layout", str(self.grid_layout_combo.currentData() or "deck_right"), save=save)

    def _update_enabled_states(self, master_enabled: bool) -> None:
        for widget in (
            self.draft_cb,
            self.match_cb,
            self.deckbuild_cb,
            self.active_only_cb,
            self.opacity_slider,
            self.draft_detail_combo,
            self.grid_layout_combo,
        ):
            widget.setEnabled(master_enabled)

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
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        self.panel = VisualOverlaySettingsWidget(settings_obj=settings_obj, parent=self, auto_save=True)
        layout.addWidget(self.panel)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.accept)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
