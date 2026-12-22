# mcp-gateway

A lightweight local **Model Context Protocol (MCP)** task queue server and optional **Discord bot** frontend paired with a headless worker powered by SQLite (WAL mode) and the Antigravity CLI (`agy`).

Enqueue prompts from any MCP-compatible client or from Discord, execute them asynchronously through `agy` in the background, and retrieve results directly from the queue database.

## Architecture

```text
MCP Client  ──► mcp_gateway.py (MCP Server) ──┐
                                              ▼
                                       queue.db (SQLite WAL)
                                              ▲
Discord User ──► discord_bot.py (Bot Client) ─┤
                                              │
                                        worker.py (Poller) ──► agy CLI (--no-server --output-format json)
```

## Features

- **Async MCP task queue**: Submit prompts, poll status, list history, and cancel pending jobs via standard MCP tools.
- **Discord bot frontend (`discord_bot.py`)**: Send tasks from desktop or mobile using slash commands (`/ask`, `/status`, `/tasks`, `/cancel`, `/models`), get live status updates, auto-chunked code blocks or `.md` file attachments for long outputs, and reply-to-continue conversation follow-ups.
- **Fail-closed security**: Requires an explicit `DISCORD_ALLOWED_USER_IDS` allowlist, optional channel allowlist, and optional `DISCORD_ALLOWED_WORKDIRS` path sandboxing.
- **Reliable SQLite storage**: WAL journal mode, `busy_timeout`, per-transaction connection cleanup (`contextlib.closing`), and automatic schema migrations (`model`, `effort`, `conversation_id`, `tokens_used`, `source`).
- **Headless execution via `agy`**: Discovers `agy` automatically (`--agy-bin`, `AGY_BIN`, `ANTIGRAVITY_AGENTAPI_EXE`, `PATH`, or `~/.gemini/bin/`) and runs tasks non-interactively with `--output-format json`.
- **Direct result capture**: Parses the JSON output stream from `agy` and writes results, errors, `conversation_id`, and `tokens_used` directly to `queue.db`.
- **Windows & cross-platform hardened**: UTF-8 stdio reconfiguration, clean process-tree teardown after exit grace period, long-prompt `stdin` fallback (> 20,000 chars), graceful `SIGINT`/`SIGTERM` requeueing, and optional `--recover-running` startup recovery.

## Prerequisites

- **Python 3.10+**
- **Antigravity CLI (`agy`)** installed and authenticated (`agy login`)

## Installation

### Windows (PowerShell)

```powershell
git clone https://github.com/R4R35/mcp-gateway.git
cd mcp-gateway
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

### macOS / Linux

```bash
git clone https://github.com/R4R35/mcp-gateway.git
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

## Step-by-Step Tutorial: Discord Bot + Worker

### Step 1: Create the Discord Bot

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application**.
2. Go to **Bot** → click **Reset Token** → copy and save your bot token safely.
3. Under **Bot → Privileged Gateway Intents**, enable **Message Content Intent** if you want reply follow-ups or dedicated listen channels.
   - Prefer slash-commands-only mode without privileged intents? Leave it off and set `DISCORD_MESSAGE_CONTENT_INTENT=0` in `.env`.

### Step 2: Invite the Bot to Your Server

1. Go to **OAuth2 → URL Generator**.
2. Under **Scopes**, check **both**:
   - `bot`
   - `applications.commands`
3. Under **Bot Permissions**, check:
   - `Send Messages`
   - `Read Message History`
   - `Attach Files`
4. Open the generated URL in your browser and add the bot to your Discord server.

### Step 3: Copy Your Discord IDs

Enable **Developer Mode** in Discord: **User Settings → Advanced → Developer Mode**.

1. Right-click your own profile → **Copy User ID** → use for `DISCORD_ALLOWED_USER_IDS`.
2. Right-click your server icon → **Copy Server ID** → use for `DISCORD_GUILD_ID` (enables instant slash-command sync instead of waiting up to 1 hour for global propagation).
3. *(Optional)* Right-click a channel → **Copy Channel ID** → use for `DISCORD_ALLOWED_CHANNEL_IDS` to restrict the bot to specific channels.

