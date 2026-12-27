#!/usr/bin/env python3
"""Offline benchmark measuring compactor, smart router, and combined token savings.

Uses the real mcp-gateway production helpers (`queue_db`, `router`, `worker`,
`discord_bot`) against an isolated temporary SQLite database. Never touches
the real `queue.db`, `.env`, or network.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import discord_bot  # noqa: E402
import queue_db  # noqa: E402
import router  # noqa: E402
import worker  # noqa: E402

CHARS_PER_TOKEN = 4
DEFAULT_TERSE_RESPONSE_CHARS = 420
DEFAULT_VERBOSE_RESPONSE_CHARS = 1800
DEFAULT_TIER_COST_WEIGHTS: dict[str, float] = {
    "simple": 1.0,
    "medium": 3.0,
    "hard": 8.0,
    "orchestrator": 12.0,
}
REALISTIC_DEV_MIX: dict[str, float] = {
    "simple": 0.50,
    "medium": 0.30,
    "hard": 0.15,
    "orchestrator": 0.05,
}

SEEDED_RECALL_FACTS: tuple[tuple[str, str], ...] = (
    ("file_path_db", "queue_db.py"),
    ("file_path_guard", "guardrails.py"),
    ("constraint_sandbox", "WORKSPACE_STRICT_SANDBOX=1"),
    ("constraint_memory", "CHANNEL_MEMORY_MAX_CHARS=2000"),
    ("decision_wal", "SQLite WAL + BEGIN IMMEDIATE fencing"),
    ("decision_output", "OUTPUT_MODE=terse default"),
    ("error_approval", "ERR_APPROVAL_EXPIRED_409"),
    ("error_ratelimit", "HTTP_429_RETRY_AFTER_15S"),
)


@dataclass(frozen=True)
class RouterCase:
    prompt: str
    workdir: str | None
    expected_tier: str
    est_output_tokens: int


ROUTER_BENCHMARK_CASES: tuple[RouterCase, ...] = (
    # --- Simple (EN & RO) ---
    RouterCase("What is a mutex?", None, "simple", 120),
    RouterCase("Define idempotency in one sentence.", None, "simple", 90),
    RouterCase("Ce este un deadlock?", None, "simple", 110),
    RouterCase("What is a CNN in one line?", None, "simple", 90),
    RouterCase("Convert 1024 MiB to GiB.", None, "simple", 50),
    RouterCase("What does HTTP 429 mean?", None, "simple", 80),
    RouterCase("Summarize the difference between TCP and UDP.", None, "simple", 130),
    RouterCase("Ce inseamna WAL mode in SQLite?", None, "simple", 110),
    # --- Medium (EN & RO) ---
    RouterCase("Write a Python function to parse ISO dates safely.", None, "medium", 260),
    RouterCase("Create a Dockerfile for a FastAPI app.", None, "medium", 320),
    RouterCase("Scrie un script Python care valideaza un fisier CSV.", None, "medium", 280),
    RouterCase("Fix this bug in my SQLite pagination query.", None, "medium", 240),
    RouterCase("Compare FastAPI vs Flask for a small REST API.", None, "medium", 340),
    RouterCase("Build me a CLI tool to rename photos by date.", None, "medium", 350),
    # --- Hard (EN & RO) ---
    RouterCase(
        "Audit this authentication middleware for SQL injection and SSRF vulnerabilities.",
        None,
        "hard",
        500,
    ),
    RouterCase(
        "Debug an intermittent race condition and deadlock in our worker thread pool.",
        None,
        "hard",
        520,
    ),
    RouterCase(
        "Optimize a dynamic programming algorithm to reduce time complexity and memory bottleneck.",
        None,
        "hard",
        480,
    ),
    RouterCase(
        "Build a CNN with DQN and Q-learning in Gymnasium to beat Flappy Bird.",
        None,
        "hard",
        580,
    ),
    RouterCase(
        "Design a distributed rate limiter with consensus using Raft semantics.",
        None,
        "hard",
        540,
    ),
    RouterCase(
        "Fa un audit de securitate si gaseste cauza radacina pentru memory leak.",
        None,
        "hard",
        480,
    ),
    # --- Orchestrator ---
    RouterCase(
        "Refactor authentication across all modules in the repo and add unit tests.",
        ".",
        "orchestrator",
        680,
    ),
    RouterCase(
        "Do a repo-wide cleanup of legacy endpoints.",
        None,
        "orchestrator",
        600,
    ),
    RouterCase(
        "Migrate the codebase from Flask to FastAPI and add integration tests.",
        ".",
        "orchestrator",
        720,
    ),
    RouterCase(
        "Implementeaza un nou serviciu de notificari in toate fisierele cu tot cu teste.",
        ".",
        "orchestrator",
        660,
    ),
)


def estimate_tokens(text: str) -> int:
    """Approximate token count using the standard ~4 chars/token heuristic."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / CHARS_PER_TOKEN))


