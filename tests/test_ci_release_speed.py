"""Regression tests for CI test sharding, parallel test gating, and fast packaging."""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ci_shard_tests_partitions_every_file_once_and_balances_size(tmp_path):
    sharder = _load_module("ci_shard_tests", "scripts/ci_shard_tests.py")
    sub = tmp_path / "aoa"
    sub.mkdir()
    expected = set()
    for i in range(20):
        target = (sub if i % 5 == 0 else tmp_path) / f"test_mod_{i:02d}.py"
        target.write_text("x" * ((i + 1) * 100), encoding="utf-8")
        expected.add(target)
    # Non-test helper files must be excluded; *_test.py files must be included.
    (tmp_path / "conftest.py").write_text("# helper", encoding="utf-8")
    alt = tmp_path / "extra_test.py"
    alt.write_text("y" * 500, encoding="utf-8")
    expected.add(alt)

    discovered = sharder.discover_test_files(tmp_path)
    assert set(discovered) == expected

    shards = sharder.assign_shards(discovered, 4)
    flattened = [p for bucket in shards for p in bucket]
    assert len(flattened) == len(expected)
    assert set(flattened) == expected

    weights = [sum(p.stat().st_size for p in bucket) for bucket in shards]
    assert max(weights) - min(weights) <= 600


def test_ci_shard_tests_covers_real_repo_tests():
    sharder = _load_module("ci_shard_tests_real", "scripts/ci_shard_tests.py")
    discovered = sharder.discover_test_files(REPO_ROOT / "tests")
    assert len(discovered) > 500
    shards = sharder.assign_shards(discovered, 8)
    assert all(len(bucket) > 0 for bucket in shards)
    assert sum(len(bucket) for bucket in shards) == len(discovered)


def test_wait_for_tests_waits_then_publishes_on_success():
    gate = _load_module("wait_for_tests", "scripts/wait_for_tests.py")
    now = [0.0]
    responses = [
        [],
        [{"status": "in_progress", "conclusion": None}],
        [{"status": "completed", "conclusion": "success"}],
    ]

    def clock():
        return now[0]

    def sleeper(dt):
        now[0] += dt

    outcome = gate.wait_for_tests(
        repo="owner/repo",
        sha="abc12345",
        lane="master",
        poll_seconds=5.0,
        clock=clock,
        sleeper=sleeper,
        fetch_runs=lambda _repo, _sha: responses.pop(0),
        fetch_master_head=lambda _repo: "abc12345",
    )
    assert outcome == "publish"
    assert now[0] == 10.0


def test_wait_for_tests_skips_master_cleanly_and_fails_stable_closed_when_tests_fail(monkeypatch, capsys):
    gate = _load_module("wait_for_tests_fail", "scripts/wait_for_tests.py")
    for conclusion in ("failure", "cancelled"):
        failed = [{"status": "completed", "conclusion": conclusion, "html_url": "https://example.test/1"}]
        # On master, skip cleanly (exit 0 / non-publish) so only tests.yml sends a failure email.
        outcome = gate.wait_for_tests(
            repo="owner/repo",
            sha="abc12345",
            lane="master",
            fetch_runs=lambda _repo, _sha, runs=failed: runs,
            fetch_master_head=lambda _repo: "abc12345",
        )
        assert outcome == "tests_failed"

        # Opposite control: stable promotion still fails closed when tests did not pass.
        with pytest.raises(RuntimeError, match="did not pass"):
            gate.wait_for_tests(
                repo="owner/repo",
                sha="abc12345",
                lane="stable",
                fetch_runs=lambda _repo, _sha, runs=failed: runs,
                fetch_master_head=lambda _repo: "abc12345",
            )

    # CLI entry point exits 0 and prints tests_failed on master.
    monkeypatch.setattr(gate, "wait_for_tests", lambda **kw: "tests_failed")
    assert gate.main(["--repo", "owner/repo", "--sha", "abc12345", "--lane", "master"]) == 0
    assert capsys.readouterr().out.strip() == "tests_failed"


def test_wait_for_tests_returns_superseded_when_master_moved():
    gate = _load_module("wait_for_tests_superseded", "scripts/wait_for_tests.py")
    outcome = gate.wait_for_tests(
        repo="owner/repo",
        sha="oldsha11",
        lane="master",
        fetch_runs=lambda _repo, _sha: [{"status": "in_progress", "conclusion": None}],
        fetch_master_head=lambda _repo: "newsha22",
    )
    assert outcome == "superseded"


