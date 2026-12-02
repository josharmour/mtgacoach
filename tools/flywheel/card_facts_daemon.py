"""Loop 1: Automated ``CardFacts`` Compiler Daemon.

Continuous / scheduled wrapper around ``tools/ingest_card_facts.py`` that:

1. Polls ``GET /v1/card-facts/admin/wanted`` sorted by ``wanted_count DESC``
   (never modifying ``tools/ingest_card_facts.py`` or ``website/card_facts.py``).
2. Respects off-peak UTC scheduling windows and GPU/traffic throttling probes
   so background compilation never degrades live customer inference latency.
3. Enforces configurable per-cycle compile/batch limits, runs full F1
   validation before upload, and upserts verified records automatically.
4. Supports ``--dry-run`` (inspect & plan without compiling/upserting) and
   ``--once`` (single-shot execution for systemd timers or cron).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.flywheel._common import bootstrap_repo_paths

DEFAULT_OUT_DIR = Path("~/.arenamcp/card_facts").expanduser()
DEFAULT_POLL_INTERVAL_S = 900.0
DEFAULT_BATCH_SIZE = 50
DEFAULT_WANTED_LIMIT = 200
DEFAULT_MAX_GPU_UTIL_PCT = 75.0


@dataclass(frozen=True)
class ThrottlePolicy:
    """Off-peak schedule and GPU utilization guardrails."""

    allow_anytime: bool = True
    off_peak_start_utc: int = 2  # inclusive hour [0..23]
    off_peak_end_utc: int = 12  # exclusive hour [0..24]
    max_gpu_util_pct: float = DEFAULT_MAX_GPU_UTIL_PCT
    cooldown_seconds: float = 120.0


@dataclass(frozen=True)
class DaemonConfig:
    """Operational limits for one or more CardFacts compilation cycles."""

    server_url: str | None = None
    admin_key: str | None = None
    out_dir: Path = DEFAULT_OUT_DIR
    wanted_limit: int = DEFAULT_WANTED_LIMIT
    batch_size: int = DEFAULT_BATCH_SIZE
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    dry_run: bool = False
    once: bool = True
    state_path: Path | None = None
    throttle: ThrottlePolicy = ThrottlePolicy()


def parse_off_peak_window(spec: str) -> tuple[int, int]:
    """Parse ``'02:00-12:00'`` or ``'2-12'`` into ``(start_hour, end_hour)`` UTC."""
    parts = spec.strip().split("-")
    if len(parts) != 2:
        raise ValueError(f"Invalid off-peak window {spec!r}; expected HH-HH or HH:MM-HH:MM")
    start_h = int(parts[0].split(":")[0])
    end_h = int(parts[1].split(":")[0])
    if not (0 <= start_h <= 23 and 0 <= end_h <= 24):
        raise ValueError(f"Off-peak hours out of range: {spec!r}")
    return start_h, end_h


def is_within_off_peak(policy: ThrottlePolicy, now_utc: datetime.datetime | None = None) -> bool:
    """Return True when the current UTC hour allows compilation under *policy*."""
    if policy.allow_anytime:
        return True
    now = now_utc or datetime.datetime.now(datetime.timezone.utc)
    hour = now.hour
    start_h = policy.off_peak_start_utc
    end_h = policy.off_peak_end_utc
    if start_h == end_h:
        return True
    if start_h < end_h:
        return start_h <= hour < end_h
    # Wraps across midnight, e.g. 22:00-06:00
    return hour >= start_h or hour < end_h


def probe_gpu_utilization() -> float | None:
    """Return max GPU utilization percent via ``nvidia-smi``, or ``None`` when unavailable."""
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    vals: list[float] = []
    for line in proc.stdout.splitlines():
        try:
            vals.append(float(line.strip()))
        except ValueError:
            continue
    return max(vals) if vals else None


def check_throttle(
    policy: ThrottlePolicy,
    *,
    now_utc: datetime.datetime | None = None,
    gpu_probe: Callable[[], float | None] = probe_gpu_utilization,
) -> tuple[bool, str | None, float | None]:
    """Return ``(allowed, reason_if_throttled, gpu_util_pct)``."""
    if not is_within_off_peak(policy, now_utc=now_utc):
        now = now_utc or datetime.datetime.now(datetime.timezone.utc)
        return (
            False,
            f"outside_off_peak_window (utc_hour={now.hour}, allowed={policy.off_peak_start_utc:02d}-{policy.off_peak_end_utc:02d})",
            None,
        )
    gpu_util = gpu_probe()
    if gpu_util is not None and gpu_util > policy.max_gpu_util_pct:
        return (
            False,
            f"gpu_busy ({gpu_util:.1f}% > max {policy.max_gpu_util_pct:.1f}%)",
            gpu_util,
        )
    return True, None, gpu_util


def _load_ingest_module():
    bootstrap_repo_paths()
    from tools import ingest_card_facts

    return ingest_card_facts


def run_cycle(
    config: DaemonConfig,
    *,
    server: Any | None = None,
    scryfall: Any | None = None,
    mtgadb: Any | None = None,
    backend_factory: Any | None = None,
    gpu_probe: Callable[[], float | None] = probe_gpu_utilization,
    now_utc: datetime.datetime | None = None,
    log: Callable[[str], None] = lambda msg: None,
) -> dict[str, Any]:
    """Run one demand-prioritized CardFacts compilation/validation/upsert cycle."""
    started = time.perf_counter()
    allowed, throttle_reason, gpu_util = check_throttle(
        config.throttle,
        now_utc=now_utc,
        gpu_probe=gpu_probe,
    )
    if not allowed:
        result = {
            "status": "throttled",
            "reason": throttle_reason,
            "gpu_util_pct": gpu_util,
            "dry_run": config.dry_run,
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "seconds": round(time.perf_counter() - started, 3),
        }
        _write_state(config.state_path, result)
        return result

    ingest = _load_ingest_module()
    active_server = server
    if active_server is None:
        if not config.server_url or not config.admin_key:
            raise ValueError(
                "CardFacts daemon requires --server ($ARENAMCP_CARD_FACTS_URL) and --admin-key ($ARENAMCP_ADMIN_KEY)"
            )
        active_server = ingest.CardFactsServer(config.server_url, config.admin_key)

    active_scryfall = scryfall if scryfall is not None else ingest.default_scryfall()
    active_backend_factory = backend_factory or ingest.default_backend_factory

    # Fetch wanted ordering snapshot so we can explicitly verify/report demand priority.
    wanted_preview: list[dict[str, Any]] = []
    if hasattr(active_server, "wanted"):
        raw_wanted = active_server.wanted(max(1, config.wanted_limit))
        # Ensure descending demand rank even if a custom mock returns unsorted entries.
        sorted_wanted = sorted(
            raw_wanted,
            key=lambda row: (-int(row.get("wanted_count") or 0), -float(row.get("last_requested_at") or 0.0)),
        )
        wanted_preview = [
            {
                "rules_hash": str(row.get("rules_hash", "")),
                "wanted_count": int(row.get("wanted_count") or 0),
            }
            for row in sorted_wanted[:10]
        ]

        # Wrap server.wanted so ingest_card_facts.run_job receives the exact same sorted list without a double HTTP fetch.
        class _CachedWantedServer:
            def __init__(self, inner: Any, entries: list[dict[str, Any]]):
                self._inner = inner
                self._entries = entries

            def wanted(self, limit: int) -> list[dict[str, Any]]:
                return self._entries[:limit]

            def statuses(self, rules_hashes: Any) -> dict[str, str]:
                return self._inner.statuses(rules_hashes)

            def upsert(self, records: list[dict[str, Any]]) -> dict[str, Any]:
                return self._inner.upsert(records)

        job_server = _CachedWantedServer(active_server, sorted_wanted)
    else:
        job_server = active_server

    ingest_summary = ingest.run_job(
        mode="wanted",
        set_code=None,
        out_dir=Path(config.out_dir).expanduser(),
        server=job_server,
        scryfall=active_scryfall,
        mtgadb=mtgadb,
        backend_factory=active_backend_factory,
        batch_size=max(1, config.batch_size),
        wanted_limit=max(1, config.wanted_limit),
        dry_run=config.dry_run,
        log=log,
    )

    status = "dry_run_ok" if config.dry_run else ("error" if ingest_summary.get("upload_failures") else "ok")
    result = {
        "status": status,
        "gpu_util_pct": gpu_util,
        "dry_run": config.dry_run,
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "top_wanted_preview": wanted_preview,
        "ingest_summary": ingest_summary,
        "seconds": round(time.perf_counter() - started, 3),
    }
    _write_state(config.state_path, result)
    return result


def _write_state(path: Path | None, payload: dict[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def run_daemon(
    config: DaemonConfig,
    *,
    stop_event: threading.Event | None = None,
    max_cycles: int | None = None,
    server: Any | None = None,
    scryfall: Any | None = None,
    mtgadb: Any | None = None,
    backend_factory: Any | None = None,
    gpu_probe: Callable[[], float | None] = probe_gpu_utilization,
    log: Callable[[str], None] = lambda msg: None,
) -> list[dict[str, Any]]:
    """Run ``run_cycle`` once (``config.once=True``) or in a graceful polling loop."""
    stopper = stop_event or threading.Event()
    reports: list[dict[str, Any]] = []
    cycles = 0

    while not stopper.is_set():
        report = run_cycle(
            config,
            server=server,
            scryfall=scryfall,
            mtgadb=mtgadb,
            backend_factory=backend_factory,
            gpu_probe=gpu_probe,
            log=log,
        )
        reports.append(report)
        cycles += 1
        if config.once or (max_cycles is not None and cycles >= max_cycles):
            break
        wait_s = (
            config.throttle.cooldown_seconds
            if report.get("status") == "throttled"
            else config.poll_interval_s
        )
        stopper.wait(timeout=max(0.05, wait_s))
    return reports


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Automated demand-prioritized CardFacts compiler daemon.")
    parser.add_argument(
        "--server",
        default=os.environ.get("ARENAMCP_CARD_FACTS_URL"),
        help="MTGA Coach API base URL ($ARENAMCP_CARD_FACTS_URL)",
    )
    parser.add_argument(
        "--admin-key",
        default=os.environ.get("ARENAMCP_ADMIN_KEY"),
        help="Admin key ($ARENAMCP_ADMIN_KEY)",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="Local CardFacts cache dir")
    parser.add_argument(
        "--wanted-limit", type=int, default=DEFAULT_WANTED_LIMIT, help="Max wanted hashes per cycle"
    )
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Upsert batch size")
    parser.add_argument(
        "--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL_S, help="Seconds between cycles"
    )
    parser.add_argument(
        "--off-peak-hours",
        default=None,
        help="Optional UTC window like '02:00-12:00'; omit to allow anytime",
    )
    parser.add_argument(
        "--max-gpu-util",
        type=float,
        default=DEFAULT_MAX_GPU_UTIL_PCT,
        help="Pause compilation if GPU utilization exceeds this percentage",
    )
    parser.add_argument("--state-file", type=Path, default=None, help="Optional JSON heartbeat/status output")
    parser.add_argument("--dry-run", action="store_true", help="Plan without compiling or uploading")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    args = parser.parse_args(argv)

    if args.off_peak_hours:
        start_h, end_h = parse_off_peak_window(args.off_peak_hours)
        throttle = ThrottlePolicy(
            allow_anytime=False,
            off_peak_start_utc=start_h,
            off_peak_end_utc=end_h,
            max_gpu_util_pct=args.max_gpu_util,
        )
    else:
        throttle = ThrottlePolicy(allow_anytime=True, max_gpu_util_pct=args.max_gpu_util)

    cfg = DaemonConfig(
        server_url=args.server,
        admin_key=args.admin_key,
        out_dir=args.out,
        wanted_limit=max(1, args.wanted_limit),
        batch_size=max(1, args.batch_size),
        poll_interval_s=max(1.0, args.poll_interval),
        dry_run=args.dry_run,
        once=args.once,
        state_path=args.state_file,
        throttle=throttle,
    )

    stopper = threading.Event()

    def _handle_sig(_signum: Any, _frame: Any) -> None:
        stopper.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_sig)
        except ValueError:
            pass

    reports = run_daemon(
        cfg,
        stop_event=stopper,
        log=lambda msg: print(msg, flush=True),
    )
    print(json.dumps(reports[-1] if reports else {"status": "empty"}, indent=2, sort_keys=True))
    return 1 if any(r.get("status") == "error" for r in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
