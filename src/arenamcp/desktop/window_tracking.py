"""Cross-platform MTGA window locator, client-rect tracker, and OS click-through.

Used by the live click-through Visual Coaching Overlay
(:mod:`arenamcp.desktop.visual_overlay`) to lock tightly onto Arena's client
content area, hide when another app is in front, and guarantee zero
click-stealing on macOS, Windows, and Linux.

Entry points:
- :func:`get_mtga_window_rect` — outer window rect ``(x, y, width, height)`` or ``None``.
- :func:`get_mtga_client_rect` — client content rect ``(x, y, width, height)``
  excluding OS window title bars in windowed mode.
- :func:`is_mtga_or_coach_foreground` — True when Arena or MTGA Coach is the active
  foreground application.
- :func:`apply_click_through` (alias :func:`apply_system_click_through`) — applies
  Qt + OS-native click-through so mouse events pass 100% through to MTGA.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

Rect = tuple[int, int, int, int]

# How long a located rect stays fresh: concurrent lookups collapse into one
# real query.
_CACHE_TTL_S = 0.25

# macOS: ignore tiny windows (menu-bar extras, tooltips) when scanning the
# Quartz window list for the game window.
_DARWIN_MIN_DIMENSION = 200

# Standard windowed title-bar heights when exact client-rect math isn't available.
_DARWIN_TITLEBAR_HEIGHT = 28
_WIN32_TITLEBAR_HEIGHT = 31

# Windows extended style & SetWindowPos constants for click-through overlays.
_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

# macOS NSWindowCollectionBehavior / style-mask flags (fallbacks if AppKit constants differ).
_NS_COLLECTION_CAN_JOIN_ALL_SPACES = 1 << 0
_NS_COLLECTION_STATIONARY = 1 << 4
_NS_COLLECTION_FULL_SCREEN_AUXILIARY = 1 << 8
_NS_WINDOW_STYLE_MASK_NONACTIVATING_PANEL = 1 << 7
_NS_FLOATING_WINDOW_LEVEL = 3

# X11 XShape constants for Linux empty input region.
_X11_SHAPE_SET = 0
_X11_SHAPE_INPUT = 2
_X11_YX_BANDED = 3

try:  # Windows backend (also importable elsewhere, harmless off-Windows)
    import pygetwindow as gw
except (ImportError, NotImplementedError):  # pragma: no cover - env specific
    gw = None  # type: ignore[assignment]


def _platform() -> str:
    """Indirection point so tests can force a platform."""
    return sys.platform


_INSTANCE_SEPARATORS = (" - ", " · ", " – ", " — ")


def _is_coach_name(name: str) -> bool:
    """True when a window/owner name belongs to MTGA Coach itself."""
    low = str(name or "").strip().lower()
    return "mtga coach" in low or "mtgacoach" in low or ("mtga" in low and "coach" in low)


def _configured_target_arena_pid(title: str = "MTGA") -> int | None:
    """Return pinned Arena PID from ``MTGACOACH_ARENA_PID`` when targeting MTGA."""
    if str(title or "").strip().lower() != "mtga":
        return None
    raw = os.environ.get("MTGACOACH_ARENA_PID", "").strip()
    if raw.isascii() and raw.isdigit():
        pid = int(raw)
        if pid > 0:
            return pid
    return None


def _configured_instance_label(title: str = "MTGA") -> str:
    """Return pinned instance label from ``MTGACOACH_INSTANCE_LABEL`` when targeting MTGA."""
    if str(title or "").strip().lower() != "mtga":
        return ""
    return os.environ.get("MTGACOACH_INSTANCE_LABEL", "").strip()


def _extract_instance_label(name: str, title: str = "MTGA") -> str:
    """Extract the suffix label from ``"MTGA · Account 1"`` / ``"MTGA - Account 2"``."""
    cleaned = str(name or "").strip()
    target = str(title or "").strip()
    if not cleaned or not target or _is_coach_name(cleaned):
        return ""
    for sep in _INSTANCE_SEPARATORS:
        prefix = f"{target}{sep}"
        if cleaned.startswith(prefix):
            return cleaned[len(prefix) :].strip()
    return ""


def _matches_instance_label(name: str, title: str, instance_label: str) -> bool:
    """True when ``name`` carries an exact case-insensitive match for ``instance_label``."""
    if not instance_label:
        return False
    extracted = _extract_instance_label(name, title)
    return bool(extracted) and extracted.lower() == instance_label.lower()


def _match_window_priority(name: str, title: str = "MTGA") -> int:
    """Return match priority for an MTGA window title or owner name.

    Returns:
        ``2`` for an exact match (``"MTGA"``),
        ``1`` for a multi-account prefix match (``"MTGA - Account 2"``,
        ``"MTGA · Account 1"``),
        ``0`` otherwise (strictly rejecting ``"MTGA Coach"``,
        ``"MTGA_Draft_Tool"``, and arbitrary substring hits).
    """
    cleaned = str(name or "").strip()
    target = str(title or "").strip()
    if not cleaned or not target:
        return 0
    if _is_coach_name(cleaned):
        return 0
    if cleaned == target:
        return 2
    if cleaned.startswith(tuple(f"{target}{sep}" for sep in _INSTANCE_SEPARATORS)):
        return 1
    return 0


def _normalize_screen_size(
    screen_size: tuple[int, int] | list[int] | None,
) -> tuple[int, int] | None:
    if not screen_size or len(screen_size) != 2:
        return None
    try:
        bw = int(screen_size[0])
        bh = int(screen_size[1])
    except (TypeError, ValueError):
        return None
    if bw <= 0 or bh <= 0:
        return None
    return (bw, bh)


# -- win32 --------------------------------------------------------------------


_WNDENUMPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.c_void_p,
)


class _Win32Rect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _Win32Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _set_cfunc_sig(func: Any, argtypes: list[Any], restype: Any) -> None:
    """Attach ctypes argtypes/restype only on real C function pointers (safe with test mocks)."""
    cfunc_cls = getattr(ctypes, "_CFuncPtr", None)
    if func is None or cfunc_cls is None or not isinstance(func, cfunc_cls):
        return
    with contextlib.suppress(Exception):
        func.argtypes = argtypes
        func.restype = restype


def _configure_win32_user32(user32: Any) -> Any:
    """Ensure 64-bit-safe HWND / LONG_PTR signatures on ctypes.windll.user32."""
    if user32 is None:
        return None
    _set_cfunc_sig(getattr(user32, "EnumWindows", None), [_WNDENUMPROC, ctypes.c_void_p], ctypes.c_int)
    _set_cfunc_sig(getattr(user32, "IsWindowVisible", None), [ctypes.c_void_p], ctypes.c_int)
    _set_cfunc_sig(getattr(user32, "IsIconic", None), [ctypes.c_void_p], ctypes.c_int)
    _set_cfunc_sig(getattr(user32, "GetWindowTextLengthW", None), [ctypes.c_void_p], ctypes.c_int)
    _set_cfunc_sig(getattr(user32, "GetForegroundWindow", None), [], ctypes.c_void_p)
    _set_cfunc_sig(
        getattr(user32, "GetWindowThreadProcessId", None),
        [ctypes.c_void_p, ctypes.c_void_p],
        ctypes.c_ulong,
    )
    _set_cfunc_sig(
        getattr(user32, "GetWindowTextW", None),
        [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int],
        ctypes.c_int,
    )
    _set_cfunc_sig(
        getattr(user32, "GetWindowRect", None),
        [ctypes.c_void_p, ctypes.c_void_p],
        ctypes.c_int,
    )
    _set_cfunc_sig(
        getattr(user32, "GetClientRect", None),
        [ctypes.c_void_p, ctypes.c_void_p],
        ctypes.c_int,
    )
    _set_cfunc_sig(
        getattr(user32, "ClientToScreen", None),
        [ctypes.c_void_p, ctypes.c_void_p],
        ctypes.c_int,
    )
    _set_cfunc_sig(
        getattr(user32, "GetWindowLongPtrW", None),
        [ctypes.c_void_p, ctypes.c_int],
        ctypes.c_ssize_t,
    )
    _set_cfunc_sig(
        getattr(user32, "SetWindowLongPtrW", None),
        [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t],
        ctypes.c_ssize_t,
    )
    _set_cfunc_sig(
        getattr(user32, "GetWindowLongW", None),
        [ctypes.c_void_p, ctypes.c_int],
        ctypes.c_long,
    )
    _set_cfunc_sig(
        getattr(user32, "SetWindowLongW", None),
        [ctypes.c_void_p, ctypes.c_int, ctypes.c_long],
        ctypes.c_long,
    )
    _set_cfunc_sig(
        getattr(user32, "SetWindowPos", None),
        [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ],
        ctypes.c_int,
    )
    return user32


def _win32_user32() -> Any:
    """Return ``ctypes.windll.user32`` when available on Windows."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    return _configure_win32_user32(getattr(windll, "user32", None))


