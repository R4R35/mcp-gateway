import argparse
import concurrent.futures
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_args: object, **_kwargs: object) -> bool:
        return False

import guardrails
import queue_db
import router

MAX_ARG_PROMPT_LEN = 20_000
POLL_WAIT_SLICE_SEC = 0.2
SUCCESS_STATUSES = {"", "SUCCESS", "OK", "COMPLETED"}
DEFAULT_CHANNEL_MEMORY_MAX_CHARS = queue_db.DEFAULT_CHANNEL_MEMORY_MAX_CHARS
DEFAULT_APPROVAL_TTL_SECONDS = queue_db.DEFAULT_APPROVAL_TTL_SECONDS
DEFAULT_HEARTBEAT_INTERVAL = 15.0
VALID_WORKER_LANES: tuple[str, ...] = queue_db.VALID_WORKER_LANES
VALID_OUTPUT_MODES: tuple[str, ...] = ("terse", "verbose")
TERSE_OUTPUT_INSTRUCTION = (
    "[Output instructions: Reply in at most 5-6 concise lines with the key outcome/summary. "
    "For coding or project work, write lengthy technical details, implementation notes, or breakdowns "
    "into README.md in the current working directory. "
    "For informational, Q&A, web-search, or shopping tasks: "
    "(1) Do NOT create or modify any files (including README.md) unless the user explicitly asks for a file—answer inline; "
    "(2) Never emit local file:/// links when no file was requested; "
    "(3) Never fabricate or guess URLs—include only exact URLs retrieved from tool/search output directly in your reply, "
    "and verify current prices, taxes, and VAT rates instead of assuming old defaults.]"
)
_POPEN_CLS = subprocess.Popen


def build_channel_context_prompt(
    prompt: str,
    channel: dict | None,
    *,
    skills_dir: Path | None = None,
    memory_max_chars: int = DEFAULT_CHANNEL_MEMORY_MAX_CHARS,
) -> str:
    """Prepend [Skills] and bounded [Memory] sections when a channel is configured."""
    if not channel:
        return prompt

    sections: list[str] = []
    raw_skills = channel.get("skills")
    if raw_skills:
        valid_names, invalid_names = guardrails.parse_skill_names(str(raw_skills))
        for bad in invalid_names:
            log(f"Ignoring invalid skill name configured for channel {channel.get('channel_id')}: {bad!r}")
        if valid_names:
            loaded_skills, skill_errors = guardrails.load_skills(
                valid_names,
                skills_dir=skills_dir,
            )
            for err in skill_errors:
                log(f"Skill load warning for channel {channel.get('channel_id')}: {err}")
            if loaded_skills:
                skill_blocks = [
                    f"### {name}\n{content}" for name, content in loaded_skills
                ]
                sections.append("[Skills]\n" + "\n\n".join(skill_blocks))

    memory_text = queue_db.truncate_memory(channel.get("memory_summary"), memory_max_chars)
    if memory_text:
        sections.append(f"[Memory]\n{memory_text}")

    if not sections:
        return prompt
    return "\n\n".join(sections) + f"\n\n{prompt}"


