"""Tests for arenamcp.desktop.window_tracking — cross-platform MTGA window
locator, client-area rect calculation, foreground detection, and OS-native
click-through helpers.

Pure-python & offscreen Qt tests run headless on any platform.
"""

from __future__ import annotations

import os
import sys
import types
from typing import Any

import pytest

from arenamcp.desktop import window_tracking as wt


@pytest.fixture
def qapp():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    """Every test starts with an empty locate cache, clean env, and a clean Quartz probe."""
    monkeypatch.delenv("MTGACOACH_ARENA_PID", raising=False)
    monkeypatch.delenv("MTGACOACH_INSTANCE_LABEL", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    wt.clear_cache()
    wt._quartz_module = None
    wt._quartz_checked = False
    yield
    wt.clear_cache()
    wt._quartz_module = None
    wt._quartz_checked = False


# -- Platform dispatch ---------------------------------------------------------


class _Recorder:
    def __init__(self, result: tuple | None = None):
        self.calls: list[str] = []
        self.result = result

    def __call__(self, title: str):
        self.calls.append(title)
        return self.result


@pytest.mark.parametrize(
    "platform,backend",
    [
        ("win32", "_win32_rect"),
        ("darwin", "_darwin_rect"),
        ("linux", "_linux_rect"),
        # anything not win32/darwin dispatches to the linux/X11 backend
        ("freebsd14", "_linux_rect"),
    ],
)
def test_dispatch_routes_to_platform_backend(monkeypatch, platform, backend):
    monkeypatch.setattr(wt, "_platform", lambda: platform)
    recorders = {
        name: _Recorder(result=(1, 2, 300, 400)) for name in ("_win32_rect", "_darwin_rect", "_linux_rect")
    }
    for name, rec in recorders.items():
        monkeypatch.setattr(wt, name, rec)

    assert wt.get_mtga_window_rect() == (1, 2, 300, 400)
    assert recorders[backend].calls == ["MTGA"]
    for name, rec in recorders.items():
        if name != backend:
            assert rec.calls == []


def test_dispatch_passes_custom_title(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "linux")
    rec = _Recorder(result=None)
    monkeypatch.setattr(wt, "_linux_rect", rec)
    assert wt.get_mtga_window_rect("SomeGame") is None
    assert rec.calls == ["SomeGame"]


# -- Caching -------------------------------------------------------------------


def test_result_is_cached_briefly(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "linux")
    rec = _Recorder(result=(10, 20, 800, 600))
    monkeypatch.setattr(wt, "_linux_rect", rec)

    assert wt.get_mtga_window_rect() == (10, 20, 800, 600)
    assert wt.get_mtga_window_rect() == (10, 20, 800, 600)
    assert wt.get_mtga_window_rect() == (10, 20, 800, 600)
    assert len(rec.calls) == 1


def test_none_results_are_cached_too(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "linux")
    rec = _Recorder(result=None)
    monkeypatch.setattr(wt, "_linux_rect", rec)
    assert wt.get_mtga_window_rect() is None
    assert wt.get_mtga_window_rect() is None
    assert len(rec.calls) == 1


def test_clear_cache_forces_relookup(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "linux")
    rec = _Recorder(result=(0, 0, 100, 100))
    monkeypatch.setattr(wt, "_linux_rect", rec)
    wt.get_mtga_window_rect()
    wt.clear_cache()
    wt.get_mtga_window_rect()
    assert len(rec.calls) == 2


def test_cache_expires_after_ttl(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "linux")
    rec = _Recorder(result=(0, 0, 100, 100))
    monkeypatch.setattr(wt, "_linux_rect", rec)

    fake_now = [1000.0]
    monkeypatch.setattr(wt.time, "monotonic", lambda: fake_now[0])
    wt.get_mtga_window_rect()
    fake_now[0] += wt._CACHE_TTL_S + 0.01
    wt.get_mtga_window_rect()
    assert len(rec.calls) == 2


# -- Multi-account title matcher ----------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("MTGA", 2),
        ("MTGA - Account 2", 1),
        ("MTGA - Main", 1),
        ("MTGA · Account 1", 1),
        ("MTGA – Account 2", 1),
        ("MTGA — Alt", 1),
        ("MTGA Coach", 0),
        ("MTGA Coach Dev", 0),
        ("MTGA · Coach", 0),
        ("MTGA_Draft_Tool", 0),
        ("com.wizards.MTGA Helper", 0),
        ("MTGA launcher helper", 0),
        ("Google Chrome", 0),
        ("", 0),
    ],
)
def test_match_window_priority(name, expected):
    assert wt._match_window_priority(name, "MTGA") == expected


# -- darwin (Quartz) parsing ---------------------------------------------------


def _fake_quartz(
    window_list: Any, display_bounds: tuple[int, int, int, int] | None = None
) -> types.SimpleNamespace:
    """Build a stand-in for pyobjc's Quartz module."""

    def copy_window_info(options, relative_to):
        assert options == "OPT_ONSCREEN"
        assert relative_to == "NULL_WINDOW"
        return window_list

    ns = types.SimpleNamespace(
        kCGWindowListOptionOnScreenOnly="OPT_ONSCREEN",
        kCGNullWindowID="NULL_WINDOW",
        CGWindowListCopyWindowInfo=copy_window_info,
    )
    if display_bounds is not None:
        dx, dy, dw, dh = display_bounds
        rect_obj = types.SimpleNamespace(
            origin=types.SimpleNamespace(x=dx, y=dy),
            size=types.SimpleNamespace(width=dw, height=dh),
        )
        ns.CGMainDisplayID = lambda: 1
        ns.CGDisplayBounds = lambda _disp: rect_obj
    return ns


def _install_quartz(
    monkeypatch,
    window_list: Any,
    *,
    display_bounds: tuple[int, int, int, int] | None = None,
) -> None:
    quartz = _fake_quartz(window_list, display_bounds=display_bounds)
    monkeypatch.setattr(wt, "_load_quartz", lambda: quartz)


def test_darwin_finds_mtga_window(monkeypatch):
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerName": "Dock",
                "kCGWindowLayer": 20,
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 3456, "Height": 80},
            },
            {
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 100.0, "Y": 50.0, "Width": 1920.0, "Height": 1080.0},
            },
        ],
    )
    assert wt._darwin_rect("MTGA") == (100, 50, 1920, 1080)


def test_darwin_matches_multi_account_prefix_and_rejects_third_party_tools(monkeypatch):
    _install_quartz(
        monkeypatch,
        [
            # Own process must always be skipped even if owner matched
            {
                "kCGWindowOwnerPID": os.getpid(),
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1400, "Height": 900},
            },
            # MTGA Coach & third-party tools must NEVER match
            {
                "kCGWindowOwnerPID": 9001,
                "kCGWindowOwnerName": "MTGA Coach",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 10, "Y": 10, "Width": 480, "Height": 800},
            },
            {
                "kCGWindowOwnerPID": 9002,
                "kCGWindowOwnerName": "MTGA_Draft_Tool",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 48, "Y": 33, "Width": 600, "Height": 994},
            },
            {
                "kCGWindowOwnerPID": 9003,
                "kCGWindowOwnerName": "com.wizards.MTGA Helper",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 5, "Y": 25, "Width": 1280, "Height": 720},
            },
            # Multi-account MTGA window
            {
                "kCGWindowOwnerPID": 9004,
                "kCGWindowOwnerName": "MTGA - Account 2",
                "kCGWindowName": "MTGA - Account 2",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 200, "Y": 40, "Width": 1600, "Height": 928},
            },
        ],
    )
    assert wt._darwin_rect("MTGA") == (200, 40, 1600, 928)


def test_darwin_exact_mtga_beats_multi_account_prefix(monkeypatch):
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerPID": 9010,
                "kCGWindowOwnerName": "MTGA - Account 2",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 50, "Y": 50, "Width": 1280, "Height": 748},
            },
            {
                "kCGWindowOwnerPID": 9011,
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 273, "Y": 33, "Width": 1600, "Height": 928},
            },
        ],
    )
    assert wt._darwin_rect("MTGA") == (273, 33, 1600, 928)


def test_darwin_skips_tiny_and_nonzero_layer_windows(monkeypatch):
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 3000, "Y": 0, "Width": 30, "Height": 24},
            },
            {
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowLayer": 3,
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1920, "Height": 1080},
            },
            {
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 10, "Y": 40, "Width": 1600, "Height": 900},
            },
        ],
    )
    assert wt._darwin_rect("MTGA") == (10, 40, 1600, 900)


def test_darwin_no_match_returns_none(monkeypatch):
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerName": "Finder",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1200, "Height": 800},
            },
            {
                "kCGWindowOwnerName": "MTGA_Draft_Tool",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 600, "Height": 900},
            },
        ],
    )
    assert wt._darwin_rect("MTGA") is None


def test_darwin_empty_or_none_window_list(monkeypatch):
    _install_quartz(monkeypatch, [])
    assert wt._darwin_rect("MTGA") is None
    _install_quartz(monkeypatch, None)
    assert wt._darwin_rect("MTGA") is None


