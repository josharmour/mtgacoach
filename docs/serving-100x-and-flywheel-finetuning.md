# 100× Concurrency Dual-RTX-PRO-6000 Serving Stack & Anti-MageZero Stage 3B LoRA Flywheel

> **Status:** Architecture, tooling, and staging configs ready for offline validation.
> **Live impact:** Zero — live `glm53-flash-2x-rtxpro6000` and `gateway/config.yaml` are untouched. No customer traffic moves until every Phase 2 benchmark and 100-player concurrency gate passes.

---

## 1. The Serving Bottleneck: Why `GLM-5.3-Flash` Starves Dual RTX PRO 6000 GPUs

### Available Hardware
- **`blackwell` (`10.0.0.10`)**: **2 × NVIDIA RTX PRO 6000 96GB Blackwell Max-Q Workstation Edition** (`sm_120`, 96 GB / 97,887 MiB GDDR7 ECC per GPU = **192 GB / 195.77 GB total VRAM**, ~1,792 GB/s memory bandwidth per GPU, 300 W Max-Q TDP).
- **`plex` (`10.0.0.100`)**: **AMD Radeon AI PRO R9700 (32 GB, `gfx1201`)** — currently hosting Chatterbox TTS (`arenaonair-r9700-tts.service`) and available for low-priority auxiliary isolation (e.g., `sobriety-copilot` offload).

### Current Production Footprint (`glm53-flash-2x-rtxpro6000`)
Right now, `glm53-flash-2x-rtxpro6000` runs across **both** Blackwell GPUs (`TP=2`, `DCP=2`):

| Resource | Current `GLM-5.3-Flash` (`TP=2`) | Practical Consequence |
|---|---:|---|
| Model weights + runtime footprint | **192.98 GB / 195.77 GB** (98.6% VRAM) | Zero room for KV growth or LoRA adapters |
| Remaining KV cache budget | **3.85 GB** (`kv_cache_memory_bytes: 3853000000`) | Severe prefix eviction on 8k–15k Brawl prompts |
| Concurrency cap (`max_num_seqs`) | **8 sequences TOTAL across both GPUs** | Shared by ALL MTGA customers + `background.game_plan` + commentary + `coding-admission` + `sobriety-copilot` |
| Multi-user burst behavior | Head-of-line queueing past 8 in-flight calls | Triggers 8.0 s `FirstTokenTimeout`, `model_unavailable` fallbacks, and cancelled `background.game_plan` calls |

A single active MTGA Coach player in a Brawl match regularly has **2–3 overlapping requests** (`decision.typed` + `background.game_plan` + optional `background.commentary`), while `coding-admission` and `sc-generator` (`sobriety-copilot`) compete for the exact same 8 sequence slots. That means **just 3–5 concurrent users + 1 background coding session** saturates `max_num_seqs=8` and exhausts the 3.85 GB KV cache, forcing prefix recomputation on 8k–15k-token prompts and causing cascading `FirstTokenTimeout` errors.

---

## 2. Candidate Model Matrix (Blinded H3 200-Case Evidence + Dual Blackwell Math)

Source evidence:
- **H3 Offline Model Comparison (`~/.arenamcp/evidence/h3-200-1117/H3_REPORT.md`)**: 200 blinded B3 cases evaluated offline with cached `CardFacts` (24 settled deterministically by code with 0 blunders; **176 model-required**).
- **B3-v2 Hard Stratified Corpus (`~/.arenamcp/evidence/b3-v2/`)**: 200 hard cases across 5 strata (`stack_sequencing` 46, `aura_equipment_protection` 45, `card_facts_non_vanilla` 45, `close_combat` 19, `open_mana_sweeper_trick` 45; code settles 30/200; GLM v4.0.185 baseline scored 154/200 with 45 blunders / 22.5%; latest v4.0.194 reached 186/200 with 13 blunders / 6.5%).

### 2.1 Blinded H3 Quality & Latency Comparison

