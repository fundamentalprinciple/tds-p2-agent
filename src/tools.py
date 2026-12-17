from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional, Protocol

import httpx

from .config import Settings
from .llm_client import LLMClient
from .security import (
    check_shell_command_safe,
    redact_secrets,
    resolve_workspace_path,
    sanitized_subprocess_env,
)
from .storage import StateStore, normalize_answer_key

logger = logging.getLogger(__name__)

MAX_TOOL_OUTPUT_CHARS = 18000
_ANSWER_COMMAND_RE = re.compile(
    r"^\s*/answer(?:@[A-Za-z0-9_]+)?\s+([^\s]+)\s+(.+?)\s*$",
    re.DOTALL | re.IGNORECASE,
)


def extract_answer_command(text: str) -> Optional[tuple[str, str]]:
    """Extract (task_slug, value) from a `/answer[@bot] <slug> <value>` submission."""
    m = _ANSWER_COMMAND_RE.match(text or "")
    if not m:
        return None
    slug = m.group(1).strip()
    value = m.group(2).strip()
    if not slug or not value:
        return None
    return slug, value


class TelegramBridge(Protocol):
    """Interface implemented by the live Telethon runner and mock test harness."""

    async def read_history(self, chat: str, limit: int = 15, download_media: bool = False, workspace_dir: Optional[Path] = None) -> list[dict[str, Any]]:
        ...

    async def send_message(
        self,
        chat: str,
        text: str,
        reply_to_msg_id: Optional[int] = None,
        file_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        ...

    async def click_button(
        self,
        chat: str,
        msg_id: int,
        button_text: Optional[str] = None,
        row: Optional[int] = None,
        col: Optional[int] = None,
    ) -> dict[str, Any]:
        ...


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": (
                "Execute Python 3 code in the task workspace directory. "
                "Use this for all calculations, data analysis (pandas, numpy, scipy, duckdb, pypdf, openpyxl, PIL, bs4), "
                "API parsing, cryptographic hashes, and independent answer verification."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python 3 source code to run."},
                    "timeout": {
                        "type": "integer",
                        "description": "Execution timeout in seconds (max 120).",
                        "default": 60,
                    },
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": (
                "Run a shell command inside the task workspace directory (e.g., unzip, jq, curl, sqlite3, ls, file). "
                "Secrets and host system paths are blocked."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute."},
                    "timeout": {"type": "integer", "description": "Timeout in seconds (max 120).", "default": 60},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "Fetch an HTTP/HTTPS URL (GET/POST/PUT) or download a remote file into the task workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full HTTP/HTTPS URL."},
                    "method": {"type": "string", "enum": ["GET", "POST", "PUT", "HEAD"], "default": "GET"},
                    "headers": {"type": "object", "description": "Optional HTTP headers."},
                    "body": {"type": "string", "description": "Optional raw request body string or JSON string."},
                    "save_to": {
                        "type": "string",
                        "description": "Optional relative filename inside workspace to save binary/large response.",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file inside the task workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path inside the task workspace."},
                    "max_chars": {"type": "integer", "default": 15000},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write text content to a file inside the task workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path inside the task workspace."},
                    "content": {"type": "string", "description": "UTF-8 file content."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files and subdirectories inside the task workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": "."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_image",
            "description": "Inspect a local image in the workspace using a vision model (OCR, charts, diagrams, screenshots).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to the image in the workspace."},
                    "question": {"type": "string", "description": "What to extract or read from the image."},
                },
                "required": ["path", "question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "telegram_read_history",
            "description": (
                "Read recent messages from @tdsiitmbot ('bot') or the P2 group ('p2_group'). "
                "Use this to check multi-message instructions, teammates' replies, or @tdsiitmbot's feedback after submitting."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "chat": {"type": "string", "enum": ["bot", "p2_group"]},
                    "limit": {"type": "integer", "default": 15},
                    "download_media": {
                        "type": "boolean",
                        "description": "Set true to download any attachments in those messages into the workspace.",
                        "default": False,
                    },
                },
                "required": ["chat"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "telegram_send_message",
            "description": (
                "Send a Telegram message (and optional file attachment) from the student's account "
                "to @tdsiitmbot ('bot') or the P2 group ('p2_group')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "chat": {"type": "string", "enum": ["bot", "p2_group"]},
                    "text": {"type": "string", "description": "Message text or caption to send."},
                    "reply_to_msg_id": {
                        "type": "integer",
                        "description": "Optional Telegram message ID to reply to.",
                    },
                    "file_path": {
                        "type": "string",
                        "description": "Optional relative path to a file inside the workspace to upload.",
                    },
                },
                "required": ["chat", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "telegram_click_button",
            "description": "Click an inline or reply button on a Telegram message (e.g., from @tdsiitmbot).",
            "parameters": {
                "type": "object",
                "properties": {
                    "chat": {"type": "string", "enum": ["bot", "p2_group"]},
                    "msg_id": {"type": "integer", "description": "Message ID containing the button."},
                    "button_text": {"type": "string", "description": "Exact or substring label of the button to click."},
                    "row": {"type": "integer", "description": "0-indexed button row (optional if button_text given)."},
                    "col": {"type": "integer", "description": "0-indexed button column (optional if button_text given)."},
                },
                "required": ["chat", "msg_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait_seconds",
            "description": (
                "Pause briefly (1 to 20 seconds) to wait for @tdsiitmbot or P2 teammates to reply before checking history. "
                "Bounded per solve; do not loop endlessly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                },
                "required": ["seconds"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "record_answer",
            "description": (
                "Persist a computed, agreed, or confirmed answer for a task key or slug so future steps and retries "
                "reuse it without conflicting answers or duplicate submissions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": "Task slug or normalized question/agreement key (e.g. 'agree-round-1' or task_id).",
                    },
                    "value": {"type": "string", "description": "The answer or agreed value to record."},
                    "status": {
                        "type": "string",
                        "enum": ["proposed", "agreed", "recorded", "submitted", "confirmed", "rejected"],
                        "default": "recorded",
                    },
                    "notes": {"type": "string", "description": "Optional short note (e.g. consensus count or source)."},
                },
                "required": ["key", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recorded_answer",
            "description": (
                "Look up an already-recorded or agreed answer by task key/slug, "
                "or list recent recorded answers when key is omitted."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": "Task slug or key to look up. Omit or pass empty string to list recent recorded answers.",
                    },
                    "include_rejected": {
                        "type": "boolean",
                        "description": "Whether to include previously rejected answers.",
                        "default": False,
                    },
                },
            },
        },
    },
]


def _truncate(text: str, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + f"\n\n... [truncated {len(text) - limit} chars] ...\n\n" + text[-half:]


class ToolExecutor:
    """Executes solver tools safely within a per-task workspace directory."""

    MAX_WAITS_PER_SOLVE = 4
    MAX_CONSECUTIVE_WAITS = 2
    MAX_TOTAL_WAIT_SECONDS = 60

    def __init__(
        self,
        workspace_dir: Path,
        settings: Settings,
        telegram_bridge: TelegramBridge,
        llm_client: LLMClient,
        store: Optional[StateStore] = None,
        task_id: str = "",
        start_time: Optional[float] = None,
        soft_budget: Optional[int] = None,
    ) -> None:
        self.workspace_dir = workspace_dir.resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        self.telegram_bridge = telegram_bridge
        self.llm_client = llm_client
        self.store = store
        self.task_id = task_id
        self.start_time = start_time
        self.soft_budget = soft_budget
        self.secrets = settings.secret_values()
        self.sent_messages: list[dict[str, Any]] = []
        self._sent_keys: set[tuple[str, str, Optional[int], str]] = set()
        self._memory_answers: dict[str, dict[str, Any]] = {}
        self._wait_calls = 0
        self._consecutive_waits = 0
        self._total_waited_seconds = 0
        self._last_history_signatures: dict[str, str] = {}
        self._unchanged_history_streak: dict[str, int] = {}

    async def execute(self, name: str, raw_args: str | dict[str, Any]) -> str:
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
        except json.JSONDecodeError as exc:
            return json.dumps({"error": f"Invalid JSON tool arguments: {exc}"})

        if name != "wait_seconds":
            self._consecutive_waits = 0

        try:
            if name == "run_python":
                result = await self._run_python(args)
            elif name == "run_shell":
                result = await self._run_shell(args)
            elif name == "fetch_url":
                result = await self._fetch_url(args)
            elif name == "read_file":
                result = self._read_file(args)
            elif name == "write_file":
                result = self._write_file(args)
            elif name == "list_files":
                result = self._list_files(args)
            elif name == "inspect_image":
                result = await self._inspect_image(args)
            elif name == "telegram_read_history":
                result = await self._telegram_read_history(args)
            elif name == "telegram_send_message":
                result = await self._telegram_send_message(args)
            elif name == "telegram_click_button":
                result = await self._telegram_click_button(args)
            elif name == "wait_seconds":
                result = await self._wait_seconds(args)
            elif name == "record_answer":
                result = self._record_answer(args)
            elif name == "get_recorded_answer":
                result = self._get_recorded_answer(args)
            else:
                result = {"error": f"Unknown tool: {name}"}
        except Exception as exc:
            logger.exception("Tool %s raised exception", name)
            result = {"error": f"{type(exc).__name__}: {exc}"}

        serialized = json.dumps(result, ensure_ascii=False, default=str)
        return _truncate(redact_secrets(serialized, self.secrets))

    async def _run_python(self, args: dict[str, Any]) -> dict[str, Any]:
        code = str(args.get("code", ""))
        timeout = min(max(int(args.get("timeout", self.settings.code_exec_timeout_seconds)), 5), 120)

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".py",
            prefix="_run_",
            dir=self.workspace_dir,
            delete=False,
            encoding="utf-8",
        ) as tmp:
            tmp.write(code)
            script_path = Path(tmp.name)

        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                str(script_path),
                cwd=str(self.workspace_dir),
                env=sanitized_subprocess_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                return {"error": f"Python execution timed out after {timeout}s."}

            stdout = redact_secrets(stdout_b.decode("utf-8", errors="replace"), self.secrets)
            stderr = redact_secrets(stderr_b.decode("utf-8", errors="replace"), self.secrets)
            return {
                "exit_code": proc.returncode,
                "stdout": _truncate(stdout, 10000),
                "stderr": _truncate(stderr, 4000),
                "workspace_files": self._workspace_listing(),
            }
        finally:
            try:
                script_path.unlink(missing_ok=True)
            except OSError:
                pass

    async def _run_shell(self, args: dict[str, Any]) -> dict[str, Any]:
        command = str(args.get("command", ""))
        safe, reason = check_shell_command_safe(command)
        if not safe:
            return {"error": reason}

        timeout = min(max(int(args.get("timeout", self.settings.code_exec_timeout_seconds)), 5), 120)
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(self.workspace_dir),
            env=sanitized_subprocess_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return {"error": f"Shell command timed out after {timeout}s."}

        return {
            "exit_code": proc.returncode,
            "stdout": _truncate(redact_secrets(stdout_b.decode("utf-8", errors="replace"), self.secrets), 10000),
            "stderr": _truncate(redact_secrets(stderr_b.decode("utf-8", errors="replace"), self.secrets), 4000),
        }

    async def _fetch_url(self, args: dict[str, Any]) -> dict[str, Any]:
        url = str(args.get("url", "")).strip()
        if not url.startswith(("http://", "https://")):
            return {"error": "URL must start with http:// or https://"}

        method = str(args.get("method", "GET")).upper()
        headers = args.get("headers") or {"User-Agent": "TDS-P2-Agent/1.0"}
        body = args.get("body")
        save_to = args.get("save_to")

        async with httpx.AsyncClient(follow_redirects=True, timeout=45.0) as client:
            resp = await client.request(method, url, headers=headers, content=body)

        content_type = resp.headers.get("content-type", "")
        if save_to:
            target = resolve_workspace_path(self.workspace_dir, str(save_to))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(resp.content)
            return {
                "status_code": resp.status_code,
                "content_type": content_type,
                "saved_to": str(target.relative_to(self.workspace_dir)),
                "bytes": len(resp.content),
            }

        is_text = any(
            tok in content_type.lower()
            for tok in ("text/", "json", "xml", "javascript", "csv", "yaml", "html")
        )
        if not is_text and len(resp.content) > 2000:
            auto_path = self.workspace_dir / "downloaded_payload.bin"
            auto_path.write_bytes(resp.content)
            return {
                "status_code": resp.status_code,
                "content_type": content_type,
                "note": "Binary response saved automatically to workspace.",
                "saved_to": "downloaded_payload.bin",
                "bytes": len(resp.content),
            }

        return {
            "status_code": resp.status_code,
            "content_type": content_type,
            "body": _truncate(resp.text, 12000),
        }

    def _read_file(self, args: dict[str, Any]) -> dict[str, Any]:
        path = resolve_workspace_path(self.workspace_dir, str(args["path"]))
        if not path.exists() or not path.is_file():
            return {"error": f"File not found: {args['path']}"}
        max_chars = min(int(args.get("max_chars", 15000)), 30000)
        text = path.read_text(encoding="utf-8", errors="replace")
        return {
            "path": str(path.relative_to(self.workspace_dir)),
            "size_bytes": path.stat().st_size,
            "content": _truncate(text, max_chars),
        }

    def _write_file(self, args: dict[str, Any]) -> dict[str, Any]:
        path = resolve_workspace_path(self.workspace_dir, str(args["path"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        content = str(args.get("content", ""))
        path.write_text(content, encoding="utf-8")
        return {
            "status": "ok",
            "path": str(path.relative_to(self.workspace_dir)),
            "bytes": len(content.encode("utf-8")),
        }

    def _list_files(self, args: dict[str, Any]) -> dict[str, Any]:
        base = resolve_workspace_path(self.workspace_dir, str(args.get("path", ".")))
        if not base.exists():
            return {"error": f"Directory not found: {args.get('path', '.')}"}
        entries = []
        for p in sorted(base.rglob("*")):
            if p.name.startswith("_run_"):
                continue
            rel = str(p.relative_to(self.workspace_dir))
            entries.append({"path": rel, "type": "dir" if p.is_dir() else "file", "size": p.stat().st_size if p.is_file() else 0})
        return {"files": entries[:200]}

    async def _inspect_image(self, args: dict[str, Any]) -> dict[str, Any]:
        path = resolve_workspace_path(self.workspace_dir, str(args["path"]))
        if not path.exists() or not path.is_file():
            return {"error": f"Image not found: {args['path']}"}
        question = str(args.get("question", "Describe everything in this image accurately, including all text and numbers."))
        answer = await self.llm_client.inspect_image(path, question)
        return {"path": str(path.relative_to(self.workspace_dir)), "analysis": answer}

    async def _telegram_read_history(self, args: dict[str, Any]) -> dict[str, Any]:
        chat = str(args["chat"])
        limit = min(max(int(args.get("limit", 15)), 1), 40)
        download_media = bool(args.get("download_media", False))
        messages = await self.telegram_bridge.read_history(
            chat=chat,
            limit=limit,
            download_media=download_media,
            workspace_dir=self.workspace_dir if download_media else None,
        )
        sig_payload = json.dumps(
            [(m.get("msg_id"), m.get("text")) for m in messages],
            ensure_ascii=False,
            default=str,
        )
        sig = hashlib.sha1(sig_payload.encode("utf-8")).hexdigest()
        payload: dict[str, Any] = {"chat": chat, "messages": messages}
        if self._last_history_signatures.get(chat) == sig:
            streak = self._unchanged_history_streak.get(chat, 0) + 1
            self._unchanged_history_streak[chat] = streak
            payload["unchanged"] = True
            payload["unchanged_reads"] = streak
            if streak >= 2:
                payload["note"] = (
                    "No new messages arrived in this chat. Do not keep polling with wait_seconds."
                )
        else:
            self._last_history_signatures[chat] = sig
            self._unchanged_history_streak[chat] = 0
        return payload

    async def _telegram_send_message(self, args: dict[str, Any]) -> dict[str, Any]:
        chat = str(args["chat"])
        text = redact_secrets(str(args.get("text", "")), self.secrets)
        reply_to = args.get("reply_to_msg_id")
        reply_to_int = int(reply_to) if reply_to is not None else None
        file_path_arg = args.get("file_path")
        file_path: Optional[Path] = None
        if file_path_arg:
            file_path = resolve_workspace_path(self.workspace_dir, str(file_path_arg))
            if not file_path.exists():
                return {"error": f"Attachment file not found in workspace: {file_path_arg}"}

        dedup_key = (chat, text.strip(), reply_to_int, str(file_path) if file_path else "")
        if dedup_key in self._sent_keys:
            return {
                "status": "skipped_duplicate",
                "chat": chat,
                "reason": "Identical message already sent in this solve.",
            }

        parsed_answer = extract_answer_command(text)
        if parsed_answer and self.store is not None:
            slug, val = parsed_answer
            existing = self.store.get_recorded_answer(slug)
            if existing is not None and existing.status == "confirmed" and existing.answer_value.strip() == val.strip():
                return {
                    "status": "skipped_already_recorded",
                    "chat": chat,
                    "answer_key": existing.answer_key,
                    "answer_value": existing.answer_value,
                    "reason": "This exact answer is already confirmed/recorded.",
                }

        resp = await self.telegram_bridge.send_message(
            chat=chat,
            text=text,
            reply_to_msg_id=reply_to_int,
            file_path=file_path,
        )
        self._sent_keys.add(dedup_key)
        self.sent_messages.append({"chat": chat, "text": text, "file": str(file_path) if file_path else None})
        if parsed_answer:
            slug, val = parsed_answer
            existing = self.store.get_recorded_answer(slug) if self.store is not None else None
            if existing is None or existing.status != "confirmed":
                self._save_answer(key=slug, value=val, status="submitted", source=chat, notes="")
        return resp

    async def _telegram_click_button(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self.telegram_bridge.click_button(
            chat=str(args["chat"]),
            msg_id=int(args["msg_id"]),
            button_text=args.get("button_text"),
            row=args.get("row"),
            col=args.get("col"),
        )

    async def _wait_seconds(self, args: dict[str, Any]) -> dict[str, Any]:
        remaining_budget: Optional[float] = None
        if self.start_time is not None and self.soft_budget is not None:
            remaining_budget = self.soft_budget - (time.monotonic() - self.start_time)

        if (
            self._wait_calls >= self.MAX_WAITS_PER_SOLVE
            or self._consecutive_waits >= self.MAX_CONSECUTIVE_WAITS
            or self._total_waited_seconds >= self.MAX_TOTAL_WAIT_SECONDS
            or (remaining_budget is not None and remaining_budget <= 15)
        ):
            return {
                "waited_seconds": 0,
                "limit_reached": True,
                "waits_used": self._wait_calls,
                "total_waited_seconds": self._total_waited_seconds,
                "note": (
                    "Wait limit reached for this run. Do not wait again; "
                    "use current history and recorded answers to submit or finish."
                ),
            }

        requested = min(max(int(args.get("seconds", 5)), 1), 20)
        budget_left = self.MAX_TOTAL_WAIT_SECONDS - self._total_waited_seconds
        secs = min(requested, budget_left)
        if remaining_budget is not None:
            secs = min(secs, max(1, int(remaining_budget - 10)))

        await asyncio.sleep(secs)
        self._wait_calls += 1
        self._consecutive_waits += 1
        self._total_waited_seconds += secs
        return {
            "waited_seconds": secs,
            "waits_used": self._wait_calls,
            "waits_remaining": max(0, self.MAX_WAITS_PER_SOLVE - self._wait_calls),
        }

    def _save_answer(
        self,
        key: str,
        value: str,
        status: str = "recorded",
        source: str = "solver",
        notes: str = "",
    ) -> dict[str, Any]:
        if self.store is not None:
            rec = self.store.record_answer(
                answer_key=key,
                answer_value=value,
                status=status,
                source=source,
                task_id=self.task_id,
                notes=notes,
            )
            return rec.to_dict()

        norm_key = normalize_answer_key(key)
        if not norm_key:
            raise ValueError("key must not be empty")
        prev = self._memory_answers.get(norm_key, {})
        record = {
            "answer_key": norm_key,
            "answer_value": value,
            "status": status,
            "source": source,
            "task_id": self.task_id or prev.get("task_id", ""),
            "notes": notes or prev.get("notes", ""),
            "updated_at": time.time(),
        }
        self._memory_answers[norm_key] = record
        return record

    def _record_answer(self, args: dict[str, Any]) -> dict[str, Any]:
        key = str(args.get("key", "")).strip()
        value = str(args.get("value", "")).strip()
        if not key or not value:
            return {"error": "Both 'key' and 'value' are required."}
        status = str(args.get("status", "recorded")).strip().lower() or "recorded"
        notes = str(args.get("notes", "")).strip()
        saved = self._save_answer(key=key, value=value, status=status, source="solver", notes=notes)
        return {"status": "ok", "recorded_answer": saved}

    def _get_recorded_answer(self, args: dict[str, Any]) -> dict[str, Any]:
        key = str(args.get("key", "")).strip()
        include_rejected = bool(args.get("include_rejected", False))
        if self.store is not None:
            if key:
                exact = self.store.get_recorded_answer(key, include_rejected=include_rejected)
                if exact is not None:
                    return {"found": True, "recorded_answer": exact.to_dict(), "matches": [exact.to_dict()]}
                matches = [
                    r.to_dict()
                    for r in self.store.find_recorded_answers(
                        query=key, limit=10, include_rejected=include_rejected
                    )
                ]
                return {"found": bool(matches), "matches": matches}
            recent = [
                r.to_dict()
                for r in self.store.find_recorded_answers(limit=10, include_rejected=include_rejected)
            ]
            return {"found": bool(recent), "matches": recent}

        if key:
            norm_key = normalize_answer_key(key)
            rec = self._memory_answers.get(norm_key)
            if rec and (include_rejected or rec.get("status") != "rejected"):
                return {"found": True, "recorded_answer": rec, "matches": [rec]}
            return {"found": False, "matches": []}
        records = [
            r
            for r in self._memory_answers.values()
            if include_rejected or r.get("status") != "rejected"
        ]
        return {"found": bool(records), "matches": records[:10]}

    def _workspace_listing(self) -> list[str]:
        files = []
        for p in sorted(self.workspace_dir.rglob("*")):
            if p.is_file() and not p.name.startswith("_run_"):
                files.append(str(p.relative_to(self.workspace_dir)))
        return files[:50]
