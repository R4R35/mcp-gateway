# mcp-gateway

[![CI](https://github.com/R4R35/mcp-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/R4R35/mcp-gateway/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A lightweight local **Model Context Protocol (MCP)** task queue server and optional **Discord bot** frontend paired with a headless worker powered by SQLite (WAL mode) and the Antigravity CLI (`agy`).

Enqueue prompts from any MCP-compatible client or from Discord, execute them asynchronously through `agy` in the background, and retrieve results directly from the queue database.

## Demo

![mcp-gateway demo](assets/demo.gif)

## Architecture

```mermaid
flowchart LR
    MCP["MCP Client"] --> GW["mcp_gateway.py (MCP Server)"]
    DC["Discord User"] --> BOT["discord_bot.py (Bot Client)"]
    GW --> DB[("queue.db (SQLite WAL: tasks, channels, approvals)")]
    BOT --> DB
    DB --> GRD["guardrails.py (BoundDir, redaction, allow/ask/block, context_hash)"]
    GRD --> RTR["router.py (0-token EN/RO tiers & lane inference)"]
    RTR --> WF["worker.py (--lane fast)"]
    RTR --> WH["worker.py (--lane heavy)"]
    WF --> AGY["agy CLI (--no-server --output-format json)"]
    WH --> AGY
    CTL["scripts/ctl.py (read-only status)"] -.-> DB
```

## Features

- **Async MCP task queue**: Submit prompts, poll status, list history, and cancel pending jobs via standard MCP tools.
- **Discord bot frontend (`discord_bot.py`)**: Send tasks from desktop or mobile using slash commands (`/ask`, `/status`, `/tasks`, `/cancel`, `/models`, `/route`, `/project`, `/channel`, `/compact`), get live status updates, auto-chunked code blocks or `.md` file attachments for long outputs, and reply-to-continue conversation follow-ups.
- **Fail-closed security**: Requires an explicit `DISCORD_ALLOWED_USER_IDS` allowlist, optional channel allowlist, and optional `DISCORD_ALLOWED_WORKDIRS` path sandboxing.
- **Reliable SQLite storage**: WAL journal mode, `busy_timeout`, per-transaction connection cleanup (`contextlib.closing`), and automatic schema migrations (`model`, `effort`, `conversation_id`, `tokens_used`, `source`, `routed_model`, `route_reason`, `output_mode`, `channel_id`, `lane`, `worker_id`, `heartbeat_at` columns plus the `channels` and `approvals` tables).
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
    - `Add Reactions`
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

Slash commands are registered and synced **automatically** when the bot starts (`Synced 9 slash command(s) to guild ...`). You do not need to add commands manually in the Discord Developer Portal. If they do not show up right away, press `Ctrl+R` in Discord.

### Step 6: Run Your First Task & Reply Follow-ups

1. In your allowed Discord channel, run:
   ```text
   /ask prompt:Explain what a mutex is in one sentence
   ```
2. Watch the status message update from `pending` → `running` → `done` with the answer, model, token usage, and ``conv: `<id>` ``.
3. **Follow-ups:** Reply directly to any bot task result message containing ``conv: `<id>` `` to continue the exact same `agy` conversation.
4. **Reaction controls (Approvals, Stop & Retry):**
    - **Approvals (`✅` / `❌`):** When a risk `8–9/10` task enters `awaiting_approval`, the bot auto-reacts with `✅` (approve and resume) and `❌` (deny and cancel). Only users in `DISCORD_ALLOWED_USER_IDS` in the task's **originating channel** can approve or deny.
    - **Stop (`🛑` / `⛔`):** The bot auto-reacts with `🛑` on queued/running task messages — click `🛑` (or react `⛔`) to cancel a `pending` task or terminate a `running` `agy` process.
    - **Retry (`🔄`):** When a task ends in `failed` or `cancelled`, the bot adds `🔄` so you can re-queue it with one click. (Only users in `DISCORD_ALLOWED_USER_IDS` can trigger reaction controls.)

### Discord Slash Commands

| Command | Parameters | Description |
| :--- | :--- | :--- |
| `/ask` | `prompt`, `[model]`, `[effort]`, `[workdir]`, `[conversation_id]`, `[verbose=False]`, `[attachment]` | Enqueues a task and streams status updates (`pending` → `running` → result or `.md` attachment). Attachments are saved safely to `<workdir>/inbox/` and referenced by relative path. |
| `/project create` | `slug` | Creates `<WORKSPACE_ROOT>/<slug>/inbox/` and an empty `README.md` (traversal/symlink/reserved-name safe). |
| `/channel setup` | `[name]`, `[workdir]`, `[skills]`, `[reset_memory=False]` | Binds the current channel to a default `workdir` and Markdown skills from `./skills/<name>.md` (use `'none'` to clear skills or `reset_memory=True` to clear stored memory). |
| `/channel info` | — | Shows the configured `workdir`, skills, `tasks_since_compact`, and redacted memory summary for the current channel (or reports that it is stateless). |
| `/compact` | `[limit=10]` | Summarizes recent completed tasks (`1`–`20`) into the channel's rolling memory using the `simple` router tier. |
| `/status` | `task_id` | Shows metadata and result/error for a specific task. |
| `/tasks` | `[status]`, `[limit=10]` | Lists recent tasks (`1`–`20`), optionally filtered by status. |
| `/cancel` | `task_id` | Cancels a `pending` task or stops a `running` task (`cancelling` → `cancelled`). |
| `/models` | — | Displays curated Antigravity model IDs and short aliases. |
| `/route` | `prompt`, `[workdir]` | Previews which tier/model the Smart Router would choose (0 tokens). |

## Smart Model Router

By default (`WORKER_SMART_ROUTER=1`), `worker.py` automatically picks the cheapest capable model for any task that does not specify an explicit model — **without spending extra tokens on an LLM classifier**.

Every `agy` call carries system prompt overhead (~13.7k tokens), so the router uses a two-stage design:

1. **Stage 1 — Heuristic Router (default, 0 extra tokens, <1 ms)**: Scores bilingual (EN + RO) keywords and structural signals (code blocks, `workdir`, length) across four tiers:
   - `simple` → `gemini-4-hydrogen-low` (short Q&A, definitions, translations)
   - `medium` → `gemini-4-carbon-medium` (single-file scripts, tests, reviews, bug fixes)
   - `hard` → `gemini-4-neon-high` (deep debugging, concurrency, security audits, algorithms)
   - `orchestrator` → `gemini-pro-orchestrator-neon` (multi-file refactors, architecture, end-to-end builds)
2. **Stage 2 — Optional LLM Tie-breaker (OFF by default)**: Enable with `--router-llm-fallback` or `ROUTER_LLM_FALLBACK=1` to invoke a cheap classifier model only when Stage 1 reports `confidence="low"`.

### Short Aliases & Override Precedence

You can pass `"auto"`, a short alias, or any full `agy` model ID via `/ask model:...` or MCP `enqueue_task(model=...)`:

- `auto` — force Smart Router even if `worker.py --model ...` is pinned
- `hydrogen` → `gemini-4-hydrogen-low`
- `helium` → `gemini-helium-medium`
- `carbon` → `gemini-4-carbon-medium`
- `neon` → `gemini-4-neon-high`
- `orchestrator` / `orchestrator-neon` → `gemini-pro-orchestrator-neon`
- `orchestrator-carbon` → `gemini-pro-orchestrator`
- `sonnet` → `claude-sonnet-5-5-medium`
- `opus` → `claude-opus-5-5-high`

Precedence order: **explicit task `model`** → **task `model="auto"`** → **worker `--model` (if pinned)** → **Smart Router (when enabled)** → **CLI default**.

Preview routing decisions locally at zero token cost:

```powershell
.\.venv\Scripts\python.exe router.py "Refactor auth across all modules and add unit tests" --workdir .
```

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

### Windows Unattended Launcher (`scripts/start.ps1`)

For unattended Windows runs, `scripts/start.ps1` runs preflight config/security checks (`discord_bot.py --check-config` and `worker.py --check-security`) and opens three panes in Windows Terminal (`wt.exe`, falling back to three separate PowerShell windows):

- `mcp-worker-fast` (`--lane fast --recover-stale-after 60`)
- `mcp-worker-heavy` (`--lane heavy --recover-stale-after 60`)
- `mcp-discord-bot`

Each role auto-restarts on unexpected crash exit codes and stops cleanly on exit code `0`, `130`, `Ctrl+C`, or `-NoRestart`.

```powershell
# Launch all three roles (default: auto-restart enabled)
.\scripts\start.ps1

# Launch a single role without auto-restart
.\scripts\start.ps1 -Role fast -FastConcurrency 2 -RecoverStaleAfter 60 -NoRestart

# Optional: create a Desktop shortcut (mcp-gateway.lnk) pointing to scripts/start.ps1
.\scripts\install_shortcut.ps1
```

> **Windows account note:** Running all three roles on your main Windows account requires `WORKER_REQUIRED_USER` to be **empty** in `.env`. For separate OS-user isolation (`agy-worker`), keep `WORKER_REQUIRED_USER=agy-worker` and launch the worker roles under that account via Task Scheduler or `runas`.
>
> **Unattended power settings:** When leaving the host unattended (e.g. controlling it from Discord mobile), set Windows **Power & battery → Sleep** to **Never** (plugged in) and **Closing the lid** to **Do nothing** so queued tasks and heartbeats do not stall. Also consider raising `APPROVAL_TTL_SECONDS` and `DISCORD_TASK_WAIT_TIMEOUT` to `1800`–`3600` in `.env` so human-in-the-loop approvals do not expire before you respond.

### Read-Only Queue Status CLI (`scripts/ctl.py`)

Inspect `queue.db` safely without creating or mutating it (`?mode=ro` SQLite URI, secrets redacted via `guardrails.redact_secrets()`, raw prompts never printed):

```powershell
# Single snapshot
.\.venv\Scripts\python.exe scripts\ctl.py

# Refresh every 5 seconds
.\.venv\Scripts\python.exe scripts\ctl.py --watch 5 --limit 10
```

```bash
# macOS / Linux
.venv/bin/python scripts/ctl.py --watch 5 --limit 10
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
| `--sandbox` / `--no-sandbox` | `AGY_SANDBOX` | auto (on if `WORKSPACE_ROOT` is set) | Run `agy` with `--sandbox`. |
| `--workspace-root` | `WORKSPACE_ROOT` | unrestricted | Lock every task `workdir` inside this directory (blocks traversal, symlink escapes, and unsafe roots) and auto-enable `--sandbox`. |
| `--strict-sandbox` / `--no-strict-sandbox` | `WORKSPACE_STRICT_SANDBOX` | on (`1`) | Fail closed if running as Admin/root, without `--sandbox`, with `--skip-permissions`, or if `WORKSPACE_ROOT` overlaps `mcp-gateway`/`.env`/`queue.db`. |
| `--require-os-user` | `WORKER_REQUIRED_USER` | any | Refuse to start `worker.py` unless running as this OS account (e.g. `agy-worker`). |
| `--check-security` | — | off | Print runtime sandbox checks (never prints secrets) and exit `0`/`1`. |
| `--output-mode` | `OUTPUT_MODE` | `terse` | Default response verbosity (`terse` replies in max 5–6 lines, writes coding/project details into `README.md`, and for informational/Q&A/web-search/shopping tasks answers inline without creating or modifying files or `README.md`, emits no `file:///` links, includes only exact URLs retrieved from tool/search output, and checks current prices/taxes/VAT; `verbose` sends the raw prompt). |
| `--channel-memory-max-chars` | `CHANNEL_MEMORY_MAX_CHARS` | `2000` | Maximum characters of per-channel `[Memory]` injected into prompts and saved by `/compact`. |
| `--skills-dir` | `SKILLS_DIR` | `<gateway_dir>/skills` | Directory containing safe Markdown skill files (`<name>.md`) loaded for configured channels (defaults to the `skills/` folder inside the `mcp-gateway` installation directory). |
| `--guardrails` / `--no-guardrails` | `GUARDRAILS_PROMPT_CHECK` | on (`1`) | Enable layered prompt risk classification (`allow`, `ask` for risk 8–9/10 requiring Discord approval, `block` for risk 10/10). |
| `--approval-ttl-seconds` | `APPROVAL_TTL_SECONDS` | `600` | Seconds before pending human-in-the-loop approvals expire and fail closed (`cancelled`). |
| `--skip-permissions` | `AGY_SKIP_PERMISSIONS` | off (`1` enables) | Pass `--dangerously-skip-permissions` to `agy`. |
| `--use-shared-server` | `AGY_USE_SHARED_SERVER` | off (`1` enables) | Attach to the shared `agy` server instead of passing `--no-server`. |
| `--recover-running` | `WORKER_RECOVER_RUNNING` | off (`1` enables) | Reset any tasks stuck in `running` back to `pending` on startup. |
| `--lane` | `WORKER_LANE` | `all` | Queue lane to consume (`all`, `fast` for `simple`/`medium`/compact, or `heavy` for `hard`/`orchestrator`). |
| `--concurrency` | `WORKER_CONCURRENCY` | `1` | Maximum number of concurrent tasks executed in parallel by this worker process. |
| `--heartbeat-interval` | `WORKER_HEARTBEAT_INTERVAL` | `15.0` | Seconds between task `heartbeat_at` updates while a task is running. |
| `--recover-stale-after` | `WORKER_RECOVER_STALE_AFTER` | `0` | Atomically requeue stale `running` tasks (or finalize stale `cancelling` tasks) whose heartbeat is older than N seconds (`0` disables). |
| `--smart-router` / `--no-smart-router` | `WORKER_SMART_ROUTER` | on (`1`) | Auto-select the cheapest capable model when no explicit model is specified. |
| `--router-llm-fallback` | `ROUTER_LLM_FALLBACK` | off (`1` enables) | Allow an optional Stage-2 LLM tie-breaker when heuristic confidence is low. |
| `--once` | — | off | Process at most one pending task and exit. |
| — | `ROUTER_MODEL_SIMPLE` / `_MEDIUM` / `_HARD` / `_ORCHESTRATOR` | tier defaults | Override the model ID assigned to each router tier. |
| — | `ROUTER_CLASSIFIER_MODEL` / `ROUTER_CLASSIFIER_TIMEOUT` | `gemini-4-hydrogen-low` / `20` | Model and timeout (seconds) for the optional Stage-2 classifier. |
| — | `QUEUE_DB_PATH` | `./queue.db` | Override the SQLite database file path (shared by all components). |

See `.env.example` for all `DISCORD_*` variables.

## Security, Sandbox & Guardrails (Defense in Depth)

Do **not** rely on regex prompt filtering alone — an LLM can bypass text blocklists using obfuscated scripts, indirect prompt injection, or environment variables. `mcp-gateway` enforces **four layered defenses** so the boundary cannot be silently bypassed:

1. **Layer 1 — Prompt guardrails & Human-in-the-Loop Approvals (v0.7):** `guardrails.classify_prompt_risk()` classifies prompts into `allow` (risk `1`), `ask` (risk `8–9/10`), or `block` (risk `10/10`, unapprovable).
    - **`block` (never approvable):** destructive/credential-tampering actions (`rm -rf /`, `System32`, `format C:`, `reg delete`, `icacls`, `Invoke-WebRequest`/`iex`, `curl | bash`, `powershell -EncodedCommand`, `.env` / `id_rsa`, `..\..\`).
    - **`ask` (requires Discord `✅`/`❌` approval, 0 `agy` tokens spent while waiting):** package installs (`pip install`, `npm install`, `winget`, `apt`), recursive deletes inside `WORKSPACE_ROOT`, `git push --force` / `git reset --hard`, and explicit outside-`workdir` paths.
    - Only users in `DISCORD_ALLOWED_USER_IDS` can approve (`✅`) or deny (`❌`), and only in the task's originating channel. Unapproved requests expire after `APPROVAL_TTL_SECONDS` (default `600s`) and **fail closed** to `cancelled`.
2. **Layer 2 — Strict `WORKSPACE_ROOT` containment + `agy --sandbox`:**
    - Rejects unsafe roots: drive/filesystem roots, the user home directory, the `mcp-gateway` repo folder (or its parent/children), and any folder containing `queue.db`.
    - Every task `workdir` is validated via `Path.resolve().is_relative_to(WORKSPACE_ROOT.resolve())` (blocks `..` traversal and symlink escapes).
    - With `WORKSPACE_STRICT_SANDBOX=1` (default), `worker.py` **refuses to start** if running as Administrator/root, if `--no-sandbox` is passed, or if `--skip-permissions` is enabled.
3. **Layer 3 — Subprocess secret isolation & output redaction:**
    - Both `worker.py` and `router.py` strip `DISCORD_*`, `QUEUE_DB_PATH`, `WORKER_*`, `ROUTER_*`, `GUARDRAILS_*`, and `WORKSPACE_STRICT_*` from the environment passed to `agy` child processes.
    - Outputs and errors returned by `agy` are scrubbed with `guardrails.redact_secrets()` (masks `DISCORD_BOT_TOKEN`, GitHub/Google/`sk-` API tokens, and private key blocks).
4. **Layer 4 — Real OS-level isolation (unbypassable kernel boundary):**
    - On Windows, run the helper script from an Administrator PowerShell prompt to create a dedicated **non-admin** local user (`agy-worker`) granted Modify access **only** on `WORKSPACE_ROOT` and explicitly denied read access on `.env`:

    ```powershell
    .\scripts\setup_sandbox_user.ps1 -WorkspaceRoot "D:\agent-workspace"
    ```

    - Add `WORKER_REQUIRED_USER=agy-worker` to `.env` so `worker.py` refuses to run under your main account, and verify with:

    ```powershell
    .\.venv\Scripts\python.exe worker.py --check-security
    ```

    - For the strongest possible isolation on any OS, run `worker.py` + `agy` inside a container or VM with only `WORKSPACE_ROOT` mounted.

> **Security Notes (Read Before Unattended Use):**
> - **`AGY_MODE=auto` & `--skip-permissions`:** `AGY_MODE=auto` lets `agy` execute tool actions automatically inside its allowed scope, and `--skip-permissions` (`--dangerously-skip-permissions`) disables interactive confirmations (rejected automatically when `WORKSPACE_STRICT_SANDBOX=1`). Never enable `--skip-permissions` on an unrestricted host or without OS-level isolation.
> - **Main account vs. `agy-worker` isolation:** Running `scripts/start.ps1` under your main Windows account is convenient but grants `agy` (minus `--sandbox` restrictions) the same OS permissions as your account. For sensitive machines, run the worker under the dedicated non-admin `agy-worker` user created by `scripts/setup_sandbox_user.ps1`.
> - **Concurrent `heavy` edit caution:** Keep `-HeavyConcurrency 1` (the default) when working on a single repository. Running two `heavy` tasks that edit the same repo simultaneously can cause conflicting writes or corrupted git working state.

## Troubleshooting

- **Slash commands don't appear in Discord**: Make sure you invited the bot with **both** `bot` and `applications.commands` scopes, set `DISCORD_GUILD_ID` to your Server ID for instant sync, restart `discord_bot.py`, and press `Ctrl+R` in Discord.
- **`PrivilegedIntentsRequired` error on startup**: Enable **Message Content Intent** under *Bot → Privileged Gateway Intents* in the Discord Developer Portal, or set `DISCORD_MESSAGE_CONTENT_INTENT=0` in `.env` for slash-commands-only mode.
- **Tasks stay stuck in `pending`**: Ensure `worker.py` is running in a second terminal and pointing to the same `QUEUE_DB_PATH` as `discord_bot.py`.
- **`agy` binary not found**: Confirm `agy` is installed and authenticated (`agy login`), or set `AGY_BIN` / `--agy-bin` to the full path of `agy` / `agy.exe`.

## MCP Tools Reference

| Tool | Parameters | Description |
| :--- | :--- | :--- |
| `enqueue_task` | `prompt: str`, `workdir: str = ""`, `model: str = ""`, `effort: str = ""`, `conversation_id: str = ""`, `output_mode: str = ""`, `lane: str = ""` | Adds a task to the queue with status `pending` (`source="mcp"`, optional `output_mode` `'terse'`/`'verbose'`, optional `lane` `'fast'`/`'heavy'` auto-inferred if blank) and returns `{"task_id", "status", "lane"}`. |
| `get_task_status` | `task_id: int` | Returns the full task record (`id`, `prompt`, `workdir`, `status`, `result`, `error`, `model`, `effort`, `conversation_id`, `tokens_used`, `source`, `lane`, `worker_id`, `heartbeat_at`, timestamps) or an error if not found (excludes private `compact` tasks). |
| `list_tasks` | `limit: int = 20`, `status: str = ""`, `lane: str = ""` | Lists the most recent tasks, optionally filtered by status and/or lane (`all`, `fast`, `heavy`; excludes private `compact` tasks). |
| `cancel_task` | `task_id: int` | Cancels `pending` or `awaiting_approval` tasks (denying pending approvals atomically), or marks `running` tasks as `cancelling` so the owning worker terminates `agy`. |
| `claim_next_task` | — | Atomically claims the oldest `pending` task and marks it `running` (or returns `{"status": "empty"}`). |
| `finish_task` | `task_id: int`, `status: str`, `result: str = ""`, `error: str = ""` | Marks a task as `done` or `failed` and stores its `result` or `error`. |

## Benchmarks (Offline Simulation)

> **Methodology, Assumptions & Limitations (Read First):**
> - **100% offline, deterministic simulation:** Every number below comes from `scripts/benchmark.py` running against an isolated temporary SQLite database — **not** live LLM API calls or real billing logs. It never touches your real `queue.db` or `.env`.
> - **Real production code paths:** Exercises `router.route_task`, `worker.build_channel_context_prompt`, `worker.apply_output_mode`, `discord_bot.build_compact_prompt`, and `queue_db` WAL compaction.
> - **Model assumptions:**
>   - Token approximation: `~4 chars/token` (stdlib-only, no external tokenizer dependency).
>   - Synthetic response lengths: `1,800 chars` (`verbose` baseline) vs. `420 chars` (`terse` mode).
>   - Illustrative relative tier cost multipliers (not official provider pricing): `simple = 1x`, `medium = 3x`, `hard = 8x`, `orchestrator = 12x`.
>   - Realistic daily dev mix projection (per 100 tasks): `50% simple / 30% medium / 15% hard / 5% orchestrator`.
> - **Explicit limitations:**
>   - **Recall check caveat:** Benchmark 4 uses a deterministic pin-facts summary generator to verify `queue_db` versioning (`memory_version`), `build_compact_prompt`, and `CHANNEL_MEMORY_MAX_CHARS` truncation — it validates **pipeline integrity**, **not** live LLM summarization quality.
>   - **Always-Medium caveat:** On the heavy balanced 24-prompt suite, routed weighted cost is higher than Always-Medium (`-150.3%` savings) because `hard` and `orchestrator` tasks are intentionally routed to `8x`/`12x` models rather than undershooting them on a `3x` model.
>   - Real-world savings depend on actual prompt/response sizes, compaction cadence, and provider pricing.

Default run (`--turns 20 --compact-every 5 --memory-max-chars 2000`):

### 1. Compactor (v0.6 Rolling Memory vs. Full History Replay)

| Metric | Value | Notes |
| :--- | :--- | :--- |
| Workload | `20` turns, compact every `5` | `3` `/compact` runs, `2,000`-char memory cap |
| Baseline input tokens | `89,636` | Full raw history replayed every turn |
| Compacted turn input tokens | `4,265` | Per-turn prompt + bounded `[Memory]` & `[Skills]` |
| Compaction overhead tokens | `2,495` | `2,070` input + `425` output across `3` runs |
| Compacted total tokens | `6,760` | Turn inputs + compaction overhead combined |
| **Net tokens saved** | **`82,876` (`92.5%` / `92.46%`)** | After paying all `/compact` overhead |
| Peak turn input tokens | `8,949 → 263` | **`-97.1%`** (`-97.06%`) peak reduction |
| Breakeven turn | `Turn 5` | First turn where cumulative compacted < baseline |
| Character compression | `37,612 → 592 chars` | **`63.53x`** raw history compression |

### 2. Smart Model Router (v0.3 Heuristic, 0 Routing Tokens)

- **Suite:** `24` bilingual (EN/RO) prompts — **Accuracy:** **`24/24` (`100.0%`)**, misclassifications: `0`
- **Overhead:** **`0` routing tokens spent** — **Latency:** `~1.4 ms` total (`~0.06 ms/prompt`) *(measured: `1.412 ms` / `0.0588 ms/prompt` text; `1.398 ms` / `0.0582 ms/prompt` JSON)*
- **Tier distribution:** `simple: 8`, `medium: 6`, `hard: 6`, `orchestrator: 4` (raw workload: `8,642` tokens)

| Comparison | Routed Weighted Tokens | Baseline Weighted Tokens | Estimated Savings |
| :--- | :--- | :--- | :--- |
| Balanced 24-prompt suite vs. **Always-Medium (`3x`)** | `64,884.0` | `25,926.0` | **`-150.3%`** (`-150.27%`) — *intentional upgrade for `hard`/`orchestrator` prompts* |
| Balanced 24-prompt suite vs. **Always-Hard (`8x`)** | `64,884.0` | `69,136.0` | **`+6.2%`** (`6.15%`) saved |
| Balanced 24-prompt suite vs. **Always-Orchestrator (`12x`)** | `64,884.0` | `103,704.0` | **`+37.4%`** (`37.43%`) saved |
| Realistic dev mix (`50/30/15/5`, per 100 tasks) vs. **Always-Hard (`8x`)** | `138,386.2` | `207,890.0` | **`+33.4%`** (`33.43%`) saved |
| Realistic dev mix (`50/30/15/5`, per 100 tasks) vs. **Always-Orchestrator (`12x`)** | `138,386.2` | `311,835.0` | **`+55.6%`** (`55.62%`) saved |

### 3. Combined Stack (Compactor + Smart Router + `terse` Mode vs. Unoptimized Always-Hard)

- **Workload:** `20` interleaved turns (`simple: 6`, `medium: 5`, `hard: 5`, `orchestrator: 4`), including `3` `/compact` runs executed on the `simple` tier (`2,495` raw & weighted tokens included in the totals below).

| Metric | Unoptimized Baseline | Full `mcp-gateway` Stack | Estimated Savings |
| :--- | :--- | :--- | :--- |
| **Raw tokens** | `98,636` | `12,208` | **`86,428` saved (`87.6%` / `87.62%`)** |
| **Cost-weighted tokens** | `789,088.0` | `56,089.0` | **`732,999.0` saved (`92.9%` / `92.89%`)** |

### 4. Multi-Compaction Pipeline Recall Check (3 Sequential Passes)

`8` seeded concrete facts (file paths, env constraints, architectural decisions, and error codes) interleaved with routine filler tasks across `3` sequential `/compact` passes.

| Pass | `memory_version` | Memory Size | Facts Retained | Missing Facts |
| :--- | :--- | :--- | :--- | :--- |
| Pass 1 | `1` | `375 / 2,000 chars` | `8/8` (`100.0%`) | `none` |
| Pass 2 | `2` | `375 / 2,000 chars` | `8/8` (`100.0%`) | `none` |
| Pass 3 | `3` | `376 / 2,000 chars` | `8/8` (`100.0%`) | `none` |

*Note: This check validates deterministic pipeline preservation (`memory_version` revisioning, `build_compact_prompt` assembly, and `CHANNEL_MEMORY_MAX_CHARS` truncation) — it does **not** measure live LLM summarization recall.*

Reproduce locally (or pass `--json` for machine-readable output):

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python.exe scripts\benchmark.py
.\.venv\Scripts\python.exe scripts\benchmark.py --turns 30 --compact-every 5 --memory-max-chars 2000 --json
```

```bash
# macOS / Linux
.venv/bin/python scripts/benchmark.py
.venv/bin/python scripts/benchmark.py --turns 30 --compact-every 5 --memory-max-chars 2000 --json
```

## Running Tests

All tests use Python's stdlib `unittest` with temporary SQLite databases and mocks (100% offline — they never touch `queue.db` or require network access).

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

```bash
# macOS / Linux
.venv/bin/python -m unittest discover -s tests -v
```

## Project Structure

- `mcp_gateway.py` — MCP server exposing the task queue tools.
- `queue_db.py` — SQLite WAL persistence layer, auto-migration, and transactional helpers.
- `guardrails.py` — Defense-in-depth `WORKSPACE_ROOT` containment (traversal/symlink safe) and first-layer prompt guardrails.
- `router.py` — Smart Model Router (zero-token heuristic tiers, short aliases, optional LLM tie-breaker, CLI dry-run).
- `worker.py` — Background worker that polls `queue.db`, routes tasks, and executes them via `agy`.
- `discord_bot.py` — Optional Discord bot frontend for submitting and tracking tasks remotely (including `/channel setup`, `/channel info`, and `/compact`).
- `skills/` — Safe Markdown skill files injected into configured channels (includes `skills/concise.md`).
- `scripts/benchmark.py` — Offline benchmark measuring compactor, smart router, combined token savings, and 3-pass recall (`python scripts/benchmark.py`).
- `scripts/ctl.py` — Read-only queue status viewer (`--watch`, `--limit`, `--db`).
- `scripts/start.ps1` — Unattended Windows launcher (`wt.exe` 3-pane layout with auto-restart loops and preflight checks).
- `scripts/install_shortcut.ps1` — Idempotent Desktop shortcut creator (`mcp-gateway.lnk`).
- `scripts/setup_sandbox_user.ps1` — Windows helper creating a dedicated non-admin `agy-worker` account.
- `tests/` — Offline `unittest` test suite covering all modules.
- `AGENTS.md` — TDD workflow, sandbox, security, and contribution rules for AI agents.
- `LICENSE` — MIT License.
- `.env.example` — Template for environment configuration.
- `requirements.txt` — Python dependencies (`mcp[cli]>=1.0.0`, `discord.py>=2.4.0`, `python-dotenv>=1.0.0`).

## Roadmap

- [x] **v0.3** — Automatic smart model/orchestrator router (`model="auto"`, 0-token EN/RO heuristics).
- [x] **v0.4** — Defense-in-depth `WORKSPACE_ROOT` sandbox, `BoundDir`, secret redaction, and `agy-worker` helper.
- [x] **v0.5** — `terse`/`verbose` output modes, `/project create`, and safe Discord inbox attachments.
- [x] **v0.6** — Per-channel Markdown skills, rolling memory summaries, and `/compact`.
- [x] **v0.7** — Human-in-the-loop Discord `✅`/`❌` approvals for risk 8–9/10 actions (fail-closed TTLs).
- [x] **v0.8** — Bounded multi-worker concurrency with `fast`/`heavy` lanes, heartbeats, worker fencing, `context_hash` approval binding, and MCP `cancel_task` parity.
- [x] **v1.0** — MIT License, 24/24 router benchmark + 3-pass recall check, `scripts/start.ps1` unattended launcher, `scripts/install_shortcut.ps1`, and `scripts/ctl.py` read-only status CLI.
- [x] Record `assets/demo.gif` (~10–15s walkthrough) and enable it under **Demo**.
- [ ] *(Optional v1.1)* System tray controller / web status dashboard.
