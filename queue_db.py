import hashlib
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import guardrails

DB_PATH = Path(os.environ.get("QUEUE_DB_PATH") or (Path(__file__).parent / "queue.db"))


def reload_db_path() -> Path:
    global DB_PATH
    DB_PATH = Path(os.environ.get("QUEUE_DB_PATH") or (Path(__file__).parent / "queue.db"))
    return DB_PATH


def get_conn(*, isolation_level: str | None = "") -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10.0, isolation_level=isolation_level)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def _transaction(*, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    if immediate:
        with closing(get_conn(isolation_level=None)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
    else:
        with closing(get_conn()) as conn:
            with conn:
                yield conn


DEFAULT_CHANNEL_MEMORY_MAX_CHARS = 2000
DEFAULT_APPROVAL_TTL_SECONDS = 600
QUEUE_PROTOCOL_VERSION = 6
VALID_LANES: tuple[str, ...] = ("fast", "heavy")
VALID_WORKER_LANES: tuple[str, ...] = ("all", "fast", "heavy")


def compute_context_hash(text: str) -> str:
    """Return a stable SHA-256 hex digest for approval context binding."""
    return hashlib.sha256((text or "").encode("utf-8", errors="replace")).hexdigest()


def lane_for_tier(tier: str | None) -> str:
    return "heavy" if (tier or "").strip().lower() in ("hard", "orchestrator") else "fast"


def _normalize_task_lane(lane: str | None) -> str | None:
    if lane is None:
        return None
    cleaned = lane.strip().lower()
    if not cleaned:
        return None
    if cleaned not in VALID_LANES:
        raise ValueError(f"Invalid lane {lane!r}. Expected 'fast' or 'heavy'.")
    return cleaned


def _normalize_worker_lane(lane: str | None) -> str | None:
    if lane is None:
        return None
    cleaned = lane.strip().lower()
    if not cleaned or cleaned == "all":
        return None
    if cleaned not in VALID_LANES:
        raise ValueError(f"Invalid worker lane {lane!r}. Expected 'all', 'fast', or 'heavy'.")
    return cleaned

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
    ("worker_version", "INTEGER"),
    ("base_memory_version", "INTEGER"),
    ("compact_upto_task_id", "INTEGER"),
    ("lane", "TEXT"),
    ("worker_id", "TEXT"),
    ("heartbeat_at", "TEXT"),
)

APPROVAL_OPTIONAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("context_hash", "TEXT"),
)

CHANNEL_OPTIONAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("name", "TEXT"),
    ("default_workdir", "TEXT"),
    ("skills", "TEXT"),
    ("memory_summary", "TEXT"),
    ("tasks_since_compact", "INTEGER NOT NULL DEFAULT 0"),
    ("memory_version", "INTEGER NOT NULL DEFAULT 0"),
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
    with closing(get_conn()) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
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
                channel_id TEXT,
                worker_version INTEGER,
                base_memory_version INTEGER,
                compact_upto_task_id INTEGER,
                lane TEXT,
                worker_id TEXT,
                heartbeat_at TEXT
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
                memory_version INTEGER NOT NULL DEFAULT 0,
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
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_status_lane ON tasks (status, lane, id ASC)"
        )
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_tasks_require_channel_worker
            BEFORE UPDATE OF status ON tasks
            WHEN NEW.status = 'running'
              AND (OLD.channel_id IS NOT NULL OR OLD.source = 'compact')
              AND COALESCE(NEW.worker_version, 0) < {QUEUE_PROTOCOL_VERSION}
            BEGIN
              SELECT RAISE(ABORT, 'Incompatible worker cannot claim channel-aware task');
            END;
            """
        )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                risk_score INTEGER NOT NULL,
                reason TEXT NOT NULL,
                requested_action TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                expires_at TEXT NOT NULL,
                decided_by TEXT,
                decided_at TEXT,
                created_at TEXT NOT NULL,
                context_hash TEXT,
                FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
            )
        """)
        existing_approval_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(approvals)").fetchall()
        }
        for col_name, col_type in APPROVAL_OPTIONAL_COLUMNS:
            if col_name not in existing_approval_cols:
                conn.execute(f"ALTER TABLE approvals ADD COLUMN {col_name} {col_type}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_approvals_task_status "
            "ON approvals (task_id, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_approvals_status_expires "
            "ON approvals (status, expires_at)"
        )


