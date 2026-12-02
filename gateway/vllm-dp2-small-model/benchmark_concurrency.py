"""Async Concurrency Load-Tester for Dual-RTX-PRO-6000 DP=2 Serving Stack.

Simulates 10, 50, 100, and 200 concurrent MTGA Coach players sending realistic
prefix-cached match prompts:
  - Shared global ``system_prompt`` prefix (ActionPlanner tactical rules)
  - Per-player stable match prefix (deck inventory + seen Oracle rules + playbook)
  - Volatile per-turn tail (turn number, life, stack, legal OPTIONS menu)

Measures per concurrency tier:
  - TTFT p50 / p95 / p99 (true streaming first-token arrival)
  - Total completion latency p50 / p95 / p99
  - Aggregate output tok/s & per-request median tok/s
  - First-token timeout rate, request timeout rate, HTTP error rate
  - Optional vLLM ``/metrics`` prefix-cache hit-rate delta

Safety guards:
  - Refuses ``api.mtgacoach.com`` unless ``--allow-production`` is explicitly passed.
  - Supports ``--dry-run`` deterministic local self-test mode (zero network traffic).
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import dataclasses
import http.client
import json
import math
import random
import ssl
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_CONCURRENCY_LEVELS = (10, 50, 100, 200)
PRODUCTION_HOST_SUBSTRING = "api.mtgacoach.com"

# ---------------------------------------------------------------------------
# Realistic MTGA Coach Prompt Generator (Shared System + Stable Match + Volatile Tail)
# ---------------------------------------------------------------------------

_BASE_SYSTEM_PROMPT = (
    "You are an expert MTG Arena tactical decision planner. "
    "Choose one legal action from OPTIONS and output ONLY JSON: "
    '{"option_ids": ["<id>", ...], "reasoning": "<one short sentence>"}. '
    "Never pick 'cannot auto-pay' options; [OK] options are Arena-confirmed payable. "
    "Evaluate combat math, instant-speed interaction, stack resolution order, "
    "commander recovery, ward costs, and open opponent mana before committing.\n"
)

_TACTICAL_RULE_CHUNK = (
    "- STACK: top resolves first; evaluate responding before removal resolves.\n"
    "- DESTRUCTIVE TARGETING: verify controller seat ID before choosing a target.\n"
    "- LANDFALL & SEQUENCING: play landfall enablers before land drops when affordable.\n"
    "- COMBAT RECOVERY: compare board state after earliest feasible recast and tax.\n"
)

_DECK_REFERENCE_CHUNK = (
    "Card rule reference: Llanowar Elves {G} Creature 1/1 {T}: Add {G}. "
    "Swords to Plowshares {W} Instant: Exile target creature; its controller gains life equal to its power. "
    "Counterspell {U}{U} Instant: Counter target spell. "
    "Sheoldred, the Apocalypse {2}{B}{B} Creature 4/5 Deathtouch; draw life gain/loss trigger.\n"
)


def build_shared_system_prompt(*, approx_tokens: int = 1200) -> str:
    """Build a deterministic shared system prompt sized to ``approx_tokens``."""
    target_chars = max(len(_BASE_SYSTEM_PROMPT), approx_tokens * 4)
    chunks = [_BASE_SYSTEM_PROMPT]
    while sum(len(c) for c in chunks) < target_chars:
        chunks.append(_TACTICAL_RULE_CHUNK)
    return "".join(chunks)[:target_chars]


def build_player_match_prefix(player_idx: int, *, approx_tokens: int = 1800) -> str:
    """Build a per-player stable match prefix (deck + playbook + seen rules) cached across turns."""
    archetypes = ("Brawl Ramp", "Standard Midrange", "Historic Control", "Limited Aggro")
    archetype = archetypes[player_idx % len(archetypes)]
    header = (
        f"MATCH CONTEXT (player_slot={player_idx}, format={archetype}):\n"
        f"DECK PLAYBOOK: Maintain tempo, hold instant-speed removal for key threats, "
        f"preserve mana engines, and avoid walking into open-mana sweepers.\n"
        f"SEEN CARDS THIS GAME (append-only prefix):\n"
    )
    target_chars = max(len(header), approx_tokens * 4)
    chunks = [header]
    line_idx = 0
    while sum(len(c) for c in chunks) < target_chars:
        chunks.append(f"[{player_idx}:{line_idx}] {_DECK_REFERENCE_CHUNK}")
        line_idx += 1
    return "".join(chunks)[:target_chars]


def build_volatile_turn_tail(player_idx: int, turn_idx: int) -> str:
    """Build the short volatile per-turn update appended after the cached match prefix."""
    turn_num = 3 + turn_idx
    my_life = max(4, 20 - (player_idx % 5) - turn_idx * 2)
    opp_life = max(3, 20 - ((player_idx * 3) % 7) - turn_idx * 2)
    return (
        f"\n--- VOLATILE TURN UPDATE ---\n"
        f"Turn {turn_num} | Main1 | You: {my_life} life, 4 untapped lands | "
        f"Opponent: {opp_life} life, 2 untapped lands (open mana)\n"
        f"Battlefield: You control Llanowar Elves (1/1); Opponent controls Sheoldred (4/5).\n"
        f"PENDING DECISION: ActionsAvailable\n"
        f"Choose at least 1 and at most 1 option(s).\n"
        f"OPTIONS:\n"
        f"  idx:0 — Cast Swords to Plowshares [OK]\n"
        f"  idx:1 — Cast Cultivate [OK]\n"
        f"  pass — Pass priority\n"
    )


# ---------------------------------------------------------------------------
# Request Result & Statistics Calculation
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class RequestSample:
    """Timing & outcome record for one simulated MTGA decision request."""

    player_idx: int
    turn_idx: int
    ok: bool
    ttft_s: float
    total_s: float
    output_tokens: int
    error_kind: str = ""  # "", "first_token_timeout", "timeout", "http_error", "network_error"
    status_code: int = 200
    prefix_cache_warm: bool = False


def percentile(sorted_values: list[float], q: float) -> float:
    """Compute exact nearest-rank percentile ``q`` in ``[0, 1]`` on a sorted list."""
    if not sorted_values:
        return 0.0
    idx = min(max(math.ceil(q * len(sorted_values)) - 1, 0), len(sorted_values) - 1)
    return float(sorted_values[idx])


def summarize_tier(
    *,
    concurrency: int,
    turns_per_player: int,
    samples: list[RequestSample],
    wall_s: float,
    ttft_p95_sla_s: float = 0.50,
    total_p95_sla_s: float = 3.50,
    max_error_rate_sla: float = 0.0,
    prefix_cache_delta: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Aggregate latency, throughput, error counts, and SLA verdict for one concurrency tier."""
    total = len(samples)
    ok_samples = [s for s in samples if s.ok]
    failed = total - len(ok_samples)
    ft_timeouts = sum(1 for s in samples if s.error_kind == "first_token_timeout")
    req_timeouts = sum(1 for s in samples if s.error_kind == "timeout")
    http_errors = sum(1 for s in samples if s.error_kind in {"http_error", "network_error"})
    error_rate = (failed / total) if total else 0.0

    ttfts = sorted(s.ttft_s for s in ok_samples)
    warm_ttfts = sorted(s.ttft_s for s in ok_samples if s.prefix_cache_warm)
    totals = sorted(s.total_s for s in ok_samples)
    total_out_tokens = sum(s.output_tokens for s in ok_samples)
    per_req_tps = sorted(
        (s.output_tokens / max(1e-6, s.total_s - s.ttft_s)) for s in ok_samples if s.output_tokens > 0
    )

    ttft_p95 = percentile(ttfts, 0.95)
    total_p95 = percentile(totals, 0.95)
    sla_pass = (
        len(ok_samples) > 0
        and error_rate <= max_error_rate_sla
        and ttft_p95 <= ttft_p95_sla_s
        and total_p95 <= total_p95_sla_s
    )

    summary: dict[str, Any] = {
        "concurrency": concurrency,
        "turns_per_player": turns_per_player,
        "total_requests": total,
        "succeeded": len(ok_samples),
        "failed": failed,
        "first_token_timeouts": ft_timeouts,
        "request_timeouts": req_timeouts,
        "http_or_network_errors": http_errors,
        "error_rate": round(error_rate, 5),
        "wall_seconds": round(wall_s, 4),
        "requests_per_second": round(len(ok_samples) / max(1e-6, wall_s), 2),
        "output_tokens_total": total_out_tokens,
        "aggregate_tok_per_s": round(total_out_tokens / max(1e-6, wall_s), 1),
        "per_request_tok_per_s_median": round(statistics.median(per_req_tps), 1) if per_req_tps else 0.0,
        "ttft_s": {
            "p50": round(percentile(ttfts, 0.50), 4),
            "p95": round(ttft_p95, 4),
            "p99": round(percentile(ttfts, 0.99), 4),
            "max": round(max(ttfts), 4) if ttfts else 0.0,
            "mean": round(statistics.fmean(ttfts), 4) if ttfts else 0.0,
            "warm_p50": round(percentile(warm_ttfts, 0.50), 4),
            "warm_p95": round(percentile(warm_ttfts, 0.95), 4),
        },
        "total_latency_s": {
            "p50": round(percentile(totals, 0.50), 4),
            "p95": round(total_p95, 4),
            "p99": round(percentile(totals, 0.99), 4),
            "max": round(max(totals), 4) if totals else 0.0,
            "mean": round(statistics.fmean(totals), 4) if totals else 0.0,
        },
        "sla_verdict": "PASS" if sla_pass else "FAIL",
        "sla_thresholds": {
            "ttft_p95_s": ttft_p95_sla_s,
            "total_p95_s": total_p95_sla_s,
            "max_error_rate": max_error_rate_sla,
        },
    }
    if prefix_cache_delta is not None:
        summary["prefix_cache_delta"] = prefix_cache_delta
    return summary


