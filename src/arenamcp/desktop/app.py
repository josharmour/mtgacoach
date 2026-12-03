from __future__ import annotations

import contextlib
import datetime
import faulthandler
import os
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable
from pathlib import Path

_LOG_HANDLE = None
_INSTANCE_MUTEX = None
_INSTANCE_LOCK_FILE = None
RESTART_EXIT_CODE: int = 42


def _log_path() -> Path:
    from .runtime import get_runtime_root

    runtime_root = Path(get_runtime_root())
    runtime_root.mkdir(parents=True, exist_ok=True)
    return runtime_root / "desktop.log"


def _write_log(message: str) -> None:
    handle = _LOG_HANDLE
    if handle is None:
        return
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    handle.write(f"[{timestamp}] {message}\n")
    handle.flush()


def _configure_logging() -> None:
    global _LOG_HANDLE

    from .runtime import get_app_root, get_runtime_root

    _LOG_HANDLE = _log_path().open("a", encoding="utf-8", buffering=1)
    with contextlib.suppress(Exception):
        faulthandler.enable(_LOG_HANDLE, all_threads=True)

    _write_log(
        "desktop start"
        f" pid={os.getpid()}"
        f" python={sys.executable}"
        f" app_root={get_app_root()}"
        f" runtime_root={get_runtime_root()}"
    )

    def handle_exception(exc_type, exc_value, exc_traceback) -> None:
        details = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
        _write_log("unhandled exception\n" + details.rstrip())
        sys.__excepthook__(exc_type, exc_value, exc_traceback)

    def handle_thread_exception(args: threading.ExceptHookArgs) -> None:
        details = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        thread_name = args.thread.name if args.thread is not None else "<unknown>"
        _write_log(f"unhandled thread exception in {thread_name}\n" + details.rstrip())
        threading.__excepthook__(args)

    sys.excepthook = handle_exception
    threading.excepthook = handle_thread_exception


def _acquire_single_instance_lock() -> bool:
    """Prevent duplicate desktop instances from spawning competing overlays."""
    global _INSTANCE_MUTEX

    if os.name != "nt":
        return _acquire_posix_instance_lock()

    try:
        import ctypes

        ERROR_ALREADY_EXISTS = 183
        mutex_name = "Local\\mtgacoach.desktop"
        handle = ctypes.windll.kernel32.CreateMutexW(None, False, mutex_name)
        if not handle:
            return True
        if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            ctypes.windll.kernel32.CloseHandle(handle)
            return False
        _INSTANCE_MUTEX = handle
        return True
    except Exception:
        return True


def _acquire_posix_instance_lock() -> bool:
    """flock-based single-instance guard for macOS/Linux.

    Holds an exclusive, non-blocking flock on a lock file in the runtime
    root for the lifetime of the process. The OS releases the lock on any
    exit (including crashes), so no stale-lock cleanup is needed. Fails
    open on unexpected errors, mirroring the Windows mutex behavior.
    """
    global _INSTANCE_LOCK_FILE

    try:
        import fcntl

        from .runtime import get_runtime_root

        runtime_root = Path(get_runtime_root())
        runtime_root.mkdir(parents=True, exist_ok=True)
        lock_path = runtime_root / "desktop.lock"
        handle = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
            handle.flush()
        except OSError:
            pass
        _INSTANCE_LOCK_FILE = handle
        return True
    except Exception:
        return True


