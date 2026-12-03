"""Cross-platform MTGA discovery and integration (Windows / Linux / macOS).

One seam for everything OS-specific about finding and instrumenting MTGA:
where the game is installed, where Player.log lives, and (Linux) whether
the Steam launch options let BepInEx inject under Proton. The macOS
backend covers the native Steam/Epic builds (log tier — coach/draft) and
CrossOver bottles running the Windows Mono build (the only route to the
BepInEx bridge on a Mac; see docs/PLATFORM_PARITY.md §B1).

The desktop runtime and the repair engine consume this module instead of
hardcoding per-OS paths (repair-audit follow-up: the old Linux probe
looked for MTGA inside the Proton prefix drive_c, where Steam never
installs games — steamapps/common/MTGA is the real location).
"""

from __future__ import annotations

import logging
import re
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

MTGA_STEAM_APPID = "2141910"

# Wine prefix path fragment holding MTGA's C: drive under Proton.
_PROTON_PFX = Path("steamapps") / "compatdata" / MTGA_STEAM_APPID / "pfx"
_PLAYER_LOG_WIN_SUFFIX = Path("AppData") / "LocalLow" / "Wizards Of The Coast" / "MTGA" / "Player.log"

# macOS: the native (IL2CPP) client writes its Player.log here — verified on
# real hardware 2026-07-16 (dir name is "Wizards Of The Coast", capital O/T;
# APFS is case-insensitive by default but don't rely on that).
_PLAYER_LOG_DARWIN_SUFFIX = Path("Library") / "Logs" / "Wizards Of The Coast" / "MTGA" / "Player.log"


@dataclass
class MtgaInstall:
    """A located MTGA installation.

    ``platform`` values:
      - ``"windows"``
      - ``"linux-steam"`` / ``"linux-steam-flatpak"`` (Windows build under Proton)
      - ``"darwin-steam"`` / ``"darwin-epic"`` (native IL2CPP Mac build —
        log tier only, no Mono → no BepInEx bridge)
      - ``"darwin-crossover"`` (Windows Mono build in a CrossOver bottle —
        the bridge CAN work here, mirroring the Linux/Proton recipe)

    Callers that gate on ``.startswith("linux")`` / ``== "windows"`` are
    unaffected by the darwin values by construction.
    """

    install_dir: Path  # game files (MTGA.exe / MTGA.app, MTGA_Data, BepInEx)
    player_log: Path | None  # Player.log (None when undetectable)
    platform: str  # see class docstring
    steam_root: Path | None = None  # Linux/macOS Steam: the Steam root that owns it


def current_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


# ---------------------------------------------------------------------------
# Linux: Steam discovery
# ---------------------------------------------------------------------------


def _steam_roots() -> list[Path]:
    """Candidate Steam roots: native and Flatpak."""
    home = Path.home()
    candidates = [
        home / ".local/share/Steam",
        home / ".steam/steam",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ]
    seen: set[Path] = set()
    roots: list[Path] = []
    for c in candidates:
        try:
            real = c.resolve()
        except OSError:
            continue
        if real in seen or not (c / "steamapps").is_dir():
            continue
        seen.add(real)
        roots.append(c)
    return roots


def _steam_libraries(root: Path) -> list[Path]:
    """The root's steamapps plus every library in libraryfolders.vdf."""
    libs = [root / "steamapps"]
    vdf = root / "steamapps" / "libraryfolders.vdf"
    try:
        text = vdf.read_text(errors="replace")
        for m in re.finditer(r'"path"\s+"([^"]+)"', text):
            lib = Path(m.group(1)) / "steamapps"
            if lib.is_dir() and lib not in libs:
                libs.append(lib)
    except OSError:
        pass
    return libs