def test_darwin_malformed_entries_are_skipped(monkeypatch):
    _install_quartz(
        monkeypatch,
        [
            {"kCGWindowOwnerName": "MTGA"},
            {"kCGWindowOwnerName": "MTGA", "kCGWindowBounds": "garbage"},
            {
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 1, "Y": 2, "Width": 640, "Height": 480},
            },
        ],
    )
    assert wt._darwin_rect("MTGA") == (1, 2, 640, 480)


def test_darwin_missing_pyobjc_degrades_to_none(monkeypatch):
    monkeypatch.setattr(wt, "_load_quartz", lambda: None)
    assert wt._darwin_rect("MTGA") is None


def test_load_quartz_handles_import_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "Quartz", None)
    wt._quartz_checked = False
    wt._quartz_module = None
    assert wt._load_quartz() is None
    assert wt._quartz_checked is True


def test_darwin_client_rect_subtracts_titlebar_when_windowed_and_zero_when_fullscreen(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "darwin")

    # Windowed 1280x748 outer window with Retina 2560x1440 Unity client -> exact 28pt title bar
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerPID": 7777,
                "kCGWindowOwnerName": "MTGA - Account 2",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 100, "Y": 50, "Width": 1280, "Height": 748},
            }
        ],
        display_bounds=(0, 0, 1728, 1117),
    )
    assert wt.get_mtga_client_rect(screen_size=(2560, 1440)) == (100, 78, 1280, 720)
    # Without bridge_screen_size: falls back to standard 28pt windowed inset
    wt.clear_cache()
    assert wt.get_mtga_client_rect() == (100, 78, 1280, 720)

    # Fullscreen matching display bounds -> 0pt title bar inset
    wt.clear_cache()
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerPID": 7777,
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1728, "Height": 1117},
            }
        ],
        display_bounds=(0, 0, 1728, 1117),
    )
    assert wt.get_mtga_client_rect() == (0, 0, 1728, 1117)


# -- linux delegation & multi-account fallback --------------------------------


def test_linux_rect_queries_xwininfo_exact_name(monkeypatch):
    monkeypatch.setattr(wt.shutil, "which", lambda cmd: "/usr/bin/xwininfo" if cmd == "xwininfo" else None)

    def fake_run(cmd, **_kwargs):
        assert cmd == ["/usr/bin/xwininfo", "-name", "MTGA"]
        return types.SimpleNamespace(
            returncode=0,
            stdout=(
                "Absolute upper-left X:  7\n"
                "Absolute upper-left Y:  8\n"
                "Width: 1024\n"
                "Height: 768\n"
                "Map State: IsViewable\n"
            ),
        )

    monkeypatch.setattr(wt.subprocess, "run", fake_run)
    assert wt._linux_rect("MTGA") == (7, 8, 1024, 768)


def test_linux_rect_minimized_or_missing_is_none(monkeypatch):
    monkeypatch.setattr(wt.shutil, "which", lambda cmd: "/usr/bin/xwininfo" if cmd == "xwininfo" else None)
    monkeypatch.setattr(
        wt.subprocess,
        "run",
        lambda *_a, **_kw: types.SimpleNamespace(
            returncode=0,
            stdout=(
                "Absolute upper-left X:  7\n"
                "Absolute upper-left Y:  8\n"
                "Width: 1024\n"
                "Height: 768\n"
                "Map State: IsUnMapped\n"
            ),
        ),
    )
    monkeypatch.setattr(wt, "_linux_find_prefixed_rect", lambda title="MTGA": None)
    assert wt._linux_rect("MTGA") is None


def test_linux_rect_falls_back_to_multi_account_prefix_scan(monkeypatch):
    monkeypatch.setattr(wt.shutil, "which", lambda cmd: "/usr/bin/xwininfo" if cmd == "xwininfo" else None)

    def fake_run(cmd, **_kwargs):
        if "-name" in cmd:
            return types.SimpleNamespace(returncode=1, stdout="")
        if "-tree" in cmd:
            return types.SimpleNamespace(
                returncode=0,
                stdout=(
                    '  0x1000001 "MTGA Coach": ("python" "python")\n'
                    '  0x1000002 "MTGA_Draft_Tool": ("tool" "tool")\n'
                    '  0x1000003 "MTGA - Account 2": ("mtga.exe" "mtga.exe")\n'
                ),
            )
        assert cmd == ["/usr/bin/xwininfo", "-id", "0x1000003"]
        return types.SimpleNamespace(
            returncode=0,
            stdout=(
                "Absolute upper-left X:  40\n"
                "Absolute upper-left Y:  60\n"
                "Width: 1600\n"
                "Height: 900\n"
                "Map State: IsViewable\n"
            ),
        )

    monkeypatch.setattr(wt.subprocess, "run", fake_run)
    assert wt._linux_rect("MTGA") == (40, 60, 1600, 900)


# -- win32 backend (pygetwindow shim + client rect) ---------------------------


class _FakeWin:
    def __init__(self, title, left=1, top=2, width=800, height=600, minimized=False, hwnd=0):
        self.title = title
        self.left = left
        self.top = top
        self.width = width
        self.height = height
        self.isMinimized = minimized
        if hwnd:
            self._hWnd = hwnd


def test_win32_rect_exact_title_and_multi_account_match(monkeypatch):
    fake_gw = types.SimpleNamespace(
        getWindowsWithTitle=lambda title: [
            _FakeWin("MTGA launcher helper"),
            _FakeWin("MTGA Coach"),
            _FakeWin("MTGA_Draft_Tool"),
            _FakeWin("MTGA - Account 2", left=5, top=6, width=1280, height=720),
            _FakeWin("MTGA", left=11, top=22, width=1920, height=1080),
        ]
    )
    monkeypatch.setattr(wt, "gw", fake_gw)
    assert wt._win32_rect("MTGA") == (11, 22, 1920, 1080)

    # Multi-account alone matches cleanly
    fake_gw_alt = types.SimpleNamespace(
        getWindowsWithTitle=lambda title: [
            _FakeWin("MTGA Coach"),
            _FakeWin("MTGA - Account 2", left=5, top=6, width=1280, height=720),
        ]
    )
    monkeypatch.setattr(wt, "gw", fake_gw_alt)
    assert wt._win32_rect("MTGA") == (5, 6, 1280, 720)


def test_win32_rect_minimized_returns_none(monkeypatch):
    fake_gw = types.SimpleNamespace(getWindowsWithTitle=lambda title: [_FakeWin("MTGA", minimized=True)])
    monkeypatch.setattr(wt, "gw", fake_gw)
    assert wt._win32_rect("MTGA") is None


def test_win32_rect_no_pygetwindow_returns_none(monkeypatch):
    monkeypatch.setattr(wt, "gw", None)
    assert wt._win32_rect("MTGA") is None


def test_win32_rect_swallows_backend_errors(monkeypatch):
    def boom(title):
        raise RuntimeError("EnumWindows failed")

    monkeypatch.setattr(wt, "gw", types.SimpleNamespace(getWindowsWithTitle=boom))
    assert wt._win32_rect("MTGA") is None


def test_win32_client_rect_uses_hwnd_and_falls_back_cleanly(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "win32")
    monkeypatch.setattr(
        wt,
        "gw",
        types.SimpleNamespace(
            getWindowsWithTitle=lambda title: [
                _FakeWin("MTGA", left=10, top=20, width=1616, height=939, hwnd=42)
            ]
        ),
    )
    monkeypatch.setattr(
        wt, "_win32_client_rect_for_hwnd", lambda hwnd: (18, 51, 1600, 900) if hwnd == 42 else None
    )
    assert wt.get_mtga_client_rect() == (18, 51, 1600, 900)

    # Fallback when hwnd client query unavailable
    wt.clear_cache()
    monkeypatch.setattr(wt, "_win32_client_rect_for_hwnd", lambda _hwnd: None)
    assert wt.get_mtga_client_rect(screen_size=(1600, 900)) == (18, 51, 1600, 900)


# -- Foreground checks --------------------------------------------------------


def test_darwin_foreground_checks_frontmost_app(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "darwin")
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerPID": 5555,
                "kCGWindowOwnerName": "MTGA - Account 2",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1600, "Height": 900},
            }
        ],
    )

    def _mock_appkit(pid: int, name: str):
        front = types.SimpleNamespace(processIdentifier=lambda: pid, localizedName=lambda: name)
        ws = types.SimpleNamespace(frontmostApplication=lambda: front)
        appkit = types.SimpleNamespace(NSWorkspace=types.SimpleNamespace(sharedWorkspace=lambda: ws))
        monkeypatch.setitem(sys.modules, "AppKit", appkit)

    _mock_appkit(5555, "MTGA - Account 2")
    assert wt.is_mtga_or_coach_foreground() is True

    _mock_appkit(os.getpid(), "Python")
    assert wt.is_mtga_or_coach_foreground() is True

    _mock_appkit(9999, "Google Chrome")
    assert wt.is_mtga_or_coach_foreground() is False

    _mock_appkit(9998, "Discord")
    assert wt.is_mtga_or_coach_foreground() is False


