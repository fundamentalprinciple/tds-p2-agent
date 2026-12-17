from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.config import Settings
from src.prompts import DM_SOLVER_SYSTEM_PROMPT, GROUP_SOLVER_SYSTEM_PROMPT
from src.solver import AutonomousSolver, TaskContext
from src.storage import StateStore
from src.telegram_runner import TelegramAgentRunner
from src.tools import ToolExecutor, extract_answer_command


class FakeMsg:
    def __init__(
        self,
        msg_id: int,
        sender_id: int,
        text: str,
        media=None,
        buttons=None,
    ) -> None:
        self.id = msg_id
        self.sender_id = sender_id
        self.raw_text = text
        self.media = media
        self.buttons = buttons
        self.sender = None
        self.date = None
        self.reply_to_msg_id = None
        self.file = None


class RecordingBridge:
    def __init__(self, history_by_chat=None) -> None:
        self.history_by_chat = history_by_chat or {"bot": [], "p2_group": []}
        self.sent: list[tuple[str, str, int | None]] = []

    async def read_history(self, chat: str, limit: int = 15, download_media: bool = False, workspace_dir=None):
        return list(self.history_by_chat.get(chat, []))[-limit:]

    async def send_message(self, chat: str, text: str, reply_to_msg_id=None, file_path=None):
        self.sent.append((chat, text, reply_to_msg_id))
        return {"status": "sent", "chat": chat, "msg_id": len(self.sent) + 100}

    async def click_button(self, chat: str, msg_id: int, button_text=None, row=None, col=None):
        return {"status": "clicked"}


def _make_settings(base: Path) -> Settings:
    return Settings(
        tg_api_id=1,
        tg_api_hash="hash_12345678",
        tg_string_session="session_12345678",
        llm_api_key="key_12345678",
        p2_group_id=-100123456789,
        data_dir=base / "data",
        workspaces_dir=base / "workspaces",
        notify_saved_messages=False,
    )


