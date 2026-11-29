"""Run the isolated commentary worker without executing Coach's application package initializer.

Invoked by file path with a real Python interpreter, including frozen desktop builds.
Only the fixed worker entrypoint is accepted. No dynamic user module execution.
"""

import runpy
import sys
import types
from pathlib import Path


def main():
    if len(sys.argv) != 2 or sys.argv[1] != "worker":
        raise SystemExit("Expected worker")
    package = types.ModuleType("arenamcp")
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    sys.modules["arenamcp"] = package
    runpy.run_module("arenamcp.commentary." + sys.argv[1], run_name="__main__")


if __name__ == "__main__":
    main()
