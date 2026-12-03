"""Deterministically partition pytest files into balanced CI shards.

Usage:
    python scripts/ci_shard_tests.py <shard_index> <total_shards> [-- <pytest args...>]

``shard_index`` is 1-based (1..total_shards). Files are assigned greedily by
descending file size so every shard gets a comparable share of the suite without
requiring external pytest plugins or timing artifacts.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def discover_test_files(tests_dir: Path) -> list[Path]:
    """Return every pytest-discoverable test module under ``tests_dir``."""
    seen: dict[str, Path] = {}
    for pattern in ("test_*.py", "*_test.py"):
        for path in tests_dir.rglob(pattern):
            if path.is_file():
                seen[path.as_posix()] = path
    return sorted(seen.values(), key=lambda p: p.as_posix())


def assign_shards(files: list[Path], total_shards: int) -> list[list[Path]]:
    """Assign ``files`` into ``total_shards`` size-balanced buckets (LPT)."""
    if total_shards < 1:
        raise ValueError("total_shards must be >= 1")
    buckets: list[list[Path]] = [[] for _ in range(total_shards)]
    weights = [0] * total_shards
    weighted = sorted(
        files,
        key=lambda p: (-p.stat().st_size, p.as_posix()),
    )
    for path in weighted:
        idx = min(range(total_shards), key=lambda i: (weights[i], len(buckets[i]), i))
        buckets[idx].append(path)
        weights[idx] += max(path.stat().st_size, 1)
    for bucket in buckets:
        bucket.sort(key=lambda p: p.as_posix())
    return buckets


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--" in args:
        sep = args.index("--")
        pos_args, pytest_args = args[:sep], args[sep + 1 :]
    else:
        pos_args, pytest_args = args, []

    if len(pos_args) not in (2, 3):
        print(
            "Usage: ci_shard_tests.py <shard_index> <total_shards> [tests_dir] [-- <pytest args...>]",
            file=sys.stderr,
        )
        return 2

    shard_index = int(pos_args[0])
    total_shards = int(pos_args[1])
    tests_dir = Path(pos_args[2]) if len(pos_args) == 3 else Path("tests")
    if not (1 <= shard_index <= total_shards):
        print(f"shard_index {shard_index} out of range 1..{total_shards}", file=sys.stderr)
        return 2

    all_files = discover_test_files(tests_dir)
    shard_files = assign_shards(all_files, total_shards)[shard_index - 1]
    if not shard_files:
        print(f"Shard {shard_index}/{total_shards} has 0 test files; skipping.", flush=True)
        return 0

    total_bytes = sum(p.stat().st_size for p in shard_files)
    print(
        f"Shard {shard_index}/{total_shards}: running {len(shard_files)}/{len(all_files)} test files "
        f"({total_bytes / 1024:.0f} KiB)",
        flush=True,
    )
    cmd = [sys.executable, "-m", "pytest", *[p.as_posix() for p in shard_files], *pytest_args]
    return subprocess.run(cmd, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