def apply_output_mode(
    prompt: str,
    task_output_mode: str | None,
    default_mode: str = "terse",
) -> tuple[str, str]:
    candidate = (task_output_mode or "").strip().lower()
    if candidate in VALID_OUTPUT_MODES:
        mode = candidate
    elif default_mode in VALID_OUTPUT_MODES:
        mode = default_mode
    else:
        mode = "terse"

    if mode == "terse":
        return f"{TERSE_OUTPUT_INSTRUCTION}\n\n{prompt}", "terse"
    return prompt, "verbose"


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
    workspace_root: str | None = None
    guardrails_enabled: bool = True
    strict_sandbox: bool = True
    required_user: str | None = None
    output_mode: str = "terse"
    channel_memory_max_chars: int = DEFAULT_CHANNEL_MEMORY_MAX_CHARS
    skills_dir: str | None = None
    approval_ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS
    lane: str = "all"
    concurrency: int = 1
    heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL
    recover_stale_after: int = 0
    check_security: bool = False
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
    awaiting_approval: bool = False
    approval: dict | None = None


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
    except (json.JSONDecodeError, RecursionError):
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

    is_real_popen = isinstance(proc, _POPEN_CLS)
    if is_real_popen and os.name == "nt":
        # Kill the full tree BEFORE terminating the parent so child PID links remain intact.
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except Exception:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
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
        return

    if is_real_popen and os.name != "nt" and hasattr(os, "killpg"):
        sigterm = getattr(signal, "SIGTERM", 15)
        sigkill = getattr(signal, "SIGKILL", 9)
        try:
            os.killpg(proc.pid, sigterm)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.terminate()
            except OSError:
                return
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        # Always send SIGKILL to the owned process group if any descendant may linger.
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, sigkill)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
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


def _write_stdin(stream: TextIO, text: str) -> None:
    try:
        stream.write(text)
        stream.flush()
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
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


def _render_task_context(task: dict, config: WorkerConfig) -> str:
    prompt = str(task["prompt"])
    channel_id = (str(task.get("channel_id") or "").strip() or None)
    if channel_id and str(task.get("source") or "") != "compact":
        channel = queue_db.get_channel(channel_id)
        if channel:
            skills_path = Path(config.skills_dir) if config.skills_dir else None
            return build_channel_context_prompt(
                prompt,
                channel,
                skills_dir=skills_path,
                memory_max_chars=config.channel_memory_max_chars,
            )
    return prompt


