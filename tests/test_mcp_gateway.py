import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import queue_db

_IMPORT_TMP = tempfile.TemporaryDirectory()
_PREV_IMPORT_DB = os.environ.get("QUEUE_DB_PATH")
os.environ["QUEUE_DB_PATH"] = str(Path(_IMPORT_TMP.name) / "import_isolated.db")
queue_db.reload_db_path()
try:
    import mcp_gateway
finally:
    if _PREV_IMPORT_DB is None:
        os.environ.pop("QUEUE_DB_PATH", None)
    else:
        os.environ["QUEUE_DB_PATH"] = _PREV_IMPORT_DB
    queue_db.reload_db_path()
    _IMPORT_TMP.cleanup()


class TestMCPGateway(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_mcp.db"
        self._prev_db_env = os.environ.get("QUEUE_DB_PATH")
        os.environ["QUEUE_DB_PATH"] = str(self.db_path)
        queue_db.reload_db_path()
        queue_db.init_db()

    def tearDown(self) -> None:
        if self._prev_db_env is None:
            os.environ.pop("QUEUE_DB_PATH", None)
        else:
            os.environ["QUEUE_DB_PATH"] = self._prev_db_env
        queue_db.reload_db_path()
        self._tmpdir.cleanup()

    def test_enqueue_status_list_cancel_claim_finish(self) -> None:
        self.assertEqual(mcp_gateway.claim_next_task(), {"status": "empty"})
        self.assertIn("error", mcp_gateway.get_task_status(999))

        enq1 = mcp_gateway.enqueue_task(
            "hello",
            workdir="",
            model="auto",
            effort="low",
            conversation_id="conv-m1",
        )
        self.assertEqual(enq1["status"], "pending")
        tid1 = enq1["task_id"]

        task1 = mcp_gateway.get_task_status(tid1)
        self.assertEqual(task1["source"], "mcp")
        self.assertEqual(task1["model"], "auto")
        self.assertEqual(task1["effort"], "low")
        self.assertEqual(task1["conversation_id"], "conv-m1")

        enq2 = mcp_gateway.enqueue_task("second")
        tid2 = enq2["task_id"]
        self.assertEqual(len(mcp_gateway.list_tasks(limit=10)), 2)

        self.assertTrue(mcp_gateway.cancel_task(tid2)["cancelled"])
        self.assertFalse(mcp_gateway.cancel_task(tid2)["cancelled"])

        claimed = mcp_gateway.claim_next_task()
        self.assertEqual(claimed["id"], tid1)
        self.assertEqual(claimed["status"], "running")

        bad = mcp_gateway.finish_task(tid1, "weird")
        self.assertIn("error", bad)

        done = mcp_gateway.finish_task(tid1, "done", result="all good")
        self.assertEqual(done, {"task_id": tid1, "status": "done"})
        self.assertEqual(mcp_gateway.get_task_status(tid1)["result"], "all good")

    def test_cancel_running_task_via_mcp(self) -> None:
        tid = mcp_gateway.enqueue_task("running job")["task_id"]
        claimed = mcp_gateway.claim_next_task()
        self.assertEqual(claimed["id"], tid)

        cancel_resp = mcp_gateway.cancel_task(tid)
        self.assertEqual(cancel_resp, {"task_id": tid, "cancelled": True})
        self.assertEqual(mcp_gateway.get_task_status(tid)["status"], "cancelling")

    def test_enqueue_task_enforces_guardrails_and_workspace_root(self) -> None:
        ws = Path(self._tmpdir.name) / "ws"
        sub = ws / "app"
        outside = Path(self._tmpdir.name) / "outside"
        sub.mkdir(parents=True)
        outside.mkdir(parents=True)

        with patch.dict(
            os.environ,
            {"WORKSPACE_ROOT": str(ws), "GUARDRAILS_PROMPT_CHECK": "1"},
            clear=False,
        ):
            blocked = mcp_gateway.enqueue_task(r"reg delete HKLM\Software\Foo")
            self.assertTrue(blocked.get("blocked"))
            self.assertIn("error", blocked)
            self.assertEqual(mcp_gateway.list_tasks(), [])

            escaped = mcp_gateway.enqueue_task("hello", workdir=str(outside))
            self.assertTrue(escaped.get("blocked"))
            self.assertIn("error", escaped)
            self.assertEqual(mcp_gateway.list_tasks(), [])

            ok = mcp_gateway.enqueue_task("hello", workdir="app")
            self.assertEqual(ok["status"], "pending")
            saved = mcp_gateway.get_task_status(ok["task_id"])
            self.assertEqual(saved["workdir"], str(sub.resolve()))

    def test_finish_task_preserves_accepted_cancellation(self) -> None:
        tid = mcp_gateway.enqueue_task("will be cancelled")["task_id"]
        claimed = mcp_gateway.claim_next_task()
        self.assertEqual(claimed["id"], tid)

        self.assertTrue(mcp_gateway.cancel_task(tid)["cancelled"])
        self.assertEqual(mcp_gateway.get_task_status(tid)["status"], "cancelling")

        res = mcp_gateway.finish_task(tid, "done", result="late completion")
        self.assertEqual(res, {"task_id": tid, "status": "cancelled"})
        self.assertEqual(mcp_gateway.get_task_status(tid)["status"], "cancelled")

    def test_import_does_not_initialize_real_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sentinel_db = Path(td) / "should_not_exist.db"
            prev = os.environ.get("QUEUE_DB_PATH")
            os.environ["QUEUE_DB_PATH"] = str(sentinel_db)
            queue_db.reload_db_path()
            try:
                importlib.reload(mcp_gateway)
                self.assertFalse(sentinel_db.exists())
            finally:
                if prev is None:
                    os.environ.pop("QUEUE_DB_PATH", None)
                else:
                    os.environ["QUEUE_DB_PATH"] = prev
                queue_db.reload_db_path()

    def test_enqueue_task_output_mode_validation(self) -> None:
        ok = mcp_gateway.enqueue_task("hi", output_mode="verbose")
        self.assertEqual(ok["status"], "pending")
        self.assertEqual(mcp_gateway.get_task_status(ok["task_id"])["output_mode"], "verbose")

        bad = mcp_gateway.enqueue_task("hi", output_mode="invalid_mode")
        self.assertIn("error", bad)
        self.assertEqual(len(mcp_gateway.list_tasks(limit=10)), 1)

    def test_mcp_isolated_from_channel_and_compact_tasks(self) -> None:
        queue_db.upsert_channel("500", name="private", memory_summary="safe memory")
        ch_tid = queue_db.enqueue("channel task", channel_id="500", source="discord")
        cmp_tid = queue_db.enqueue("private history", channel_id="500", source="compact")

        # MCP cannot claim channel-bound or compact tasks.
        self.assertEqual(mcp_gateway.claim_next_task(), {"status": "empty"})

        # MCP cannot read or list compact tasks containing aggregated channel history.
        self.assertIn("error", mcp_gateway.get_task_status(cmp_tid))
        listed_ids = [t["id"] for t in mcp_gateway.list_tasks(limit=10)]
        self.assertNotIn(cmp_tid, listed_ids)
        self.assertIn(ch_tid, listed_ids)

        # Even if claimed by a worker, MCP cannot finalize compact/channel tasks or mutate memory.
        claimed_ch = queue_db.claim_next_task()
        assert claimed_ch is not None and claimed_ch["id"] == ch_tid
        self.assertIn("error", mcp_gateway.finish_task(ch_tid, "done", result="mcp hijack"))

        claimed_cmp = queue_db.claim_next_task()
        assert claimed_cmp is not None and claimed_cmp["id"] == cmp_tid
        self.assertIn("error", mcp_gateway.finish_task(cmp_tid, "done", result="poisoned memory"))
        self.assertEqual(queue_db.get_channel("500")["memory_summary"], "safe memory")  # type: ignore[index]

    def test_cancel_task_parity_and_lane_filtering(self) -> None:
        # 1) pending -> cancelled
        t_pend = mcp_gateway.enqueue_task("What is a mutex?")["task_id"]
        self.assertEqual(mcp_gateway.get_task_status(t_pend)["lane"], "fast")
        self.assertEqual(mcp_gateway.cancel_task(t_pend), {"task_id": t_pend, "cancelled": True})
        self.assertEqual(mcp_gateway.get_task_status(t_pend)["status"], "cancelled")

        # 2) awaiting_approval -> cancelled (pending approval denied)
        t_appr = mcp_gateway.enqueue_task("npm install lodash")["task_id"]
        ap = queue_db.create_approval(
            t_appr, risk_score=8, reason="pkg", requested_action="npm install lodash"
        )
        assert ap is not None
        self.assertEqual(mcp_gateway.cancel_task(t_appr), {"task_id": t_appr, "cancelled": True})
        self.assertEqual(mcp_gateway.get_task_status(t_appr)["status"], "cancelled")
        self.assertIsNone(queue_db.get_pending_approval_for_task(t_appr))

        # 3) running -> cancelling
        t_run = mcp_gateway.enqueue_task("Audit security for SQL injection vulnerabilities", lane="heavy")["task_id"]
        self.assertEqual(mcp_gateway.get_task_status(t_run)["lane"], "heavy")
        claimed = mcp_gateway.claim_next_task()
        assert claimed["id"] == t_run
        self.assertEqual(mcp_gateway.cancel_task(t_run), {"task_id": t_run, "cancelled": True})
        self.assertEqual(mcp_gateway.get_task_status(t_run)["status"], "cancelling")

        # 4) list_tasks(lane=...) filtering
        heavy_ids = {t["id"] for t in mcp_gateway.list_tasks(limit=20, lane="heavy")}
        fast_ids = {t["id"] for t in mcp_gateway.list_tasks(limit=20, lane="fast")}
        self.assertIn(t_run, heavy_ids)
        self.assertNotIn(t_pend, heavy_ids)
        self.assertIn(t_pend, fast_ids)
        self.assertNotIn(t_run, fast_ids)

        # 5) Invalid lane rejected at enqueue
        bad = mcp_gateway.enqueue_task("hi", lane="turbo")
        self.assertIn("error", bad)


if __name__ == "__main__":
    unittest.main()
