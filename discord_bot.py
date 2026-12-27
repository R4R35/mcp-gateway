import argparse
import asyncio
import io
import os
import re
import sys
import time
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from dotenv import load_dotenv

import guardrails
import queue_db
import router

MAX_DISCORD_CHUNK = 1900
MAX_INLINE_RESULT = 6000

STATUS_EMOJI: dict[str, str] = {
    "pending": "⏳",
    "running": "⚙️",
    "awaiting_approval": "🔐",
    "cancelling": "🛑",
    "done": "✅",
    "failed": "❌",
    "cancelled": "🚫",
}

AUTO_STOP_EMOJI = "🛑"
AUTO_RETRY_EMOJI = "🔄"
AUTO_APPROVE_EMOJI = "✅"
AUTO_DENY_EMOJI = "❌"
STOP_EMOJIS = frozenset({"🛑", "⛔"})
RETRY_EMOJIS = frozenset({"🔄"})
APPROVE_EMOJIS = frozenset({"✅"})
DENY_EMOJIS = frozenset({"❌"})

CURATED_MODELS: tuple[tuple[str, str], ...] = (
    ("auto", "Smart Router — auto-pick cheapest capable model"),
    ("gemini-4-hydrogen-low", "Fast & cheap (simple tasks)"),
    ("gemini-4-hydrogen-medium", "Balanced speed & quality"),
    ("gemini-4-carbon-medium", "Stronger coding & reasoning"),
    ("gemini-4-neon-high", "Deep reasoning (hard tasks)"),
    ("gemini-pro-orchestrator", "Orchestrator (Carbon planner)"),
    ("gemini-pro-orchestrator-neon", "Orchestrator (Neon planner)"),
)

_CONV_ID_RE = re.compile(r"conv:\s*`([^`\s]+)`")
_TASK_ID_RE = re.compile(r"\*\*Task #(\d+)\*\*")
_FENCE_RE = re.compile(r"^```([a-zA-Z0-9_+-]*)")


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
    print(f"[{ts}] [discord] {message}", flush=True)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_id_set(raw: str | None) -> frozenset[int]:
    if not raw or not raw.strip():
        return frozenset()
    ids: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            ids.add(int(token))
        except ValueError as exc:
            raise ValueError(f"Invalid numeric Discord ID: {token!r}") from exc
    return frozenset(ids)


def parse_allowed_workdirs(raw: str | None) -> tuple[Path, ...]:
    if not raw or not raw.strip():
        return ()
    # Support both os.pathsep (';' on Windows, ':' on POSIX) and commas.
    # Avoid splitting Windows drive prefixes like 'C:\' when pathsep is ';'.
    if os.pathsep in raw:
        parts = raw.split(os.pathsep)
    elif os.name != "nt" and ":" in raw and "," not in raw:
        parts = raw.split(":")
    else:
        parts = raw.split(",")

    roots: list[Path] = []
    for part in parts:
        cleaned = part.strip()
        if cleaned:
            roots.append(Path(cleaned).expanduser().resolve())
    return tuple(roots)


def validate_workdir(
    workdir: str | None,
    default_workdir: str | None,
    allowed_roots: tuple[Path, ...],
    *,
    workspace_root: Path | None = None,
) -> tuple[str | None, str | None]:
    return guardrails.resolve_task_workdir(
        workdir,
        workspace_root=workspace_root,
        default_workdir=default_workdir,
        allowed_roots=allowed_roots,
    )


def _update_fence_state(text: str, active_lang: str | None) -> str | None:
    lang = active_lang
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```"):
            if lang is None:
                match = _FENCE_RE.match(stripped)
                lang = match.group(1) if match else ""
            else:
                lang = None
    return lang


def _find_split_index(remaining: str, limit: int) -> int:
    if len(remaining) <= limit:
        return len(remaining)
    for sep in ("\n\n", "\n", " "):
        idx = remaining.rfind(sep, 1, limit + 1)
        if idx > 0:
            return idx + len(sep)
    return limit


def split_discord_message(text: str, max_len: int = MAX_DISCORD_CHUNK) -> list[str]:
    if not text:
        return [""]
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    open_lang: str | None = None

    while remaining:
        prefix = f"```{open_lang}\n" if open_lang is not None else ""
        # Reserve space for a possible closing fence.
        effective_limit = max(16, max_len - len(prefix) - 4)

        if len(remaining) <= effective_limit:
            piece = remaining
            remaining = ""
        else:
            split_at = _find_split_index(remaining, effective_limit)
            piece = remaining[:split_at]
            remaining = remaining[split_at:]

        new_open_lang = _update_fence_state(piece, open_lang)
        chunk = prefix + piece
        if new_open_lang is not None and remaining:
            if not chunk.endswith("\n"):
                chunk += "\n"
            chunk += "```"
        chunks.append(chunk)
        open_lang = new_open_lang

    return chunks


def extract_conversation_id_from_message(content: str) -> str | None:
    if not content:
        return None
    match = _CONV_ID_RE.search(content)
    return match.group(1) if match else None


def extract_task_id_from_message(content: str) -> int | None:
    if not content:
        return None
    match = _TASK_ID_RE.search(content)
    return int(match.group(1)) if match else None


def classify_reaction_action(emoji: str) -> str | None:
    if emoji in STOP_EMOJIS:
        return "stop"
    if emoji in RETRY_EMOJIS:
        return "retry"
    if emoji in APPROVE_EMOJIS:
        return "approve"
    if emoji in DENY_EMOJIS:
        return "deny"
    return None


def format_approval_message(task: dict, approval: dict | None) -> str:
    header = format_task_header(task)
    if not approval:
        return f"{header}\n\nApproval required. React {AUTO_APPROVE_EMOJI} to approve or {AUTO_DENY_EMOJI} to deny."
    active_secrets = tuple(
        s for s in ((os.environ.get("DISCORD_BOT_TOKEN") or "").strip(),) if s
    )
    risk = approval.get("risk_score", "?")
    reason = guardrails.redact_secrets(
        str(approval.get("reason") or "High-impact action"),
        extra_secrets=active_secrets,
    )
    action = guardrails.redact_secrets(
        _preview(str(approval.get("requested_action") or ""), 300),
        extra_secrets=active_secrets,
    )
    expires_at = str(approval.get("expires_at") or "unknown")
    return (
        f"{header}\n"
        f"**Approval required** — Risk: **{risk}/10**\n"
        f"• **Reason:** {reason}\n"
        f"• **Action:** `{action}`\n"
        f"• **Expires:** `{expires_at}`\n"
        f"React {AUTO_APPROVE_EMOJI} to approve or {AUTO_DENY_EMOJI} to deny."
    )