def test_linux_foreground_fail_closed_on_other_app_and_fail_open_without_tools(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "linux")

    # Missing xprop & xdotool (pure Wayland) -> fail-open True
    monkeypatch.setattr(wt.shutil, "which", lambda _cmd: None)
    assert wt.is_mtga_or_coach_foreground() is True

    # xprop reports Google Chrome active -> fail-closed False
    monkeypatch.setattr(wt.shutil, "which", lambda cmd: "/usr/bin/xprop" if cmd == "xprop" else None)

    def fake_xprop(cmd, **_kwargs):
        if "-root" in cmd:
            return types.SimpleNamespace(
                returncode=0, stdout="_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2a00001\n"
            )
        return types.SimpleNamespace(
            returncode=0,
            stdout='_NET_WM_PID(CARDINAL) = 424242\n_NET_WM_NAME(UTF8_STRING) = "Google Chrome"\n',
        )

    monkeypatch.setattr(wt.subprocess, "run", fake_xprop)
    assert wt.is_mtga_or_coach_foreground() is False

    # xprop reports MTGA - Account 2 active -> True
    def fake_xprop_mtga(cmd, **_kwargs):
        if "-root" in cmd:
            return types.SimpleNamespace(
                returncode=0, stdout="_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2a00002\n"
            )
        return types.SimpleNamespace(
            returncode=0,
            stdout='_NET_WM_PID(CARDINAL) = 424243\n_NET_WM_NAME(UTF8_STRING) = "MTGA - Account 2"\n',
        )

    monkeypatch.setattr(wt.subprocess, "run", fake_xprop_mtga)
    assert wt.is_mtga_or_coach_foreground() is True


# -- OS-native click-through & offscreen QPA guard ----------------------------


def test_apply_click_through_darwin_guards_offscreen_qpa(qapp, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget

    monkeypatch.setattr(wt, "_platform", lambda: "darwin")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "offscreen")

    # Ensure objc is NEVER imported/called under offscreen QPA
    called = []

    class _ExplodingObjc:
        def objc_object(self, **_kwargs):
            called.append(True)
            raise AssertionError("objc must not be called on offscreen QPA")

    monkeypatch.setitem(sys.modules, "objc", _ExplodingObjc())

    w = QWidget()
    try:
        assert wt.apply_click_through(w) is False
        assert wt.apply_system_click_through is wt.apply_click_through
        assert called == []
        assert w.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert w.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        flags = w.windowFlags()
        assert bool(flags & Qt.WindowType.WindowTransparentForInput)
        assert bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus)
    finally:
        w.close()


def test_apply_click_through_darwin_cocoa_sets_nswindow_properties(qapp, monkeypatch):
    from PySide6.QtWidgets import QWidget

    monkeypatch.setattr(wt, "_platform", lambda: "darwin")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "cocoa")

    recorded: dict[str, Any] = {}

    class _FakeNSWindow:
        def __init__(self):
            self._style_mask = 0x0E

        def styleMask(self):
            return self._style_mask

        def setStyleMask_(self, val):
            self._style_mask = val
            recorded["style_mask"] = val

        def setIgnoresMouseEvents_(self, val):
            recorded["ignores"] = val

        def setHidesOnDeactivate_(self, val):
            recorded["hides_on_deactivate"] = val

        def setHasShadow_(self, val):
            recorded["shadow"] = val

        def setCollectionBehavior_(self, val):
            recorded["behavior"] = val

        def level(self):
            return 0

        def setLevel_(self, val):
            recorded["level"] = val

        def orderFrontRegardless(self):
            recorded["ordered_front"] = recorded.get("ordered_front", 0) + 1

    fake_ns_win = _FakeNSWindow()
    fake_ns_view = types.SimpleNamespace(window=lambda: fake_ns_win)
    monkeypatch.setitem(sys.modules, "objc", types.SimpleNamespace(objc_object=lambda **_kw: fake_ns_view))
    monkeypatch.setitem(
        sys.modules,
        "AppKit",
        types.SimpleNamespace(
            NSWindowCollectionBehaviorCanJoinAllSpaces=1,
            NSWindowCollectionBehaviorStationary=16,
            NSWindowCollectionBehaviorFullScreenAuxiliary=256,
            NSWindowStyleMaskNonactivatingPanel=128,
            NSFloatingWindowLevel=3,
        ),
    )

    from PySide6.QtCore import Qt

    w = QWidget()
    monkeypatch.setattr(w, "winId", lambda: 123456)
    try:
        # Hidden widget: enables NonactivatingPanel + disables hidesOnDeactivate without ordering front yet
        assert wt.apply_click_through(w) is True
        if hasattr(Qt.WidgetAttribute, "WA_MacAlwaysShowToolWindow"):
            assert w.testAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow) is True
        assert recorded["style_mask"] == (0x0E | 128)
        assert recorded["ignores"] is True
        assert recorded["hides_on_deactivate"] is False
        assert recorded["shadow"] is False
        assert recorded["behavior"] == (1 | 16 | 256)
        assert recorded["level"] == 3
        assert recorded.get("ordered_front", 0) == 0

        # Visible widget (e.g. inactive Coach on macOS): orders front without stealing focus
        monkeypatch.setattr(w, "isVisible", lambda: True)
        assert wt.apply_click_through(w) is True
        assert recorded.get("ordered_front") == 1
    finally:
        w.close()


def test_apply_click_through_win32_applies_exstyle(qapp, monkeypatch):
    from PySide6.QtWidgets import QWidget

    monkeypatch.setattr(wt, "_platform", lambda: "win32")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "windows")

    calls: list[tuple[int, int]] = []
    fake_user32 = types.SimpleNamespace(
        GetWindowLongPtrW=lambda _hwnd, _idx: 0x00000100,
        SetWindowLongPtrW=lambda _hwnd, idx, val: calls.append((idx, val)),
    )
    monkeypatch.setattr(wt, "_win32_user32", lambda: fake_user32)

    w = QWidget()
    monkeypatch.setattr(w, "winId", lambda: 999)
    try:
        assert wt.apply_click_through(w) is True
        assert len(calls) == 1
        idx, val = calls[0]
        assert idx == wt._GWL_EXSTYLE
        expected_bits = (
            wt._WS_EX_TRANSPARENT | wt._WS_EX_LAYERED | wt._WS_EX_NOACTIVATE | wt._WS_EX_TOOLWINDOW
        )
        assert (val & expected_bits) == expected_bits
    finally:
        w.close()


def test_win32_ctypes_64bit_prototypes_and_high_hwnd(qapp, monkeypatch):
    import ctypes

    from PySide6.QtWidgets import QWidget

    fn_type = ctypes.CFUNCTYPE(ctypes.c_int)
    fake_dll = types.SimpleNamespace(
        GetForegroundWindow=fn_type(lambda: 0),
        GetWindowLongPtrW=fn_type(lambda: 0),
        SetWindowLongPtrW=fn_type(lambda: 0),
    )
    wt._configure_win32_user32(fake_dll)
    assert fake_dll.GetForegroundWindow.restype is ctypes.c_void_p
    assert fake_dll.GetWindowLongPtrW.restype is ctypes.c_ssize_t
    assert fake_dll.SetWindowLongPtrW.argtypes == [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    assert fake_dll.SetWindowLongPtrW.restype is ctypes.c_ssize_t

    high_hwnd = 0x0000010000012345
    monkeypatch.setattr(wt, "_platform", lambda: "win32")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "windows")
    seen_hwnds: list[int] = []
    fake_user32 = types.SimpleNamespace(
        GetForegroundWindow=lambda: high_hwnd,
        GetWindowThreadProcessId=lambda hwnd, _pid: seen_hwnds.append(hwnd.value) or 0,
        GetWindowTextW=lambda hwnd, buf, _n: setattr(buf, "value", "MTGA") or 4,
        GetWindowLongPtrW=lambda hwnd, _idx: seen_hwnds.append(hwnd.value) or 0,
        SetWindowLongPtrW=lambda hwnd, _idx, _val: seen_hwnds.append(hwnd.value) or 0,
    )
    monkeypatch.setattr(wt, "_win32_user32", lambda: fake_user32)
    assert wt.is_mtga_or_coach_foreground() is True
    w = QWidget()
    monkeypatch.setattr(w, "winId", lambda: high_hwnd)
    try:
        assert wt.apply_click_through(w) is True
    finally:
        w.close()
    assert seen_hwnds and all(h == high_hwnd for h in seen_hwnds)