### Step 4: Create `.env` from `.env.example`

```powershell
# Windows (PowerShell)
Copy-Item .env.example .env
```

```bash
# macOS / Linux
cp .env.example .env
```

Fill in the minimal required configuration (never commit `.env`):

```env
DISCORD_BOT_TOKEN=your_discord_bot_token_here
DISCORD_ALLOWED_USER_IDS=123456789012345678
DISCORD_GUILD_ID=987654321098765432
DISCORD_ALLOWED_CHANNEL_IDS=112233445566778899
```

> **Security:** `DISCORD_ALLOWED_USER_IDS` is **mandatory** — the bot refuses to start if it is empty so strangers cannot execute prompts on your host machine. Set `DISCORD_ALLOWED_WORKDIRS` to restrict which directories `/ask workdir:...` can target.

### Step 5: Validate Config & Start Both Processes

Open two terminals in the project directory:

**Terminal 1 — Worker (`worker.py`):**

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python.exe worker.py --recover-running
```

```bash
# macOS / Linux
.venv/bin/python worker.py --recover-running
```

**Terminal 2 — Discord Bot (`discord_bot.py`):**

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python.exe discord_bot.py --check-config
.\.venv\Scripts\python.exe discord_bot.py
```

```bash
# macOS / Linux
.venv/bin/python discord_bot.py --check-config
.venv/bin/python discord_bot.py
```

Slash commands are registered and synced **automatically** when the bot starts (`Synced 5 slash command(s) to guild ...`). You do not need to add commands manually in the Discord Developer Portal. If they do not show up right away, press `Ctrl+R` in Discord.

### Step 6: Run Your First Task & Reply Follow-ups

1. In your allowed Discord channel, run:
   ```text
   /ask prompt:Explain what a mutex is in one sentence
   ```
2. Watch the status message update from `pending` → `running` → `done` with the answer, model, token usage, and ``conv: `<id>` ``.
3. **Follow-ups:** Reply directly to any bot task result message containing ``conv: `<id>` `` to continue the exact same `agy` conversation.

### Discord Slash Commands

| Command | Parameters | Description |
| :--- | :--- | :--- |
| `/ask` | `prompt`, `[model]`, `[effort]`, `[workdir]`, `[conversation_id]` | Enqueues a task and streams status updates (`pending` → `running` → result or `.md` attachment). |
| `/status` | `task_id` | Shows metadata and result/error for a specific task. |
| `/tasks` | `[status]`, `[limit=10]` | Lists recent tasks (`1`–`20`), optionally filtered by status. |
| `/cancel` | `task_id` | Cancels a task that is still in `pending` status. |
| `/models` | — | Displays curated Antigravity model IDs. |

## Running the Worker

`worker.py` loads `.env` automatically on startup (CLI flags take precedence over environment variables).

### Windows (PowerShell)

```powershell
# Continuous polling (default settings)
.\.venv\Scripts\python.exe worker.py

# Requeue stuck 'running' tasks on startup and choose a default model
.\.venv\Scripts\python.exe worker.py --recover-running --model gemini-4-hydrogen-low

# Process a single pending task and exit
.\.venv\Scripts\python.exe worker.py --once
```

### macOS / Linux

```bash
# Continuous polling (default settings)
.venv/bin/python worker.py

# Requeue stuck 'running' tasks on startup and choose a default model
.venv/bin/python worker.py --recover-running --model gemini-4-hydrogen-low

# Process a single pending task and exit
.venv/bin/python worker.py --once
```

### Configuration Reference

All worker options can be passed as CLI flags or environment variables (in shell or `.env`):