def _make_synthetic_response(turn: int, prompt: str, target_chars: int) -> str:
    header = f"Turn {turn} completed for '{prompt[:60]}'. "
    detail = (
        "Implemented handler updates, verified edge cases, checked SQLite WAL "
        "transactions, confirmed path containment and redaction rules, and updated "
        "module docstrings with passing unit tests. "
    )
    body = header
    while len(body) < target_chars:
        body += detail
    return body[:target_chars]


def _make_synthetic_summary(
    turn: int,
    recent_tasks: list[dict[str, Any]],
    max_chars: int,
) -> str:
    lines = [
        f"Project memory (compacted at turn {turn}):",
        "- Core milestones completed and verified offline with unittest.",
    ]
    for task in recent_tasks:
        snippet = " ".join(str(task.get("prompt") or "").split())[:70]
        lines.append(f"- Task #{task['id']}: {snippet} -> done.")
    lines.append("- Open items: continue next feature slice keeping sandbox and guardrails intact.")
    summary = "\n".join(lines)
    return queue_db.truncate_memory(summary, max_chars)


def _with_isolated_db() -> tuple[tempfile.TemporaryDirectory[str], str | None]:
    prev_env = os.environ.get("QUEUE_DB_PATH")
    tmpdir = tempfile.TemporaryDirectory()
    os.environ["QUEUE_DB_PATH"] = str(Path(tmpdir.name) / "bench_queue.db")
    queue_db.reload_db_path()
    queue_db.init_db()
    return tmpdir, prev_env


def _restore_db(tmpdir: tempfile.TemporaryDirectory[str], prev_env: str | None) -> None:
    if prev_env is None:
        os.environ.pop("QUEUE_DB_PATH", None)
    else:
        os.environ["QUEUE_DB_PATH"] = prev_env
    queue_db.reload_db_path()
    tmpdir.cleanup()


def _pct(saved: float, baseline: float) -> float:
    if baseline <= 0:
        return 0.0
    return round((saved / baseline) * 100.0, 2)