def _find_mtga_linux() -> MtgaInstall | None:
    for root in _steam_roots():
        for lib in _steam_libraries(root):
            manifest = lib / f"appmanifest_{MTGA_STEAM_APPID}.acf"
            game_dir = lib / "common" / "MTGA"
            if not (game_dir / "MTGA.exe").is_file():
                if not manifest.is_file():
                    continue
                # Manifest names the installdir explicitly.
                try:
                    m = re.search(r'"installdir"\s+"([^"]+)"', manifest.read_text(errors="replace"))
                    if m:
                        game_dir = lib / "common" / m.group(1)
                except OSError:
                    pass
                if not (game_dir / "MTGA.exe").is_file():
                    continue
            # Proton prefix lives in the SAME library as the game.
            pfx = lib / "compatdata" / MTGA_STEAM_APPID / "pfx"
            player_log = pfx / "drive_c" / "users" / "steamuser" / _PLAYER_LOG_WIN_SUFFIX
            flatpak = ".var/app/com.valvesoftware.Steam" in str(root)
            return MtgaInstall(
                install_dir=game_dir,
                player_log=player_log if player_log.parent.is_dir() else None,
                platform="linux-steam-flatpak" if flatpak else "linux-steam",
                steam_root=root,
            )
    return None


def _mtga_steam_launch_options(install: MtgaInstall) -> list[str] | None:
    """Every LaunchOptions string Steam stores for MTGA (unescaped).

    None when undetermined (no Steam root or unreadable userdata).
    """
    if install.steam_root is None:
        return None
    userdata = install.steam_root / "userdata"
    if not userdata.is_dir():
        return None
    options: list[str] = []
    for cfg in userdata.glob("*/config/localconfig.vdf"):
        try:
            text = cfg.read_text(errors="replace")
        except OSError:
            continue
        # LaunchOptions sit near the top of the per-app block, but the
        # appid string appears in several unrelated VDF sections (cloud,
        # tickets, playtime) and nesting depth varies by Steam version —
        # so scan a window after EVERY occurrence and judge from whichever
        # windows actually contain a LaunchOptions entry.
        for m in re.finditer(re.escape(f'"{MTGA_STEAM_APPID}"'), text):
            window = text[m.end() : m.end() + 4000]
            lo = re.search(r'"LaunchOptions"\s+"((?:\\.|[^"\\])*)"', window)
            if lo:
                options.append(lo.group(1).replace("\\", ""))
    return options


def proton_launch_options_ok(install: MtgaInstall) -> bool | None:
    """Linux: do MTGA's Steam launch options let BepInEx inject?

    BepInEx's winhttp.dll doorstop silently does not load under Proton
    without ``WINEDLLOVERRIDES="winhttp=n,b"`` in the launch options —
    the documented cause of a whole 'bridge never connects' failure
    class. Returns None when undetermined (localconfig.vdf unreadable).
    """
    options = _mtga_steam_launch_options(install)
    if not options:
        return None
    return any("winhttp=n,b" in option for option in options)


# Native macOS client: the injected IL2CPP bridge library (spikes/mac-il2cpp,
# docs/DECISIONS.md 2026-09-23). build.sh stages it here.
MAC_BRIDGE_LIBRARY = Path.home() / ".arenamcp" / "probe" / "libmtgacoach_probe.dylib"


def mac_bridge_installed() -> bool:
    """Whether the native-Mac bridge library is staged for injection."""
    return MAC_BRIDGE_LIBRARY.is_file()