def _now_dt(now: datetime | str | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return _parse_iso_utc(now)


def _iso_now(now: datetime | str | None = None) -> str:
    return _now_dt(now).isoformat()


def _parse_iso_utc(ts: str) -> datetime:
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _now() -> str:
    return _iso_now()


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
    base_memory_version: int | None = None,
    compact_upto_task_id: int | None = None,
    lane: str | None = None,
) -> int:
    now = _now()
    normalized_channel_id = (str(channel_id).strip() or None) if channel_id is not None else None
    normalized_lane = _normalize_task_lane(lane)
    with _transaction() as conn:
        cur = conn.execute(
            "INSERT INTO tasks ("
            "prompt, workdir, status, created_at, updated_at, "
            "model, effort, conversation_id, source, output_mode, channel_id, "
            "base_memory_version, compact_upto_task_id, lane"
            ") VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                base_memory_version,
                compact_upto_task_id,
                normalized_lane,
            ),
        )
        return int(cur.lastrowid)


def claim_next_task(
    lane: str | None = None,
    worker_id: str = "",
    *,
    include_channel_tasks: bool = True,
    worker_version: int = QUEUE_PROTOCOL_VERSION,
    now: datetime | str | None = None,
) -> dict | None:
    now_iso = _iso_now(now)
    normalized_lane = _normalize_worker_lane(lane)
    norm_worker_id = (worker_id or "").strip() or None
    clauses = ["status = 'pending'"]
    params: list[object] = []
    if not include_channel_tasks:
        clauses.append("channel_id IS NULL")
        clauses.append("(source IS NULL OR source != 'compact')")
    if normalized_lane == "fast":
        clauses.append("(lane = 'fast' OR lane IS NULL)")
    elif normalized_lane == "heavy":
        clauses.append("lane = 'heavy'")
    where_sql = " AND ".join(clauses)
    with _transaction(immediate=True) as conn:
        row = conn.execute(
            f"SELECT * FROM tasks WHERE {where_sql} ORDER BY id ASC LIMIT 1",
            params,
        ).fetchone()
        if not row:
            return None
        cur = conn.execute(
            "UPDATE tasks SET status = 'running', updated_at = ?, "
            "worker_version = ?, worker_id = ?, heartbeat_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (now_iso, int(worker_version), norm_worker_id, now_iso, row["id"]),
        )
        if cur.rowcount == 0:
            return None
        task = dict(row)
        task["status"] = "running"
        task["updated_at"] = now_iso
        task["worker_version"] = int(worker_version)
        task["worker_id"] = norm_worker_id
        task["heartbeat_at"] = now_iso
        return task


def update_task_heartbeat(
    task_id: int,
    worker_id: str = "",
    *,
    now: datetime | str | None = None,
) -> bool:
    """Refresh heartbeat_at for a running task owned by worker_id."""
    now_iso = _iso_now(now)
    norm_worker_id = (worker_id or "").strip() or None
    with _transaction(immediate=True) as conn:
        if norm_worker_id is not None:
            cur = conn.execute(
                "UPDATE tasks SET heartbeat_at = ?, updated_at = ? "
                "WHERE id = ? AND status IN ('running', 'cancelling') AND worker_id = ?",
                (now_iso, now_iso, task_id, norm_worker_id),
            )
        else:
            cur = conn.execute(
                "UPDATE tasks SET heartbeat_at = ?, updated_at = ? "
                "WHERE id = ? AND status IN ('running', 'cancelling')",
                (now_iso, now_iso, task_id),
            )
        return cur.rowcount > 0


