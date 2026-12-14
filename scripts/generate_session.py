"""
One-time interactive script to generate a Telegram StringSession for your personal account.
Run this LOCALLY on your laptop (never share the output string or login code with anyone).
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from telethon.sessions import StringSession
from telethon.sync import TelegramClient


def main() -> None:
    if Path(".env").exists():
        load_dotenv(".env")

    api_id_raw = os.getenv("TG_API_ID") or input("Enter TG_API_ID (from https://my.telegram.org/apps): ").strip()
    api_hash = os.getenv("TG_API_HASH") or input("Enter TG_API_HASH: ").strip()

    print("\nStarting interactive Telegram login (phone number, OTP code, and optional 2FA password)...")
    with TelegramClient(StringSession(), int(api_id_raw), api_hash) as client:
        me = client.get_me()
        session_str = client.session.save()
        print("\n" + "=" * 72)
        print(f"Logged in successfully as: {me.first_name} (@{me.username or 'no_username'})")
        print("Paste the line below into your .env file (KEEP IT STRICTLY SECRET!):")
        print("=" * 72)
        print(f"TG_STRING_SESSION={session_str}")
        print("=" * 72)


if __name__ == "__main__":
    main()