def test_physical_rect_to_logical_scales_win32_and_preserves_darwin():
    from PySide6.QtCore import QRect

    def _fake_screen(x: int, y: int, w: int, h: int, dpr: float):
        return types.SimpleNamespace(
            geometry=lambda: QRect(x, y, w, h),
            devicePixelRatio=lambda: dpr,
        )

    win_screen_150 = [_fake_screen(0, 0, 1707, 960, 1.5)]
    assert wt.physical_rect_to_logical((150, 90, 1920, 1080), platform="win32", screens=win_screen_150) == (
        100,
        60,
        1280,
        720,
    )

    win_screen_200 = [_fake_screen(0, 0, 1920, 1080, 2.0)]
    assert wt.physical_rect_to_logical((0, 0, 3840, 2160), platform="win32", screens=win_screen_200) == (
        0,
        0,
        1920,
        1080,
    )

    assert wt.physical_rect_to_logical((200, 100, 1600, 900), platform="linux", screens=win_screen_200) == (
        100,
        50,
        800,
        450,
    )

    # macOS Quartz bounds are already logical points -> never double-divided on Retina
    assert wt.physical_rect_to_logical((100, 78, 1280, 720), platform="darwin", screens=win_screen_200) == (
        100,
        78,
        1280,
        720,
    )
    # Negative secondary-display macOS logical coords stay untouched across heterogeneous DPI screens
    mixed_mac_screens = [
        _fake_screen(0, 0, 5120, 2160, 1.0),
        _fake_screen(-1728, 360, 1728, 1117, 2.0),
    ]
    assert wt.physical_rect_to_logical(
        (-1600, 420, 1600, 900), platform="darwin", screens=mixed_mac_screens
    ) == (-1600, 420, 1600, 900)


def test_darwin_multidisplay_negative_coords_alpha_skip_and_middle_dot(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "darwin")

    displays = {
        1: types.SimpleNamespace(
            origin=types.SimpleNamespace(x=0.0, y=0.0),
            size=types.SimpleNamespace(width=5120.0, height=2160.0),
        ),
        2: types.SimpleNamespace(
            origin=types.SimpleNamespace(x=-1920.0, y=360.0),
            size=types.SimpleNamespace(width=1920.0, height=1080.0),
        ),
    }

    def _make_multi_quartz(window_list):
        return types.SimpleNamespace(
            kCGWindowListOptionOnScreenOnly="OPT_ONSCREEN",
            kCGNullWindowID="NULL_WINDOW",
            CGWindowListCopyWindowInfo=lambda _opt, _rel: window_list,
            CGGetActiveDisplayList=lambda _max, _arr, _cnt: (0, list(displays.keys()), len(displays)),
            CGDisplayBounds=lambda disp: displays[disp],
            CGMainDisplayID=lambda: 1,
        )

    # Hidden alpha=0 helper window skipped; fractional negative coordinates rounded cleanly;
    # live middle-dot multi-account title "MTGA · Account 1" matched cleanly.
    q = _make_multi_quartz(
        [
            {
                "kCGWindowOwnerPID": 18398,
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowName": "",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 0.0,
                "kCGWindowBounds": {"X": 0.0, "Y": 0.0, "Width": 1600.0, "Height": 928.0},
            },
            {
                "kCGWindowOwnerPID": 18398,
                "kCGWindowOwnerName": "MTGA · Account 1",
                "kCGWindowName": "MTGA · Account 1",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": -1800.6, "Y": 400.4, "Width": 1600.0, "Height": 928.0},
            },
        ]
    )
    monkeypatch.setattr(wt, "_load_quartz", lambda: q)
    assert wt.get_mtga_window_rect() == (-1801, 400, 1600, 928)
    assert wt.get_mtga_client_rect(screen_size=(3200, 1800)) == (-1801, 428, 1600, 900)

    # Fullscreen on secondary display at negative X -> 0pt title bar inset (even without bridge_screen_size)
    wt.clear_cache()
    q_fs = _make_multi_quartz(
        [
            {
                "kCGWindowOwnerPID": 18398,
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowName": "MTGA · Account 1",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": -1920.0, "Y": 360.0, "Width": 1920.0, "Height": 1080.0},
            }
        ]
    )
    monkeypatch.setattr(wt, "_load_quartz", lambda: q_fs)
    assert wt.get_mtga_client_rect() == (-1920, 360, 1920, 1080)

    # Live ultrawide windowed case: (3394, 117, 1600, 928) on 5120x2160 -> exact (3394, 145, 1600, 900)
    wt.clear_cache()
    q_live = _make_multi_quartz(
        [
            {
                "kCGWindowOwnerPID": 18398,
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowName": "MTGA · Account 1",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 3394.0, "Y": 117.0, "Width": 1600.0, "Height": 928.0},
            }
        ]
    )
    monkeypatch.setattr(wt, "_load_quartz", lambda: q_live)
    assert wt.get_mtga_client_rect(screen_size=(1600, 900)) == (3394, 145, 1600, 900)
    wt.clear_cache()
    assert wt.get_mtga_client_rect(screen_size=(3200, 1800)) == (3394, 145, 1600, 900)


# -- Multi-account pinning (macOS, Windows, Linux) & sibling Coach focus ------


def test_darwin_multi_account_pins_each_coach_to_its_own_arena_window(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "darwin")

    # Account 2 sits ABOVE Account 1 in Quartz z-order; both share owner="MTGA"
    dual_windows = [
        {
            "kCGWindowOwnerPID": 93860,
            "kCGWindowOwnerName": "MTGA",
            "kCGWindowName": "MTGA · Account 2",
            "kCGWindowLayer": 0,
            "kCGWindowAlpha": 1.0,
            "kCGWindowBounds": {"X": 3395.0, "Y": 1076.0, "Width": 1600.0, "Height": 928.0},
        },
        {
            "kCGWindowOwnerPID": 18398,
            "kCGWindowOwnerName": "MTGA",
            "kCGWindowName": "MTGA · Account 1",
            "kCGWindowLayer": 0,
            "kCGWindowAlpha": 1.0,
            "kCGWindowBounds": {"X": 3394.0, "Y": 117.0, "Width": 1600.0, "Height": 928.0},
        },
    ]
    _install_quartz(monkeypatch, dual_windows, display_bounds=(0, 0, 5120, 2160))

    # Account 1 Coach MUST lock onto Account 1 despite Account 2 being higher in z-order
    monkeypatch.setenv("MTGACOACH_ARENA_PID", "18398")
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 1")
    assert wt.get_mtga_window_rect() == (3394, 117, 1600, 928)
    assert wt.get_mtga_client_rect(screen_size=(3200, 1800)) == (3394, 145, 1600, 900)

    # Account 2 Coach locks onto Account 2 (cache key isolates both accounts cleanly)
    monkeypatch.setenv("MTGACOACH_ARENA_PID", "93860")
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 2")
    assert wt.get_mtga_window_rect() == (3395, 1076, 1600, 928)
    assert wt.get_mtga_client_rect(screen_size=(3200, 1800)) == (3395, 1104, 1600, 900)

    # Stale PID after Arena restart still matches via exact instance label
    monkeypatch.setenv("MTGACOACH_ARENA_PID", "999999")
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 1")
    assert wt.get_mtga_window_rect() == (3394, 117, 1600, 928)

    # Opposite-decision control (fail-closed): pinned Account 3 never hijacks Account 1 or 2
    monkeypatch.setenv("MTGACOACH_ARENA_PID", "777777")
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 3")
    assert wt.get_mtga_window_rect() is None
    assert wt.get_mtga_client_rect() is None

    # Opposite-decision control: PID-only pin without label also fails closed when missing
    monkeypatch.setenv("MTGACOACH_ARENA_PID", "777777")
    monkeypatch.delenv("MTGACOACH_INSTANCE_LABEL", raising=False)
    assert wt.get_mtga_window_rect() is None

    # Non-ASCII digit env var (e.g. "²") must not raise ValueError
    monkeypatch.setenv("MTGACOACH_ARENA_PID", "²")
    assert wt._configured_target_arena_pid("MTGA") is None

    # Non-MTGA app (Chrome tab titled "MTGA - Account 1") must never match as Arena
    monkeypatch.delenv("MTGACOACH_ARENA_PID", raising=False)
    monkeypatch.delenv("MTGACOACH_INSTANCE_LABEL", raising=False)
    wt.clear_cache()
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerPID": 1590,
                "kCGWindowOwnerName": "Google Chrome",
                "kCGWindowName": "MTGA - Account 1",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 0.0, "Y": 0.0, "Width": 1600.0, "Height": 900.0},
            }
        ],
    )
    assert wt.get_mtga_window_rect() is None