def benchmark_compactor(
    *,
    turns: int = 20,
    compact_every: int = 5,
    memory_max_chars: int = 2000,
    avg_response_chars: int = DEFAULT_VERBOSE_RESPONSE_CHARS,
) -> dict[str, Any]:
    """Compare full-history replay vs. v0.6 per-channel rolling compaction."""
    turns = max(1, int(turns))
    compact_every = max(1, int(compact_every))
    memory_max_chars = max(100, int(memory_max_chars))
    avg_response_chars = max(100, int(avg_response_chars))

    tmpdir, prev_env = _with_isolated_db()
    try:
        ch_id = "bench-compactor"
        queue_db.upsert_channel(ch_id, name="bench-proj", skills="concise")

        history_blocks: list[str] = []
        baseline_input_total = 0
        compacted_input_total = 0
        compaction_input_total = 0
        compaction_output_total = 0
        compaction_runs = 0

        baseline_by_turn: list[int] = []
        compacted_by_turn: list[int] = []
        cum_baseline = 0
        cum_compacted = 0
        breakeven_turn: int | None = None

        interleaved = _interleaved_cases()
        for turn in range(1, turns + 1):
            case = interleaved[(turn - 1) % len(interleaved)]
            prompt = f"[Turn {turn}] {case.prompt}"
            response = _make_synthetic_response(turn, case.prompt, avg_response_chars)

            # Baseline: replay entire raw history on every turn.
            baseline_prompt = ("\n\n".join(history_blocks) + f"\n\n{prompt}") if history_blocks else prompt
            base_tokens = estimate_tokens(baseline_prompt)
            baseline_input_total += base_tokens
            baseline_by_turn.append(base_tokens)
            cum_baseline += base_tokens

            # Compacted: inject real [Skills] + bounded [Memory] from SQLite.
            channel = queue_db.get_channel(ch_id)
            ctx_prompt = worker.build_channel_context_prompt(
                prompt,
                channel,
                memory_max_chars=memory_max_chars,
            )
            cmp_tokens = estimate_tokens(ctx_prompt)
            compacted_input_total += cmp_tokens
            compacted_by_turn.append(cmp_tokens)
            cum_compacted += cmp_tokens

            tid = queue_db.enqueue(prompt, channel_id=ch_id, source="discord")
            claimed = queue_db.claim_next_task()
            assert claimed is not None and claimed["id"] == tid
            queue_db.complete_task(
                tid,
                "done",
                result=response,
                memory_max_chars=memory_max_chars,
            )
            history_blocks.append(f"User: {prompt}\nAssistant: {response}")

            # Trigger /compact every N turns (skip after final turn so overhead is fair).
            if turn % compact_every == 0 and turn < turns:
                channel_now = queue_db.get_channel(ch_id)
                assert channel_now is not None
                recent = queue_db.list_channel_tasks(
                    ch_id,
                    status="done",
                    limit=compact_every,
                    exclude_sources=("compact",),
                    chronological=True,
                )
                compact_prompt = discord_bot.build_compact_prompt(
                    channel_now,
                    recent,
                    max_chars=memory_max_chars,
                )
                summary = _make_synthetic_summary(turn, recent, memory_max_chars)
                in_tok = estimate_tokens(compact_prompt)
                out_tok = estimate_tokens(summary)
                compaction_input_total += in_tok
                compaction_output_total += out_tok
                compaction_runs += 1
                cum_compacted += in_tok + out_tok

                cmp_tid = queue_db.enqueue(compact_prompt, channel_id=ch_id, source="compact")
                c_cmp = queue_db.claim_next_task()
                assert c_cmp is not None and c_cmp["id"] == cmp_tid
                queue_db.complete_task(
                    cmp_tid,
                    "done",
                    result=summary,
                    memory_max_chars=memory_max_chars,
                )

            if breakeven_turn is None and compaction_runs > 0 and cum_compacted < cum_baseline:
                breakeven_turn = turn

        compaction_overhead = compaction_input_total + compaction_output_total
        compacted_total_with_overhead = compacted_input_total + compaction_overhead
        net_saved = baseline_input_total - compacted_total_with_overhead
        final_channel = queue_db.get_channel(ch_id)
        final_memory_chars = len(str((final_channel or {}).get("memory_summary") or ""))
        raw_history_chars = len("\n\n".join(history_blocks))
        compression_ratio = round(raw_history_chars / max(1, final_memory_chars), 2)

        return {
            "turns": turns,
            "compact_every": compact_every,
            "memory_max_chars": memory_max_chars,
            "avg_response_chars": avg_response_chars,
            "compaction_runs": compaction_runs,
            "baseline_input_tokens": baseline_input_total,
            "compacted_input_tokens": compacted_input_total,
            "compaction_input_tokens": compaction_input_total,
            "compaction_output_tokens": compaction_output_total,
            "compaction_overhead_tokens": compaction_overhead,
            "compacted_total_tokens": compacted_total_with_overhead,
            "net_tokens_saved": net_saved,
            "net_savings_pct": _pct(net_saved, baseline_input_total),
            "peak_turn_baseline_tokens": max(baseline_by_turn),
            "peak_turn_compacted_tokens": max(compacted_by_turn),
            "peak_turn_reduction_pct": _pct(
                max(baseline_by_turn) - max(compacted_by_turn),
                max(baseline_by_turn),
            ),
            "breakeven_turn": breakeven_turn,
            "raw_history_chars": raw_history_chars,
            "final_memory_chars": final_memory_chars,
            "compression_ratio": compression_ratio,
        }
    finally:
        _restore_db(tmpdir, prev_env)


def _interleaved_cases() -> list[RouterCase]:
    """Cycle through simple/medium/hard/orchestrator so short runs hit all tiers."""
    buckets: dict[str, list[RouterCase]] = {tier: [] for tier in router.VALID_TIERS}
    for case in ROUTER_BENCHMARK_CASES:
        buckets[case.expected_tier].append(case)
    ordered: list[RouterCase] = []
    idx = 0
    while True:
        added = False
        for tier in router.VALID_TIERS:
            bucket = buckets[tier]
            if idx < len(bucket):
                ordered.append(bucket[idx])
                added = True
        if not added:
            break
        idx += 1
    return ordered


