import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import worker


class _FakePopen:
    def __init__(self, stdout_text: str = "", stderr_text: str = "", returncode: int = 0) -> None:
        self.stdout = io.StringIO(stdout_text)
        self.stderr = io.StringIO(stderr_text)
        self.stdin = io.StringIO()
        self.returncode = returncode
        self.pid = 42424

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode if self.returncode is not None else 0

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9


class _BlockingPopen(_FakePopen):
    def __init__(self) -> None:
        super().__init__("", "", returncode=0)
        self.returncode = None  # type: ignore[assignment]
        self.terminated = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15


class TestWorker(unittest.TestCase):
    def test_build_agy_command_flags_and_prompt_modes(self) -> None:
        cfg = worker.WorkerConfig(
            model="default-m",
            mode="plan",
            effort="high",
            sandbox=True,
            skip_permissions=True,
            timeout=120,
            use_shared_server=False,
        )
        cmd, stdin_text = worker.build_agy_command(
            "agy.exe",
            "-starts-with-dash",
            cfg,
            task_model="override-m",
            task_effort="low",
            conversation_id="conv-xyz",
        )
        self.assertIsNone(stdin_text)
        self.assertIn("--no-server", cmd)
        self.assertIn("--sandbox", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
        self.assertEqual(cmd[cmd.index("--model") + 1], "override-m")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")
        self.assertEqual(cmd[cmd.index("--conversation") + 1], "conv-xyz")
        self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "120s")
        self.assertIn("--print=-starts-with-dash", cmd)

        cfg_shared = worker.WorkerConfig(use_shared_server=True)
        long_prompt = "x" * (worker.MAX_ARG_PROMPT_LEN + 25)
        cmd2, stdin_text2 = worker.build_agy_command("agy.exe", long_prompt, cfg_shared)
        self.assertNotIn("--no-server", cmd2)
        self.assertEqual(stdin_text2, long_prompt)
        self.assertIn("--print=Follow the instructions provided on standard input.", cmd2)

    def test_try_parse_agy_json(self) -> None:
        self.assertIsNone(worker.try_parse_agy_json("plain text"))
        self.assertIsNone(worker.try_parse_agy_json(json.dumps({"foo": 1})))
        self.assertIsNone(worker.try_parse_agy_json(json.dumps({"status": "SUCCESS"})))
        parsed = worker.try_parse_agy_json(
            json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "ok"})
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["response"], "ok")

    def test_parse_args_empty_numeric_envs_and_router_flags(self) -> None:
        with patch.dict(
            os.environ,
            {
                "WORKER_POLL_INTERVAL": "",
                "WORKER_TASK_TIMEOUT": "",
                "WORKER_EXIT_GRACE": "",
                "WORKER_SMART_ROUTER": "1",
            },
            clear=False,
        ):
            cfg = worker.parse_args([])
            self.assertEqual(cfg.poll_interval, 2.0)
            self.assertEqual(cfg.timeout, 300)
            self.assertEqual(cfg.exit_grace, 3.0)
            self.assertTrue(cfg.smart_router)
            self.assertFalse(cfg.router_llm_fallback)

            cfg2 = worker.parse_args(["--no-smart-router", "--router-llm-fallback"])
            self.assertFalse(cfg2.smart_router)
            self.assertTrue(cfg2.router_llm_fallback)

    def test_run_task_missing_workdir_does_not_launch_process(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = str(Path(td) / "does_not_exist")
            with patch("worker.subprocess.Popen") as mock_popen:
                res = worker.run_task_with_agy(
                    {"id": 1, "prompt": "hi", "workdir": missing},
                    worker.WorkerConfig(),
                    agy_bin="agy.exe",
                )
        mock_popen.assert_not_called()
        self.assertFalse(res.ok)
        self.assertIn("does not exist", res.error)

    def test_run_task_mocked_popen_success_error_and_nonzero(self) -> None:
        ok_stdout = json.dumps(
            {
                "conversation_id": "conv-99",
                "status": "SUCCESS",
                "response": "DONE_OK\n",
                "usage": {"total_tokens": 12345},
            }
        )
        with patch("worker.subprocess.Popen", return_value=_FakePopen(stdout_text=ok_stdout + "\n")):
            res_ok = worker.run_task_with_agy(
                {"id": 1, "prompt": "hi"},
                worker.WorkerConfig(),
                agy_bin="agy.exe",
                resolved_model="gemini-4-hydrogen-low",
            )
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.result, "DONE_OK")
        self.assertEqual(res_ok.conversation_id, "conv-99")
        self.assertEqual(res_ok.tokens_used, 12345)

        err_stdout = json.dumps({"status": "ERROR", "error": "rate limited", "conversation_id": "c2"})
        with patch("worker.subprocess.Popen", return_value=_FakePopen(stdout_text=err_stdout + "\n")):
            res_err = worker.run_task_with_agy(
                {"id": 2, "prompt": "hi"},
                worker.WorkerConfig(),
                agy_bin="agy.exe",
            )
        self.assertFalse(res_err.ok)
        self.assertEqual(res_err.error, "rate limited")
        self.assertEqual(res_err.conversation_id, "c2")

        with patch(
            "worker.subprocess.Popen",
            return_value=_FakePopen(stdout_text="", stderr_text="crash stderr", returncode=2),
        ):
            res_nz = worker.run_task_with_agy(
                {"id": 3, "prompt": "hi"},
                worker.WorkerConfig(),
                agy_bin="agy.exe",
            )
        self.assertFalse(res_nz.ok)
        self.assertIn("crash stderr", res_nz.error)

    def test_run_task_stop_event_raises_interrupted_error(self) -> None:
        stop_event = threading.Event()
        stop_event.set()
        fake = _BlockingPopen()
        with patch("worker.subprocess.Popen", return_value=fake):
            with self.assertRaises(InterruptedError):
                worker.run_task_with_agy(
                    {"id": 4, "prompt": "hi"},
                    worker.WorkerConfig(),
                    stop_event=stop_event,
                    agy_bin="agy.exe",
                )
        self.assertTrue(fake.terminated)

    def test_run_task_cancel_check_terminates_and_marks_cancelled(self) -> None:
        fake = _BlockingPopen()
        with patch("worker.subprocess.Popen", return_value=fake):
            res = worker.run_task_with_agy(
                {"id": 5, "prompt": "long task"},
                worker.WorkerConfig(),
                agy_bin="agy.exe",
                cancel_check=lambda: True,
                cancel_poll_interval=0.05,
            )
        self.assertTrue(fake.terminated)
        self.assertFalse(res.ok)
        self.assertTrue(res.cancelled)
        self.assertIn("cancel", res.error.lower())


if __name__ == "__main__":
    unittest.main()
