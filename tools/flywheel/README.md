# MTGA Coach Autonomous Self-Improvement Flywheel (`tools/flywheel/`)

A Tesla-style closed-loop data, knowledge, valuation, labeling, and canary-gating flywheel operating directly on MTGA Coach's uploaded `match_bundles`, `card_facts_wanted`, `/v1/deck-studies`, and `tools/decision_benchmark.py`.

---

## Architecture Overview

| Loop / Stage | Module | Inputs | Outputs | Latency / Runtime |
|---|---|---|---|---|
| **Loop 1a** | `empirical_studies.py` | Fleet `match_bundles` | `empirical_studies_v1.json` + `/v1/deck-studies` addenda (Wilson 95% CI + min-sample guards) | Batch (offline) |
| **Loop 1b** | `meta_ranges.py` | Fleet `match_bundles` | `meta_ranges_v1.json` (Beta-Binomial opponent threat lookup for `AdversarialPosture`) | **0ms O(1)** runtime lookup |
| **Loop 1c** | `card_facts_daemon.py` | `/v1/card-facts/admin/wanted` | F1-validated CardFacts upserted to `/v1/card-facts/admin/upsert` | Off-peak / GPU-throttled |
| **Loop 2a** | `harvester.py` | Incremental `match_bundles` + optional `V(s)` | Strictly PII-scrubbed, deduplicated `candidates.jsonl` + SQLite/JSON watermark | Streaming / incremental |
| **Loop 2b** | `hindsight_labeler.py` | `candidates.jsonl` + teacher backend | `b3_auto_labels.json` (`B3-Auto`, compatible with `decision_benchmark.py --labels`) | Offline batch |
| **Stage 3A** | `value_model.py` | Fleet `match_bundles` | Standalone `value_model_v1.json` (`V(s)` + `V_mull`, GroupKFold zero-leakage, TD(λ)) | **<1ms** pure-Python inference |
| **Loop 4** | `canary_gate.py` | Candidate vs Champion metrics JSON | `PROMOTE` / `HOLD_NEED_MORE_GAMES` / `ROLLBACK` + statistical power report | Instant |
| **Orchestrator** | `pipeline.py` | All of the above | Unified CLI + `run-cycle` summary | Cron / systemd timer |

---

## Privacy & Safety Guarantees

1. **Fail-Closed PII Scrubbing**: Every exported artifact (`candidates.jsonl`, `empirical_studies_v1.json`, `meta_ranges_v1.json`, `b3_auto_labels.json`) strips all private/customer keys (`match_id`, `arena_match_id`, `install_id`, `account_id`, `email`, `player_name`, `opponent_name`, `license_key`, `replay_path`, etc.), redacts discovered player identities/emails/home paths, and passes `assert_no_pii()` before writing.
2. **Zero-Leakage GroupKFold CV**: `value_model.py` splits strictly by `match_id` and fits TD(λ) bootstrap models strictly inside each training fold before scoring validation folds or fitting Platt calibration.
3. **Min-Sample & Wilson CI Guards**: `empirical_studies.py` suppresses noisy small-sample deck addenda (`< min_deck_matches`) and omits any opening-hand/turn/matchup bucket below `min_bucket_samples`.
4. **Symbolic Legality & Self-Harm Verification**: `hindsight_labeler.py` verifies every teacher-proposed selection against `pending_decision` option legality and rejects hostile removal targeting the hero's own permanents when legal opponent targets exist.
5. **Fail-Fast Rollback Gate**: `canary_gate.py` returns exit code `0` (`PROMOTE`), `10` (`HOLD_NEED_MORE_GAMES`), or `20` (`ROLLBACK`).

---

## Quickstart CLI Commands

Run from the repository root with `PYTHONPATH=src:.`:

```bash
PY="$HOME/Library/Application Support/MTGA Coach Dev/venv/bin/python"

# 1. Train Stage 3A Fleet V(s) & Mulligan EV model
PYTHONPATH=src:. "$PY" -m tools.flywheel.pipeline train-value \
  --bundles ~/.arenamcp/match_bundles \
  --out /var/lib/mtgacoach/flywheel/value_model_v1.json

# 2. Build Loop 1 Empirical Deck Studies & Bayesian Meta Ranges
PYTHONPATH=src:. "$PY" -m tools.flywheel.pipeline empirical \
  --bundles ~/.arenamcp/match_bundles \
  --out /var/lib/mtgacoach/flywheel/empirical_studies_v1.json

PYTHONPATH=src:. "$PY" -m tools.flywheel.pipeline meta \
  --bundles ~/.arenamcp/match_bundles \
  --out /var/lib/mtgacoach/flywheel/meta_ranges_v1.json

# 3. Incrementally harvest Shadow Mode triggers (with Delta-V + SQLite watermark)
PYTHONPATH=src:. "$PY" -m tools.flywheel.pipeline harvest \
  --bundles ~/.arenamcp/match_bundles \
  --value-model /var/lib/mtgacoach/flywheel/value_model_v1.json \
  --watermark /var/lib/mtgacoach/flywheel/watermark.sqlite \
  --out /var/lib/mtgacoach/flywheel/candidates.jsonl \
  --benchmark-cases-out /var/lib/mtgacoach/flywheel/benchmark_cases.json

# 4. Offline Hindsight Auto-Labeler (B3-Auto)
PYTHONPATH=src:. "$PY" -m tools.flywheel.pipeline label \
  --candidates /var/lib/mtgacoach/flywheel/candidates.jsonl \
  --out /var/lib/mtgacoach/flywheel/b3_auto_labels.json \
  --base-url http://127.0.0.1:8000/v1 \
  --model teacher-high \
  --samples 3

# 5. Replay B3-Auto directly with tools/decision_benchmark.py
PYTHONPATH=src:. "$PY" tools/decision_benchmark.py \
  --cases-file /var/lib/mtgacoach/flywheel/benchmark_cases.json \
  --labels /var/lib/mtgacoach/flywheel/b3_auto_labels.json \
  --backend proxy --model current

# 6. Automated CardFacts compiler daemon (dry-run or live off-peak)
PYTHONPATH=src:. "$PY" -m tools.flywheel.pipeline card-facts \
  --server https://mtgacoach.com \
  --off-peak-hours 03:00-11:00 \
  --max-gpu-util 70 \
  --wanted-limit 200 \
  --once --dry-run

# 7. Loop 4 Canary Gate verdict (exit codes: 0=PROMOTE, 10=HOLD, 20=ROLLBACK)
PYTHONPATH=src:. "$PY" -m tools.flywheel.pipeline gate \
  --candidate /var/lib/mtgacoach/flywheel/candidate_metrics.json \
  --champion /var/lib/mtgacoach/flywheel/champion_metrics.json \
  --out /var/lib/mtgacoach/flywheel/canary_verdict.json

# Or run the full cycle in one shot:
PYTHONPATH=src:. "$PY" -m tools.flywheel.pipeline run-cycle \
  --bundles ~/.arenamcp/match_bundles \
  --out-dir /var/lib/mtgacoach/flywheel \
  --dry-run-label
```

