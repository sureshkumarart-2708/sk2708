"""Startup Self-Check & Auto-Repair Agent for Kotak Safe Paper Trader.

Verifies Python packages, strict paper-only safety locks, .env config,
Scrip Master CSV freshness (auto-refreshes if missing/stale when online),
Kotak Neo Option Chain connectivity, and paper_state.json integrity.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
_VOL_PATH = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip() or os.getenv("PERSISTENT_DIR", "").strip()
STORAGE_DIR = Path(_VOL_PATH) if (_VOL_PATH and Path(_VOL_PATH).exists()) else BASE_DIR
STATE_FILE = STORAGE_DIR / "paper_state.json"
HEALTH_FILE = STORAGE_DIR / "health_status.json"

REQUIRED_CSV_FILES = ("nse_fo.csv", "bse_fo.csv", "nse_cm-v1.csv", "bse_cm-v1.csv")
DEFAULT_CAPITAL = 75000.0


def _check_packages() -> Dict[str, Any]:
    missing: List[str] = []
    for mod in ("neo_api_client", "dotenv", "pyotp"):
        try:
            importlib.import_module(mod)
        except Exception:
            missing.append(mod)
    if missing:
        return {"name": "packages", "status": "FAIL", "detail": f"Missing packages: {', '.join(missing)}"}
    return {"name": "packages", "status": "PASS", "detail": "neo_api_client, python-dotenv, pyotp OK"}


def _check_safety_and_env() -> Dict[str, Any]:
    env_path = BASE_DIR / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)
    paper_only = os.getenv("PAPER_TRADING_ONLY", "true").strip().lower() == "true"
    live_orders = os.getenv("ENABLE_LIVE_ORDERS", "false").strip().lower() == "true"
    if not paper_only or live_orders:
        return {
            "name": "env_config",
            "status": "FAIL",
            "detail": "Safety lock violated: PAPER_TRADING_ONLY must be true and ENABLE_LIVE_ORDERS must be false",
        }

    consumer_key = os.getenv("KOTAK_CONSUMER_KEY", "").strip()
    if not consumer_key or "your_" in consumer_key:
        return {"name": "env_config", "status": "FAIL", "detail": "KOTAK_CONSUMER_KEY is missing or placeholder"}

    totp = os.getenv("KOTAK_TOTP_SECRET", "").strip().replace(" ", "")
    note = "Paper-safe Consumer Key ready"
    try:
        from kotak_ws_bridge import is_valid_base32_totp

        if is_valid_base32_totp(totp):
            note += " (Base32 TOTP + WebSocket Auth READY)"
        elif totp.isdigit() and len(totp) == 6:
            note += " (TOTP looks like 6-digit OTP; paste Base32 Secret Key for Live WS & Margin API)"
    except Exception:
        pass
    return {"name": "env_config", "status": "PASS", "detail": note}


def _check_scrip_master(auto_fix: bool, max_age_hours: float = 24.0) -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    missing_or_stale: List[str] = []
    newest_age_hr = None

    for name in REQUIRED_CSV_FILES:
        fp = DATA_DIR / name
        if not fp.exists() or fp.stat().st_size < 1024:
            missing_or_stale.append(f"{name}(missing)")
            continue
        age_hr = (now - fp.stat().st_mtime) / 3600.0
        newest_age_hr = age_hr if newest_age_hr is None else max(newest_age_hr, age_hr)
        if age_hr > max_age_hours:
            missing_or_stale.append(f"{name}({age_hr:.1f}h old)")

    if missing_or_stale and auto_fix and (BASE_DIR / "fetch_all_data_files.py").exists():
        try:
            proc = subprocess.run(
                [sys.executable, str(BASE_DIR / "fetch_all_data_files.py")],
                cwd=str(BASE_DIR),
                capture_output=True,
                text=True,
                timeout=45,
            )
            if proc.returncode == 0:
                return {
                    "name": "scrip_master",
                    "status": "FIXED",
                    "detail": f"Refreshed CSV files automatically ({', '.join(missing_or_stale)})",
                }
            return {
                "name": "scrip_master",
                "status": "WARN",
                "detail": f"CSV refresh skipped/offline; using existing local files ({', '.join(missing_or_stale)})",
            }
        except Exception as exc:
            return {"name": "scrip_master", "status": "WARN", "detail": f"Auto-refresh failed ({exc}); using cached CSVs"}

    if any("(missing)" in x for x in missing_or_stale):
        return {"name": "scrip_master", "status": "FAIL", "detail": f"Missing required CSVs: {', '.join(missing_or_stale)}"}
    if missing_or_stale:
        return {"name": "scrip_master", "status": "WARN", "detail": f"Stale CSVs (offline mode ok): {', '.join(missing_or_stale)}"}
    return {"name": "scrip_master", "status": "PASS", "detail": f"All {len(REQUIRED_CSV_FILES)} CSV files fresh (<= {max_age_hours:.0f}h)"}


def _default_paper_state() -> Dict[str, Any]:
    return {
        "starting_capital": DEFAULT_CAPITAL,
        "cash": DEFAULT_CAPITAL,
        "realized_pnl": 0.0,
        "active_symbol": "NIFTY",
        "strategy_mode": "SAFE_75K",
        "auto_trade_enabled": False,
        "demo_mode": False,
        "daily_goal_notified_date": "",
        "eod_summary_sent_date": "",
        "config": {
            "stop_loss_pct": 18.0,
            "target1_pct": 20.0,
            "target2_pct": 45.0,
            "spread_t1_decay_pct": 40.0,
            "spread_t2_decay_pct": 70.0,
            "spread_sl_pct": 80.0,
            "smart_spread_t1_decay_pct": 35.0,
            "smart_spread_t2_decay_pct": 70.0,
            "smart_spread_sl_pct": 30.0,
            "smart_min_credit": 20.0,
            "daily_profit_goal": 3750.0,
            "max_daily_loss": 2250.0,
            "max_auto_trades_per_day": 6,
            "live_cooldown_sec": 180,
            "demo_cooldown_sec": 10,
            "max_premium_per_trade": 18000.0,
            "square_off_hhmm": "15:15",
        },
        "open_position": None,
        "closed_trades": [],
        "signal_logs": [],
        "last_trade_date": datetime.now().strftime("%Y-%m-%d"),
    }


def _check_paper_state(auto_fix: bool) -> Dict[str, Any]:
    if not STATE_FILE.exists():
        if auto_fix:
            STATE_FILE.write_text(json.dumps(_default_paper_state(), indent=2), encoding="utf-8")
            return {"name": "paper_wallet", "status": "FIXED", "detail": f"Initialized fresh wallet with Rs.{DEFAULT_CAPITAL:,.0f}"}
        return {"name": "paper_wallet", "status": "FAIL", "detail": "paper_state.json missing"}

    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "cash" not in data or "config" not in data:
            raise ValueError("Missing required keys")
        return {
            "name": "paper_wallet",
            "status": "PASS",
            "detail": f"Cash Rs.{float(data['cash']):,.2f} | Trades: {len(data.get('closed_trades', []))}",
        }
    except Exception as exc:
        if auto_fix:
            backup = BASE_DIR / f"paper_state_corrupt_{int(time.time())}.json.bak"
            STATE_FILE.replace(backup)
            STATE_FILE.write_text(json.dumps(_default_paper_state(), indent=2), encoding="utf-8")
            return {
                "name": "paper_wallet",
                "status": "FIXED",
                "detail": f"Recovered corrupt wallet ({exc}); backed up to {backup.name}",
            }
        return {"name": "paper_wallet", "status": "FAIL", "detail": f"Corrupt paper_state.json: {exc}"}


def _check_kotak_live_api() -> Dict[str, Any]:
    consumer_key = os.getenv("KOTAK_CONSUMER_KEY", "").strip()
    if not consumer_key:
        return {"name": "kotak_api", "status": "FAIL", "detail": "No KOTAK_CONSUMER_KEY"}

    try:
        from kotak_footprint_live import fetch_option_chain_oi

        nifty = fetch_option_chain_oi(consumer_key, "NIFTY")
        sensex = fetch_option_chain_oi(consumer_key, "SENSEX")
        parts: List[str] = []
        if nifty:
            parts.append(f"NIFTY Spot={nifty['spotLtp']} MP={nifty['maxPain']} PCR={nifty['pcr']}")
        if sensex:
            parts.append(f"SENSEX Spot={sensex['spotLtp']} MP={sensex['maxPain']} PCR={sensex['pcr']}")
        if parts:
            return {"name": "kotak_api", "status": "PASS", "detail": " | ".join(parts)}
        return {"name": "kotak_api", "status": "WARN", "detail": "API returned empty chain (market closed or unavailable; Demo Mode available)"}
    except Exception as exc:
        return {"name": "kotak_api", "status": "WARN", "detail": f"Offline / unreachable ({type(exc).__name__}); Demo Sim Mode available"}


def _check_telegram() -> Dict[str, Any]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if token and chat_id and "your_" not in token and "your_" not in chat_id:
        return {"name": "telegram", "status": "PASS", "detail": "TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID configured"}
    return {"name": "telegram", "status": "WARN", "detail": "Not linked yet (run LINK_TELEGRAM.bat to receive live Telegram alerts)"}


def run_healthcheck(auto_fix: bool = True, check_api: bool = True) -> Dict[str, Any]:
    """Run all startup checks and persist health_status.json."""
    checks = [
        _check_packages(),
        _check_safety_and_env(),
        _check_scrip_master(auto_fix=auto_fix),
        _check_paper_state(auto_fix=auto_fix),
        _check_telegram(),
    ]
    if check_api:
        checks.append(_check_kotak_live_api())

    statuses = {c["status"] for c in checks}
    if "FAIL" in statuses:
        overall = "FAIL"
    elif "WARN" in statuses:
        overall = "WARN"
    elif "FIXED" in statuses:
        overall = "FIXED"
    else:
        overall = "PASS"

    report = {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "overall": overall,
        "ready": overall != "FAIL",
        "checks": checks,
    }
    HEALTH_FILE.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Kotak Safe Paper Trader Startup Health-Check")
    parser.add_argument("--no-fix", action="store_true", help="Report issues without auto-repairing")
    parser.add_argument("--skip-api", action="store_true", help="Skip live Kotak Option Chain ping")
    parser.add_argument("--morning-brief", action="store_true", help="Print Morning S/R, EOD Max Range & Double Top/Bottom prep")
    parser.add_argument("--send-telegram", action="store_true", help="Send Morning Brief to Telegram when --morning-brief is used")
    parser.add_argument("--json", action="store_true", help="Print JSON report")
    args = parser.parse_args()

    report = run_healthcheck(auto_fix=not args.no_fix, check_api=not args.skip_api)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"=== Kotak Safe Paper Trader Health Check ({report['checked_at']}) ===")
        print(f"Overall Status: {report['overall']} (Ready: {report['ready']})")
        for c in report["checks"]:
            print(f"  [{c['status']:5}] {c['name']:13}: {c['detail']}")

    if args.morning_brief:
        try:
            from morning_briefing import format_morning_telegram, generate_live_briefing
            from telegram_notifier import TelegramNotifier

            notifier = TelegramNotifier()
            for sym in ("NIFTY", "SENSEX"):
                brief = generate_live_briefing(sym)
                txt = format_morning_telegram(brief)
                print("\n" + txt)
                if args.send_telegram:
                    notifier.send_sync(txt)
        except Exception as exc:
            print(f"[Morning Brief skipped: {exc}]")
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