def test_win32_and_linux_multi_account_pinning_and_fail_closed(monkeypatch):
    # Windows: PID match takes precedence, then exact instance label (stale PID), fail-closed otherwise
    fake_gw = types.SimpleNamespace(
        getWindowsWithTitle=lambda _t: [
            _FakeWin("MTGA - Account 2", left=10, top=500, width=1280, height=720, hwnd=202),
            _FakeWin("MTGA - Account 1", left=10, top=10, width=1280, height=720, hwnd=101),
        ]
    )
    monkeypatch.setattr(wt, "gw", fake_gw)
    monkeypatch.setattr(wt, "_win32_window_pid", lambda hwnd: 1111 if hwnd == 101 else 2222)

    monkeypatch.setenv("MTGACOACH_ARENA_PID", "1111")
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 1")
    assert wt._win32_rect("MTGA") == (10, 10, 1280, 720)

    monkeypatch.setenv("MTGACOACH_ARENA_PID", "2222")
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 2")
    assert wt._win32_rect("MTGA") == (10, 500, 1280, 720)

    # Stale PID falls back to exact instance label
    monkeypatch.setenv("MTGACOACH_ARENA_PID", "9999")
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 1")
    assert wt._win32_rect("MTGA") == (10, 10, 1280, 720)

    monkeypatch.setenv("MTGACOACH_ARENA_PID", "9999")
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 3")
    assert wt._win32_rect("MTGA") is None

    # Linux: supports PID-only pinning (via _NET_WM_PID), instance label, skips unmapped
    # Wine helper windows, and fails closed when pinned target is absent.
    monkeypatch.delenv("MTGACOACH_ARENA_PID", raising=False)
    monkeypatch.setattr(
        wt.shutil,
        "which",
        lambda cmd: f"/usr/bin/{cmd}" if cmd in ("xwininfo", "xprop") else None,
    )

    def fake_run(cmd, **_kwargs):
        if cmd[0].endswith("xwininfo") and "-tree" in cmd:
            return types.SimpleNamespace(
                returncode=0,
                stdout=(
                    '  0x2000000 "MTGA - Account 1": ("mtga.exe" "mtga.exe")\n'
                    '  0x2000001 "MTGA - Account 2": ("mtga.exe" "mtga.exe")\n'
                    '  0x2000002 "MTGA - Account 1": ("mtga.exe" "mtga.exe")\n'
                ),
            )
        if cmd[0].endswith("xprop") and "_NET_WM_PID" in cmd:
            if "0x2000001" in cmd:
                return types.SimpleNamespace(returncode=0, stdout="_NET_WM_PID(CARDINAL) = 2222\n")
            if "0x2000002" in cmd or "0x2000000" in cmd:
                return types.SimpleNamespace(returncode=0, stdout="_NET_WM_PID(CARDINAL) = 1111\n")
        if "0x2000000" in cmd:
            # Unmapped helper window earlier in X11 tree must be skipped, not abort search
            return types.SimpleNamespace(
                returncode=0,
                stdout=(
                    "Absolute upper-left X:  0\n"
                    "Absolute upper-left Y:  0\n"
                    "Width: 1\n"
                    "Height: 1\n"
                    "Map State: IsUnMapped\n"
                ),
            )
        if "0x2000002" in cmd:
            return types.SimpleNamespace(
                returncode=0,
                stdout=(
                    "Absolute upper-left X:  40\n"
                    "Absolute upper-left Y:  60\n"
                    "Width: 1600\n"
                    "Height: 900\n"
                    "Map State: IsViewable\n"
                ),
            )
        return types.SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(wt.subprocess, "run", fake_run)
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 1")
    assert wt._linux_rect("MTGA") == (40, 60, 1600, 900)

    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 3")
    assert wt._linux_rect("MTGA") is None

    # PID-only pinning on Linux: matches PID 1111 and fails closed on missing PID 9999
    monkeypatch.delenv("MTGACOACH_INSTANCE_LABEL", raising=False)
    monkeypatch.setenv("MTGACOACH_ARENA_PID", "1111")
    assert wt._linux_rect("MTGA") == (40, 60, 1600, 900)

    monkeypatch.setenv("MTGACOACH_ARENA_PID", "9999")
    assert wt._linux_rect("MTGA") is None


def test_darwin_foreground_recognizes_sibling_python_coach_and_rejects_non_coach_apps(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "darwin")
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerPID": 45803,
                "kCGWindowOwnerName": "Python",
                "kCGWindowName": "MTGA Coach — Dev (3e07af7) · Account 1",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 2552, "Y": 154, "Width": 807, "Height": 920},
            },
            {
                "kCGWindowOwnerPID": 45899,
                "kCGWindowOwnerName": "Python",
                "kCGWindowName": "Jupyter Notebook — mtgacoach",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 100, "Y": 100, "Width": 900, "Height": 700},
            },
            {
                "kCGWindowOwnerPID": 1590,
                "kCGWindowOwnerName": "Google Chrome",
                "kCGWindowName": "My Profile — mtgacoach.com",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 94, "Y": 30, "Width": 2005, "Height": 2020},
            },
            {
                "kCGWindowOwnerPID": 29403,
                "kCGWindowOwnerName": "Vesktop",
                "kCGWindowName": "Discord | #patron-lounge | MTGA Coach",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 757, "Y": 322, "Width": 1730, "Height": 1048},
            },
            {
                "kCGWindowOwnerPID": 9002,
                "kCGWindowOwnerName": "MTGA_Draft_Tool",
                "kCGWindowName": "MTGA - Draft",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 48, "Y": 33, "Width": 600, "Height": 994},
            },
            {
                "kCGWindowOwnerPID": 93860,
                "kCGWindowOwnerName": "MTGA",
                "kCGWindowName": "MTGA · Account 2",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 3395, "Y": 1076, "Width": 1600, "Height": 928},
            },
        ],
    )

    def _mock_appkit(pid: int, name: str):
        front = types.SimpleNamespace(processIdentifier=lambda: pid, localizedName=lambda: name)
        ws = types.SimpleNamespace(frontmostApplication=lambda: front)
        appkit = types.SimpleNamespace(NSWorkspace=types.SimpleNamespace(sharedWorkspace=lambda: ws))
        monkeypatch.setitem(sys.modules, "AppKit", appkit)

    # Sibling source-launched Coach reporting localizedName="Python" -> recognized as Coach foreground
    _mock_appkit(45803, "Python")
    assert wt.is_mtga_or_coach_foreground() is True

    # Opposite-decision controls: Chrome/Discord/VS Code/unrelated Python/3P tools MUST return False
    _mock_appkit(45899, "Python")
    assert wt.is_mtga_or_coach_foreground() is False

    _mock_appkit(1590, "Google Chrome")
    assert wt.is_mtga_or_coach_foreground() is False

    _mock_appkit(29403, "Vesktop")
    assert wt.is_mtga_or_coach_foreground() is False

    _mock_appkit(9002, "MTGA_Draft_Tool")
    assert wt.is_mtga_or_coach_foreground() is False

    # AppKit-unavailable Quartz fallback also rejects Chrome/MTGA_Draft_Tool when frontmost
    monkeypatch.setitem(sys.modules, "AppKit", None)
    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerPID": 1590,
                "kCGWindowOwnerName": "Google Chrome",
                "kCGWindowName": "My Profile — MTGA Coach",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 94, "Y": 30, "Width": 2005, "Height": 2020},
            },
        ],
    )
    assert wt.is_mtga_or_coach_foreground() is False

    _install_quartz(
        monkeypatch,
        [
            {
                "kCGWindowOwnerPID": 9002,
                "kCGWindowOwnerName": "MTGA_Draft_Tool",
                "kCGWindowName": "MTGA - Draft",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 48, "Y": 33, "Width": 600, "Height": 994},
            },
        ],
    )
    assert wt.is_mtga_or_coach_foreground() is False


# -- Phase 4 cross-platform DPI, Win32, Linux/Wayland, macOS & settings tests -


@pytest.mark.parametrize(
    "dpr,screen_w_log,screen_h_log,phys_rect,expected_logical",
    [
        (1.25, 2048, 1152, (250, 125, 1600, 900), (200, 100, 1280, 720)),
        (1.5, 2560, 1440, (300, 150, 2400, 1350), (200, 100, 1600, 900)),
        # 2560x1440 @ 175% -> QRect rounds width/height to 1463x823 (1463 * 1.75 = 2560.25)
        (1.75, 1463, 823, (350, 175, 1750, 980), (200, 100, 1000, 560)),
        (2.0, 1920, 1080, (400, 200, 3200, 1800), (200, 100, 1600, 900)),
    ],
)
def test_win32_dpi_scaling_single_monitor_125_150_175_200(
    dpr, screen_w_log, screen_h_log, phys_rect, expected_logical
):
    from PySide6.QtCore import QRect

    scr = types.SimpleNamespace(
        geometry=lambda: QRect(0, 0, screen_w_log, screen_h_log),
        devicePixelRatio=lambda: dpr,
    )
    assert wt.physical_rect_to_logical(phys_rect, platform="win32", screens=[scr]) == expected_logical


def test_win32_client_rect_fallback_handles_200pct_dpi_frame_borders(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "win32")
    # At 200% DPI: side borders = 16px each (w-bw = 32), titlebar + bottom = 62 + 16 = 78px
    monkeypatch.setattr(
        wt,
        "gw",
        types.SimpleNamespace(
            getWindowsWithTitle=lambda _t: [
                _FakeWin("MTGA", left=100, top=50, width=1952, height=1158, hwnd=77)
            ]
        ),
    )
    monkeypatch.setattr(wt, "_win32_client_rect_for_hwnd", lambda _hwnd: None)
    assert wt.get_mtga_client_rect(screen_size=(1920, 1080)) == (116, 112, 1920, 1080)


