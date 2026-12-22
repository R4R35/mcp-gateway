import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(os.environ.get("QUEUE_DB_PATH") or (Path(__file__).parent / "queue.db"))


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
                updated_at TEXT NOT NULL
            )
        """)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def enqueue(prompt: str, workdir: str | None = None) -> int:
    now = _now()
    with _transaction() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (prompt, workdir, status, created_at, updated_at) "
            "VALUES (?, ?, 'pending', ?, ?)",
            (prompt, workdir, now, now),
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


def finish_task(
    task_id: int,
    status: str,
    result: str | None = None,
    error: str | None = None,
) -> None:
    with _transaction() as conn:
        conn.execute(
            "UPDATE tasks SET status = ?, result = ?, error = ?, updated_at = ? WHERE id = ?",
            (status, result, error, _now(), task_id),
        )


def finish_task_if_running(
    task_id: int,
    status: str,
    result: str | None = None,
    error: str | None = None,
) -> bool:
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = ?, result = ?, error = ?, updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            (status, result, error, _now(), task_id),
        )
        return cur.rowcount > 0


def requeue_task(task_id: int) -> bool:
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'pending', updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            (_now(), task_id),
        )
        return cur.rowcount > 0


def requeue_running_tasks() -> int:
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'pending', updated_at = ? WHERE status = 'running'",
            (_now(),),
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


def cancel_task(task_id: int) -> bool:
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', updated_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (_now(), task_id),
        )
        return cur.rowcount > 0