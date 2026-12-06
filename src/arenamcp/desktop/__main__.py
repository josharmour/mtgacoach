"""Allow running ``python -m arenamcp.desktop``."""

from arenamcp.desktop.app import main

if __name__ == "__main__":
    raise SystemExit(main())
