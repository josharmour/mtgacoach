"""Wait for the master ``tests.yml`` workflow to pass before publishing a release.

This allows platform packaging jobs to run in parallel with ``tests.yml`` on
every push to ``master`` while strictly guaranteeing that no untested build is
ever published to a customer feed.

Exit codes:
    0  - ``tests.yml`` succeeded for ``--sha`` (and ``--sha`` is still HEAD on master).
         Prints ``publish`` on the last stdout line.
    0  - ``--lane master`` and ``--sha`` was superseded by a newer master commit.
         Prints ``superseded`` on the last stdout line.
    0  - ``--lane master`` and ``tests.yml`` failed or was cancelled.
         Prints ``tests_failed`` on the last stdout line so ``Managed desktop releases``
         skips publishing cleanly without sending a duplicate failure email.
    1  - ``--lane stable`` and ``tests.yml`` did not pass, or the run never appeared / timed out.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from typing import Any

_ACTIVE_STATUSES = {"queued", "in_progress", "waiting", "pending", "requested"}


def _gh_json(path: str) -> Any:
    raw = subprocess.check_output(["gh", "api", path], text=True)
    return json.loads(raw)


def _master_head_sha(repo: str) -> str:
    data = _gh_json(f"repos/{repo}/git/ref/heads/master")
    return str((data.get("object") or {}).get("sha") or "")


def _matching_test_runs(repo: str, sha: str) -> list[dict[str, Any]]:
    data = _gh_json(f"repos/{repo}/actions/workflows/tests.yml/runs?head_sha={sha}&per_page=20")
    runs = data.get("workflow_runs") or []
    return [run for run in runs if run.get("event") == "push" and run.get("head_branch") == "master"]


def evaluate_runs(runs: list[dict[str, Any]]) -> str:
    """Return 'success', 'pending', 'missing', or 'failed' for a commit's test runs."""
    if not runs:
        return "missing"
    if any(r.get("status") == "completed" and r.get("conclusion") == "success" for r in runs):
        return "success"
    if any(r.get("status") in _ACTIVE_STATUSES for r in runs):
        return "pending"
    return "failed"


def wait_for_tests(
    *,
    repo: str,
    sha: str,
    lane: str,
    timeout_seconds: float = 1200.0,
    appear_timeout_seconds: float = 90.0,
    poll_seconds: float = 5.0,
    clock=time.monotonic,
    sleeper=time.sleep,
    fetch_runs=_matching_test_runs,
    fetch_master_head=_master_head_sha,
) -> str:
    """Block until ``tests.yml`` passes for ``sha`` or return ``'superseded'``/raise."""
    start = clock()
    deadline = start + timeout_seconds
    appear_deadline = start + appear_timeout_seconds

    while True:
        if lane == "master":
            head = fetch_master_head(repo)
            if head and head != sha:
                print(
                    f"Commit {sha[:8]} superseded by master HEAD {head[:8]}; skipping publish.",
                    file=sys.stderr,
                    flush=True,
                )
                return "superseded"

        runs = fetch_runs(repo, sha)
        state = evaluate_runs(runs)
        if state == "success":
            print(f"tests.yml succeeded for {sha[:8]}.", file=sys.stderr, flush=True)
            return "publish"
        if state == "failed":
            latest = runs[0]
            if lane == "master":
                print(
                    f"tests.yml did not pass for {sha[:8]} "
                    f"(status={latest.get('status')}, conclusion={latest.get('conclusion')}, "
                    f"url={latest.get('html_url')}); skipping master publish.",
                    file=sys.stderr,
                    flush=True,
                )
                return "tests_failed"
            raise RuntimeError(
                f"tests.yml did not pass for {sha[:8]} "
                f"(status={latest.get('status')}, conclusion={latest.get('conclusion')}, "
                f"url={latest.get('html_url')})"
            )

        now = clock()
        if state == "missing" and now >= appear_deadline:
            raise RuntimeError(
                f"No master push tests.yml run appeared for {sha[:8]} within {appear_timeout_seconds:.0f}s"
            )
        if now >= deadline:
            raise RuntimeError(f"Timed out waiting {timeout_seconds:.0f}s for tests.yml on {sha[:8]}")

        elapsed = int(now - start)
        print(
            f"Waiting for tests.yml on {sha[:8]} ({state}, {elapsed}s elapsed)...",
            file=sys.stderr,
            flush=True,
        )
        sleeper(poll_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--lane", default="master", choices=("master", "stable"))
    parser.add_argument("--timeout-seconds", type=float, default=1200.0)
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    ns = parser.parse_args(argv)
    try:
        outcome = wait_for_tests(
            repo=ns.repo,
            sha=ns.sha,
            lane=ns.lane,
            timeout_seconds=ns.timeout_seconds,
            poll_seconds=ns.poll_seconds,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    print(outcome, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
