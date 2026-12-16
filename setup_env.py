"""
Interactive safe helper to create `.env` locally without Notepad `.txt` issues.
Prompts only on your local terminal and writes `.env` in this folder.
"""

from getpass import getpass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"


def main():
    print("=== Kotak Safe Paper Trader — Local .env Setup ===")
    print("Note: Only KOTAK_CONSUMER_KEY is required right now to download Scrip Master CSV files.")
    print("Press Enter to skip optional fields for later.\n")

    consumer_key = input("1. Enter KOTAK_CONSUMER_KEY: ").strip()
    ucc = input("2. Enter KOTAK_UCC (Client Code, optional now): ").strip() or "your_ucc_here"
    mobile = input("3. Enter KOTAK_MOBILE_NUMBER (+91..., optional now): ").strip() or "+91XXXXXXXXXX"
    mpin = getpass("4. Enter KOTAK_MPIN (hidden, optional now): ").strip() or "your_6_digit_mpin"
    totp_secret = input("5. Enter KOTAK_TOTP_SECRET (optional): ").strip()
    segment = input("6. Exchange Segment [nse_fo]: ").strip() or "nse_fo"
    symbol = input("7. Symbol [NIFTY]: ").strip() or "NIFTY"

    content = f"""PAPER_TRADING_ONLY=true
ENABLE_LIVE_ORDERS=false

KOTAK_CONSUMER_KEY={consumer_key}
KOTAK_UCC={ucc}
KOTAK_MOBILE_NUMBER={mobile}
KOTAK_MPIN={mpin}
KOTAK_TOTP_SECRET={totp_secret}

EXCHANGE_SEGMENT={segment}
SYMBOL={symbol}
INSTRUMENT_TOKEN=

TIMEFRAME_SECONDS=60
FOOTPRINT_TICK_SIZE=5.0
IMBALANCE_RATIO=3.0
IMBALANCE_MIN_VOL=40
PORT=8765
"""
    ENV_PATH.write_text(content, encoding="utf-8")
    print(f"\nSaved successfully to: {ENV_PATH}")
    print("Next step: run `python fetch_all_data_files.py`")


if __name__ == "__main__":
    main()
