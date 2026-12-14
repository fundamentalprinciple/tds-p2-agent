from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable

SENSITIVE_ENV_KEYS = {
    "TG_API_ID",
    "TG_API_HASH",
    "TG_STRING_SESSION",
    "LLM_API_KEY",
    "FALLBACK_LLM_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "AIPIPE_TOKEN",
}

BLOCKED_SHELL_PATTERNS = [
    re.compile(r"(^|\s|/|\\)\.env(\s|$|\.|/|\\)", re.IGNORECASE),
    re.compile(r"\.session(\b|-journal)", re.IGNORECASE),
    re.compile(r"\brm\s+-rf\s+(/|~|\.\.)", re.IGNORECASE),
    re.compile(r"/proc/\d+/environ", re.IGNORECASE),
    re.compile(r"\b(printenv|env)\b\s*($|\||>)", re.IGNORECASE),
    re.compile(r"\b(shutdown|reboot|mkfs|dd\s+if=)\b", re.IGNORECASE),
]


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    if not text:
        return text
    redacted = text
    for secret in secrets:
        if secret and len(secret) >= 8 and secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED_SECRET]")
    return redacted


def sanitized_subprocess_env() -> dict[str, str]:
    """Return a subprocess environment stripped of Telegram & LLM credentials."""
    clean_env: dict[str, str] = {}
    for key, val in os.environ.items():
        upper = key.upper()
        if upper in SENSITIVE_ENV_KEYS:
            continue
        if any(tok in upper for tok in ("SECRET", "TOKEN", "SESSION", "API_KEY", "PASSWORD", "HASH")):
            continue
        clean_env[key] = val
    clean_env.setdefault("PYTHONUNBUFFERED", "1")
    clean_env.setdefault("MPLBACKEND", "Agg")
    return clean_env


def resolve_workspace_path(workspace_dir: Path, relative_or_abs_path: str) -> Path:
    """Resolve a path strictly inside workspace_dir to prevent escaping into .env or sessions."""
    workspace_root = workspace_dir.resolve()
    raw = Path(relative_or_abs_path)
    candidate = raw.resolve() if raw.is_absolute() else (workspace_root / raw).resolve()
    try:
        candidate.relative_to(workspace_root)
    except ValueError as exc:
        raise PermissionError(
            f"Access denied: '{relative_or_abs_path}' is outside the task workspace."
        ) from exc

    name_lower = candidate.name.lower()
    if name_lower == ".env" or name_lower.startswith(".env.") or name_lower.endswith(".session"):
        raise PermissionError(f"Access denied to sensitive file: {candidate.name}")
    return candidate


def check_shell_command_safe(command: str) -> tuple[bool, str]:
    """Reject commands attempting to inspect secrets, sessions, or damage host files."""
    if not command or not command.strip():
        return False, "Empty command."
    for pattern in BLOCKED_SHELL_PATTERNS:
        if pattern.search(command):
            return (
                False,
                "Blocked command: accessing credentials, session files, environment dumps, "
                "or destructive host paths is prohibited.",
            )
    return True, ""
