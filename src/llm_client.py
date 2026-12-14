from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import time
from pathlib import Path
from typing import Any, Optional

from openai import AsyncOpenAI

from .config import Settings

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 180.0


def _is_gemini4_model(model_name: str) -> bool:
    return "gemini-4" in (model_name or "").lower()


class LLMClient:
    """Async OpenAI-compatible client with fast multi-tier failover and 3-minute circuit breaker."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._cooldown_until: dict[str, float] = {}
        self.primary = AsyncOpenAI(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            timeout=35.0,
            max_retries=0,
        )
        self.fallback: Optional[AsyncOpenAI] = None
        if settings.fallback_llm_model and settings.fallback_llm_api_key:
            self.fallback = AsyncOpenAI(
                base_url=settings.fallback_llm_base_url or settings.llm_base_url,
                api_key=settings.fallback_llm_api_key,
                timeout=35.0,
                max_retries=0,
            )

    def _candidate_chain(self, primary_model: str) -> list[tuple[AsyncOpenAI, str]]:
        candidates: list[tuple[AsyncOpenAI, str]] = []
        seen: set[str] = set()

        def add(client: Optional[AsyncOpenAI], model: str) -> None:
            m = (model or "").strip()
            if client and m and m not in seen:
                seen.add(m)
                candidates.append((client, m))

        add(self.primary, primary_model)
        add(self.fallback, self.settings.fallback_llm_model)
        if "generativelanguage.googleapis.com" in (self.settings.llm_base_url or ""):
            add(self.primary, "gemini-3-flash-preview")
        add(self.primary, self.settings.triage_model)
        return candidates

    def _build_kwargs(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        if tools is not None:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        if _is_gemini4_model(model):
            effort = (reasoning_effort or self.settings.llm_reasoning_effort or "").strip().lower()
            if effort in {"low", "medium", "high", "xhigh"}:
                kwargs["reasoning_effort"] = effort
            if max_tokens is not None and max_tokens >= 2048:
                kwargs["max_tokens"] = max_tokens
        else:
            if temperature is not None:
                kwargs["temperature"] = temperature
            if max_tokens is not None:
                kwargs["max_tokens"] = max_tokens
            if reasoning_effort:
                kwargs["reasoning_effort"] = reasoning_effort

        return kwargs

    async def _call_with_failover(
        self,
        primary_model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> Any:
        chain = self._candidate_chain(primary_model)
        now = time.time()
        healthy = [(c, m) for c, m in chain if now >= self._cooldown_until.get(m, 0.0)]
        ordered = healthy if healthy else list(reversed(chain))

        last_err: Optional[Exception] = None
        for client, model in ordered:
            kwargs = self._build_kwargs(
                model=model,
                messages=messages,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            try:
                return await client.chat.completions.create(**kwargs)
            except Exception as exc:
                last_err = exc
                self._cooldown_until[model] = time.time() + COOLDOWN_SECONDS
                logger.warning("LLM (%s) failed (%s); cooling down 180s and failing over...", model, exc)

        # Final short retry across fastest-first if every tier errored simultaneously
        await asyncio.sleep(3)
        for client, model in reversed(chain):
            kwargs = self._build_kwargs(
                model=model,
                messages=messages,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            try:
                resp = await client.chat.completions.create(**kwargs)
                self._cooldown_until.pop(model, None)
                return resp
            except Exception as exc:
                last_err = exc
                logger.warning("Final retry LLM (%s) failed (%s)", model, exc)

        assert last_err is not None
        raise last_err

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float = 0.1,
    ) -> Any:
        return await self._call_with_failover(
            primary_model=self.settings.llm_model,
            messages=messages,
            tools=tools,
            temperature=temperature,
        )

    async def triage_group_message(self, system_prompt: str, user_prompt: str) -> tuple[bool, str]:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        kwargs = self._build_kwargs(
            model=self.settings.triage_model,
            messages=messages,
            temperature=0.0,
            max_tokens=200 if not _is_gemini4_model(self.settings.triage_model) else None,
            reasoning_effort="low" if _is_gemini4_model(self.settings.triage_model) else None,
        )
        try:
            resp = await self.primary.chat.completions.create(**kwargs)
            raw = (resp.choices[0].message.content or "").strip()
            start = raw.find("{")
            end = raw.rfind("}")
            if start != -1 and end != -1 and end > start:
                parsed = json.loads(raw[start : end + 1])
                return bool(parsed.get("should_act", False)), str(parsed.get("reason", ""))
            return False, f"Unparseable triage output: {raw[:100]}"
        except Exception as exc:
            logger.warning("Group triage failed (%s); defaulting to should_act=False", exc)
            return False, f"Triage error: {exc}"

    async def inspect_image(self, image_path: Path, question: str) -> str:
        mime_type, _ = mimetypes.guess_type(str(image_path))
        if not mime_type or not mime_type.startswith("image/"):
            mime_type = "image/png"
        encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
        data_url = f"data:{mime_type};base64,{encoded}"

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": question},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ]
        resp = await self._call_with_failover(
            primary_model=self.settings.vision_model,
            messages=messages,
            temperature=0.0,
            max_tokens=2048,
        )
        return (resp.choices[0].message.content or "").strip()