def _win32_window_pid(hwnd: int) -> int | None:
    user32 = _win32_user32()
    if user32 is None or not hwnd:
        return None
    try:
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(ctypes.c_void_p(int(hwnd)), ctypes.byref(pid))
        return int(pid.value) or None
    except Exception:
        return None


def _win32_find_window(title: str) -> Any:
    """Locate the best matching pygetwindow object for ``title``."""
    if gw is None:
        return None
    try:
        candidates = gw.getWindowsWithTitle(title) or []
    except Exception:
        return None

    own_pid = os.getpid()
    target_pid = _configured_target_arena_pid(title)
    instance_label = _configured_instance_label(title)
    pinned = target_pid is not None or bool(instance_label)

    label_win = None
    best_win = None
    best_prio = 0
    for win in candidates:
        try:
            win_title = str(getattr(win, "title", "") or "")
            prio = _match_window_priority(win_title, title)
            if prio == 0:
                continue
            if getattr(win, "isMinimized", False):
                continue
            hwnd = getattr(win, "_hWnd", None)
            pid = _win32_window_pid(int(hwnd)) if hwnd else None
            if pid == own_pid:
                continue
            w = int(getattr(win, "width", 0) or 0)
            h = int(getattr(win, "height", 0) or 0)
            if w <= 0 or h <= 0:
                continue
            if target_pid is not None and pid == target_pid:
                return win
            if instance_label and _matches_instance_label(win_title, title, instance_label):
                if label_win is None:
                    label_win = win
                continue
            if pinned:
                continue
            if prio > best_prio:
                best_win = win
                best_prio = prio
                if prio == 2:
                    break
        except Exception:
            continue
    if pinned:
        return label_win
    return best_win


def _win32_enum_find_window(title: str) -> tuple[int, Rect] | None:
    """Native Win32 ``EnumWindows`` locator (zero external dependencies)."""
    user32 = _win32_user32()
    if user32 is None or not hasattr(user32, "EnumWindows"):
        return None

    own_pid = os.getpid()
    target_pid = _configured_target_arena_pid(title)
    instance_label = _configured_instance_label(title)
    pinned = target_pid is not None or bool(instance_label)

    pid_match: tuple[int, Rect] | None = None
    label_match: tuple[int, Rect] | None = None
    best_match: tuple[int, Rect] | None = None
    best_prio = 0

    def _on_window(raw_hwnd: int, _lparam: int) -> int:
        nonlocal pid_match, label_match, best_match, best_prio
        try:
            hwnd = int(raw_hwnd or 0)
            if not hwnd:
                return 1
            hwnd_arg = ctypes.c_void_p(hwnd)
            if hasattr(user32, "IsWindowVisible") and not user32.IsWindowVisible(hwnd_arg):
                return 1
            if hasattr(user32, "IsIconic") and user32.IsIconic(hwnd_arg):
                return 1
            pid = _win32_window_pid(hwnd)
            if pid == own_pid:
                return 1
            buf_len = 512
            if hasattr(user32, "GetWindowTextLengthW"):
                text_len = int(user32.GetWindowTextLengthW(hwnd_arg) or 0)
                if text_len <= 0:
                    return 1
                buf_len = min(2048, text_len + 1)
            buf = ctypes.create_unicode_buffer(buf_len)
            if not user32.GetWindowTextW(hwnd_arg, buf, buf_len):
                return 1
            win_title = buf.value or ""
            prio = _match_window_priority(win_title, title)
            if prio == 0:
                return 1
            rc = _Win32Rect()
            if not user32.GetWindowRect(hwnd_arg, ctypes.byref(rc)):
                return 1
            w = int(rc.right - rc.left)
            h = int(rc.bottom - rc.top)
            if w <= 0 or h <= 0:
                return 1
            candidate = (hwnd, (int(rc.left), int(rc.top), w, h))
            if target_pid is not None and pid == target_pid:
                pid_match = candidate
                return 0
            if instance_label and _matches_instance_label(win_title, title, instance_label):
                if label_match is None:
                    label_match = candidate
                return 1
            if pinned:
                return 1
            if prio > best_prio:
                best_match = candidate
                best_prio = prio
                if prio == 2:
                    return 0
        except Exception:
            return 1
        return 1

    try:
        callback = _WNDENUMPROC(_on_window)
        user32.EnumWindows(callback, 0)
    except Exception:
        return None
    if pinned:
        return pid_match if pid_match is not None else label_match
    return best_match