def recover_stale_running_tasks(
    stale_after_seconds: int,
    *,
    now: datetime | str | None = None,
) -> dict[str, int]:
    """Requeue stale 'running' tasks and finalize stale 'cancelling' tasks atomically."""
    threshold = max(1, int(stale_after_seconds))
    now_dt = _now_dt(now)
    now_iso = now_dt.isoformat()
    cutoff_dt = now_dt - timedelta(seconds=threshold)
    requeued = 0
    cancelled = 0

    with _transaction(immediate=True) as conn:
        rows = conn.execute(
            "SELECT id, status, heartbeat_at, updated_at FROM tasks "
            "WHERE status IN ('running', 'cancelling')"
        ).fetchall()
        for row in rows:
            ts_raw = row["heartbeat_at"] or row["updated_at"]
            if not ts_raw:
                continue
            if _parse_iso_utc(str(ts_raw)) > cutoff_dt:
                continue
            if row["status"] == "cancelling":
                cur = conn.execute(
                    "UPDATE tasks SET status = 'cancelled', worker_version = NULL, "
                    "worker_id = NULL, heartbeat_at = NULL, "
                    "error = COALESCE(error, 'Cancelled after worker heartbeat timeout.'), "
                    "updated_at = ? WHERE id = ? AND status = 'cancelling'",
                    (now_iso, row["id"]),
                )
                if cur.rowcount > 0:
                    cancelled += 1
            else:
                cur = conn.execute(
                    "UPDATE tasks SET status = 'pending', worker_version = NULL, "
                    "worker_id = NULL, heartbeat_at = NULL, updated_at = ? "
                    "WHERE id = ? AND status = 'running'",
                    (now_iso, row["id"]),
                )
                if cur.rowcount > 0:
                    requeued += 1
    return {"requeued": requeued, "cancelled": cancelled}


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
    apply_channel_effects: bool = True,
    worker_id: str | None = None,
) -> str | None:
    """Atomically finalize a 'running' task, preserving any accepted cancellation and fencing zombie workers."""
    now = _now()
    norm_wid = (worker_id or "").strip() or None
    owner_clause = " AND worker_id = ?" if norm_wid is not None else ""
    owner_params: tuple[object, ...] = (norm_wid,) if norm_wid is not None else ()
    with _transaction(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = ?, result = ?, error = ?, updated_at = ?, "
            "conversation_id = COALESCE(?, conversation_id), "
            "tokens_used = COALESCE(?, tokens_used), "
            "routed_model = COALESCE(?, routed_model), "
            "route_reason = COALESCE(?, route_reason) "
            f"WHERE id = ? AND status = 'running'{owner_clause}",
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
                *owner_params,
            ),
        )
        if cur.rowcount > 0:
            if status == "done" and apply_channel_effects:
                meta = conn.execute(
                    "SELECT channel_id, source, created_at, "
                    "base_memory_version, compact_upto_task_id "
                    "FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                ch_id = (str(meta["channel_id"]).strip() if meta and meta["channel_id"] else "")
                if ch_id:
                    src = str(meta["source"] or "") if meta else ""
                    if src == "compact":
                        sanitized_result = _redact_memory(result)
                        if not sanitized_result.strip():
                            conn.execute(
                                "UPDATE tasks SET status = 'failed', result = NULL, "
                                "error = 'Compact failed: model returned an empty summary.', "
                                "updated_at = ? WHERE id = ?",
                                (now, task_id),
                            )
                            return "failed"

                        ch_row = conn.execute(
                            "SELECT memory_version FROM channels WHERE channel_id = ?",
                            (ch_id,),
                        ).fetchone()
                        if ch_row is None:
                            conn.execute(
                                "UPDATE tasks SET status = 'failed', result = NULL, "
                                "error = 'Compact failed: channel no longer exists.', "
                                "updated_at = ? WHERE id = ?",
                                (now, task_id),
                            )
                            return "failed"

                        current_ver = int(ch_row["memory_version"] or 0)
                        base_ver = meta["base_memory_version"]
                        if base_ver is not None and int(base_ver) != current_ver:
                            conn.execute(
                                "UPDATE tasks SET status = 'failed', result = NULL, "
                                "error = 'Compact rejected: channel memory changed or was reset while compaction was in flight.', "
                                "updated_at = ? WHERE id = ?",
                                (now, task_id),
                            )
                            return "failed"

                        limit = (
                            _default_memory_max_chars()
                            if memory_max_chars is None
                            else max(0, int(memory_max_chars))
                        )
                        compact_upto = meta["compact_upto_task_id"]
                        compact_created_at = str(meta["created_at"] or "")
                        if compact_upto is not None:
                            remaining_row = conn.execute(
                                "SELECT COUNT(*) AS cnt FROM tasks "
                                "WHERE channel_id = ? "
                                "AND status = 'done' "
                                "AND (source IS NULL OR source != 'compact') "
                                "AND (id > ? OR updated_at > ?)",
                                (ch_id, int(compact_upto), compact_created_at),
                            ).fetchone()
                        else:
                            remaining_row = conn.execute(
                                "SELECT COUNT(*) AS cnt FROM tasks "
                                "WHERE channel_id = ? "
                                "AND status = 'done' "
                                "AND (source IS NULL OR source != 'compact') "
                                "AND (updated_at > ? OR (updated_at = ? AND id > ?))",
                                (ch_id, compact_created_at, compact_created_at, task_id),
                            ).fetchone()
                        remaining = int(remaining_row["cnt"]) if remaining_row else 0
                        upd_cur = conn.execute(
                            "UPDATE channels SET memory_summary = ?, "
                            "tasks_since_compact = ?, memory_version = memory_version + 1, "
                            "updated_at = ? WHERE channel_id = ? AND memory_version = ?",
                            (
                                truncate_memory(sanitized_result, limit),
                                remaining,
                                now,
                                ch_id,
                                current_ver,
                            ),
                        )
                        if upd_cur.rowcount == 0:
                            conn.execute(
                                "UPDATE tasks SET status = 'failed', result = NULL, "
                                "error = 'Compact rejected: channel memory changed concurrently.', "
                                "updated_at = ? WHERE id = ?",
                                (now, task_id),
                            )
                            return "failed"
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
            f"WHERE id = ? AND status = 'cancelling'{owner_clause}",
            (
                now,
                conversation_id,
                tokens_used,
                routed_model,
                route_reason,
                task_id,
                *owner_params,
            ),
        )
        if cur.rowcount > 0:
            return "cancelled"

        row = conn.execute(
            "SELECT status, worker_id FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        if (
            norm_wid is not None
            and row["worker_id"] != norm_wid
            and row["status"] in ("running", "pending", "cancelling", "awaiting_approval")
        ):
            return "reclaimed"
        return str(row["status"])