def _release_single_instance_lock() -> None:
    global _INSTANCE_MUTEX, _INSTANCE_LOCK_FILE

    if os.name == "nt":
        if _INSTANCE_MUTEX is None:
            return
        try:
            import ctypes

            ctypes.windll.kernel32.CloseHandle(_INSTANCE_MUTEX)
        except Exception:
            pass
        _INSTANCE_MUTEX = None
        return

    if _INSTANCE_LOCK_FILE is None:
        return
    try:
        import fcntl

        fcntl.flock(_INSTANCE_LOCK_FILE.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    with contextlib.suppress(Exception):
        _INSTANCE_LOCK_FILE.close()
    _INSTANCE_LOCK_FILE = None


def _restore_existing_instance_window() -> bool:
    """Attempt to find and bring an already-running desktop window to the foreground."""
    if os.name != "nt":
        return False

    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        SW_RESTORE = 9

        from .. import __version__

        candidates = [
            f"mtgacoach v{__version__}",
            "MTGA Coach",
            "mtgacoach",
            "mtgacoach (Compact)",
        ]
        for title in candidates:
            hwnd = user32.FindWindowW(None, title)
            if hwnd:
                user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
                return True

        found_hwnd = None
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def enum_proc(hwnd, _lparam):
            nonlocal found_hwnd
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.lower()
                if title.startswith("mtgacoach") or title.startswith("mtga coach"):
                    found_hwnd = hwnd
                    return False
            return True

        user32.EnumWindows(WNDENUMPROC(enum_proc), 0)
        if found_hwnd:
            user32.ShowWindow(found_hwnd, SW_RESTORE)
            user32.SetForegroundWindow(found_hwnd)
            return True
    except Exception:
        pass
    return False


def _launch_native_mac_session(
    on_status: Callable[[str], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> None:
    try:
        from arenamcp.android_link import game_device

        if game_device() == "android":
            # Playing on the phone: a Mac client would take the coach's bridge.
            _write_log("game_device=android: not starting MTGA on this Mac")
            return
        from .runtime import launch_native_mac_session

        launched = launch_native_mac_session(on_status=on_status)
        if launched:
            _write_log(f"MTGA launch/reconnect request completed: {launched}")
    except Exception as exc:
        _write_log(f"MTGA automatic launch failed: {exc}")
        message = f"Arena could not start: {exc}. Check Setup & Repair, then try launching again."
        for callback in (on_status, on_error):
            if callback is not None:
                with contextlib.suppress(Exception):
                    callback(message)


def _launch_windows_session(log: Callable[[str, str], None]) -> None:
    # Source launches use the installed bridge; only managed packages deploy it.
    if os.environ.get("MTGACOACH_VELOPACK_PENDING"):
        from arenamcp.repair_engine import RepairEngine

        try:
            for result in RepairEngine().managed_windows_bridge():
                log(result.detail, "error" if result.status == "error" else "status")
        except Exception as exc:
            log(f"Bridge setup needs attention in Repair: {exc}", "error")

    from .runtime import launch_windows_arena

    try:
        status = launch_windows_arena()
        if status:
            log(status, "status")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        log(f"Arena could not start: {exc}. Check Setup & Repair.", "error")


def main() -> int:
    # CLI routing for frozen executable / command-line invocations
    if any(
        arg in sys.argv
        for arg in ("--pipe", "--standalone", "--autopilot", "--dry-run", "--afk", "--diagnose")
    ):
        from arenamcp.standalone import main as standalone_main

        return standalone_main()

    if "--repair" in sys.argv:
        from arenamcp.repair_engine import RepairEngine

        report = RepairEngine().run()
        for r in report.results:
            print(f"[{r.status}] {r.label}: {r.detail} {r.action_hint}".strip())
        return 0 if report.healthy else 1

    if "--version" in sys.argv or "-v" in sys.argv:
        from .. import __version__

        print(f"mtgacoach {__version__}")
        return 0

    snapshot_sha = os.environ.get("MTGACOACH_SNAPSHOT_SHA", "").strip()
    if snapshot_sha:
        # Running from an immutable runtime snapshot: report the snapshot SHA,
        # never the mutable checkout HEAD.
        os.environ["MTGACOACH_BUILD_LABEL"] = f"snapshot ({snapshot_sha[:7]})"
    elif checkout := os.environ.get("MTGACOACH_DEV_CHECKOUT"):
        # Refresh on Restart Coach too, which execs the desktop module directly.
        from .dev_source import source_revision

        commit = source_revision(checkout, short=False)
        os.environ["MTGACOACH_DEV_COMMIT"] = commit
        label = commit[:7] if commit != "unknown commit" else commit
        os.environ["MTGACOACH_BUILD_LABEL"] = f"dev source ({label})"

    # Acquire singleton lock before initializing Qt or spawning background threads
    if not _acquire_single_instance_lock():
        _configure_logging()
        restored = _restore_existing_instance_window()
        _write_log(f"desktop start skipped: another instance is already running (window_restored={restored})")
        return 0

    try:
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:  # pragma: no cover - runtime dependency
        raise SystemExit("PySide6 is not installed. Install it with `pip install -e .[desktop]`.") from exc

    _configure_logging()

    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                os.environ.get("MTGACOACH_WINDOWS_APP_ID") or "arenamcp.mtgacoach"
            )
        except Exception:
            pass

    app = QApplication(sys.argv)
    app.aboutToQuit.connect(_release_single_instance_lock)

    from .main_window import MainWindow
    from .theme import apply_theme, load_saved_theme

    app.setApplicationName("mtgacoach")
    app.setOrganizationName("mtgacoach")
    # Base name WITHOUT the .desktop suffix (Qt convention). On Wayland this
    # becomes the window app_id; GNOME shows a taskbar/dock icon only when a
    # matching mtgacoach.desktop file is installed (see scripts/ install
    # helper) — setWindowIcon alone is not enough there.
    app.setDesktopFileName("mtgacoach")

    from PySide6.QtGui import QIcon

    from .runtime import get_app_root

    root = Path(get_app_root())
    env_icon = os.environ.get("MTGACOACH_APP_ICON", "").strip()
    candidates = ([Path(env_icon)] if env_icon else []) + [
        root / "mtga_coach.ico",
        root / "assets" / "icon.png",
        root / "icon.ico",
    ]
    for candidate in candidates:
        if candidate.exists():
            app.setWindowIcon(QIcon(str(candidate)))
            break

    apply_theme(app, load_saved_theme())

    # Audit blocker #5: never gate the main window on the setup splash —
    # its own failure text says "open the Repair tab", which only exists
    window = MainWindow()
    window.show()
    if sys.platform == "win32":

        def prepare_bridge():
            _launch_windows_session(window._session.logEmitted.emit)

        worker = threading.Thread(target=prepare_bridge, name="windows-arena", daemon=True)
        worker.start()
        marker = os.environ.get("MTGACOACH_WINDOWS_LAUNCH_REQUEST")
        if marker:
            request = Path(marker)

            def handle_shortcut():
                nonlocal worker
                if worker.is_alive() or not request.exists():
                    return
                request.unlink(missing_ok=True)
                worker = threading.Thread(target=prepare_bridge, name="windows-arena", daemon=True)
                worker.start()

            window._update_timer.timeout.connect(handle_shortcut)
    if sys.platform == "darwin":
        # Emit Qt signals from the worker; widget changes stay on the GUI thread.
        session = window.coach_panel.session
        threading.Thread(
            target=_launch_native_mac_session,
            kwargs={
                "on_status": lambda message: session.statusChanged.emit("ARENA", message),
                "on_error": lambda message: session.logEmitted.emit(message, "error"),
            },
            name="mtga-launch",
            daemon=True,
        ).start()
    exit_code = app.exec()
    if exit_code == RESTART_EXIT_CODE and not os.environ.get("MTGACOACH_VELOPACK_PENDING"):
        relaunch_application()
    return exit_code


def relaunch_application() -> None:
    """Relaunch through the established launcher handoff with a clean slate.

    The launcher re-resolves the launch selection once (newest published
    snapshot or checkout); no snapshot pin, ``PYTHONPATH`` or child flag is
    inherited, so a Full Restart Coach can never silently reuse the previous
    selection or mix imports.
    """
    _release_single_instance_lock()
    environment = dict(os.environ)
    if getattr(sys, "frozen", False):
        command = [sys.executable, *sys.argv[1:]]
    else:
        for key in (
            "MTGACOACH_SNAPSHOT_SHA",
            "MTGACOACH_SNAPSHOT_ROOT",
            "MTGACOACH_LAUNCH_CHILD",
            "PYTHONPATH",
            "PYTHONSTARTUP",
            "PYTHONHOME",
        ):
            environment.pop(key, None)
        app_root = os.environ.get("MTGACOACH_APP_ROOT", "").strip()
        launcher = Path(app_root) / "scripts" / "launch_desktop.py" if app_root else None
        if launcher is None or not launcher.is_file():
            launcher = Path(__file__).resolve().parents[3] / "scripts" / "launch_desktop.py"
        command = [sys.executable, str(launcher), *sys.argv[1:]]
    _write_log(f"relaunching desktop process: {command}")
    if sys.platform == "win32":
        import subprocess

        subprocess.Popen(command, env=environment)
        sys.exit(0)
    else:
        os.execve(command[0], command, environment)


if __name__ == "__main__":
    raise SystemExit(main())