| CLI Flag | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--agy-bin` | `AGY_BIN` | auto-detect | Explicit path to the `agy` / `agy.exe` binary. |
| `--poll-interval` | `WORKER_POLL_INTERVAL` | `2.0` | Seconds between queue polls when idle. |
| `--timeout` | `WORKER_TASK_TIMEOUT` | `300` | Per-task timeout in seconds (`0` disables timeout). |
| `--exit-grace` | `WORKER_EXIT_GRACE` | `3.0` | Seconds to wait for `agy` teardown after final JSON output before terminating the process tree. |
| `--model` | `AGY_MODEL` | CLI default | Default model ID passed to `agy --model` (overridable per task). |
| `--mode` | `AGY_MODE` | `auto` | Agent execution mode (`auto`, `accept-edits`, `plan`); pass `""` to omit `--mode`. |
| `--effort` | `AGY_EFFORT` | CLI default | Default reasoning effort (`none`, `low`, `medium`, `high`, `xhigh`, `max`; overridable per task). |
| `--sandbox` | `AGY_SANDBOX` | off (`1` enables) | Run `agy` with `--sandbox`. |
| `--skip-permissions` | `AGY_SKIP_PERMISSIONS` | off (`1` enables) | Pass `--dangerously-skip-permissions` to `agy`. |
| `--use-shared-server` | `AGY_USE_SHARED_SERVER` | off (`1` enables) | Attach to the shared `agy` server instead of passing `--no-server`. |
| `--recover-running` | `WORKER_RECOVER_RUNNING` | off (`1` enables) | Reset any tasks stuck in `running` back to `pending` on startup. |
| `--once` | — | off | Process at most one pending task and exit. |
| — | `QUEUE_DB_PATH` | `./queue.db` | Override the SQLite database file path (shared by all components). |

See `.env.example` for all `DISCORD_*` variables.

## Troubleshooting

- **Slash commands don't appear in Discord**: Make sure you invited the bot with **both** `bot` and `applications.commands` scopes, set `DISCORD_GUILD_ID` to your Server ID for instant sync, restart `discord_bot.py`, and press `Ctrl+R` in Discord.
- **`PrivilegedIntentsRequired` error on startup**: Enable **Message Content Intent** under *Bot → Privileged Gateway Intents* in the Discord Developer Portal, or set `DISCORD_MESSAGE_CONTENT_INTENT=0` in `.env` for slash-commands-only mode.
- **Tasks stay stuck in `pending`**: Ensure `worker.py` is running in a second terminal and pointing to the same `QUEUE_DB_PATH` as `discord_bot.py`.
- **`agy` binary not found**: Confirm `agy` is installed and authenticated (`agy login`), or set `AGY_BIN` / `--agy-bin` to the full path of `agy` / `agy.exe`.

## MCP Tools Reference

| Tool | Parameters | Description |
| :--- | :--- | :--- |
| `enqueue_task` | `prompt: str`, `workdir: str = ""`, `model: str = ""`, `effort: str = ""`, `conversation_id: str = ""` | Adds a task to the queue with status `pending` (`source="mcp"`) and returns `{"task_id", "status"}`. |
| `get_task_status` | `task_id: int` | Returns the full task record (`id`, `prompt`, `workdir`, `status`, `result`, `error`, `model`, `effort`, `conversation_id`, `tokens_used`, `source`, timestamps) or an error if not found. |
| `list_tasks` | `limit: int = 20`, `status: str = ""` | Lists the most recent tasks, optionally filtered by status. |
| `cancel_task` | `task_id: int` | Cancels a task that is still in `pending` status. |
| `claim_next_task` | — | Atomically claims the oldest `pending` task and marks it `running` (or returns `{"status": "empty"}`). |
| `finish_task` | `task_id: int`, `status: str`, `result: str = ""`, `error: str = ""` | Marks a task as `done` or `failed` and stores its `result` or `error`. |

## Project Structure

- `mcp_gateway.py` — MCP server exposing the task queue tools.
- `queue_db.py` — SQLite WAL persistence layer, auto-migration, and transactional helpers.
- `worker.py` — Background worker that polls `queue.db` and executes tasks via `agy`.
- `discord_bot.py` — Optional Discord bot frontend for submitting and tracking tasks remotely.
- `.env.example` — Template for environment configuration.
- `requirements.txt` — Python dependencies (`mcp[cli]>=1.0.0`, `discord.py>=2.4.0`, `python-dotenv>=1.0.0`).

## Roadmap

- Automatic smart model/orchestrator router (`model="auto"`) based on task difficulty to optimize token usage.
- Optional multi-worker / bounded concurrency support.
- Add an open-source license file (e.g. MIT).
