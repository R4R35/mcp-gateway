import io
import os
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path

import queue_db
from scripts import ctl


class TestCtl(unittest.TestCase):
    def test_missing_db_exits_cleanly_without_creating_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing_db = Path(td) / "does_not_exist.db"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ctl.main(["--db", str(missing_db)])

            self.assertEqual(rc, 0)
            self.assertFalse(missing_db.exists())
            output = buf.getvalue().lower()
            self.assertIn("not found", output)

    def test_snapshot_counts_running_heartbeats_and_redacted_approvals(self) -> None:
        prev_db = os.environ.get("QUEUE_DB_PATH")
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "ctl_test.db"
            os.environ["QUEUE_DB_PATH"] = str(db_path)
            queue_db.reload_db_path()
            try:
                queue_db.init_db()

                # Running task on fast lane with a recent heartbeat.
                t_run = queue_db.enqueue("running fast task", lane="fast")
                claimed = queue_db.claim_next_task(lane="fast", worker_id="fast-slot0")
                assert claimed is not None and claimed["id"] == t_run

                # Legacy row with NULL lane.
                t_legacy = queue_db.enqueue("legacy null lane task", lane="fast")
                with closing(queue_db.get_conn()) as conn:
                    conn.execute(
                        "UPDATE tasks SET lane = NULL WHERE id = ?",
                        (t_legacy,),
                    )
                    conn.commit()

                # Pending approval task containing a synthetic secret.
                fake_secret = "sk-proj-TestSecretValueForRedactionCheck123456"
                t_ap = queue_db.enqueue(
                    f"PRIVATE_PROMPT_MARKER pip install pkg --token={fake_secret}",
                    lane="heavy",
                )
                ap_claimed = queue_db.claim_next_task(lane="heavy", worker_id="heavy-slot0")
                assert ap_claimed is not None and ap_claimed["id"] == t_ap
                ap = queue_db.create_approval(
                    t_ap,
                    risk_score=8,
                    reason=f"Package install requested with key={fake_secret}",
                    requested_action=f"pip install pkg --token={fake_secret}",
                    ttl_seconds=600,
                )
                self.assertIsNotNone(ap)
                assert ap is not None
                expires_at = ap["expires_at"]
                # Also simulate a legacy unredacted row in SQLite to prove ctl.py redacts on read.
                with closing(queue_db.get_conn()) as conn:
                    conn.execute(
                        "UPDATE approvals SET requested_action = ? WHERE id = ?",
                        (f"pip install pkg --token={fake_secret}", ap["id"]),
                    )
                    conn.commit()

                # Confirm read-only connection does not alter row count or create WAL issues.
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = ctl.main(["--db", str(db_path), "--limit", "10"])

                self.assertEqual(rc, 0)
                out = buf.getvalue()
                self.assertIn("running", out)
                self.assertIn("pending", out)
                self.assertIn("awaiting_approval", out)
                self.assertIn("fast", out)
                self.assertIn("heavy", out)
                self.assertIn("legacy", out)
                self.assertIn("fast-slot0", out)
                self.assertIn("8/10", out)
                self.assertIn(expires_at, out)
                self.assertIn("[REDACTED]", out)
                self.assertNotIn(fake_secret, out)
                self.assertNotIn("PRIVATE_PROMPT_MARKER", out)
            finally:
                if prev_db is None:
                    os.environ.pop("QUEUE_DB_PATH", None)
                else:
                    os.environ["QUEUE_DB_PATH"] = prev_db
                queue_db.reload_db_path()


if __name__ == "__main__":
    unittest.main()