def test_win32_mixed_dpi_multimonitor_native_logical_and_negative_x():
    from PySide6.QtCore import QRect

    def _scr(x: int, y: int, w: int, h: int, dpr: float):
        return types.SimpleNamespace(
            geometry=lambda: QRect(x, y, w, h),
            devicePixelRatio=lambda: dpr,
        )

    # 1. Windows Qt6 native-origin: primary 4K @ 150% + right 1440p @ 125%
    #    Window center cx=5640 falls inside BOTH [3840, 6400] (native) AND [4800, 7360] (gx*dpr).
    #    Must resolve unambiguously to native origin (3840, 0), NOT (4800, 0).
    primary_150 = _scr(0, 0, 2560, 1440, 1.5)
    right_125 = _scr(3840, 0, 2048, 1152, 1.25)
    assert wt.physical_rect_to_logical(
        (5000, 100, 1280, 720), platform="win32", screens=[primary_150, right_125]
    ) == (4768, 80, 1024, 576)
    assert wt.physical_rect_to_logical(
        (300, 150, 2400, 1350), platform="win32", screens=[primary_150, right_125]
    ) == (200, 100, 1600, 900)

    # 2. Windows Qt6 native-origin: primary 4K @ 150% + right 1080p @ 100%
    right_100 = _scr(3840, 0, 1920, 1080, 1.0)
    assert wt.physical_rect_to_logical(
        (3940, 90, 1600, 900), platform="win32", screens=[primary_150, right_100]
    ) == (3940, 90, 1600, 900)

    # 3. Windows Qt6 native-origin: primary 4K @ 150% + right 4K @ 200%
    right_200 = _scr(3840, 0, 1920, 1080, 2.0)
    assert wt.physical_rect_to_logical(
        (4240, 200, 3200, 1800), platform="win32", screens=[primary_150, right_200]
    ) == (4040, 100, 1600, 900)

    # 4. Negative-X left monitor (Windows Qt6 native-origin): 1080p @ 125% left of 4K @ 150%
    #    cx=-1000 falls inside BOTH [-1920, 0] (native) AND [-2400, -480] (gx*dpr).
    left_125 = _scr(-1920, 0, 1536, 864, 1.25)
    assert wt.physical_rect_to_logical(
        (-1800, 100, 1600, 900), platform="win32", screens=[primary_150, left_125]
    ) == (-1824, 80, 1280, 720)

    # 5. Negative-X left monitor @ 175% (sub-pixel rounding sliver 1463*1.75=2560.25 must not disqualify native layout)
    left_175 = _scr(-2560, 0, 1463, 823, 1.75)
    assert wt.physical_rect_to_logical(
        (-2210, 175, 1750, 980), platform="win32", screens=[primary_150, left_175]
    ) == (-2360, 100, 1000, 560)

    # 6. Negative-X left monitor @ 100% left of 4K @ 150%
    left_100 = _scr(-1920, 0, 1920, 1080, 1.0)
    assert wt.physical_rect_to_logical(
        (-1800, 100, 1600, 900), platform="win32", screens=[primary_150, left_100]
    ) == (-1800, 100, 1600, 900)

    # 7. Logical-origin dual 4K @ 200% (e.g. global QT_SCALE_FACTOR=2 on X11)
    dual_200_logical = [_scr(0, 0, 1920, 1080, 2.0), _scr(1920, 0, 1920, 1080, 2.0)]
    assert wt.physical_rect_to_logical(
        (4240, 200, 3200, 1800), platform="linux", screens=dual_200_logical
    ) == (2120, 100, 1600, 900)

    # 8. Logical-origin mixed-DPI: primary @ 150% + right @ 100% starting at logical x=2560
    mixed_logical_right = [primary_150, _scr(2560, 0, 1920, 1080, 1.0)]
    assert wt.physical_rect_to_logical(
        (3940, 100, 1600, 900), platform="win32", screens=mixed_logical_right
    ) == (2660, 100, 1600, 900)

    # 9. Logical-origin negative-X left @ 125% left of primary @ 150%
    mixed_logical_left = [primary_150, _scr(-1536, 0, 1536, 864, 1.25)]
    assert wt.physical_rect_to_logical(
        (-1800, 100, 1600, 900), platform="win32", screens=mixed_logical_left
    ) == (-1440, 80, 1280, 720)


def test_apply_win32_click_through_calls_set_window_pos_framechanged(qapp, monkeypatch):
    import ctypes

    from PySide6.QtWidgets import QWidget

    # Verify 64-bit-safe prototype registration on real ctypes _CFuncPtr
    fn_type = ctypes.CFUNCTYPE(ctypes.c_int)
    fake_dll = types.SimpleNamespace(SetWindowPos=fn_type(lambda: 1))
    wt._configure_win32_user32(fake_dll)
    assert fake_dll.SetWindowPos.argtypes == [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    assert fake_dll.SetWindowPos.restype is ctypes.c_int

    monkeypatch.setattr(wt, "_platform", lambda: "win32")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "windows")

    high_hwnd = 0x0000010000054321
    events: list[tuple[str, Any]] = []
    fake_user32 = types.SimpleNamespace(
        GetWindowLongPtrW=lambda hwnd, idx: 0x00000100,
        SetWindowLongPtrW=lambda hwnd, idx, val: events.append(("set_long", hwnd.value, idx, val)) or 0,
        SetWindowPos=lambda hwnd, after, x, y, cx, cy, flags: (
            events.append(("set_pos", hwnd.value, after, x, y, cx, cy, flags)) or 1
        ),
    )
    monkeypatch.setattr(wt, "_win32_user32", lambda: fake_user32)

    w = QWidget()
    monkeypatch.setattr(w, "winId", lambda: high_hwnd)
    try:
        assert wt.apply_click_through(w) is True
    finally:
        w.close()

    assert [e[0] for e in events] == ["set_long", "set_pos"]
    _, long_hwnd, idx, ex_style = events[0]
    assert long_hwnd == high_hwnd
    assert idx == wt._GWL_EXSTYLE
    expected_ex = wt._WS_EX_TRANSPARENT | wt._WS_EX_LAYERED | wt._WS_EX_NOACTIVATE | wt._WS_EX_TOOLWINDOW
    assert (ex_style & expected_ex) == expected_ex

    _, pos_hwnd, after, x, y, cx, cy, flags = events[1]
    assert pos_hwnd == high_hwnd
    assert (after, x, y, cx, cy) == (0, 0, 0, 0, 0)
    expected_swp = (
        wt._SWP_NOMOVE | wt._SWP_NOSIZE | wt._SWP_NOZORDER | wt._SWP_NOACTIVATE | wt._SWP_FRAMECHANGED
    )
    assert flags == expected_swp


def test_win32_is_foreground_alt_tab_auto_hide_and_coach_recognition(monkeypatch):
    monkeypatch.setattr(wt, "_platform", lambda: "win32")

    state = {"hwnd": 1001, "pid": 9000, "title": "MTGA"}
    fake_user32 = types.SimpleNamespace(
        GetForegroundWindow=lambda: state["hwnd"],
        GetWindowTextW=lambda _hwnd, buf, _n: setattr(buf, "value", state["title"]) or len(state["title"]),
    )
    monkeypatch.setattr(wt, "_win32_user32", lambda: fake_user32)
    monkeypatch.setattr(wt, "_win32_window_pid", lambda _hwnd: state["pid"])

    # MTGA and multi-account MTGA stay visible
    assert wt.is_mtga_or_coach_foreground() is True
    state["title"] = "MTGA · Account 2"
    assert wt.is_mtga_or_coach_foreground() is True

    # Own process (even a sub-dialog) and sibling Coach window stay visible
    state["pid"] = os.getpid()
    state["title"] = "Visual Overlay Settings"
    assert wt.is_mtga_or_coach_foreground() is True

    state["pid"] = 7777
    state["title"] = "MTGA Coach — Dev · Account 2"
    assert wt.is_mtga_or_coach_foreground() is True

    # Alt-Tab to Chrome, Discord, Firefox, or tabs mentioning MTGA Coach -> auto-hide (False)
    for other_title in (
        "Google Chrome",
        "Discord",
        "Mozilla Firefox",
        "Discord | #bug-reports | MTGA Coach",
        "My Profile — MTGA Coach - Google Chrome",
    ):
        state["title"] = other_title
        assert wt.is_mtga_or_coach_foreground() is False, other_title

    # Empty foreground HWND -> False
    state["hwnd"] = 0
    assert wt.is_mtga_or_coach_foreground() is False

    # pygetwindow fallback when user32 is unavailable
    monkeypatch.setattr(wt, "_win32_user32", lambda: None)
    monkeypatch.setattr(
        wt,
        "gw",
        types.SimpleNamespace(getActiveWindow=lambda: _FakeWin("Mozilla Firefox")),
    )
    assert wt.is_mtga_or_coach_foreground() is False
    monkeypatch.setattr(
        wt,
        "gw",
        types.SimpleNamespace(getActiveWindow=lambda: _FakeWin("MTGA")),
    )
    assert wt.is_mtga_or_coach_foreground() is True


