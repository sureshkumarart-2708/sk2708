"""
Download ALL Kotak Neo Scrip Master CSV Data Files (NSE, NFO, BSE, BFO, MCX, CDS)
into the local `data/` directory.
Only requires `KOTAK_CONSUMER_KEY` in `.env` (no TOTP/MPIN required for Scrip Master).
"""

import os
from pathlib import Path

import httpx
from dotenv import load_dotenv
from neo_api_client import NeoAPI

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
load_dotenv(BASE_DIR / ".env")


def main():
    consumer_key = os.getenv("KOTAK_CONSUMER_KEY", "").strip()
    if not consumer_key or "your_" in consumer_key:
        raise SystemExit("Please create `.env` (copy from `env.example`) and set KOTAK_CONSUMER_KEY first.")

    client = NeoAPI(consumer_key=consumer_key, environment="prod")
    resp = client.scrip_master()
    urls = resp.get("filesPaths", []) if isinstance(resp, dict) else []
    if not urls:
        raise SystemExit(f"Could not fetch filesPaths from Kotak Neo Scrip Master: {resp}")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Found {len(urls)} Kotak Neo Scrip Master files. Downloading into: {DATA_DIR}")

    with httpx.Client(timeout=60.0, follow_redirects=True) as http:
        for url in urls:
            filename = url.split("/")[-1].split("?")[0] or "scrip_master.csv"
            dest = DATA_DIR / filename
            print(f"  -> Downloading {filename} ...")
            r = http.get(url)
            r.raise_for_status()
            dest.write_bytes(r.content)
            print(f"     Saved {dest} ({len(r.content):,} bytes)")

    print("Done! All Kotak Neo data CSV files are ready inside `data/`.")


if __name__ == "__main__":
    main()
