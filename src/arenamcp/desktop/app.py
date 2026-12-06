"""Desktop entrypoint for MTGA Coach Open."""

from __future__ import annotations

import argparse
import logging
import sys

from arenamcp import __version__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MTGA Coach Open — spoken AI companion for MTG Arena")
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    if args.version:
        print(f"MTGA Coach Open {__version__}")
        return 0

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    from PySide6.QtWidgets import QApplication

    from arenamcp.desktop.main_window import MainWindow
    from arenamcp.desktop.theme import apply_theme, load_saved_theme

    app = QApplication(sys.argv)
    app.setApplicationName("MTGA Coach Open")
    apply_theme(app, load_saved_theme())

    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
