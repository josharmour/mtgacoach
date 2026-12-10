"""Deterministic 16:9 safe-area and grid geometry for log-only overlay placement.

Provides clean fallback screen rectangles inside ``[0.0, 1.0]^2`` for Draft
pack cards (3x5 ``deck_right`` and 2x7 / 2x8 ``deck_bottom`` layouts, plus user
calibration bounds) and bottom hand-arc indicator bars in Match mode.
"""

from __future__ import annotations

import math

from arenamcp.overlay_models import OverlayRect

TARGET_ASPECT_16_9: float = 16.0 / 9.0

# Normalized 16:9 safe-area pack bounding boxes: (x, y, width, height)
_PACK_BOUNDS_DECK_RIGHT: tuple[float, float, float, float] = (0.145, 0.20, 0.580, 0.65)
_PACK_BOUNDS_DECK_BOTTOM: tuple[float, float, float, float] = (0.055, 0.16, 0.890, 0.48)

_VALID_LAYOUTS: frozenset[str] = frozenset({"deck_right", "deck_bottom"})


def compute_safe_area_16_9(aspect_ratio: float) -> tuple[float, float, float, float]:
    """Return the letterboxed/pillarboxed 16:9 safe frame ``(sx, sy, sw, sh)`` in ``[0, 1]^2``.

    - Standard 16:9 returns ``(0.0, 0.0, 1.0, 1.0)``.
    - Wider ratios (e.g. 21:9 ultrawide) pillarbox horizontally (``sx > 0``, ``sw < 1``).
    - Taller ratios (e.g. 16:10 or 4:3) letterbox vertically (``sy > 0``, ``sh < 1``).
    """
    try:
        ar = float(aspect_ratio)
    except (TypeError, ValueError):
        ar = TARGET_ASPECT_16_9
    if not math.isfinite(ar) or ar <= 0.0:
        ar = TARGET_ASPECT_16_9

    if abs(ar - TARGET_ASPECT_16_9) <= 1e-4:
        return (0.0, 0.0, 1.0, 1.0)

    if ar > TARGET_ASPECT_16_9:
        sw = TARGET_ASPECT_16_9 / ar
        sx = (1.0 - sw) * 0.5
        return (round(sx, 6), 0.0, round(sw, 6), 1.0)

    sh = ar / TARGET_ASPECT_16_9
    sy = (1.0 - sh) * 0.5
    return (0.0, round(sy, 6), 1.0, round(sh, 6))


def safe_to_client_rect(
    rx: float,
    ry: float,
    rw: float,
    rh: float,
    *,
    aspect_ratio: float = TARGET_ASPECT_16_9,
) -> OverlayRect:
    """Project a normalized 16:9 safe-area rectangle into client ``[0, 1]^2`` coordinates."""
    sx, sy, sw, sh = compute_safe_area_16_9(aspect_ratio)
    return OverlayRect(
        nx=sx + rx * sw,
        ny=sy + ry * sh,
        nw=rw * sw,
        nh=rh * sh,
    )


def _valid_custom_bounds(
    custom_bounds: tuple[float, float, float, float] | None,
) -> tuple[float, float, float, float] | None:
    if custom_bounds is None or len(custom_bounds) != 4:
        return None
    try:
        cx, cy, cw, ch = (float(v) for v in custom_bounds)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (cx, cy, cw, ch)):
        return None
    if cw <= 0.0 or ch <= 0.0:
        return None
    cx = max(0.0, min(1.0, cx))
    cy = max(0.0, min(1.0, cy))
    cw = max(0.01, min(1.0 - cx, cw))
    ch = max(0.01, min(1.0 - cy, ch))
    return (cx, cy, cw, ch)


def compute_draft_grid_rects(
    count: int,
    *,
    layout: str = "deck_right",
    aspect_ratio: float = TARGET_ASPECT_16_9,
    custom_bounds: tuple[float, float, float, float] | None = None,
) -> list[OverlayRect]:
    """Compute deterministic normalized card rects for a draft pack of ``count`` cards.

    Layouts:
    - ``"deck_right"``: 3 rows x 5 columns inside ``nx in [0.145, 0.725]``,
      ``ny in [0.20, 0.85]`` of the 16:9 safe area (right deck pane visible).
    - ``"deck_bottom"``: 2 rows x 7 columns (or 2 x 8 when ``count == 15``)
      across the wider upper pack strip when the deck pane is collapsed/bottom.
    - ``custom_bounds``: optional ``(nx, ny, nw, nh)`` calibration override in
      client coordinates.
    """
    n = max(0, int(count))
    if n == 0:
        return []

    norm_layout = str(layout or "deck_right").strip().lower()
    if norm_layout not in _VALID_LAYOUTS:
        norm_layout = "deck_right"

    if norm_layout == "deck_bottom":
        cols = 8 if n == 15 else 7
        base_rows = 2
        default_bounds = _PACK_BOUNDS_DECK_BOTTOM
    else:
        cols = 5
        base_rows = 3
        default_bounds = _PACK_BOUNDS_DECK_RIGHT

    rows = max(base_rows, math.ceil(n / cols))
    calibrated = _valid_custom_bounds(custom_bounds)

    if calibrated is not None:
        x0, y0, box_w, box_h = calibrated
        project = False
    else:
        x0, y0, box_w, box_h = default_bounds
        project = True

    cell_w = box_w / cols
    cell_h = box_h / rows
    gap_x = cell_w * 0.08
    gap_y = cell_h * 0.06
    card_w = cell_w - gap_x
    card_h = cell_h - gap_y

    rects: list[OverlayRect] = []
    for index in range(n):
        row = index // cols
        col = index % cols
        rx = x0 + col * cell_w + gap_x * 0.5
        ry = y0 + row * cell_h + gap_y * 0.5
        if project:
            rects.append(safe_to_client_rect(rx, ry, card_w, card_h, aspect_ratio=aspect_ratio))
        else:
            rects.append(OverlayRect(nx=rx, ny=ry, nw=card_w, nh=card_h))
    return rects


def compute_hand_slot_rect(
    hand_index: int,
    hand_total: int,
    *,
    aspect_ratio: float = TARGET_ASPECT_16_9,
) -> OverlayRect:
    """Return an approximate normalized bottom hand-arc indicator rect for ``hand_index``.

    Used in log-only coaching mode to place a subtle visual marker over a
    referenced card slot along the bottom hand fan.
    """
    total = max(1, int(hand_total))
    idx = max(0, min(total - 1, int(hand_index)))

    card_w = min(0.082, 0.56 / total)
    if total == 1:
        rx = 0.50 - card_w * 0.5
        t = 0.0
    else:
        span_w = min(0.62, total * card_w * 0.92 + card_w * 0.08)
        start_x = 0.50 - span_w * 0.5
        step = (span_w - card_w) / (total - 1)
        rx = start_x + idx * step
        t = (idx / (total - 1)) * 2.0 - 1.0  # -1.0 (left edge) .. +1.0 (right edge)

    arc_drop = abs(t) * 0.015
    ry = 0.855 + arc_drop
    rh = 0.135 - arc_drop
    return safe_to_client_rect(rx, ry, card_w, rh, aspect_ratio=aspect_ratio)