def reconcile_interrupted_task(
    task_id: int,
    *,
    worker_id: str | None = None,
) -> str | None:
    """Atomically finalize a 'cancelling' task as cancelled, or requeue if still 'running'."""
    now = _now()
    norm_wid = (worker_id or "").strip() or None
    owner_clause = " AND worker_id = ?" if norm_wid is not None else ""
    owner_params: tuple[object, ...] = (norm_wid,) if norm_wid is not None else ()
    with _transaction(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', worker_version = NULL, "
            "worker_id = NULL, heartbeat_at = NULL, "
            "error = COALESCE(error, 'Cancelled by user.'), updated_at = ? "
            f"WHERE id = ? AND status = 'cancelling'{owner_clause}",
            (now, task_id, *owner_params),
        )
        if cur.rowcount > 0:
            return "cancelled"

        cur = conn.execute(
            "UPDATE tasks SET status = 'pending', worker_version = NULL, "
            "worker_id = NULL, heartbeat_at = NULL, updated_at = ? "
            f"WHERE id = ? AND status = 'running'{owner_clause}",
            (now, task_id, *owner_params),
        )
        if cur.rowcount > 0:
            return "pending"

        row = conn.execute(
            "SELECT status, worker_id FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        if (
            norm_wid is not None
            and row["worker_id"] != norm_wid
            and row["status"] in ("running", "pending", "cancelling", "awaiting_approval")
        ):
            return "reclaimed"
        return str(row["status"])


def requeue_task(task_id: int) -> bool:
    with _transaction(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'pending', worker_version = NULL, "
            "worker_id = NULL, heartbeat_at = NULL, updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            (_now(), task_id),
        )
        return cur.rowcount > 0


