import os
import tempfile
import unittest
from pathlib import Path

import mcp_gateway
import queue_db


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


if __name__ == "__main__":
    unittest.main()