# ---------------------------------------------------------------------------
# Streaming HTTP Client (Stdlib, True SSE TTFT) & Dry-Run Simulator
# ---------------------------------------------------------------------------


def _stream_openai_chat_sync(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_message: str,
    max_tokens: int,
    first_token_timeout_s: float,
    request_timeout_s: float,
    player_idx: int,
    turn_idx: int,
) -> RequestSample:
    """Execute one streaming ``/chat/completions`` SSE request and measure exact TTFT."""
    parsed = urllib.parse.urlparse(base_url.rstrip("/") + "/chat/completions")
    is_https = parsed.scheme == "https"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if is_https else 80)
    path = parsed.path or "/v1/chat/completions"

    body = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "stream": True,
        }
    ).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {api_key}",
    }

    started = time.monotonic()
    conn: http.client.HTTPConnection | None = None
    first_token_at: float | None = None
    chunks_seen = 0
    usage_tokens = 0
    try:
        if is_https:
            conn = http.client.HTTPSConnection(
                host,
                port,
                timeout=min(first_token_timeout_s, request_timeout_s),
                context=ssl.create_default_context(),
            )
        else:
            conn = http.client.HTTPConnection(
                host,
                port,
                timeout=min(first_token_timeout_s, request_timeout_s),
            )
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        if resp.status >= 400:
            resp.read()
            return RequestSample(
                player_idx=player_idx,
                turn_idx=turn_idx,
                ok=False,
                ttft_s=0.0,
                total_s=time.monotonic() - started,
                output_tokens=0,
                error_kind="http_error",
                status_code=resp.status,
                prefix_cache_warm=(turn_idx > 0),
            )

        while True:
            elapsed = time.monotonic() - started
            if first_token_at is None and elapsed > first_token_timeout_s:
                return RequestSample(
                    player_idx=player_idx,
                    turn_idx=turn_idx,
                    ok=False,
                    ttft_s=elapsed,
                    total_s=elapsed,
                    output_tokens=chunks_seen,
                    error_kind="first_token_timeout",
                    status_code=resp.status,
                    prefix_cache_warm=(turn_idx > 0),
                )
            if elapsed > request_timeout_s:
                return RequestSample(
                    player_idx=player_idx,
                    turn_idx=turn_idx,
                    ok=False,
                    ttft_s=(first_token_at - started) if first_token_at is not None else elapsed,
                    total_s=elapsed,
                    output_tokens=usage_tokens or chunks_seen,
                    error_kind="timeout",
                    status_code=resp.status,
                    prefix_cache_warm=(turn_idx > 0),
                )

            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="ignore").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                event = json.loads(payload)
            except json.JSONDecodeError:
                continue
            usage = event.get("usage")
            if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), int):
                usage_tokens = int(usage["completion_tokens"])
            choices = event.get("choices") or []
            if choices and isinstance(choices[0], dict):
                delta = choices[0].get("delta") or {}
                token_text = delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning")
                if token_text:
                    if first_token_at is None:
                        first_token_at = time.monotonic()
                        # Relax socket read timeout once first token arrives.
                        if conn.sock is not None:
                            rem = max(0.5, request_timeout_s - (first_token_at - started))
                            conn.sock.settimeout(rem)
                    chunks_seen += 1

        total_s = time.monotonic() - started
        ttft_s = (first_token_at - started) if first_token_at is not None else total_s
        return RequestSample(
            player_idx=player_idx,
            turn_idx=turn_idx,
            ok=(first_token_at is not None),
            ttft_s=ttft_s,
            total_s=total_s,
            output_tokens=usage_tokens or max(1, chunks_seen),
            error_kind="" if first_token_at is not None else "http_error",
            status_code=resp.status,
            prefix_cache_warm=(turn_idx > 0),
        )
    except TimeoutError:
        elapsed = time.monotonic() - started
        kind = "first_token_timeout" if first_token_at is None else "timeout"
        return RequestSample(
            player_idx=player_idx,
            turn_idx=turn_idx,
            ok=False,
            ttft_s=elapsed if first_token_at is None else (first_token_at - started),
            total_s=elapsed,
            output_tokens=chunks_seen,
            error_kind=kind,
            status_code=0,
            prefix_cache_warm=(turn_idx > 0),
        )
    except OSError:
        return RequestSample(
            player_idx=player_idx,
            turn_idx=turn_idx,
            ok=False,
            ttft_s=0.0,
            total_s=time.monotonic() - started,
            output_tokens=0,
            error_kind="network_error",
            status_code=0,
            prefix_cache_warm=(turn_idx > 0),
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _read_vllm_prefix_metrics(base_url: str) -> dict[str, float] | None:
    metrics_url = base_url.rstrip("/").removesuffix("/v1") + "/metrics"
    try:
        with urllib.request.urlopen(metrics_url, timeout=4.0) as resp:
            text = resp.read().decode("utf-8", errors="ignore")
    except (urllib.error.URLError, OSError):
        return None
    hits = 0.0
    queries = 0.0
    found = False
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        if line.startswith("vllm:prefix_cache_hits_total"):
            try:
                hits += float(line.rsplit(" ", 1)[-1])
                found = True
            except ValueError:
                pass
        elif line.startswith("vllm:prefix_cache_queries_total"):
            try:
                queries += float(line.rsplit(" ", 1)[-1])
                found = True
            except ValueError:
                pass
    return {"hits": hits, "queries": queries} if found else None


async def _simulate_dry_run_request(
    *,
    player_idx: int,
    turn_idx: int,
    concurrency: int,
    max_tokens: int,
    rng: random.Random,
    simulated_capacity: int = 256,
    first_token_timeout_s: float = 8.0,
    request_timeout_s: float = 15.0,
) -> RequestSample:
    """Deterministic zero-network Blackwell DP=2 simulation for ``--dry-run`` self-testing."""
    # Yield briefly to exercise real asyncio concurrency scheduling.
    await asyncio.sleep(0.0)
    warm = turn_idx > 0
    # Model realistic prefix-cached DP=2 Blackwell Gemma-4-26B-A4B FP8 latency curves.
    load_ratio = concurrency / float(max(1, simulated_capacity))
    queue_penalty = 0.0 if load_ratio <= 1.0 else (load_ratio - 1.0) * 1.4
    base_ttft = (0.045 if warm else 0.145) * (1.0 + 0.65 * min(load_ratio, 1.0)) + queue_penalty
    ttft_s = max(0.015, base_ttft + rng.uniform(-0.01, 0.025))

    out_tokens = min(max_tokens, rng.randint(64, min(max_tokens, 180)))
    # Per-stream decode speed scales gracefully with batch size on 4B active MoE Blackwell GDDR7.
    per_stream_tps = max(35.0, 165.0 / (1.0 + 0.85 * load_ratio))
    decode_s = out_tokens / per_stream_tps
    total_s = ttft_s + decode_s

    if ttft_s > first_token_timeout_s:
        return RequestSample(
            player_idx=player_idx,
            turn_idx=turn_idx,
            ok=False,
            ttft_s=first_token_timeout_s,
            total_s=first_token_timeout_s,
            output_tokens=0,
            error_kind="first_token_timeout",
            status_code=504,
            prefix_cache_warm=warm,
        )
    if total_s > request_timeout_s:
        return RequestSample(
            player_idx=player_idx,
            turn_idx=turn_idx,
            ok=False,
            ttft_s=ttft_s,
            total_s=request_timeout_s,
            output_tokens=int((request_timeout_s - ttft_s) * per_stream_tps),
            error_kind="timeout",
            status_code=504,
            prefix_cache_warm=warm,
        )
    return RequestSample(
        player_idx=player_idx,
        turn_idx=turn_idx,
        ok=True,
        ttft_s=ttft_s,
        total_s=total_s,
        output_tokens=out_tokens,
        error_kind="",
        status_code=200,
        prefix_cache_warm=warm,
    )


async def run_concurrency_tier(
    *,
    concurrency: int,
    turns_per_player: int,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt_tokens: int = 1200,
    match_prefix_tokens: int = 1800,
    max_tokens: int = 256,
    first_token_timeout_s: float = 8.0,
    request_timeout_s: float = 15.0,
    dry_run: bool = False,
    seed: int = 20261201,
    simulated_capacity: int = 256,
    check_metrics: bool = False,
    ttft_p95_sla_s: float = 0.50,
    total_p95_sla_s: float = 3.50,
) -> dict[str, Any]:
    """Run one full concurrent player tier and return its structured latency/throughput summary."""
    shared_system = build_shared_system_prompt(approx_tokens=system_prompt_tokens)
    before_metrics = _read_vllm_prefix_metrics(base_url) if (check_metrics and not dry_run) else None

    wall_start = time.perf_counter()
    samples: list[RequestSample] = []

    if dry_run:
        rng_master = random.Random(seed + concurrency * 1009)

        async def _sim_player(pidx: int) -> list[RequestSample]:
            # Exercise real prompt generation so prefix lengths & structures are verified in dry-run!
            match_prefix = build_player_match_prefix(pidx, approx_tokens=match_prefix_tokens)
            player_rng = random.Random(rng_master.randint(0, 2**31 - 1))
            out: list[RequestSample] = []
            for tidx in range(turns_per_player):
                _ = match_prefix + build_volatile_turn_tail(pidx, tidx)
                out.append(
                    await _simulate_dry_run_request(
                        player_idx=pidx,
                        turn_idx=tidx,
                        concurrency=concurrency,
                        max_tokens=max_tokens,
                        rng=player_rng,
                        simulated_capacity=simulated_capacity,
                        first_token_timeout_s=first_token_timeout_s,
                        request_timeout_s=request_timeout_s,
                    )
                )
            return out

        nested = await asyncio.gather(*(_sim_player(p) for p in range(concurrency)))
        for group in nested:
            samples.extend(group)
        # Use simulated wall time proportional to worst simulated player stream for realistic tok/s math.
        per_player_walls = [sum(s.total_s for s in group) for group in nested if group]
        wall_s = max(per_player_walls) if per_player_walls else (time.perf_counter() - wall_start)
    else:
        loop = asyncio.get_running_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(16, concurrency)) as pool:

            async def _live_player(pidx: int) -> list[RequestSample]:
                match_prefix = build_player_match_prefix(pidx, approx_tokens=match_prefix_tokens)
                out: list[RequestSample] = []
                for tidx in range(turns_per_player):
                    user_msg = match_prefix + build_volatile_turn_tail(pidx, tidx)
                    sample = await loop.run_in_executor(
                        pool,
                        lambda msg=user_msg, t=tidx: _stream_openai_chat_sync(
                            base_url=base_url,
                            api_key=api_key,
                            model=model,
                            system_prompt=shared_system,
                            user_message=msg,
                            max_tokens=max_tokens,
                            first_token_timeout_s=first_token_timeout_s,
                            request_timeout_s=request_timeout_s,
                            player_idx=pidx,
                            turn_idx=t,
                        ),
                    )
                    out.append(sample)
                return out

            nested = await asyncio.gather(*(_live_player(p) for p in range(concurrency)))
            for group in nested:
                samples.extend(group)
        wall_s = time.perf_counter() - wall_start

    prefix_delta: dict[str, float] | None = None
    if before_metrics is not None:
        after_metrics = _read_vllm_prefix_metrics(base_url)
        if after_metrics is not None:
            dq = max(0.0, after_metrics["queries"] - before_metrics["queries"])
            dh = max(0.0, after_metrics["hits"] - before_metrics["hits"])
            prefix_delta = {
                "queries_delta": dq,
                "hits_delta": dh,
                "hit_rate": round(dh / dq, 4) if dq > 0 else 0.0,
            }

    return summarize_tier(
        concurrency=concurrency,
        turns_per_player=turns_per_player,
        samples=samples,
        wall_s=wall_s,
        ttft_p95_sla_s=ttft_p95_sla_s,
        total_p95_sla_s=total_p95_sla_s,
        prefix_cache_delta=prefix_delta,
    )


