from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from telethon import events

from src.config import Settings
from src.prompts import DM_SOLVER_SYSTEM_PROMPT, GROUP_SOLVER_SYSTEM_PROMPT
from src.solver import SolveResult
from src.storage import StateStore
from src.telegram_runner import TelegramAgentRunner, _message_content_hash


class _RecordingClient:
    def __init__(self) -> None:
        self.handlers: list[tuple[object, object]] = []
        self.sent_to_me: list[str] = []
        self.history: list[object] = []

    def on(self, event_builder):
        def _decorator(fn):
            self.handlers.append((event_builder, fn))
            return fn

        return _decorator

    async def get_messages(self, entity, limit: int = 15, ids=None):
        return list(self.history[-limit:])

    async def send_message(self, entity, message: str = "", reply_to=None):
        if entity == "me":
            self.sent_to_me.append(message)
        return SimpleNamespace(id=9999)

    async def download_media(self, msg, file: str):
        return file


class _FakeSolver:
    def __init__(self) -> None:
        self.calls = []

    async def solve(self, ctx):
        self.calls.append(ctx)
        return SolveResult(summary=f"Solved {ctx.task_id} (edit={ctx.is_edit})", turns_used=1)


def _make_settings(base: Path) -> Settings:
    return Settings(
        tg_api_id=12345,
        tg_api_hash="hash_1234567890",
        tg_string_session="session_1234567890",
        llm_api_key="llm_key_1234567890",
        p2_group_id=-100999,
        message_debounce_seconds=0.02,
        notify_saved_messages=False,
        data_dir=base / "data",
        workspaces_dir=base / "workspaces",
    )


def _make_runner(base: Path, *, with_group: bool = True) -> tuple[TelegramAgentRunner, _RecordingClient, _FakeSolver]:
    settings = _make_settings(base)
    if not with_group:
        settings.p2_group_id = None
    store = StateStore(base / "data" / "state.db")
    fake_client = _RecordingClient()
    fake_solver = _FakeSolver()
    with patch("src.telegram_runner.StringSession", return_value="fake_session"), patch(
        "src.telegram_runner.TelegramClient", return_value=fake_client
    ):
        runner = TelegramAgentRunner(settings=settings, store=store)
    runner.solver = fake_solver  # type: ignore[assignment]
    runner.me_id = 111
    runner.me_name = "Student"
    runner.me_username = "student"
    runner.bot_id = 222
    runner.bot_entity = SimpleNamespace(id=222, username="tdsiitmbot")
    if with_group:
        runner.p2_group_id = -100999
        runner.p2_group_entity = SimpleNamespace(id=-100999, title="P2 Group")
    else:
        runner.p2_group_id = None
        runner.p2_group_entity = None
    return runner, fake_client, fake_solver


def _make_msg(
    msg_id: int,
    text: str,
    sender_id: int = 222,
    *,
    buttons=None,
    edit_date=None,
):
    return SimpleNamespace(
        id=msg_id,
        sender_id=sender_id,
        sender=None,
        raw_text=text,
        media=None,
        file=None,
        buttons=buttons,
        date=datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc),
        edit_date=edit_date,
        reply_to_msg_id=None,
        out=False,
    )


