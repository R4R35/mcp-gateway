import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_args: object, **_kwargs: object) -> bool:
        return False

import queue_db
import router

MAX_ARG_PROMPT_LEN = 20_000
POLL_WAIT_SLICE_SEC = 0.2
SUCCESS_STATUSES = {"", "SUCCESS", "OK", "COMPLETED"}


@dataclass(frozen=True)
class WorkerConfig:
    agy_bin: str | None = None
    poll_interval: float = 2.0
    timeout: int = 300
    exit_grace: float = 3.0
    model: str | None = None
    mode: str = "auto"
    effort: str | None = None
    sandbox: bool = False
    skip_permissions: bool = False
    use_shared_server: bool = False
    recover_running: bool = False
    smart_router: bool = True
    router_llm_fallback: bool = False
    once: bool = False


@dataclass(frozen=True)
class TaskRunResult:
    ok: bool
    result: str = ""
    error: str = ""
    conversation_id: str | None = None
    tokens_used: int | None = None
    elapsed_sec: float = 0.0
    cancelled: bool = False


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def log(message: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [worker] {message}", flush=True)


def _preview(text: str, limit: int = 160) -> str:
    single_line = " ".join(text.split())
    if len(single_line) <= limit:
        return single_line
    return single_line[: limit - 3] + "..."


def find_agy_binary(explicit: str | None = None) -> str | None:
    candidates: list[str] = []

    for value in (
        explicit,
        os.environ.get("AGY_BIN"),
        os.environ.get("ANTIGRAVITY_AGENTAPI_EXE"),
        shutil.which("agy"),
        shutil.which("agy.exe"),
    ):
        if value:
            candidates.append(value)

    home = Path.home()
    for path in (
        home / ".gemini" / "bin" / "agy.exe",
        home / ".gemini" / "bin" / "agy",
        home / ".gemini" / "antigravity" / "bin" / "agy.exe",
        home / ".gemini" / "antigravity" / "bin" / "agy",
    ):
        candidates.append(str(path))

    for candidate in candidates:
        candidate_path = Path(candidate)
        if candidate_path.is_file():
            return str(candidate_path)

    return None


def try_parse_agy_json(text: str) -> dict | None:
    stripped = text.strip()
    if not stripped.startswith("{"):
        return None
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or "status" not in obj:
        return None
    if any(key in obj for key in ("response", "error", "conversation_id")):
        return obj
    return None


def build_agy_command(
    agy_bin: str,
    prompt: str,
    config: WorkerConfig,
    *,
    task_model: str | None = None,
    task_effort: str | None = None,
    conversation_id: str | None = None,
) -> tuple[list[str], str | None]:
    cmd = [agy_bin]

    if not config.use_shared_server:
        cmd.append("--no-server")

    cmd.extend(["--output-format", "json"])

    if config.mode:
        cmd.extend(["--mode", config.mode])

    effective_model = task_model or config.model
    if effective_model:
        cmd.extend(["--model", effective_model])

    effective_effort = task_effort or config.effort
    if effective_effort:
        cmd.extend(["--effort", effective_effort])

    if conversation_id:
        cmd.extend(["--conversation", conversation_id])

    if config.sandbox:
        cmd.append("--sandbox")
    if config.skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    if config.timeout > 0:
        cmd.extend(["--print-timeout", f"{config.timeout}s"])

    if len(prompt) <= MAX_ARG_PROMPT_LEN:
        cmd.append(f"--print={prompt}")
        return cmd, None

    cmd.append("--print=Follow the instructions provided on standard input.")
    return cmd, prompt


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return

    try:
        proc.terminate()
    except OSError:
        return

    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass

    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except Exception:
            pass

    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _read_stdout(
    stream: TextIO,
    lines: list[str],
    parsed_holder: list[dict],
    result_event: threading.Event,
) -> None:
    try:
        for raw_line in stream:
            line = raw_line.rstrip("\r\n")
            lines.append(line)
            if not result_event.is_set():
                parsed = try_parse_agy_json(line)
                if parsed is not None:
                    parsed_holder.append(parsed)
                    result_event.set()
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _read_stderr(stream: TextIO, lines: list[str]) -> None:
    try:
        for raw_line in stream:
            lines.append(raw_line.rstrip("\r\n"))
    finally:
        try:
            stream.close()
        except OSError:
            pass


def run_task_with_agy(
    task: dict,
    config: WorkerConfig,
    stop_event: threading.Event | None = None,
    agy_bin: str | None = None,
    resolved_model: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
    cancel_poll_interval: float = 0.5,
) -> TaskRunResult:
    started = time.monotonic()

    resolved_bin = agy_bin or find_agy_binary(config.agy_bin)
    if not resolved_bin:
        return TaskRunResult(
            ok=False,
            error="Could not locate 'agy' binary. Set --agy-bin or AGY_BIN.",
            elapsed_sec=time.monotonic() - started,
        )

    workdir_raw = (task.get("workdir") or "").strip()
    cwd: str | None = None
    if workdir_raw:
        if not Path(workdir_raw).is_dir():
            return TaskRunResult(
                ok=False,
                error=f"Working directory does not exist: {workdir_raw}",
                elapsed_sec=time.monotonic() - started,
            )
        cwd = workdir_raw

    prompt = str(task["prompt"])
    task_model = (resolved_model or "").strip() or (task.get("model") or "").strip() or None
    task_effort = (task.get("effort") or "").strip() or None
    task_conv = (task.get("conversation_id") or "").strip() or None
    cmd, stdin_text = build_agy_command(
        resolved_bin,
        prompt,
        config,
        task_model=task_model,
        task_effort=task_effort,
        conversation_id=task_conv,
    )

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except Exception as exc:
        return TaskRunResult(
            ok=False,
            error=f"Failed to launch agy: {exc}",
            elapsed_sec=time.monotonic() - started,
        )

    if stdin_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_text)
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    parsed_holder: list[dict] = []
    result_event = threading.Event()

    assert proc.stdout is not None and proc.stderr is not None
    stdout_thread = threading.Thread(
        target=_read_stdout,
        args=(proc.stdout, stdout_lines, parsed_holder, result_event),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_read_stderr,
        args=(proc.stderr, stderr_lines),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()

    deadline = (started + config.timeout) if config.timeout > 0 else None
    next_cancel_check = started
    timed_out = False
    cancelled = False

    while True:
        if stop_event is not None and stop_event.is_set():
            terminate_process_tree(proc)
            stdout_thread.join(timeout=2.0)
            stderr_thread.join(timeout=2.0)
            raise InterruptedError("Worker shutdown requested while task was running.")

        if cancel_check is not None and time.monotonic() >= next_cancel_check:
            next_cancel_check = time.monotonic() + max(0.05, cancel_poll_interval)
            if cancel_check():
                cancelled = True
                terminate_process_tree(proc)
                break

        if result_event.is_set() or proc.poll() is not None:
            break

        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            terminate_process_tree(proc)
            break

        if stop_event is not None:
            stop_event.wait(POLL_WAIT_SLICE_SEC)
        else:
            time.sleep(POLL_WAIT_SLICE_SEC)

    if not cancelled and result_event.is_set() and proc.poll() is None:
        try:
            proc.wait(timeout=max(0.0, config.exit_grace))
        except subprocess.TimeoutExpired:
            terminate_process_tree(proc)

    stdout_thread.join(timeout=2.0)
    stderr_thread.join(timeout=2.0)

    elapsed = time.monotonic() - started
    if cancelled:
        return TaskRunResult(
            ok=False,
            error="Cancelled by user.",
            elapsed_sec=elapsed,
            cancelled=True,
        )
    if timed_out:
        return TaskRunResult(
            ok=False,
            error=f"Timed out after {config.timeout}s",
            elapsed_sec=elapsed,
        )

    stdout_text = "\n".join(stdout_lines).strip()
    stderr_text = "\n".join(stderr_lines).strip()
    parsed = parsed_holder[0] if parsed_holder else try_parse_agy_json(stdout_text)

    if parsed is not None:
        status = str(parsed.get("status", "")).upper()
        conv_id = parsed.get("conversation_id")
        conv_id_str = (str(conv_id) if conv_id else None) or task_conv
        usage = parsed.get("usage")
        total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        tokens_used = total_tokens if isinstance(total_tokens, int) and not isinstance(total_tokens, bool) else None
        if status in SUCCESS_STATUSES:
            response = parsed.get("response")
            return TaskRunResult(
                ok=True,
                result="" if response is None else str(response).strip(),
                conversation_id=conv_id_str,
                tokens_used=tokens_used,
                elapsed_sec=elapsed,
            )

        err_msg = (
            parsed.get("error")
            or parsed.get("response")
            or stderr_text
            or f"agy returned status={status}"
        )
        return TaskRunResult(
            ok=False,
            error=str(err_msg).strip(),
            conversation_id=conv_id_str,
            tokens_used=tokens_used,
            elapsed_sec=elapsed,
        )

    if proc.returncode == 0 and stdout_text:
        return TaskRunResult(ok=True, result=stdout_text, elapsed_sec=elapsed)

    err_msg = stderr_text or stdout_text or f"agy exited with code {proc.returncode}"
    return TaskRunResult(ok=False, error=err_msg, elapsed_sec=elapsed)


def parse_args(argv: list[str] | None = None) -> WorkerConfig:
    parser = argparse.ArgumentParser(
        description="Poll queue.db and execute tasks headlessly with the Antigravity CLI (agy)."
    )
    parser.add_argument(
        "--agy-bin",
        default=os.environ.get("AGY_BIN") or None,
        help="Explicit path to agy.exe (env: AGY_BIN).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=float((os.environ.get("WORKER_POLL_INTERVAL") or "2.0").strip()),
        help="Seconds between queue polls when idle (env: WORKER_POLL_INTERVAL).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=int((os.environ.get("WORKER_TASK_TIMEOUT") or "300").strip()),
        help="Per-task timeout in seconds; 0 disables timeout (env: WORKER_TASK_TIMEOUT).",
    )
    parser.add_argument(
        "--exit-grace",
        type=float,
        default=float((os.environ.get("WORKER_EXIT_GRACE") or "3.0").strip()),
        help="Seconds to wait for agy teardown after final JSON output (env: WORKER_EXIT_GRACE).",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("AGY_MODEL") or None,
        help="Model ID for agy (env: AGY_MODEL).",
    )
    parser.add_argument(
        "--mode",
        default=os.environ.get("AGY_MODE", "auto"),
        help="Agent execution mode; pass empty string to omit --mode (env: AGY_MODE).",
    )
    parser.add_argument(
        "--effort",
        default=os.environ.get("AGY_EFFORT") or None,
        help="Reasoning effort (none|low|medium|high|xhigh|max; env: AGY_EFFORT).",
    )
    parser.add_argument(
        "--sandbox",
        action="store_true",
        default=_env_flag("AGY_SANDBOX"),
        help="Run agy with --sandbox (env: AGY_SANDBOX=1).",
    )
    parser.add_argument(
        "--skip-permissions",
        action="store_true",
        default=_env_flag("AGY_SKIP_PERMISSIONS"),
        help="Pass --dangerously-skip-permissions to agy (env: AGY_SKIP_PERMISSIONS=1).",
    )
    parser.add_argument(
        "--use-shared-server",
        action="store_true",
        default=_env_flag("AGY_USE_SHARED_SERVER"),
        help="Attach to shared agy server instead of passing --no-server (env: AGY_USE_SHARED_SERVER=1).",
    )
    parser.add_argument(
        "--recover-running",
        action="store_true",
        default=_env_flag("WORKER_RECOVER_RUNNING"),
        help="Requeue any tasks stuck in 'running' status on startup (env: WORKER_RECOVER_RUNNING=1).",
    )
    smart_router_default = router._env_flag("WORKER_SMART_ROUTER", default=True)
    parser.add_argument(
        "--smart-router",
        action=argparse.BooleanOptionalAction,
        default=smart_router_default,
        help="Auto-select the cheapest capable model for tasks without an explicit model (env: WORKER_SMART_ROUTER).",
    )
    parser.add_argument(
        "--router-llm-fallback",
        action="store_true",
        default=_env_flag("ROUTER_LLM_FALLBACK"),
        help="Allow an optional cheap LLM tie-breaker when heuristic confidence is low (env: ROUTER_LLM_FALLBACK=1).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process at most one pending task and exit.",
    )

    ns = parser.parse_args(argv)
    return WorkerConfig(
        agy_bin=ns.agy_bin,
        poll_interval=max(0.1, ns.poll_interval),
        timeout=max(0, ns.timeout),
        exit_grace=max(0.0, ns.exit_grace),
        model=ns.model,
        mode=ns.mode.strip(),
        effort=ns.effort,
        sandbox=ns.sandbox,
        skip_permissions=ns.skip_permissions,
        use_shared_server=ns.use_shared_server,
        recover_running=ns.recover_running,
        smart_router=bool(ns.smart_router),
        router_llm_fallback=bool(ns.router_llm_fallback),
        once=ns.once,
    )


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    load_dotenv()
    queue_db.reload_db_path()
    config = parse_args(argv)

    agy_bin = find_agy_binary(config.agy_bin)
    if not agy_bin:
        log("ERROR: Could not find 'agy' binary. Set --agy-bin or AGY_BIN.")
        return 1

    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: object) -> None:
        if not stop_event.is_set():
            log(f"Received signal {signum}; shutting down gracefully...")
            stop_event.set()

    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_stop)

    queue_db.init_db()
    if config.recover_running:
        recovered = queue_db.requeue_running_tasks()
        log(f"Recovered {recovered} stuck 'running' task(s) back to 'pending'.")

    base_router_cfg = router.RouterConfig.from_env()
    router_cfg = router.RouterConfig(
        enabled=config.smart_router,
        model_simple=base_router_cfg.model_simple,
        model_medium=base_router_cfg.model_medium,
        model_hard=base_router_cfg.model_hard,
        model_orchestrator=base_router_cfg.model_orchestrator,
        llm_fallback=config.router_llm_fallback,
        classifier_model=base_router_cfg.classifier_model,
        classifier_timeout=base_router_cfg.classifier_timeout,
    )

    log(
        "started | "
        f"agy={agy_bin} | db={queue_db.DB_PATH} | "
        f"mode={config.mode or '<default>'} | model={config.model or '<default>'} | "
        f"smart_router={router_cfg.enabled} | llm_fallback={router_cfg.llm_fallback} | "
        f"timeout={config.timeout}s | poll={config.poll_interval}s | "
        f"shared_server={config.use_shared_server}"
    )

    while not stop_event.is_set():
        try:
            task = queue_db.claim_next_task()
            if not task:
                if config.once:
                    log("Queue is empty (--once); exiting.")
                    break
                stop_event.wait(config.poll_interval)
                continue

            task_id = int(task["id"])
            log(f"task #{task_id} claimed: {_preview(str(task['prompt']), 100)}")

            decision = router.route_task(
                str(task["prompt"]),
                workdir=task.get("workdir"),
                requested_model=task.get("model"),
                worker_model=config.model,
                router_config=router_cfg,
                agy_bin=agy_bin,
            )
            queue_db.update_task_routing(task_id, decision.model, decision.reason)
            log(
                f"task #{task_id} routed -> {decision.model or '<default>'} "
                f"({decision.reason})"
            )

            try:
                outcome = run_task_with_agy(
                    task,
                    config,
                    stop_event=stop_event,
                    agy_bin=agy_bin,
                    resolved_model=decision.model,
                    cancel_check=lambda tid=task_id: queue_db.is_cancel_requested(tid),
                )
            except InterruptedError:
                requeued = queue_db.requeue_task(task_id)
                log(
                    f"task #{task_id} interrupted during shutdown "
                    f"(requeued={requeued})."
                )
                break

            if outcome.cancelled:
                updated = queue_db.mark_task_cancelled(task_id, error=outcome.error)
                log(
                    f"task #{task_id} cancelled in {outcome.elapsed_sec:.2f}s "
                    f"(db_updated={updated})"
                )
                if config.once:
                    break
                continue

            status = "done" if outcome.ok else "failed"
            updated = queue_db.finish_task_if_running(
                task_id,
                status=status,
                result=outcome.result if outcome.ok else None,
                error=None if outcome.ok else outcome.error,
                conversation_id=outcome.conversation_id,
                tokens_used=outcome.tokens_used,
                routed_model=decision.model,
                route_reason=decision.reason,
            )

            conv_part = f" conv={outcome.conversation_id}" if outcome.conversation_id else ""
            tokens_part = f" tokens={outcome.tokens_used}" if outcome.tokens_used is not None else ""
            if outcome.ok:
                log(
                    f"task #{task_id} {status} in {outcome.elapsed_sec:.2f}s"
                    f"{conv_part}{tokens_part} (db_updated={updated}): {_preview(outcome.result)}"
                )
            else:
                log(
                    f"task #{task_id} {status} in {outcome.elapsed_sec:.2f}s"
                    f"{conv_part}{tokens_part} (db_updated={updated}): {_preview(outcome.error)}"
                )

            if config.once:
                break

        except Exception as exc:
            log(f"Unexpected error in worker loop: {exc}")
            if config.once:
                return 1
            stop_event.wait(config.poll_interval)

    log("stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