def run_task_with_agy(
    task: dict,
    config: WorkerConfig,
    stop_event: threading.Event | None = None,
    agy_bin: str | None = None,
    resolved_model: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
    cancel_poll_interval: float = 0.5,
    has_approved: bool | None = None,
) -> TaskRunResult:
    started = time.monotonic()

    resolved_bin = agy_bin or find_agy_binary(config.agy_bin)
    if not resolved_bin:
        return TaskRunResult(
            ok=False,
            error="Could not locate 'agy' binary. Set --agy-bin or AGY_BIN.",
            elapsed_sec=time.monotonic() - started,
        )

    prompt = str(task["prompt"])
    guardrail_cfg = guardrails.GuardrailConfig.from_env()
    verdict = guardrails.classify_prompt_risk(
        prompt,
        enabled=config.guardrails_enabled,
        extra_deny_patterns=guardrail_cfg.extra_deny_patterns,
    )
    if verdict.decision == "block":
        return TaskRunResult(
            ok=False,
            error=verdict.reason,
            elapsed_sec=time.monotonic() - started,
        )

    ws_root = Path(config.workspace_root) if config.workspace_root else None
    cwd, wd_err = guardrails.resolve_task_workdir(
        task.get("workdir"),
        workspace_root=ws_root,
    )
    if wd_err:
        return TaskRunResult(
            ok=False,
            error=wd_err,
            elapsed_sec=time.monotonic() - started,
        )

    prompt_with_context = _render_task_context(task, config)
    ctx_hash = queue_db.compute_context_hash(prompt_with_context)
    if prompt_with_context != prompt:
        ctx_verdict = guardrails.classify_prompt_risk(
            prompt_with_context,
            enabled=config.guardrails_enabled,
            extra_deny_patterns=guardrail_cfg.extra_deny_patterns,
        )
        if ctx_verdict.decision == "block":
            return TaskRunResult(
                ok=False,
                error=f"Channel context blocked: {ctx_verdict.reason}",
                elapsed_sec=time.monotonic() - started,
            )
        if ctx_verdict.decision == "ask" and verdict.decision != "ask":
            verdict = ctx_verdict

    if verdict.decision == "ask":
        approved = (
            has_approved
            if has_approved is not None
            else (
                queue_db.has_approved_approval(int(task["id"]), context_hash=ctx_hash)
                if task.get("id") is not None
                else False
            )
        )
        if not approved:
            return TaskRunResult(
                ok=False,
                error=verdict.reason,
                elapsed_sec=time.monotonic() - started,
                awaiting_approval=True,
                approval={
                    "risk_score": verdict.risk_score,
                    "reason": verdict.reason,
                    "requested_action": _preview(prompt, 300),
                    "rule": verdict.rule,
                    "context_hash": ctx_hash,
                },
            )

    effective_prompt, _ = apply_output_mode(
        prompt_with_context,
        task.get("output_mode"),
        default_mode=config.output_mode,
    )
    task_model = (resolved_model or "").strip() or (task.get("model") or "").strip() or None
    task_effort = (task.get("effort") or "").strip() or None
    task_conv = (task.get("conversation_id") or "").strip() or None
    cmd, stdin_text = build_agy_command(
        resolved_bin,
        effective_prompt,
        config,
        task_model=task_model,
        task_effort=task_effort,
        conversation_id=task_conv,
    )

    popen_kwargs: dict[str, object] = {
        "cwd": cwd,
        "env": guardrails.build_sanitized_subprocess_env(),
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]
    except Exception as exc:
        return TaskRunResult(
            ok=False,
            error=f"Failed to launch agy: {exc}",
            elapsed_sec=time.monotonic() - started,
        )

    stdin_thread: threading.Thread | None = None
    if stdin_text is not None and proc.stdin is not None:
        stdin_thread = threading.Thread(
            target=_write_stdin,
            args=(proc.stdin, stdin_text),
            daemon=True,
        )
        stdin_thread.start()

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

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                terminate_process_tree(proc)
                raise InterruptedError("Worker shutdown requested while task was running.")

            if cancel_check is not None and time.monotonic() >= next_cancel_check:
                next_cancel_check = time.monotonic() + max(0.05, cancel_poll_interval)
                try:
                    cancel_requested = cancel_check()
                except Exception as exc:
                    log(f"Transient error checking cancellation status: {exc}")
                    cancel_requested = False
                if cancel_requested:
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
    except BaseException:
        terminate_process_tree(proc)
        raise
    finally:
        if stdin_thread is not None:
            stdin_thread.join(timeout=2.0)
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
    active_secrets = tuple(
        s
        for s in ((os.environ.get("DISCORD_BOT_TOKEN") or "").strip(),)
        if s
    )

    if parsed is not None:
        status = str(parsed.get("status", "")).upper()
        conv_id = parsed.get("conversation_id")
        conv_id_str = (str(conv_id) if conv_id else None) or task_conv
        usage = parsed.get("usage")
        total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        tokens_used = total_tokens if isinstance(total_tokens, int) and not isinstance(total_tokens, bool) else None
        if status in SUCCESS_STATUSES:
            response = parsed.get("response")
            clean_result = guardrails.redact_secrets(
                "" if response is None else str(response).strip(),
                extra_secrets=active_secrets,
            )
            return TaskRunResult(
                ok=True,
                result=clean_result,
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
        clean_err = guardrails.redact_secrets(
            str(err_msg).strip(),
            extra_secrets=active_secrets,
        )
        return TaskRunResult(
            ok=False,
            error=clean_err,
            conversation_id=conv_id_str,
            tokens_used=tokens_used,
            elapsed_sec=elapsed,
        )

    if proc.returncode == 0 and stdout_text:
        return TaskRunResult(
            ok=True,
            result=guardrails.redact_secrets(stdout_text, extra_secrets=active_secrets),
            elapsed_sec=elapsed,
        )

    err_msg = stderr_text or stdout_text or f"agy exited with code {proc.returncode}"
    return TaskRunResult(
        ok=False,
        error=guardrails.redact_secrets(err_msg, extra_secrets=active_secrets),
        elapsed_sec=elapsed,
    )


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
    ws_default = (os.environ.get("WORKSPACE_ROOT") or "").strip() or None
    parser.add_argument(
        "--workspace-root",
        default=ws_default,
        help="Restrict all task workdirs inside this directory and auto-enable --sandbox (env: WORKSPACE_ROOT).",
    )
    sandbox_env_raw = (os.environ.get("AGY_SANDBOX") or "").strip()
    if sandbox_env_raw:
        sandbox_default = sandbox_env_raw.lower() in {"1", "true", "yes", "on"}
    else:
        sandbox_default = bool(ws_default)
    parser.add_argument(
        "--sandbox",
        action=argparse.BooleanOptionalAction,
        default=sandbox_default,
        help="Run agy with --sandbox (auto-enabled when WORKSPACE_ROOT is set; env: AGY_SANDBOX).",
    )
    parser.add_argument(
        "--guardrails",
        action=argparse.BooleanOptionalAction,
        default=guardrails._env_flag("GUARDRAILS_PROMPT_CHECK", default=True),
        help="Enable first-layer prompt safety guardrails (env: GUARDRAILS_PROMPT_CHECK).",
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
        "--strict-sandbox",
        action=argparse.BooleanOptionalAction,
        default=guardrails._env_flag("WORKSPACE_STRICT_SANDBOX", default=True),
        help="Fail closed if WORKSPACE_ROOT overlaps mcp-gateway/.env/queue.db, runs as Admin/root, disables --sandbox, or enables --skip-permissions (env: WORKSPACE_STRICT_SANDBOX).",
    )
    parser.add_argument(
        "--require-os-user",
        default=(os.environ.get("WORKER_REQUIRED_USER") or "").strip() or None,
        help="Refuse to start unless running as this OS user account (env: WORKER_REQUIRED_USER).",
    )
    output_mode_env = (os.environ.get("OUTPUT_MODE") or "terse").strip().lower()
    if output_mode_env not in VALID_OUTPUT_MODES:
        output_mode_env = "terse"
    parser.add_argument(
        "--output-mode",
        choices=VALID_OUTPUT_MODES,
        default=output_mode_env,
        help="Default response verbosity ('terse' limits chat replies to 5-6 lines and puts details in README.md; env: OUTPUT_MODE).",
    )
    parser.add_argument(
        "--channel-memory-max-chars",
        type=int,
        default=int((os.environ.get("CHANNEL_MEMORY_MAX_CHARS") or str(DEFAULT_CHANNEL_MEMORY_MAX_CHARS)).strip()),
        help="Maximum characters of per-channel [Memory] injected into prompts (env: CHANNEL_MEMORY_MAX_CHARS).",
    )
    parser.add_argument(
        "--skills-dir",
        default=(os.environ.get("SKILLS_DIR") or "").strip() or None,
        help="Directory containing safe Markdown skill files (default: <gateway_dir>/skills; env: SKILLS_DIR).",
    )
    parser.add_argument(
        "--approval-ttl-seconds",
        type=int,
        default=int((os.environ.get("APPROVAL_TTL_SECONDS") or str(DEFAULT_APPROVAL_TTL_SECONDS)).strip()),
        help="TTL in seconds before pending human-in-the-loop approvals expire and fail closed (env: APPROVAL_TTL_SECONDS).",
    )
    lane_env = (os.environ.get("WORKER_LANE") or "all").strip().lower()
    if lane_env not in VALID_WORKER_LANES:
        lane_env = "all"
    parser.add_argument(
        "--lane",
        choices=VALID_WORKER_LANES,
        default=lane_env,
        help="Queue lane to consume: 'all', 'fast', or 'heavy' (env: WORKER_LANE).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=int((os.environ.get("WORKER_CONCURRENCY") or "1").strip()),
        help="Maximum concurrent tasks executed by this worker process (env: WORKER_CONCURRENCY).",
    )
    parser.add_argument(
        "--heartbeat-interval",
        type=float,
        default=float((os.environ.get("WORKER_HEARTBEAT_INTERVAL") or str(DEFAULT_HEARTBEAT_INTERVAL)).strip()),
        help="Seconds between task heartbeat DB updates while running (env: WORKER_HEARTBEAT_INTERVAL).",
    )
    parser.add_argument(
        "--recover-stale-after",
        type=int,
        default=int((os.environ.get("WORKER_RECOVER_STALE_AFTER") or "0").strip()),
        help="Requeue running tasks whose heartbeat is older than N seconds; 0 disables (env: WORKER_RECOVER_STALE_AFTER).",
    )
    parser.add_argument(
        "--check-security",
        action="store_true",
        help="Run sandbox security checks and exit without starting the worker loop.",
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
        workspace_root=(ns.workspace_root or "").strip() or None,
        guardrails_enabled=bool(ns.guardrails),
        strict_sandbox=bool(ns.strict_sandbox),
        required_user=(ns.require_os_user or "").strip() or None,
        output_mode=ns.output_mode,
        channel_memory_max_chars=max(0, ns.channel_memory_max_chars),
        skills_dir=(ns.skills_dir or "").strip() or None,
        approval_ttl_seconds=max(1, ns.approval_ttl_seconds),
        lane=ns.lane,
        concurrency=max(1, ns.concurrency),
        heartbeat_interval=max(0.0, ns.heartbeat_interval),
        recover_stale_after=max(0, ns.recover_stale_after),
        check_security=bool(ns.check_security),
        once=ns.once,
    )


def validate_runtime_security(
    config: WorkerConfig,
    *,
    gateway_dir: Path | None = None,
    db_path: Path | None = None,
) -> list[str]:
    violations: list[str] = []

    user_ok, current_user = guardrails.check_required_os_user(config.required_user)
    if not user_ok:
        violations.append(
            f"Worker must run as OS user '{config.required_user}' (current: '{current_user}')."
        )

    if config.workspace_root:
        _, ws_err = guardrails.validate_workspace_root(
            config.workspace_root,
            gateway_dir=gateway_dir,
            db_path=db_path,
        )
        if ws_err:
            violations.append(ws_err)

        if config.strict_sandbox:
            if not config.sandbox:
                violations.append(
                    "--sandbox is required when WORKSPACE_ROOT and strict sandbox are active."
                )
            if config.skip_permissions:
                violations.append(
                    "--skip-permissions is forbidden when WORKSPACE_ROOT and strict sandbox are active."
                )
            if guardrails.is_elevated_process():
                violations.append(
                    "Refusing to run worker as Administrator/root with strict sandbox enabled. "
                    "Use a dedicated non-admin OS user."
                )

    if config.recover_stale_after > 0:
        if config.heartbeat_interval <= 0:
            violations.append(
                "--recover-stale-after requires --heartbeat-interval > 0."
            )
        elif config.recover_stale_after < 2 * config.heartbeat_interval:
            violations.append(
                f"--recover-stale-after ({config.recover_stale_after}s) must be at least "
                f"2x --heartbeat-interval ({config.heartbeat_interval}s) to avoid false "
                "stale recovery."
            )

    return violations


@contextmanager
def _task_heartbeat(
    task_id: int,
    worker_id: str,
    interval_sec: float,
    stop_event: threading.Event | None = None,
) -> Iterator[None]:
    """Refresh task heartbeat_at in a cancellable daemon thread; always joins on exit."""
    if interval_sec <= 0:
        yield
        return

    done_event = threading.Event()
    wait_sec = max(0.05, float(interval_sec))

    def _beat() -> None:
        while not done_event.wait(wait_sec):
            if stop_event is not None and stop_event.is_set():
                return
            try:
                queue_db.update_task_heartbeat(task_id, worker_id)
            except Exception as exc:
                log(f"Transient error updating heartbeat for task #{task_id}: {exc}")

    thread = threading.Thread(target=_beat, daemon=True, name=f"hb-{task_id}")
    thread.start()
    try:
        yield
    finally:
        done_event.set()
        thread.join(timeout=2.0)


def process_claimed_task(
    task: dict,
    config: WorkerConfig,
    router_cfg: router.RouterConfig,
    agy_bin: str,
    *,
    stop_event: threading.Event | None = None,
) -> str:
    """Enforce risk gates (block / ask approval), route, execute, and finalize a claimed task."""
    task_id = int(task["id"])
    prompt = str(task["prompt"])
    guardrail_cfg = guardrails.GuardrailConfig.from_env()
    prompt_with_context = _render_task_context(task, config)
    ctx_hash = queue_db.compute_context_hash(prompt_with_context)
    risk_verdict = guardrails.classify_prompt_risk(
        prompt,
        enabled=config.guardrails_enabled,
        extra_deny_patterns=guardrail_cfg.extra_deny_patterns,
    )
    if risk_verdict.decision != "block" and prompt_with_context != prompt:
        ctx_verdict = guardrails.classify_prompt_risk(
            prompt_with_context,
            enabled=config.guardrails_enabled,
            extra_deny_patterns=guardrail_cfg.extra_deny_patterns,
        )
        if ctx_verdict.decision == "block":
            risk_verdict = ctx_verdict
        elif ctx_verdict.decision == "ask" and risk_verdict.decision != "ask":
            risk_verdict = ctx_verdict

    if risk_verdict.decision == "block":
        final_status = queue_db.complete_task(
            task_id,
            status="failed",
            result=None,
            error=risk_verdict.reason,
            memory_max_chars=config.channel_memory_max_chars,
        )
        log(f"task #{task_id} blocked by guardrails (never approvable): {risk_verdict.reason}")
        return final_status or "failed"

    approved = queue_db.has_approved_approval(task_id, context_hash=ctx_hash)
    if risk_verdict.decision == "ask" and not approved:
        approval = queue_db.create_approval(
            task_id,
            risk_score=risk_verdict.risk_score,
            reason=risk_verdict.reason,
            requested_action=_preview(prompt, 300),
            ttl_seconds=config.approval_ttl_seconds,
            context_hash=ctx_hash,
        )
        if approval is not None:
            log(
                f"task #{task_id} awaiting_approval (approval #{approval['id']}, "
                f"risk={approval['risk_score']}/10, expires={approval['expires_at']})"
            )
            return "awaiting_approval"
        queue_db.complete_task(
            task_id,
            status="failed",
            result=None,
            error="Failed to create approval record (fail-closed).",
            memory_max_chars=config.channel_memory_max_chars,
        )
        return "failed"

    decision = router.route_task(
        prompt,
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

    outcome = run_task_with_agy(
        task,
        config,
        stop_event=stop_event,
        agy_bin=agy_bin,
        resolved_model=decision.model,
        cancel_check=lambda tid=task_id: queue_db.is_cancel_requested(tid),
        has_approved=approved,
    )

    if outcome.awaiting_approval and outcome.approval is not None:
        approval = queue_db.create_approval(
            task_id,
            risk_score=int(outcome.approval["risk_score"]),
            reason=str(outcome.approval["reason"]),
            requested_action=str(outcome.approval["requested_action"]),
            ttl_seconds=config.approval_ttl_seconds,
            context_hash=str(outcome.approval.get("context_hash") or ctx_hash),
        )
        if approval is not None:
            log(
                f"task #{task_id} awaiting_approval (approval #{approval['id']}, "
                f"risk={approval['risk_score']}/10, expires={approval['expires_at']})"
            )
            return "awaiting_approval"
        queue_db.complete_task(
            task_id,
            status="failed",
            result=None,
            error="Failed to create approval record (fail-closed).",
            memory_max_chars=config.channel_memory_max_chars,
        )
        return "failed"

    if outcome.cancelled:
        updated = queue_db.mark_task_cancelled(
            task_id,
            error=outcome.error,
            worker_id=task.get("worker_id"),
        )
        log(
            f"task #{task_id} cancelled in {outcome.elapsed_sec:.2f}s "
            f"(db_updated={updated})"
        )
        return "cancelled" if updated else "reclaimed"

    desired_status = "done" if outcome.ok else "failed"
    final_status = queue_db.complete_task(
        task_id,
        status=desired_status,
        result=outcome.result if outcome.ok else None,
        error=None if outcome.ok else outcome.error,
        conversation_id=outcome.conversation_id,
        tokens_used=outcome.tokens_used,
        routed_model=decision.model,
        route_reason=decision.reason,
        memory_max_chars=config.channel_memory_max_chars,
        worker_id=task.get("worker_id"),
    )

    conv_part = f" conv={outcome.conversation_id}" if outcome.conversation_id else ""
    tokens_part = f" tokens={outcome.tokens_used}" if outcome.tokens_used is not None else ""
    if final_status == "reclaimed":
        log(
            f"task #{task_id} reclaimed by another worker before completion "
            f"(stale worker_id={task.get('worker_id')})"
        )
    elif final_status == "done":
        if str(task.get("source") or "") == "compact" and task.get("channel_id"):
            log(
                f"task #{task_id} compacted memory for channel {task['channel_id']} "
                f"(cap={config.channel_memory_max_chars} chars)"
            )
        log(
            f"task #{task_id} {final_status} in {outcome.elapsed_sec:.2f}s"
            f"{conv_part}{tokens_part}: {_preview(outcome.result)}"
        )
    elif final_status == "cancelled":
        log(
            f"task #{task_id} cancelled during completion in {outcome.elapsed_sec:.2f}s"
            f"{conv_part}{tokens_part}"
        )
    else:
        log(
            f"task #{task_id} {final_status} in {outcome.elapsed_sec:.2f}s"
            f"{conv_part}{tokens_part}: {_preview(outcome.error)}"
        )
    return final_status or desired_status


def run_worker_loop(
    config: WorkerConfig,
    router_cfg: router.RouterConfig,
    agy_bin: str,
    *,
    stop_event: threading.Event | None = None,
    base_worker_id: str | None = None,
) -> int:
    """Poll queue.db with bounded concurrency, lane filtering, heartbeats, and graceful shutdown."""
    active_stop = stop_event if stop_event is not None else threading.Event()
    concurrency = max(1, int(config.concurrency))
    base_id = (base_worker_id or f"{socket.gethostname()}-{os.getpid()}").strip()
    active_futures: dict[concurrent.futures.Future[str], tuple[int, str]] = {}
    free_slots: list[int] = list(range(concurrency))
    once_error = False

    def _run_slot(task: dict, slot_worker_id: str) -> str:
        task_id = int(task["id"])
        try:
            with _task_heartbeat(
                task_id,
                slot_worker_id,
                config.heartbeat_interval,
                stop_event=active_stop,
            ):
                return process_claimed_task(
                    task,
                    config,
                    router_cfg,
                    agy_bin,
                    stop_event=active_stop,
                )
        except InterruptedError:
            final_status = queue_db.reconcile_interrupted_task(
                task_id,
                worker_id=slot_worker_id,
            )
            log(
                f"task #{task_id} interrupted during shutdown "
                f"(status={final_status})."
            )
            return final_status or "pending"

    def _reap_done() -> None:
        done = [fut for fut in active_futures if fut.done()]
        for fut in done:
            task_id, slot_wid = active_futures.pop(fut)
            slot_idx = int(slot_wid.rsplit("-slot", 1)[-1]) if "-slot" in slot_wid else 0
            free_slots.append(slot_idx)
            try:
                fut.result()
            except Exception as exc:
                log(f"Unexpected error in worker slot {slot_wid} (task #{task_id}): {exc}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        while not active_stop.is_set():
            try:
                _reap_done()

                expired_count = queue_db.expire_stale_approvals()
                if expired_count:
                    log(f"Expired {expired_count} stale pending approval(s) (fail-closed).")

                if config.recover_stale_after > 0:
                    recovered = queue_db.recover_stale_running_tasks(config.recover_stale_after)
                    if recovered["requeued"] or recovered["cancelled"]:
                        log(
                            f"Recovered stale tasks: requeued={recovered['requeued']}, "
                            f"cancelled={recovered['cancelled']}"
                        )

                while free_slots and not active_stop.is_set():
                    slot = free_slots.pop(0)
                    slot_worker_id = f"{base_id}-slot{slot}"
                    task = queue_db.claim_next_task(
                        lane=config.lane,
                        worker_id=slot_worker_id,
                    )
                    if not task:
                        free_slots.insert(0, slot)
                        break

                    task_id = int(task["id"])
                    log(
                        f"task #{task_id} claimed by {slot_worker_id} "
                        f"(lane={task.get('lane') or 'fast'}): {_preview(str(task['prompt']), 100)}"
                    )
                    fut = executor.submit(_run_slot, task, slot_worker_id)
                    active_futures[fut] = (task_id, slot_worker_id)
                    if config.once:
                        break

                if config.once:
                    if not active_futures:
                        log("Queue is empty (--once); exiting.")
                        break
                    concurrent.futures.wait(list(active_futures.keys()))
                    _reap_done()
                    break

                if not active_futures:
                    active_stop.wait(config.poll_interval)
                else:
                    concurrent.futures.wait(
                        list(active_futures.keys()),
                        timeout=min(0.5, max(0.05, config.poll_interval)),
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    _reap_done()
            except Exception as exc:
                log(f"Unexpected error in worker loop: {exc}")
                if config.once:
                    once_error = True
                    break
                active_stop.wait(config.poll_interval)

        # Graceful shutdown: wait for all in-flight slots to finish / reconcile.
        if active_futures:
            concurrent.futures.wait(list(active_futures.keys()))
            _reap_done()

    return 1 if once_error else 0


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    load_dotenv()
    queue_db.reload_db_path()
    config = parse_args(argv)

    violations = validate_runtime_security(
        config,
        gateway_dir=Path(__file__).resolve().parent,
        db_path=queue_db.DB_PATH,
    )
    if config.check_security:
        _, current_user = guardrails.check_required_os_user(None)
        log(
            "security check | "
            f"os_user={current_user} | elevated={guardrails.is_elevated_process()} | "
            f"workspace_root={config.workspace_root or '<unrestricted>'} | "
            f"sandbox={config.sandbox} | strict_sandbox={config.strict_sandbox} | "
            f"skip_permissions={config.skip_permissions} | "
            f"guardrails={config.guardrails_enabled} | "
            f"required_user={config.required_user or '<any>'}"
        )
        if violations:
            for item in violations:
                log(f"SECURITY VIOLATION: {item}")
            return 1
        log("security check PASSED.")
        return 0

    if violations:
        for item in violations:
            log(f"SECURITY ERROR: {item}")
        return 1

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

    if config.skip_permissions:
        log(
            "WARNING: --skip-permissions is enabled; pair it with WORKSPACE_ROOT "
            "and OS-level isolation (e.g. a dedicated non-admin user)."
        )

    log(
        "started | "
        f"agy={agy_bin} | db={queue_db.DB_PATH} | "
        f"lane={config.lane} | concurrency={config.concurrency} | "
        f"heartbeat={config.heartbeat_interval}s | "
        f"recover_stale_after={config.recover_stale_after}s | "
        f"mode={config.mode or '<default>'} | model={config.model or '<default>'} | "
        f"smart_router={router_cfg.enabled} | llm_fallback={router_cfg.llm_fallback} | "
        f"workspace_root={config.workspace_root or '<unrestricted>'} | "
        f"sandbox={config.sandbox} | strict_sandbox={config.strict_sandbox} | "
        f"guardrails={config.guardrails_enabled} | output_mode={config.output_mode} | "
        f"timeout={config.timeout}s | poll={config.poll_interval}s | "
        f"shared_server={config.use_shared_server}"
    )

    rc = run_worker_loop(
        config,
        router_cfg,
        agy_bin,
        stop_event=stop_event,
    )
    log("stopped.")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
