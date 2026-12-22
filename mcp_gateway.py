from mcp.server.mcpserver import MCPServer
import queue_db

queue_db.init_db()
mcp = MCPServer("mcp-gateway")


@mcp.tool()
def enqueue_task(
    prompt: str,
    workdir: str = "",
    model: str = "",
    effort: str = "",
    conversation_id: str = "",
) -> dict:
    """Enqueue a new task into the queue.

    `model` accepts 'auto' (Smart Router), short aliases (hydrogen, helium, carbon,
    neon, orchestrator, sonnet, opus), or any full `agy` model ID.
    """
    task_id = queue_db.enqueue(
        prompt=prompt,
        workdir=workdir.strip() or None,
        model=model.strip() or None,
        effort=effort.strip() or None,
        conversation_id=conversation_id.strip() or None,
        source="mcp",
    )
    return {"task_id": task_id, "status": "pending"}


@mcp.tool()
def get_task_status(task_id: int) -> dict:
    """Get the current status and result of a queued task."""
    task = queue_db.get_task(task_id)
    if not task:
        return {"error": f"Task {task_id} not found"}
    return task


@mcp.tool()
def list_tasks(limit: int = 20, status: str = "") -> list[dict]:
    """List the most recent tasks (optionally filtered by status)."""
    st = status.strip() or None
    return queue_db.list_tasks(limit=limit, status=st)


@mcp.tool()
def cancel_task(task_id: int) -> dict:
    """Cancel a 'pending' task or request cancellation of a 'running' task."""
    ok = queue_db.cancel_task(task_id)
    return {"task_id": task_id, "cancelled": ok}


@mcp.tool()
def claim_next_task() -> dict:
    """Atomically claim the next 'pending' task and mark it 'running'."""
    task = queue_db.claim_next_task()
    if not task:
        return {"status": "empty"}
    return task


@mcp.tool()
def finish_task(task_id: int, status: str, result: str = "", error: str = "") -> dict:
    """Mark a task as 'done' or 'failed' and store its result or error."""
    if status not in ("done", "failed"):
        return {"error": "status must be 'done' or 'failed'"}
    queue_db.finish_task(
        task_id=task_id,
        status=status,
        result=result or None,
        error=error or None,
    )
    return {"task_id": task_id, "status": status}


if __name__ == "__main__":
    mcp.run()