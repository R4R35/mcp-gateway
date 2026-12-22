from mcp.server.mcpserver import MCPServer
import queue_db

queue_db.init_db()
mcp = MCPServer("mcp-gateway")


@mcp.tool()
def enqueue_task(prompt: str, workdir: str = "") -> dict:
    """Adauga un task in coada."""
    wd = workdir.strip() or None
    task_id = queue_db.enqueue(prompt=prompt, workdir=wd)
    return {"task_id": task_id, "status": "pending"}


@mcp.tool()
def get_task_status(task_id: int) -> dict:
    """Verifica starea si rezultatul unui task din coada."""
    task = queue_db.get_task(task_id)
    if not task:
        return {"error": f"Task {task_id} not found"}
    return task


@mcp.tool()
def list_tasks(limit: int = 20, status: str = "") -> list[dict]:
    """Listeaza cele mai recente task-uri (optional filtrat dupa status)."""
    st = status.strip() or None
    return queue_db.list_tasks(limit=limit, status=st)


@mcp.tool()
def cancel_task(task_id: int) -> dict:
    """Anuleaza un task aflat inca in status 'pending'."""
    ok = queue_db.cancel_task(task_id)
    return {"task_id": task_id, "cancelled": ok}


@mcp.tool()
def claim_next_task() -> dict:
    """Preia urmatorul task 'pending' din coada si il marcheaza 'running'."""
    task = queue_db.claim_next_task()
    if not task:
        return {"status": "empty"}
    return task


@mcp.tool()
def finish_task(task_id: int, status: str, result: str = "", error: str = "") -> dict:
    """Marcheaza un task ca 'done' sau 'failed' si salveaza rezultatul."""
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