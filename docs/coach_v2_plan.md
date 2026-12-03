# `coach-v2` Training & Promotion Plan

This runbook records the post-December-2026 flywheel plan for training and qualifying **`coach-v2`** (custom LoRA over `Gemma-4-31B-IT`) without repeating the two failure modes observed earlier: (1) noisy pre-cutover training data from the strategic-thinking blackout, and (2) distilling from a weak teacher.

---

## 1. Prerequisites Before Starting `coach-v2`

Wait **2–3 days** after shipping the Dual-`31B` MTP + Strategic Isolation + Flywheel Runtime batch (`v4.0.243+`), then verify all four gates before labeling:

1. **Clean post-cutover match bundles:** At least **300–500 new match bundles** recorded *after* GPU 0 (`current-tactical`, routine thinking OFF + pivotal thinking ON capped at `64–256` tok) / GPU 1 (`current-strategic`, `GamePlan` thinking ON capped at `1,024` tok via native vLLM `thinking_token_budget`) isolation and client `GamePlan` preemption fixes shipped. Filter strictly by bundle timestamp / client version so pre-cutover blackout games are excluded.
2. **Strategic & pivotal thinking verified healthy in live traces:** `background.game_plan` completion rate `>= 90%` with thinking ON (`<= 1,024` reasoning tokens, `0%` truncation) on GPU 1, pivotal `decision.*` honoring `64–256`-token bounded thinking on GPU 0, and `decision.*` tactical error rate `< 0.5%`. **Never disable thinking on strategic or pivotal calls** — use native `thinking_token_budget` to bound latency.
3. **Frozen eval holdout integrity (`600` cases):** Confirm `b3_holdout_ids.json` contains **all `600` frozen eval `case_id`s** (`B3` 200 + `B3-v2` 200 + `B3-v3` 200, plus `S1` and `A1`). **Never train or distill on any case or match in the frozen holdout suites.**
4. **Nightly flywheel artifacts healthy:** Confirm `value_model_v1.json`, `meta_ranges_v1.json`, and `empirical_studies_v1.json` are regenerating and publishing cleanly via `/v1/flywheel/bundle`, and `CardFacts` backlog drain is advancing cleanly.

---

## 2. Dataset & Frontier-Teacher Labeling Rules

Why `coach-v1` underperformed on `B3-v2` (`74.0%` vs `77.5%` base `Gemma-4-31B`): it was distilled from a local teacher that scored `~48%` on `B3-v2`. For `coach-v2`:

- **Teacher requirement:** Use a frontier reasoning teacher verified **`>= 95%` on `B3-v3`** (not a weaker local model).
- **Candidate strata (target `800–1,200` high-leverage spots, excluding all 600 holdout IDs):**
  - `close_combat_loss` (~35%): close games lost within 1–2 turns where combat/attack/block sequencing swung the outcome.
  - `outcome_cliff` (~25%): single decisions with large `V(s)` win-probability drops.
  - `board_contradiction` (~20%): model picks that diverged from `board_assessment` / line-search survival or lethal facts.
  - `mulligan_disagreement` (~20%): 2-land / on-draw / bottoming decisions where fleet mulligan EV and player choice diverged.
- **Anti-MageZero distillation guards (keep enabled):**
  - Keep strict JSON schema + legal-action-only targets (every labeled action must be legal in the recorded `pending_decision`).
  - Include both `thinking=OFF` tactical examples (fast JSON, zero reasoning tokens) and `thinking=ON` strategic `GamePlan` / `S1` examples (concise `<1,200`-token reasoning + valid JSON), tagged cleanly by call class so LoRA strengthens both lanes without bloating tactical latency.
  - Mix in `15–20%` verified-correct anchor examples from winning games so the LoRA does not drift or over-correct on routine plays.

---

## 3. Qualification & Promotion Gates (Must Pass All)

Evaluate `coach-v2` against the **same** frozen suites (`B3`, `B3-v2`, `B3-v3`, `S1`, `A1`) compared head-to-head against base `nvidia/Gemma-4-31B-IT-NVFP4` + `google/gemma-4-31B-it-assistant` MTP:

| Gate | Requirement vs Base `Gemma-4-31B-IT` + MTP |
| --- | --- |
| **`B3-v3` (200 hard cases, XHigh-audited)** | **Strictly higher** (`>= +3.0 pp` target, zero regression on legality) |
| **`B3` + `B3-v2` (400 legacy cases)** | Non-regression (`>= base - 0.5 pp`) |
| **`S1` Strategic `GamePlan` (30 cases, thinking ON)** | `>= base` rubric score and `>= 98%` valid JSON without truncation |
| **`A1` Agentic tool/guard compliance (16 cases)** | `100%` legal / no regression |
| **MTP compatibility & speed** | Verify LoRA works cleanly with `google/gemma-4-31B-it-assistant` MTP on Blackwell without acceptance-rate collapse (`avg tokens/step >= 3.0`) and `p95` tactical latency `<= 5.0s` |
| **Canary rollout** | Shadow / single-GPU canary for 24h (`0%` error spike, `>= base` live customer win rate) before promoting across both GPUs |

---

## 4. What to Check in 3 Days (Quick Checklist)

1. Pull post-`v4.0.243` customer match telemetry: overall win rate, Play vs Draw win rate, Mono-Red Burn win rate, `GamePlan` completion rate, and `guard` intervention rate.
2. Confirm `CardFacts` `ok` count growth and check `/v1/flywheel/bundle` freshness (`value_model_v1`, `meta_ranges_v1`, `empirical_studies_v1`).
3. Verify `>= 300` clean post-cutover bundles exist and `b3_holdout_ids.json` still has `600` excluded IDs.
4. Run frontier-teacher hindsight labeling (`--exclude-holdout`), inspect a 25-sample audit of generated labels, then launch LoRA training and full `B3` / `B3-v2` / `B3-v3` / `S1` / `A1` qualification.