def test_linux_x11_xshape_click_through_and_alt_tab_auto_hide(qapp, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget

    monkeypatch.setattr(wt, "_platform", lambda: "linux")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "xcb")

    calls: list[tuple[str, tuple[Any, ...]]] = []

    class _FakeX11:
        def XOpenDisplay(self, name):
            calls.append(("XOpenDisplay", (name,)))
            return 0xDEADBEEF

        def XFlush(self, dpy):
            calls.append(("XFlush", (dpy,)))

        def XCloseDisplay(self, dpy):
            calls.append(("XCloseDisplay", (dpy,)))

    class _FakeXExt:
        def XShapeCombineRectangles(self, *args):
            calls.append(("XShapeCombineRectangles", args))

    fake_x11 = _FakeX11()
    fake_xext = _FakeXExt()

    def _fake_cdll(name: str):
        if name == "libX11.so.6":
            return fake_x11
        if name == "libXext.so.6":
            return fake_xext
        raise AssertionError(f"Unexpected CDLL load: {name}")

    monkeypatch.setattr(wt.ctypes, "CDLL", _fake_cdll)

    w = QWidget()
    monkeypatch.setattr(w, "winId", lambda: 0x1234567)
    try:
        assert wt.apply_click_through(w) is True
        assert w.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert w.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        flags = w.windowFlags()
        assert bool(flags & Qt.WindowType.WindowTransparentForInput)
        assert bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus)
    finally:
        w.close()

    assert [c[0] for c in calls] == [
        "XOpenDisplay",
        "XShapeCombineRectangles",
        "XFlush",
        "XCloseDisplay",
    ]
    shape_args = calls[1][1]
    assert shape_args[0] == 0xDEADBEEF
    assert shape_args[1].value == 0x1234567
    assert shape_args[2:] == (wt._X11_SHAPE_INPUT, 0, 0, None, 0, wt._X11_SHAPE_SET, wt._X11_YX_BANDED)

    # X11 Alt-Tab auto-hide via xprop & xdotool across Chrome/Discord/Firefox vs MTGA/Coach
    monkeypatch.setattr(wt.shutil, "which", lambda cmd: f"/usr/bin/{cmd}" if cmd == "xprop" else None)

    active = {"pid": 50001, "name": "Mozilla Firefox"}

    def _fake_xprop(cmd, **_kw):
        if "-root" in cmd:
            return types.SimpleNamespace(
                returncode=0, stdout="_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2a00099\n"
            )
        return types.SimpleNamespace(
            returncode=0,
            stdout=f'_NET_WM_PID(CARDINAL) = {active["pid"]}\n_NET_WM_NAME(UTF8_STRING) = "{active["name"]}"\n',
        )

    monkeypatch.setattr(wt.subprocess, "run", _fake_xprop)
    for app_name in (
        "Mozilla Firefox",
        "Google Chrome",
        "Discord",
        "Discord | #bug-reports | MTGA Coach",
    ):
        active["name"] = app_name
        assert wt.is_mtga_or_coach_foreground() is False, app_name

    for allowed_name in ("MTGA", "MTGA · Account 1", "MTGA Coach — Dev"):
        active["name"] = allowed_name
        assert wt.is_mtga_or_coach_foreground() is True, allowed_name

    active["pid"] = os.getpid()
    active["name"] = "Visual Overlay Settings"
    assert wt.is_mtga_or_coach_foreground() is True

    # xdotool fallback when xprop is absent
    monkeypatch.setattr(wt.shutil, "which", lambda cmd: f"/usr/bin/{cmd}" if cmd == "xdotool" else None)
    xdotool_state = {"pid": "50002", "name": "Discord"}

    def _fake_xdotool(cmd, **_kw):
        if "getwindowpid" in cmd:
            return types.SimpleNamespace(returncode=0, stdout=f"{xdotool_state['pid']}\n")
        return types.SimpleNamespace(returncode=0, stdout=f"{xdotool_state['name']}\n")

    monkeypatch.setattr(wt.subprocess, "run", _fake_xdotool)
    assert wt.is_mtga_or_coach_foreground() is False
    xdotool_state["name"] = "MTGA"
    assert wt.is_mtga_or_coach_foreground() is True


def test_linux_pure_wayland_fallback_skips_x11_and_stays_non_blocking(qapp, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget

    monkeypatch.setattr(wt, "_platform", lambda: "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")

    # is_wayland_session() detection matrix
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "wayland")
    assert wt.is_wayland_session() is True
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "wayland-egl")
    assert wt.is_wayland_session() is True
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "xcb")
    assert wt.is_wayland_session() is False
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "offscreen")
    assert wt.is_wayland_session() is True

    monkeypatch.setattr(wt, "_platform", lambda: "darwin")
    assert wt.is_wayland_session() is False
    monkeypatch.setattr(wt, "_platform", lambda: "win32")
    assert wt.is_wayland_session() is False

    # Pure Wayland (no DISPLAY): MUST NOT spawn xprop/xdotool/xwininfo or load libX11
    monkeypatch.setattr(wt, "_platform", lambda: "linux")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "wayland")
    monkeypatch.setattr(wt.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    def _forbid_subprocess(*_a, **_kw):
        raise AssertionError("X11 subprocess must not be spawned on pure Wayland without DISPLAY")

    def _forbid_cdll(name: str):
        raise AssertionError(f"X11 library {name} must not be loaded on Wayland")

    monkeypatch.setattr(wt.subprocess, "run", _forbid_subprocess)
    monkeypatch.setattr(wt.ctypes, "CDLL", _forbid_cdll)

    assert wt.is_mtga_or_coach_foreground() is True
    assert wt.get_mtga_window_rect() is None
    assert wt.get_mtga_client_rect() is None

    w = QWidget()
    try:
        assert wt.apply_click_through(w) is False
        assert w.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert w.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        flags = w.windowFlags()
        assert bool(flags & Qt.WindowType.WindowTransparentForInput)
        assert bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus)
    finally:
        w.close()

    # Wayland + XWayland (DISPLAY set): still skips libX11 click-through, can track XWayland MTGA
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "wayland-egl")
    w2 = QWidget()
    try:
        assert wt.apply_click_through(w2) is False
    finally:
        w2.close()
    monkeypatch.setattr(
        wt.subprocess,
        "run",
        lambda cmd, **_kw: types.SimpleNamespace(
            returncode=0,
            stdout=(
                '  0x3000001 "MTGA": ("mtga.exe" "mtga.exe")\n'
                if "-tree" in cmd
                else (
                    "Absolute upper-left X:  0\n"
                    "Absolute upper-left Y:  0\n"
                    "Width: 1920\n"
                    "Height: 1080\n"
                    "Map State: IsViewable\n"
                )
            ),
        ),
    )
    wt.clear_cache()
    assert wt._linux_find_prefixed_rect("MTGA") == (0, 0, 1920, 1080)


