"""Auto Paper-Trade Engine (Buying T1/T2 + Hedged Credit Spreads + Telegram Alerts).

Supports switchable NIFTY (nse_fo, lot 65) and SENSEX (bse_fo, lot 20) under
Rs.75,000 virtual capital with Rs.3,750 Daily Profit Goal & -Rs.2,250 Risk Lock.
Strictly 100% Paper-Trading & Read-Only market data.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import random
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

IST_TZ = timezone(timedelta(hours=5, minutes=30))


def _ist_now() -> datetime:
    return datetime.now(IST_TZ).replace(tzinfo=None)

from dotenv import load_dotenv

from telegram_notifier import TelegramNotifier
from kotak_ws_bridge import KotakLiveSessionBridge, save_totp_secret
from sahi_connector import (
    fetch_sahi_next_expiry_option_chain,
    fetch_sahi_option_chain_oi,
    get_sahi_funds,
    get_sahi_orders,
    get_sahi_status,
    place_sahi_option_order,
    is_sahi_configured,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
_VOL_PATH = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip() or os.getenv("PERSISTENT_DIR", "").strip()
STORAGE_DIR = Path(_VOL_PATH) if (_VOL_PATH and Path(_VOL_PATH).exists()) else BASE_DIR
STATE_FILE = STORAGE_DIR / "paper_state.json"
TRADES_CSV = STORAGE_DIR / "paper_trades.csv"
CHAIN_HISTORY_FILE = STORAGE_DIR / "live_chain_history.jsonl"

if (BASE_DIR / ".env").exists():
    load_dotenv(BASE_DIR / ".env")
if (STORAGE_DIR / ".env").exists() and STORAGE_DIR != BASE_DIR:
    load_dotenv(STORAGE_DIR / ".env", override=True)

PAPER_TRADING_ONLY = os.getenv("PAPER_TRADING_ONLY", "true").strip().lower() == "true"
ENABLE_LIVE_ORDERS = os.getenv("ENABLE_LIVE_ORDERS", "false").strip().lower() == "true"
if not PAPER_TRADING_ONLY or ENABLE_LIVE_ORDERS:
    raise RuntimeError("Safety Lock: Only PAPER_TRADING_ONLY=true and ENABLE_LIVE_ORDERS=false are allowed.")


SYMBOL_SPECS: Dict[str, Dict[str, Any]] = {
    "NIFTY": {
        "csv_file": "nse_fo.csv",
        "strike_step": 50,
        "min_move_pts": 8.0,
        "min_room_pts": 35.0,
        "default_lot_size": 65,
        "demo_base_spot": 25950.0,
        "demo_tick_sigma": 6.5,
        "demo_iv": 115.0,
    },
    "SENSEX": {
        "csv_file": "bse_fo.csv",
        "strike_step": 100,
        "min_move_pts": 25.0,
        "min_room_pts": 100.0,
        "default_lot_size": 20,
        "demo_base_spot": 84000.0,
        "demo_tick_sigma": 20.0,
        "demo_iv": 320.0,
    },
}


def resolve_lot_sizes() -> Dict[str, int]:
    """Read nearest active expiry lot sizes for NIFTY & SENSEX from Scrip Master CSVs."""
    sizes: Dict[str, int] = {sym: spec["default_lot_size"] for sym, spec in SYMBOL_SPECS.items()}
    for sym, spec in SYMBOL_SPECS.items():
        fp = DATA_DIR / spec["csv_file"]
        if not fp.exists():
            continue
        try:
            candidates: List[Tuple[str, int]] = []
            with fp.open("r", encoding="utf-8", errors="ignore") as f:
                for row in csv.DictReader(f):
                    if row.get("pSymbolName") == sym and row.get("pOptionType") in ("CE", "PE"):
                        trd = (row.get("pTrdSymbol") or "").strip()
                        lot_raw = (row.get("lLotSize") or row.get("iLotSize") or "").strip()
                        if trd and lot_raw.isdigit():
                            candidates.append((trd, int(lot_raw)))
                            if len(candidates) >= 200:
                                break
            if candidates:
                cur_year = [c for c in candidates if f"{sym}26" in c[0]]
                chosen = cur_year[0] if cur_year else sorted(candidates, key=lambda x: x[0])[0]
                if chosen[1] > 0:
                    sizes[sym] = chosen[1]
        except Exception:
            pass
    return sizes


class DemoOptionChainSimulator:
    """Smooth realistic Option Chain simulator for NIFTY & SENSEX when market is closed."""

    def __init__(self) -> None:
        self._spots: Dict[str, float] = {k: float(v["demo_base_spot"]) for k, v in SYMBOL_SPECS.items()}
        self._drifts: Dict[str, float] = {"NIFTY": 2.1, "SENSEX": 6.5}
        self._steps: Dict[str, int] = {"NIFTY": 0, "SENSEX": 0}

    def next_snapshot(self, symbol: str) -> dict:
        sym = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
        spec = SYMBOL_SPECS[sym]
        step = spec["strike_step"]

        self._steps[sym] += 1
        if self._steps[sym] % 22 == 0:
            self._drifts[sym] = -self._drifts[sym]

        noise = random.gauss(0.0, spec["demo_tick_sigma"] * 0.4)
        self._spots[sym] = round(self._spots[sym] + self._drifts[sym] + noise, 2)
        spot = self._spots[sym]

        atm = int(round(spot / step) * step)
        drift_bull = self._drifts[sym] > 0
        pcr_bias = 1.20 if drift_bull else 0.72
        strikes: List[dict] = []
        for offset in range(-7, 8):
            k = atm + offset * step
            intrinsic_ce = max(0.0, spot - k)
            intrinsic_pe = max(0.0, k - spot)
            dist = abs(spot - k) / step
            time_val = round(max(4.0, (spec["demo_iv"] * 0.35) * math.exp(-0.28 * dist)), 2)

            ce_ltp = round(max(1.5, intrinsic_ce + time_val), 2)
            pe_ltp = round(max(1.5, intrinsic_pe + time_val), 2)

            base_oi = 4_500_000 if sym == "NIFTY" else 5_500_000
            ce_wall_boost = 2.1 if offset in (2, 3) else (1.5 if offset > 0 else 0.45)
            pe_wall_boost = 2.1 if offset in (-2, -3) else (1.5 if offset < 0 else 0.45)
            call_oi = int(base_oi * ce_wall_boost * (1.0 if drift_bull else 1.35))
            put_oi = int(base_oi * pe_wall_boost * (1.35 if drift_bull else 0.92))

            strikes.append(
                {
                    "strike": k,
                    "callOi": call_oi,
                    "callOiChg": int(call_oi * (0.04 if not drift_bull else -0.02)),
                    "callLtp": ce_ltp,
                    "putOi": put_oi,
                    "putOiChg": int(put_oi * (0.06 if drift_bull else -0.02)),
                    "putLtp": pe_ltp,
                }
            )

        total_ce = sum(s["callOi"] for s in strikes)
        total_pe = sum(s["putOi"] for s in strikes)
        max_ce_strike = max(strikes, key=lambda s: s["callOi"])["strike"]
        max_pe_strike = max(strikes, key=lambda s: s["putOi"])["strike"]
        best_pain = min(
            strikes,
            key=lambda cand: sum(
                max(0, cand["strike"] - x["strike"]) * x["callOi"] + max(0, x["strike"] - cand["strike"]) * x["putOi"]
                for x in strikes
            ),
        )["strike"]

        return {
            "expiry": "DEMO-EXP",
            "totalCallOi": total_ce,
            "totalPutOi": total_pe,
            "pcr": round(pcr_bias, 2) if total_ce else 1.0,
            "maxCallOiStrike": max_ce_strike,
            "maxPutOiStrike": max_pe_strike,
            "maxPain": best_pain,
            "spotLtp": spot,
            "futureToken": f"{sym}-FUT-DEMO",
            "futureSymbol": f"{sym}FUT",
            "futureLtp": round(spot + (35.0 if sym == "NIFTY" else 110.0), 2),
            "updatedAt": datetime.now().strftime("%H:%M:%S"),
            "strikes": strikes,
            "source": "DEMO",
        }


class PaperTradeEngine:
    """Stateful Option Buying, Hedged Spreads, Iron Condor/Fly, Debit, Calendar & AGY_QUANT Engine."""

    VALID_STRATEGIES = (
        "GAMMA_BLAST",
        "AGY_QUANT",
        "SAFE_75K",
        "IRON_FLY",
        "DEBIT_SPREAD",
        "CALENDAR",
        "EVENT_STRADDLE",
        "SMART_SPREAD",
        "HYBRID",
        "BUYING",
        "SPREAD",
    )

    def __init__(self, demo_mode: bool = False, notifier: Optional[TelegramNotifier] = None) -> None:
        self.lock = threading.Lock()
        self.consumer_key = os.getenv("KOTAK_CONSUMER_KEY", "").strip()
        self.lot_sizes = resolve_lot_sizes()
        self.demo_sim = DemoOptionChainSimulator()
        self.notifier = notifier or TelegramNotifier()
        self.spot_histories: Dict[str, Deque[dict]] = {
            "NIFTY": deque(maxlen=600),
            "SENSEX": deque(maxlen=600),
        }
        self.last_gamma_status: str = "SCANNING"
        self.vwap_acc: Dict[str, Dict[str, float]] = {
            "NIFTY": {"num": 0.0, "den": 0.0, "last_spot": 0.0, "val": 0.0},
            "SENSEX": {"num": 0.0, "den": 0.0, "last_spot": 0.0, "val": 0.0},
        }
        self.opening_ranges: Dict[str, Dict[str, Any]] = {
            "NIFTY": {"date": "", "orh": 0.0, "orl": 0.0},
            "SENSEX": {"date": "", "orh": 0.0, "orl": 0.0},
        }
        self.latest_chains: Dict[str, Optional[dict]] = {"NIFTY": None, "SENSEX": None}
        self.secondary_chain_ts: float = 0.0
        self._secondary_chain_fetching: bool = False
        self.next_expiry_chains: Dict[str, Optional[dict]] = {"NIFTY": None, "SENSEX": None}
        self.next_exp_ts: Dict[str, float] = {"NIFTY": 0.0, "SENSEX": 0.0}
        self.morning_briefings: Dict[str, Optional[dict]] = {"NIFTY": None, "SENSEX": None}
        self.morning_briefing_ts: Dict[str, float] = {"NIFTY": 0.0, "SENSEX": 0.0}
        self.market_ticker: Dict[str, Any] = {
            "NIFTY": None,
            "SENSEX": None,
            "VIX": None,
            "vix_mood": "--",
            "updated_at": "--",
        }
        self.market_ticker_ts: float = 0.0
        self.mtf_trends: Dict[str, Optional[dict]] = {"NIFTY": None, "SENSEX": None}
        self.mtf_ts: Dict[str, float] = {"NIFTY": 0.0, "SENSEX": 0.0}
        self.latest_backtest: Dict[str, Optional[dict]] = {"NIFTY": None, "SENSEX": None}
        self._ticker_fetching: bool = False
        self._mtf_fetching: bool = False
        self._next_exp_fetching: bool = False
        self._briefing_fetching: bool = False
        self.last_exit_ts: float = 0.0
        self.last_exit_ts_2: float = 0.0
        self.last_gamma_exit_ts: float = 0.0
        self.last_exit_reason: str = ""
        self.last_exit_reason_2: str = ""
        self._kotak_backoff_until: float = 0.0
        try:
            from quantum_v3 import IvRegimeTracker

            self.iv_tracker_v3: Optional[Any] = IvRegimeTracker()
        except Exception:
            self.iv_tracker_v3 = None
        self._last_idx_switch_ts: float = 0.0
        self.f1_telemetry: Dict[str, Any] = {
            "enabled": False,
            "pace_mode": "STANDBY",
            "radio_call": "Pit-Wall Standby",
            "car1_status": "IDLE",
            "car2_status": "IDLE",
            "combined_unrel": 0.0,
            "car1_unrel": 0.0,
            "car2_unrel": 0.0,
        }
        self.started_ts: float = time.time()
        self.last_scan_at: str = "--"
        self.agent_phase: str = "Initializing"
        self.last_decision: str = "Initializing feed..."
        self.feed_status: str = "Starting..."

        self.kotak_bridge = KotakLiveSessionBridge()
        self.state = self._load_or_init_state(demo_mode=demo_mode)
        self._ensure_csv_header()
        if not self.state.get("demo_mode", False) and self.kotak_bridge.get_totp_mode() == "BASE32_READY":
            self.kotak_bridge.connect_async()

    def _default_state(self, demo_mode: bool = False) -> Dict[str, Any]:
        return {
            "starting_capital": 75000.0,
            "cash": 75000.0,
            "realized_pnl": 0.0,
            "active_symbol": "NIFTY",
            "strategy_mode": "SAFE_75K",
            "auto_trade_enabled": False,
            "demo_mode": demo_mode,
            "daily_goal_notified_date": "",
            "eod_summary_sent_date": "",
            "morning_briefing_sent_date": "",
            "metrics": {
                "scans_total": 0,
                "signals_detected": 0,
                "entries_executed": 0,
                "auto_entries": 0,
                "manual_entries": 0,
                "skipped_signals": 0,
                "t1_hits": 0,
                "t2_hits": 0,
                "sl_hits": 0,
                "last_skip_reason": "--",
            },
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
                "daily_profit_goal": 0.0,
                "max_daily_loss": 0.0,
                "max_auto_trades_per_day": 25,
                "live_cooldown_sec": 180,
                "demo_cooldown_sec": 10,
                "max_premium_per_trade": 18000.0,
                "square_off_hhmm": "15:15",
                "safe_75k_tp_inr": 1350.0,
                "safe_75k_sl_inr": 1100.0,
                "safe_75k_max_entries": 6,
                "auto_compounding": False,
                "compounding_goal_pct": 5.0,
                "compounding_risk_pct": 3.0,
                "compounding_lot_multiplier": 1,
                "trailing_lock_enabled": True,
                "trailing_lock_trigger_inr": 900.0,
                "trailing_lock_min_floor_inr": 350.0,
                "trailing_lock_keep_pct": 0.45,
                "goal_rotation_enabled": True,
                "stall_exit_sec": 720.0,
                "stall_idle_sec": 240.0,
                "stall_min_profit_inr": 260.0,
                "fast_rotate_cooldown_sec": 5.0,
                "day_ratchet_enabled": False,
                "day_profit_peak_inr": 0.0,
                "day_ratchet_floor_inr": 0.0,
                "day_ratchet_date": "",
                "day_milestone_tier": 0,
                "auto_index_switch": False,
                "f1_team_enabled": False,
                "vix14_safeguard_enabled": False,
                "car1_sell_enabled": True,
                "gap_shield_enabled": True,
                "gap_shield_pct": 0.8,
                "realistic_execution_match": True,
                "condor_auto_adjust_enabled": True,
                "chain_recorder_enabled": True,
                "gamma_budget_inr": 20000.0,
                "gamma_pool_inr": 25000.0,
                "selling_pool_inr": 75000.0,
                "gamma_sl_pct": 18.0,
                "gamma_max_shots_day": 50,
                "gamma_cooldown_sec": 60.0,
                "gamma_nifty_only": False,
                "gamma_sensex_only": False,
                "gamma_strike_mode": "ATM",
                "gamma_start_hhmmss": "09:18:00",
                "disable_daily_loss_lock": True,
                "gamma_no_brakes": False,
                "quant_buy_enabled": False,
                "quant_v3_mode": "ACTIVE",
                "execution_mode": os.getenv("EXECUTION_MODE", "PAPER").strip().upper() if os.getenv("EXECUTION_MODE", "PAPER").strip().upper() in ("PAPER", "LIVE") else "PAPER",
                "max_z_exhaustion": 2.5,
                "post_win_cooldown_sec": 60.0,
                "max_lots_per_trade": 4,
                "early_vwap_flip_ticks": 12,
                "gamma_blast_enabled": False,
                "strike_type": "ATM",
                "lot_mode": "1",
            },
            "open_position": None,
            "open_position_2": None,
            "closed_trades": [],
            "audit_trades": [],
            "signal_logs": [],
            "last_trade_date": datetime.now().strftime("%Y-%m-%d"),
        }

    def _normalize_state(self, data: Dict[str, Any], demo_mode: bool) -> Dict[str, Any]:
        base = self._default_state(demo_mode=demo_mode)
        for k, v in base.items():
            if k not in data:
                data[k] = v
        for ck, cv in base["config"].items():
            data["config"].setdefault(ck, cv)
        if str(data["config"].get("quant_v3_mode", "")).upper() in ("", "SHADOW"):
            data["config"]["quant_v3_mode"] = "ACTIVE"
        metrics = data.setdefault("metrics", {})
        for mk, mv in base["metrics"].items():
            metrics.setdefault(mk, mv)
        if demo_mode:
            data["demo_mode"] = True
        return data

    def _load_or_init_state(self, demo_mode: bool) -> Dict[str, Any]:
        def_prof = os.getenv("DEFAULT_PROFILE", "").strip().upper()
        env_qg1l = def_prof in ("QUANT_GAMMA_1L", "BUYING_ONLY_1L", "GAMMA_QUANT") and not demo_mode
        env_g50 = def_prof in ("GAMMA_50K", "GAMMA_ONLY") and not demo_mode
        env_1l = def_prof in ("1L_PRO", "1L_GAMMA_EXPIRY") and not demo_mode
        env_g25 = def_prof in ("GAMMA_25K", "GAMMA_BLAST") and not demo_mode

        def _apply_boot_profile() -> Dict[str, Any]:
            if env_qg1l:
                cap_env = float(os.getenv("GAMMA_CAPITAL", "100000") or 100000.0)
                shot_env = float(os.getenv("GAMMA_SHOT_BUDGET", str(cap_env)) or cap_env)
                _goal_raw = os.getenv("DAILY_GOAL")
                goal_env = float(_goal_raw) if (_goal_raw is not None and _goal_raw.strip() != "") else 500000.0
                _loss_raw = os.getenv("MAX_DAILY_LOSS")
                no_loss_env = os.getenv("DISABLE_DAILY_LOSS_LOCK", "1").strip() in ("1", "true", "True")
                loss_env = float(_loss_raw) if (_loss_raw is not None and _loss_raw.strip() != "") else (0.0 if no_loss_env else 50000.0)
                if no_loss_env:
                    loss_env = 0.0
                max_e_env = int(os.getenv("MAX_ENTRIES", "25") or 25)
                g_nifty_env = os.getenv("GAMMA_NIFTY_ONLY", "0").strip() in ("1", "true", "True")
                g_sensex_env = os.getenv("GAMMA_SENSEX_ONLY", "1").strip() in ("1", "true", "True")
                if g_sensex_env:
                    g_nifty_env = False
                g_strike_env = (os.getenv("GAMMA_STRIKE_MODE", "HYBRID").strip().upper() or "HYBRID")
                if g_strike_env not in ("ATM", "HYBRID"):
                    g_strike_env = "HYBRID"
                g_start_env = (os.getenv("GAMMA_START_HHMMSS", "09:16:30").strip() or "09:16:30")
                if len(g_start_env) == 5:
                    g_start_env += ":00"
                sym_env = os.getenv("SYMBOL", "SENSEX" if (g_sensex_env or not g_nifty_env) else "NIFTY").strip().upper()
                sq_env = os.getenv("SQUARE_OFF_HHMM", "15:25").strip() or "15:25"
                self.configure_quant_gamma_1l(
                    reset_trades=True,
                    capital=cap_env,
                    budget_inr=shot_env,
                    daily_goal=goal_env,
                    max_daily_loss=loss_env,
                    max_entries=max_e_env,
                    gamma_nifty_only=g_nifty_env,
                    gamma_sensex_only=g_sensex_env,
                    gamma_strike_mode=g_strike_env,
                    gamma_start_hhmmss=g_start_env,
                    disable_daily_loss_lock=no_loss_env,
                    active_symbol=sym_env if sym_env in SYMBOL_SPECS else None,
                    square_off_hhmm=sq_env,
                )
            elif env_g50:
                g_cap_env = float(os.getenv("GAMMA_CAPITAL", "50000") or 50000.0)
                g_shot_env = float(os.getenv("GAMMA_SHOT_BUDGET", str(g_cap_env)) or g_cap_env)
                _goal_raw = os.getenv("DAILY_GOAL")
                goal_env = float(_goal_raw) if (_goal_raw is not None and _goal_raw.strip() != "") else 0.0
                _loss_raw = os.getenv("MAX_DAILY_LOSS")
                loss_env = float(_loss_raw) if (_loss_raw is not None and _loss_raw.strip() != "") else 50000.0
                max_e_env = int(os.getenv("MAX_ENTRIES", "25") or 25)
                g_nifty_env = os.getenv("GAMMA_NIFTY_ONLY", "0").strip() in ("1", "true", "True")
                no_brakes_env = os.getenv("PURE_GAMMA_NO_BRAKES", "1").strip() in ("1", "true", "True")
                sym_env = os.getenv("SYMBOL", "SENSEX" if not g_nifty_env else "NIFTY").strip().upper()
                c1_env = os.getenv("CAR1_SELL_ENABLED", "0").strip() in ("1", "true", "True")
                sq_env = os.getenv("SQUARE_OFF_HHMM", "15:25").strip() or "15:25"
                self.configure_gamma_50k(
                    reset_trades=True,
                    capital=g_cap_env,
                    budget_inr=g_shot_env,
                    daily_goal=goal_env,
                    max_daily_loss=loss_env,
                    max_entries=max_e_env,
                    car1_sell_enabled=c1_env,
                    gamma_nifty_only=g_nifty_env,
                    gamma_no_brakes=no_brakes_env,
                    active_symbol=sym_env if sym_env in SYMBOL_SPECS else None,
                    square_off_hhmm=sq_env,
                )
            elif env_g25:
                self.configure_gamma_25k_expiry(reset_trades=True)
            else:
                g_shot_env = float(os.getenv("GAMMA_SHOT_BUDGET", "20000") or 20000.0)
                max_e_env = int(os.getenv("MAX_ENTRIES", "50") or 50)
                goal_env = float(os.getenv("DAILY_GOAL", "25000") or 25000.0)
                loss_env = float(os.getenv("MAX_DAILY_LOSS", "15000") or 15000.0)
                g_nifty_env = os.getenv("GAMMA_NIFTY_ONLY", "1").strip() in ("1", "true", "True")
                sq_env = os.getenv("SQUARE_OFF_HHMM", "15:25").strip() or "15:25"
                self.configure_one_lakh_pro(
                    reset_trades=True,
                    gamma_shot_budget=g_shot_env,
                    daily_goal=goal_env,
                    max_daily_loss=loss_env,
                    max_entries=max_e_env,
                    auto_index_switch=(os.getenv("AUTO_INDEX_SWITCH", "1").strip() in ("1", "true", "True")),
                    gamma_nifty_only=g_nifty_env,
                    square_off_hhmm=sq_env,
                    gamma_max_shots_day=max_e_env,
                )
            if os.getenv("AUTO_TRADE_ON_BOOT", "1").strip() in ("1", "true", "True"):
                self.state["auto_trade_enabled"] = True
                self._save_state_locked()
            return self.state

        if STATE_FILE.exists():
            try:
                data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "cash" in data and "config" in data:
                    norm = self._normalize_state(data, demo_mode=demo_mode)
                    no_active_trades = (
                        not norm.get("closed_trades")
                        and not norm.get("open_position")
                        and not norm.get("open_position_2")
                    )
                    # Upgrade blank SAFE_75K placeholder OR stale blank profile when DEFAULT_PROFILE=GAMMA_50K switches boot mode!
                    is_blank_default = (
                        no_active_trades
                        and float(norm.get("starting_capital", 0)) == 75000.0
                        and norm.get("strategy_mode") == "SAFE_75K"
                    )
                    target_g50_cap = float(os.getenv("GAMMA_CAPITAL", "50000") or 50000.0)
                    target_qg_cap = float(os.getenv("GAMMA_CAPITAL", "100000") or 100000.0)
                    needs_g50_upgrade = (
                        env_g50
                        and no_active_trades
                        and (
                            norm.get("strategy_mode") != "GAMMA_BLAST"
                            or abs(float(norm.get("starting_capital", 0)) - target_g50_cap) > 1.0
                        )
                    )
                    target_g_sx = os.getenv("GAMMA_SENSEX_ONLY", "1").strip() in ("1", "true", "True")
                    target_g_sm = (os.getenv("GAMMA_STRIKE_MODE", "HYBRID").strip().upper() or "HYBRID")
                    target_g_st = (os.getenv("GAMMA_START_HHMMSS", "09:16:30").strip() or "09:16:30")
                    if len(target_g_st) == 5:
                        target_g_st += ":00"
                    target_no_loss = os.getenv("DISABLE_DAILY_LOSS_LOCK", "1").strip() in ("1", "true", "True")
                    needs_qg_upgrade = (
                        env_qg1l
                        and no_active_trades
                        and (
                            norm.get("strategy_mode") != "GAMMA_BLAST"
                            or not norm.get("config", {}).get("quant_buy_enabled", False)
                            or abs(float(norm.get("starting_capital", 0)) - target_qg_cap) > 1.0
                            or bool(norm.get("config", {}).get("gamma_sensex_only", False)) != target_g_sx
                            or str(norm.get("config", {}).get("gamma_strike_mode", "ATM")).upper() != target_g_sm
                            or str(norm.get("config", {}).get("gamma_start_hhmmss", "09:18:00")) != target_g_st
                            or bool(norm.get("config", {}).get("disable_daily_loss_lock", False)) != target_no_loss
                        )
                    )
                    if ((env_qg1l or env_g50 or env_1l or env_g25) and is_blank_default) or needs_g50_upgrade or needs_qg_upgrade:
                        self.state = norm
                        return _apply_boot_profile()
                    STATE_FILE.write_text(json.dumps(norm, indent=2), encoding="utf-8")
                    return norm
            except Exception:
                pass
        fresh = self._default_state(demo_mode=demo_mode)
        STATE_FILE.write_text(json.dumps(fresh, indent=2), encoding="utf-8")
        if env_qg1l or env_g50 or env_1l or env_g25:
            self.state = fresh
            return _apply_boot_profile()
        return fresh

    def _save_state_locked(self) -> None:
        STATE_FILE.write_text(json.dumps(self.state, indent=2), encoding="utf-8")

    def _ensure_csv_header(self) -> None:
        if not TRADES_CSV.exists():
            with TRADES_CSV.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(
                    ["trade_id", "date", "symbol", "contract", "opt_type", "qty", "entry_time", "entry_ltp", "exit_time", "exit_ltp", "pnl", "exit_reason", "mode"]
                )

    def _append_trade_csv(self, tr: Dict[str, Any]) -> None:
        self._ensure_csv_header()
        with TRADES_CSV.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(
                [
                    tr["id"],
                    tr["date"],
                    tr["symbol"],
                    tr.get("contract", tr["strike"]),
                    tr["opt_type"],
                    tr["qty"],
                    tr["entry_time"],
                    tr["entry_ltp"],
                    tr["exit_time"],
                    tr["exit_ltp"],
                    tr["pnl"],
                    tr["exit_reason"],
                    tr["mode"],
                ]
            )

    def _notify(self, text: str) -> None:
        self.notifier.send_async(text)

    def _log_signal_locked(self, msg: str) -> None:
        self.last_decision = msg
        entry = f"{datetime.now().strftime('%H:%M:%S')} | {msg}"
        logs = self.state.setdefault("signal_logs", [])
        if not logs or logs[0].split(" | ", 1)[-1] != msg:
            logs.insert(0, entry)
            del logs[30:]

    def _calc_execution_slippage_locked(self, pos: dict, exit_px: float, qty: int) -> float:
        """Estimate live Bid/Ask execution slippage (round-trip) for 100-to-100 paper-vs-live parity."""
        if not self.state.get("config", {}).get("realistic_execution_match", True):
            return 0.0
        kind = str(pos.get("kind", "BUY_OPTION"))
        per_unit = max(0.25, float(exit_px) * 0.004) if kind in ("IRON_CONDOR", "IRON_FLY", "CREDIT_SPREAD", "DEBIT_SPREAD") else max(0.15, float(exit_px) * 0.0025)
        return round(min(2.5, per_unit) * max(1, int(qty)), 2)

    def _record_live_chain_locked(self, symbol: str, chain: dict, force: bool = False) -> None:
        """Persist 1-minute live Option Chain ATM window to JSONL for true recorded replay."""
        cfg = self.state.get("config", {})
        if not cfg.get("chain_recorder_enabled", True):
            return
        if not force and chain.get("source") != "LIVE":
            return
        now_ts = time.time()
        last_ts = float(getattr(self, "_last_chain_rec_ts", 0.0))
        if not force and (now_ts - last_ts) < 58.0:
            return
        self._last_chain_rec_ts = now_ts
        spot = float(chain.get("spotLtp") or 0.0)
        strikes = sorted(chain.get("strikes") or [], key=lambda s: abs(float(s.get("strike", 0)) - spot))[:13]
        rec = {
            "ts": int(now_ts),
            "date": datetime.now().strftime("%Y-%m-%d"),
            "time": datetime.now().strftime("%H:%M:%S"),
            "symbol": symbol,
            "spotLtp": spot,
            "futureLtp": float(chain.get("futureLtp") or 0.0),
            "pcr": float(chain.get("pcr") or 0.0),
            "vix": float((self.market_ticker.get("VIX") or {}).get("ltp") or 0.0),
            "strikes": sorted(strikes, key=lambda s: int(s.get("strike", 0))),
        }
        try:
            with CHAIN_HISTORY_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            self.recorded_frames_today = int(getattr(self, "recorded_frames_today", 0)) + 1
        except Exception:
            pass

    def _try_adjust_iron_condor_locked(
        self, pos: dict, chain: dict, symbol: str, spot_now: float, brk_buf: float
    ) -> bool:
        """Delta-Neutral Pro Condor Adjustment: roll safe untested wing once before stopping out."""
        if pos.get("kind") != "IRON_CONDOR" or pos.get("adjusted"):
            return False
        if not self.state.get("config", {}).get("condor_auto_adjust_enabled", True):
            return False
        step = SYMBOL_SPECS[symbol]["strike_step"]
        atm = int(round(spot_now / step) * step)
        break_up = spot_now > float(pos.get("orh", spot_now)) + brk_buf

        if break_up:
            new_s_pe = atm - step
            new_b_pe = new_s_pe - 2 * step
            if new_s_pe <= int(pos["sell_pe"]) or new_s_pe >= int(pos["sell_ce"]) - step:
                return False
            o_sp = self._find_strike_ltp(chain, pos["sell_pe"], "PE")
            o_bp = self._find_strike_ltp(chain, pos["buy_pe"], "PE")
            n_sp = self._find_strike_ltp(chain, new_s_pe, "PE")
            n_bp = self._find_strike_ltp(chain, new_b_pe, "PE")
            if None in (o_sp, o_bp, n_sp, n_bp):
                return False
            gain = round((float(n_sp) - float(n_bp)) - (float(o_sp) - float(o_bp)), 2)
            if gain < 2.0:
                return False
            pos["sell_pe"], pos["buy_pe"] = new_s_pe, new_b_pe
            pos["orh"] = round(spot_now + brk_buf, 2)
            side_msg = f"PUT Wing Rolled Up -> {new_s_pe}/{new_b_pe}"
        else:
            new_s_ce = atm + step
            new_b_ce = new_s_ce + 2 * step
            if new_s_ce >= int(pos["sell_ce"]) or new_s_ce <= int(pos["sell_pe"]) + step:
                return False
            o_sc = self._find_strike_ltp(chain, pos["sell_ce"], "CE")
            o_bc = self._find_strike_ltp(chain, pos["buy_ce"], "CE")
            n_sc = self._find_strike_ltp(chain, new_s_ce, "CE")
            n_bc = self._find_strike_ltp(chain, new_b_ce, "CE")
            if None in (o_sc, o_bc, n_sc, n_bc):
                return False
            gain = round((float(n_sc) - float(n_bc)) - (float(o_sc) - float(o_bc)), 2)
            if gain < 2.0:
                return False
            pos["sell_ce"], pos["buy_ce"] = new_s_ce, new_b_ce
            pos["orl"] = round(spot_now - brk_buf, 2)
            side_msg = f"CALL Wing Rolled Down -> {new_s_ce}/{new_b_ce}"

        pos["entry_ltp"] = round(float(pos["entry_ltp"]) + gain, 2)
        pos["adjusted"] = True
        pos["contract"] = f"{symbol} {pos['sell_pe']}/{pos['sell_ce']} ADJ CONDOR"
        self.agent_phase = f"Adjusted Condor ({side_msg} | +Rs.{gain:.1f} cr)"
        self._log_signal_locked(f"DELTA-NEUTRAL CONDOR ADJUSTED ({pos['contract']}): {side_msg} (+{gain:.2f} cr)")
        self._save_state_locked()
        self._notify(
            f"🔄 DELTA-NEUTRAL CONDOR ADJUSTED\n"
            f"{pos['contract']}\n{side_msg} | Extra Credit: +Rs.{gain:.2f}"
        )
        return True

    def _reset_daily_counters_if_new_day_locked(self) -> None:
        today = datetime.now().strftime("%Y-%m-%d")
        if self.state.get("last_trade_date") != today:
            self.state["last_trade_date"] = today
            self._reset_session_vwap_locked()
            self.recalculate_compounding_locked()

    def _current_equity_locked(self) -> float:
        locked = 0.0
        for sk in ("open_position", "open_position_2"):
            pos = self.state.get(sk)
            if pos:
                locked += float(pos.get("cost", 0.0)) + float(pos.get("unrealized_pnl", 0.0))
        return round(float(self.state.get("cash", 0.0)) + locked, 2)

    def _active_lot_multiplier_locked(self, needed_unit_margin: float = 0.0) -> int:
        cfg = self.state.get("config", {})
        if not cfg.get("auto_compounding", True):
            return 1
        eq = self._current_equity_locked()
        mult = max(1, min(10, int(max(75000.0, eq) // 75000.0)))
        if mult > 1 and needed_unit_margin > 0:
            cash = float(self.state.get("cash", 0.0))
            while mult > 1 and (needed_unit_margin * mult) > cash:
                mult -= 1
        return mult

    def recalculate_compounding_locked(self) -> Dict[str, Any]:
        """Recompute daily Target (5%/6.67%), Risk Lock (-3%), and Lot Step-Up from live Equity."""
        cfg = self.state.setdefault("config", {})
        eq = self._current_equity_locked()
        step_base = max(75000.0, eq)
        mult = max(1, min(10, int(step_base // 75000.0))) if cfg.get("auto_compounding", True) else 1
        cfg["compounding_lot_multiplier"] = mult
        if cfg.get("auto_compounding", True) and not cfg.get("custom_goal_lock", False):
            strat = self.state.get("strategy_mode", "SAFE_75K")
            goal_pct = 6.67 if strat == "AGY_QUANT" else float(cfg.get("compounding_goal_pct", 5.0))
            risk_pct = float(cfg.get("compounding_risk_pct", 3.0))
            eff_eq = max(50000.0, eq)
            cfg["daily_profit_goal"] = round(eff_eq * (goal_pct / 100.0), 2)
            cfg["max_daily_loss"] = round(eff_eq * (risk_pct / 100.0), 2)
        return self._compounding_status_locked()

    def _compounding_status_locked(self) -> Dict[str, Any]:
        cfg = self.state.get("config", {})
        eq = self._current_equity_locked()
        start_cap = max(1.0, float(self.state.get("starting_capital", 75000.0)))
        mult = int(cfg.get("compounding_lot_multiplier", max(1, int(max(75000.0, eq) // 75000.0))))
        next_ms = float((mult + 1) * 75000.0)
        tier_floor = float(mult * 75000.0)
        prog = round(min(100.0, max(0.0, ((eq - tier_floor) / 75000.0) * 100.0)), 1) if eq >= tier_floor else 0.0
        daily_pnl = self._daily_realized_pnl_locked()
        daily_goal = float(cfg.get("daily_profit_goal", 3750.0))
        p1 = self.state.get("open_position")
        p2 = self.state.get("open_position_2")
        unrel = (float(p1.get("unrealized_pnl", 0.0)) if p1 else 0.0) + (float(p2.get("unrealized_pnl", 0.0)) if p2 else 0.0)
        remaining_goal = 0.0 if daily_goal <= 0.0 else round(max(0.0, daily_goal - daily_pnl), 2)
        return {
            "enabled": bool(cfg.get("auto_compounding", True)),
            "equity": eq,
            "starting_capital": start_cap,
            "growth_pct": round(((eq - start_cap) / start_cap) * 100.0, 2),
            "lot_multiplier": mult,
            "next_milestone": next_ms,
            "to_next_lot_inr": round(max(0.0, next_ms - eq), 2),
            "milestone_progress_pct": prog,
            "daily_goal": daily_goal,
            "goal_unlimited": daily_goal <= 0.0,
            "daily_risk_lock": float(cfg.get("max_daily_loss", 2250.0)),
            "remaining_goal_inr": remaining_goal,
            "projected_day_pnl": round(daily_pnl + unrel, 2),
            "goal_rotation_enabled": bool(cfg.get("goal_rotation_enabled", True)),
            "day_ratchet_enabled": bool(cfg.get("day_ratchet_enabled", True)),
            "day_profit_peak_inr": float(cfg.get("day_profit_peak_inr", 0.0)),
            "day_ratchet_floor_inr": float(cfg.get("day_ratchet_floor_inr", 0.0)),
            "auto_index_switch": bool(cfg.get("auto_index_switch", False)),
            "selling_pool_inr": float(cfg.get("selling_pool_inr", 75000.0)),
            "gamma_pool_inr": float(cfg.get("gamma_pool_inr", 25000.0)),
            "gamma_shot_budget_inr": float(cfg.get("gamma_budget_inr", 20000.0)),
            "today_pnl": daily_pnl,
            "today_roi_pct": round((daily_pnl / max(1.0, eq)) * 100.0, 2),
        }

    def configure_compounding(self, enabled: Optional[bool] = None) -> dict:
        with self.lock:
            cfg = self.state.setdefault("config", {})
            if enabled is not None:
                cfg["auto_compounding"] = bool(enabled)
            self.recalculate_compounding_locked()
            self._log_signal_locked(
                f"AUTO-COMPOUNDING {'ON' if cfg.get('auto_compounding', True) else 'OFF'} | "
                f"Lot Tier {cfg.get('compounding_lot_multiplier', 1)}x | Goal Rs.{cfg['daily_profit_goal']:,.0f}"
            )
            self._save_state_locked()
            return self.get_snapshot_locked()

    def _check_trailing_profit_lock_locked(self, pos: dict, unrealized_pnl: float) -> Optional[str]:
        """Arm a rising profit floor once open MTM crosses trigger; exit if profits retrace to floor."""
        cfg = self.state.get("config", {})
        if not cfg.get("trailing_lock_enabled", True):
            return None
        lot_mult = max(1, int(pos.get("lots", 1)))
        trig = float(cfg.get("trailing_lock_trigger_inr", 900.0)) * lot_mult
        keep_pct = float(cfg.get("trailing_lock_keep_pct", 0.45))
        min_floor = float(cfg.get("trailing_lock_min_floor_inr", 350.0)) * lot_mult
        peak = max(float(pos.get("peak_pnl", 0.0)), float(unrealized_pnl))
        pos["peak_pnl"] = round(peak, 2)
        if peak >= trig:
            new_floor = round(max(min_floor, peak * keep_pct), 2)
            old_floor = float(pos.get("trailing_floor_inr", 0.0))
            if new_floor > old_floor:
                pos["trailing_floor_inr"] = new_floor
                pos["trailing_lock_active"] = True
                if old_floor == 0.0:
                    self._log_signal_locked(
                        f"TRAILING PROFIT LOCK ARMED ({pos['contract']}): Peak +Rs.{peak:,.0f} -> Floor +Rs.{new_floor:,.0f}"
                    )
                    self._save_state_locked()
        if pos.get("trailing_lock_active") and float(unrealized_pnl) <= float(pos.get("trailing_floor_inr", 0.0)):
            return "TRAILING_PROFIT_LOCK"
        return None

    def _update_day_ratchet_locked(self) -> Tuple[float, float]:
        """Update and return (daily_realized_pnl, guaranteed_green_day_floor_inr)."""
        cfg = self.state.setdefault("config", {})
        today = datetime.now().strftime("%Y-%m-%d")
        daily_pnl = self._daily_realized_pnl_locked()
        if cfg.get("day_ratchet_date") != today:
            cfg["day_ratchet_date"] = today
            cfg["day_profit_peak_inr"] = round(max(0.0, daily_pnl), 2)
            cfg["day_ratchet_floor_inr"] = 0.0
            cfg["day_milestone_tier"] = 0
        if not cfg.get("day_ratchet_enabled", True):
            return daily_pnl, 0.0
        goal = max(1000.0, float(cfg.get("daily_profit_goal", 5000.0)))
        peak = max(float(cfg.get("day_profit_peak_inr", 0.0)), daily_pnl)
        cfg["day_profit_peak_inr"] = round(peak, 2)
        old_floor = float(cfg.get("day_ratchet_floor_inr", 0.0))
        old_tier = int(cfg.get("day_milestone_tier", 0) or 0)
        new_floor = old_floor
        new_tier = old_tier
        if goal >= 15000.0:
            # 4-Tier Progressive Milestone Ladder for Rs.15k-25k+ targets (keeps >= Rs.5k cushion above floor!)
            if peak >= goal * 0.80:
                new_floor = max(new_floor, round(goal * 0.60, 2))
                new_tier = max(new_tier, 4)
            elif peak >= goal * 0.65:
                new_floor = max(new_floor, round(goal * 0.42, 2))
                new_tier = max(new_tier, 3)
            elif peak >= goal * 0.50:
                new_floor = max(new_floor, round(goal * 0.26, 2))
                new_tier = max(new_tier, 2)
            elif peak >= goal * 0.30:
                new_floor = max(new_floor, round(goal * 0.10, 2))
                new_tier = max(new_tier, 1)
        else:
            if peak >= goal * 0.80:
                new_floor = max(new_floor, round(goal * 0.60, 2))
                new_tier = max(new_tier, 2)
            elif peak >= goal * 0.60:
                new_floor = max(new_floor, round(goal * 0.42, 2))
                new_tier = max(new_tier, 1)
        if new_floor > old_floor or new_tier > old_tier:
            cfg["day_ratchet_floor_inr"] = new_floor
            cfg["day_milestone_tier"] = new_tier
            msg = (
                f"🏁 MILESTONE {new_tier} HIT! Peak +Rs.{peak:,.0f} / Rs.{goal:,.0f} "
                f"-> Guaranteed Green Floor LOCKED at +Rs.{new_floor:,.0f}"
                if goal >= 15000.0
                else f"🛡️ DAY PROFIT RATCHET LOCKED: Peak +Rs.{peak:,.0f} -> Guaranteed Floor +Rs.{new_floor:,.0f}"
            )
            self._log_signal_locked(msg)
            if goal >= 15000.0 and new_tier > old_tier and not self.state.get("demo_mode"):
                self._notify(msg)
            self._save_state_locked()
        return daily_pnl, float(cfg.get("day_ratchet_floor_inr", 0.0))

    def _check_quantum_goal_and_rotation_locked(
        self, pos: dict, symbol: str, chain: dict, unrealized_pnl: float
    ) -> Optional[str]:
        """Goal-Aware Rotation Brain: hits remaining daily goal, protects day profit floor, harvests stalled trades."""
        cfg = self.state.get("config", {})
        if self.state.get("strategy_mode") != "AGY_QUANT" or not cfg.get("goal_rotation_enabled", True):
            return None
        now_ts = time.time()
        entry_ts = float(pos.setdefault("entry_ts", now_ts))
        old_peak = float(pos.get("peak_pnl", 0.0))
        if float(unrealized_pnl) > old_peak + 15.0 or "peak_pnl_ts" not in pos:
            pos["peak_pnl_ts"] = now_ts
        pos["peak_pnl"] = round(max(old_peak, float(unrealized_pnl)), 2)

        daily_goal = float(cfg.get("daily_profit_goal", 5000.0))
        goal_unlim = daily_goal <= 0.0
        daily_realized, day_floor = self._update_day_ratchet_locked()
        remaining = 0.0 if goal_unlim else max(0.0, daily_goal - daily_realized)

        # 0. Day Ratchet Shield: never let an open loss drag a locked green day below its profit floor
        if day_floor > 0.0 and daily_realized > day_floor and (daily_realized + float(unrealized_pnl)) <= (day_floor - 100.0):
            return "DAY_RATCHET_LOCK"

        # 1. Goal Sniper Exit: bank immediately when open trade + realized crosses daily target (+charge buffer)
        charge_buf = 90.0 if pos.get("kind") != "GAMMA_BLAST" else 120.0
        if (not goal_unlim) and remaining > 0.0 and float(unrealized_pnl) >= (remaining + charge_buf):
            return "GOAL_SNIPER_EXIT"

        # Let GAMMA_BLAST breathe for 2x-5x rocket runs (handled by its own 15m time stop & rocket trail)
        if pos.get("kind") == "GAMMA_BLAST":
            return None

        # 2. Stagnation Profit Harvester: free stuck capital & rotate fast when momentum stalls in green
        held_sec = now_ts - entry_ts
        stall_sec = now_ts - float(pos.get("peak_pnl_ts", entry_ts))
        req_held = float(cfg.get("stall_exit_sec", 720.0))
        req_idle = float(cfg.get("stall_idle_sec", 240.0))
        min_prof = float(cfg.get("stall_min_profit_inr", 260.0)) * max(1, int(pos.get("lots", 1)))
        if 0.0 < remaining <= 1500.0:
            req_held = min(req_held, 480.0)
            req_idle = min(req_idle, 150.0)
            min_prof = min(min_prof, max(180.0, round(remaining * 0.45, 2)))
        if held_sec >= req_held and stall_sec >= req_idle and float(unrealized_pnl) >= min_prof:
            return "STALL_PROFIT_HARVEST"

        # 3. Early VWAP-Flip Protection for DEBIT_SPREAD & BUY_OPTION (smooth confirmation prevents 3-sec chop exits)
        if pos.get("kind") in ("DEBIT_SPREAD", "BUY_OPTION"):
            spot_now = float(chain.get("spotLtp") or 0.0)
            vwap_now = float(self.vwap_acc[symbol]["val"] or spot_now)
            opt_t = str(pos.get("opt_type", ""))
            flip_buf = 18.0 if symbol == "NIFTY" else 55.0
            req_ticks = max(3, int(cfg.get("early_vwap_flip_ticks", 12)))
            if spot_now > 0 and vwap_now > 0 and opt_t in ("CE", "PE"):
                flipped = (opt_t == "CE" and spot_now <= vwap_now - flip_buf) or (
                    opt_t == "PE" and spot_now >= vwap_now + flip_buf
                )
                pos["vwap_flip_count"] = int(pos.get("vwap_flip_count", 0)) + 1 if flipped else 0
                if held_sec >= 75.0 and pos["vwap_flip_count"] >= req_ticks and float(unrealized_pnl) <= -220.0:
                    return "EARLY_VWAP_FLIP"
        return None

    def _compute_quant_conviction_locked(
        self, symbol: str, chain: Optional[dict], spot_now: float, vwap_val: float, z_sc: float, inst: dict
    ) -> Dict[str, Any]:
        """Extract 5-factor Quant Conviction (0-100) from Z-Score, Tick Velocity, OI Imbalance, MTF & Cross-Index."""
        hist = list(self.spot_histories[symbol])
        vel_1 = round(spot_now - float(hist[-2]["spot"]), 2) if len(hist) >= 2 and spot_now > 0 else 0.0
        vel_3 = round(spot_now - float(hist[-4]["spot"]), 2) if len(hist) >= 4 and spot_now > 0 else vel_1
        min_mv = float(SYMBOL_SPECS[symbol]["min_move_pts"])
        vel_pts = min(
            25,
            int(round((abs(vel_1) / max(1.0, min_mv * 0.45)) * 12.5 + (abs(vel_3) / max(1.0, min_mv)) * 12.5)),
        )
        z_pts = min(30, int(round(abs(z_sc) * 15.0)))
        ce_chg = int(inst.get("ce_oi_chg", 0))
        pe_chg = int(inst.get("pe_oi_chg", 0))
        oi_diff = pe_chg - ce_chg
        bull_dir = z_sc > 0.05 or (z_sc >= -0.05 and vel_3 >= 0)
        oi_aligned = (bull_dir and oi_diff > 0) or ((not bull_dir) and oi_diff < 0)
        oi_pts = min(20, 10 + int(abs(oi_diff) > 50000) * 10) if oi_aligned else 0
        mtf = self.mtf_trends.get(symbol) or {}
        al = str(mtf.get("alignment", "MIXED_SIDEWAYS"))
        mtf_pts = 15 if ((bull_dir and al == "STRONG_BULL") or ((not bull_dir) and al == "STRONG_BEAR")) else (6 if al == "MIXED_SIDEWAYS" else 0)
        cross_ok = (bull_dir and not inst.get("div_bull")) or ((not bull_dir) and not inst.get("div_bear"))
        cross_pts = (
            10
            if (cross_ok and (abs(float(inst.get("bn_pct", 0))) >= 0.08 or abs(float(inst.get("rel_pct", 0))) >= 0.08))
            else (5 if cross_ok else 0)
        )
        score = max(0, min(100, z_pts + vel_pts + oi_pts + mtf_pts + cross_pts))
        verdict = f"{'BULL' if bull_dir else 'BEAR'} {'FAST-TRACK' if score >= 75 else ('ACTIVE' if score >= 50 else 'CHOP')}"
        return {
            "score": score,
            "direction": "BULL" if bull_dir else "BEAR",
            "velocity_1t": vel_1,
            "velocity_3t": vel_3,
            "verdict": verdict,
        }

    def _evaluate_gap_expiry_shield_locked(
        self, symbol: str, now_hhmm: Optional[str] = None, weekday_override: Optional[int] = None
    ) -> Dict[str, Any]:
        """Protect 09:15-09:30 open against >=0.8% Big Gap spikes & Expiry morning whipsaws."""
        cfg = self.state.get("config", {})
        enabled = bool(cfg.get("gap_shield_enabled", True)) and bool(cfg.get("vix14_safeguard_enabled", False))
        thr_pct = float(cfg.get("gap_shield_pct", 0.8))
        tk = (self.market_ticker or {}).get(symbol) or {}
        gap_pct = round(abs(float(tk.get("pct") or 0.0)), 2)
        now_dt = datetime.now()
        hhmm = now_hhmm if now_hhmm is not None else now_dt.strftime("%H:%M")
        wd = weekday_override if weekday_override is not None else now_dt.weekday()
        # NIFTY weekly expiry moved to Tuesday (wd==1); retain Thursday (wd==3) guard as well
        is_expiry = (symbol == "NIFTY" and wd in (1, 3)) or (symbol == "SENSEX" and wd in (1, 3, 4))
        in_open_window = ("09:15" <= hhmm < "09:30")
        live_mode = (not self.state.get("demo_mode", False)) or (now_hhmm is not None)
        blocked = bool(enabled and live_mode and in_open_window and (gap_pct >= thr_pct or is_expiry))
        reason = "CLEAR"
        if blocked:
            tag = f"Gap {gap_pct:.2f}%" if gap_pct >= thr_pct else "Expiry Open"
            reason = f"GAP/EXPIRY SHIELD ({tag}): Waiting until 09:30 IST ORB settle"
        elif gap_pct >= thr_pct:
            reason = f"BIG GAP WATCH ({gap_pct:.2f}%)"
        elif is_expiry:
            reason = "EXPIRY DAY GUARD ACTIVE"
        return {
            "enabled": enabled,
            "gap_pct": gap_pct,
            "is_expiry": is_expiry,
            "blocked": blocked,
            "reason": reason,
        }

    @staticmethod
    def calc_kotak_charges(sell_turnover: float, buy_turnover: float, n_orders: int) -> float:
        """Compute exact Kotak Neo brokerage (Rs.10/order) + April 2026 STT (0.15%) & taxes."""
        brokerage = n_orders * 10.0
        tot_to = max(0.0, sell_turnover) + max(0.0, buy_turnover)
        stt = max(0.0, sell_turnover) * 0.0015
        nse_txn = tot_to * 0.000355
        sebi = tot_to * 0.000001
        stamp = max(0.0, buy_turnover) * 0.00003
        gst = (brokerage + nse_txn + sebi) * 0.18
        return round(brokerage + stt + nse_txn + sebi + stamp + gst, 2)

    def _update_opening_range_locked(self, symbol: str, spot_ltp: float, track: bool) -> None:
        if spot_ltp <= 0 or not track:
            return
        today = datetime.now().strftime("%Y-%m-%d")
        orb = self.opening_ranges[symbol]
        if orb["date"] != today:
            orb["date"] = today
            orb["orh"] = spot_ltp
            orb["orl"] = spot_ltp
            return
        hhmm = datetime.now().strftime("%H:%M")
        # In live market capture 09:15-09:30 ORH/ORL; in demo capture initial 6 ticks
        if self.state.get("demo_mode"):
            if len(self.spot_histories[symbol]) < 6:
                orb["orh"] = max(float(orb["orh"] or spot_ltp), spot_ltp)
                orb["orl"] = min(float(orb["orl"] or spot_ltp), spot_ltp)
        elif "09:15" <= hhmm <= "09:30":
            orb["orh"] = max(float(orb["orh"] or spot_ltp), spot_ltp)
            orb["orl"] = min(float(orb["orl"] or spot_ltp), spot_ltp)

    def _reset_session_vwap_locked(self) -> None:
        for sym in ("NIFTY", "SENSEX"):
            self.vwap_acc[sym] = {"num": 0.0, "den": 0.0, "last_spot": 0.0, "val": 0.0}
            self.spot_histories[sym].clear()
            self.opening_ranges[sym] = {"date": "", "orh": 0.0, "orl": 0.0}

    def _update_session_vwap_locked(self, symbol: str, spot_ltp: float, track_vwap: bool) -> float:
        acc = self.vwap_acc[symbol]
        if spot_ltp <= 0:
            return acc["val"]
        if not track_vwap:
            return acc["val"] or spot_ltp
        acc["num"] += spot_ltp
        acc["den"] += 1.0
        acc["last_spot"] = spot_ltp
        acc["val"] = round(acc["num"] / acc["den"], 2)
        return acc["val"]

    def _trades_today_locked(self) -> List[dict]:
        today = datetime.now().strftime("%Y-%m-%d")
        return [t for t in self.state.get("closed_trades", []) if t.get("date") == today]

    def _daily_realized_pnl_locked(self) -> float:
        return round(sum(float(t.get("pnl", 0.0)) for t in self._trades_today_locked()), 2)

    @staticmethod
    def _find_strike_ltp(chain: dict, strike: int, opt_type: str) -> Optional[float]:
        key = "callLtp" if opt_type == "CE" else "putLtp"
        for row in chain.get("strikes", []):
            if int(row.get("strike", 0)) == int(strike):
                val = float(row.get(key, 0.0) or 0.0)
                return val if val > 0 else None
        return None

    @staticmethod
    def _is_spread_too_wide(chain: dict, strike: int, opt_type: str, ltp: float, max_spread_pct: float = 0.018) -> bool:
        """Reject illiquid strikes when live Bid-Ask spread exceeds 1.8% of LTP."""
        if ltp <= 0:
            return False
        bid_key = "callBid" if opt_type == "CE" else "putBid"
        ask_key = "callAsk" if opt_type == "CE" else "putAsk"
        for row in (chain or {}).get("strikes") or []:
            if int(row.get("strike") or 0) == int(strike):
                bid = float(row.get(bid_key) or 0.0)
                ask = float(row.get(ask_key) or 0.0)
                if bid > 0 and ask > bid:
                    return ((ask - bid) / ltp) > max_spread_pct
        return False

    def _evaluate_q3_gatekeeper_locked(
        self, symbol: str, chain: dict, direction: str, v2_score: int = 60, z_score: float = 0.0, is_coil_breakout: bool = False
    ) -> Dict[str, Any]:
        """Active L3 Gatekeeper + Skew Filter. Returns {blocked, reason, q3}."""
        cfg = self.state.get("config", {})
        q3_mode = str(cfg.get("quant_v3_mode", "ACTIVE")).upper()
        try:
            from quantum_v3 import compute_quantum_v3_snapshot

            spot_now = float((chain or {}).get("spotLtp") or 0.0)
            vwap_val = float(self.vwap_acc[symbol]["val"] or spot_now)
            vix_val = float((self.market_ticker.get("VIX") or {}).get("ltp") or 13.5)
            q3 = compute_quantum_v3_snapshot(
                symbol=symbol,
                chain=chain,
                spot_history=list(self.spot_histories.get(symbol, [])),
                vwap_now=vwap_val,
                vix_pct=vix_val,
                v2_score=v2_score,
                v2_direction=direction,
                z_score=z_score,
                iv_tracker=getattr(self, "iv_tracker_v3", None),
                chain_history_path=CHAIN_HISTORY_FILE,
                now_dt=datetime.now(),
                mode=q3_mode,
            )
        except Exception:
            return {"blocked": False, "reason": "", "q3": {}}

        if not hasattr(self, "latest_q3"):
            self.latest_q3 = {}
        self.latest_q3[symbol] = q3

        if q3_mode != "ACTIVE":
            return {"blocked": False, "reason": "", "q3": q3}

        max_z_exh = float(cfg.get("max_z_exhaustion", 2.5) or 2.5)
        if (not is_coil_breakout) and max_z_exh > 0.0 and len(self.spot_histories.get(symbol, [])) >= 10 and abs(float(z_score or 0.0)) > max_z_exh:
            return {
                "blocked": True,
                "reason": f"Q3 EXHAUSTION BLOCK: |Z|={abs(float(z_score)):.2f} > {max_z_exh:.2f} (No chasing extended move)",
                "q3": q3,
            }

        reg = q3.get("regime") or {}
        reg_name = str(reg.get("regime") or "")
        iv_state = str((q3.get("iv_regime") or {}).get("iv_state") or "")
        q3_score = int(q3.get("q3_score") or 0)
        verdict = str(q3.get("q3_verdict") or "")

        vix14_on = bool(self.state.get("config", {}).get("vix14_safeguard_enabled", False))
        if vix14_on and verdict == "WAIT_IV_CRUSH" and q3_score < 75:
            return {"blocked": True, "reason": f"Q3 GATEKEEPER: IV_CRUSH ({iv_state}, L3={q3_score})", "q3": q3}

        # Skew Filter: avoid overpaying when Call/Put IV skew is extreme against low-conviction setups (VIX>14 safeguard)
        if vix14_on:
            greeks = q3.get("greeks") or {}
            ce_g = greeks.get("CE") or {}
            pe_g = greeks.get("PE") or {}
            if ce_g.get("iv_solved") and pe_g.get("iv_solved"):
                ce_iv = float(ce_g.get("iv_pct") or 0.0)
                pe_iv = float(pe_g.get("iv_pct") or 0.0)
                if direction == "BULL" and (ce_iv - pe_iv) > 8.0 and q3_score < 75:
                    return {"blocked": True, "reason": f"Q3 SKEW FILTER: Call IV overpriced (+{ce_iv - pe_iv:.1f}% vs PE)", "q3": q3}
                if direction == "BEAR" and (pe_iv - ce_iv) > 10.0 and q3_score < 75:
                    return {"blocked": True, "reason": f"Q3 SKEW FILTER: Put IV overpriced (+{pe_iv - ce_iv:.1f}% vs CE)", "q3": q3}

        if reg_name not in ("", "WARMUP") and q3_score < 45:
            return {"blocked": True, "reason": f"Q3 GATEKEEPER: Low L3 Conviction ({q3_score}/100)", "q3": q3}

        return {"blocked": False, "reason": "", "q3": q3}

    def _effective_live_cash_locked(self) -> float:
        """Prefer real Sahi available_equity_fno in LIVE mode; fallback to state cash in offline/paper tests."""
        cfg = self.state.get("config", {})
        if str(cfg.get("execution_mode", "PAPER")).upper() == "LIVE" and not self.state.get("demo_mode", False):
            sf = get_sahi_funds()
            if isinstance(sf, dict) and sf.get("ok") and float(sf.get("available_equity_fno") or 0.0) > 0.0:
                return float(sf["available_equity_fno"])
        return float(self.state["cash"])

    def _pick_buy_strike_and_lots(
        self, symbol: str, chain: dict, opt_type: str, avail_cash: float, max_cost: float
    ) -> Optional[Tuple[int, float, int, int]]:
        spot = float(chain.get("spotLtp") or 0.0)
        if spot <= 0:
            return None
        live_sf = self._effective_live_cash_locked()
        if live_sf > 0.0 and abs(float(avail_cash) - float(self.state["cash"])) < 1.0:
            avail_cash = live_sf
        step = SYMBOL_SPECS[symbol]["strike_step"]
        lot_size = self.lot_sizes[symbol]
        atm = int(round(spot / step) * step)
        cfg = self.state.get("config", {})
        strike_type = str(cfg.get("strike_type", "ATM")).upper()
        lot_mode = str(cfg.get("lot_mode", "1")).upper()

        if strike_type == "ITM":
            offsets = tuple((-k * step if opt_type == "CE" else k * step) for k in range(1, 5)) + (0,)
        elif strike_type == "OTM":
            offsets = tuple((k * step if opt_type == "CE" else -k * step) for k in range(1, 13)) + (0,)
        else:
            offsets = (0,) + tuple((k * step if opt_type == "CE" else -k * step) for k in range(1, 13))

        cap_limit = min(avail_cash, max_cost) if lot_mode == "AS_PER_CAPITAL" else avail_cash
        q3 = (getattr(self, "latest_q3", {}) or {}).get(symbol) or {}
        q3_sc = int(q3.get("q3_score") or 65)
        q3_reg = str((q3.get("regime") or {}).get("regime") or "")

        for off in offsets:
            cand_strike = atm + off
            ltp = self._find_strike_ltp(chain, cand_strike, opt_type)
            if not ltp or ltp < 2.0:
                continue
            if self._is_spread_too_wide(chain, cand_strike, opt_type, ltp):
                continue
            one_lot_cost = ltp * lot_size
            if one_lot_cost <= cap_limit:
                if lot_mode in ("1", "2", "3", "4", "6"):
                    req_lots = int(lot_mode)
                    max_aff = int(avail_cash // one_lot_cost)
                    lots = min(req_lots, max_aff) if max_aff >= 1 else 1
                else:
                    # Fractional Kelly / Conviction Sizing (As per Capital)
                    if q3_sc >= 78 and q3_reg in ("TREND_CLEAN", "GAMMA_COIL"):
                        kelly_frac = 1.0
                    elif q3_sc >= 65:
                        kelly_frac = 0.65
                    else:
                        kelly_frac = 0.35
                    lots = max(1, int((cap_limit * kelly_frac) // one_lot_cost))
                max_lots_cap = int(cfg.get("max_lots_per_trade", 4) or 0)
                if max_lots_cap > 0 and min(avail_cash, cap_limit) <= 25000.0:
                    lots = min(lots, max_lots_cap)
                return cand_strike, ltp, lot_size * lots, lots
        return None

    def _pick_credit_spread(
        self, symbol: str, chain: dict, direction: str, avail_cash: float, min_credit: float = 2.0
    ) -> Optional[Dict[str, Any]]:
        """Build a 1-lot 200pt/100pt Hedged Credit Spread fitting inside Rs.30k virtual capital."""
        spot = float(chain.get("spotLtp") or 0.0)
        if spot <= 0:
            return None
        step = SYMBOL_SPECS[symbol]["strike_step"]
        lot_size = self.lot_sizes[symbol]
        atm = int(round(spot / step) * step)
        width_steps = 2

        if direction == "BULL_PUT":
            sell_k = atm - step
            buy_k = sell_k - (width_steps * step)
            opt_type = "PE"
        else:
            sell_k = atm + step
            buy_k = sell_k + (width_steps * step)
            opt_type = "CE"

        sell_ltp = self._find_strike_ltp(chain, sell_k, opt_type)
        buy_ltp = self._find_strike_ltp(chain, buy_k, opt_type)
        if not sell_ltp or not buy_ltp or (sell_ltp - buy_ltp) < min_credit:
            return None

        net_credit = round(sell_ltp - buy_ltp, 2)
        max_loss_margin = (abs(sell_k - buy_k) - net_credit) * lot_size
        # Hedged 1-lot margin estimate capped sensibly inside Rs.26,000 buffer
        margin_blocked = round(max(15000.0, min(26000.0, max_loss_margin * 1.4)), 2)
        if margin_blocked > avail_cash:
            return None

        return {
            "direction": direction,
            "opt_type": opt_type,
            "sell_strike": sell_k,
            "buy_strike": buy_k,
            "sell_ltp": sell_ltp,
            "buy_ltp": buy_ltp,
            "net_credit": net_credit,
            "qty": lot_size,
            "margin_blocked": margin_blocked,
        }

    def _pick_iron_condor(
        self, symbol: str, chain: dict, orh: float, orl: float, avail_cash: float, min_credit: float = 18.0
    ) -> Optional[Dict[str, Any]]:
        """Build 1-Lot 4-Leg Hedged Iron Condor fitting safely inside Rs.75k (leaves Rs.30k+ buffer)."""
        spot = float(chain.get("spotLtp") or 0.0)
        if spot <= 0:
            return None
        step = SYMBOL_SPECS[symbol]["strike_step"]
        lot_size = self.lot_sizes[symbol]
        atm = int(round(spot / step) * step)
        ce_anchor = max(atm + 3 * step, int(((orh or spot) // step + 2) * step))
        pe_anchor = min(atm - 3 * step, int(((orl or spot) // step - 1) * step))
        candidates = [
            (ce_anchor, ce_anchor + 2 * step, pe_anchor, pe_anchor - 2 * step),
            (atm + 2 * step, atm + 4 * step, atm - 2 * step, atm - 4 * step),
            (max(atm + step, int(((orh or spot) // step + 1) * step)), max(atm + step, int(((orh or spot) // step + 1) * step)) + 2 * step,
             min(atm - step, int(((orl or spot) // step) * step)), min(atm - step, int(((orl or spot) // step) * step)) - 2 * step),
            (atm + step, atm + 3 * step, atm - step, atm - 3 * step),
        ]
        chosen = None
        for sc, bc, sp, bp in candidates:
            s_ce = self._find_strike_ltp(chain, sc, "CE")
            b_ce = self._find_strike_ltp(chain, bc, "CE")
            s_pe = self._find_strike_ltp(chain, sp, "PE")
            b_pe = self._find_strike_ltp(chain, bp, "PE")
            if None not in (s_ce, b_ce, s_pe, b_pe):
                chosen = (sc, bc, sp, bp, s_ce, b_ce, s_pe, b_pe)
                break
        if not chosen:
            return None
        sell_ce, buy_ce, sell_pe, buy_pe, s_ce, b_ce, s_pe, b_pe = chosen

        ce_cred = round(float(s_ce) - float(b_ce), 2)
        pe_cred = round(float(s_pe) - float(b_pe), 2)
        net_credit = round(ce_cred + pe_cred, 2)
        if ce_cred <= 1.0 or pe_cred <= 1.0 or net_credit < min_credit:
            return None

        max_wing_loss = (abs(buy_ce - sell_ce) - net_credit * 0.5) * lot_size
        margin_blocked = round(max(32000.0, min(44000.0, max_wing_loss * 1.4)), 2)
        if margin_blocked > avail_cash:
            return None

        return {
            "sell_ce": sell_ce,
            "buy_ce": buy_ce,
            "sell_pe": sell_pe,
            "buy_pe": buy_pe,
            "s_ce_ltp": float(s_ce),
            "b_ce_ltp": float(b_ce),
            "s_pe_ltp": float(s_pe),
            "b_pe_ltp": float(b_pe),
            "net_credit": net_credit,
            "qty": lot_size,
            "margin_blocked": margin_blocked,
            "orh": orh or (spot + step),
            "orl": orl or (spot - step),
        }

    def _compute_spot_zscore_locked(self, symbol: str, spot_now: float, vwap: float) -> float:
        hist = list(self.spot_histories.get(symbol, []))
        if len(hist) < 4 or vwap <= 0:
            return 0.0
        diffs = [float(x.get("spot", vwap)) - float(x.get("vwap", vwap)) for x in hist[-240:]]
        mean = sum(diffs) / len(diffs)
        var = sum((d - mean) ** 2 for d in diffs) / max(1, len(diffs))
        floor_sd = 8.0 if symbol == "NIFTY" else 24.0
        std = max(floor_sd, var ** 0.5)
        return round((spot_now - vwap) / std, 2)

    @staticmethod
    def _norm_cdf(x: float) -> float:
        return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

    def _compute_pop_pct(self, symbol: str, chain: Optional[dict], pos: Optional[dict], atm_iv_pct: float = 1.1) -> float:
        """Compute statistical Probability of Profit (POP %) using expected intraday move & distance to breakeven."""
        spot = float((chain or {}).get("spotLtp") or 0.0)
        if spot <= 0 or not pos:
            return 0.0
        step = SYMBOL_SPECS[symbol]["strike_step"]
        em = max(spot * (max(0.55, atm_iv_pct) / 100.0) * 0.65, step * 1.6)
        kind = str(pos.get("kind", "BUY_OPTION"))
        credit = float(pos.get("entry_ltp") or 0.0)
        if kind in ("IRON_CONDOR", "IRON_FLY"):
            hi_be = float(pos.get("sell_ce", spot + step)) + credit * 0.5
            lo_be = float(pos.get("sell_pe", spot - step)) - credit * 0.5
            p = max(0.05, min(0.95, self._norm_cdf((hi_be - spot) / em) - self._norm_cdf((lo_be - spot) / em)))
            return round(p * 100.0, 1)
        if kind == "CREDIT_SPREAD":
            ot = pos.get("opt_type", "PE")
            be = (float(pos.get("sell_strike", spot)) - credit) if ot == "PE" else (float(pos.get("sell_strike", spot)) + credit)
            z = (spot - be) / em if ot == "PE" else (be - spot) / em
            return round(max(0.05, min(0.95, self._norm_cdf(z))) * 100.0, 1)
        if kind in ("BUY_OPTION", "DEBIT_SPREAD", "GAMMA_BLAST"):
            ot = pos.get("opt_type", "CE")
            k = float(pos.get("buy_strike", pos.get("strike", spot)))
            be = (k + credit * 0.5) if ot == "CE" else (k - credit * 0.5)
            z = (spot - be) / em if ot == "CE" else (be - spot) / em
            return round(max(0.15, min(0.85, self._norm_cdf(z))) * 100.0, 1)
        return 55.0

    def _pick_gamma_blast_strike(
        self, symbol: str, chain: dict, opt_type: str, avail_cash: float, budget: float = 20000.0, z_score: float = 0.0, quant_score: int = 0
    ) -> Optional[Tuple[int, float, int, int]]:
        """Pick optimal strike & max affordable lots inside budget (ATM/±1 normal, or HYBRID ATM/±1+OTM+2 when Q>=70 or >=13:00)."""
        strikes = chain.get("strikes") or []
        spot = float(chain.get("spotLtp") or 0.0)
        if not strikes or spot <= 0:
            return None
        lot_size = self.lot_sizes[symbol]
        ltp_key = "callLtp" if opt_type == "CE" else "putLtp"
        oi_chg_key = "callOiChg" if opt_type == "CE" else "putOiChg"
        step = SYMBOL_SPECS[symbol]["strike_step"]
        now_hhmm = datetime.now().strftime("%H:%M")
        cfg_cur = self.state.get("config", {})
        prefer_atm = bool(cfg_cur.get("gamma_no_brakes", False))
        strike_mode = str(cfg_cur.get("gamma_strike_mode", "ATM")).upper()
        # Allow ITM (-2 steps) through ATM to far OTM (+12 steps) so small live Sahi balances find affordable strikes
        low_lim = spot - (2 * step if opt_type == "CE" else 12 * step)
        high_lim = spot + (12 * step if opt_type == "CE" else 2 * step)
        max_ltp = 280.0 if symbol == "NIFTY" else 750.0
        eff_cash = self._effective_live_cash_locked()
        if eff_cash > 0.0 and abs(float(avail_cash) - float(self.state["cash"])) < 1.0:
            avail_cash = eff_cash
        eff_budget = min(float(budget), float(avail_cash) * 0.96)
        if eff_budget < 100.0:
            return None

        if prefer_atm:
            hybrid_otm_on = (strike_mode == "HYBRID") and (int(quant_score) >= 70 or now_hhmm >= "13:00")
            atm_best = None
            atm_score = -1e9
            for row in strikes:
                st = int(row["strike"])
                steps_dist = abs(st - spot) / max(1.0, step)
                is_otm = (opt_type == "CE" and st >= spot) or (opt_type == "PE" and st <= spot)
                if hybrid_otm_on:
                    if is_otm:
                        if steps_dist > 2.35:
                            continue
                    elif steps_dist > 1.25:
                        continue
                elif steps_dist > 1.25:
                    continue
                ltp = float(row.get(ltp_key) or 0.0)
                min_ltp_req = 20.0 if (hybrid_otm_on and is_otm and steps_dist > 1.25) else 2.0
                if ltp < min_ltp_req or ltp > max_ltp:
                    continue
                lots = int(eff_budget // (ltp * lot_size))
                lm_gb = str(cfg_cur.get("lot_mode", "1")).upper()
                if lm_gb in ("1", "2", "3", "4", "6"):
                    lots = min(lots, int(lm_gb))
                max_lots_cap = int(cfg_cur.get("max_lots_per_trade", 4) or 0)
                if max_lots_cap > 0 and eff_budget <= 25000.0:
                    lots = min(lots, max_lots_cap)
                if lots < 1:
                    continue
                oi_cover_bonus = 22.0 if int(row.get(oi_chg_key) or 0) < 0 else 0.0
                if hybrid_otm_on and is_otm and 0.9 <= steps_dist <= 2.35:
                    # Prefer OTM +1/+2 high-gamma rocket with strong multi-lot leverage & OI short-covering fuel
                    otm_bonus = 18.0 if int(quant_score) >= 70 else 10.0
                    score = otm_bonus + oi_cover_bonus + min(14.0, lots * 0.35) - abs(steps_dist - 1.5) * 8.0
                else:
                    score = oi_cover_bonus - (steps_dist * 25.0)
                if score > atm_score:
                    atm_score = score
                    atm_best = (st, round(ltp, 2), lots * lot_size, lots)
            if atm_best is not None:
                return atm_best

        # Expiry target premium prefers Rs.30-95 (fits multi-lot inside 20k); strong |Z|>=1.1 favors ITM/ATM
        target_mid = 36.0 if (now_hhmm >= "12:15" or self.state.get("demo_mode")) else (85.0 if abs(z_score) >= 1.1 else 58.0)
        best = None
        best_score = -1e9
        for row in strikes:
            st = int(row["strike"])
            if st < low_lim or st > high_lim:
                continue
            ltp = float(row.get(ltp_key) or 0.0)
            if ltp < 2.0 or ltp > max_ltp:
                continue
            lots = int(eff_budget // (ltp * lot_size))
            lm_gb = str(cfg_cur.get("lot_mode", "1")).upper()
            if lm_gb in ("1", "2", "3", "4", "6"):
                lots = min(lots, int(lm_gb))
            max_lots_cap = int(cfg_cur.get("max_lots_per_trade", 4) or 0)
            if max_lots_cap > 0 and eff_budget <= 25000.0:
                lots = min(lots, max_lots_cap)
            if lots < 1:
                continue
            qty = lots * lot_size
            # Score balances proximity to sweet-spot premium, ATM/1-step ITM delta when trending, and OI short covering
            steps_dist = abs(st - spot) / max(1.0, step)
            is_itm = (opt_type == "CE" and st < spot) or (opt_type == "PE" and st > spot)
            oi_cover_bonus = 18.0 if int(row.get(oi_chg_key) or 0) < 0 else 0.0
            itm_bonus = 12.0 if (is_itm and abs(z_score) >= 1.1 and steps_dist <= 1.5) else (-8.0 if (is_itm and steps_dist > 1.5) else 0.0)
            atm_bonus = 10.0 if steps_dist <= 0.6 else 0.0
            score = oi_cover_bonus + itm_bonus + atm_bonus + min(20.0, lots * 2.5) - abs(ltp - target_mid) * 0.35 - (steps_dist * 4.0)
            if score > best_score:
                best_score = score
                best = (st, round(ltp, 2), qty, lots)
        return best

    def _recent_loss_streak_locked(self) -> int:
        """Count consecutive losing AUTO final exits today (never let MANUAL PT-* buys poison auto Gamma!)."""
        streak = 0
        for t in self._trades_today_locked():
            if str(t.get("exit_reason", "")) == "GAMMA_T1_PARTIAL":
                continue
            if str(t.get("mode", "")).upper() == "MANUAL":
                continue
            if float(t.get("pnl", 0.0)) < 0.0:
                streak += 1
            else:
                break
        return streak

    def _evaluate_f1_driver_iq_locked(
        self, symbol: str, chain: dict, spot_now: float, vwap_val: float, z_sc: float, inst: dict, conv: dict
    ) -> Dict[str, Any]:
        """F1 Racecraft Intelligence: OI Wall Brake, Climax Brake, Supply/Demand+CVD Check & Chop Detection."""
        min_room = float(SYMBOL_SPECS[symbol]["min_room_pts"])
        oi_res = float(chain.get("maxCallOiStrike") or 0.0)
        oi_sup = float(chain.get("maxPutOiStrike") or 0.0)
        strikes = chain.get("strikes") or []
        res_row = next((r for r in strikes if int(r.get("strike") or 0) == int(round(oi_res))), {}) if oi_res else {}
        sup_row = next((r for r in strikes if int(r.get("strike") or 0) == int(round(oi_sup))), {}) if oi_sup else {}
        res_ce_chg = int(res_row.get("callOiChg") or 0)
        sup_pe_chg = int(sup_row.get("putOiChg") or 0)

        # Skill A: OI Wall / Traffic-Ahead Brake (Expiry-tuned: block within 20p/60p UNLESS unwinding OR >=1.5x dominant writing!)
        wall_room = 20.0 if symbol == "NIFTY" else 60.0
        room_up = round(oi_res - spot_now, 1) if oi_res > spot_now else 9999.0
        room_dn = round(spot_now - oi_sup, 1) if (0 < oi_sup < spot_now) else 9999.0
        ce_tot = int(inst.get("ce_oi_chg", 0))
        pe_tot = int(inst.get("pe_oi_chg", 0))
        ce_unwinding = (res_ce_chg < 0) or (ce_tot < -5000)
        pe_unwinding = (sup_pe_chg < 0) or (pe_tot < -5000)
        dominant_bear_oi = ce_tot > max(50000, int(pe_tot * 1.5))
        dominant_bull_oi = pe_tot > max(50000, int(ce_tot * 1.5))
        vix14_on = bool(self.state.get("config", {}).get("vix14_safeguard_enabled", False))
        wall_block_bull = bool(vix14_on and oi_res > spot_now and room_up < wall_room and not ce_unwinding and not dominant_bull_oi)
        wall_block_bear = bool(vix14_on and 0 < oi_sup < spot_now and room_dn < wall_room and not pe_unwinding and not dominant_bear_oi)

        # Skill B: Climax / Overextension Brake (VIX>14 Safeguard)
        abs_z = abs(float(z_sc))
        dist_vwap = abs(float(spot_now) - float(vwap_val)) if vwap_val > 0 else 0.0
        climax_pts = 65.0 if symbol == "NIFTY" else 200.0
        climax_bull = bool(vix14_on and z_sc > 2.30 and dist_vwap >= climax_pts and not (z_sc <= 5.0 and (ce_unwinding or dominant_bull_oi)))
        climax_bear = bool(vix14_on and z_sc < -2.30 and dist_vwap >= climax_pts and not (z_sc >= -5.0 and (pe_unwinding or dominant_bear_oi)))

        # Skill C: Same-day Supply/Demand Zone + CVD Alignment (VIX>14 Safeguard)
        cvd_warn_bull = False
        cvd_warn_bear = False
        cvd_note = "CVD_WAIT"
        snap_cvd = getattr(self, "last_cvd_snapshot", None) or {}
        today = datetime.now().strftime("%Y-%m-%d")
        if vix14_on and symbol == "NIFTY" and snap_cvd and str(snap_cvd.get("generated_at", ""))[:10] == today:
            bias = str(snap_cvd.get("cvd_bias") or "").upper()
            dec_code = str(snap_cvd.get("decision_code") or "").upper()
            is_bear_flow = ("BEAR" in bias) or ("SELLERS" in dec_code) or (dec_code == "PE_SIDE_BIAS")
            is_bull_flow = ("BULL" in bias) or ("BUYERS" in dec_code) or (dec_code == "CE_SIDE_BIAS")
            try:
                sup_lo, sup_hi = (float(x) for x in str(snap_cvd.get("supply_zone", "")).split("-"))
                if (sup_lo - 15.0) <= spot_now <= (sup_hi + 10.0) and is_bear_flow and not ce_unwinding:
                    cvd_warn_bull = True
                    cvd_note = "SUPPLY+BEAR_CVD"
            except Exception:
                pass
            try:
                dem_lo, dem_hi = (float(x) for x in str(snap_cvd.get("demand_zone", "")).split("-"))
                if (dem_lo - 10.0) <= spot_now <= (dem_hi + 15.0) and is_bull_flow and not pe_unwinding:
                    cvd_warn_bear = True
                    cvd_note = "DEMAND+BULL_CVD"
            except Exception:
                pass
            if cvd_note == "CVD_WAIT" and bias:
                if (conv.get("direction") == "BULL" and is_bull_flow and not is_bear_flow) or (conv.get("direction") == "BEAR" and is_bear_flow and not is_bull_flow):
                    cvd_note = f"CVD_ALIGNED_{dec_code or bias}"
                else:
                    cvd_note = dec_code or f"CVD_{bias}"

        mtf = self.mtf_trends.get(symbol) or {}
        al = str(mtf.get("alignment", "MIXED_SIDEWAYS"))
        is_bull = conv.get("direction") == "BULL"
        chop_zone = bool(vix14_on and al == "MIXED_SIDEWAYS" and abs_z < 0.45)
        if chop_zone:
            traffic = "CHOP_ZONE"
        elif (is_bull and wall_block_bull) or ((not is_bull) and wall_block_bear):
            traffic = "TRAFFIC_WALL"
        elif (is_bull and climax_bull) or ((not is_bull) and climax_bear):
            traffic = "CLIMAX_OVEREXTENDED"
        elif (is_bull and ce_unwinding and room_up < min_room) or ((not is_bull) and pe_unwinding and room_dn < min_room):
            traffic = "OPEN_TRACK_BREAKOUT"
        else:
            traffic = "OPEN_TRACK"

        return {
            "traffic": traffic,
            "wall_block_bull": wall_block_bull,
            "wall_block_bear": wall_block_bear,
            "climax_bull": climax_bull,
            "climax_bear": climax_bear,
            "cvd_warn_bull": cvd_warn_bull,
            "cvd_warn_bear": cvd_warn_bear,
            "cvd_note": cvd_note,
            "chop_zone": chop_zone,
            "room_up": room_up if room_up < 9999.0 else None,
            "room_dn": room_dn if room_dn < 9999.0 else None,
        }

    def _try_gamma_blast_signal_locked(
        self,
        symbol: str,
        chain: dict,
        hist: List[dict],
        spot_now: float,
        spot_prev: float,
        above_vwap: bool,
        below_vwap: bool,
        vwap: float,
        cfg: dict,
        m: dict,
        standalone: bool = True,
        slot_key: str = "open_position",
        allow_mini_flag: bool = True,
        iq_ctx: Optional[dict] = None,
        quant_score: int = 0,
    ) -> bool:
        """Attempt Squeeze + VWAP + OI Short-Covering Gamma Blast Buy entry. Returns True if entered."""
        if cfg.get("gamma_sensex_only") and symbol != "SENSEX":
            return False
        if cfg.get("gamma_nifty_only") and symbol != "NIFTY":
            return False
        from datetime import timezone as _tz
        _now_ist = datetime.now(_tz(timedelta(hours=5, minutes=30))).replace(tzinfo=None)
        now_hhmm = _now_ist.strftime("%H:%M")
        now_hhmmss = _now_ist.strftime("%H:%M:%S")
        demo = bool(self.state.get("demo_mode"))
        no_brakes = bool(cfg.get("gamma_no_brakes", False))
        min_start_hhmmss = str(cfg.get("gamma_start_hhmmss", "09:16:30" if no_brakes else "09:20:00"))
        if len(min_start_hhmmss) == 5:
            min_start_hhmmss += ":00"
        if not demo and now_hhmmss < min_start_hhmmss:
            if standalone:
                self.agent_phase = f"⚡ GAMMA_BLAST Warmup before {min_start_hhmmss} IST"
            return False

        # VIX-Adaptive Compression & Real Time Window
        vix_val = float((self.market_ticker.get("VIX") or {}).get("ltp") or 14.5)
        vix_scale = max(0.80, min(1.50, vix_val / 14.5))
        now_epoch = time.time()
        last_ts_val = float(hist[-1].get("ts") or 0.0) if hist else 0.0
        real_ts_mode = last_ts_val > 1_000_000_000.0
        if real_ts_mode:
            macro_pairs = [(float(x["ts"]), float(x["spot"])) for x in hist[:-1] if (now_epoch - float(x.get("ts") or 0.0)) <= 600.0]
            spots_win = [p[1] for p in macro_pairs]
            macro_span_sec = (macro_pairs[-1][0] - macro_pairs[0][0]) if len(macro_pairs) >= 2 else 0.0
            mini_pairs = [(float(x["ts"]), float(x["spot"])) for x in hist[:-1] if (now_epoch - float(x.get("ts") or 0.0)) <= 240.0]
            mini_win = [p[1] for p in mini_pairs]
            mini_span_sec = (mini_pairs[-1][0] - mini_pairs[0][0]) if len(mini_pairs) >= 2 else 0.0
        else:
            spots_win = [float(x["spot"]) for x in hist[-15:-1]] or [spot_prev]
            macro_span_sec = 300.0
            mini_win = [float(x["spot"]) for x in hist[-5:-1]] if len(hist) >= 5 else []
            mini_span_sec = 180.0

        if no_brakes:
            # CLEAN UNBLOCKABLE GAMMA MODE: 4-min (or 10-min) breakout + VWAP side ONLY — zero hidden brakes!
            use_mini = len(mini_win) >= 4 and mini_span_sec >= 45.0
            use_macro = len(spots_win) >= 4 and macro_span_sec >= 90.0
            if not use_mini and not use_macro:
                msg = f"GAMMA WARMUP {symbol}: {len(mini_win)} ticks / {int(mini_span_sec)}s"
                self.last_gamma_status = msg
                if standalone:
                    self._record_skip_locked(msg)
                return False
            ref_win = mini_win if use_mini else spots_win
            hi_win = max(ref_win)
            lo_win = min(ref_win)
            rng_show = hi_win - lo_win
            brk_edge = (5.0 if vix_val < 14.5 else 7.0) if symbol == "NIFTY" else (18.0 if vix_val < 14.5 else 25.0)
            bull_brk = spot_now > (hi_win + brk_edge) and above_vwap
            bear_brk = spot_now < (lo_win - brk_edge) and below_vwap
            gamma_pool = float(cfg.get("gamma_pool_inr", 50000.0))
            gamma_budget = min(float(self.state["cash"]), float(cfg.get("gamma_budget_inr", 50000.0)))
            gamma_max_shots = max(1, int(cfg.get("gamma_max_shots_day", 25)))
            gamma_trades_today = [
                t for t in self._trades_today_locked()
                if str(t.get("mode", "")).upper() == "AUTO"
                and (str(t.get("kind", "")).upper() == "GAMMA_BLAST" or "GAMMA" in str(t.get("reason", "")).upper())
            ]
            gamma_shots_today = {str(t.get("id", "")).split("-T1")[0] for t in gamma_trades_today if str(t.get("id", ""))}
            gamma_shot_count = len(gamma_shots_today) or len(gamma_trades_today)
            gamma_pnl_today = sum(float(t.get("pnl", 0.0)) for t in gamma_trades_today)
            no_loss_lock = bool(cfg.get("disable_daily_loss_lock", False))
            cfg_max_loss = float(cfg.get("max_daily_loss", 50000.0))
            loss_cap = 0.0 if (no_loss_lock or cfg_max_loss <= 0.0) else min(cfg_max_loss, gamma_pool)
            if gamma_shot_count >= gamma_max_shots or (loss_cap > 0.0 and gamma_pnl_today <= -loss_cap):
                msg = f"GAMMA CAP COMPLETE: {gamma_shot_count}/{gamma_max_shots} Shots | Net Rs.{gamma_pnl_today:+,.0f}"
                self.last_gamma_status = msg
                if standalone:
                    self._record_skip_locked(msg)
                return False
            base_gamma_cd = 10.0 if demo else float(cfg.get("gamma_cooldown_sec", 60.0))
            last_g_ts = float(getattr(self, "last_gamma_exit_ts", 0.0) or 0.0)
            if last_g_ts > 0.0 and (now_epoch - last_g_ts) < base_gamma_cd:
                rem_s = int(max(1, base_gamma_cd - (now_epoch - last_g_ts)))
                msg = f"GAMMA COOLDOWN: Wait {rem_s}s"
                self.last_gamma_status = msg
                if standalone:
                    self._record_skip_locked(msg)
                return False
            if bull_brk or bear_brk:
                ot = "CE" if bull_brk else "PE"
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                st_pref = str(cfg.get("strike_type", "ATM")).upper()
                lm_pref = str(cfg.get("lot_mode", "AS_PER_CAPITAL")).upper()
                if st_pref != "ATM" or lm_pref != "AS_PER_CAPITAL":
                    pick = self._pick_buy_strike_and_lots(symbol, chain, ot, float(self.state["cash"]), gamma_budget)
                else:
                    pick = self._pick_gamma_blast_strike(symbol, chain, ot, float(self.state["cash"]), budget=gamma_budget, quant_score=quant_score)
                    if pick and self._is_spread_too_wide(chain, pick[0], ot, pick[1]):
                        pick = None
                if pick:
                    strike, ltp, qty, lots = pick
                    st_step = SYMBOL_SPECS[symbol]["strike_step"]
                    st_tag = st_pref if st_pref != "ATM" else ("OTM" if (abs(strike - spot_now) / max(1.0, st_step) > 1.25) else "ATM/±1")
                    oi_k = "callOiChg" if ot == "CE" else "putOiChg"
                    st_row = next((r for r in (chain.get("strikes") or []) if int(r.get("strike") or 0) == int(strike)), {})
                    fuel_tag = " [OI-FUEL]" if int(st_row.get(oi_k) or 0) < 0 else ""
                    self.last_gamma_status = f"ACTIVE {symbol} {strike} {ot} [{st_tag}]{fuel_tag}"
                    self._open_gamma_blast_position_locked(
                        symbol, strike, ot, ltp, qty, lots, f"Clean Breakout {ot} [{st_tag}]{fuel_tag} (Spot {spot_now:.0f} vs VWAP {vwap:.0f}, Rng {rng_show:.0f}, Q={quant_score})", "AUTO",
                        slot_key=slot_key,
                    )
                    return True
                self.last_gamma_status = f"SKIP GAMMA {ot}: Cash too low for 1 lot {symbol}"
                if standalone:
                    self._record_skip_locked(self.last_gamma_status)
                return False
            self.last_gamma_status = f"CLEAN {symbol} | CE >{hi_win + brk_edge:.0f} | PE <{lo_win - brk_edge:.0f} | VWAP {vwap:.0f}"
            if standalone:
                self.agent_phase = f"⚡ {self.last_gamma_status}"
            return False

        macro_warming = len(spots_win) < 4 or macro_span_sec < 90.0
        comp_rng = (max(spots_win) - min(spots_win)) if len(spots_win) >= 3 else 0.0
        day_spots = [float(x["spot"]) for x in hist] if len(hist) >= 30 else []
        day_rng_est = (max(day_spots) - min(day_spots)) if len(day_spots) >= 30 else 0.0
        wd_now = _now_ist.weekday()
        is_exp_day = (symbol == "NIFTY" and wd_now == 1) or (symbol == "SENSEX" and wd_now in (3, 4))
        base_comp_lim = (65.0 if (is_exp_day or day_rng_est >= 160.0) else 52.0) if symbol == "NIFTY" else (190.0 if (is_exp_day or day_rng_est >= 600.0) else 155.0)
        comp_lim = base_comp_lim * vix_scale
        macro_sq = (not macro_warming) and comp_rng <= comp_lim
        open_noisy = (not demo) and now_hhmm < "10:00" and comp_rng > (comp_lim * 0.65)
        if open_noisy:
            macro_sq = False

        # Mini-Squeeze Continuation Flag: >= 45s calm compression in live mode (gated by Driver IQ during chop/loss streak!)
        mini_rng = (max(mini_win) - min(mini_win)) if len(mini_win) >= 4 else 9999.0
        if not allow_mini_flag:
            mini_sq = False
        elif symbol == "SENSEX":
            mini_sq = len(mini_win) >= 4 and mini_span_sec >= 45.0 and mini_rng <= (70.0 * vix_scale) and abs(spot_now - vwap) >= 30.0
        else:
            mini_sq = len(mini_win) >= 4 and mini_span_sec >= 45.0 and mini_rng <= (28.0 * vix_scale) and (demo or now_hhmm >= "09:45")
        if not demo and now_hhmm < "09:45":
            mini_sq = False

        squeezed = macro_sq or mini_sq
        z_sc = self._compute_spot_zscore_locked(symbol, spot_now, vwap)
        inst = self._evaluate_institutional_secrets_locked(symbol, chain)
        mtf = self.mtf_trends.get(symbol)
        al = mtf.get("alignment", "MIXED_SIDEWAYS") if mtf else "MIXED_SIDEWAYS"
        ce_tot_oi = int(inst.get("ce_oi_chg", 0))
        pe_tot_oi = int(inst.get("pe_oi_chg", 0))
        dominant_oi_trend = (ce_tot_oi > max(50000, int(pe_tot_oi * 1.5))) or (pe_tot_oi > max(50000, int(ce_tot_oi * 1.5)))
        vix14_on = bool(cfg.get("vix14_safeguard_enabled", False))
        strong_midday_trend = (al in ("STRONG_BULL", "STRONG_BEAR")) or (abs(z_sc) >= 1.1) or dominant_oi_trend
        in_midday = vix14_on and (not demo) and ("12:00" <= now_hhmm <= "14:00") and vix_val < 16.0 and (not strong_midday_trend)
        if in_midday:
            brk_edge = 10.0 if symbol == "NIFTY" else 28.0
        elif vix_val < 14.5:
            brk_edge = 4.0 if symbol == "NIFTY" else 14.0
        else:
            brk_edge = 6.0 if symbol == "NIFTY" else 22.0
        z_req = 0.85 if in_midday else (0.70 if vix_val >= 17.5 else 0.50)
        ref_win = (spots_win or [spot_prev]) if in_midday else (mini_win if (mini_sq and not macro_sq) else (spots_win or [spot_prev]))
        hi_win = max(ref_win)
        lo_win = min(ref_win)
        bull_brk = spot_now > (hi_win + brk_edge) and above_vwap and z_sc >= z_req
        bear_brk = spot_now < (lo_win - brk_edge) and below_vwap and z_sc <= -z_req
        gamma_pool = float(cfg.get("gamma_pool_inr", 50000.0))
        gamma_budget = min(float(self.state["cash"]), float(cfg.get("gamma_budget_inr", 20000.0)))
        gamma_max_shots = max(1, int(cfg.get("gamma_max_shots_day", 50)))
        gamma_trades_today = [
            t for t in self._trades_today_locked()
            if str(t.get("kind", "")).upper() == "GAMMA_BLAST"
            or "GAMMA" in str(t.get("reason", "")).upper()
            or "GAMMA" in str(t.get("exit_reason", "")).upper()
        ]
        gamma_shots_today = {
            str(t.get("id", "")).split("-T1")[0]
            for t in gamma_trades_today
            if str(t.get("id", ""))
        }
        gamma_shot_count = len(gamma_shots_today) or len(gamma_trades_today)
        gamma_pnl_today = sum(float(t.get("pnl", 0.0)) for t in gamma_trades_today)
        cfg_max_loss = float(cfg.get("max_daily_loss", 15000.0))
        loss_cap = min(cfg_max_loss, gamma_pool) if cfg_max_loss > 0 else gamma_pool
        if gamma_shot_count >= gamma_max_shots or (loss_cap > 0 and gamma_pnl_today <= -loss_cap):
            msg = f"GAMMA CAP COMPLETE: {gamma_shot_count}/{gamma_max_shots} Shots | Net Rs.{gamma_pnl_today:+,.0f}"
            self.last_gamma_status = msg
            if standalone:
                self._record_skip_locked(msg)
            return False

        # Cooldown guard: prevent every-second spam (60s normal, 150s after 2 consecutive full losses)
        base_gamma_cd = 10.0 if demo else float(cfg.get("gamma_cooldown_sec", 60.0))
        final_gamma_exits = [t for t in gamma_trades_today if str(t.get("exit_reason", "")) != "GAMMA_T1_PARTIAL"]
        consec_losses = len(final_gamma_exits) >= 2 and all(float(t.get("pnl", 0.0)) < 0.0 for t in final_gamma_exits[:2])
        eff_gamma_cd = max(base_gamma_cd, 150.0) if (not demo and consec_losses) else base_gamma_cd
        last_g_ts = float(getattr(self, "last_gamma_exit_ts", 0.0) or 0.0)
        if last_g_ts > 0.0 and (now_epoch - last_g_ts) < eff_gamma_cd:
            rem_s = int(max(1, eff_gamma_cd - (now_epoch - last_g_ts)))
            msg = f"GAMMA COOLDOWN: Wait {rem_s}s before next Squeeze Shot"
            self.last_gamma_status = msg
            if standalone:
                self._record_skip_locked(msg)
            return False

        if macro_warming and not mini_sq:
            msg = f"GAMMA WARMUP: Collecting window ({len(spots_win)} ticks / {int(macro_span_sec)}s)"
            self.last_gamma_status = msg
            if standalone:
                self._record_skip_locked(msg)
            return False
        if vix14_on and (not squeezed) and (bull_brk or bear_brk):
            if open_noisy:
                msg = f"SKIP GAMMA OPEN NOISE: Range {comp_rng:.0f} > {comp_lim * 0.65:.0f} (<10:00)"
            else:
                msg = f"SKIP GAMMA FAKEOUT: No prior Squeeze (Range {comp_rng:.0f} > {comp_lim:.0f})"
            self.last_gamma_status = msg
            if standalone:
                self._record_skip_locked(msg)
            return False
        trig_tag = "Macro-Squeeze" if macro_sq else "Mini-Flag"
        rng_show = comp_rng if macro_sq else mini_rng
        iq = iq_ctx or self._evaluate_f1_driver_iq_locked(
            symbol, chain, spot_now, vwap, z_sc, inst, {"direction": "BULL" if bull_brk else "BEAR"}
        )
        if bull_brk:
            if inst["bull_trap"] or al == "STRONG_BEAR":
                msg = f"SKIP GAMMA CE TRAP: {inst['oi_verdict']} / MTF={al}"
                self.last_gamma_status = msg
                if standalone:
                    self._record_skip_locked(msg)
                return False
            if (iq.get("wall_block_bull") or iq.get("climax_bull") or iq.get("cvd_warn_bull")) and not demo:
                why = "OI_WALL" if iq.get("wall_block_bull") else ("CLIMAX_Z" if iq.get("climax_bull") else iq.get("cvd_note", "CVD"))
                msg = f"SKIP GAMMA CE BRAKE ({why}): Waiting for clear track"
                self.last_gamma_status = msg
                if standalone:
                    self._record_skip_locked(msg)
                return False
            gk = self._evaluate_q3_gatekeeper_locked(symbol, chain, "BULL", v2_score=quant_score or 65, z_score=z_sc, is_coil_breakout=True)
            if gk["blocked"]:
                self.last_gamma_status = gk["reason"]
                if standalone:
                    self._record_skip_locked(gk["reason"])
                return False
            m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
            st_pref = str(cfg.get("strike_type", "ATM")).upper()
            lm_pref = str(cfg.get("lot_mode", "AS_PER_CAPITAL")).upper()
            if st_pref != "ATM" or lm_pref != "AS_PER_CAPITAL":
                pick = self._pick_buy_strike_and_lots(symbol, chain, "CE", float(self.state["cash"]), gamma_budget)
            else:
                pick = self._pick_gamma_blast_strike(symbol, chain, "CE", float(self.state["cash"]), budget=gamma_budget, z_score=z_sc, quant_score=quant_score)
                if pick and self._is_spread_too_wide(chain, pick[0], "CE", pick[1]):
                    pick = None
            if pick:
                strike, ltp, qty, lots = pick
                sc_tag = "🔥 CE SHORT-COVER" if inst["ce_oi_chg"] < 0 else f"Z={z_sc:+.2f}"
                self.last_gamma_status = f"ACTIVE {symbol} {strike} CE"
                self._open_gamma_blast_position_locked(
                    symbol, strike, "CE", ltp, qty, lots, f"{trig_tag} CE Gamma Blast ({sc_tag}, Rng {rng_show:.0f})", "AUTO",
                    slot_key=slot_key,
                )
                return True
            self.last_gamma_status = "SKIP GAMMA CE: No liquid strike inside budget"
            if standalone:
                self._record_skip_locked(self.last_gamma_status)
            return False
        if bear_brk:
            if inst["bear_trap"] or al == "STRONG_BULL":
                msg = f"SKIP GAMMA PE TRAP: {inst['oi_verdict']} / MTF={al}"
                self.last_gamma_status = msg
                if standalone:
                    self._record_skip_locked(msg)
                return False
            if (iq.get("wall_block_bear") or iq.get("climax_bear") or iq.get("cvd_warn_bear")) and not demo:
                why = "OI_WALL" if iq.get("wall_block_bear") else ("CLIMAX_Z" if iq.get("climax_bear") else iq.get("cvd_note", "CVD"))
                msg = f"SKIP GAMMA PE BRAKE ({why}): Waiting for clear track"
                self.last_gamma_status = msg
                if standalone:
                    self._record_skip_locked(msg)
                return False
            gk = self._evaluate_q3_gatekeeper_locked(symbol, chain, "BEAR", v2_score=quant_score or 65, z_score=z_sc, is_coil_breakout=True)
            if gk["blocked"]:
                self.last_gamma_status = gk["reason"]
                if standalone:
                    self._record_skip_locked(gk["reason"])
                return False
            m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
            st_pref = str(cfg.get("strike_type", "ATM")).upper()
            lm_pref = str(cfg.get("lot_mode", "AS_PER_CAPITAL")).upper()
            if st_pref != "ATM" or lm_pref != "AS_PER_CAPITAL":
                pick = self._pick_buy_strike_and_lots(symbol, chain, "PE", float(self.state["cash"]), gamma_budget)
            else:
                pick = self._pick_gamma_blast_strike(symbol, chain, "PE", float(self.state["cash"]), budget=gamma_budget, z_score=z_sc, quant_score=quant_score)
                if pick and self._is_spread_too_wide(chain, pick[0], "PE", pick[1]):
                    pick = None
            if pick:
                strike, ltp, qty, lots = pick
                sc_tag = "🔥 PE SHORT-COVER" if inst["pe_oi_chg"] < 0 else f"Z={z_sc:+.2f}"
                self.last_gamma_status = f"ACTIVE {symbol} {strike} PE"
                self._open_gamma_blast_position_locked(
                    symbol, strike, "PE", ltp, qty, lots, f"{trig_tag} PE Gamma Blast ({sc_tag}, Rng {rng_show:.0f})", "AUTO",
                    slot_key=slot_key,
                )
                return True
            self.last_gamma_status = "SKIP GAMMA PE: No liquid strike inside budget"
            if standalone:
                self._record_skip_locked(self.last_gamma_status)
            return False

        self.last_gamma_status = f"COILED {symbol} | Brk <{lo_win - brk_edge:.0f} / >{hi_win + brk_edge:.0f} | Rng {comp_rng:.0f} | Z={z_sc:+.2f}"
        if standalone:
            self.agent_phase = f"⚡ GAMMA_BLAST Coiled ({symbol}) | SqRng {comp_rng:.0f}/{comp_lim:.0f} | Mini {mini_rng:.0f} | Z={z_sc:+.2f}"
        return False

    def _pick_iron_fly(
        self, symbol: str, chain: dict, avail_cash: float, min_credit: float = 28.0
    ) -> Optional[Dict[str, Any]]:
        """Build 1-Lot 4-Leg Hedged Iron Butterfly (Sell ATM CE+PE, Buy OTM Wings)."""
        spot = float(chain.get("spotLtp") or 0.0)
        if spot <= 0:
            return None
        step = SYMBOL_SPECS[symbol]["strike_step"]
        lot_size = self.lot_sizes[symbol]
        atm = int(round(spot / step) * step)
        for w in (2, 3):
            buy_ce, buy_pe = atm + w * step, atm - w * step
            s_ce = self._find_strike_ltp(chain, atm, "CE")
            s_pe = self._find_strike_ltp(chain, atm, "PE")
            b_ce = self._find_strike_ltp(chain, buy_ce, "CE")
            b_pe = self._find_strike_ltp(chain, buy_pe, "PE")
            if None in (s_ce, b_ce, s_pe, b_pe):
                continue
            net_credit = round((float(s_ce) - float(b_ce)) + (float(s_pe) - float(b_pe)), 2)
            if net_credit < min_credit:
                continue
            wing_w = abs(buy_ce - atm)
            max_loss = max(50.0, wing_w - net_credit) * lot_size
            margin_blocked = round(max(30000.0, min(42000.0, max_loss * 1.15)), 2)
            if margin_blocked > avail_cash:
                continue
            return {
                "atm": atm,
                "sell_ce": atm,
                "sell_pe": atm,
                "buy_ce": buy_ce,
                "buy_pe": buy_pe,
                "s_ce_ltp": float(s_ce),
                "b_ce_ltp": float(b_ce),
                "s_pe_ltp": float(s_pe),
                "b_pe_ltp": float(b_pe),
                "net_credit": net_credit,
                "qty": lot_size,
                "margin_blocked": margin_blocked,
            }
        return None

    def _pick_debit_spread(
        self, symbol: str, chain: dict, direction: str, avail_cash: float
    ) -> Optional[Dict[str, Any]]:
        """Build 1-Lot Defined-Risk Debit Spread (BULL_CALL or BEAR_PUT)."""
        spot = float(chain.get("spotLtp") or 0.0)
        if spot <= 0:
            return None
        step = SYMBOL_SPECS[symbol]["strike_step"]
        lot_size = self.lot_sizes[symbol]
        atm = int(round(spot / step) * step)
        if direction == "BULL_CALL":
            buy_k, sell_k, opt_type = atm, atm + 2 * step, "CE"
        else:
            buy_k, sell_k, opt_type = atm, atm - 2 * step, "PE"
        buy_ltp = self._find_strike_ltp(chain, buy_k, opt_type)
        sell_ltp = self._find_strike_ltp(chain, sell_k, opt_type)
        if not buy_ltp or not sell_ltp or buy_ltp <= sell_ltp + 4.0:
            return None
        net_debit = round(float(buy_ltp) - float(sell_ltp), 2)
        cost = round(net_debit * lot_size, 2)
        if cost > avail_cash or cost < 400.0:
            return None
        return {
            "direction": direction,
            "opt_type": opt_type,
            "buy_strike": buy_k,
            "sell_strike": sell_k,
            "buy_ltp": float(buy_ltp),
            "sell_ltp": float(sell_ltp),
            "net_debit": net_debit,
            "qty": lot_size,
            "cost": cost,
        }

    def _pick_calendar_spread(
        self, symbol: str, near_chain: dict, far_chain: Optional[dict], opt_type: str, avail_cash: float
    ) -> Optional[Dict[str, Any]]:
        """Build 1-Lot ATM Calendar Spread (Sell Current Expiry, Buy Next Expiry)."""
        if not far_chain:
            return None
        spot = float(near_chain.get("spotLtp") or 0.0)
        if spot <= 0:
            return None
        step = SYMBOL_SPECS[symbol]["strike_step"]
        lot_size = self.lot_sizes[symbol]
        atm = int(round(spot / step) * step)
        near_ltp = self._find_strike_ltp(near_chain, atm, opt_type)
        far_ltp = self._find_strike_ltp(far_chain, atm, opt_type)
        if not near_ltp or not far_ltp or far_ltp <= near_ltp + 2.0:
            return None
        net_debit = round(float(far_ltp) - float(near_ltp), 2)
        margin_blocked = round(max(14000.0, min(32000.0, net_debit * lot_size * 2.2)), 2)
        if margin_blocked > avail_cash:
            return None
        return {
            "strike": atm,
            "opt_type": opt_type,
            "near_ltp": float(near_ltp),
            "far_ltp": float(far_ltp),
            "far_expiry": far_chain.get("expiry", "NEXT-EXP"),
            "net_debit": net_debit,
            "qty": lot_size,
            "margin_blocked": margin_blocked,
        }

    def _pick_long_straddle(
        self, symbol: str, chain: dict, avail_cash: float
    ) -> Optional[Dict[str, Any]]:
        """Build 1-Lot ATM Long Straddle (Buy ATM CE + Buy ATM PE) for Breakout / Event Days."""
        spot = float(chain.get("spotLtp") or 0.0)
        if spot <= 0:
            return None
        step = SYMBOL_SPECS[symbol]["strike_step"]
        lot_size = self.lot_sizes[symbol]
        atm = int(round(spot / step) * step)
        ce_ltp = self._find_strike_ltp(chain, atm, "CE")
        pe_ltp = self._find_strike_ltp(chain, atm, "PE")
        if not ce_ltp or not pe_ltp:
            return None
        comb = round(float(ce_ltp) + float(pe_ltp), 2)
        cost = round(comb * lot_size, 2)
        if cost > avail_cash or comb < 10.0:
            return None
        return {
            "strike": atm,
            "ce_ltp": float(ce_ltp),
            "pe_ltp": float(pe_ltp),
            "combined_ltp": comb,
            "qty": lot_size,
            "cost": cost,
        }

    def _check_daily_goal_locked(self) -> None:
        today = datetime.now().strftime("%Y-%m-%d")
        goal = float(self.state["config"].get("daily_profit_goal", 6000.0))
        if goal <= 0.0:
            return
        daily_pnl = self._daily_realized_pnl_locked()
        if daily_pnl >= goal and self.state.get("daily_goal_notified_date") != today:
            self.state["daily_goal_notified_date"] = today
            self._log_signal_locked(f"GOAL REACHED: Daily Profit Rs.{daily_pnl:+,.2f} >= Rs.{goal:,.0f}. Session closed!")
            self._notify(
                f"🏆 DAILY PROFIT GOAL REACHED!\n"
                f"Today's Profit: +Rs.{daily_pnl:,.2f} (Goal: Rs.{goal:,.0f})\n"
                f"போதும் மச்சி! இன்றைய டார்கெட் முடிந்துவிட்டதால் செஷன் பாதுகாப்பாக க்ளோஸ் செய்யப்பட்டது."
            )

    def _maybe_execute_live_order_locked(
        self, symbol: str, strike: int, opt_type: str, txn_type: str, qty: int, force_live: bool = False
    ) -> Dict[str, Any]:
        """Execute a real Sahi order when execution_mode=='LIVE' (and not demo_mode); otherwise no-op for PAPER."""
        cfg = self.state.get("config", {})
        em = str(cfg.get("execution_mode", "PAPER")).upper()
        if (not force_live and em != "LIVE") or self.state.get("demo_mode"):
            return {"live": False, "ok": True, "order_ids": []}
        now_ep = time.time()
        last_rej = float(getattr(self, "_last_live_reject_ts", 0.0) or 0.0)
        if (not force_live) and txn_type == "B" and last_rej > 0.0 and (now_ep - last_rej) < 30.0:
            rem = int(30.0 - (now_ep - last_rej))
            return {"live": True, "ok": False, "error": f"Sahi order retry cooldown ({rem}s)"}
        ch = self.latest_chains.get(symbol) or {}
        strikes = ch.get("strikes") or []
        row = next((r for r in strikes if int(r.get("strike") or 0) == int(strike)), None)
        id_key = "callInstrumentId" if str(opt_type).upper() == "CE" else "putInstrumentId"
        inst_id = row.get(id_key) if row else None
        if not inst_id:
            return {"live": True, "ok": False, "error": f"Missing Sahi instrument_id for {symbol} {strike} {opt_type}"}
        res = place_sahi_option_order(symbol, int(inst_id), txn_type, int(qty))
        if not res.get("ok"):
            self._last_live_reject_ts = now_ep
        else:
            self._last_live_reject_ts = 0.0
        return {"live": True, "ok": bool(res.get("ok")), "order_ids": res.get("order_ids") or [], "error": res.get("error", "")}

    def _open_buy_position_locked(
        self, symbol: str, strike: int, opt_type: str, ltp: float, qty: int, lots: int, reason: str, mode: str,
        slot_key: str = "open_position", driver: Optional[str] = None,
    ) -> Tuple[bool, str]:
        if self.state.get(slot_key) is not None:
            return False, f"An open paper position already exists in {slot_key}"
        cost = round(ltp * qty, 2)
        cash = float(self.state["cash"])
        is_live_mode = (str(self.state.get("config", {}).get("execution_mode", "PAPER")).upper() == "LIVE") and (not self.state.get("demo_mode"))
        if (not is_live_mode) and cost > cash:
            return False, f"Insufficient virtual cash (need Rs.{cost:,.2f}, have Rs.{cash:,.2f})"

        live_res = self._maybe_execute_live_order_locked(symbol, strike, opt_type, "B", qty)
        if live_res.get("live") and not live_res.get("ok"):
            err = str(live_res.get("error") or "Live order rejected")
            self._log_signal_locked(f"📡 SAHI ORDER ({symbol} {strike} {opt_type} x{qty}): {err}")
            return False, f"SAHI ORDER REJECTED: {err}"

        cfg = self.state["config"]
        sl_ltp = round(max(0.5, ltp * (1.0 - float(cfg["stop_loss_pct"]) / 100.0)), 2)
        t1_ltp = round(ltp * (1.0 + float(cfg["target1_pct"]) / 100.0), 2)
        t2_ltp = round(ltp * (1.0 + float(cfg["target2_pct"]) / 100.0), 2)
        now_t = datetime.now().strftime("%H:%M:%S")
        contract = f"{symbol} {strike} {opt_type}"

        self.state["cash"] = round(cash - cost, 2)
        m = self.state.setdefault("metrics", {})
        m["entries_executed"] = int(m.get("entries_executed", 0)) + 1
        key = "auto_entries" if mode == "AUTO" else "manual_entries"
        m[key] = int(m.get(key, 0)) + 1
        drv = driver or ("BUY_DRIVER" if slot_key == "open_position_2" else "PRIMARY")
        if slot_key == "open_position":
            self.agent_phase = f"Managing {contract} (Watching T1/T2 & SL)"
        self.state[slot_key] = {
            "id": f"PT-{int(time.time())}{'-B2' if slot_key == 'open_position_2' else ''}",
            "kind": "BUY_OPTION",
            "driver": drv,
            "date": datetime.now().strftime("%Y-%m-%d"),
            "symbol": symbol,
            "contract": contract,
            "strike": int(strike),
            "opt_type": opt_type,
            "qty": int(qty),
            "initial_qty": int(qty),
            "lot_size": self.lot_sizes[symbol],
            "lots": int(lots),
            "entry_ts": time.time(),
            "entry_time": now_t,
            "entry_ltp": ltp,
            "current_ltp": ltp,
            "peak_ltp": ltp,
            "sl_ltp": sl_ltp,
            "target1_ltp": t1_ltp,
            "target2_ltp": t2_ltp,
            "target_ltp": t2_ltp,
            "t1_hit": False,
            "trail_active": False,
            "cost": cost,
            "unrealized_pnl": 0.0,
            "pnl_pct": 0.0,
            "reason": reason,
            "mode": mode,
            "execution_mode": "LIVE" if live_res.get("live") else "PAPER",
            "live_order_ids": list(live_res.get("order_ids") or []),
        }
        self._log_signal_locked(f"[{drv}] BUY {contract} x{qty} @ Rs.{ltp:.2f} | T1 {t1_ltp} | T2 {t2_ltp} | SL {sl_ltp}")
        self._save_state_locked()
        self._notify(
            f"🟢 PAPER ENTRY ({mode} · {drv})\n"
            f"Time: {now_t}\n"
            f"Call/Put: {contract} ({lots} Lot / Qty {qty})\n"
            f"Buy @ Rs.{ltp:.2f} (Cost: Rs.{cost:,.0f})\n"
            f"🎯 T1: Rs.{t1_ltp:.2f} | 🏆 T2: Rs.{t2_ltp:.2f} | 🛑 SL: Rs.{sl_ltp:.2f}\n"
            f"Reason: {reason}"
        )
        return True, "Paper Buy order placed"

    def _open_gamma_blast_position_locked(
        self, symbol: str, strike: int, opt_type: str, ltp: float, qty: int, lots: int, reason: str, mode: str,
        slot_key: str = "open_position", driver: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Open fixed-budget Gamma Blast position with uncapped 2x-5x Rocket Trailing SL."""
        if self.state.get(slot_key) is not None:
            return False, f"An open paper position already exists in {slot_key}"
        cost = round(ltp * qty, 2)
        cash = float(self.state["cash"])
        is_live_mode = (str(self.state.get("config", {}).get("execution_mode", "PAPER")).upper() == "LIVE") and (not self.state.get("demo_mode"))
        if (not is_live_mode) and cost > cash:
            return False, f"Insufficient virtual cash (need Rs.{cost:,.2f}, have Rs.{cash:,.2f})"

        live_res = self._maybe_execute_live_order_locked(symbol, strike, opt_type, "B", qty)
        if live_res.get("live") and not live_res.get("ok"):
            err = str(live_res.get("error") or "Live order rejected")
            self._log_signal_locked(f"📡 SAHI GAMMA ORDER ({symbol} {strike} {opt_type} x{qty}): {err}")
            return False, f"SAHI ORDER REJECTED: {err}"

        sl_pct = float(self.state["config"].get("gamma_sl_pct", 18.0))
        sl_ltp = round(max(1.0, ltp * (1.0 - sl_pct / 100.0)), 2)
        t1_ltp = round(ltp * 1.30, 2)   # T1 (+30% -> locks T1 profit floor if reverses!)
        t2_ltp = round(ltp * 2.00, 2)   # T2 (2x Milestone, rides unlimited beyond T2)
        now_t = datetime.now().strftime("%H:%M:%S")
        contract = f"{symbol} {strike} {opt_type} GAMMA"

        self.state["cash"] = round(cash - cost, 2)
        m = self.state.setdefault("metrics", {})
        m["entries_executed"] = int(m.get("entries_executed", 0)) + 1
        key = "auto_entries" if mode == "AUTO" else "manual_entries"
        m[key] = int(m.get(key, 0)) + 1
        drv = driver or ("BUY_DRIVER" if slot_key == "open_position_2" else "PRIMARY")
        if slot_key == "open_position":
            self.agent_phase = f"⚡ Riding {contract} ({lots}L @ ₹{ltp:.1f} | Cost ₹{cost:,.0f} -> Chasing 2x-5x)"
        self.state[slot_key] = {
            "id": f"GB-{int(time.time())}-{m['entries_executed']}{'-B2' if slot_key == 'open_position_2' else ''}",
            "kind": "GAMMA_BLAST",
            "driver": drv,
            "gamma_mode": True,
            "deduct_charges": True,
            "date": datetime.now().strftime("%Y-%m-%d"),
            "symbol": symbol,
            "contract": contract,
            "strike": int(strike),
            "opt_type": opt_type,
            "qty": int(qty),
            "initial_qty": int(qty),
            "lot_size": self.lot_sizes[symbol],
            "lots": int(lots),
            "entry_ts": time.time(),
            "entry_time": now_t,
            "entry_ltp": ltp,
            "current_ltp": ltp,
            "peak_ltp": ltp,
            "sl_ltp": sl_ltp,
            "target1_ltp": t1_ltp,
            "target2_ltp": t2_ltp,
            "target_ltp": t2_ltp,
            "t1_hit": False,
            "trail_active": False,
            "cost": cost,
            "unrealized_pnl": 0.0,
            "pnl_pct": 0.0,
            "reason": reason,
            "mode": mode,
            "execution_mode": "LIVE" if live_res.get("live") else "PAPER",
            "live_order_ids": list(live_res.get("order_ids") or []),
        }
        self._log_signal_locked(f"⚡ GAMMA BLAST {contract} x{qty} ({lots}L) @ Rs.{ltp:.2f} | Budget Rs.{cost:,.0f} | T1={t1_ltp} (+30%) | T2={t2_ltp} (2x) | SL={sl_ltp}")
        self._save_state_locked()
        self._notify(
            f"⚡ GAMMA BLAST ROCKET ({mode})\n"
            f"Time: {now_t} | {contract} ({lots} Lots / Qty {qty})\n"
            f"Entry @ Rs.{ltp:.2f} (Fixed Budget: Rs.{cost:,.0f})\n"
            f"🎯 T1 (+30%): Rs.{t1_ltp:.2f} (Lock +25%) | 🚀 T2 (2x): Rs.{t2_ltp:.2f} (Uncapped Trail)\n"
            f"🛑 Micro Risk SL: Rs.{sl_ltp:.2f} (-{sl_pct:.0f}%)\n"
            f"Signal: {reason}"
        )
        return True, "Gamma Blast Rocket placed"

    def _open_spread_position_locked(
        self, symbol: str, sp: Dict[str, Any], reason: str, mode: str, smart: bool = False
    ) -> Tuple[bool, str]:
        if self.state.get("open_position") is not None:
            return False, "An open paper position already exists"
        unit_margin = float(sp["margin_blocked"])
        lot_mult = self._active_lot_multiplier_locked(unit_margin) if mode == "AUTO" else 1
        margin = round(unit_margin * lot_mult, 2)
        cash = float(self.state["cash"])
        if margin > cash:
            return False, f"Insufficient cash for hedged margin (need Rs.{margin:,.0f})"

        cfg = self.state["config"]
        qty = int(sp["qty"]) * lot_mult
        net_credit = float(sp["net_credit"])
        t1_pct = float(cfg["smart_spread_t1_decay_pct"] if smart else cfg["spread_t1_decay_pct"])
        t2_pct = float(cfg["smart_spread_t2_decay_pct"] if smart else cfg["spread_t2_decay_pct"])
        sl_pct = float(cfg["smart_spread_sl_pct"] if smart else cfg["spread_sl_pct"])
        t1_val = round(max(0.5, net_credit * (1.0 - t1_pct / 100.0)), 2)
        t2_val = round(max(0.3, net_credit * (1.0 - t2_pct / 100.0)), 2)
        sl_val = round(net_credit * (1.0 + sl_pct / 100.0), 2)
        now_t = datetime.now().strftime("%H:%M:%S")
        tag = "SMART SPREAD" if smart else "SPREAD"
        contract = f"{symbol} {sp['sell_strike']}/{sp['buy_strike']} {sp['opt_type']} {tag}"

        self.state["cash"] = round(cash - margin, 2)
        m = self.state.setdefault("metrics", {})
        m["entries_executed"] = int(m.get("entries_executed", 0)) + 1
        key = "auto_entries" if mode == "AUTO" else "manual_entries"
        m[key] = int(m.get(key, 0)) + 1
        self.agent_phase = f"Managing {contract} (Watching Decay T1/T2 & SL)"
        self.state["open_position"] = {
            "id": f"SP-{int(time.time())}",
            "kind": "CREDIT_SPREAD",
            "smart_spread": smart,
            "direction": sp.get("direction", "BULL_PUT" if sp["opt_type"] == "PE" else "BEAR_CALL"),
            "vwap_flip_count": 0,
            "date": datetime.now().strftime("%Y-%m-%d"),
            "symbol": symbol,
            "contract": contract,
            "strike": int(sp["sell_strike"]),
            "sell_strike": int(sp["sell_strike"]),
            "buy_strike": int(sp["buy_strike"]),
            "opt_type": sp["opt_type"],
            "qty": qty,
            "lots": lot_mult,
            "entry_time": now_t,
            "entry_ltp": net_credit,
            "current_ltp": net_credit,
            "sl_ltp": sl_val,
            "target1_ltp": t1_val,
            "target2_ltp": t2_val,
            "target_ltp": t2_val,
            "t1_hit": False,
            "trail_active": False,
            "cost": margin,
            "unrealized_pnl": 0.0,
            "pnl_pct": 0.0,
            "reason": reason,
            "mode": mode,
        }
        self._log_signal_locked(
            f"SELL {tag} {contract} x{sp['qty']} | Hedge Buy {sp['buy_strike']} @ {sp['buy_ltp']}, Sell {sp['sell_strike']} @ {sp['sell_ltp']} | Credit {net_credit}"
        )
        self._save_state_locked()
        self._notify(
            f"🟣 PAPER {'SMART ' if smart else ''}HEDGED SPREAD ({mode})\n"
            f"Time: {now_t}\n"
            f"Legs: BUY {sp['buy_strike']} {sp['opt_type']} (Hedge) -> SELL {sp['sell_strike']} {sp['opt_type']}\n"
            f"Qty: {sp['qty']} | Margin Used: Rs.{margin:,.0f} | Credit: Rs.{net_credit:.2f}\n"
            f"🎯 T1 Spread: Rs.{t1_val:.2f} | 🏆 T2 Spread: Rs.{t2_val:.2f} | 🛑 SL: Rs.{sl_val:.2f}\n"
            f"Reason: {reason}"
        )
        return True, f"{tag} placed"

    def _open_iron_condor_position_locked(
        self, symbol: str, ic: Dict[str, Any], reason: str, mode: str
    ) -> Tuple[bool, str]:
        if self.state.get("open_position") is not None:
            return False, "An open paper position already exists"
        unit_margin = float(ic["margin_blocked"])
        lot_mult = self._active_lot_multiplier_locked(unit_margin) if mode == "AUTO" else 1
        margin = round(unit_margin * lot_mult, 2)
        cash = float(self.state["cash"])
        if margin > cash:
            return False, f"Insufficient cash for Iron Condor (need Rs.{margin:,.0f})"

        cfg = self.state["config"]
        net_credit = float(ic["net_credit"])
        qty = int(ic["qty"]) * lot_mult
        tp_inr = float(cfg.get("safe_75k_tp_inr", 1350.0)) * lot_mult
        sl_inr = float(cfg.get("safe_75k_sl_inr", 1100.0)) * lot_mult
        t2_val = round(max(0.5, net_credit - (tp_inr / max(1, qty))), 2)
        t1_val = round(max(0.5, (net_credit + t2_val) / 2.0), 2)
        sl_val = round(net_credit + (sl_inr / max(1, qty)), 2)
        now_t = datetime.now().strftime("%H:%M:%S")
        contract = f"{symbol} {ic['sell_pe']}/{ic['sell_ce']} SAFE CONDOR"

        self.state["cash"] = round(cash - margin, 2)
        m = self.state.setdefault("metrics", {})
        m["entries_executed"] = int(m.get("entries_executed", 0)) + 1
        key = "auto_entries" if mode == "AUTO" else "manual_entries"
        m[key] = int(m.get(key, 0)) + 1
        self.agent_phase = f"Managing {contract} (TP +Rs.{tp_inr:.0f} / SL -Rs.{sl_inr:.0f})"
        self.state["open_position"] = {
            "id": f"IC-{int(time.time())}",
            "kind": "IRON_CONDOR",
            "deduct_charges": True,
            "safe_75k": True,
            "date": datetime.now().strftime("%Y-%m-%d"),
            "symbol": symbol,
            "contract": contract,
            "strike": int(ic["sell_ce"]),
            "sell_ce": int(ic["sell_ce"]),
            "buy_ce": int(ic["buy_ce"]),
            "sell_pe": int(ic["sell_pe"]),
            "buy_pe": int(ic["buy_pe"]),
            "orh": float(ic["orh"]),
            "orl": float(ic["orl"]),
            "opt_type": "IC",
            "qty": qty,
            "lots": lot_mult,
            "entry_time": now_t,
            "entry_ltp": net_credit,
            "entry_sell_sum": round(ic["s_ce_ltp"] + ic["s_pe_ltp"], 2),
            "entry_buy_sum": round(ic["b_ce_ltp"] + ic["b_pe_ltp"], 2),
            "current_ltp": net_credit,
            "sl_ltp": sl_val,
            "target1_ltp": t1_val,
            "target2_ltp": t2_val,
            "target_ltp": t2_val,
            "t1_hit": False,
            "trail_active": False,
            "cost": margin,
            "unrealized_pnl": 0.0,
            "pnl_pct": 0.0,
            "reason": reason,
            "mode": mode,
        }
        self._log_signal_locked(
            f"SELL IRON CONDOR {contract} x{qty} | CE {ic['sell_ce']}/{ic['buy_ce']} & PE {ic['sell_pe']}/{ic['buy_pe']} | Credit {net_credit}"
        )
        self._save_state_locked()
        self._notify(
            f"🛡️ SAFE 75K IRON CONDOR ({mode})\n"
            f"Time: {now_t} | Qty: {qty} (1 Lot)\n"
            f"CE Wing: Buy {ic['buy_ce']} -> Sell {ic['sell_ce']}\n"
            f"PE Wing: Buy {ic['buy_pe']} -> Sell {ic['sell_pe']}\n"
            f"Margin: Rs.{margin:,.0f} (Buffer Cash: Rs.{self.state['cash']:,.0f})\n"
            f"Credit: Rs.{net_credit:.2f} | 🎯 TP: +Rs.{tp_inr:,.0f} | 🛑 SL: -Rs.{sl_inr:,.0f}"
        )
        return True, "Safe Iron Condor placed"

    def _open_iron_fly_position_locked(
        self, symbol: str, fly: Dict[str, Any], reason: str, mode: str
    ) -> Tuple[bool, str]:
        if self.state.get("open_position") is not None:
            return False, "An open paper position already exists"
        margin = float(fly["margin_blocked"])
        cash = float(self.state["cash"])
        if margin > cash:
            return False, f"Insufficient cash for Iron Fly (need Rs.{margin:,.0f})"
        cfg = self.state["config"]
        net_credit = float(fly["net_credit"])
        qty = int(fly["qty"])
        tp_inr = float(cfg.get("safe_75k_tp_inr", 1450.0))
        sl_inr = float(cfg.get("safe_75k_sl_inr", 1100.0))
        t2_val = round(max(0.5, net_credit - (tp_inr / max(1, qty))), 2)
        t1_val = round(max(0.5, (net_credit + t2_val) / 2.0), 2)
        sl_val = round(net_credit + (sl_inr / max(1, qty)), 2)
        now_t = datetime.now().strftime("%H:%M:%S")
        contract = f"{symbol} {fly['atm']} IRON FLY"
        self.state["cash"] = round(cash - margin, 2)
        m = self.state.setdefault("metrics", {})
        m["entries_executed"] = int(m.get("entries_executed", 0)) + 1
        key = "auto_entries" if mode == "AUTO" else "manual_entries"
        m[key] = int(m.get(key, 0)) + 1
        self.agent_phase = f"Managing {contract} (TP +Rs.{tp_inr:.0f} / SL -Rs.{sl_inr:.0f})"
        self.state["open_position"] = {
            "id": f"IF-{int(time.time())}",
            "kind": "IRON_FLY",
            "deduct_charges": True,
            "date": datetime.now().strftime("%Y-%m-%d"),
            "symbol": symbol,
            "contract": contract,
            "strike": int(fly["atm"]),
            "sell_ce": int(fly["sell_ce"]),
            "buy_ce": int(fly["buy_ce"]),
            "sell_pe": int(fly["sell_pe"]),
            "buy_pe": int(fly["buy_pe"]),
            "opt_type": "IF",
            "qty": qty,
            "lots": 1,
            "entry_time": now_t,
            "entry_ltp": net_credit,
            "entry_sell_sum": round(fly["s_ce_ltp"] + fly["s_pe_ltp"], 2),
            "entry_buy_sum": round(fly["b_ce_ltp"] + fly["b_pe_ltp"], 2),
            "current_ltp": net_credit,
            "sl_ltp": sl_val,
            "target1_ltp": t1_val,
            "target2_ltp": t2_val,
            "target_ltp": t2_val,
            "t1_hit": False,
            "trail_active": False,
            "cost": margin,
            "unrealized_pnl": 0.0,
            "pnl_pct": 0.0,
            "reason": reason,
            "mode": mode,
        }
        self._log_signal_locked(f"SELL {contract} x{qty} | Wings {fly['buy_pe']}/{fly['buy_ce']} | Credit {net_credit}")
        self._save_state_locked()
        self._notify(f"🦋 IRON FLY ({mode})\n{contract} x{qty} | Credit Rs.{net_credit:.2f}\nWings: {fly['buy_pe']} PE & {fly['buy_ce']} CE | SL -Rs.{sl_inr:,.0f}")
        return True, "Iron Butterfly placed"

    def _open_debit_spread_position_locked(
        self, symbol: str, ds: Dict[str, Any], reason: str, mode: str,
        slot_key: str = "open_position", driver: Optional[str] = None,
    ) -> Tuple[bool, str]:
        if self.state.get(slot_key) is not None:
            return False, f"An open paper position already exists in {slot_key}"
        unit_cost = float(ds["cost"])
        lot_mult = self._active_lot_multiplier_locked(unit_cost) if mode == "AUTO" else 1
        cost = round(unit_cost * lot_mult, 2)
        cash = float(self.state["cash"])
        if cost > cash:
            lot_mult = 1
            cost = unit_cost
        if cost > cash:
            return False, f"Insufficient cash for Debit Spread (need Rs.{cost:,.0f})"
        net_debit = float(ds["net_debit"])
        qty = int(ds["qty"]) * lot_mult
        t1_val = round(net_debit * 1.30, 2)
        t2_val = round(net_debit * 1.65, 2)
        sl_val = round(max(1.0, net_debit * 0.65), 2)
        now_t = datetime.now().strftime("%H:%M:%S")
        contract = f"{symbol} {ds['buy_strike']}/{ds['sell_strike']} {ds['opt_type']} DEBIT"
        self.state["cash"] = round(cash - cost, 2)
        m = self.state.setdefault("metrics", {})
        m["entries_executed"] = int(m.get("entries_executed", 0)) + 1
        key = "auto_entries" if mode == "AUTO" else "manual_entries"
        m[key] = int(m.get(key, 0)) + 1
        drv = driver or ("BUY_DRIVER" if slot_key == "open_position_2" else "PRIMARY")
        if slot_key == "open_position":
            self.agent_phase = f"Managing {contract} (T1 {t1_val} / T2 {t2_val})"
        self.state[slot_key] = {
            "id": f"DS-{int(time.time())}{'-B2' if slot_key == 'open_position_2' else ''}",
            "kind": "DEBIT_SPREAD",
            "driver": drv,
            "entry_ts": time.time(),
            "deduct_charges": True,
            "direction": ds["direction"],
            "date": datetime.now().strftime("%Y-%m-%d"),
            "symbol": symbol,
            "contract": contract,
            "strike": int(ds["buy_strike"]),
            "buy_strike": int(ds["buy_strike"]),
            "sell_strike": int(ds["sell_strike"]),
            "opt_type": ds["opt_type"],
            "qty": qty,
            "lots": lot_mult,
            "entry_time": now_t,
            "entry_ltp": net_debit,
            "buy_ltp": float(ds["buy_ltp"]),
            "sell_ltp": float(ds["sell_ltp"]),
            "current_ltp": net_debit,
            "sl_ltp": sl_val,
            "target1_ltp": t1_val,
            "target2_ltp": t2_val,
            "target_ltp": t2_val,
            "t1_hit": False,
            "trail_active": False,
            "cost": cost,
            "unrealized_pnl": 0.0,
            "pnl_pct": 0.0,
            "reason": reason,
            "mode": mode,
        }
        self._log_signal_locked(f"BUY {contract} x{qty} @ Net Rs.{net_debit:.2f} | Cost Rs.{cost:,.0f} | T2 {t2_val} | SL {sl_val}")
        self._save_state_locked()
        self._notify(f"📐 DEBIT SPREAD ({mode})\n{contract} x{qty} | Debit Rs.{net_debit:.2f} (Max Risk Rs.{cost:,.0f})\n🎯 T1 {t1_val} | 🏆 T2 {t2_val} | 🛑 SL {sl_val}")
        return True, "Debit Spread placed"

    def _open_calendar_position_locked(
        self, symbol: str, cal: Dict[str, Any], reason: str, mode: str
    ) -> Tuple[bool, str]:
        if self.state.get("open_position") is not None:
            return False, "An open paper position already exists"
        margin = float(cal["margin_blocked"])
        cash = float(self.state["cash"])
        if margin > cash:
            return False, f"Insufficient cash for Calendar Spread (need Rs.{margin:,.0f})"
        net_debit = float(cal["net_debit"])
        qty = int(cal["qty"])
        t1_val = round(net_debit * 1.18, 2)
        t2_val = round(net_debit * 1.35, 2)
        sl_val = round(max(1.0, net_debit * 0.72), 2)
        now_t = datetime.now().strftime("%H:%M:%S")
        contract = f"{symbol} {cal['strike']} {cal['opt_type']} CALENDAR"
        self.state["cash"] = round(cash - margin, 2)
        m = self.state.setdefault("metrics", {})
        m["entries_executed"] = int(m.get("entries_executed", 0)) + 1
        key = "auto_entries" if mode == "AUTO" else "manual_entries"
        m[key] = int(m.get(key, 0)) + 1
        self.agent_phase = f"Managing {contract} (Far Exp {cal['far_expiry']})"
        self.state["open_position"] = {
            "id": f"CAL-{int(time.time())}",
            "kind": "CALENDAR",
            "deduct_charges": True,
            "date": datetime.now().strftime("%Y-%m-%d"),
            "symbol": symbol,
            "contract": contract,
            "strike": int(cal["strike"]),
            "opt_type": cal["opt_type"],
            "far_expiry": cal["far_expiry"],
            "qty": qty,
            "lots": 1,
            "entry_time": now_t,
            "entry_ltp": net_debit,
            "near_ltp": float(cal["near_ltp"]),
            "far_ltp": float(cal["far_ltp"]),
            "current_ltp": net_debit,
            "sl_ltp": sl_val,
            "target1_ltp": t1_val,
            "target2_ltp": t2_val,
            "target_ltp": t2_val,
            "t1_hit": False,
            "trail_active": False,
            "cost": margin,
            "unrealized_pnl": 0.0,
            "pnl_pct": 0.0,
            "reason": reason,
            "mode": mode,
        }
        self._log_signal_locked(f"CALENDAR {contract} x{qty} | Sell Near {cal['near_ltp']} / Buy {cal['far_expiry']} {cal['far_ltp']} | Spread {net_debit}")
        self._save_state_locked()
        self._notify(f"📅 CALENDAR SPREAD ({mode})\n{contract} x{qty} | Spread Debit Rs.{net_debit:.2f}\nFar Exp: {cal['far_expiry']} | 🎯 T2 {t2_val} | 🛑 SL {sl_val}")
        return True, "Calendar Spread placed"

    def _open_long_straddle_position_locked(
        self, symbol: str, st: Dict[str, Any], reason: str, mode: str
    ) -> Tuple[bool, str]:
        if self.state.get("open_position") is not None:
            return False, "An open paper position already exists"
        cost = float(st["cost"])
        cash = float(self.state["cash"])
        if cost > cash:
            return False, f"Insufficient cash for Long Straddle (need Rs.{cost:,.0f})"
        comb = float(st["combined_ltp"])
        qty = int(st["qty"])
        t1_val = round(comb * 1.25, 2)
        t2_val = round(comb * 1.50, 2)
        sl_val = round(max(2.0, comb * 0.72), 2)
        now_t = datetime.now().strftime("%H:%M:%S")
        contract = f"{symbol} {st['strike']} STRADDLE"
        self.state["cash"] = round(cash - cost, 2)
        m = self.state.setdefault("metrics", {})
        m["entries_executed"] = int(m.get("entries_executed", 0)) + 1
        key = "auto_entries" if mode == "AUTO" else "manual_entries"
        m[key] = int(m.get(key, 0)) + 1
        self.agent_phase = f"Managing {contract} (Event Breakout T1/T2)"
        self.state["open_position"] = {
            "id": f"ST-{int(time.time())}",
            "kind": "LONG_STRADDLE",
            "deduct_charges": True,
            "date": datetime.now().strftime("%Y-%m-%d"),
            "symbol": symbol,
            "contract": contract,
            "strike": int(st["strike"]),
            "opt_type": "CE+PE",
            "qty": qty,
            "lots": 1,
            "entry_time": now_t,
            "entry_ltp": comb,
            "ce_ltp": float(st["ce_ltp"]),
            "pe_ltp": float(st["pe_ltp"]),
            "current_ltp": comb,
            "sl_ltp": sl_val,
            "target1_ltp": t1_val,
            "target2_ltp": t2_val,
            "target_ltp": t2_val,
            "t1_hit": False,
            "trail_active": False,
            "cost": cost,
            "unrealized_pnl": 0.0,
            "pnl_pct": 0.0,
            "reason": reason,
            "mode": mode,
        }
        self._log_signal_locked(f"BUY {contract} x{qty} @ Combined Rs.{comb:.2f} | Cost Rs.{cost:,.0f}")
        self._save_state_locked()
        self._notify(f"💥 EVENT LONG STRADDLE ({mode})\n{contract} x{qty} | Comb Rs.{comb:.2f}\n🎯 T1 {t1_val} | 🏆 T2 {t2_val} | 🛑 SL {sl_val}")
        return True, "Long Straddle placed"

    def _filter_spread_quote_outlier(self, pos: dict, raw_val: float, max_width: float) -> Tuple[bool, float]:
        """Ignore single-poll REST option-chain glitches (e.g. 28.45 -> 95.71) until confirmed by 2nd poll."""
        capped = round(min(raw_val, max_width), 2)
        entry_c = float(pos.get("entry_ltp") or 0.0)
        sl_c = float(pos.get("sl_ltp") or 0.0)
        if sl_c > 0.0 and entry_c > 0.0 and capped >= sl_c and (capped >= entry_c * 1.85 or raw_val > max_width):
            pos["sl_glitch_count"] = int(pos.get("sl_glitch_count", 0)) + 1
            if pos["sl_glitch_count"] < 2:
                self._log_signal_locked(
                    f"🛡️ QUOTE GLITCH GUARD ({pos['contract']}): Ignored 1-poll spike Rs.{raw_val:.2f} (Entry {entry_c:.2f} | SL {sl_c:.2f})"
                )
                return True, float(pos.get("current_ltp") or entry_c)
        else:
            pos["sl_glitch_count"] = 0
        return False, capped

    def _update_open_position_locked(self, chain: dict, symbol: str, slot_key: str = "open_position") -> None:
        pos = self.state.get(slot_key)
        if not pos or pos["symbol"] != symbol:
            return

        if pos.get("kind") in ("IRON_CONDOR", "IRON_FLY"):
            s_ce = self._find_strike_ltp(chain, pos["sell_ce"], "CE")
            b_ce = self._find_strike_ltp(chain, pos["buy_ce"], "CE")
            s_pe = self._find_strike_ltp(chain, pos["sell_pe"], "PE")
            b_pe = self._find_strike_ltp(chain, pos["buy_pe"], "PE")
            if None in (s_ce, b_ce, s_pe, b_pe):
                return
            cur_val = round(max(0.10, (float(s_ce) - float(b_ce)) + (float(s_pe) - float(b_pe))), 2)
            fly_w = max(50.0, float(abs(int(pos["buy_ce"]) - int(pos["sell_ce"]))) + float(abs(int(pos["sell_pe"]) - int(pos["buy_pe"]))))
            is_glitch, cur_val = self._filter_spread_quote_outlier(pos, cur_val, fly_w)
            if is_glitch:
                return
            pos["current_ltp"] = cur_val
            pos["exit_buy_sum"] = round(float(s_ce) + float(s_pe), 2)
            pos["exit_sell_sum"] = round(float(b_ce) + float(b_pe), 2)
            entry_c = float(pos["entry_ltp"])
            pnl = round((entry_c - cur_val) * int(pos["qty"]), 2)
            pnl_pct = round(((entry_c - cur_val) / entry_c) * 100.0, 2) if entry_c > 0 else 0.0
            pos["unrealized_pnl"] = pnl
            pos["pnl_pct"] = pnl_pct

            spot_now = float(chain.get("spotLtp") or 0.0)
            brk_buf = 22.0 if symbol == "NIFTY" else 65.0
            lot_mult = max(1, int(pos.get("lots", 1)))
            exit_reason: Optional[str] = None
            if cur_val <= float(pos["target2_ltp"]) or pnl >= float(self.state["config"].get("safe_75k_tp_inr", 1350.0)) * lot_mult:
                exit_reason = "SAFE_TARGET_HIT"
            elif cur_val >= float(pos["sl_ltp"]) or pnl <= -float(self.state["config"].get("safe_75k_sl_inr", 1100.0)) * lot_mult:
                exit_reason = "STOP_LOSS"
            elif (trail_exit := self._check_trailing_profit_lock_locked(pos, pnl)):
                exit_reason = trail_exit
            elif (rot_exit := self._check_quantum_goal_and_rotation_locked(pos, symbol, chain, pnl)):
                exit_reason = rot_exit
            elif pos.get("kind") == "IRON_CONDOR" and spot_now > 0 and (spot_now > float(pos.get("orh", spot_now)) + brk_buf or spot_now < float(pos.get("orl", spot_now)) - brk_buf):
                if self._try_adjust_iron_condor_locked(pos, chain, symbol, spot_now, brk_buf):
                    return
                exit_reason = "ORB_BREAKOUT_GUARD"
            elif not self.state.get("demo_mode") and datetime.now().strftime("%H:%M") >= str(self.state["config"].get("square_off_hhmm", "15:15")):
                exit_reason = f"TIME_EXIT_{self.state['config']['square_off_hhmm']}"

            if exit_reason:
                self._close_position_locked(exit_ltp=cur_val, reason=exit_reason, slot_key=slot_key)
            return

        if pos.get("kind") == "DEBIT_SPREAD":
            buy_ltp = self._find_strike_ltp(chain, pos["buy_strike"], pos["opt_type"])
            sell_ltp = self._find_strike_ltp(chain, pos["sell_strike"], pos["opt_type"])
            if buy_ltp is None or sell_ltp is None:
                return
            cur_val = round(max(0.20, float(buy_ltp) - float(sell_ltp)), 2)
            pos["current_ltp"] = cur_val
            entry_c = float(pos["entry_ltp"])
            pnl = round((cur_val - entry_c) * int(pos["qty"]), 2)
            pnl_pct = round(((cur_val - entry_c) / entry_c) * 100.0, 2) if entry_c > 0 else 0.0
            pos["unrealized_pnl"] = pnl
            pos["pnl_pct"] = pnl_pct
            if not pos.get("t1_hit") and cur_val >= float(pos["target1_ltp"]):
                pos["t1_hit"] = True
                pos["trail_active"] = True
                pos["sl_ltp"] = round(entry_c * 1.12, 2)
                self.state["metrics"]["t1_hits"] = int(self.state["metrics"].get("t1_hits", 0)) + 1
                self._log_signal_locked(f"TARGET 1 HIT ({pos['contract']}): Spread Rs.{cur_val:.2f} | SL trailed to {pos['sl_ltp']}")
                self._save_state_locked()
            exit_reason = None
            if cur_val >= float(pos["target2_ltp"]):
                exit_reason = "TARGET_2_HIT"
            elif cur_val <= float(pos["sl_ltp"]):
                exit_reason = "TRAILING_SL" if pos.get("trail_active") else "STOP_LOSS"
            elif (trail_exit := self._check_trailing_profit_lock_locked(pos, pnl)):
                exit_reason = trail_exit
            elif (rot_exit := self._check_quantum_goal_and_rotation_locked(pos, symbol, chain, pnl)):
                exit_reason = rot_exit
            elif not self.state.get("demo_mode") and datetime.now().strftime("%H:%M") >= str(self.state["config"].get("square_off_hhmm", "15:15")):
                exit_reason = f"TIME_EXIT_{self.state['config']['square_off_hhmm']}"
            if exit_reason:
                self._close_position_locked(exit_ltp=cur_val, reason=exit_reason, slot_key=slot_key)
            return

        if pos.get("kind") == "CALENDAR":
            near_ltp = self._find_strike_ltp(chain, pos["strike"], pos["opt_type"])
            far_chain = self.next_expiry_chains.get(symbol)
            far_ltp = self._find_strike_ltp(far_chain, pos["strike"], pos["opt_type"]) if far_chain else None
            if near_ltp is None or far_ltp is None:
                return
            cur_val = round(max(0.50, float(far_ltp) - float(near_ltp)), 2)
            pos["current_ltp"] = cur_val
            entry_c = float(pos["entry_ltp"])
            pnl = round((cur_val - entry_c) * int(pos["qty"]), 2)
            pnl_pct = round(((cur_val - entry_c) / entry_c) * 100.0, 2) if entry_c > 0 else 0.0
            pos["unrealized_pnl"] = pnl
            pos["pnl_pct"] = pnl_pct
            exit_reason = None
            if cur_val >= float(pos["target2_ltp"]):
                exit_reason = "TARGET_2_HIT"
            elif cur_val <= float(pos["sl_ltp"]):
                exit_reason = "STOP_LOSS"
            elif (trail_exit := self._check_trailing_profit_lock_locked(pos, pnl)):
                exit_reason = trail_exit
            elif not self.state.get("demo_mode") and datetime.now().strftime("%H:%M") >= str(self.state["config"].get("square_off_hhmm", "15:15")):
                exit_reason = f"TIME_EXIT_{self.state['config']['square_off_hhmm']}"
            if exit_reason:
                self._close_position_locked(exit_ltp=cur_val, reason=exit_reason, slot_key=slot_key)
            return

        if pos.get("kind") == "LONG_STRADDLE":
            ce_ltp = self._find_strike_ltp(chain, pos["strike"], "CE")
            pe_ltp = self._find_strike_ltp(chain, pos["strike"], "PE")
            if ce_ltp is None or pe_ltp is None:
                return
            cur_val = round(max(0.50, float(ce_ltp) + float(pe_ltp)), 2)
            pos["current_ltp"] = cur_val
            entry_c = float(pos["entry_ltp"])
            pnl = round((cur_val - entry_c) * int(pos["qty"]), 2)
            pnl_pct = round(((cur_val - entry_c) / entry_c) * 100.0, 2) if entry_c > 0 else 0.0
            pos["unrealized_pnl"] = pnl
            pos["pnl_pct"] = pnl_pct
            if not pos.get("t1_hit") and cur_val >= float(pos["target1_ltp"]):
                pos["t1_hit"] = True
                pos["trail_active"] = True
                pos["sl_ltp"] = round(entry_c * 1.02, 2)
                self.state["metrics"]["t1_hits"] = int(self.state["metrics"].get("t1_hits", 0)) + 1
            exit_reason = None
            if cur_val >= float(pos["target2_ltp"]):
                exit_reason = "TARGET_2_HIT"
            elif cur_val <= float(pos["sl_ltp"]):
                exit_reason = "TRAILING_SL" if pos.get("trail_active") else "STOP_LOSS"
            elif (trail_exit := self._check_trailing_profit_lock_locked(pos, pnl)):
                exit_reason = trail_exit
            elif not self.state.get("demo_mode") and datetime.now().strftime("%H:%M") >= str(self.state["config"].get("square_off_hhmm", "15:15")):
                exit_reason = f"TIME_EXIT_{self.state['config']['square_off_hhmm']}"
            if exit_reason:
                self._close_position_locked(exit_ltp=cur_val, reason=exit_reason, slot_key=slot_key)
            return

        if pos.get("kind") == "CREDIT_SPREAD":
            sell_ltp = self._find_strike_ltp(chain, pos["sell_strike"], pos["opt_type"])
            buy_ltp = self._find_strike_ltp(chain, pos["buy_strike"], pos["opt_type"])
            if sell_ltp is None or buy_ltp is None:
                return
            cur_val = round(max(0.05, sell_ltp - buy_ltp), 2)
            sp_w = max(25.0, float(abs(int(pos["sell_strike"]) - int(pos["buy_strike"]))))
            if buy_ltp <= 0.25 and sell_ltp > 15.0:
                cur_val = max(cur_val, float(pos["sl_ltp"]) * 1.5)
            is_glitch, cur_val = self._filter_spread_quote_outlier(pos, cur_val, sp_w)
            if is_glitch:
                return
            pos["current_ltp"] = cur_val
            entry_c = float(pos["entry_ltp"])
            pnl = round((entry_c - cur_val) * int(pos["qty"]), 2)
            pnl_pct = round(((entry_c - cur_val) / entry_c) * 100.0, 2) if entry_c > 0 else 0.0
            pos["unrealized_pnl"] = pnl
            pos["pnl_pct"] = pnl_pct

            if not pos.get("t1_hit") and cur_val <= float(pos["target1_ltp"]):
                pos["t1_hit"] = True
                pos["trail_active"] = True
                pos["sl_ltp"] = round(entry_c * (0.86 if pos.get("smart_spread") else 0.94), 2)
                m = self.state.setdefault("metrics", {})
                m["t1_hits"] = int(m.get("t1_hits", 0)) + 1
                self._log_signal_locked(f"TARGET 1 HIT ({pos['contract']}): Spread Rs.{cur_val:.2f} | SL trailed to {pos['sl_ltp']}")
                self._save_state_locked()
                self._notify(
                    f"🎯 TARGET 1 HIT (SPREAD)!\n"
                    f"{pos['contract']} | Live P&L: +Rs.{pnl:,.2f}\n"
                    f"SL moved to Cost (Rs.{pos['sl_ltp']:.2f}) -> Chasing T2 (Rs.{pos['target2_ltp']:.2f})"
                )

            vwap_flip_exit = False
            if pos.get("smart_spread"):
                spot_now = float(chain.get("spotLtp") or 0.0)
                vwap_now = float(self.vwap_acc[symbol]["val"] or spot_now)
                flip_buf = 15.0 if symbol == "NIFTY" else 45.0
                direction = pos.get("direction", "")
                flipped = (direction == "BEAR_CALL" and spot_now >= vwap_now + flip_buf) or (
                    direction == "BULL_PUT" and spot_now <= vwap_now - flip_buf
                )
                pos["vwap_flip_count"] = int(pos.get("vwap_flip_count", 0)) + 1 if flipped else 0
                if pos["vwap_flip_count"] >= 3:
                    vwap_flip_exit = True

            exit_reason: Optional[str] = None
            if cur_val <= float(pos["target2_ltp"]):
                exit_reason = "TARGET_2_HIT"
            elif cur_val >= float(pos["sl_ltp"]):
                exit_reason = "TRAILING_SL" if pos.get("trail_active") else "STOP_LOSS"
            elif (trail_exit := self._check_trailing_profit_lock_locked(pos, pnl)):
                exit_reason = trail_exit
            elif (rot_exit := self._check_quantum_goal_and_rotation_locked(pos, symbol, chain, pnl)):
                exit_reason = rot_exit
            elif vwap_flip_exit:
                exit_reason = "VWAP_FLIP_EXIT"
            elif not self.state.get("demo_mode") and datetime.now().strftime("%H:%M") >= str(self.state["config"].get("square_off_hhmm", "15:15")):
                exit_reason = f"TIME_EXIT_{self.state['config']['square_off_hhmm']}"

            if exit_reason:
                self._close_position_locked(exit_ltp=cur_val, reason=exit_reason, slot_key=slot_key)
            return

        if pos.get("kind") == "GAMMA_BLAST":
            live_ltp = self._find_strike_ltp(chain, pos["strike"], pos["opt_type"])
            if live_ltp is None:
                return
            pos["current_ltp"] = live_ltp
            qty = int(pos["qty"])
            entry_ltp = float(pos["entry_ltp"])
            pnl = round((live_ltp - entry_ltp) * qty, 2)
            pnl_pct = round(((live_ltp - entry_ltp) / entry_ltp) * 100.0, 2) if entry_ltp > 0 else 0.0
            pos["unrealized_pnl"] = pnl
            pos["pnl_pct"] = pnl_pct
            peak_ltp = max(float(pos.get("peak_ltp", entry_ltp)), live_ltp)
            pos["peak_ltp"] = peak_ltp
            peak_mult = (peak_ltp / entry_ltp) if entry_ltp > 0 else 1.0

            # T1 (+30%) Partial Profit Booking: bank 1/3 lots at +30%+ and free-ride remaining 2/3 lots!
            if peak_mult >= 1.30 and not pos.get("t1_hit"):
                pos["t1_hit"] = True
                m = self.state.setdefault("metrics", {})
                m["t1_hits"] = int(m.get("t1_hits", 0)) + 1
                lot_sz = max(1, int(pos.get("lot_size") or self.lot_sizes.get(symbol, 65)))
                cur_lots = int(pos.get("lots", 1))
                book_lots = max(1, cur_lots // 3) if cur_lots >= 2 else 0
                book_qty = min(qty - lot_sz, book_lots * lot_sz) if (cur_lots >= 2 and qty >= lot_sz * 2) else 0
                if book_qty > 0 and qty > book_qty:
                    part_proceeds = round(live_ltp * book_qty, 2)
                    part_cost = round(entry_ltp * book_qty, 2)
                    part_gross = round(part_proceeds - part_cost, 2)
                    part_charges = self.calc_kotak_charges(part_proceeds, part_cost, n_orders=2)
                    part_slip = self._calc_execution_slippage_locked(pos, live_ltp, book_qty)
                    deducted = bool(
                        self.state.get("config", {}).get("realistic_execution_match", True)
                        or pos.get("deduct_charges")
                        or self.state.get("strategy_mode") in ("SAFE_75K", "AGY_QUANT", "GAMMA_BLAST")
                    )
                    part_pnl = round(part_gross - part_charges - part_slip, 2) if deducted else part_gross
                    qty = qty - book_qty
                    pos["qty"] = qty
                    pos["lots"] = max(1, cur_lots - (book_qty // lot_sz))
                    pos["cost"] = round(float(pos["cost"]) - part_cost, 2)
                    pnl = round((live_ltp - entry_ltp) * qty, 2)
                    pos["unrealized_pnl"] = pnl
                    self.state["cash"] = round(float(self.state["cash"]) + part_proceeds - ((part_charges + part_slip) if deducted else 0.0), 2)
                    self.state["realized_pnl"] = round(float(self.state["realized_pnl"]) + part_pnl, 2)
                    part_trade = {
                        "id": f"{pos['id']}-T1",
                        "kind": "GAMMA_BLAST",
                        "date": pos["date"],
                        "symbol": pos["symbol"],
                        "contract": pos.get("contract", f"{pos['symbol']} {pos['strike']} {pos['opt_type']}"),
                        "strike": pos["strike"],
                        "opt_type": pos["opt_type"],
                        "qty": book_qty,
                        "entry_time": pos["entry_time"],
                        "entry_ltp": entry_ltp,
                        "exit_time": datetime.now().strftime("%H:%M:%S"),
                        "exit_ltp": live_ltp,
                        "cost": part_cost,
                        "gross_pnl": part_gross,
                        "charges": part_charges,
                        "slippage_inr": part_slip,
                        "pnl": part_pnl,
                        "exit_reason": "GAMMA_T1_PARTIAL",
                        "reason": pos.get("reason", ""),
                        "mode": pos["mode"],
                        "driver": pos.get("driver", "PRIMARY"),
                    }
                    self.state.setdefault("closed_trades", []).insert(0, part_trade)
                    del self.state["closed_trades"][100:]
                    self.state.setdefault("audit_trades", []).insert(0, dict(part_trade))
                    del self.state["audit_trades"][300:]
                    self._append_trade_csv(part_trade)
                    self._log_signal_locked(
                        f"🎯 GAMMA T1 PARTIAL BOOKED: {pos['contract']} {book_qty} qty ({book_qty // lot_sz}L) @ Rs.{live_ltp:.2f} "
                        f"(+Rs.{part_pnl:,.2f}) | Riding {pos['lots']}L -> Chasing T2!"
                    )
                    self._notify(
                        f"🎯 GAMMA T1 PARTIAL BOOKED! {pos['contract']}\n"
                        f"Banked {book_lots}L ({book_qty} qty) @ Rs.{live_ltp:.2f} (+Rs.{part_pnl:,.0f})\n"
                        f"Riding {pos['lots']}L w/ +25% Profit Lock -> Chasing T2!"
                    )
                else:
                    self._notify(
                        f"🎯 GAMMA T1 HIT! {pos['contract']} @ Rs.{live_ltp:.2f} (+Rs.{pnl:,.0f}) | "
                        f"T1 Profit Locked @ Rs.{round(entry_ltp * 1.25, 2):.2f} -> Chasing T2!"
                    )

            # Live Quantum conviction for active Gamma management (Upgrade #3 Flip Cut + #4 Rocket Hold)
            q_live_score = 0
            q_live_dir = ""
            pos_sym = str(pos.get("symbol", "SENSEX"))
            if len(self.spot_histories.get(pos_sym, [])) >= 4:
                sp_q = float(chain.get("spotLtp") or 0.0)
                vw_q = float(self.vwap_acc[pos_sym]["val"] or sp_q)
                if sp_q > 0:
                    z_q = self._compute_spot_zscore_locked(pos_sym, sp_q, vw_q)
                    inst_q = self._evaluate_institutional_secrets_locked(pos_sym, chain)
                    conv_q = self._compute_quant_conviction_locked(pos_sym, chain, sp_q, vw_q, z_q, inst_q)
                    q_live_score = int(conv_q["score"])
                    q_live_dir = str(conv_q["direction"])
            want_dir = "BULL" if pos["opt_type"] == "CE" else "BEAR"
            opp_dir = "BEAR" if pos["opt_type"] == "CE" else "BULL"
            q_aligned_strong = (q_live_dir == want_dir and q_live_score >= 65)
            pos["quantum_hold"] = bool(q_aligned_strong and peak_mult >= 1.30)

            # Profit Run & T1/T2 Ladder: T1 (+30%) locks +25% floor; Quantum Rocket Hold widens trail on strong Q>=65 trend!
            cur_sl = float(pos["sl_ltp"])
            if peak_mult >= 4.0:
                new_sl = max(round(entry_ltp * (3.15 if q_aligned_strong else 3.20), 2), round(peak_ltp * (0.76 if q_aligned_strong else 0.82), 2))
            elif peak_mult >= 3.0:
                new_sl = max(round(entry_ltp * (2.25 if q_aligned_strong else 2.30), 2), round(peak_ltp * (0.72 if q_aligned_strong else 0.78), 2))
            elif peak_mult >= 2.0:
                new_sl = max(round(entry_ltp * (1.60 if q_aligned_strong else 1.65), 2), round(peak_ltp * (0.68 if q_aligned_strong else 0.75), 2))
                if not pos.get("t2_hit"):
                    pos["t2_hit"] = True
                    self.state["metrics"]["t2_hits"] = int(self.state["metrics"].get("t2_hits", 0)) + 1
                    self._notify(f"🚀 GAMMA T2 (2X) HIT! {pos['contract']} @ Rs.{live_ltp:.2f} (+Rs.{pnl:,.0f}) | Trail Locked at Rs.{new_sl:.2f}")
            elif peak_mult >= 1.60:
                new_sl = max(round(entry_ltp * (1.32 if q_aligned_strong else 1.38), 2), round(peak_ltp * (0.70 if q_aligned_strong else 0.78), 2))
            elif peak_mult >= 1.30:
                new_sl = round(entry_ltp * 1.25, 2)
            elif peak_mult >= 1.25:
                new_sl = round(entry_ltp * 1.02, 2)
            else:
                new_sl = cur_sl
            if new_sl > cur_sl:
                pos["sl_ltp"] = new_sl
                pos["trail_active"] = True
                pos["trailing_lock_active"] = True
                pos["trailing_floor_inr"] = round((new_sl - entry_ltp) * qty, 2)

            exit_reason = None
            held_sec = time.time() - float(pos.get("entry_ts", time.time()))
            sq_hhmm = str(self.state["config"].get("square_off_hhmm", "15:25"))
            if live_ltp <= float(pos["sl_ltp"]):
                exit_reason = f"ROCKET_TRAIL_{peak_mult:.1f}x" if pos.get("trail_active") else "GAMMA_MICRO_SL"
            elif (
                held_sec >= 20.0
                and (not pos.get("trail_active"))
                and (-16.0 <= pnl_pct <= -8.0)
                and q_live_dir == opp_dir
                and q_live_score >= 68
            ):
                exit_reason = "QUANTUM_FLIP_CUT"
            elif held_sec >= 720.0 and live_ltp <= (entry_ltp * 0.95) and peak_mult < 1.15:
                exit_reason = "DEAD_TRADE_EXIT_12M"
            elif held_sec >= 900.0 and live_ltp < (entry_ltp * 0.90) and peak_mult < 1.20:
                exit_reason = "THETA_TIME_STOP_15M"
            elif held_sec >= 1200.0 and live_ltp <= entry_ltp and peak_mult < 1.15:
                exit_reason = "GAMMA_STALL_20M"
            elif not self.state.get("demo_mode") and datetime.now().strftime("%H:%M") >= sq_hhmm:
                exit_reason = f"GAMMA_EOD_{sq_hhmm}"

            if exit_reason:
                self._close_position_locked(exit_ltp=live_ltp, reason=exit_reason, slot_key=slot_key)
            return

        # Standard Option Buying (with T1 partial/trail -> T2 full exit)
        live_ltp = self._find_strike_ltp(chain, pos["strike"], pos["opt_type"])
        if live_ltp is None:
            return

        pos["current_ltp"] = live_ltp
        qty = int(pos["qty"])
        entry_ltp = float(pos["entry_ltp"])
        pnl = round((live_ltp - entry_ltp) * qty, 2)
        pnl_pct = round(((live_ltp - entry_ltp) / entry_ltp) * 100.0, 2) if entry_ltp > 0 else 0.0
        pos["unrealized_pnl"] = pnl
        pos["pnl_pct"] = pnl_pct
        pos["peak_ltp"] = max(float(pos.get("peak_ltp", entry_ltp)), live_ltp)

        if not pos.get("t1_hit") and live_ltp >= float(pos["target1_ltp"]):
            pos["t1_hit"] = True
            pos["trail_active"] = True
            m = self.state.setdefault("metrics", {})
            m["t1_hits"] = int(m.get("t1_hits", 0)) + 1
            if int(pos.get("lots", 1)) >= 2 and qty >= int(pos.get("lot_size", qty)) * 2:
                half_qty = int(pos["lot_size"])
                half_proceeds = round(live_ltp * half_qty, 2)
                half_cost = round(entry_ltp * half_qty, 2)
                half_gross = round(half_proceeds - half_cost, 2)
                half_charges = self.calc_kotak_charges(half_proceeds, half_cost, n_orders=2)
                half_slip = self._calc_execution_slippage_locked(pos, live_ltp, half_qty)
                deducted = bool(
                    self.state.get("config", {}).get("realistic_execution_match", True)
                    or pos.get("deduct_charges")
                    or self.state.get("strategy_mode") in ("SAFE_75K", "AGY_QUANT", "GAMMA_BLAST")
                )
                half_pnl = round(half_gross - half_charges - half_slip, 2) if deducted else half_gross
                pos["qty"] = qty - half_qty
                pos["lots"] = max(1, int(pos["lots"]) - 1)
                pos["cost"] = round(float(pos["cost"]) - half_cost, 2)
                pos["sl_ltp"] = round(entry_ltp * 1.02, 2)
                self.state["cash"] = round(float(self.state["cash"]) + half_proceeds - ((half_charges + half_slip) if deducted else 0.0), 2)
                self.state["realized_pnl"] = round(float(self.state["realized_pnl"]) + half_pnl, 2)

                part_trade = {
                    "id": f"{pos['id']}-T1",
                    "kind": str(pos.get("kind", "BUY_OPTION")),
                    "date": pos["date"],
                    "symbol": pos["symbol"],
                    "contract": pos["contract"],
                    "strike": pos["strike"],
                    "opt_type": pos["opt_type"],
                    "qty": half_qty,
                    "entry_time": pos["entry_time"],
                    "entry_ltp": entry_ltp,
                    "exit_time": datetime.now().strftime("%H:%M:%S"),
                    "exit_ltp": live_ltp,
                    "cost": half_cost,
                    "gross_pnl": half_gross,
                    "charges": half_charges,
                    "slippage_inr": half_slip,
                    "pnl": half_pnl,
                    "exit_reason": "TARGET_1_HALF",
                    "reason": pos.get("reason", ""),
                    "mode": pos["mode"],
                    "driver": pos.get("driver", "PRIMARY"),
                }
                self.state.setdefault("closed_trades", []).insert(0, part_trade)
                del self.state["closed_trades"][100:]
                self.state.setdefault("audit_trades", []).insert(0, dict(part_trade))
                del self.state["audit_trades"][300:]
                self._append_trade_csv(part_trade)
                daily_tot = self._daily_realized_pnl_locked()
                self._log_signal_locked(f"TARGET 1 HIT: Booked {half_qty} qty @ Rs.{live_ltp:.2f} (+Rs.{half_pnl:.2f}), SL moved to {pos['sl_ltp']}")
                self._save_state_locked()
                self._notify(
                    f"🎯 TARGET 1 HIT (Half Booked)!\n"
                    f"{pos['contract']} | Exit {half_qty} qty @ Rs.{live_ltp:.2f}\n"
                    f"Booked Profit: +Rs.{half_pnl:,.2f} | Today Total: Rs.{daily_tot:+,.2f}\n"
                    f"SL moved to Cost (Rs.{pos['sl_ltp']:.2f}) -> Chasing T2: Rs.{pos['target2_ltp']:.2f}"
                )
                self._check_daily_goal_locked()
            else:
                pos["sl_ltp"] = round(entry_ltp * 1.10, 2)
                self._log_signal_locked(f"TARGET 1 HIT: {pos['contract']} @ Rs.{live_ltp:.2f} | Trailing SL moved to {pos['sl_ltp']}")
                self._save_state_locked()
                self._notify(
                    f"🎯 TARGET 1 HIT!\n"
                    f"{pos['contract']} @ Rs.{live_ltp:.2f} (+Rs.{pnl:,.2f})\n"
                    f"Trailing SL locked at Rs.{pos['sl_ltp']:.2f} -> Chasing T2: Rs.{pos['target2_ltp']:.2f}"
                )

        exit_reason = None
        if live_ltp >= float(pos["target2_ltp"]):
            exit_reason = "TARGET_2_HIT"
        elif live_ltp <= float(pos["sl_ltp"]):
            exit_reason = "TRAILING_SL" if pos.get("trail_active") else "STOP_LOSS"
        elif (trail_exit := self._check_trailing_profit_lock_locked(pos, pnl)):
            exit_reason = trail_exit
        elif (rot_exit := self._check_quantum_goal_and_rotation_locked(pos, symbol, chain, pnl)):
            exit_reason = rot_exit
        elif not self.state.get("demo_mode"):
            now_hhmm = datetime.now().strftime("%H:%M")
            sq_hhmm = str(self.state["config"].get("square_off_hhmm", "15:15"))
            if now_hhmm >= sq_hhmm:
                exit_reason = f"TIME_EXIT_{sq_hhmm}"

        if exit_reason:
            self._close_position_locked(exit_ltp=live_ltp, reason=exit_reason, slot_key=slot_key)

    def _close_position_locked(self, exit_ltp: Optional[float], reason: str, slot_key: str = "open_position") -> Tuple[bool, str]:
        pos = self.state.get(slot_key)
        if not pos:
            return False, f"No open paper position in {slot_key}"

        px = float(exit_ltp if exit_ltp and exit_ltp > 0 else pos["current_ltp"])
        qty = int(pos["qty"])
        if str(pos.get("execution_mode", "PAPER")).upper() == "LIVE":
            ex_res = self._maybe_execute_live_order_locked(pos["symbol"], int(pos["strike"]), str(pos["opt_type"]), "S", qty, force_live=True)
            if not ex_res.get("ok"):
                self._log_signal_locked(f"⚠️ LIVE EXIT ORDER ERROR ({pos['symbol']} {pos['strike']} {pos['opt_type']}): {ex_res.get('error')}")
        if pos.get("kind") in ("IRON_CONDOR", "IRON_FLY"):
            gross_pnl = round((float(pos["entry_ltp"]) - px) * qty, 2)
            sell_to = (float(pos.get("entry_sell_sum", 180.0)) + float(pos.get("exit_sell_sum", 120.0))) * qty
            buy_to = (float(pos.get("entry_buy_sum", 120.0)) + float(pos.get("exit_buy_sum", 160.0))) * qty
            charges = self.calc_kotak_charges(sell_to, buy_to, n_orders=8)
        elif pos.get("kind") == "CALENDAR":
            gross_pnl = round((px - float(pos["entry_ltp"])) * qty, 2)
            sell_to = (float(pos.get("near_ltp", 120.0)) + float(pos.get("far_ltp", 160.0)) + px) * qty
            buy_to = (float(pos.get("far_ltp", 160.0)) + float(pos.get("near_ltp", 120.0))) * qty
            charges = self.calc_kotak_charges(sell_to, buy_to, n_orders=4)
        elif pos.get("kind") == "DEBIT_SPREAD":
            proceeds = round(px * qty, 2)
            gross_pnl = round(proceeds - float(pos["cost"]), 2)
            sell_to = (float(pos.get("sell_ltp", 60.0)) + float(pos.get("buy_ltp", 120.0)) + px) * qty
            buy_to = (float(pos.get("buy_ltp", 120.0)) + float(pos.get("sell_ltp", 60.0))) * qty
            charges = self.calc_kotak_charges(sell_to, buy_to, n_orders=4)
        elif pos.get("kind") == "LONG_STRADDLE":
            proceeds = round(px * qty, 2)
            gross_pnl = round(proceeds - float(pos["cost"]), 2)
            charges = self.calc_kotak_charges(proceeds, float(pos["cost"]), n_orders=4)
        elif pos.get("kind") == "CREDIT_SPREAD":
            gross_pnl = round((float(pos["entry_ltp"]) - px) * qty, 2)
            sell_to = (float(pos["entry_ltp"]) + 80.0) * qty
            buy_to = (px + 80.0) * qty
            charges = self.calc_kotak_charges(sell_to, buy_to, n_orders=4)
        else:
            proceeds = round(px * qty, 2)
            gross_pnl = round(proceeds - float(pos["cost"]), 2)
            charges = self.calc_kotak_charges(proceeds, float(pos["cost"]), n_orders=2)

        slippage_inr = self._calc_execution_slippage_locked(pos, px, qty)
        deducted = bool(
            self.state.get("config", {}).get("realistic_execution_match", True)
            or pos.get("deduct_charges")
            or pos.get("safe_75k")
            or self.state.get("strategy_mode") in ("SAFE_75K", "AGY_QUANT", "GAMMA_BLAST")
        )
        pnl = round(gross_pnl - charges - slippage_inr, 2) if deducted else gross_pnl
        if pos.get("kind") in ("CREDIT_SPREAD", "IRON_CONDOR", "IRON_FLY", "CALENDAR"):
            self.state["cash"] = round(float(self.state["cash"]) + float(pos["cost"]) + pnl, 2)
        else:
            self.state["cash"] = round(float(self.state["cash"]) + (px * qty) - ((charges + slippage_inr) if deducted else 0.0), 2)

        self.state["realized_pnl"] = round(float(self.state["realized_pnl"]) + pnl, 2)

        closed = {
            "id": pos["id"],
            "kind": pos.get("kind", "BUY_OPTION"),
            "date": pos["date"],
            "symbol": pos["symbol"],
            "contract": pos.get("contract", f"{pos['symbol']} {pos['strike']} {pos['opt_type']}"),
            "strike": pos["strike"],
            "opt_type": pos["opt_type"],
            "qty": qty,
            "entry_time": pos["entry_time"],
            "entry_ltp": pos["entry_ltp"],
            "exit_time": datetime.now().strftime("%H:%M:%S"),
            "exit_ltp": px,
            "cost": round(float(pos.get("cost") or 0.0), 2),
            "gross_pnl": gross_pnl,
            "charges": charges,
            "slippage_inr": slippage_inr,
            "pnl": pnl,
            "exit_reason": reason,
            "reason": pos.get("reason", ""),
            "mode": pos["mode"],
            "driver": pos.get("driver", "PRIMARY"),
        }
        self.state.setdefault("closed_trades", []).insert(0, closed)
        del self.state["closed_trades"][100:]
        self.state.setdefault("audit_trades", []).insert(0, dict(closed))
        del self.state["audit_trades"][300:]
        self.state[slot_key] = None
        if pos.get("kind") == "GAMMA_BLAST" or "GAMMA" in str(pos.get("reason", "")).upper():
            self.last_gamma_exit_ts = time.time()
        if slot_key == "open_position_2":
            self.last_exit_ts_2 = time.time()
            self.last_exit_reason_2 = reason
        else:
            self.last_exit_ts = time.time()
            self.last_exit_reason = reason
            self.agent_phase = f"Exited {closed['contract']} ({reason}) - Cooling down"
        m = self.state.setdefault("metrics", {})
        if "TARGET_2" in reason:
            m["t2_hits"] = int(m.get("t2_hits", 0)) + 1
        elif "STOP_LOSS" in reason or "TRAILING_SL" in reason:
            m["sl_hits"] = int(m.get("sl_hits", 0)) + 1

        self._append_trade_csv(closed)
        daily_tot = self._daily_realized_pnl_locked()
        self._log_signal_locked(f"EXIT {closed['contract']} @ Rs.{px:.2f} | P&L Rs.{pnl:+.2f} | Day Rs.{daily_tot:+.2f} ({reason})")
        self._save_state_locked()

        icon = "🏆" if "TARGET" in reason else ("🛑" if "STOP" in reason else "✅")
        self._notify(
            f"{icon} PAPER EXIT ({reason})\n"
            f"Contract: {closed['contract']} (Qty {qty})\n"
            f"Exit @ Rs.{px:.2f} (Entry: Rs.{closed['entry_ltp']:.2f})\n"
            f"Trade P&L: Rs.{pnl:+,.2f}\n"
            f"📊 Today's Total Profit: Rs.{daily_tot:+,.2f} | Equity: Rs.{self.state['cash']:,.0f}"
        )
        self._check_daily_goal_locked()
        return True, f"Exited @ Rs.{px:.2f} (P&L Rs.{pnl:+.2f})"

    def build_daily_leaderboard_text_locked(self) -> str:
        """Build 3:20 PM IST / /summary report with Today P&L, Charges & Strategy Leaderboard."""
        today = datetime.now().strftime("%Y-%m-%d")
        trades = self._trades_today_locked()
        wins = sum(1 for t in trades if float(t.get("pnl", 0.0)) > 0)
        tot = self._daily_realized_pnl_locked()
        gross = round(sum(float(t.get("gross_pnl", t.get("pnl", 0.0))) for t in trades), 2)
        charges = round(sum(float(t.get("charges", 0.0)) for t in trades), 2)
        wr = (wins / len(trades) * 100.0) if trades else 0.0
        comp = self._compounding_status_locked()
        sc = self.get_scorecard_locked()
        by_s = sc.get("by_strategy") or {}
        ranked = sorted(by_s.items(), key=lambda kv: float(kv[1].get("net_pnl", 0.0)), reverse=True)
        lb_lines = [
            f"• {k}: {v['trades']} tr | Win {v['win_rate']}% | Net Rs.{v['net_pnl']:+,.0f}"
            for k, v in ranked[:4]
        ] or ["• No closed trades yet in 30d window"]
        return (
            f"📒 STRATEGY LEADERBOARD & DAILY SUMMARY ({today})\n"
            f"Today: {len(trades)} Trades | Win Rate: {wr:.0f}%\n"
            f"Gross: Rs.{gross:+,.2f} | Kotak Cost: Rs.{charges:,.2f} | Net: Rs.{tot:+,.2f}\n"
            f"📈 Auto-Compounding: Equity Rs.{comp['equity']:,.2f} ({comp['growth_pct']:+.1f}%) | "
            f"{comp['lot_multiplier']} Lot(s) | Next Tier: Rs.{comp['next_milestone']:,.0f}\n"
            f"🏆 30D Strategy Ranking:\n" + "\n".join(lb_lines)
        )

    def _maybe_send_eod_summary_locked(self) -> None:
        if self.state.get("demo_mode"):
            return
        today = datetime.now().strftime("%Y-%m-%d")
        if self.state.get("eod_summary_sent_date") == today:
            return
        if datetime.now().strftime("%H:%M") < "15:20":
            return
        self.state["eod_summary_sent_date"] = today
        self._save_state_locked()
        if not self._trades_today_locked():
            return
        self._notify(self.build_daily_leaderboard_text_locked())

    def _refresh_morning_briefing_async(self, symbol: str) -> None:
        if self._briefing_fetching:
            return
        self._briefing_fetching = True

        def _worker() -> None:
            try:
                from morning_briefing import generate_live_briefing

                with self.lock:
                    chain = self.latest_chains.get(symbol)
                brief = generate_live_briefing(symbol, chain=chain, consumer_key=self.consumer_key)
                with self.lock:
                    self.morning_briefings[symbol] = brief
                    self.morning_briefing_ts[symbol] = time.time()
            except Exception:
                pass
            finally:
                self._briefing_fetching = False

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_secondary_chain_async(self, symbol: str) -> None:
        sahi_on = is_sahi_configured()
        if self._secondary_chain_fetching or (not sahi_on and not self.consumer_key):
            return
        self._secondary_chain_fetching = True

        def _worker() -> None:
            try:
                if sahi_on:
                    ch = fetch_sahi_option_chain_oi(symbol)
                else:
                    from kotak_footprint_live import fetch_option_chain_oi

                    ch = fetch_option_chain_oi(self.consumer_key, symbol)
                if ch:
                    ch["source"] = "LIVE"
                    with self.lock:
                        if float(ch.get("spotLtp") or 0.0) <= 0:
                            cur_tk = float(((self.market_ticker or {}).get(symbol) or {}).get("ltp") or 0.0)
                            if cur_tk > 0:
                                ch["spotLtp"] = cur_tk
                        self.latest_chains[symbol] = ch
                        sp = float(ch.get("spotLtp") or 0.0)
                        if sp > 0 and (bool(self.state.get("demo_mode")) or self.is_live_market_open()):
                            self._update_opening_range_locked(symbol, sp, track=True)
                            vw = self._update_session_vwap_locked(symbol, sp, track_vwap=True)
                            self.spot_histories[symbol].append(
                                {"ts": int(time.time()), "time": ch.get("updatedAt", ""), "spot": sp, "vwap": vw, "pcr": float(ch.get("pcr") or 0.0)}
                            )
            except Exception:
                pass
            finally:
                self._secondary_chain_fetching = False

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_market_ticker_async(self) -> None:
        if self._ticker_fetching:
            return
        self._ticker_fetching = True

        def _worker() -> None:
            try:
                from morning_briefing import fetch_live_market_ticker

                t = fetch_live_market_ticker()
                with self.lock:
                    for k in ("NIFTY", "SENSEX", "VIX"):
                        if t.get(k):
                            self.market_ticker[k] = t[k]
                    if t.get("vix_mood"):
                        self.market_ticker["vix_mood"] = t["vix_mood"]
                    self.market_ticker["updated_at"] = t.get("updated_at", "--")
                    self.market_ticker_ts = time.time()
            except Exception:
                pass
            finally:
                self._ticker_fetching = False

        threading.Thread(target=_worker, daemon=True).start()

    def get_morning_briefing(self, symbol: Optional[str] = None, force: bool = False) -> Optional[dict]:
        """Return cached or freshly computed Morning S/R, EOD Max Range & Double Top/Bottom briefing."""
        sym = "SENSEX" if symbol and "SENSEX" in symbol.upper() else (self.state.get("active_symbol", "NIFTY") if not symbol else "NIFTY")
        with self.lock:
            cached = self.morning_briefings.get(sym)
            age = time.time() - self.morning_briefing_ts.get(sym, 0.0)
            chain = self.latest_chains.get(sym)
        if cached and not force and age < 600.0:
            return cached
        try:
            from morning_briefing import generate_live_briefing

            brief = generate_live_briefing(sym, chain=chain, consumer_key=self.consumer_key)
            with self.lock:
                self.morning_briefings[sym] = brief
                self.morning_briefing_ts[sym] = time.time()
            return brief
        except Exception:
            return cached

    def send_morning_briefing(self, symbol: Optional[str] = None) -> Tuple[bool, str]:
        """Compute and immediately push Morning Prep Alert to Telegram."""
        sym = "SENSEX" if symbol and "SENSEX" in symbol.upper() else (self.state.get("active_symbol", "NIFTY") if not symbol else "NIFTY")
        brief = self.get_morning_briefing(sym, force=True)
        if not brief:
            return False, f"Unable to build morning briefing for {sym}"
        from morning_briefing import format_morning_telegram

        msg = format_morning_telegram(brief)
        ok, detail = self.notifier.send_sync(msg)
        with self.lock:
            self._log_signal_locked(f"MORNING BRIEF SENT ({sym}): S1 {brief['levels']['minor_support']} / R1 {brief['levels']['minor_resistance']}")
            self._save_state_locked()
        return ok, detail

    def _maybe_send_morning_briefing_locked(self, now: Optional[datetime] = None) -> bool:
        """Auto-send Daily Morning Prep (S/R, EOD Max Return Zones & Double Top/Bottom) at 09:05 IST on weekdays."""
        if self.state.get("demo_mode"):
            return False
        from morning_briefing import format_morning_telegram, ist_now

        cur = now or ist_now()
        if cur.weekday() >= 5:
            return False
        today = cur.strftime("%Y-%m-%d")
        if self.state.get("morning_briefing_sent_date") == today:
            return False
        hhmm = cur.strftime("%H:%M")
        if hhmm < "09:05" or hhmm > "09:20":
            return False

        self.state["morning_briefing_sent_date"] = today
        self._save_state_locked()

        def _dispatch() -> None:
            for s in ("NIFTY", "SENSEX"):
                brief = self.get_morning_briefing(s, force=True)
                if brief:
                    self.notifier.send_sync(format_morning_telegram(brief))

        threading.Thread(target=_dispatch, daemon=True).start()
        return True

    def send_cvd_supply_demand_chart(
        self,
        bars_5m: Optional[List[dict]] = None,
        vol_bars_5m: Optional[List[dict]] = None,
        symbol: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[dict]]:
        """Build SENSEX/NIFTY 15m Decision + Supply/Demand Zone + CVD PNG chart and send to Telegram."""
        from cvd_chart import (
            compute_nifty_cvd_snapshot,
            format_cvd_telegram_caption,
            render_nifty_cvd_png,
        )

        with self.lock:
            cfg = self.state.get("config", {})
            if symbol and str(symbol).upper().strip() in SYMBOL_SPECS:
                sym = str(symbol).upper().strip()
            elif cfg.get("gamma_sensex_only"):
                sym = "SENSEX"
            elif cfg.get("gamma_nifty_only"):
                sym = "NIFTY"
            else:
                sym = str(self.state.get("active_symbol", "SENSEX")).upper().strip()
                if sym not in SYMBOL_SPECS:
                    sym = "SENSEX"
            chain = self.latest_chains.get(sym)
            brief = self.morning_briefings.get(sym)
            live_fut_cvd = None
            if (
                hasattr(self, "kotak_bridge")
                and self.kotak_bridge.authenticated
                and self.kotak_bridge.ws_state == "CONNECTED"
            ):
                tk = self.kotak_bridge.live_ticks.get(sym, {})
                if tk.get("fut_cvd") is not None:
                    live_fut_cvd = float(tk["fut_cvd"])

        try:
            snap = compute_nifty_cvd_snapshot(
                bars_5m=bars_5m,
                vol_bars_5m=vol_bars_5m,
                chain=chain,
                briefing=brief,
                live_fut_cvd=live_fut_cvd,
                symbol=sym,
            )
            png_bytes = render_nifty_cvd_png(snap)
            caption = format_cvd_telegram_caption(snap)
        except Exception as exc:
            return False, f"Chart build error: {type(exc).__name__}: {exc}", None

        fname = f"{sym.lower()}_cvd_{snap['session_date']}_{snap['last_bar_time'].replace(':', '')}.png"
        ok, detail = self.notifier.send_photo_sync(png_bytes, caption=caption, filename=fname)
        z = snap["zones"]
        with self.lock:
            cf = snap.get("confluence") or {}
            self.last_cvd_snapshot = {
                "symbol": sym,
                "generated_at": snap["generated_at"],
                "spot": snap["spot"],
                "cvd_value": snap["cvd_value"],
                "cvd_bias": snap["cvd_bias"],
                "decision_code": snap.get("decision_code", ""),
                "confluence_score": cf.get("conf_score", 0),
                "confluence_dir": cf.get("conf_dir", "MIXED"),
                "oi_vote": cf.get("oi_vote", "NONE"),
                "vwap_vote": cf.get("vwap_vote", "FLAT"),
                "flow_vote": cf.get("flow_vote", "MIXED"),
                "session_buy_pct": snap.get("session_buy_pct", 50.0),
                "session_sell_pct": snap.get("session_sell_pct", 50.0),
                "last_15m_delta": snap.get("last_15m_delta", 0),
                "cvd_source": snap["cvd_source"],
                "supply_zone": f"{z['supply_low']}-{z['supply_high']}",
                "demand_zone": f"{z['demand_low']}-{z['demand_high']}",
            }
            self._log_signal_locked(
                f"📊 {sym} 15M 3-PILLAR ({snap['last_bar_time']}): {cf.get('conf_score', 0)}/3 {cf.get('conf_dir', 'MIXED')} "
                f"[OI:{cf.get('oi_vote', 'NONE')}|VW:{cf.get('vwap_vote', 'FLAT')}|15M:{cf.get('flow_vote', 'MIXED')}] "
                f"| {snap.get('decision_code', '')} | Buy {snap.get('session_buy_pct', 50):.0f}% / Sell {snap.get('session_sell_pct', 50):.0f}% [{detail}]"
            )
            self._save_state_locked()
        return ok, detail, {k: v for k, v in snap.items() if k != "bars"}

    def _maybe_send_cvd_chart_locked(self, now: Optional[datetime] = None) -> bool:
        """Auto-send active (SENSEX) 15m Decision + Supply/Demand + CVD PNG chart every 15 mins (09:30-15:30 IST, Mon-Fri)."""
        if self.state.get("demo_mode"):
            return False
        from morning_briefing import ist_now

        cur = now or ist_now()
        if cur.weekday() >= 5:
            return False
        hhmm_val = cur.hour * 60 + cur.minute
        if hhmm_val < 570 or hhmm_val > 932:
            return False
        if (cur.minute % 15) > 2:
            return False
        slot_min = (cur.minute // 15) * 15
        slot_key = f"{cur.strftime('%Y-%m-%d')} {cur.hour:02d}:{slot_min:02d}"
        if self.state.get("last_cvd_chart_slot") == slot_key:
            return False

        self.state["last_cvd_chart_slot"] = slot_key
        self._save_state_locked()
        threading.Thread(target=self.send_cvd_supply_demand_chart, daemon=True).start()
        return True

    def send_checkpoint_telegram(self, slot_hhmm: str) -> Tuple[bool, str]:
        """Send concise Buying-Only live health/entries/P&L checkpoint report to Telegram (09:10/10:00/12:00/14:00/14:45 IST)."""
        with self.lock:
            snap = self.get_snapshot_locked()
            w = snap["wallet"]
            qg = snap["quantum_gamma"]
            cfg = snap["config"]
            sx = qg["indices"]["SENSEX"]
            age = int(qg.get("last_tick_age_sec") or 0)
            auto_on = bool(snap.get("auto_trade_enabled"))
            shots = int(qg.get("auto_shots") or 0)
            max_s = int(cfg.get("max_auto_trades_per_day") or 25)
            wins = int(qg.get("auto_wins") or 0)
            rows = int(qg.get("auto_trades") or 0)
            pnl = float(qg.get("auto_pnl") or 0.0)
            pos2 = snap.get("open_position_2")
            last_log = (snap.get("signal_logs") or ["--"])[0][:100]
            issues = []
            if not auto_on:
                issues.append("AUTO_OFF")
            if float(sx.get("spot") or 0) <= 0:
                issues.append("NO_SENSEX_SPOT")
            if slot_hhmm != "09:10" and age > 45:
                issues.append(f"STALE_TICK_{age}s")
            hdr = f"⚠️ CHECK NEEDED ({', '.join(issues)})" if issues else "✅ ALL RUNNING CLEAN"
            open_txt = f"{pos2['contract']} ({pos2.get('lots',1)}L | {pos2.get('pnl_pct',0):+.1f}%)" if pos2 else "None (Scanning)"
            sup_z = sx.get("supply_zone") or "--"
            dem_z = sx.get("demand_zone") or "--"
            mode_lbl = "PRE-MARKET CHECK" if slot_hhmm == "09:10" else "LIVE CHECK"
            msg = (
                f"🩺 SENSEX {mode_lbl} ({slot_hhmm} IST) — {hdr}\n"
                f"Spot: {sx['spot']:,.0f} | VWAP: {sx['vwap']:,.0f} | Est: {sx['est_ce_strike']}CE~{sx['est_ce_lots']}L / {sx['est_pe_strike']}PE~{sx['est_pe_lots']}L\n"
                f"Zones: 🔴 Sup {sup_z} | 🟢 Dem {dem_z}\n"
                f"AUTO: {'ON' if auto_on else 'OFF'} | Shots: {shots}/{max_s} | Wins: {wins}/{rows} | Day NET: Rs.{pnl:+,.0f}\n"
                f"Open: {open_txt} | Tick Age: {age}s\n"
                f"Last: {last_log}"
            )
        return self.notifier.send_sync(msg)

    def _maybe_send_checkpoint_report_locked(self, now: Optional[datetime] = None) -> bool:
        """Auto-send Telegram health & trade check at 09:10, 10:00, 12:00, 14:00, 14:45 IST (Mon-Fri, once per slot)."""
        if self.state.get("demo_mode"):
            return False
        from morning_briefing import ist_now

        cur = now or ist_now()
        if cur.weekday() >= 5:
            return False
        targets = (
            (9, 10, "09:10"),
            (10, 0, "10:00"),
            (12, 0, "12:00"),
            (14, 0, "14:00"),
            (14, 45, "14:45"),
        )
        hit_lbl = None
        cur_m = cur.hour * 60 + cur.minute
        for th, tm, lbl in targets:
            tgt_m = th * 60 + tm
            if 0 <= (cur_m - tgt_m) <= 2:
                hit_lbl = lbl
                break
        if not hit_lbl:
            return False
        slot_key = f"{cur.strftime('%Y-%m-%d')} {hit_lbl}"
        if self.state.get("last_checkpoint_slot") == slot_key:
            return False
        self.state["last_checkpoint_slot"] = slot_key
        self._save_state_locked()
        threading.Thread(target=self.send_checkpoint_telegram, args=(hit_lbl,), daemon=True).start()
        return True

    def _record_skip_locked(self, reason: str) -> None:
        m = self.state.setdefault("metrics", {})
        m["skipped_signals"] = int(m.get("skipped_signals", 0)) + 1
        m["last_skip_reason"] = reason
        self.agent_phase = reason
        self._log_signal_locked(reason)

    @staticmethod
    def is_live_market_open(now: Optional[datetime] = None, end_hhmm: str = "15:10") -> bool:
        """Return True only during NSE/BSE auto-entry window (Mon-Fri 09:16-end_hhmm IST)."""
        from datetime import timezone as _tz
        cur = now or datetime.now(_tz(timedelta(hours=5, minutes=30))).replace(tzinfo=None)
        if cur.weekday() >= 5:
            return False
        hhmm = cur.strftime("%H:%M")
        return "09:16" <= hhmm < end_hhmm

    def _evaluate_institutional_secrets_locked(
        self, symbol: str, chain: Optional[dict], now_hhmm: Optional[str] = None
    ) -> Dict[str, Any]:
        """Compute 4 Pro Institutional Filters: OI Trap, Time Window, Cross-Index Lead & ATM IV%."""
        spot = float(chain.get("spotLtp") or 0.0) if chain else 0.0
        orb = self.opening_ranges.get(symbol, {})
        orh = float(orb.get("orh") or (spot + 35.0))
        orl = float(orb.get("orl") or (spot - 35.0))

        # 1. OI Change Trap & Short-Covering Detector
        strikes = (chain or {}).get("strikes", [])
        ce_chg = sum(int(s.get("callOiChg") or 0) for s in strikes)
        pe_chg = sum(int(s.get("putOiChg") or 0) for s in strikes)
        bull_trap = spot > orh and ce_chg > max(10000, int(abs(pe_chg) * 1.35))
        bear_trap = spot > 0 and spot < orl and pe_chg > max(10000, int(abs(ce_chg) * 1.35))
        if bull_trap:
            oi_verdict = "BULL_TRAP_CALL_WRITING"
        elif bear_trap:
            oi_verdict = "BEAR_TRAP_PUT_WRITING"
        elif ce_chg < -5000 and pe_chg >= 0:
            oi_verdict = "CALL_SHORT_COVERING"
        elif pe_chg < -5000 and ce_chg >= 0:
            oi_verdict = "PUT_LONG_UNWINDING"
        else:
            oi_verdict = "BALANCED_OI"

        # 2. Institutional Time-Window Shield (bypassed in Demo unless explicit now_hhmm)
        hhmm = now_hhmm or datetime.now().strftime("%H:%M")
        demo = bool(self.state.get("demo_mode", False)) and now_hhmm is None
        if demo:
            time_window = "INSTITUTIONAL_FLOW"
            midday_chop = False
        elif "09:15" <= hhmm < "09:35":
            time_window = "OPEN_STOP_HUNT_SHIELD"
            midday_chop = False
        elif "11:45" <= hhmm <= "13:15":
            time_window = "MIDDAY_CHOP_SHIELD"
            midday_chop = True
        elif "09:35" <= hhmm <= "15:05":
            time_window = "INSTITUTIONAL_FLOW"
            midday_chop = False
        else:
            time_window = "OFF_HOURS"
            midday_chop = False

        # 3. Cross-Index Lead Confirmation (BANKNIFTY + RELIANCE)
        bn = self.market_ticker.get("BANKNIFTY") or {}
        rel = self.market_ticker.get("RELIANCE") or {}
        bn_pct = float(bn.get("pct") or 0.0) if bn else 0.0
        rel_pct = float(rel.get("pct") or 0.0) if rel else 0.0
        div_bull = bool(bn and rel and bn_pct <= -0.15 and rel_pct <= -0.15)
        div_bear = bool(bn and rel and bn_pct >= 0.15 and rel_pct >= 0.15)
        if div_bull:
            cross_verdict = "DIVERGENCE_BEAR_HEAVYWEIGHTS"
        elif div_bear:
            cross_verdict = "DIVERGENCE_BULL_HEAVYWEIGHTS"
        elif bn and rel and bn_pct >= 0.10 and rel_pct >= 0.10:
            cross_verdict = "CONFIRMED_BULL"
        elif bn and rel and bn_pct <= -0.10 and rel_pct <= -0.10:
            cross_verdict = "CONFIRMED_BEAR"
        else:
            cross_verdict = "NEUTRAL_ALIGNED"

        # 4. ATM Combined Premium / IV Expansion Filter
        step = SYMBOL_SPECS[symbol]["strike_step"]
        atm = int(round(spot / step) * step) if spot > 0 else 0
        atm_ce = self._find_strike_ltp(chain, atm, "CE") if (chain and atm) else None
        atm_pe = self._find_strike_ltp(chain, atm, "PE") if (chain and atm) else None
        atm_iv_pct = round(((float(atm_ce) + float(atm_pe)) / spot) * 100.0, 2) if (spot > 0 and atm_ce and atm_pe) else 0.0
        high_iv = atm_iv_pct >= 2.20
        iv_verdict = "HIGH_IV_SELL_EDGE" if high_iv else ("LOW_IV_BUY_EDGE" if 0 < atm_iv_pct < 1.35 else "NORMAL_IV")

        return {
            "ce_oi_chg": ce_chg,
            "pe_oi_chg": pe_chg,
            "bull_trap": bull_trap,
            "bear_trap": bear_trap,
            "oi_verdict": oi_verdict,
            "time_window": time_window,
            "midday_chop": midday_chop,
            "bn_pct": bn_pct,
            "rel_pct": rel_pct,
            "div_bull": div_bull,
            "div_bear": div_bear,
            "cross_verdict": cross_verdict,
            "atm_iv_pct": atm_iv_pct,
            "high_iv": high_iv,
            "iv_verdict": iv_verdict,
        }

    def _evaluate_auto_signal_locked(self, symbol: str, chain: dict) -> None:
        if not self.state.get("auto_trade_enabled"):
            self.agent_phase = "Paused (Auto Engine OFF - Monitoring Feed Only)"
            return
        strat_now = str(self.state.get("strategy_mode", "HYBRID"))
        end_win = "15:23" if strat_now == "GAMMA_BLAST" else "15:10"
        if not self.state.get("demo_mode") and not self.is_live_market_open(end_hhmm=end_win):
            self.agent_phase = "Market Closed / Pre-Market Wait (Auto-entries start 09:16 IST)"
            return
        if self.state.get("open_position") is not None:
            pos = self.state["open_position"]
            self.agent_phase = f"Managing {pos.get('contract')} | P&L Rs.{pos.get('unrealized_pnl', 0):+.2f}"
            return

        cfg = self.state["config"]
        m = self.state.setdefault("metrics", {})
        daily_pnl, day_floor = self._update_day_ratchet_locked()
        goal = float(cfg.get("daily_profit_goal", 6000.0))
        if goal > 0.0 and daily_pnl >= goal:
            self._record_skip_locked(f"GOAL COMPLETE: Today's profit Rs.{daily_pnl:+,.2f} >= Rs.{goal:,.0f}")
            return
        if day_floor > 0.0 and daily_pnl <= day_floor:
            self._record_skip_locked(f"GREEN DAY LOCKED: Locked +Rs.{daily_pnl:+,.2f} <= Day Floor +Rs.{day_floor:,.0f}")
            return

        max_loss_lim = float(cfg.get("max_daily_loss", 0.0))
        if (not cfg.get("disable_daily_loss_lock", False)) and max_loss_lim > 0.0 and daily_pnl <= -max_loss_lim:
            self._record_skip_locked(f"RISK LOCK: Daily loss limit hit (Rs.{daily_pnl:.2f})")
            return

        trades_today = self._trades_today_locked()
        auto_entries = {t["id"].split("-T1")[0] for t in trades_today if t.get("mode") == "AUTO"}
        if len(auto_entries) >= int(cfg.get("max_auto_trades_per_day", 20)):
            self._record_skip_locked(f"PAUSED: Max auto entries reached ({len(auto_entries)}/{cfg['max_auto_trades_per_day']})")
            return

        cooldown = float(cfg.get("demo_cooldown_sec", 10) if self.state.get("demo_mode") else cfg.get("live_cooldown_sec", 180))
        win_reasons = ("STALL_PROFIT_HARVEST", "TRAILING_PROFIT_LOCK", "TARGET_2_HIT")
        fast_reasons = ("EARLY_VWAP_FLIP", "VWAP_FLIP_EXIT")
        if self.state.get("strategy_mode") == "AGY_QUANT":
            last_r = getattr(self, "last_exit_reason", "")
            if last_r in win_reasons:
                post_win_cd = 10.0 if self.state.get("demo_mode") else float(cfg.get("post_win_cooldown_sec", 60.0))
                cooldown = min(cooldown, post_win_cd)
            elif last_r in fast_reasons:
                cooldown = min(cooldown, float(cfg.get("fast_rotate_cooldown_sec", 5.0)))
            elif self.last_exit_ts and (time.time() - self.last_exit_ts) >= 10.0:
                sp_now = float(chain.get("spotLtp") or 0.0)
                vw_now = float(self.vwap_acc[symbol]["val"] or sp_now)
                z_fast = self._compute_spot_zscore_locked(symbol, sp_now, vw_now)
                inst_fast = self._evaluate_institutional_secrets_locked(symbol, chain)
                conv_fast = self._compute_quant_conviction_locked(symbol, chain, sp_now, vw_now, z_fast, inst_fast)
                if conv_fast["score"] >= 75:
                    cooldown = min(cooldown, 10.0)
        if self.last_exit_ts and (time.time() - self.last_exit_ts) < cooldown:
            rem = int(cooldown - (time.time() - self.last_exit_ts))
            self.agent_phase = f"Cooldown ({rem}s remaining before next scan)"
            return

        gap_shield = self._evaluate_gap_expiry_shield_locked(symbol)
        if gap_shield["blocked"]:
            self._record_skip_locked(gap_shield["reason"])
            return

        hist = list(self.spot_histories[symbol])
        if len(hist) < 4:
            self.agent_phase = f"Warmup: Collecting {symbol} ticks ({len(hist)}/4)"
            self._log_signal_locked(f"WARMUP: Collecting spot ticks ({len(hist)}/4)")
            return

        spot_now = float(chain.get("spotLtp") or 0.0)
        spot_prev = float(hist[-4]["spot"])
        spot_chg = round(spot_now - spot_prev, 2)
        vwap = float(self.vwap_acc[symbol]["val"] or spot_now)
        above_vwap = spot_now > vwap
        below_vwap = spot_now < vwap
        pcr = float(chain.get("pcr") or 0.0)
        oi_sup = float(chain.get("maxPutOiStrike") or 0.0)
        oi_res = float(chain.get("maxCallOiStrike") or 0.0)
        strat = self.state.get("strategy_mode", "HYBRID")

        spec = SYMBOL_SPECS[symbol]
        min_move = spec["min_move_pts"]
        min_room = spec["min_room_pts"]
        pcr_prev = float(hist[-4].get("pcr", pcr))
        pcr_chg = round(pcr - pcr_prev, 2)

        # -3. GAMMA_BLAST: Dedicated Volatility-Squeeze + OI Short-Covering Rocket Hunter (Fixed/Max-Lot Budget -> 2x-5x+)
        if strat == "GAMMA_BLAST":
            self._try_gamma_blast_signal_locked(
                symbol, chain, hist, spot_now, spot_prev, above_vwap, below_vwap, vwap, cfg, m, standalone=True
            )
            return

        # -2. AGY_QUANT: Mathematical Regime-Adaptive Engine + 4 Pro Institutional Secrets (+ Optional GAMMA_BLAST Duo Overlay)
        if strat == "AGY_QUANT":
            max_e = int(cfg.get("quant_max_entries", cfg.get("max_auto_trades_per_day", 25)))
            if len(auto_entries) >= max_e:
                self._record_skip_locked(f"AGY_QUANT COMPLETE: Max {max_e} entries reached today")
                return
            auto_closed = [t for t in trades_today if t.get("mode") == "AUTO" and t.get("exit_reason") != "MANUAL_EXIT"]
            consec_lim = 8 if float(cfg.get("max_daily_loss", 2250.0)) >= 10000.0 else (5 if max_e >= 10 else 2)
            if len(auto_closed) >= consec_lim and all(float(t.get("pnl", 0)) < 0 for t in auto_closed[:consec_lim]):
                self._record_skip_locked(f"AGY_QUANT GUARD: Paused after {consec_lim} consecutive losses to protect capital")
                return
            z_sc = self._compute_spot_zscore_locked(symbol, spot_now, vwap)
            vix_val = float((self.market_ticker.get("VIX") or {}).get("ltp") or 14.85)
            orb = self.opening_ranges[symbol]
            orh = float(orb.get("orh") or spot_now + (35.0 if symbol == "NIFTY" else 100.0))
            orl = float(orb.get("orl") or spot_now - (35.0 if symbol == "NIFTY" else 100.0))
            brk_pts = 18.0 if symbol == "NIFTY" else 55.0
            mtf = self.mtf_trends.get(symbol)
            al = mtf.get("alignment", "MIXED_SIDEWAYS") if mtf else "MIXED_SIDEWAYS"
            inst = self._evaluate_institutional_secrets_locked(symbol, chain)
            conv = self._compute_quant_conviction_locked(symbol, chain, spot_now, vwap, z_sc, inst)
            conv_sc = int(conv["score"])

            ist_hhmm = _ist_now().strftime("%H:%M")
            if not self.state.get("demo_mode") and ist_hhmm < "09:30":
                if not (ist_hhmm >= "09:22" and conv_sc >= 80):
                    self.agent_phase = f"AGY_QUANT Shield: Calibrating 09:15-09:30 (Conv {conv_sc}/100)"
                    return
            if cfg.get("gamma_blast_enabled", False):
                if self._try_gamma_blast_signal_locked(
                    symbol, chain, hist, spot_now, spot_prev, above_vwap, below_vwap, vwap, cfg, m, standalone=False
                ):
                    return

            # Directional Breakouts (Blocked cleanly by 4 Institutional Secrets unless Conviction >= 78 Fast-Track)
            vwap_buf = 12.0 if symbol == "NIFTY" else 35.0
            want_bull = spot_now > (orh + brk_pts) and spot_now >= (vwap + vwap_buf)
            want_bear = spot_now < (orl - brk_pts) and spot_now <= (vwap - vwap_buf)

            if (want_bull or want_bear) and inst["midday_chop"] and max_e < 20 and conv_sc < 78:
                self._record_skip_locked("SKIP MIDDAY CHOP SHIELD (11:45-13:15): Breakout blocked; Sideways Condor/Fly preferred")
                return
            if want_bull and inst["bull_trap"]:
                self._record_skip_locked(f"SKIP OI BULL TRAP: Call Writers adding ({inst['ce_oi_chg']:+,}) on spike")
                return
            if want_bear and inst["bear_trap"]:
                self._record_skip_locked(f"SKIP OI BEAR TRAP: Put Writers adding ({inst['pe_oi_chg']:+,}) on dip")
                return
            if want_bull and inst["div_bull"]:
                self._record_skip_locked(f"SKIP CROSS-INDEX DIVERGENCE: BANKNIFTY {inst['bn_pct']:+.2f}% / RELIANCE {inst['rel_pct']:+.2f}%")
                return
            if want_bear and inst["div_bear"]:
                self._record_skip_locked(f"SKIP CROSS-INDEX DIVERGENCE: BANKNIFTY {inst['bn_pct']:+.2f}% / RELIANCE {inst['rel_pct']:+.2f}%")
                return

            # Direct Option Buying Only (DEBIT_SPREAD/Selling disabled in Buying-Only mode)
            # Controlled Trend Breakout / Momentum -> True Naked Buy Loss Penalty Only (Never blocks after Spreads/Wins!)
            def _is_naked_loss(t: dict) -> bool:
                c = str(t.get("contract", "")).upper()
                naked = ("DEBIT" not in c and "SPREAD" not in c and "GAMMA" not in c and "CONDOR" not in c and "FLY" not in c)
                return naked and float(t.get("pnl", 0.0)) <= 0.0
            last_auto_buy = any(_is_naked_loss(t) for t in auto_closed[:1]) and conv_sc < 75
            if want_bull and al != "STRONG_BEAR":
                gk = self._evaluate_q3_gatekeeper_locked(symbol, chain, "BULL", v2_score=conv_sc, z_score=z_sc)
                if gk["blocked"]:
                    self._record_skip_locked(gk["reason"])
                    return
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                if not inst["high_iv"] and not last_auto_buy:
                    pick = self._pick_buy_strike_and_lots(symbol, chain, "CE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                    if pick:
                        strike, ltp, qty, lots = pick
                        self._open_buy_position_locked(symbol, strike, "CE", ltp, qty, lots, f"AGY_QUANT Momentum BUY CE (Z={z_sc:+.2f}, Conv={conv_sc}/100)", "AUTO")
                        return
                sp = self._pick_credit_spread(symbol, chain, "BULL_PUT", float(self.state["cash"]), min_credit=18.0)
                if sp:
                    self._open_spread_position_locked(symbol, sp, f"AGY_QUANT BULL_PUT (Z={z_sc:+.2f}, {inst['cross_verdict']})", "AUTO", smart=True)
                    return
            if want_bear and al != "STRONG_BULL":
                gk = self._evaluate_q3_gatekeeper_locked(symbol, chain, "BEAR", v2_score=conv_sc, z_score=z_sc)
                if gk["blocked"]:
                    self._record_skip_locked(gk["reason"])
                    return
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                if not inst["high_iv"] and not last_auto_buy:
                    pick = self._pick_buy_strike_and_lots(symbol, chain, "PE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                    if pick:
                        strike, ltp, qty, lots = pick
                        self._open_buy_position_locked(symbol, strike, "PE", ltp, qty, lots, f"AGY_QUANT Momentum BUY PE (Z={z_sc:+.2f}, Conv={conv_sc}/100)", "AUTO")
                        return
                sp = self._pick_credit_spread(symbol, chain, "BEAR_CALL", float(self.state["cash"]), min_credit=18.0)
                if sp:
                    self._open_spread_position_locked(symbol, sp, f"AGY_QUANT BEAR_CALL (Z={z_sc:+.2f}, {inst['cross_verdict']})", "AUTO", smart=True)
                    return

            # Fast-Track Conviction >= 75 OR Moderate VWAP Trend Impulse
            z_trig = 0.35 if conv_sc >= 75 else (0.40 if max_e >= 20 else 0.65)
            fast_tag = "FAST-TRACK" if conv_sc >= 75 else "VWAP"
            if not want_bull and not want_bear:
                if (z_sc >= z_trig or spot_chg >= min_move or conv_sc >= 75 and conv["direction"] == "BULL") and above_vwap and al != "STRONG_BEAR" and not inst["bull_trap"]:
                    gk = self._evaluate_q3_gatekeeper_locked(symbol, chain, "BULL", v2_score=conv_sc, z_score=z_sc)
                    if gk["blocked"]:
                        self._record_skip_locked(gk["reason"])
                        return
                    m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                    if not inst["high_iv"] and not last_auto_buy:
                        pick = self._pick_buy_strike_and_lots(symbol, chain, "CE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                        if pick:
                            strike, ltp, qty, lots = pick
                            self._open_buy_position_locked(symbol, strike, "CE", ltp, qty, lots, f"AGY_QUANT {fast_tag} BUY CE (Z={z_sc:+.2f}, Conv={conv_sc}/100, d={spot_chg:+.1f})", "AUTO")
                            return
                    sp = self._pick_credit_spread(symbol, chain, "BULL_PUT", float(self.state["cash"]), min_credit=18.0)
                    if sp:
                        self._open_spread_position_locked(symbol, sp, f"AGY_QUANT {fast_tag} BULL_PUT (Z={z_sc:+.2f}, Conv={conv_sc}/100)", "AUTO", smart=True)
                        return
                if (z_sc <= -z_trig or spot_chg <= -min_move or conv_sc >= 75 and conv["direction"] == "BEAR") and below_vwap and al != "STRONG_BULL" and not inst["bear_trap"]:
                    gk = self._evaluate_q3_gatekeeper_locked(symbol, chain, "BEAR", v2_score=conv_sc, z_score=z_sc)
                    if gk["blocked"]:
                        self._record_skip_locked(gk["reason"])
                        return
                    m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                    if not inst["high_iv"] and not last_auto_buy:
                        pick = self._pick_buy_strike_and_lots(symbol, chain, "PE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                        if pick:
                            strike, ltp, qty, lots = pick
                            self._open_buy_position_locked(symbol, strike, "PE", ltp, qty, lots, f"AGY_QUANT {fast_tag} BUY PE (Z={z_sc:+.2f}, Conv={conv_sc}/100, d={spot_chg:+.1f})", "AUTO")
                            return
                    sp = self._pick_credit_spread(symbol, chain, "BEAR_CALL", float(self.state["cash"]), min_credit=18.0)
                    if sp:
                        self._open_spread_position_locked(symbol, sp, f"AGY_QUANT {fast_tag} BEAR_CALL (Z={z_sc:+.2f}, Conv={conv_sc}/100)", "AUTO", smart=True)
                        return

            # Early GAMMA_COIL First-Line Entry (enter before full breakout when spring is coiled + VWAP + OI Bias + L3 >= 62)
            if not want_bull and not want_bear and not inst["high_iv"] and not last_auto_buy:
                coil_dir = "BULL" if above_vwap else ("BEAR" if below_vwap else "")
                if coil_dir:
                    gk_coil = self._evaluate_q3_gatekeeper_locked(symbol, chain, coil_dir, v2_score=conv_sc, z_score=z_sc)
                    q3_coil = gk_coil.get("q3") or {}
                    reg_coil = q3_coil.get("regime") or {}
                    oi_coil = q3_coil.get("oi") or {}
                    if (
                        not gk_coil["blocked"]
                        and str(reg_coil.get("regime") or "") == "GAMMA_COIL"
                        and int(reg_coil.get("coil_score") or 0) >= 65
                        and int(q3_coil.get("q3_score") or 0) >= 62
                        and str(oi_coil.get("oi_bias") or "") == coil_dir
                    ):
                        opt_c = "CE" if coil_dir == "BULL" else "PE"
                        if (coil_dir == "BULL" and al != "STRONG_BEAR" and not inst["bull_trap"]) or (
                            coil_dir == "BEAR" and al != "STRONG_BULL" and not inst["bear_trap"]
                        ):
                            pick = self._pick_buy_strike_and_lots(
                                symbol, chain, opt_c, float(self.state["cash"]), float(cfg["max_premium_per_trade"])
                            )
                            if pick:
                                strike, ltp, qty, lots = pick
                                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                                self._open_buy_position_locked(
                                    symbol,
                                    strike,
                                    opt_c,
                                    ltp,
                                    qty,
                                    lots,
                                    f"AGY_QUANT COIL FIRST-LINE BUY {opt_c} (Coil={reg_coil.get('coil_score')}, L3={q3_coil.get('q3_score')}, OI={coil_dir})",
                                    "AUTO",
                                )
                                return

            # True Sideways Equilibrium ONLY (max 2 Condors/day; skip early morning / Gap Days >= 0.70%)
            condors_today = sum(1 for t in trades_today if "CONDOR" in str(t.get("contract", "")))
            flies_today = sum(1 for t in trades_today if "FLY" in str(t.get("contract", "")))
            day_pct_now = abs(float((self.market_ticker.get(symbol) or {}).get("pct") or 0.0))
            condor_window_ok = bool(self.state.get("demo_mode")) or (datetime.now().strftime("%H:%M") >= "10:45" and day_pct_now < 0.70)
            if ((condors_today < 2 and condor_window_ok) or (max_e >= 20 and flies_today < 4)) and abs(z_sc) < 0.65 and abs(spot_chg) < min_move and vix_val <= 18.0 and (orl - brk_pts * 0.5) <= spot_now <= (orh + brk_pts * 0.5):
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                if (condors_today >= 2 or not condor_window_ok or (vix_val < 14.5 and abs(z_sc) <= 0.50)) and flies_today < 4:
                    fly = self._pick_iron_fly(symbol, chain, float(self.state["cash"]))
                    if fly:
                        self._open_iron_fly_position_locked(symbol, fly, f"AGY_QUANT IRON_FLY (Calm VIX {vix_val:.1f}, Z={z_sc:+.2f})", "AUTO")
                        return
                if condors_today < 2 and condor_window_ok:
                    ic = self._pick_iron_condor(symbol, chain, orh, orl, float(self.state["cash"]), min_credit=18.0)
                    if ic:
                        self._open_iron_condor_position_locked(symbol, ic, f"AGY_QUANT Wide IRON_CONDOR ({inst['iv_verdict']}, Z={z_sc:+.2f})", "AUTO")
                        return

            self.agent_phase = f"AGY_QUANT ({symbol}) | Z={z_sc:+.2f} | Conv {conv_sc}/100 ({conv['verdict']}) | {inst['oi_verdict']}"
            self._log_signal_locked(f"QUANT SCAN {symbol}: Z={z_sc:+.2f}, {inst['oi_verdict']}, {inst['cross_verdict']}, IV={inst['atm_iv_pct']}%")
            return

        # -1B. Dedicated Option-A Strategy Modes (IRON_FLY / DEBIT_SPREAD / CALENDAR / EVENT_STRADDLE)
        if strat == "IRON_FLY":
            if abs(spot_chg) <= min_move:
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                fly = self._pick_iron_fly(symbol, chain, float(self.state["cash"]))
                if fly:
                    self._open_iron_fly_position_locked(symbol, fly, f"Iron Fly Equilibrium (Spot {spot_now}, d={spot_chg:+.1f})", "AUTO")
                    return
                self._record_skip_locked("SKIP IRON_FLY: Wing credit or margin guard")
                return
            self.agent_phase = f"Scanning {symbol} [IRON_FLY] | Waiting for calm Spot (d={spot_chg:+.1f})"
            return

        if strat == "DEBIT_SPREAD":
            mtf = self.mtf_trends.get(symbol)
            al = mtf.get("alignment", "MIXED_SIDEWAYS") if mtf else "MIXED_SIDEWAYS"
            if above_vwap and spot_chg >= min_move and al != "STRONG_BEAR":
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                ds = self._pick_debit_spread(symbol, chain, "BULL_CALL", float(self.state["cash"]))
                if ds:
                    self._open_debit_spread_position_locked(symbol, ds, f"Bull Call Debit (Spot>{vwap:.0f}, MTF={al})", "AUTO")
                    return
            if below_vwap and spot_chg <= -min_move and al != "STRONG_BULL":
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                ds = self._pick_debit_spread(symbol, chain, "BEAR_PUT", float(self.state["cash"]))
                if ds:
                    self._open_debit_spread_position_locked(symbol, ds, f"Bear Put Debit (Spot<{vwap:.0f}, MTF={al})", "AUTO")
                    return
            self.agent_phase = f"Scanning {symbol} [DEBIT_SPREAD] | Spot {spot_now} vs VWAP {vwap:.0f} | MTF={al}"
            return

        if strat == "CALENDAR":
            far_chain = self.next_expiry_chains.get(symbol)
            if abs(spot_chg) < min_move and far_chain:
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                opt_t = "PE" if spot_now >= vwap else "CE"
                cal = self._pick_calendar_spread(symbol, chain, far_chain, opt_t, float(self.state["cash"]))
                if cal:
                    self._open_calendar_position_locked(symbol, cal, f"Calendar Carry {opt_t} (Next Exp {cal['far_expiry']})", "AUTO")
                    return
            self.agent_phase = f"Scanning {symbol} [CALENDAR] | Far Exp Loaded: {bool(far_chain)}"
            return

        if strat == "EVENT_STRADDLE":
            if abs(spot_chg) >= (min_move * 1.4):
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                st = self._pick_long_straddle(symbol, chain, float(self.state["cash"]))
                if st:
                    self._open_long_straddle_position_locked(symbol, st, f"Event Volatility Expansion (d={spot_chg:+.1f})", "AUTO")
                    return
            self.agent_phase = f"Scanning {symbol} [EVENT_STRADDLE] | Waiting for Breakout (|d|={abs(spot_chg):.1f})"
            return

        # -1. SAFE_75K: Balanced Hybrid (Momentum Buying + Hedged Spreads + Max 2 Wide Condors, 6 entries/day, 3% daily lock)
        if strat == "SAFE_75K":
            max_e = int(cfg.get("safe_75k_max_entries", 6))
            if len(auto_entries) >= max_e:
                self._record_skip_locked(f"SAFE 75K COMPLETE: Max {max_e} high-quality entries reached today")
                return
            auto_closed = [t for t in trades_today if t.get("mode") == "AUTO"]
            if len(auto_closed) >= 3 and all(float(t.get("pnl", 0)) < 0 for t in auto_closed[:3]):
                self._record_skip_locked("SAFE 75K GUARD: Paused after 3 consecutive losses to protect Rs.75k capital")
                return
            if not self.state.get("demo_mode") and datetime.now().strftime("%H:%M") < "09:30":
                self.agent_phase = "SAFE 75K Shield: Capturing 09:15-09:30 Opening Range (ORH/ORL)"
                return

            orb = self.opening_ranges[symbol]
            orh = float(orb.get("orh") or spot_now + (35.0 if symbol == "NIFTY" else 100.0))
            orl = float(orb.get("orl") or spot_now - (35.0 if symbol == "NIFTY" else 100.0))
            brk_pts = 18.0 if symbol == "NIFTY" else 55.0
            vwap_buf = 10.0 if symbol == "NIFTY" else 30.0
            z_sc = self._compute_spot_zscore_locked(symbol, spot_now, vwap)
            inst = self._evaluate_institutional_secrets_locked(symbol, chain)
            last_auto_buy = any("CE" in str(t.get("contract", "")) or "PE" in str(t.get("contract", "")) for t in auto_closed[:1] if "SPREAD" not in str(t.get("contract", "")))
            condors_today = sum(1 for t in trades_today if "CONDOR" in str(t.get("contract", "")))

            if spot_now > (orh + brk_pts) and spot_now >= (vwap + vwap_buf):
                mtf = self.mtf_trends.get(symbol)
                if mtf and mtf.get("alignment") == "STRONG_BEAR":
                    self._record_skip_locked(f"SKIP SAFE_75K BULL: 5m+15m MTF Trend Filter BEARISH ({mtf['tf5m']['bias']}/{mtf['tf15m']['bias']})")
                    return
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                if not inst["high_iv"] and not last_auto_buy:
                    pick = self._pick_buy_strike_and_lots(symbol, chain, "CE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                    if pick:
                        strike, ltp, qty, _ = pick
                        self._open_buy_position_locked(symbol, strike, "CE", ltp, self.lot_sizes[symbol], 1, f"SAFE 75K Momentum BUY CE (Spot>{orh:.0f}, VWAP {vwap:.0f})", "AUTO")
                        return
                sp = self._pick_credit_spread(symbol, chain, "BULL_PUT", float(self.state["cash"]), min_credit=18.0)
                if sp:
                    self._open_spread_position_locked(
                        symbol, sp, f"SAFE 75K Bull Put (Breakout > ORH {orh:.0f}, VWAP {vwap:.0f})", "AUTO", smart=True
                    )
                    return
                self._record_skip_locked("SKIP SAFE_75K BULL_PUT: Credit < 18 or cash buffer preserved")
                return

            if spot_now < (orl - brk_pts) and spot_now <= (vwap - vwap_buf):
                mtf = self.mtf_trends.get(symbol)
                if mtf and mtf.get("alignment") == "STRONG_BULL":
                    self._record_skip_locked(f"SKIP SAFE_75K BEAR: 5m+15m MTF Trend Filter BULLISH ({mtf['tf5m']['bias']}/{mtf['tf15m']['bias']})")
                    return
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                if not inst["high_iv"] and not last_auto_buy:
                    pick = self._pick_buy_strike_and_lots(symbol, chain, "PE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                    if pick:
                        strike, ltp, qty, _ = pick
                        self._open_buy_position_locked(symbol, strike, "PE", ltp, self.lot_sizes[symbol], 1, f"SAFE 75K Momentum BUY PE (Spot<{orl:.0f}, VWAP {vwap:.0f})", "AUTO")
                        return
                sp = self._pick_credit_spread(symbol, chain, "BEAR_CALL", float(self.state["cash"]), min_credit=18.0)
                if sp:
                    self._open_spread_position_locked(
                        symbol, sp, f"SAFE 75K Bear Call (Breakdown < ORL {orl:.0f}, VWAP {vwap:.0f})", "AUTO", smart=True
                    )
                    return
                self._record_skip_locked("SKIP SAFE_75K BEAR_CALL: Credit < 18 or cash buffer preserved")
                return

            # Intraday VWAP Impulse -> Buy Option or Smart Credit Spread (even before ORH/ORL break!)
            if (z_sc >= 0.65 or spot_chg >= min_move) and above_vwap and not inst["bull_trap"]:
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                if not inst["high_iv"]:
                    pick = self._pick_buy_strike_and_lots(symbol, chain, "CE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                    if pick:
                        strike, ltp, qty, _ = pick
                        self._open_buy_position_locked(symbol, strike, "CE", ltp, self.lot_sizes[symbol], 1, f"SAFE 75K Trend BUY CE (Spot>VWAP {vwap:.0f}, d={spot_chg:+.1f})", "AUTO")
                        return
                sp = self._pick_credit_spread(symbol, chain, "BULL_PUT", float(self.state["cash"]), min_credit=18.0)
                if sp:
                    self._open_spread_position_locked(symbol, sp, f"SAFE 75K Trend Bull Put (Z={z_sc:+.2f})", "AUTO", smart=True)
                    return
            if (z_sc <= -0.65 or spot_chg <= -min_move) and below_vwap and not inst["bear_trap"]:
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                if not inst["high_iv"]:
                    pick = self._pick_buy_strike_and_lots(symbol, chain, "PE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                    if pick:
                        strike, ltp, qty, _ = pick
                        self._open_buy_position_locked(symbol, strike, "PE", ltp, self.lot_sizes[symbol], 1, f"SAFE 75K Trend BUY PE (Spot<VWAP {vwap:.0f}, d={spot_chg:+.1f})", "AUTO")
                        return
                sp = self._pick_credit_spread(symbol, chain, "BEAR_CALL", float(self.state["cash"]), min_credit=18.0)
                if sp:
                    self._open_spread_position_locked(symbol, sp, f"SAFE 75K Trend Bear Call (Z={z_sc:+.2f})", "AUTO", smart=True)
                    return

            if condors_today < 2 and abs(z_sc) < 0.65 and abs(spot_chg) < min_move and (orl - brk_pts * 0.5) <= spot_now <= (orh + brk_pts * 0.5):
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                ic = self._pick_iron_condor(symbol, chain, orh, orl, float(self.state["cash"]), min_credit=18.0)
                if ic:
                    self._open_iron_condor_position_locked(
                        symbol, ic, f"SAFE 75K Sideways Condor (ORL {orl:.0f} - ORH {orh:.0f})", "AUTO"
                    )
                    return
                self._record_skip_locked("SKIP SAFE_75K CONDOR: Wing credit/margin guard")
                return

            self.agent_phase = f"Scanning {symbol} [SAFE_75K] | Spot {spot_now} | ORL {orl:.0f}-ORH {orh:.0f} | VWAP {vwap:.0f}"
            self._log_signal_locked(f"SCAN {symbol} [SAFE_75K]: Spot {spot_now}, ORH {orh:.0f}/ORL {orl:.0f}, PCR {pcr}")
            return

        # 0. SMART_SPREAD: Low-Risk High-Profit Asymmetric Option Selling (30% SL vs 70% T2 + Opening Shield + PCR Trend + VWAP)
        if strat == "SMART_SPREAD":
            if not self.state.get("demo_mode") and datetime.now().strftime("%H:%M") < "09:22":
                self.agent_phase = "Opening Shield: Waiting until 09:22 IST for clean VWAP & PCR"
                return
            vwap_buf = 3.0 if symbol == "NIFTY" else 10.0
            min_cred = float(cfg.get("smart_min_credit", 20.0))
            direction = ""
            if spot_now >= (vwap + vwap_buf) and ((pcr >= 0.80 and pcr_chg >= 0.0) or pcr >= 1.05) and (oi_res - spot_now) >= min_room:
                direction = "BULL_PUT"
            elif spot_now <= (vwap - vwap_buf) and 0 < pcr <= 0.90 and pcr_chg <= 0.02 and (spot_now - oi_sup) >= min_room:
                direction = "BEAR_CALL"

            if direction:
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                sp = self._pick_credit_spread(symbol, chain, direction, float(self.state["cash"]), min_credit=min_cred)
                if sp:
                    self._open_spread_position_locked(
                        symbol,
                        sp,
                        f"Smart {direction} (VWAP {vwap}, PCR {pcr} chg {pcr_chg:+.2f})",
                        "AUTO",
                        smart=True,
                    )
                    return
                self._record_skip_locked(f"SKIP {direction}: Spread credit < Rs.{min_cred:.0f} or margin insufficient")
                return

            vwap_pos = "ABOVE" if spot_now >= vwap else "BELOW"
            self.agent_phase = f"Scanning {symbol} [SMART_SPREAD] | Spot {spot_now} ({vwap_pos} VWAP {vwap}) | PCR {pcr} ({pcr_chg:+.2f})"
            self._log_signal_locked(f"SCAN {symbol} [SMART_SPREAD]: Spot {spot_now} ({vwap_pos} VWAP {vwap}), PCR {pcr} ({pcr_chg:+.2f})")
            return

        # 1. Option Buying on clean OI + Trend + VWAP confirmation
        if strat in ("HYBRID", "BUYING"):
            if above_vwap and spot_chg >= min_move and pcr >= 1.02 and (oi_res - spot_now) >= min_room:
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                pick = self._pick_buy_strike_and_lots(symbol, chain, "CE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                if pick:
                    strike, ltp, qty, lots = pick
                    self._open_buy_position_locked(symbol, strike, "CE", ltp, qty, lots, f"OI+Trend+VWAP Bull (Spot +{spot_chg} > VWAP {vwap}, PCR {pcr})", "AUTO")
                else:
                    self._record_skip_locked("SKIP CE: No strike fits within available cash/premium cap")
                return

            if below_vwap and spot_chg <= -min_move and 0 < pcr <= 0.88 and (spot_now - oi_sup) >= min_room:
                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                pick = self._pick_buy_strike_and_lots(symbol, chain, "PE", float(self.state["cash"]), float(cfg["max_premium_per_trade"]))
                if pick:
                    strike, ltp, qty, lots = pick
                    self._open_buy_position_locked(symbol, strike, "PE", ltp, qty, lots, f"OI+Trend+VWAP Bear (Spot {spot_chg} < VWAP {vwap}, PCR {pcr})", "AUTO")
                else:
                    self._record_skip_locked("SKIP PE: No strike fits within available cash/premium cap")
                return

        # 2. Hedged Credit Spread inside Rs.30k when range-bound / sideways (confirmed with VWAP)
        if strat in ("SPREAD", "HYBRID") and len(hist) >= 6:
            is_sideways = abs(spot_chg) < min_move
            if is_sideways or strat == "SPREAD":
                direction = "BULL_PUT" if (spot_now >= vwap and pcr >= 1.05) else ("BEAR_CALL" if (spot_now <= vwap and 0 < pcr <= 0.85) else "")
                if direction:
                    m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                    sp = self._pick_credit_spread(symbol, chain, direction, float(self.state["cash"]))
                    if sp:
                        self._open_spread_position_locked(symbol, sp, f"{direction} VWAP Spread (VWAP {vwap}, PCR {pcr})", "AUTO")
                        return
                    self._record_skip_locked(f"SKIP {direction}: Spread margin/credit filter did not pass")
                    return

        vwap_pos = "ABOVE" if spot_now >= vwap else "BELOW"
        self.agent_phase = f"Scanning {symbol} [{strat}] | Spot {spot_now} ({vwap_pos} VWAP {vwap}) | d={spot_chg:+.1f} | PCR {pcr}"
        self._log_signal_locked(f"SCAN {symbol} [{strat}]: Spot {spot_now} ({vwap_pos} VWAP {vwap}, d={spot_chg:+.1f}), PCR {pcr}")

    def _evaluate_f1_team_locked(self, primary_sym: str) -> None:
        """3-Agent F1 Team: Car #1 SELL_DRIVER (75k) + Car #2 BUY_DRIVER (25k) + Agent #3 F1_RACE_ENGINEER."""
        cfg = self.state["config"]
        m = self.state.setdefault("metrics", {})
        daily_pnl, day_floor = self._update_day_ratchet_locked()
        goal = float(cfg.get("daily_profit_goal", 7500.0))
        goal_unlim = goal <= 0.0
        max_loss = float(cfg.get("max_daily_loss", 15000.0))
        p1 = self.state.get("open_position")
        p2 = self.state.get("open_position_2")
        u1 = float(p1.get("unrealized_pnl", 0.0)) if p1 else 0.0
        u2 = float(p2.get("unrealized_pnl", 0.0)) if p2 else 0.0
        comb_unrel = round(u1 + u2, 2)
        comb_day = round(daily_pnl + comb_unrel, 2)
        remaining = 0.0 if goal_unlim else round(max(0.0, goal - daily_pnl), 2)

        def _box_both(reason: str) -> None:
            for sk in ("open_position", "open_position_2"):
                op = self.state.get(sk)
                if op:
                    self._close_position_locked(exit_ltp=float(op.get("current_ltp") or op["entry_ltp"]), reason=reason, slot_key=sk)

        # Agent #3 (F1 Race Engineer): Combined Goal (skipped when goal <= 0 = UNLIMITED), Master SL, and Day Ratchet Enforcement
        if (not goal_unlim) and (daily_pnl >= goal or (remaining > 0.0 and comb_unrel >= remaining + (120.0 if (p1 and p2) else 90.0))):
            _box_both("GOAL_SNIPER_EXIT")
            self.f1_telemetry = {
                "enabled": True,
                "pace_mode": "CHECKERED_FLAG_GOAL",
                "radio_call": f"🏆 GOAL Rs.{goal:,.0f} REACHED! Both Cars Boxed (+Rs.{self._daily_realized_pnl_locked():,.0f})",
                "car1_status": "BOXED",
                "car2_status": "BOXED",
                "combined_unrel": 0.0,
                "car1_unrel": 0.0,
                "car2_unrel": 0.0,
            }
            self.agent_phase = self.f1_telemetry["radio_call"]
            return

        no_loss_lock_m = bool(cfg.get("disable_daily_loss_lock", False) or max_loss <= 0.0)
        if (not no_loss_lock_m) and (daily_pnl <= -max_loss or comb_day <= -max_loss):
            _box_both("MASTER_RISK_LOCK")
            self.f1_telemetry = {
                "enabled": True,
                "pace_mode": "RED_FLAG_RISK",
                "radio_call": f"🛑 RED FLAG: Master Risk -Rs.{max_loss:,.0f} Hit (Day Rs.{self._daily_realized_pnl_locked():+,.0f})",
                "car1_status": "RED_FLAG",
                "car2_status": "RED_FLAG",
                "combined_unrel": 0.0,
                "car1_unrel": 0.0,
                "car2_unrel": 0.0,
            }
            self._record_skip_locked(self.f1_telemetry["radio_call"])
            return

        if day_floor > 0.0 and ((daily_pnl <= day_floor) or (comb_day <= day_floor - 100.0 and daily_pnl > day_floor)):
            if comb_day <= day_floor - 100.0:
                _box_both("DAY_RATCHET_LOCK")
            self.f1_telemetry = {
                "enabled": True,
                "pace_mode": "GREEN_FLOOR_LOCKED",
                "radio_call": f"🛡️ GREEN DAY LOCKED: Floor +Rs.{day_floor:,.0f} Protected",
                "car1_status": "LOCKED",
                "car2_status": "LOCKED",
                "combined_unrel": comb_unrel,
                "car1_unrel": u1,
                "car2_unrel": u2,
            }
            self._record_skip_locked(self.f1_telemetry["radio_call"])
            return

        if not self.state.get("auto_trade_enabled"):
            self.f1_telemetry.update({"enabled": True, "pace_mode": "PIT_PAUSED", "radio_call": "Pit-Wall Paused (Agent OFF)", "combined_unrel": comb_unrel, "car1_unrel": u1, "car2_unrel": u2})
            self.agent_phase = "Paused (Auto Engine OFF - Monitoring Feed Only)"
            return
        end_win = "15:23" if str(cfg.get("square_off_hhmm", "15:24")) >= "15:25" else "15:10"
        start_lbl = str(cfg.get("gamma_start_hhmmss", "09:16:30"))
        if not self.state.get("demo_mode") and not self.is_live_market_open(end_hhmm=end_win):
            self.f1_telemetry.update({"enabled": True, "pace_mode": "GRID_WAIT", "radio_call": f"Pre-Market Grid (Entries start {start_lbl} IST)", "combined_unrel": comb_unrel, "car1_unrel": u1, "car2_unrel": u2})
            self.agent_phase = f"Market Closed / Pre-Market Wait (Auto-entries start {start_lbl} IST)"
            return

        trades_today = self._trades_today_locked()
        auto_entries = {t["id"].split("-T1")[0] for t in trades_today if t.get("mode") == "AUTO"}
        max_e = int(cfg.get("max_auto_trades_per_day", 25))
        if len(auto_entries) >= max_e:
            self.f1_telemetry.update({"enabled": True, "pace_mode": "MAX_LAPS", "radio_call": f"Max Entries ({len(auto_entries)}/{max_e}) reached", "combined_unrel": comb_unrel, "car1_unrel": u1, "car2_unrel": u2})
            self._record_skip_locked(f"AGY_QUANT COMPLETE: Max {max_e} entries reached today")
            return

        now_ts = time.time()
        car1_on = bool(cfg.get("car1_sell_enabled", True))
        no_brakes = bool(cfg.get("gamma_no_brakes", False) and (not car1_on))
        sensex_only = bool(cfg.get("gamma_sensex_only", False) and (not car1_on))
        pure_gamma_only = bool(cfg.get("gamma_blast_enabled", True) and cfg.get("gamma_nifty_only", False) and (not car1_on))
        scan_syms = ["SENSEX"] if sensex_only else (["NIFTY"] if pure_gamma_only else [primary_sym, "SENSEX" if primary_sym == "NIFTY" else "NIFTY"])
        avail_cash = float(self.state["cash"])
        sell_cap = float(cfg.get("selling_pool_inr", 75000.0))
        if car1_on and sell_cap <= 0.0:
            sell_cap = avail_cash
        gamma_cap = float(cfg.get("gamma_pool_inr", 50000.0 if (pure_gamma_only or no_brakes) else 25000.0))

        # Rank both NIFTY & SENSEX setups + compute F1 Racecraft Traffic/IQ per index
        cand_list: List[Tuple[int, str, dict, float, float, dict, dict, dict, dict]] = []
        for s in scan_syms:
            ch_s = self.latest_chains.get(s)
            if not ch_s or not ch_s.get("strikes") or len(self.spot_histories[s]) < 4:
                continue
            if not no_brakes:
                gs = self._evaluate_gap_expiry_shield_locked(s)
                if gs["blocked"]:
                    continue
            sp = float(ch_s.get("spotLtp") or 0.0)
            vw = float(self.vwap_acc[s]["val"] or sp)
            z = self._compute_spot_zscore_locked(s, sp, vw)
            inst = self._evaluate_institutional_secrets_locked(s, ch_s)
            conv = self._compute_quant_conviction_locked(s, ch_s, sp, vw, z, inst)
            iq = self._evaluate_f1_driver_iq_locked(s, ch_s, sp, vw, z, inst, conv)
            cand_list.append((int(conv["score"]), s, ch_s, sp, vw, {"z": z}, inst, conv, iq))
        cand_list.sort(key=lambda x: x[0], reverse=True)

        # Smart F1 Driver Pacing (Bypassed completely in Clean Gamma No-Brakes mode!)
        loss_streak = self._recent_loss_streak_locked()
        top_iq = cand_list[0][8] if cand_list else {"traffic": "CHOP_ZONE", "chop_zone": True, "cvd_note": "CVD_WAIT"}
        top_traffic = str(top_iq.get("traffic", "OPEN_TRACK"))
        last_any_exit = max(
            float(getattr(self, "last_exit_ts", 0.0) or 0.0),
            float(getattr(self, "last_exit_ts_2", 0.0) or 0.0),
            float(getattr(self, "last_gamma_exit_ts", 0.0) or 0.0),
        )
        pit_reset_active = (not no_brakes) and (not self.state.get("demo_mode")) and loss_streak >= 3 and last_any_exit > 0.0 and (now_ts - last_any_exit) < 300.0
        allow_mini_flag = True
        if pit_reset_active:
            rem_pit = int(max(1, 300.0 - (now_ts - last_any_exit)))
            pace_mode = "PIT_STOP_RESET"
            buy_conv_req, sell_conv_req, allow_mini_flag = 95, 80, False
            self.f1_telemetry = {
                "enabled": True,
                "pace_mode": pace_mode,
                "radio_call": f"🔧 PIT RESET ({loss_streak} losses): Cooling {rem_pit}s before next entry",
                "car1_status": "PIT_RESET",
                "car2_status": "PIT_RESET",
                "combined_unrel": comb_unrel,
                "car1_unrel": u1,
                "car2_unrel": u2,
                "driver_iq": {"traffic": top_traffic, "loss_streak": loss_streak, "allow_mini_flag": False, "cvd_note": top_iq.get("cvd_note", "")},
            }
            self.agent_phase = self.f1_telemetry["radio_call"]
            return
        if no_brakes:
            pace_mode = "CLEAN_GAMMA"
            buy_conv_req, sell_conv_req, allow_mini_flag = 0, 99, True
        elif loss_streak >= 2 or (cand_list and top_traffic == "CHOP_ZONE"):
            pace_mode = "YELLOW_FLAG_PATIENCE"
            buy_conv_req, sell_conv_req, allow_mini_flag = 82, 62, False
        elif cand_list and top_traffic in ("TRAFFIC_WALL", "CLIMAX_OVEREXTENDED"):
            pace_mode = "TRAFFIC_STALK"
            buy_conv_req, sell_conv_req, allow_mini_flag = 80, 60, False
        elif (not goal_unlim) and remaining <= goal * 0.20:
            pace_mode = "FINISH_SNIPER"
            buy_conv_req, sell_conv_req = 80, 58
        elif (not goal_unlim) and remaining <= goal * 0.60:
            pace_mode = "PRECISION_CRUISE"
            buy_conv_req, sell_conv_req = 74, 52
        else:
            pace_mode = "PUSH_FULL"
            buy_conv_req, sell_conv_req = 68, 48

        # Car #1: SELL_DRIVER (Slot 1: open_position — respects user Car #1 ON/OFF toggle, 180s post-MANUAL_EXIT cooldown & Expiry Iron Fly guard!)
        last_r1 = str(getattr(self, "last_exit_reason", "") or "")
        if last_r1 == "MANUAL_EXIT":
            sell_cool = 180.0
        elif last_r1 in ("STALL_PROFIT_HARVEST", "TRAILING_PROFIT_LOCK", "TARGET_2_HIT", "VWAP_FLIP_EXIT"):
            sell_cool = 5.0
        elif loss_streak >= 2:
            sell_cool = 45.0
        else:
            sell_cool = 15.0
        if self.state.get("demo_mode"):
            sell_cool = min(sell_cool, float(cfg.get("demo_cooldown_sec", 10)))
        if car1_on and self.state.get("open_position") is None and (not self.last_exit_ts or (now_ts - self.last_exit_ts) >= sell_cool):
            sell_avail = min(avail_cash, sell_cap)
            for conv_sc, s, ch_s, sp, vw, zp, inst, conv, iq in cand_list:
                z = zp["z"]
                mtf = self.mtf_trends.get(s)
                al = mtf.get("alignment", "MIXED_SIDEWAYS") if mtf else "MIXED_SIDEWAYS"
                is_exp_s = bool(self._evaluate_gap_expiry_shield_locked(s).get("is_expiry"))
                # Trend-aligned Credit Sell (Bull Put / Bear Call) with OI Wall Brake
                if sp > vw and conv_sc >= sell_conv_req and al != "STRONG_BEAR" and not inst["bull_trap"] and not iq["wall_block_bull"]:
                    pick_sp = self._pick_credit_spread(s, ch_s, "BULL_PUT", sell_avail, min_credit=16.0)
                    if pick_sp:
                        m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                        self._open_spread_position_locked(s, pick_sp, f"F1 SELL BULL_PUT ({s} Z={z:+.2f}, Conv={conv_sc}, {pace_mode})", "AUTO", smart=True)
                        self.state["open_position"]["driver"] = "SELL_DRIVER"
                        avail_cash = float(self.state["cash"])
                        break
                elif sp < vw and conv_sc >= sell_conv_req and al != "STRONG_BULL" and not inst["bear_trap"] and not iq["wall_block_bear"]:
                    pick_sp = self._pick_credit_spread(s, ch_s, "BEAR_CALL", sell_avail, min_credit=16.0)
                    if pick_sp:
                        m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                        self._open_spread_position_locked(s, pick_sp, f"F1 SELL BEAR_CALL ({s} Z={z:+.2f}, Conv={conv_sc}, {pace_mode})", "AUTO", smart=True)
                        self.state["open_position"]["driver"] = "SELL_DRIVER"
                        avail_cash = float(self.state["cash"])
                        break
                elif (self.state.get("demo_mode") or (datetime.now().strftime("%H:%M") >= "09:45" and not is_exp_s)) and abs(z) < 0.55 and len([t for t in trades_today if "FLY" in str(t.get("contract", ""))]) < 4:
                    fly = self._pick_iron_fly(s, ch_s, sell_avail)
                    if fly:
                        m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                        self._open_iron_fly_position_locked(s, fly, f"F1 SELL IRON_FLY ({s} Z={z:+.2f})", "AUTO")
                        self.state["open_position"]["driver"] = "SELL_DRIVER"
                        avail_cash = float(self.state["cash"])
                        break

        # Car #2: BUY_DRIVER (Slot 2: open_position_2 — in Clean Gamma mode strictly 60s cooldown, zero manual/tilt lock!)
        last_r2 = str(getattr(self, "last_exit_reason_2", "") or "")
        if self.state.get("demo_mode"):
            buy_cool = 5.0
        elif no_brakes:
            buy_cool = float(cfg.get("gamma_cooldown_sec", 60.0))
        elif loss_streak >= 2:
            buy_cool = 180.0
        elif "SL" in last_r2 or "FLIP" in last_r2:
            buy_cool = 120.0
        else:
            buy_cool = max(45.0, float(cfg.get("post_win_cooldown_sec", 60.0)))
        if self.state.get("open_position_2") is None and (not self.last_exit_ts_2 or (now_ts - self.last_exit_ts_2) >= buy_cool):
            buy_avail = min(self._effective_live_cash_locked(), gamma_cap)
            entered_car2 = False
            # Pass 1: Gamma Blast Rocket across SENSEX ONLY / NIFTY ONLY / BOTH
            if cfg.get("gamma_blast_enabled", True) and buy_avail >= 100.0:
                for conv_sc, s, ch_s, sp, vw, _, _, _, iq in cand_list:
                    h_s = list(self.spot_histories[s])
                    sp_prev = float(h_s[-4]["spot"])
                    if self._try_gamma_blast_signal_locked(
                        s, ch_s, h_s, sp, sp_prev, sp > vw, sp < vw, vw, cfg, m,
                        standalone=False, slot_key="open_position_2",
                        allow_mini_flag=allow_mini_flag, iq_ctx=iq, quant_score=int(conv_sc),
                    ):
                        entered_car2 = True
                        break
            # Pass 2: Quantum Option Buy (when quant_buy_enabled=True in Buying-Only mode!) — zero selling, exact Gamma T1/T2/SL18% exits!
            if (not entered_car2) and no_brakes and cfg.get("quant_buy_enabled", False) and buy_avail >= 100.0:
                now_hhmmss_q = datetime.now().strftime("%H:%M:%S")
                min_start_q = str(cfg.get("gamma_start_hhmmss", "09:16:30"))
                if len(min_start_q) == 5:
                    min_start_q += ":00"
                q_demo = bool(self.state.get("demo_mode"))
                g_trades_q = [
                    t for t in trades_today
                    if str(t.get("mode", "")).upper() == "AUTO"
                    and (str(t.get("kind", "")).upper() == "GAMMA_BLAST" or "GAMMA" in str(t.get("reason", "")).upper() or "QUANTUM" in str(t.get("reason", "")).upper())
                ]
                q_shots = len({str(t.get("id", "")).split("-T1")[0] for t in g_trades_q if str(t.get("id", ""))}) or len(g_trades_q)
                q_pnl = sum(float(t.get("pnl", 0.0)) for t in g_trades_q)
                q_max_e = max(1, int(cfg.get("gamma_max_shots_day", 25)))
                no_loss_lock_q = bool(cfg.get("disable_daily_loss_lock", False))
                cfg_ml_q = float(cfg.get("max_daily_loss", 50000.0))
                q_loss_cap = 0.0 if (no_loss_lock_q or cfg_ml_q <= 0.0) else min(cfg_ml_q, gamma_cap)
                q_loss_ok = True if q_loss_cap <= 0.0 else (q_pnl > -q_loss_cap)
                last_g_ts_q = float(getattr(self, "last_gamma_exit_ts", 0.0) or 0.0)
                q_cd_ok = (last_g_ts_q <= 0.0) or ((now_ts - last_g_ts_q) >= buy_cool)
                if (q_demo or now_hhmmss_q >= min_start_q) and q_shots < q_max_e and q_loss_ok and q_cd_ok:
                    live_cash_q = self._effective_live_cash_locked()
                    q_bgt = min(live_cash_q, float(cfg.get("gamma_budget_inr", gamma_cap)))
                    for conv_sc, s, ch_s, sp, vw, zp, inst, conv, iq in cand_list:
                        if conv_sc < 70:
                            continue
                        z_val_q = float(zp["z"])
                        # Anti-Chase Guard: cap |Z| <= 1.40 only when VIX>14 Safeguard is ON; below VIX 14 allow trending |Z| >= 0.45
                        vix14_on_q = bool(cfg.get("vix14_safeguard_enabled", False))
                        if abs(z_val_q) < 0.45 or (vix14_on_q and abs(z_val_q) > 1.40):
                            continue
                        want_q_ce = sp > vw and conv.get("direction") == "BULL"
                        want_q_pe = sp < vw and conv.get("direction") == "BEAR"
                        if not (want_q_ce or want_q_pe):
                            continue
                        ot_q = "CE" if want_q_ce else "PE"
                        pick_q = self._pick_gamma_blast_strike(s, ch_s, ot_q, live_cash_q, budget=q_bgt, z_score=z_val_q, quant_score=int(conv_sc))
                        if pick_q:
                            st_q, ltp_q, qty_q, lots_q = pick_q
                            st_step_q = SYMBOL_SPECS[s]["strike_step"]
                            st_tag_q = "OTM" if (abs(st_q - sp) / max(1.0, st_step_q) > 1.25) else "ATM/±1"
                            oi_kq = "callOiChg" if ot_q == "CE" else "putOiChg"
                            st_row_q = next((r for r in (ch_s.get("strikes") or []) if int(r.get("strike") or 0) == int(st_q)), {})
                            fuel_tag_q = " [OI-FUEL]" if int(st_row_q.get(oi_kq) or 0) < 0 else ""
                            m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                            self.last_gamma_status = f"ACTIVE {s} {st_q} {ot_q} [QUANT {conv_sc} {st_tag_q}]{fuel_tag_q}"
                            self._open_gamma_blast_position_locked(
                                s, st_q, ot_q, ltp_q, qty_q, lots_q,
                                f"QUANTUM BUY {ot_q} [{st_tag_q}]{fuel_tag_q} (Q={conv_sc}/100, Z={z_val_q:+.2f}, Spot {sp:.0f} vs VWAP {vw:.0f})",
                                "AUTO", slot_key="open_position_2",
                            )
                            entered_car2 = True
                            break
            # Pass 2B: Legacy F1 Buy/Debit (disabled in Pure/Clean Gamma & Quant+Gamma Buying-Only mode!)
            pure_gamma_car2 = bool(cfg.get("gamma_blast_enabled", True) and (cfg.get("gamma_nifty_only", False) or no_brakes))
            if (not entered_car2) and (not pure_gamma_car2) and buy_avail >= 1200.0:
                for conv_sc, s, ch_s, sp, vw, zp, inst, conv, iq in cand_list:
                    if conv_sc < buy_conv_req:
                        continue
                    eff_req = buy_conv_req + (8 if (iq.get("cvd_warn_bull") or iq.get("cvd_warn_bear")) else 0)
                    if conv_sc < eff_req:
                        continue
                    mtf = self.mtf_trends.get(s)
                    al = mtf.get("alignment", "MIXED_SIDEWAYS") if mtf else "MIXED_SIDEWAYS"
                    want_ce = sp > vw and al != "STRONG_BEAR" and not inst["bull_trap"] and not iq["wall_block_bull"] and not iq["climax_bull"] and conv["direction"] == "BULL"
                    want_pe = sp < vw and al != "STRONG_BULL" and not inst["bear_trap"] and not iq["wall_block_bear"] and not iq["climax_bear"] and conv["direction"] == "BEAR"
                    if want_ce or want_pe:
                        ot = "CE" if want_ce else "PE"
                        ds_dir = "BULL_CALL" if want_ce else "BEAR_PUT"
                        pick = self._pick_buy_strike_and_lots(s, ch_s, ot, buy_avail, min(buy_avail, float(cfg.get("gamma_budget_inr", 20000.0)) * 2.0))
                        if pick:
                            strike, ltp, qty, _ = pick
                            lot_q = self.lot_sizes[s]
                            if (ltp * lot_q) <= buy_avail:
                                m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                                self._open_buy_position_locked(s, strike, ot, ltp, lot_q, 1, f"F1 BUY {ot} ({s} Conv={conv_sc}/100, {pace_mode}, {iq['traffic']})", "AUTO", slot_key="open_position_2", driver="BUY_DRIVER")
                                entered_car2 = True
                                break
                        ds = self._pick_debit_spread(s, ch_s, ds_dir, buy_avail)
                        if ds and float(ds["net_debit"]) >= 32.0:
                            m["signals_detected"] = int(m.get("signals_detected", 0)) + 1
                            self._open_debit_spread_position_locked(s, ds, f"F1 BUY {ds_dir} ({s} Conv={conv_sc}/100, {pace_mode})", "AUTO", slot_key="open_position_2", driver="BUY_DRIVER")
                            break

        p1 = self.state.get("open_position")
        p2 = self.state.get("open_position_2")
        u1 = float(p1.get("unrealized_pnl", 0.0)) if p1 else 0.0
        u2 = float(p2.get("unrealized_pnl", 0.0)) if p2 else 0.0
        pure_gamma_car2_lbl = bool(cfg.get("gamma_blast_enabled", True) and cfg.get("gamma_nifty_only", False))
        g_stat = str(getattr(self, "last_gamma_status", "SCANNING") or "SCANNING")
        c1_st = (
            f"{p1['contract']} ({u1:+.0f})" if p1
            else ("OFFLINE (USER OFF)" if not car1_on else f"SCAN SELL (Conv>={sell_conv_req})")
        )
        c2_st = f"{p2['contract']} ({u2:+.0f})" if p2 else (f"PURE GAMMA: {g_stat}" if pure_gamma_car2_lbl else f"SCAN BUY/GAMMA (Conv>={buy_conv_req})")
        top_conv = cand_list[0][0] if cand_list else 0
        top_sym = cand_list[0][1] if cand_list else primary_sym
        goal_lbl = "Goal UNLIMITED" if goal_unlim else f"Left Rs.{remaining:,.0f}"
        radio = f"🎧 {pace_mode} [{top_traffic}] | Car1={'ON' if car1_on else 'OFF'} | {goal_lbl} (Floor +Rs.{day_floor:,.0f} | LossStrk {loss_streak}) | Top {top_sym} {top_conv}/100"
        self.f1_telemetry = {
            "enabled": True,
            "car1_sell_enabled": car1_on,
            "pace_mode": pace_mode,
            "radio_call": radio,
            "car1_status": c1_st,
            "car2_status": c2_st,
            "gamma_status": g_stat,
            "combined_unrel": round(u1 + u2, 2),
            "car1_unrel": u1,
            "car2_unrel": u2,
            "driver_iq": {
                "traffic": top_traffic,
                "loss_streak": loss_streak,
                "allow_mini_flag": allow_mini_flag,
                "sell_conv_req": sell_conv_req,
                "buy_conv_req": buy_conv_req,
                "cvd_note": top_iq.get("cvd_note", ""),
                "room_up": top_iq.get("room_up"),
                "room_dn": top_iq.get("room_dn"),
            },
        }
        self.agent_phase = f"🏁 F1 TEAM [{pace_mode}/{top_traffic}] | Car1: {c1_st} | Car2: {c2_st}"

    def _maybe_auto_switch_symbol_locked(self, cur_sym: str) -> str:
        """Skill #3: Switch to other index only on clear High-Conviction (>=80 vs +15 edge) breakout."""
        cfg = self.state.get("config", {})
        if (
            self.state.get("demo_mode")
            or not self.state.get("auto_trade_enabled")
            or self.state.get("open_position") is not None
            or self.state.get("strategy_mode") != "AGY_QUANT"
            or not cfg.get("auto_index_switch", False)
            or (time.time() - getattr(self, "_last_idx_switch_ts", 0.0)) < 20.0
        ):
            return cur_sym
        other_sym = "SENSEX" if cur_sym == "NIFTY" else "NIFTY"
        ch_cur = self.latest_chains.get(cur_sym)
        ch_oth = self.latest_chains.get(other_sym)
        if not ch_cur or not ch_oth or not ch_oth.get("strikes") or len(self.spot_histories[other_sym]) < 3:
            return cur_sym
        sp_c = float(ch_cur.get("spotLtp") or 0.0)
        vw_c = float(self.vwap_acc[cur_sym]["val"] or sp_c)
        c_cur = self._compute_quant_conviction_locked(
            cur_sym, ch_cur, sp_c, vw_c, self._compute_spot_zscore_locked(cur_sym, sp_c, vw_c),
            self._evaluate_institutional_secrets_locked(cur_sym, ch_cur),
        )["score"]
        sp_o = float(ch_oth.get("spotLtp") or 0.0)
        vw_o = float(self.vwap_acc[other_sym]["val"] or sp_o)
        c_oth = self._compute_quant_conviction_locked(
            other_sym, ch_oth, sp_o, vw_o, self._compute_spot_zscore_locked(other_sym, sp_o, vw_o),
            self._evaluate_institutional_secrets_locked(other_sym, ch_oth),
        )["score"]
        if c_oth >= 80 and c_oth >= c_cur + 15:
            self.state["active_symbol"] = other_sym
            self._last_idx_switch_ts = time.time()
            self._log_signal_locked(f"🔄 AUTO INDEX SWITCH -> {other_sym} (Conv {c_oth}/100 vs {cur_sym} {c_cur}/100)")
            self._save_state_locked()
            return other_sym
        return cur_sym

    def poll_once(self) -> Optional[dict]:
        """Fetch latest Option Chain (Live or Demo), update open MTM/T1/T2/SL, and run signal logic."""
        with self.lock:
            symbol = self.state.get("active_symbol", "NIFTY")
            demo = bool(self.state.get("demo_mode", False))

        chain: Optional[dict] = None
        status_msg = "DEMO SIM"
        if not demo and is_sahi_configured():
            try:
                chain = fetch_sahi_option_chain_oi(symbol)
                if chain and float(chain.get("spotLtp") or 0.0) > 0:
                    chain["source"] = "LIVE"
                    status_msg = f"LIVE SAHI ({symbol})"
                else:
                    status_msg = "SAHI API EMPTY (Enable Demo Mode to test)"
            except Exception as exc:
                with self.lock:
                    chain = self.latest_chains.get(symbol)
                status_msg = f"SAHI RETRY ({type(exc).__name__})"
        elif not demo and self.consumer_key:
            if time.time() < getattr(self, "_kotak_backoff_until", 0.0):
                with self.lock:
                    chain = self.latest_chains.get(symbol)
                status_msg = f"LIVE KOTAK NEO ({symbol} · 429 Cooldown)"
            else:
                try:
                    from kotak_footprint_live import fetch_option_chain_oi

                    chain = fetch_option_chain_oi(self.consumer_key, symbol)
                    if chain and chain.get("spotLtp", 0) > 0:
                        chain["source"] = "LIVE"
                        status_msg = f"LIVE KOTAK NEO ({symbol})"
                    else:
                        status_msg = "LIVE API EMPTY (Enable Demo Mode to test)"
                except Exception as exc:
                    if "429" in str(exc) or "Rate" in str(exc):
                        self._kotak_backoff_until = time.time() + 4.0
                    with self.lock:
                        chain = self.latest_chains.get(symbol)
                    status_msg = f"SAFE RETRY ({type(exc).__name__})"
        elif demo:
            chain = self.demo_sim.next_snapshot(symbol)

        with self.lock:
            self._reset_daily_counters_if_new_day_locked()
            self.feed_status = status_msg
            self.last_scan_at = datetime.now().strftime("%H:%M:%S")
            m = self.state.setdefault("metrics", {})
            m["scans_total"] = int(m.get("scans_total", 0)) + 1
            ws_tick = self.kotak_bridge.live_ticks.get(symbol, {}) if hasattr(self, "kotak_bridge") else {}
            ws_live_ready = bool(
                hasattr(self, "kotak_bridge")
                and self.kotak_bridge.authenticated
                and self.kotak_bridge.ws_state == "CONNECTED"
            )
            if not demo and chain and float(chain.get("spotLtp") or 0.0) <= 0:
                cur_tk = float(((self.market_ticker or {}).get(symbol) or {}).get("ltp") or 0.0)
                if cur_tk > 0:
                    chain["spotLtp"] = cur_tk
            if not demo and ws_live_ready and chain and float(ws_tick.get("spot_ltp") or 0) > 0:
                chain["spotLtp"] = float(ws_tick["spot_ltp"])
            if not demo and ws_live_ready and chain and float(ws_tick.get("fut_ltp") or 0) > 0:
                chain["futureLtp"] = float(ws_tick["fut_ltp"])
            if chain:
                self.latest_chains[symbol] = chain
                self._record_live_chain_locked(symbol, chain)
                spot_val = float(chain["spotLtp"])
                track_vwap = bool(demo or self.is_live_market_open())
                self._update_opening_range_locked(symbol, spot_val, track=track_vwap)
                vwap_val = self._update_session_vwap_locked(symbol, spot_val, track_vwap=track_vwap)
                if track_vwap:
                    self.spot_histories[symbol].append(
                        {
                            "ts": int(time.time()),
                            "time": chain["updatedAt"],
                            "spot": spot_val,
                            "vwap": vwap_val,
                            "pcr": float(chain.get("pcr") or 0.0),
                        }
                    )
                try:
                    for sk in ("open_position", "open_position_2"):
                        op = self.state.get(sk)
                        if op:
                            ch_slot = self.latest_chains.get(op["symbol"]) or (chain if op["symbol"] == symbol else None)
                            if ch_slot:
                                self._update_open_position_locked(ch_slot, op["symbol"], slot_key=sk)
                    if self.state["config"].get("f1_team_enabled") and self.state.get("strategy_mode") in ("AGY_QUANT", "GAMMA_BLAST"):
                        self._evaluate_f1_team_locked(symbol)
                    else:
                        active_sym = self._maybe_auto_switch_symbol_locked(symbol)
                        active_chain = self.latest_chains.get(active_sym) or chain
                        self._evaluate_auto_signal_locked(active_sym, active_chain)
                except Exception as exc:
                    self._log_signal_locked(f"SAFE SCAN GUARD ({type(exc).__name__}): {exc}")
            else:
                self.agent_phase = f"Waiting for {symbol} feed ({status_msg})"
            if chain and float(chain.get("spotLtp") or 0) > 0:
                cur_t = self.market_ticker.get(symbol) or {"ltp": 0.0, "prev_close": float(chain["spotLtp"]), "chg": 0.0, "pct": 0.0}
                prev_c = float(cur_t.get("prev_close") or chain["spotLtp"])
                ltp_val = round(float(chain["spotLtp"]), 2)
                chg_val = round(ltp_val - prev_c, 2)
                pct_val = round((chg_val / prev_c) * 100.0, 2) if prev_c > 0 else 0.0
                self.market_ticker[symbol] = {"ltp": ltp_val, "prev_close": prev_c, "chg": chg_val, "pct": pct_val}
                self.market_ticker["updated_at"] = datetime.now().strftime("%H:%M:%S")
            if demo and not self.market_ticker.get("VIX"):
                self.market_ticker["VIX"] = {"ltp": 14.85, "prev_close": 14.52, "chg": 0.33, "pct": 2.27}
                self.market_ticker["vix_mood"] = "NORMAL (14-18)"
            if not demo and (time.time() - self.market_ticker_ts) > 8.0:
                self._refresh_market_ticker_async()
            if not demo and (time.time() - self.mtf_ts.get(symbol, 0.0)) > 45.0:
                self._refresh_mtf_async(symbol)
            if not demo and (time.time() - self.next_exp_ts.get(symbol, 0.0)) > 180.0:
                self._refresh_next_expiry_async(symbol)
            sec_iv = 4.0 if self.state["config"].get("f1_team_enabled") else 12.0
            if not demo and (time.time() - self.secondary_chain_ts) > sec_iv:
                self.secondary_chain_ts = time.time()
                other_sym = "SENSEX" if symbol == "NIFTY" else "NIFTY"
                self._refresh_secondary_chain_async(other_sym)
            elif demo and self.state["config"].get("f1_team_enabled"):
                other_sym = "SENSEX" if symbol == "NIFTY" else "NIFTY"
                ch_o = self.demo_sim.next_snapshot(other_sym)
                if ch_o and float(ch_o.get("spotLtp") or 0.0) > 0:
                    sp_o = float(ch_o["spotLtp"])
                    self.latest_chains[other_sym] = ch_o
                    self._update_opening_range_locked(other_sym, sp_o, track=True)
                    vw_o = self._update_session_vwap_locked(other_sym, sp_o, track_vwap=True)
                    self.spot_histories[other_sym].append({"ts": int(time.time()), "time": ch_o.get("updatedAt", ""), "spot": sp_o, "vwap": vw_o, "pcr": float(ch_o.get("pcr") or 0.0)})
            if demo and chain:
                if hasattr(self, "kotak_bridge"):
                    with self.kotak_bridge.lock:
                        self.kotak_bridge.live_ticks[symbol]["spot_ltp"] = round(float(chain["spotLtp"]), 2)
                        self.kotak_bridge.live_ticks[symbol]["fut_ltp"] = round(float(chain.get("futureLtp") or 0), 2)
                        self.kotak_bridge.live_ticks[symbol]["updated_at"] = chain.get("updatedAt", "--")
                        self.kotak_bridge.ticks_received += 1
                self.next_expiry_chains[symbol] = {
                    "expiry": "DEMO-NEXT-EXP",
                    "spotLtp": chain["spotLtp"],
                    "strikes": [
                        {
                            "strike": r["strike"],
                            "callLtp": round(float(r["callLtp"]) * 1.42 + 6.0, 2),
                            "putLtp": round(float(r["putLtp"]) * 1.42 + 6.0, 2),
                        }
                        for r in chain.get("strikes", [])
                    ],
                }
            if demo and not self.mtf_trends.get(symbol):
                self.mtf_trends[symbol] = {
                    "symbol": symbol,
                    "alignment": "SIDEWAYS_RANGE",
                    "tf5m": {"bias": "SIDEWAYS", "ema9": spot_val if chain else 0.0, "ema21": spot_val if chain else 0.0, "rsi": 50.0},
                    "tf15m": {"bias": "SIDEWAYS", "ema9": spot_val if chain else 0.0, "ema21": spot_val if chain else 0.0, "rsi": 50.0},
                    "updated_at": datetime.now().strftime("%H:%M:%S"),
                }
            if (time.time() - self.morning_briefing_ts.get(symbol, 0.0)) > 600.0:
                self._refresh_morning_briefing_async(symbol)
            self._maybe_send_morning_briefing_locked()
            self._maybe_send_cvd_chart_locked()
            self._maybe_send_checkpoint_report_locked()
            self._maybe_send_eod_summary_locked()
            return chain

    def place_manual_order(self, opt_type: str, strike: Optional[int] = None, kind: str = "BUY_OPTION") -> Tuple[bool, str]:
        """Place a manual paper Buy CE/PE or Credit Spread for instant testing."""
        with self.lock:
            symbol = self.state.get("active_symbol", "NIFTY")
            chain = self.latest_chains.get(symbol)
            if not chain:
                return False, "No live/demo option chain loaded yet"

            if kind == "CREDIT_SPREAD":
                direction = "BULL_PUT" if opt_type.upper() == "PE" else "BEAR_CALL"
                sp = self._pick_credit_spread(symbol, chain, direction, float(self.state["cash"]))
                if not sp:
                    return False, "Cannot build credit spread with current cash/chain"
                return self._open_spread_position_locked(symbol, sp, f"Manual {direction} Spread", "MANUAL")

            if kind == "IRON_FLY":
                fly = self._pick_iron_fly(symbol, chain, float(self.state["cash"]))
                if not fly:
                    return False, "Cannot build Iron Fly with current cash/chain"
                return self._open_iron_fly_position_locked(symbol, fly, "Manual Iron Butterfly", "MANUAL")

            if kind == "DEBIT_SPREAD":
                direction = "BULL_CALL" if opt_type.upper() == "CE" else "BEAR_PUT"
                ds = self._pick_debit_spread(symbol, chain, direction, float(self.state["cash"]))
                if not ds:
                    return False, "Cannot build Debit Spread with current cash/chain"
                return self._open_debit_spread_position_locked(symbol, ds, f"Manual {direction} Debit", "MANUAL")

            if kind == "CALENDAR":
                opt = "CE" if opt_type.upper() == "CE" else "PE"
                cal = self._pick_calendar_spread(symbol, chain, self.next_expiry_chains.get(symbol), opt, float(self.state["cash"]))
                if not cal:
                    return False, "Cannot build Calendar Spread (need next-expiry chain + margin)"
                return self._open_calendar_position_locked(symbol, cal, f"Manual Calendar Spread ({opt})", "MANUAL")

            if kind == "LONG_STRADDLE":
                st = self._pick_long_straddle(symbol, chain, float(self.state["cash"]))
                if not st:
                    return False, "Cannot build Long Straddle with current cash/chain"
                return self._open_long_straddle_position_locked(symbol, st, "Manual Event Straddle", "MANUAL")

            opt = opt_type.upper().strip()
            if opt not in ("CE", "PE"):
                return False, "opt_type must be CE or PE"
            if strike is not None:
                ltp = self._find_strike_ltp(chain, int(strike), opt)
                if not ltp:
                    return False, f"Strike {strike} {opt} price not available"
                lot_sz = self.lot_sizes[symbol]
                lm_cur = str(self.state.get("config", {}).get("lot_mode", "1")).upper()
                if lm_cur in ("1", "2", "3", "4", "6"):
                    lots = int(lm_cur)
                else:
                    lots = 2 if (ltp * lot_sz * 2) <= min(self._effective_live_cash_locked(), float(self.state["config"]["max_premium_per_trade"])) else 1
                return self._open_buy_position_locked(symbol, int(strike), opt, ltp, lot_sz * lots, lots, "Manual Test Buy", "MANUAL")

            live_m_cash = self._effective_live_cash_locked()
            pick = self._pick_buy_strike_and_lots(symbol, chain, opt, live_m_cash, live_m_cash)
            if not pick:
                return False, "No strike fits available virtual cash"
            chosen_strike, ltp, qty, lots = pick
            return self._open_buy_position_locked(symbol, chosen_strike, opt, ltp, qty, lots, "Manual Test Buy", "MANUAL")

    def exit_manual(self, slot: int = 1) -> Tuple[bool, str]:
        sk = "open_position_2" if int(slot) == 2 else "open_position"
        with self.lock:
            return self._close_position_locked(exit_ltp=None, reason="MANUAL_EXIT", slot_key=sk)

    def set_controls(
        self,
        active_symbol: Optional[str] = None,
        auto_trade: Optional[bool] = None,
        demo_mode: Optional[bool] = None,
        strategy_mode: Optional[str] = None,
        strike_type: Optional[str] = None,
        lot_mode: Optional[str] = None,
        gamma_blast_enabled: Optional[bool] = None,
        vix14_safeguard_enabled: Optional[bool] = None,
        execution_mode: Optional[str] = None,
        daily_profit_goal: Optional[float] = None,
        max_auto_trades_per_day: Optional[int] = None,
    ) -> dict:
        with self.lock:
            if active_symbol in SYMBOL_SPECS:
                self.state["active_symbol"] = active_symbol
            if strategy_mode in self.VALID_STRATEGIES:
                self.state["strategy_mode"] = strategy_mode
                self._log_signal_locked(f"STRATEGY MODE -> {strategy_mode}")
            if gamma_blast_enabled is not None:
                self.state["config"]["gamma_blast_enabled"] = bool(gamma_blast_enabled)
                if gamma_blast_enabled and self.state.get("strategy_mode") not in ("AGY_QUANT", "GAMMA_BLAST"):
                    self.state["strategy_mode"] = "AGY_QUANT"
                self._log_signal_locked(f"QUANTUM + GAMMA BLAST -> {'ON' if gamma_blast_enabled else 'OFF'}")
            if vix14_safeguard_enabled is not None:
                v14 = bool(vix14_safeguard_enabled)
                self.state["config"]["vix14_safeguard_enabled"] = v14
                self._log_signal_locked(f"🛡️ VIX>14 SAFEGUARD -> {'ON (All Shields Active)' if v14 else 'OFF (VIX<14 Clean Mode)'}")
            if daily_profit_goal is not None:
                g_val = max(0.0, round(float(daily_profit_goal), 2))
                self.state["config"]["daily_profit_goal"] = g_val
                self._log_signal_locked(f"DAILY GOAL -> {'UNLIMITED (∞)' if g_val <= 0 else f'Rs.{g_val:,.0f}'}")
            if max_auto_trades_per_day is not None:
                mt_val = max(1, int(max_auto_trades_per_day))
                self.state["config"]["max_auto_trades_per_day"] = mt_val
                self.state["config"]["gamma_max_shots_day"] = max(mt_val, int(self.state["config"].get("gamma_max_shots_day", mt_val)))
                self._log_signal_locked(f"MAX AUTO TRADES/DAY -> {mt_val}")
            if strike_type is not None:
                st_norm = str(strike_type).strip().upper()
                if st_norm in ("ITM", "ATM", "OTM"):
                    self.state["config"]["strike_type"] = st_norm
                    self._log_signal_locked(f"STRIKE TYPE -> {st_norm}")
            if lot_mode is not None:
                lm_norm = str(lot_mode).strip().upper()
                if lm_norm in ("1", "2", "3", "4", "6", "AS_PER_CAPITAL"):
                    self.state["config"]["lot_mode"] = lm_norm
                    self._log_signal_locked(f"LOT MODE -> {lm_norm}")
            if auto_trade is not None:
                self.state["auto_trade_enabled"] = bool(auto_trade)
                self._log_signal_locked(f"AUTO ENGINE {'ENABLED' if auto_trade else 'PAUSED'}")
            if execution_mode is not None:
                em_norm = str(execution_mode).strip().upper()
                if em_norm in ("PAPER", "LIVE"):
                    self.state["config"]["execution_mode"] = em_norm
                    self._log_signal_locked(f"EXECUTION MODE -> {em_norm}")
            if demo_mode is not None and bool(demo_mode) != bool(self.state.get("demo_mode", False)):
                self.state["demo_mode"] = bool(demo_mode)
                self._reset_session_vwap_locked()
                if hasattr(self, "kotak_bridge"):
                    self.kotak_bridge.clear_live_ticks()
                self._log_signal_locked(f"FEED MODE -> {'DEMO SIM' if demo_mode else 'LIVE SAHI'}")
            self._save_state_locked()
            return self.get_snapshot_locked()

    def _reset_state_preserving_audit_locked(self, demo_mode: bool, keep_sym: Optional[str] = None) -> None:
        """Reset active wallet/positions while keeping permanent daily audit_trades intact."""
        today = datetime.now().strftime("%Y-%m-%d")
        prev_audit = [t for t in self.state.get("audit_trades", []) if str(t.get("date", "")) == today]
        for t in self.state.get("closed_trades", []):
            if str(t.get("date", "")) == today and not any(x.get("id") == t.get("id") for x in prev_audit):
                prev_audit.append(dict(t))
        self.state = self._default_state(demo_mode=demo_mode)
        if keep_sym:
            self.state["active_symbol"] = keep_sym
        self.state["audit_trades"] = prev_audit[:300]

    def configure_safe_75k(self, reset_trades: bool = False) -> dict:
        """Apply strict Rs.75,000 Safe Selling profile (3% risk lock, 5% goal, 3 entries/day)."""
        with self.lock:
            if reset_trades:
                keep_sym = self.state.get("active_symbol", "NIFTY")
                keep_demo = self.state.get("demo_mode", False)
                self._reset_state_preserving_audit_locked(keep_demo, keep_sym=keep_sym)
                self.state["cash"] = 75000.0
            else:
                realized = float(self.state.get("realized_pnl", 0.0))
                open_pos = self.state.get("open_position")
                locked_cost = float(open_pos["cost"]) if open_pos else 0.0
                self.state["cash"] = round(75000.0 + realized - locked_cost, 2)
            self.state["starting_capital"] = 75000.0
            self.state["strategy_mode"] = "SAFE_75K"
            cfg = self.state["config"]
            cfg["max_daily_loss"] = 2250.0
            cfg["daily_profit_goal"] = 3750.0
            cfg["custom_goal_lock"] = False
            cfg["gamma_blast_enabled"] = False
            cfg["live_cooldown_sec"] = 180
            cfg["compounding_lot_multiplier"] = 1
            cfg["max_auto_trades_per_day"] = 6
            cfg["safe_75k_tp_inr"] = 1350.0
            cfg["safe_75k_sl_inr"] = 1100.0
            cfg["safe_75k_max_entries"] = 6
            self._log_signal_locked("PROFILE APPLIED -> SAFE 75K (Capital Rs.75,000 | Max Loss -Rs.2,250 | Goal Rs.3,750 | Max 6 Entries | Buying+Selling)")
            self._save_state_locked()
            return self.get_snapshot_locked()

    def reset_wallet(self, starting_capital: Optional[float] = None) -> dict:
        with self.lock:
            keep_sym = self.state.get("active_symbol", "NIFTY")
            keep_demo = self.state.get("demo_mode", False)
            keep_strat = self.state.get("strategy_mode", "HYBRID")
            keep_cap = float(self.state.get("starting_capital", 75000.0))
            keep_cfg = dict(self.state.get("config", {}))
            self._reset_state_preserving_audit_locked(keep_demo, keep_sym=keep_sym)
            self.state["strategy_mode"] = keep_strat
            if starting_capital is not None and float(starting_capital) >= 10000.0:
                cap = round(float(starting_capital), 2)
                self.state["starting_capital"] = cap
                self.state["cash"] = cap
                if keep_strat == "GAMMA_BLAST" and cap <= 150000.0:
                    cfg = self.state["config"]
                    cfg["gamma_blast_enabled"] = True
                    cfg["gamma_nifty_only"] = bool(keep_cfg.get("gamma_nifty_only", False))
                    cfg["gamma_sensex_only"] = bool(keep_cfg.get("gamma_sensex_only", False))
                    cfg["gamma_strike_mode"] = str(keep_cfg.get("gamma_strike_mode", "ATM")).upper()
                    cfg["gamma_start_hhmmss"] = str(keep_cfg.get("gamma_start_hhmmss", "09:16:30"))
                    cfg["disable_daily_loss_lock"] = bool(keep_cfg.get("disable_daily_loss_lock", False))
                    cfg["gamma_no_brakes"] = bool(keep_cfg.get("gamma_no_brakes", True))
                    cfg["quant_buy_enabled"] = bool(keep_cfg.get("quant_buy_enabled", False))
                    cfg["auto_index_switch"] = False
                    cfg["f1_team_enabled"] = bool(keep_cfg.get("f1_team_enabled", True))
                    cfg["car1_sell_enabled"] = False
                    cfg["selling_pool_inr"] = 0.0
                    cfg["gamma_pool_inr"] = cap
                    cfg["gamma_budget_inr"] = min(cap, float(keep_cfg.get("gamma_budget_inr", cap)))
                    cfg["gamma_sl_pct"] = 18.0
                    cfg["gamma_max_shots_day"] = int(keep_cfg.get("gamma_max_shots_day", 25))
                    cfg["max_auto_trades_per_day"] = int(keep_cfg.get("max_auto_trades_per_day", 25))
                    cfg["daily_profit_goal"] = float(keep_cfg.get("daily_profit_goal", 500000.0))
                    cfg["max_daily_loss"] = float(keep_cfg.get("max_daily_loss", 50000.0))
                    cfg["square_off_hhmm"] = str(keep_cfg.get("square_off_hhmm", "15:25"))
                    cfg["day_ratchet_enabled"] = False
                    cfg["custom_goal_lock"] = True
                elif cap >= 70000.0 or keep_strat == "SAFE_75K":
                    self.state["strategy_mode"] = "SAFE_75K"
                    self.state["config"]["max_daily_loss"] = 2250.0
                    self.state["config"]["daily_profit_goal"] = 3750.0
                    self.state["config"]["custom_goal_lock"] = False
                    self.state["config"]["max_auto_trades_per_day"] = 6
            elif keep_strat == "GAMMA_BLAST":
                cfg = self.state["config"]
                self.state["starting_capital"] = keep_cap
                self.state["cash"] = keep_cap
                cfg["gamma_blast_enabled"] = True
                cfg["gamma_nifty_only"] = bool(keep_cfg.get("gamma_nifty_only", False))
                cfg["gamma_sensex_only"] = bool(keep_cfg.get("gamma_sensex_only", False))
                cfg["gamma_strike_mode"] = str(keep_cfg.get("gamma_strike_mode", "ATM")).upper()
                cfg["gamma_start_hhmmss"] = str(keep_cfg.get("gamma_start_hhmmss", "09:16:30"))
                cfg["disable_daily_loss_lock"] = bool(keep_cfg.get("disable_daily_loss_lock", False))
                cfg["gamma_no_brakes"] = bool(keep_cfg.get("gamma_no_brakes", True))
                cfg["quant_buy_enabled"] = bool(keep_cfg.get("quant_buy_enabled", False))
                cfg["f1_team_enabled"] = bool(keep_cfg.get("f1_team_enabled", True))
                cfg["car1_sell_enabled"] = False
                cfg["selling_pool_inr"] = 0.0
                cfg["gamma_pool_inr"] = keep_cap
                cfg["gamma_budget_inr"] = min(keep_cap, float(keep_cfg.get("gamma_budget_inr", keep_cap)))
                cfg["gamma_sl_pct"] = 18.0
                cfg["gamma_max_shots_day"] = int(keep_cfg.get("gamma_max_shots_day", 25))
                cfg["max_auto_trades_per_day"] = int(keep_cfg.get("max_auto_trades_per_day", 25))
                cfg["daily_profit_goal"] = float(keep_cfg.get("daily_profit_goal", 500000.0))
                cfg["max_daily_loss"] = float(keep_cfg.get("max_daily_loss", 50000.0))
                cfg["square_off_hhmm"] = str(keep_cfg.get("square_off_hhmm", "15:25"))
                cfg["day_ratchet_enabled"] = False
                cfg["custom_goal_lock"] = True
            self._save_state_locked()
            return self.get_snapshot_locked()

    def configure_kotak_totp(
        self,
        secret: Optional[str] = None,
        mpin: Optional[str] = None,
        ucc: Optional[str] = None,
        mobile_number: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Validate & persist Base32 TOTP secret (and optional MPIN/UCC/Mobile), then start Live WebSocket."""
        ok, msg = save_totp_secret(secret=secret, mpin=mpin, ucc=ucc, mobile_number=mobile_number)
        if not ok:
            return False, msg
        with self.lock:
            self._log_signal_locked("KOTAK BASE32 TOTP SAVED -> Initiating 2FA + WebSocket tick stream")
            demo = bool(self.state.get("demo_mode", False))
        if not demo:
            ws_ok, ws_msg = self.kotak_bridge.connect_async(force=True)
            return ok, f"{msg} {ws_msg}" if ws_ok else ws_msg
        return True, f"{msg} (Switch Feed to LIVE KOTAK to stream ticks)"

    def query_broker_margin(
        self, symbol: Optional[str] = None, strike: Optional[int] = None, opt_type: str = "PE"
    ) -> Dict[str, Any]:
        """Query Kotak Broker Margin API (with safe local fallback when unauthenticated)."""
        with self.lock:
            sym = "SENSEX" if symbol and "SENSEX" in symbol.upper() else self.state.get("active_symbol", "NIFTY")
            chain = self.latest_chains.get(sym)
            qty = self.lot_sizes[sym]
        spot = float(chain.get("spotLtp") or (25900.0 if sym == "NIFTY" else 84600.0)) if chain else 25900.0
        step = SYMBOL_SPECS[sym]["strike_step"]
        st_k = int(strike) if strike else int(round(spot / step) * step)
        ot = "CE" if opt_type.upper() == "CE" else "PE"
        ltp = (self._find_strike_ltp(chain, st_k, ot) if chain else None) or 90.0
        return self.kotak_bridge.query_margin_required(sym, st_k, ot, qty, ltp, transaction_type="S")

    def configure_agy_quant(
        self,
        reset_trades: bool = False,
        max_entries: int = 25,
        daily_goal: float = 5000.0,
        max_daily_loss: Optional[float] = None,
        capital: Optional[float] = None,
    ) -> dict:
        """Activate AGY_QUANT Paper Lab (supports 25-30 entries, custom Rs.2L capital & Rs.25k goal/loss)."""
        entries = max(3, min(30, int(max_entries)))
        self.configure_safe_75k(reset_trades=reset_trades)
        with self.lock:
            self.state["strategy_mode"] = "AGY_QUANT"
            if capital is not None and float(capital) >= 75000.0:
                cap = round(float(capital), 2)
                self.state["starting_capital"] = cap
                realized = float(self.state.get("realized_pnl", 0.0))
                open_pos = self.state.get("open_position")
                locked_cost = float(open_pos["cost"]) if open_pos else 0.0
                self.state["cash"] = round(cap + realized - locked_cost, 2)
            cfg = self.state["config"]
            loss_val = round(float(max_daily_loss), 2) if max_daily_loss is not None else 2250.0
            cfg["max_auto_trades_per_day"] = entries
            cfg["quant_max_entries"] = entries
            cfg["daily_profit_goal"] = round(float(daily_goal), 2)
            cfg["max_daily_loss"] = max(1000.0, loss_val)
            cfg["custom_goal_lock"] = True
            cfg["live_cooldown_sec"] = 30 if entries >= 20 else (45 if entries >= 10 else 180)
            cfg["safe_75k_tp_inr"] = 950.0 if entries >= 20 else (750.0 if entries >= 10 else 1350.0)
            cfg["safe_75k_sl_inr"] = 850.0 if entries >= 20 else (550.0 if entries >= 10 else 1100.0)
            self.recalculate_compounding_locked()
            self._log_signal_locked(
                f"PROFILE APPLIED -> AGY_QUANT (Cap Rs.{self.state['starting_capital']:,.0f} | {entries} Entries/Day | "
                f"Goal Rs.{cfg['daily_profit_goal']:,.0f} | Loss Lock -Rs.{cfg['max_daily_loss']:,.0f})"
            )
            self._save_state_locked()
            return self.get_snapshot_locked()

    def set_car1_enabled(self, enabled: Optional[bool] = None) -> dict:
        """Toggle Car #1 (Option Selling / Spread / Iron Fly Driver) ON or OFF without disrupting Gamma Car #2."""
        with self.lock:
            cfg = self.state.setdefault("config", {})
            cur = bool(cfg.get("car1_sell_enabled", True))
            new_val = (not cur) if enabled is None else bool(enabled)
            cfg["car1_sell_enabled"] = new_val
            if new_val and float(cfg.get("selling_pool_inr", 0.0)) <= 0.0:
                cfg["selling_pool_inr"] = float(self.state.get("starting_capital", 50000.0))
            if hasattr(self, "f1_telemetry") and isinstance(self.f1_telemetry, dict):
                self.f1_telemetry["car1_sell_enabled"] = new_val
                if not new_val and self.state.get("open_position") is None:
                    self.f1_telemetry["car1_status"] = "OFFLINE (USER OFF)"
            self._log_signal_locked(
                f"🏎️ CAR #1 SELL DRIVER -> {'ONLINE (AUTO SELLING ENABLED)' if new_val else 'OFFLINE (GAMMA ONLY MODE)'}"
            )
            self._save_state_locked()
            return self.get_snapshot_locked()

    def configure_gamma_blast(
        self,
        reset_trades: bool = False,
        budget_inr: Optional[float] = None,
        keep_quant: Optional[bool] = None,
        enable: Optional[bool] = None,
    ) -> dict:
        """Activate GAMMA_BLAST standalone OR Duo Overlay alongside AGY_QUANT without clobbering existing 50k/20k budgets."""
        with self.lock:
            keep_f1 = bool(self.state["config"].get("f1_team_enabled", False))
            if reset_trades:
                keep_sym = self.state.get("active_symbol", "NIFTY")
                keep_demo = self.state.get("demo_mode", False)
                keep_cap = float(self.state.get("starting_capital", 50000.0))
                prev_bgt = float(self.state["config"].get("gamma_budget_inr", keep_cap))
                self._reset_state_preserving_audit_locked(keep_demo, keep_sym=keep_sym)
                self.state["starting_capital"] = keep_cap
                self.state["cash"] = keep_cap
            else:
                prev_bgt = float(self.state["config"].get("gamma_budget_inr", 20000.0))
            cfg = self.state["config"]
            max_cap = max(25000.0, float(self.state.get("starting_capital", 50000.0)))
            req_bgt = prev_bgt if budget_inr is None else float(budget_inr)
            cfg["gamma_budget_inr"] = max(2000.0, min(max_cap, round(req_bgt, 2)))
            cfg["gamma_sl_pct"] = 18.0
            duo = (self.state.get("strategy_mode") == "AGY_QUANT" or keep_f1) if keep_quant is None else bool(keep_quant)
            if duo:
                if keep_f1:
                    cfg["f1_team_enabled"] = True
                if self.state.get("strategy_mode") != "GAMMA_BLAST":
                    self.state["strategy_mode"] = "AGY_QUANT"
                new_en = (not bool(cfg.get("gamma_blast_enabled", False))) if enable is None else bool(enable)
                cfg["gamma_blast_enabled"] = new_en
                self._log_signal_locked(
                    f"DUO MODE -> {'GAMMA_BLAST' if self.state['strategy_mode'] == 'GAMMA_BLAST' else 'AGY_QUANT'} + ⚡ GAMMA_BLAST {'ON' if new_en else 'OFF'} "
                    f"(Cap Rs.{self.state['starting_capital']:,.0f} | Gamma Budget Rs.{cfg['gamma_budget_inr']:,.0f})"
                )
            else:
                self.state["strategy_mode"] = "GAMMA_BLAST"
                cfg["gamma_blast_enabled"] = True
                cfg["car1_sell_enabled"] = False
                cfg["gamma_max_shots_day"] = 50
                cfg["max_auto_trades_per_day"] = 50
                cfg["gamma_cooldown_sec"] = 60.0
                cfg["live_cooldown_sec"] = 45
                cfg["square_off_hhmm"] = "15:25"
                self._log_signal_locked(
                    f"PROFILE APPLIED -> ⚡ GAMMA_BLAST Standalone (Budget Rs.{cfg['gamma_budget_inr']:,.0f}/Shot | Car1=OFF | 50 Shots/Day | T1->T2 Profit Lock | Till 15:25)"
                )
            self._save_state_locked()
            return self.get_snapshot_locked()

    def configure_quant_gamma_1l(
        self,
        reset_trades: bool = True,
        capital: float = 100000.0,
        budget_inr: float = 100000.0,
        daily_goal: float = 500000.0,
        max_daily_loss: float = 0.0,
        max_entries: int = 25,
        gamma_nifty_only: bool = False,
        gamma_sensex_only: bool = True,
        gamma_strike_mode: str = "HYBRID",
        gamma_start_hhmmss: str = "09:16:30",
        disable_daily_loss_lock: bool = True,
        active_symbol: Optional[str] = None,
        square_off_hhmm: str = "15:25",
    ) -> dict:
        """Pure Option-Buying 1L Mode: Agent + Quantum Engine + GAMMA BLAST (Zero Selling, Zero Loss-Streak/Daily-Loss Block)."""
        cap = max(10000.0, round(float(capital), 2))
        bgt = max(2000.0, min(cap, round(float(budget_inr), 2)))
        max_e = max(10, min(100, int(max_entries)))
        if gamma_sensex_only:
            gamma_nifty_only = False
        sm = str(gamma_strike_mode or "HYBRID").strip().upper()
        if sm not in ("ATM", "HYBRID"):
            sm = "HYBRID"
        st_time = str(gamma_start_hhmmss or "09:16:30").strip()
        if len(st_time) == 5:
            st_time += ":00"
        sym_tgt = active_symbol.upper().strip() if (active_symbol and active_symbol.upper().strip() in SYMBOL_SPECS) else ("NIFTY" if gamma_nifty_only else "SENSEX")
        if gamma_sensex_only:
            sym_tgt = "SENSEX"
        with self.lock:
            if reset_trades:
                self._reset_state_preserving_audit_locked(bool(self.state.get("demo_mode", False)), keep_sym=sym_tgt)
                self.state["cash"] = cap
            else:
                realized = float(self.state.get("realized_pnl", 0.0))
                locked_cost = sum(float(self.state[k]["cost"]) for k in ("open_position", "open_position_2") if self.state.get(k))
                self.state["cash"] = round(cap + realized - locked_cost, 2)
            self.state["active_symbol"] = sym_tgt
            self.state["starting_capital"] = cap
            self.state["strategy_mode"] = "GAMMA_BLAST"
            cfg = self.state["config"]
            cfg["gamma_blast_enabled"] = True
            cfg["quant_buy_enabled"] = True
            cfg["gamma_no_brakes"] = True
            cfg["disable_daily_loss_lock"] = bool(disable_daily_loss_lock)
            cfg["gamma_nifty_only"] = bool(gamma_nifty_only)
            cfg["gamma_sensex_only"] = bool(gamma_sensex_only)
            cfg["gamma_strike_mode"] = sm
            cfg["gamma_start_hhmmss"] = st_time
            cfg["auto_index_switch"] = False
            cfg["f1_team_enabled"] = True
            cfg["car1_sell_enabled"] = False
            cfg["selling_pool_inr"] = 0.0
            cfg["gamma_pool_inr"] = cap
            cfg["gamma_budget_inr"] = bgt
            cfg["gamma_sl_pct"] = 18.0
            cfg["gamma_max_shots_day"] = max_e
            cfg["max_auto_trades_per_day"] = max_e
            cfg["gamma_cooldown_sec"] = 60.0
            cfg["live_cooldown_sec"] = 45
            cfg["square_off_hhmm"] = str(square_off_hhmm)
            cfg["daily_profit_goal"] = max(0.0, round(float(daily_goal), 2))
            cfg["max_daily_loss"] = 0.0 if disable_daily_loss_lock else round(float(max_daily_loss), 2)
            cfg["day_ratchet_enabled"] = False
            cfg["day_profit_peak_inr"] = 0.0
            cfg["day_ratchet_floor_inr"] = 0.0
            cfg["day_milestone_tier"] = 0
            cfg["custom_goal_lock"] = True
            if hasattr(self, "f1_telemetry") and isinstance(self.f1_telemetry, dict):
                self.f1_telemetry["enabled"] = True
                self.f1_telemetry["car1_sell_enabled"] = False
                self.f1_telemetry["car1_status"] = "REMOVED (BUYING ONLY)"
            idx_lbl = "SENSEX ONLY" if gamma_sensex_only else ("NIFTY ONLY" if gamma_nifty_only else "SENSEX+NIFTY")
            sl_lbl = "OFF (NO LOCK)" if (disable_daily_loss_lock or cfg["max_daily_loss"] <= 0) else f"-Rs.{cfg['max_daily_loss']:,.0f}"
            self._log_signal_locked(
                f"⚛️⚡ QUANT + GAMMA 1L [BUYING ONLY] -> Cap Rs.{cap:,.0f} | Max-Lot Rs.{bgt:,.0f} (96% eff) | "
                f"Target +Rs.{cfg['daily_profit_goal']:,.0f} | Loss Lock {sl_lbl} | "
                f"{max_e} Shots | {idx_lbl} | Strike={sm} | Start={st_time} | Selling=OFF | Till {square_off_hhmm} IST"
            )
            self._save_state_locked()
            return self.get_snapshot_locked()

    def configure_gamma_50k(
        self,
        reset_trades: bool = True,
        capital: float = 50000.0,
        budget_inr: float = 50000.0,
        daily_goal: float = 0.0,
        max_daily_loss: float = 50000.0,
        max_entries: int = 25,
        car1_sell_enabled: bool = False,
        gamma_nifty_only: bool = False,
        gamma_no_brakes: bool = True,
        active_symbol: Optional[str] = None,
        square_off_hhmm: str = "15:25",
    ) -> dict:
        """Clean Pure Gamma 50K Setup: SENSEX+NIFTY, Zero Hidden Brakes, ATM/+-1 Strike, Max Lots, Car #1 OFF."""
        cap = max(10000.0, round(float(capital), 2))
        bgt = max(2000.0, min(cap, round(float(budget_inr), 2)))
        max_e = max(10, min(100, int(max_entries)))
        sym_tgt = active_symbol.upper().strip() if (active_symbol and active_symbol.upper().strip() in SYMBOL_SPECS) else ("NIFTY" if gamma_nifty_only else "SENSEX")
        with self.lock:
            if reset_trades:
                self._reset_state_preserving_audit_locked(bool(self.state.get("demo_mode", False)), keep_sym=sym_tgt)
                self.state["cash"] = cap
            else:
                realized = float(self.state.get("realized_pnl", 0.0))
                locked_cost = sum(float(self.state[k]["cost"]) for k in ("open_position", "open_position_2") if self.state.get(k))
                self.state["cash"] = round(cap + realized - locked_cost, 2)
            self.state["active_symbol"] = sym_tgt
            self.state["starting_capital"] = cap
            self.state["strategy_mode"] = "GAMMA_BLAST"
            cfg = self.state["config"]
            cfg["gamma_blast_enabled"] = True
            cfg["gamma_nifty_only"] = bool(gamma_nifty_only)
            cfg["gamma_no_brakes"] = bool(gamma_no_brakes)
            cfg["auto_index_switch"] = False
            cfg["f1_team_enabled"] = True
            cfg["car1_sell_enabled"] = bool(car1_sell_enabled)
            cfg["selling_pool_inr"] = cap if car1_sell_enabled else 0.0
            cfg["gamma_pool_inr"] = cap
            cfg["gamma_budget_inr"] = bgt
            cfg["gamma_sl_pct"] = 18.0
            cfg["gamma_max_shots_day"] = max_e
            cfg["max_auto_trades_per_day"] = max_e
            cfg["gamma_cooldown_sec"] = 60.0
            cfg["live_cooldown_sec"] = 45
            cfg["square_off_hhmm"] = str(square_off_hhmm)
            cfg["daily_profit_goal"] = max(0.0, round(float(daily_goal), 2))
            cfg["max_daily_loss"] = round(float(max_daily_loss), 2)
            cfg["day_ratchet_enabled"] = False
            cfg["day_profit_peak_inr"] = 0.0
            cfg["day_ratchet_floor_inr"] = 0.0
            cfg["day_milestone_tier"] = 0
            cfg["custom_goal_lock"] = True
            if hasattr(self, "f1_telemetry") and isinstance(self.f1_telemetry, dict):
                self.f1_telemetry["enabled"] = True
                self.f1_telemetry["car1_sell_enabled"] = bool(car1_sell_enabled)
                self.f1_telemetry["car1_status"] = "OFFLINE (USER OFF)" if not car1_sell_enabled else "SCAN SELL"
            g_str = "UNLIMITED (∞)" if cfg["daily_profit_goal"] <= 0.0 else f"+Rs.{cfg['daily_profit_goal']:,.0f}"
            idx_lbl = "NIFTY ONLY" if gamma_nifty_only else "SENSEX+NIFTY"
            brk_lbl = "NO-BRAKES CLEAN" if gamma_no_brakes else "FILTERED"
            self._log_signal_locked(
                f"⚡ CLEAN GAMMA 50K [{brk_lbl}] -> Cap Rs.{cap:,.0f} | Max-Lot Rs.{bgt:,.0f} (96% eff) | "
                f"Car #1={'ON' if car1_sell_enabled else 'OFFLINE'} | Goal {g_str} | "
                f"SL -Rs.{cfg['max_daily_loss']:,.0f} | {max_e} Shots | {idx_lbl} | Till {square_off_hhmm} IST"
            )
            self._save_state_locked()
            return self.get_snapshot_locked()

    def configure_gamma_25k_expiry(
        self,
        reset_trades: bool = True,
        capital: float = 25000.0,
        budget_inr: float = 20000.0,
        max_entries: int = 50,
    ) -> dict:
        """NIFTY Expiry Special: Rs.25,000 Capital, Rs.20,000 Max-Lot Gamma Blast, T1->T2 Profit Run, 50 Entries, Till 15:25."""
        cap = max(10000.0, round(float(capital), 2))
        bgt = max(2000.0, min(cap, round(float(budget_inr), 2)))
        max_e = max(10, min(100, int(max_entries)))
        with self.lock:
            if reset_trades:
                self._reset_state_preserving_audit_locked(bool(self.state.get("demo_mode", False)), keep_sym="NIFTY")
                self.state["cash"] = cap
            else:
                realized = float(self.state.get("realized_pnl", 0.0))
                open_pos = self.state.get("open_position")
                locked_cost = float(open_pos["cost"]) if open_pos else 0.0
                self.state["cash"] = round(cap + realized - locked_cost, 2)
            self.state["active_symbol"] = "NIFTY"
            self.state["starting_capital"] = cap
            self.state["strategy_mode"] = "GAMMA_BLAST"
            cfg = self.state["config"]
            cfg["gamma_blast_enabled"] = True
            cfg["gamma_nifty_only"] = True
            cfg["auto_index_switch"] = False
            cfg["f1_team_enabled"] = False
            cfg["car1_sell_enabled"] = False
            cfg["selling_pool_inr"] = 0.0
            cfg["gamma_pool_inr"] = cap
            cfg["gamma_budget_inr"] = bgt
            cfg["gamma_sl_pct"] = 18.0
            cfg["gamma_max_shots_day"] = max_e
            cfg["max_auto_trades_per_day"] = max_e
            cfg["gamma_cooldown_sec"] = 60.0
            cfg["live_cooldown_sec"] = 45
            cfg["square_off_hhmm"] = "15:25"
            cfg["daily_profit_goal"] = 50000.0
            cfg["max_daily_loss"] = 12500.0
            cfg["day_ratchet_enabled"] = False
            cfg["custom_goal_lock"] = True
            self._log_signal_locked(
                f"⚡ NIFTY EXPIRY GAMMA -> Cap Rs.{cap:,.0f} | Max-Lot Budget Rs.{bgt:,.0f} | {max_e} Entries | NIFTY ONLY | Till 15:25 IST"
            )
            self._save_state_locked()
            return self.get_snapshot_locked()

    def configure_one_lakh_pro(
        self,
        reset_trades: bool = True,
        capital: float = 100000.0,
        gamma_pool: float = 25000.0,
        gamma_shot_budget: float = 20000.0,
        daily_goal: float = 25000.0,
        max_daily_loss: float = 15000.0,
        max_entries: int = 50,
        auto_index_switch: bool = True,
        f1_team_enabled: bool = True,
        gamma_nifty_only: bool = True,
        square_off_hhmm: str = "15:25",
        gamma_max_shots_day: Optional[int] = None,
    ) -> dict:
        """Weekly Rs.1,00,000 F1 Multi-Agent Team: Car #1 Sell (75k) + Car #2 Buy/Gamma (25k) + Agent #3 Race Engineer."""
        cap = max(75000.0, round(float(capital), 2))
        g_pool = max(5000.0, min(cap * 0.5, round(float(gamma_pool), 2)))
        s_pool = round(cap - g_pool, 2)
        g_shot = max(2000.0, min(g_pool, round(float(gamma_shot_budget), 2)))
        entries = max(6, min(100, int(max_entries)))
        with self.lock:
            if reset_trades:
                keep_sym = self.state.get("active_symbol", "NIFTY")
                keep_demo = self.state.get("demo_mode", False)
                self._reset_state_preserving_audit_locked(keep_demo, keep_sym=keep_sym)
                self.state["cash"] = cap
            else:
                realized = float(self.state.get("realized_pnl", 0.0))
                locked_cost = sum(float(self.state[k]["cost"]) for k in ("open_position", "open_position_2") if self.state.get(k))
                self.state["cash"] = round(cap + realized - locked_cost, 2)
            self.state["starting_capital"] = cap
            self.state["strategy_mode"] = "AGY_QUANT"
            cfg = self.state["config"]
            cfg["selling_pool_inr"] = s_pool
            cfg["gamma_pool_inr"] = g_pool
            cfg["gamma_budget_inr"] = g_shot
            cfg["gamma_sl_pct"] = 18.0
            cfg["gamma_blast_enabled"] = True
            cfg["gamma_nifty_only"] = bool(gamma_nifty_only)
            cfg["gamma_max_shots_day"] = int(gamma_max_shots_day or entries)
            cfg["gamma_cooldown_sec"] = 60.0
            cfg["square_off_hhmm"] = str(square_off_hhmm)
            cfg["auto_compounding"] = True
            cfg["goal_rotation_enabled"] = True
            cfg["day_ratchet_enabled"] = True
            cfg["day_profit_peak_inr"] = 0.0
            cfg["day_ratchet_floor_inr"] = 0.0
            cfg["day_milestone_tier"] = 0
            cfg["day_ratchet_date"] = datetime.now().strftime("%Y-%m-%d")
            cfg["auto_index_switch"] = bool(auto_index_switch)
            cfg["f1_team_enabled"] = bool(f1_team_enabled)
            cfg["car1_sell_enabled"] = True
            cfg["trailing_lock_enabled"] = True
            cfg["trailing_lock_trigger_inr"] = 420.0
            cfg["trailing_lock_min_floor_inr"] = 220.0
            cfg["trailing_lock_keep_pct"] = 0.55
            cfg["custom_goal_lock"] = True
            cfg["daily_profit_goal"] = round(float(daily_goal), 2)
            cfg["max_daily_loss"] = round(float(max_daily_loss), 2)
            cfg["max_auto_trades_per_day"] = entries
            cfg["quant_max_entries"] = entries
            cfg["live_cooldown_sec"] = 45
            cfg["fast_rotate_cooldown_sec"] = 5.0
            cfg["safe_75k_tp_inr"] = 1250.0
            cfg["safe_75k_sl_inr"] = 950.0
            self.recalculate_compounding_locked()
            self._log_signal_locked(
                f"🏁 F1 1L PRO -> Cap Rs.{cap:,.0f} (Car1 Sell Rs.{s_pool:,.0f} + Car2 Buy/Gamma Rs.{g_pool:,.0f}) | "
                f"Goal +Rs.{cfg['daily_profit_goal']:,.0f} | Max Loss -Rs.{cfg['max_daily_loss']:,.0f} | F1 Engineer={'ON' if f1_team_enabled else 'OFF'}"
            )
            self._save_state_locked()
            return self.get_snapshot_locked()

    def _refresh_next_expiry_async(self, symbol: str) -> None:
        sahi_on = is_sahi_configured()
        if self._next_exp_fetching or (not sahi_on and not self.consumer_key):
            return
        self._next_exp_fetching = True

        def _worker() -> None:
            try:
                if sahi_on:
                    res = fetch_sahi_next_expiry_option_chain(symbol)
                else:
                    from kotak_footprint_live import fetch_next_expiry_option_chain

                    res = fetch_next_expiry_option_chain(self.consumer_key, symbol)
                with self.lock:
                    if res:
                        self.next_expiry_chains[symbol] = res
                    self.next_exp_ts[symbol] = time.time()
            except Exception:
                pass
            finally:
                self._next_exp_fetching = False

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_mtf_async(self, symbol: str) -> None:
        if self._mtf_fetching:
            return
        self._mtf_fetching = True

        def _worker() -> None:
            try:
                from morning_briefing import fetch_mtf_trend

                res = fetch_mtf_trend(symbol)
                with self.lock:
                    self.mtf_trends[symbol] = res
                    self.mtf_ts[symbol] = time.time()
            except Exception:
                pass
            finally:
                self._mtf_fetching = False

        threading.Thread(target=_worker, daemon=True).start()

    def run_backtest(
        self, symbol: Optional[str] = None, strategy: Optional[str] = None, max_entries: Optional[int] = None
    ) -> Dict[str, Any]:
        """Execute 1-month (~20+ session) replay backtest for SAFE_75K or AGY_QUANT with real Kotak charges."""
        sym = "SENSEX" if symbol and "SENSEX" in symbol.upper() else self.state.get("active_symbol", "NIFTY")
        cur_strat = str(strategy or self.state.get("strategy_mode", "SAFE_75K")).upper()
        if cur_strat in ("GAMMA_BLAST", "GAMMA"):
            strat = "GAMMA_BLAST"
        elif cur_strat in ("AGY_QUANT", "QUANT"):
            strat = "AGY_QUANT"
        else:
            strat = "SAFE_75K"
        from backtest_engine import run_safe75k_backtest

        res = run_safe75k_backtest(sym, strategy=strat, max_entries_override=max_entries)
        with self.lock:
            self.latest_backtest[sym] = res
            self._log_signal_locked(f"30D {strat} BACKTEST ({sym}): Net Rs.{res['net_profit']:+,.0f} | Win {res['win_rate']}% ({res['green_days']}/{res['days_tested']}d)")
            self._save_state_locked()
        return res

    @staticmethod
    def _summarize_trade_bucket(bucket: List[dict]) -> Dict[str, Any]:
        n = len(bucket)
        wins = sum(1 for t in bucket if float(t.get("pnl", 0.0)) > 0)
        net_pnl = round(sum(float(t.get("pnl", 0.0)) for t in bucket), 2)
        charges = round(sum(float(t.get("charges", 0.0)) for t in bucket), 2)
        gross = round(sum(float(t.get("gross_pnl", t.get("pnl", 0.0))) for t in bucket), 2)
        return {
            "trades": n,
            "wins": wins,
            "win_rate": round((wins / n) * 100.0, 1) if n else 0.0,
            "gross_pnl": gross,
            "charges": charges,
            "net_pnl": net_pnl,
        }

    def get_scorecard_locked(self) -> Dict[str, Any]:
        """Compute Weekly (7d), Monthly (30d), and Strategy-wise Accuracy Scorecard."""
        closed = list(self.state.get("closed_trades", []))
        now_dt = datetime.now()
        cut_7 = (now_dt - timedelta(days=7)).strftime("%Y-%m-%d")
        cut_30 = (now_dt - timedelta(days=30)).strftime("%Y-%m-%d")

        weekly_trades = [t for t in closed if str(t.get("date", "")) >= cut_7]
        monthly_trades = [t for t in closed if str(t.get("date", "")) >= cut_30]

        by_type: Dict[str, List[dict]] = {}
        for t in monthly_trades:
            c = str(t.get("contract", ""))
            tag = (
                "IRON_FLY" if "IRON FLY" in c else
                "DEBIT_SPREAD" if "DEBIT" in c else
                "CALENDAR" if "CALENDAR" in c else
                "STRADDLE" if "STRADDLE" in c else
                "CONDOR" if "CONDOR" in c else
                "SMART_SPREAD" if "SMART SPREAD" in c else
                "SPREAD" if "SPREAD" in c else "BUY_OPTION"
            )
            by_type.setdefault(tag, []).append(t)

        return {
            "weekly": self._summarize_trade_bucket(weekly_trades),
            "monthly": self._summarize_trade_bucket(monthly_trades),
            "by_strategy": {k: self._summarize_trade_bucket(v) for k, v in by_type.items()},
        }

    def export_scorecard_csv(self) -> str:
        """Export trade-level Accuracy Scorecard & Reset-Safe Daily Audit Ledger as CSV."""
        with self.lock:
            closed = list(self.state.get("closed_trades", []))
            audit = list(self.state.get("audit_trades", []))
            sc = self.get_scorecard_locked()
        today = datetime.now().strftime("%Y-%m-%d")
        audit_today = [t for t in audit if str(t.get("date", "")) == today]
        au_summary = self._summarize_trade_bucket(audit_today)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["SECTION", "PERIOD_OR_ID", "DATE", "SYMBOL", "CONTRACT", "QTY", "ENTRY", "EXIT", "GROSS_PNL", "KOTAK_CHARGES", "NET_PNL", "EXIT_REASON", "MODE"])
        w.writerow(["SUMMARY", "WEEKLY_7D", "-", "-", f"WinRate {sc['weekly']['win_rate']}% ({sc['weekly']['wins']}/{sc['weekly']['trades']})", "-", "-", "-", sc["weekly"]["gross_pnl"], sc["weekly"]["charges"], sc["weekly"]["net_pnl"], "-", "-"])
        w.writerow(["SUMMARY", "MONTHLY_30D", "-", "-", f"WinRate {sc['monthly']['win_rate']}% ({sc['monthly']['wins']}/{sc['monthly']['trades']})", "-", "-", "-", sc["monthly"]["gross_pnl"], sc["monthly"]["charges"], sc["monthly"]["net_pnl"], "-", "-"])
        if audit_today:
            w.writerow(["SUMMARY", "ALL_DAY_AUDIT", today, "-", f"WinRate {au_summary['win_rate']}% ({au_summary['wins']}/{au_summary['trades']})", "-", "-", "-", au_summary["gross_pnl"], au_summary["charges"], au_summary["net_pnl"], "RESET_SAFE", "-"])
        seen_ids = set()
        for sec, rows in (("TRADE", closed), ("AUDIT_RESET_SAFE", audit_today)):
            for t in rows:
                tid = str(t.get("id", ""))
                if sec == "AUDIT_RESET_SAFE" and tid in seen_ids:
                    continue
                seen_ids.add(tid)
                w.writerow([
                    sec,
                    tid,
                    t.get("date", ""),
                    t.get("symbol", ""),
                    t.get("contract", ""),
                    t.get("qty", ""),
                    t.get("entry_ltp", ""),
                    t.get("exit_ltp", ""),
                    t.get("gross_pnl", t.get("pnl", 0.0)),
                    t.get("charges", 0.0),
                    t.get("pnl", 0.0),
                    t.get("exit_reason", ""),
                    t.get("mode", ""),
                ])
        return buf.getvalue()

    def _build_pro_desk_locked(
        self, sym: str, chain: Optional[dict], inst: dict, spot_now: float, vwap_val: float, daily_pnl: float
    ) -> Dict[str, Any]:
        try:
            from pro_agent_desk import evaluate_ten_skill_desk

            cfg = self.state.get("config", {})
            z_sc = self._compute_spot_zscore_locked(sym, spot_now, vwap_val) if spot_now > 0 else 0.0
            vix_val = float((self.market_ticker.get("VIX") or {}).get("ltp") or 13.5)
            q3 = (getattr(self, "latest_q3", {}) or {}).get(sym) or {}
            return evaluate_ten_skill_desk(
                sym,
                chain,
                q3,
                inst,
                spot_now=spot_now,
                vwap=vwap_val,
                z_score=z_sc,
                vix_val=vix_val,
                starting_capital=float(self.state.get("starting_capital", 10000.0)),
                daily_pnl=daily_pnl,
                lot_mode=str(cfg.get("lot_mode", "AS_PER_CAPITAL")),
                strike_type=str(cfg.get("strike_type", "ATM")),
                closed_trades_today=self._trades_today_locked(),
            )
        except Exception:
            return {"desk_version": "10-SKILL-PRO", "passed": 0, "total": 10, "kill_switch": False, "skills": []}

    def get_snapshot(self) -> dict:
        with self.lock:
            return self.get_snapshot_locked()

    def get_snapshot_locked(self) -> dict:
        sym = self.state.get("active_symbol", "NIFTY")
        closed = self.state.get("closed_trades", [])
        wins = sum(1 for t in closed if float(t.get("pnl", 0.0)) > 0)
        win_rate = round((wins / len(closed)) * 100.0, 1) if closed else 0.0
        pos = self.state.get("open_position")
        pos2 = self.state.get("open_position_2")
        unrel1 = float(pos.get("unrealized_pnl", 0.0)) if pos else 0.0
        unrel2 = float(pos2.get("unrealized_pnl", 0.0)) if pos2 else 0.0
        unrealized = unrel1 + unrel2
        locked_all = (float(pos["cost"]) if pos else 0.0) + (float(pos2["cost"]) if pos2 else 0.0)
        equity = round(float(self.state["cash"]) + locked_all + unrealized, 2)
        daily_pnl = self._daily_realized_pnl_locked()
        goal = float(self.state["config"].get("daily_profit_goal", 6000.0))

        m = self.state.get("metrics", {})
        uptime_sec = int(max(0, time.time() - self.started_ts))
        chain = self.latest_chains.get(sym)
        spot_now = float(chain.get("spotLtp") or 0.0) if chain else 0.0
        vwap_val = float(self.vwap_acc[sym]["val"] or spot_now)
        vwap_bias = "ABOVE" if (vwap_val > 0 and spot_now >= vwap_val) else ("BELOW" if vwap_val > 0 else "--")

        return {
            "paper_only": True,
            "active_symbol": sym,
            "strategy_mode": self.state.get("strategy_mode", "HYBRID"),
            "gamma_blast_enabled": bool(self.state.get("config", {}).get("gamma_blast_enabled", False)),
            "vix14_safeguard_enabled": bool(self.state.get("config", {}).get("vix14_safeguard_enabled", False)),
            "car1_sell_enabled": bool(self.state.get("config", {}).get("car1_sell_enabled", True)),
            "lot_size": self.lot_sizes[sym],
            "lot_sizes": self.lot_sizes,
            "auto_trade_enabled": bool(self.state.get("auto_trade_enabled", False)),
            "demo_mode": bool(self.state.get("demo_mode", False)),
            "feed_status": self.feed_status,
            "last_decision": self.last_decision,
            "vwap": vwap_val,
            "vwap_bias": vwap_bias,
            "agent": {
                "running": bool(self.state.get("auto_trade_enabled", False)),
                "phase": self.agent_phase,
                "last_scan_at": self.last_scan_at,
                "uptime_sec": uptime_sec,
                "scans_total": int(m.get("scans_total", 0)),
                "signals_detected": int(m.get("signals_detected", 0)),
                "entries_executed": int(m.get("entries_executed", 0)),
                "auto_entries": int(m.get("auto_entries", 0)),
                "manual_entries": int(m.get("manual_entries", 0)),
                "skipped_signals": int(m.get("skipped_signals", 0)),
                "t1_hits": int(m.get("t1_hits", 0)),
                "t2_hits": int(m.get("t2_hits", 0)),
                "sl_hits": int(m.get("sl_hits", 0)),
                "last_skip_reason": m.get("last_skip_reason", "--"),
            },
            "telegram": self.notifier.get_summary(),
            "wallet": {
                "starting_capital": self.state["starting_capital"],
                "cash": self.state["cash"],
                "equity": equity,
                "realized_pnl": self.state["realized_pnl"],
                "unrealized_pnl": round(unrealized, 2),
                "daily_realized_pnl": daily_pnl,
                "daily_gross_pnl": round(sum(float(t.get("gross_pnl", t.get("pnl", 0.0))) for t in self._trades_today_locked()), 2),
                "daily_charges": round(sum(float(t.get("charges", 0.0)) for t in self._trades_today_locked()), 2),
                "daily_profit_goal": goal,
                "daily_goal_unlimited": goal <= 0.0,
                "daily_goal_reached": (goal > 0.0 and daily_pnl >= goal),
                "trades_today": len(self._trades_today_locked()),
                "total_trades": len(closed),
                "win_rate": win_rate,
            },
            "opening_range": self.opening_ranges.get(sym),
            "market_ticker": self.market_ticker,
            "mtf_trend": self.mtf_trends.get(sym),
            "institutional_secrets": (inst := self._evaluate_institutional_secrets_locked(sym, chain)),
            "quant_regime": (
                lambda z_now: (
                    lambda conv_now: {
                        "z_score": z_now,
                        "conviction_score": conv_now["score"],
                        "conviction_verdict": conv_now["verdict"],
                        "velocity_1t": conv_now["velocity_1t"],
                        "velocity_3t": conv_now["velocity_3t"],
                        "vix": float((self.market_ticker.get("VIX") or {}).get("ltp") or 0.0),
                        "next_expiry": (self.next_expiry_chains.get(sym) or {}).get("expiry"),
                        "open_pop_pct": self._compute_pop_pct(sym, chain, pos, float(inst.get("atm_iv_pct") or 1.1)) if pos else 0.0,
                    }
                )(self._compute_quant_conviction_locked(sym, chain, spot_now, vwap_val, z_now, inst))
            )(self._compute_spot_zscore_locked(sym, spot_now, vwap_val)),
            "chains_summary": {
                k: {
                    "spotLtp": float((self.latest_chains.get(k) or {}).get("spotLtp") or 0.0),
                    "maxPain": int((self.latest_chains.get(k) or {}).get("maxPain") or 0),
                    "pcr": float((self.latest_chains.get(k) or {}).get("pcr") or 0.0),
                    "expiry": (self.latest_chains.get(k) or {}).get("expiry", "--"),
                    "strikes_count": len((self.latest_chains.get(k) or {}).get("strikes") or []),
                }
                for k in ("NIFTY", "SENSEX")
            },
            "scorecard": self.get_scorecard_locked(),
            "compounding": self._compounding_status_locked(),
            "gap_shield": self._evaluate_gap_expiry_shield_locked(sym),
            "persistence": {
                "storage_dir": str(STORAGE_DIR),
                "volume_mounted": STORAGE_DIR != BASE_DIR,
            },
            "recorder": {
                "enabled": bool(self.state.get("config", {}).get("chain_recorder_enabled", True)),
                "frames_today": int(getattr(self, "recorded_frames_today", 0)),
                "file": str(CHAIN_HISTORY_FILE),
            },
            "realistic_execution_match": bool(self.state.get("config", {}).get("realistic_execution_match", True)),
            "latest_backtest": self.latest_backtest.get(sym),
            "kotak_ws": self.kotak_bridge.get_status(demo_mode=bool(self.state.get("demo_mode", False))) if hasattr(self, "kotak_bridge") else {},
            "sahi_status": get_sahi_status(demo_mode=bool(self.state.get("demo_mode", False))),
            "sahi_funds": get_sahi_funds() if not self.state.get("demo_mode", False) else {"ok": False, "demo": True},
            "sahi_orders": get_sahi_orders() if not self.state.get("demo_mode", False) else [],
            "pro_desk": self._build_pro_desk_locked(sym, chain, inst, spot_now, vwap_val, daily_pnl),
            "config": self.state["config"],
            "open_position": pos,
            "open_position_2": pos2,
            "f1_telemetry": self.f1_telemetry,
            "quantum_gamma": self._build_quantum_gamma_telemetry_locked(equity),
            "closed_trades": closed[:50],
            "signal_logs": self.state.get("signal_logs", [])[:15],
            "chain": self.latest_chains.get(sym),
            "morning_briefing": self.morning_briefings.get(sym),
            "spot_history": list(self.spot_histories[sym])[-120:],
        }

    def _build_quantum_gamma_telemetry_locked(self, equity: float) -> Dict[str, Any]:
        """Build live trigger levels, Quantum Conviction, AUTO vs MANUAL split, cooldown & equity curve for dashboard."""
        cfg = self.state.get("config", {})
        vix_val = float((self.market_ticker.get("VIX") or {}).get("ltp") or 14.5)
        now_ep = time.time()
        last_g_ts = float(getattr(self, "last_gamma_exit_ts", 0.0) or 0.0)
        base_cd = 10.0 if self.state.get("demo_mode") else float(cfg.get("gamma_cooldown_sec", 60.0))
        cooldown_rem = int(max(0.0, base_cd - (now_ep - last_g_ts))) if last_g_ts > 0.0 else 0

        indices: Dict[str, Any] = {}
        latest_tick_ts = 0.0
        for s in ("SENSEX", "NIFTY"):
            ch_s = self.latest_chains.get(s) or {}
            sp = float(ch_s.get("spotLtp") or (self.market_ticker.get(s) or {}).get("ltp") or 0.0)
            vw = float(self.vwap_acc[s]["val"] or sp)
            hist_s = list(self.spot_histories.get(s, []))
            if hist_s:
                latest_tick_ts = max(latest_tick_ts, float(hist_s[-1].get("ts") or 0.0))
            mini_pts = [float(x["spot"]) for x in hist_s[:-1] if (now_ep - float(x.get("ts") or 0.0)) <= 240.0]
            if len(mini_pts) < 4:
                mini_pts = [float(x["spot"]) for x in hist_s[-10:-1]] or ([sp] if sp > 0 else [])
            hi_w = max(mini_pts) if mini_pts else sp
            lo_w = min(mini_pts) if mini_pts else sp
            brk_edge = (5.0 if vix_val < 14.5 else 7.0) if s == "NIFTY" else (18.0 if vix_val < 14.5 else 25.0)
            ce_trig = round(hi_w + brk_edge, 1) if hi_w > 0 else 0.0
            pe_trig = round(lo_w - brk_edge, 1) if lo_w > 0 else 0.0
            z_s = self._compute_spot_zscore_locked(s, sp, vw) if sp > 0 else 0.0
            inst_s = self._evaluate_institutional_secrets_locked(s, ch_s if ch_s else None)
            conv_s = self._compute_quant_conviction_locked(s, ch_s if ch_s else None, sp, vw, z_s, inst_s)
            tk_s = self.market_ticker.get(s) or {}
            prev_bgt = float(cfg.get("gamma_budget_inr", self.state.get("starting_capital", 100000.0)))
            prev_cash = max(float(self.state.get("cash", 0.0)), prev_bgt)
            est_ce = self._pick_gamma_blast_strike(s, ch_s, "CE", prev_cash, budget=prev_bgt, quant_score=int(conv_s["score"])) if (ch_s and ch_s.get("strikes")) else None
            est_pe = self._pick_gamma_blast_strike(s, ch_s, "PE", prev_cash, budget=prev_bgt, quant_score=int(conv_s["score"])) if (ch_s and ch_s.get("strikes")) else None
            step_s = SYMBOL_SPECS[s]["strike_step"]
            atm_k = int(round(sp / step_s) * step_s) if sp > 0 else 0
            atm_row = next((r for r in (ch_s.get("strikes") or []) if int(r.get("strike") or 0) == atm_k), None) if atm_k else None
            atm_straddle = round(float(atm_row.get("callLtp") or 0.0) + float(atm_row.get("putLtp") or 0.0), 1) if atm_row else 0.0
            vix_exp_move = int(round(sp * (vix_val / 100.0) / math.sqrt(252.0))) if sp > 0 else 0
            # Supply / Demand Zone preview (15m CVD snapshot -> Morning Briefing -> Live OI Wall fallback)
            sup_zone_txt, dem_zone_txt, zone_src = "--", "--", ""
            last_cvd = getattr(self, "last_cvd_snapshot", None) or {}
            if last_cvd.get("symbol") == s and last_cvd.get("supply_zone") and last_cvd.get("demand_zone"):
                sup_zone_txt = str(last_cvd["supply_zone"]).replace("-", "–")
                dem_zone_txt = str(last_cvd["demand_zone"]).replace("-", "–")
                zone_src = "15M"
            else:
                mb_lv = (self.morning_briefings.get(s) or {}).get("levels") or {}
                if mb_lv.get("minor_resistance") and mb_lv.get("minor_support"):
                    sup_zone_txt = f"{int(round(float(mb_lv['minor_resistance'])))}–{int(round(float(mb_lv.get('minor_resistance_high') or mb_lv['minor_resistance'])))}"
                    dem_zone_txt = f"{int(round(float(mb_lv.get('minor_support_low') or mb_lv['minor_support'])))}–{int(round(float(mb_lv['minor_support'])))}"
                    zone_src = "BRIEF"
                elif ch_s.get("maxCallOiStrike") and ch_s.get("maxPutOiStrike"):
                    zw = 50 if s == "SENSEX" else 20
                    cw_z = int(ch_s["maxCallOiStrike"])
                    pw_z = int(ch_s["maxPutOiStrike"])
                    sup_zone_txt = f"{cw_z - zw}–{cw_z + zw}"
                    dem_zone_txt = f"{pw_z - zw}–{pw_z + zw}"
                    zone_src = "OI WALL"
            indices[s] = {
                "spot": round(sp, 2),
                "chg": round(float(tk_s.get("chg") or 0.0), 2),
                "pct": round(float(tk_s.get("pct") or 0.0), 2),
                "vwap": round(vw, 2),
                "ce_trigger": ce_trig,
                "pe_trigger": pe_trig,
                "ce_dist": round(ce_trig - sp, 1) if (ce_trig > 0 and sp > 0) else 0.0,
                "pe_dist": round(sp - pe_trig, 1) if (pe_trig > 0 and sp > 0) else 0.0,
                "above_vwap": sp > vw if vw > 0 else False,
                "z_score": z_s,
                "conviction_score": int(conv_s["score"]),
                "conviction_verdict": conv_s["verdict"],
                "direction": conv_s["direction"],
                "velocity_1t": conv_s["velocity_1t"],
                "velocity_3t": conv_s["velocity_3t"],
                "pcr": float(ch_s.get("pcr") or 0.0),
                "max_pain": int(ch_s.get("maxPain") or 0),
                "expiry": ch_s.get("expiry", "--"),
                "brk_edge": brk_edge,
                "window_ticks": len(mini_pts),
                "est_ce_strike": est_ce[0] if est_ce else 0,
                "est_ce_ltp": est_ce[1] if est_ce else 0.0,
                "est_ce_lots": est_ce[3] if est_ce else 0,
                "est_pe_strike": est_pe[0] if est_pe else 0,
                "est_pe_ltp": est_pe[1] if est_pe else 0.0,
                "est_pe_lots": est_pe[3] if est_pe else 0,
                "atm_straddle": atm_straddle,
                "vix_exp_move": vix_exp_move,
                "supply_zone": sup_zone_txt,
                "demand_zone": dem_zone_txt,
                "zone_src": zone_src,
            }

        today_trades = list(self._trades_today_locked())
        auto_t = [t for t in today_trades if str(t.get("mode", "")).upper() == "AUTO"]
        man_t = [t for t in today_trades if str(t.get("mode", "")).upper() != "AUTO"]
        auto_shots = len({str(t.get("id", "")).split("-T1")[0] for t in auto_t if str(t.get("id", ""))})
        start_cap = float(self.state.get("starting_capital", 100000.0))
        curve = [{"t": "09:15", "v": round(start_cap, 2)}]
        run_cap = start_cap
        for tr in reversed(today_trades):
            run_cap = round(run_cap + float(tr.get("pnl", 0.0)), 2)
            curve.append({"t": str(tr.get("exit_time", ""))[:5], "v": run_cap})
        curve.append({"t": "NOW", "v": round(equity, 2)})

        q3_map: Dict[str, Any] = {}
        try:
            from quantum_v3 import compute_quantum_v3_snapshot

            q3_mode = str(cfg.get("quant_v3_mode", "ACTIVE")).upper()
            q3_now = datetime.now()
            for s in ("SENSEX", "NIFTY"):
                ch_s = self.latest_chains.get(s) or {}
                idx_d = indices.get(s) or {}
                q3_map[s] = compute_quantum_v3_snapshot(
                    symbol=s,
                    chain=ch_s,
                    spot_history=list(self.spot_histories.get(s, [])),
                    vwap_now=float(idx_d.get("vwap") or 0.0),
                    vix_pct=vix_val,
                    v2_score=int(idx_d.get("conviction_score") or 0),
                    v2_direction=str(idx_d.get("direction") or "BULL"),
                    z_score=float(idx_d.get("z_score") or 0.0),
                    iv_tracker=getattr(self, "iv_tracker_v3", None),
                    chain_history_path=CHAIN_HISTORY_FILE,
                    now_dt=q3_now,
                    mode=q3_mode,
                )
        except Exception:
            q3_map = {}

        return {
            "quant_buy_enabled": bool(cfg.get("quant_buy_enabled", False)),
            "quant_v3_mode": str(cfg.get("quant_v3_mode", "ACTIVE")).upper(),
            "execution_mode": str(cfg.get("execution_mode", "PAPER")).upper(),
            "quantum_v3": q3_map,
            "no_brakes": bool(cfg.get("gamma_no_brakes", False)),
            "sensex_only": bool(cfg.get("gamma_sensex_only", False)),
            "nifty_only": bool(cfg.get("gamma_nifty_only", False)),
            "strike_mode": str(cfg.get("gamma_strike_mode", "ATM")).upper(),
            "start_hhmmss": str(cfg.get("gamma_start_hhmmss", "09:16:30")),
            "disable_daily_loss_lock": bool(cfg.get("disable_daily_loss_lock", False)),
            "cooldown_rem_sec": cooldown_rem,
            "last_tick_age_sec": int(max(0.0, now_ep - latest_tick_ts)) if latest_tick_ts > 0 else 0,
            "gamma_status": str(getattr(self, "last_gamma_status", "SCANNING")),
            "indices": indices,
            "auto_pnl": round(sum(float(t.get("pnl", 0.0)) for t in auto_t), 2),
            "auto_trades": len(auto_t),
            "auto_shots": auto_shots,
            "auto_wins": sum(1 for t in auto_t if float(t.get("pnl", 0.0)) > 0),
            "manual_pnl": round(sum(float(t.get("pnl", 0.0)) for t in man_t), 2),
            "manual_trades": len(man_t),
            "manual_wins": sum(1 for t in man_t if float(t.get("pnl", 0.0)) > 0),
            "equity_curve": curve,
            "peak_equity": round(max(p["v"] for p in curve), 2),
            "low_equity": round(min(p["v"] for p in curve), 2),
        }
