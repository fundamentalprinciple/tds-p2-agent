"""
Offline dry-run simulator to test your LLM provider, Python execution tool, and retry behavior
WITHOUT touching Telegram. Uses LLM_BASE_URL, LLM_API_KEY, and LLM_MODEL from .env.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import Settings
from src.llm_client import LLMClient
from src.solver import AutonomousSolver, TaskContext


class MockTelegramBridge:
    """Simulates @tdsiitmbot rejecting the first answer if wrong, and accepting the exact answer."""

    def __init__(self, expected_answer: str) -> None:
        self.expected_answer = expected_answer
        self.bot_history: list[dict[str, Any]] = []
        self.group_history: list[dict[str, Any]] = [
            {
                "msg_id": 501,
                "sender": "Teammate A",
                "is_me": False,
                "is_bot": False,
                "text": "My secret multiplier for the P2 task is 7.",
                "buttons": [],
            }
        ]
        self._next_id = 100

    async def read_history(
        self,
        chat: str,
        limit: int = 15,
        download_media: bool = False,
        workspace_dir: Optional[Path] = None,
    ) -> list[dict[str, Any]]:
        src = self.bot_history if chat == "bot" else self.group_history
        return src[-limit:]

    async def send_message(
        self,
        chat: str,
        text: str,
        reply_to_msg_id: Optional[int] = None,
        file_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        self._next_id += 1
        msg_id = self._next_id
        entry = {"msg_id": msg_id, "sender": "ME", "is_me": True, "is_bot": False, "text": text, "buttons": []}
        print(f"\n>>> [OUTGOING -> {chat}] {text}")
        if chat == "bot":
            self.bot_history.append(entry)
            self._next_id += 1
            if self.expected_answer in text.strip():
                reply = "Correct! Answer accepted."
            else:
                reply = f"Incorrect. Expected exact integer value only (no extra text). Try again!"
            print(f"<<< [@tdsiitmbot MOCK] {reply}")
            self.bot_history.append(
                {"msg_id": self._next_id, "sender": "@tdsiitmbot", "is_me": False, "is_bot": True, "text": reply, "buttons": []}
            )
        else:
            self.group_history.append(entry)
        return {"status": "sent", "chat": chat, "msg_id": msg_id}

    async def click_button(self, chat: str, msg_id: int, button_text=None, row=None, col=None) -> dict[str, Any]:
        return {"status": "clicked", "button": button_text}


async def main() -> None:
    if Path(".env").exists():
        load_dotenv(".env")

    llm_key = os.getenv("LLM_API_KEY", "").strip()
    if not llm_key or llm_key.startswith("your_"):
        print("Set a real LLM_API_KEY in .env first to run the live-LLM dry run.")
        sys.exit(1)

    with tempfile.TemporaryDirectory() as tmpdir:
        ws = Path(tmpdir)
        csv_file = ws / "attachments" / "scores.csv"
        csv_file.parent.mkdir(parents=True, exist_ok=True)
        csv_file.write_text("item,value\na,12\nb,19\nc,25\nd,44\n", encoding="utf-8")
        # Sum = 100, multiplied by teammate's multiplier (7) in P2 group = 700
        expected = "700"

        settings = Settings(
            tg_api_id=12345,
            tg_api_hash="dummy_hash_for_dry_run",
            tg_string_session="dummy_session_for_dry_run",
            p2_group_id=-100999999,
            llm_base_url=os.getenv("LLM_BASE_URL", "https://aipipe.org/openrouter/v1"),
            llm_api_key=llm_key,
            llm_model=os.getenv("LLM_MODEL", "openai/gpt-4.1"),
            data_dir=ws / "data",
            workspaces_dir=ws,
        )

        bridge = MockTelegramBridge(expected_answer=expected)
        task_msg = {
            "msg_id": 1,
            "sender": "@tdsiitmbot",
            "is_me": False,
            "is_bot": True,
            "text": (
                "DRY RUN TASK (5 minutes deadline): Sum the 'value' column in attachments/scores.csv, "
                "multiply it by the secret multiplier posted by Teammate A in your P2 group, "
                "and reply to me with ONLY the final integer."
            ),
            "has_media": True,
            "media_filename": "scores.csv",
            "buttons": [],
        }
        bridge.bot_history.append(task_msg)

        solver = AutonomousSolver(settings=settings, llm_client=LLMClient(settings), telegram_bridge=bridge)
        result = await solver.solve(
            TaskContext(
                task_id="dry_run_1",
                source_chat="bot",
                trigger_messages=[task_msg],
                recent_history=[task_msg],
                attachments=["attachments/scores.csv"],
                workspace_dir=ws,
            )
        )
        print("\n=== DRY RUN RESULT ===")
        print(f"Turns used: {result.turns_used}")
        print(f"Summary: {result.summary}")


if __name__ == "__main__":
    asyncio.run(main())
