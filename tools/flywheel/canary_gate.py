"""Loop 4: Automated Shadow / Canary Promotion & Rollback Gate.

Evaluates a candidate release/model/prompt arm against the current champion
across offline benchmarks and live fleet telemetry:

- ``b3_auto_blunder_rate`` (auto-labeled hard cases)
- ``b3_v2_blunder_rate`` (gold curated hard cases)
- ``fleet_clean_wr`` (wins/losses with Wilson 95% CI, two-proportion Z-test,
  and statistical power estimation)
- ``mean_delta_v`` (Stage 3A value-model trajectory quality)
- ``p95_latency_ms`` (clock safety & responsiveness)
- ``fallback_timeout_rate`` (infra fallbacks / timeouts / hop-limits)
- ``contradictions_rate`` (board contradictions / set-asides / rejected plans)

Outputs a machine-actionable verdict: ``PROMOTE``, ``HOLD_NEED_MORE_GAMES``,
or ``ROLLBACK`` with explicit reasons, per-metric check results, and power
estimates.
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tools.flywheel._common import (
    achieved_power,
    required_sample_size_per_arm,
    two_proportion_z_test,
    wilson_interval,
)

VERDICT_PROMOTE = "PROMOTE"
VERDICT_HOLD = "HOLD_NEED_MORE_GAMES"
VERDICT_ROLLBACK = "ROLLBACK"


@dataclass(frozen=True)
class ArmMetrics:
    """Aggregated offline + live fleet telemetry for one model/config arm."""

    name: str
    wins: int
    losses: int
    b3_auto_blunder_rate: float | None = None
    b3_v2_blunder_rate: float | None = None
    mean_delta_v: float | None = None
    p95_latency_ms: float | None = None
    fallback_timeout_rate: float | None = None
    contradictions_rate: float | None = None

    @property
    def decided_games(self) -> int:
        return max(0, int(self.wins)) + max(0, int(self.losses))

    @property
    def win_rate(self) -> float | None:
        n = self.decided_games
        return (max(0, int(self.wins)) / n) if n > 0 else None

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, default_name: str = "arm") -> ArmMetrics:
        return cls(
            name=str(data.get("name") or default_name),
            wins=int(data.get("wins", 0)),
            losses=int(data.get("losses", 0)),
            b3_auto_blunder_rate=_opt_float(data.get("b3_auto_blunder_rate")),
            b3_v2_blunder_rate=_opt_float(data.get("b3_v2_blunder_rate")),
            mean_delta_v=_opt_float(data.get("mean_delta_v")),
            p95_latency_ms=_opt_float(data.get("p95_latency_ms")),
            fallback_timeout_rate=_opt_float(data.get("fallback_timeout_rate")),
            contradictions_rate=_opt_float(data.get("contradictions_rate")),
        )


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    return float(val)


@dataclass(frozen=True)
class GateThresholds:
    """Safety caps, regression margins, and statistical power settings."""

    # Offline benchmark blunder ceilings & allowed regression vs champion
    max_b3_v2_blunder_rate: float = 0.05
    max_b3_auto_blunder_rate: float = 0.08
    max_blunder_regression: float = 0.015

    # Fleet clean WR requirements
    min_canary_games: int = 100
    min_rollback_games: int = 30
    min_target_win_rate: float = 0.50
    max_wr_regression_pp: float = 0.025  # 2.5 percentage points non-inferiority margin
    min_promote_wr_delta: float = 0.0  # candidate must be >= champion (or non-inferior within CI)
    require_wilson_low_above: float = 0.48
    mde_for_power_calc: float = 0.04  # 4 pp minimum detectable effect for sample size planning
    target_power: float = 0.80
    alpha: float = 0.05

    # Value model Delta-V safety
    max_delta_v_drop: float = 0.03  # candidate mean_delta_v cannot drop > 0.03 below champion

    # Latency & operational stability ceilings
    max_p95_latency_ms: float = 4500.0
    max_latency_regression_ratio: float = 1.25
    max_fallback_timeout_rate: float = 0.05
    max_fallback_regression: float = 0.02
    max_contradictions_rate: float = 0.04
    max_contradictions_regression: float = 0.015


def evaluate_canary_gate(
    candidate: ArmMetrics,
    champion: ArmMetrics,
    thresholds: GateThresholds | None = None,
) -> dict[str, Any]:
    """Evaluate *candidate* vs *champion* and return a machine-actionable gate verdict."""
    th = thresholds or GateThresholds()
    rollback_triggers: list[str] = []
    hold_reasons: list[str] = []
    checks: dict[str, dict[str, Any]] = {}

    # 1. B3-v2 blunder rate check
    if candidate.b3_v2_blunder_rate is not None:
        cap_ok = candidate.b3_v2_blunder_rate <= th.max_b3_v2_blunder_rate
        reg_ok = True
        delta_v2 = None
        if champion.b3_v2_blunder_rate is not None:
            delta_v2 = candidate.b3_v2_blunder_rate - champion.b3_v2_blunder_rate
            reg_ok = delta_v2 <= th.max_blunder_regression
        checks["b3_v2_blunder_rate"] = {
            "candidate": candidate.b3_v2_blunder_rate,
            "champion": champion.b3_v2_blunder_rate,
            "delta": round(delta_v2, 5) if delta_v2 is not None else None,
            "cap": th.max_b3_v2_blunder_rate,
            "passed": cap_ok and reg_ok,
        }
        if not cap_ok:
            rollback_triggers.append(
                f"b3_v2_blunder_rate {candidate.b3_v2_blunder_rate:.4f} > cap {th.max_b3_v2_blunder_rate:.4f}"
            )
        if not reg_ok and delta_v2 is not None:
            rollback_triggers.append(
                f"b3_v2_blunder_rate regressed by +{delta_v2:.4f} vs champion (> +{th.max_blunder_regression:.4f})"
            )
    else:
        checks["b3_v2_blunder_rate"] = {
            "candidate": None,
            "champion": champion.b3_v2_blunder_rate,
            "passed": None,
        }

    # 2. B3-Auto blunder rate check
    if candidate.b3_auto_blunder_rate is not None:
        cap_ok = candidate.b3_auto_blunder_rate <= th.max_b3_auto_blunder_rate
        reg_ok = True
        delta_auto = None
        if champion.b3_auto_blunder_rate is not None:
            delta_auto = candidate.b3_auto_blunder_rate - champion.b3_auto_blunder_rate
            reg_ok = delta_auto <= th.max_blunder_regression
        checks["b3_auto_blunder_rate"] = {
            "candidate": candidate.b3_auto_blunder_rate,
            "champion": champion.b3_auto_blunder_rate,
            "delta": round(delta_auto, 5) if delta_auto is not None else None,
            "cap": th.max_b3_auto_blunder_rate,
            "passed": cap_ok and reg_ok,
        }
        if not cap_ok:
            rollback_triggers.append(
                f"b3_auto_blunder_rate {candidate.b3_auto_blunder_rate:.4f} > cap {th.max_b3_auto_blunder_rate:.4f}"
            )
        if not reg_ok and delta_auto is not None:
            rollback_triggers.append(
                f"b3_auto_blunder_rate regressed by +{delta_auto:.4f} vs champion (> +{th.max_blunder_regression:.4f})"
            )
    else:
        checks["b3_auto_blunder_rate"] = {
            "candidate": None,
            "champion": champion.b3_auto_blunder_rate,
            "passed": None,
        }

    # 3. Mean Delta-V check
    if candidate.mean_delta_v is not None and champion.mean_delta_v is not None:
        dv_diff = candidate.mean_delta_v - champion.mean_delta_v
        dv_ok = dv_diff >= -th.max_delta_v_drop
        checks["mean_delta_v"] = {
            "candidate": candidate.mean_delta_v,
            "champion": champion.mean_delta_v,
            "delta": round(dv_diff, 5),
            "min_allowed_delta": -th.max_delta_v_drop,
            "passed": dv_ok,
        }
        if not dv_ok:
            rollback_triggers.append(
                f"mean_delta_v dropped by {dv_diff:+.4f} vs champion (limit -{th.max_delta_v_drop:.4f})"
            )
    else:
        checks["mean_delta_v"] = {
            "candidate": candidate.mean_delta_v,
            "champion": champion.mean_delta_v,
            "passed": None,
        }

    # 4. p95 latency check
    if candidate.p95_latency_ms is not None:
        cap_ok = candidate.p95_latency_ms <= th.max_p95_latency_ms
        ratio = None
        ratio_ok = True
        if champion.p95_latency_ms is not None and champion.p95_latency_ms > 0:
            ratio = candidate.p95_latency_ms / champion.p95_latency_ms
            ratio_ok = ratio <= th.max_latency_regression_ratio
        checks["p95_latency_ms"] = {
            "candidate": candidate.p95_latency_ms,
            "champion": champion.p95_latency_ms,
            "ratio": round(ratio, 4) if ratio is not None else None,
            "cap": th.max_p95_latency_ms,
            "passed": cap_ok and ratio_ok,
        }
        if not cap_ok:
            rollback_triggers.append(
                f"p95_latency_ms {candidate.p95_latency_ms:.1f}ms > cap {th.max_p95_latency_ms:.1f}ms"
            )
        if not ratio_ok and ratio is not None:
            rollback_triggers.append(
                f"p95_latency_ms regressed {ratio:.2f}x vs champion (> {th.max_latency_regression_ratio:.2f}x)"
            )
    else:
        checks["p95_latency_ms"] = {"candidate": None, "champion": champion.p95_latency_ms, "passed": None}

    # 5. Fallback / timeout rate check
    if candidate.fallback_timeout_rate is not None:
        cap_ok = candidate.fallback_timeout_rate <= th.max_fallback_timeout_rate
        delta_fb = None
        reg_ok = True
        if champion.fallback_timeout_rate is not None:
            delta_fb = candidate.fallback_timeout_rate - champion.fallback_timeout_rate
            reg_ok = delta_fb <= th.max_fallback_regression
        checks["fallback_timeout_rate"] = {
            "candidate": candidate.fallback_timeout_rate,
            "champion": champion.fallback_timeout_rate,
            "delta": round(delta_fb, 5) if delta_fb is not None else None,
            "cap": th.max_fallback_timeout_rate,
            "passed": cap_ok and reg_ok,
        }
        if not cap_ok:
            rollback_triggers.append(
                f"fallback_timeout_rate {candidate.fallback_timeout_rate:.4f} > cap {th.max_fallback_timeout_rate:.4f}"
            )
        if not reg_ok and delta_fb is not None:
            rollback_triggers.append(
                f"fallback_timeout_rate regressed +{delta_fb:.4f} vs champion (> +{th.max_fallback_regression:.4f})"
            )
    else:
        checks["fallback_timeout_rate"] = {
            "candidate": None,
            "champion": champion.fallback_timeout_rate,
            "passed": None,
        }

    # 6. Contradictions rate check
    if candidate.contradictions_rate is not None:
        cap_ok = candidate.contradictions_rate <= th.max_contradictions_rate
        delta_ct = None
        reg_ok = True
        if champion.contradictions_rate is not None:
            delta_ct = candidate.contradictions_rate - champion.contradictions_rate
            reg_ok = delta_ct <= th.max_contradictions_regression
        checks["contradictions_rate"] = {
            "candidate": candidate.contradictions_rate,
            "champion": champion.contradictions_rate,
            "delta": round(delta_ct, 5) if delta_ct is not None else None,
            "cap": th.max_contradictions_rate,
            "passed": cap_ok and reg_ok,
        }
        if not cap_ok:
            rollback_triggers.append(
                f"contradictions_rate {candidate.contradictions_rate:.4f} > cap {th.max_contradictions_rate:.4f}"
            )
        if not reg_ok and delta_ct is not None:
            rollback_triggers.append(
                f"contradictions_rate regressed +{delta_ct:.4f} vs champion (> +{th.max_contradictions_regression:.4f})"
            )
    else:
        checks["contradictions_rate"] = {
            "candidate": None,
            "champion": champion.contradictions_rate,
            "passed": None,
        }

    # 7. Fleet clean win rate + Wilson 95% CI + Two-proportion Z-test + Power
    cand_n = candidate.decided_games
    champ_n = champion.decided_games
    cand_wr = candidate.win_rate
    champ_wr = champion.win_rate
    cand_lo, cand_hi = wilson_interval(candidate.wins, cand_n)
    champ_lo, champ_hi = wilson_interval(champion.wins, champ_n)
    z_stat, p_val = two_proportion_z_test(candidate.wins, cand_n, champion.wins, champ_n)
    wr_delta = (cand_wr - champ_wr) if (cand_wr is not None and champ_wr is not None) else None

    baseline_p = champ_wr if champ_wr is not None else th.min_target_win_rate
    req_n_mde = required_sample_size_per_arm(
        baseline_p,
        min(0.99, baseline_p + th.mde_for_power_calc),
        alpha=th.alpha,
        power=th.target_power,
    )
    pwr_at_mde = (
        achieved_power(
            baseline_p,
            min(0.99, baseline_p + th.mde_for_power_calc),
            max(1, champ_n),
            max(1, cand_n),
            alpha=th.alpha,
        )
        if cand_n > 0 and champ_n > 0
        else 0.0
    )
    pwr_observed = (
        achieved_power(champ_wr, cand_wr, champ_n, cand_n, alpha=th.alpha)
        if (cand_wr is not None and champ_wr is not None and cand_n > 0 and champ_n > 0)
        else 0.0
    )

    # Check statistically significant WR regression -> ROLLBACK
    wr_rollback = False
    if cand_n >= th.min_rollback_games and cand_wr is not None:
        if champ_n >= th.min_rollback_games and champ_wr is not None:
            if (cand_hi < champ_lo) or (z_stat <= -1.96 and (cand_wr - champ_wr) < -th.max_wr_regression_pp):
                wr_rollback = True
                rollback_triggers.append(
                    f"fleet WR statistically worse than champion: {100.0 * cand_wr:.1f}% "
                    f"(95% CI [{100.0 * cand_lo:.1f}%, {100.0 * cand_hi:.1f}%]) vs "
                    f"{100.0 * champ_wr:.1f}% (z={z_stat:.2f}, p={p_val:.4f})"
                )
        elif cand_hi < th.require_wilson_low_above:
            wr_rollback = True
            rollback_triggers.append(
                f"fleet WR 95% upper bound {100.0 * cand_hi:.1f}% < floor {100.0 * th.require_wilson_low_above:.1f}%"
            )

    # Check promotion readiness -> HOLD if insufficient sample or inconclusive WR
    if not wr_rollback:
        if cand_n < th.min_canary_games:
            hold_reasons.append(
                f"insufficient canary games: {cand_n} < min_canary_games={th.min_canary_games} "
                f"(need {th.min_canary_games - cand_n} more)"
            )
        elif cand_wr is not None:
            if cand_wr < th.min_target_win_rate:
                hold_reasons.append(
                    f"candidate WR {100.0 * cand_wr:.1f}% < target {100.0 * th.min_target_win_rate:.1f}%"
                )
            if cand_lo < th.require_wilson_low_above:
                hold_reasons.append(
                    f"candidate Wilson 95% lower bound {100.0 * cand_lo:.1f}% < floor "
                    f"{100.0 * th.require_wilson_low_above:.1f}% (need more games or stronger WR)"
                )
            if champ_wr is not None and (cand_wr - champ_wr) < th.min_promote_wr_delta:
                hold_reasons.append(
                    f"candidate WR delta {100.0 * (cand_wr - champ_wr):+.1f}pp < required "
                    f"{100.0 * th.min_promote_wr_delta:+.1f}pp vs champion"
                )

    checks["fleet_clean_wr"] = {
        "candidate_wins": candidate.wins,
        "candidate_losses": candidate.losses,
        "candidate_games": cand_n,
        "candidate_wr": round(cand_wr, 4) if cand_wr is not None else None,
        "candidate_wilson_95": [round(cand_lo, 4), round(cand_hi, 4)],
        "champion_wins": champion.wins,
        "champion_losses": champion.losses,
        "champion_games": champ_n,
        "champion_wr": round(champ_wr, 4) if champ_wr is not None else None,
        "champion_wilson_95": [round(champ_lo, 4), round(champ_hi, 4)],
        "wr_delta_pp": round(100.0 * wr_delta, 2) if wr_delta is not None else None,
        "z_stat": round(z_stat, 4),
        "p_value": round(p_val, 5),
        "passed": (not wr_rollback) and (len(hold_reasons) == 0),
    }

    if rollback_triggers:
        verdict = VERDICT_ROLLBACK
        reasons = list(rollback_triggers)
    elif hold_reasons:
        verdict = VERDICT_HOLD
        reasons = list(hold_reasons)
    else:
        verdict = VERDICT_PROMOTE
        reasons = [
            f"All offline, safety, and fleet WR gates passed "
            f"({candidate.wins}W-{candidate.losses}L = {100.0 * (cand_wr or 0.0):.1f}%, "
            f"Wilson 95% [{100.0 * cand_lo:.1f}%, {100.0 * cand_hi:.1f}%])."
        ]

    return {
        "schema_version": 1,
        "evaluated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "verdict": verdict,
        "candidate_name": candidate.name,
        "champion_name": champion.name,
        "reasons": reasons,
        "rollback_triggers": rollback_triggers,
        "hold_reasons": hold_reasons,
        "checks": checks,
        "power_analysis": {
            "alpha": th.alpha,
            "target_power": th.target_power,
            "mde_pp": round(100.0 * th.mde_for_power_calc, 2),
            "required_games_per_arm_for_mde": req_n_mde,
            "additional_canary_games_for_mde_power": max(0, req_n_mde - cand_n),
            "additional_canary_games_to_min_gate": max(0, th.min_canary_games - cand_n),
            "achieved_power_at_mde": round(pwr_at_mde, 4),
            "achieved_power_at_observed_delta": round(pwr_observed, 4),
        },
        "thresholds": asdict(th),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Loop 4 Shadow/Canary Promotion & Rollback Gate.")
    parser.add_argument("--candidate", type=Path, required=True, help="Candidate arm metrics JSON file")
    parser.add_argument("--champion", type=Path, required=True, help="Champion arm metrics JSON file")
    parser.add_argument(
        "--thresholds", type=Path, default=None, help="Optional GateThresholds JSON overrides"
    )
    parser.add_argument("--out", type=Path, default=None, help="Optional verdict JSON output path")
    args = parser.parse_args(argv)

    cand = ArmMetrics.from_dict(
        json.loads(args.candidate.read_text(encoding="utf-8")), default_name="candidate"
    )
    champ = ArmMetrics.from_dict(
        json.loads(args.champion.read_text(encoding="utf-8")), default_name="champion"
    )
    th = (
        GateThresholds(**json.loads(args.thresholds.read_text(encoding="utf-8")))
        if args.thresholds is not None
        else GateThresholds()
    )
    verdict = evaluate_canary_gate(cand, champ, th)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(verdict, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(verdict, indent=2, sort_keys=True))
    # Exit code convention: 0=PROMOTE, 10=HOLD_NEED_MORE_GAMES, 20=ROLLBACK
    if verdict["verdict"] == VERDICT_PROMOTE:
        return 0
    if verdict["verdict"] == VERDICT_HOLD:
        return 10
    return 20


if __name__ == "__main__":
    raise SystemExit(main())
