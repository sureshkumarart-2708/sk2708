"""Interactive helper to link Telegram Bot Token & Chat ID cleanly into .env."""

from __future__ import annotations

from pathlib import Path
from dotenv import set_key

from telegram_notifier import TelegramNotifier

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"


def main() -> int:
    print("=== Link Telegram Alerts for Paper Trader ===")
    print("1. Open @BotFather in Telegram -> /newbot -> Copy HTTP API Token")
    print("2. Open @userinfobot in Telegram -> Copy your numeric Id (Chat ID)")
    print("   (Make sure you press Start on your new bot in Telegram first!)\n")

    token = input("Enter TELEGRAM_BOT_TOKEN: ").strip()
    chat_id = input("Enter TELEGRAM_CHAT_ID: ").strip()

    if not token or not chat_id:
        print("Skipped: Token or Chat ID was empty.")
        return 1

    if not ENV_FILE.exists():
        ENV_FILE.touch()

    set_key(str(ENV_FILE), "TELEGRAM_BOT_TOKEN", token, quote_mode="never")
    set_key(str(ENV_FILE), "TELEGRAM_CHAT_ID", chat_id, quote_mode="never")
    print("\nSaved to .env successfully! Sending test message...")

    notifier = TelegramNotifier()
    ok, msg = notifier.send_sync(
        "✅ Kotak Safe Paper-Trader Connected!\n"
        "Daily Capital: Rs.75,000 | Daily Goal: Rs.3,750\n"
        "Entry, Target 1, Target 2, SL & EOD alerts will arrive here."
    )
    print(f"Result: {'SUCCESS' if ok else 'FAILED'} - {msg}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
