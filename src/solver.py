from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .config import Settings
from .llm_client import LLMClient
from .prompts import DM_SOLVER_SYSTEM_PROMPT, GROUP_SOLVER_SYSTEM_PROMPT
from .storage import StateStore
from .tools import TOOL_DEFINITIONS, TelegramBridge, ToolExecutor

logger = logging.getLogger(__name__)


@dataclass
class TaskContext:
    task_id: str
    source_chat: str  # "bot" or "p2_group"
    trigger_messages: list[dict[str, Any]]
    recent_history: list[dict[str, Any]]
    attachments: list[str]
    workspace_dir: Path
    attempt_number: int = 1
    student_identity: str = ""
    recorded_answers: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class SolveResult:
    summary: str
    sent_messages: list[dict[str, Any]] = field(default_factory=list)
    turns_used: int = 0
    timed_out: bool = False


def explicit_deadline_seconds(text: str) -> int | None:
    """Return the explicit deadline in seconds if the text names one (e.g., '10 minutes')."""
    lower = text.lower()
    min_match = re.search(r"\b(\d{1,3})\s*(?:min|mins|minute|minutes)\b", lower)
    if min_match:
        mins = int(min_match.group(1))
        if 1 <= mins <= 60:
            return mins * 60
    sec_match = re.search(r"\b(\d{2,4})\s*(?:sec|secs|second|seconds)\b", lower)
    if sec_match:
        secs = int(sec_match.group(1))
        if 20 <= secs <= 3600:
            return secs
    return None


def estimate_deadline_seconds(text: str, default_seconds: int) -> int:
    """Detect short explicit deadlines (e.g., '5 minutes', '10 mins', '90 seconds') in task text."""
    lower = text.lower()
    min_match = re.search(r"\b(\d{1,3})\s*(?:min|mins|minute|minutes)\b", lower)
    if min_match:
        mins = int(min_match.group(1))
        if 1 <= mins <= 60:
            return max(30, mins * 60 - 20)
    sec_match = re.search(r"\b(\d{2,4})\s*(?:sec|secs|second|seconds)\b", lower)
    if sec_match:
        secs = int(sec_match.group(1))
        if 20 <= secs <= 3600:
            return max(20, secs - 10)
    return default_seconds