---

## Production Scheduling on the GPU Host

### Option A: `systemd` Services & Timers

#### 1. Hourly Shadow-Mode Harvester + Meta/Empirical Refresh (`/etc/systemd/system/mtgacoach-flywheel-cycle.service`)
```ini
[Unit]
Description=MTGA Coach Autonomous Flywheel Cycle (Harvest, Empirical, Meta, V(s))
After=network-online.target

[Service]
Type=oneshot
User=mtgacoach
WorkingDirectory=/opt/mtgacoach
Environment=PYTHONPATH=/opt/mtgacoach/src:/opt/mtgacoach
EnvironmentFile=-/etc/mtgacoach/flywheel.env
ExecStart=/opt/mtgacoach/.venv/bin/python -m tools.flywheel.pipeline run-cycle \
  --bundles /var/lib/mtgacoach/match_bundles \
  --out-dir /var/lib/mtgacoach/flywheel \
  --teacher-url http://127.0.0.1:4000/v1 \
  --teacher-model qwen3-teacher-high \
  --label-samples 3 \
  --max-label-cases 100
Nice=10
```

`/etc/systemd/system/mtgacoach-flywheel-cycle.timer`:
```ini
[Unit]
Description=Run MTGA Coach Flywheel Cycle every 6 hours

[Timer]
OnCalendar=00/6:15:00
RandomizedDelaySec=300
Persistent=true

[Install]
WantedBy=timers.target
```

#### 2. Off-Peak Demand-Prioritized CardFacts Daemon (`/etc/systemd/system/mtgacoach-cardfacts-daemon.service`)
```ini
[Unit]
Description=MTGA Coach Automated CardFacts Compiler Daemon (Off-Peak GPU Throttled)
After=network-online.target

[Service]
Type=oneshot
User=mtgacoach
WorkingDirectory=/opt/mtgacoach
Environment=PYTHONPATH=/opt/mtgacoach/src:/opt/mtgacoach
EnvironmentFile=/etc/mtgacoach/flywheel.env
ExecStart=/opt/mtgacoach/.venv/bin/python -m tools.flywheel.pipeline card-facts \
  --server https://mtgacoach.com \
  --off-peak-hours 03:00-11:00 \
  --max-gpu-util 65 \
  --wanted-limit 250 \
  --batch-size 50 \
  --state-file /var/lib/mtgacoach/flywheel/card_facts_state.json \
  --once
Nice=15
```

`/etc/systemd/system/mtgacoach-cardfacts-daemon.timer`:
```ini
[Unit]
Description=Run MTGA Coach CardFacts Daemon hourly during off-peak UTC hours

[Timer]
OnCalendar=*-*-* 03..10:30:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
```

Enable both timers:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now mtgacoach-flywheel-cycle.timer mtgacoach-cardfacts-daemon.timer
```

### Option B: `crontab` Equivalent
```cron
# Every 6 hours: harvest triggers, retrain V(s), refresh empirical studies & meta ranges
15 */6 * * * cd /opt/mtgacoach && PYTHONPATH=src:. /opt/mtgacoach/.venv/bin/python -m tools.flywheel.pipeline run-cycle --bundles /var/lib/mtgacoach/match_bundles --out-dir /var/lib/mtgacoach/flywheel --dry-run-label >> /var/log/mtgacoach-flywheel.log 2>&1

# Off-peak UTC (03:00-10:00): compile top card_facts_wanted with GPU throttling
30 3-10 * * * cd /opt/mtgacoach && . /etc/mtgacoach/flywheel.env && PYTHONPATH=src:. /opt/mtgacoach/.venv/bin/python -m tools.flywheel.pipeline card-facts --server https://mtgacoach.com --off-peak-hours 03:00-11:00 --max-gpu-util 65 --wanted-limit 250 --once >> /var/log/mtgacoach-cardfacts.log 2>&1
```