def _win32_find_window_rect(title: str) -> tuple[int | None, Rect] | None:
    """Locate ``(hwnd, outer_rect)`` via optional pygetwindow or native Win32 EnumWindows."""
    mtga = _win32_find_window(title)
    if mtga is not None:
        try:
            raw_hwnd = getattr(mtga, "_hWnd", None)
            hwnd = int(raw_hwnd) if raw_hwnd else None
            outer = (int(mtga.left), int(mtga.top), int(mtga.width), int(mtga.height))
            return (hwnd, outer)
        except Exception:
            pass
    enum_hit = _win32_enum_find_window(title)
    if enum_hit is not None:
        return enum_hit
    return None


def _win32_rect(title: str) -> Rect | None:
    """Win32 outer-rect lookup: exact-title first, then ``"<title> - "`` prefix."""
    found = _win32_find_window_rect(title)
    return found[1] if found is not None else None


def _win32_client_rect_for_hwnd(hwnd: int) -> Rect | None:
    """Query Win32 client content rect via ``GetClientRect`` + ``ClientToScreen``."""
    user32 = _win32_user32()
    if user32 is None or not hwnd:
        return None

    try:
        rc = _Win32Rect()
        pt = _Win32Point(0, 0)
        if not user32.GetClientRect(ctypes.c_void_p(int(hwnd)), ctypes.byref(rc)):
            return None
        if not user32.ClientToScreen(ctypes.c_void_p(int(hwnd)), ctypes.byref(pt)):
            return None
        cw = int(rc.right - rc.left)
        ch = int(rc.bottom - rc.top)
        if cw <= 0 or ch <= 0:
            return None
        return (int(pt.x), int(pt.y), cw, ch)
    except Exception:
        return None


def _win32_client_rect(
    title: str,
    *,
    screen_size: tuple[int, int] | None = None,
) -> Rect | None:
    found = _win32_find_window_rect(title)
    if found is None:
        return None
    hwnd, outer = found
    if hwnd:
        client = _win32_client_rect_for_hwnd(int(hwnd))
        if client is not None:
            return client
    x, y, w, h = outer
    if screen_size is not None:
        bw, bh = screen_size
        if abs(w - bw) <= 2 and abs(h - bh) <= 2:
            return outer
        if w >= bw and h >= bh and (w - bw) <= 48 and (h - bh) <= 120:
            side = (w - bw) // 2
            top = (h - bh) - side
            if top >= 0:
                return (x + side, y + top, bw, bh)
    if h > _WIN32_TITLEBAR_HEIGHT:
        return (x, y + _WIN32_TITLEBAR_HEIGHT, w, h - _WIN32_TITLEBAR_HEIGHT)
    return outer


def _win32_is_foreground(title: str) -> bool:
    user32 = _configure_win32_user32(_win32_user32())
    own_pid = os.getpid()
    target_pid = _configured_target_arena_pid(title)
    if user32 is not None:
        try:
            raw_hwnd = user32.GetForegroundWindow()
            hwnd = int(raw_hwnd.value if hasattr(raw_hwnd, "value") else (raw_hwnd or 0))
            if not hwnd:
                return False
            pid = _win32_window_pid(hwnd)
            if pid == own_pid or (target_pid is not None and pid == target_pid):
                return True
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, 512)
            fg_title = buf.value or ""
            return _match_window_priority(fg_title, title) > 0 or _is_strict_coach_window_title(fg_title)
        except Exception:
            pass
    if gw is not None and hasattr(gw, "getActiveWindow"):
        try:
            active = gw.getActiveWindow()
            if active is None:
                return False
            fg_title = str(getattr(active, "title", "") or "")
            return _match_window_priority(fg_title, title) > 0 or _is_strict_coach_window_title(fg_title)
        except Exception:
            pass
    return True


# -- linux --------------------------------------------------------------------


def _parse_xwininfo_output(stdout: str) -> Rect | None:
    geom: dict[str, int | bool] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("Absolute upper-left X:"):
            geom["left"] = int(line.split(":")[-1].strip())
        elif line.startswith("Absolute upper-left Y:"):
            geom["top"] = int(line.split(":")[-1].strip())
        elif line.startswith("Width:"):
            geom["width"] = int(line.split(":")[-1].strip())
        elif line.startswith("Height:"):
            geom["height"] = int(line.split(":")[-1].strip())
        elif line.startswith("Map State:"):
            geom["is_visible"] = "IsViewable" in line
    if not geom.get("is_visible", True):
        return None
    if all(k in geom for k in ("left", "top", "width", "height")):
        w = int(geom["width"])
        h = int(geom["height"])
        if w > 0 and h > 0:
            return (int(geom["left"]), int(geom["top"]), w, h)
    return None


