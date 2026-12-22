# mcp-gateway

A lightweight local **Model Context Protocol (MCP)** task queue server paired with a headless worker powered by SQLite (WAL mode) and the Antigravity CLI (`agy`).

Enqueue prompts from any MCP-compatible client, execute them asynchronously through `agy` in the background, and retrieve results directly from the queue database.

## Architecture

```text
MCP Client ──► mcp_gateway.py (MCP Server)
                      │
                      ▼
               queue.db (SQLite WAL)
                      ▲
                      │
                worker.py (Poller) ──► agy CLI (--no-server --output-format json)
```

## Features

- **Async MCP task queue**: Submit prompts, poll status, list history, and cancel pending jobs via standard MCP tools.
- **Reliable SQLite storage**: WAL journal mode, `busy_timeout`, and per-transaction connection cleanup (`contextlib.closing`) for safe concurrent polling.
- **Headless execution via `agy`**: Discovers `agy` automatically (`--agy-bin`, `AGY_BIN`, `ANTIGRAVITY_AGENTAPI_EXE`, `PATH`, or `~/.gemini/bin/`) and runs tasks non-interactively with `--output-format json`.
- **Direct result capture**: Parses the JSON output stream from `agy` and writes results/errors directly to `queue.db` without relying on fragile IDE UI callbacks.
- **Windows & cross-platform hardened**: UTF-8 stdio reconfiguration, clean process-tree teardown after exit grace period, long-prompt `stdin` fallback (> 20,000 chars), graceful `SIGINT`/`SIGTERM` requeueing, and optional `--recover-running` startup recovery.

## Prerequisites

- **Python 3.10+**
- **Antigravity CLI (`agy`)** installed and authenticated (`agy login`)

## Installation

### Windows (PowerShell)

```powershell
git clone <your-repo-url> mcp-gateway
cd mcp-gateway
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

### macOS / Linux

```bash
git clone <your-repo-url> mcp-gateway
cd mcp-gateway
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Configure as an MCP Server

Add `mcp-gateway` to your MCP client configuration (e.g. `mcp_config.json`):

```json
{
  "mcpServers": {
    "mcp-gateway": {
      "command": "/path/to/mcp-gateway/.venv/bin/python",
      "args": ["/path/to/mcp-gateway/mcp_gateway.py"]
    }
  }
}
```

> **Windows note:** Use paths like `C:\\path\\to\\mcp-gateway\\.venv\\Scripts\\python.exe` and `C:\\path\\to\\mcp-gateway\\mcp_gateway.py`.

## Running the Worker

### Windows (PowerShell)

```powershell
# Continuous polling (default settings)
.\.venv\Scripts\python.exe worker.py

# Requeue stuck 'running' tasks on startup and choose a model
.\.venv\Scripts\python.exe worker.py --recover-running --model gemini-4-hydrogen-low

# Process a single pending task and exit
.\.venv\Scripts\python.exe worker.py --once
```

### macOS / Linux

```bash
# Continuous polling (default settings)
.venv/bin/python worker.py

# Requeue stuck 'running' tasks on startup and choose a model
.venv/bin/python worker.py --recover-running --model gemini-4-hydrogen-low

# Process a single pending task and exit
.venv/bin/python worker.py --once
```

### Configuration Reference

All worker options can be passed as CLI flags or environment variables:

| CLI Flag | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--agy-bin` | `AGY_BIN` | auto-detect | Explicit path to the `agy` / `agy.exe` binary. |
| `--poll-interval` | `WORKER_POLL_INTERVAL` | `2.0` | Seconds between queue polls when idle. |
| `--timeout` | `WORKER_TASK_TIMEOUT` | `300` | Per-task timeout in seconds (`0` disables timeout). |
| `--exit-grace` | `WORKER_EXIT_GRACE` | `3.0` | Seconds to wait for `agy` teardown after final JSON output before terminating the process tree. |
| `--model` | `AGY_MODEL` | CLI default | Model ID passed to `agy --model`. |
| `--mode` | `AGY_MODE` | `auto` | Agent execution mode (`auto`, `accept-edits`, `plan`); pass `""` to omit `--mode`. |
| `--effort` | `AGY_EFFORT` | CLI default | Reasoning effort (`none`, `low`, `medium`, `high`, `xhigh`, `max`). |
| `--sandbox` | `AGY_SANDBOX` | off (`1` enables) | Run `agy` with `--sandbox`. |
| `--skip-permissions` | `AGY_SKIP_PERMISSIONS` | off (`1` enables) | Pass `--dangerously-skip-permissions` to `agy`. |
| `--use-shared-server` | `AGY_USE_SHARED_SERVER` | off (`1` enables) | Attach to the shared `agy` server instead of passing `--no-server`. |
| `--recover-running` | `WORKER_RECOVER_RUNNING` | off (`1` enables) | Reset any tasks stuck in `running` back to `pending` on startup. |
| `--once` | — | off | Process at most one pending task and exit. |
| — | `QUEUE_DB_PATH` | `./queue.db` | Override the SQLite database file path (shared by `mcp_gateway.py` and `worker.py`). |

## MCP Tools Reference

| Tool | Parameters | Description |
| :--- | :--- | :--- |
| `enqueue_task` | `prompt: str`, `workdir: str = ""` | Adds a task to the queue with status `pending` and returns `{"task_id", "status"}`. |
| `get_task_status` | `task_id: int` | Returns the full task record (`id`, `prompt`, `workdir`, `status`, `result`, `error`, timestamps) or an error if not found. |
| `list_tasks` | `limit: int = 20`, `status: str = ""` | Lists the most recent tasks, optionally filtered by status. |
| `cancel_task` | `task_id: int` | Cancels a task that is still in `pending` status. |
| `claim_next_task` | — | Atomically claims the oldest `pending` task and marks it `running` (or returns `{"status": "empty"}`). |
| `finish_task` | `task_id: int`, `status: str`, `result: str = ""`, `error: str = ""` | Marks a task as `done` or `failed` and stores its `result` or `error`. |

## Project Structure

- `mcp_gateway.py` — MCP server exposing the task queue tools.
- `queue_db.py` — SQLite WAL persistence layer and transactional helpers.
- `worker.py` — Background worker that polls `queue.db` and executes tasks via `agy`.
- `requirements.txt` — Python dependencies (`mcp[cli]>=1.0.0`).

## Roadmap

- Automatic model/orchestrator routing based on task complexity to optimize token usage.
- Optional multi-worker / bounded concurrency support.
- Per-task model and effort overrides stored in the queue table.
- Add an open-source license file (e.g. MIT).
