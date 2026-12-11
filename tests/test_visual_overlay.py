"""Tests for Visual Coaching Overlay rendering, settings, auto-hide, calibrator,
and Phase 5 visual HUD modes.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication

from arenamcp import settings as settings_mod
from arenamcp.desktop.visual_overlay import (
    DraftGridCalibratorOverlay,
    VisualOverlaySettingsDialog,
    VisualOverlaySettingsWidget,
    VisualOverlayWindow,
)
from arenamcp.settings import SettingsManager


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolated_open_settings(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(settings_mod, "SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", path)
    settings_mod.reset_settings()
    yield
    settings_mod.reset_settings()


def Settings() -> SettingsManager:  # noqa: N802
    return SettingsManager(settings_mod.SETTINGS_FILE)


def _count_non_bg_pixels(image, bg: QColor) -> int:
    """Count pixels that differ from a solid background color (smoke check that painting occurred)."""
    bg_rgb = bg.rgb()
    changed = 0
    step = 4  # fast deterministic grid sample
    for y in range(0, image.height(), step):
        for x in range(0, image.width(), step):
            if image.pixel(x, y) != bg_rgb:
                changed += 1
    return changed


def _sample_draft_frame(*, pick_two: bool = False) -> dict[str, Any]:
    badges = [
        {
            "grp_id": 1001,
            "slot_index": 0,
            "name": "Sheoldred, Whispering One",
            "grade": "A+",
            "gih_wr": 0.642,
            "alsa": 1.4,
            "iwd": 0.084,
            "play_rate": 0.96,
            "role_tag": "Bomb",
            "rank": 1,
            "is_recommended": True,
            "pick_badge": "PICK #1" if pick_two else "BEST PICK",
            "lane_fit": "on_color",
            "reason": "Top bomb in set",
            "rect": None,
        },
        {
            "grp_id": 1002,
            "slot_index": 1,
            "name": "Lightning Strike",
            "grade": "B+",
            "gih_wr": 0.584,
            "alsa": 3.1,
            "iwd": 0.042,
            "play_rate": 0.89,
            "role_tag": "Removal",
            "rank": 2,
            "is_recommended": pick_two,
            "pick_badge": "PICK #2" if pick_two else "",
            "lane_fit": "on_color",
            "reason": "Premium instant removal",
            "rect": None,
        },
        {
            "grp_id": 1003,
            "slot_index": 2,
            "name": "Skybridge Lookout",
            "grade": "C+",
            "gih_wr": 0.541,
            "alsa": 6.2,
            "iwd": 0.004,
            "play_rate": 0.71,
            "role_tag": "Curve",
            "rank": 3,
            "is_recommended": False,
            "pick_badge": "",
            "lane_fit": "splash",
            "reason": "",
            "rect": None,
        },
        {
            "grp_id": 1004,
            "slot_index": 3,
            "name": "Rusty Relic",
            "grade": "D",
            "gih_wr": 0.491,
            "alsa": 10.4,
            "iwd": -0.032,
            "play_rate": 0.31,
            "role_tag": "Filler",
            "rank": 4,
            "is_recommended": False,
            "pick_badge": "",
            "lane_fit": "off_color",
            "reason": "",
            "rect": None,
        },
        {
            "grp_id": 1005,
            "slot_index": 4,
            "name": "Unplayable Curio",
            "grade": "F",
            "gih_wr": 0.442,
            "alsa": 13.1,
            "iwd": -0.068,
            "play_rate": 0.12,
            "role_tag": "Avoid",
            "rank": 5,
            "is_recommended": False,
            "pick_badge": "",
            "lane_fit": "open",
            "reason": "",
            "rect": None,
        },
    ]
    return {
        "mode": "draft",
        "seq": 7,
        "geometry_source": "grid",
        "expires_at": None,
        "screen_size": [1600, 900],
        "banner": {
            "title": "TRK P1P2 · Best: Sheoldred, Whispering One (A+ · 64.2%)",
            "subtitle": "BR Rakdos (59.3% WR) · Alt: Lightning Strike (B+)",
            "accent": "gold",
        },
        "draft_badges": badges,
        "match_highlights": [],
        "match_arrows": [],
        "match_callouts": [],
        "deckbuild_badges": [],
        "deckbuild_summary": None,
    }


def _sample_match_frame(*, include_hand_fallback: bool = True) -> dict[str, Any]:
    highlights: list[dict[str, Any]] = [
        {
            "instance_id": 412,
            "grp_id": 106620,
            "name": "Lightning Strike",
            "zone": "Hand",
            "role": "play",
            "label": "CAST",
            "source": "auto",
            "hand_index": 1,
            "hand_total": 5,
            "rect": {"nx": 0.34, "ny": 0.77, "nw": 0.085, "nh": 0.19},
        },
        {
            "instance_id": 509,
            "grp_id": 106690,
            "name": "Sheoldred, the Apocalypse",
            "zone": "Battlefield",
            "role": "target",
            "label": "TARGET",
            "source": "coach",
            "hand_index": None,
            "hand_total": None,
            "rect": {"nx": 0.44, "ny": 0.27, "nw": 0.085, "nh": 0.17},
        },
        {
            "instance_id": 601,
            "grp_id": 106710,
            "name": "Monastery Swiftspear",
            "zone": "Battlefield",
            "role": "attack",
            "label": "ATTACK",
            "source": "coach",
            "hand_index": None,
            "hand_total": None,
            "rect": {"nx": 0.25, "ny": 0.53, "nw": 0.085, "nh": 0.17},
        },
        {
            "instance_id": 602,
            "grp_id": 106711,
            "name": "Sentinel of the Nameless City",
            "zone": "Battlefield",
            "role": "block",
            "label": "BLOCK",
            "source": "coach",
            "hand_index": None,
            "hand_total": None,
            "rect": {"nx": 0.62, "ny": 0.53, "nw": 0.085, "nh": 0.17},
        },
    ]
    if include_hand_fallback:
        highlights.append(
            {
                "instance_id": 499,
                "grp_id": 106625,
                "name": "Mountain",
                "zone": "Hand",
                "role": "play",
                "label": "PLAY LAND",
                "source": "coach",
                "hand_index": 4,
                "hand_total": 5,
                "rect": None,
            }
        )
    return {
        "mode": "match",
        "seq": 14,
        "geometry_source": "bridge",
        "expires_at": None,
        "screen_size": [1600, 900],
        "banner": None,
        "draft_badges": [],
        "match_highlights": highlights,
        "match_arrows": [
            {
                "kind": "target",
                "from_instance_id": 412,
                "to_instance_id": 509,
                "to_anchor": "",
                "label": "3 dmg",
                "source": "auto",
                "from_rect": None,
                "to_rect": None,
                "to_point": None,
            },
            {
                "kind": "attack",
                "from_instance_id": 601,
                "to_instance_id": 0,
                "to_anchor": "opponent_face",
                "label": "LETHAL",
                "source": "coach",
                "from_rect": None,
                "to_rect": None,
                "to_point": None,
            },
            {
                "kind": "block",
                "from_instance_id": 602,
                "to_instance_id": 509,
                "to_anchor": "",
                "label": "TRADE",
                "source": "coach",
                "from_rect": None,
                "to_rect": None,
                "to_point": None,
            },
        ],
        "match_callouts": [
            {
                "kind": "cast",
                "card": "Lightning Strike",
                "target": "Sheoldred",
                "detail": "Kill before combat",
            },
            {"kind": "attack", "card": "Monastery Swiftspear", "target": "Opponent", "detail": "LETHAL"},
        ],
        "deckbuild_badges": [],
        "deckbuild_summary": None,
    }


def _sample_deckbuild_frame(*, ready: bool = False) -> dict[str, Any]:
    return {
        "mode": "deckbuild",
        "seq": 22,
        "geometry_source": "bridge",
        "expires_at": None,
        "screen_size": [1600, 900],
        "banner": None,
        "draft_badges": [],
        "match_highlights": [],
        "match_arrows": [],
        "match_callouts": [],
        "deckbuild_badges": []
        if ready
        else [
            {
                "grp_id": 2001,
                "name": "Cha'DIch Investigator",
                "action": "add",
                "delta": 2,
                "zone": "sideboard",
                "grade": "B+",
                "gih_wr": 0.579,
                "reason": "On-color bomb",
                "rect": {"nx": 0.08, "ny": 0.17, "nw": 0.095, "nh": 0.20},
            },
            {
                "grp_id": 2002,
                "name": "Torch the Tower",
                "action": "add",
                "delta": 1,
                "zone": "sideboard",
                "grade": "A-",
                "gih_wr": 0.608,
                "reason": "Premium removal",
                "rect": None,  # off-screen scrolled card -> appears in checklist
            },
            {
                "grp_id": 2003,
                "name": "Coastal Spy",
                "action": "cut",
                "delta": -1,
                "zone": "main_deck",
                "grade": "D",
                "gih_wr": 0.482,
                "reason": "off-color",
                "rect": {"nx": 0.20, "ny": 0.58, "nw": 0.095, "nh": 0.20},
            },
            {
                "grp_id": 2004,
                "name": "Goblin Raider",
                "action": "keep",
                "delta": 0,
                "zone": "main_deck",
                "grade": "B-",
                "gih_wr": 0.562,
                "reason": "",
                "rect": {"nx": 0.08, "ny": 0.58, "nw": 0.095, "nh": 0.20},
            },
        ],
        "deckbuild_summary": {
            "event": "QuickDraft_TRK",
            "archetype": "BR Rakdos",
            "current_total": 40 if ready else 37,
            "target_total": 40,
            "to_add": 0 if ready else 4,
            "to_cut": 0 if ready else 1,
            "land_deltas": [
                {"name": "Mountain", "current": 9 if ready else 7, "target": 9},
                {"name": "Swamp", "current": 8, "target": 8},
                {"name": "Island", "current": 0 if ready else 1, "target": 0},
            ],
            "selected_option": 0,
            "option_labels": ["Recommended: BR (17 lands)", "Alt: UR (17 lands)"],
        },
    }


# -- Settings defaults & clamping ---------------------------------------------


def test_overlay_settings_defaults_and_clamping():
    s = Settings()
    assert s.get("overlay_enabled") is True
    assert s.get("overlay_draft") is True
    assert s.get("overlay_match") is True
    assert s.get("overlay_deckbuild") is True
    assert s.get("overlay_only_when_mtga_active") is True
    assert s.get("overlay_opacity") == pytest.approx(0.92)
    assert s.get("overlay_draft_detail") == "compact"
    assert s.get("overlay_grid_layout") == "deck_right"
    assert s.get("overlay_grid_custom_rect") is None

    # Clamping bounds
    s.set("overlay_opacity", 0.1)
    assert s.get("overlay_opacity") == pytest.approx(0.50)
    s.set("overlay_opacity", 1.8)
    assert s.get("overlay_opacity") == pytest.approx(1.00)
    s.set("overlay_draft_detail", "detailed")
    assert s.get("overlay_draft_detail") == "detailed"
    s.set("overlay_draft_detail", "bogus")
    assert s.get("overlay_draft_detail") == "compact"
    s.set("overlay_grid_layout", "deck_bottom")
    assert s.get("overlay_grid_layout") == "deck_bottom"
    s.set("overlay_grid_layout", "bogus")
    assert s.get("overlay_grid_layout") == "deck_right"
    s.set("overlay_grid_custom_rect", [0.1, 0.2, 0.6, 0.6])
    assert s.get("overlay_grid_custom_rect") == [0.1, 0.2, 0.6, 0.6]
    s.set("overlay_grid_custom_rect", [0.1, 0.2])  # invalid length -> None
    assert s.get("overlay_grid_custom_rect") is None


# -- VisualOverlayWindow flags, painting, auto-hide & adaptive timer ----------


def test_visual_overlay_window_flags_and_offscreen_render_modes(qapp):
    s = Settings()
    overlay = VisualOverlayWindow(settings=s)
    try:
        flags = overlay.windowFlags()
        assert bool(flags & Qt.WindowType.FramelessWindowHint)
        assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
        assert bool(flags & Qt.WindowType.Tool)
        assert bool(flags & Qt.WindowType.WindowTransparentForInput)
        assert bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus)
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        if hasattr(Qt.WidgetAttribute, "WA_MacAlwaysShowToolWindow"):
            assert overlay.testAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow) is True

        bg = QColor.fromRgb(18, 22, 30, 255)

        # Draft compact + detailed + PickTwo + deck_bottom
        overlay.set_frame(_sample_draft_frame(pick_two=False))
        img_draft = overlay.render_to_image(1600, 900, background_color=bg)
        assert (img_draft.width(), img_draft.height()) == (1600, 900)
        assert _count_non_bg_pixels(img_draft, bg) > 2000

        s.set("overlay_draft_detail", "detailed")
        s.set("overlay_grid_layout", "deck_bottom")
        overlay.reload_settings()
        overlay.set_frame(_sample_draft_frame(pick_two=True))
        img_draft_det = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels(img_draft_det, bg) > 2500

        # Match mode (highlights + arrows + callout strip + hand fallback)
        overlay.set_frame(_sample_match_frame())
        img_match = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels(img_match, bg) > 1500

        # Deckbuilder mode (badges + land delta bar + checklist + ready state)
        overlay.set_frame(_sample_deckbuild_frame(ready=False))
        img_db = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels(img_db, bg) > 2000

        overlay.set_frame(_sample_deckbuild_frame(ready=True))
        img_db_ready = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels(img_db_ready, bg) > 500

        # None mode draws nothing
        overlay.clear_frame()
        img_none = overlay.render_to_image(800, 450, background_color=bg)
        assert _count_non_bg_pixels(img_none, bg) == 0
    finally:
        overlay.close()


def test_visual_overlay_auto_hide_and_adaptive_tracking_timer(qapp, monkeypatch):
    from arenamcp.desktop import visual_overlay as vo

    s = Settings()
    rect_state: dict[str, Any] = {"rect": (100, 80, 1600, 900), "fg": True}
    monkeypatch.setattr(vo, "get_mtga_client_rect", lambda *_a, **_kw: rect_state["rect"])
    monkeypatch.setattr(vo, "is_mtga_or_coach_foreground", lambda *_a, **_kw: rect_state["fg"])

    fake_mono = [100.0]
    monkeypatch.setattr(vo.time, "monotonic", lambda: fake_mono[0])

    overlay = VisualOverlayWindow(settings=s)
    try:
        overlay.set_frame(_sample_match_frame())
        assert overlay.should_be_visible() is True
        assert overlay.isVisible() is True
        assert overlay.geometry().x() == 100
        assert overlay.geometry().y() == 80
        # Rect just changed from None -> (100,80,1600,900): moving cadence (20 Hz / 50 ms)
        assert overlay.is_tracking_active is True
        assert overlay.tracking_interval_ms == VisualOverlayWindow._POLL_MOVING_MS

        # Stationary after hold window -> drops to 4 Hz (250 ms)
        fake_mono[0] += 1.0
        overlay._poll_window_tracking()
        assert overlay.tracking_interval_ms == VisualOverlayWindow._POLL_STATIONARY_MS

        # Window moves -> ramps back to 20 Hz (50 ms)
        rect_state["rect"] = (140, 100, 1600, 900)
        overlay._poll_window_tracking()
        assert overlay.tracking_interval_ms == VisualOverlayWindow._POLL_MOVING_MS
        assert overlay.geometry().x() == 140

        # Foreground switches to Chrome -> auto-hides while only_when_mtga_active is True
        rect_state["fg"] = False
        overlay._poll_window_tracking()
        assert overlay.should_be_visible() is False
        assert overlay.isVisible() is False

        # Turning off only_when_mtga_active allows showing again
        s.set("overlay_only_when_mtga_active", False)
        overlay.reload_settings()
        assert overlay.should_be_visible() is True
        assert overlay.isVisible() is True

        # Per-mode disable hides match overlay
        s.set("overlay_match", False)
        overlay.reload_settings()
        assert overlay.should_be_visible() is False
        assert overlay.isVisible() is False
        s.set("overlay_match", True)
        overlay.reload_settings()
        assert overlay.isVisible() is True

        # Expired TTL auto-hides
        expired_frame = _sample_match_frame()
        expired_frame["expires_at"] = time.time() - 5.0
        overlay.set_frame(expired_frame)
        assert overlay.should_be_visible() is False
        assert overlay.isVisible() is False

        # MTGA closed -> hides AND pauses tracking timer completely
        overlay.set_frame(_sample_match_frame())
        assert overlay.is_tracking_active is True
        rect_state["rect"] = None
        overlay._poll_window_tracking()
        assert overlay.isVisible() is False
        assert overlay.is_tracking_active is False

        # Master disable pauses tracking timer completely
        rect_state["rect"] = (100, 80, 1600, 900)
        overlay.set_frame(_sample_match_frame())
        assert overlay.is_tracking_active is True
        overlay.set_enabled(False)
        assert overlay.isVisible() is False
        assert overlay.is_tracking_active is False
    finally:
        overlay.close()


def test_visual_overlay_skips_focus_stealing_raise_on_darwin_and_keeps_it_on_win32(qapp, monkeypatch):
    from arenamcp.desktop import visual_overlay as vo

    s = Settings()
    s.set("overlay_only_when_mtga_active", False)
    monkeypatch.setattr(vo, "get_mtga_client_rect", lambda *_a, **_kw: (100, 80, 1600, 900))
    monkeypatch.setattr(vo, "is_mtga_or_coach_foreground", lambda *_a, **_kw: False)

    applied: list[bool] = []
    monkeypatch.setattr(vo, "apply_click_through", lambda _w: applied.append(True) or True)

    # macOS: must NOT call QWidget.raise_() (which activates the Coach app & steals focus)
    monkeypatch.setattr(vo.sys, "platform", "darwin")
    overlay_mac = VisualOverlayWindow(settings=s)
    raise_calls_mac: list[bool] = []
    monkeypatch.setattr(overlay_mac, "raise_", lambda: raise_calls_mac.append(True))
    try:
        overlay_mac.set_frame(_sample_match_frame())
        assert overlay_mac.isVisible() is True
        assert raise_calls_mac == []
        assert len(applied) >= 1
    finally:
        overlay_mac.close()

    # Opposite-decision control (Windows): still calls raise_() alongside apply_click_through()
    applied.clear()
    monkeypatch.setattr(vo.sys, "platform", "win32")
    overlay_win = VisualOverlayWindow(settings=s)
    raise_calls_win: list[bool] = []
    monkeypatch.setattr(overlay_win, "raise_", lambda: raise_calls_win.append(True))
    try:
        overlay_win.set_frame(_sample_match_frame())
        assert overlay_win.isVisible() is True
        assert raise_calls_win == [True]
        assert len(applied) >= 1
    finally:
        overlay_win.close()


# -- Settings Widget & Dialog integration -------------------------------------


def test_visual_overlay_settings_widget_and_dialog_controls(qapp):
    s = Settings()
    widget = VisualOverlaySettingsWidget(settings_obj=s)
    overlay = VisualOverlayWindow(settings=s)
    widget.settingsChanged.connect(overlay.reload_settings)
    try:
        assert widget.enable_cb.isChecked() is True
        widget.opacity_slider.setValue(75)
        widget.draft_detail_combo.setCurrentIndex(1)
        widget.grid_layout_combo.setCurrentIndex(1)
        assert s.get("overlay_opacity") == pytest.approx(0.75)
        assert s.get("overlay_draft_detail") == "detailed"
        assert s.get("overlay_grid_layout") == "deck_bottom"
        assert overlay._opacity == pytest.approx(0.75)
        assert overlay._draft_detail == "detailed"
        assert overlay._grid_layout == "deck_bottom"

        dlg = VisualOverlaySettingsDialog(settings_obj=s)
        assert dlg.panel.opacity_slider.value() == 75
        dlg.close()
    finally:
        widget.close()
        overlay.close()


def test_single_pick_pack_with_runner_up_badge_not_misclassified_as_pick_two(qapp, monkeypatch):
    """Single-pick packs where overlay_models sets pick_badge='#2' on the runner-up
    must stay single-pick (rendering BEST PICK + #2 runner-up, never PickTwo dual).
    """
    s = Settings()
    overlay = VisualOverlayWindow(settings=s)
    try:
        frame = _sample_draft_frame(pick_two=False)
        # Exact overlay_models.build_draft_overlay_frame(..., pick_two=False, runner_up_id=...) shape:
        frame["draft_badges"][1]["pick_badge"] = "#2"
        frame["draft_badges"][1]["is_recommended"] = False

        captured_calls: list[dict[str, Any]] = []
        orig = overlay._paint_draft_card

        def _spy(painter, badge, card_rect, *, banner_bottom, pick_two_dual, rec_ordinal):
            captured_calls.append(
                {
                    "name": badge["name"],
                    "is_rec": badge["is_recommended"],
                    "pick_two_dual": pick_two_dual,
                    "rec_ordinal": rec_ordinal,
                }
            )
            return orig(
                painter,
                badge,
                card_rect,
                banner_bottom=banner_bottom,
                pick_two_dual=pick_two_dual,
                rec_ordinal=rec_ordinal,
            )

        monkeypatch.setattr(overlay, "_paint_draft_card", _spy)
        overlay.set_frame(frame)
        overlay.render_to_image(1600, 900)
        assert captured_calls
        assert all(c["pick_two_dual"] is False for c in captured_calls)

        # True PickTwoDraft (2 recommended cards) still activates pick_two_dual
        captured_calls.clear()
        overlay.set_frame(_sample_draft_frame(pick_two=True))
        overlay.render_to_image(1600, 900)
        assert captured_calls
        assert all(c["pick_two_dual"] is True for c in captured_calls)
    finally:
        overlay.close()


def test_overlay_tracking_converts_physical_win32_rect_to_logical(qapp, monkeypatch):
    from arenamcp.desktop import visual_overlay as vo

    s = Settings()
    monkeypatch.setattr(vo, "get_mtga_client_rect", lambda *_a, **_kw: (150, 90, 1920, 1080))
    monkeypatch.setattr(vo, "is_mtga_or_coach_foreground", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        vo,
        "physical_rect_to_logical",
        lambda rect: (rect[0] * 2 // 3, rect[1] * 2 // 3, rect[2] * 2 // 3, rect[3] * 2 // 3),
    )

    overlay = VisualOverlayWindow(settings=s)
    try:
        overlay.set_frame(_sample_match_frame())
        g = overlay.geometry()
        assert (g.x(), g.y(), g.width(), g.height()) == (100, 60, 1280, 720)
    finally:
        overlay.close()


def test_deckbuild_checklist_deduplicates_multi_copy_bridge_tiles():
    badges = [
        {"grp_id": 2001, "name": "Cha'DIch Investigator", "action": "add", "delta": 1, "grade": "B+"},
        {"grp_id": 2001, "name": "Cha'DIch Investigator", "action": "add", "delta": 1, "grade": ""},
        {"grp_id": 2001, "name": "Cha'DIch Investigator", "action": "add", "delta": 1, "grade": "B+"},
        {"grp_id": 2002, "name": "Torch the Tower", "action": "add", "delta": 1, "grade": "A-"},
        {"grp_id": 2003, "name": "Coastal Spy", "action": "cut", "delta": -1, "reason": "off-color"},
        {"grp_id": 2003, "name": "Coastal Spy", "action": "cut", "delta": -1, "reason": ""},
    ]
    adds = VisualOverlayWindow._aggregate_deckbuild_checklist_items(badges, "add")
    cuts = VisualOverlayWindow._aggregate_deckbuild_checklist_items(badges, "cut")
    assert len(adds) == 2
    assert adds[0]["grp_id"] == 2001 and adds[0]["delta"] == 3 and adds[0]["grade"] == "B+"
    assert adds[1]["grp_id"] == 2002 and adds[1]["delta"] == 1
    assert len(cuts) == 1
    assert cuts[0]["grp_id"] == 2003 and cuts[0]["delta"] == -2 and cuts[0]["reason"] == "off-color"


def test_match_arrow_draws_reticle_when_bridge_provides_both_anchor_and_point(qapp):
    """Bridge anchors supply both to_anchor and to_point; the face reticle must still render."""
    s = Settings()
    overlay = VisualOverlayWindow(settings=s)
    try:
        bg = QColor.fromRgb(18, 22, 30, 255)
        frame = {
            "mode": "match",
            "seq": 30,
            "geometry_source": "bridge",
            "match_highlights": [
                {
                    "instance_id": 601,
                    "grp_id": 106710,
                    "name": "Monastery Swiftspear",
                    "zone": "Battlefield",
                    "role": "attack",
                    "label": "ATTACK",
                    "source": "coach",
                    "rect": {"nx": 0.25, "ny": 0.55, "nw": 0.085, "nh": 0.17},
                }
            ],
            "match_arrows": [
                {
                    "kind": "attack",
                    "from_instance_id": 601,
                    "to_instance_id": 0,
                    "to_anchor": "opponent_face",
                    "label": "LETHAL",
                    "source": "coach",
                    "to_point": {"nx": 0.55, "ny": 0.14},
                }
            ],
        }
        overlay.set_frame(frame)
        img = overlay.render_to_image(1600, 900, background_color=bg)
        # Verify pixels exist on the reticle ring perimeter (radius 18px) around (0.55*1600=880, 0.14*900=126),
        # specifically on the far side of the reticle (+18px right of arrowhead tip) where only the reticle paints.
        cx, cy = int(0.55 * 1600), int(0.14 * 900)
        assert img.pixel(cx + 17, cy) != bg.rgb()
    finally:
        overlay.close()


def _count_non_bg_pixels_in_band(image, bg: QColor, y_start: int, y_end: int) -> int:
    bg_rgb = bg.rgb()
    changed = 0
    for y in range(max(0, y_start), min(image.height(), y_end), 4):
        for x in range(0, image.width(), 4):
            if image.pixel(x, y) != bg_rgb:
                changed += 1
    return changed


def test_log_only_callout_suppresses_guessed_multi_card_hand_slot_but_keeps_single_and_bridge_rects(
    qapp, monkeypatch
):
    """Multi-card log-only frames must NOT paint guessed bottom hand-slot badges over wrong cards.

    1-card log-only hands, bridge-rect hands, and explicit opt-in DO paint their card indicators.
    """
    s = Settings()
    overlay = VisualOverlayWindow(settings=s)
    bg = QColor.fromRgb(18, 22, 30, 255)
    try:
        hand_slot_calls: list[str] = []
        orig_hand_slot = overlay._paint_hand_slot_indicator

        def _spy_hand_slot(painter, hl, slot_rect, *, viewport_w):
            hand_slot_calls.append(str(hl.get("name") or ""))
            return orig_hand_slot(painter, hl, slot_rect, viewport_w=viewport_w)

        monkeypatch.setattr(overlay, "_paint_hand_slot_indicator", _spy_hand_slot)

        # 1. Multi-card log-only callout frame (hand_total=5, rect=None):
        #    top Board Callout Strip paints, bottom hand band stays completely clean.
        multi_frame = {
            "mode": "match",
            "seq": 40,
            "geometry_source": "callout",
            "match_callouts": [{"kind": "play_land", "card": "Swamp", "target": "", "detail": ""}],
            "match_highlights": [
                {
                    "instance_id": 101,
                    "grp_id": 1001,
                    "name": "Swamp",
                    "zone": "Hand",
                    "role": "play",
                    "label": "PLAY LAND",
                    "source": "coach",
                    "hand_index": 4,
                    "hand_total": 5,
                    "rect": None,
                }
            ],
            "match_arrows": [],
        }
        overlay.set_frame(multi_frame)
        img_multi = overlay.render_to_image(1600, 900, background_color=bg)
        assert hand_slot_calls == []
        assert _count_non_bg_pixels_in_band(img_multi, bg, 0, 140) > 100  # top callout strip painted
        assert _count_non_bg_pixels_in_band(img_multi, bg, int(0.80 * 900), 900) == 0

        # 2. Single-card log-only frame (hand_total=1, rect=None): bottom hand-slot indicator IS drawn.
        single_frame = {
            **multi_frame,
            "seq": 41,
            "match_highlights": [
                {
                    **multi_frame["match_highlights"][0],
                    "hand_index": 0,
                    "hand_total": 1,
                }
            ],
        }
        overlay.set_frame(single_frame)
        img_single = overlay.render_to_image(1600, 900, background_color=bg)
        assert hand_slot_calls == ["Swamp"]
        assert _count_non_bg_pixels_in_band(img_single, bg, int(0.80 * 900), 900) > 50

        # 3. Multi-card bridge-rect frame (hand_total=5, rect present): draws exact card glow + pill.
        hand_slot_calls.clear()
        pill_calls: list[str] = []
        orig_pill = overlay._paint_match_highlight_pill

        def _spy_pill(painter, hl, card_rect, *, min_y, viewport_w):
            pill_calls.append(str(hl.get("name") or ""))
            return orig_pill(painter, hl, card_rect, min_y=min_y, viewport_w=viewport_w)

        monkeypatch.setattr(overlay, "_paint_match_highlight_pill", _spy_pill)
        bridge_frame = {
            **multi_frame,
            "seq": 42,
            "geometry_source": "bridge",
            "match_highlights": [
                {
                    **multi_frame["match_highlights"][0],
                    "rect": {"nx": 0.20, "ny": 0.80, "nw": 0.08, "nh": 0.16},
                }
            ],
        }
        overlay.set_frame(bridge_frame)
        img_bridge = overlay.render_to_image(1600, 900, background_color=bg)
        assert hand_slot_calls == []
        assert pill_calls == ["Swamp"]
        assert _count_non_bg_pixels_in_band(img_bridge, bg, int(0.76 * 900), 900) > 100

        # 4. Explicit opt-in setting enables guessed multi-card hand slots when requested.
        s.set("overlay_guessed_hand_slots", True, save=False)
        overlay.reload_settings()
        overlay.set_frame(multi_frame)
        img_opt_in = overlay.render_to_image(1600, 900, background_color=bg)
        assert hand_slot_calls == ["Swamp"]
        assert _count_non_bg_pixels_in_band(img_opt_in, bg, int(0.80 * 900), 900) > 50
    finally:
        overlay.close()


# -- Phase 4: Interactive 2-Corner Grid Calibrator & Settings UI --------------


def _count_non_bg_pixels_in_rect(image, bg: QColor, x0: int, y0: int, x1: int, y1: int, step: int = 2) -> int:
    bg_rgb = bg.rgb()
    changed = 0
    for y in range(max(0, y0), min(image.height(), y1), step):
        for x in range(max(0, x0), min(image.width(), x1), step):
            if image.pixel(x, y) != bg_rgb:
                changed += 1
    return changed


def _mean_luma_in_rect(image, x0: int, y0: int, x1: int, y1: int, step: int = 2) -> float:
    total = 0.0
    count = 0
    for y in range(max(0, y0), min(image.height(), y1), step):
        for x in range(max(0, x0), min(image.width(), x1), step):
            c = image.pixelColor(x, y)
            total += 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
            count += 1
    return total / max(1, count)


def _send_drag(widget: DraftGridCalibratorOverlay, p0: QPointF, p1: QPointF) -> None:
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        p0,
        p0,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    move = QMouseEvent(
        QEvent.Type.MouseMove,
        p1,
        p1,
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        p1,
        p1,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mousePressEvent(press)
    widget.mouseMoveEvent(move)
    widget.mouseReleaseEvent(release)


def test_draft_grid_calibrator_interactive_drag_save_and_cancel(qapp, monkeypatch):
    from arenamcp.desktop import visual_overlay as vo

    # 1. Locks onto MTGA client rect via get_mtga_client_rect + physical_rect_to_logical
    monkeypatch.setattr(vo, "get_mtga_client_rect", lambda *_a, **_kw: (100, 50, 1000, 500))
    monkeypatch.setattr(vo, "physical_rect_to_logical", lambda r: r)

    cal = DraftGridCalibratorOverlay(layout="deck_right")
    try:
        # Must be interactive (NOT click-through!)
        flags = cal.windowFlags()
        assert bool(flags & Qt.WindowType.FramelessWindowHint)
        assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
        assert not bool(flags & Qt.WindowType.WindowTransparentForInput)
        assert cal.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is False
        assert cal.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True
        assert (cal.geometry().x(), cal.geometry().y(), cal.geometry().width(), cal.geometry().height()) == (
            100,
            50,
            1000,
            500,
        )
        assert cal.save_btn.isEnabled() is False

        # Drag from (150, 100) to (750, 425) on 1000x500 -> [0.15, 0.2, 0.6, 0.65]
        _send_drag(cal, QPointF(150.0, 100.0), QPointF(750.0, 425.0))
        assert cal.current_bounds == [0.15, 0.2, 0.6, 0.65]
        assert cal.save_btn.isEnabled() is True

        bg = QColor(20, 24, 32)
        img = cal.render_to_image(1000, 500, background_color=bg)
        assert _count_non_bg_pixels(img, bg) > 2000

        # Enter key emits calibrationSaved with rounded normalized bounds
        saved: list[list[float]] = []
        cal.calibrationSaved.connect(saved.append)
        cal.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
        assert saved == [[0.15, 0.2, 0.6, 0.65]]
    finally:
        cal.close()

    # 2. Fallback centered canvas when MTGA isn't found + deck_bottom 2x7 + Esc cancel
    monkeypatch.setattr(vo, "get_mtga_client_rect", lambda *_a, **_kw: None)
    cal2 = DraftGridCalibratorOverlay(layout="deck_bottom")
    try:
        assert cal2.width() >= 640 and cal2.height() >= 360
        _send_drag(cal2, QPointF(80.0, 100.0), QPointF(880.0, 460.0))
        assert cal2.current_bounds is not None
        img2 = cal2.render_to_image(1280, 720, background_color=QColor(20, 24, 32))
        assert _count_non_bg_pixels(img2, QColor(20, 24, 32)) > 2000

        cancelled: list[bool] = []
        cal2.calibrationCancelled.connect(lambda: cancelled.append(True))
        cal2.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
        assert cancelled == [True]
    finally:
        cal2.close()

    # 3. Double-click and Save Grid button both emit calibrationSaved
    cal3 = DraftGridCalibratorOverlay(layout="deck_right", initial_bounds=[0.14, 0.2, 0.58, 0.65])
    try:
        saved3: list[list[float]] = []
        cal3.calibrationSaved.connect(saved3.append)
        cal3.save_btn.click()
        assert saved3 == [[0.14, 0.2, 0.58, 0.65]]
    finally:
        cal3.close()


def test_visual_overlay_settings_widget_calibrate_reset_and_constructed_diff(qapp, monkeypatch):
    from arenamcp.desktop import visual_overlay as vo

    monkeypatch.setattr(vo, "get_mtga_client_rect", lambda *_a, **_kw: (0, 0, 1000, 500))
    monkeypatch.setattr(vo, "physical_rect_to_logical", lambda r: r)

    s = Settings()
    s.set("overlay_grid_custom_rect", None, save=False)
    s.set("overlay_constructed_diff", False, save=False)

    widget = VisualOverlaySettingsWidget(settings_obj=s)
    changed_count: list[int] = []
    widget.settingsChanged.connect(lambda: changed_count.append(1))
    try:
        assert widget.grid_status_label.text() == "Preset default"
        assert widget.reset_grid_btn.isEnabled() is False
        assert widget.constructed_diff_cb.isChecked() is False

        # Clicking Calibrate Grid... opens DraftGridCalibratorOverlay and saves custom bounds
        widget.calibrate_grid_btn.click()
        cal = widget._calibrator
        assert isinstance(cal, DraftGridCalibratorOverlay)
        _send_drag(cal, QPointF(120.0, 100.0), QPointF(720.0, 400.0))
        cal.save_btn.click()

        assert s.get("overlay_grid_custom_rect") == [0.12, 0.2, 0.6, 0.6]
        assert widget.grid_status_label.text() == "Custom calibrated"
        assert widget.reset_grid_btn.isEnabled() is True
        assert len(changed_count) == 1

        # Clicking Reset clears custom rect back to None and emits settingsChanged
        widget.reset_grid_btn.click()
        assert s.get("overlay_grid_custom_rect") is None
        assert widget.grid_status_label.text() == "Preset default"
        assert widget.reset_grid_btn.isEnabled() is False
        assert len(changed_count) == 2

        # Opt-in Constructed Deck Editor diff checkbox persists via s.get / s.set
        widget.constructed_diff_cb.setChecked(True)
        assert s.get("overlay_constructed_diff", False) is True
        assert len(changed_count) == 3
        widget.constructed_diff_cb.setChecked(False)
        assert s.get("overlay_constructed_diff", False) is False
    finally:
        if widget._calibrator is not None:
            widget._calibrator.close()
        widget.close()


# -- Phase 5.1: Cockpit Status Pill, cue_opacity, Softer Auto Weight & Alerts -


def test_match_visibility_with_only_cockpit_or_decision_cues(qapp, monkeypatch):
    from arenamcp.desktop import visual_overlay as vo

    monkeypatch.setattr(vo, "get_mtga_client_rect", lambda *_a, **_kw: (0, 0, 1600, 900))
    monkeypatch.setattr(vo, "is_mtga_or_coach_foreground", lambda *_a, **_kw: True)

    s = Settings()
    overlay = VisualOverlayWindow(settings=s)
    try:
        # Completely empty match frame has no cues -> stays hidden
        overlay.set_frame({"mode": "match", "seq": 1})
        assert overlay._has_active_mode() is False
        assert overlay.should_be_visible() is False

        # Each standalone Phase 5 cue keeps a mode="match" frame visible
        for cue_patch in (
            {"status_pill": {"label": "LIVE", "detail": "Thinking", "accent": "cyan", "state": "thinking"}},
            {
                "decision_chip": {
                    "kind": "pass",
                    "label": "PASS",
                    "detail": "Hold instant",
                    "placement": "bottom_right",
                }
            },
            {"danger_chip": {"kind": "warning", "label": "LETHAL CRACKBACK", "detail": "Hold 1 blocker"}},
            {"banner": {"title": "⚠ AUTO PAUSED — Your Click Needed", "accent": "amber"}},
        ):
            overlay.set_frame({"mode": "match", "seq": 2, **cue_patch})
            assert overlay._has_active_mode() is True
            assert overlay.should_be_visible() is True
    finally:
        overlay.close()


def test_cue_opacity_fades_match_cues_while_keeping_status_pill_and_banner_crisp(qapp):
    s = Settings()
    s.set("overlay_opacity", 1.0, save=False)
    overlay = VisualOverlayWindow(settings=s)
    bg = QColor(20, 24, 32)
    try:
        base_frame = {
            "mode": "match",
            "seq": 50,
            "geometry_source": "bridge",
            "status_pill": {
                "label": "LIVE",
                "detail": "Waiting priority",
                "accent": "green",
                "state": "active",
                "position": "top_left",
            },
            "banner": {
                "title": "⚠ AUTO PAUSED — Your Click Needed",
                "subtitle": "Modal spell on stack",
                "accent": "crimson",
            },
            "match_highlights": [
                {
                    "instance_id": 10,
                    "name": "Lightning Strike",
                    "zone": "Hand",
                    "role": "play",
                    "label": "CAST",
                    "source": "auto",
                    "rect": {"nx": 0.40, "ny": 0.72, "nw": 0.10, "nh": 0.20},
                }
            ],
            "match_arrows": [],
            "match_callouts": [],
        }

        # cue_opacity = 0.0 -> match card highlight disappears completely, status_pill & banner stay crisp!
        overlay.set_frame({**base_frame, "cue_opacity": 0.0})
        img_zero = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels_in_rect(img_zero, bg, 10, 10, 320, 60) > 100  # top_left status_pill
        assert _count_non_bg_pixels_in_rect(img_zero, bg, 500, 10, 1100, 75) > 200  # top banner
        assert _count_non_bg_pixels_in_rect(img_zero, bg, 600, 600, 860, 860) == 0  # card highlight hidden

        # cue_opacity = 0.55 vs 1.0 -> card highlight is measurably dimmer at 0.55, status pill identical
        overlay.set_frame({**base_frame, "cue_opacity": 0.55})
        img_fade = overlay.render_to_image(1600, 900, background_color=bg)
        overlay.set_frame({**base_frame, "cue_opacity": 1.0})
        img_full = overlay.render_to_image(1600, 900, background_color=bg)

        luma_fade = _mean_luma_in_rect(img_fade, 635, 640, 805, 835)
        luma_full = _mean_luma_in_rect(img_full, 635, 640, 805, 835)
        assert luma_full > luma_fade > _mean_luma_in_rect(img_zero, 635, 640, 805, 835)
        assert _mean_luma_in_rect(img_fade, 14, 14, 220, 44) == pytest.approx(
            _mean_luma_in_rect(img_full, 14, 14, 220, 44), abs=0.5
        )

        # Verify top_right and bottom_left status_pill placements also paint cleanly
        for pos, box in (
            ("top_right", (1300, 10, 1595, 55)),
            ("bottom_left", (10, 845, 320, 895)),
        ):
            overlay.set_frame(
                {
                    "mode": "match",
                    "seq": 51,
                    "status_pill": {
                        "label": "THINKING",
                        "detail": "Line search",
                        "state": "thinking",
                        "position": pos,
                    },
                }
            )
            img_pos = overlay.render_to_image(1600, 900, background_color=bg)
            assert _count_non_bg_pixels_in_rect(img_pos, bg, *box) > 80
    finally:
        overlay.close()


def test_auto_source_uses_softer_card_glow_than_manual_coach(qapp, monkeypatch):
    s = Settings()
    overlay = VisualOverlayWindow(settings=s)
    try:
        glow_calls: list[dict[str, Any]] = []
        orig_glow = overlay._draw_card_glow

        def _spy_glow(painter, rect, color, *, inner_width=2.2, radius=8.0, fill_tint=0, soft=False):
            glow_calls.append({"inner_width": inner_width, "fill_tint": fill_tint, "soft": soft})
            return orig_glow(
                painter, rect, color, inner_width=inner_width, radius=radius, fill_tint=fill_tint, soft=soft
            )

        monkeypatch.setattr(overlay, "_draw_card_glow", _spy_glow)
        overlay.set_frame(
            {
                "mode": "match",
                "seq": 55,
                "geometry_source": "bridge",
                "match_highlights": [
                    {
                        "instance_id": 1,
                        "name": "Lightning Strike",
                        "zone": "Hand",
                        "role": "play",
                        "label": "CAST",
                        "source": "auto",
                        "rect": {"nx": 0.25, "ny": 0.72, "nw": 0.08, "nh": 0.16},
                    },
                    {
                        "instance_id": 2,
                        "name": "Sheoldred",
                        "zone": "Battlefield",
                        "role": "attack",
                        "label": "ATTACK",
                        "source": "coach",
                        "rect": {"nx": 0.55, "ny": 0.48, "nw": 0.08, "nh": 0.16},
                    },
                ],
            }
        )
        overlay.render_to_image(1600, 900)
        assert len(glow_calls) == 2
        assert glow_calls[0] == {"inner_width": 1.4, "fill_tint": 8, "soft": True}
        assert glow_calls[1] == {"inner_width": 1.8, "fill_tint": 18, "soft": False}
    finally:
        overlay.close()


# -- Phase 5.2: Callout Strip Fix, Hand Pill De-Overlap, Steps & Decision Chips


def test_callout_strip_hidden_on_full_bridge_coverage_and_shown_for_missing_or_log_only(qapp):
    s = Settings()
    overlay = VisualOverlayWindow(settings=s)
    bg = QColor(20, 24, 32)
    try:
        full_hl = [
            {
                "instance_id": 412,
                "name": "Lightning Strike",
                "zone": "Hand",
                "role": "play",
                "label": "CAST",
                "rect": {"nx": 0.34, "ny": 0.77, "nw": 0.085, "nh": 0.19},
            }
        ]
        matching_callouts = [{"kind": "cast", "card": "Lightning Strike", "target": "Opp", "detail": "3 dmg"}]
        offboard_callouts = [{"kind": "cast", "card": "Flashback Bolt", "target": "Opp", "detail": "From GY"}]

        # Full bridge coverage -> strip hidden!
        assert (
            VisualOverlayWindow._should_show_match_callout_strip("bridge", full_hl, matching_callouts)
            is False
        )
        overlay.set_frame(
            {
                "mode": "match",
                "seq": 60,
                "geometry_source": "bridge",
                "banner": None,
                "match_highlights": full_hl,
                "match_callouts": matching_callouts,
            }
        )
        img_hidden = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels_in_band(img_hidden, bg, 0, 80) == 0

        # Off-board callout -> strip shown!
        assert (
            VisualOverlayWindow._should_show_match_callout_strip("bridge", full_hl, offboard_callouts) is True
        )
        overlay.set_frame(
            {
                "mode": "match",
                "seq": 61,
                "geometry_source": "bridge",
                "banner": None,
                "match_highlights": full_hl,
                "match_callouts": offboard_callouts,
            }
        )
        img_offboard = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels_in_band(img_offboard, bg, 0, 80) > 100

        # Missing rect on a highlight -> strip shown!
        missing_hl = [*full_hl, {"instance_id": 499, "name": "Mountain", "zone": "Hand", "rect": None}]
        assert (
            VisualOverlayWindow._should_show_match_callout_strip("bridge", missing_hl, matching_callouts)
            is True
        )

        # Non-bridge (log-only callout) -> strip shown!
        assert (
            VisualOverlayWindow._should_show_match_callout_strip("callout", full_hl, matching_callouts)
            is True
        )
    finally:
        overlay.close()


def test_hand_pills_lift_above_cards_and_never_overlap_horizontally_or_in_tight_viewports():
    # 1. Three tightly fanned hand cards -> de-overlapped horizontally inside [6, 1594]
    specs = [
        {"center_x": 700.0, "w": 110.0, "h": 22.0, "y": 680.0},
        {"center_x": 730.0, "w": 100.0, "h": 22.0, "y": 676.0},
        {"center_x": 760.0, "w": 96.0, "h": 22.0, "y": 680.0},
    ]
    rects = VisualOverlayWindow._layout_hand_pills(specs, viewport_w=1600.0, min_y=120.0)
    assert len(rects) == 3
    for r in rects:
        assert r.left() >= 6.0
        assert r.right() <= 1594.0
        assert r.bottom() <= 702.0
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            assert not rects[i].intersects(rects[j])

    # 2. Extreme narrow viewport (320px wide, 4 wide pills) -> vertical stagger fallback guarantees no collision
    tight_specs = [
        {"center_x": 80.0, "w": 120.0, "h": 22.0, "y": 300.0},
        {"center_x": 120.0, "w": 120.0, "h": 22.0, "y": 300.0},
        {"center_x": 160.0, "w": 120.0, "h": 22.0, "y": 300.0},
        {"center_x": 200.0, "w": 120.0, "h": 22.0, "y": 300.0},
    ]
    tight_rects = VisualOverlayWindow._layout_hand_pills(tight_specs, viewport_w=320.0, min_y=80.0)
    for i in range(len(tight_rects)):
        for j in range(i + 1, len(tight_rects)):
            assert not tight_rects[i].intersects(tight_rects[j])


def test_match_numbered_steps_active_vs_muted_and_decision_danger_chips(qapp):
    s = Settings()
    s.set("overlay_opacity", 1.0, save=False)
    overlay = VisualOverlayWindow(settings=s)
    bg = QColor(20, 24, 32)
    try:
        frame = {
            "mode": "match",
            "seq": 65,
            "geometry_source": "bridge",
            "banner": {"title": "Main Phase 1", "subtitle": "Sequence plays", "accent": "gold"},
            "danger_chip": {
                "kind": "warning",
                "label": "OPP LETHAL ON CRACKBACK",
                "detail": "Hold 1 blocker",
                "accent": "crimson",
                "placement": "top_center",
            },
            "decision_chip": {
                "kind": "pass",
                "label": "PASS",
                "detail": "Hold Lightning Strike",
                "accent": "cyan",
                "placement": "bottom_right",
            },
            "match_highlights": [
                {
                    "instance_id": 101,
                    "name": "Mountain",
                    "zone": "Hand",
                    "role": "play",
                    "label": "PLAY LAND",
                    "step_index": 1,
                    "is_active_step": True,
                    "rect": {"nx": 0.25, "ny": 0.78, "nw": 0.08, "nh": 0.18},
                },
                {
                    "instance_id": 102,
                    "name": "Lightning Strike",
                    "zone": "Hand",
                    "role": "play",
                    "label": "CAST",
                    "step_index": 2,
                    "is_active_step": False,
                    "rect": {"nx": 0.55, "ny": 0.78, "nw": 0.08, "nh": 0.18},
                },
            ],
            "match_arrows": [
                {
                    "kind": "target",
                    "from_instance_id": 102,
                    "to_anchor": "opponent_face",
                    "label": "3 dmg",
                    "step_index": 2,
                    "is_active_step": False,
                }
            ],
        }
        overlay.set_frame(frame)
        img = overlay.render_to_image(1600, 900, background_color=bg)

        # Active step 1 (nx=0.25 -> x=400..528) glows brighter than muted step 2 (nx=0.55 -> x=880..1008)
        luma_step1 = _mean_luma_in_rect(img, 395, 670, 535, 870)
        luma_step2 = _mean_luma_in_rect(img, 875, 670, 1015, 870)
        assert luma_step1 > luma_step2

        # Bottom-right PASS decision chip painted near Arena's Pass/Resolve area
        assert _count_non_bg_pixels_in_rect(img, bg, 1300, 770, 1590, 830) > 80
        # Top-center crimson danger chip painted below banner (y=68..112)
        assert _count_non_bg_pixels_in_rect(img, bg, 500, 68, 1100, 112) > 100

        # When both danger_chip and top_center decision_chip are present, they stack without overlapping
        frame_both_top = {
            **frame,
            "seq": 66,
            "decision_chip": {
                "kind": "mulligan",
                "label": "KEEP (7)",
                "detail": "Solid 3-land curve",
                "accent": "gold",
                "placement": "top_center",
            },
        }
        overlay.set_frame(frame_both_top)
        img_both = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels_in_rect(img_both, bg, 560, 106, 1040, 152) > 80
    finally:
        overlay.close()


# -- Phase 5.3: Draft Rationale, Pool Pulse HUD, Synergy/Wheels & Spotlight ---


def test_draft_pool_pulse_synergy_wheels_rationale_and_spotlight(qapp, monkeypatch):
    s = Settings()
    s.set("overlay_opacity", 1.0, save=False)
    overlay = VisualOverlayWindow(settings=s)
    # Use mid-gray playmat so spotlight dark scrim demonstrably lowers unselected card luma
    mid_bg = QColor(120, 128, 140)
    try:
        frame = _sample_draft_frame(pick_two=False)
        frame["draft_badges"][0]["reason"] = "Unbeatable bomb in WR"
        frame["draft_badges"][0]["synergy_tag"] = "Go-Wide"
        frame["draft_badges"][1]["likely_wheels"] = True
        frame["draft_badges"][2]["synergy_tag"] = "Flyers"
        frame["draft_badges"][2]["likely_wheels"] = True
        frame["draft_pool_pulse"] = {
            "lane": "WR",
            "creatures": 9,
            "spells": 4,
            "lands": 1,
            "total_picked": 14,
            "curve": [["1", 1], ["2", 4], ["3", 3], ["4", 2], ["5+", 1]],
            "needs": ["2-drops", "removal"],
        }

        # Verify #1 reason is injected into banner subtitle when absent
        painted_banners: list[dict[str, Any]] = []
        orig_banner = overlay._paint_banner

        def _spy_banner(painter, width, banner):
            if isinstance(banner, dict):
                painted_banners.append(dict(banner))
            return orig_banner(painter, width, banner)

        monkeypatch.setattr(overlay, "_paint_banner", _spy_banner)

        # Render without spotlight
        overlay.set_frame({**frame, "draft_spotlight": False})
        img_normal = overlay.render_to_image(1600, 900, background_color=mid_bg)
        assert painted_banners and "Unbeatable bomb in WR" in painted_banners[-1]["subtitle"]

        # Bottom-left Pool Pulse HUD rendered cleanly in [14..228, 760..890]
        assert _count_non_bg_pixels_in_rect(img_normal, mid_bg, 14, 760, 228, 890) > 400

        # Render WITH draft_spotlight=True -> non-recommended card center gets dark scrim
        overlay.set_frame({**frame, "draft_spotlight": True})
        img_spot = overlay.render_to_image(1600, 900, background_color=mid_bg)

        # Sample center of unselected card slot 3 (index 3 in 3x5 deck_right grid -> col 3, row 0)
        unselected_x, unselected_y = 890, 275
        luma_normal = _mean_luma_in_rect(
            img_normal, unselected_x - 20, unselected_y - 20, unselected_x + 20, unselected_y + 20
        )
        luma_spot = _mean_luma_in_rect(
            img_spot, unselected_x - 20, unselected_y - 20, unselected_x + 20, unselected_y + 20
        )
        assert luma_spot < luma_normal - 25.0

        # Draft frame with ONLY draft_pool_pulse still stays active/visible
        overlay.set_frame({"mode": "draft", "seq": 71, "draft_pool_pulse": frame["draft_pool_pulse"]})
        assert overlay._has_active_mode() is True
    finally:
        overlay.close()


# -- Phase 5.4 & 5.5: Sideboard, Constructed, Sealed Top-3, Quieter Keeps -----


def test_deckbuild_quieter_keeps_two_step_progress_sealed_strip_and_variants(qapp):
    s = Settings()
    s.set("overlay_opacity", 1.0, save=False)
    overlay = VisualOverlayWindow(settings=s)
    bg = QColor(20, 24, 32)
    try:
        # 1. Limited Sealed with deltas remaining: KEEP card must be completely suppressed!
        sealed_frame = {
            "mode": "deckbuild",
            "seq": 80,
            "geometry_source": "bridge",
            "deckbuild_summary": {
                "variant": "limited",
                "archetype": "BR Midrange",
                "current_total": 38,
                "target_total": 40,
                "current_spells": 21,
                "target_spells": 23,
                "current_lands": 17,
                "target_lands": 17,
                "to_add": 2,
                "to_cut": 1,
                "land_deltas": [{"name": "Swamp", "current": 8, "target": 9}],
                "archetype_options": [
                    {
                        "label": "BR Midrange",
                        "avg_gih_wr": 0.584,
                        "bombs": 3,
                        "removal": 5,
                        "lands": 17,
                        "selected": True,
                    },
                    {
                        "label": "WR Aggro",
                        "avg_gih_wr": 0.562,
                        "bombs": 2,
                        "removal": 4,
                        "lands": 17,
                        "selected": False,
                    },
                    {
                        "label": "BG Graveyard",
                        "avg_gih_wr": 0.547,
                        "bombs": 1,
                        "removal": 6,
                        "lands": 17,
                        "selected": False,
                    },
                ],
            },
            "deckbuild_badges": [
                {
                    "grp_id": 1,
                    "name": "Sheoldred",
                    "action": "add",
                    "delta": 1,
                    "grade": "A+",
                    "role_tag": "Bomb",
                    "reason": "Finisher",
                    "rect": {"nx": 0.08, "ny": 0.24, "nw": 0.095, "nh": 0.20},
                },
                {
                    "grp_id": 2,
                    "name": "Keep Creature",
                    "action": "keep",
                    "delta": 0,
                    "grade": "B",
                    "rect": {"nx": 0.45, "ny": 0.58, "nw": 0.095, "nh": 0.20},
                },
            ],
        }
        overlay.set_frame(sealed_frame)
        img_sealed = overlay.render_to_image(1600, 900, background_color=bg)
        # Keep card at nx=0.45..0.545 (x=720..872), ny=0.58..0.78 (y=522..702) has ZERO painted pixels!
        assert _count_non_bg_pixels_in_rect(img_sealed, bg, 720, 522, 872, 702) == 0
        # Top-3 archetype comparison strip paints cleanly at y=74..122
        assert _count_non_bg_pixels_in_rect(img_sealed, bg, 440, 74, 1160, 122) > 400

        # 2. Build complete (to_add=0, to_cut=0) -> ultra-subtle KEEP checkmarks DO paint!
        complete_frame = {
            **sealed_frame,
            "seq": 81,
            "deckbuild_summary": {
                **sealed_frame["deckbuild_summary"],
                "current_total": 40,
                "current_spells": 23,
                "to_add": 0,
                "to_cut": 0,
                "land_deltas": [{"name": "Swamp", "current": 9, "target": 9}],
            },
            "deckbuild_badges": [sealed_frame["deckbuild_badges"][1]],
        }
        overlay.set_frame(complete_frame)
        img_complete = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels_in_rect(img_complete, bg, 720, 522, 872, 702) > 10

        # 3. Sideboard BO3 variant (+IN / -OUT, matchup_label, swap_summary, SIDEBOARD PLAN)
        sb_frame = {
            "mode": "deckbuild",
            "seq": 82,
            "geometry_source": "bridge",
            "deckbuild_summary": {
                "variant": "sideboard",
                "archetype": "Dimir Midrange",
                "matchup_label": "Game 2 vs Mono Red (On Play)",
                "swap_summary": "+2 Cut Down, −2 Stock Up",
                "current_total": 60,
                "target_total": 60,
                "to_add": 2,
                "to_cut": 2,
            },
            "deckbuild_badges": [
                {
                    "grp_id": 10,
                    "name": "Cut Down",
                    "action": "add",
                    "delta": 2,
                    "role_tag": "Removal",
                    "reason": "Early interaction",
                    "rect": {"nx": 0.08, "ny": 0.22, "nw": 0.095, "nh": 0.20},
                },
                {
                    "grp_id": 11,
                    "name": "Stock Up",
                    "action": "cut",
                    "delta": -2,
                    "reason": "Too slow",
                    "rect": {"nx": 0.08, "ny": 0.56, "nw": 0.095, "nh": 0.20},
                },
            ],
        }
        overlay.set_frame(sb_frame)
        img_sb = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels(img_sb, bg) > 2000

        # 4. Constructed opt-in tuning variant (+N IN / -N CUT, DECK TUNING DIFF)
        con_frame = {
            **sb_frame,
            "seq": 83,
            "deckbuild_summary": {
                "variant": "constructed",
                "archetype": "Standard Dimir",
                "matchup_label": "Flex-slot diff vs meta list",
                "current_total": 60,
                "target_total": 60,
                "to_add": 1,
                "to_cut": 1,
            },
            "deckbuild_badges": [
                {
                    "grp_id": 20,
                    "name": "Go for the Throat",
                    "action": "add",
                    "delta": 1,
                    "rect": {"nx": 0.08, "ny": 0.22, "nw": 0.095, "nh": 0.20},
                },
                {
                    "grp_id": 21,
                    "name": "Negate",
                    "action": "cut",
                    "delta": -1,
                    "rect": {"nx": 0.08, "ny": 0.56, "nw": 0.095, "nh": 0.20},
                },
            ],
        }
        overlay.set_frame(con_frame)
        img_con = overlay.render_to_image(1600, 900, background_color=bg)
        assert _count_non_bg_pixels(img_con, bg) > 1800
    finally:
        overlay.close()


# -- Independent Review Regression Tests (Must-Fix #1, #9 & Nits #1, #3, #6) -


def test_two_step_limited_bar_marks_spells_done_when_only_basics_remain(qapp):
    from PySide6.QtGui import QImage, QPainter

    from arenamcp.desktop import visual_overlay as vo

    # 1. 23/23 spells done, 0/17 basics -> to_add=17 all from land_deltas => Step 1 green, Step 2 gold!
    summary_only_basics = {
        "variant": "limited",
        "archetype": "BR Rakdos",
        "current_total": 23,
        "target_total": 40,
        "current_spells": 23,
        "target_spells": 23,
        "current_lands": 0,
        "target_lands": 17,
        "to_add": 17,
        "to_cut": 0,
        "land_deltas": [
            {"name": "Mountain", "current": 0, "target": 9},
            {"name": "Swamp", "current": 0, "target": 8},
        ],
    }
    spells_done, lands_ready = VisualOverlayWindow._compute_limited_two_step_status(summary_only_basics)
    assert spells_done is True
    assert lands_ready is False

    # 2. 23/23 spells done, 19/17 basics -> to_cut=2 excess basics => spells_done still True!
    summary_cut_basics = {
        **summary_only_basics,
        "current_total": 42,
        "current_lands": 19,
        "to_add": 0,
        "to_cut": 2,
        "land_deltas": [
            {"name": "Mountain", "current": 9, "target": 9},
            {"name": "Swamp", "current": 8, "target": 8},
            {"name": "Island", "current": 2, "target": 0},
        ],
    }
    assert VisualOverlayWindow._compute_limited_two_step_status(summary_cut_basics) == (True, False)

    # 3. Opposite control: 23/23 spells count, but 1 nonbasic swap left (to_add=18, to_cut=1) -> False!
    summary_spell_swap_left = {
        **summary_only_basics,
        "to_add": 18,
        "to_cut": 1,
    }
    assert VisualOverlayWindow._compute_limited_two_step_status(summary_spell_swap_left) == (False, False)

    # 4. Both spells and basics complete -> (True, True)
    summary_all_done = {
        **summary_only_basics,
        "current_total": 40,
        "current_lands": 17,
        "to_add": 0,
        "to_cut": 0,
        "land_deltas": [
            {"name": "Mountain", "current": 9, "target": 9},
            {"name": "Swamp", "current": 8, "target": 8},
        ],
    }
    assert VisualOverlayWindow._compute_limited_two_step_status(summary_all_done) == (True, True)

    # 5. End-to-end summary bar paint verifies Step 1 green and Step 2 gold when only basics remain
    class _RecordingPainter(QPainter):
        def __init__(self, device):
            super().__init__(device)
            self.drawn: list[tuple[str, tuple[int, int, int]]] = []
            self._cur_rgb: tuple[int, int, int] = (0, 0, 0)

        def setPen(self, pen):  # noqa: N802
            if isinstance(pen, QColor):
                self._cur_rgb = (pen.red(), pen.green(), pen.blue())
            elif hasattr(pen, "color"):
                c = pen.color()
                self._cur_rgb = (c.red(), c.green(), c.blue())
            return super().setPen(pen)

        def drawText(self, *args):  # noqa: N802
            if args and isinstance(args[-1], str):
                self.drawn.append((args[-1], self._cur_rgb))
            return super().drawText(*args)

    overlay = VisualOverlayWindow(settings=Settings())
    try:
        img = QImage(1600, 900, QImage.Format.Format_ARGB32_Premultiplied)
        p = _RecordingPainter(img)
        try:
            overlay._paint_deckbuild_summary_bar(p, 1600.0, summary_only_basics)
        finally:
            p.end()

        green_rgb = (vo._ACCENT_GREEN.red(), vo._ACCENT_GREEN.green(), vo._ACCENT_GREEN.blue())
        gold_rgb = (vo._ACCENT_GOLD.red(), vo._ACCENT_GOLD.green(), vo._ACCENT_GOLD.blue())
        muted_rgb = (vo._HUD_MUTED.red(), vo._HUD_MUTED.green(), vo._HUD_MUTED.blue())
        by_text = {txt: rgb for txt, rgb in p.drawn}
        assert by_text["Step 1: 23/23 Spells"] == green_rgb
        assert by_text["Step 2: Set Basics"] == gold_rgb

        # Opposite control paint: spell swap remaining keeps Step 1 gold and Step 2 muted
        p2 = _RecordingPainter(img)
        try:
            overlay._paint_deckbuild_summary_bar(p2, 1600.0, summary_spell_swap_left)
        finally:
            p2.end()
        by_text2 = {txt: rgb for txt, rgb in p2.drawn}
        assert by_text2["Step 1: 23/23 Spells"] == gold_rgb
        assert by_text2["Step 2: Set Basics"] == muted_rgb
    finally:
        overlay.close()


def test_deckbuild_checklist_shows_adjust_basics_when_only_lands_remain(qapp):
    from PySide6.QtGui import QImage, QPainter

    from arenamcp.desktop import visual_overlay as vo

    class _RecordingPainter(QPainter):
        def __init__(self, device):
            super().__init__(device)
            self.drawn: list[tuple[str, tuple[int, int, int]]] = []
            self._cur_rgb: tuple[int, int, int] = (0, 0, 0)

        def setPen(self, pen):  # noqa: N802
            if isinstance(pen, QColor):
                self._cur_rgb = (pen.red(), pen.green(), pen.blue())
            elif hasattr(pen, "color"):
                c = pen.color()
                self._cur_rgb = (c.red(), c.green(), c.blue())
            return super().setPen(pen)

        def drawText(self, *args):  # noqa: N802
            if args and isinstance(args[-1], str):
                self.drawn.append((args[-1], self._cur_rgb))
            return super().drawText(*args)

    overlay = VisualOverlayWindow(settings=Settings())
    gold_rgb = (vo._ACCENT_GOLD.red(), vo._ACCENT_GOLD.green(), vo._ACCENT_GOLD.blue())
    green_rgb = (vo._ACCENT_GREEN.red(), vo._ACCENT_GREEN.green(), vo._ACCENT_GREEN.blue())

    def _paint_and_capture(summary: dict[str, Any]) -> dict[str, tuple[int, int, int]]:
        img = QImage(1600, 900, QImage.Format.Format_ARGB32_Premultiplied)
        p = _RecordingPainter(img)
        try:
            overlay._paint_deckbuild_checklist(
                p,
                width=1600.0,
                height=900.0,
                top_y=90.0,
                badges=[{"grp_id": 1, "name": "Keep Spell", "action": "keep", "delta": 0}],
                summary=summary,
                variant="limited",
            )
        finally:
            p.end()
        return {txt: rgb for txt, rgb in p.drawn}

    try:
        # Only basic lands left to add (+17 / -0)
        drawn_add = _paint_and_capture({"to_add": 17, "to_cut": 0})
        assert drawn_add.get("✓ Spells complete — adjust basics") == gold_rgb
        assert "✓ Deck matches recommended build" not in drawn_add

        # Only excess basic lands left to cut (+0 / -2)
        drawn_cut = _paint_and_capture({"to_add": 0, "to_cut": 2})
        assert drawn_cut.get("✓ Spells complete — adjust basics") == gold_rgb
        assert "✓ Deck matches recommended build" not in drawn_cut

        # Opposite control: truly complete (+0 / -0) shows green recommended build message
        drawn_done = _paint_and_capture({"to_add": 0, "to_cut": 0})
        assert drawn_done.get("✓ Deck matches recommended build") == green_rgb
        assert "✓ Spells complete — adjust basics" not in drawn_done
    finally:
        overlay.close()


def test_callout_strip_checks_callout_target_positioning():
    bolt_hl = {
        "instance_id": 412,
        "name": "Lightning Strike",
        "zone": "Hand",
        "role": "play",
        "label": "CAST",
        "rect": {"nx": 0.34, "ny": 0.77, "nw": 0.085, "nh": 0.19},
    }
    sheoldred_hl = {
        "instance_id": 509,
        "name": "Sheoldred, the Apocalypse",
        "zone": "Battlefield",
        "role": "target",
        "label": "TARGET",
        "rect": {"nx": 0.44, "ny": 0.27, "nw": 0.085, "nh": 0.17},
    }

    # Unresolved / off-board target must show the callout strip even when source card (name or id) is positioned!
    unresolved_target_callout = [
        {"kind": "cast", "card": "Lightning Strike", "target": "Graveyard Creature", "detail": "Exile"}
    ]
    assert (
        VisualOverlayWindow._should_show_match_callout_strip("bridge", [bolt_hl], unresolved_target_callout)
        is True
    )
    unresolved_with_id = [
        {
            "instance_id": 412,
            "kind": "cast",
            "card": "Lightning Strike",
            "target": "Graveyard Creature",
            "detail": "Exile",
        }
    ]
    assert (
        VisualOverlayWindow._should_show_match_callout_strip("bridge", [bolt_hl], unresolved_with_id) is True
    )

    # Positioned full target name or legendary prefix target hides the strip
    assert (
        VisualOverlayWindow._should_show_match_callout_strip(
            "bridge",
            [bolt_hl, sheoldred_hl],
            [{"kind": "cast", "card": "Lightning Strike", "target": "Sheoldred, the Apocalypse"}],
        )
        is False
    )
    assert (
        VisualOverlayWindow._should_show_match_callout_strip(
            "bridge",
            [bolt_hl, sheoldred_hl],
            [{"kind": "cast", "card": "Lightning Strike", "target": "Sheoldred"}],
        )
        is False
    )

    # Face / player target literals do not require a card highlight rect
    for face_target in ("", "opponent", "Opponent", "you", "face", "self", "opponent_face", "local_face"):
        assert (
            VisualOverlayWindow._should_show_match_callout_strip(
                "bridge",
                [bolt_hl],
                [{"kind": "cast", "card": "Lightning Strike", "target": face_target}],
            )
            is False
        ), face_target


def test_draft_grid_calibrator_modal_dialog_lifecycle_and_orphan_prevention(qapp, monkeypatch):
    from PySide6.QtCore import QPoint, QTimer
    from PySide6.QtTest import QTest

    from arenamcp.desktop import visual_overlay as vo

    monkeypatch.setattr(vo, "get_mtga_client_rect", lambda *_a, **_kw: (0, 0, 1000, 500))
    monkeypatch.setattr(vo, "physical_rect_to_logical", lambda r: r)

    # 1. NoFocus buttons + closeEvent emits calibrationCancelled once (and never after confirm)
    cal_close = DraftGridCalibratorOverlay(layout="deck_right")
    assert cal_close.save_btn.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert cal_close.cancel_btn.focusPolicy() == Qt.FocusPolicy.NoFocus
    cancelled_close: list[bool] = []
    cal_close.calibrationCancelled.connect(lambda: cancelled_close.append(True))
    cal_close.close()
    cal_close.close()
    assert cancelled_close == [True]

    cal_save = DraftGridCalibratorOverlay(layout="deck_right", initial_bounds=[0.1, 0.2, 0.5, 0.5])
    saved_events: list[list[float]] = []
    cancelled_after_save: list[bool] = []
    cal_save.calibrationSaved.connect(saved_events.append)
    cal_save.calibrationCancelled.connect(lambda: cancelled_after_save.append(True))
    cal_save.confirm()
    cal_save.close()
    assert saved_events == [[0.1, 0.2, 0.5, 0.5]]
    assert cancelled_after_save == []

    # 2. Modal VisualOverlaySettingsDialog.exec(): drag + Enter save, Esc cancel, and dialog close teardown
    s = Settings()
    s.set("overlay_grid_custom_rect", None, save=False)
    dlg = VisualOverlaySettingsDialog(settings_obj=s)
    results: dict[str, Any] = {}

    def _drive_modal_dialog() -> None:
        try:
            assert dlg.isModal() is True
            assert QApplication.activeModalWidget() is dlg

            # 2a. Launch calibrator, drag via real QWindow (tests Qt modal event blocking!), save via Enter
            dlg.panel.calibrate_grid_btn.click()
            cal = dlg.panel._calibrator
            assert isinstance(cal, DraftGridCalibratorOverlay)
            assert cal.parentWidget() is dlg
            assert cal.isWindow() is True
            qapp.processEvents()
            assert QApplication.activeModalWidget() is cal

            wh = cal.windowHandle()
            assert wh is not None
            QTest.mousePress(wh, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(120, 100))
            QTest.mouseMove(wh, QPoint(720, 400))
            QTest.mouseRelease(
                wh, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(720, 400)
            )
            qapp.processEvents()
            assert cal.current_bounds == [0.12, 0.2, 0.6, 0.6]
            assert cal.save_btn.isEnabled() is True

            QTest.keyClick(wh, Qt.Key.Key_Return)
            qapp.processEvents()
            assert s.get("overlay_grid_custom_rect") == [0.12, 0.2, 0.6, 0.6]
            assert dlg.panel._calibrator is None
            assert QApplication.activeModalWidget() is dlg
            results["save_ok"] = True

            # 2b. Re-open calibrator inside modal dialog, cancel via Esc
            dlg.panel.calibrate_grid_btn.click()
            cal2 = dlg.panel._calibrator
            assert isinstance(cal2, DraftGridCalibratorOverlay)
            esc_cancelled: list[bool] = []
            cal2.calibrationCancelled.connect(lambda: esc_cancelled.append(True))
            qapp.processEvents()
            assert QApplication.activeModalWidget() is cal2
            wh2 = cal2.windowHandle()
            assert wh2 is not None
            QTest.keyClick(wh2, Qt.Key.Key_Escape)
            qapp.processEvents()
            assert esc_cancelled == [True]
            assert dlg.panel._calibrator is None
            assert s.get("overlay_grid_custom_rect") == [0.12, 0.2, 0.6, 0.6]
            assert QApplication.activeModalWidget() is dlg
            results["esc_ok"] = True

            # 2c. Re-open calibrator, then close the modal dialog -> calibrator must be torn down cleanly
            dlg.panel.calibrate_grid_btn.click()
            cal3 = dlg.panel._calibrator
            assert isinstance(cal3, DraftGridCalibratorOverlay)
            teardown_cancelled: list[bool] = []
            cal3.calibrationCancelled.connect(lambda: teardown_cancelled.append(True))
            qapp.processEvents()
            assert cal3.isVisible() is True

            dlg.close()
            qapp.processEvents()
            assert teardown_cancelled == [True]
            assert cal3.isVisible() is False
            assert dlg.panel._calibrator is None
            results["close_teardown_ok"] = True
        except BaseException as exc:  # pragma: no cover - surfaces assertion failures from QTimer
            results["error"] = exc
            dlg.reject()

    QTimer.singleShot(0, _drive_modal_dialog)
    dlg.exec()
    if "error" in results:
        raise results["error"]
    assert results == {"save_ok": True, "esc_ok": True, "close_teardown_ok": True}

    # 3. Non-modal VisualOverlaySettingsWidget: hideEvent, closeEvent, and destroyed all close calibrator
    widget = VisualOverlaySettingsWidget(settings_obj=s)
    widget.show()
    qapp.processEvents()
    try:
        # hideEvent teardown
        cal_hide = widget._open_grid_calibrator()
        hide_cancelled: list[bool] = []
        cal_hide.calibrationCancelled.connect(lambda: hide_cancelled.append(True))
        assert cal_hide.isVisible() is True
        widget.hide()
        qapp.processEvents()
        assert hide_cancelled == [True]
        assert cal_hide.isVisible() is False
        assert widget._calibrator is None

        # closeEvent teardown
        widget.show()
        qapp.processEvents()
        cal_cls = widget._open_grid_calibrator()
        cls_cancelled: list[bool] = []
        cal_cls.calibrationCancelled.connect(lambda: cls_cancelled.append(True))
        widget.close()
        qapp.processEvents()
        assert cls_cancelled == [True]
        assert cal_cls.isVisible() is False
        assert widget._calibrator is None
    finally:
        widget.close()

    # destroyed teardown (even if widget wasn't shown/closed first)
    widget_del = VisualOverlaySettingsWidget(settings_obj=s)
    cal_del = widget_del._open_grid_calibrator()
    del_cancelled: list[bool] = []
    cal_del.calibrationCancelled.connect(lambda: del_cancelled.append(True))
    assert cal_del.isVisible() is True
    widget_del.deleteLater()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    assert del_cancelled == [True]
    assert cal_del.isVisible() is False


def test_visual_overlay_settings_widget_ignores_invalid_calibrated_rect(qapp):
    s = Settings()
    s.set("overlay_grid_custom_rect", [0.12, 0.2, 0.6, 0.6], save=False)
    for auto_save in (True, False):
        widget = VisualOverlaySettingsWidget(settings_obj=s, auto_save=auto_save)
        changed: list[bool] = []
        widget.settingsChanged.connect(lambda _c=changed: _c.append(True))
        try:
            for invalid in (
                [],
                [0.1, 0.2],
                [0.1, 0.2, 0.0, 0.5],
                [0.1, 0.2, -0.3, 0.5],
                [float("nan"), 0.2, 0.5, 0.5],
            ):
                widget._on_grid_calibrated(invalid)
            assert s.get("overlay_grid_custom_rect") == [0.12, 0.2, 0.6, 0.6]
            assert widget.grid_status_label.text() == "Custom calibrated"
            assert widget._grid_custom_rect_dirty is False
            assert changed == []
        finally:
            widget.close()
