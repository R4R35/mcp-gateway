import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(os.environ.get("QUEUE_DB_PATH") or (Path(__file__).parent / "queue.db"))


def reload_db_path() -> Path:
    global DB_PATH
    DB_PATH = Path(os.environ.get("QUEUE_DB_PATH") or (Path(__file__).parent / "queue.db"))
    return DB_PATH


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    return conn


@contextmanager
def _transaction() -> Iterator[sqlite3.Connection]:
    with closing(get_conn()) as conn:
        with conn:
            yield conn


OPTIONAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("model", "TEXT"),
    ("effort", "TEXT"),
    ("conversation_id", "TEXT"),
    ("tokens_used", "INTEGER"),
    ("source", "TEXT"),
    ("routed_model", "TEXT"),
    ("route_reason", "TEXT"),
    ("output_mode", "TEXT"),
)


def init_db() -> None:
    with _transaction() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prompt TEXT NOT NULL,
                workdir TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                result TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                model TEXT,
                effort TEXT,
                conversation_id TEXT,
                tokens_used INTEGER,
                source TEXT,
                routed_model TEXT,
                route_reason TEXT,
                output_mode TEXT
            )
        """)
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
        }
        for col_name, col_type in OPTIONAL_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_type}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def enqueue(
    prompt: str,
    workdir: str | None = None,
    *,
    model: str | None = None,
    effort: str | None = None,
    conversation_id: str | None = None,
    source: str | None = None,
    output_mode: str | None = None,
) -> int:
    now = _now()
    with _transaction() as conn:
        cur = conn.execute(
            "INSERT INTO tasks ("
            "prompt, workdir, status, created_at, updated_at, "
            "model, effort, conversation_id, source, output_mode"
            ") VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)",
            (prompt, workdir, now, now, model, effort, conversation_id, source, output_mode),
        )
        return int(cur.lastrowid)


def claim_next_task() -> dict | None:
    now = _now()
    with _transaction() as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        cur = conn.execute(
            "UPDATE tasks SET status = 'running', updated_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (now, row["id"]),
        )
        if cur.rowcount == 0:
            return None
        task = dict(row)
        task["status"] = "running"
        task["updated_at"] = now
        return task


def update_task_routing(
    task_id: int,
    routed_model: str | None,
    route_reason: str | None,
) -> bool:
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET routed_model = ?, route_reason = ?, updated_at = ? "
            "WHERE id = ?",
            (routed_model, route_reason, _now(), task_id),
        )
        return cur.rowcount > 0


def finish_task(
    task_id: int,
    status: str,
    result: str | None = None,
    error: str | None = None,
    *,
    conversation_id: str | None = None,
    tokens_used: int | None = None,
    routed_model: str | None = None,
    route_reason: str | None = None,
) -> None:
    with _transaction() as conn:
        conn.execute(
            "UPDATE tasks SET status = ?, result = ?, error = ?, updated_at = ?, "
            "conversation_id = COALESCE(?, conversation_id), "
            "tokens_used = COALESCE(?, tokens_used), "
            "routed_model = COALESCE(?, routed_model), "
            "route_reason = COALESCE(?, route_reason) "
            "WHERE id = ?",
            (
                status,
                result,
                error,
                _now(),
                conversation_id,
                tokens_used,
                routed_model,
                route_reason,
                task_id,
            ),
        )


def finish_task_if_running(
    task_id: int,
    status: str,
    result: str | None = None,
    error: str | None = None,
    *,
    conversation_id: str | None = None,
    tokens_used: int | None = None,
    routed_model: str | None = None,
    route_reason: str | None = None,
) -> bool:
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = ?, result = ?, error = ?, updated_at = ?, "
            "conversation_id = COALESCE(?, conversation_id), "
            "tokens_used = COALESCE(?, tokens_used), "
            "routed_model = COALESCE(?, routed_model), "
            "route_reason = COALESCE(?, route_reason) "
            "WHERE id = ? AND status = 'running'",
            (
                status,
                result,
                error,
                _now(),
                conversation_id,
                tokens_used,
                routed_model,
                route_reason,
                task_id,
            ),
        )
        return cur.rowcount > 0


def complete_task(
    task_id: int,
    status: str,
    result: str | None = None,
    error: str | None = None,
    *,
    conversation_id: str | None = None,
    tokens_used: int | None = None,
    routed_model: str | None = None,
    route_reason: str | None = None,
) -> str | None:
    """Atomically finalize a 'running' task, preserving any accepted cancellation."""
    now = _now()
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = ?, result = ?, error = ?, updated_at = ?, "
            "conversation_id = COALESCE(?, conversation_id), "
            "tokens_used = COALESCE(?, tokens_used), "
            "routed_model = COALESCE(?, routed_model), "
            "route_reason = COALESCE(?, route_reason) "
            "WHERE id = ? AND status = 'running'",
            (
                status,
                result,
                error,
                now,
                conversation_id,
                tokens_used,
                routed_model,
                route_reason,
                task_id,
            ),
        )
        if cur.rowcount > 0:
            return status

        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', "
            "error = COALESCE(error, 'Cancelled by user.'), updated_at = ?, "
            "conversation_id = COALESCE(?, conversation_id), "
            "tokens_used = COALESCE(?, tokens_used), "
            "routed_model = COALESCE(?, routed_model), "
            "route_reason = COALESCE(?, route_reason) "
            "WHERE id = ? AND status = 'cancelling'",
            (
                now,
                conversation_id,
                tokens_used,
                routed_model,
                route_reason,
                task_id,
            ),
        )
        if cur.rowcount > 0:
            return "cancelled"

        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return str(row["status"]) if row else None


def reconcile_interrupted_task(task_id: int) -> str | None:
    """Atomically finalize a 'cancelling' task as cancelled, or requeue if still 'running'."""
    now = _now()
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', "
            "error = COALESCE(error, 'Cancelled by user.'), updated_at = ? "
            "WHERE id = ? AND status = 'cancelling'",
            (now, task_id),
        )
        if cur.rowcount > 0:
            return "cancelled"

        cur = conn.execute(
            "UPDATE tasks SET status = 'pending', updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            (now, task_id),
        )
        if cur.rowcount > 0:
            return "pending"

        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return str(row["status"]) if row else None


def requeue_task(task_id: int) -> bool:
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'pending', updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            (_now(), task_id),
        )
        return cur.rowcount > 0


def requeue_running_tasks() -> int:
    now = _now()
    with _transaction() as conn:
        conn.execute(
            "UPDATE tasks SET status = 'cancelled', "
            "error = COALESCE(error, 'Cancelled before worker restart.'), updated_at = ? "
            "WHERE status = 'cancelling'",
            (now,),
        )
        cur = conn.execute(
            "UPDATE tasks SET status = 'pending', updated_at = ? WHERE status = 'running'",
            (now,),
        )
        return cur.rowcount


def get_task(task_id: int) -> dict | None:
    with _transaction() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None


def list_tasks(limit: int = 20, status: str | None = None) -> list[dict]:
    with _transaction() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]


def is_cancel_requested(task_id: int) -> bool:
    with _transaction() as conn:
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return bool(row and row["status"] in ("cancelling", "cancelled"))


def mark_task_cancelled(task_id: int, error: str | None = None) -> bool:
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', error = COALESCE(?, error), updated_at = ? "
            "WHERE id = ? AND status IN ('running', 'cancelling')",
            (error, _now(), task_id),
        )
        return cur.rowcount > 0


def cancel_task(task_id: int) -> bool:
    now = _now()
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', updated_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (now, task_id),
        )
        if cur.rowcount > 0:
            return True
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelling', updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            (now, task_id),
        )
        return cur.rowcount > 0