async def run_benchmark_suite(
    *,
    concurrency_levels: list[int] | tuple[int, ...] = DEFAULT_CONCURRENCY_LEVELS,
    turns_per_player: int = 3,
    base_url: str = "http://127.0.0.1:8010/v1",
    api_key: str = "none",
    model: str = "coach-canary",
    system_prompt_tokens: int = 1200,
    match_prefix_tokens: int = 1800,
    max_tokens: int = 256,
    first_token_timeout_s: float = 8.0,
    request_timeout_s: float = 15.0,
    dry_run: bool = False,
    allow_production: bool = False,
    seed: int = 20261201,
    simulated_capacity: int = 256,
    check_metrics: bool = False,
    ttft_p95_sla_s: float = 0.50,
    total_p95_sla_s: float = 3.50,
) -> dict[str, Any]:
    """Run all configured concurrency tiers sequentially and return a structured benchmark report."""
    if not dry_run and not allow_production and PRODUCTION_HOST_SUBSTRING in base_url.lower():
        raise ValueError(f"refusing to load-test production gateway {base_url!r} without --allow-production")
    if not concurrency_levels or any(c < 1 for c in concurrency_levels):
        raise ValueError("concurrency_levels must contain positive integers")
    if turns_per_player < 1:
        raise ValueError("turns_per_player must be >= 1")

    tiers: list[dict[str, Any]] = []
    for level in concurrency_levels:
        tiers.append(
            await run_concurrency_tier(
                concurrency=level,
                turns_per_player=turns_per_player,
                base_url=base_url,
                api_key=api_key,
                model=model,
                system_prompt_tokens=system_prompt_tokens,
                match_prefix_tokens=match_prefix_tokens,
                max_tokens=max_tokens,
                first_token_timeout_s=first_token_timeout_s,
                request_timeout_s=request_timeout_s,
                dry_run=dry_run,
                seed=seed,
                simulated_capacity=simulated_capacity,
                check_metrics=check_metrics,
                ttft_p95_sla_s=ttft_p95_sla_s,
                total_p95_sla_s=total_p95_sla_s,
            )
        )

    return {
        "mode": "dry_run" if dry_run else "live",
        "base_url": base_url,
        "model": model,
        "turns_per_player": turns_per_player,
        "system_prompt_tokens": system_prompt_tokens,
        "match_prefix_tokens": match_prefix_tokens,
        "max_tokens": max_tokens,
        "tiers": tiers,
        "all_tiers_pass": all(t["sla_verdict"] == "PASS" for t in tiers),
    }


