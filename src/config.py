from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv


def _parse_bool(value: Optional[str], default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_optional_int(value: Optional[str]) -> Optional[int]:
    if value is None or value.strip() == "":
        return None
    return int(value.strip())


@dataclass
class Settings:
    tg_api_id: int
    tg_api_hash: str
    tg_string_session: str

    bot_username: str = "tdsiitmbot"
    p2_group_id: Optional[int] = None
    p2_teammates: list[str] = field(default_factory=list)

    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_api_key: str = ""
    llm_model: str = "gemini-4-hydrogen"
    vision_model: str = "gemini-4-hydrogen"
    triage_model: str = "gemini-3.5-flash-lite"
    llm_reasoning_effort: str = "medium"

    fallback_llm_base_url: str = ""
    fallback_llm_api_key: str = ""
    fallback_llm_model: str = ""

    max_tool_turns: int = 20
    max_retry_attempts: int = 5
    task_soft_timeout_seconds: int = 240
    code_exec_timeout_seconds: int = 60
    message_debounce_seconds: float = 3.0
    group_auto_reply: bool = True
    group_active_window_minutes: int = 45

    catchup_enabled: bool = True
    catchup_max_age_seconds: int = 900
    catchup_message_limit: int = 20

    notify_saved_messages: bool = True
    auto_enable_bot_notifications: bool = False

    data_dir: Path = field(default_factory=lambda: Path("./data"))
    workspaces_dir: Path = field(default_factory=lambda: Path("./workspaces"))
    log_level: str = "INFO"
    healthcheck_port: int = 8080

    @classmethod
    def from_env(cls, env_file: Optional[str] = ".env") -> "Settings":
        if env_file and Path(env_file).exists():
            load_dotenv(env_file, override=False)

        api_id_raw = os.getenv("TG_API_ID", "").strip()
        api_hash = os.getenv("TG_API_HASH", "").strip()
        string_session = os.getenv("TG_STRING_SESSION", "").strip()
        llm_api_key = os.getenv("LLM_API_KEY", "").strip()

        missing = []
        if not api_id_raw:
            missing.append("TG_API_ID")
        if not api_hash:
            missing.append("TG_API_HASH")
        if not string_session:
            missing.append("TG_STRING_SESSION")
        if not llm_api_key:
            missing.append("LLM_API_KEY")

        if missing:
            raise ValueError(
                f"Missing required environment variables: {', '.join(missing)}. "
                "Copy .env.example to .env and fill in your credentials."
            )

        llm_base_url = os.getenv(
            "LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"
        ).strip()
        llm_model = os.getenv("LLM_MODEL", "gemini-4-hydrogen").strip()
        vision_model = os.getenv("VISION_MODEL", "").strip() or llm_model
        triage_model = os.getenv("TRIAGE_MODEL", "").strip() or llm_model
        llm_reasoning_effort = os.getenv("LLM_REASONING_EFFORT", "medium").strip().lower()

        fallback_base = os.getenv("FALLBACK_LLM_BASE_URL", "").strip()
        fallback_key = os.getenv("FALLBACK_LLM_API_KEY", "").strip()
        fallback_model = os.getenv("FALLBACK_LLM_MODEL", "").strip()

        if fallback_model and not fallback_base:
            fallback_base = llm_base_url
        if fallback_model and not fallback_key:
            fallback_key = llm_api_key

        data_dir = Path(os.getenv("DATA_DIR", "./data")).resolve()
        workspaces_dir = Path(os.getenv("WORKSPACES_DIR", "./workspaces")).resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
        workspaces_dir.mkdir(parents=True, exist_ok=True)

        return cls(
            tg_api_id=int(api_id_raw),
            tg_api_hash=api_hash,
            tg_string_session=string_session,
            bot_username=os.getenv("BOT_USERNAME", "tdsiitmbot").strip().lstrip("@"),
            p2_group_id=_parse_optional_int(os.getenv("P2_GROUP_ID")),
            p2_teammates=[
                u.strip().lstrip("@").lower()
                for u in os.getenv("P2_TEAMMATES", "").split(",")
                if u.strip().lstrip("@")
            ],
            llm_base_url=llm_base_url,
            llm_api_key=llm_api_key,
            llm_model=llm_model,
            vision_model=vision_model,
            triage_model=triage_model,
            llm_reasoning_effort=llm_reasoning_effort,
            fallback_llm_base_url=fallback_base,
            fallback_llm_api_key=fallback_key,
            fallback_llm_model=fallback_model,
            max_tool_turns=int(os.getenv("MAX_TOOL_TURNS", "20")),
            max_retry_attempts=int(os.getenv("MAX_RETRY_ATTEMPTS", "5")),
            task_soft_timeout_seconds=int(os.getenv("TASK_SOFT_TIMEOUT_SECONDS", "240")),
            code_exec_timeout_seconds=int(os.getenv("CODE_EXEC_TIMEOUT_SECONDS", "60")),
            message_debounce_seconds=float(os.getenv("MESSAGE_DEBOUNCE_SECONDS", "3.0")),
            group_auto_reply=_parse_bool(os.getenv("GROUP_AUTO_REPLY"), True),
            group_active_window_minutes=int(os.getenv("GROUP_ACTIVE_WINDOW_MINUTES", "45")),
            catchup_enabled=_parse_bool(os.getenv("CATCHUP_ENABLED"), True),
            catchup_max_age_seconds=int(os.getenv("CATCHUP_MAX_AGE_SECONDS", "900")),
            catchup_message_limit=int(os.getenv("CATCHUP_MESSAGE_LIMIT", "20")),
            notify_saved_messages=_parse_bool(os.getenv("NOTIFY_SAVED_MESSAGES"), True),
            auto_enable_bot_notifications=_parse_bool(
                os.getenv("AUTO_ENABLE_BOT_NOTIFICATIONS"), False
            ),
            data_dir=data_dir,
            workspaces_dir=workspaces_dir,
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            healthcheck_port=int(os.getenv("HEALTHCHECK_PORT", "8080")),
        )

    def secret_values(self) -> list[str]:
        candidates = [
            self.tg_api_hash,
            self.tg_string_session,
            self.llm_api_key,
            self.fallback_llm_api_key,
        ]
        return [s for s in candidates if s and len(s) >= 8]
