from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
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

logger = logging.getLogger(__name__)

MAX_TOOL_OUTPUT_CHARS = 18000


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
                    "mentions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional teammate usernames to @-tag at the start of the message (only configured P2 teammates are allowed).",
                    },
                },
                "required": ["chat", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_followup",
            "description": (
                "Record a persistent follow-up for a P2 group task that needs teammates' input. "
                "The agent wakes up again when one of these teammates posts in the group (or tags you), "
                "and sends at most 2 reminders. Call this and finish, instead of waiting with wait_seconds."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "wait_for": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Usernames of teammates whose reply or piece is needed.",
                    },
                    "what_is_needed": {
                        "type": "string",
                        "description": "Short description of the piece or action awaited.",
                    },
                    "check_after_seconds": {
                        "type": "integer",
                        "description": "Seconds before the first reminder (default 600).",
                    },
                    "expires_in_seconds": {
                        "type": "integer",
                        "description": "Seconds until the follow-up expires (default 7200, max 43200).",
                    },
                },
                "required": ["wait_for", "what_is_needed"],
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
            "description": "Pause briefly (1 to 20 seconds) to wait for @tdsiitmbot or P2 teammates to reply before checking history.",
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                },
                "required": ["seconds"],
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

    def __init__(
        self,
        workspace_dir: Path,
        settings: Settings,
        telegram_bridge: TelegramBridge,
        llm_client: LLMClient,
    ) -> None:
        self.workspace_dir = workspace_dir.resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        self.telegram_bridge = telegram_bridge
        self.llm_client = llm_client
        self.secrets = settings.secret_values()
        self.sent_messages: list[dict[str, Any]] = []

    async def execute(self, name: str, raw_args: str | dict[str, Any]) -> str:
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
        except json.JSONDecodeError as exc:
            return json.dumps({"error": f"Invalid JSON tool arguments: {exc}"})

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
            elif name == "schedule_followup":
                result = await self._schedule_followup(args)
            elif name == "wait_seconds":
                result = await self._wait_seconds(args)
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
        return {"chat": chat, "messages": messages}

    async def _telegram_send_message(self, args: dict[str, Any]) -> dict[str, Any]:
        args = self._apply_mentions(args)
        chat = str(args["chat"])
        text = redact_secrets(str(args.get("text", "")), self.secrets)
        reply_to = args.get("reply_to_msg_id")
        file_path_arg = args.get("file_path")
        file_path: Optional[Path] = None
        if file_path_arg:
            file_path = resolve_workspace_path(self.workspace_dir, str(file_path_arg))
            if not file_path.exists():
                return {"error": f"Attachment file not found in workspace: {file_path_arg}"}

        resp = await self.telegram_bridge.send_message(
            chat=chat,
            text=text,
            reply_to_msg_id=int(reply_to) if reply_to is not None else None,
            file_path=file_path,
        )
        self.sent_messages.append({"chat": chat, "text": text, "file": str(file_path) if file_path else None})
        return resp

    def _apply_mentions(self, args: dict[str, Any]) -> dict[str, Any]:
        """Prefix @tags for configured teammates listed in args['mentions']."""
        raw = args.get("mentions") or []
        if not isinstance(raw, list) or not raw:
            return args
        allowed = set(getattr(self.settings, "p2_teammates", []) or [])
        text = str(args.get("text", ""))
        tags: list[str] = []
        for u in raw:
            clean = str(u).strip().lstrip("@").lower()
            if clean and clean in allowed:
                tag = f"@{clean}"
                if tag not in text.lower() and tag not in tags:
                    tags.append(tag)
        out = {k: v for k, v in args.items() if k != "mentions"}
        if tags:
            out["text"] = f"{' '.join(tags)} {text}".strip()
        return out

    async def _schedule_followup(self, args: dict[str, Any]) -> dict[str, Any]:
        wait_for = [str(u).strip().lstrip("@").lower() for u in (args.get("wait_for") or []) if str(u).strip().lstrip("@")]
        allowed = set(getattr(self.settings, "p2_teammates", []) or [])
        if allowed:
            wait_for = [u for u in wait_for if u in allowed]
        what = str(args.get("what_is_needed", "")).strip()
        if not wait_for or not what:
            return {"error": "Need wait_for (configured teammate usernames) and what_is_needed."}
        return await self.telegram_bridge.schedule_followup(
            wait_for=wait_for,
            what_is_needed=what,
            check_after_seconds=int(args.get("check_after_seconds") or 600),
            expires_in_seconds=int(args.get("expires_in_seconds") or 7200),
        )

    async def _telegram_click_button(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self.telegram_bridge.click_button(
            chat=str(args["chat"]),
            msg_id=int(args["msg_id"]),
            button_text=args.get("button_text"),
            row=args.get("row"),
            col=args.get("col"),
        )

    async def _wait_seconds(self, args: dict[str, Any]) -> dict[str, Any]:
        secs = min(max(int(args.get("seconds", 5)), 1), 20)
        await asyncio.sleep(secs)
        return {"waited_seconds": secs}

    def _workspace_listing(self) -> list[str]:
        files = []
        for p in sorted(self.workspace_dir.rglob("*")):
            if p.is_file() and not p.name.startswith("_run_"):
                files.append(str(p.relative_to(self.workspace_dir)))
        return files[:50]
