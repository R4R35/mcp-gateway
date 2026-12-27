# AGENTS.md

Engineering guidelines, multi-agent coordination rules, and quality gates for AI coding agents working in `mcp-gateway`.

## 1. Repository Architecture

- `mcp_gateway.py` — MCP server exposing queue tools (`enqueue_task`, `get_task_status`, `list_tasks`, `cancel_task`, `claim_next_task`, `finish_task`).
- `queue_db.py` — SQLite WAL persistence layer, backward-compatible auto-migrations (`OPTIONAL_COLUMNS` + new tables), and atomic transactional helpers.
- `router.py` — Smart Model Router (stdlib-only, zero-token EN/RO heuristic tiers, short aliases, optional Stage-2 LLM tie-breaker).
- `guardrails.py` — Defense-in-depth `WORKSPACE_ROOT` containment (`BoundDir`, symlink/reparse & traversal safety), skill loader, filename sanitization, secret redaction, and prompt guardrails.
- `worker.py` — Headless queue poller executing tasks via `agy --no-server --output-format json`, channel context injection, and output mode handling.
- `discord_bot.py` — Optional `discord.py` frontend (`/ask`, `/status`, `/tasks`, `/cancel`, `/models`, `/route`, `/project`, `/channel`, `/compact`, reaction controls, inbox attachments).
- `skills/` — Short Markdown skill files loaded safely via `guardrails.py`.
- `scripts/` — Helper and offline benchmark scripts (e.g. `setup_sandbox_user.ps1`, `benchmark.py`).
- `tests/` — 100% offline stdlib `unittest` suite run in CI on both `ubuntu-latest` and `windows-latest` (Python 3.10–3.12).

## 2. Multi-Agent Execution Strategy (When Available)

Use parallel sub-agents to move faster **only when work is cleanly separable**:

- **Parallelize**:
  - Read-only codebase exploration, impact analysis, and checking existing tests across modules.
  - Independent test files or non-overlapping modules once interfaces/contracts are agreed upon.
- **Serialize (single owner at a time)**:
  - Schema & contract changes in `queue_db.py` and `guardrails.py` (finish these before downstream edits in `worker.py`, `mcp_gateway.py`, `discord_bot.py`).
  - Shared docs (`README.md`, `.env.example`) and the final full verification pass.
- **Contract-first**: Define function signatures, DB columns, status transitions, and error types before fanning out edits.
- **Minimal diffs**: Touch only files required for the requested scope; never reformat or refactor unrelated code.

## 3. Mandatory TDD & Cross-Platform CI Workflow

For **every** feature, refactor, or bug fix:

1. **Red**: Write failing unit tests in `tests/` **before** implementation code.
2. **Green**: Implement the minimal clean change to make tests pass.
3. **Refactor**: Simplify without changing behavior while keeping all tests green.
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

### Test Isolation & Cross-Platform CI Rules

- **Never touch the real `queue.db`.** Always use `tempfile.TemporaryDirectory()` + `os.environ["QUEUE_DB_PATH"]` + `queue_db.reload_db_path()`, restoring env vars in `tearDown`.
- **100% offline & deterministic**: Mock `subprocess.run`, `subprocess.Popen`, `agy`, time/clocks (for TTLs), and Discord I/O with `unittest.mock`.
- **Stdlib `unittest` only**: Never add test-only third-party packages to `requirements.txt`.
- **POSIX + Windows parity (CI runs both)**:
  - Never call `Path.resolve()` inside an `os.lstat` / `os.stat` mock (on POSIX `Path.resolve()` calls `os.lstat()`, causing `RecursionError`). Pre-resolve paths outside patches and compare with `os.fspath()`.
  - Never hardcode `\` path separators or Windows-only attributes (`st_file_attributes`) without `getattr(..., 0)` or `@unittest.skipUnless(os.name == "nt", ...)`.

## 4. Security, Sandbox & Git Rules (Non-Negotiable)

- **Fail-closed everywhere**:
  - `DISCORD_ALLOWED_USER_IDS` must remain mandatory.
  - All filesystem access (`workdir`, inbox uploads, `skills/`) must stay confined via `Path.resolve().is_relative_to(...)` and `BoundDir` (no symlink/reparse or `..` escapes).
  - Unapproved, expired, or ambiguous security states must fail closed (`cancelled` / `failed` / refused startup).
- **Redact before persistence & display**: Pass untrusted outputs, errors, `memory_summary`, and approval payloads through `guardrails.redact_secrets()` **before** writing to `queue.db` or logging/sending to Discord.
- **Subprocess isolation**: Never leak `DISCORD_*`, `QUEUE_DB_PATH`, `WORKER_*`, `ROUTER_*`, `GUARDRAILS_*`, or `WORKSPACE_STRICT_*` env vars to child processes.
- **No secrets in repo or output**: Never read, print, log, or commit `.env`, real tokens, personal IDs, or machine-specific user paths.
- **No mutating Git commands**: Never run `git checkout`, `git branch`, `git add`, `git commit`, `git push`, `git merge`, `git tag`, or `git reset`. Read-only checks (`git status`, `git diff`, `git log`) are allowed.
- **Never bypass the sandbox** for tests or routine verification.

## 5. Pre-Finish Self-Review Gate (Zero-Issue Checklist)

Before delivering your final response, review `git diff` against every item below:

- [ ] **Atomicity & concurrency**: Multi-step SQLite state transitions happen in a single transaction (`contextlib.closing`, `BEGIN IMMEDIATE` where claiming/mutating shared state); no check-then-act races.
- [ ] **Resource cleanup**: Every opened DB connection, file descriptor, `BoundDir`, and subprocess is guaranteed to close/teardown on exceptions and timeouts.
- [ ] **Edge cases covered**: Empty/whitespace inputs, `None`, invalid/missing IDs, duplicate calls (idempotency), boundary lengths, unauthorized users, and expired TTLs.
- [ ] **Backward compatibility**: New DB columns are nullable and added to both `CREATE TABLE` and `OPTIONAL_COLUMNS`; existing public function signatures and CLI flags remain compatible.
- [ ] **No silent swallowing**: Avoid bare `except Exception: pass`; log or propagate actionable errors.
- [ ] **Windows-safe I/O**: Subprocesses/stdio use `encoding="utf-8", errors="replace"`; empty numeric env vars (e.g. `VAR=`) fall back cleanly to defaults.
- [ ] **Docs in sync**: New/changed CLI flags, env vars, MCP tools, or Discord commands are updated in `.env.example` and `README.md`.
- [ ] **Cleanliness**: `queue.db` untouched, no stray temp files, no leaked secrets, all code/comments/docs in clear English.

## 6. Code & Token Efficiency Conventions

- **Python 3.10+**, typed signatures, stdlib-first (`queue_db.py`, `router.py`, `guardrails.py`, `worker.py` must not require new third-party dependencies).
- **Keep outputs concise**: Report changed files, key design decisions, and exact verification results without pasting full files.