def _linux_window_pid(wid: str) -> int | None:
    """Query ``_NET_WM_PID`` for an X11 window ID via ``xprop``."""
    xprop = shutil.which("xprop")
    if not xprop or not wid:
        return None
    try:
        res = subprocess.run(
            [xprop, "-id", wid, "_NET_WM_PID"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if res.returncode != 0:
            return None
        m = re.search(r"_NET_WM_PID\([^)]*\)\s*=\s*(\d+)", res.stdout)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def _linux_query_xwininfo_rect(xwininfo: str, wid: str) -> Rect | None:
    try:
        info = subprocess.run(
            [xwininfo, "-id", wid],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if info.returncode != 0:
            return None
        return _parse_xwininfo_output(info.stdout)
    except Exception:
        return None


def _linux_find_prefixed_rect(title: str) -> Rect | None:
    """X11 tree scan supporting exact title and multi-account ``MTGA - Account 2``."""
    if _is_pure_wayland_without_x11():
        return None
    xwininfo = shutil.which("xwininfo")
    if not xwininfo:
        return None
    try:
        tree = subprocess.run(
            [xwininfo, "-root", "-tree"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if tree.returncode != 0:
            return None
    except Exception:
        return None

    target_pid = _configured_target_arena_pid(title)
    instance_label = _configured_instance_label(title)
    pinned = target_pid is not None or bool(instance_label)

    pid_candidates: list[str] = []
    label_candidates: list[str] = []
    exact_candidates: list[str] = []
    prefix_candidates: list[str] = []

    pattern = re.compile(r'^\s*(0x[0-9a-fA-F]+)\s+"([^"]+)":')
    for line in tree.stdout.splitlines():
        m = pattern.match(line)
        if not m:
            continue
        wid, win_name = m.group(1), m.group(2)
        prio = _match_window_priority(win_name, title)
        if prio == 0:
            continue
        if target_pid is not None:
            win_pid = _linux_window_pid(wid)
            if win_pid == target_pid:
                pid_candidates.append(wid)
                continue
        if instance_label and _matches_instance_label(win_name, title, instance_label):
            label_candidates.append(wid)
            continue
        if pinned:
            continue
        if prio == 2:
            exact_candidates.append(wid)
        else:
            prefix_candidates.append(wid)

    ordered = [*pid_candidates, *label_candidates] if pinned else [*exact_candidates, *prefix_candidates]
    for wid in ordered:
        rect = _linux_query_xwininfo_rect(xwininfo, wid)
        if rect is not None:
            return rect
    return None


def _linux_rect(title: str) -> Rect | None:
    if _is_pure_wayland_without_x11():
        return None
    if _configured_target_arena_pid(title) is not None or _configured_instance_label(title):
        return _linux_find_prefixed_rect(title)
    xwininfo = shutil.which("xwininfo")
    if not xwininfo:
        return None
    try:
        exact = subprocess.run(
            [xwininfo, "-name", title],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if exact.returncode == 0:
            parsed = _parse_xwininfo_output(exact.stdout)
            if parsed is not None:
                return parsed
    except Exception:
        pass
    return _linux_find_prefixed_rect(title)


def _linux_is_foreground(title: str) -> bool:
    """Check X11 active window via xprop/xdotool.

    Fail-closed (``False``) whenever another app is clearly active; fail-open
    (``True``) on pure Wayland (when ``DISPLAY`` is absent, without spawning
    X11 tools) or when X11 query tools are unavailable.
    """
    if _is_pure_wayland_without_x11():
        return True

    own_pid = os.getpid()
    target_pid = _configured_target_arena_pid(title)

    xprop = shutil.which("xprop")
    if xprop:
        try:
            root_res = subprocess.run(
                [xprop, "-root", "_NET_ACTIVE_WINDOW"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if root_res.returncode == 0:
                m = re.search(r"0x[0-9a-fA-F]+", root_res.stdout)
                if m and int(m.group(0), 16) != 0:
                    wid = m.group(0)
                    win_res = subprocess.run(
                        [xprop, "-id", wid, "_NET_WM_PID", "_NET_WM_NAME", "WM_NAME"],
                        capture_output=True,
                        text=True,
                        timeout=1.5,
                        check=False,
                    )
                    if win_res.returncode == 0:
                        out = win_res.stdout
                        pid_match = re.search(r"_NET_WM_PID\([^)]*\)\s*=\s*(\d+)", out)
                        if pid_match:
                            active_pid = int(pid_match.group(1))
                            if active_pid == own_pid or (target_pid is not None and active_pid == target_pid):
                                return True
                        names = re.findall(r'(?:_NET_WM_NAME|WM_NAME)\([^)]*\)\s*=\s*"([^"]*)"', out)
                        if names:
                            return any(
                                _match_window_priority(n, title) > 0 or _is_strict_coach_window_title(n)
                                for n in names
                            )
        except Exception:
            pass

    xdotool = shutil.which("xdotool")
    if xdotool:
        try:
            pid_res = subprocess.run(
                [xdotool, "getactivewindow", "getwindowpid"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if pid_res.returncode == 0 and pid_res.stdout.strip().isdigit():
                active_pid = int(pid_res.stdout.strip())
                if active_pid == own_pid or (target_pid is not None and active_pid == target_pid):
                    return True
            name_res = subprocess.run(
                [xdotool, "getactivewindow", "getwindowname"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if name_res.returncode == 0:
                active_name = name_res.stdout.strip()
                if active_name:
                    return _match_window_priority(active_name, title) > 0 or _is_strict_coach_window_title(
                        active_name
                    )
        except Exception:
            pass

    return True


# -- darwin -------------------------------------------------------------------

_quartz_module: Any = None
_quartz_checked = False


def _load_quartz() -> Any:
    """Import pyobjc's Quartz once; missing pyobjc degrades to None."""
    global _quartz_module, _quartz_checked
    if not _quartz_checked:
        _quartz_checked = True
        try:
            import Quartz  # type: ignore[import-not-found]

            _quartz_module = Quartz
        except Exception:
            _quartz_module = None
    return _quartz_module


def _darwin_find_window(title: str) -> tuple[Rect, int] | None:
    """Return ``(rect, owner_pid)`` for the best matching on-screen MTGA window."""
    quartz = _load_quartz()
    if quartz is None:
        return None
    try:
        window_list = quartz.CGWindowListCopyWindowInfo(
            quartz.kCGWindowListOptionOnScreenOnly,
            quartz.kCGNullWindowID,
        )
    except Exception:
        return None

    own_pid = os.getpid()
    target_pid = _configured_target_arena_pid(title)
    instance_label = _configured_instance_label(title)
    pinned = target_pid is not None or bool(instance_label)

    label_match: tuple[Rect, int] | None = None
    prefix_match: tuple[Rect, int] | None = None

    for info in window_list or []:
        try:
            owner_pid = int(info.get("kCGWindowOwnerPID") or 0)
            # Never match our own process ("MTGA Coach").
            if owner_pid == own_pid:
                continue
            # Layer 0 is the normal window layer; skip status-bar items & overlays.
            if int(info.get("kCGWindowLayer") or 0) != 0:
                continue

            owner = str(info.get("kCGWindowOwnerName") or "").strip()
            win_name = str(info.get("kCGWindowName") or "").strip()
            if _is_coach_name(owner) or _is_coach_name(win_name):
                continue

            owner_prio = _match_window_priority(owner, title)
            name_prio = _match_window_priority(win_name, title)
            if owner and owner_prio == 0:
                continue

            prio = max(owner_prio, name_prio)
            if prio == 0:
                continue

            alpha = info.get("kCGWindowAlpha")
            if alpha is not None and float(alpha) <= 0.0:
                continue

            bounds = info.get("kCGWindowBounds") or {}
            x = int(round(float(bounds.get("X") or 0)))
            y = int(round(float(bounds.get("Y") or 0)))
            w = int(round(float(bounds.get("Width") or 0)))
            h = int(round(float(bounds.get("Height") or 0)))
            if w < _DARWIN_MIN_DIMENSION or h < _DARWIN_MIN_DIMENSION:
                continue

            candidate = ((x, y, w, h), owner_pid)

            if target_pid is not None and owner_pid == target_pid:
                return candidate
            if instance_label and (
                _matches_instance_label(win_name, title, instance_label)
                or _matches_instance_label(owner, title, instance_label)
            ):
                if label_match is None:
                    label_match = candidate
                continue
            if pinned:
                continue

            if prio == 2:
                return candidate
            if prefix_match is None:
                prefix_match = candidate
        except Exception:
            continue
    if pinned:
        return label_match
    return prefix_match


def _darwin_rect(title: str) -> Rect | None:
    match = _darwin_find_window(title)
    return match[0] if match is not None else None


def _darwin_matches_display_bounds(rect: Rect, quartz: Any) -> bool:
    """True when ``rect`` fills an entire macOS display (fullscreen / borderless)."""
    x, y, w, h = rect
    try:
        if hasattr(quartz, "CGGetActiveDisplayList") and hasattr(quartz, "CGDisplayBounds"):
            err, displays, _count = quartz.CGGetActiveDisplayList(16, None, None)
            if err == 0 and displays:
                for disp in displays:
                    b = quartz.CGDisplayBounds(disp)
                    dx = int(round(b.origin.x))
                    dy = int(round(b.origin.y))
                    dw = int(round(b.size.width))
                    dh = int(round(b.size.height))
                    if abs(x - dx) <= 2 and abs(y - dy) <= 2 and abs(w - dw) <= 2 and abs(h - dh) <= 2:
                        return True
                return False
        if hasattr(quartz, "CGMainDisplayID") and hasattr(quartz, "CGDisplayBounds"):
            b = quartz.CGDisplayBounds(quartz.CGMainDisplayID())
            dx = int(round(b.origin.x))
            dy = int(round(b.origin.y))
            dw = int(round(b.size.width))
            dh = int(round(b.size.height))
            return abs(x - dx) <= 2 and abs(y - dy) <= 2 and abs(w - dw) <= 2 and abs(h - dh) <= 2
    except Exception:
        pass
    return False


def _darwin_client_rect(
    title: str,
    *,
    screen_size: tuple[int, int] | None = None,
) -> Rect | None:
    match = _darwin_find_window(title)
    if match is None:
        return None
    rect, _pid = match
    x, y, w, h = rect

    # 1. Exact ratio check when client screen dimensions are known
    #    (automatically Retina-safe: Quartz bounds are points, client is backing px).
    if screen_size is not None:
        bw, bh = screen_size
        expected_h = round(w * (bh / bw))
        diff = h - expected_h
        if 18 <= diff <= 48 and h > diff:
            return (x, y + diff, w, h - diff)
        if abs(diff) <= 4:
            return rect

    # 2. Fullscreen display-bounds check vs windowed title-bar inset.
    quartz = _load_quartz()
    if quartz is not None and _darwin_matches_display_bounds(rect, quartz):
        return rect
    if h > _DARWIN_TITLEBAR_HEIGHT:
        return (x, y + _DARWIN_TITLEBAR_HEIGHT, w, h - _DARWIN_TITLEBAR_HEIGHT)
    return rect


def _is_python_process_name(name: str) -> bool:
    """True for a macOS Python process name (e.g. ``"Python"``, ``"python3.11"``)."""
    return str(name or "").strip().lower().startswith("python")


def _is_strict_coach_window_title(win_name: str) -> bool:
    """True only when a window title starts with MTGA Coach's own title prefix."""
    low = str(win_name or "").strip().lower()
    return low.startswith(("mtga coach", "mtgacoach"))


def _darwin_pid_owns_python_coach_window(pid: int) -> bool:
    """True when a Python ``pid`` owns a visible MTGA Coach window in Quartz."""
    if pid <= 0:
        return False
    quartz = _load_quartz()
    if quartz is None:
        return False
    try:
        window_list = quartz.CGWindowListCopyWindowInfo(
            quartz.kCGWindowListOptionOnScreenOnly,
            quartz.kCGNullWindowID,
        )
    except Exception:
        return False
    for info in window_list or []:
        try:
            if int(info.get("kCGWindowOwnerPID") or 0) != pid:
                continue
            if int(info.get("kCGWindowLayer") or 0) != 0:
                continue
            alpha = info.get("kCGWindowAlpha")
            if alpha is not None and float(alpha) <= 0.0:
                continue
            bounds = info.get("kCGWindowBounds") or {}
            w = int(round(float(bounds.get("Width") or 0)))
            h = int(round(float(bounds.get("Height") or 0)))
            if w < _DARWIN_MIN_DIMENSION or h < _DARWIN_MIN_DIMENSION:
                continue
            owner = str(info.get("kCGWindowOwnerName") or "").strip()
            win_name = str(info.get("kCGWindowName") or "").strip()
            if _is_coach_name(owner) or (
                (not owner or _is_python_process_name(owner)) and _is_strict_coach_window_title(win_name)
            ):
                return True
        except Exception:
            continue
    return False


def _darwin_is_foreground(title: str) -> bool:
    own_pid = os.getpid()

    try:
        import AppKit  # type: ignore[import-not-found]

        ws = AppKit.NSWorkspace.sharedWorkspace()
        front = ws.frontmostApplication() if ws is not None else None
        if front is not None:
            front_pid = int(front.processIdentifier() or 0)
            if front_pid == own_pid:
                return True
            name = str(front.localizedName() or "")
            if _match_window_priority(name, title) > 0 or _is_coach_name(name):
                return True
            if _is_python_process_name(name):
                return _darwin_pid_owns_python_coach_window(front_pid)
            mtga_match = _darwin_find_window(title)
            mtga_pid = mtga_match[1] if mtga_match is not None else None
            return bool(mtga_pid and front_pid == mtga_pid)
    except Exception:
        pass

    # Fallback: inspect frontmost normal-layer window from Quartz.
    mtga_match = _darwin_find_window(title)
    mtga_pid = mtga_match[1] if mtga_match is not None else None
    quartz = _load_quartz()
    if quartz is None:
        return True
    try:
        window_list = quartz.CGWindowListCopyWindowInfo(
            quartz.kCGWindowListOptionOnScreenOnly,
            quartz.kCGNullWindowID,
        )
    except Exception:
        return True
    for info in window_list or []:
        try:
            if int(info.get("kCGWindowLayer") or 0) != 0:
                continue
            alpha = info.get("kCGWindowAlpha")
            if alpha is not None and float(alpha) <= 0.0:
                continue
            bounds = info.get("kCGWindowBounds") or {}
            w = int(bounds.get("Width") or 0)
            h = int(bounds.get("Height") or 0)
            if w < _DARWIN_MIN_DIMENSION or h < _DARWIN_MIN_DIMENSION:
                continue
            owner_pid = int(info.get("kCGWindowOwnerPID") or 0)
            if owner_pid == own_pid:
                return True
            if mtga_pid and owner_pid == mtga_pid:
                return True
            owner = str(info.get("kCGWindowOwnerName") or "").strip()
            win_name = str(info.get("kCGWindowName") or "").strip()
            if _is_coach_name(owner) or (
                (not owner or _is_python_process_name(owner)) and _is_strict_coach_window_title(win_name)
            ):
                return True
            if owner and _match_window_priority(owner, title) == 0:
                return False
            return _match_window_priority(owner, title) > 0 or _match_window_priority(win_name, title) > 0
        except Exception:
            continue
    return False


# -- OS-native click-through --------------------------------------------------


def _qt_platform_name() -> str:
    """Return active Qt platform plugin name (e.g. ``cocoa``, ``windows``, ``xcb``, ``wayland``, ``offscreen``)."""
    try:
        from PySide6.QtGui import QGuiApplication

        return str(QGuiApplication.platformName() or "").strip().lower()
    except Exception:
        return ""


def is_wayland_session() -> bool:
    """True when running under a Wayland compositor on Linux/Unix.

    Prefers the active Qt platform plugin name when available so an explicit
    ``xcb`` Qt backend is treated as X11 even inside a Wayland desktop, and
    falls back to ``XDG_SESSION_TYPE`` / ``WAYLAND_DISPLAY`` when headless.
    """
    if _platform() in ("win32", "darwin"):
        return False
    qpa = _qt_platform_name()
    if qpa.startswith("wayland"):
        return True
    if qpa == "xcb":
        return False
    if os.environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland":
        return True
    return bool(os.environ.get("WAYLAND_DISPLAY", "").strip())


def _is_pure_wayland_without_x11() -> bool:
    """True on Wayland when no X11/XWayland ``DISPLAY`` server is available."""
    return is_wayland_session() and not os.environ.get("DISPLAY", "").strip()


def _apply_darwin_click_through(widget: Any) -> bool:
    """Apply AppKit NSWindow click-through + Spaces/FullScreenAuxiliary behavior.

    Strictly guarded to the ``cocoa`` QPA so offscreen/headless pytest runs
    never call pyobjc on a synthetic ``winId()``.
    """
    if _qt_platform_name() != "cocoa":
        return False
    try:
        import AppKit  # type: ignore[import-not-found]
        import objc  # type: ignore[import-not-found]

        view_ptr = int(widget.winId())
        if not view_ptr:
            return False
        ns_view = objc.objc_object(c_void_p=view_ptr)
        ns_window = ns_view.window() if ns_view is not None else None
        if ns_window is None:
            return False
        non_activating = int(
            getattr(AppKit, "NSWindowStyleMaskNonactivatingPanel", _NS_WINDOW_STYLE_MASK_NONACTIVATING_PANEL)
        )
        with contextlib.suppress(Exception):
            if hasattr(ns_window, "styleMask") and hasattr(ns_window, "setStyleMask_"):
                cur_mask = int(ns_window.styleMask())
                if not (cur_mask & non_activating):
                    ns_window.setStyleMask_(cur_mask | non_activating)
        ns_window.setIgnoresMouseEvents_(True)
        with contextlib.suppress(Exception):
            if hasattr(ns_window, "setHidesOnDeactivate_"):
                ns_window.setHidesOnDeactivate_(False)
        with contextlib.suppress(Exception):
            ns_window.setHasShadow_(False)
        behavior = (
            int(
                getattr(
                    AppKit, "NSWindowCollectionBehaviorCanJoinAllSpaces", _NS_COLLECTION_CAN_JOIN_ALL_SPACES
                )
            )
            | int(
                getattr(
                    AppKit,
                    "NSWindowCollectionBehaviorFullScreenAuxiliary",
                    _NS_COLLECTION_FULL_SCREEN_AUXILIARY,
                )
            )
            | int(getattr(AppKit, "NSWindowCollectionBehaviorStationary", _NS_COLLECTION_STATIONARY))
        )
        with contextlib.suppress(Exception):
            ns_window.setCollectionBehavior_(behavior)
        floating_level = int(getattr(AppKit, "NSFloatingWindowLevel", _NS_FLOATING_WINDOW_LEVEL))
        with contextlib.suppress(Exception):
            cur_level = int(ns_window.level())
            ns_window.setLevel_(max(cur_level, floating_level))
        with contextlib.suppress(Exception):
            if widget.isVisible() and hasattr(ns_window, "orderFrontRegardless"):
                ns_window.orderFrontRegardless()
        return True
    except Exception as exc:
        logger.debug("macOS native click-through unavailable: %s", exc)
        return False


def _apply_win32_click_through(widget: Any) -> bool:
    """Apply ``WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW``."""
    qpa = _qt_platform_name()
    if qpa and qpa != "windows":
        return False
    user32 = _configure_win32_user32(_win32_user32())
    if user32 is None:
        return False
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return False
        get_long = getattr(user32, "GetWindowLongPtrW", None) or getattr(user32, "GetWindowLongW", None)
        set_long = getattr(user32, "SetWindowLongPtrW", None) or getattr(user32, "SetWindowLongW", None)
        if get_long is None or set_long is None:
            return False
        raw_style = get_long(ctypes.c_void_p(hwnd), _GWL_EXSTYLE)
        ex_style = int(raw_style.value if hasattr(raw_style, "value") else raw_style)
        target_style = ex_style | _WS_EX_TRANSPARENT | _WS_EX_LAYERED | _WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW
        func_ptr = getattr(ctypes, "_CFuncPtr", None)
        if func_ptr is not None and isinstance(set_long, func_ptr):
            set_long(ctypes.c_void_p(hwnd), ctypes.c_int(_GWL_EXSTYLE), ctypes.c_ssize_t(target_style))
        else:
            set_long(ctypes.c_void_p(hwnd), _GWL_EXSTYLE, target_style)
        set_pos = getattr(user32, "SetWindowPos", None)
        if set_pos is not None:
            swp_flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED
            with contextlib.suppress(Exception):
                if func_ptr is not None and isinstance(set_pos, func_ptr):
                    set_pos(
                        ctypes.c_void_p(hwnd),
                        ctypes.c_void_p(0),
                        ctypes.c_int(0),
                        ctypes.c_int(0),
                        ctypes.c_int(0),
                        ctypes.c_int(0),
                        ctypes.c_uint(swp_flags),
                    )
                else:
                    set_pos(ctypes.c_void_p(hwnd), 0, 0, 0, 0, 0, swp_flags)
        return True
    except Exception as exc:
        logger.debug("Win32 native click-through unavailable: %s", exc)
        return False


def _apply_linux_click_through(widget: Any) -> bool:
    """Apply empty X11 XShape input region under ``xcb``; degrade cleanly on Wayland.

    Under Wayland (``wayland`` / ``wayland-egl`` QPA), returns ``False`` without
    loading X11 libraries; Qt's ``WindowTransparentForInput`` and
    ``WA_TransparentForMouseEvents`` flags set in :func:`apply_click_through`
    keep the overlay non-blocking.
    """
    if _qt_platform_name() != "xcb":
        return False
    try:
        wid = int(widget.winId())
        if not wid:
            return False
        x11 = ctypes.CDLL("libX11.so.6")
        xext = ctypes.CDLL("libXext.so.6")
        func_ptr = getattr(ctypes, "_CFuncPtr", None)

        def _xproto(lib: Any, name: str, argtypes: list[Any], restype: Any = ctypes.c_int) -> None:
            fn = getattr(lib, name, None)
            if fn is not None and (func_ptr is None or isinstance(fn, func_ptr)):
                fn.argtypes = argtypes
                fn.restype = restype

        _xproto(x11, "XOpenDisplay", [ctypes.c_char_p], ctypes.c_void_p)
        _xproto(x11, "XFlush", [ctypes.c_void_p], ctypes.c_int)
        _xproto(x11, "XCloseDisplay", [ctypes.c_void_p], ctypes.c_int)
        _xproto(
            xext,
            "XShapeCombineRectangles",
            [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
            ],
            None,
        )
        display = x11.XOpenDisplay(None)
        if not display:
            return False
        try:
            xext.XShapeCombineRectangles(
                display,
                ctypes.c_ulong(wid),
                _X11_SHAPE_INPUT,
                0,
                0,
                None,
                0,
                _X11_SHAPE_SET,
                _X11_YX_BANDED,
            )
            x11.XFlush(display)
        finally:
            x11.XCloseDisplay(display)
        return True
    except Exception as exc:
        logger.debug("X11 XShape click-through unavailable: %s", exc)
        return False


def apply_click_through(widget: Any) -> bool:
    """Configure Qt and OS-native click-through on a top-level overlay widget.

    Always sets ``WA_TransparentForMouseEvents``, ``WA_ShowWithoutActivating``,
    and ``WindowTransparentForInput | WindowDoesNotAcceptFocus`` on ``widget``,
    then applies the platform-native pass-through call when running on a real
    windowing backend.

    Returns ``True`` when the OS-native click-through call succeeded, ``False``
    when running offscreen/Wayland or when the OS backend is unavailable.
    """
    if widget is None:
        return False
    try:
        from PySide6.QtCore import Qt

        widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        if hasattr(Qt.WidgetAttribute, "WA_MacAlwaysShowToolWindow"):
            widget.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow, True)
        required = Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus
        current_flags = widget.windowFlags()
        if (current_flags & required) != required:
            widget.setWindowFlags(current_flags | required)
    except Exception:
        pass

    plat = _platform()
    if plat == "darwin":
        return _apply_darwin_click_through(widget)
    if plat == "win32":
        return _apply_win32_click_through(widget)
    return _apply_linux_click_through(widget)


apply_system_click_through = apply_click_through


# -- dispatch + cache ---------------------------------------------------------


def _locate_uncached(title: str) -> Rect | None:
    plat = _platform()
    if plat == "win32":
        return _win32_rect(title)
    if plat == "darwin":
        return _darwin_rect(title)
    return _linux_rect(title)


def _locate_client_uncached(
    title: str,
    *,
    screen_size: tuple[int, int] | None = None,
) -> Rect | None:
    plat = _platform()
    if plat == "win32":
        return _win32_client_rect(title, screen_size=screen_size)
    if plat == "darwin":
        return _darwin_client_rect(title, screen_size=screen_size)
    return _linux_rect(title)


_cache_lock = threading.Lock()
_cache_value: dict[tuple[str, int | None, str], tuple[float, Rect | None]] = {}
_client_cache_value: dict[tuple[str, tuple[int, int] | None, int | None, str], tuple[float, Rect | None]] = {}


def get_mtga_window_rect(title: str = "MTGA") -> Rect | None:
    """Return MTGA's outer window rect ``(x, y, width, height)`` or ``None``.

    ``None`` means "no usable window right now": MTGA not running,
    minimized, or the platform locator (pygetwindow / xwininfo / Quartz)
    is unavailable.
    """
    key = (title, _configured_target_arena_pid(title), _configured_instance_label(title))
    now = time.monotonic()
    with _cache_lock:
        cached = _cache_value.get(key)
        if cached is not None and now - cached[0] < _CACHE_TTL_S:
            return cached[1]

    rect = _locate_uncached(title)

    with _cache_lock:
        _cache_value[key] = (time.monotonic(), rect)
    return rect


def get_mtga_client_rect(
    title: str = "MTGA",
    *,
    screen_size: tuple[int, int] | list[int] | None = None,
) -> Rect | None:
    """Return MTGA's inner client content rect ``(x, y, width, height)`` or ``None``.

    Excludes the OS window title bar in windowed mode so normalized
    ``[0.0, 1.0]`` coordinates map cleanly onto the game canvas.
    """
    norm_size = _normalize_screen_size(screen_size)
    key = (title, norm_size, _configured_target_arena_pid(title), _configured_instance_label(title))
    now = time.monotonic()
    with _cache_lock:
        cached = _client_cache_value.get(key)
        if cached is not None and now - cached[0] < _CACHE_TTL_S:
            return cached[1]

    rect = _locate_client_uncached(title, screen_size=norm_size)

    with _cache_lock:
        _client_cache_value[key] = (time.monotonic(), rect)
    return rect


def is_mtga_or_coach_foreground(title: str = "MTGA") -> bool:
    """True when MTGA or MTGA Coach is the active foreground application."""
    plat = _platform()
    if plat == "darwin":
        return _darwin_is_foreground(title)
    if plat == "win32":
        return _win32_is_foreground(title)
    return _linux_is_foreground(title)


def _layout_overlap_and_gap(boxes: list[tuple[float, float, float, float]]) -> tuple[float, float]:
    """Score a candidate physical screen layout by pairwise overlap and inter-screen gap.

    Each entry is ``(x0, y0, x1, y1)`` in physical pixels. Slivers <= 4 px along
    either axis (integer rounding of logical ``QRect`` widths at 150%/175% DPI)
    are treated as zero overlap/gap.
    """
    n = len(boxes)
    if n <= 1:
        return (0.0, 0.0)

    overlap = 0.0
    for i in range(n):
        ax0, ay0, ax1, ay1 = boxes[i]
        for j in range(i + 1, n):
            bx0, by0, bx1, by1 = boxes[j]
            # Ignore mirrored/cloned displays sharing the same rect.
            if (
                abs(ax0 - bx0) <= 4.0
                and abs(ay0 - by0) <= 4.0
                and abs(ax1 - bx1) <= 4.0
                and abs(ay1 - by1) <= 4.0
            ):
                continue
            ow = min(ax1, bx1) - max(ax0, bx0)
            oh = min(ay1, by1) - max(ay0, by0)
            if ow > 4.0 and oh > 4.0:
                overlap += ow * oh

    total_gap = 0.0
    for i in range(n):
        ax0, ay0, ax1, ay1 = boxes[i]
        min_gap: float | None = None
        for j in range(n):
            if i == j:
                continue
            bx0, by0, bx1, by1 = boxes[j]
            dx = max(0.0, max(ax0 - bx1, bx0 - ax1))
            dy = max(0.0, max(ay0 - by1, by0 - ay1))
            gap = dx + dy
            if min_gap is None or gap < min_gap:
                min_gap = gap
        if min_gap is not None and min_gap > 4.0:
            total_gap += min_gap

    return (overlap, total_gap)


def _select_physical_screen_layout(
    parsed: list[tuple[Any, float, float, float, float, float, float, float]],
    cx: float,
    cy: float,
) -> list[tuple[Any, float, float, float, float, float, float, float, float, float]]:
    """Resolve physical screen origins across native-origin (Windows Qt6) and logical-origin layouts.

    Returns ``[(scr, gx, gy, gw, gh, dpr, ox, oy, pw, ph), ...]``.
    """
    primary_dpr = parsed[0][5]
    for entry in parsed:
        if abs(entry[1]) <= 1e-3 and abs(entry[2]) <= 1e-3:
            primary_dpr = entry[5]
            break

    candidates: list[list[tuple[Any, float, float, float, float, float, float, float, float, float]]] = [
        # 1. Native-origin (Qt6 Per-Monitor DPI on Windows: QScreen.geometry() keeps native top-left).
        [(scr, gx, gy, gw, gh, dpr, gx, gy, pw, ph) for scr, gx, gy, gw, gh, dpr, pw, ph in parsed],
        # 2. Self-scaled logical-origin (uniform DPI / X11 QT_SCALE_FACTOR).
        [
            (scr, gx, gy, gw, gh, dpr, gx * dpr, gy * dpr, pw, ph)
            for scr, gx, gy, gw, gh, dpr, pw, ph in parsed
        ],
        # 3. Primary-scaled logical-origin (mixed-DPI logical-adjacent monitors).
        [
            (scr, gx, gy, gw, gh, dpr, gx * primary_dpr, gy * primary_dpr, pw, ph)
            for scr, gx, gy, gw, gh, dpr, pw, ph in parsed
        ],
    ]

    if len(parsed) == 1:
        for layout in candidates[:2]:
            _, _, _, _, _, _, ox, oy, pw, ph = layout[0]
            if ox <= cx <= ox + pw and oy <= cy <= oy + ph:
                return layout
        return candidates[0]

    best_layout = candidates[0]
    best_score: tuple[float, float, int] | None = None
    for idx, layout in enumerate(candidates):
        boxes = [(ox, oy, ox + pw, oy + ph) for _, _, _, _, _, _, ox, oy, pw, ph in layout]
        overlap, gap = _layout_overlap_and_gap(boxes)
        score = (round(overlap, 2), round(gap, 2), idx)
        if best_score is None or score < best_score:
            best_score = score
            best_layout = layout
    return best_layout


def physical_rect_to_logical(
    rect: Rect,
    *,
    platform: str | None = None,
    screens: list[Any] | None = None,
) -> Rect:
    """Convert an OS client rect into Qt logical coordinates for ``QWidget.setGeometry``.

    - **macOS (``darwin``):** Quartz ``kCGWindowBounds`` is already in logical
      points, so ``rect`` is returned unchanged.
    - **Windows (``win32``) & Linux (``x11``):** Win32 ``GetClientRect`` +
      ``ClientToScreen`` and ``xwininfo`` return physical screen pixels. Under
      Qt6 Per-Monitor DPI Awareness (125%–200% scaling), resolve multi-monitor
      physical origins cleanly (handling both native-origin and logical-origin
      virtual desktops as well as negative secondary coordinates) and divide by
      the matching ``QScreen``'s ``devicePixelRatio()`` so the overlay aligns
      1:1 with Arena.
    """
    plat = _platform() if platform is None else platform
    x, y, w, h = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    if plat == "darwin" or w <= 0 or h <= 0:
        return (x, y, w, h)
    try:
        if screens is None:
            from PySide6.QtGui import QGuiApplication

            screens = list(QGuiApplication.screens() or [])
            if not screens:
                primary = QGuiApplication.primaryScreen()
                if primary is not None:
                    screens = [primary]
        if not screens:
            return (x, y, w, h)

        parsed: list[tuple[Any, float, float, float, float, float, float, float]] = []
        for scr in screens:
            try:
                geom = scr.geometry()
                dpr = float(scr.devicePixelRatio() or 1.0)
                if dpr <= 0.0:
                    dpr = 1.0
                gx, gy, gw_log, gh_log = (
                    float(geom.x()),
                    float(geom.y()),
                    float(geom.width()),
                    float(geom.height()),
                )
                if gw_log <= 0.0 or gh_log <= 0.0:
                    continue
                parsed.append((scr, gx, gy, gw_log, gh_log, dpr, gw_log * dpr, gh_log * dpr))
            except Exception:
                continue

        if not parsed:
            return (x, y, w, h)

        cx = x + w * 0.5
        cy = y + h * 0.5
        layout = _select_physical_screen_layout(parsed, cx, cy)

        matched: tuple[Any, float, float, float, float, float, float, float, float, float] | None = None
        for entry in layout:
            _, _, _, _, _, _, ox, oy, pw, ph = entry
            if ox <= cx < ox + pw and oy <= cy < oy + ph:
                matched = entry
                break
        if matched is None:
            for entry in layout:
                _, _, _, _, _, _, ox, oy, pw, ph = entry
                if ox <= cx <= ox + pw and oy <= cy <= oy + ph:
                    matched = entry
                    break
        if matched is None:
            best_dist: float | None = None
            for entry in layout:
                _, _, _, _, _, _, ox, oy, pw, ph = entry
                dx = max(0.0, ox - cx, cx - (ox + pw))
                dy = max(0.0, oy - cy, cy - (oy + ph))
                dist = dx * dx + dy * dy
                if best_dist is None or dist < best_dist:
                    best_dist = dist
                    matched = entry

        if matched is None:
            return (x, y, w, h)

        _scr, gx, gy, _gw, _gh, matched_dpr, ox, oy, _pw, _ph = matched
        if abs(matched_dpr - 1.0) <= 1e-3 and abs(gx - ox) <= 1e-3 and abs(gy - oy) <= 1e-3:
            return (x, y, w, h)

        lx = int(round(gx + (x - ox) / matched_dpr))
        ly = int(round(gy + (y - oy) / matched_dpr))
        lw = max(1, int(round(w / matched_dpr)))
        lh = max(1, int(round(h / matched_dpr)))
        return (lx, ly, lw, lh)
    except Exception:
        return (x, y, w, h)


def clear_cache() -> None:
    """Drop cached lookups (used by tests and after display changes)."""
    with _cache_lock:
        _cache_value.clear()
        _client_cache_value.clear()
