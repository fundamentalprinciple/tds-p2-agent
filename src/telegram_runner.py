from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.custom.message import Message

from .config import Settings
from .llm_client import LLMClient
from .security import redact_secrets
from .solver import AutonomousSolver, TaskContext, explicit_deadline_seconds
from .storage import StateStore

logger = logging.getLogger(__name__)

# Patterns indicating @tdsiitmbot confirmed completion or non-actionable status
COMPLETION_PATTERNS = re.compile(
    r"\b(correct|accepted|well done|passed|recorded|submitted successfully|"
    r"notifications?\s+(are\s+)?(enabled|turned\s+on|on|disabled|off)|"
    r"already\s+submitted|agent\s+is\s+ready|ready\s+to\s+receive|task\s+(completed|closed|ended))\b",
    re.IGNORECASE,
)

# Patterns indicating an answer is already recorded / submitted / locked in
ALREADY_RECORDED_PATTERNS = re.compile(
    r"\b(already\s+(?:been\s+)?(?:recorded|submitted|answered|registered|locked(?:\s+in)?)|"
    r"answer\s+(?:is\s+|has\s+)?already\s+(?:been\s+)?recorded|"
    r"duplicate\s+submission)\b",
    re.IGNORECASE,
)

_RECORDED_KEY_VALUE_RE = re.compile(
    r"(?:answer|value)\s+(?:for\s+)?[`'\"]?([a-z0-9][a-z0-9_-]{1,59})[`'\"]?\s+"
    r"(?:is\s+)?(?:already\s+)?(?:recorded|confirmed)\s*(?::|as|=)\s*[`'\"]?([^\n`'\"]{1,120})",
    re.IGNORECASE,
)

# Patterns indicating a message really is a new task (has a submission instruction)
NEW_TASK_PATTERNS = re.compile(
    r"(/test_agent|within\s+\d+\s*min|\bmarks?\b|write this exact line|"
    r"\bsubmit\b|\bnew task\b|\bdeadline\b|\bquestion\b|"
    r"\b(reply|respond|send)\b[^\n]{0,40}\bwith\b)",
    re.IGNORECASE,
)

# Patterns indicating @tdsiitmbot wants a retry / correction
RETRY_PATTERNS = re.compile(
    r"\b(incorrect|wrong|try\s+again|invalid|mismatch|not\s+quite|failed|retry|error\s+in\s+your\s+answer)\b",
    re.IGNORECASE,
)

# Bot replies that ask the solver to submit in the P2 group
SUBMIT_IN_GROUP_PATTERNS = re.compile(
    r"^\s*(?:please\s+)?submit\b[^\n]{0,40}\bp2\s*group\b[.!]?\s*$",
    re.IGNORECASE,
)

# Bot result/status messages that are not new tasks
RESULT_PATTERNS = re.compile(
    r"\b(marks?\s+added|no\s+answer\s+was\s+received|game\s+or\s+action\s+is\s+unavailable|unavailable\s+here)\b",
    re.IGNORECASE,
)

# How long the same task text is treated as a duplicate
DUPLICATE_TASK_WINDOW_SECONDS = 1800


def _extract_buttons(msg: Message) -> list[list[str]]:
    if not msg.buttons:
        return []
    rows: list[list[str]] = []
    for row in msg.buttons:
        rows.append([btn.text for btn in row])
    return rows