class AgreementAndRecordedAnswersTests(unittest.TestCase):
    def test_storage_backward_compat_and_recorded_answers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Simulate a pre-existing DB without recorded_answers or deadline_at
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
                """
            )
            conn.commit()
            conn.close()

            store = StateStore(db_path)
            rec = store.record_answer(
                "  Agree-Round-1 ",
                "blue",
                status="agreed",
                source="p2_group",
                task_id="bot_10",
                notes="3/3 agreed",
            )
            self.assertEqual(rec.answer_key, "agree-round-1")
            self.assertEqual(rec.answer_value, "blue")
            self.assertEqual(rec.status, "agreed")

            fetched = store.get_recorded_answer("agree-round-1")
            self.assertIsNotNone(fetched)
            assert fetched is not None
            self.assertEqual(fetched.answer_value, "blue")

            # Mark rejected -> excluded by default, visible when include_rejected=True
            updated = store.update_task_answers_status("bot_10", "rejected", from_statuses=("agreed",))
            self.assertEqual(updated, 1)
            self.assertIsNone(store.get_recorded_answer("agree-round-1"))
            rejected = store.get_recorded_answer("agree-round-1", include_rejected=True)
            self.assertIsNotNone(rejected)
            assert rejected is not None
            self.assertEqual(rejected.status, "rejected")

            # Query search
            matches = store.find_recorded_answers("agree", include_rejected=True)
            self.assertEqual(len(matches), 1)
            store.close()

    def test_extract_answer_command_and_duplicate_submission_guards(self) -> None:
        self.assertEqual(
            extract_answer_command("/answer@tdsiitmbot agree-42 option-b"),
            ("agree-42", "option-b"),
        )
        self.assertEqual(
            extract_answer_command("/answer my-slug 123.45"),
            ("my-slug", "123.45"),
        )
        self.assertIsNone(extract_answer_command("hello group"))

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                settings = _make_settings(base)
                store = StateStore(base / "state.db")
                bridge = RecordingBridge()
                executor = ToolExecutor(
                    workspace_dir=base / "ws",
                    settings=settings,
                    telegram_bridge=bridge,
                    llm_client=SimpleNamespace(),
                    store=store,
                    task_id="bot_50",
                )

                # First send succeeds and persists as submitted
                res1 = json.loads(
                    await executor.execute(
                        "telegram_send_message",
                        {"chat": "bot", "text": "/answer agree-42 blue"},
                    )
                )
                self.assertEqual(res1["status"], "sent")
                self.assertEqual(len(bridge.sent), 1)
                saved = store.get_recorded_answer("agree-42")
                self.assertIsNotNone(saved)
                assert saved is not None
                self.assertEqual(saved.status, "submitted")

                # Identical send in the same solve is skipped
                res2 = json.loads(
                    await executor.execute(
                        "telegram_send_message",
                        {"chat": "bot", "text": "/answer agree-42 blue"},
                    )
                )
                self.assertEqual(res2["status"], "skipped_duplicate")
                self.assertEqual(len(bridge.sent), 1)

                # Sending to p2_group when only 'submitted' (not confirmed) IS allowed (e.g. "Submit in your P2 group.")
                executor2 = ToolExecutor(
                    workspace_dir=base / "ws",
                    settings=settings,
                    telegram_bridge=bridge,
                    llm_client=SimpleNamespace(),
                    store=store,
                    task_id="bot_50",
                )
                res3 = json.loads(
                    await executor2.execute(
                        "telegram_send_message",
                        {"chat": "p2_group", "text": "/answer@tdsiitmbot agree-42 blue"},
                    )
                )
                self.assertEqual(res3["status"], "sent")
                self.assertEqual(len(bridge.sent), 2)

                # Once confirmed, a new solve must not spam the exact same submission
                store.update_recorded_answer_status("agree-42", "confirmed")
                executor3 = ToolExecutor(
                    workspace_dir=base / "ws",
                    settings=settings,
                    telegram_bridge=bridge,
                    llm_client=SimpleNamespace(),
                    store=store,
                    task_id="bot_51",
                )
                res4 = json.loads(
                    await executor3.execute(
                        "telegram_send_message",
                        {"chat": "p2_group", "text": "/answer@tdsiitmbot agree-42 blue"},
                    )
                )
                self.assertEqual(res4["status"], "skipped_already_recorded")
                self.assertEqual(len(bridge.sent), 2)

                # record_answer & get_recorded_answer tools work directly
                rec_out = json.loads(
                    await executor3.execute(
                        "record_answer",
                        {"key": "consensus-2", "value": "7", "status": "agreed", "notes": "majority"},
                    )
                )
                self.assertEqual(rec_out["status"], "ok")
                get_out = json.loads(
                    await executor3.execute("get_recorded_answer", {"key": "consensus-2"})
                )
                self.assertTrue(get_out["found"])
                self.assertEqual(get_out["recorded_answer"]["answer_value"], "7")
                store.close()

        asyncio.run(_run())

    def test_wait_seconds_bounded_and_unchanged_history_flagged(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                settings = _make_settings(base)
                bridge = RecordingBridge(
                    history_by_chat={
                        "p2_group": [{"msg_id": 10, "sender": "Alice", "text": "waiting..."}],
                        "bot": [],
                    }
                )
                executor = ToolExecutor(
                    workspace_dir=base / "ws",
                    settings=settings,
                    telegram_bridge=bridge,
                    llm_client=SimpleNamespace(),
                )

                with patch("src.tools.asyncio.sleep", new=AsyncMock()) as mock_sleep:
                    # Consecutive waits stop after MAX_CONSECUTIVE_WAITS (2)
                    w1 = json.loads(await executor.execute("wait_seconds", {"seconds": 15}))
                    w2 = json.loads(await executor.execute("wait_seconds", {"seconds": 15}))
                    w3 = json.loads(await executor.execute("wait_seconds", {"seconds": 15}))
                    self.assertEqual(w1["waited_seconds"], 15)
                    self.assertEqual(w2["waited_seconds"], 15)
                    self.assertTrue(w3["limit_reached"])
                    self.assertEqual(w3["waited_seconds"], 0)
                    self.assertEqual(mock_sleep.await_count, 2)

                    # Interleave history reads -> hits MAX_WAITS_PER_SOLVE (4)
                    h1 = json.loads(await executor.execute("telegram_read_history", {"chat": "p2_group"}))
                    self.assertNotIn("unchanged", h1)
                    w4 = json.loads(await executor.execute("wait_seconds", {"seconds": 10}))
                    self.assertEqual(w4["waited_seconds"], 10)

                    h2 = json.loads(await executor.execute("telegram_read_history", {"chat": "p2_group"}))
                    self.assertTrue(h2["unchanged"])
                    self.assertEqual(h2["unchanged_reads"], 1)
                    w5 = json.loads(await executor.execute("wait_seconds", {"seconds": 10}))
                    self.assertEqual(w5["waited_seconds"], 10)

                    h3 = json.loads(await executor.execute("telegram_read_history", {"chat": "p2_group"}))
                    self.assertTrue(h3["unchanged"])
                    self.assertEqual(h3["unchanged_reads"], 2)
                    self.assertIn("Do not keep polling", h3["note"])

                    # 5th wait must refuse to sleep
                    w6 = json.loads(await executor.execute("wait_seconds", {"seconds": 10}))
                    self.assertTrue(w6["limit_reached"])
                    self.assertEqual(mock_sleep.await_count, 4)

        asyncio.run(_run())

    def test_runner_already_recorded_confirmation_and_rejection_flows(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                settings = _make_settings(base)
                store = StateStore(base / "state.db")

                runner = TelegramAgentRunner.__new__(TelegramAgentRunner)
                runner.settings = settings
                runner.store = store
                runner.me_id = 1
                runner.me_username = "student"
                runner.me_name = "Student"
                runner.bot_id = 999
                runner.p2_group_id = settings.p2_group_id
                runner._chat_locks = {"bot": asyncio.Lock(), "p2_group": asyncio.Lock()}
                runner._notify_saved_messages = AsyncMock()
                runner.read_history = AsyncMock(return_value=[])
                runner._download_batch_media = AsyncMock(return_value=[])
                runner._serialize_message = lambda m: {"msg_id": m.id, "text": m.raw_text}

                solve_calls: list[TaskContext] = []

                async def fake_solve(ctx: TaskContext):
                    solve_calls.append(ctx)
                    return SimpleNamespace(summary="ok", sent_messages=[], turns_used=1, timed_out=False)

                runner.solver = SimpleNamespace(solve=fake_solve)

                # 1. Existing task with submitted answer -> bot says "already recorded"
                store.create_or_get_task("bot_10", "bot", 10, base / "ws10")
                store.record_answer("agree-1", "alpha", status="submitted", source="bot", task_id="bot_10")
                await runner._process_bot_batch(
                    [FakeMsg(11, 999, "Your answer for agree-1 is already recorded.")]
                )
                self.assertEqual(len(solve_calls), 0)
                rec = store.get_recorded_answer("agree-1")
                self.assertIsNotNone(rec)
                assert rec is not None
                self.assertEqual(rec.status, "confirmed")
                task10 = store.get_latest_task("bot")
                self.assertIsNotNone(task10)
                assert task10 is not None
                self.assertEqual(task10.status, "completed")

                # 2. Even with NO active task, "already recorded: beta" skips solver and records confirmed
                await runner._process_bot_batch(
                    [FakeMsg(12, 999, "Answer for agree-2 is already recorded: beta")]
                )
                self.assertEqual(len(solve_calls), 0)
                rec2 = store.get_recorded_answer("agree-2")
                self.assertIsNotNone(rec2)
                assert rec2 is not None
                self.assertEqual(rec2.answer_value, "beta")
                self.assertEqual(rec2.status, "confirmed")

                # 3. Retry vs "Submit in your P2 group."
                store.create_or_get_task("bot_20", "bot", 20, base / "ws20")
                store.increment_attempt("bot_20", status="active")
                store.record_answer("slug-20", "42", status="submitted", source="bot", task_id="bot_20")

                # "Submit in your P2 group." should NOT reject '42'
                await runner._process_bot_batch([FakeMsg(21, 999, "Submit in your P2 group.")])
                self.assertEqual(len(solve_calls), 1)
                rec20 = store.get_recorded_answer("slug-20")
                self.assertIsNotNone(rec20)
                assert rec20 is not None
                self.assertEqual(rec20.status, "submitted")
                self.assertTrue(any(r["answer_key"] == "slug-20" for r in solve_calls[0].recorded_answers))

                # "Incorrect, try again." MUST mark '42' as rejected
                await runner._process_bot_batch([FakeMsg(22, 999, "Incorrect, try again.")])
                self.assertEqual(len(solve_calls), 2)
                self.assertIsNone(store.get_recorded_answer("slug-20"))
                rej20 = store.get_recorded_answer("slug-20", include_rejected=True)
                self.assertIsNotNone(rej20)
                assert rej20 is not None
                self.assertEqual(rej20.status, "rejected")

                # 4. P2 group non-actionable status is skipped; actionable agreement task launches solver
                await runner._process_group_batch([FakeMsg(30, 999, "Already recorded.")])
                self.assertEqual(len(solve_calls), 2)

                await runner._process_group_batch(
                    [FakeMsg(31, 999, "Agreement Game: Agree on one word and submit /answer@tdsiitmbot agree-3 <VALUE>")]
                )
                self.assertEqual(len(solve_calls), 3)
                self.assertEqual(solve_calls[2].source_chat, "p2_group")
                self.assertTrue(len(solve_calls[2].recorded_answers) >= 1)
                store.close()

        asyncio.run(_run())

    def test_solver_includes_recorded_answers_in_llm_payload(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                settings = _make_settings(base)
                store = StateStore(base / "state.db")
                store.record_answer("agree-9", "gamma", status="agreed", source="p2_group")

                captured_messages = []

                class InspectingLLM:
                    async def chat_with_tools(self, messages, tools, temperature=0.1):
                        captured_messages.extend(messages)
                        return SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    message=SimpleNamespace(content="Used recorded answer gamma", tool_calls=[])
                                )
                            ]
                        )

                solver = AutonomousSolver(
                    settings=settings,
                    llm_client=InspectingLLM(),
                    telegram_bridge=RecordingBridge(),
                    store=store,
                )
                res = await solver.solve(
                    TaskContext(
                        task_id="bot_99",
                        source_chat="bot",
                        trigger_messages=[{"msg_id": 99, "text": "Submit /answer agree-9 <VALUE>"}],
                        recent_history=[],
                        attachments=[],
                        workspace_dir=base / "ws99",
                    )
                )
                self.assertIn("gamma", res.summary)
                user_msg = captured_messages[1]["content"]
                self.assertIn("agree-9", user_msg)
                self.assertIn("gamma", user_msg)
                store.close()

        asyncio.run(_run())

    def test_prompts_have_group_rules_and_no_unbounded_wait(self) -> None:
        self.assertIn("/answer@tdsiitmbot <task-slug> <VALUE>", GROUP_SOLVER_SYSTEM_PROMPT)
        self.assertIn("GROUP SUBMISSION RULE", GROUP_SOLVER_SYSTEM_PROMPT)
        self.assertIn("record_answer", GROUP_SOLVER_SYSTEM_PROMPT)
        self.assertIn("get_recorded_answer", GROUP_SOLVER_SYSTEM_PROMPT)
        self.assertNotIn("wait_seconds(60)", DM_SOLVER_SYSTEM_PROMPT)
        self.assertNotIn("wait_seconds(60)", GROUP_SOLVER_SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