def test_darwin_two_account_pinning_deactivation_persistence_and_non_activating_panel(qapp, monkeypatch):
    from PySide6.QtWidgets import QWidget

    monkeypatch.setattr(wt, "_platform", lambda: "darwin")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "cocoa")

    account_1_win = {
        "kCGWindowOwnerPID": 18398,
        "kCGWindowOwnerName": "MTGA",
        "kCGWindowName": "MTGA · Account 1",
        "kCGWindowLayer": 0,
        "kCGWindowAlpha": 1.0,
        "kCGWindowBounds": {"X": 100.0, "Y": 50.0, "Width": 1600.0, "Height": 928.0},
    }
    account_2_win = {
        "kCGWindowOwnerPID": 93860,
        "kCGWindowOwnerName": "MTGA",
        "kCGWindowName": "MTGA · Account 2",
        "kCGWindowLayer": 0,
        "kCGWindowAlpha": 1.0,
        "kCGWindowBounds": {"X": 1800.0, "Y": 50.0, "Width": 1600.0, "Height": 928.0},
    }
    coach_2_win = {
        "kCGWindowOwnerPID": 55555,
        "kCGWindowOwnerName": "Python",
        "kCGWindowName": "MTGA Coach — Dev · Account 2",
        "kCGWindowLayer": 0,
        "kCGWindowAlpha": 1.0,
        "kCGWindowBounds": {"X": 1800.0, "Y": 1020.0, "Width": 700.0, "Height": 820.0},
    }

    _install_quartz(
        monkeypatch, [account_2_win, account_1_win, coach_2_win], display_bounds=(0, 0, 5120, 2160)
    )

    # Coach 1 is pinned to Account 1
    monkeypatch.setenv("MTGACOACH_ARENA_PID", "18398")
    monkeypatch.setenv("MTGACOACH_INSTANCE_LABEL", "Account 1")
    assert wt.get_mtga_client_rect(screen_size=(3200, 1800)) == (100, 78, 1600, 900)

    def _mock_frontmost(pid: int, name: str):
        front = types.SimpleNamespace(processIdentifier=lambda: pid, localizedName=lambda: name)
        ws = types.SimpleNamespace(frontmostApplication=lambda: front)
        monkeypatch.setitem(
            sys.modules,
            "AppKit",
            types.SimpleNamespace(
                NSWorkspace=types.SimpleNamespace(sharedWorkspace=lambda: ws),
                NSWindowCollectionBehaviorCanJoinAllSpaces=1,
                NSWindowCollectionBehaviorStationary=16,
                NSWindowCollectionBehaviorFullScreenAuxiliary=256,
                NSWindowStyleMaskNonactivatingPanel=128,
                NSFloatingWindowLevel=3,
            ),
        )

    # Clicking Account 2 or Coach 2 (dev Python or packaged) MUST NOT hide Coach 1's overlay
    _mock_frontmost(93860, "MTGA")
    assert wt.is_mtga_or_coach_foreground() is True

    _mock_frontmost(55555, "Python")
    assert wt.is_mtga_or_coach_foreground() is True

    _mock_frontmost(55556, "MTGA Coach")
    assert wt.is_mtga_or_coach_foreground() is True

    # Clicking Chrome/Discord auto-hides Coach 1's overlay
    _mock_frontmost(1590, "Google Chrome")
    assert wt.is_mtga_or_coach_foreground() is False

    # Fail-closed: when Account 1 is minimized/closed, Coach 1 NEVER hijacks Account 2
    wt.clear_cache()
    _install_quartz(monkeypatch, [account_2_win, coach_2_win], display_bounds=(0, 0, 5120, 2160))
    assert wt.get_mtga_window_rect() is None
    assert wt.get_mtga_client_rect() is None

    # Verify non-activating panel + hidesOnDeactivate(False) + orderFrontRegardless() (no focus steal)
    recorded: dict[str, Any] = {}

    class _FakePanel:
        def __init__(self):
            self._mask = 0x01

        def styleMask(self):
            return self._mask

        def setStyleMask_(self, val):
            self._mask = val
            recorded["style_mask"] = val

        def setIgnoresMouseEvents_(self, val):
            recorded["ignores_mouse"] = val

        def setHidesOnDeactivate_(self, val):
            recorded["hides_on_deactivate"] = val

        def setHasShadow_(self, val):
            recorded["has_shadow"] = val

        def setCollectionBehavior_(self, val):
            recorded["collection_behavior"] = val

        def level(self):
            return 0

        def setLevel_(self, val):
            recorded["level"] = val

        def orderFrontRegardless(self):
            recorded["order_front_regardless"] = recorded.get("order_front_regardless", 0) + 1

        def makeKeyAndOrderFront_(self, _sender):
            raise AssertionError("Overlay must never call makeKeyAndOrderFront_ and steal keyboard focus")

    panel = _FakePanel()
    monkeypatch.setitem(
        sys.modules,
        "objc",
        types.SimpleNamespace(objc_object=lambda **_kw: types.SimpleNamespace(window=lambda: panel)),
    )

    w = QWidget()
    monkeypatch.setattr(w, "winId", lambda: 987654)
    monkeypatch.setattr(w, "isVisible", lambda: True)
    try:
        assert wt.apply_click_through(w) is True
    finally:
        w.close()

    assert recorded["style_mask"] == (0x01 | 128)
    assert recorded["ignores_mouse"] is True
    assert recorded["hides_on_deactivate"] is False
    assert recorded["collection_behavior"] == (1 | 16 | 256)
    assert recorded["level"] == 3
    assert recorded["order_front_regardless"] == 1


def test_settings_overlay_constructed_diff_and_grid_custom_rect_clear_to_none(tmp_path, monkeypatch):
    import json

    from arenamcp import settings as settings_mod

    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(settings_mod, "SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", settings_file)
    settings_mod.reset_settings()

    assert settings_mod.DEFAULTS["overlay_constructed_diff"] is False

    s = settings_mod.SettingsManager(settings_file)

    # overlay_constructed_diff defaults to False, toggles cleanly, and coerces strings
    assert s.get("overlay_constructed_diff") is False
    s.set("overlay_constructed_diff", True)
    assert s.get("overlay_constructed_diff") is True
    assert json.loads(settings_file.read_text())["overlay_constructed_diff"] is True

    reloaded = settings_mod.SettingsManager(settings_file)
    assert reloaded.get("overlay_constructed_diff") is True

    reloaded.set("overlay_constructed_diff", "false")
    assert reloaded.get("overlay_constructed_diff") is False
    assert json.loads(settings_file.read_text())["overlay_constructed_diff"] is False

    reloaded.set("overlay_constructed_diff", "yes")
    assert reloaded.get("overlay_constructed_diff") is True

    # overlay_grid_custom_rect saves cleanly and clears back to None on disk & across instances
    assert reloaded.get("overlay_grid_custom_rect") is None
    reloaded.set("overlay_grid_custom_rect", [0.12, 0.18, 0.72, 0.64])
    assert reloaded.get("overlay_grid_custom_rect") == [0.12, 0.18, 0.72, 0.64]
    assert json.loads(settings_file.read_text())["overlay_grid_custom_rect"] == [0.12, 0.18, 0.72, 0.64]

    other = settings_mod.SettingsManager(settings_file)
    assert other.get("overlay_grid_custom_rect") == [0.12, 0.18, 0.72, 0.64]

    reloaded.set("overlay_grid_custom_rect", None)
    assert reloaded.get("overlay_grid_custom_rect") is None
    assert json.loads(settings_file.read_text())["overlay_grid_custom_rect"] is None

    final = settings_mod.SettingsManager(settings_file)
    assert final.get("overlay_grid_custom_rect") is None


def test_apply_win32_click_through_32bit_set_window_long_w_fallback(qapp, monkeypatch):
    """32-bit Win32 fallback to SetWindowLongW (argtypes[2]=c_long) must accept plain int target_style."""
    import ctypes

    from PySide6.QtWidgets import QWidget

    monkeypatch.setattr(wt, "_platform", lambda: "win32")
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "windows")
    # Simulate Windows LLP64/32-bit c_long (32-bit c_int32, distinct from 64-bit c_ssize_t on macOS/Linux)
    monkeypatch.setattr(wt.ctypes, "c_long", ctypes.c_int32)

    recorded_32: list[tuple[int, int, int]] = []
    get_long_w = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_int)(
        lambda _hwnd, _idx: 0x00000100
    )
    set_long_w = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_int, ctypes.c_int32)(
        lambda hwnd, idx, val: recorded_32.append((int(hwnd or 0), int(idx), int(val))) or int(val)
    )
    fake_user32_32bit = types.SimpleNamespace(GetWindowLongW=get_long_w, SetWindowLongW=set_long_w)
    monkeypatch.setattr(wt, "_win32_user32", lambda: fake_user32_32bit)

    w = QWidget()
    monkeypatch.setattr(w, "winId", lambda: 0x123456)
    try:
        assert wt.apply_click_through(w) is True
    finally:
        w.close()

    assert set_long_w.argtypes == [ctypes.c_void_p, ctypes.c_int, ctypes.c_int32]
    assert len(recorded_32) == 1
    hwnd_seen, idx_seen, style_seen = recorded_32[0]
    assert hwnd_seen == 0x123456
    assert idx_seen == wt._GWL_EXSTYLE
    expected_bits = wt._WS_EX_TRANSPARENT | wt._WS_EX_LAYERED | wt._WS_EX_NOACTIVATE | wt._WS_EX_TOOLWINDOW
    assert (style_seen & expected_bits) == expected_bits

    # Opposite / 64-bit control: real ctypes SetWindowLongPtrW (argtypes[2]=c_ssize_t) also works cleanly
    recorded_64: list[tuple[int, int, int]] = []
    get_long_ptr = ctypes.CFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_int)(
        lambda _hwnd, _idx: 0x00000100
    )
    set_long_ptr = ctypes.CFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t)(
        lambda hwnd, idx, val: recorded_64.append((int(hwnd or 0), int(idx), int(val))) or int(val)
    )
    fake_user32_64bit = types.SimpleNamespace(GetWindowLongPtrW=get_long_ptr, SetWindowLongPtrW=set_long_ptr)
    monkeypatch.setattr(wt, "_win32_user32", lambda: fake_user32_64bit)

    high_hwnd = 0x0000010000099999
    w64 = QWidget()
    monkeypatch.setattr(w64, "winId", lambda: high_hwnd)
    try:
        assert wt.apply_click_through(w64) is True
    finally:
        w64.close()

    assert set_long_ptr.argtypes == [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    assert len(recorded_64) == 1
    assert recorded_64[0][0] == high_hwnd
    assert recorded_64[0][1] == wt._GWL_EXSTYLE
    assert (recorded_64[0][2] & expected_bits) == expected_bits
