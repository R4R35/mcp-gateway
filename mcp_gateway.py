from pathlib import Path

from mcp.server.mcpserver import MCPServer
import guardrails
import queue_db
import router

mcp = MCPServer("mcp-gateway")
_initialized_db_path: Path | None = None


def _ensure_db() -> None:
    global _initialized_db_path
    current = queue_db.DB_PATH
    if _initialized_db_path != current or not current.exists():
        queue_db.init_db()
        _initialized_db_path = current


@mcp.tool()
def enqueue_task(
    prompt: str,
    workdir: str = "",
    model: str = "",
    effort: str = "",
    conversation_id: str = "",
    output_mode: str = "",
    lane: str = "",
) -> dict:
    """Enqueue a new task into the queue.

    `model` accepts 'auto' (Smart Router), short aliases (hydrogen, helium, carbon,
    neon, orchestrator, sonnet, opus), or any full `agy` model ID.
    `output_mode` accepts 'terse' (default on worker), 'verbose', or '' (worker default).
    `lane` accepts 'fast', 'heavy', or '' (auto-inferred from router tier).
    """
    normalized_output_mode = output_mode.strip().lower() or None
    if normalized_output_mode is not None and normalized_output_mode not in ("terse", "verbose"):
        return {"error": "output_mode must be 'terse' or 'verbose'"}

    normalized_lane = lane.strip().lower() or None
    if normalized_lane is not None and normalized_lane not in queue_db.VALID_LANES:
        return {"error": "lane must be 'fast' or 'heavy'"}

    guardrail_cfg = guardrails.GuardrailConfig.from_env()
    verdict = guardrails.check_prompt_guardrails(
        prompt,
        enabled=guardrail_cfg.prompt_guard_enabled,
        extra_deny_patterns=guardrail_cfg.extra_deny_patterns,
    )
    if not verdict.allowed:
        return {"error": verdict.reason, "blocked": True}

    resolved_workdir, wd_err = guardrails.resolve_task_workdir(
        workdir.strip() or None,
        workspace_root=guardrail_cfg.workspace_root,
    )
    if wd_err:
        return {"error": wd_err, "blocked": True}

    resolved_lane = normalized_lane or router.infer_task_lane(
        prompt,
        workdir=resolved_workdir,
        requested_model=model.strip() or None,
        source="mcp",
    )

    _ensure_db()
    task_id = queue_db.enqueue(
        prompt=prompt,
        workdir=resolved_workdir,
        model=model.strip() or None,
        effort=effort.strip() or None,
        conversation_id=conversation_id.strip() or None,
        source="mcp",
        output_mode=normalized_output_mode,
        lane=resolved_lane,
    )
    return {"task_id": task_id, "status": "pending", "lane": resolved_lane}


@mcp.tool()
def get_task_status(task_id: int) -> dict:
    """Get the current status and result of a queued task."""
    _ensure_db()
    task = queue_db.get_task(task_id)
    if not task:
        return {"error": f"Task {task_id} not found"}
    if task.get("source") == "compact":
        return {"error": f"Task {task_id} is a private channel compaction task"}
    return task


@mcp.tool()
def list_tasks(limit: int = 20, status: str = "", lane: str = "") -> list[dict]:
    """List the most recent tasks (optionally filtered by status and/or lane)."""
    _ensure_db()
    st = status.strip() or None
    raw_lane = lane.strip().lower()
    if raw_lane and raw_lane not in queue_db.VALID_WORKER_LANES:
        return []
    return queue_db.list_tasks(
        limit=limit,
        status=st,
        exclude_sources=("compact",),
        lane=raw_lane or None,
    )


@mcp.tool()
def cancel_task(task_id: int) -> dict:
    """Cancel a 'pending'/'awaiting_approval' task or request cancellation of a 'running' task."""
    _ensure_db()
    existing = queue_db.get_task(task_id)
    if not existing or existing.get("source") == "compact":
        return {"task_id": task_id, "cancelled": False}
    ok = queue_db.cancel_task(task_id)
    return {"task_id": task_id, "cancelled": ok}


@mcp.tool()
def claim_next_task() -> dict:
    """Atomically claim the next stateless 'pending' task and mark it 'running'."""
    _ensure_db()
    task = queue_db.claim_next_task(include_channel_tasks=False)
    if not task:
        return {"status": "empty"}
    return task


@mcp.tool()
def finish_task(task_id: int, status: str, result: str = "", error: str = "") -> dict:
    """Mark a stateless task as 'done' or 'failed' and store its result or error."""
    if status not in ("done", "failed"):
        return {"error": "status must be 'done' or 'failed'"}
    _ensure_db()
    existing = queue_db.get_task(task_id)
    if not existing:
        return {"error": f"Task {task_id} not found"}
    if existing.get("source") == "compact" or existing.get("channel_id"):
        return {"error": "MCP cannot finalize channel-bound or compaction tasks"}
    final_status = queue_db.complete_task(
        task_id=task_id,
        status=status,
        result=result or None,
        error=error or None,
        apply_channel_effects=False,
    )
    if final_status is None:
        return {"error": f"Task {task_id} not found"}
    return {"task_id": task_id, "status": final_status}


if __name__ == "__main__":
    _ensure_db()
    mcp.run()