class EditedBotMessagesTests(unittest.TestCase):
    def test_storage_backward_compat_and_revision_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE processed_messages (
                    chat_id INTEGER NOT NULL,
                    msg_id INTEGER NOT NULL,
                    processed_at REAL NOT NULL,
                    PRIMARY KEY (chat_id, msg_id)
                );
                CREATE TABLE tasks (
                    task_id TEXT PRIMARY KEY,
                    chat_key TEXT NOT NULL,
                    root_msg_id INTEGER NOT NULL,
                    workspace_dir TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    summary TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                INSERT INTO processed_messages (chat_id, msg_id, processed_at) VALUES (222, 10, 1.0);
                """
            )
            conn.commit()
            conn.close()

            store = StateStore(db_path)
            self.assertTrue(store.is_processed(222, 10))
            self.assertFalse(store.is_revision_handled(222, 10, "hash_v1"))

            count0 = store.record_message_revision(222, 10, "hash_v1", is_edit=False)
            self.assertEqual(count0, 0)
            self.assertTrue(store.is_revision_handled(222, 10, "hash_v1"))
            self.assertFalse(store.is_revision_handled(222, 10, "hash_v2"))

            # Re-recording identical hash does not increment edit_count
            self.assertEqual(store.record_message_revision(222, 10, "hash_v1", is_edit=True), 0)

            # Genuine edit increments edit_count
            self.assertEqual(store.record_message_revision(222, 10, "hash_v2", is_edit=True, edit_at=123.0), 1)
            self.assertTrue(store.is_revision_handled(222, 10, "hash_v2"))
            rev = store.get_message_revision(222, 10)
            self.assertIsNotNone(rev)
            assert rev is not None
            self.assertEqual(rev.edit_count, 1)
            self.assertEqual(rev.last_edit_at, 123.0)

            self.assertEqual(store.record_message_revision(222, 10, "hash_v3", is_edit=True, edit_at=124.0), 2)
            store.close()

    def test_content_hash_sensitive_to_text_and_buttons(self) -> None:
        m1 = _make_msg(1, "Compute 2+2")
        m2 = _make_msg(1, "Compute 2+2")
        m3 = _make_msg(1, "Compute 2+3")
        btn = [[SimpleNamespace(text="Submit")]]
        m4 = _make_msg(1, "Compute 2+2", buttons=btn)
        self.assertEqual(_message_content_hash(m1), _message_content_hash(m2))
        self.assertNotEqual(_message_content_hash(m1), _message_content_hash(m3))
        self.assertNotEqual(_message_content_hash(m1), _message_content_hash(m4))

    def test_handlers_registered_for_dm_and_optional_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner, client, _ = _make_runner(Path(tmp), with_group=True)
            runner._register_handlers()
            edited_builders = [b for b, _ in client.handlers if isinstance(b, events.MessageEdited)]
            self.assertEqual(len(edited_builders), 2)
            runner.store.close()

        with tempfile.TemporaryDirectory() as tmp:
            runner, client, _ = _make_runner(Path(tmp), with_group=False)
            runner._register_handlers()
            edited_builders = [b for b, _ in client.handlers if isinstance(b, events.MessageEdited)]
            self.assertEqual(len(edited_builders), 1)
            runner.store.close()

    def test_dm_edited_message_solves_genuine_edit_and_skips_identical_redelivery(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                runner, client, solver = _make_runner(Path(tmp))
                runner._register_handlers()
                edit_handlers = [
                    (b, fn) for b, fn in client.handlers if isinstance(b, events.MessageEdited)
                ]
                on_bot_edited = edit_handlers[0][1]

                # 1. Original task processed via incoming NewMessage batch
                orig = _make_msg(100, "New task: compute 2+2. Reply with the value.")
                await runner._process_bot_batch([orig])
                self.assertEqual(len(solver.calls), 1)
                self.assertFalse(solver.calls[0].is_edit)
                self.assertEqual(solver.calls[0].task_id, "bot_100")

                # 2. Spurious MessageEdited with identical content -> skipped, no loop
                same_edit = _make_msg(
                    100,
                    "New task: compute 2+2. Reply with the value.",
                    edit_date=datetime(2026, 12, 17, 11, 1, tzinfo=timezone.utc),
                )
                await on_bot_edited(SimpleNamespace(message=same_edit, sender_id=222))
                await asyncio.sleep(0.06)
                self.assertEqual(len(solver.calls), 1)

                # 3. Genuine edit without NEW_TASK_PATTERNS keywords still updates bot_100
                genuine_edit = _make_msg(
                    100,
                    "Updated question: what is 9 * 9?",
                    edit_date=datetime(2026, 12, 17, 11, 2, tzinfo=timezone.utc),
                )
                await on_bot_edited(SimpleNamespace(message=genuine_edit, sender_id=222))
                await asyncio.sleep(0.06)
                self.assertEqual(len(solver.calls), 2)
                self.assertEqual(solver.calls[1].task_id, "bot_100")
                self.assertTrue(solver.calls[1].is_edit)
                self.assertTrue(solver.calls[1].trigger_messages[0]["is_edit"])
                self.assertEqual(solver.calls[1].trigger_messages[0]["edit_count"], 1)

                # 4. Re-delivery of exact same edited text -> skipped
                await on_bot_edited(SimpleNamespace(message=genuine_edit, sender_id=222))
                await asyncio.sleep(0.06)
                self.assertEqual(len(solver.calls), 2)

                # 5. Edit to completion confirmation marks task completed without waking solver
                completion_edit = _make_msg(
                    100,
                    "Correct! Task completed.",
                    edit_date=datetime(2026, 12, 17, 11, 3, tzinfo=timezone.utc),
                )
                await on_bot_edited(SimpleNamespace(message=completion_edit, sender_id=222))
                await asyncio.sleep(0.06)
                self.assertEqual(len(solver.calls), 2)
                task_row = runner.store.get_task("bot_100")
                self.assertIsNotNone(task_row)
                assert task_row is not None
                self.assertEqual(task_row.status, "completed")
                runner.store.close()

        asyncio.run(_run())

    def test_group_edited_message_sender_filter_and_flags(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                runner, client, solver = _make_runner(Path(tmp))
                runner._register_handlers()
                edit_handlers = [
                    (b, fn) for b, fn in client.handlers if isinstance(b, events.MessageEdited)
                ]
                on_group_edited = edit_handlers[1][1]

                # Initial bot post in group
                grp_orig = _make_msg(50, "Group task: compute hash of 'a'.", sender_id=222)
                await runner._process_group_batch([grp_orig])
                self.assertEqual(len(solver.calls), 1)
                self.assertEqual(solver.calls[0].source_chat, "p2_group")

                # Non-bot edit in group must be ignored
                human_edit = _make_msg(50, "Group task: compute hash of 'z'.", sender_id=777)
                await on_group_edited(SimpleNamespace(message=human_edit, sender_id=777, chat_id=-100999))
                await asyncio.sleep(0.06)
                self.assertEqual(len(solver.calls), 1)

                # Identical bot edit must be skipped
                same_grp = _make_msg(50, "Group task: compute hash of 'a'.", sender_id=222)
                await on_group_edited(SimpleNamespace(message=same_grp, sender_id=None, chat_id=-100999))
                await asyncio.sleep(0.06)
                self.assertEqual(len(solver.calls), 1)

                # Respect paused=True
                runner.paused = True
                paused_edit = _make_msg(50, "Group task: compute hash of 'b'.", sender_id=222)
                await on_group_edited(SimpleNamespace(message=paused_edit, sender_id=222, chat_id=-100999))
                await asyncio.sleep(0.06)
                self.assertEqual(len(solver.calls), 1)
                runner.paused = False

                # Respect group_auto_reply=False
                runner.group_auto_reply = False
                await on_group_edited(SimpleNamespace(message=paused_edit, sender_id=222, chat_id=-100999))
                await asyncio.sleep(0.06)
                self.assertEqual(len(solver.calls), 1)
                runner.group_auto_reply = True

                # Now genuine edit with flags enabled (sender_id provided only on event.message)
                await on_group_edited(SimpleNamespace(message=paused_edit, sender_id=None, chat_id=-100999))
                await asyncio.sleep(0.06)
                self.assertEqual(len(solver.calls), 2)
                self.assertTrue(solver.calls[1].is_edit)
                self.assertEqual(solver.calls[1].task_id, "p2grp_50")
                runner.store.close()

        asyncio.run(_run())

    def test_rapid_edits_coalesce_in_debounce_bucket(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                runner, client, solver = _make_runner(Path(tmp))
                runner._register_handlers()
                edit_handlers = [
                    (b, fn) for b, fn in client.handlers if isinstance(b, events.MessageEdited)
                ]
                on_bot_edited = edit_handlers[0][1]

                e1 = _make_msg(200, "New task: draft 1")
                e2 = _make_msg(200, "New task: final compute 123")
                await on_bot_edited(SimpleNamespace(message=e1, sender_id=222))
                await on_bot_edited(SimpleNamespace(message=e2, sender_id=222))
                await asyncio.sleep(0.06)

                self.assertEqual(len(solver.calls), 1)
                self.assertEqual(len(solver.calls[0].trigger_messages), 1)
                self.assertEqual(solver.calls[0].trigger_messages[0]["text"], "New task: final compute 123")
                runner.store.close()

        asyncio.run(_run())

    def test_prompts_keep_group_submission_rules_in_group_prompt(self) -> None:
        self.assertNotIn("GROUP SUBMISSION RULE", DM_SOLVER_SYSTEM_PROMPT)
        self.assertNotIn("/answer@tdsiitmbot", DM_SOLVER_SYSTEM_PROMPT)
        self.assertNotIn("wait_seconds(60)", DM_SOLVER_SYSTEM_PROMPT)
        self.assertIn("GROUP SUBMISSION RULES", GROUP_SOLVER_SYSTEM_PROMPT)
        self.assertIn("is_edit", DM_SOLVER_SYSTEM_PROMPT)
        self.assertIn("is_edit", GROUP_SOLVER_SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