def _sanitize_filename(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return clean or "attachment.bin"


@dataclass
class _DebounceBucket:
    messages: list[Message] = field(default_factory=list)
    timer_task: Optional[asyncio.Task[Any]] = None


class TelegramAgentRunner:
    """24/7 Telethon userbot connecting @tdsiitmbot, P2 group, Saved Messages, and AutonomousSolver."""

    def __init__(self, settings: Settings, store: StateStore) -> None:
        self.settings = settings
        self.store = store
        self.llm = LLMClient(settings)
        self.solver = AutonomousSolver(
            settings=settings,
            llm_client=self.llm,
            telegram_bridge=self,
            store=self.store,
        )

        self.client = TelegramClient(
            StringSession(settings.tg_string_session),
            settings.tg_api_id,
            settings.tg_api_hash,
            connection_retries=-1,
            retry_delay=5,
            auto_reconnect=True,
        )

        self.me_id: int = 0
        self.me_username: str = ""
        self.me_name: str = ""
        self.bot_entity: Any = None
        self.bot_id: int = 0
        self.p2_group_entity: Any = None
        self.p2_group_id: Optional[int] = settings.p2_group_id

        self.started_at: float = time.time()
        self.last_bot_activity_at: float = 0.0
        self._chat_locks: dict[str, asyncio.Lock] = {
            "bot": asyncio.Lock(),
            "p2_group": asyncio.Lock(),
        }
        self._buckets: dict[str, _DebounceBucket] = {}

    @property
    def paused(self) -> bool:
        return self.store.get_kv("paused", "false") == "true"

    @paused.setter
    def paused(self, value: bool) -> None:
        self.store.set_kv("paused", "true" if value else "false")

    @property
    def group_auto_reply(self) -> bool:
        default_str = "true" if self.settings.group_auto_reply else "false"
        return self.store.get_kv("group_auto_reply", default_str) == "true"

    @group_auto_reply.setter
    def group_auto_reply(self, value: bool) -> None:
        self.store.set_kv("group_auto_reply", "true" if value else "false")

    async def start(self) -> None:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError(
                "Telegram StringSession is not authorized or expired. "
                "Re-run `python scripts/generate_session.py` locally and update TG_STRING_SESSION."
            )

        me = await self.client.get_me()
        self.me_id = int(me.id)
        self.me_username = (me.username or "").strip()
        self.me_name = " ".join(p for p in [me.first_name, me.last_name] if p).strip()
        logger.info("Connected to Telegram as %s (@%s, id=%d)", self.me_name, self.me_username, self.me_id)

        # Warm entity cache (required for StringSession to resolve numeric group IDs)
        await self.client.get_dialogs(limit=100)

        # Resolve @tdsiitmbot
        self.bot_entity = await self.client.get_entity(self.settings.bot_username)
        self.bot_id = int(self.bot_entity.id)
        logger.info("Resolved target bot @%s (id=%d)", self.settings.bot_username, self.bot_id)

        # Resolve P2 group if configured
        if self.settings.p2_group_id is not None:
            try:
                self.p2_group_entity = await self.client.get_entity(self.settings.p2_group_id)
                self.p2_group_id = int(self.settings.p2_group_id)
                title = getattr(self.p2_group_entity, "title", str(self.p2_group_id))
                logger.info("Resolved P2 group '%s' (id=%d)", title, self.p2_group_id)
            except Exception as exc:
                logger.warning(
                    "Could not resolve P2_GROUP_ID=%s yet (%s). Run scripts/list_chats.py to verify.",
                    self.settings.p2_group_id,
                    exc,
                )

        self._register_handlers()

        if self.settings.auto_enable_bot_notifications and self.store.get_kv("sent_notify_on") != "true":
            await self.client.send_message(self.bot_entity, "/notifications on")
            self.store.set_kv("sent_notify_on", "true")
            logger.info("Sent '/notifications on' to @%s", self.settings.bot_username)

        await self._notify_saved_messages(
            f"TDS P2 Agent online.\n"
            f"Bot: @{self.settings.bot_username}\n"
            f"P2 Group: {self.p2_group_id or 'Not configured'}\n"
            f"Model: {self.settings.llm_model}\n"
            f"Send /help here in Saved Messages for remote controls."
        )

    async def run_until_disconnected(self) -> None:
        await self.client.run_until_disconnected()

    async def stop(self) -> None:
        for bucket in self._buckets.values():
            if bucket.timer_task and not bucket.timer_task.done():
                bucket.timer_task.cancel()
        await self.client.disconnect()

    def _register_handlers(self) -> None:
        @self.client.on(events.NewMessage(chats=[self.bot_entity], incoming=True))
        async def _on_bot_dm(event: events.NewMessage.Event) -> None:
            msg: Message = event.message
            if self.store.is_processed(self.bot_id, msg.id):
                return
            self.last_bot_activity_at = time.time()
            logger.info("Incoming message #%d from @%s", msg.id, self.settings.bot_username)
            self._schedule_debounced("bot", msg)

        if self.p2_group_entity is not None:
            @self.client.on(events.NewMessage(chats=[self.p2_group_entity], incoming=True))
            async def _on_p2_group(event: events.NewMessage.Event) -> None:
                msg: Message = event.message
                if msg.sender_id == self.me_id:
                    return
                group_chat_id = int(event.chat_id or self.p2_group_id or 0)
                if self.store.is_processed(group_chat_id, msg.id):
                    return
                self._schedule_debounced("p2_group", msg)

        @self.client.on(events.NewMessage(chats="me"))
        async def _on_saved_messages_cmd(event: events.NewMessage.Event) -> None:
            text = (event.raw_text or "").strip()
            if not text.startswith("/"):
                return
            await self._handle_control_command(text)

    def _schedule_debounced(self, chat_key: str, msg: Message) -> None:
        bucket = self._buckets.setdefault(chat_key, _DebounceBucket())
        bucket.messages.append(msg)
        if bucket.timer_task and not bucket.timer_task.done():
            bucket.timer_task.cancel()
        bucket.timer_task = asyncio.create_task(self._flush_after_debounce(chat_key))

    async def _flush_after_debounce(self, chat_key: str) -> None:
        try:
            await asyncio.sleep(self.settings.message_debounce_seconds)
        except asyncio.CancelledError:
            return

        bucket = self._buckets.get(chat_key)
        if not bucket or not bucket.messages:
            return
        batch = bucket.messages[:]
        bucket.messages.clear()

        if chat_key == "bot":
            await self._process_bot_batch(batch)
        elif chat_key == "p2_group":
            await self._process_group_batch(batch)

    async def _process_bot_batch(self, batch: list[Message]) -> None:
        if self.paused:
            logger.info("Agent is paused; skipping %d bot message(s).", len(batch))
            return

        async with self._chat_locks["bot"]:
            unprocessed = [m for m in batch if not self.store.is_processed(self.bot_id, m.id)]
            if not unprocessed:
                return

            combined_text = "\n".join((m.raw_text or "").strip() for m in unprocessed).strip()
            has_media = any(m.media is not None for m in unprocessed)
            has_buttons = any(bool(m.buttons) for m in unprocessed)

            # Check if this is purely a completion/confirmation message with no follow-up task
            active_task = self.store.get_latest_active_task("bot", max_age_seconds=1800)
            recent_task = self.store.get_latest_task("bot", max_age_seconds=1800)

            looks_like_explicit_new_task = bool(
                re.search(
                    r"(/test_agent|within\s+\d+\s*min|\bnew\s+task\b)",
                    combined_text,
                    re.IGNORECASE,
                )
            )
            if (
                not has_media
                and not has_buttons
                and ALREADY_RECORDED_PATTERNS.search(combined_text)
                and not RETRY_PATTERNS.search(combined_text)
                and not SUBMIT_IN_GROUP_PATTERNS.search(combined_text)
                and not looks_like_explicit_new_task
                and "?" not in combined_text
                and len(combined_text) < 400
            ):
                for m in unprocessed:
                    self.store.mark_processed(self.bot_id, m.id)
                target_task = active_task or recent_task
                target_task_id = target_task.task_id if target_task else ""
                self._confirm_recorded_answers_from_text(
                    combined_text, task_id=target_task_id, source="bot"
                )
                if target_task:
                    self.store.update_task_status(
                        target_task.task_id, "completed", combined_text[:200]
                    )
                logger.info(
                    "Bot reported already-recorded answer (%s): %s",
                    target_task_id or "no_active_task",
                    combined_text[:120],
                )
                await self._notify_saved_messages(
                    f"[{target_task_id or 'bot'}] @tdsiitmbot already recorded:\n{combined_text[:500]}"
                )
                return

            if (
                active_task
                and not has_media
                and not has_buttons
                and COMPLETION_PATTERNS.search(combined_text)
                and not RETRY_PATTERNS.search(combined_text)
                and "?" not in combined_text
                and len(combined_text) < 280
            ):
                for m in unprocessed:
                    self.store.mark_processed(self.bot_id, m.id)
                self._confirm_recorded_answers_from_text(
                    combined_text, task_id=active_task.task_id, source="bot"
                )
                self.store.update_task_status(active_task.task_id, "completed", combined_text[:200])
                logger.info("Bot confirmed task %s: %s", active_task.task_id, combined_text[:120])
                await self._notify_saved_messages(
                    f"[{active_task.task_id}] @tdsiitmbot update:\n{combined_text[:500]}"
                )
                return

            # Result/status replies (e.g., "Marks added: 0 / No answer was received") start no solver
            if (
                recent_task is not None
                and not has_media
                and not has_buttons
                and RESULT_PATTERNS.search(combined_text)
                and "?" not in combined_text
            ):
                for m in unprocessed:
                    self.store.mark_processed(self.bot_id, m.id)
                self.store.update_task_status(recent_task.task_id, "closed", combined_text[:200])
                logger.info("Bot result message for %s: %s", recent_task.task_id, combined_text[:120])
                await self._notify_saved_messages(
                    f"[{recent_task.task_id}] @tdsiitmbot result:\n{combined_text[:500]}"
                )
                return

            # Decide whether this continues an active retryable task or starts a new task
            is_retry = bool(
                active_task
                and (RETRY_PATTERNS.search(combined_text) or SUBMIT_IN_GROUP_PATTERNS.search(combined_text))
            )
            looks_like_new_task = bool(NEW_TASK_PATTERNS.search(combined_text))

            # A bot reply that is not a new task and not a retry request is just a status
            # or chit-chat reply. Start no solver for it, or the bot talks to itself forever.
            if not is_retry and recent_task is not None and not looks_like_new_task:
                for m in unprocessed:
                    self.store.mark_processed(self.bot_id, m.id)
                self.store.update_task_status(recent_task.task_id, "active", combined_text[:200])
                logger.info(
                    "Bot follow-up message for %s (no new task started): %s",
                    recent_task.task_id,
                    combined_text[:120],
                )
                await self._notify_saved_messages(
                    f"[{recent_task.task_id}] @tdsiitmbot message (no new task started):\n{combined_text[:500]}"
                )
                return

            if is_retry and active_task is not None:
                if active_task.deadline_at and time.time() > active_task.deadline_at:
                    for m in unprocessed:
                        self.store.mark_processed(self.bot_id, m.id)
                    self.store.update_task_status(active_task.task_id, "expired", combined_text[:200])
                    logger.info("Dropped retry for expired task %s", active_task.task_id)
                    await self._notify_saved_messages(
                        f"[{active_task.task_id}] Task deadline passed. Dropped retry: {combined_text[:200]}"
                    )
                    return
                if active_task.attempts >= self.settings.max_retry_attempts:
                    for m in unprocessed:
                        self.store.mark_processed(self.bot_id, m.id)
                    self.store.update_task_status(active_task.task_id, "max_retries", combined_text[:200])
                    await self._notify_saved_messages(
                        f"[{active_task.task_id}] Reached max retries ({self.settings.max_retry_attempts}). "
                        f"Last bot reply:\n{combined_text[:500]}"
                    )
                    return
                task_id = active_task.task_id
                workspace_dir = Path(active_task.workspace_dir)
                if RETRY_PATTERNS.search(combined_text):
                    self.store.update_task_answers_status(
                        task_id,
                        "rejected",
                        from_statuses=("submitted", "agreed", "recorded"),
                        notes=combined_text[:200],
                    )
                attempt_num = self.store.increment_attempt(task_id, status="retrying")
            else:
                normalized = re.sub(r"\s+", " ", combined_text).strip().lower()
                text_hash = hashlib.sha1(normalized.encode("utf-8")).hexdigest()
                last_hash = self.store.get_kv("last_bot_task_hash") or ""
                last_hash_at_raw = self.store.get_kv("last_bot_task_hash_at") or "0"
                try:
                    last_hash_at = float(last_hash_at_raw)
                except ValueError:
                    last_hash_at = 0.0
                if last_hash == text_hash and time.time() - last_hash_at < DUPLICATE_TASK_WINDOW_SECONDS:
                    for m in unprocessed:
                        self.store.mark_processed(self.bot_id, m.id)
                    logger.info(
                        "Skipped duplicate bot task message (%s): %s",
                        last_hash[:8],
                        combined_text[:120],
                    )
                    await self._notify_saved_messages(
                        f"Skipped duplicate task message (same text already handled):\n{combined_text[:300]}"
                    )
                    return

                root_id = unprocessed[0].id
                task_id = f"bot_{root_id}"
                workspace_dir = self.settings.workspaces_dir / task_id
                workspace_dir.mkdir(parents=True, exist_ok=True)
                explicit_secs = explicit_deadline_seconds(combined_text)
                deadline_at = time.time() + explicit_secs if explicit_secs else 0.0
                self.store.create_or_get_task(task_id, "bot", root_id, workspace_dir, deadline_at=deadline_at)
                attempt_num = self.store.increment_attempt(task_id, status="active")
                self.store.set_kv("last_bot_task_hash", text_hash)
                self.store.set_kv("last_bot_task_hash_at", str(time.time()))

            attachments = await self._download_batch_media(unprocessed, workspace_dir)
            trigger_payload = [self._serialize_message(m) for m in unprocessed]
            recent_history = await self.read_history("bot", limit=12, download_media=False)
            recorded_answers = [
                r.to_dict()
                for r in self.store.find_recorded_answers(
                    limit=10, max_age_seconds=21600, include_rejected=True
                )
            ]

            for m in unprocessed:
                self.store.mark_processed(self.bot_id, m.id)

            logger.info("Launching solver for %s (attempt %d)", task_id, attempt_num)
            try:
                result = await self.solver.solve(
                    TaskContext(
                        task_id=task_id,
                        source_chat="bot",
                        trigger_messages=trigger_payload,
                        recent_history=recent_history,
                        attachments=attachments,
                        workspace_dir=workspace_dir,
                        attempt_number=attempt_num,
                        student_identity=f"{self.me_name} (@{self.me_username})" if self.me_username else self.me_name,
                        recorded_answers=recorded_answers,
                    )
                )
                status = "timed_out" if result.timed_out else "active"
                self.store.update_task_status(task_id, status, result.summary[:300])
                await self._notify_saved_messages(
                    f"[{task_id} | attempt {attempt_num} | {result.turns_used} turns]\n"
                    f"Sent {len(result.sent_messages)} message(s).\n"
                    f"Summary: {result.summary[:800]}"
                )
            except Exception as exc:
                logger.exception("Solver crashed on %s", task_id)
                self.store.update_task_status(task_id, "error", str(exc)[:300])
                await self._notify_saved_messages(f"[{task_id}] ERROR: {type(exc).__name__}: {exc}")

    async def _process_group_batch(self, batch: list[Message]) -> None:
        if self.paused or not self.group_auto_reply or self.p2_group_id is None:
            return

        async with self._chat_locks["p2_group"]:
            unprocessed = [m for m in batch if not self.store.is_processed(self.p2_group_id, m.id)]
            if not unprocessed:
                return

            from_bot = any(m.sender_id == self.bot_id for m in unprocessed)

            for m in unprocessed:
                self.store.mark_processed(self.p2_group_id, m.id)

            # Only task posts from the target bot are solved. Human chat is ignored.
            if not from_bot:
                logger.info(
                    "Ignored P2 group batch: %d message(s) not from @%s",
                    len(unprocessed),
                    self.settings.bot_username,
                )
                return

            bot_msgs = [m for m in unprocessed if m.sender_id == self.bot_id]
            bot_text = "\n".join((m.raw_text or "").strip() for m in bot_msgs).strip()
            has_media = any(m.media is not None for m in bot_msgs)
            has_buttons = any(bool(m.buttons) for m in bot_msgs)
            is_non_actionable_bot_status = bool(
                not has_media
                and not has_buttons
                and "?" not in bot_text
                and len(bot_text) < 280
                and (
                    ALREADY_RECORDED_PATTERNS.search(bot_text)
                    or COMPLETION_PATTERNS.search(bot_text)
                    or RESULT_PATTERNS.search(bot_text)
                )
                and not RETRY_PATTERNS.search(bot_text)
                and not SUBMIT_IN_GROUP_PATTERNS.search(bot_text)
                and not re.search(
                    r"(/answer|/test_agent|\bsubmit\b|\bnew\s+task\b|within\s+\d+\s*min|\bagree\b|\bconsensus\b)",
                    bot_text,
                    re.IGNORECASE,
                )
            )
            if is_non_actionable_bot_status:
                recent_grp_task = self.store.get_latest_task("p2_group", max_age_seconds=1800)
                grp_task_id = recent_grp_task.task_id if recent_grp_task else ""
                if ALREADY_RECORDED_PATTERNS.search(bot_text) or COMPLETION_PATTERNS.search(bot_text):
                    self._confirm_recorded_answers_from_text(
                        bot_text, task_id=grp_task_id, source="p2_group"
                    )
                if recent_grp_task:
                    new_status = "closed" if RESULT_PATTERNS.search(bot_text) else "completed"
                    self.store.update_task_status(recent_grp_task.task_id, new_status, bot_text[:200])
                logger.info("Ignored non-actionable P2 group bot status: %s", bot_text[:120])
                await self._notify_saved_messages(
                    f"[{grp_task_id or 'p2_group'}] @tdsiitmbot P2 group status:\n{bot_text[:500]}"
                )
                return

            reason = "Task post from @tdsiitmbot in P2 group"

            root_id = unprocessed[0].id
            task_id = f"p2grp_{root_id}"
            workspace_dir = self.settings.workspaces_dir / task_id
            workspace_dir.mkdir(parents=True, exist_ok=True)
            explicit_secs = explicit_deadline_seconds(bot_text)
            deadline_at = time.time() + explicit_secs if explicit_secs else 0.0
            self.store.create_or_get_task(task_id, "p2_group", root_id, workspace_dir, deadline_at=deadline_at)
            attempt_num = self.store.increment_attempt(task_id, status="active")

            attachments = await self._download_batch_media(unprocessed, workspace_dir)
            trigger_payload = [self._serialize_message(m) for m in unprocessed]
            recent_history = await self.read_history("p2_group", limit=15, download_media=False)
            recorded_answers = [
                r.to_dict()
                for r in self.store.find_recorded_answers(
                    limit=10, max_age_seconds=21600, include_rejected=True
                )
            ]

            logger.info("Launching P2 group solver for %s (reason: %s)", task_id, reason)
            try:
                result = await self.solver.solve(
                    TaskContext(
                        task_id=task_id,
                        source_chat="p2_group",
                        trigger_messages=trigger_payload,
                        recent_history=recent_history,
                        attachments=attachments,
                        workspace_dir=workspace_dir,
                        attempt_number=attempt_num,
                        student_identity=f"{self.me_name} (@{self.me_username})" if self.me_username else self.me_name,
                        recorded_answers=recorded_answers,
                    )
                )
                self.store.update_task_status(task_id, "completed", result.summary[:300])
                if result.sent_messages:
                    await self._notify_saved_messages(
                        f"[{task_id} | P2 Group]\n"
                        f"Sent {len(result.sent_messages)} message(s).\n"
                        f"Summary: {result.summary[:700]}"
                    )
            except Exception as exc:
                logger.exception("Group solver crashed on %s", task_id)
                self.store.update_task_status(task_id, "error", str(exc)[:300])
                await self._notify_saved_messages(f"[{task_id}] P2 Group ERROR: {type(exc).__name__}: {exc}")

    def _confirm_recorded_answers_from_text(
        self, text: str, task_id: str = "", source: str = "bot"
    ) -> None:
        if task_id:
            self.store.update_task_answers_status(
                task_id,
                "confirmed",
                from_statuses=("submitted", "agreed", "recorded", "proposed"),
                notes=text[:200],
            )
        lowered = text.lower()
        for rec in self.store.find_recorded_answers(limit=15, include_rejected=False):
            if len(rec.answer_key) >= 3 and re.search(
                rf"(?<![a-z0-9_-]){re.escape(rec.answer_key)}(?![a-z0-9_-])",
                lowered,
            ):
                self.store.update_recorded_answer_status(
                    rec.answer_key, "confirmed", notes=text[:200]
                )
        match = _RECORDED_KEY_VALUE_RE.search(text)
        if match:
            slug = match.group(1).strip()
            val = match.group(2).strip().rstrip(".")
            if slug and val and not (val.startswith("<") and val.endswith(">")):
                self.store.record_answer(
                    answer_key=slug,
                    answer_value=val,
                    status="confirmed",
                    source=source,
                    task_id=task_id,
                    notes=text[:200],
                )

    # ------------------------------------------------------------------
    # TelegramBridge implementation for ToolExecutor
    # ------------------------------------------------------------------
    def _resolve_chat_entity(self, chat: str) -> Any:
        if chat == "bot":
            return self.bot_entity
        if chat == "p2_group":
            if self.p2_group_entity is None:
                raise ValueError("P2_GROUP_ID is not configured or could not be resolved.")
            return self.p2_group_entity
        raise ValueError(f"Unsupported chat target: {chat}. Must be 'bot' or 'p2_group'.")

    async def read_history(
        self,
        chat: str,
        limit: int = 15,
        download_media: bool = False,
        workspace_dir: Optional[Path] = None,
    ) -> list[dict[str, Any]]:
        entity = self._resolve_chat_entity(chat)
        msgs = await self.client.get_messages(entity, limit=limit)
        ordered = list(reversed(msgs))
        output: list[dict[str, Any]] = []
        for m in ordered:
            # Mark bot replies already read inside an active solve loop so they do not re-trigger duplicates
            if chat == "bot" and m.sender_id == self.bot_id:
                self.store.mark_processed(self.bot_id, m.id)
            item = self._serialize_message(m)
            if download_media and workspace_dir is not None and m.media is not None:
                downloaded = await self._download_single_media(m, workspace_dir)
                if downloaded:
                    item["downloaded_file"] = downloaded
            output.append(item)
        return output

    async def send_message(
        self,
        chat: str,
        text: str,
        reply_to_msg_id: Optional[int] = None,
        file_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        entity = self._resolve_chat_entity(chat)
        safe_text = redact_secrets(text, self.settings.secret_values())
        if file_path is not None:
            sent = await self.client.send_file(
                entity,
                file=str(file_path),
                caption=safe_text or None,
                reply_to=reply_to_msg_id,
            )
        else:
            sent = await self.client.send_message(
                entity,
                message=safe_text,
                reply_to=reply_to_msg_id,
            )
        logger.info("Sent message #%d to %s (%d chars): %s", sent.id, chat, len(safe_text), safe_text[:200])
        return {"status": "sent", "chat": chat, "msg_id": int(sent.id)}

    async def click_button(
        self,
        chat: str,
        msg_id: int,
        button_text: Optional[str] = None,
        row: Optional[int] = None,
        col: Optional[int] = None,
    ) -> dict[str, Any]:
        entity = self._resolve_chat_entity(chat)
        msg = await self.client.get_messages(entity, ids=msg_id)
        if not msg:
            return {"error": f"Message {msg_id} not found in {chat}."}
        if not msg.buttons:
            return {"error": f"Message {msg_id} has no buttons."}

        if button_text:
            target = button_text.strip().lower()
            for r_idx, btn_row in enumerate(msg.buttons):
                for c_idx, btn in enumerate(btn_row):
                    if target == btn.text.strip().lower() or target in btn.text.strip().lower():
                        res = await msg.click(r_idx, c_idx)
                        return {"status": "clicked", "button": btn.text, "result": str(res)}
            return {"error": f"No button matching '{button_text}'. Available: {_extract_buttons(msg)}"}

        if row is not None and col is not None:
            res = await msg.click(int(row), int(col))
            return {"status": "clicked", "row": row, "col": col, "result": str(res)}

        return {"error": "Provide either button_text or both row and col."}

    # ------------------------------------------------------------------
    # Media, Serialization, and Saved Messages Control Commands
    # ------------------------------------------------------------------
    async def _download_batch_media(self, msgs: list[Message], workspace_dir: Path) -> list[str]:
        downloaded: list[str] = []
        for m in msgs:
            if m.media is not None:
                rel = await self._download_single_media(m, workspace_dir)
                if rel:
                    downloaded.append(rel)
        return downloaded

    async def _download_single_media(self, msg: Message, workspace_dir: Path) -> Optional[str]:
        attach_dir = workspace_dir / "attachments"
        attach_dir.mkdir(parents=True, exist_ok=True)
        orig_name = None
        if msg.file and msg.file.name:
            orig_name = _sanitize_filename(msg.file.name)
        else:
            ext = (msg.file.ext if msg.file and msg.file.ext else ".bin")
            orig_name = f"msg_{msg.id}{ext}"

        target = attach_dir / orig_name
        if target.exists():
            return str(target.relative_to(workspace_dir))

        saved = await self.client.download_media(msg, file=str(target))
        if not saved:
            return None
        saved_path = Path(saved).resolve()
        try:
            return str(saved_path.relative_to(workspace_dir.resolve()))
        except ValueError:
            return saved_path.name

    def _serialize_message(self, msg: Message) -> dict[str, Any]:
        sender_label = "unknown"
        if msg.sender_id == self.me_id:
            sender_label = f"ME ({self.me_name})"
        elif msg.sender_id == self.bot_id:
            sender_label = f"@{self.settings.bot_username}"
        elif msg.sender:
            uname = getattr(msg.sender, "username", None)
            fname = getattr(msg.sender, "first_name", None)
            sender_label = f"{fname or ''} (@{uname})".strip() if uname else (fname or str(msg.sender_id))
        elif msg.sender_id:
            sender_label = str(msg.sender_id)

        ts = msg.date.astimezone(timezone.utc).isoformat() if isinstance(msg.date, datetime) else ""
        return {
            "msg_id": int(msg.id),
            "sender": sender_label,
            "is_me": msg.sender_id == self.me_id,
            "is_bot": msg.sender_id == self.bot_id,
            "timestamp_utc": ts,
            "reply_to_msg_id": msg.reply_to_msg_id,
            "text": (msg.raw_text or "").strip(),
            "has_media": msg.media is not None,
            "media_filename": msg.file.name if msg.file and msg.file.name else None,
            "buttons": _extract_buttons(msg),
        }

    async def _handle_control_command(self, text: str) -> None:
        parts = text.split()
        cmd = parts[0].lower()

        if cmd == "/help":
            await self._notify_saved_messages(
                "TDS P2 Agent Controls:\n"
                "/status — Show uptime, pause state, model & group config\n"
                "/test — Send /test_agent to @tdsiitmbot right now\n"
                "/notify_on — Send /notifications on to @tdsiitmbot\n"
                "/pause — Pause autonomous solving\n"
                "/resume — Resume autonomous solving\n"
                "/group on | off — Toggle P2 group participation\n"
                "/history — Show last 5 handled tasks"
            )
        elif cmd == "/status":
            uptime_mins = int((time.time() - self.started_at) / 60)
            await self._notify_saved_messages(
                f"Status: {'PAUSED' if self.paused else 'ACTIVE'}\n"
                f"Uptime: {uptime_mins} min\n"
                f"Bot: @{self.settings.bot_username}\n"
                f"P2 Group: {self.p2_group_id or 'Not set'} (auto_reply={self.group_auto_reply})\n"
                f"Model: {self.settings.llm_model}"
            )
        elif cmd == "/test":
            await self.client.send_message(self.bot_entity, "/test_agent")
            await self._notify_saved_messages(f"Sent `/test_agent` to @{self.settings.bot_username}.")
        elif cmd == "/notify_on":
            await self.client.send_message(self.bot_entity, "/notifications on")
            await self._notify_saved_messages(f"Sent `/notifications on` to @{self.settings.bot_username}.")
        elif cmd == "/pause":
            self.paused = True
            await self._notify_saved_messages("Agent PAUSED. Send /resume to re-enable.")
        elif cmd == "/resume":
            self.paused = False
            await self._notify_saved_messages("Agent RESUMED.")
        elif cmd == "/group" and len(parts) >= 2:
            arg = parts[1].lower()
            if arg in {"on", "off"}:
                self.group_auto_reply = arg == "on"
                await self._notify_saved_messages(f"P2 group auto-reply set to: {arg.upper()}")
        elif cmd == "/history":
            tasks = self.store.recent_tasks(limit=5)
            if not tasks:
                await self._notify_saved_messages("No tasks recorded yet.")
                return
            lines = [
                f"- {t.task_id} [{t.status}, attempts={t.attempts}]: {t.summary[:120]}"
                for t in tasks
            ]
            await self._notify_saved_messages("Recent tasks:\n" + "\n".join(lines))

    async def _notify_saved_messages(self, text: str) -> None:
        if not self.settings.notify_saved_messages:
            return
        try:
            safe = redact_secrets(text, self.settings.secret_values())
            await self.client.send_message("me", f"[TDS P2 Agent]\n{safe}")
        except Exception as exc:
            logger.debug("Failed to notify Saved Messages: %s", exc)
