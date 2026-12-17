from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.config import Settings
from src.solver import SolveResult, TaskContext
from src.storage import StateStore
from src.telegram_runner import TelegramAgentRunner


def _make_message(
    msg_id: int,
    sender_id: int,
    text: str,
    age_seconds: float = 30.0,
    has_media: bool = False,
    filename: str | None = None,
):
    dt = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    file_obj = SimpleNamespace(name=filename, ext=".txt") if has_media else None
    return SimpleNamespace(
        id=msg_id,
        sender_id=sender_id,
        sender=None,
        raw_text=text,
        date=dt,
        media=object() if has_media else None,
        file=file_obj,
        buttons=None,
        reply_to_msg_id=None,
    )


class FakeTelethonClient:
    """Minimal async Telethon mock supporting history queries, media download, and startup/shutdown."""

    def __init__(
        self,
        bot_id: int = 999,
        me_id: int = 111,
        p2_group_id: int | None = None,
    ) -> None:
        self.bot_id = bot_id
        self.me_id = me_id
        self.p2_group_id = p2_group_id
        self.bot_entity = SimpleNamespace(id=bot_id, username="tdsiitmbot")
        self.group_entity = SimpleNamespace(id=p2_group_id, title="P2 Group") if p2_group_id is not None else None
        self.histories: dict[int, list] = {bot_id: []}
        if p2_group_id is not None:
            self.histories[p2_group_id] = []
        self.sent_messages: list[tuple] = []
        self.handlers: list = []

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def is_user_authorized(self) -> bool:
        return True

    async def get_me(self):
        return SimpleNamespace(id=self.me_id, username="student_user", first_name="Student", last_name="")

    async def get_dialogs(self, limit: int = 100):
        return []

    async def get_entity(self, target):
        if target == "tdsiitmbot" or target == self.bot_id:
            return self.bot_entity
        if self.group_entity is not None and target == self.p2_group_id:
            return self.group_entity
        raise ValueError(f"Unknown entity: {target}")

    def on(self, event_builder):
        def _decorator(fn):
            self.handlers.append(fn)
            return fn

        return _decorator

    async def get_messages(self, entity, limit: int = 20):
        msgs = self.histories.get(entity.id, [])
        # Telethon returns newest-first
        return list(reversed(msgs))[:limit]

    async def send_message(self, entity, message: str = "", reply_to=None):
        msg_id = 10000 + len(self.sent_messages) + 1
        self.sent_messages.append((entity, message, reply_to))
        return SimpleNamespace(id=msg_id)

    async def download_media(self, msg, file: str):
        path = Path(file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"attachment for msg {msg.id}", encoding="utf-8")
        return str(path)


class RecordingSolver:
    def __init__(self, delay_seconds: float = 0.0) -> None:
        self.calls: list[TaskContext] = []
        self.delay_seconds = delay_seconds

    async def solve(self, ctx: TaskContext) -> SolveResult:
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        self.calls.append(ctx)
        return SolveResult(summary=f"Solved {ctx.task_id}", sent_messages=[{"text": "42"}], turns_used=1)


def _build_runner(tmp_dir: Path, client: FakeTelethonClient, **setting_overrides):
    defaults = dict(
        tg_api_id=12345,
        tg_api_hash="hash_12345678",
        tg_string_session="",
        llm_api_key="llm_key_12345678",
        data_dir=tmp_dir / "data",
        workspaces_dir=tmp_dir / "workspaces",
        p2_group_id=client.p2_group_id,
    )
    defaults.update(setting_overrides)
    settings = Settings(**defaults)
    store = StateStore(settings.data_dir / "state.db")

    with patch("src.telegram_runner.TelegramClient", return_value=client):
        runner = TelegramAgentRunner(settings=settings, store=store)
    runner.client = client
    runner.me_id = client.me_id
    runner.me_name = "Student"
    runner.me_username = "student_user"
    runner.bot_entity = client.bot_entity
    runner.bot_id = client.bot_id
    runner.p2_group_entity = client.group_entity
    runner.p2_group_id = client.p2_group_id
    solver = RecordingSolver()
    runner.solver = solver
    return runner, store, solver


