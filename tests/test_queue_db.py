import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import queue_db


class TestQueueDB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_queue.db"
        self._prev_db_env = os.environ.get("QUEUE_DB_PATH")
        os.environ["QUEUE_DB_PATH"] = str(self.db_path)
        queue_db.reload_db_path()

    def tearDown(self) -> None:
        if self._prev_db_env is None:
            os.environ.pop("QUEUE_DB_PATH", None)
        else:
            os.environ["QUEUE_DB_PATH"] = self._prev_db_env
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
        ):
            self.assertIn(col, row)
            self.assertIsNone(row[col])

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
        self.assertIsNone(row["routed_model"])
        self.assertIsNone(row["route_reason"])
        self.assertIsNone(row["output_mode"])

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


if __name__ == "__main__":
    unittest.main()