| Model | Architecture | Active Params | H3 Acceptable (200) | H3 Blunders | `bad_answer` / `err` | Median (s) | p95 (s) | `onlyGLM` / `onlyCnd` |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `glm_current` (live baseline) | Large MoE (`TP=2`) | Large | 183 / 200 (**91.5%**) | 10 (5.0%) | 0 / 0 | 1.83 s | 4.12 s | 0 / 0 |
| `glm_thinking_low` (target bar) | Large MoE (`TP=2`) | Large | 189 / 200 (**94.5%**) | 6 (3.0%) | 0 / 0 | 1.78 s | 3.74 s | 4 / 10 |
| **`Gemma-4-26B-A4B`** (`or-gemma-4-26b`) | **Sparse MoE (26B)** | **4B** | **183 / 200 (91.5% zero-shot!)** | **12 (6.0%)** | **5 / 2** | **1.09 s** | **3.42 s** | **10 / 10** |
| `Gemma-4-31B` (`or-gemma-4-31b`) | Dense (31B) | 31B | 179 / 200 (89.5%) | 14 (7.0%) | 3 / 2 | 1.21 s | 5.56 s | 16 / 12 |
| `Qwen3.6-35B-A3B` (`or-qwen3.6-35b-a3b`) | Sparse MoE (35B) | 3B | 173 / 200 (86.5%) | 23 (11.5%) | 0 / 0 | 1.17 s | 3.13 s | 17 / 7 |
| `Qwen3.8-27B` (`or-qwen3.8-27b`) | Dense (27B) | 27B | 172 / 200 (86.0%) | 21 (10.5%) | 7 / 0 | 0.97 s | 2.35 s | 18 / 7 |

### 2.2 Why `Gemma-4-26B-A4B` Is the Clear Primary Winner