def format_task_header(task: dict) -> str:
    task_id = task["id"]
    status = str(task.get("status") or "unknown")
    emoji = STATUS_EMOJI.get(status, "•")
    parts = [f"{emoji} **Task #{task_id}** (`{status}`)"]

    display_model = task.get("routed_model") or task.get("model")
    if display_model:
        route_reason = str(task.get("route_reason") or "")
        if route_reason.startswith("auto:"):
            route_tag = route_reason.split(" ", 1)[0]
            parts.append(f"model: `{display_model}` (`{route_tag}`)")
        else:
            parts.append(f"model: `{display_model}`")
    if task.get("effort"):
        parts.append(f"effort: `{task['effort']}`")
    if task.get("tokens_used") is not None:
        parts.append(f"tokens: `{task['tokens_used']}`")
    if task.get("conversation_id"):
        parts.append(f"conv: `{task['conversation_id']}`")

    return " · ".join(parts)


@dataclass(frozen=True)
class BotConfig:
    token: str
    allowed_user_ids: frozenset[int]
    allowed_channel_ids: frozenset[int] = frozenset()
    listen_channel_ids: frozenset[int] = frozenset()
    guild_id: int | None = None
    default_workdir: str | None = None
    allowed_workdirs: tuple[Path, ...] = ()
    poll_interval: float = 1.5
    wait_timeout: int = 600
    enable_reply_followups: bool = True
    message_content_intent: bool = True
    workspace_root: Path | None = None
    guardrails_enabled: bool = True
    extra_deny_patterns: tuple[str, ...] = ()
    max_attachment_mb: float = 10.0
    channel_memory_max_chars: int = queue_db.DEFAULT_CHANNEL_MEMORY_MAX_CHARS
    skills_dir: Path | None = None

    @property
    def max_attachment_bytes(self) -> int:
        return int(self.max_attachment_mb * 1024 * 1024)

    @classmethod
    def from_env(cls, *, require_token: bool = True) -> "BotConfig":
        token = (os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
        if require_token and not token:
            raise ValueError("DISCORD_BOT_TOKEN is required.")

        allowed_user_ids = parse_id_set(os.environ.get("DISCORD_ALLOWED_USER_IDS"))
        if not allowed_user_ids:
            raise ValueError(
                "DISCORD_ALLOWED_USER_IDS is required (fail-closed). "
                "Set one or more comma-separated Discord user IDs."
            )

        allowed_channel_ids = parse_id_set(os.environ.get("DISCORD_ALLOWED_CHANNEL_IDS"))
        listen_channel_ids = parse_id_set(os.environ.get("DISCORD_LISTEN_CHANNELS"))

        guild_raw = (os.environ.get("DISCORD_GUILD_ID") or "").strip()
        guild_id = int(guild_raw) if guild_raw else None

        default_workdir = (os.environ.get("DISCORD_DEFAULT_WORKDIR") or "").strip() or None
        allowed_workdirs = parse_allowed_workdirs(os.environ.get("DISCORD_ALLOWED_WORKDIRS"))

        poll_interval = max(
            0.5,
            float((os.environ.get("DISCORD_POLL_INTERVAL") or "1.5").strip()),
        )
        wait_timeout = max(
            10,
            int((os.environ.get("DISCORD_TASK_WAIT_TIMEOUT") or "600").strip()),
        )
        max_attachment_mb = max(
            0.1,
            float((os.environ.get("DISCORD_MAX_ATTACHMENT_MB") or "10").strip()),
        )
        channel_memory_max_chars = max(
            0,
            int((os.environ.get("CHANNEL_MEMORY_MAX_CHARS") or str(queue_db.DEFAULT_CHANNEL_MEMORY_MAX_CHARS)).strip()),
        )
        skills_dir_raw = (os.environ.get("SKILLS_DIR") or "").strip()
        skills_dir = Path(skills_dir_raw) if skills_dir_raw else None
        enable_reply_followups = _env_flag("DISCORD_ENABLE_REPLY_FOLLOWUPS", default=True)
        default_intent = bool(listen_channel_ids) or enable_reply_followups
        message_content_intent = _env_flag(
            "DISCORD_MESSAGE_CONTENT_INTENT",
            default=default_intent,
        )
        guardrail_cfg = guardrails.GuardrailConfig.from_env()

        return cls(
            token=token,
            allowed_user_ids=allowed_user_ids,
            allowed_channel_ids=allowed_channel_ids,
            listen_channel_ids=listen_channel_ids,
            guild_id=guild_id,
            default_workdir=default_workdir,
            allowed_workdirs=allowed_workdirs,
            poll_interval=poll_interval,
            wait_timeout=wait_timeout,
            enable_reply_followups=enable_reply_followups,
            message_content_intent=message_content_intent,
            workspace_root=guardrail_cfg.workspace_root,
            guardrails_enabled=guardrail_cfg.prompt_guard_enabled,
            extra_deny_patterns=guardrail_cfg.extra_deny_patterns,
            max_attachment_mb=max_attachment_mb,
            channel_memory_max_chars=channel_memory_max_chars,
            skills_dir=skills_dir,
        )


def _sanitize_compact_field(
    raw: str,
    limit: int,
    *,
    guardrails_enabled: bool,
    extra_deny_patterns: tuple[str, ...],
) -> str:
    # Redact secrets on the FULL text BEFORE truncating to a preview.
    active_secrets = tuple(
        s for s in ((os.environ.get("DISCORD_BOT_TOKEN") or "").strip(),) if s
    )
    redacted = guardrails.redact_secrets(raw, extra_secrets=active_secrets)
    if guardrails_enabled:
        verdict = guardrails.check_prompt_guardrails(
            redacted,
            enabled=True,
            extra_deny_patterns=extra_deny_patterns,
        )
        if not verdict.allowed:
            return "[omitted by prompt guardrails]"
    return _preview(redacted, limit)


def build_compact_prompt(
    channel: dict,
    tasks: Sequence[dict],
    *,
    max_chars: int = queue_db.DEFAULT_CHANNEL_MEMORY_MAX_CHARS,
    guardrails_enabled: bool = True,
    extra_deny_patterns: tuple[str, ...] = (),
) -> str:
    """Build a bounded summarization prompt for the simple-tier /compact task."""
    parts = [
        f"Produce a concise, durable rolling memory summary for channel "
        f"'{channel.get('name') or channel.get('channel_id')}'.",
        f"Keep the summary strictly under {max_chars} characters. "
        "Include key decisions, architecture facts, completed milestones, and open next steps. "
        "Output ONLY the plain summary text (no preamble or code fence wrapper).",
    ]
    active_secrets = tuple(
        s for s in ((os.environ.get("DISCORD_BOT_TOKEN") or "").strip(),) if s
    )
    existing_memory = guardrails.redact_secrets(
        str(channel.get("memory_summary") or "").strip(),
        extra_secrets=active_secrets,
    )
    if existing_memory:
        if guardrails_enabled:
            mem_verdict = guardrails.check_prompt_guardrails(
                existing_memory,
                enabled=True,
                extra_deny_patterns=extra_deny_patterns,
            )
            if not mem_verdict.allowed:
                existing_memory = "[omitted by prompt guardrails]"
        parts.append(f"\n[Existing Memory]\n{queue_db.truncate_memory(existing_memory, max_chars)}")

    lines: list[str] = []
    for task in tasks:
        t_prompt = _sanitize_compact_field(
            str(task.get("prompt") or ""),
            240,
            guardrails_enabled=guardrails_enabled,
            extra_deny_patterns=extra_deny_patterns,
        )
        t_result = _sanitize_compact_field(
            str(task.get("result") or ""),
            320,
            guardrails_enabled=guardrails_enabled,
            extra_deny_patterns=extra_deny_patterns,
        )
        lines.append(f"- Task #{task['id']}: Prompt: {t_prompt} | Outcome: {t_result}")
    if lines:
        parts.append("\n[Recent Completed Tasks]\n" + "\n".join(lines))

    return "\n".join(parts)


def _write_unique_inbox_file(
    bound_inbox: guardrails.BoundDir,
    filename: str,
    data: bytes,
) -> str:
    stem = Path(filename).stem or "attachment"
    suffix = Path(filename).suffix
    counter = 0
    while True:
        candidate_name = filename if counter == 0 else f"{stem}_{counter}{suffix}"
        try:
            fh = bound_inbox.open_exclusive_binary(candidate_name)
        except FileExistsError:
            counter += 1
            continue
        try:
            try:
                fh.write(data)
            finally:
                fh.close()
        except BaseException:
            try:
                bound_inbox.unlink_file(candidate_name)
            except OSError:
                pass
            raise
        return candidate_name


async def save_attachments_to_inbox(
    attachments: Sequence[Any],
    workdir: str | None,
    *,
    max_bytes: int,
    workspace_root: Path | None = None,
) -> tuple[list[str], str | None]:
    if not attachments:
        return [], None

    if not (workdir or "").strip():
        return [], "Working directory is required to store attachments."

    resolved_wd, err = guardrails.resolve_task_workdir(
        workdir,
        workspace_root=workspace_root,
    )
    if err or not resolved_wd:
        return [], err or "Working directory is required to store attachments."

    wd_path = Path(resolved_wd)
    boundary = workspace_root.resolve() if workspace_root is not None else wd_path
    created_names: list[str] = []
    rel_paths: list[str] = []
    max_mb = max_bytes / (1024 * 1024)

    try:
        with guardrails.BoundDir.open(wd_path, boundary=boundary) as bound_wd:
            with bound_wd.ensure_subdir("inbox") as bound_inbox:
                def _cleanup_created() -> None:
                    for name in created_names:
                        try:
                            bound_inbox.unlink_file(name)
                        except OSError:
                            pass

                for att in attachments:
                    raw_name = str(getattr(att, "filename", "attachment"))
                    safe_name = guardrails.sanitize_filename(raw_name)
                    reported_size = int(getattr(att, "size", 0) or 0)
                    if reported_size > max_bytes:
                        _cleanup_created()
                        return [], (
                            f"Attachment '{safe_name}' exceeds DISCORD_MAX_ATTACHMENT_MB "
                            f"({max_mb:.1f} MB limit)."
                        )

                    try:
                        data = await att.read()
                    except Exception as exc:
                        _cleanup_created()
                        return [], f"Failed to download attachment '{safe_name}': {exc}"

                    if len(data) > max_bytes:
                        _cleanup_created()
                        return [], (
                            f"Attachment '{safe_name}' exceeds DISCORD_MAX_ATTACHMENT_MB "
                            f"({max_mb:.1f} MB limit)."
                        )

                    try:
                        saved_name = _write_unique_inbox_file(bound_inbox, safe_name, data)
                    except OSError as exc:
                        _cleanup_created()
                        return [], f"Failed to save attachment '{safe_name}': {exc}"

                    created_names.append(saved_name)
                    rel_paths.append(f"inbox/{saved_name}")
    except OSError as exc:
        return [], f"Failed to prepare inbox directory: {exc}"

    return rel_paths, None


def append_attachments_to_prompt(prompt: str, rel_paths: Sequence[str]) -> str:
    if not rel_paths:
        return prompt
    listing = "\n".join(f"- {path}" for path in rel_paths)
    base = prompt.strip() or "Inspect and summarize the attached file(s)."
    return f"{base}\n\nAttached file(s) saved in workdir:\n{listing}"


def _channel_matches(channel: discord.abc.Messageable, allowed: frozenset[int]) -> bool:
    channel_id = getattr(channel, "id", None)
    parent_id = getattr(channel, "parent_id", None)
    return (channel_id in allowed) or (parent_id is not None and parent_id in allowed)


def _preview(text: str, limit: int = 80) -> str:
    single = " ".join(text.split())
    if len(single) <= limit:
        return single
    return single[: limit - 3] + "..."


async def _model_autocomplete(
    _interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    needle = current.lower()
    choices = [
        app_commands.Choice(name=f"{model_id} — {desc}", value=model_id)
        for model_id, desc in CURATED_MODELS
        if not needle or needle in model_id.lower() or needle in desc.lower()
    ]
    return choices[:25]


class GatewayBot(discord.Client):
    def __init__(self, config: BotConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = config.message_content_intent
        super().__init__(intents=intents)
        self.config = config
        self.tree = app_commands.CommandTree(self)
        self._watchers: set[asyncio.Task[None]] = set()
        self._watched_task_ids: set[int] = set()
        self._synced = False
        self._register_commands()

    def _is_user_and_channel_allowed(
        self,
        user_id: int,
        channel: discord.abc.Messageable,
    ) -> bool:
        if user_id not in self.config.allowed_user_ids:
            return False
        if self.config.allowed_channel_ids and not _channel_matches(
            channel, self.config.allowed_channel_ids
        ):
            return False
        return True

    def is_authorized(self, interaction: discord.Interaction) -> bool:
        if interaction.user is None or interaction.channel is None:
            return False
        return self._is_user_and_channel_allowed(interaction.user.id, interaction.channel)

    def _track_watcher(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._watchers.add(task)
        task.add_done_callback(self._watchers.discard)

    async def setup_hook(self) -> None:
        if self.config.guild_id is not None:
            guild = discord.Object(id=self.config.guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log(f"Synced {len(synced)} slash command(s) to guild {self.config.guild_id}.")
        else:
            synced = await self.tree.sync()
            log(f"Synced {len(synced)} global slash command(s).")
        self._synced = True

    async def on_ready(self) -> None:
        user_label = f"{self.user} ({self.user.id})" if self.user else "unknown"
        log(
            f"connected as {user_label} | db={queue_db.DB_PATH} | "
            f"allowed_users={len(self.config.allowed_user_ids)} | "
            f"listen_channels={len(self.config.listen_channel_ids)} | "
            f"reply_followups={self.config.enable_reply_followups} | "
            f"message_content_intent={self.config.message_content_intent}"
        )

    async def _safe_add_reaction(self, message: discord.Message, emoji: str) -> None:
        try:
            await message.add_reaction(emoji)
        except (discord.HTTPException, AttributeError):
            pass

    async def _safe_remove_own_reaction(self, message: discord.Message, emoji: str) -> None:
        if self.user is None:
            return
        try:
            await message.remove_reaction(emoji, self.user)
        except (discord.HTTPException, AttributeError):
            pass

    async def _deliver_final_task(
        self,
        status_message: discord.Message,
        channel: discord.abc.Messageable,
        task: dict,
    ) -> None:
        header = format_task_header(task)
        status = task.get("status")

        await self._safe_remove_own_reaction(status_message, AUTO_STOP_EMOJI)
        await self._safe_remove_own_reaction(status_message, AUTO_APPROVE_EMOJI)
        await self._safe_remove_own_reaction(status_message, AUTO_DENY_EMOJI)

        if status == "done":
            body = (task.get("result") or "(empty response)").strip()
        elif status == "failed":
            body = f"```\n{(task.get('error') or 'Unknown error').strip()}\n```"
        else:
            body = ""

        if not body:
            await status_message.edit(content=header)
        elif len(f"{header}\n\n{body}") <= MAX_DISCORD_CHUNK:
            await status_message.edit(content=f"{header}\n\n{body}")
        elif len(body) <= MAX_INLINE_RESULT:
            await status_message.edit(content=header)
            for chunk in split_discord_message(body, MAX_DISCORD_CHUNK):
                await channel.send(chunk)
        else:
            preview = _preview(body, 300)
            filename = f"task_{task['id']}_result.md"
            file_obj = discord.File(io.BytesIO(body.encode("utf-8")), filename=filename)
            await status_message.edit(
                content=f"{header}\n\nResult is {len(body)} chars; attached as `{filename}`.\n> {preview}"
            )
            await channel.send(file=file_obj)

        if status in ("failed", "cancelled"):
            await self._safe_add_reaction(status_message, AUTO_RETRY_EMOJI)

    async def _watch_task(
        self,
        task_id: int,
        status_message: discord.Message,
        channel: discord.abc.Messageable,
    ) -> None:
        started = time.monotonic()
        last_status = "pending"
        self._watched_task_ids.add(task_id)

        try:
            while True:
                task = await asyncio.to_thread(queue_db.get_task, task_id)
                if not task:
                    await status_message.edit(content=f"❌ **Task #{task_id}** not found in queue.")
                    return

                current = str(task.get("status") or "")
                if current in ("done", "failed", "cancelled"):
                    await self._deliver_final_task(status_message, channel, task)
                    return

                if current != last_status:
                    prev_status = last_status
                    last_status = current
                    if current == "awaiting_approval":
                        approval = await asyncio.to_thread(
                            queue_db.get_pending_approval_for_task,
                            task_id,
                        )
                        await status_message.edit(
                            content=format_approval_message(task, approval)
                        )
                        await self._safe_add_reaction(status_message, AUTO_APPROVE_EMOJI)
                        await self._safe_add_reaction(status_message, AUTO_DENY_EMOJI)
                    else:
                        if prev_status == "awaiting_approval":
                            await self._safe_remove_own_reaction(status_message, AUTO_APPROVE_EMOJI)
                            await self._safe_remove_own_reaction(status_message, AUTO_DENY_EMOJI)
                        await status_message.edit(content=format_task_header(task))

                if time.monotonic() - started >= self.config.wait_timeout:
                    await status_message.edit(
                        content=(
                            f"⏱️ **Task #{task_id}** is still `{current}` after "
                            f"{self.config.wait_timeout}s. Check later with `/status {task_id}`."
                        )
                    )
                    return

                await asyncio.sleep(self.config.poll_interval)
        except Exception as exc:
            log(f"watcher error for task #{task_id}: {exc}")
        finally:
            self._watched_task_ids.discard(task_id)

    def _register_commands(self) -> None:
        @self.tree.command(name="ask", description="Enqueue a prompt for the Antigravity worker.")
        @app_commands.describe(
            prompt="Instruction or question to execute.",
            model="Optional agy model ID (leave blank for worker default).",
            effort="Optional reasoning effort override.",
            workdir="Optional working directory path on the worker host.",
            conversation_id="Optional conversation ID to continue.",
            verbose="Return full detailed output instead of terse 5-6 line summary.",
            attachment="Optional file attachment saved into <workdir>/inbox/.",
        )
        @app_commands.autocomplete(model=_model_autocomplete)
        @app_commands.choices(
            effort=[
                app_commands.Choice(name="low", value="low"),
                app_commands.Choice(name="medium", value="medium"),
                app_commands.Choice(name="high", value="high"),
                app_commands.Choice(name="xhigh", value="xhigh"),
            ]
        )
        async def ask_cmd(
            interaction: discord.Interaction,
            prompt: str,
            model: str | None = None,
            effort: app_commands.Choice[str] | None = None,
            workdir: str | None = None,
            conversation_id: str | None = None,
            verbose: bool = False,
            attachment: discord.Attachment | None = None,
        ) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            verdict = guardrails.check_prompt_guardrails(
                prompt,
                enabled=self.config.guardrails_enabled,
                extra_deny_patterns=self.config.extra_deny_patterns,
            )
            if not verdict.allowed:
                await interaction.response.send_message(f"🛡️ {verdict.reason}", ephemeral=True)
                return

            channel_id_str = (
                str(interaction.channel.id)
                if interaction.channel is not None and getattr(interaction.channel, "id", None) is not None
                else None
            )
            channel_cfg = (
                await asyncio.to_thread(queue_db.get_channel, channel_id_str)
                if channel_id_str
                else None
            )
            default_wd = (
                (channel_cfg.get("default_workdir") or self.config.default_workdir)
                if channel_cfg
                else self.config.default_workdir
            )
            resolved_workdir, err = validate_workdir(
                workdir,
                default_wd,
                self.config.allowed_workdirs,
                workspace_root=self.config.workspace_root,
            )
            if err:
                await interaction.response.send_message(f"❌ {err}", ephemeral=True)
                return

            effective_prompt = prompt
            deferred = False
            if attachment is not None:
                await interaction.response.defer()
                deferred = True
                rel_paths, att_err = await save_attachments_to_inbox(
                    [attachment],
                    resolved_workdir,
                    max_bytes=self.config.max_attachment_bytes,
                    workspace_root=self.config.workspace_root,
                )
                if att_err:
                    await interaction.followup.send(f"❌ {att_err}", ephemeral=True)
                    return
                effective_prompt = append_attachments_to_prompt(prompt, rel_paths)

            output_mode = "verbose" if verbose else "terse"
            inferred_lane = router.infer_task_lane(
                effective_prompt,
                workdir=resolved_workdir,
                requested_model=(model or "").strip() or None,
                source="discord",
            )
            task_id = await asyncio.to_thread(
                queue_db.enqueue,
                effective_prompt,
                resolved_workdir,
                model=(model or "").strip() or None,
                effort=effort.value if effort else None,
                conversation_id=(conversation_id or "").strip() or None,
                source="discord",
                output_mode=output_mode,
                channel_id=str(channel_cfg["channel_id"]) if channel_cfg else None,
                lane=inferred_lane,
            )
            log(
                f"enqueued task #{task_id} via /ask by user={interaction.user.id} "
                f"(output_mode={output_mode})"
            )

            task = await asyncio.to_thread(queue_db.get_task, task_id)
            initial = format_task_header(task or {"id": task_id, "status": "pending"})
            if deferred:
                status_msg = await interaction.followup.send(initial, wait=True)
            else:
                await interaction.response.send_message(initial)
                status_msg = await interaction.original_response()
            await self._safe_add_reaction(status_msg, AUTO_STOP_EMOJI)
            assert interaction.channel is not None
            self._track_watcher(self._watch_task(task_id, status_msg, interaction.channel))

        @self.tree.command(name="status", description="Show status and result of a queued task.")
        @app_commands.describe(task_id="Numeric task ID.")
        async def status_cmd(interaction: discord.Interaction, task_id: int) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            task = await asyncio.to_thread(queue_db.get_task, task_id)
            if not task:
                await interaction.response.send_message(
                    f"❌ Task `#{task_id}` not found.", ephemeral=True
                )
                return

            task_channel = str(task.get("channel_id") or "").strip()
            assert interaction.channel is not None
            if task_channel and str(interaction.channel.id) != task_channel:
                await interaction.response.send_message(
                    f"❌ Task `#{task_id}` belongs to a different channel.",
                    ephemeral=True,
                )
                return

            if task.get("status") == "awaiting_approval":
                approval = await asyncio.to_thread(
                    queue_db.get_pending_approval_for_task,
                    task_id,
                )
                await interaction.response.send_message(format_approval_message(task, approval))
                status_msg = await interaction.original_response()
                await self._safe_add_reaction(status_msg, AUTO_APPROVE_EMOJI)
                await self._safe_add_reaction(status_msg, AUTO_DENY_EMOJI)
                return

            await interaction.response.send_message(format_task_header(task))
            status_msg = await interaction.original_response()
            await self._deliver_final_task(status_msg, interaction.channel, task)

        @self.tree.command(name="tasks", description="List recent tasks from the queue.")
        @app_commands.describe(
            status="Optional status filter.",
            limit="Number of tasks to display (1-20).",
        )
        @app_commands.choices(
            status=[
                app_commands.Choice(name="pending", value="pending"),
                app_commands.Choice(name="awaiting_approval", value="awaiting_approval"),
                app_commands.Choice(name="running", value="running"),
                app_commands.Choice(name="cancelling", value="cancelling"),
                app_commands.Choice(name="done", value="done"),
                app_commands.Choice(name="failed", value="failed"),
                app_commands.Choice(name="cancelled", value="cancelled"),
            ]
        )
        async def tasks_cmd(
            interaction: discord.Interaction,
            status: app_commands.Choice[str] | None = None,
            limit: int = 10,
        ) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            clamped = max(1, min(20, limit))
            rows = await asyncio.to_thread(
                queue_db.list_tasks,
                limit=clamped,
                status=status.value if status else None,
            )
            if not rows:
                await interaction.response.send_message("No tasks found.", ephemeral=True)
                return

            lines: list[str] = []
            for row in rows:
                emoji = STATUS_EMOJI.get(str(row.get("status") or ""), "•")
                extra = []
                display_model = row.get("routed_model") or row.get("model")
                if display_model:
                    extra.append(display_model)
                if row.get("tokens_used") is not None:
                    extra.append(f"{row['tokens_used']} tok")
                meta = f" ({', '.join(extra)})" if extra else ""
                lines.append(
                    f"{emoji} **#{row['id']}** `{row['status']}`{meta} — "
                    f"{_preview(str(row.get('prompt') or ''), 70)}"
                )

            text = "\n".join(lines)
            chunks = split_discord_message(text, MAX_DISCORD_CHUNK)
            await interaction.response.send_message(chunks[0])
            assert interaction.channel is not None
            for extra_chunk in chunks[1:]:
                await interaction.channel.send(extra_chunk)

        @self.tree.command(
            name="cancel",
            description="Cancel a pending task or stop a running task.",
        )
        @app_commands.describe(task_id="Numeric task ID to cancel.")
        async def cancel_cmd(interaction: discord.Interaction, task_id: int) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            cancelled = await asyncio.to_thread(queue_db.cancel_task, task_id)
            if cancelled:
                updated = await asyncio.to_thread(queue_db.get_task, task_id)
                if updated and updated.get("status") == "cancelling":
                    await interaction.response.send_message(
                        f"🛑 Cancellation requested for running task `#{task_id}`..."
                    )
                else:
                    await interaction.response.send_message(f"🚫 Task `#{task_id}` cancelled.")
            else:
                await interaction.response.send_message(
                    f"Task `#{task_id}` could not be cancelled (not found or no longer active).",
                    ephemeral=True,
                )

        @self.tree.command(
            name="route",
            description="Preview which model the Smart Router would choose (0 tokens).",
        )
        @app_commands.describe(
            prompt="Prompt text to classify.",
            workdir="Optional working directory hint.",
        )
        async def route_cmd(
            interaction: discord.Interaction,
            prompt: str,
            workdir: str | None = None,
        ) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            decision = router.route_task(
                prompt,
                workdir=workdir,
                requested_model="auto",
                router_config=router.RouterConfig.from_env(),
            )
            await interaction.response.send_message(
                f"🧭 **Smart Route preview** (0 tokens)\n"
                f"• **Tier:** `{decision.tier}`\n"
                f"• **Model:** `{decision.model or '<default>'}`\n"
                f"• **Confidence:** `{decision.confidence}`\n"
                f"• **Reason:** `{decision.reason}`",
                ephemeral=True,
            )

        @self.tree.command(name="models", description="Show curated Antigravity model IDs.")
        async def models_cmd(interaction: discord.Interaction) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            aliases = ", ".join(f"`{k}`" for k in router.MODEL_ALIASES)
            lines = ["**Available Antigravity models (common presets):**"]
            for model_id, desc in CURATED_MODELS:
                lines.append(f"• `{model_id}` — {desc}")
            lines.append(f"\n**Short aliases:** `auto`, {aliases}")
            lines.append("You can also pass any model ID returned by `agy models`.")
            await interaction.response.send_message("\n".join(lines), ephemeral=True)

        project_group = app_commands.Group(
            name="project",
            description="Manage project folders inside WORKSPACE_ROOT.",
        )

        @project_group.command(
            name="create",
            description="Create <slug>/inbox/ and an empty README.md inside WORKSPACE_ROOT.",
        )
        @app_commands.describe(slug="Project folder slug (letters, digits, '-' or '_').")
        async def project_create_cmd(interaction: discord.Interaction, slug: str) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            if self.config.workspace_root is None:
                await interaction.response.send_message(
                    "❌ `WORKSPACE_ROOT` must be configured to use `/project create`.",
                    ephemeral=True,
                )
                return

            project_dir, err = await asyncio.to_thread(
                guardrails.ensure_project_dir,
                self.config.workspace_root,
                slug,
                gateway_dir=Path(__file__).resolve().parent,
                db_path=queue_db.DB_PATH,
            )
            if err or project_dir is None:
                await interaction.response.send_message(
                    f"❌ {err or 'Failed to create project.'}", ephemeral=True
                )
                return

            cleaned_slug = project_dir.name
            await interaction.response.send_message(
                f"📁 Project `{cleaned_slug}` ready (`{cleaned_slug}/inbox/`, `{cleaned_slug}/README.md`).\n"
                f"Use `/ask workdir:{cleaned_slug} ...` to run tasks inside it.",
                ephemeral=True,
            )

        self.tree.add_command(project_group)

        channel_group = app_commands.Group(
            name="channel",
            description="Configure per-channel workdir, skills, and rolling memory.",
        )

        @channel_group.command(
            name="setup",
            description="Bind this channel to a default workdir and Markdown skills.",
        )
        @app_commands.describe(
            name="Optional friendly name for this channel.",
            workdir="Optional default working directory (validated against WORKSPACE_ROOT).",
            skills="Comma-separated skill names from ./skills/<name>.md (use 'none' to clear).",
            reset_memory="Clear the stored channel memory summary and counter.",
        )
        async def channel_setup_cmd(
            interaction: discord.Interaction,
            name: str | None = None,
            workdir: str | None = None,
            skills: str | None = None,
            reset_memory: bool = False,
        ) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            assert interaction.channel is not None
            cid = str(interaction.channel.id)

            resolved_workdir: str | None = None
            if workdir is not None and workdir.strip():
                resolved_workdir, wd_err = validate_workdir(
                    workdir.strip(),
                    None,
                    self.config.allowed_workdirs,
                    workspace_root=self.config.workspace_root,
                )
                if wd_err:
                    await interaction.response.send_message(f"❌ {wd_err}", ephemeral=True)
                    return

            normalized_skills: str | None = None
            if skills is not None:
                raw_skills = skills.strip()
                if not raw_skills or raw_skills.lower() in {"none", "-"}:
                    normalized_skills = ""
                else:
                    valid_names, invalid_names = guardrails.parse_skill_names(raw_skills)
                    if invalid_names:
                        bad_list = ", ".join(f"`{n}`" for n in invalid_names)
                        await interaction.response.send_message(
                            f"❌ Invalid skill name(s): {bad_list}. "
                            "Use names matching `[A-Za-z0-9][A-Za-z0-9_-]*` without `.md` or paths.",
                            ephemeral=True,
                        )
                        return
                    _, load_errors = await asyncio.to_thread(
                        guardrails.load_skills,
                        valid_names,
                        skills_dir=self.config.skills_dir,
                    )
                    if load_errors:
                        await interaction.response.send_message(
                            f"❌ {'; '.join(load_errors)}",
                            ephemeral=True,
                        )
                        return
                    normalized_skills = ",".join(valid_names)

            saved = await asyncio.to_thread(
                queue_db.upsert_channel,
                cid,
                name=(name.strip() if name is not None and name.strip() else None),
                default_workdir=resolved_workdir,
                skills=normalized_skills,
                reset_memory=reset_memory,
            )
            await interaction.response.send_message(
                f"⚙️ Channel `{cid}` configured:\n"
                f"• **Name:** `{saved.get('name') or '-'}`\n"
                f"• **Workdir:** `{saved.get('default_workdir') or '<global default>'}`\n"
                f"• **Skills:** `{saved.get('skills') or '-'}`\n"
                f"• **Tasks since compact:** `{saved.get('tasks_since_compact', 0)}`",
                ephemeral=True,
            )

        @channel_group.command(
            name="info",
            description="Show the configured workdir, skills, and memory for this channel.",
        )
        async def channel_info_cmd(interaction: discord.Interaction) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            assert interaction.channel is not None
            cid = str(interaction.channel.id)
            cfg = await asyncio.to_thread(queue_db.get_channel, cid)
            if not cfg:
                available = await asyncio.to_thread(
                    guardrails.list_available_skills,
                    skills_dir=self.config.skills_dir,
                )
                avail_hint = ", ".join(f"`{s}`" for s in available) if available else "none"
                await interaction.response.send_message(
                    f"ℹ️ Channel `{cid}` is **stateless** (not configured).\n"
                    f"Run `/channel setup` to bind a workdir/skills. Available skills: {avail_hint}.",
                    ephemeral=True,
                )
                return

            mem_raw = guardrails.redact_secrets(str(cfg.get("memory_summary") or "").strip())
            mem_preview = (
                f"{mem_raw[:600]}…" if len(mem_raw) > 600 else mem_raw
            ) if mem_raw else "(empty)"
            await interaction.response.send_message(
                f"🧠 **Channel `{cid}`** (`{cfg.get('name') or '-'}`)\n"
                f"• **Workdir:** `{cfg.get('default_workdir') or '<global default>'}`\n"
                f"• **Skills:** `{cfg.get('skills') or '-'}`\n"
                f"• **Tasks since compact:** `{cfg.get('tasks_since_compact', 0)}`\n"
                f"• **Memory ({len(mem_raw)}/{self.config.channel_memory_max_chars} chars):**\n"
                f"```\n{mem_preview}\n```",
                ephemeral=True,
            )

        self.tree.add_command(channel_group)

        @self.tree.command(
            name="compact",
            description="Summarize recent completed tasks into this channel's memory (simple tier).",
        )
        @app_commands.describe(limit="Number of recent completed tasks to summarize (1-20).")
        async def compact_cmd(interaction: discord.Interaction, limit: int = 10) -> None:
            if not self.is_authorized(interaction):
                await interaction.response.send_message("Not authorized.", ephemeral=True)
                return

            assert interaction.channel is not None
            cid = str(interaction.channel.id)
            cfg = await asyncio.to_thread(queue_db.get_channel, cid)
            if not cfg:
                await interaction.response.send_message(
                    "❌ This channel is not configured yet (stateless). Run `/channel setup` first.",
                    ephemeral=True,
                )
                return

            clamped = max(1, min(20, limit))
            recent_tasks = await asyncio.to_thread(
                queue_db.list_channel_tasks,
                cid,
                status="done",
                limit=clamped,
                exclude_sources=("compact",),
                chronological=True,
            )
            if not recent_tasks:
                await interaction.response.send_message(
                    "ℹ️ No completed tasks found for this channel yet.",
                    ephemeral=True,
                )
                return

            resolved_workdir, wd_err = validate_workdir(
                None,
                cfg.get("default_workdir") or self.config.default_workdir,
                self.config.allowed_workdirs,
                workspace_root=self.config.workspace_root,
            )
            if wd_err:
                await interaction.response.send_message(f"❌ {wd_err}", ephemeral=True)
                return

            compact_prompt = build_compact_prompt(
                cfg,
                recent_tasks,
                max_chars=self.config.channel_memory_max_chars,
                guardrails_enabled=self.config.guardrails_enabled,
                extra_deny_patterns=self.config.extra_deny_patterns,
            )
            simple_model = router.RouterConfig.from_env().model_simple
            compact_upto_id = max(int(t["id"]) for t in recent_tasks)
            task_id = await asyncio.to_thread(
                queue_db.enqueue,
                compact_prompt,
                resolved_workdir,
                model=simple_model,
                source="compact",
                output_mode="verbose",
                channel_id=cid,
                base_memory_version=int(cfg.get("memory_version") or 0),
                compact_upto_task_id=compact_upto_id,
                lane="fast",
            )
            log(
                f"enqueued compact task #{task_id} for channel={cid} "
                f"(tasks={len(recent_tasks)}, model={simple_model})"
            )
            task = await asyncio.to_thread(queue_db.get_task, task_id)
            await interaction.response.send_message(
                format_task_header(task or {"id": task_id, "status": "pending"})
            )
            status_msg = await interaction.original_response()
            await self._safe_add_reaction(status_msg, AUTO_STOP_EMOJI)
            self._track_watcher(self._watch_task(task_id, status_msg, interaction.channel))

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if not self._is_user_and_channel_allowed(message.author.id, message.channel):
            return

        attachments = list(getattr(message, "attachments", ()) or ())
        prompt = (message.content or "").strip()
        if not prompt and not attachments:
            return

        # Case A: reply follow-up to a previous bot task result.
        follow_up_conv_id: str | None = None
        if (
            self.config.enable_reply_followups
            and message.reference is not None
            and message.reference.message_id is not None
        ):
            ref_msg = message.reference.resolved
            if ref_msg is None:
                try:
                    ref_msg = await message.channel.fetch_message(message.reference.message_id)
                except discord.HTTPException:
                    ref_msg = None

            if (
                isinstance(ref_msg, discord.Message)
                and self.user is not None
                and ref_msg.author.id == self.user.id
            ):
                follow_up_conv_id = extract_conversation_id_from_message(ref_msg.content)

        # Case B: dedicated listen channel.
        is_listen_channel = bool(self.config.listen_channel_ids) and _channel_matches(
            message.channel, self.config.listen_channel_ids
        )

        if not follow_up_conv_id and not is_listen_channel:
            return

        if prompt:
            verdict = guardrails.check_prompt_guardrails(
                prompt,
                enabled=self.config.guardrails_enabled,
                extra_deny_patterns=self.config.extra_deny_patterns,
            )
            if not verdict.allowed:
                await message.reply(f"🛡️ {verdict.reason}", mention_author=False)
                return

        channel_id_str = (
            str(message.channel.id)
            if getattr(message.channel, "id", None) is not None
            else None
        )
        channel_cfg = (
            await asyncio.to_thread(queue_db.get_channel, channel_id_str)
            if channel_id_str
            else None
        )
        default_wd = (
            (channel_cfg.get("default_workdir") or self.config.default_workdir)
            if channel_cfg
            else self.config.default_workdir
        )
        resolved_workdir, err = validate_workdir(
            None,
            default_wd,
            self.config.allowed_workdirs,
            workspace_root=self.config.workspace_root,
        )
        if err:
            await message.reply(f"❌ {err}", mention_author=False)
            return

        effective_prompt = prompt or "Inspect and summarize the attached file(s)."
        if attachments:
            rel_paths, att_err = await save_attachments_to_inbox(
                attachments,
                resolved_workdir,
                max_bytes=self.config.max_attachment_bytes,
                workspace_root=self.config.workspace_root,
            )
            if att_err:
                await message.reply(f"❌ {att_err}", mention_author=False)
                return
            effective_prompt = append_attachments_to_prompt(effective_prompt, rel_paths)

        inferred_lane = router.infer_task_lane(
            effective_prompt,
            workdir=resolved_workdir,
            source="discord",
        )
        task_id = await asyncio.to_thread(
            queue_db.enqueue,
            effective_prompt,
            resolved_workdir,
            conversation_id=follow_up_conv_id,
            source="discord",
            channel_id=str(channel_cfg["channel_id"]) if channel_cfg else None,
            lane=inferred_lane,
        )
        log(
            f"enqueued task #{task_id} via on_message "
            f"(user={message.author.id}, conv={follow_up_conv_id or '-'})"
        )
        task = await asyncio.to_thread(queue_db.get_task, task_id)
        status_msg = await message.reply(
            format_task_header(task or {"id": task_id, "status": "pending"}),
            mention_author=False,
        )
        await self._safe_add_reaction(status_msg, AUTO_STOP_EMOJI)
        self._track_watcher(self._watch_task(task_id, status_msg, message.channel))

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if self.user is not None and payload.user_id == self.user.id:
            return
        if payload.user_id not in self.config.allowed_user_ids:
            return

        action = classify_reaction_action(str(payload.emoji))
        if action is None:
            return

        channel = self.get_channel(payload.channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(payload.channel_id)
            except discord.HTTPException:
                return

        if self.config.allowed_channel_ids and not _channel_matches(
            channel, self.config.allowed_channel_ids
        ):
            return

        try:
            message = await channel.fetch_message(payload.message_id)
        except (discord.HTTPException, AttributeError):
            return

        if self.user is None or message.author.id != self.user.id:
            return

        task_id = extract_task_id_from_message(message.content)
        if task_id is None:
            return

        if action in ("approve", "deny"):
            orig = await asyncio.to_thread(queue_db.get_task, task_id)
            if not orig:
                return

            orig_channel = str(orig.get("channel_id") or "").strip()
            if orig_channel and str(payload.channel_id) != orig_channel:
                return

            pending = await asyncio.to_thread(queue_db.get_pending_approval_for_task, task_id)
            if not pending:
                return

            decision = "approved" if action == "approve" else "denied"
            resolved = await asyncio.to_thread(
                queue_db.resolve_approval,
                int(pending["id"]),
                decision,
                str(payload.user_id),
            )
            if not resolved:
                return

            await self._safe_remove_own_reaction(message, AUTO_APPROVE_EMOJI)
            await self._safe_remove_own_reaction(message, AUTO_DENY_EMOJI)
            updated = await asyncio.to_thread(queue_db.get_task, task_id)
            if updated:
                try:
                    await message.edit(content=format_task_header(updated))
                except discord.HTTPException:
                    pass
                if resolved.get("changed") and decision == "approved":
                    log(
                        f"approved task #{task_id} (approval #{pending['id']}) "
                        f"by user={payload.user_id}"
                    )
                    if task_id not in self._watched_task_ids:
                        self._track_watcher(self._watch_task(task_id, message, channel))
                elif resolved.get("changed") and decision == "denied":
                    log(
                        f"denied task #{task_id} (approval #{pending['id']}) "
                        f"by user={payload.user_id}"
                    )
            return

        if action == "stop":
            cancelled = await asyncio.to_thread(queue_db.cancel_task, task_id)
            if cancelled:
                log(f"cancel requested via reaction for task #{task_id} by user={payload.user_id}")
                updated = await asyncio.to_thread(queue_db.get_task, task_id)
                if updated and updated.get("status") in ("cancelling", "cancelled"):
                    try:
                        await message.edit(content=format_task_header(updated))
                    except discord.HTTPException:
                        pass
            return

        if action == "retry":
            orig = await asyncio.to_thread(queue_db.get_task, task_id)
            if not orig:
                return

            orig_channel = str(orig.get("channel_id") or "").strip()
            if orig_channel and str(payload.channel_id) != orig_channel:
                try:
                    await message.reply(
                        "❌ Cannot retry a channel-bound task from a different channel.",
                        mention_author=False,
                    )
                except discord.HTTPException:
                    pass
                return

            verdict = guardrails.check_prompt_guardrails(
                str(orig["prompt"]),
                enabled=self.config.guardrails_enabled,
                extra_deny_patterns=self.config.extra_deny_patterns,
            )
            if not verdict.allowed:
                try:
                    await message.reply(f"🛡️ Cannot retry: {verdict.reason}", mention_author=False)
                except discord.HTTPException:
                    pass
                return

            resolved_workdir, err = validate_workdir(
                orig.get("workdir"),
                self.config.default_workdir,
                self.config.allowed_workdirs,
                workspace_root=self.config.workspace_root,
            )
            if err:
                try:
                    await message.reply(f"❌ Cannot retry: {err}", mention_author=False)
                except discord.HTTPException:
                    pass
                return

            new_task_id = await asyncio.to_thread(
                queue_db.enqueue,
                str(orig["prompt"]),
                resolved_workdir,
                model=orig.get("model"),
                effort=orig.get("effort"),
                conversation_id=orig.get("conversation_id"),
                source=orig.get("source") or "discord",
                output_mode=orig.get("output_mode"),
                channel_id=orig.get("channel_id"),
                base_memory_version=orig.get("base_memory_version"),
                compact_upto_task_id=orig.get("compact_upto_task_id"),
                lane=orig.get("lane"),
            )
            log(
                f"retried task #{task_id} -> #{new_task_id} via reaction "
                f"by user={payload.user_id}"
            )
            new_task = await asyncio.to_thread(queue_db.get_task, new_task_id)
            header = format_task_header(new_task or {"id": new_task_id, "status": "pending"})
            try:
                status_msg = await message.reply(header, mention_author=False)
            except discord.HTTPException:
                status_msg = await channel.send(header)
            await self._safe_add_reaction(status_msg, AUTO_STOP_EMOJI)
            self._track_watcher(self._watch_task(new_task_id, status_msg, channel))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Discord bot frontend for mcp-gateway queue.db."
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate environment configuration and exit without connecting to Discord.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    load_dotenv()
    queue_db.reload_db_path()
    args = parse_args(argv)

    try:
        config = BotConfig.from_env(require_token=not args.check_config)
    except ValueError as exc:
        log(f"CONFIG ERROR: {exc}")
        return 1

    if args.check_config:
        log(
            "config OK | "
            f"db={queue_db.DB_PATH} | "
            f"token_set={bool(config.token)} | "
            f"allowed_users={len(config.allowed_user_ids)} | "
            f"allowed_channels={len(config.allowed_channel_ids)} | "
            f"listen_channels={len(config.listen_channel_ids)} | "
            f"guild_id={config.guild_id or '<global>'} | "
            f"allowed_workdirs={len(config.allowed_workdirs)} | "
            f"message_content_intent={config.message_content_intent}"
        )
        return 0

    queue_db.init_db()
    client = GatewayBot(config)
    try:
        client.run(config.token, log_handler=None)
    except discord.errors.PrivilegedIntentsRequired:
        log(
            "ERROR: Message Content Intent is disabled for this bot in the Discord Developer Portal. "
            "Enable it under Bot -> Privileged Gateway Intents, OR set "
            "DISCORD_MESSAGE_CONTENT_INTENT=0 in .env to run in slash-commands-only mode."
        )
        return 1
    except discord.LoginFailure:
        log("ERROR: Invalid DISCORD_BOT_TOKEN.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