def render_table(report: dict[str, Any]) -> str:
    """Format a compact ASCII summary table of all concurrency tiers."""
    lines = [
        f"Concurrency Load Test ({report['mode']}) — model={report['model']} url={report['base_url']}",
        (
            f"{'Conc':>6} {'Reqs':>6} {'Err%':>7} {'TTFT p50':>10} {'TTFT p95':>10} "
            f"{'TTFT p99':>10} {'Tot p50':>9} {'Tot p95':>9} {'Agg tok/s':>10} {'SLA':>6}"
        ),
    ]
    for tier in report["tiers"]:
        ttft = tier["ttft_s"]
        tot = tier["total_latency_s"]
        lines.append(
            f"{tier['concurrency']:>6} {tier['total_requests']:>6} {tier['error_rate'] * 100:>6.2f}% "
            f"{ttft['p50']:>9.3f}s {ttft['p95']:>9.3f}s {ttft['p99']:>9.3f}s "
            f"{tot['p50']:>8.3f}s {tot['p95']:>8.3f}s {tier['aggregate_tok_per_s']:>10.1f} "
            f"{tier['sla_verdict']:>6}"
        )
    return "\n".join(lines)


def _parse_concurrency_levels(raw: str) -> list[int]:
    levels = [int(part.strip()) for part in raw.split(",") if part.strip()]
    if not levels or any(c < 1 for c in levels):
        raise argparse.ArgumentTypeError("concurrency levels must be comma-separated positive integers")
    return levels


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8010/v1")
    parser.add_argument("--api-key", default="none")
    parser.add_argument("--model", default="coach-canary")
    parser.add_argument(
        "--concurrency-levels",
        type=_parse_concurrency_levels,
        default=list(DEFAULT_CONCURRENCY_LEVELS),
        help="Comma-separated concurrent player counts (default: 10,50,100,200)",
    )
    parser.add_argument("--turns-per-player", type=int, default=3)
    parser.add_argument("--system-prompt-tokens", type=int, default=1200)
    parser.add_argument("--match-prefix-tokens", type=int, default=1800)
    parser.add_argument("--max-tokens", type=int, default=256)
    parser.add_argument("--first-token-timeout", type=float, default=8.0)
    parser.add_argument("--request-timeout", type=float, default=15.0)
    parser.add_argument("--ttft-p95-sla", type=float, default=0.50)
    parser.add_argument("--total-p95-sla", type=float, default=3.50)
    parser.add_argument("--check-metrics", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Deterministic local self-test (no network)")
    parser.add_argument("--allow-production", action="store_true")
    parser.add_argument("--seed", type=int, default=20261201)
    parser.add_argument("--format", choices=("table", "json"), default="table")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = asyncio.run(
        run_benchmark_suite(
            concurrency_levels=args.concurrency_levels,
            turns_per_player=args.turns_per_player,
            base_url=args.base_url,
            api_key=args.api_key,
            model=args.model,
            system_prompt_tokens=args.system_prompt_tokens,
            match_prefix_tokens=args.match_prefix_tokens,
            max_tokens=args.max_tokens,
            first_token_timeout_s=args.first_token_timeout,
            request_timeout_s=args.request_timeout,
            dry_run=args.dry_run,
            allow_production=args.allow_production,
            seed=args.seed,
            check_metrics=args.check_metrics,
            ttft_p95_sla_s=args.ttft_p95_sla,
            total_p95_sla_s=args.total_p95_sla,
        )
    )
    rendered = json.dumps(report, indent=2) if args.format == "json" else render_table(report)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["all_tiers_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
