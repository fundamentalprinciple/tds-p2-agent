"""
Lists your recent Telegram groups/chats and verifies access to @tdsiitmbot.
Use this to find your exact numeric P2_GROUP_ID for your .env file.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from telethon import TelegramClient
from telethon.sessions import StringSession

from src.config import Settings


async def main() -> None:
    settings = Settings.from_env(".env")
    async with TelegramClient(
        StringSession(settings.tg_string_session),
        settings.tg_api_id,
        settings.tg_api_hash,
    ) as client:
        me = await client.get_me()
        print(f"Logged in as: {me.first_name} (@{me.username or 'none'}, id={me.id})\n")

        try:
            bot = await client.get_entity(settings.bot_username)
            print(f"[OK] Found @{settings.bot_username} -> id={bot.id}\n")
        except Exception as exc:
            print(f"[WARN] Could not resolve @{settings.bot_username}: {exc}")
            print("       Open Telegram and send /start to @tdsiitmbot first.\n")

        print("Your Groups & Channels (copy the ID of your TDS P2 group into P2_GROUP_ID):")
        print("-" * 78)
        async for dialog in client.iter_dialogs(limit=60):
            if dialog.is_group or dialog.is_channel:
                kind = "GROUP" if dialog.is_group else "CHANNEL"
                print(f"{kind:<8} | ID: {dialog.id:<16} | Name: {dialog.name}")


if __name__ == "__main__":
    asyncio.run(main())
