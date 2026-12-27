import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord_bot
import guardrails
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
        self.assertEqual(cmds, ["ask", "cancel", "models", "project", "route", "status", "tasks"])

        project_group = bot.tree.get_command("project")
        self.assertIsNotNone(project_group)
        assert project_group is not None
        sub_names = sorted(c.name for c in project_group.commands)  # type: ignore[attr-defined]
        self.assertIn("create", sub_names)

        ask_cmd = bot.tree.get_command("ask")
        assert ask_cmd is not None
        param_names = {p.name for p in ask_cmd.parameters}  # type: ignore[attr-defined]
        self.assertIn("verbose", param_names)
        self.assertIn("attachment", param_names)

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

                    # Failed follow-up task to test Retry reaction preserves conversation_id, requested model & output_mode.
                    tid_fail = queue_db.enqueue(
                        "retry me",
                        model="carbon",
                        effort="medium",
                        conversation_id="conv-followup-77",
                        source="discord",
                        output_mode="verbose",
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
                    self.assertEqual(new_tasks[0]["output_mode"], "verbose")
                    self.assertEqual(new_tasks[0]["status"], "pending")
                    fail_msg.reply.assert_awaited_once()
                    reply_msg.add_reaction.assert_awaited_with("🛑")
            finally:
                if prev_db is None:
                    os.environ.pop("QUEUE_DB_PATH", None)
                else:
                    os.environ["QUEUE_DB_PATH"] = prev_db
                queue_db.reload_db_path()

    def test_bot_config_max_attachment_mb(self) -> None:
        with patch.dict(
            os.environ,
            {
                "DISCORD_BOT_TOKEN": "fake",
                "DISCORD_ALLOWED_USER_IDS": "123",
                "DISCORD_MAX_ATTACHMENT_MB": "",
            },
            clear=False,
        ):
            cfg_default = discord_bot.BotConfig.from_env()
        self.assertEqual(cfg_default.max_attachment_mb, 10.0)
        self.assertEqual(cfg_default.max_attachment_bytes, 10 * 1024 * 1024)

        with patch.dict(
            os.environ,
            {
                "DISCORD_BOT_TOKEN": "fake",
                "DISCORD_ALLOWED_USER_IDS": "123",
                "DISCORD_MAX_ATTACHMENT_MB": "25",
            },
            clear=False,
        ):
            cfg_custom = discord_bot.BotConfig.from_env()
        self.assertEqual(cfg_custom.max_attachment_mb, 25.0)

    def test_save_attachments_to_inbox_collision_limit_and_prompt(self) -> None:
        def make_att(name: str, data: bytes, size: int | None = None) -> SimpleNamespace:
            return SimpleNamespace(
                filename=name,
                size=len(data) if size is None else size,
                read=AsyncMock(return_value=data),
            )

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ws = base / "ws"
            outside = base / "outside"
            ws.mkdir()
            outside.mkdir()

            # Saves and prevents collisions across batches.
            rel1, err1 = asyncio.run(
                discord_bot.save_attachments_to_inbox(
                    [make_att("report.txt", b"first")],
                    str(ws),
                    max_bytes=1024,
                    workspace_root=ws,
                )
            )
            self.assertIsNone(err1)
            self.assertEqual(rel1, ["inbox/report.txt"])
            self.assertEqual((ws / "inbox" / "report.txt").read_bytes(), b"first")

            rel2, err2 = asyncio.run(
                discord_bot.save_attachments_to_inbox(
                    [make_att("report.txt", b"second"), make_att("report.txt", b"third")],
                    str(ws),
                    max_bytes=1024,
                    workspace_root=ws,
                )
            )
            self.assertIsNone(err2)
            self.assertEqual(rel2, ["inbox/report_1.txt", "inbox/report_2.txt"])
            self.assertEqual((ws / "inbox" / "report_1.txt").read_bytes(), b"second")
            self.assertEqual((ws / "inbox" / "report_2.txt").read_bytes(), b"third")

            # Rejects oversized via .size header before reading.
            big_meta = make_att("big.bin", b"tiny", size=2048)
            rel_big, err_big = asyncio.run(
                discord_bot.save_attachments_to_inbox(
                    [big_meta],
                    str(ws),
                    max_bytes=1024,
                    workspace_root=ws,
                )
            )
            self.assertEqual(rel_big, [])
            self.assertIsNotNone(err_big)
            big_meta.read.assert_not_awaited()

            # Rejects oversized actual payload even when .size lies, and cleans up partial batch files.
            rel_lie, err_lie = asyncio.run(
                discord_bot.save_attachments_to_inbox(
                    [make_att("partial.txt", b"ok"), make_att("sneaky.bin", b"x" * 2048, size=10)],
                    str(ws),
                    max_bytes=1024,
                    workspace_root=ws,
                )
            )
            self.assertEqual(rel_lie, [])
            self.assertIsNotNone(err_lie)
            self.assertFalse((ws / "inbox" / "partial.txt").exists())

            # Fails closed when workdir is None or outside workspace_root.
            rel_none, err_none = asyncio.run(
                discord_bot.save_attachments_to_inbox(
                    [make_att("a.txt", b"1")], None, max_bytes=1024, workspace_root=ws
                )
            )
            self.assertEqual(rel_none, [])
            self.assertIsNotNone(err_none)

            rel_out, err_out = asyncio.run(
                discord_bot.save_attachments_to_inbox(
                    [make_att("a.txt", b"1")], str(outside), max_bytes=1024, workspace_root=ws
                )
            )
            self.assertEqual(rel_out, [])
            self.assertIsNotNone(err_out)

            # Relative paths in prompt, no absolute path leaked.
            prompt = discord_bot.append_attachments_to_prompt("Check this", ["inbox/a.txt"])
            self.assertIn("inbox/a.txt", prompt)
            self.assertNotIn(str(ws), prompt)

    def test_on_message_with_attachment_and_project_create_command(self) -> None:
        prev_db = os.environ.get("QUEUE_DB_PATH")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ws = base / "ws"
            ws.mkdir()
            os.environ["QUEUE_DB_PATH"] = str(base / "msg_att.db")
            queue_db.reload_db_path()
            try:
                queue_db.init_db()
                bot = discord_bot.GatewayBot(
                    discord_bot.BotConfig(
                        token="dummy",
                        allowed_user_ids=frozenset({100}),
                        listen_channel_ids=frozenset({300}),
                        workspace_root=ws,
                    )
                )

                # Test on_message in a listen channel with an attachment.
                status_msg = SimpleNamespace(add_reaction=AsyncMock(), edit=AsyncMock())
                att = SimpleNamespace(
                    filename="notes.txt",
                    size=5,
                    read=AsyncMock(return_value=b"hello"),
                )
                msg = SimpleNamespace(
                    author=SimpleNamespace(id=100, bot=False),
                    channel=SimpleNamespace(id=300, parent_id=None),
                    content="Summarize this",
                    reference=None,
                    attachments=[att],
                    reply=AsyncMock(return_value=status_msg),
                )
                with patch.object(bot, "_track_watcher", side_effect=lambda coro: coro.close()):
                    asyncio.run(bot.on_message(msg))  # type: ignore[arg-type]

                self.assertEqual((ws / "inbox" / "notes.txt").read_bytes(), b"hello")
                rows = queue_db.list_tasks(limit=5)
                self.assertEqual(len(rows), 1)
                self.assertIn("inbox/notes.txt", rows[0]["prompt"])
                self.assertEqual(rows[0]["workdir"], str(ws.resolve()))

                # Test /project create callback creates <slug>/inbox/ and README.md.
                project_group = bot.tree.get_command("project")
                assert project_group is not None
                create_cmd = project_group.get_command("create")  # type: ignore[attr-defined]
                assert create_cmd is not None
                interaction = SimpleNamespace(
                    user=SimpleNamespace(id=100),
                    channel=SimpleNamespace(id=300, parent_id=None),
                    response=SimpleNamespace(send_message=AsyncMock()),
                )
                asyncio.run(create_cmd.callback(interaction, slug="demo-app"))
                self.assertTrue((ws / "demo-app" / "inbox").is_dir())
                self.assertTrue((ws / "demo-app" / "README.md").is_file())
                interaction.response.send_message.assert_awaited_once()
                sent_text = interaction.response.send_message.call_args.args[0]
                self.assertIn("demo-app/inbox/", sent_text)
                self.assertIn("demo-app/README.md", sent_text)
            finally:
                if prev_db is None:
                    os.environ.pop("QUEUE_DB_PATH", None)
                else:
                    os.environ["QUEUE_DB_PATH"] = prev_db
                queue_db.reload_db_path()

    def test_save_attachments_removes_partial_file_on_write_or_close_error(self) -> None:
        def make_att(name: str, data: bytes) -> SimpleNamespace:
            return SimpleNamespace(
                filename=name,
                size=len(data),
                read=AsyncMock(return_value=data),
            )

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            inbox = ws / "inbox"
            inbox.mkdir(parents=True)
            preexisting = inbox / "report.txt"
            preexisting.write_bytes(b"original-keep")

            # Simulate write() writing partial bytes then raising OSError on report_1.txt.
            real_open_excl = guardrails.BoundDir.open_exclusive_binary

            def failing_write_open(self_bound: guardrails.BoundDir, name: str):
                fh = real_open_excl(self_bound, name)
                if name == "report_1.txt":
                    class _FailWriteWrapper:
                        def write(self, data: bytes) -> int:
                            fh.write(data[:4])
                            raise OSError("disk full")

                        def close(self) -> None:
                            fh.close()
                    return _FailWriteWrapper()
                return fh

            with patch.object(guardrails.BoundDir, "open_exclusive_binary", failing_write_open):
                rel, err = asyncio.run(
                    discord_bot.save_attachments_to_inbox(
                        [make_att("report.txt", b"new-payload")],
                        str(ws),
                        max_bytes=1024,
                        workspace_root=ws,
                    )
                )

            self.assertEqual(rel, [])
            self.assertIsNotNone(err)
            # Partial file removed, pre-existing collision file preserved.
            self.assertFalse((inbox / "report_1.txt").exists())
            self.assertEqual(preexisting.read_bytes(), b"original-keep")

            # Simulate close() raising OSError on second file in batch.
            def failing_close_open(self_bound: guardrails.BoundDir, name: str):
                fh = real_open_excl(self_bound, name)
                if name == "second.txt":
                    class _FailCloseWrapper:
                        def write(self, data: bytes) -> int:
                            return fh.write(data)

                        def close(self) -> None:
                            fh.close()
                            raise OSError("flush failed on close")
                    return _FailCloseWrapper()
                return fh

            with patch.object(guardrails.BoundDir, "open_exclusive_binary", failing_close_open):
                rel2, err2 = asyncio.run(
                    discord_bot.save_attachments_to_inbox(
                        [make_att("first.txt", b"111"), make_att("second.txt", b"222")],
                        str(ws),
                        max_bytes=1024,
                        workspace_root=ws,
                    )
                )

            self.assertEqual(rel2, [])
            self.assertIsNotNone(err2)
            self.assertFalse((inbox / "first.txt").exists())
            self.assertFalse((inbox / "second.txt").exists())
            self.assertEqual(preexisting.read_bytes(), b"original-keep")

    def test_save_attachments_uses_bound_dir_for_create_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()

            fake_inbox_bound = MagicMock(spec=guardrails.BoundDir)
            fake_fh_ok = MagicMock()
            fake_fh_fail = MagicMock()
            fake_fh_fail.write.side_effect = OSError("boom")
            fake_inbox_bound.open_exclusive_binary.side_effect = [fake_fh_ok, fake_fh_fail]
            fake_inbox_bound.__enter__.return_value = fake_inbox_bound
            fake_inbox_bound.__exit__.return_value = None

            fake_wd_bound = MagicMock(spec=guardrails.BoundDir)
            fake_wd_bound.ensure_subdir.return_value = fake_inbox_bound
            fake_wd_bound.__enter__.return_value = fake_wd_bound
            fake_wd_bound.__exit__.return_value = None

            atts = [
                SimpleNamespace(filename="a.txt", size=2, read=AsyncMock(return_value=b"ok")),
                SimpleNamespace(filename="b.txt", size=2, read=AsyncMock(return_value=b"no")),
            ]
            with patch.object(guardrails.BoundDir, "open", return_value=fake_wd_bound):
                rel, err = asyncio.run(
                    discord_bot.save_attachments_to_inbox(
                        atts,
                        str(ws),
                        max_bytes=1024,
                        workspace_root=ws,
                    )
                )

            self.assertEqual(rel, [])
            self.assertIsNotNone(err)
            fake_wd_bound.ensure_subdir.assert_called_once_with("inbox")
            fake_inbox_bound.unlink_file.assert_any_call("b.txt")
            fake_inbox_bound.unlink_file.assert_any_call("a.txt")


if __name__ == "__main__":
    unittest.main()