1. **Already tied `glm_current` zero-shot (91.5%) with thinking OFF — despite 5 JSON formatting errors and 2 remote API timeouts!**
   - `or-gemma-4-26b` matched `glm_current` at 183/200 (`onlyGLM=10, onlyCnd=10` — it already beat GLM on 10 distinct model-required cases!), at **1.09 s median** (1.68× faster than GLM's 1.83 s).
   - Five of its failures were pure `bad_answer` JSON schema errors and two were remote OpenRouter `unavailable` errors. Serving locally on Blackwell eliminates `unavailable`, and Stage 3B strict-JSON LoRA eliminates `bad_answer` — immediately pushing baseline reliability into the **94–95%+** band before tactical DPO even kicks in.
2. **Fixes the Zero-Shot Thinking Paradox (`src/arenamcp/model_call_settings.py:47-51`):**
   - In live match `eedf1ae3`, asking untuned `Gemma-4-26B-A4B` to think at `"low"` caused it to ramble for **4,613 thinking tokens** (17 s median, 43 s worst), forcing `OPENROUTER_TEST_ROW` to disable thinking completely.
   - Stage 3B **Fast-Thinking Distillation** (`tools/flywheel/distill_dataset.py`) explicitly compresses optimal teacher reasoning to **`<= 256` reasoning tokens** followed by exact strict JSON `{"option_ids":[...],"reasoning":"..."}`. At ~160–220 tok/s per stream on 4B active MoE Blackwell GDDR7, 256 reasoning tokens + 45 JSON tokens completes in **~1.3–1.6 s**, capturing the +3 pp reasoning accuracy boost (`glm_current` 91.5% → `glm_thinking_low` 94.5%) WITHOUT 4,600-token hangs!
3. **Massive Hardware Efficiency Advantage over Dense 31B/27B:**
   - Because `Gemma-4-26B-A4B` activates only **4B parameters per token**, memory-bandwidth-bound decode reads **~4.2 GB/token in FP8** (vs. ~31.5 GB/token for dense 31B) on a 1,792 GB/s Blackwell GPU — delivering **~5–7× higher aggregate decode throughput** under heavy batching.

### 2.3 Exact Dual RTX PRO 6000 VRAM, KV Cache, & 100× Concurrency Math

Each RTX PRO 6000 provides **96 GB VRAM** (`gpu_memory_utilization=0.92` → **~88.3 GB usable** per GPU, **176.6 GB** across both GPUs). Because `Gemma-4-26B-A4B` fits comfortably on a **single** GPU, we run **Data Parallel (`DP=2`, two independent `TP=1` replicas)** instead of `TP=2` — eliminating cross-GPU NCCL AllReduce synchronization on every decode token!

| Deployment Mode | Topology | Weights / GPU | Free KV Cache / GPU | **Total KV Cache** | **`max_num_seqs`** | Active MTGA Player Capacity* |
|---|---|---:|---:|---:|---:|---:|
| Current `GLM-5.3-Flash` | `TP=2, DCP=2` | 96.5 GB (sharded) | 1.93 GB | **3.85 GB** | **8** | ~5–8 active players |
| **`Gemma-4-26B-A4B` FP8 (`DP=2`)** | **2 × `TP=1`** | ~26.5 GB (+ ~2 GB LoRA/act) | **~60–65 GB** | **~120–130 GB (32–34×)** | **256 (32×)** | **~600–800+ active players (~100×)** |
| **`Gemma-4-26B-A4B` NVFP4 (`DP=2`)** | **2 × `TP=1`** | ~14.0 GB (+ ~2 GB LoRA/act) | **~72–75 GB** | **~144–150 GB (37–39×)** | **256 (32×)** | **~750–1,000+ active players (>100×)** |
| **`Gemma-4-26B-A4B` Split Mode** | GPU 0 `TP=1` serve + GPU 1 train | ~26.5 GB (GPU 0) | **~60–65 GB** (GPU 0) | **~60–65 GB (16×)** | **128 (16×)** | **~300–400 active players + overnight LoRA!** |
| `Gemma-4-31B` FP8 (`DP=2`) | 2 × `TP=1` | ~31.5 GB | ~54 GB | ~108 GB | 128–192 | ~200–300 active players (dense bandwidth bound) |
| `Qwen3.6-35B-A3B` FP8 (`DP=2`) | 2 × `TP=1` | ~35.5 GB | ~50 GB | ~100 GB | 256 | ~600+ active players (needs larger LoRA quality lift) |

**How 256 Concurrent Sequences Translates to ~100× Customer Capacity:**
1. **Prefix Caching Amplification (`--enable-prefix-caching`)**:
   - Every MTGA Coach decision sends a shared global `ActionPlanner` system prompt (~2,000–3,000 tokens, **100% shared across ALL players** on the GPU) plus a per-match append-only prefix (`prepare_match_context` seen-card rules + deck playbook, ~3,000–6,000 tokens, **shared across turns within a match**), plus a volatile ~300-token tail.
   - With FP8 KV cache (`--kv-cache-dtype fp8`), `Gemma-4-26B-A4B` uses approximately `2 * 30 layers * 8 kv_heads * 256 head_dim * 1 byte ≈ 122.9 KB/token` (~120 MB per 1,000 unshared tokens).
   - **65 GB KV cache per GPU** holds **~540,000 cached tokens per GPU (~1.08 million KV tokens across DP=2!)** — enough to keep the global system prompt + ~200 simultaneous live Brawl match prefixes resident in VRAM simultaneously with near-zero recompute!
2. **Active-Player Duty Cycle**:
   - During a live MTGA match, an active player spends ~75–85% of wall time in Arena animations, opponent turns, card draws, and manual clicks; their client holds an active inference slot only ~15–25% of the time (~1.2 s every 6–10 s).
   - Therefore **256 concurrent in-flight vLLM slots** sustain **~600–800+ simultaneous active players** (compared to ~5–8 active players safely served on `max_num_seqs=8` today) — a true **~100× customer concurrency multiplier** on the hardware you already own!

---

## 3. Why MageZero / Forge Failed vs. How This Anti-MageZero Flywheel Avoids Every Single Pitfall

We audited `docs/forge-selfplay-guidance.md` and `docs/DECISIONS.md` to enumerate **every** failure mode from the Forge/MageZero self-play era and built **hard fail-closed programmatic guardrails** in `tools/flywheel/distill_dataset.py` and `tools/flywheel/lora_train_config.py` so none of them can ever recur silently:

| # | MageZero / Forge Failure Mode (Observed Evidence) | Root Cause | Hard Programmatic Guardrail in Stage 3B Flywheel |
|---|---|---|---|
| **1** | **Imitating losing play** — 249/366 games (68%) lost to easiest Forge AI Level 0 (`forge-selfplay-guidance.md §1`) | Plain SFT cloned a weak rollout policy without filtering for optimal plays | `distill_dataset.py` runs **symbolic verification** (`verify_candidate_rollout`: legality + non-self-harm + board-fact consistency) and selects ONLY verified optimal teacher/consensus/human-override candidates. |
| **2** | **84.7% timeout fallback masquerading as model baseline** — 1,116/1,317 rows were heuristic fallbacks, faking a 52.51% win rate (`Addendum 7 §Q`) | Fallback rows were mixed into training/eval with no batch abort threshold | **Hard Fail-Closed Fallback Gate**: `FallbackRateExceededError` aborts the entire build if batch fallback rate `> 10%`; any match with `> 10%` fallback is dropped wholesale; individual `fallback=True` or heuristic `policy` rows are unconditionally rejected. |
| **3** | **57% single-option non-decisions** — 16,958/29,925 rows had `< 2` options (`§1`, `§6d`, `§C`) | Logged forced plays and sole-pass windows | Enforces `len(payable_options) >= 2` AND skips decisions settled deterministically by `ActionPlanner`'s code layer (`code_settled_skipped`). |
| **4** | **Pass / land-drop / no-block reflexes** — 56% pass, 69% land-drop, 69% no-block (`§1`, `§M`) | Unbalanced action frequency trained trivial reflexes | `_apply_skew_caps` deterministically caps `PASS <= 35%`, `LAND_DROP <= 30%`, and `NO_BLOCK <= 45%` relative to non-reflex tactical decisions. |
| **5** | **Hardcoded `always_all_in` combat reflex** — Java shim added every creature unconditionally (`§2`) | Fixed reflex wore model's label | Batch-level `HardcodedReflexDetectedError` aborts if `>= 95%` of combat attack windows (with `n >= 10`) declare all attackers. |
| **6** | **Invalid cross-game win/loss DPO pairs** — pairing action from Game A win vs. Game B loss (`Addendum §B`) | Different board states teach state correlation, not move quality | `build_same_state_dpo_pair` raises **`CrossGameDPOError`** unless `chosen` and `rejected` share the **exact same `case_id`, `state_sha256`, `prompt_sha256`, and `match_id_hash`** with distinct `option_ids`. |
| **7** | **Simulator & format distribution shift** — 12 Marvel Commander decks (53 unique cards, 4× Sol Ring, 0 counterspells) or 17Lands Limited graded on 59% Brawl → **BLOCKED at 45.1% vs 47.3% base** (`§5`, `Addendum 4`) | Simulator / non-MTGA card pool didn't match live MTGA Brawl/Constructed/Limited | **Zero simulator dependency**: `SimulatorDataRejectedError` rejects `forge`/`magezero`/`synthetic_selfplay`; format gate enforces `ALLOWED_MTGA_FORMATS` and `classify_functional_roles` tracks/balances `REMOVAL`, `COUNTER`, `COMBAT`, `AURA`, `STACK`, `MULLIGAN`, `TUTOR`, `RAMP`, `DRAW`, `PROTECTION`, `RECURSION`. |
| **8** | **Prompt/schema drift** — `forge_expert_decisions.jsonl` had raw `{ts, meta, request, reply, outcome}` with 0/66 `AUTOPILOT_SYSTEM_PROMPT` (`Addendum 7 §R`) | Training prompts were hand-rolled / unrendered | `render_production_prompt` runs real **`ActionPlanner.plan_decision_options`** (and `_build_action_prompt`) with a prompt-capturing backend to emit **byte-identical production prompts**; pre-rendered prompts fail closed with `PromptContractError` if they violate production contract. |
| **9** | **Weak-teacher / mixed-model pollution** — 3 models (`gemma4:12b`, `31b`, `e2b`) mixed with zero provenance; ~2B `e2b` degraded 31B (`§4`, `Addendum 2 §G`) | No provenance field; tiny model generated targets for large model | Mandatory `model_id` provenance on every candidate; `banned_teacher_models` explicitly blocks weak models (`gemma4:e2b`); `allowed_teacher_models` restricts SFT distillation to vetted strong teachers (e.g. `glm-5.3-flash` high / consensus / verified overrides). |
| **10** | **Ollama GGUF vs. HF safetensors & quantization drift across evals** (`Addendum 6 §N`) | Passed Ollama tags to HF `from_pretrained`; compared quantized baseline vs. bf16 fine-tune | `check_quantization_consistency` raises **`QuantizationConsistencyError`** on Ollama `:`/GGUF tags, on `baseline_eval_quant != candidate_eval_quant`, on `lora_rank > vllm_max_lora_rank`, or on GRPO rollout/serving quant mismatch. |
| **11** | **Noisy win-rate evals** — 400 games/arm only detects ≥9.6 pp; +5 pp requires ~1,417 games/arm (`Addendum 6 §O`, `DECISIONS.md`) | Game outcome variance swamps tactical signal | Promotion gates use **paired blinded decision replay** (`tools/decision_benchmark.py` on **B3** + **B3-v2**) where every model sees identical board states, giving immediate statistical power before live play. |
| **12** | **Unchecked data leakage & PII exposure** | Match turns leaking between train/val or customer handles/keys surviving into JSONL | Strict salted `match_id` split isolation (`SplitLeakageError`), explicit `held_out_case_ids` exclusion for B3/B3-v2, and fail-closed `assert_no_pii_or_secrets` (`PIILeakDetectedError`) scanning keys, emails, tokens, Arena `#12345` handles, home paths, and discovered identities. |

---

## 4. Blackwell `sm_120` Training Architecture, Split Mode, & Tenant Isolation

### 4.1 Single-GPU Blackwell LoRA VRAM Budgets (`tools/flywheel/lora_train_config.py`)

Because `Gemma-4-26B-A4B` has 26B total parameters (~52 GB in BF16), **full-precision BF16 LoRA (rank 32/64) fits comfortably on ONE single RTX PRO 6000 96GB GPU** using gradient checkpointing + 8-bit paged AdamW + PEFT's adapter-disable reference trick (0 GB extra reference copy for DPO!):

| Model | Stage | Precision | GPUs | Base Weights | LoRA + Opt | Activations (8k seq) | Ref Model | **Total / GPU** | Headroom (96 GB) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| **`gemma-4-26b-a4b`** | **SFT** | **BF16 LoRA (r=32)** | **1 (GPU 1)** | 52.0 GB | ~1.2 GB | ~7.2 GB | 0.0 GB | **~63.2 GB** | **+32.8 GB** |
| **`gemma-4-26b-a4b`** | **Same-State DPO** | **BF16 LoRA (r=32)** | **1 (GPU 1)** | 52.0 GB | ~1.2 GB | ~13.3 GB | 0.0 GB* | **~69.3 GB** | **+26.7 GB** |
| `gemma-4-26b-a4b` | SFT / DPO | QLoRA NF4 (r=64) | 1 (GPU 1) | 15.0 GB | ~2.1 GB | ~7.2–13.3 GB | 0.0 GB* | **~27–33 GB** | **+63–69 GB** |
| `gemma-4-31b` | SFT | BF16 LoRA (r=32) | 1 (GPU 1) | 62.0 GB | ~4.6 GB | ~14.8 GB | 0.0 GB | **~84.2 GB** | **+11.8 GB** |
| `qwen3.6-35b-a3b` | SFT / DPO | QLoRA NF4 (r=32) | 1 (GPU 1) | 19.8 GB | ~1.2 GB | ~6.5–12.0 GB | 0.0 GB* | **~30–36 GB** | **+60–66 GB** |

*\*PEFT `DPOTrainer` computes reference log-probs by temporarily disabling the LoRA adapter on the active model (`disable_adapter()`), avoiding a second 52 GB model copy.*

Generate reproducible manifests (TRL, Axolotl, or Unsloth) with built-in VRAM & quantization checks:
```bash
# Stage 3B Fast-Thinking SFT manifest (Split Mode on GPU 1)
python tools/flywheel/lora_train_config.py \
  --model gemma-4-26b-a4b --stage sft --framework trl \
  --precision bf16 --serving-quant fp8 --num-gpus 1 \
  --out /tmp/gemma4_26b_sft_trl.yaml

# Stage 3B Same-State DPO manifest (Split Mode on GPU 1)
python tools/flywheel/lora_train_config.py \
  --model gemma-4-26b-a4b --stage dpo --framework trl \
  --precision bf16 --serving-quant fp8 --num-gpus 1 \
  --out /tmp/gemma4_26b_dpo_trl.yaml
```

### 4.2 Dual-GPU Serving (`DP=2`) & Zero-Impact Split Mode

Defined in `gateway/vllm-dp2-small-model/docker-compose.yml`:
- **Peak Customer Serving (`--profile dp2`)**:
  - `vllm-gemma4-gpu0` (`device_ids: ["0"]`, port `8010`) + `vllm-gemma4-gpu1` (`device_ids: ["1"]`, port `8011`)
  - Both serve `google/gemma-4-26b-a4b-it` in FP8 (or NVFP4) with `--enable-prefix-caching`, `--enable-chunked-prefill`, `--scheduling-policy priority`, `--max-num-seqs 128` each (**256 total**), and `--enable-lora --max-loras 4 --max-lora-rank 64`.
  - Both host **`coach-champion`** and **`coach-canary`** LoRA adapters simultaneously on the **same base weights** (switching adapters costs ~150 MB VRAM, NOT 26.5 GB!).
- **Overnight Flywheel Split Mode (`--profile split`)**:
  - Stop `vllm-gemma4-gpu1` — LiteLLM's `least-busy` router with `allowed_fails: 2` and `cooldown_time: 15` seamlessly drains all customer traffic onto `vllm-gemma4-gpu0` (still **128 concurrent sequences / ~300+ active players!**).
  - Start `flywheel-worker-gpu1` on GPU 1 to run overnight Stage 3B LoRA SFT/DPO, Hindsight Teacher labeling, or `CardFacts` compilation with **zero production latency impact on GPU 0**.

### 4.3 Strict Tenant Isolation (`gateway/vllm-dp2-small-model/litellm_canary_example.yaml`)
- **`current`** (`mtga-customer`, `mtga-trial`, `owner-eval`): balanced across GPU 0 + GPU 1 with weighted `coach-champion` (90%) / `coach-canary` (10%) traffic split (or 100/0 prior to canary promotion).
- **`coding-admission`** (`coding-internal` only): pinned to GPU 1 with strict `rpm`/`tpm` ceilings and `extra_body.priority: 100` (lower priority than MTGA tactical `priority: 10`), guaranteeing long-context coding sessions never stall live MTGA decisions on GPU 0.
- **`sc-generator` (`sobriety-copilot`)** (`sobriety-copilot` only): isolated to its own access group and rate ceiling on GPU 1 (`priority: 100`) — or offloadable to `plex` (`10.0.0.100`, AMD R9700 32 GB) — completely decoupled from customer MTGA SLA.

---

## 5. Zero-Risk "Prove-It-First" Migration Protocol

**Hard rule:** Do NOT switch a single customer off `GLM-5.3-Flash` until **all three offline gates** (B3, B3-v2, and 100-player concurrency) pass on identical quantization and are verified on owner-only live games.

### Phase 0 — Harvest & Build Stage 3B Anti-MageZero Datasets (Zero GPU / Serving Impact)
1. Harvest real customer `match_bundles` (excluding ALL B3 and B3-v2 benchmark `case_id`s via `--held-out-cases`).
2. Collect $K \ge 2$ same-state candidate rollouts per decision (e.g., `glm-5.3-flash` thinking=high teacher + current production pick + verified human overrides / hindsight labels).
3. Run the fail-closed dataset builder:
   ```bash
   PYTHONPATH=src python tools/flywheel/distill_dataset.py \
     --input data/harvested_same_state_cases.jsonl \
     --held-out-cases ~/.arenamcp/evidence/b3-v2/blinded.local.json \
     --max-reasoning-tokens 256 \
     --max-fallback-rate 0.10 \
     --out-dir data/flywheel_stage3b
   ```
4. Audit `data/flywheel_stage3b/distill_report.json`: confirm `batch_fallback_rate <= 0.10`, zero PII errors, balanced `format_counts` & `role_counts`, non-trivial `PASS`/`LAND_DROP`/`NO_BLOCK` caps, and strict train/val/test match-ID disjointness.

### Phase 1 — Train `coach-canary` LoRA on Blackwell GPU 1
1. Generate and inspect the validated manifest (`tools/flywheel/lora_train_config.py`) — confirm `vram_budget.fits_in_vram == True` and `quantization_consistency.consistent == True`.
2. Run **Stage 3B-1 (Fast-Thinking + Strict-JSON SFT)** on `sft_train.jsonl` with `completion_only_loss=True` (`<= 256` reasoning tokens + exact JSON).
3. Run **Stage 3B-2 (Same-State Counterfactual DPO)** on `dpo_train.jsonl` starting from the SFT LoRA checkpoint (`beta=0.1`, `same_state_verified=True`).
4. Copy the resulting adapter to `/home/joshu/mtgacoach-loras/coach-canary`.

### Phase 2 — Offline Quantization-Matched Proof (All 3 Hard Gates MUST Pass)
Stand up a staging `vllm-gemma4-gpu0` instance (e.g., during a brief maintenance window or after verifying weights) on `127.0.0.1:8010` with base FP8 + `coach-canary` LoRA, keeping `glm53-flash-2x-rtxpro6000` rollback ready.

| Gate | Command | Mandatory Promotion Threshold |
|---|---|---|
| **Gate 1: Blinded B3 (200 cases)** | `tools/decision_benchmark.py` (`--model gemma-4-26b-canary-eval --thinking low`) + `tools/h3_model_comparison.py` | **≥ 95.0% acceptable** (beats `glm_thinking_low` 94.5%), **≤ 3.0% blunders**, **0 `bad_answer`**, median **≤ 1.50 s** |
| **Gate 2: Hard Stratified B3-v2 (200 cases)** | `tools/decision_benchmark.py` on `b3-v2/blinded.local.json` (`official_labels_20261119.local.json`) | **≤ 12.0% blunders** (stretch target **≤ 6.5%** matching v4.0.194), **0 `bad_answer`**, no single `B3_V2_STRATA` collapse |
| **Gate 3: 100-Player Concurrency Stress** | `python gateway/vllm-dp2-small-model/benchmark_concurrency.py --base-url http://127.0.0.1:8010/v1 --model coach-canary --concurrency-levels 10,50,100,200` | At **100 concurrent players**: TTFT p95 **≤ 0.50 s**, total p95 **≤ 3.50 s**, **0.0% errors/timeouts**, warm prefix-cache hit rate **≥ 75%** |

*(Verify the benchmark harness offline first with `--dry-run`: `python gateway/vllm-dp2-small-model/benchmark_concurrency.py --dry-run`.)*

Also run the **Iteration-0 Quantization-Matched Control** (`gemma-4-26b-base-eval` on the exact same FP8 vLLM server) so the measured gain from `coach-canary` is 100% attributable to LoRA training and 0% to numeric format drift (Addendum 6 §N).

### Phase 3 — Owner-Only Live Qualification
1. Add `gemma-4-26b-canary-eval` (`access_groups: ["owner-eval"]`) to your personal dev key ONLY.
2. Play ≥ 10 live MTGA matches across Brawl, Standard, and Limited using the real desktop client.
3. Run `tools/fleet_review.py` on those matches and verify: zero `backend_error_sentinel`, zero `bad_answer`, zero `FirstTokenTimeout`, and `background.game_plan` completes cleanly within budget.

### Phase 4 — Graduated Customer Rollout & Instant Rollback
1. Deploy DP=2 stack (`docker compose --profile dp2 up -d`) and configure LiteLLM routing from `gateway/vllm-dp2-small-model/litellm_canary_example.yaml`.
2. Ramp customer `current` traffic gradually: **5% → 25% → 50% → 100%**, holding each step for ≥ 24 hours while monitoring Grafana (`vllm:kv_cache_usage_perc`, prefix hit rate, TTFT p95) and daily `fleet_review.py` fallback telemetry.
3. Promote proven `coach-canary` → `coach-champion` via atomic directory swap + vLLM runtime LoRA reload (`/v1/load_lora_adapter`) — zero dropped connections and zero client updates.
4. **Instant Rollback (< 30 seconds)**: Set `coach-canary` weight to `0` (back to 100% `coach-champion`) or re-point `current` to `glm-5.3-flash-rollback` in LiteLLM Admin / DB — no customer app restart or update required.