def test_package_extract_compat_from_notes_and_verify_nupkg(tmp_path, monkeypatch):
    package = _load_module("coach_package_fast", "installer/velopack/package.py")
    assert package._extract_compat_from_notes("coach-runtime-abc123def456\n") == "abc123def456"
    assert package._extract_compat_from_notes("unrelated notes") is None

    # Verify Windows launcher check validates STAGE + full.nupkg without needing Portable.zip.
    stage = tmp_path / "stage"
    releases = tmp_path / "releases"
    stage.mkdir()
    releases.mkdir()
    icon_bytes = b"fake-ico-bytes"
    exe_bytes = b"fake-exe-bytes"
    (tmp_path / "mtga_coach.ico").write_bytes(icon_bytes)
    (stage / "mtga_coach.ico").write_bytes(icon_bytes)
    (stage / "MTGACoach.exe").write_bytes(exe_bytes)
    (releases / "MTGACoachMaster-master-win-x64-Setup.exe").write_bytes(b"setup")
    prev_name = "MTGACoachMaster-4.0.257-master-win-x64-full.nupkg"
    with zipfile.ZipFile(releases / prev_name, "w") as archive:
        archive.writestr("lib/net45/MTGACoach.exe", b"old-exe")
        archive.writestr("lib/net45/mtga_coach.ico", b"old-ico")
    nupkg = releases / "MTGACoachMaster-4.0.258-master-win-x64-full.nupkg"
    with zipfile.ZipFile(nupkg, "w") as archive:
        archive.writestr("lib/net45/MTGACoach.exe", exe_bytes)
        archive.writestr("lib/net45/mtga_coach.ico", icon_bytes)

    monkeypatch.setattr(package, "ROOT", tmp_path)
    monkeypatch.setattr(package, "STAGE", stage)
    monkeypatch.setattr(package, "RELEASES", releases)
    mock_run = Mock()
    monkeypatch.setattr(package, "run", mock_run)

    package.verify_launcher("win-x64", version="4.0.258", previous=prev_name, expect_installer=True)
    mock_run.assert_called_once()
    assert mock_run.call_args.args[0] == stage / "MTGACoach.exe"
    assert mock_run.call_args.args[1] == "--version"

    # Opposite control: tampered nupkg icon must fail verification.
    with zipfile.ZipFile(nupkg, "w") as archive:
        archive.writestr("lib/net45/MTGACoach.exe", exe_bytes)
        archive.writestr("lib/net45/mtga_coach.ico", b"wrong-icon")
    with pytest.raises(RuntimeError, match="icon in full.nupkg differs"):
        package.verify_launcher("win-x64", version="4.0.258", previous=prev_name, expect_installer=True)


def test_managed_desktop_runs_parallel_on_push_and_guards_publish_on_manifests():
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/managed-desktop.yml").read_text(encoding="utf-8")
    )
    triggers = workflow.get("on") or workflow.get(True)
    assert triggers["push"]["branches"] == ["master"]
    assert triggers["workflow_run"]["workflows"] == ["tests"]
    assert "release" in triggers
    assert "workflow_dispatch" in triggers
    assert workflow["concurrency"]["cancel-in-progress"] is False
    select_if = workflow["jobs"]["select"]["if"]
    assert "github.event_name == 'push'" in select_if
    publish_run = workflow["jobs"]["publish"]["steps"][0]["run"]
    assert "published.$LANE-*.json" in publish_run
    assert 'if [[ "$LANE" == stable ]]; then' in publish_run
    assert "exit 1" in publish_run

    platform_workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/managed-platform.yml").read_text(encoding="utf-8")
    )
    upload_step = platform_workflow["jobs"]["build"]["steps"][-1]["run"]
    assert 'grep -Fxq "Published commit $SHA"' in upload_step


def test_verify_runtime_relocation_allows_in_place_runtime_and_rejects_checkout_leaks(tmp_path):
    """Cached Windows builds verify dist/managed/runtime inside CheckoutRoot without -Relocate."""
    ps1 = (REPO_ROOT / "installer/verify-runtime-relocation.ps1").read_text(encoding="utf-8")
    # Extract the embedded sys.path check from smoke.py and execute it against both cases.
    start = ps1.index("for entry in sys.path:")
    end = ps1.index("\nimport arenamcp", start)
    snippet = ps1[start:end]

    checkout = (tmp_path / "checkout").resolve()
    runtime = (checkout / "dist" / "managed" / "runtime").resolve()
    (runtime / "Lib" / "site-packages").mkdir(parents=True)
    (checkout / "src").mkdir(parents=True)
    decoy = (tmp_path / "decoy").resolve()
    decoy.mkdir()

    def run_check(entries: list[str]) -> list[str]:
        ns = {
            "sys": type("FakeSys", (), {"path": entries})(),
            "os": __import__("os"),
            "Path": Path,
            "runtime": runtime,
            "checkout": checkout,
            "decoy": decoy,
            "errors": [],
            "checks": 0,
        }
        exec(snippet, ns)
        return ns["errors"]

    # Reported case: in-place cached runtime under checkout must pass cleanly.
    runtime_entries = [
        str(runtime),
        str(runtime / "Lib"),
        str(runtime / "Lib" / "site-packages"),
        str(runtime / "DLLs"),
    ]
    assert run_check(runtime_entries) == []

    # Opposite control: actual checkout paths outside runtime must still fail.
    leaked = run_check([*runtime_entries, str(checkout), str(checkout / "src"), str(decoy)])
    assert len(leaked) == 3
    assert any(err.endswith(f": {checkout}") for err in leaked)
    assert any(err.endswith(f": {checkout / 'src'}") for err in leaked)
    assert any("hostile PYTHONPATH decoy" in err for err in leaked)
