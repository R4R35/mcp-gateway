# AGENTS.md

Engineering guidelines and mandatory workflow rules for AI coding agents working in `mcp-gateway`.

## 1. Repository Architecture

- `mcp_gateway.py` — MCP server exposing queue tools (`enqueue_task`, `get_task_status`, `list_tasks`, `cancel_task`, `claim_next_task`, `finish_task`).
- `queue_db.py` — SQLite WAL persistence layer, auto-migrations (`OPTIONAL_COLUMNS`), and transactional helpers.
- `router.py` — Smart Model Router (stdlib-only, zero-token EN/RO heuristic tiers, short aliases, optional Stage-2 LLM tie-breaker).
- `guardrails.py` — Defense-in-depth `WORKSPACE_ROOT` path/symlink containment and first-layer prompt safety guardrails.
- `worker.py` — Headless queue poller executing tasks via `agy --no-server --output-format json`.
- `discord_bot.py` — Optional `discord.py` frontend with slash commands (`/ask`, `/status`, `/tasks`, `/cancel`, `/models`, `/route`) and reply follow-ups.
- `tests/` — Offline, stdlib `unittest` suite covering every module without external services or the real `queue.db`.

## 2. Mandatory TDD Workflow (Tests First!)

For **every** new feature, refactor, or bug fix:

1. **Red**: Write failing unit tests in `tests/` **before** writing implementation code.
2. **Green**: Write the minimal clean implementation to make the tests pass.
3. **Refactor**: Clean up while keeping the entire suite green.
4. **Verify**: Run both checks before finishing:

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python.exe -m py_compile guardrails.py router.py queue_db.py mcp_gateway.py worker.py discord_bot.py
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

```bash
# macOS / Linux
.venv/bin/python -m py_compile guardrails.py router.py queue_db.py mcp_gateway.py worker.py discord_bot.py
.venv/bin/python -m unittest discover -s tests -v
```

### Test Isolation Rules

- **Never touch the real `queue.db`.** Always use `tempfile.TemporaryDirectory()` + `os.environ["QUEUE_DB_PATH"]` + `queue_db.reload_db_path()`, and restore the environment in `tearDown`.
- **Keep tests 100% offline and deterministic.** Mock `subprocess.run`, `subprocess.Popen`, `agy`, and Discord network calls with `unittest.mock`.
- **Only use stdlib `unittest`.** Do not add test-only third-party packages to `requirements.txt` unless explicitly requested.

## 3. Sandbox, Git & Security Rules (Non-Negotiable)

- **Never bypass the sandbox for tests or routine verification.** Because tests are isolated and mocked, they must always pass inside the sandbox.
- **Never run mutating Git commands** (`git checkout`, `git branch`, `git add`, `git commit`, `git push`, `git merge`, `git tag`, `git reset`) automatically. Read-only checks (`git status`, `git diff`, `git log`) are fine; leave all branch/commit/push actions to the user.
- **Never read, log, print, or commit `.env`**, real bot tokens, personal Discord IDs, or machine-specific paths (e.g. user home paths).
- **Keep security fail-closed**:
  - `DISCORD_ALLOWED_USER_IDS` must remain mandatory (refuse to start if empty).
  - `DISCORD_ALLOWED_WORKDIRS` must remain path-traversal safe via `Path.resolve()` + `Path.is_relative_to()`.
  - Never expose arbitrary host execution to unauthenticated users.

## 4. Code & Open-Source Conventions

- **Python 3.10+** with type annotations and clean stdlib-first modules (`queue_db.py`, `router.py`, `worker.py`).
- **Backward-compatible DB migrations**: add new nullable columns to both `CREATE TABLE` and `OPTIONAL_COLUMNS` in `queue_db.py` so existing `queue.db` files migrate cleanly via `ALTER TABLE`.
- **Windows-safe I/O**: always use `encoding="utf-8", errors="replace"` for subprocesses/stdio, handle empty `.env` numeric strings gracefully (e.g. `WORKER_POLL_INTERVAL=`), and tear down subprocess trees cleanly.
- **English public repo**: write all code, comments, docstrings, CLI help, and documentation in clear English.
- **Keep docs in sync**: whenever you add or change CLI flags, env vars, MCP tools, or slash commands, update `.env.example` and `README.md`.
