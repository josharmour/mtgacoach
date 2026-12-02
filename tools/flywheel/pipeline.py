"""Unified CLI entrypoint for the MTGA Coach Autonomous Flywheel.

Usage::

    python -m tools.flywheel.pipeline harvest --bundles ~/.arenamcp/match_bundles --out /tmp/out/candidates.jsonl
    python -m tools.flywheel.pipeline empirical --bundles ~/.arenamcp/match_bundles --out /tmp/out/empirical_studies.json
    python -m tools.flywheel.pipeline meta --bundles ~/.arenamcp/match_bundles --out /tmp/out/meta_ranges_v1.json
    python -m tools.flywheel.pipeline card-facts --once --dry-run --server https://mtgacoach.com
    python -m tools.flywheel.pipeline label --candidates /tmp/out/candidates.jsonl --out /tmp/out/b3_auto.json --dry-run
    python -m tools.flywheel.pipeline train-value --bundles ~/.arenamcp/match_bundles --out /tmp/out/value_model_v1.json
    python -m tools.flywheel.pipeline gate --candidate cand.json --champion champ.json
    python -m tools.flywheel.pipeline run-cycle --bundles ~/.arenamcp/match_bundles --out-dir /tmp/flywheel_run --dry-run-label
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

from tools.flywheel import (
    canary_gate,
    card_facts_daemon,
    empirical_studies,
    harvester,
    hindsight_labeler,
    meta_ranges,
    value_model,
)
from tools.flywheel._common import DEFAULT_BUNDLES_DIR


def run_cycle(
    *,
    bundles_dir: str | Path,
    out_dir: str | Path,
    max_bundles: int | None = None,
    min_deck_matches: int = 15,
    min_bucket_samples: int = 8,
    td_lambda: float = 0.85,
    folds: int = 5,
    trees: int = 28,
    delta_v_threshold: float = 0.25,
    dry_run_label: bool = True,
    teacher_url: str | None = None,
    teacher_model: str = "teacher-high",
    teacher_api_key: str = "",
    label_samples: int = 1,
    max_label_cases: int | None = 50,
    card_facts_server: str | None = None,
    card_facts_admin_key: str | None = None,
    card_facts_dry_run: bool = True,
    candidate_metrics_path: str | Path | None = None,
    champion_metrics_path: str | Path | None = None,
    skip_train_value: bool = False,
    existing_value_model: str | Path | None = None,
) -> dict[str, Any]:
    """Execute one full end-to-end autonomous flywheel cycle into *out_dir*."""
    started = time.perf_counter()
    work = Path(out_dir)
    work.mkdir(parents=True, exist_ok=True)
    stages: dict[str, Any] = {}

    # 1. Stage 3A: Fleet V(s) & Mulligan EV training (or load existing model)
    vm_path = Path(existing_value_model) if existing_value_model else (work / "value_model_v1.json")
    loaded_vm: value_model.ValueModel | None = None
    if skip_train_value and vm_path.exists():
        loaded_vm = value_model.ValueModel.load(vm_path)
        stages["train_value"] = {"status": "reused", "model_path": str(vm_path)}
    else:
        loaded_vm, vm_report = value_model.train_from_directory(
            bundles_dir,
            output_path=vm_path,
            td_lambda=td_lambda,
            n_splits=folds,
            n_trees=trees,
            max_bundles=max_bundles,
        )
        stages["train_value"] = {
            "status": "ok",
            "model_path": str(vm_path),
            "matches_used": vm_report["matches_used"],
            "state_oof_roc_auc": vm_report["state_metrics"]["oof_roc_auc"],
            "state_oof_brier": vm_report["state_metrics"]["oof_brier"],
            "mulligan_oof_roc_auc": (vm_report.get("mulligan_metrics") or {}).get("oof_roc_auc"),
        }

    # 2. Loop 1a: Empirical Deck Studies
    emp_path = work / "empirical_studies_v1.json"
    emp_report = empirical_studies.build_from_directory(
        bundles_dir,
        output_path=emp_path,
        config=empirical_studies.EmpiricalConfig(
            min_deck_matches=min_deck_matches,
            min_bucket_samples=min_bucket_samples,
        ),
        max_bundles=max_bundles,
    )
    stages["empirical_studies"] = {
        "status": "ok",
        "output_path": str(emp_path),
        "decks_total": emp_report["decks_total"],
        "addenda_emitted": emp_report["addenda_emitted"],
        "addenda_suppressed": emp_report["addenda_suppressed"],
    }

    # 3. Loop 1b: Crowdsourced Bayesian Opponent Ranges
    meta_path = work / "meta_ranges_v1.json"
    meta_table = meta_ranges.build_from_directory(
        bundles_dir,
        output_path=meta_path,
        max_bundles=max_bundles,
    )
    stages["meta_ranges"] = {
        "status": "ok",
        "output_path": str(meta_path),
        "total_games_analyzed": meta_table["total_games_analyzed"],
        "formats": {fmt: len(cols) for fmt, cols in meta_table["formats"].items()},
    }

    # 4. Loop 1c: CardFacts Daemon (optional when server credentials configured)
    if card_facts_server and card_facts_admin_key:
        cf_cfg = card_facts_daemon.DaemonConfig(
            server_url=card_facts_server,
            admin_key=card_facts_admin_key,
            dry_run=card_facts_dry_run,
            once=True,
            state_path=work / "card_facts_state.json",
        )
        cf_res = card_facts_daemon.run_cycle(cf_cfg)
        stages["card_facts"] = cf_res
    else:
        stages["card_facts"] = {"status": "skipped", "reason": "no_server_configured"}

    # 5. Loop 2a: Streaming Trigger Harvester (stateful SQLite watermark)
    cands_path = work / "candidates.jsonl"
    watermark_path = work / "watermark.sqlite"
    bench_cases_path = work / "benchmark_cases.json"
    harvest_res = harvester.harvest_directory(
        bundles_dir,
        output_jsonl=cands_path,
        watermark_path=watermark_path,
        value_model=loaded_vm,
        config=harvester.HarvestConfig(delta_v_drop_threshold=delta_v_threshold),
        append=True,
        max_bundles=max_bundles,
    )
    exported_n = harvester.export_benchmark_cases_json(cands_path, bench_cases_path)
    stages["harvest"] = {**harvest_res, "benchmark_cases_exported": exported_n}

    # 6. Loop 2b: Offline Hindsight Auto-Labeler (B3-Auto)
    labels_path = work / "b3_auto_labels.json"
    teacher: hindsight_labeler.TeacherBackend
    if dry_run_label or not teacher_url:
        teacher = hindsight_labeler.DryRunHeuristicTeacher()
    else:
        teacher = hindsight_labeler.OpenAICompatibleTeacher(
            base_url=teacher_url,
            model=teacher_model,
            api_key=teacher_api_key,
        )
    label_doc = hindsight_labeler.label_jsonl_file(
        cands_path,
        labels_path,
        teacher,
        config=hindsight_labeler.LabelerConfig(
            n_samples=max(1, label_samples),
            max_cases=max_label_cases,
            corpus_file=cands_path.name,
        ),
    )
    stages["hindsight_label"] = {
        "status": "ok",
        "output_path": str(labels_path),
        "teacher_model": label_doc["teacher_model"],
        "counts": label_doc["counts"],
    }

    # 7. Loop 4: Canary Promotion & Rollback Gate (optional when arm metric JSONs supplied)
    if candidate_metrics_path and champion_metrics_path:
        cand = canary_gate.ArmMetrics.from_dict(
            json.loads(Path(candidate_metrics_path).read_text(encoding="utf-8")),
            default_name="candidate",
        )
        champ = canary_gate.ArmMetrics.from_dict(
            json.loads(Path(champion_metrics_path).read_text(encoding="utf-8")),
            default_name="champion",
        )
        verdict = canary_gate.evaluate_canary_gate(cand, champ)
        verdict_path = work / "canary_verdict.json"
        verdict_path.write_text(json.dumps(verdict, indent=2, sort_keys=True), encoding="utf-8")
        stages["canary_gate"] = {
            "status": "ok",
            "output_path": str(verdict_path),
            "verdict": verdict["verdict"],
            "reasons": verdict["reasons"],
        }
    else:
        stages["canary_gate"] = {"status": "skipped", "reason": "no_arm_metrics_provided"}

    summary = {
        "schema_version": 1,
        "completed_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "out_dir": str(work),
        "total_seconds": round(time.perf_counter() - started, 3),
        "stages": stages,
    }
    (work / "cycle_summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.flywheel.pipeline",
        description="MTGA Coach Tesla-Style Autonomous Self-Improvement Flywheel CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # harvest
    p_harv = sub.add_parser("harvest", help="Incrementally harvest Shadow Mode trigger candidates.")
    p_harv.add_argument("--bundles", type=Path, default=DEFAULT_BUNDLES_DIR)
    p_harv.add_argument("--out", type=Path, required=True)
    p_harv.add_argument("--watermark", type=Path, default=None)
    p_harv.add_argument("--value-model", type=Path, default=None)
    p_harv.add_argument("--benchmark-cases-out", type=Path, default=None)
    p_harv.add_argument("--delta-v-threshold", type=float, default=0.25)
    p_harv.add_argument("--max-bundles", type=int, default=None)
    p_harv.add_argument("--overwrite", action="store_true")

    # empirical
    p_emp = sub.add_parser("empirical", help="Aggregate 17Lands-style empirical deck studies.")
    p_emp.add_argument("--bundles", type=Path, default=DEFAULT_BUNDLES_DIR)
    p_emp.add_argument("--out", type=Path, required=True)
    p_emp.add_argument("--min-deck-matches", type=int, default=15)
    p_emp.add_argument("--min-bucket-samples", type=int, default=8)
    p_emp.add_argument("--max-bundles", type=int, default=None)

    # meta
    p_meta = sub.add_parser("meta", help="Build crowdsourced Bayesian opponent-range lookup table.")
    p_meta.add_argument("--bundles", type=Path, default=DEFAULT_BUNDLES_DIR)
    p_meta.add_argument("--out", type=Path, required=True)
    p_meta.add_argument("--top-k", type=int, default=8)
    p_meta.add_argument("--prior-strength", type=float, default=6.0)
    p_meta.add_argument("--max-bundles", type=int, default=None)

    # card-facts
    p_cf = sub.add_parser("card-facts", help="Run demand-prioritized CardFacts compiler daemon.")
    p_cf.add_argument("--server", default=os.environ.get("ARENAMCP_CARD_FACTS_URL"))
    p_cf.add_argument("--admin-key", default=os.environ.get("ARENAMCP_ADMIN_KEY"))
    p_cf.add_argument("--out", type=Path, default=card_facts_daemon.DEFAULT_OUT_DIR)
    p_cf.add_argument("--wanted-limit", type=int, default=card_facts_daemon.DEFAULT_WANTED_LIMIT)
    p_cf.add_argument("--batch-size", type=int, default=card_facts_daemon.DEFAULT_BATCH_SIZE)
    p_cf.add_argument("--poll-interval", type=float, default=card_facts_daemon.DEFAULT_POLL_INTERVAL_S)
    p_cf.add_argument("--off-peak-hours", default=None)
    p_cf.add_argument("--max-gpu-util", type=float, default=card_facts_daemon.DEFAULT_MAX_GPU_UTIL_PCT)
    p_cf.add_argument("--state-file", type=Path, default=None)
    p_cf.add_argument("--dry-run", action="store_true")
    p_cf.add_argument("--once", action="store_true")

    # label
    p_lbl = sub.add_parser("label", help="Run offline hindsight auto-labeler producing B3-Auto JSON.")
    p_lbl.add_argument("--candidates", type=Path, required=True)
    p_lbl.add_argument("--out", type=Path, required=True)
    p_lbl.add_argument(
        "--base-url", default=os.environ.get("ARENAMCP_TEACHER_URL", "http://127.0.0.1:8000/v1")
    )
    p_lbl.add_argument("--model", default=os.environ.get("ARENAMCP_TEACHER_MODEL", "teacher-high"))
    p_lbl.add_argument("--api-key", default=os.environ.get("ARENAMCP_TEACHER_API_KEY", ""))
    p_lbl.add_argument("--reasoning-effort", default="high")
    p_lbl.add_argument("--samples", type=int, default=1)
    p_lbl.add_argument("--consensus-ratio", type=float, default=0.6)
    p_lbl.add_argument("--max-cases", type=int, default=None)
    p_lbl.add_argument("--dry-run", action="store_true")

    # train-value
    p_val = sub.add_parser("train-value", help="Train Stage 3A Fleet V(s) Value & Mulligan EV model.")
    p_val.add_argument("--bundles", type=Path, default=DEFAULT_BUNDLES_DIR)
    p_val.add_argument("--out", type=Path, required=True)
    p_val.add_argument("--td-lambda", type=float, default=0.85)
    p_val.add_argument("--gamma", type=float, default=0.98)
    p_val.add_argument("--folds", type=int, default=5)
    p_val.add_argument("--trees", type=int, default=28)
    p_val.add_argument("--max-depth", type=int, default=2)
    p_val.add_argument("--seed", type=int, default=42)
    p_val.add_argument("--max-bundles", type=int, default=None)

    # gate
    p_gate = sub.add_parser("gate", help="Run Loop 4 Shadow/Canary Promotion & Rollback Gate.")
    p_gate.add_argument("--candidate", type=Path, required=True)
    p_gate.add_argument("--champion", type=Path, required=True)
    p_gate.add_argument("--thresholds", type=Path, default=None)
    p_gate.add_argument("--out", type=Path, default=None)

    # run-cycle
    p_cyc = sub.add_parser("run-cycle", help="Orchestrate a full end-to-end flywheel cycle.")
    p_cyc.add_argument("--bundles", type=Path, default=DEFAULT_BUNDLES_DIR)
    p_cyc.add_argument("--out-dir", type=Path, required=True)
    p_cyc.add_argument("--max-bundles", type=int, default=None)
    p_cyc.add_argument("--min-deck-matches", type=int, default=15)
    p_cyc.add_argument("--min-bucket-samples", type=int, default=8)
    p_cyc.add_argument("--td-lambda", type=float, default=0.85)
    p_cyc.add_argument("--folds", type=int, default=5)
    p_cyc.add_argument("--trees", type=int, default=28)
    p_cyc.add_argument("--delta-v-threshold", type=float, default=0.25)
    p_cyc.add_argument("--dry-run-label", action="store_true", default=False)
    p_cyc.add_argument("--teacher-url", default=os.environ.get("ARENAMCP_TEACHER_URL"))
    p_cyc.add_argument("--teacher-model", default=os.environ.get("ARENAMCP_TEACHER_MODEL", "teacher-high"))
    p_cyc.add_argument("--teacher-api-key", default=os.environ.get("ARENAMCP_TEACHER_API_KEY", ""))
    p_cyc.add_argument("--label-samples", type=int, default=1)
    p_cyc.add_argument("--max-label-cases", type=int, default=50)
    p_cyc.add_argument("--card-facts-server", default=None)
    p_cyc.add_argument("--card-facts-admin-key", default=os.environ.get("ARENAMCP_ADMIN_KEY"))
    p_cyc.add_argument("--card-facts-live", action="store_true")
    p_cyc.add_argument("--candidate-metrics", type=Path, default=None)
    p_cyc.add_argument("--champion-metrics", type=Path, default=None)
    p_cyc.add_argument("--skip-train-value", action="store_true")
    p_cyc.add_argument("--value-model", type=Path, default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command

    if cmd == "harvest":
        sub_argv = [
            "--bundles",
            str(args.bundles),
            "--out",
            str(args.out),
            "--delta-v-threshold",
            str(args.delta_v_threshold),
        ]
        if args.watermark:
            sub_argv += ["--watermark", str(args.watermark)]
        if args.value_model:
            sub_argv += ["--value-model", str(args.value_model)]
        if args.benchmark_cases_out:
            sub_argv += ["--benchmark-cases-out", str(args.benchmark_cases_out)]
        if args.max_bundles is not None:
            sub_argv += ["--max-bundles", str(args.max_bundles)]
        if args.overwrite:
            sub_argv.append("--overwrite")
        return harvester.main(sub_argv)

    if cmd == "empirical":
        sub_argv = [
            "--bundles",
            str(args.bundles),
            "--out",
            str(args.out),
            "--min-deck-matches",
            str(args.min_deck_matches),
            "--min-bucket-samples",
            str(args.min_bucket_samples),
        ]
        if args.max_bundles is not None:
            sub_argv += ["--max-bundles", str(args.max_bundles)]
        return empirical_studies.main(sub_argv)

    if cmd == "meta":
        sub_argv = [
            "--bundles",
            str(args.bundles),
            "--out",
            str(args.out),
            "--top-k",
            str(args.top_k),
            "--prior-strength",
            str(args.prior_strength),
        ]
        if args.max_bundles is not None:
            sub_argv += ["--max-bundles", str(args.max_bundles)]
        return meta_ranges.main(sub_argv)

    if cmd == "card-facts":
        sub_argv = [
            "--out",
            str(args.out),
            "--wanted-limit",
            str(args.wanted_limit),
            "--batch-size",
            str(args.batch_size),
            "--poll-interval",
            str(args.poll_interval),
            "--max-gpu-util",
            str(args.max_gpu_util),
        ]
        if args.server:
            sub_argv += ["--server", str(args.server)]
        if args.admin_key:
            sub_argv += ["--admin-key", str(args.admin_key)]
        if args.off_peak_hours:
            sub_argv += ["--off-peak-hours", str(args.off_peak_hours)]
        if args.state_file:
            sub_argv += ["--state-file", str(args.state_file)]
        if args.dry_run:
            sub_argv.append("--dry-run")
        if args.once:
            sub_argv.append("--once")
        return card_facts_daemon.main(sub_argv)

    if cmd == "label":
        sub_argv = [
            "--candidates",
            str(args.candidates),
            "--out",
            str(args.out),
            "--base-url",
            str(args.base_url),
            "--model",
            str(args.model),
            "--reasoning-effort",
            str(args.reasoning_effort),
            "--samples",
            str(args.samples),
            "--consensus-ratio",
            str(args.consensus_ratio),
        ]
        if args.api_key:
            sub_argv += ["--api-key", str(args.api_key)]
        if args.max_cases is not None:
            sub_argv += ["--max-cases", str(args.max_cases)]
        if args.dry_run:
            sub_argv.append("--dry-run")
        return hindsight_labeler.main(sub_argv)

    if cmd == "train-value":
        sub_argv = [
            "--bundles",
            str(args.bundles),
            "--out",
            str(args.out),
            "--td-lambda",
            str(args.td_lambda),
            "--gamma",
            str(args.gamma),
            "--folds",
            str(args.folds),
            "--trees",
            str(args.trees),
            "--max-depth",
            str(args.max_depth),
            "--seed",
            str(args.seed),
        ]
        if args.max_bundles is not None:
            sub_argv += ["--max-bundles", str(args.max_bundles)]
        return value_model.main(sub_argv)

    if cmd == "gate":
        sub_argv = ["--candidate", str(args.candidate), "--champion", str(args.champion)]
        if args.thresholds:
            sub_argv += ["--thresholds", str(args.thresholds)]
        if args.out:
            sub_argv += ["--out", str(args.out)]
        return canary_gate.main(sub_argv)

    if cmd == "run-cycle":
        summary = run_cycle(
            bundles_dir=args.bundles,
            out_dir=args.out_dir,
            max_bundles=args.max_bundles,
            min_deck_matches=args.min_deck_matches,
            min_bucket_samples=args.min_bucket_samples,
            td_lambda=args.td_lambda,
            folds=args.folds,
            trees=args.trees,
            delta_v_threshold=args.delta_v_threshold,
            dry_run_label=args.dry_run_label or (not args.teacher_url),
            teacher_url=args.teacher_url,
            teacher_model=args.teacher_model,
            teacher_api_key=args.teacher_api_key,
            label_samples=args.label_samples,
            max_label_cases=args.max_label_cases,
            card_facts_server=args.card_facts_server,
            card_facts_admin_key=args.card_facts_admin_key,
            card_facts_dry_run=not args.card_facts_live,
            candidate_metrics_path=args.candidate_metrics,
            champion_metrics_path=args.champion_metrics,
            skip_train_value=args.skip_train_value,
            existing_value_model=args.value_model,
        )
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0

    parser.error(f"Unknown command: {cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
