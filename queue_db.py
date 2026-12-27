import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

import guardrails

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


DEFAULT_CHANNEL_MEMORY_MAX_CHARS = 2000

OPTIONAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("model", "TEXT"),
    ("effort", "TEXT"),
    ("conversation_id", "TEXT"),
    ("tokens_used", "INTEGER"),
    ("source", "TEXT"),
    ("routed_model", "TEXT"),
    ("route_reason", "TEXT"),
    ("output_mode", "TEXT"),
    ("channel_id", "TEXT"),
)

CHANNEL_OPTIONAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("name", "TEXT"),
    ("default_workdir", "TEXT"),
    ("skills", "TEXT"),
    ("memory_summary", "TEXT"),
    ("tasks_since_compact", "INTEGER NOT NULL DEFAULT 0"),
    ("updated_at", "TEXT"),
)


def _default_memory_max_chars() -> int:
    raw = (os.environ.get("CHANNEL_MEMORY_MAX_CHARS") or "").strip()
    if not raw:
        return DEFAULT_CHANNEL_MEMORY_MAX_CHARS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CHANNEL_MEMORY_MAX_CHARS


def _active_secrets() -> tuple[str, ...]:
    token = (os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
    return (token,) if token else ()


def _redact_memory(text: str | None) -> str:
    return guardrails.redact_secrets(text or "", extra_secrets=_active_secrets())


def truncate_memory(text: str | None, max_chars: int) -> str:
    cleaned = (text or "").strip()
    if max_chars <= 0:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars]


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
                output_mode TEXT,
                channel_id TEXT
            )
        """)
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
        }
        for col_name, col_type in OPTIONAL_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_type}")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                channel_id TEXT PRIMARY KEY,
                name TEXT,
                default_workdir TEXT,
                skills TEXT,
                memory_summary TEXT,
                tasks_since_compact INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
        """)
        existing_channel_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(channels)").fetchall()
        }
        for col_name, col_type in CHANNEL_OPTIONAL_COLUMNS:
            if col_name not in existing_channel_cols:
                conn.execute(f"ALTER TABLE channels ADD COLUMN {col_name} {col_type}")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_channel_id ON tasks (channel_id, id DESC)"
        )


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
    channel_id: str | None = None,
) -> int:
    now = _now()
    normalized_channel_id = (str(channel_id).strip() or None) if channel_id is not None else None
    with _transaction() as conn:
        cur = conn.execute(
            "INSERT INTO tasks ("
            "prompt, workdir, status, created_at, updated_at, "
            "model, effort, conversation_id, source, output_mode, channel_id"
            ") VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                prompt,
                workdir,
                now,
                now,
                model,
                effort,
                conversation_id,
                source,
                output_mode,
                normalized_channel_id,
            ),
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
    memory_max_chars: int | None = None,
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
            if status == "done":
                meta = conn.execute(
                    "SELECT channel_id, source, created_at FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                ch_id = (str(meta["channel_id"]).strip() if meta and meta["channel_id"] else "")
                if ch_id:
                    src = str(meta["source"] or "") if meta else ""
                    if src == "compact":
                        sanitized_result = _redact_memory(result)
                        if sanitized_result.strip():
                            limit = (
                                _default_memory_max_chars()
                                if memory_max_chars is None
                                else max(0, int(memory_max_chars))
                            )
                            compact_created_at = str(meta["created_at"] or "")
                            remaining_row = conn.execute(
                                "SELECT COUNT(*) AS cnt FROM tasks "
                                "WHERE channel_id = ? "
                                "AND status = 'done' "
                                "AND (source IS NULL OR source != 'compact') "
                                "AND (updated_at > ? OR (updated_at = ? AND id > ?))",
                                (ch_id, compact_created_at, compact_created_at, task_id),
                            ).fetchone()
                            remaining = int(remaining_row["cnt"]) if remaining_row else 0
                            conn.execute(
                                "UPDATE channels SET memory_summary = ?, "
                                "tasks_since_compact = ?, updated_at = ? "
                                "WHERE channel_id = ?",
                                (truncate_memory(sanitized_result, limit), remaining, now, ch_id),
                            )
                    else:
                        conn.execute(
                            "UPDATE channels SET tasks_since_compact = tasks_since_compact + 1, "
                            "updated_at = ? WHERE channel_id = ?",
                            (now, ch_id),
                        )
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


def upsert_channel(
    channel_id: str,
    *,
    name: str | None = None,
    default_workdir: str | None = None,
    skills: str | None = None,
    memory_summary: str | None = None,
    reset_memory: bool = False,
) -> dict:
    cid = str(channel_id).strip()
    if not cid:
        raise ValueError("channel_id must not be empty.")
    now = _now()
    with _transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM channels WHERE channel_id = ?",
            (cid,),
        ).fetchone()
        if existing is None:
            new_memory = "" if (reset_memory or memory_summary is None) else _redact_memory(memory_summary)
            conn.execute(
                "INSERT INTO channels ("
                "channel_id, name, default_workdir, skills, memory_summary, "
                "tasks_since_compact, updated_at"
                ") VALUES (?, ?, ?, ?, ?, 0, ?)",
                (cid, name, default_workdir, skills, new_memory, now),
            )
        else:
            new_name = existing["name"] if name is None else name
            new_workdir = existing["default_workdir"] if default_workdir is None else default_workdir
            new_skills = existing["skills"] if skills is None else skills
            if reset_memory:
                new_memory = ""
                new_counter = 0
            elif memory_summary is not None:
                new_memory = _redact_memory(memory_summary)
                new_counter = int(existing["tasks_since_compact"] or 0)
            else:
                new_memory = existing["memory_summary"] or ""
                new_counter = int(existing["tasks_since_compact"] or 0)
            conn.execute(
                "UPDATE channels SET name = ?, default_workdir = ?, skills = ?, "
                "memory_summary = ?, tasks_since_compact = ?, updated_at = ? "
                "WHERE channel_id = ?",
                (new_name, new_workdir, new_skills, new_memory, new_counter, now, cid),
            )
        row = conn.execute(
            "SELECT * FROM channels WHERE channel_id = ?",
            (cid,),
        ).fetchone()
        assert row is not None
        return dict(row)