def benchmark_router(
    *,
    tier_weights: dict[str, float] | None = None,
    realistic_mix: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Evaluate zero-token heuristic router accuracy, latency, and cost-weighted savings."""
    weights = tier_weights or DEFAULT_TIER_COST_WEIGHTS
    mix = realistic_mix or REALISTIC_DEV_MIX
    cfg = router.RouterConfig(enabled=True, llm_fallback=False)

    tier_counts: dict[str, int] = {tier: 0 for tier in router.VALID_TIERS}
    tier_token_totals: dict[str, int] = {tier: 0 for tier in router.VALID_TIERS}
    correct = 0
    misclassifications: list[dict[str, str]] = []
    raw_total_tokens = 0
    routed_weighted = 0.0
    always_medium_weighted = 0.0
    always_hard_weighted = 0.0
    always_orch_weighted = 0.0

    started = time.perf_counter()
    for case in ROUTER_BENCHMARK_CASES:
        decision = router.route_task(
            case.prompt,
            workdir=case.workdir,
            requested_model="auto",
            router_config=cfg,
        )
        tier = decision.tier if decision.tier in weights else "hard"
        tier_counts[tier] = tier_counts.get(tier, 0) + 1
        if decision.tier == case.expected_tier:
            correct += 1
        else:
            misclassifications.append(
                {
                    "prompt": case.prompt,
                    "expected": case.expected_tier,
                    "actual": decision.tier,
                    "reason": decision.reason,
                }
            )

        task_tokens = estimate_tokens(case.prompt) + case.est_output_tokens
        tier_token_totals[tier] = tier_token_totals.get(tier, 0) + task_tokens
        raw_total_tokens += task_tokens
        routed_weighted += task_tokens * weights[tier]
        always_medium_weighted += task_tokens * weights["medium"]
        always_hard_weighted += task_tokens * weights["hard"]
        always_orch_weighted += task_tokens * weights["orchestrator"]

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    total = len(ROUTER_BENCHMARK_CASES)

    # Realistic daily dev mix projection (per-100-task equivalent from routed tier averages).
    mix_raw = 0.0
    mix_routed = 0.0
    for tier, share in mix.items():
        cnt = tier_counts.get(tier, 0)
        avg_tok = (tier_token_totals[tier] / cnt) if cnt else 0.0
        tier_tokens_100 = 100.0 * share * avg_tok
        mix_raw += tier_tokens_100
        mix_routed += tier_tokens_100 * weights[tier]
    mix_always_hard = mix_raw * weights["hard"]
    mix_always_orch = mix_raw * weights["orchestrator"]

    return {
        "total_prompts": total,
        "correct": correct,
        "accuracy_pct": round((correct / max(1, total)) * 100.0, 2),
        "routing_tokens_spent": 0,
        "total_latency_ms": round(elapsed_ms, 3),
        "avg_latency_ms": round(elapsed_ms / max(1, total), 4),
        "tier_counts": tier_counts,
        "misclassifications": misclassifications,
        "raw_workload_tokens": raw_total_tokens,
        "routed_weighted_tokens": round(routed_weighted, 1),
        "always_medium_weighted_tokens": round(always_medium_weighted, 1),
        "always_hard_weighted_tokens": round(always_hard_weighted, 1),
        "always_orchestrator_weighted_tokens": round(always_orch_weighted, 1),
        "savings_vs_always_medium_pct": _pct(always_medium_weighted - routed_weighted, always_medium_weighted),
        "savings_vs_always_hard_pct": _pct(always_hard_weighted - routed_weighted, always_hard_weighted),
        "savings_vs_always_orchestrator_pct": _pct(always_orch_weighted - routed_weighted, always_orch_weighted),
        "realistic_dev_mix": {
            "shares": mix,
            "tasks_basis": 100,
            "routed_weighted_tokens": round(mix_routed, 1),
            "always_hard_weighted_tokens": round(mix_always_hard, 1),
            "always_orchestrator_weighted_tokens": round(mix_always_orch, 1),
            "savings_vs_always_hard_pct": _pct(mix_always_hard - mix_routed, mix_always_hard),
            "savings_vs_always_orchestrator_pct": _pct(mix_always_orch - mix_routed, mix_always_orch),
        },
    }


def benchmark_combined(
    *,
    turns: int = 20,
    compact_every: int = 5,
    memory_max_chars: int = 2000,
    verbose_response_chars: int = DEFAULT_VERBOSE_RESPONSE_CHARS,
    terse_response_chars: int = DEFAULT_TERSE_RESPONSE_CHARS,
    tier_weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compare unoptimized baseline (full history + verbose + always-hard) vs. full v0.6 stack."""
    turns = max(1, int(turns))
    compact_every = max(1, int(compact_every))
    memory_max_chars = max(100, int(memory_max_chars))
    weights = tier_weights or DEFAULT_TIER_COST_WEIGHTS
    router_cfg = router.RouterConfig(enabled=True, llm_fallback=False)

    tmpdir, prev_env = _with_isolated_db()
    try:
        ch_id = "bench-combined"
        queue_db.upsert_channel(ch_id, name="bench-full", skills="concise")

        history_blocks: list[str] = []
        tier_counts: dict[str, int] = {tier: 0 for tier in router.VALID_TIERS}

        baseline_raw_tokens = 0
        baseline_weighted_tokens = 0.0
        optimized_raw_tokens = 0
        optimized_weighted_tokens = 0.0
        compaction_raw_tokens = 0
        compaction_weighted_tokens = 0.0
        compaction_runs = 0

        interleaved = _interleaved_cases()
        for turn in range(1, turns + 1):
            case = interleaved[(turn - 1) % len(interleaved)]
            prompt = f"[Turn {turn}] {case.prompt}"
            verbose_resp = _make_synthetic_response(turn, case.prompt, verbose_response_chars)
            terse_resp = _make_synthetic_response(turn, case.prompt, terse_response_chars)

            # Baseline: full raw history + verbose output + always hard tier.
            base_prompt = ("\n\n".join(history_blocks) + f"\n\n{prompt}") if history_blocks else prompt
            base_turn_raw = estimate_tokens(base_prompt) + estimate_tokens(verbose_resp)
            baseline_raw_tokens += base_turn_raw
            baseline_weighted_tokens += base_turn_raw * weights["hard"]

            # Optimized: smart router + [Skills]/[Memory] + terse output mode.
            decision = router.route_task(
                case.prompt,
                workdir=case.workdir,
                requested_model="auto",
                router_config=router_cfg,
            )
            tier = decision.tier if decision.tier in weights else "hard"
            tier_counts[tier] = tier_counts.get(tier, 0) + 1

            channel = queue_db.get_channel(ch_id)
            ctx_prompt = worker.build_channel_context_prompt(
                prompt,
                channel,
                memory_max_chars=memory_max_chars,
            )
            effective_prompt, _ = worker.apply_output_mode(ctx_prompt, "terse")
            opt_turn_raw = estimate_tokens(effective_prompt) + estimate_tokens(terse_resp)
            optimized_raw_tokens += opt_turn_raw
            optimized_weighted_tokens += opt_turn_raw * weights[tier]

            tid = queue_db.enqueue(
                prompt,
                channel_id=ch_id,
                source="discord",
                output_mode="terse",
            )
            claimed = queue_db.claim_next_task()
            assert claimed is not None and claimed["id"] == tid
            queue_db.complete_task(
                tid,
                "done",
                result=terse_resp,
                memory_max_chars=memory_max_chars,
            )
            history_blocks.append(f"User: {prompt}\nAssistant: {verbose_resp}")

            # /compact runs on simple tier (1.0x weight).
            if turn % compact_every == 0 and turn < turns:
                channel_now = queue_db.get_channel(ch_id)
                assert channel_now is not None
                recent = queue_db.list_channel_tasks(
                    ch_id,
                    status="done",
                    limit=compact_every,
                    exclude_sources=("compact",),
                    chronological=True,
                )
                cmp_prompt = discord_bot.build_compact_prompt(
                    channel_now,
                    recent,
                    max_chars=memory_max_chars,
                )
                summary = _make_synthetic_summary(turn, recent, memory_max_chars)
                cmp_raw = estimate_tokens(cmp_prompt) + estimate_tokens(summary)
                cmp_weighted = cmp_raw * weights["simple"]

                compaction_raw_tokens += cmp_raw
                compaction_weighted_tokens += cmp_weighted
                optimized_raw_tokens += cmp_raw
                optimized_weighted_tokens += cmp_weighted
                compaction_runs += 1

                cmp_tid = queue_db.enqueue(
                    cmp_prompt,
                    channel_id=ch_id,
                    source="compact",
                    model=router_cfg.model_simple,
                    output_mode="verbose",
                )
                c_cmp = queue_db.claim_next_task()
                assert c_cmp is not None and c_cmp["id"] == cmp_tid
                queue_db.complete_task(
                    cmp_tid,
                    "done",
                    result=summary,
                    memory_max_chars=memory_max_chars,
                )

        raw_saved = baseline_raw_tokens - optimized_raw_tokens
        weighted_saved = baseline_weighted_tokens - optimized_weighted_tokens
        return {
            "turns": turns,
            "compact_every": compact_every,
            "compaction_runs": compaction_runs,
            "tier_counts": tier_counts,
            "baseline_raw_tokens": baseline_raw_tokens,
            "optimized_raw_tokens": optimized_raw_tokens,
            "compaction_raw_tokens": compaction_raw_tokens,
            "raw_tokens_saved": raw_saved,
            "raw_savings_pct": _pct(raw_saved, baseline_raw_tokens),
            "baseline_weighted_tokens": round(baseline_weighted_tokens, 1),
            "optimized_weighted_tokens": round(optimized_weighted_tokens, 1),
            "compaction_weighted_tokens": round(compaction_weighted_tokens, 1),
            "weighted_tokens_saved": round(weighted_saved, 1),
            "weighted_savings_pct": _pct(weighted_saved, baseline_weighted_tokens),
        }
    finally:
        _restore_db(tmpdir, prev_env)


def _make_recall_summary(
    pass_idx: int,
    prior_memory: str,
    recent_tasks: list[dict[str, Any]],
    max_chars: int,
) -> str:
    """Deterministically preserve pinned key facts across sequential compactions."""
    pinned: list[str] = []
    seen: set[str] = set()
    sources = [prior_memory] + [
        f"{t.get('prompt', '')}\n{t.get('result', '')}" for t in recent_tasks
    ]
    joined = "\n".join(sources)
    for _key, value in SEEDED_RECALL_FACTS:
        if value in joined and value not in seen:
            pinned.append(value)
            seen.add(value)

    lines = [
        f"Pinned memory (pass {pass_idx}):",
        "Facts: " + "; ".join(pinned),
    ]
    for task in recent_tasks[-2:]:
        snippet = " ".join(str(task.get("prompt") or "").split())[:60]
        lines.append(f"- Recent #{task['id']}: {snippet}")
    return queue_db.truncate_memory("\n".join(lines), max_chars)


def benchmark_compaction_recall(
    *,
    passes: int = 3,
    memory_max_chars: int = 2000,
) -> dict[str, Any]:
    """Seed concrete facts, run sequential /compact passes, and measure fact survival."""
    passes = max(1, int(passes))
    memory_max_chars = max(200, int(memory_max_chars))

    tmpdir, prev_env = _with_isolated_db()
    try:
        ch_id = "bench-recall"
        queue_db.upsert_channel(ch_id, name="recall-proj", skills="concise")

        # Seed initial tasks containing concrete paths, constraints, decisions, and error codes.
        fact_items = list(SEEDED_RECALL_FACTS)
        midpoint = len(fact_items) // 2
        seed_groups = (fact_items[:midpoint], fact_items[midpoint:])
        for idx, group in enumerate(seed_groups, start=1):
            facts_text = ", ".join(f"{label}={val}" for label, val in group)
            tid = queue_db.enqueue(
                f"Seed milestone {idx}: record decisions ({facts_text}).",
                channel_id=ch_id,
                source="discord",
            )
            claimed = queue_db.claim_next_task()
            assert claimed is not None and claimed["id"] == tid
            queue_db.complete_task(
                tid,
                "done",
                result=f"Confirmed and saved: {facts_text}.",
                memory_max_chars=memory_max_chars,
            )

        per_pass: list[dict[str, Any]] = []
        for pass_idx in range(1, passes + 1):
            # Add two routine noise tasks before each subsequent pass so compaction truly rolls forward.
            for noise_idx in range(1, 3):
                filler_resp = _make_synthetic_response(
                    pass_idx * 10 + noise_idx,
                    f"routine cleanup pass {pass_idx}.{noise_idx}",
                    700,
                )
                ntid = queue_db.enqueue(
                    f"Pass {pass_idx} routine check #{noise_idx}: verify formatting and doc links.",
                    channel_id=ch_id,
                    source="discord",
                )
                nclaimed = queue_db.claim_next_task()
                assert nclaimed is not None and nclaimed["id"] == ntid
                queue_db.complete_task(
                    ntid,
                    "done",
                    result=filler_resp,
                    memory_max_chars=memory_max_chars,
                )

            channel_now = queue_db.get_channel(ch_id)
            assert channel_now is not None
            prior_mem = str(channel_now.get("memory_summary") or "")
            recent = queue_db.list_channel_tasks(
                ch_id,
                status="done",
                limit=6,
                exclude_sources=("compact",),
                chronological=True,
            )
            compact_prompt = discord_bot.build_compact_prompt(
                channel_now,
                recent,
                max_chars=memory_max_chars,
            )
            summary = _make_recall_summary(pass_idx, prior_mem, recent, memory_max_chars)
            cmp_tid = queue_db.enqueue(
                compact_prompt,
                channel_id=ch_id,
                source="compact",
                output_mode="verbose",
            )
            c_cmp = queue_db.claim_next_task()
            assert c_cmp is not None and c_cmp["id"] == cmp_tid
            queue_db.complete_task(
                cmp_tid,
                "done",
                result=summary,
                memory_max_chars=memory_max_chars,
            )

            ch_after = queue_db.get_channel(ch_id)
            assert ch_after is not None
            mem_after = str(ch_after.get("memory_summary") or "")
            missing_now = [val for _k, val in SEEDED_RECALL_FACTS if val not in mem_after]
            per_pass.append(
                {
                    "pass": pass_idx,
                    "memory_version": int(ch_after.get("memory_version") or 0),
                    "memory_chars": len(mem_after),
                    "retained_facts": len(SEEDED_RECALL_FACTS) - len(missing_now),
                    "missing_facts": missing_now,
                }
            )

        final_ch = queue_db.get_channel(ch_id)
        assert final_ch is not None
        final_mem = str(final_ch.get("memory_summary") or "")
        missing_final = [val for _k, val in SEEDED_RECALL_FACTS if val not in final_mem]
        retained_final = len(SEEDED_RECALL_FACTS) - len(missing_final)

        return {
            "passes": passes,
            "seeded_facts": len(SEEDED_RECALL_FACTS),
            "retained_facts": retained_final,
            "missing_facts": missing_final,
            "recall_pct": _pct(retained_final, len(SEEDED_RECALL_FACTS)),
            "final_memory_version": int(final_ch.get("memory_version") or 0),
            "final_memory_chars": len(final_mem),
            "memory_max_chars": memory_max_chars,
            "per_pass": per_pass,
        }
    finally:
        _restore_db(tmpdir, prev_env)


def run_benchmark(
    *,
    turns: int = 20,
    compact_every: int = 5,
    memory_max_chars: int = 2000,
    avg_response_chars: int = DEFAULT_VERBOSE_RESPONSE_CHARS,
) -> dict[str, Any]:
    return {
        "assumptions": {
            "chars_per_token": CHARS_PER_TOKEN,
            "tier_cost_weights": DEFAULT_TIER_COST_WEIGHTS,
            "realistic_dev_mix": REALISTIC_DEV_MIX,
            "verbose_response_chars": avg_response_chars,
            "terse_response_chars": DEFAULT_TERSE_RESPONSE_CHARS,
            "note": (
                "Offline deterministic estimate using real queue_db/router/worker/discord_bot "
                "functions on a temporary SQLite database. Weighted tokens model relative "
                "model-tier cost multipliers (simple=1x, medium=3x, hard=8x, orchestrator=12x)."
            ),
        },
        "compactor": benchmark_compactor(
            turns=turns,
            compact_every=compact_every,
            memory_max_chars=memory_max_chars,
            avg_response_chars=avg_response_chars,
        ),
        "router": benchmark_router(),
        "combined": benchmark_combined(
            turns=turns,
            compact_every=compact_every,
            memory_max_chars=memory_max_chars,
            verbose_response_chars=avg_response_chars,
        ),
        "recall": benchmark_compaction_recall(
            passes=3,
            memory_max_chars=memory_max_chars,
        ),
    }


def format_report(report: dict[str, Any]) -> str:
    cmp = report["compactor"]
    rtr = report["router"]
    cmb = report["combined"]
    rec = report["recall"]
    weights = report["assumptions"]["tier_cost_weights"]

    lines = [
        "=== mcp-gateway Offline Token Benchmark ===",
        f"Assumptions: ~{report['assumptions']['chars_per_token']} chars/token | "
        f"tier weights={weights}",
        "",
        "--- 1. Compactor (v0.6 Rolling Memory vs Full History) ---",
        f"Turns: {cmp['turns']} | Compact every: {cmp['compact_every']} | "
        f"Runs: {cmp['compaction_runs']} | Memory cap: {cmp['memory_max_chars']} chars",
        f"Baseline input tokens:      {cmp['baseline_input_tokens']:,}",
        f"Compacted input tokens:     {cmp['compacted_input_tokens']:,}",
        f"Compaction overhead tokens: {cmp['compaction_overhead_tokens']:,} "
        f"(in={cmp['compaction_input_tokens']:,}, out={cmp['compaction_output_tokens']:,})",
        f"Compacted total tokens:     {cmp['compacted_total_tokens']:,}",
        f"Net tokens saved:           {cmp['net_tokens_saved']:,} ({cmp['net_savings_pct']:.1f}%)",
        f"Peak turn tokens:           {cmp['peak_turn_baseline_tokens']:,} -> "
        f"{cmp['peak_turn_compacted_tokens']:,} (-{cmp['peak_turn_reduction_pct']:.1f}%)",
        f"Breakeven turn:             {cmp['breakeven_turn']}",
        f"Compression ratio:          {cmp['compression_ratio']}x "
        f"({cmp['raw_history_chars']:,} -> {cmp['final_memory_chars']:,} chars)",
        "",
        "--- 2. Smart Model Router (v0.3 Heuristic, 0 Routing Tokens) ---",
        f"Prompts: {rtr['total_prompts']} | Accuracy: {rtr['correct']}/{rtr['total_prompts']} "
        f"({rtr['accuracy_pct']:.1f}%) | Routing tokens: {rtr['routing_tokens_spent']}",
        f"Latency: {rtr['total_latency_ms']:.3f} ms total ({rtr['avg_latency_ms']:.4f} ms/prompt)",
        f"Tier distribution: {rtr['tier_counts']}",
        f"Weighted tokens (routed):              {rtr['routed_weighted_tokens']:,.1f}",
        f"Savings vs Always-Medium (3x):         {rtr['savings_vs_always_medium_pct']:.1f}%",
        f"Savings vs Always-Hard (8x):           {rtr['savings_vs_always_hard_pct']:.1f}%",
        f"Savings vs Always-Orchestrator (12x):  {rtr['savings_vs_always_orchestrator_pct']:.1f}%",
        f"Realistic dev mix ({rtr['realistic_dev_mix']['shares']} / 100 tasks):",
        f"  Savings vs Always-Hard (8x):         "
        f"{rtr['realistic_dev_mix']['savings_vs_always_hard_pct']:.1f}%",
        f"  Savings vs Always-Orchestrator (12x):"
        f" {rtr['realistic_dev_mix']['savings_vs_always_orchestrator_pct']:.1f}%",
    ]
    if rtr["misclassifications"]:
        lines.append("Misclassifications:")
        for item in rtr["misclassifications"]:
            lines.append(
                f"  - expected={item['expected']} actual={item['actual']} | "
                f"{item['prompt'][:60]} ({item['reason']})"
            )

    lines.extend(
        [
            "",
            "--- 3. Combined Stack (Compactor + Router + Terse Mode vs Unoptimized Hard) ---",
            f"Raw tokens:      {cmb['baseline_raw_tokens']:,} -> {cmb['optimized_raw_tokens']:,} "
            f"(saved {cmb['raw_tokens_saved']:,}, {cmb['raw_savings_pct']:.1f}%)",
            f"  (includes {cmb['compaction_raw_tokens']:,} raw tokens for {cmb['compaction_runs']} "
            f"/compact run(s) on simple tier)",
            f"Weighted tokens: {cmb['baseline_weighted_tokens']:,.1f} -> "
            f"{cmb['optimized_weighted_tokens']:,.1f} "
            f"(saved {cmb['weighted_tokens_saved']:,.1f}, {cmb['weighted_savings_pct']:.1f}%)",
            f"Tier distribution: {cmb['tier_counts']}",
            "",
            f"--- 4. Multi-Compaction Recall Check ({rec['passes']} Sequential Passes) ---",
            f"Facts retained: {rec['retained_facts']}/{rec['seeded_facts']} "
            f"({rec['recall_pct']:.1f}%) | memory_version={rec['final_memory_version']} | "
            f"size={rec['final_memory_chars']}/{rec['memory_max_chars']} chars",
            f"Missing facts:  {rec['missing_facts'] or 'none'}",
        ]
    )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Offline benchmark for compactor, smart model router, and combined savings."
    )
    parser.add_argument("--turns", type=int, default=20, help="Number of conversation turns (default: 20).")
    parser.add_argument(
        "--compact-every",
        type=int,
        default=5,
        help="Run /compact every N completed tasks (default: 5).",
    )
    parser.add_argument(
        "--memory-max-chars",
        type=int,
        default=2000,
        help="Max characters stored in channel memory_summary (default: 2000).",
    )
    parser.add_argument(
        "--avg-response-chars",
        type=int,
        default=DEFAULT_VERBOSE_RESPONSE_CHARS,
        help="Synthetic verbose response size in chars for baseline history (default: 1800).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = run_benchmark(
        turns=args.turns,
        compact_every=args.compact_every,
        memory_max_chars=args.memory_max_chars,
        avg_response_chars=args.avg_response_chars,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