def mac_bridge_launch_option() -> str:
    """The Steam launch option that loads the native-Mac bridge into MTGA.

    Steam runs launch options through ``/bin/sh``, which is SIP-protected and
    strips incoming ``DYLD_*`` variables before expanding the command line;
    Steam mirrors its overlay dylibs in ``STEAM_DYLD_INSERT_LIBRARIES`` so they
    survive ``/bin/sh``. Preserving ``STEAM_DYLD_INSERT_LIBRARIES`` ahead of
    the bridge keeps the Steam Overlay (and in-game gem purchases) working.
    """
    escaped_bridge = (
        str(MAC_BRIDGE_LIBRARY)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return (
        f'DYLD_INSERT_LIBRARIES="${{STEAM_DYLD_INSERT_LIBRARIES:+$STEAM_DYLD_INSERT_LIBRARIES:}}'
        f'{escaped_bridge}" %command%'
    )


def mac_bridge_launch_options_ok(install: MtgaInstall) -> bool | None:
    """macOS: do MTGA's Steam launch options inject the bridge while preserving Steam Overlay?"""
    options = _mtga_steam_launch_options(install)
    if not options:
        return None
    return any(
        "DYLD_INSERT_LIBRARIES" in option
        and "STEAM_DYLD_INSERT_LIBRARIES" in option
        and MAC_BRIDGE_LIBRARY.name in option
        for option in options
    )


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


def _find_mtga_windows() -> MtgaInstall | None:
    # Registry + well-known paths live in desktop.runtime (winreg-guarded);
    # reuse rather than duplicate.
    from arenamcp.desktop import runtime as _runtime

    mtga_dir, _source = _runtime.find_mtga_install_dir()
    if not mtga_dir:
        return None
    player_log = Path.home() / _PLAYER_LOG_WIN_SUFFIX
    return MtgaInstall(
        install_dir=Path(mtga_dir),
        player_log=player_log if player_log.parent.is_dir() else None,
        platform="windows",
    )


# ---------------------------------------------------------------------------
# macOS
# ---------------------------------------------------------------------------

# Epic Games Launcher on macOS defaults game installs to /Users/Shared/Epic
# Games; the per-user location shows up when users relocate the library.
# Module-level so tests (and exotic setups) can extend it.
_DARWIN_EPIC_CANDIDATES = [
    Path("/Users/Shared/Epic Games/MagicTheGathering"),
]


def _darwin_native_log(home: Path) -> Path | None:
    """Native-client Player.log path, or None when MTGA never ran."""
    log = home / _PLAYER_LOG_DARWIN_SUFFIX
    return log if log.parent.is_dir() else None


def _find_mtga_darwin_crossover(home: Path) -> MtgaInstall | None:
    """Windows MTGA build inside a CrossOver bottle (bridge-capable)."""
    bottles_root = home / "Library" / "Application Support" / "CrossOver" / "Bottles"
    if not bottles_root.is_dir():
        return None
    win_dirs = (
        Path("Program Files") / "Wizards of the Coast" / "MTGA",
        Path("Program Files (x86)") / "Wizards of the Coast" / "MTGA",
        Path("Program Files (x86)") / "Steam" / "steamapps" / "common" / "MTGA",
    )
    try:
        bottles = sorted(p for p in bottles_root.iterdir() if p.is_dir())
    except OSError:
        return None
    for bottle in bottles:
        for win_dir in win_dirs:
            game_dir = bottle / "drive_c" / win_dir
            if not (game_dir / "MTGA.exe").is_file():
                continue
            # The bottle's Windows user dir is usually "crossover" but the
            # naming isn't guaranteed — glob instead of assuming.
            player_log: Path | None = None
            users_dir = bottle / "drive_c" / "users"
            for user_dir in sorted(users_dir.glob("*")):
                if user_dir.name.lower() == "public" or not user_dir.is_dir():
                    continue
                candidate = user_dir / _PLAYER_LOG_WIN_SUFFIX
                if candidate.parent.is_dir():
                    player_log = candidate
                    break
            return MtgaInstall(
                install_dir=game_dir,
                player_log=player_log,
                platform="darwin-crossover",
            )
    return None


def _find_mtga_darwin() -> MtgaInstall | None:
    """Locate MTGA on macOS.

    Priority: native Steam bundle, then Epic, then a CrossOver bottle
    holding the Windows build. The native client is IL2CPP (no BepInEx),
    so it serves the log tier only; a bottle install is bridge-capable.
    """
    home = Path.home()

    # (a) Native Steam: ~/Library/Application Support/Steam/steamapps/common/MTGA
    # holds MTGA.app *and* MTGA_Data (card DB) side by side — verified on
    # real hardware 2026-07-16.
    steam_root = home / "Library" / "Application Support" / "Steam"
    steam_dir = steam_root / "steamapps" / "common" / "MTGA"
    if (steam_dir / "MTGA.app").is_dir():
        return MtgaInstall(
            install_dir=steam_dir,
            player_log=_darwin_native_log(home),
            platform="darwin-steam",
            steam_root=steam_root,
        )

    # (b) Epic Games (native build, same MTGA.app layout).
    for epic_dir in _DARWIN_EPIC_CANDIDATES:
        if (epic_dir / "MTGA.app").is_dir():
            return MtgaInstall(
                install_dir=epic_dir,
                player_log=_darwin_native_log(home),
                platform="darwin-epic",
            )

    # (c) CrossOver bottle running the Windows Mono build.
    return _find_mtga_darwin_crossover(home)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def find_mtga() -> MtgaInstall | None:
    """Locate MTGA on this machine, honoring a saved settings override."""
    # Explicit user setting wins on every platform.
    try:
        from arenamcp.settings import get_settings

        saved = get_settings().get("mtga_install_dir")
        if saved and (Path(saved) / "MTGA_Data").is_dir():
            install = MtgaInstall(
                install_dir=Path(saved),
                player_log=None,
                platform=current_platform(),
            )
            detected = (
                _find_mtga_linux()
                if current_platform() == "linux"
                else _find_mtga_windows()
                if current_platform() == "windows"
                else _find_mtga_darwin()
                if current_platform() == "darwin"
                else None
            )
            if detected and detected.install_dir == install.install_dir:
                return detected
            # Saved dir differs from (or lacks) auto-detection — keep the
            # saved dir but try to fill in the Player.log from detection.
            if detected:
                install.player_log = detected.player_log
                install.steam_root = detected.steam_root
                install.platform = detected.platform
            return install
    except Exception as e:
        logger.debug(f"settings-based MTGA lookup failed: {e}")

    plat = current_platform()
    if plat == "windows":
        return _find_mtga_windows()
    if plat == "linux":
        return _find_mtga_linux()
    if plat == "darwin":
        return _find_mtga_darwin()
    return None


def bridge_capable() -> bool:
    """Whether the BepInEx GRE bridge can exist for the detected install.

    The bridge loads only into the Windows Mono build — native Windows,
    Proton on Linux, or a Wine/CrossOver bottle on macOS. The native Mac
    client is IL2CPP (no CLR): coaching runs log-only there and UI surfaces
    must present that as the designed state, not a disconnection
    (docs/PLATFORM_PARITY.md).
    """
    import sys

    if sys.platform != "darwin":
        return True
    try:
        install = find_mtga()
    except Exception:
        return False
    plat = str(getattr(install, "platform", "") or "") if install else ""
    return any(tag in plat for tag in ("wine", "crossover", "bottle"))


def bridge_offline_hint() -> str:
    """Recovery guidance for the execution bridge on the selected game device."""
    from arenamcp import gre_bridge
    from arenamcp.android_link import game_device

    # 2026-10-18 14:54: the bridge was offline because a previous coach still
    # held the port, yet the hint told the user to relaunch MTGA with
    # DYLD_INSERT_LIBRARIES, which it already had.
    if gre_bridge._bridge is not None and gre_bridge._bridge.port_in_use:
        return (
            "Another mtgacoach process still holds the bridge port; the bridge "
            "reconnects on its own once that process exits."
        )
    if game_device() == "android":
        return (
            "Check the Android phone link and adb reverse connection, then "
            "relaunch MTGA on the phone with its bridge enabled."
        )
    if sys.platform == "darwin" and not bridge_capable():
        return (
            "After this match, quit MTGA and reopen the coach to launch MTGA "
            "with its native macOS bridge. If launching through Steam, set "
            f"MTGA's Launch Options to: {mac_bridge_launch_option()}"
        )
    if sys.platform.startswith("linux"):
        return (
            "On Linux/Proton, BepInEx only injects when MTGA's Steam Launch "
            'Options include: WINEDLLOVERRIDES="winhttp=n,b" %command%'
        )
    return (
        "Check that BepInEx and MtgaCoachBridge.dll are installed in the "
        "MTGA folder (desktop app → Repair tab can reinstall them)."
    )