def requeue_running_tasks() -> int:
    now = _now()
    with _transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE tasks SET status = 'cancelled', worker_version = NULL, "
            "worker_id = NULL, heartbeat_at = NULL, "
            "error = COALESCE(error, 'Cancelled before worker restart.'), updated_at = ? "
            "WHERE status = 'cancelling'",
            (now,),
        )
        cur = conn.execute(
            "UPDATE tasks SET status = 'pending', worker_version = NULL, "
            "worker_id = NULL, heartbeat_at = NULL, updated_at = ? "
            "WHERE status = 'running'",
            (now,),
        )
        return cur.rowcount


def get_task(task_id: int) -> dict | None:
    with _transaction() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None


def list_tasks(
    limit: int = 20,
    status: str | None = None,
    *,
    exclude_sources: tuple[str, ...] = (),
    lane: str | None = None,
) -> list[dict]:
    clauses: list[str] = []
    params: list[object] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if exclude_sources:
        placeholders = ",".join("?" for _ in exclude_sources)
        clauses.append(f"(source IS NULL OR source NOT IN ({placeholders}))")
        params.extend(exclude_sources)
    norm_lane = _normalize_worker_lane(lane)
    if norm_lane == "fast":
        clauses.append("(lane = 'fast' OR lane IS NULL)")
    elif norm_lane == "heavy":
        clauses.append("lane = 'heavy'")
    params.append(limit)
    where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    with _transaction() as conn:
        rows = conn.execute(
            f"SELECT * FROM tasks {where_sql}ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def is_cancel_requested(task_id: int) -> bool:
    with _transaction() as conn:
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return bool(row and row["status"] in ("cancelling", "cancelled"))


def mark_task_cancelled(
    task_id: int,
    error: str | None = None,
    *,
    worker_id: str | None = None,
) -> bool:
    norm_wid = (worker_id or "").strip() or None
    owner_clause = " AND worker_id = ?" if norm_wid is not None else ""
    owner_params: tuple[object, ...] = (norm_wid,) if norm_wid is not None else ()
    with _transaction(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', worker_version = NULL, "
            "worker_id = NULL, heartbeat_at = NULL, "
            "error = COALESCE(?, error), updated_at = ? "
            f"WHERE id = ? AND status IN ('running', 'cancelling'){owner_clause}",
            (error, _now(), task_id, *owner_params),
        )
        return cur.rowcount > 0


def cancel_task(task_id: int) -> bool:
    now = _now()
    with _transaction(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelled', worker_version = NULL, updated_at = ? "
            "WHERE id = ? AND status IN ('pending', 'awaiting_approval')",
            (now, task_id),
        )
        if cur.rowcount > 0:
            conn.execute(
                "UPDATE approvals SET status = 'denied', decided_by = 'cancelled', "
                "decided_at = ? WHERE task_id = ? AND status = 'pending'",
                (now, task_id),
            )
            return True
        cur = conn.execute(
            "UPDATE tasks SET status = 'cancelling', updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            (now, task_id),
        )
        return cur.rowcount > 0


def create_approval(
    task_id: int,
    *,
    risk_score: int,
    reason: str,
    requested_action: str,
    ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
    now: datetime | str | None = None,
    context_hash: str | None = None,
) -> dict | None:
    """Atomically create a pending approval (idempotent) and move task to awaiting_approval."""
    now_dt = _now_dt(now)
    now_iso = now_dt.isoformat()
    ttl = max(1, int(ttl_seconds))
    expires_iso = (now_dt + timedelta(seconds=ttl)).isoformat()
    clean_reason = _redact_memory(reason)
    clean_action = _redact_memory(requested_action)
    clamped_risk = max(1, min(10, int(risk_score)))
    norm_hash = (context_hash or "").strip() or None

    with _transaction(immediate=True) as conn:
        task_row = conn.execute(
            "SELECT id, status FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not task_row:
            return None

        existing = conn.execute(
            "SELECT * FROM approvals WHERE task_id = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if existing is not None:
            existing_hash = existing["context_hash"]
            if norm_hash is None or existing_hash == norm_hash:
                if task_row["status"] in ("pending", "running"):
                    conn.execute(
                        "UPDATE tasks SET status = 'awaiting_approval', worker_version = NULL, "
                        "worker_id = NULL, heartbeat_at = NULL, updated_at = ? WHERE id = ?",
                        (now_iso, task_id),
                    )
                return dict(existing)
            # Context changed -> expire superseded pending approval and create a fresh one.
            conn.execute(
                "UPDATE approvals SET status = 'expired', decided_by = 'context_changed', "
                "decided_at = ? WHERE id = ? AND status = 'pending'",
                (now_iso, existing["id"]),
            )

        if task_row["status"] not in ("pending", "running", "awaiting_approval"):
            return None

        cur = conn.execute(
            "INSERT INTO approvals ("
            "task_id, risk_score, reason, requested_action, status, expires_at, "
            "created_at, context_hash"
            ") VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
            (
                task_id,
                clamped_risk,
                clean_reason,
                clean_action,
                expires_iso,
                now_iso,
                norm_hash,
            ),
        )
        approval_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE tasks SET status = 'awaiting_approval', worker_version = NULL, "
            "worker_id = NULL, heartbeat_at = NULL, updated_at = ? WHERE id = ?",
            (now_iso, task_id),
        )
        row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        assert row is not None
        return dict(row)


def get_pending_approval_for_task(task_id: int) -> dict | None:
    with _transaction() as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE task_id = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return dict(row) if row else None


def has_approved_approval(
    task_id: int,
    *,
    context_hash: str | None = None,
) -> bool:
    norm_hash = (context_hash or "").strip() or None
    with _transaction() as conn:
        if norm_hash is not None:
            row = conn.execute(
                "SELECT 1 FROM approvals "
                "WHERE task_id = ? AND status = 'approved' "
                "AND (context_hash = ? OR context_hash IS NULL) "
                "LIMIT 1",
                (task_id, norm_hash),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM approvals WHERE task_id = ? AND status = 'approved' LIMIT 1",
                (task_id,),
            ).fetchone()
        return row is not None


def resolve_approval(
    approval_id: int,
    decision: str,
    decided_by: str | int,
    *,
    now: datetime | str | None = None,
) -> dict | None:
    """Atomically resolve a pending approval; idempotent and fail-closed on expiry."""
    normalized = (decision or "").strip().lower()
    if normalized not in ("approved", "denied"):
        raise ValueError("decision must be 'approved' or 'denied'.")
    actor = str(decided_by).strip() or "unknown"
    now_dt = _now_dt(now)
    now_iso = now_dt.isoformat()

    with _transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()
        if not row:
            return None

        if row["status"] != "pending":
            result = dict(row)
            result["changed"] = False
            return result

        expires_dt = _parse_iso_utc(str(row["expires_at"]))
        if now_dt >= expires_dt:
            conn.execute(
                "UPDATE approvals SET status = 'expired', decided_by = 'ttl_expired', "
                "decided_at = ? WHERE id = ? AND status = 'pending'",
                (now_iso, approval_id),
            )
            conn.execute(
                "UPDATE tasks SET status = 'cancelled', worker_version = NULL, "
                "error = COALESCE(error, 'Approval expired (fail-closed).'), updated_at = ? "
                "WHERE id = ? AND status = 'awaiting_approval'",
                (now_iso, row["task_id"]),
            )
            updated = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            assert updated is not None
            result = dict(updated)
            result["changed"] = False
            return result

        conn.execute(
            "UPDATE approvals SET status = ?, decided_by = ?, decided_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (normalized, actor, now_iso, approval_id),
        )
        if normalized == "approved":
            conn.execute(
                "UPDATE tasks SET status = 'pending', worker_version = NULL, updated_at = ? "
                "WHERE id = ? AND status = 'awaiting_approval'",
                (now_iso, row["task_id"]),
            )
        else:
            conn.execute(
                "UPDATE tasks SET status = 'cancelled', worker_version = NULL, "
                "error = COALESCE(error, 'Approval denied by user.'), updated_at = ? "
                "WHERE id = ? AND status = 'awaiting_approval'",
                (now_iso, row["task_id"]),
            )
        updated = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        assert updated is not None
        result = dict(updated)
        result["changed"] = True
        return result


def expire_stale_approvals(*, now: datetime | str | None = None) -> int:
    """Fail-closed: expire overdue pending approvals and cancel awaiting_approval tasks."""
    now_dt = _now_dt(now)
    now_iso = now_dt.isoformat()
    expired_count = 0

    with _transaction(immediate=True) as conn:
        pending_rows = conn.execute(
            "SELECT id, task_id, expires_at FROM approvals WHERE status = 'pending'"
        ).fetchall()
        for row in pending_rows:
            if now_dt >= _parse_iso_utc(str(row["expires_at"])):
                cur = conn.execute(
                    "UPDATE approvals SET status = 'expired', decided_by = 'ttl_expired', "
                    "decided_at = ? WHERE id = ? AND status = 'pending'",
                    (now_iso, row["id"]),
                )
                if cur.rowcount > 0:
                    expired_count += 1
                    conn.execute(
                        "UPDATE tasks SET status = 'cancelled', worker_version = NULL, "
                        "error = COALESCE(error, 'Approval expired (fail-closed).'), "
                        "updated_at = ? WHERE id = ? AND status = 'awaiting_approval'",
                        (now_iso, row["task_id"]),
                    )
    return expired_count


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
    redacted_memory = (
        None
        if (reset_memory or memory_summary is None)
        else _redact_memory(memory_summary)
    )
    with _transaction() as conn:
        if reset_memory:
            conn.execute(
                "INSERT INTO channels ("
                "channel_id, name, default_workdir, skills, memory_summary, "
                "tasks_since_compact, memory_version, updated_at"
                ") VALUES (?, ?, ?, ?, '', 0, 1, ?) "
                "ON CONFLICT(channel_id) DO UPDATE SET "
                "name = COALESCE(excluded.name, channels.name), "
                "default_workdir = COALESCE(excluded.default_workdir, channels.default_workdir), "
                "skills = COALESCE(excluded.skills, channels.skills), "
                "memory_summary = '', "
                "tasks_since_compact = 0, "
                "memory_version = channels.memory_version + 1, "
                "updated_at = excluded.updated_at",
                (cid, name, default_workdir, skills, now),
            )
            conn.execute(
                "UPDATE tasks SET status = 'cancelled', "
                "error = COALESCE(error, 'Cancelled due to channel memory reset.'), "
                "updated_at = ? "
                "WHERE channel_id = ? AND source = 'compact' AND status = 'pending'",
                (now, cid),
            )
        elif redacted_memory is not None:
            conn.execute(
                "INSERT INTO channels ("
                "channel_id, name, default_workdir, skills, memory_summary, "
                "tasks_since_compact, memory_version, updated_at"
                ") VALUES (?, ?, ?, ?, ?, 0, 1, ?) "
                "ON CONFLICT(channel_id) DO UPDATE SET "
                "name = COALESCE(excluded.name, channels.name), "
                "default_workdir = COALESCE(excluded.default_workdir, channels.default_workdir), "
                "skills = COALESCE(excluded.skills, channels.skills), "
                "memory_summary = excluded.memory_summary, "
                "memory_version = channels.memory_version + 1, "
                "updated_at = excluded.updated_at",
                (cid, name, default_workdir, skills, redacted_memory, now),
            )
        else:
            conn.execute(
                "INSERT INTO channels ("
                "channel_id, name, default_workdir, skills, memory_summary, "
                "tasks_since_compact, memory_version, updated_at"
                ") VALUES (?, ?, ?, ?, '', 0, 0, ?) "
                "ON CONFLICT(channel_id) DO UPDATE SET "
                "name = COALESCE(excluded.name, channels.name), "
                "default_workdir = COALESCE(excluded.default_workdir, channels.default_workdir), "
                "skills = COALESCE(excluded.skills, channels.skills), "
                "updated_at = excluded.updated_at",
                (cid, name, default_workdir, skills, now),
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
                "UPDATE channels SET memory_summary = ?, tasks_since_compact = 0, "
                "memory_version = memory_version + 1, updated_at = ? "
                "WHERE channel_id = ?",
                (truncated, now, cid),
            )
        else:
            cur = conn.execute(
                "UPDATE channels SET memory_summary = ?, "
                "memory_version = memory_version + 1, updated_at = ? "
                "WHERE channel_id = ?",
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