def serialize_assistant_message(msg: Any) -> dict[str, Any]:
    """Preserve provider fields such as Gemini 4 thought_signature/extra_content across turns."""
    if hasattr(msg, "model_dump"):
        dumped = msg.model_dump(exclude_none=True)
        dumped.setdefault("role", "assistant")
        return dumped

    assistant_msg: dict[str, Any] = {
        "role": "assistant",
        "content": getattr(msg, "content", None) or "",
    }
    extra_content = getattr(msg, "extra_content", None)
    if extra_content is not None:
        assistant_msg["extra_content"] = extra_content

    tool_calls = getattr(msg, "tool_calls", None)
    if tool_calls:
        serialized_calls = []
        for tc in tool_calls:
            if hasattr(tc, "model_dump"):
                serialized_calls.append(tc.model_dump(exclude_none=True))
            else:
                tc_dict: dict[str, Any] = {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                tc_extra = getattr(tc, "extra_content", None)
                if tc_extra is not None:
                    tc_dict["extra_content"] = tc_extra
                serialized_calls.append(tc_dict)
        assistant_msg["tool_calls"] = serialized_calls
    return assistant_msg


class AutonomousSolver:
    """ReAct tool-calling solver loop with self-verification, deadline awareness, and feedback checking."""

    def __init__(
        self,
        settings: Settings,
        llm_client: LLMClient,
        telegram_bridge: TelegramBridge,
        store: Optional[StateStore] = None,
    ) -> None:
        self.settings = settings
        self.llm_client = llm_client
        self.telegram_bridge = telegram_bridge
        self.store = store

    async def solve(self, ctx: TaskContext) -> SolveResult:
        system_prompt = (
            DM_SOLVER_SYSTEM_PROMPT if ctx.source_chat == "bot" else GROUP_SOLVER_SYSTEM_PROMPT
        )
        combined_text = "\n".join(str(m.get("text", "")) for m in ctx.trigger_messages)
        soft_budget = estimate_deadline_seconds(combined_text, self.settings.task_soft_timeout_seconds)
        start_time = time.monotonic()

        executor = ToolExecutor(
            workspace_dir=ctx.workspace_dir,
            settings=self.settings,
            telegram_bridge=self.telegram_bridge,
            llm_client=self.llm_client,
            store=self.store,
            task_id=ctx.task_id,
            start_time=start_time,
            soft_budget=soft_budget,
        )

        recorded_answers = list(ctx.recorded_answers)
        if not recorded_answers and self.store is not None:
            recorded_answers = [
                r.to_dict()
                for r in self.store.find_recorded_answers(
                    limit=10, max_age_seconds=21600, include_rejected=True
                )
            ]

        user_payload = {
            "task_id": ctx.task_id,
            "source_chat": ctx.source_chat,
            "attempt_number": ctx.attempt_number,
            "student_identity": ctx.student_identity,
            "p2_group_configured": self.settings.p2_group_id is not None,
            "soft_time_budget_seconds": soft_budget,
            "downloaded_attachments_in_workspace": ctx.attachments,
            "recorded_answers": recorded_answers,
            "new_incoming_messages": ctx.trigger_messages,
            "recent_chat_context": ctx.recent_history,
        }

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": (
                    "A new Telegram event arrived. Inspect the payload below, use tools as needed, "
                    "verify your answer with code before submitting, send the reply if action is required, "
                    "wait briefly and check @tdsiitmbot feedback to retry if rejected, then give a concise final summary.\n\n"
                    + json.dumps(user_payload, ensure_ascii=False, indent=2)
                ),
            },
        ]

        turns_used = 0
        timed_out = False
        final_summary = "No response produced."
        empty_retries = 0

        for turn in range(1, self.settings.max_tool_turns + 1):
            turns_used = turn
            elapsed = int(time.monotonic() - start_time)
            remaining = soft_budget - elapsed

            if remaining <= 0:
                timed_out = True
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "URGENT DEADLINE REACHED: Immediately submit your best verified answer via "
                            "telegram_send_message if you have not already submitted, then finish."
                        ),
                    }
                )
            elif remaining <= 35 and turn > 1:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"TIME WARNING: Only ~{remaining}s remain in the soft budget. "
                            "Finish verification and submit your answer now."
                        ),
                    }
                )

            response = await self.llm_client.chat_with_tools(messages=messages, tools=TOOL_DEFINITIONS)
            choice = response.choices[0]
            msg = choice.message
            tool_calls = getattr(msg, "tool_calls", None) or []
            content_text = (getattr(msg, "content", None) or "").strip()

            # Guard against occasional empty stop turns from malformed tool calls on thinking models
            if not tool_calls and not content_text and empty_retries < 2:
                empty_retries += 1
                logger.warning("[%s] Empty turn on turn %d; nudging model to continue.", ctx.task_id, turn)
                messages.append(
                    {
                        "role": "user",
                        "content": "Your previous turn returned empty output. Call a tool or provide your final summary now.",
                    }
                )
                continue

            messages.append(serialize_assistant_message(msg))

            if not tool_calls:
                final_summary = content_text or "Completed."
                break

            for tc in tool_calls:
                tool_name = tc.function.name
                logger.info("[%s] Turn %d calling tool: %s", ctx.task_id, turn, tool_name)
                tool_output = await executor.execute(tool_name, tc.function.arguments)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tool_name,
                        "content": tool_output,
                    }
                )

            if timed_out:
                final_summary = "Stopped after soft deadline wrap-up."
                break
        else:
            final_summary = f"Reached max tool turns ({self.settings.max_tool_turns})."

        return SolveResult(
            summary=final_summary,
            sent_messages=executor.sent_messages,
            turns_used=turns_used,
            timed_out=timed_out,
        )
