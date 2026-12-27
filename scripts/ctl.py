#!/usr/bin/env python3
"""Read-only queue status viewer for mcp-gateway.

Inspects queue.db without ever creating or mutating it (SQLite URI `?mode=ro`).
Masks sensitive tokens in approval fields using `guardrails.redact_secrets()`.
Never prints `.env` values or raw unredacted task prompts.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import guardrails  # noqa: E402


def _resolve_db_path(explicit_db: str | None = None) -> Path:
    raw = (explicit_db or os.environ.get("QUEUE_DB_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return REPO_ROOT / "queue.db"


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


def _format_age(iso_ts: str | None, now: datetime) -> str:
    if not iso_ts:
        return "n/a"
    try:
        dt = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = max(0.0, (now - dt).total_seconds())
        if delta < 60:
            return f"{delta:.0f}s"
        if delta < 3600:
            return f"{delta / 60:.1f}m"
        return f"{delta / 3600:.1f}h"
    except ValueError:
        return "invalid"


def _sanitize_snippet(text: str | None, max_len: int = 120) -> str:
    redacted = guardrails.redact_secrets(str(text or ""))
    single_line = " ".join(redacted.split())
    if len(single_line) <= max_len:
        return single_line
    return single_line[: max_len - 3] + "..."


def render_snapshot(db_path: Path, limit: int = 10) -> str:
    limit = max(1, int(limit))
    if not db_path.exists():
        return f"Queue database not found: {db_path}\nNothing to display (no file was created)."

    now = datetime.now(timezone.utc)
    lines = [
        f"=== mcp-gateway Queue Status ({now.strftime('%Y-%m-%d %H:%M:%S')} UTC) ===",
        f"DB: {db_path} (read-only)",
    ]

    with closing(_connect_readonly(db_path)) as conn:
        if not _table_exists(conn, "tasks"):
            lines.append("No 'tasks' table found in database.")
            return "\n".join(lines)

        cols = _table_columns(conn, "tasks")
        has_lane = "lane" in cols
        has_worker_id = "worker_id" in cols
        has_heartbeat = "heartbeat_at" in cols

        status_rows = conn.execute(
            "SELECT COALESCE(status, 'unknown') AS status, COUNT(*) AS cnt "
            "FROM tasks GROUP BY status ORDER BY status"
        ).fetchall()
        lines.append("")
        lines.append("Tasks by status:")
        if status_rows:
            for row in status_rows:
                lines.append(f"  {row['status']}: {row['cnt']}")
        else:
            lines.append("  (empty)")

        lines.append("")
        lines.append("Tasks by lane:")
        if has_lane:
            lane_rows = conn.execute(
                "SELECT CASE WHEN lane IS NULL OR TRIM(lane) = '' THEN 'legacy' ELSE lane END AS lane_key, "
                "COUNT(*) AS cnt FROM tasks GROUP BY lane_key ORDER BY lane_key"
            ).fetchall()
            if lane_rows:
                for row in lane_rows:
                    lines.append(f"  {row['lane_key']}: {row['cnt']}")
            else:
                lines.append("  (empty)")
        else:
            total = conn.execute("SELECT COUNT(*) AS cnt FROM tasks").fetchone()["cnt"]
            lines.append(f"  legacy: {total}")

        # Active running tasks (no raw prompts displayed).
        sel_lane = "COALESCE(NULLIF(TRIM(lane), ''), 'legacy')" if has_lane else "'legacy'"
        sel_worker = "COALESCE(worker_id, '-')" if has_worker_id else "'-'"
        sel_hb = "heartbeat_at" if has_heartbeat else "NULL"
        running_rows = conn.execute(
            f"SELECT id, {sel_lane} AS lane_key, {sel_worker} AS worker_id, {sel_hb} AS heartbeat_at "
            "FROM tasks WHERE status IN ('running', 'cancelling') ORDER BY id ASC LIMIT ?",
            (limit,),
        ).fetchall()

        lines.append("")
        lines.append(f"Active running tasks (limit {limit}):")
        if running_rows:
            for row in running_rows:
                age = _format_age(row["heartbeat_at"], now)
                lines.append(
                    f"  #{row['id']} | lane={row['lane_key']} | worker={row['worker_id']} | "
                    f"heartbeat_age={age}"
                )
        else:
            lines.append("  (none)")

        # Pending human-in-the-loop approvals (always redacted).
        lines.append("")
        lines.append(f"Pending approvals (limit {limit}):")
        if _table_exists(conn, "approvals"):
            ap_rows = conn.execute(
                "SELECT a.id, a.task_id, a.risk_score, a.expires_at, a.reason, a.requested_action "
                "FROM approvals a "
                "WHERE a.status = 'pending' "
                "ORDER BY a.id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            if ap_rows:
                for row in ap_rows:
                    reason = _sanitize_snippet(row["reason"], 100)
                    action = _sanitize_snippet(row["requested_action"], 100)
                    lines.append(
                        f"  approval #{row['id']} (task #{row['task_id']}) | "
                        f"risk={row['risk_score']}/10 | expires={row['expires_at']}"
                    )
                    lines.append(f"    reason: {reason}")
                    lines.append(f"    action: {action}")
            else:
                lines.append("  (none)")
        else:
            lines.append("  (approvals table not present)")

    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only queue status viewer for mcp-gateway."
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to SQLite queue database (default: QUEUE_DB_PATH or <repo>/queue.db).",
    )
    parser.add_argument(
        "--watch",
        type=float,
        default=0.0,
        help="Refresh interval in seconds (0 = print a single snapshot and exit).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Max running tasks and pending approvals to show (default: 10).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    db_path = _resolve_db_path(args.db)
    watch_sec = max(0.0, float(args.watch))

    if watch_sec == 0.0:
        print(render_snapshot(db_path, limit=args.limit))
        return 0

    try:
        while True:
            print(render_snapshot(db_path, limit=args.limit))
            print("")
            time.sleep(watch_sec)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
