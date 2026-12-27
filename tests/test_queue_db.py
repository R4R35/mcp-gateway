import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import queue_db


class TestQueueDB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_queue.db"
        self._prev_db_env = os.environ.get("QUEUE_DB_PATH")
        self._prev_mem_env = os.environ.get("CHANNEL_MEMORY_MAX_CHARS")
        os.environ["QUEUE_DB_PATH"] = str(self.db_path)
        os.environ["CHANNEL_MEMORY_MAX_CHARS"] = "2000"
        queue_db.reload_db_path()

    def tearDown(self) -> None:
        if self._prev_db_env is None:
            os.environ.pop("QUEUE_DB_PATH", None)
        else:
            os.environ["QUEUE_DB_PATH"] = self._prev_db_env
        if self._prev_mem_env is None:
            os.environ.pop("CHANNEL_MEMORY_MAX_CHARS", None)
        else:
            os.environ["CHANNEL_MEMORY_MAX_CHARS"] = self._prev_mem_env
        queue_db.reload_db_path()
        self._tmpdir.cleanup()

    def test_fresh_db_enqueue_get_list_cancel(self) -> None:
        queue_db.init_db()
        tid1 = queue_db.enqueue(
            "first task",
            "/tmp/work",
            model="auto",
            effort="low",
            conversation_id="conv-1",
            source="discord",
        )
        tid2 = queue_db.enqueue("second task", source="mcp")

        task1 = queue_db.get_task(tid1)
        self.assertIsNotNone(task1)
        assert task1 is not None
        self.assertEqual(task1["status"], "pending")
        self.assertEqual(task1["workdir"], "/tmp/work")
        self.assertEqual(task1["model"], "auto")
        self.assertEqual(task1["effort"], "low")
        self.assertEqual(task1["conversation_id"], "conv-1")
        self.assertEqual(task1["source"], "discord")
        self.assertIsNone(task1["routed_model"])
        self.assertIsNone(task1["route_reason"])

        self.assertIsNone(queue_db.get_task(9999))

        all_tasks = queue_db.list_tasks(limit=10)
        self.assertEqual([t["id"] for t in all_tasks], [tid2, tid1])

        self.assertTrue(queue_db.cancel_task(tid2))
        self.assertFalse(queue_db.cancel_task(tid2))
        cancelled = queue_db.list_tasks(status="cancelled")
        self.assertEqual([t["id"] for t in cancelled], [tid2])

    def test_migrate_v01_schema_preserves_legacy_row(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    prompt TEXT NOT NULL,
                    workdir TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    result TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO tasks (prompt, workdir, status, result, error, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("legacy prompt", None, "done", "legacy answer", None, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00"),
            )
            conn.commit()
        finally:
            conn.close()

        queue_db.init_db()
        row = queue_db.get_task(1)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["prompt"], "legacy prompt")
        self.assertEqual(row["result"], "legacy answer")
        for col in (
            "model",
            "effort",
            "conversation_id",
            "tokens_used",
            "source",
            "routed_model",
            "route_reason",
            "output_mode",
            "channel_id",
            "worker_version",
            "base_memory_version",
            "compact_upto_task_id",
            "lane",
            "worker_id",
            "heartbeat_at",
        ):
            self.assertIn(col, row)
            self.assertIsNone(row[col])
        conn = queue_db.get_conn()
        try:
            channel_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(channels)").fetchall()
            }
        finally:
            conn.close()
        self.assertEqual(
            channel_cols,
            {
                "channel_id",
                "name",
                "default_workdir",
                "skills",
                "memory_summary",
                "tasks_since_compact",
                "memory_version",
                "updated_at",
            },
        )

    def test_migrate_v02_schema_adds_routing_columns(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                CREATE TABLE tasks (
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
                    source TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO tasks (prompt, status, result, created_at, updated_at, model, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("v02 prompt", "done", "v02 answer", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00", "gemini-4-hydrogen-low", "discord"),
            )
            conn.commit()
        finally:
            conn.close()

        queue_db.init_db()
        row = queue_db.get_task(1)
        assert row is not None
        self.assertEqual(row["result"], "v02 answer")
        self.assertEqual(row["model"], "gemini-4-hydrogen-low")
        self.assertIn("routed_model", row)
        self.assertIn("route_reason", row)
        self.assertIn("output_mode", row)
        self.assertIn("channel_id", row)
        self.assertIn("worker_version", row)
        self.assertIn("base_memory_version", row)
        self.assertIn("compact_upto_task_id", row)
        self.assertIn("lane", row)
        self.assertIn("worker_id", row)
        self.assertIn("heartbeat_at", row)
        self.assertIsNone(row["routed_model"])
        self.assertIsNone(row["route_reason"])
        self.assertIsNone(row["output_mode"])
        self.assertIsNone(row["channel_id"])
        self.assertIsNone(row["worker_version"])
        self.assertIsNone(row["base_memory_version"])
        self.assertIsNone(row["compact_upto_task_id"])
        self.assertIsNone(row["lane"])
        self.assertIsNone(row["worker_id"])
        self.assertIsNone(row["heartbeat_at"])

    def test_claim_fifo_requeue_and_finish_if_running_coalesce(self) -> None:
        queue_db.init_db()
        self.assertIsNone(queue_db.claim_next_task())

        tid1 = queue_db.enqueue("task 1", conversation_id="conv-init")
        tid2 = queue_db.enqueue("task 2")

        claimed1 = queue_db.claim_next_task()
        assert claimed1 is not None
        self.assertEqual(claimed1["id"], tid1)
        self.assertEqual(claimed1["status"], "running")

        self.assertTrue(queue_db.requeue_task(tid1))
        self.assertFalse(queue_db.requeue_task(tid1))

        claimed_again = queue_db.claim_next_task()
        assert claimed_again is not None
        self.assertEqual(claimed_again["id"], tid1)

        self.assertTrue(
            queue_db.update_task_routing(tid1, "gemini-4-hydrogen-low", "auto:simple (short Q&A)")
        )
        self.assertTrue(
            queue_db.finish_task_if_running(
                tid1,
                "done",
                result="completed",
                tokens_used=321,
            )
        )
        # Must not overwrite a task that is no longer running.
        self.assertFalse(queue_db.finish_task_if_running(tid1, "failed", error="late error"))

        # COALESCE keeps existing metadata when omitted.
        queue_db.finish_task(tid1, "done", result="updated")
        row1 = queue_db.get_task(tid1)
        assert row1 is not None
        self.assertEqual(row1["status"], "done")
        self.assertEqual(row1["result"], "updated")
        self.assertEqual(row1["conversation_id"], "conv-init")
        self.assertEqual(row1["tokens_used"], 321)
        self.assertEqual(row1["routed_model"], "gemini-4-hydrogen-low")
        self.assertEqual(row1["route_reason"], "auto:simple (short Q&A)")

        claimed2 = queue_db.claim_next_task()
        assert claimed2 is not None
        self.assertEqual(claimed2["id"], tid2)
        self.assertEqual(queue_db.requeue_running_tasks(), 1)
        row2 = queue_db.get_task(tid2)
        assert row2 is not None
        self.assertEqual(row2["status"], "pending")

    def test_cancel_running_task_and_mark_cancelled(self) -> None:
        queue_db.init_db()
        tid = queue_db.enqueue("long running task")
        claimed = queue_db.claim_next_task()
        assert claimed is not None
        self.assertEqual(claimed["status"], "running")

        self.assertFalse(queue_db.is_cancel_requested(tid))
        self.assertTrue(queue_db.cancel_task(tid))
        row = queue_db.get_task(tid)
        assert row is not None
        self.assertEqual(row["status"], "cancelling")
        self.assertTrue(queue_db.is_cancel_requested(tid))

        # Cancelling twice is idempotent/false.
        self.assertFalse(queue_db.cancel_task(tid))

        # A late worker completion must not clobber 'cancelling'.
        self.assertFalse(queue_db.finish_task_if_running(tid, "done", result="late"))

        self.assertTrue(queue_db.mark_task_cancelled(tid, error="Cancelled by user."))
        final_row = queue_db.get_task(tid)
        assert final_row is not None
        self.assertEqual(final_row["status"], "cancelled")
        self.assertEqual(final_row["error"], "Cancelled by user.")

    def test_requeue_running_tasks_finalizes_stale_cancelling(self) -> None:
        queue_db.init_db()
        tid1 = queue_db.enqueue("normal running")
        tid2 = queue_db.enqueue("was cancelling")
        c1 = queue_db.claim_next_task()
        c2 = queue_db.claim_next_task()
        assert c1 is not None and c2 is not None
        self.assertEqual(c1["id"], tid1)
        self.assertEqual(c2["id"], tid2)

        self.assertTrue(queue_db.cancel_task(tid2))
        self.assertEqual(queue_db.requeue_running_tasks(), 1)

        row1 = queue_db.get_task(tid1)
        row2 = queue_db.get_task(tid2)
        assert row1 is not None and row2 is not None
        self.assertEqual(row1["status"], "pending")
        self.assertEqual(row2["status"], "cancelled")

    def test_complete_task_reconciles_running_and_cancelling_atomically(self) -> None:
        queue_db.init_db()
        t1 = queue_db.enqueue("normal finish")
        t2 = queue_db.enqueue("race with cancel")
        t3 = queue_db.enqueue("already done")

        c1 = queue_db.claim_next_task()
        assert c1 is not None and c1["id"] == t1
        self.assertEqual(
            queue_db.complete_task(t1, "done", result="ok", tokens_used=50),
            "done",
        )
        r1 = queue_db.get_task(t1)
        assert r1 is not None
        self.assertEqual(r1["status"], "done")
        self.assertEqual(r1["result"], "ok")
        self.assertEqual(r1["tokens_used"], 50)

        c2 = queue_db.claim_next_task()
        assert c2 is not None and c2["id"] == t2
        self.assertTrue(queue_db.cancel_task(t2))  # now cancelling
        self.assertEqual(
            queue_db.complete_task(t2, "done", result="late", tokens_used=99),
            "cancelled",
        )
        r2 = queue_db.get_task(t2)
        assert r2 is not None
        self.assertEqual(r2["status"], "cancelled")
        self.assertEqual(r2["tokens_used"], 99)

        c3 = queue_db.claim_next_task()
        assert c3 is not None and c3["id"] == t3
        queue_db.finish_task(t3, "done", result="first")
        self.assertEqual(queue_db.complete_task(t3, "failed", error="nope"), "done")
        r3 = queue_db.get_task(t3)
        assert r3 is not None
        self.assertEqual(r3["status"], "done")
        self.assertEqual(r3["result"], "first")

        self.assertIsNone(queue_db.complete_task(99999, "done", result="ghost"))

    def test_reconcile_interrupted_task_atomically(self) -> None:
        queue_db.init_db()
        t_run = queue_db.enqueue("interrupted while running")
        t_cancel = queue_db.enqueue("interrupted while cancelling")

        c1 = queue_db.claim_next_task()
        c2 = queue_db.claim_next_task()
        assert c1 is not None and c2 is not None
        self.assertEqual(c1["id"], t_run)
        self.assertEqual(c2["id"], t_cancel)
        self.assertTrue(queue_db.cancel_task(t_cancel))

        self.assertEqual(queue_db.reconcile_interrupted_task(t_run), "pending")
        self.assertEqual(queue_db.reconcile_interrupted_task(t_cancel), "cancelled")
        self.assertEqual(queue_db.get_task(t_run)["status"], "pending")  # type: ignore[index]
        self.assertEqual(queue_db.get_task(t_cancel)["status"], "cancelled")  # type: ignore[index]
        self.assertIsNone(queue_db.reconcile_interrupted_task(99999))

    def test_enqueue_persists_output_mode(self) -> None:
        queue_db.init_db()
        tid_v = queue_db.enqueue("detailed task", output_mode="verbose")
        tid_default = queue_db.enqueue("default task")
        row_v = queue_db.get_task(tid_v)
        row_d = queue_db.get_task(tid_default)
        assert row_v is not None and row_d is not None
        self.assertEqual(row_v["output_mode"], "verbose")
        self.assertIsNone(row_d["output_mode"])

    def test_channels_crud_memory_and_atomic_task_completion(self) -> None:
        queue_db.init_db()
        self.assertIsNone(queue_db.get_channel("111"))

        ch = queue_db.upsert_channel(
            "111",
            name="proj-a",
            default_workdir="/tmp/a",
            skills="concise",
        )
        self.assertEqual(ch["channel_id"], "111")
        self.assertEqual(ch["name"], "proj-a")
        self.assertEqual(ch["default_workdir"], "/tmp/a")
        self.assertEqual(ch["skills"], "concise")
        self.assertEqual(ch["memory_summary"], "")
        self.assertEqual(ch["tasks_since_compact"], 0)

        # Updating skills preserves name, default_workdir, memory_summary, and counter.
        queue_db.update_channel_memory("111", "prior summary", reset_counter=False)
        ch_updated = queue_db.upsert_channel("111", skills="concise,review")
        self.assertEqual(ch_updated["name"], "proj-a")
        self.assertEqual(ch_updated["default_workdir"], "/tmp/a")
        self.assertEqual(ch_updated["skills"], "concise,review")
        self.assertEqual(ch_updated["memory_summary"], "prior summary")

        # Enqueue channel task vs stateless task vs other channel.
        tid_done = queue_db.enqueue("first done", channel_id="111", source="discord")
        tid_fail = queue_db.enqueue("will fail", channel_id="111", source="discord")
        tid_stateless = queue_db.enqueue("stateless task", source="discord")
        tid_other = queue_db.enqueue("other channel", channel_id="222", source="discord")

        self.assertEqual(queue_db.get_task(tid_done)["channel_id"], "111")  # type: ignore[index]
        self.assertIsNone(queue_db.get_task(tid_stateless)["channel_id"])  # type: ignore[index]

        # Claim and complete done task -> increments tasks_since_compact atomically.
        c1 = queue_db.claim_next_task()
        assert c1 is not None and c1["id"] == tid_done
        self.assertEqual(queue_db.complete_task(tid_done, "done", result="implemented auth"), "done")
        self.assertEqual(queue_db.get_channel("111")["tasks_since_compact"], 1)  # type: ignore[index]

        # Failed task must NOT increment tasks_since_compact.
        c2 = queue_db.claim_next_task()
        assert c2 is not None and c2["id"] == tid_fail
        self.assertEqual(queue_db.complete_task(tid_fail, "failed", error="boom"), "failed")
        self.assertEqual(queue_db.get_channel("111")["tasks_since_compact"], 1)  # type: ignore[index]

        # Finish stateless & other channel tasks.
        c3 = queue_db.claim_next_task()
        assert c3 is not None and c3["id"] == tid_stateless
        queue_db.complete_task(tid_stateless, "done", result="stateless ok")
        c4 = queue_db.claim_next_task()
        assert c4 is not None and c4["id"] == tid_other
        queue_db.complete_task(tid_other, "done", result="other ok")

        # Complete a second done task on channel 111.
        tid_done2 = queue_db.enqueue("second done", channel_id="111", source="discord")
        c5 = queue_db.claim_next_task()
        assert c5 is not None and c5["id"] == tid_done2
        queue_db.complete_task(tid_done2, "done", result="added tests")
        self.assertEqual(queue_db.get_channel("111")["tasks_since_compact"], 2)  # type: ignore[index]

        # Compact task updates memory_summary (truncated) and resets counter atomically.
        tid_compact = queue_db.enqueue("compact summary", channel_id="111", source="compact")
        c6 = queue_db.claim_next_task()
        assert c6 is not None and c6["id"] == tid_compact
        self.assertEqual(
            queue_db.complete_task(
                tid_compact,
                "done",
                result="A" * 50,
                memory_max_chars=20,
            ),
            "done",
        )
        ch_after = queue_db.get_channel("111")
        assert ch_after is not None
        self.assertLessEqual(len(ch_after["memory_summary"]), 20)
        self.assertEqual(ch_after["memory_summary"], "A" * 20)
        self.assertEqual(ch_after["tasks_since_compact"], 0)

        # list_channel_tasks excludes failed, other channels, and compact tasks, in chronological order.
        recent = queue_db.list_channel_tasks("111", status="done", limit=5)
        self.assertEqual([t["id"] for t in recent], [tid_done, tid_done2])

        # reset_memory clears memory and counter.
        ch_reset = queue_db.upsert_channel("111", reset_memory=True)
        self.assertEqual(ch_reset["memory_summary"], "")
        self.assertEqual(ch_reset["tasks_since_compact"], 0)
        self.assertEqual(ch_reset["skills"], "concise,review")

    def test_channel_memory_redacts_secrets_on_write(self) -> None:
        queue_db.init_db()
        bot_tok = "tok_secret_bot_9999"
        gh_tok = "ghp_" + "A" * 24
        sk_tok = "sk-" + "B" * 24
        raw = f"bot={bot_tok} gh={gh_tok} sk={sk_tok}"

        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": bot_tok}, clear=False):
            # 1) upsert_channel path (both insert and update).
            ch = queue_db.upsert_channel("222", name="sec", memory_summary=raw)
            for secret in (bot_tok, gh_tok, sk_tok):
                self.assertNotIn(secret, ch["memory_summary"])
            self.assertIn("[REDACTED]", ch["memory_summary"])

            ch_upd = queue_db.upsert_channel("222", memory_summary=raw)
            for secret in (bot_tok, gh_tok, sk_tok):
                self.assertNotIn(secret, ch_upd["memory_summary"])

            # 2) update_channel_memory path (must redact BEFORE truncation).
            prefix_secret = f"tok={gh_tok}"
            queue_db.update_channel_memory("222", prefix_secret, max_chars=20)
            mem_upd = queue_db.get_channel("222")["memory_summary"]  # type: ignore[index]
            self.assertNotIn("ghp_", mem_upd)
            self.assertIn("[REDACTED]", mem_upd)
            self.assertLessEqual(len(mem_upd), 20)

            # 3) complete_task path for source='compact' (must redact BEFORE truncation).
            tid_cmp = queue_db.enqueue("compact", channel_id="222", source="compact")
            claimed = queue_db.claim_next_task()
            assert claimed is not None and claimed["id"] == tid_cmp
            queue_db.complete_task(
                tid_cmp,
                "done",
                result=f"key={sk_tok} bot={bot_tok}",
                memory_max_chars=24,
            )
            mem_cmp = queue_db.get_channel("222")["memory_summary"]  # type: ignore[index]
            for secret in (bot_tok, sk_tok, "sk-"):
                self.assertNotIn(secret, mem_cmp)
            self.assertIn("[REDACTED]", mem_cmp)
            self.assertLessEqual(len(mem_cmp), 24)

    def test_compact_preserves_counter_for_tasks_completed_while_compact_was_in_flight(self) -> None:
        queue_db.init_db()
        queue_db.upsert_channel("333", name="race")

        # Complete t1 BEFORE compact is created.
        t1 = queue_db.enqueue("before compact", channel_id="333", source="discord")
        c1 = queue_db.claim_next_task()
        assert c1 is not None and c1["id"] == t1
        queue_db.complete_task(t1, "done", result="done 1")
        self.assertEqual(queue_db.get_channel("333")["tasks_since_compact"], 1)  # type: ignore[index]

        # Enqueue an in-flight task BEFORE compact, then enqueue compact strictly later.
        t_inflight = queue_db.enqueue("inflight before compact", channel_id="333", source="discord")
        c_inflight = queue_db.claim_next_task()
        assert c_inflight is not None and c_inflight["id"] == t_inflight
        time.sleep(0.01)

        t_cmp = queue_db.enqueue("compact 1", channel_id="333", source="compact")
        c_cmp = queue_db.claim_next_task()
        assert c_cmp is not None and c_cmp["id"] == t_cmp
        time.sleep(0.01)

        # Finish t_inflight AND enqueue+finish t2 while compact is running.
        queue_db.complete_task(t_inflight, "done", result="finished during compact")
        t2 = queue_db.enqueue("during compact", channel_id="333", source="discord")
        c2 = queue_db.claim_next_task()
        assert c2 is not None and c2["id"] == t2
        queue_db.complete_task(t2, "done", result="done 2")
        self.assertEqual(queue_db.get_channel("333")["tasks_since_compact"], 3)  # type: ignore[index]

        # Now finish compact -> only the 2 tasks completed after t_cmp.created_at should remain.
        queue_db.complete_task(t_cmp, "done", result="summary 1", memory_max_chars=2000)
        ch_after = queue_db.get_channel("333")
        assert ch_after is not None
        self.assertEqual(ch_after["memory_summary"], "summary 1")
        self.assertEqual(ch_after["tasks_since_compact"], 2)

        # Second compact with no concurrent completions resets counter cleanly to 0.
        time.sleep(0.01)
        t_cmp2 = queue_db.enqueue("compact 2", channel_id="333", source="compact")
        c_cmp2 = queue_db.claim_next_task()
        assert c_cmp2 is not None and c_cmp2["id"] == t_cmp2
        queue_db.complete_task(t_cmp2, "done", result="summary 2", memory_max_chars=2000)
        ch_final = queue_db.get_channel("333")
        assert ch_final is not None
        self.assertEqual(ch_final["memory_summary"], "summary 2")
        self.assertEqual(ch_final["tasks_since_compact"], 0)

    def test_memory_revision_rejects_stale_and_reset_compacts(self) -> None:
        queue_db.init_db()
        queue_db.upsert_channel("444", name="rev-ch")

        # Two concurrent compactions snapshot version 0.
        t_cmp_a = queue_db.enqueue(
            "compact A", channel_id="444", source="compact", base_memory_version=0
        )
        t_cmp_b = queue_db.enqueue(
            "compact B", channel_id="444", source="compact", base_memory_version=0
        )
        ca = queue_db.claim_next_task()
        cb = queue_db.claim_next_task()
        assert ca is not None and cb is not None

        # First commits and bumps memory_version to 1.
        self.assertEqual(
            queue_db.complete_task(t_cmp_a, "done", result="summary A", memory_max_chars=2000),
            "done",
        )
        ch1 = queue_db.get_channel("444")
        assert ch1 is not None
        self.assertEqual(ch1["memory_summary"], "summary A")
        self.assertEqual(ch1["memory_version"], 1)

        # Second has obsolete base_memory_version=0 -> fails without clobbering A.
        self.assertEqual(
            queue_db.complete_task(t_cmp_b, "done", result="summary B", memory_max_chars=2000),
            "failed",
        )
        ch2 = queue_db.get_channel("444")
        assert ch2 is not None
        self.assertEqual(ch2["memory_summary"], "summary A")
        self.assertEqual(ch2["memory_version"], 1)

        # Reset while a new compact is pending/running cancels pending and rejects running.
        t_cmp_pending = queue_db.enqueue(
            "compact pending", channel_id="444", source="compact", base_memory_version=1
        )
        t_cmp_running = queue_db.enqueue(
            "compact running", channel_id="444", source="compact", base_memory_version=1
        )
        cr = queue_db.claim_next_task()
        assert cr is not None and cr["id"] == t_cmp_pending
        cr2 = queue_db.claim_next_task()
        assert cr2 is not None and cr2["id"] == t_cmp_running
        t_cmp_still_pending = queue_db.enqueue(
            "compact still pending", channel_id="444", source="compact", base_memory_version=1
        )

        ch_reset = queue_db.upsert_channel("444", reset_memory=True)
        self.assertEqual(ch_reset["memory_summary"], "")
        self.assertEqual(ch_reset["tasks_since_compact"], 0)
        self.assertEqual(ch_reset["memory_version"], 2)
        self.assertEqual(queue_db.get_task(t_cmp_still_pending)["status"], "cancelled")  # type: ignore[index]

        # Running compact from pre-reset snapshot fails and does NOT restore old summary.
        self.assertEqual(
            queue_db.complete_task(t_cmp_running, "done", result="stale summary", memory_max_chars=2000),
            "failed",
        )
        ch_after = queue_db.get_channel("444")
        assert ch_after is not None
        self.assertEqual(ch_after["memory_summary"], "")
        self.assertEqual(ch_after["memory_version"], 2)

    def test_blank_compact_result_fails_without_touching_memory(self) -> None:
        queue_db.init_db()
        queue_db.upsert_channel("555", name="blank-ch", memory_summary="keep me")
        queue_db.increment_channel_tasks("555")
        ver = queue_db.get_channel("555")["memory_version"]  # type: ignore[index]

        t_cmp = queue_db.enqueue(
            "compact blank", channel_id="555", source="compact", base_memory_version=ver
        )
        claimed = queue_db.claim_next_task()
        assert claimed is not None and claimed["id"] == t_cmp

        self.assertEqual(
            queue_db.complete_task(t_cmp, "done", result="   ", memory_max_chars=2000),
            "failed",
        )
        row = queue_db.get_task(t_cmp)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertIn("empty", str(row["error"]).lower())
        ch = queue_db.get_channel("555")
        assert ch is not None
        self.assertEqual(ch["memory_summary"], "keep me")
        self.assertEqual(ch["tasks_since_compact"], 1)

    def test_compact_upto_task_id_boundary_counts_later_tasks(self) -> None:
        queue_db.init_db()
        queue_db.upsert_channel("666", name="bound-ch")

        t1 = queue_db.enqueue("included", channel_id="666", source="discord")
        c1 = queue_db.claim_next_task()
        assert c1 is not None
        queue_db.complete_task(t1, "done", result="r1")

        # t2 is enqueued AFTER t1 (outside snapshot boundary) even before t_cmp is enqueued.
        t2 = queue_db.enqueue("after snapshot", channel_id="666", source="discord")
        c2 = queue_db.claim_next_task()
        assert c2 is not None
        queue_db.complete_task(t2, "done", result="r2")

        t_cmp = queue_db.enqueue(
            "compact",
            channel_id="666",
            source="compact",
            base_memory_version=0,
            compact_upto_task_id=t1,
        )
        cc = queue_db.claim_next_task()
        assert cc is not None
        self.assertEqual(
            queue_db.complete_task(t_cmp, "done", result="summary up to t1", memory_max_chars=2000),
            "done",
        )
        ch = queue_db.get_channel("666")
        assert ch is not None
        self.assertEqual(ch["tasks_since_compact"], 1)

    def test_upsert_channel_preserves_memory_and_counter_atomically(self) -> None:
        queue_db.init_db()
        queue_db.upsert_channel("777", name="orig", default_workdir="/tmp/w", skills="concise")
        queue_db.update_channel_memory("777", "saved mem", reset_counter=False, max_chars=2000)
        queue_db.increment_channel_tasks("777")
        ver_before = queue_db.get_channel("777")["memory_version"]  # type: ignore[index]

        updated = queue_db.upsert_channel("777", skills="concise,other")
        self.assertEqual(updated["name"], "orig")
        self.assertEqual(updated["default_workdir"], "/tmp/w")
        self.assertEqual(updated["skills"], "concise,other")
        self.assertEqual(updated["memory_summary"], "saved mem")
        self.assertEqual(updated["tasks_since_compact"], 1)
        self.assertEqual(updated["memory_version"], ver_before)

    def test_incompatible_worker_trigger_and_channel_filtering(self) -> None:
        queue_db.init_db()
        t_ch = queue_db.enqueue("channel task", channel_id="888", source="discord")
        t_cmp = queue_db.enqueue("compact task", channel_id="888", source="compact")
        t_plain = queue_db.enqueue("stateless task", source="mcp")

        # Legacy worker UPDATE without worker_version >= 6 must abort for channel/compact tasks.
        conn = queue_db.get_conn()
        try:
            for tid in (t_ch, t_cmp):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "UPDATE tasks SET status = 'running', updated_at = '2026-01-01T00:00:00+00:00' "
                        "WHERE id = ? AND status = 'pending'",
                        (tid,),
                    )
                    conn.commit()
                conn.rollback()
        finally:
            conn.close()

        # claim_next_task(include_channel_tasks=False) skips channel and compact tasks.
        claimed_plain = queue_db.claim_next_task(include_channel_tasks=False)
        assert claimed_plain is not None
        self.assertEqual(claimed_plain["id"], t_plain)

        # Requeue clears worker_version back to None.
        self.assertTrue(queue_db.requeue_task(t_plain))
        self.assertIsNone(queue_db.get_task(t_plain)["worker_version"])  # type: ignore[index]

        # Normal worker (protocol version >= 6) can claim channel task.
        claimed_ch = queue_db.claim_next_task()
        assert claimed_ch is not None
        self.assertEqual(claimed_ch["id"], t_ch)
        self.assertEqual(claimed_ch["worker_version"], queue_db.QUEUE_PROTOCOL_VERSION)

    def test_approvals_table_lifecycle_idempotency_redaction_and_ttl(self) -> None:
        queue_db.init_db()
        conn = queue_db.get_conn()
        try:
            cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(approvals)").fetchall()
            }
        finally:
            conn.close()
        self.assertEqual(
            cols,
            {
                "id",
                "task_id",
                "risk_score",
                "reason",
                "requested_action",
                "status",
                "expires_at",
                "decided_by",
                "decided_at",
                "created_at",
                "context_hash",
            },
        )

        t0 = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
        bot_tok = "discord_tok_approval_secret_777"
        gh_tok = "ghp_" + "Q" * 24

        # 1) Create approval redacts secrets before persisting, moves task to awaiting_approval, and is idempotent.
        tid1 = queue_db.enqueue(
            f"run pip install pkg --token {bot_tok}",
            workdir="/tmp/proj",
            channel_id="500",
            output_mode="verbose",
            source="discord",
        )
        c1 = queue_db.claim_next_task()
        assert c1 is not None and c1["id"] == tid1
        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": bot_tok}, clear=False):
            ap1 = queue_db.create_approval(
                tid1,
                risk_score=8,
                reason=f"Needs approval token={gh_tok}",
                requested_action=f"pip install pkg {bot_tok}",
                ttl_seconds=600,
                now=t0,
            )
        assert ap1 is not None
        self.assertEqual(ap1["status"], "pending")
        self.assertEqual(ap1["risk_score"], 8)
        for leak in (bot_tok, gh_tok):
            self.assertNotIn(leak, ap1["reason"])
            self.assertNotIn(leak, ap1["requested_action"])
        self.assertIn("[REDACTED]", ap1["reason"])
        self.assertIn("[REDACTED]", ap1["requested_action"])

        t1_row = queue_db.get_task(tid1)
        assert t1_row is not None
        self.assertEqual(t1_row["status"], "awaiting_approval")
        self.assertIsNone(t1_row["worker_version"])
        self.assertEqual(queue_db.get_pending_approval_for_task(tid1)["id"], ap1["id"])  # type: ignore[index]
        self.assertFalse(queue_db.has_approved_approval(tid1))

        # Calling create_approval again is idempotent (same row, no duplicate).
        ap1_dup = queue_db.create_approval(
            tid1,
            risk_score=8,
            reason="dup",
            requested_action="dup",
            ttl_seconds=600,
            now=t0 + timedelta(seconds=5),
        )
        assert ap1_dup is not None
        self.assertEqual(ap1_dup["id"], ap1["id"])

        # 2) Approve returns task to pending preserving channel_id, workdir, output_mode.
        res_ok = queue_db.resolve_approval(
            ap1["id"], "approved", "100", now=t0 + timedelta(seconds=30)
        )
        assert res_ok is not None
        self.assertTrue(res_ok["changed"])
        self.assertEqual(res_ok["status"], "approved")
        self.assertTrue(queue_db.has_approved_approval(tid1))
        self.assertIsNone(queue_db.get_pending_approval_for_task(tid1))
        t1_resumed = queue_db.get_task(tid1)
        assert t1_resumed is not None
        self.assertEqual(t1_resumed["status"], "pending")
        self.assertEqual(t1_resumed["channel_id"], "500")
        self.assertEqual(t1_resumed["workdir"], "/tmp/proj")
        self.assertEqual(t1_resumed["output_mode"], "verbose")

        # Double-resolve is idempotent and does NOT overwrite decision or cancel task.
        res_dup = queue_db.resolve_approval(
            ap1["id"], "denied", "200", now=t0 + timedelta(seconds=40)
        )
        assert res_dup is not None
        self.assertFalse(res_dup["changed"])
        self.assertEqual(res_dup["status"], "approved")
        self.assertEqual(res_dup["decided_by"], "100")
        self.assertEqual(queue_db.get_task(tid1)["status"], "pending")  # type: ignore[index]

        # 3) Deny transitions task to cancelled.
        tid2 = queue_db.enqueue("rm -rf ./build", source="discord")
        ap2 = queue_db.create_approval(
            tid2, risk_score=9, reason="recursive delete", requested_action="rm -rf ./build", now=t0
        )
        assert ap2 is not None
        res_deny = queue_db.resolve_approval(
            ap2["id"], "denied", "100", now=t0 + timedelta(seconds=10)
        )
        assert res_deny is not None
        self.assertTrue(res_deny["changed"])
        self.assertEqual(res_deny["status"], "denied")
        self.assertEqual(queue_db.get_task(tid2)["status"], "cancelled")  # type: ignore[index]
        self.assertFalse(queue_db.has_approved_approval(tid2))

        # 4) TTL expiration fails closed.
        tid3 = queue_db.enqueue("npm install foo", source="discord")
        ap3 = queue_db.create_approval(
            tid3,
            risk_score=8,
            reason="pkg",
            requested_action="npm install foo",
            ttl_seconds=600,
            now=t0,
        )
        assert ap3 is not None
        self.assertEqual(queue_db.expire_stale_approvals(now=t0 + timedelta(seconds=300)), 0)
        self.assertEqual(queue_db.get_task(tid3)["status"], "awaiting_approval")  # type: ignore[index]
        self.assertEqual(queue_db.expire_stale_approvals(now=t0 + timedelta(seconds=601)), 1)
        self.assertEqual(queue_db.get_task(tid3)["status"], "cancelled")  # type: ignore[index]
        self.assertIsNone(queue_db.get_pending_approval_for_task(tid3))

        # 5) Late approve on expired pending approval (before sweeper runs) fails closed.
        tid4 = queue_db.enqueue("git reset --hard HEAD~1", source="discord")
        ap4 = queue_db.create_approval(
            tid4,
            risk_score=9,
            reason="git reset",
            requested_action="git reset --hard HEAD~1",
            ttl_seconds=600,
            now=t0,
        )
        assert ap4 is not None
        res_late = queue_db.resolve_approval(
            ap4["id"], "approved", "100", now=t0 + timedelta(seconds=601)
        )
        assert res_late is not None
        self.assertFalse(res_late["changed"])
        self.assertEqual(res_late["status"], "expired")
        self.assertEqual(queue_db.get_task(tid4)["status"], "cancelled")  # type: ignore[index]
        self.assertFalse(queue_db.has_approved_approval(tid4))

        # 6) cancel_task on awaiting_approval cancels task and denies pending approval.
        tid5 = queue_db.enqueue("winget install jq", source="discord")
        ap5 = queue_db.create_approval(
            tid5, risk_score=8, reason="pkg", requested_action="winget install jq", now=t0
        )
        assert ap5 is not None
        self.assertTrue(queue_db.cancel_task(tid5))
        self.assertEqual(queue_db.get_task(tid5)["status"], "cancelled")  # type: ignore[index]
        self.assertIsNone(queue_db.get_pending_approval_for_task(tid5))

    def test_concurrent_claim_next_task_no_duplicates_or_lock_errors(self) -> None:
        queue_db.init_db()
        expected_ids = [
            queue_db.enqueue(f"task {i}", lane=("heavy" if i % 3 == 0 else "fast"))
            for i in range(20)
        ]

        claimed_by_thread: list[list[int]] = [[], [], [], []]
        errors: list[BaseException] = []
        barrier = threading.Barrier(4)

        def racer(idx: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                while True:
                    task = queue_db.claim_next_task(worker_id=f"w-{idx}")
                    if not task:
                        break
                    claimed_by_thread[idx].append(int(task["id"]))
                    self.assertEqual(task["worker_id"], f"w-{idx}")
                    self.assertTrue(task["heartbeat_at"])
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=racer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        self.assertEqual(errors, [])
        all_claimed = [tid for bucket in claimed_by_thread for tid in bucket]
        self.assertEqual(len(all_claimed), 20)
        self.assertEqual(sorted(all_claimed), sorted(expected_ids))

    def test_lane_isolation_fast_and_heavy(self) -> None:
        queue_db.init_db()
        t_heavy = queue_db.enqueue("hard 1", lane="heavy")
        t_fast = queue_db.enqueue("fast 1", lane="fast")

        # Claiming heavy leaves fast ready and claimable by a fast worker.
        c_heavy = queue_db.claim_next_task(lane="heavy", worker_id="w-heavy")
        assert c_heavy is not None
        self.assertEqual(c_heavy["id"], t_heavy)

        c_fast = queue_db.claim_next_task(lane="fast", worker_id="w-fast")
        assert c_fast is not None
        self.assertEqual(c_fast["id"], t_fast)

        t_heavy2 = queue_db.enqueue("hard 2", lane="heavy")
        self.assertIsNone(queue_db.claim_next_task(lane="fast", worker_id="w-fast"))

        t_fast2 = queue_db.enqueue("fast 2", lane="fast")
        c_heavy2 = queue_db.claim_next_task(lane="heavy", worker_id="w-heavy")
        assert c_heavy2 is not None
        self.assertEqual(c_heavy2["id"], t_heavy2)

        fast_ids = {t["id"] for t in queue_db.list_tasks(limit=20, lane="fast")}
        heavy_ids = {t["id"] for t in queue_db.list_tasks(limit=20, lane="heavy")}
        self.assertEqual(fast_ids, {t_fast, t_fast2})
        self.assertEqual(heavy_ids, {t_heavy, t_heavy2})

    def test_heartbeat_and_stale_running_task_recovery(self) -> None:
        queue_db.init_db()
        t0 = datetime(2026, 12, 27, 13, 0, 0, tzinfo=timezone.utc)

        t_fresh = queue_db.enqueue("fresh")
        t_stale_run = queue_db.enqueue("stale running")
        t_stale_cancel = queue_db.enqueue("stale cancelling")

        c1 = queue_db.claim_next_task(worker_id="w-1", now=t0)
        c2 = queue_db.claim_next_task(worker_id="w-2", now=t0)
        c3 = queue_db.claim_next_task(worker_id="w-3", now=t0)
        assert c1 and c2 and c3

        # Refresh heartbeat for t_fresh only, cancel t_stale_cancel.
        self.assertTrue(
            queue_db.update_task_heartbeat(t_fresh, "w-1", now=t0 + timedelta(seconds=50))
        )
        self.assertFalse(
            queue_db.update_task_heartbeat(t_fresh, "wrong-worker", now=t0 + timedelta(seconds=55))
        )
        self.assertTrue(queue_db.cancel_task(t_stale_cancel))

        stats = queue_db.recover_stale_running_tasks(60, now=t0 + timedelta(seconds=65))
        self.assertEqual(stats, {"requeued": 1, "cancelled": 1})

        r_fresh = queue_db.get_task(t_fresh)
        r_run = queue_db.get_task(t_stale_run)
        r_cancel = queue_db.get_task(t_stale_cancel)
        assert r_fresh and r_run and r_cancel

        self.assertEqual(r_fresh["status"], "running")
        self.assertEqual(r_fresh["worker_id"], "w-1")

        self.assertEqual(r_run["status"], "pending")
        self.assertIsNone(r_run["worker_id"])
        self.assertIsNone(r_run["heartbeat_at"])
        self.assertIsNone(r_run["worker_version"])

        self.assertEqual(r_cancel["status"], "cancelled")
        self.assertIsNone(r_cancel["worker_id"])
        self.assertIsNone(r_cancel["heartbeat_at"])

    def test_approval_context_hash_binding(self) -> None:
        queue_db.init_db()
        h_a = queue_db.compute_context_hash("context A")
        h_b = queue_db.compute_context_hash("context B")
        self.assertNotEqual(h_a, h_b)

        tid = queue_db.enqueue("run pip install requests")
        ap = queue_db.create_approval(
            tid,
            risk_score=8,
            reason="pkg",
            requested_action="pip install requests",
            context_hash=h_a,
        )
        assert ap is not None
        self.assertEqual(ap["context_hash"], h_a)
        queue_db.resolve_approval(ap["id"], "approved", "100")

        self.assertTrue(queue_db.has_approved_approval(tid, context_hash=h_a))
        self.assertFalse(queue_db.has_approved_approval(tid, context_hash=h_b))

    def test_zombie_worker_fencing_blocks_stale_completion_cancel_and_reconcile(self) -> None:
        queue_db.init_db()
        t0 = datetime(2026, 12, 27, 14, 0, 0, tzinfo=timezone.utc)
        tid = queue_db.enqueue("important job")

        c_zombie = queue_db.claim_next_task(worker_id="w-zombie", now=t0)
        assert c_zombie is not None and c_zombie["id"] == tid

        # Stale recovery requeues the task and a fresh worker claims it.
        stats = queue_db.recover_stale_running_tasks(60, now=t0 + timedelta(seconds=65))
        self.assertEqual(stats, {"requeued": 1, "cancelled": 0})
        c_fresh = queue_db.claim_next_task(worker_id="w-fresh", now=t0 + timedelta(seconds=70))
        assert c_fresh is not None and c_fresh["id"] == tid

        # Late zombie calls must all be fenced off without disturbing w-fresh.
        self.assertFalse(queue_db.update_task_heartbeat(tid, "w-zombie", now=t0 + timedelta(seconds=75)))
        self.assertEqual(
            queue_db.complete_task(tid, "done", result="zombie result", worker_id="w-zombie"),
            "reclaimed",
        )
        self.assertFalse(
            queue_db.mark_task_cancelled(tid, error="zombie cancel", worker_id="w-zombie")
        )
        self.assertEqual(
            queue_db.reconcile_interrupted_task(tid, worker_id="w-zombie"),
            "reclaimed",
        )

        mid = queue_db.get_task(tid)
        assert mid is not None
        self.assertEqual(mid["status"], "running")
        self.assertEqual(mid["worker_id"], "w-fresh")
        self.assertIsNone(mid["result"])

        # Legitimate owning worker completes cleanly.
        self.assertEqual(
            queue_db.complete_task(tid, "done", result="fresh result", worker_id="w-fresh"),
            "done",
        )
        final = queue_db.get_task(tid)
        assert final is not None
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["result"], "fresh result")


if __name__ == "__main__":
    unittest.main()