def get_channel(channel_id: str | None) -> dict | None:
    cid = (str(channel_id).strip() if channel_id is not None else "")
    if not cid:
        return None
    with _transaction() as conn:
        row = conn.execute(
            "SELECT * FROM channels WHERE channel_id = ?",
            (cid,),
        ).fetchone()
        return dict(row) if row else None


def list_channels() -> list[dict]:
    with _transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM channels ORDER BY channel_id ASC"
        ).fetchall()
        return [dict(r) for r in rows]


def update_channel_memory(
    channel_id: str,
    memory_summary: str,
    *,
    reset_counter: bool = True,
    max_chars: int | None = None,
) -> bool:
    cid = str(channel_id).strip()
    if not cid:
        return False
    limit = _default_memory_max_chars() if max_chars is None else max(0, int(max_chars))
    truncated = truncate_memory(_redact_memory(memory_summary), limit)
    now = _now()
    with _transaction() as conn:
        if reset_counter:
            cur = conn.execute(
                "UPDATE channels SET memory_summary = ?, tasks_since_compact = 0, updated_at = ? "
                "WHERE channel_id = ?",
                (truncated, now, cid),
            )
        else:
            cur = conn.execute(
                "UPDATE channels SET memory_summary = ?, updated_at = ? WHERE channel_id = ?",
                (truncated, now, cid),
            )
        return cur.rowcount > 0


def increment_channel_tasks(channel_id: str) -> bool:
    cid = str(channel_id).strip()
    if not cid:
        return False
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE channels SET tasks_since_compact = tasks_since_compact + 1, updated_at = ? "
            "WHERE channel_id = ?",
            (_now(), cid),
        )
        return cur.rowcount > 0


def list_channel_tasks(
    channel_id: str,
    *,
    status: str | None = "done",
    limit: int = 10,
    exclude_sources: tuple[str, ...] = ("compact",),
    chronological: bool = True,
) -> list[dict]:
    cid = str(channel_id).strip()
    if not cid:
        return []
    clamped = max(1, int(limit))
    clauses = ["channel_id = ?"]
    params: list[object] = [cid]
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if exclude_sources:
        placeholders = ",".join("?" for _ in exclude_sources)
        clauses.append(f"(source IS NULL OR source NOT IN ({placeholders}))")
        params.extend(exclude_sources)
    params.append(clamped)
    where_sql = " AND ".join(clauses)
    with _transaction() as conn:
        rows = conn.execute(
            f"SELECT * FROM tasks WHERE {where_sql} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
    result = [dict(r) for r in rows]
    if chronological:
        result.reverse()
    return result