class CatchupTests(unittest.TestCase):
    def test_case1_and_case2_unprocessed_replayed_once_then_skipped_on_restart(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                client = FakeTelethonClient()
                client.histories[client.bot_id] = [
                    _make_message(101, client.bot_id, "New task: submit 42 within 5 minutes", age_seconds=45),
                ]
                runner, store, solver = _build_runner(Path(tmp), client)
                try:
                    # Case 1: first catch-up replays once and marks processed
                    await runner._catchup_missed_messages()
                    self.assertEqual(len(solver.calls), 1)
                    self.assertEqual([m["msg_id"] for m in solver.calls[0].trigger_messages], [101])
                    self.assertTrue(store.is_processed(client.bot_id, 101))
                    self.assertEqual(store.max_processed_msg_id(client.bot_id), 101)
                    self.assertTrue(
                        any("Startup catch-up replaying missed bot messages" in msg for _, msg, _ in client.sent_messages)
                    )

                    # Case 2: simulated restart skips already-processed message
                    runner2, _, solver2 = _build_runner(Path(tmp), client)
                    await runner2._catchup_missed_messages()
                    self.assertEqual(len(solver2.calls), 0)
                finally:
                    store.close()

        asyncio.run(_run())

    def test_case3_stale_message_skipped_even_on_empty_db(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                client = FakeTelethonClient()
                client.histories[client.bot_id] = [
                    _make_message(201, client.bot_id, "New task: old question", age_seconds=3600),
                ]
                runner, store, solver = _build_runner(Path(tmp), client, catchup_max_age_seconds=900)
                try:
                    await runner._catchup_missed_messages()
                    self.assertEqual(len(solver.calls), 0)
                    self.assertTrue(store.is_processed(client.bot_id, 201))
                finally:
                    store.close()

        asyncio.run(_run())

    def test_case4_already_answered_skipped_but_newer_bot_message_replayed(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                client = FakeTelethonClient()
                client.histories[client.bot_id] = [
                    _make_message(301, client.bot_id, "New task: first question", age_seconds=120),
                    _make_message(302, client.me_id, "My answer", age_seconds=90),
                    _make_message(303, client.bot_id, "New task: second question after reply", age_seconds=30),
                ]
                runner, store, solver = _build_runner(Path(tmp), client)
                try:
                    await runner._catchup_missed_messages()
                    self.assertEqual(len(solver.calls), 1)
                    self.assertEqual([m["msg_id"] for m in solver.calls[0].trigger_messages], [303])
                    self.assertTrue(store.is_processed(client.bot_id, 301))
                    self.assertTrue(store.is_processed(client.bot_id, 303))
                finally:
                    store.close()

        asyncio.run(_run())

    def test_case5_two_message_burst_passed_in_single_batch(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                client = FakeTelethonClient()
                client.histories[client.bot_id] = [
                    _make_message(
                        401,
                        client.bot_id,
                        "Here is the dataset.",
                        age_seconds=40,
                        has_media=True,
                        filename="data.csv",
                    ),
                    _make_message(402, client.bot_id, "New task: sum column x and submit", age_seconds=39),
                ]
                runner, store, solver = _build_runner(Path(tmp), client)
                try:
                    await runner._catchup_missed_messages()
                    self.assertEqual(len(solver.calls), 1)
                    ctx = solver.calls[0]
                    self.assertEqual([m["msg_id"] for m in ctx.trigger_messages], [401, 402])
                    self.assertEqual(ctx.attachments, ["attachments/data.csv"])
                    self.assertTrue(store.is_processed(client.bot_id, 401))
                    self.assertTrue(store.is_processed(client.bot_id, 402))
                finally:
                    store.close()

        asyncio.run(_run())

    def test_case6_paused_does_not_solve_or_mark_processed(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                client = FakeTelethonClient()
                client.histories[client.bot_id] = [
                    _make_message(501, client.bot_id, "New task: paused test", age_seconds=20),
                ]
                runner, store, solver = _build_runner(Path(tmp), client)
                try:
                    runner.paused = True
                    await runner._catchup_missed_messages()
                    self.assertEqual(len(solver.calls), 0)
                    self.assertFalse(store.is_processed(client.bot_id, 501))
                finally:
                    store.close()

        asyncio.run(_run())

    def test_case7_no_deadlock_with_chat_lock(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                client = FakeTelethonClient()
                client.histories[client.bot_id] = [
                    _make_message(601, client.bot_id, "New task: lock check", age_seconds=15),
                ]
                runner, store, solver = _build_runner(Path(tmp), client)
                try:
                    await asyncio.wait_for(runner._catchup_missed_messages(), timeout=2.0)
                    self.assertEqual(len(solver.calls), 1)
                    self.assertFalse(runner._chat_locks["bot"].locked())
                finally:
                    store.close()

        asyncio.run(_run())

    def test_group_catchup_ignores_human_messages_and_replays_bot_post(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                client = FakeTelethonClient(p2_group_id=-100999)
                client.histories[-100999] = [
                    _make_message(701, 555, "Hey everyone, human chat", age_seconds=60),
                    _make_message(702, client.bot_id, "Group task: reply with team code", age_seconds=25),
                    _make_message(703, 556, "Another human message", age_seconds=10),
                ]
                runner, store, solver = _build_runner(Path(tmp), client, group_auto_reply=True)
                try:
                    await runner._catchup_missed_messages()
                    self.assertEqual(len(solver.calls), 1)
                    ctx = solver.calls[0]
                    self.assertEqual(ctx.source_chat, "p2_group")
                    self.assertEqual([m["msg_id"] for m in ctx.trigger_messages], [702])
                    self.assertTrue(store.is_processed(-100999, 702))
                    self.assertFalse(store.is_processed(-100999, 701))
                finally:
                    store.close()

        asyncio.run(_run())

    def test_start_non_blocking_and_stop_cancels_catchup_task(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                client = FakeTelethonClient()
                client.histories[client.bot_id] = [
                    _make_message(801, client.bot_id, "New task: slow task", age_seconds=10),
                ]
                runner, store, _ = _build_runner(Path(tmp), client)
                slow_solver = RecordingSolver(delay_seconds=5.0)
                runner.solver = slow_solver
                try:
                    await asyncio.wait_for(runner.start(), timeout=1.0)
                    self.assertIsNotNone(runner._catchup_task)
                    await asyncio.sleep(0.05)
                    self.assertFalse(runner._catchup_task.done())
                    await asyncio.wait_for(runner.stop(), timeout=1.0)
                    self.assertTrue(runner._catchup_task.done())
                finally:
                    store.close()

        asyncio.run(_run())

    def test_config_catchup_env_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "TG_API_ID": "123",
                "TG_API_HASH": "hash_12345678",
                "TG_STRING_SESSION": "session_12345678",
                "LLM_API_KEY": "key_12345678",
                "DATA_DIR": tmp,
                "WORKSPACES_DIR": tmp,
                "CATCHUP_ENABLED": "false",
                "CATCHUP_MAX_AGE_SECONDS": "120",
                "CATCHUP_MESSAGE_LIMIT": "5",
            }
            with patch.dict(os.environ, env, clear=True):
                settings = Settings.from_env(env_file=None)
            self.assertFalse(settings.catchup_enabled)
            self.assertEqual(settings.catchup_max_age_seconds, 120)
            self.assertEqual(settings.catchup_message_limit, 5)


if __name__ == "__main__":
    unittest.main()
