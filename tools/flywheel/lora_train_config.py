"""Reproducible Blackwell (sm_120 / RTX PRO 6000 96GB) LoRA SFT, DPO & GRPO Config Generator.

Generates validated, framework-ready training manifests (TRL, Axolotl, Unsloth)
calibrated specifically for:
  - ``gemma-4-26b-a4b`` (Primary recommendation: 26B total / 4B active MoE;
    91.5% zero-shot on H3 B3, 1.09s med)
  - ``qwen3.6-35b-a3b`` (Secondary MoE candidate: 35B total / 3B active)
  - ``gemma-4-31b`` (Secondary dense candidate: 31B dense; 89.5% zero-shot H3 B3)

Enforces:
  1. Exact per-GPU VRAM budgeting for Dual RTX PRO 6000 96GB Blackwell GPUs
     (supporting both Split Mode 1-GPU training alongside live GPU-0 serving,
     and Dedicated 2-GPU training).
  2. Quantization-consistency & HF-weight checks (docs/forge-selfplay-guidance.md
     Addendum 6 §N: forbids Ollama GGUF tags in HF training and rejects mismatched
     baseline-vs-candidate evaluation quantizations).
  3. Built-in promotion eval hooks targeting ``tools/decision_benchmark.py``
     (``B3`` >= 95% acceptable + ``B3-v2`` <= 12% blunders) and the 100-player
     concurrency load-tester before any customer routing switch.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

# ---------------------------------------------------------------------------
# Hardware & Model Catalog (Blackwell sm_120 — Dual RTX PRO 6000 96GB Max-Q)
# ---------------------------------------------------------------------------

BLACKWELL_GPU_NAME = "NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition"
BLACKWELL_ARCH = "sm_120"
BLACKWELL_VRAM_GB = 96.0
BLACKWELL_MEMORY_BW_GBPS = 1792.0
VLLM_MAX_LORA_RANK_DEFAULT = 64

VALID_STAGES = frozenset({"sft", "dpo", "grpo"})
VALID_FRAMEWORKS = frozenset({"trl", "axolotl", "unsloth"})
VALID_PRECISIONS = frozenset({"bf16", "qlora_nf4", "fp8"})
VALID_SERVING_QUANTS = frozenset({"bf16", "fp8", "nvfp4", "awq", "gptq", "gguf"})


class TrainConfigError(ValueError):
    """Base error for invalid or unsafe LoRA training configurations."""


class VRAMBudgetExceededError(TrainConfigError):
    """Raised when estimated per-GPU VRAM exceeds safe Blackwell 96GB capacity."""


class QuantizationConsistencyError(TrainConfigError):
    """Raised when evaluation/rollout quantizations or weight formats violate Addendum 6 §N."""


@dataclasses.dataclass(frozen=True)
class ModelSpec:
    """Architecture, memory footprint, and H3 baseline metadata for a target model."""

    key: str
    hf_model_id: str
    architecture: str
    total_params_b: float
    active_params_b: float
    num_layers: int
    hidden_size: int
    num_kv_heads: int
    head_dim: int
    max_position_embeddings: int
    bf16_weights_gb: float
    fp8_weights_gb: float
    nvfp4_weights_gb: float
    qlora_nf4_weights_gb: float
    default_target_modules: tuple[str, ...]
    vllm_lora_safe_modules: tuple[str, ...]
    h3_zero_shot_acc_pct: float
    h3_zero_shot_blunder_pct: float
    h3_zero_shot_med_s: float
    h3_zero_shot_bad_answers: int
    recommended_rank: int
    recommended_alpha: int
    recommended_lr_sft: float
    recommended_lr_dpo: float
    recommended_lr_grpo: float
    notes: str


MODEL_CATALOG: dict[str, ModelSpec] = {
    "gemma-4-26b-a4b": ModelSpec(
        key="gemma-4-26b-a4b",
        hf_model_id="google/gemma-4-26b-a4b-it",
        architecture="moe",
        total_params_b=26.0,
        active_params_b=4.0,
        num_layers=30,
        hidden_size=2816,
        num_kv_heads=8,
        head_dim=256,
        max_position_embeddings=131072,
        bf16_weights_gb=52.0,
        fp8_weights_gb=26.5,
        nvfp4_weights_gb=14.0,
        qlora_nf4_weights_gb=15.0,
        default_target_modules=(
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ),
        vllm_lora_safe_modules=("q_proj", "k_proj", "v_proj", "o_proj"),
        h3_zero_shot_acc_pct=91.5,
        h3_zero_shot_blunder_pct=6.0,
        h3_zero_shot_med_s=1.09,
        h3_zero_shot_bad_answers=5,
        recommended_rank=32,
        recommended_alpha=64,
        recommended_lr_sft=1.0e-4,
        recommended_lr_dpo=5.0e-6,
        recommended_lr_grpo=2.0e-6,
        notes=(
            "Primary recommendation. Ties GLM-5.3-Flash zero-shot (91.5%) at 1.09s median with "
            "only 4B active params; FP8 weights fit in ~26.5 GB per GPU leaving ~65-75 GB KV cache "
            "per RTX PRO 6000 (130-150 GB total across DP=2)."
        ),
    ),
    "qwen3.6-35b-a3b": ModelSpec(
        key="qwen3.6-35b-a3b",
        hf_model_id="Qwen/Qwen3.6-35B-A3B",
        architecture="moe",
        total_params_b=35.0,
        active_params_b=3.0,
        num_layers=40,
        hidden_size=2048,
        num_kv_heads=4,
        head_dim=128,
        max_position_embeddings=131072,
        bf16_weights_gb=70.0,
        fp8_weights_gb=35.5,
        nvfp4_weights_gb=18.8,
        qlora_nf4_weights_gb=19.8,
        default_target_modules=(
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ),
        vllm_lora_safe_modules=("q_proj", "k_proj", "v_proj", "o_proj"),
        h3_zero_shot_acc_pct=86.5,
        h3_zero_shot_blunder_pct=11.5,
        h3_zero_shot_med_s=1.17,
        h3_zero_shot_bad_answers=0,
        recommended_rank=32,
        recommended_alpha=64,
        recommended_lr_sft=1.2e-4,
        recommended_lr_dpo=5.0e-6,
        recommended_lr_grpo=2.0e-6,
        notes=(
            "Secondary MoE candidate. Clean 0 bad_answer JSON compliance zero-shot and very small "
            "KV footprint (4 KV heads), but trails Gemma-4-26B-A4B by -5.0 pp zero-shot on H3 B3."
        ),
    ),
    "gemma-4-31b": ModelSpec(
        key="gemma-4-31b",
        hf_model_id="google/gemma-4-31b-it",
        architecture="dense",
        total_params_b=31.0,
        active_params_b=31.0,
        num_layers=60,
        hidden_size=5376,
        num_kv_heads=16,
        head_dim=256,
        max_position_embeddings=131072,
        bf16_weights_gb=62.0,
        fp8_weights_gb=31.5,
        nvfp4_weights_gb=16.5,
        qlora_nf4_weights_gb=17.5,
        default_target_modules=(
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ),
        vllm_lora_safe_modules=(
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ),
        h3_zero_shot_acc_pct=89.5,
        h3_zero_shot_blunder_pct=7.0,
        h3_zero_shot_med_s=1.21,
        h3_zero_shot_bad_answers=3,
        recommended_rank=32,
        recommended_alpha=64,
        recommended_lr_sft=8.0e-5,
        recommended_lr_dpo=4.0e-6,
        recommended_lr_grpo=1.5e-6,
        notes=(
            "Secondary dense candidate. Strong zero-shot reasoning (89.5%), but 31B active params "
            "per token reduces decode throughput ~5-7x compared to Gemma-4-26B-A4B MoE."
        ),
    ),
}


# ---------------------------------------------------------------------------
# VRAM Budgeting & Quantization Consistency Checks
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class VRAMBudget:
    """Analytical per-GPU VRAM budget for Blackwell RTX PRO 6000 96GB training."""

    gpu_name: str
    gpu_count: int
    available_per_gpu_gb: float
    base_weights_gb: float
    lora_and_optimizer_gb: float
    activations_gb: float
    reference_model_gb: float
    cuda_overhead_gb: float
    total_per_gpu_gb: float
    headroom_gb: float
    fits_in_vram: bool
    recommended_max_seq_len: int


def estimate_vram_budget(
    model_key: str,
    *,
    stage: str = "sft",
    precision: str = "bf16",
    lora_rank: int = 32,
    max_seq_len: int = 8192,
    micro_batch_size: int = 1,
    num_gpus: int = 1,
    gradient_checkpointing: bool = True,
    optimizer_8bit: bool = True,
    peft_disable_adapter_for_ref: bool = True,
    grpo_num_generations: int = 4,
    gpu_vram_gb: float = BLACKWELL_VRAM_GB,
    safety_fraction: float = 0.94,
) -> VRAMBudget:
    """Estimate conservative per-GPU VRAM consumption for Blackwell LoRA training."""
    if model_key not in MODEL_CATALOG:
        raise TrainConfigError(f"unknown model_key {model_key!r}; expected one of {sorted(MODEL_CATALOG)}")
    if stage not in VALID_STAGES:
        raise TrainConfigError(f"unknown stage {stage!r}; expected one of {sorted(VALID_STAGES)}")
    if precision not in VALID_PRECISIONS:
        raise TrainConfigError(f"unknown precision {precision!r}; expected one of {sorted(VALID_PRECISIONS)}")
    if num_gpus < 1 or num_gpus > 8:
        raise TrainConfigError("num_gpus must be between 1 and 8")

    spec = MODEL_CATALOG[model_key]

    if precision == "bf16":
        base_total = spec.bf16_weights_gb
    elif precision == "fp8":
        base_total = spec.fp8_weights_gb
    else:
        base_total = spec.qlora_nf4_weights_gb

    # With 2 GPUs using FSDP2 ZeRO-3 / weight sharding, weights shard across GPUs.
    # For 1-GPU Split Mode (GPU 1 train while GPU 0 serves), full weights live on GPU 1.
    weight_shard_factor = 1.0 / num_gpus if (num_gpus > 1 and precision != "qlora_nf4") else 1.0
    base_per_gpu = base_total * weight_shard_factor

    # LoRA trainable params + gradients + optimizer states.
    # Roughly proportional to layers * hidden_size * rank * 2 (A & B) * target projections.
    approx_lora_params_m = (spec.num_layers * spec.hidden_size * lora_rank * 14) / 1e6
    bytes_per_lora_param = 8 if optimizer_8bit else 16  # bf16 weight + bf16 grad + 8-bit/32-bit moments
    lora_opt_gb = max(1.2, (approx_lora_params_m * 1e6 * bytes_per_lora_param) / (1024**3))

    # Activations: DPO processes (chosen, rejected) pair = 2x micro-batch; GRPO scores group completions.
    seq_factor = max_seq_len / 4096.0
    stage_mult = 1.0
    if stage == "dpo":
        stage_mult = 1.85
    elif stage == "grpo":
        stage_mult = 1.0 + 0.35 * max(1, grpo_num_generations)

    ckpt_mult = 1.0 if gradient_checkpointing else 3.4
    # Empirically calibrated for FlashAttention-3 / SDPA with gradient checkpointing on 26B-35B models.
    base_act_gb = (
        (3.6 * (spec.active_params_b / 4.0) ** 0.35) * seq_factor * micro_batch_size * ckpt_mult * stage_mult
    )

    # Reference model for DPO/GRPO: PEFT's adapter-disable trick reuses the base model weights (0 extra GB!).
    ref_gb = 0.0
    if stage in {"dpo", "grpo"} and not peft_disable_adapter_for_ref:
        ref_gb = base_per_gpu

    cuda_overhead_gb = 2.8
    total_per_gpu = round(base_per_gpu + lora_opt_gb + base_act_gb + ref_gb + cuda_overhead_gb, 2)
    usable_limit = gpu_vram_gb * safety_fraction
    headroom = round(gpu_vram_gb - total_per_gpu, 2)
    fits = total_per_gpu <= usable_limit

    return VRAMBudget(
        gpu_name=BLACKWELL_GPU_NAME,
        gpu_count=num_gpus,
        available_per_gpu_gb=gpu_vram_gb,
        base_weights_gb=round(base_per_gpu, 2),
        lora_and_optimizer_gb=round(lora_opt_gb, 2),
        activations_gb=round(base_act_gb, 2),
        reference_model_gb=round(ref_gb, 2),
        cuda_overhead_gb=cuda_overhead_gb,
        total_per_gpu_gb=total_per_gpu,
        headroom_gb=headroom,
        fits_in_vram=fits,
        recommended_max_seq_len=16384 if headroom >= 20.0 else max_seq_len,
    )


def check_quantization_consistency(
    *,
    hf_model_id: str,
    stage: str,
    train_precision: str,
    baseline_eval_quant: str,
    candidate_eval_quant: str,
    rollout_quant: str | None = None,
    lora_rank: int = 32,
    vllm_max_lora_rank: int = VLLM_MAX_LORA_RANK_DEFAULT,
) -> dict[str, Any]:
    """Enforce Addendum 6 §N quantization & weight-format parity across training, serving, and eval.

    Raises ``QuantizationConsistencyError`` on any violation:
      - Ollama GGUF tag passed to HuggingFace training (e.g. ``gemma4:31b``).
      - Baseline eval quantization != Candidate eval quantization (invalidates comparison!).
      - LoRA rank exceeds vLLM ``--max-lora-rank``.
      - For strictly on-policy ``grpo``, rollout quantization differs from serving/eval quantization.
    """
    issues: list[str] = []
    warnings: list[str] = []

    if ":" in hf_model_id or hf_model_id.lower().endswith(".gguf"):
        raise QuantizationConsistencyError(
            f"hf_model_id={hf_model_id!r} looks like an Ollama/GGUF tag; HuggingFace LoRA training "
            "requires safetensors HF weights (Addendum 6 §N)"
        )
    if "/" not in hf_model_id:
        raise QuantizationConsistencyError(
            f"hf_model_id={hf_model_id!r} must be an explicit org/repo HuggingFace model ID"
        )

    b_q = baseline_eval_quant.strip().lower()
    c_q = candidate_eval_quant.strip().lower()
    if b_q not in VALID_SERVING_QUANTS or c_q not in VALID_SERVING_QUANTS:
        raise QuantizationConsistencyError(
            f"unsupported quantization format(s): baseline={b_q!r}, candidate={c_q!r}; "
            f"expected one of {sorted(VALID_SERVING_QUANTS)}"
        )

    if b_q != c_q:
        raise QuantizationConsistencyError(
            f"baseline_eval_quant ({b_q!r}) != candidate_eval_quant ({c_q!r}): "
            "hold quantization constant across baseline and fine-tuned evaluations (Addendum 6 §N)"
        )

    if lora_rank > vllm_max_lora_rank:
        raise QuantizationConsistencyError(
            f"lora_rank={lora_rank} exceeds vLLM --max-lora-rank={vllm_max_lora_rank}; "
            "adapter will fail to load at serve time"
        )

    if stage == "grpo":
        if not rollout_quant:
            raise QuantizationConsistencyError(
                "GRPO is strictly on-policy and requires explicit rollout_quant matching candidate_eval_quant"
            )
        r_q = rollout_quant.strip().lower()
        if r_q != c_q:
            raise QuantizationConsistencyError(
                f"GRPO on-policy violation: rollout_quant ({r_q!r}) != serving/eval quant ({c_q!r})"
            )

    if train_precision == "qlora_nf4" and c_q in {"fp8", "nvfp4"}:
        warnings.append(
            "QLoRA NF4 adapter trained on 4-bit base will be applied to FP8/NVFP4 vLLM serving base; "
            "verify zero-delta parity on B3 before enabling canary traffic (prefer bf16 LoRA on 96GB GPU)."
        )
    if c_q == "gguf":
        warnings.append(
            "GGUF serving requires LoRA merge + re-quantization per iteration; vLLM --enable-lora "
            "with FP8/BF16 eliminates conversion drift and enables hot-swap champion/canary routing."
        )

    return {
        "consistent": not issues,
        "hf_model_id": hf_model_id,
        "train_precision": train_precision,
        "baseline_eval_quant": b_q,
        "candidate_eval_quant": c_q,
        "rollout_quant": rollout_quant,
        "vllm_max_lora_rank": vllm_max_lora_rank,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Eval Hooks into tools/decision_benchmark.py (B3 & B3-v2) + Concurrency Gate
# ---------------------------------------------------------------------------


def build_eval_hooks(
    *,
    candidate_alias: str,
    baseline_alias: str = "glm-5.3-flash",
    b3_cases_path: str = "~/.arenamcp/evidence/b3-blind-200-1114/blinded.local.json",
    b3_labels_path: str = "~/.arenamcp/evidence/b3-blind-200-1114/labels.local.json",
    b3_v2_cases_path: str = "~/.arenamcp/evidence/b3-v2/blinded.local.json",
    b3_v2_labels_path: str = "~/.arenamcp/evidence/b3-v2/official_labels_20261119.local.json",
    card_facts_dir: str = "~/.arenamcp/card_facts",
    vllm_base_url: str = "http://127.0.0.1:8010/v1",
) -> dict[str, Any]:
    """Build exact verification hooks and hard promotion gates for a LoRA candidate."""
    return {
        "promotion_gates": {
            "b3_min_acceptable_rate": 0.95,
            "b3_max_blunder_rate": 0.03,
            "b3_max_bad_answers": 0,
            "b3_max_median_seconds": 1.50,
            "b3_v2_max_blunder_rate": 0.12,
            "b3_v2_stretch_blunder_rate": 0.065,
            "b3_v2_max_bad_answers": 0,
            "concurrency_100_max_ttft_p95_s": 0.50,
            "concurrency_100_max_total_p95_s": 3.50,
            "concurrency_100_max_error_rate": 0.0,
        },
        "commands": {
            "b3_eval": (
                f"PYTHONPATH=src python tools/decision_benchmark.py "
                f"--cases {b3_cases_path} --labels {b3_labels_path} "
                f"--card-facts {card_facts_dir} --backend proxy "
                f"--model {candidate_alias} --thinking low --workers 8 "
                f"--out /tmp/{candidate_alias}_b3_v1.json"
            ),
            "b3_v2_eval": (
                f"PYTHONPATH=src python tools/decision_benchmark.py "
                f"--cases {b3_v2_cases_path} --labels {b3_v2_labels_path} "
                f"--card-facts {card_facts_dir} --backend proxy "
                f"--model {candidate_alias} --thinking low --workers 8 "
                f"--out /tmp/{candidate_alias}_b3_v2.json"
            ),
            "h3_compare_vs_glm": (
                f"PYTHONPATH=src python tools/h3_model_comparison.py "
                f"--code-report ~/.arenamcp/evidence/h3-200-1117/code_only.v1.json "
                f"--glm-report ~/.arenamcp/evidence/h3-200-1117/glm_thinking_low.v1.json "
                f"--glm-name {baseline_alias}_thinking_low "
                f"--candidate {candidate_alias}=/tmp/{candidate_alias}_b3_v1.json"
            ),
            "concurrency_load_test": (
                f"python gateway/vllm-dp2-small-model/benchmark_concurrency.py "
                f"--base-url {vllm_base_url} --model {candidate_alias} "
                f"--concurrency-levels 10,50,100,200 --turns-per-player 3"
            ),
        },
    }


# ---------------------------------------------------------------------------
# Framework-Specific Config Builders (TRL, Axolotl, Unsloth)
# ---------------------------------------------------------------------------


def build_training_manifest(
    model_key: str,
    *,
    stage: str = "sft",
    framework: str = "trl",
    precision: str = "bf16",
    serving_quant: str = "fp8",
    baseline_eval_quant: str | None = None,
    rollout_quant: str | None = None,
    lora_rank: int | None = None,
    lora_alpha: int | None = None,
    lora_dropout: float = 0.05,
    vllm_lora_safe_only: bool = False,
    max_seq_len: int = 8192,
    micro_batch_size: int = 1,
    grad_accum_steps: int = 16,
    num_epochs: float = 2.0,
    learning_rate: float | None = None,
    dpo_beta: float = 0.1,
    grpo_num_generations: int = 4,
    num_gpus: int = 1,
    cuda_visible_devices: str | None = None,
    dataset_dir: str = "data/flywheel_stage3b",
    output_dir: str = "artifacts/loras",
    adapter_name: str | None = None,
    seed: int = 20261201,
    allow_vram_overflow: bool = False,
) -> dict[str, Any]:
    """Generate a complete, validated Blackwell LoRA training manifest."""
    if model_key not in MODEL_CATALOG:
        raise TrainConfigError(f"unknown model_key {model_key!r}; expected one of {sorted(MODEL_CATALOG)}")
    if stage not in VALID_STAGES:
        raise TrainConfigError(f"unknown stage {stage!r}; expected one of {sorted(VALID_STAGES)}")
    if framework not in VALID_FRAMEWORKS:
        raise TrainConfigError(f"unknown framework {framework!r}; expected one of {sorted(VALID_FRAMEWORKS)}")
    if precision not in VALID_PRECISIONS:
        raise TrainConfigError(f"unknown precision {precision!r}; expected one of {sorted(VALID_PRECISIONS)}")

    spec = MODEL_CATALOG[model_key]
    rank = lora_rank if lora_rank is not None else spec.recommended_rank
    alpha = lora_alpha if lora_alpha is not None else spec.recommended_alpha
    if lr := learning_rate:
        effective_lr = lr
    elif stage == "sft":
        effective_lr = spec.recommended_lr_sft
    elif stage == "dpo":
        effective_lr = spec.recommended_lr_dpo
    else:
        effective_lr = spec.recommended_lr_grpo

    target_modules = list(spec.vllm_lora_safe_modules if vllm_lora_safe_only else spec.default_target_modules)
    eval_base_quant = baseline_eval_quant if baseline_eval_quant is not None else serving_quant

    quant_check = check_quantization_consistency(
        hf_model_id=spec.hf_model_id,
        stage=stage,
        train_precision=precision,
        baseline_eval_quant=eval_base_quant,
        candidate_eval_quant=serving_quant,
        rollout_quant=rollout_quant
        if rollout_quant is not None
        else (serving_quant if stage == "grpo" else None),
        lora_rank=rank,
    )

    vram = estimate_vram_budget(
        model_key,
        stage=stage,
        precision=precision,
        lora_rank=rank,
        max_seq_len=max_seq_len,
        micro_batch_size=micro_batch_size,
        num_gpus=num_gpus,
        gradient_checkpointing=True,
        optimizer_8bit=True,
        peft_disable_adapter_for_ref=True,
        grpo_num_generations=grpo_num_generations,
    )
    if not vram.fits_in_vram and not allow_vram_overflow:
        raise VRAMBudgetExceededError(
            f"{model_key} ({stage}, {precision}, rank={rank}, seq={max_seq_len}, gpus={num_gpus}) "
            f"requires ~{vram.total_per_gpu_gb:.1f} GB/GPU > safe limit "
            f"{vram.available_per_gpu_gb * 0.94:.1f} GB/GPU; switch to qlora_nf4 or num_gpus=2"
        )

    # Split Mode default: pin 1-GPU training to GPU 1 so GPU 0 serves live production traffic uninterrupted.
    devices = cuda_visible_devices if cuda_visible_devices is not None else ("1" if num_gpus == 1 else "0,1")
    run_name = adapter_name or f"coach-{model_key}-{stage}-r{rank}"
    run_output_dir = str(Path(output_dir) / run_name)
    train_file = str(Path(dataset_dir) / f"{stage}_train.jsonl")
    val_file = str(Path(dataset_dir) / f"{stage}_val.jsonl")

    framework_config = _render_framework_section(
        framework=framework,
        spec=spec,
        stage=stage,
        precision=precision,
        rank=rank,
        alpha=alpha,
        lora_dropout=lora_dropout,
        target_modules=target_modules,
        max_seq_len=max_seq_len,
        micro_batch_size=micro_batch_size,
        grad_accum_steps=grad_accum_steps,
        num_epochs=num_epochs,
        learning_rate=effective_lr,
        dpo_beta=dpo_beta,
        grpo_num_generations=grpo_num_generations,
        train_file=train_file,
        val_file=val_file,
        output_dir=run_output_dir,
        seed=seed,
    )

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "run_name": run_name,
        "stage": stage,
        "framework": framework,
        "model": {
            "key": spec.key,
            "hf_model_id": spec.hf_model_id,
            "architecture": spec.architecture,
            "total_params_b": spec.total_params_b,
            "active_params_b": spec.active_params_b,
            "h3_zero_shot": {
                "acceptable_pct": spec.h3_zero_shot_acc_pct,
                "blunder_pct": spec.h3_zero_shot_blunder_pct,
                "median_s": spec.h3_zero_shot_med_s,
                "bad_answers": spec.h3_zero_shot_bad_answers,
            },
        },
        "hardware": {
            "gpu_name": BLACKWELL_GPU_NAME,
            "compute_arch": BLACKWELL_ARCH,
            "num_gpus": num_gpus,
            "cuda_visible_devices": devices,
            "split_mode_safe": (num_gpus == 1 and devices == "1"),
            "env": {
                "CUDA_VISIBLE_DEVICES": devices,
                "TORCH_CUDA_ARCH_LIST": "12.0",
                "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
                "TOKENIZERS_PARALLELISM": "false",
            },
        },
        "vram_budget": dataclasses.asdict(vram),
        "quantization_consistency": quant_check,
        "anti_magezero_contract": {
            "require_same_state_verified": stage in {"dpo", "grpo"},
            "require_production_prompt_renderer": True,
            "max_input_fallback_rate": 0.10,
            "max_reasoning_tokens": 256,
            "completion_only_loss": (stage == "sft"),
            "peft_disable_adapter_reference": (stage in {"dpo", "grpo"}),
        },
        "vllm_hot_swap": {
            "adapter_name": run_name,
            "adapter_path": run_output_dir,
            "lora_modules_flag": f"{run_name}={run_output_dir}",
            "max_lora_rank_required": rank,
            "base_model": spec.hf_model_id,
            "serving_quant": serving_quant,
        },
        "eval_hooks": build_eval_hooks(candidate_alias=run_name),
        "framework_config": framework_config,
    }

    digest = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    manifest["manifest_sha256"] = digest
    return manifest


def _render_framework_section(
    *,
    framework: str,
    spec: ModelSpec,
    stage: str,
    precision: str,
    rank: int,
    alpha: int,
    lora_dropout: float,
    target_modules: list[str],
    max_seq_len: int,
    micro_batch_size: int,
    grad_accum_steps: int,
    num_epochs: float,
    learning_rate: float,
    dpo_beta: float,
    grpo_num_generations: int,
    train_file: str,
    val_file: str,
    output_dir: str,
    seed: int,
) -> dict[str, Any]:
    if framework == "trl":
        cfg: dict[str, Any] = {
            "model_name_or_path": spec.hf_model_id,
            "torch_dtype": "bfloat16",
            "attn_implementation": "flash_attention_2",
            "load_in_4bit": precision == "qlora_nf4",
            "bnb_4bit_quant_type": "nf4" if precision == "qlora_nf4" else None,
            "bnb_4bit_compute_dtype": "bfloat16" if precision == "qlora_nf4" else None,
            "peft_config": {
                "peft_type": "LORA",
                "task_type": "CAUSAL_LM",
                "r": rank,
                "lora_alpha": alpha,
                "lora_dropout": lora_dropout,
                "bias": "none",
                "target_modules": target_modules,
            },
            "training_args": {
                "output_dir": output_dir,
                "train_dataset_path": train_file,
                "eval_dataset_path": val_file,
                "bf16": True,
                "tf32": True,
                "max_length": max_seq_len,
                "per_device_train_batch_size": micro_batch_size,
                "per_device_eval_batch_size": micro_batch_size,
                "gradient_accumulation_steps": grad_accum_steps,
                "gradient_checkpointing": True,
                "gradient_checkpointing_kwargs": {"use_reentrant": False},
                "optim": "paged_adamw_8bit",
                "learning_rate": learning_rate,
                "lr_scheduler_type": "cosine",
                "warmup_ratio": 0.05,
                "weight_decay": 0.01,
                "max_grad_norm": 1.0,
                "num_train_epochs": num_epochs,
                "eval_strategy": "steps",
                "eval_steps": 100,
                "save_strategy": "steps",
                "save_steps": 100,
                "save_total_limit": 3,
                "logging_steps": 10,
                "seed": seed,
                "report_to": ["tensorboard"],
            },
        }
        if stage == "sft":
            cfg["trainer_class"] = "SFTTrainer"
            cfg["training_args"]["completion_only_loss"] = True
            cfg["training_args"]["packing"] = False
        elif stage == "dpo":
            cfg["trainer_class"] = "DPOTrainer"
            cfg["training_args"]["beta"] = dpo_beta
            cfg["training_args"]["loss_type"] = "sigmoid"
            cfg["training_args"]["max_prompt_length"] = int(max_seq_len * 0.85)
            cfg["training_args"]["precompute_ref_log_probs"] = False
        else:
            cfg["trainer_class"] = "GRPOTrainer"
            cfg["training_args"]["num_generations"] = grpo_num_generations
            cfg["training_args"]["max_prompt_length"] = int(max_seq_len * 0.80)
            cfg["training_args"]["max_completion_length"] = 512
            cfg["training_args"]["beta"] = 0.04
        return cfg

    if framework == "axolotl":
        cfg = {
            "base_model": spec.hf_model_id,
            "model_type": "AutoModelForCausalLM",
            "tokenizer_type": "AutoTokenizer",
            "load_in_8bit": False,
            "load_in_4bit": precision == "qlora_nf4",
            "adapter": "qlora" if precision == "qlora_nf4" else "lora",
            "lora_r": rank,
            "lora_alpha": alpha,
            "lora_dropout": lora_dropout,
            "lora_target_modules": target_modules,
            "sequence_len": max_seq_len,
            "sample_packing": False,
            "pad_to_sequence_len": False,
            "train_on_inputs": False,
            "bf16": "auto",
            "tf32": True,
            "flash_attention": True,
            "gradient_checkpointing": True,
            "gradient_checkpointing_kwargs": {"use_reentrant": False},
            "micro_batch_size": micro_batch_size,
            "gradient_accumulation_steps": grad_accum_steps,
            "num_epochs": num_epochs,
            "optimizer": "paged_adamw_8bit",
            "lr_scheduler": "cosine",
            "learning_rate": learning_rate,
            "warmup_ratio": 0.05,
            "output_dir": output_dir,
            "seed": seed,
            "datasets": [{"path": train_file, "type": "chat_template"}],
            "test_datasets": [{"path": val_file, "type": "chat_template"}],
        }
        if stage == "dpo":
            cfg["rl"] = "dpo"
            cfg["rl_beta"] = dpo_beta
            cfg["datasets"] = [{"path": train_file, "type": "chatml.argilla"}]
        elif stage == "grpo":
            cfg["rl"] = "grpo"
            cfg["trl"] = {"num_generations": grpo_num_generations, "beta": 0.04}
        return cfg

    # Unsloth config
    return {
        "fast_language_model": {
            "model_name": spec.hf_model_id,
            "max_seq_length": max_seq_len,
            "dtype": "bfloat16",
            "load_in_4bit": precision == "qlora_nf4",
        },
        "get_peft_model": {
            "r": rank,
            "lora_alpha": alpha,
            "lora_dropout": 0.0,  # Unsloth kernel optimization requires dropout == 0
            "target_modules": target_modules,
            "use_gradient_checkpointing": "unsloth",
            "random_state": seed,
        },
        "stage": stage,
        "train_file": train_file,
        "val_file": val_file,
        "output_dir": output_dir,
        "learning_rate": learning_rate,
        "micro_batch_size": micro_batch_size,
        "grad_accum_steps": grad_accum_steps,
        "num_epochs": num_epochs,
        "dpo_beta": dpo_beta if stage == "dpo" else None,
        "grpo_num_generations": grpo_num_generations if stage == "grpo" else None,
    }


def write_manifest(manifest: dict[str, Any], out_path: Path) -> Path:
    """Write a generated manifest as YAML (`.yaml`/`.yml`) or JSON."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix.lower() in {".yaml", ".yml"}:
        out_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    else:
        out_path.write_text(json.dumps(manifest, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model",
        choices=sorted(MODEL_CATALOG.keys()),
        default="gemma-4-26b-a4b",
        help="Target model key (default: gemma-4-26b-a4b)",
    )
    parser.add_argument("--stage", choices=sorted(VALID_STAGES), default="sft")
    parser.add_argument("--framework", choices=sorted(VALID_FRAMEWORKS), default="trl")
    parser.add_argument("--precision", choices=sorted(VALID_PRECISIONS), default="bf16")
    parser.add_argument("--serving-quant", choices=sorted(VALID_SERVING_QUANTS), default="fp8")
    parser.add_argument("--baseline-eval-quant", choices=sorted(VALID_SERVING_QUANTS), default=None)
    parser.add_argument("--lora-rank", type=int, default=None)
    parser.add_argument("--max-seq-len", type=int, default=8192)
    parser.add_argument("--num-gpus", type=int, default=1, help="1 = Split Mode (GPU 1), 2 = Dual GPU")
    parser.add_argument("--dataset-dir", default="data/flywheel_stage3b")
    parser.add_argument("--output-dir", default="artifacts/loras")
    parser.add_argument(
        "--out", type=Path, default=None, help="Optional file to write manifest (.yaml/.json)"
    )
    args = parser.parse_args(argv)

    manifest = build_training_manifest(
        args.model,
        stage=args.stage,
        framework=args.framework,
        precision=args.precision,
        serving_quant=args.serving_quant,
        baseline_eval_quant=args.baseline_eval_quant,
        lora_rank=args.lora_rank,
        max_seq_len=args.max_seq_len,
        num_gpus=args.num_gpus,
        dataset_dir=args.dataset_dir,
        output_dir=args.output_dir,
    )
    if args.out is not None:
        write_manifest(manifest, args.out)
    else:
        print(yaml.safe_dump(manifest, sort_keys=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
