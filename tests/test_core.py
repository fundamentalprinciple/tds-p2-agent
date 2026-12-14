from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.config import Settings
from src.llm_client import LLMClient
from src.security import (
    check_shell_command_safe,
    redact_secrets,
    resolve_workspace_path,
    sanitized_subprocess_env,
)
from src.solver import (
    AutonomousSolver,
    TaskContext,
    estimate_deadline_seconds,
    serialize_assistant_message,
)
from src.storage import StateStore
from src.tools import ToolExecutor


class FakeLLMClient:
    """Deterministic multi-turn mock LLM that computes via Python, submits a wrong answer,
    checks bot feedback, recalculates, and submits the right answer."""

    def __init__(self) -> None:
        self.step = 0

    async def chat_with_tools(self, messages, tools, temperature=0.1):
        self.step += 1
        if self.step == 1:
            return self._tool_response(
                "tc_1",
                "run_python",
                {"code": "import csv\nwith open('nums.csv') as f:\n    vals=[int(r['n']) for r in csv.DictReader(f)]\nprint(sum(vals))"},
            )
        if self.step == 2:
            return self._tool_response("tc_2", "telegram_send_message", {"chat": "bot", "text": "999"})
        if self.step == 3:
            return self._tool_response("tc_3", "telegram_read_history", {"chat": "bot", "limit": 5})
        if self.step == 4:
            return self._tool_response("tc_4", "telegram_send_message", {"chat": "bot", "text": "60"})
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Verified and accepted: 60", tool_calls=[]))]
        )

    @staticmethod
    def _tool_response(tc_id: str, name: str, args: dict):
        tc = SimpleNamespace(
            id=tc_id,
            function=SimpleNamespace(name=name, arguments=json.dumps(args)),
            extra_content={"google": {"thought_signature": "sig_123"}},
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))]
        )


class FakeBridge:
    def __init__(self) -> None:
        self.bot_msgs = [{"msg_id": 1, "sender": "@tdsiitmbot", "text": "Sum nums.csv"}]
        self.sent = []

    async def read_history(self, chat: str, limit: int = 15, download_media: bool = False, workspace_dir=None):
        return self.bot_msgs[-limit:]

    async def send_message(self, chat: str, text: str, reply_to_msg_id=None, file_path=None):
        self.sent.append((chat, text))
        if text.strip() == "60":
            self.bot_msgs.append({"msg_id": len(self.bot_msgs) + 1, "sender": "@tdsiitmbot", "text": "Correct!"})
        else:
            self.bot_msgs.append(
                {"msg_id": len(self.bot_msgs) + 1, "sender": "@tdsiitmbot", "text": "Incorrect, try again."}
            )
        return {"status": "sent", "chat": chat, "msg_id": len(self.bot_msgs)}

    async def click_button(self, chat: str, msg_id: int, button_text=None, row=None, col=None):
        return {"status": "clicked"}


class CoreAgentTests(unittest.TestCase):
    def test_security_redaction_and_sandboxing(self) -> None:
        secret = "SUPER_SECRET_SESSION_STRING_12345"
        self.assertEqual(
            redact_secrets(f"leak: {secret}", [secret]),
            "leak: [REDACTED_SECRET]",
        )
        ok, _ = check_shell_command_safe("cat .env")
        self.assertFalse(ok)
        ok2, _ = check_shell_command_safe("ls -la")
        self.assertTrue(ok2)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            with self.assertRaises(PermissionError):
                resolve_workspace_path(ws, "../../etc/passwd")
            valid = resolve_workspace_path(ws, "sub/file.txt")
            self.assertTrue(str(valid).startswith(str(ws.resolve())))

        os.environ["TG_STRING_SESSION"] = secret
        try:
            env = sanitized_subprocess_env()
            self.assertNotIn("TG_STRING_SESSION", env)
        finally:
            os.environ.pop("TG_STRING_SESSION", None)

    def test_storage_dedup_and_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            self.assertFalse(store.is_processed(111, 22))
            store.mark_processed(111, 22)
            self.assertTrue(store.is_processed(111, 22))

            task = store.create_or_get_task("bot_22", "bot", 22, Path(tmp))
            self.assertEqual(task.attempts, 0)
            self.assertEqual(store.increment_attempt("bot_22"), 1)
            self.assertEqual(store.increment_attempt("bot_22"), 2)
            active = store.get_latest_active_task("bot")
            self.assertIsNotNone(active)
            assert active is not None
            self.assertEqual(active.attempts, 2)
            store.close()

    def test_deadline_parser(self) -> None:
        self.assertEqual(estimate_deadline_seconds("Submit within 5 minutes", 240), 280)
        self.assertEqual(estimate_deadline_seconds("You have 90 seconds", 240), 80)
        self.assertEqual(estimate_deadline_seconds("No deadline mentioned", 240), 240)

    def test_gemini4_compatibility_and_thought_signature(self) -> None:
        tc = SimpleNamespace(
            id="call_1",
            function=SimpleNamespace(name="run_python", arguments='{"code":"print(1)"}'),
            extra_content={"google": {"thought_signature": "abc_sig"}},
        )
        msg = SimpleNamespace(content="", tool_calls=[tc], extra_content={"google": {"thought_signature": "msg_sig"}})
        dumped = serialize_assistant_message(msg)
        self.assertEqual(dumped["extra_content"]["google"]["thought_signature"], "msg_sig")
        self.assertEqual(dumped["tool_calls"][0]["extra_content"]["google"]["thought_signature"], "abc_sig")

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                tg_api_id=1,
                tg_api_hash="hash_12345678",
                tg_string_session="session_12345678",
                llm_api_key="key_12345678",
                llm_model="gemini-4-neon",
                llm_reasoning_effort="medium",
                data_dir=Path(tmp),
                workspaces_dir=Path(tmp),
            )
            client = LLMClient.__new__(LLMClient)
            client.settings = settings
            kwargs = client._build_kwargs(
                model="gemini-4-neon",
                messages=[{"role": "user", "content": "hi"}],
                temperature=0.1,
                max_tokens=150,
            )
            self.assertNotIn("temperature", kwargs)
            self.assertNotIn("max_tokens", kwargs)
            self.assertEqual(kwargs["reasoning_effort"], "medium")

    def test_solver_python_and_retry_loop(self) -> None:
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                (ws / "nums.csv").write_text("n\n10\n20\n30\n", encoding="utf-8")
                settings = Settings(
                    tg_api_id=1,
                    tg_api_hash="secret_hash_abcdef",
                    tg_string_session="secret_session_abcdef",
                    llm_api_key="secret_llm_key_abcdef",
                    data_dir=ws / "data",
                    workspaces_dir=ws,
                )
                bridge = FakeBridge()
                solver = AutonomousSolver(settings=settings, llm_client=FakeLLMClient(), telegram_bridge=bridge)
                res = await solver.solve(
                    TaskContext(
                        task_id="test_1",
                        source_chat="bot",
                        trigger_messages=bridge.bot_msgs[:1],
                        recent_history=bridge.bot_msgs[:1],
                        attachments=["nums.csv"],
                        workspace_dir=ws,
                    )
                )
                self.assertEqual(len(bridge.sent), 2)
                self.assertEqual(bridge.sent[0], ("bot", "999"))
                self.assertEqual(bridge.sent[1], ("bot", "60"))
                self.assertIn("60", res.summary)

                executor = ToolExecutor(ws, settings, bridge, FakeLLMClient())
                out = await executor.execute(
                    "run_python",
                    {"code": "import os; print(os.getenv('TG_STRING_SESSION', 'SAFE'))"},
                )
                self.assertIn("SAFE", out)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
