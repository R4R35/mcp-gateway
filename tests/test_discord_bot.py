import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

import discord_bot
import queue_db


class TestDiscordBot(unittest.TestCase):
    def test_parse_id_set(self) -> None:
        self.assertEqual(discord_bot.parse_id_set("111, 222 , 333"), frozenset({111, 222, 333}))
        self.assertEqual(discord_bot.parse_id_set(""), frozenset())
        self.assertEqual(discord_bot.parse_id_set(None), frozenset())
        with self.assertRaises(ValueError):
            discord_bot.parse_id_set("123,abc")

    def test_validate_workdir_and_traversal_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allowed = root / "allowed"
            sub = allowed / "proj"
            outside = root / "outside"
            sub.mkdir(parents=True)
            outside.mkdir(parents=True)

            roots = (allowed.resolve(),)
            wd, err = discord_bot.validate_workdir(str(sub), None, roots)
            self.assertEqual(wd, str(sub.resolve()))
            self.assertIsNone(err)

            wd_def, err_def = discord_bot.validate_workdir(None, str(sub), roots)
            self.assertEqual(wd_def, str(sub.resolve()))
            self.assertIsNone(err_def)

            wd_out, err_out = discord_bot.validate_workdir(str(outside), None, roots)
            self.assertIsNone(wd_out)
            self.assertIsNotNone(err_out)
            assert err_out is not None
            self.assertIn("outside", err_out)

            wd_trav, err_trav = discord_bot.validate_workdir(
                str(allowed / ".." / "outside"), None, roots
            )
            self.assertIsNone(wd_trav)
            self.assertIsNotNone(err_trav)
            assert err_trav is not None
            self.assertIn("outside", err_trav)

            wd_miss, err_miss = discord_bot.validate_workdir(str(allowed / "missing"), None, roots)
            self.assertIsNone(wd_miss)
            self.assertIsNotNone(err_miss)
            assert err_miss is not None
            self.assertIn("does not exist", err_miss)

            parsed = discord_bot.parse_allowed_workdirs(f"{allowed}{os.pathsep}{outside}")
            self.assertEqual(parsed, (allowed.resolve(), outside.resolve()))

    def test_validate_workdir_enforces_workspace_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "workspace"
            outside = root / "outside"
            ws.mkdir()
            outside.mkdir()

            wd_ok, err_ok = discord_bot.validate_workdir(None, None, (), workspace_root=ws)
            self.assertEqual(wd_ok, str(ws.resolve()))
            self.assertIsNone(err_ok)

            wd_bad, err_bad = discord_bot.validate_workdir(
                str(outside), None, (), workspace_root=ws
            )
            self.assertIsNone(wd_bad)
            self.assertIsNotNone(err_bad)
            assert err_bad is not None
            self.assertIn("WORKSPACE_ROOT", err_bad)

    def test_split_discord_message_preserves_code_fences(self) -> None:
        self.assertEqual(discord_bot.split_discord_message("short", 100), ["short"])
        fence = "```"
        body = f"{fence}python\n" + "\n".join(f"print({i})" for i in range(60)) + f"\n{fence}"
        chunks = discord_bot.split_discord_message(body, 150)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 150)
        self.assertTrue(chunks[0].rstrip().endswith(fence))
        self.assertTrue(chunks[1].startswith(f"{fence}python\n"))

    def test_format_header_and_extract_conversation_id(self) -> None:
        hdr = discord_bot.format_task_header(
            {
                "id": 42,
                "status": "done",
                "model": "auto",
                "routed_model": "gemini-4-hydrogen-low",
                "route_reason": "auto:simple (short Q&A)",
                "tokens_used": 13500,
                "conversation_id": "conv-abc-123",
            }
        )
        self.assertIn("gemini-4-hydrogen-low", hdr)
        self.assertIn("auto:simple", hdr)
        self.assertIn("13500", hdr)
        self.assertEqual(discord_bot.extract_conversation_id_from_message(hdr), "conv-abc-123")
        self.assertIsNone(discord_bot.extract_conversation_id_from_message("no id here"))

    def test_bot_config_fail_closed_and_empty_numeric_envs(self) -> None:
        with patch.dict(
            os.environ,
            {"DISCORD_BOT_TOKEN": "fake", "DISCORD_ALLOWED_USER_IDS": ""},
            clear=False,
        ):
            with self.assertRaises(ValueError):
                discord_bot.BotConfig.from_env()

        with patch.dict(
            os.environ,
            {
                "DISCORD_BOT_TOKEN": "fake",
                "DISCORD_ALLOWED_USER_IDS": "123, 456",
                "DISCORD_POLL_INTERVAL": "",
                "DISCORD_TASK_WAIT_TIMEOUT": "",
            },
            clear=False,
        ):
            cfg = discord_bot.BotConfig.from_env()
        self.assertEqual(cfg.allowed_user_ids, frozenset({123, 456}))
        self.assertEqual(cfg.poll_interval, 1.5)
        self.assertEqual(cfg.wait_timeout, 600)

    def test_gateway_bot_commands_and_autocomplete(self) -> None:
        bot = discord_bot.GatewayBot(
            discord_bot.BotConfig(token="dummy", allowed_user_ids=frozenset({1}))
        )
        cmds = sorted(c.name for c in bot.tree.get_commands())
        self.assertEqual(cmds, ["ask", "cancel", "models", "route", "status", "tasks"])

        auto_choices = asyncio.run(discord_bot._model_autocomplete(None, "auto"))  # type: ignore[arg-type]
        self.assertIn("auto", [c.value for c in auto_choices])

        neon_choices = asyncio.run(discord_bot._model_autocomplete(None, "neon"))  # type: ignore[arg-type]
        self.assertIn("gemini-4-neon-high", [c.value for c in neon_choices])

    def test_reaction_helpers_and_cancelling_status(self) -> None:
        self.assertEqual(discord_bot.extract_task_id_from_message("⚙️ **Task #42** (`running`)"), 42)
        self.assertIsNone(discord_bot.extract_task_id_from_message("random text"))

        self.assertEqual(discord_bot.classify_reaction_action("🛑"), "stop")
        self.assertEqual(discord_bot.classify_reaction_action("⛔"), "stop")
        self.assertEqual(discord_bot.classify_reaction_action("🔄"), "retry")
        self.assertIsNone(discord_bot.classify_reaction_action("👍"))

        hdr = discord_bot.format_task_header({"id": 5, "status": "cancelling"})
        self.assertIn("🛑", hdr)
        self.assertIn("cancelling", hdr)

    def test_on_raw_reaction_add_stop_retry_and_auth(self) -> None:
        prev_db = os.environ.get("QUEUE_DB_PATH")
        with tempfile.TemporaryDirectory() as td:
            os.environ["QUEUE_DB_PATH"] = str(Path(td) / "react_test.db")
            queue_db.reload_db_path()
            try:
                queue_db.init_db()
                bot = discord_bot.GatewayBot(
                    discord_bot.BotConfig(
                        token="dummy",
                        allowed_user_ids=frozenset({100}),
                        allowed_channel_ids=frozenset({200}),
                    )
                )
                bot_user = SimpleNamespace(id=999)

                # Running task to test Stop reaction.
                tid_run = queue_db.enqueue("running prompt", model="auto", source="discord")
                claimed = queue_db.claim_next_task()
                assert claimed is not None and claimed["id"] == tid_run

                run_msg = SimpleNamespace(
                    id=501,
                    content=discord_bot.format_task_header(claimed),
                    author=SimpleNamespace(id=999),
                    edit=AsyncMock(),
                    reply=AsyncMock(),
                    add_reaction=AsyncMock(),
                    remove_reaction=AsyncMock(),
                )
                channel = SimpleNamespace(
                    id=200,
                    parent_id=None,
                    fetch_message=AsyncMock(return_value=run_msg),
                    send=AsyncMock(),
                )

                def make_payload(user_id: int, message_id: int, emoji: str) -> SimpleNamespace:
                    return SimpleNamespace(
                        user_id=user_id,
                        channel_id=200,
                        message_id=message_id,
                        emoji=emoji,
                    )

                with (
                    patch.object(discord_bot.GatewayBot, "user", new_callable=PropertyMock, return_value=bot_user),
                    patch.object(bot, "get_channel", return_value=channel),
                    patch.object(bot, "_track_watcher", side_effect=lambda coro: coro.close()),
                ):
                    # Bot's own reaction is ignored.
                    asyncio.run(bot.on_raw_reaction_add(make_payload(999, 501, "🛑")))  # type: ignore[arg-type]
                    self.assertEqual(queue_db.get_task(tid_run)["status"], "running")  # type: ignore[index]

                    # Unauthorized user is ignored.
                    asyncio.run(bot.on_raw_reaction_add(make_payload(777, 501, "🛑")))  # type: ignore[arg-type]
                    self.assertEqual(queue_db.get_task(tid_run)["status"], "running")  # type: ignore[index]

                    # Authorized user stops the running task.
                    asyncio.run(bot.on_raw_reaction_add(make_payload(100, 501, "🛑")))  # type: ignore[arg-type]
                    self.assertEqual(queue_db.get_task(tid_run)["status"], "cancelling")  # type: ignore[index]
                    run_msg.edit.assert_awaited()

                    # Failed follow-up task to test Retry reaction preserves conversation_id & requested model.
                    tid_fail = queue_db.enqueue(
                        "retry me",
                        model="carbon",
                        effort="medium",
                        conversation_id="conv-followup-77",
                        source="discord",
                    )
                    queue_db.update_task_routing(
                        tid_fail, "gemini-4-carbon-medium", "alias:carbon"
                    )
                    queue_db.finish_task(tid_fail, "failed", error="boom")
                    failed_task = queue_db.get_task(tid_fail)
                    assert failed_task is not None

                    reply_msg = SimpleNamespace(
                        id=600,
                        add_reaction=AsyncMock(),
                        edit=AsyncMock(),
                    )
                    fail_msg = SimpleNamespace(
                        id=502,
                        content=discord_bot.format_task_header(failed_task),
                        author=SimpleNamespace(id=999),
                        edit=AsyncMock(),
                        reply=AsyncMock(return_value=reply_msg),
                        add_reaction=AsyncMock(),
                        remove_reaction=AsyncMock(),
                    )
                    channel.fetch_message = AsyncMock(return_value=fail_msg)

                    asyncio.run(bot.on_raw_reaction_add(make_payload(100, 502, "🔄")))  # type: ignore[arg-type]
                    tasks = queue_db.list_tasks(limit=10)
                    new_tasks = [t for t in tasks if t["id"] not in (tid_run, tid_fail)]
                    self.assertEqual(len(new_tasks), 1)
                    self.assertEqual(new_tasks[0]["prompt"], "retry me")
                    self.assertEqual(new_tasks[0]["model"], "carbon")
                    self.assertEqual(new_tasks[0]["effort"], "medium")
                    self.assertEqual(new_tasks[0]["conversation_id"], "conv-followup-77")
                    self.assertEqual(new_tasks[0]["status"], "pending")
                    fail_msg.reply.assert_awaited_once()
                    reply_msg.add_reaction.assert_awaited_with("🛑")
            finally:
                if prev_db is None:
                    os.environ.pop("QUEUE_DB_PATH", None)
                else:
                    os.environ["QUEUE_DB_PATH"] = prev_db
                queue_db.reload_db_path()


if __name__ == "__main__":
    unittest.main()
