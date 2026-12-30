"""Verification suite for auto_healthcheck, telegram_notifier, paper_engine, and paper_server."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import auto_healthcheck
import paper_engine
import paper_server
from telegram_notifier import TelegramNotifier


def test_healthcheck_and_lot_sizes() -> None:
    report = auto_healthcheck.run_healthcheck(auto_fix=True, check_api=False)
    assert report["ready"] is True, f"Healthcheck failed: {report}"
    names = {c["name"] for c in report["checks"]}
    assert "telegram" in names
    lots = paper_engine.resolve_lot_sizes()
    assert lots["NIFTY"] == 65, f"Expected NIFTY lot 65, got {lots}"
    assert lots["SENSEX"] == 20, f"Expected SENSEX lot 20, got {lots}"

    from datetime import datetime
    assert paper_engine.PaperTradeEngine.is_live_market_open(datetime(2026, 12, 11, 7, 35)) is False
    assert paper_engine.PaperTradeEngine.is_live_market_open(datetime(2026, 12, 11, 9, 16)) is True
    assert paper_engine.PaperTradeEngine.is_live_market_open(datetime(2026, 12, 12, 11, 0)) is False


def test_t1_t2_daily_goal_and_telegram_alerts() -> None:
    orig_state = paper_engine.STATE_FILE
    orig_csv = paper_engine.TRADES_CSV
    orig_tok = os.environ.get("TELEGRAM_BOT_TOKEN")
    orig_cid = os.environ.get("TELEGRAM_CHAT_ID")
    sent_msgs = []

    def fake_send(token: str, chat_id: str, text: str):
        sent_msgs.append(text)
        return True, "OK"

    try:
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "999999"
        notifier = TelegramNotifier(sender_fn=fake_send)

        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "paper_state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "paper_trades.csv"

            eng = paper_engine.PaperTradeEngine(demo_mode=True, notifier=notifier)
            eng.state["config"]["daily_profit_goal"] = 2000.0
            eng.poll_once()

            # Force a synthetic 2-lot BUY_OPTION entry cleanly at Rs.100 (cost Rs.13,000 for 2 NIFTY lots)
            with eng.lock:
                ok, _ = eng._open_buy_position_locked("NIFTY", 26000, "CE", 100.0, 130, 2, "Unit Test T1/T2", "AUTO")
                assert ok
                chain_t1 = {"spotLtp": 26050.0, "strikes": [{"strike": 26000, "callLtp": 122.0, "putLtp": 25.0}]}
                eng._update_open_position_locked(chain_t1, "NIFTY")
                snap1 = eng.get_snapshot_locked()
                assert snap1["open_position"]["t1_hit"] is True
                assert snap1["open_position"]["qty"] == 65  # Half booked at T1

                chain_t2 = {"spotLtp": 26120.0, "strikes": [{"strike": 26000, "callLtp": 148.0, "putLtp": 10.0}]}
                eng._update_open_position_locked(chain_t2, "NIFTY")
                snap2 = eng.get_snapshot_locked()
                assert snap2["open_position"] is None
                assert snap2["wallet"]["daily_goal_reached"] is True
                assert snap2["agent"]["scans_total"] >= 1
                assert snap2["agent"]["entries_executed"] >= 1
                assert snap2["agent"]["t1_hits"] == 1
                assert snap2["agent"]["t2_hits"] == 1

            status_txt = paper_server.handle_telegram_command(eng, "http://10.0.0.5:8787", "/status")
            assert "Executed:" in status_txt and "http://10.0.0.5:8787" in status_txt
            trades_txt = paper_server.handle_telegram_command(eng, "http://10.0.0.5:8787", "/trades")
            assert "NIFTY 26000 CE" in trades_txt

            time_wait = 0
            while len(sent_msgs) < 4 and time_wait < 20:
                import time
                time.sleep(0.05)
                time_wait += 1

            joined = "\n---\n".join(sent_msgs)
            assert "PAPER ENTRY" in joined, f"Missing entry alert: {sent_msgs}"
            assert "TARGET 1 HIT" in joined, f"Missing T1 alert: {sent_msgs}"
            assert "TARGET_2_HIT" in joined, f"Missing T2 alert: {sent_msgs}"
            assert "DAILY PROFIT GOAL REACHED" in joined, f"Missing Goal alert: {sent_msgs}"
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv
        if orig_tok is None:
            os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        else:
            os.environ["TELEGRAM_BOT_TOKEN"] = orig_tok
        if orig_cid is None:
            os.environ.pop("TELEGRAM_CHAT_ID", None)
        else:
            os.environ["TELEGRAM_CHAT_ID"] = orig_cid


def test_credit_spread_and_http_endpoints() -> None:
    orig_state = paper_engine.STATE_FILE
    orig_csv = paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "paper_state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "paper_trades.csv"

            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            eng.poll_once()
            urls = {"pc": "http://127.0.0.1:0", "mobile": "http://10.0.0.5:0"}
            server = ThreadingHTTPServer(("127.0.0.1", 0), paper_server.make_handler(eng, urls))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                html = opener.open(base + "/").read().decode("utf-8")
                assert "AGENT · QUANTUM · GAMMA" in html and "BUYING ONLY" in html
                state = json.loads(opener.open(base + "/api/state").read().decode("utf-8"))
                assert state["urls"]["mobile"] == "http://10.0.0.5:0"
                assert state["agent"]["scans_total"] >= 1

                # Test Hedged Credit Spread manual order via HTTP
                req = urllib.request.Request(
                    base + "/api/order",
                    data=json.dumps({"opt_type": "PE", "kind": "CREDIT_SPREAD"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                sp_res = json.loads(opener.open(req).read().decode("utf-8"))
                assert sp_res["ok"] is True, f"Spread failed: {sp_res}"
                assert sp_res["state"]["open_position"]["kind"] == "CREDIT_SPREAD"

                exit_req = urllib.request.Request(base + "/api/exit", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
                exit_res = json.loads(opener.open(exit_req).read().decode("utf-8"))
                assert exit_res["ok"] is True

                # Test Strategy switch to SPREAD & SENSEX
                ctrl_req = urllib.request.Request(
                    base + "/api/control",
                    data=json.dumps({"active_symbol": "SENSEX", "strategy_mode": "SPREAD"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ctrl_res = json.loads(opener.open(ctrl_req).read().decode("utf-8"))
                assert ctrl_res["active_symbol"] == "SENSEX"
                assert ctrl_res["strategy_mode"] == "SPREAD"
                assert ctrl_res["config"]["max_daily_loss"] == 0.0 and ctrl_res["config"]["daily_profit_goal"] == 0.0
                assert ctrl_res["config"]["max_auto_trades_per_day"] == 25
                assert ctrl_res["config"]["live_cooldown_sec"] == 180
                assert ctrl_res["vwap"] > 0

                # Test VWAP Filter: PE blocked when Spot > VWAP, allowed when Spot < VWAP
                with eng.lock:
                    eng.state["active_symbol"] = "NIFTY"
                    eng.state["strategy_mode"] = "BUYING"
                    eng.state["auto_trade_enabled"] = True
                    eng.last_exit_ts = 0.0
                    eng.spot_histories["NIFTY"].clear()
                    for px in (25950.0, 25950.0, 25950.0, 25950.0):
                        eng.spot_histories["NIFTY"].append({"ts": 1, "time": "10:00:00", "spot": px, "vwap": 25900.0})
                    eng.vwap_acc["NIFTY"] = {"num": 25900.0, "den": 1.0, "last_spot": 25935.0, "val": 25900.0}
                    # Spot drops -15 pts (25950 -> 25935) BUT still above VWAP (25900) => must NOT buy PE
                    chain_above = {"spotLtp": 25935.0, "pcr": 0.70, "maxPutOiStrike": 25800, "maxCallOiStrike": 26100, "strikes": [{"strike": 25950, "putLtp": 90.0, "callLtp": 110.0}]}
                    eng._evaluate_auto_signal_locked("NIFTY", chain_above)
                    assert eng.get_snapshot_locked()["open_position"] is None, "PE should be blocked above VWAP!"

                    # Now VWAP is 25960 and Spot drops to 25935 (< VWAP) => must BUY PE
                    eng.vwap_acc["NIFTY"]["val"] = 25960.0
                    eng._evaluate_auto_signal_locked("NIFTY", chain_above)
                    assert eng.get_snapshot_locked()["open_position"] is not None
                    assert eng.get_snapshot_locked()["open_position"]["opt_type"] == "PE"
            finally:
                server.shutdown()
                server.server_close()
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_smart_spread_asymmetric_and_vwap_flip() -> None:
    orig_state = paper_engine.STATE_FILE
    orig_csv = paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "paper_state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "paper_trades.csv"

            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            with eng.lock:
                eng.state["active_symbol"] = "NIFTY"
                eng.state["strategy_mode"] = "SMART_SPREAD"
                eng.state["auto_trade_enabled"] = True
                eng.vwap_acc["NIFTY"] = {"num": 25900.0, "den": 1.0, "last_spot": 25950.0, "val": 25900.0}
                for pcr_v in (0.80, 0.82, 0.85, 0.87):
                    eng.spot_histories["NIFTY"].append({"ts": 1, "time": "10:00:00", "spot": 25950.0, "vwap": 25900.0, "pcr": pcr_v})

                # Rising PCR above VWAP -> opens BULL_PUT SMART_SPREAD (Sell 25900 PE @ 85, Buy 25800 PE @ 45 => credit 40)
                chain_bull = {
                    "spotLtp": 25950.0,
                    "pcr": 0.90,
                    "maxPutOiStrike": 25800,
                    "maxCallOiStrike": 26100,
                    "strikes": [
                        {"strike": 25800, "putLtp": 45.0, "callLtp": 200.0},
                        {"strike": 25900, "putLtp": 85.0, "callLtp": 140.0},
                    ],
                }
                eng._evaluate_auto_signal_locked("NIFTY", chain_bull)
                pos = eng.get_snapshot_locked()["open_position"]
                assert pos is not None and pos["smart_spread"] is True
                assert pos["direction"] == "BULL_PUT"
                assert pos["entry_ltp"] == 40.0
                assert pos["sl_ltp"] == 52.0       # +30% tight SL
                assert pos["target1_ltp"] == 26.0  # 35% decay T1
                assert pos["target2_ltp"] == 12.0  # 70% decay T2

                # 3 consecutive ticks below VWAP - 15 (25880 <= 25885) triggers VWAP_FLIP_EXIT before SL
                chain_flip = {
                    "spotLtp": 25880.0,
                    "pcr": 0.82,
                    "strikes": [
                        {"strike": 25800, "putLtp": 50.0, "callLtp": 160.0},
                        {"strike": 25900, "putLtp": 95.0, "callLtp": 100.0},
                    ],
                }
                for _ in range(3):
                    eng._update_open_position_locked(chain_flip, "NIFTY")
                snap = eng.get_snapshot_locked()
                assert snap["open_position"] is None
                assert snap["closed_trades"][0]["exit_reason"] == "VWAP_FLIP_EXIT"
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_morning_briefing_patterns_and_schedule() -> None:
    import morning_briefing
    from datetime import datetime

    # Build synthetic 15m Double Bottom ('W') + bounce above bottom2
    base_15m = [25850, 25820, 25790, 25740, 25700, 25730, 25780, 25840, 25810, 25760, 25705, 25740, 25790]
    bars_15m = [
        {
            "ts": 1700000000 + i * 900,
            "date": "2026-12-11",
            "time": f"10:{i:02d}",
            "label": f"11-Dec 10:{i:02d}",
            "open": float(p),
            "high": float(p + 18),
            "low": float(p - 12),
            "close": float(p + 5),
        }
        for i, p in enumerate(base_15m)
    ]
    pat_w = morning_briefing.detect_double_patterns(bars_15m, timeframe="15m", pivot_window=2, tol_pct=0.4, min_depth_pct=0.3)
    assert pat_w["double_bottom"] is not None, f"Expected Double Bottom W: {pat_w}"
    assert pat_w["double_bottom"]["neckline"] >= 25840.0

    # Build synthetic Daily Double Top ('M') around 26150 with neckline ~25500
    daily_closes = [25500, 25750, 25950, 26120, 25900, 25680, 25510, 25700, 25920, 26100, 25980, 25900]
    daily_bars = [
        {
            "ts": 1700000000 + i * 86400,
            "date": f"2026-12-{i + 1:02d}",
            "time": "15:30",
            "label": f"{i + 1:02d}-Dec",
            "open": float(p - 20),
            "high": float(p + 35),
            "low": float(p - 45),
            "close": float(p),
        }
        for i, p in enumerate(daily_closes)
    ]
    chain = {
        "spotLtp": 25900.0,
        "pcr": 1.15,
        "maxPutOiStrike": 25000,
        "maxCallOiStrike": 27000,
        "maxPain": 25900,
        "strikes": [
            {"strike": 25700, "putOi": 950000, "callOi": 120000, "putLtp": 60.0, "callLtp": 250.0},
            {"strike": 25900, "putOi": 600000, "callOi": 500000, "putLtp": 115.0, "callLtp": 125.0},
            {"strike": 26100, "putOi": 150000, "callOi": 980000, "putLtp": 230.0, "callLtp": 55.0},
        ],
    }
    brief = morning_briefing.build_symbol_briefing("NIFTY", daily_bars=daily_bars, intraday_bars=bars_15m, chain=chain)
    lv = brief["levels"]
    assert lv["minor_support"] < brief["spot"] < lv["minor_resistance"], lv
    assert lv["eod_max_low_bot"] < lv["minor_support"], lv
    assert lv["eod_max_high_top"] > lv["minor_resistance"], lv
    assert brief["patterns"]["daily"]["double_top"] is not None, brief["patterns"]["daily"]
    tg_msg = morning_briefing.format_morning_telegram(brief)
    assert "EOD MAX HIGH" in tg_msg and "Double Top (M)" in tg_msg

    # Verify weekday 09:06 IST auto-send guard in PaperTradeEngine
    orig_state = paper_engine.STATE_FILE
    orig_csv = paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "paper_state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "paper_trades.csv"
            eng = paper_engine.PaperTradeEngine(demo_mode=False)
            assert eng._maybe_send_morning_briefing_locked(datetime(2026, 12, 14, 8, 55)) is False
            assert eng._maybe_send_morning_briefing_locked(datetime(2026, 12, 12, 9, 10)) is False  # Saturday
            assert eng._maybe_send_morning_briefing_locked(datetime(2026, 12, 14, 9, 6)) is True
            assert eng._maybe_send_morning_briefing_locked(datetime(2026, 12, 14, 9, 8)) is False  # Already sent today
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_safe_75k_iron_condor_and_charges() -> None:
    orig_state = paper_engine.STATE_FILE
    orig_csv = paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "paper_state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "paper_trades.csv"

            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            s75 = eng.configure_safe_75k(reset_trades=True)
            eng.poll_once()
            assert s75["wallet"]["starting_capital"] == 75000.0
            assert s75["wallet"]["cash"] == 75000.0
            assert s75["strategy_mode"] == "SAFE_75K"
            assert s75["config"]["max_daily_loss"] == 2250.0
            assert s75["config"]["daily_profit_goal"] == 3750.0
            assert s75["config"]["max_auto_trades_per_day"] == 6

            with eng.lock:
                eng.state["active_symbol"] = "NIFTY"
                eng.state["auto_trade_enabled"] = True
                eng.opening_ranges["NIFTY"] = {"date": eng.state["last_trade_date"], "orh": 25950.0, "orl": 25850.0}
                eng.vwap_acc["NIFTY"] = {"num": 25900.0, "den": 1.0, "last_spot": 25900.0, "val": 25900.0}
                for _ in range(4):
                    eng.spot_histories["NIFTY"].append({"ts": 1, "time": "10:00:00", "spot": 25900.0, "vwap": 25900.0, "pcr": 1.1})

                # Sideways Spot inside ORL..ORH -> opens 4-Leg SAFE CONDOR
                chain_ic = {
                    "spotLtp": 25900.0,
                    "pcr": 1.10,
                    "maxPutOiStrike": 25700,
                    "maxCallOiStrike": 26100,
                    "strikes": [
                        {"strike": 25750, "putLtp": 35.0, "callLtp": 220.0},
                        {"strike": 25850, "putLtp": 60.0, "callLtp": 150.0},
                        {"strike": 25950, "putLtp": 140.0, "callLtp": 72.0},
                        {"strike": 26000, "putLtp": 170.0, "callLtp": 55.0},
                        {"strike": 26050, "putLtp": 210.0, "callLtp": 40.0},
                        {"strike": 26100, "putLtp": 245.0, "callLtp": 30.0},
                    ],
                }
                eng._evaluate_auto_signal_locked("NIFTY", chain_ic)
                pos = eng.get_snapshot_locked()["open_position"]
                assert pos is not None and pos["kind"] == "IRON_CONDOR", f"Expected IRON_CONDOR, got {pos}"
                assert eng.state["cash"] >= 30000.0, "Must preserve Rs.30k+ free cash buffer!"

                # Decay hits TP (+Rs.1350 target): drop sell legs cleanly
                chain_tp = {
                    "spotLtp": 25905.0,
                    "pcr": 1.10,
                    "strikes": [
                        {"strike": 25750, "putLtp": 25.0, "callLtp": 210.0},
                        {"strike": 25850, "putLtp": 32.0, "callLtp": 140.0},
                        {"strike": 25950, "putLtp": 130.0, "callLtp": 50.0},
                        {"strike": 26000, "putLtp": 160.0, "callLtp": 32.0},
                        {"strike": 26050, "putLtp": 200.0, "callLtp": 22.0},
                        {"strike": 26100, "putLtp": 235.0, "callLtp": 16.0},
                    ],
                }
                eng._update_open_position_locked(chain_tp, "NIFTY")
                snap_after = eng.get_snapshot_locked()
                assert snap_after["open_position"] is None, f"Should close on TP: {snap_after['open_position']}"
                tr = snap_after["closed_trades"][0]
                assert tr["charges"] > 80.0 and tr["pnl"] < tr["gross_pnl"], tr
                assert snap_after["wallet"]["daily_charges"] == tr["charges"]
                assert "market_ticker" in snap_after and snap_after["market_ticker"]["VIX"]["ltp"] > 0
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_mtf_filter_backtest_and_scorecard_export() -> None:
    import backtest_engine
    from morning_briefing import analyze_mtf_trend
    from paper_server import make_handler

    # 1. Multi-Timeframe (5m + 15m) Trend Filter checks
    bull_5m = [{"close": 24000.0 + i * 12.0} for i in range(30)]
    bull_15m = [{"close": 24000.0 + i * 20.0} for i in range(30)]
    mtf_bull = analyze_mtf_trend("NIFTY", bull_5m, bull_15m)
    assert mtf_bull["alignment"] == "STRONG_BULL", mtf_bull

    bear_5m = [{"close": 25000.0 - i * 12.0} for i in range(30)]
    bear_15m = [{"close": 25000.0 - i * 20.0} for i in range(30)]
    mtf_bear = analyze_mtf_trend("NIFTY", bear_5m, bear_15m)
    assert mtf_bear["alignment"] == "STRONG_BEAR", mtf_bear

    # 2. 30-Day SAFE_75K Replay Backtester with synthetic 15m & daily OHLC
    synth_daily = []
    synth_15m = []
    for d_idx in range(1, 16):
        dt = f"2026-11-{d_idx:02d}"
        base = 24800.0 + (d_idx % 3) * 20.0
        synth_daily.append({"date": dt, "open": base, "high": base + 90.0, "low": base - 90.0, "close": base + 5.0})
        for bar_i in range(14):
            wiggle = ((bar_i % 4) - 1.5) * 6.0
            c = base + wiggle
            synth_15m.append({"date": dt, "open": base, "high": c + 12.0, "low": c - 12.0, "close": c})

    bt = backtest_engine.run_safe75k_backtest("NIFTY", bars_15m=synth_15m, daily_bars=synth_daily)
    assert bt["symbol"] == "NIFTY" and bt["days_tested"] == 15, bt
    assert bt["total_trades"] >= 15 and bt["total_charges"] > 0, bt

    # 3. MTF Opposite-Trend Guard in SAFE_75K + Accuracy Scorecard & CSV Export
    import time

    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades.csv"
            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            eng.configure_safe_75k(reset_trades=True)
            eng.set_controls(auto_trade=True, strategy_mode="SAFE_75K")
            eng.poll_once()

            # Seed strong BEAR MTF trend & bullish breakout setup -> should skip BULL_PUT
            with eng.lock:
                eng.mtf_trends["NIFTY"] = {
                    "symbol": "NIFTY",
                    "alignment": "STRONG_BEAR",
                    "tf5m": {"bias": "BEARISH", "rsi": 35.0},
                    "tf15m": {"bias": "BEARISH", "rsi": 38.0},
                }
                eng.opening_ranges["NIFTY"] = {"date": eng.state["last_trade_date"], "orh": 24860.0, "orl": 24750.0}
                eng.vwap_acc["NIFTY"] = {"num": 24800.0, "den": 1.0, "last_spot": 24800.0, "val": 24800.0}
                for _ in range(4):
                    eng.spot_histories["NIFTY"].append({"ts": 1, "time": "10:15:00", "spot": 24920.0, "vwap": 24800.0, "pcr": 1.25})
                ch = {
                    "spotLtp": 24920.0,
                    "pcr": 1.25,
                    "maxPutOiStrike": 24800,
                    "maxCallOiStrike": 25150,
                    "strikes": [],
                }
                eng.latest_chains["NIFTY"] = ch
                eng._evaluate_auto_signal_locked("NIFTY", ch)
                assert eng.state["open_position"] is None, "BULL_PUT should be blocked by STRONG_BEAR MTF filter"
                assert "MTF Trend Filter BEARISH" in eng.state["metrics"]["last_skip_reason"]

            # Seed two closed trades & test Scorecard + HTTP /api/scorecard/export + /api/backtest
            today = time.strftime("%Y-%m-%d")
            with eng.lock:
                eng.state["closed_trades"] = [
                    {"id": "P-1", "date": today, "symbol": "NIFTY", "contract": "NIFTY IRON CONDOR", "qty": 65, "entry_ltp": 36.0, "exit_ltp": 14.0, "gross_pnl": 1430.0, "charges": 115.0, "pnl": 1315.0, "exit_reason": "SAFE_75K_TP", "mode": "DEMO"},
                    {"id": "P-2", "date": today, "symbol": "NIFTY", "contract": "NIFTY SMART SPREAD", "qty": 65, "entry_ltp": 34.0, "exit_ltp": 46.0, "gross_pnl": -780.0, "charges": 75.0, "pnl": -855.0, "exit_reason": "SL", "mode": "DEMO"},
                ]
            snap = eng.get_snapshot()
            sc = snap["scorecard"]
            assert sc["weekly"]["trades"] == 2 and sc["weekly"]["win_rate"] == 50.0, sc
            assert sc["weekly"]["net_pnl"] == 460.0 and sc["weekly"]["charges"] == 190.0, sc
            assert "CONDOR" in sc["by_strategy"] and "SMART_SPREAD" in sc["by_strategy"], sc["by_strategy"]

            orig_fetch_y = backtest_engine.fetch_yahoo_ohlc
            backtest_engine.fetch_yahoo_ohlc = lambda sym, range_str="1mo", interval="1d": synth_daily if interval == "1d" else synth_15m
            try:
                handler_cls = make_handler(eng, {"pc": "http://127.0.0.1:0", "mobile": "http://127.0.0.1:0"})
                srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
                port = srv.server_address[1]
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    sc_json = json.loads(opener.open(f"http://127.0.0.1:{port}/api/scorecard", timeout=5).read().decode("utf-8"))
                    assert sc_json["ok"] and sc_json["scorecard"]["monthly"]["trades"] == 2

                    csv_text = opener.open(f"http://127.0.0.1:{port}/api/scorecard/export", timeout=5).read().decode("utf-8")
                    assert "WEEKLY_7D" in csv_text and "NIFTY IRON CONDOR" in csv_text, csv_text

                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/backtest",
                        data=json.dumps({"symbol": "NIFTY"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    bt_json = json.loads(opener.open(req, timeout=5).read().decode("utf-8"))
                    assert bt_json["ok"] and bt_json["backtest"]["days_tested"] == 15

                    bt_get = json.loads(opener.open(f"http://127.0.0.1:{port}/api/backtest?symbol=NIFTY", timeout=5).read().decode("utf-8"))
                    assert bt_get["ok"] and bt_get["backtest"]["days_tested"] == 15
                    state_now = json.loads(opener.open(f"http://127.0.0.1:{port}/api/state", timeout=5).read().decode("utf-8"))
                    assert state_now["latest_backtest"]["days_tested"] == 15
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                backtest_engine.fetch_yahoo_ohlc = orig_fetch_y
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_agy_quant_and_option_a_strategies() -> None:
    import backtest_engine
    from paper_server import handle_telegram_command, make_handler

    # 1. Backtest AGY_QUANT on synthetic 15m + daily bars
    synth_daily = []
    synth_15m = []
    for d_idx in range(1, 16):
        dt = f"2026-11-{d_idx:02d}"
        base = 24800.0 + (d_idx % 4) * 35.0
        synth_daily.append({"date": dt, "open": base, "high": base + 120.0, "low": base - 120.0, "close": base + 10.0})
        for bar_i in range(14):
            drift = (bar_i * 7.0) if d_idx % 3 == 0 else (((bar_i % 4) - 1.5) * 5.0)
            c = base + drift
            synth_15m.append({"date": dt, "open": base, "high": c + 12.0, "low": c - 12.0, "close": c})

    bt_q = backtest_engine.run_safe75k_backtest("NIFTY", bars_15m=synth_15m, daily_bars=synth_daily, strategy="AGY_QUANT")
    assert bt_q["strategy"] == "AGY_QUANT" and bt_q["days_tested"] == 15 and bt_q["total_trades"] >= 10, bt_q

    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades.csv"
            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            snap_q = eng.configure_agy_quant(reset_trades=True)
            assert snap_q["strategy_mode"] == "AGY_QUANT" and snap_q["wallet"]["starting_capital"] == 75000.0
            eng.poll_once()

            # Check manual IRON_FLY, DEBIT_SPREAD, CALENDAR, LONG_STRADDLE lifecycle
            for kind, opt in (("IRON_FLY", "IC"), ("DEBIT_SPREAD", "CE"), ("CALENDAR", "PE"), ("LONG_STRADDLE", "ALL")):
                ok, msg = eng.place_manual_order(opt_type=opt, kind=kind)
                assert ok is True, f"{kind} failed: {msg}"
                snap_open = eng.get_snapshot()
                assert snap_open["open_position"]["kind"] == kind
                ok_x, _ = eng.exit_manual()
                assert ok_x is True

            # Verify Scorecard tags all 4 Option-A strategies cleanly
            sc = eng.get_snapshot()["scorecard"]
            assert sc["weekly"]["trades"] == 4
            for tag in ("IRON_FLY", "DEBIT_SPREAD", "CALENDAR", "STRADDLE"):
                assert tag in sc["by_strategy"], f"Missing {tag} in {sc['by_strategy']}"

            # Verify Telegram /quant + HTTP /api/quant + /api/order
            tg_q = handle_telegram_command(eng, "http://127.0.0.1:0", "/quant")
            assert "AGY_QUANT Engine Activated" in tg_q

            orig_fetch_y = backtest_engine.fetch_yahoo_ohlc
            backtest_engine.fetch_yahoo_ohlc = lambda sym, range_str="1mo", interval="1d": synth_daily if interval == "1d" else synth_15m
            try:
                srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, {"pc": "http://127.0.0.1:0", "mobile": "http://127.0.0.1:0"}))
                port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    req_q = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/quant",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    q_res = json.loads(opener.open(req_q, timeout=5).read().decode("utf-8"))
                    assert q_res["strategy_mode"] == "AGY_QUANT" and "quant_regime" in q_res

                    bt_res = json.loads(opener.open(f"http://127.0.0.1:{port}/api/backtest?symbol=NIFTY&strategy=AGY_QUANT", timeout=5).read().decode("utf-8"))
                    assert bt_res["ok"] and bt_res["backtest"]["strategy"] == "AGY_QUANT"
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                backtest_engine.fetch_yahoo_ohlc = orig_fetch_y
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_kotak_totp_base32_websocket_and_margin() -> None:
    import kotak_ws_bridge
    from paper_server import handle_telegram_command, make_handler

    assert kotak_ws_bridge.is_valid_base32_totp("470126") is False
    assert kotak_ws_bridge.is_valid_base32_totp("JBSWY3DPEHPK3PXP") is True

    orig_env_file = kotak_ws_bridge.ENV_FILE
    orig_sec = os.environ.get("KOTAK_TOTP_SECRET")
    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_env = Path(tmp) / ".env"
            tmp_env.write_text("KOTAK_TOTP_SECRET=470126\nKOTAK_MPIN=080590\n", encoding="utf-8")
            kotak_ws_bridge.ENV_FILE = tmp_env
            paper_engine.STATE_FILE = Path(tmp) / "state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades.csv"

            os.environ["KOTAK_TOTP_SECRET"] = "470126"
            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            eng.poll_once()
            snap = eng.get_snapshot()
            assert snap["kotak_ws"]["totp_mode"] == "OTP_6_DIGIT_ONLY"
            assert snap["kotak_ws"]["ws_state"] == "DEMO_SIM"

            # Reject 6-digit OTP via API/engine, accept real Base32
            bad_ok, _ = eng.configure_kotak_totp("470126")
            assert bad_ok is False
            good_ok, good_msg = eng.configure_kotak_totp("JBSWY3DPEHPK3PXP", ucc="Z1CLJ", mobile_number="8760268180")
            assert good_ok is True, good_msg
            env_txt = tmp_env.read_text(encoding="utf-8")
            assert "KOTAK_TOTP_SECRET=JBSWY3DPEHPK3PXP" in env_txt
            assert "KOTAK_UCC=Z1CLJ" in env_txt
            assert "KOTAK_MOBILE_NUMBER=8760268180" in env_txt
            assert eng.get_snapshot()["kotak_ws"]["has_base32"] is True
            assert eng.get_snapshot()["kotak_ws"]["has_ucc"] is True
            assert eng.get_snapshot()["kotak_ws"]["has_mobile"] is True

            # Mock authenticated 2FA client margin_required response
            class _FakeClient:
                def margin_required(self, **kwargs):
                    return {"data": {"reqdMargin": "24850.50"}}

            with eng.kotak_bridge.lock:
                eng.kotak_bridge.client = _FakeClient()
                eng.kotak_bridge.authenticated = True
            m_res = eng.query_broker_margin("NIFTY", 25900, "PE")
            assert m_res["margin"] >= 0.0

            ws_txt = handle_telegram_command(eng, "http://127.0.0.1:0", "/ws")
            assert "Kotak WebSocket & TOTP Status" in ws_txt

            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, {"pc": "http://127.0.0.1:0", "mobile": "http://127.0.0.1:0"}))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                mg = json.loads(opener.open(f"http://127.0.0.1:{port}/api/kotak/margin", timeout=5).read().decode("utf-8"))
                assert mg["ok"] and "kotak_ws" in mg

                req_c = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/kotak/connect",
                    data=json.dumps({"totp_secret": "123456"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                bad_c = json.loads(opener.open(req_c, timeout=5).read().decode("utf-8"))
                assert bad_c["ok"] is False
            finally:
                srv.shutdown()
                srv.server_close()
    finally:
        kotak_ws_bridge.ENV_FILE = orig_env_file
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv
        if orig_sec is None:
            os.environ.pop("KOTAK_TOTP_SECRET", None)
        else:
            os.environ["KOTAK_TOTP_SECRET"] = orig_sec


def test_institutional_secrets_and_25_entry_quant() -> None:
    import backtest_engine

    # 1. Backtester with 25-entry limit & gross_profit reporting
    synth_daily = [{"date": f"2026-11-{d:02d}", "open": 25000.0, "high": 25120.0, "low": 24880.0, "close": 25020.0} for d in range(1, 11)]
    synth_15m = []
    for d in range(1, 11):
        for i in range(12):
            c = 25000.0 + ((i % 4) - 1.5) * 6.0
            synth_15m.append({"date": f"2026-11-{d:02d}", "time": f"{9 + (i * 15) // 60:02d}:{(i * 15) % 60:02d}", "open": 25000.0, "high": c + 12.0, "low": c - 12.0, "close": c})

    bt = backtest_engine.run_safe75k_backtest("NIFTY", bars_15m=synth_15m, daily_bars=synth_daily, strategy="AGY_QUANT", max_entries_override=25)
    assert bt["max_entries_per_day"] == 25 and "gross_profit" in bt and bt["days_tested"] == 10

    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades.csv"
            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            sq = eng.configure_agy_quant(reset_trades=True, max_entries=25, daily_goal=5000.0)
            eng.set_controls(auto_trade=True)
            assert sq["config"]["max_auto_trades_per_day"] == 25
            assert sq["config"]["daily_profit_goal"] == 5000.0
            assert sq["config"]["max_daily_loss"] == 2250.0
            eng.poll_once()

            with eng.lock:
                eng.opening_ranges["NIFTY"] = {"date": eng.state["last_trade_date"], "orh": 25000.0, "orl": 24900.0}
                eng.vwap_acc["NIFTY"] = {"num": 25000.0, "den": 1.0, "last_spot": 25000.0, "val": 25000.0}
                for _ in range(4):
                    eng.spot_histories["NIFTY"].append({"ts": 1, "time": "10:15:00", "spot": 25050.0, "vwap": 25000.0, "pcr": 1.1})

                # Secret #2 & #4 check
                ch_high_iv = {
                    "spotLtp": 25050.0,
                    "pcr": 1.1,
                    "strikes": [
                        {"strike": 25050, "callLtp": 310.0, "putLtp": 290.0, "callOiChg": 120000, "putOiChg": 10000},
                    ],
                }
                sec_mid = eng._evaluate_institutional_secrets_locked("NIFTY", ch_high_iv, now_hhmm="12:15")
                assert sec_mid["midday_chop"] is True and sec_mid["time_window"] == "MIDDAY_CHOP_SHIELD"
                assert sec_mid["bull_trap"] is True and sec_mid["high_iv"] is True

                # Secret #1 OI Bull Trap blocks BULL breakout
                eng._evaluate_auto_signal_locked("NIFTY", ch_high_iv)
                assert eng.state["open_position"] is None
                assert "SKIP OI BULL TRAP" in eng.state["metrics"]["last_skip_reason"]

                # Secret #3 Cross-Index Divergence blocks BULL breakout when OI is clean
                ch_clean = {
                    "spotLtp": 25050.0,
                    "pcr": 1.1,
                    "strikes": [{"strike": 25050, "callLtp": 100.0, "putLtp": 100.0, "callOiChg": -25000, "putOiChg": 60000}],
                }
                eng.market_ticker["BANKNIFTY"] = {"pct": -0.45}
                eng.market_ticker["RELIANCE"] = {"pct": -0.35}
                eng._evaluate_auto_signal_locked("NIFTY", ch_clean)
                assert eng.state["open_position"] is None
                assert "SKIP CROSS-INDEX DIVERGENCE" in eng.state["metrics"]["last_skip_reason"]
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_compounding_trailing_gap_summary_and_minimal_ui() -> None:
    from paper_server import handle_telegram_command, make_handler

    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades.csv"
            eng = paper_engine.PaperTradeEngine(demo_mode=False)
            eng.configure_safe_75k(reset_trades=True)
            eng.state["config"]["square_off_hhmm"] = "23:59"

            # 1. Auto-Compounding scales goal (5%), risk lock (3%), and 2 Lots at Rs.1,55,000 equity
            eng.configure_compounding(enabled=True)
            with eng.lock:
                eng.state["cash"] = 155000.0
                comp = eng.recalculate_compounding_locked()
            assert comp["lot_multiplier"] == 2
            assert comp["next_milestone"] == 225000.0
            assert eng.state["config"]["daily_profit_goal"] == 7750.0
            assert eng.state["config"]["max_daily_loss"] == 4650.0

            # 2. Trailing Profit Lock arms on peak >= Rs.900 and exits on pullback below floor
            with eng.lock:
                eng.state["cash"] = 75000.0
                eng.recalculate_compounding_locked()
                ok, msg = eng._open_spread_position_locked(
                    "NIFTY",
                    {
                        "direction": "BULL_PUT",
                        "opt_type": "PE",
                        "sell_strike": 25950,
                        "buy_strike": 25850,
                        "sell_ltp": 110.0,
                        "buy_ltp": 60.0,
                        "net_credit": 50.0,
                        "qty": 65,
                        "margin_blocked": 20000.0,
                    },
                    "Unit Test Trail Lock",
                    "AUTO",
                    smart=True,
                )
                assert ok, msg
                # Peak profit: spread narrows from 50 to 34 -> +Rs.1,040
                ch_peak = {
                    "spotLtp": 26000.0,
                    "strikes": [{"strike": 25950, "putLtp": 80.0}, {"strike": 25850, "putLtp": 46.0}],
                }
                eng._update_open_position_locked(ch_peak, "NIFTY")
                assert eng.state["open_position"]["trailing_lock_active"] is True
                assert eng.state["open_position"]["trailing_floor_inr"] >= 460.0
                # Retrace: spread widens to 44 -> +Rs.390 (< floor) -> auto-closes cleanly
                ch_pullback = {
                    "spotLtp": 25990.0,
                    "strikes": [{"strike": 25950, "putLtp": 90.0}, {"strike": 25850, "putLtp": 46.0}],
                }
                eng._update_open_position_locked(ch_pullback, "NIFTY")
                assert eng.state["open_position"] is None
                assert eng.state["closed_trades"][0]["exit_reason"] == "TRAILING_PROFIT_LOCK"

            # 3. Big Gap & Expiry Shield blocks 09:20 open entry when |gap| >= 0.8%
            with eng.lock:
                eng.state["config"]["vix14_safeguard_enabled"] = True
                eng.market_ticker["NIFTY"] = {"pct": 1.15}
                gs = eng._evaluate_gap_expiry_shield_locked("NIFTY", now_hhmm="09:20", weekday_override=0)
                assert gs["blocked"] is True
                assert "GAP/EXPIRY SHIELD" in gs["reason"]
                gs_later = eng._evaluate_gap_expiry_shield_locked("NIFTY", now_hhmm="09:35", weekday_override=0)
                assert gs_later["blocked"] is False

            # 4. Telegram /compound & /summary + HTTP /api/compounding & /api/summary
            c_txt = handle_telegram_command(eng, "http://127.0.0.1:0", "/compound")
            s_txt = handle_telegram_command(eng, "http://127.0.0.1:0", "/summary")
            assert "AUTO-COMPOUNDING DAILY STATUS" in c_txt
            assert "STRATEGY LEADERBOARD" in s_txt

            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, {"pc": "http://127.0.0.1:0", "mobile": "http://127.0.0.1:0"}))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                cp_api = json.loads(opener.open(f"http://127.0.0.1:{port}/api/compounding", timeout=5).read().decode("utf-8"))
                sm_api = json.loads(opener.open(f"http://127.0.0.1:{port}/api/summary", timeout=5).read().decode("utf-8"))
                assert cp_api["ok"] and "lot_multiplier" in cp_api["compounding"]
                assert sm_api["ok"] and "STRATEGY LEADERBOARD" in sm_api["summary"]
            finally:
                srv.shutdown()
                srv.server_close()

            # 5. Minimalist Front Dashboard keeps live data front-visible & hides reading drawer by default
            html = (Path(__file__).resolve().parent / "paper_dashboard.html").read_text(encoding="utf-8")
            for must_have in (
                'id="tkNiftyVal"',
                'id="tkSensexVal"',
                'id="tkVixVal"',
                'id="posContainer"',
                'id="tradesBody"',
                'id="btnToggleDetails"',
                'id="detailsDrawer" style="display:none;"',
                'id="icTrail"',
                'id="icCompound"',
                'id="icGap"',
                'id="icEod"',
                'id="icStore"',
            ):
                assert must_have in html, f"Missing dashboard element: {must_have}"
            ids = re.findall(r'\bid="([^"]+)"', html)
            dups = {x for x in ids if ids.count(x) > 1}
            assert not dups, f"Duplicate DOM IDs found: {dups}"
            assert 'id="icSlip"' in html and 'id="icRec"' in html

            # 6. Delta-Neutral Condor Auto-Adjustment + 1-Min Chain Recorder + Slippage Parity + 60D Regimes
            import backtest_engine

            orig_ch_file = paper_engine.CHAIN_HISTORY_FILE
            try:
                paper_engine.CHAIN_HISTORY_FILE = Path(tmp) / "rec_chain.jsonl"
                with eng.lock:
                    eng.state["cash"] = 75000.0
                    eng.recalculate_compounding_locked()
                    ok_ic, msg_ic = eng._open_iron_condor_position_locked(
                        "NIFTY",
                        {
                            "sell_ce": 26100,
                            "buy_ce": 26200,
                            "sell_pe": 25900,
                            "buy_pe": 25800,
                            "s_ce_ltp": 65.0,
                            "b_ce_ltp": 35.0,
                            "s_pe_ltp": 65.0,
                            "b_pe_ltp": 35.0,
                            "net_credit": 60.0,
                            "qty": 65,
                            "margin_blocked": 35000.0,
                            "orh": 26020.0,
                            "orl": 25940.0,
                        },
                        "Unit Test Condor Adjust",
                        "AUTO",
                    )
                    assert ok_ic, msg_ic
                    # Spot breaks up past ORH+22 -> Put Wing rolls up from 25900/25800 to 26000/25900
                    ch_adj = {
                        "source": "LIVE",
                        "spotLtp": 26055.0,
                        "futureLtp": 26090.0,
                        "pcr": 1.15,
                        "strikes": [
                            {"strike": 25800, "putLtp": 20.0, "callLtp": 280.0},
                            {"strike": 25900, "putLtp": 40.0, "callLtp": 200.0},
                            {"strike": 26000, "putLtp": 72.0, "callLtp": 120.0},
                            {"strike": 26100, "putLtp": 115.0, "callLtp": 85.0},
                            {"strike": 26200, "putLtp": 180.0, "callLtp": 48.0},
                        ],
                    }
                    eng._update_open_position_locked(ch_adj, "NIFTY")
                    pos_adj = eng.state["open_position"]
                    assert pos_adj is not None and pos_adj["adjusted"] is True
                    assert pos_adj["sell_pe"] == 26000 and "ADJ CONDOR" in pos_adj["contract"]
                    eng._close_position_locked(exit_ltp=45.0, reason="ADJ_TEST_EXIT")
                    tr_closed = eng.state["closed_trades"][0]
                    assert tr_closed["slippage_inr"] > 0 and tr_closed["charges"] > 0

                    for _ in range(6):
                        eng._record_live_chain_locked("NIFTY", ch_adj, force=True)
                rep = backtest_engine.run_recorded_chain_replay(paper_engine.CHAIN_HISTORY_FILE, "NIFTY")
                assert rep["ok"] and rep["frames"] == 6

                syn_daily = [{"date": f"2026-11-{10+i:02d}", "open": 25000, "high": 25100, "low": 24900, "close": 25020} for i in range(5)]
                syn_15m = [
                    {"date": "2026-11-12", "time": f"{9 + (k // 4):02d}:{(k % 4) * 15:02d}", "open": 25000, "high": 25060, "low": 24970, "close": 25030}
                    for k in range(10)
                ]
                bt_rg = backtest_engine.run_safe75k_backtest("NIFTY", bars_15m=syn_15m, daily_bars=syn_daily, strategy="SAFE_75K")
                assert "regimes" in bt_rg and len(bt_rg["regimes"]) >= 1

                # 7. Stale WS Spot Freeze Guard + Dynamic Z-Score + Wide OTM Condor + POP % + Dual Chain Summary
                with eng.kotak_bridge.lock:
                    eng.kotak_bridge.authenticated = False
                    eng.kotak_bridge.ws_state = "CONFIG_MISSING"
                    eng.kotak_bridge.live_ticks["NIFTY"]["spot_ltp"] = 26028.95
                ch_real = {"source": "LIVE", "spotLtp": 25666.70, "futureLtp": 25740.0, "pcr": 0.62, "updatedAt": "14:00:00", "strikes": []}
                ws_tick = eng.kotak_bridge.live_ticks["NIFTY"]
                ws_ready = bool(eng.kotak_bridge.authenticated and eng.kotak_bridge.ws_state == "CONNECTED")
                assert ws_ready is False and float(ws_tick["spot_ltp"]) == 26028.95
                eng.kotak_bridge.clear_live_ticks()
                assert eng.kotak_bridge.live_ticks["NIFTY"]["spot_ltp"] == 0.0

                with eng.lock:
                    eng.vwap_acc["NIFTY"] = {"num": 25700.0 * 4, "den": 4.0, "last_spot": 25700.0, "val": 25700.0}
                    eng.spot_histories["NIFTY"].clear()
                    for k in range(5):
                        eng.spot_histories["NIFTY"].append({"ts": k, "time": "10:00", "spot": 25700.0 - k * 5.0, "vwap": 25700.0})
                    z_now = eng._compute_spot_zscore_locked("NIFTY", 25660.0, 25700.0)
                    assert abs(z_now) >= 1.5, f"Expected real non-zero Z-score, got {z_now}"

                    wide_strikes = [
                        {"strike": k, "callLtp": max(4.0, (26100 - k) * 0.4 + 45.0), "putLtp": max(4.0, (k - 25700) * 0.4 + 45.0)}
                        for k in range(25650, 26250, 50)
                    ]
                    wide_ic = eng._pick_iron_condor("NIFTY", {"spotLtp": 25900.0, "strikes": wide_strikes}, 25930.0, 25870.0, 75000.0, min_credit=18.0)
                    assert wide_ic is not None
                    assert (wide_ic["sell_ce"] - wide_ic["sell_pe"]) >= 300, f"Expected wide >=300pt Condor, got {wide_ic}"
                    pop = eng._compute_pop_pct("NIFTY", {"spotLtp": 25900.0}, {"kind": "IRON_CONDOR", **wide_ic, "entry_ltp": wide_ic["net_credit"]}, 1.2)
                    assert pop > 60.0, f"Expected >60% POP for wide Condor, got {pop}"
                    snap_cs = eng.get_snapshot_locked()
                    assert "chains_summary" in snap_cs and "SENSEX" in snap_cs["chains_summary"]

                # 8. Verify SAFE_75K triggers Auto BUY_OPTION on VWAP momentum (NOT Condor-only!)
                eng.configure_safe_75k(reset_trades=True)
                with eng.lock:
                    eng.state["demo_mode"] = True
                    eng.state["auto_trade_enabled"] = True
                    eng.last_exit_ts = 0.0
                    eng.opening_ranges["NIFTY"] = {"date": eng.state["last_trade_date"], "orh": 25750.0, "orl": 25650.0}
                    eng.vwap_acc["NIFTY"] = {"num": 25700.0 * 4, "den": 4.0, "last_spot": 25700.0, "val": 25700.0}
                    eng.spot_histories["NIFTY"].clear()
                    for k in range(5):
                        eng.spot_histories["NIFTY"].append({"ts": k, "time": "10:00", "spot": 25700.0 + k * 4.0, "vwap": 25700.0, "pcr": 1.15})
                    ch_mom = {
                        "spotLtp": 25735.0,
                        "pcr": 1.15,
                        "maxPutOiStrike": 25600,
                        "maxCallOiStrike": 25900,
                        "strikes": [{"strike": 25700, "callLtp": 110.0, "putLtp": 85.0}, {"strike": 25750, "callLtp": 85.0, "putLtp": 105.0}],
                    }
                    eng._evaluate_auto_signal_locked("NIFTY", ch_mom)
                    p_buy = eng.state["open_position"]
                    assert p_buy is not None and p_buy["kind"] == "BUY_OPTION" and p_buy["opt_type"] == "CE", f"Expected BUY_OPTION CE, got {p_buy}"
            finally:
                paper_engine.CHAIN_HISTORY_FILE = orig_ch_file
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_gamma_blast_squeeze_and_rocket_trail() -> None:
    import backtest_engine

    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades.csv"
            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            eng.configure_safe_75k(reset_trades=True)
            gb = eng.configure_gamma_blast(reset_trades=False, budget_inr=5500.0)
            assert gb["strategy_mode"] == "GAMMA_BLAST"
            assert gb["wallet"]["starting_capital"] == 75000.0
            assert gb["config"]["gamma_budget_inr"] == 5500.0
            eng.set_controls(active_symbol="SENSEX", auto_trade=True)

            # 1. Fixed Rs.5.5k Budget Scaling on SENSEX (20 qty/lot) -> Rs.20 strike gets 13 lots = 260 qty (Rs.5,200)
            ch = {
                "spotLtp": 83600.0,
                "pcr": 1.12,
                "maxPutOiStrike": 83400,
                "maxCallOiStrike": 84000,
                "strikes": [
                    {"strike": 83600, "callLtp": 120.0, "putLtp": 95.0, "callOiChg": -40000, "putOiChg": 55000},
                    {"strike": 83700, "callLtp": 20.0, "putLtp": 140.0, "callOiChg": -25000, "putOiChg": 20000},
                ],
            }
            pick = eng._pick_gamma_blast_strike("SENSEX", ch, "CE", 75000.0, budget=5500.0)
            assert pick is not None and pick[0] in (83600, 83700)
            assert (pick[1] * pick[2]) <= 5500.0

            # 2. Fakeout guard blocks breakout when prior range was wide (no squeeze)
            with eng.lock:
                eng.state["config"]["vix14_safeguard_enabled"] = True
                eng.vwap_acc["SENSEX"] = {"num": 83450.0, "den": 1.0, "last_spot": 83450.0, "val": 83450.0}
                eng.spot_histories["SENSEX"].clear()
                for k in range(6):
                    eng.spot_histories["SENSEX"].append({"ts": k, "time": "13:00", "spot": 83300.0 + k * 55.0, "vwap": 83450.0, "pcr": 1.0})
                eng._evaluate_auto_signal_locked("SENSEX", ch)
                assert eng.state["open_position"] is None
                assert "SKIP GAMMA FAKEOUT" in eng.state["metrics"]["last_skip_reason"]

                # 3. True Coiled-Spring Squeeze -> triggers GAMMA_BLAST & trails uncapped past 2x/3x/4x!
                eng.spot_histories["SENSEX"].clear()
                for k in range(6):
                    eng.spot_histories["SENSEX"].append({"ts": k, "time": "13:15", "spot": 83510.0 + (k % 2) * 15.0, "vwap": 83500.0, "pcr": 1.1})
                eng._evaluate_auto_signal_locked("SENSEX", ch)
                pos = eng.state["open_position"]
                assert pos is not None and pos["kind"] == "GAMMA_BLAST"
                entry_ltp = float(pos["entry_ltp"])
                st = int(pos["strike"])

                # Simulate 3.5x spike -> SL trails 72% peak & position stays OPEN (uncapped!)
                ch_spike = {"spotLtp": 83950.0, "strikes": [{"strike": st, "callLtp": round(entry_ltp * 3.5, 2), "putLtp": 12.0}]}
                eng._update_open_position_locked(ch_spike, "SENSEX")
                assert eng.state["open_position"] is not None
                assert eng.state["open_position"]["sl_ltp"] >= round(entry_ltp * 2.5, 2)

                # Pullback hits trailing SL -> locks big Rocket profit
                sl_trig = float(eng.state["open_position"]["sl_ltp"]) - 0.5
                ch_trail = {"spotLtp": 83850.0, "strikes": [{"strike": st, "callLtp": sl_trig, "putLtp": 15.0}]}
                eng._update_open_position_locked(ch_trail, "SENSEX")
                assert eng.state["open_position"] is None
                assert "ROCKET_TRAIL" in eng.state["closed_trades"][0]["exit_reason"]
                assert eng.state["closed_trades"][0]["pnl"] > 0

            # 4. Duo Mode: AGY_QUANT + GAMMA_BLAST Overlay active simultaneously!
            duo = eng.configure_agy_quant(reset_trades=True, max_entries=30, daily_goal=25000.0, max_daily_loss=25000.0, capital=200000.0)
            duo = eng.configure_gamma_blast(reset_trades=False, budget_inr=5500.0, keep_quant=True, enable=True)
            assert duo["strategy_mode"] == "AGY_QUANT" and duo["gamma_blast_enabled"] is True
            assert duo["wallet"]["starting_capital"] == 200000.0
            assert duo["config"]["daily_profit_goal"] == 25000.0
            assert duo["config"]["max_daily_loss"] == 25000.0
            eng.set_controls(active_symbol="SENSEX", auto_trade=True)
            with eng.lock:
                eng.last_exit_ts = 0.0
                eng.last_gamma_exit_ts = 0.0
                eng.opening_ranges["SENSEX"] = {"date": eng.state["last_trade_date"], "orh": 83530.0, "orl": 83480.0}
                eng.vwap_acc["SENSEX"] = {"num": 83500.0, "den": 1.0, "last_spot": 83500.0, "val": 83500.0}
                eng.spot_histories["SENSEX"].clear()
                for k in range(6):
                    eng.spot_histories["SENSEX"].append({"ts": k, "time": "10:15", "spot": 83505.0 + (k % 2) * 10.0, "vwap": 83500.0, "pcr": 1.15})
                eng._evaluate_auto_signal_locked("SENSEX", ch)
                assert eng.state["open_position"] is not None
                assert eng.state["open_position"]["kind"] == "GAMMA_BLAST"

                # 4B. Mini-Squeeze Flag Unlock: prior rally makes comp_rng > 155, but last 5 ticks form tight flag <= 70 -> Mini-Flag Blast!
                eng.state["open_position"] = None
                eng.last_exit_ts = 0.0
                eng.last_gamma_exit_ts = 0.0
                eng.spot_histories["SENSEX"].clear()
                for s_pt in (83320.0, 83420.0, 83530.0, 83545.0, 83555.0, 83550.0, 83560.0):
                    eng.spot_histories["SENSEX"].append({"ts": 1, "time": "11:30", "spot": s_pt, "vwap": 83500.0, "pcr": 1.15})
                eng._evaluate_auto_signal_locked("SENSEX", ch)
                p_mini = eng.state["open_position"]
                assert p_mini is not None and p_mini["kind"] == "GAMMA_BLAST" and "Mini-Flag" in p_mini["reason"], p_mini

                # 4C. DEBIT_SPREAD scales to 2 Lots automatically on Rs.2L capital!
                eng.state["config"]["auto_compounding"] = True
                eng.state["config"]["compounding_lot_multiplier"] = 2
                eng.state["open_position"] = None
                ok_ds, msg_ds = eng._open_debit_spread_position_locked(
                    "SENSEX",
                    {"direction": "BULL_CALL", "opt_type": "CE", "buy_strike": 83500, "sell_strike": 83700, "buy_ltp": 95.0, "sell_ltp": 45.0, "net_debit": 50.0, "qty": 20, "cost": 1000.0},
                    "Unit Test 2-Lot Debit",
                    "AUTO",
                )
                assert ok_ds, msg_ds
                assert eng.state["open_position"]["lots"] == 2 and eng.state["open_position"]["qty"] == 40

            # 5. Offline deterministic backtest check for GAMMA_BLAST
            bars = backtest_engine.fetch_yahoo_ohlc("NIFTY", range_str="60d", interval="15m") if False else [
                {"date": "2026-12-01", "open": 25000, "high": 25020, "low": 24990, "close": 25010} for _ in range(10)
            ]
            d_bars = [{"date": "2026-11-30", "open": 24900, "high": 25050, "low": 24850, "close": 25000}, {"date": "2026-12-01", "open": 25000, "high": 25200, "low": 24980, "close": 25150}]
            bt_g = backtest_engine.run_safe75k_backtest("NIFTY", bars_15m=bars, daily_bars=d_bars, strategy="GAMMA_BLAST")
            assert bt_g["strategy"] == "GAMMA_BLAST" and bt_g["days_tested"] == 1
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_one_lakh_pro_split_profile() -> None:
    """Verify Weekly Rs.1,00,000 Compounding + Rs.25,000 Gamma Blast Split & /api/one_lakh."""
    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state_1l.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades_1l.csv"
            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            eng.state["realized_pnl"] = -5000.0
            eng.state["cash"] = 70000.0
            s1l = eng.configure_one_lakh_pro(reset_trades=True)
            assert s1l["wallet"]["starting_capital"] == 100000.0
            assert s1l["wallet"]["cash"] == 100000.0
            assert s1l["wallet"]["equity"] == 100000.0
            assert s1l["wallet"]["realized_pnl"] == 0.0
            assert s1l["strategy_mode"] == "AGY_QUANT"
            assert s1l["gamma_blast_enabled"] is True
            assert s1l["config"]["selling_pool_inr"] == 75000.0
            assert s1l["config"]["gamma_pool_inr"] == 25000.0
            assert s1l["config"]["gamma_budget_inr"] == 20000.0
            assert s1l["config"]["daily_profit_goal"] == 25000.0
            assert s1l["config"]["max_daily_loss"] == 15000.0
            assert s1l["config"]["f1_team_enabled"] is True
            assert s1l["compounding"]["lot_multiplier"] == 1
            assert s1l["compounding"]["gamma_pool_inr"] == 25000.0
            assert s1l["compounding"]["selling_pool_inr"] == 75000.0

            # HTTP /api/one_lakh & Telegram /1l smoke test
            srv = ThreadingHTTPServer(("127.0.0.1", 0), paper_server.make_handler(eng, {"pc": "http://127.0.0.1", "mobile": "http://127.0.0.1"}))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/one_lakh",
                    data=json.dumps({"reset_trades": True, "capital": 100000, "gamma_pool": 25000}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=5) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    assert res["wallet"]["starting_capital"] == 100000.0
                    assert res["config"]["gamma_pool_inr"] == 25000.0
                reply = paper_server.handle_telegram_command(eng, "https://cloud.test", "/1l")
                assert "1 LAKH PRO" in reply and "Gamma Rs.25,000" in reply and "Goal-Aware Rotate Brain" in reply
            finally:
                srv.shutdown()
                srv.server_close()

            # Verify Goal-Aware Quantum Rotation Brain: STALL_PROFIT_HARVEST, EARLY_VWAP_FLIP, GOAL_SNIPER_EXIT & 5s Rotate
            import time as _time
            s1 = eng.configure_one_lakh_pro(reset_trades=True, daily_goal=5000.0, max_entries=25)
            assert s1["config"]["trailing_lock_trigger_inr"] == 420.0
            assert s1["config"]["max_auto_trades_per_day"] == 25
            assert s1["compounding"]["remaining_goal_inr"] == 5000.0

            with eng.lock:
                # 1) Stagnation Profit Harvest on held DEBIT_SPREAD after 12m idle in green (+Rs.325)
                ok_ds, _ = eng._open_debit_spread_position_locked(
                    "NIFTY",
                    {"direction": "BULL_CALL", "opt_type": "CE", "buy_strike": 25700, "sell_strike": 25800, "buy_ltp": 90.0, "sell_ltp": 45.0, "net_debit": 45.0, "qty": 65, "cost": 2925.0},
                    "Unit Stall Harvest",
                    "AUTO",
                )
                assert ok_ds
                eng.state["open_position"]["entry_ts"] = _time.time() - 760.0
                eng.state["open_position"]["peak_pnl_ts"] = _time.time() - 260.0
                eng.state["open_position"]["peak_pnl"] = 325.0
                ch_stall = {"spotLtp": 25740.0, "strikes": [{"strike": 25700, "callLtp": 95.0}, {"strike": 25800, "callLtp": 45.0}]}
                eng._update_open_position_locked(ch_stall, "NIFTY")
                assert eng.state["open_position"] is None
                assert eng.state["closed_trades"][0]["exit_reason"] == "STALL_PROFIT_HARVEST"
                assert eng.last_exit_reason == "STALL_PROFIT_HARVEST"

                # 2) Early VWAP-Flip Cut on DEBIT_SPREAD requires >=75s held + 12 consecutive flip ticks (no 3-sec chop exit!)
                ok_fl, _ = eng._open_debit_spread_position_locked(
                    "NIFTY",
                    {"direction": "BULL_CALL", "opt_type": "CE", "buy_strike": 25700, "sell_strike": 25800, "buy_ltp": 90.0, "sell_ltp": 45.0, "net_debit": 45.0, "qty": 65, "cost": 2925.0},
                    "Unit Early Flip",
                    "AUTO",
                )
                assert ok_fl
                eng.vwap_acc["NIFTY"] = {"num": 25800.0, "den": 1.0, "last_spot": 25770.0, "val": 25800.0}
                ch_flip_ds = {"spotLtp": 25770.0, "strikes": [{"strike": 25700, "callLtp": 85.0}, {"strike": 25800, "callLtp": 44.0}]}  # cur=41 (-260)
                for _ in range(3):
                    eng._update_open_position_locked(ch_flip_ds, "NIFTY")
                assert eng.state["open_position"] is not None, "Must NOT exit on 3-sec flip noise right after entry"
                eng.state["open_position"]["entry_ts"] = _time.time() - 85.0
                for _ in range(12):
                    eng._update_open_position_locked(ch_flip_ds, "NIFTY")
                assert eng.state["open_position"] is None
                assert eng.state["closed_trades"][0]["exit_reason"] == "EARLY_VWAP_FLIP"

                # 3) Goal Sniper Exit when prior trades made +4,300 & open trade crosses remaining (+700 + 90 buf)
                today_s = eng.state["last_trade_date"]
                eng.state["closed_trades"] = [{"id": "G-PREV", "date": today_s, "symbol": "NIFTY", "contract": "NIFTY PREV", "qty": 65, "entry_ltp": 50.0, "exit_ltp": 116.15, "gross_pnl": 4300.0, "charges": 0.0, "pnl": 4300.0, "exit_reason": "TARGET_2_HIT", "mode": "AUTO"}]
                eng._append_trade_csv = lambda row: None
                # Reset realized cache via direct trade with realized_pnl sync
                ok_gs, _ = eng._open_debit_spread_position_locked(
                    "NIFTY",
                    {"direction": "BULL_CALL", "opt_type": "CE", "buy_strike": 25700, "sell_strike": 25800, "buy_ltp": 90.0, "sell_ltp": 45.0, "net_debit": 45.0, "qty": 65, "cost": 2925.0},
                    "Unit Goal Sniper",
                    "AUTO",
                )
                assert ok_gs
                # cur spread 57.5 => (57.5 - 45) * 65 = +812.50 >= (700 + 90)
                ch_goal = {"spotLtp": 25820.0, "strikes": [{"strike": 25700, "callLtp": 107.5}, {"strike": 25800, "callLtp": 50.0}]}
                eng._update_open_position_locked(ch_goal, "NIFTY")
                assert eng.state["open_position"] is None
                assert eng.state["closed_trades"][0]["exit_reason"] == "GOAL_SNIPER_EXIT"

            # 4) Fast Conviction Extraction >= 75 unlocks BUY_OPTION cleanly even after DEBIT_SPREAD
            eng.configure_one_lakh_pro(reset_trades=True)
            eng.set_controls(active_symbol="NIFTY", auto_trade=True)
            with eng.lock:
                eng.state["config"]["gamma_blast_enabled"] = False
                eng.state["closed_trades"] = [{"id": "DS-OLD", "date": eng.state["last_trade_date"], "symbol": "NIFTY", "contract": "NIFTY 25700/25800 CE DEBIT", "qty": 65, "entry_ltp": 45.0, "exit_ltp": 40.0, "pnl": -325.0, "exit_reason": "STOP_LOSS", "mode": "AUTO"}]
                eng.last_exit_ts = 0.0
                eng.opening_ranges["NIFTY"] = {"date": eng.state["last_trade_date"], "orh": 25900.0, "orl": 25700.0}
                eng.vwap_acc["NIFTY"] = {"num": 25760.0, "den": 1.0, "last_spot": 25825.0, "val": 25760.0}
                eng.mtf_trends["NIFTY"] = {"alignment": "STRONG_BULL"}
                eng.spot_histories["NIFTY"].clear()
                for sx in (25765.0, 25775.0, 25795.0, 25825.0):
                    eng.spot_histories["NIFTY"].append({"ts": 1, "time": "10:10", "spot": sx, "vwap": 25760.0, "pcr": 1.15})
                ch_fast = {
                    "spotLtp": 25825.0,
                    "pcr": 1.18,
                    "maxPutOiStrike": 25600,
                    "maxCallOiStrike": 26200,
                    "strikes": [
                        {"strike": 25800, "callLtp": 120.0, "putLtp": 95.0, "callOiChg": -180000, "putOiChg": 320000},
                        {"strike": 25850, "callLtp": 92.0, "putLtp": 120.0, "callOiChg": -120000, "putOiChg": 240000},
                    ],
                }
                eng.latest_chains["NIFTY"] = ch_fast
                snap_v3 = eng.get_snapshot_locked()
                assert snap_v3["quant_regime"]["conviction_score"] >= 75, snap_v3["quant_regime"]
                eng._evaluate_auto_signal_locked("NIFTY", ch_fast)
                assert eng.state["open_position"] is not None
                assert eng.state["open_position"]["kind"] == "BUY_OPTION"
                assert "FAST-TRACK" in eng.state["open_position"]["reason"]
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_three_agent_profit_safety_skills() -> None:
    """Verify Skill #1 Day Ratchet Floor, Skill #2 DEFAULT_PROFILE=1L_PRO Recovery & Skill #3 Auto Index Switch."""
    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    orig_def, orig_ax, orig_ab = os.environ.get("DEFAULT_PROFILE"), os.environ.get("AUTO_INDEX_SWITCH"), os.environ.get("AUTO_TRADE_ON_BOOT")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state_skills.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades_skills.csv"

            # Skill #2: Boot from fresh container with DEFAULT_PROFILE=1L_PRO -> auto-restores 1L + Auto-Trade ON
            os.environ["DEFAULT_PROFILE"] = "1L_PRO"
            os.environ["AUTO_INDEX_SWITCH"] = "1"
            os.environ["AUTO_TRADE_ON_BOOT"] = "1"
            eng = paper_engine.PaperTradeEngine(demo_mode=False)
            assert eng.state["starting_capital"] == 100000.0
            assert eng.state["strategy_mode"] == "AGY_QUANT"
            assert eng.state["auto_trade_enabled"] is True
            assert eng.state["config"]["auto_index_switch"] is True
            assert eng.state["config"]["f1_team_enabled"] is True
            assert eng.state["config"]["daily_profit_goal"] == 25000.0
            assert eng.state["config"]["max_daily_loss"] == 15000.0
            assert eng.state["config"]["gamma_pool_inr"] == 25000.0
            eng.configure_one_lakh_pro(reset_trades=True, daily_goal=5000.0, max_daily_loss=5000.0)
            eng.set_controls(auto_trade=True)

            with eng.lock:
                eng._append_trade_csv = lambda row: None
                # Skill #1: Day Ratchet Lock arms +2,100 floor when realized crosses +3,000 (>= 60% of 5k goal)
                td = eng.state["last_trade_date"]
                eng.state["closed_trades"] = [
                    {"id": "R-1", "date": td, "symbol": "NIFTY", "contract": "NIFTY WIN", "qty": 65, "entry_ltp": 50.0, "exit_ltp": 96.15, "pnl": 3000.0, "exit_reason": "TARGET_2_HIT", "mode": "AUTO"}
                ]
                dp, fl = eng._update_day_ratchet_locked()
                assert dp == 3000.0 and fl == 2100.0
                # Open trade drops day profit to <= floor - 100 (1992.5 <= 2000) before SL (29.25) -> DAY_RATCHET_LOCK closes immediately!
                ok_d, _ = eng._open_debit_spread_position_locked(
                    "NIFTY",
                    {"direction": "BULL_CALL", "opt_type": "CE", "buy_strike": 25700, "sell_strike": 25800, "buy_ltp": 90.0, "sell_ltp": 45.0, "net_debit": 45.0, "qty": 65, "cost": 2925.0},
                    "Unit Ratchet Test",
                    "AUTO",
                )
                assert ok_d
                # spread cur = 29.5 (> sl_ltp 29.25) => (29.5 - 45) * 65 = -1007.5 => 3000 - 1007.5 = 1992.5 <= 2000 -> DAY_RATCHET_LOCK!
                ch_drop = {"spotLtp": 25720.0, "strikes": [{"strike": 25700, "callLtp": 68.5}, {"strike": 25800, "callLtp": 39.0}]}
                eng._update_open_position_locked(ch_drop, "NIFTY")
                assert eng.state["open_position"] is None
                assert eng.state["closed_trades"][0]["exit_reason"] == "DAY_RATCHET_LOCK"

                # Skill #3: Smart NIFTY <-> SENSEX Auto-Opportunity Switcher
                eng.state["active_symbol"] = "NIFTY"
                eng.state["closed_trades"] = []
                eng._last_idx_switch_ts = 0.0
                eng.vwap_acc["NIFTY"] = {"num": 25750.0, "den": 1.0, "last_spot": 25752.0, "val": 25750.0}
                eng.vwap_acc["SENSEX"] = {"num": 83500.0, "den": 1.0, "last_spot": 83820.0, "val": 83500.0}
                eng.mtf_trends["SENSEX"] = {"alignment": "STRONG_BULL"}
                eng.spot_histories["NIFTY"].clear()
                eng.spot_histories["SENSEX"].clear()
                for spn, sps in [(25750.0, 83520.0), (25751.0, 83610.0), (25750.0, 83710.0), (25752.0, 83820.0)]:
                    eng.spot_histories["NIFTY"].append({"ts": 1, "time": "10:15", "spot": spn, "vwap": 25750.0, "pcr": 1.0})
                    eng.spot_histories["SENSEX"].append({"ts": 1, "time": "10:15", "spot": sps, "vwap": 83500.0, "pcr": 1.2})
                eng.latest_chains["NIFTY"] = {"spotLtp": 25752.0, "pcr": 1.0, "strikes": [{"strike": 25750, "callLtp": 100.0, "putLtp": 100.0}]}
                eng.latest_chains["SENSEX"] = {
                    "spotLtp": 83820.0,
                    "pcr": 1.25,
                    "strikes": [{"strike": 83800, "callLtp": 250.0, "putLtp": 210.0, "callOiChg": -250000, "putOiChg": 450000}],
                }
                switched = eng._maybe_auto_switch_symbol_locked("NIFTY")
                assert switched == "SENSEX" and eng.state["active_symbol"] == "SENSEX"
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv
        for k, v in (("DEFAULT_PROFILE", orig_def), ("AUTO_INDEX_SWITCH", orig_ax), ("AUTO_TRADE_ON_BOOT", orig_ab)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_f1_three_agent_pitwall_team() -> None:
    """Verify F1 3-Agent Pit-Wall Team (Car #1 Sell 75k + Car #2 Buy/Gamma 25k + F1 Engineer +7.5k/-15k) & Chart Removal."""
    html = (Path(paper_engine.BASE_DIR) / "paper_dashboard.html").read_text(encoding="utf-8")
    assert 'id="spotChart"' not in html
    assert 'id="posContainer2"' in html and 'id="f1RadioBar"' in html

    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state_f1.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades_f1.csv"
            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            s1 = eng.configure_one_lakh_pro(reset_trades=True, daily_goal=7500.0)
            assert s1["wallet"]["daily_profit_goal"] == 7500.0
            assert s1["config"]["max_daily_loss"] == 15000.0
            assert s1["config"]["f1_team_enabled"] is True

            eng.set_controls(active_symbol="NIFTY", auto_trade=True)
            with eng.lock:
                eng._append_trade_csv = lambda row: None
                td = eng.state["last_trade_date"]
                eng.opening_ranges["NIFTY"] = {"date": td, "orh": 25750.0, "orl": 25680.0}
                eng.opening_ranges["SENSEX"] = {"date": td, "orh": 83550.0, "orl": 83480.0}
                eng.vwap_acc["NIFTY"] = {"num": 25700.0, "den": 1.0, "last_spot": 25740.0, "val": 25700.0}
                eng.vwap_acc["SENSEX"] = {"num": 83500.0, "den": 1.0, "last_spot": 83780.0, "val": 83500.0}
                eng.mtf_trends["NIFTY"] = {"alignment": "STRONG_BULL"}
                eng.mtf_trends["SENSEX"] = {"alignment": "STRONG_BULL"}
                for k in range(5):
                    eng.spot_histories["NIFTY"].append({"ts": k, "time": "10:15", "spot": 25710.0 + k * 8.0, "vwap": 25700.0, "pcr": 1.15})
                    eng.spot_histories["SENSEX"].append({"ts": k, "time": "10:15", "spot": 83510.0 + (10.0 if k < 4 else 270.0), "vwap": 83500.0, "pcr": 1.18})

                eng.latest_chains["NIFTY"] = {
                    "spotLtp": 25742.0, "pcr": 1.16, "maxPutOiStrike": 25600, "maxCallOiStrike": 26100,
                    "strikes": [
                        {"strike": 25550, "putLtp": 42.0, "callLtp": 250.0, "callOiChg": 0, "putOiChg": 150000},
                        {"strike": 25600, "putLtp": 54.0, "callLtp": 210.0, "callOiChg": 0, "putOiChg": 180000},
                        {"strike": 25650, "putLtp": 72.0, "callLtp": 170.0, "callOiChg": -120000, "putOiChg": 280000},
                        {"strike": 25700, "putLtp": 92.0, "callLtp": 135.0, "callOiChg": -140000, "putOiChg": 260000},
                        {"strike": 25750, "putLtp": 110.0, "callLtp": 105.0, "callOiChg": -160000, "putOiChg": 220000},
                    ],
                }
                eng.latest_chains["SENSEX"] = {
                    "spotLtp": 83780.0, "pcr": 1.20, "maxPutOiStrike": 83300, "maxCallOiStrike": 84500,
                    "strikes": [
                        {"strike": 83400, "putLtp": 55.0, "callLtp": 420.0, "callOiChg": 0, "putOiChg": 120000},
                        {"strike": 83500, "putLtp": 85.0, "callLtp": 320.0, "callOiChg": -150000, "putOiChg": 300000},
                        {"strike": 83600, "putLtp": 110.0, "callLtp": 265.0, "callOiChg": -170000, "putOiChg": 290000},
                        {"strike": 83700, "putLtp": 140.0, "callLtp": 220.0, "callOiChg": -200000, "putOiChg": 310000},
                        {"strike": 83800, "putLtp": 180.0, "callLtp": 185.0, "callOiChg": -220000, "putOiChg": 350000},
                        {"strike": 84200, "putLtp": 450.0, "callLtp": 18.0, "callOiChg": -190000, "putOiChg": 100000},
                    ],
                }

                # Both Car #1 (Sell Driver) AND Car #2 (Buy/Gamma Driver) open CONCURRENTLY!
                eng._evaluate_f1_team_locked("NIFTY")
                snap = eng.get_snapshot_locked()
                assert snap["open_position"] is not None, "Car #1 SELL_DRIVER must open"
                assert snap["open_position_2"] is not None, "Car #2 BUY_DRIVER must open concurrently"
                assert snap["f1_telemetry"]["pace_mode"] == "PUSH_FULL"

                # Simulate combined MTM hitting >= 7,500 Goal -> Agent #3 Boxes BOTH Cars immediately!
                eng.state["open_position"]["unrealized_pnl"] = 3600.0
                eng.state["open_position_2"]["unrealized_pnl"] = 4100.0
                eng._evaluate_f1_team_locked("NIFTY")
                assert eng.state["open_position"] is None and eng.state["open_position_2"] is None
                assert eng.f1_telemetry["pace_mode"] == "CHECKERED_FLAG_GOAL"
                assert any(t["exit_reason"] == "GOAL_SNIPER_EXIT" for t in eng.state["closed_trades"])
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_nifty_cvd_chart_and_half_hourly_schedule() -> None:
    import cvd_chart

    orig_state = paper_engine.STATE_FILE
    orig_csv = paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "paper_state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "paper_trades.csv"

            sample_bars = [
                {"ts": 1700000100 + i * 300, "date": "2026-12-21", "time": f"{9 + (15 + i * 5) // 60:02d}:{(15 + i * 5) % 60:02d}",
                 "open": 24100.0 + i * 8, "high": 24130.0 + i * 9, "low": 24090.0 + i * 6, "close": 24120.0 + i * 8}
                for i in range(18)
            ]
            # Rejection candle near highs to form Supply Zone
            sample_bars[-1] = {
                "ts": 1700000100 + 18 * 300, "date": "2026-12-21", "time": "10:45",
                "open": 24250.0, "high": 24295.0, "low": 24210.0, "close": 24215.0,
            }
            sample_vol_bars = [
                {"ts": b["ts"], "open": 262.0, "high": 264.0, "low": 261.0, "close": 263.6 if i < 18 else 261.3, "volume": 50000 + i * 2500}
                for i, b in enumerate(sample_bars)
            ]
            chain = {"spotLtp": 24215.0, "pcr": 1.12, "maxCallOiStrike": 24300, "maxPutOiStrike": 24100}
            snap_cvd = cvd_chart.compute_nifty_cvd_snapshot(
                bars_5m=sample_bars,
                vol_bars_5m=sample_vol_bars,
                chain=chain,
            )
            assert snap_cvd["zones"]["supply_high"] > snap_cvd["zones"]["supply_low"]
            assert snap_cvd["zones"]["demand_high"] > snap_cvd["zones"]["demand_low"]
            assert snap_cvd["zones"]["supply_low"] > snap_cvd["zones"]["demand_high"]
            assert snap_cvd["cvd_value"] != 0
            assert snap_cvd["timeframe"] == "15m"
            assert snap_cvd["decision_code"] in (
                "A+_CE_SETUP", "A+_PE_SETUP", "OI_CALL_WALL_CAREFUL", "OI_PUT_WALL_CAREFUL",
                "CE_SIDE_BIAS", "PE_SIDE_BIAS", "SUPPLY_SELLERS_CAREFUL",
                "DEMAND_BUYERS_CAREFUL", "REVERSAL_BUYERS_ENTERING",
                "REVERSAL_SELLERS_ENTERING", "SIDEWAYS_WAIT",
            )
            assert "confluence" in snap_cvd and snap_cvd["confluence"]["conf_score"] in (0, 1, 2, 3)
            assert -200 <= snap_cvd["last_15m_score"] <= 200
            assert all(-200 <= b["delta_score"] <= 200 for b in snap_cvd["bars"])
            assert max(abs(b["delta_score"]) for b in snap_cvd["bars"]) == 200
            # Explicit 3/3 A+ Bearish & Call-Wall Block unit checks
            cf_bear = cvd_chart._evaluate_three_pillar_confluence(
                spot=25520.0, vwap=25600.0,
                zones={"call_wall": 25700, "put_wall": 25300},
                sess_buy_pct=34.0, sess_sell_pct=66.0,
                last_bar={"delta": -45000, "buy_pct": 25.0, "sell_pct": 75.0},
                cvd_current=-180000,
                chain={"maxCallOiStrike": 25700, "maxPutOiStrike": 25300, "pcr": 0.72, "strikes": []},
            )
            assert cf_bear["bear_pts"] == 3 and cf_bear["conf_dir"] == "PE"
            cf_wall = cvd_chart._evaluate_three_pillar_confluence(
                spot=25588.0, vwap=25550.0,
                zones={"call_wall": 25600, "put_wall": 25400},
                sess_buy_pct=62.0, sess_sell_pct=38.0,
                last_bar={"delta": 35000, "buy_pct": 68.0, "sell_pct": 32.0},
                cvd_current=120000,
                chain={"maxCallOiStrike": 25600, "maxPutOiStrike": 25400, "pcr": 1.15, "strikes": [{"strike": 25600, "callOiChg": 80000}]},
            )
            assert cf_wall["at_call_wall"] is True and cf_wall["oi_vote"] == "WALL_CE"
            assert abs((snap_cvd["session_buy_pct"] + snap_cvd["session_sell_pct"]) - 100.0) <= 0.2
            assert "NIFTYBEES" in snap_cvd["cvd_source"]

            png_bytes = cvd_chart.render_nifty_cvd_png(snap_cvd)
            assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
            assert len(png_bytes) > 2500

            sent_photos = []

            def fake_photo_send(tok: str, cid: str, payload: bytes, cap: str, fname: str):
                sent_photos.append((tok, cid, len(payload), cap, fname))
                return True, "Mock Photo Sent"

            notifier = TelegramNotifier(
                sender_fn=lambda t, c, m: (True, "Mock Text"),
                photo_sender_fn=fake_photo_send,
            )
            notifier._get_creds = lambda: ("mock_token", "99999")
            eng = paper_engine.PaperTradeEngine(demo_mode=False, notifier=notifier)
            eng.latest_chains["NIFTY"] = chain

            ok, detail, out_snap = eng.send_cvd_supply_demand_chart(bars_5m=sample_bars, vol_bars_5m=sample_vol_bars)
            assert ok and "Mock Photo Sent" in detail and out_snap is not None
            assert len(sent_photos) == 1
            cap_txt = sent_photos[0][3]
            assert len(cap_txt.splitlines()) == 7, f"Expected clean 7-line caption, got:\n{cap_txt}"
            assert "NIFTY 15M" in cap_txt
            assert "Plan:" in cap_txt
            assert "Score (-200..+200):" in cap_txt
            assert "Supply:" in cap_txt and "Demand:" in cap_txt
            assert "Buy " in cap_txt and "Sell " in cap_txt

            # SENSEX 15m chart scaling + HDFCSENSEX proxy + auto-follow gamma_sensex_only!
            sx_bars = [
                {
                    "ts": b["ts"], "date": b["date"], "time": b["time"],
                    "open": round(b["open"] * 3.25, 1), "high": round(b["high"] * 3.25, 1),
                    "low": round(b["low"] * 3.25, 1), "close": round(b["close"] * 3.25, 1),
                    "volume": 0,
                }
                for b in sample_bars
            ]
            sx_chain = {
                "spotLtp": 83000.0, "pcr": 1.12, "maxCallOiStrike": 83200, "maxPutOiStrike": 82800,
                "strikes": [{"strike": 83200, "callOiChg": 50000}, {"strike": 82800, "putOiChg": 60000}],
            }
            eng.state["config"]["gamma_sensex_only"] = True
            eng.latest_chains["SENSEX"] = sx_chain
            ok_sx, _, snap_sx = eng.send_cvd_supply_demand_chart(bars_5m=sx_bars, vol_bars_5m=sample_vol_bars)
            assert ok_sx and snap_sx["symbol"] == "SENSEX" and "HDFCSENSEX" in snap_sx["cvd_source"]
            sx_cap = sent_photos[-1][3]
            assert "SENSEX 15M" in sx_cap and len(sx_cap.splitlines()) == 7 and "Plan:" in sx_cap
            assert sent_photos[-1][4].startswith("sensex_cvd_")
            assert (snap_sx["zones"]["supply_high"] - snap_sx["zones"]["supply_low"]) >= 50
            eng.state["config"]["gamma_sensex_only"] = False

            # 15-min Schedule check: Mon 10:00, 10:15, 10:30, 10:45, 11:00 trigger once; 10:01 & 10:07 skip; Sun skips
            orig_fetch = cvd_chart.fetch_niftybees_5m_bars
            orig_y = cvd_chart.fetch_yahoo_ohlc
            cvd_chart.fetch_yahoo_ohlc = lambda *a, **kw: sample_bars
            cvd_chart.fetch_niftybees_5m_bars = lambda *a, **kw: sample_vol_bars
            try:
                from datetime import datetime as _dt

                with eng.lock:
                    assert eng._maybe_send_cvd_chart_locked(_dt(2026, 12, 20, 10, 0)) is False, "Sunday must skip"
                    assert eng._maybe_send_cvd_chart_locked(_dt(2026, 12, 21, 10, 7)) is False, "10:07 not 15m close"
                    assert eng._maybe_send_cvd_chart_locked(_dt(2026, 12, 21, 10, 0)) is True, "Mon 10:00 must fire"
                    assert eng._maybe_send_cvd_chart_locked(_dt(2026, 12, 21, 10, 1)) is False, "Mon 10:01 repeat must skip"
                    assert eng._maybe_send_cvd_chart_locked(_dt(2026, 12, 21, 10, 15)) is True, "Mon 10:15 must fire"
                    assert eng._maybe_send_cvd_chart_locked(_dt(2026, 12, 21, 10, 30)) is True, "Mon 10:30 must fire"
                    assert eng._maybe_send_cvd_chart_locked(_dt(2026, 12, 21, 10, 45)) is True, "Mon 10:45 must fire"
                    assert eng._maybe_send_cvd_chart_locked(_dt(2026, 12, 21, 11, 0)) is True, "Mon 11:00 must fire"

                import time as _t
                for _ in range(40):
                    if len(sent_photos) >= 6:
                        break
                    _t.sleep(0.05)
                assert len(sent_photos) >= 6, f"Expected >=6 sent_photos, got {len(sent_photos)}"
                _t.sleep(0.1)
            finally:
                cvd_chart.fetch_niftybees_5m_bars = orig_fetch
                cvd_chart.fetch_yahoo_ohlc = orig_y
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_anti_machine_gun_quote_glitch_and_audit_ledger() -> None:
    import time as _t

    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades.csv"

            # 1) Quote Glitch Shield on SMART_SPREAD: 1-poll spike 28.45 -> 95.71 must NOT close!
            eng = paper_engine.PaperTradeEngine(demo_mode=True)
            eng.configure_one_lakh_pro(reset_trades=True)
            with eng.lock:
                ok_sp, _ = eng._open_spread_position_locked(
                    "NIFTY",
                    {"opt_type": "CE", "direction": "BEAR_CALL", "sell_strike": 25600, "buy_strike": 25700, "sell_ltp": 98.45, "buy_ltp": 70.0, "net_credit": 28.45, "qty": 65, "margin_blocked": 30000.0},
                    "Glitch Guard Test",
                    "AUTO",
                    smart=True,
                )
                assert ok_sp
                ch_glitch = {"spotLtp": 25610.0, "strikes": [{"strike": 25600, "callLtp": 96.0}, {"strike": 25700, "callLtp": 0.29}]}
                eng._update_open_position_locked(ch_glitch, "NIFTY")
                assert eng.state["open_position"] is not None, "Single-poll 95.71 glitch must be ignored"
                assert eng.state["open_position"]["current_ltp"] == 28.45

                # Normal real recovery after glitch resets counter cleanly
                ch_norm = {"spotLtp": 25580.0, "strikes": [{"strike": 25600, "callLtp": 86.0}, {"strike": 25700, "callLtp": 58.0}]}
                eng._update_open_position_locked(ch_norm, "NIFTY")
                assert eng.state["open_position"] is not None and eng.state["open_position"]["sl_glitch_count"] == 0

                # Real SL (< 1.85x entry, >= sl_ltp 36.99) triggers clean exit & preserves audit_trades across reset!
                ch_real_sl = {"spotLtp": 25630.0, "strikes": [{"strike": 25600, "callLtp": 110.0}, {"strike": 25700, "callLtp": 71.0}]}
                eng._update_open_position_locked(ch_real_sl, "NIFTY")
                assert eng.state["open_position"] is None
                assert eng.state["closed_trades"][0]["kind"] == "CREDIT_SPREAD"
                assert eng.state["closed_trades"][0]["cost"] == 30000.0

            # 2) Reset-Safe Audit Ledger survives reset_wallet & exports ALL_DAY_AUDIT in CSV!
            eng.reset_wallet(100000.0)
            assert len(eng.state["closed_trades"]) == 0
            assert len(eng.state["audit_trades"]) == 1
            csv_txt = eng.export_scorecard_csv()
            assert "ALL_DAY_AUDIT" in csv_txt and "AUDIT_RESET_SAFE" in csv_txt

            # 3) F1 Lock Guard: toggling GAMMA_BLAST keeps F1 Team ON instead of dropping back to standalone
            eng.configure_one_lakh_pro(reset_trades=False)
            snap_g = eng.configure_gamma_blast(reset_trades=False, budget_inr=6500.0, enable=True)
            assert snap_g["config"]["f1_team_enabled"] is True
            assert snap_g["strategy_mode"] == "AGY_QUANT"

            # 4) Gamma Anti-Machine-Gun Guard: live epoch ticks spanning < 90s must NOT trigger fake Squeeze,
            #    and Gamma cooldown + max 5 shots/day enforce discipline!
            eng_live = paper_engine.PaperTradeEngine(demo_mode=False)
            with eng_live.lock:
                eng_live.state["demo_mode"] = False
                eng_live.vwap_acc["NIFTY"] = {"num": 25650.0, "den": 1.0, "last_spot": 25580.0, "val": 25650.0}
                now_ep = _t.time()
                # Only 12 seconds of ticks -> must NOT pass real >=90s/120s compression window!
                eng_live.spot_histories["NIFTY"].clear()
                for k in range(10):
                    eng_live.spot_histories["NIFTY"].append({"ts": now_ep - (10 - k), "time": "10:30", "spot": 25595.0, "vwap": 25650.0, "pcr": 0.9})
                ch_bear = {
                    "spotLtp": 25560.0, "pcr": 0.85, "maxPutOiStrike": 25500, "maxCallOiStrike": 25700,
                    "strikes": [{"strike": 25500, "putLtp": 42.0, "callLtp": 120.0, "putOiChg": -30000, "callOiChg": 50000}],
                }
                fired_fast = eng_live._try_gamma_blast_signal_locked(
                    "NIFTY", ch_bear, list(eng_live.spot_histories["NIFTY"]), 25560.0, 25595.0, False, True, 25650.0, eng_live.state["config"], eng_live.state["metrics"], standalone=True
                )
                assert fired_fast is False, "10-sec tick burst must NOT fire Gamma Blast"

                # Cooldown blocks re-entry right after a Gamma exit even when squeezed (pin clock to 10:30 IST so test passes 24/7)
                from datetime import datetime as _dtt
                orig_dt_cls = paper_engine.datetime

                class _Fixed1030(_dtt):
                    @classmethod
                    def now(cls, tz=None):
                        return _dtt(2026, 12, 22, 10, 30, 0)

                paper_engine.datetime = _Fixed1030
                try:
                    eng_live.spot_histories["NIFTY"].clear()
                    for k in range(8):
                        eng_live.spot_histories["NIFTY"].append({"ts": now_ep - 300 + k * 35, "time": "10:30", "spot": 25590.0 + (k % 2) * 8.0, "vwap": 25650.0, "pcr": 0.9})
                    eng_live.last_gamma_exit_ts = now_ep - 20.0  # only 20s since last Gamma exit (< 60s)
                    fired_cd = eng_live._try_gamma_blast_signal_locked(
                        "NIFTY", ch_bear, list(eng_live.spot_histories["NIFTY"]), 25560.0, 25590.0, False, True, 25650.0, eng_live.state["config"], eng_live.state["metrics"], standalone=True
                    )
                    assert fired_cd is False and "GAMMA COOLDOWN" in eng_live.state["metrics"]["last_skip_reason"]
                finally:
                    paper_engine.datetime = orig_dt_cls

            # 5) Upgraded Gamma Profit Lock (1.35x -> 1.15x floor, 1.60x -> 1.32x floor, NEVER exits on STALL_PROFIT_HARVEST!)
            eng_rl = paper_engine.PaperTradeEngine(demo_mode=True)
            with eng_rl.lock:
                eng_rl.state["open_position"] = {
                    "id": "GB-TEST", "kind": "GAMMA_BLAST", "date": eng_rl.state["last_trade_date"], "symbol": "NIFTY",
                    "contract": "NIFTY 25600 CE", "strike": 25600, "opt_type": "CE", "qty": 65, "lots": 1,
                    "entry_time": "10:30:00", "entry_ltp": 100.0, "current_ltp": 100.0, "peak_ltp": 100.0,
                    "sl_ltp": 75.0, "target1_ltp": 200.0, "target2_ltp": 400.0, "target_ltp": 400.0,
                    "t1_hit": False, "trail_active": False, "cost": 6500.0, "entry_ts": _t.time() - 800.0,
                    "peak_pnl": 3500.0, "peak_pnl_ts": _t.time() - 300.0, "mode": "AUTO", "reason": "ATM Single Lot",
                }
                # +60% surge -> locks >= +38% (138.0), does NOT scalp-exit on STALL!
                eng_rl._update_open_position_locked({"spotLtp": 25650.0, "strikes": [{"strike": 25600, "callLtp": 160.0}]}, "NIFTY")
                assert eng_rl.state["open_position"] is not None
                assert eng_rl.state["open_position"]["sl_ltp"] >= 138.0
                # Reversal to 137.0 exits at >= T1 Profit (+37%+)
                eng_rl._update_open_position_locked({"spotLtp": 25620.0, "strikes": [{"strike": 25600, "callLtp": 137.0}]}, "NIFTY")
                assert eng_rl.state["open_position"] is None
                assert "ROCKET_TRAIL" in eng_rl.state["closed_trades"][0]["exit_reason"]
                assert eng_rl.state["closed_trades"][0]["pnl"] > 2000.0

            # 6) 1L Total Capital (Rs.75k Selling + Rs.25k Gamma Blast Pool with Rs.20k Max Lots, 50 Entries, NIFTY Only, Till 15:25)
            eng_1l_exp = paper_engine.PaperTradeEngine(demo_mode=False)
            s_1l_exp = eng_1l_exp.configure_one_lakh_pro(
                reset_trades=True,
                capital=100000.0,
                gamma_pool=25000.0,
                gamma_shot_budget=20000.0,
                max_entries=50,
                gamma_nifty_only=True,
                square_off_hhmm="15:25",
                gamma_max_shots_day=50,
            )
            assert s_1l_exp["wallet"]["starting_capital"] == 100000.0
            assert s_1l_exp["config"]["selling_pool_inr"] == 75000.0
            assert s_1l_exp["config"]["gamma_pool_inr"] == 25000.0
            assert s_1l_exp["config"]["gamma_budget_inr"] == 20000.0
            assert s_1l_exp["config"]["gamma_nifty_only"] is True
            assert s_1l_exp["config"]["max_auto_trades_per_day"] == 50
            assert s_1l_exp["config"]["square_off_hhmm"] == "15:25"

            # Standalone GAMMA 25K Profile check + Max-Lot ITM/ATM/OTM + T1->T2 Lock
            eng_exp = paper_engine.PaperTradeEngine(demo_mode=False)
            g25 = eng_exp.configure_gamma_25k_expiry(reset_trades=True)
            assert g25["wallet"]["starting_capital"] == 25000.0
            assert g25["active_symbol"] == "NIFTY"
            assert g25["strategy_mode"] == "GAMMA_BLAST"
            assert g25["config"]["gamma_budget_inr"] == 20000.0
            assert g25["config"]["gamma_nifty_only"] is True
            assert g25["config"]["max_auto_trades_per_day"] == 50
            assert g25["config"]["square_off_hhmm"] == "15:25"
            assert eng_exp.is_live_market_open(datetime(2026, 12, 22, 15, 21), end_hhmm="15:23") is True
            assert eng_exp.is_live_market_open(datetime(2026, 12, 22, 15, 25), end_hhmm="15:23") is False

            # Multi-lot scaling inside Rs.20,000 across ITM/ATM/OTM (e.g. Rs.50 option x 65 qty = Rs.3,250/lot -> 6 lots = Rs.19,500)
            ch_exp = {
                "spotLtp": 25600.0,
                "strikes": [
                    {"strike": 25550, "callLtp": 95.0, "putLtp": 38.0, "callOiChg": -10000, "putOiChg": 5000},
                    {"strike": 25600, "callLtp": 50.0, "putLtp": 52.0, "callOiChg": -80000, "putOiChg": 20000},
                    {"strike": 25650, "callLtp": 28.0, "putLtp": 85.0, "callOiChg": -40000, "putOiChg": 10000},
                ],
            }
            pick_1 = eng_exp._pick_gamma_blast_strike("NIFTY", ch_exp, "CE", 25000.0, budget=20000.0, z_score=0.8)
            assert pick_1 is not None and pick_1[3] == 1
            eng_exp.state["config"]["lot_mode"] = "AS_PER_CAPITAL"
            pick_exp = eng_exp._pick_gamma_blast_strike("NIFTY", ch_exp, "CE", 25000.0, budget=20000.0, z_score=0.8)
            assert pick_exp is not None and pick_exp[3] >= 3 and (pick_exp[1] * pick_exp[2]) <= 20000.0
            # SENSEX strictly blocked when gamma_nifty_only=True
            assert eng_exp._try_gamma_blast_signal_locked("SENSEX", ch_exp, [], 83500.0, 83480.0, True, False, 83450.0, eng_exp.state["config"], eng_exp.state["metrics"]) is False
            # T1 Hit (1.30x) books 1/3rd lots (GAMMA_T1_PARTIAL) + locks 1.25x floor on remaining 2/3rds lots!
            assert eng_exp.state["config"]["gamma_sl_pct"] == 18.0
            with eng_exp.lock:
                ok_g, _ = eng_exp._open_gamma_blast_position_locked("NIFTY", 25600, "CE", 50.0, 390, 6, "Test T1 Lock", "AUTO")
                assert ok_g
                assert eng_exp.state["open_position"]["sl_ltp"] == 41.0  # -18% initial SL (50 * 0.82)
                eng_exp._update_open_position_locked({"spotLtp": 25635.0, "strikes": [{"strike": 25600, "callLtp": 65.5}]}, "NIFTY")
                assert eng_exp.state["open_position"]["t1_hit"] is True
                assert eng_exp.state["open_position"]["lots"] == 4 and eng_exp.state["open_position"]["qty"] == 260
                assert eng_exp.state["open_position"]["sl_ltp"] == 62.5  # 1.25x T1 Profit Locked!
                assert eng_exp.state["closed_trades"][0]["exit_reason"] == "GAMMA_T1_PARTIAL"
                assert eng_exp.state["closed_trades"][0]["qty"] == 130
                assert eng_exp.state["closed_trades"][0]["pnl"] > 1800.0
                eng_exp._update_open_position_locked({"spotLtp": 25615.0, "strikes": [{"strike": 25600, "callLtp": 62.0}]}, "NIFTY")
                assert eng_exp.state["open_position"] is None
                assert eng_exp.state["closed_trades"][0]["qty"] == 260
                assert eng_exp.state["closed_trades"][0]["pnl"] > 2800.0
                assert (eng_exp.state["closed_trades"][0]["pnl"] + eng_exp.state["closed_trades"][1]["pnl"]) > 4800.0
                # 20-min flat Gamma Stall Release (peak < 1.15x and live <= entry after 1200s -> frees slot!)
                ok_g2, _ = eng_exp._open_gamma_blast_position_locked("NIFTY", 25600, "CE", 50.0, 390, 6, "Test Stall 20M", "AUTO")
                assert ok_g2
                eng_exp.state["open_position"]["entry_ts"] = _t.time() - 1250.0
                eng_exp._update_open_position_locked({"spotLtp": 25595.0, "strikes": [{"strike": 25600, "callLtp": 49.0}]}, "NIFTY")
                assert eng_exp.state["open_position"] is None
                assert eng_exp.state["closed_trades"][0]["exit_reason"] == "GAMMA_STALL_20M"
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


def test_f1_racecraft_driver_iq_and_25k_milestones() -> None:
    """Verify DAILY_GOAL=25000 persistence, 4-Tier Milestone Ratchet, OI Wall/Climax/CVD Brakes & Loss-Streak Pacing."""
    import os
    import time as _t
    from datetime import datetime as _dt

    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    env_keys = ("DEFAULT_PROFILE", "DAILY_GOAL", "MAX_DAILY_LOSS", "MAX_ENTRIES", "GAMMA_SHOT_BUDGET", "GAMMA_NIFTY_ONLY", "SQUARE_OFF_HHMM")
    orig_env = {k: os.environ.get(k) for k in env_keys}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state_iq.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades_iq.csv"
            os.environ["DEFAULT_PROFILE"] = "1L_PRO"
            os.environ["DAILY_GOAL"] = "25000"
            os.environ["MAX_DAILY_LOSS"] = "15000"
            os.environ["MAX_ENTRIES"] = "50"
            os.environ["GAMMA_SHOT_BUDGET"] = "20000"
            os.environ["GAMMA_NIFTY_ONLY"] = "1"
            os.environ["SQUARE_OFF_HHMM"] = "15:25"
            eng = paper_engine.PaperTradeEngine(demo_mode=False)
            assert eng.state["config"]["daily_profit_goal"] == 25000.0
            assert eng.state["config"]["max_daily_loss"] == 15000.0
            assert eng.state["config"]["gamma_sl_pct"] == 18.0

            with eng.lock:
                eng._append_trade_csv = lambda row: None
                eng.notifier._get_creds = lambda: ("", "")
                td = eng.state["last_trade_date"]
                # 1. 4-Tier Milestone Ratchet Ladder for Rs.25,000 target
                for pnl_val, exp_tier, exp_floor in (
                    (7500.0, 1, 2500.0),
                    (12500.0, 2, 6500.0),
                    (16250.0, 3, 10500.0),
                    (20000.0, 4, 15000.0),
                ):
                    eng.state["closed_trades"] = [
                        {"id": f"M-{exp_tier}", "date": td, "symbol": "NIFTY", "contract": "NIFTY WIN", "qty": 65, "entry_ltp": 50.0, "exit_ltp": 90.0, "pnl": pnl_val, "exit_reason": "ROCKET_TRAIL_2.0x", "mode": "AUTO"}
                    ]
                    dp, fl = eng._update_day_ratchet_locked()
                    assert dp == pnl_val and fl == exp_floor and eng.state["config"]["day_milestone_tier"] == exp_tier, (pnl_val, fl, eng.state["config"]["day_milestone_tier"])

                # 2. VIX<14 Clean Mode (default OFF) bypasses Gap/Expiry Shield, OI Wall, and Climax
                assert eng.state["config"].get("vix14_safeguard_enabled") is False
                assert eng._evaluate_gap_expiry_shield_locked("NIFTY", now_hhmm="09:20", weekday_override=1)["blocked"] is False
                eng.mtf_trends["NIFTY"] = {"alignment": "STRONG_BULL"}
                ch_wall = {
                    "spotLtp": 25585.0,
                    "maxCallOiStrike": 25600,
                    "maxPutOiStrike": 25400,
                    "strikes": [
                        {"strike": 25600, "callLtp": 50.0, "putLtp": 60.0, "callOiChg": 90000, "putOiChg": 10000},
                    ],
                }
                iq_clean = eng._evaluate_f1_driver_iq_locked("NIFTY", ch_wall, 25585.0, 25550.0, 0.9, {"ce_oi_chg": 90000, "pe_oi_chg": 10000}, {"direction": "BULL"})
                assert iq_clean["wall_block_bull"] is False and iq_clean["traffic"] == "OPEN_TRACK"

                # Enable VIX>14 Safeguard -> Gap/Expiry Shield, OI Wall, Climax, CVD all turn ON!
                eng.state["config"]["vix14_safeguard_enabled"] = True
                assert eng.get_snapshot_locked()["vix14_safeguard_enabled"] is True
                assert eng._evaluate_gap_expiry_shield_locked("NIFTY", now_hhmm="09:20", weekday_override=1)["blocked"] is True

                # 3. OI Wall Traffic-Ahead Brake vs Unwinding Breakout
                iq_wall = eng._evaluate_f1_driver_iq_locked("NIFTY", ch_wall, 25585.0, 25550.0, 0.9, {"ce_oi_chg": 90000, "pe_oi_chg": 10000}, {"direction": "BULL"})
                assert iq_wall["wall_block_bull"] is True and iq_wall["traffic"] == "TRAFFIC_WALL"
                ch_brk = {
                    "spotLtp": 25585.0,
                    "maxCallOiStrike": 25600,
                    "maxPutOiStrike": 25400,
                    "strikes": [
                        {"strike": 25600, "callLtp": 55.0, "putLtp": 52.0, "callOiChg": -90000, "putOiChg": 50000},
                    ],
                }
                iq_brk = eng._evaluate_f1_driver_iq_locked("NIFTY", ch_brk, 25585.0, 25550.0, 0.9, {"ce_oi_chg": -90000, "pe_oi_chg": 50000}, {"direction": "BULL"})
                assert iq_brk["wall_block_bull"] is False and iq_brk["traffic"] == "OPEN_TRACK_BREAKOUT"
                # 3B. Real live Kotak cumulative OI dominance (2026-12-22: CE +172M vs PE +72M, room_dn=24.3 -> MUST unlock PE Gamma!)
                assert eng.spot_histories["NIFTY"].maxlen == 600
                iq_dom = eng._evaluate_f1_driver_iq_locked("NIFTY", {"spotLtp": 25424.35, "maxCallOiStrike": 25600, "maxPutOiStrike": 25400, "strikes": [{"strike": 25400, "putOiChg": 21000000}]}, 25424.35, 25448.0, -3.2, {"ce_oi_chg": 172481660, "pe_oi_chg": 72192250}, {"direction": "BEAR"})
                assert iq_dom["wall_block_bear"] is False and iq_dom["climax_bear"] is False

                # 4. Climax / Overextension Brake (active when VIX>14 Safeguard is ON)
                ch_open = {**ch_wall, "maxCallOiStrike": 25900}
                iq_clx = eng._evaluate_f1_driver_iq_locked("NIFTY", ch_open, 25585.0, 25510.0, 2.6, {"ce_oi_chg": 20000, "pe_oi_chg": 5000}, {"direction": "BULL"})
                assert iq_clx["climax_bull"] is True and iq_clx["traffic"] == "CLIMAX_OVEREXTENDED"

                # 5. Same-day Supply/Demand + CVD Alignment check
                eng.last_cvd_snapshot = {
                    "generated_at": _dt.now().strftime("%Y-%m-%d 10:30:00"),
                    "spot": 25590.0,
                    "cvd_value": -125000,
                    "cvd_bias": "BEARISH",
                    "supply_zone": "25580-25610",
                    "demand_zone": "25450-25480",
                }
                iq_cvd = eng._evaluate_f1_driver_iq_locked("NIFTY", ch_open, 25595.0, 25550.0, 0.9, {"ce_oi_chg": 0, "pe_oi_chg": 0}, {"direction": "BULL"})
                assert iq_cvd["cvd_warn_bull"] is True and iq_cvd["cvd_note"] == "SUPPLY+BEAR_CVD"

                # 6. Loss-Streak Tilt Brake (2 losses -> YELLOW_FLAG_PATIENCE, 3 recent losses -> PIT_STOP_RESET)
                eng.state["config"]["day_ratchet_floor_inr"] = 0.0
                eng.state["config"]["day_profit_peak_inr"] = 0.0
                eng.state["closed_trades"] = [
                    {"id": "L-2", "date": td, "symbol": "NIFTY", "contract": "NIFTY PE", "qty": 65, "entry_ltp": 50.0, "exit_ltp": 41.0, "pnl": -600.0, "exit_reason": "GAMMA_MICRO_SL", "mode": "AUTO"},
                    {"id": "L-1", "date": td, "symbol": "NIFTY", "contract": "NIFTY CE", "qty": 65, "entry_ltp": 50.0, "exit_ltp": 41.0, "pnl": -600.0, "exit_reason": "GAMMA_MICRO_SL", "mode": "AUTO"},
                    {"id": "W-0", "date": td, "symbol": "NIFTY", "contract": "NIFTY CE", "qty": 65, "entry_ltp": 50.0, "exit_ltp": 70.0, "pnl": 1200.0, "exit_reason": "ROCKET_TRAIL_1.5x", "mode": "AUTO"},
                ]
                assert eng._recent_loss_streak_locked() == 2
                eng.state["closed_trades"].insert(0, {"id": "L-3", "date": td, "symbol": "NIFTY", "contract": "NIFTY PE", "qty": 65, "entry_ltp": 50.0, "exit_ltp": 41.0, "pnl": -600.0, "exit_reason": "GAMMA_MICRO_SL", "mode": "AUTO"})
                assert eng._recent_loss_streak_locked() == 3
                # Simulate live open market window + recent exit -> PIT_STOP_RESET blocks re-entry!
                eng.last_exit_ts = _t.time() - 30.0
                orig_open = eng.is_live_market_open
                eng.is_live_market_open = lambda *a, **kw: True
                try:
                    eng._evaluate_f1_team_locked("NIFTY")
                    assert eng.f1_telemetry["pace_mode"] == "PIT_STOP_RESET"
                    # 7. Pure Gamma Priority on Car #2 (gamma_nifty_only=True blocks Pass 2 F1 BUY scalp from choking Gamma slot!)
                    eng.state["closed_trades"] = []
                    eng.state["auto_trade_enabled"] = True
                    eng.last_exit_ts = 0.0
                    eng.last_exit_ts_2 = 0.0
                    eng.last_gamma_exit_ts = 0.0
                    eng.mtf_trends["NIFTY"] = {"alignment": "STRONG_BULL"}
                    eng.vwap_acc["NIFTY"] = {"num": 25550.0, "den": 1.0, "last_spot": 25590.0, "val": 25550.0}
                    eng.spot_histories["NIFTY"].clear()
                    # Wide range (no squeeze) -> Gamma shouldn't fire, AND Pass 2 F1 BUY must NOT steal Car #2 slot!
                    for k, spv in enumerate((25500.0, 25570.0, 25520.0, 25590.0, 25592.0)):
                        eng.spot_histories["NIFTY"].append({"ts": int(_t.time()) - (20 - k) * 30, "time": "10:35", "spot": spv, "vwap": 25550.0, "pcr": 1.25})
                    eng.latest_chains["NIFTY"] = {
                        "spotLtp": 25592.0, "pcr": 1.25, "maxPutOiStrike": 25400, "maxCallOiStrike": 25900,
                        "strikes": [
                            {"strike": 25500, "callLtp": 130.0, "putLtp": 30.0, "callOiChg": -50000, "putOiChg": 120000},
                            {"strike": 25550, "callLtp": 95.0, "putLtp": 45.0, "callOiChg": -80000, "putOiChg": 150000},
                            {"strike": 25600, "callLtp": 60.0, "putLtp": 70.0, "callOiChg": -90000, "putOiChg": 130000},
                        ],
                    }
                    eng._evaluate_f1_team_locked("NIFTY")
                    assert eng.state["open_position_2"] is None, f"Car #2 must stay reserved for Pure Gamma, got {eng.state['open_position_2']}"
                    assert "PURE GAMMA" in eng.f1_telemetry["car2_status"]
                finally:
                    eng.is_live_market_open = orig_open
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv
        for k, v in orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_gamma_50k_car1_toggle_and_regression_fixes() -> None:
    """Verify Wed/Thu GAMMA_50K max-lot mode, Car #1 ON/OFF toggle, zero hardcoded downgrades, warmup msg, TARGET_1_HALF charges, midday unlock & UI audit."""
    import os
    import time as _t
    import json
    import threading
    import urllib.request
    from datetime import datetime as _dt
    from http.server import ThreadingHTTPServer

    orig_state, orig_csv = paper_engine.STATE_FILE, paper_engine.TRADES_CSV
    orig_dt_cls = paper_engine.datetime
    env_keys = (
        "DEFAULT_PROFILE", "GAMMA_CAPITAL", "GAMMA_SHOT_BUDGET", "CAR1_SELL_ENABLED",
        "GAMMA_NIFTY_ONLY", "PURE_GAMMA_NO_BRAKES", "SYMBOL", "DAILY_GOAL", "MAX_DAILY_LOSS", "MAX_ENTRIES", "SQUARE_OFF_HHMM", "AUTO_TRADE_ON_BOOT",
    )
    orig_env = {k: os.environ.get(k) for k in env_keys}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state_g50.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades_g50.csv"

            # 1) Simulate stale blank 1L_PRO reset state (like Tuesday 15:25:53) -> DEFAULT_PROFILE=GAMMA_50K MUST upgrade cleanly!
            paper_engine.STATE_FILE.write_text(json.dumps({
                "starting_capital": 100000.0, "cash": 100000.0, "strategy_mode": "AGY_QUANT",
                "auto_trade_enabled": False, "closed_trades": [], "open_position": None, "open_position_2": None,
                "config": {"gamma_budget_inr": 6500.0, "daily_profit_goal": 7500.0, "car1_sell_enabled": True},
            }), encoding="utf-8")
            os.environ["DEFAULT_PROFILE"] = "GAMMA_50K"
            os.environ["GAMMA_CAPITAL"] = "50000"
            os.environ["GAMMA_SHOT_BUDGET"] = "50000"
            os.environ["CAR1_SELL_ENABLED"] = "0"
            os.environ["GAMMA_NIFTY_ONLY"] = "0"
            os.environ["PURE_GAMMA_NO_BRAKES"] = "1"
            os.environ["SYMBOL"] = "SENSEX"
            os.environ["DAILY_GOAL"] = "0"
            os.environ["MAX_DAILY_LOSS"] = "50000"
            os.environ["MAX_ENTRIES"] = "25"
            os.environ["SQUARE_OFF_HHMM"] = "15:25"
            os.environ["AUTO_TRADE_ON_BOOT"] = "1"

            eng = paper_engine.PaperTradeEngine(demo_mode=False)
            assert eng.state["starting_capital"] == 50000.0
            assert eng.state["cash"] == 50000.0
            assert eng.state["active_symbol"] == "SENSEX"
            assert eng.state["strategy_mode"] == "GAMMA_BLAST"
            assert eng.state["auto_trade_enabled"] is True
            assert eng.state["config"]["gamma_pool_inr"] == 50000.0
            assert eng.state["config"]["gamma_budget_inr"] == 50000.0
            assert eng.state["config"]["car1_sell_enabled"] is False
            assert eng.state["config"]["f1_team_enabled"] is True
            assert eng.state["config"]["gamma_nifty_only"] is False
            assert eng.state["config"]["gamma_no_brakes"] is True
            assert eng.state["config"]["daily_profit_goal"] == 0.0
            assert eng.state["config"]["max_daily_loss"] == 50000.0
            assert eng.state["config"]["max_auto_trades_per_day"] == 25
            assert eng.state["config"]["gamma_max_shots_day"] == 25
            assert eng.state["config"]["square_off_hhmm"] == "15:25"

            # Manual PT-* losses MUST NOT poison auto loss_streak!
            with eng.lock:
                td_m = eng.state["last_trade_date"]
                eng.state["closed_trades"] = [
                    {"id": "PT-M1", "date": td_m, "symbol": "SENSEX", "contract": "SENSEX 82800 CE", "qty": 20, "entry_ltp": 300.0, "exit_ltp": 250.0, "pnl": -1000.0, "exit_reason": "MANUAL_EXIT", "mode": "MANUAL"},
                    {"id": "PT-M2", "date": td_m, "symbol": "SENSEX", "contract": "SENSEX 82800 PE", "qty": 20, "entry_ltp": 300.0, "exit_ltp": 250.0, "pnl": -1000.0, "exit_reason": "MANUAL_EXIT", "mode": "MANUAL"},
                    {"id": "PT-M3", "date": td_m, "symbol": "NIFTY", "contract": "NIFTY 25400 CE", "qty": 65, "entry_ltp": 150.0, "exit_ltp": 120.0, "pnl": -1950.0, "exit_reason": "MANUAL_EXIT", "mode": "MANUAL"},
                ]
                assert eng._recent_loss_streak_locked() == 0
                eng.state["closed_trades"] = []

            # Clean Gamma ATM/+-1 Strike Picker MUST choose ATM 25400 (NOT far-OTM 25550 @ Rs.85!)
            ch_atm = {
                "spotLtp": 25396.0, "pcr": 0.9, "maxPutOiStrike": 25300, "maxCallOiStrike": 25500,
                "strikes": [
                    {"strike": 25400, "callLtp": 165.0, "putLtp": 155.0, "callOiChg": 10000, "putOiChg": 10000},
                    {"strike": 25550, "callLtp": 85.0, "putLtp": 260.0, "callOiChg": 10000, "putOiChg": 10000},
                ],
            }
            pick_atm = eng._pick_gamma_blast_strike("NIFTY", ch_atm, "CE", 50000.0, budget=50000.0, z_score=1.5)
            assert pick_atm is not None and pick_atm[0] == 25400, f"Expected ATM 25400, got {pick_atm}"

            # Verify UNLIMITED daily goal never triggers CHECKERED_FLAG_GOAL, GOAL_SNIPER_EXIT, or daily_goal_reached even at +Rs.60,000!
            with eng.lock:
                td0 = eng.state["last_trade_date"]
                eng.state["closed_trades"] = [
                    {"id": "WIN-BIG", "date": td0, "symbol": "NIFTY", "contract": "NIFTY 25400 CE GAMMA", "qty": 65, "entry_ltp": 30.0, "exit_ltp": 120.0, "pnl": 60000.0, "exit_reason": "ROCKET_TRAIL_4.0x", "mode": "AUTO"}
                ]
                eng._check_daily_goal_locked()
                assert eng.state["daily_goal_notified_date"] == ""
                snap_u = eng.get_snapshot_locked()
                assert snap_u["wallet"]["daily_goal_unlimited"] is True and snap_u["wallet"]["daily_goal_reached"] is False
                assert snap_u["compounding"]["goal_unlimited"] is True
                fake_pos = {"id": "GB-U", "kind": "GAMMA_BLAST", "entry_ts": _t.time() - 30.0, "peak_pnl": 5000.0, "lots": 2}
                assert eng._check_quantum_goal_and_rotation_locked(fake_pos, "NIFTY", {"spotLtp": 25400.0, "strikes": []}, 5000.0) is None
                eng.state["closed_trades"] = []

            # 2) Max affordable lots inside Rs.50,000 (96% eff_budget = Rs.48,000 -> Rs.30 x 65 = Rs.1,950/lot -> 24 lots = Rs.46,800!)
            ch_50k = {
                "spotLtp": 25400.0,
                "pcr": 1.15,
                "maxPutOiStrike": 25200,
                "maxCallOiStrike": 25700,
                "strikes": [
                    {"strike": 25400, "callLtp": 30.0, "putLtp": 32.0, "callOiChg": -80000, "putOiChg": 120000},
                ],
            }
            eng.state["config"]["lot_mode"] = "AS_PER_CAPITAL"
            pick = eng._pick_gamma_blast_strike("NIFTY", ch_50k, "CE", 50000.0, budget=50000.0, z_score=0.9)
            assert pick is not None and pick[3] == 24 and pick[2] == 24 * 65 and round(pick[1] * pick[2], 2) == 46800.0

            # 3) Reset & GAMMA toggle MUST preserve Rs.50,000 budget (never downgrade to Rs.5,500 / Rs.6,500!)
            g_tog = eng.configure_gamma_blast(reset_trades=False, budget_inr=None, keep_quant=True, enable=True)
            assert g_tog["config"]["gamma_budget_inr"] == 50000.0
            assert g_tog["strategy_mode"] == "GAMMA_BLAST"
            g_rst = eng.reset_wallet(starting_capital=50000.0)
            assert g_rst["starting_capital"] if "starting_capital" in g_rst else g_rst["wallet"]["starting_capital"] == 50000.0
            assert g_rst["config"]["gamma_budget_inr"] == 50000.0
            assert g_rst["config"]["car1_sell_enabled"] is False
            assert g_rst["strategy_mode"] == "GAMMA_BLAST"

            # 4) HTTP /api/car1, /api/gamma50k, /api/gamma & Telegram commands (/gamma50k, /car1_off, /car1_on, /gamma)
            eng.notifier._get_creds = lambda: ("", "")
            srv = ThreadingHTTPServer(("127.0.0.1", 0), paper_server.make_handler(eng, {"pc": "http://127.0.0.1", "mobile": "http://127.0.0.1"}))
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                def _post(path, payload):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with opener.open(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                r_c1_on = _post("/api/car1", {"enabled": True})
                assert r_c1_on["car1_sell_enabled"] is True and r_c1_on["config"]["selling_pool_inr"] == 50000.0
                r_c1_off = _post("/api/car1", {"enabled": False})
                assert r_c1_off["car1_sell_enabled"] is False
                assert "OFFLINE" in r_c1_off["f1_telemetry"]["car1_status"]
                r_g50 = _post("/api/gamma50k", {"reset_trades": True})
                assert r_g50["wallet"]["starting_capital"] == 50000.0 and r_g50["config"]["gamma_budget_inr"] == 50000.0
                r_gt = _post("/api/gamma", {"reset_trades": False, "keep_quant": True, "enable": True})
                assert r_gt["config"]["gamma_budget_inr"] == 50000.0

                assert "CLEAN GAMMA 50K" in paper_server.handle_telegram_command(eng, "https://cloud.test", "/gamma50k")
                assert "OFFLINE" in paper_server.handle_telegram_command(eng, "https://cloud.test", "/car1_off")
                assert "ONLINE" in paper_server.handle_telegram_command(eng, "https://cloud.test", "/car1_on")
                paper_server.handle_telegram_command(eng, "https://cloud.test", "/car1_off")
                rep_g = paper_server.handle_telegram_command(eng, "https://cloud.test", "/gamma")
                assert "50,000" in rep_g and "-18%" in rep_g
                rep_st = paper_server.handle_telegram_command(eng, "https://cloud.test", "/status")
                assert "Car1: OFF" in rep_st
            finally:
                srv.shutdown()
                srv.server_close()

            # 5) Car #1 OFF strictly blocks selling even on perfect spread setup + Single-index NIFTY isolation from SENSEX chop!
            class _Fixed1230(_dt):
                @classmethod
                def now(cls, tz=None):
                    return _dt(2026, 12, 23, 12, 30, 0)

            paper_engine.datetime = _Fixed1230
            orig_open = eng.is_live_market_open
            eng.is_live_market_open = lambda *a, **kw: True
            try:
                with eng.lock:
                    eng.state["auto_trade_enabled"] = True
                    eng.state["config"]["car1_sell_enabled"] = False
                    eng.mtf_trends["NIFTY"] = {"alignment": "STRONG_BEAR"}
                    eng.mtf_trends["SENSEX"] = {"alignment": "MIXED_SIDEWAYS"}
                    eng.vwap_acc["NIFTY"] = {"num": 25500.0, "den": 1.0, "last_spot": 25430.0, "val": 25500.0}
                    eng.vwap_acc["SENSEX"] = {"num": 83000.0, "den": 1.0, "last_spot": 83000.0, "val": 83000.0}
                    eng.spot_histories["SENSEX"].clear()
                    eng.spot_histories["SENSEX"].extend([{"ts": _t.time() - 10 * i, "time": "12:30", "spot": 83000.0, "vwap": 83000.0, "pcr": 1.0} for i in range(6)])
                    eng.latest_chains["SENSEX"] = {"spotLtp": 83000.0, "pcr": 1.0, "strikes": [{"strike": 83000, "callLtp": 100.0, "putLtp": 100.0}]}
                    eng.spot_histories["NIFTY"].clear()
                    now_ep = _t.time()
                    # Short warmup burst (2 ticks) -> must log GAMMA WARMUP, NEVER "Range 0 > 48"!
                    eng.spot_histories["NIFTY"].append({"ts": now_ep - 5.0, "time": "12:29", "spot": 25480.0, "vwap": 25500.0, "pcr": 0.9})
                    eng.spot_histories["NIFTY"].append({"ts": now_ep - 1.0, "time": "12:30", "spot": 25440.0, "vwap": 25500.0, "pcr": 0.85})
                    ch_mid = {
                        "spotLtp": 25440.0, "pcr": 0.80, "maxPutOiStrike": 25200, "maxCallOiStrike": 25600,
                        "strikes": [
                            {"strike": 25400, "callLtp": 80.0, "putLtp": 35.0, "callOiChg": 18000000, "putOiChg": 4000000},
                            {"strike": 25450, "callLtp": 55.0, "putLtp": 55.0, "callOiChg": 22000000, "putOiChg": 5000000},
                            {"strike": 25500, "callLtp": 35.0, "putLtp": 90.0, "callOiChg": 25000000, "putOiChg": 5000000},
                        ],
                    }
                    eng.latest_chains["NIFTY"] = ch_mid
                    assert eng._try_gamma_blast_signal_locked(
                        "NIFTY", ch_mid, list(eng.spot_histories["NIFTY"]), 25440.0, 25480.0, False, True, 25500.0, eng.state["config"], eng.state["metrics"], standalone=True
                    ) is False
                    assert "GAMMA WARMUP" in eng.last_gamma_status and "Range 0" not in eng.last_gamma_status

                    # Clean Gamma fires even during 12:30 midday & SENSEX+NIFTY unlocked with ZERO extra brakes!
                    eng.spot_histories["NIFTY"].clear()
                    for k in range(6):
                        eng.spot_histories["NIFTY"].append({"ts": now_ep - 180 + k * 25, "time": "12:28", "spot": 25465.0 + (k % 2) * 8.0, "vwap": 25500.0, "pcr": 0.8})
                    eng.spot_histories["NIFTY"].append({"ts": now_ep, "time": "12:30", "spot": 25440.0, "vwap": 25500.0, "pcr": 0.78})
                    eng._evaluate_f1_team_locked("NIFTY")
                    assert eng.state["open_position"] is None, "Car #1 MUST remain empty when car1_sell_enabled=False"
                    assert "OFFLINE" in eng.f1_telemetry["car1_status"]
                    assert eng.state["open_position_2"] is not None and eng.state["open_position_2"]["kind"] == "GAMMA_BLAST"
                    assert eng.f1_telemetry["pace_mode"] == "CLEAN_GAMMA"

                    # 6) Standard BUY_OPTION TARGET_1_HALF deducts real Kotak charges + slippage (> 0)
                    eng._append_trade_csv = lambda row: None
                    eng.state["open_position"] = {
                        "id": "PT-TEST-CHG", "kind": "BUY_OPTION", "date": eng.state["last_trade_date"], "symbol": "NIFTY",
                        "contract": "NIFTY 25450 CE", "strike": 25450, "opt_type": "CE", "qty": 130, "lot_size": 65, "lots": 2,
                        "entry_time": "12:30:00", "entry_ltp": 50.0, "current_ltp": 50.0, "peak_ltp": 50.0,
                        "sl_ltp": 40.0, "target1_ltp": 60.0, "target2_ltp": 75.0, "target_ltp": 75.0,
                        "t1_hit": False, "trail_active": False, "cost": 6500.0, "mode": "MANUAL", "deduct_charges": True,
                    }
                    eng._update_open_position_locked({"spotLtp": 25480.0, "strikes": [{"strike": 25450, "callLtp": 62.0}]}, "NIFTY", slot_key="open_position")
                    t1_row = eng.state["closed_trades"][0]
                    assert t1_row["exit_reason"] == "TARGET_1_HALF"
                    assert float(t1_row["charges"]) > 0.0 and float(t1_row["slippage_inr"]) > 0.0
                    assert float(t1_row["pnl"]) < float(t1_row["gross_pnl"])
            finally:
                paper_engine.datetime = orig_dt_cls
                eng.is_live_market_open = orig_open

            assert "daily_goal_unlimited" in (Path(paper_engine.__file__).resolve().parent / "paper_dashboard.html").read_text(encoding="utf-8")
            assert "UNLIMITED" in paper_server.handle_telegram_command(eng, "https://cloud.test", "/status")
            assert "UNLIMITED" in paper_server.handle_telegram_command(eng, "https://cloud.test", "/gamma50k")
            qg_snap = eng.configure_quant_gamma_1l(reset_trades=True)
            assert qg_snap["wallet"]["starting_capital"] == 100000.0
            assert qg_snap["config"]["gamma_budget_inr"] == 100000.0
            assert qg_snap["config"]["daily_profit_goal"] == 500000.0
            assert qg_snap["config"]["max_daily_loss"] == 0.0
            assert qg_snap["config"]["disable_daily_loss_lock"] is True
            assert qg_snap["quantum_gamma"]["disable_daily_loss_lock"] is True
            assert qg_snap["config"]["max_auto_trades_per_day"] == 25
            assert qg_snap["config"]["car1_sell_enabled"] is False
            assert qg_snap["config"]["quant_buy_enabled"] is True
            assert qg_snap["config"]["gamma_no_brakes"] is True
            assert qg_snap["config"]["gamma_nifty_only"] is False
            assert qg_snap["config"]["gamma_sensex_only"] is True
            assert qg_snap["config"]["gamma_strike_mode"] == "HYBRID"
            assert qg_snap["config"]["gamma_start_hhmmss"] == "09:16:30"
            assert qg_snap["quantum_gamma"]["sensex_only"] is True
            assert qg_snap["quantum_gamma"]["strike_mode"] == "HYBRID"
            assert qg_snap["quantum_gamma"]["start_hhmmss"] == "09:16:30"
            assert "indices" in qg_snap["quantum_gamma"] and "equity_curve" in qg_snap["quantum_gamma"]
            assert "SENSEX ONLY" in paper_server.handle_telegram_command(eng, "https://cloud.test", "/qg")

            # 7) Verify #1 SENSEX ONLY, #2 HYBRID ATM/±1+OTM+2, #4 09:16:30 start & Quantum Priority 2
            eng.is_live_market_open = lambda **kwargs: True
            eng.state["auto_trade_enabled"] = True
            with eng.lock:
                ch_hyb = {
                    "spotLtp": 83180.0, "pcr": 1.25, "maxPutOiStrike": 82900, "maxCallOiStrike": 83600,
                    "strikes": [
                        {"strike": 83100, "callLtp": 220.0, "putLtp": 130.0, "callOiChg": 120000, "putOiChg": 650000},
                        {"strike": 83200, "callLtp": 165.0, "putLtp": 175.0, "callOiChg": 140000, "putOiChg": 550000},
                        {"strike": 83300, "callLtp": 115.0, "putLtp": 235.0, "callOiChg": -80000, "putOiChg": 400000},
                        {"strike": 83400, "callLtp": 72.0, "putLtp": 310.0, "callOiChg": -60000, "putOiChg": 300000},
                    ],
                }
                # Low Q=50 at 11:20 -> ATM/±1 (83200 or 83100/83300 <= 1.25 steps)
                eng.state["config"]["lot_mode"] = "AS_PER_CAPITAL"
                paper_engine.datetime = type("FakeDtM", (datetime,), {"now": classmethod(lambda cls, tz=None: datetime(2026, 12, 24, 11, 20, 0))})
                p_low = eng._pick_gamma_blast_strike("SENSEX", ch_hyb, "CE", 100000.0, budget=100000.0, quant_score=50)
                assert p_low is not None and abs(p_low[0] - 83180.0) <= 125.0 and p_low[3] >= 5, f"Expected ATM/±1 on Q=50, got {p_low}"
                # High Q=75 at 11:20 -> HYBRID allows OTM+2 (83300/83400 CE, multi-lot >= 20!)
                p_hi = eng._pick_gamma_blast_strike("SENSEX", ch_hyb, "CE", 100000.0, budget=100000.0, quant_score=75)
                assert p_hi is not None and p_hi[0] in (83300, 83400) and p_hi[3] >= 20, f"Expected OTM+2 multi-lot on Q=75, got {p_hi}"
                # 09:16:25 blocked, 09:16:30 allowed!
                now_q = paper_engine.time.time()
                eng.last_gamma_exit_ts = 0.0
                eng.last_exit_ts_2 = 0.0
                eng.state["open_position"] = None
                eng.state["open_position_2"] = None
                eng.market_ticker["VIX"] = {"ltp": 13.5, "prev_close": 14.0, "chg": -0.5, "pct": -3.5}
                eng.latest_chains["SENSEX"] = ch_hyb
                eng.vwap_acc["SENSEX"]["val"] = 83150.0
                eng.mtf_trends["SENSEX"] = {"alignment": "STRONG_BULL"}
                eng.spot_histories["SENSEX"].clear()
                for k in range(12):
                    eng.spot_histories["SENSEX"].append({"ts": now_q - 240 + k * 20, "time": "09:16", "spot": 83100.0 + k * 7.2, "vwap": 83150.0, "pcr": 1.25})
                eng.spot_histories["SENSEX"][-2]["spot"] = 83182.0
                eng.spot_histories["SENSEX"][-1]["spot"] = 83180.0
                paper_engine.datetime = type("FakeDtPre", (datetime,), {"now": classmethod(lambda cls, tz=None: datetime(2026, 12, 24, 9, 16, 25))})
                eng._evaluate_f1_team_locked("SENSEX")
                assert eng.state["open_position_2"] is None, "Must block before 09:16:30 IST"

                # Populate NIFTY strongly too -> SENSEX ONLY must STILL pick SENSEX, never NIFTY!
                eng.latest_chains["NIFTY"] = {
                    "spotLtp": 25650.0, "pcr": 1.8, "maxPutOiStrike": 25500, "maxCallOiStrike": 26000,
                    "strikes": [{"strike": 25650, "callLtp": 90.0, "putLtp": 95.0, "callOiChg": -200000, "putOiChg": 900000}],
                }
                eng.vwap_acc["NIFTY"]["val"] = 25500.0
                eng.mtf_trends["NIFTY"] = {"alignment": "STRONG_BULL"}
                eng.spot_histories["NIFTY"].clear()
                for k in range(12):
                    eng.spot_histories["NIFTY"].append({"ts": now_q - 240 + k * 20, "time": "09:16", "spot": 25590.0 + k * 5.5, "vwap": 25500.0, "pcr": 1.8})
                paper_engine.datetime = type("FakeDtGo", (datetime,), {"now": classmethod(lambda cls, tz=None: datetime(2026, 12, 24, 9, 16, 30))})
                eng._evaluate_f1_team_locked("NIFTY")
                assert eng.state["open_position"] is None, "Car #1 MUST stay OFF in Buying-Only QUANT+GAMMA 1L"
                assert eng.state["open_position_2"] is not None, "Should fire right at 09:16:30 IST!"
                assert eng.state["open_position_2"]["symbol"] == "SENSEX", f"SENSEX ONLY violated! Got {eng.state['open_position_2']['symbol']}"
                assert eng.state["open_position_2"]["kind"] == "GAMMA_BLAST"
                assert eng.state["open_position_2"]["opt_type"] == "CE", f"Got pos: {eng.state['open_position_2']}"
                assert "QUANTUM BUY CE" in eng.state["open_position_2"]["reason"], f"Expected Quantum Pass 2 trigger, got: {eng.state['open_position_2']['reason']}"
                assert "[OI-FUEL]" in eng.state["open_position_2"]["reason"], f"Expected [OI-FUEL] tag, got: {eng.state['open_position_2']['reason']}"
                assert eng.state["open_position_2"]["cost"] <= 98000.0
                # Upgrade #5: Exact T1/T2 log label check (never print T1 as 2x=)
                assert any("T1=" in lg and "T2=" in lg and "(2x)" in lg for lg in eng.state.get("signal_logs", [])), "Missing fixed T1/T2 log label"

                # Upgrade #1: Anti-Chase blocks QUANTUM BUY when |Z| > 1.40 (VIX>14 Safeguard ON)
                eng.state["config"]["vix14_safeguard_enabled"] = True
                eng.state["open_position_2"] = None
                eng.last_gamma_exit_ts = 0.0
                eng.last_exit_ts_2 = 0.0
                eng.vwap_acc["SENSEX"]["val"] = 82800.0
                eng.spot_histories["SENSEX"].clear()
                for k in range(12):
                    eng.spot_histories["SENSEX"].append({"ts": now_q - 240 + k * 20, "time": "09:16", "spot": 83100.0 + k * 7.2, "vwap": 82800.0, "pcr": 1.25})
                eng.spot_histories["SENSEX"][-2]["spot"] = 83182.0
                eng.spot_histories["SENSEX"][-1]["spot"] = 83180.0
                eng._evaluate_f1_team_locked("SENSEX")
                assert eng.state["open_position_2"] is None, f"Anti-Chase MUST block |Z|>1.40 spike! Got {eng.state['open_position_2']}"

                # Upgrade #3: QUANTUM_FLIP_CUT exits red CE (-10%) when Quantum flips strong BEAR (Q>=68)
                eng.state["open_position_2"] = {
                    "id": "GB-FLIP-TEST", "kind": "GAMMA_BLAST", "driver": "BUY_DRIVER", "gamma_mode": True,
                    "deduct_charges": True, "date": eng.state["last_trade_date"], "symbol": "SENSEX",
                    "contract": "SENSEX 83200 CE GAMMA", "strike": 83200, "opt_type": "CE",
                    "qty": 200, "initial_qty": 200, "lot_size": 20, "lots": 10,
                    "entry_ts": now_q - 30.0, "entry_time": "10:00:00", "entry_ltp": 100.0,
                    "current_ltp": 100.0, "peak_ltp": 102.0, "sl_ltp": 82.0,
                    "target1_ltp": 130.0, "target2_ltp": 200.0, "target_ltp": 200.0,
                    "t1_hit": False, "trail_active": False, "cost": 20000.0, "mode": "AUTO", "reason": "Test",
                }
                ch_bear = {
                    "spotLtp": 82920.0, "pcr": 0.65, "maxPutOiStrike": 82500, "maxCallOiStrike": 83200,
                    "strikes": [{"strike": 83200, "callLtp": 90.0, "putLtp": 320.0, "callOiChg": 900000, "putOiChg": 100000}],
                }
                eng.vwap_acc["SENSEX"]["val"] = 83080.0
                eng.mtf_trends["SENSEX"] = {"alignment": "STRONG_BEAR"}
                eng.spot_histories["SENSEX"].clear()
                for k in range(12):
                    eng.spot_histories["SENSEX"].append({"ts": now_q - 240 + k * 20, "time": "10:00", "spot": 83040.0 - k * 11.0, "vwap": 83080.0, "pcr": 0.65})
                eng._update_open_position_locked(ch_bear, "SENSEX", slot_key="open_position_2")
                assert eng.state["open_position_2"] is None, "QUANTUM_FLIP_CUT should close losing CE on strong BEAR flip"
                assert eng.state["closed_trades"][0]["exit_reason"] == "QUANTUM_FLIP_CUT"

                # Upgrade #4: Quantum Rocket Hold widens trail (0.70*peak vs 0.78*peak) while Q>=65 stays aligned!
                eng.state["open_position_2"] = {
                    "id": "GB-HOLD-TEST", "kind": "GAMMA_BLAST", "driver": "BUY_DRIVER", "gamma_mode": True,
                    "deduct_charges": True, "date": eng.state["last_trade_date"], "symbol": "SENSEX",
                    "contract": "SENSEX 83200 CE GAMMA", "strike": 83200, "opt_type": "CE",
                    "qty": 200, "initial_qty": 200, "lot_size": 20, "lots": 10,
                    "entry_ts": now_q - 40.0, "entry_time": "10:05:00", "entry_ltp": 100.0,
                    "current_ltp": 180.0, "peak_ltp": 180.0, "sl_ltp": 125.0,
                    "target1_ltp": 130.0, "target2_ltp": 200.0, "target_ltp": 200.0,
                    "t1_hit": True, "trail_active": True, "cost": 20000.0, "mode": "AUTO", "reason": "Test",
                }
                ch_bull = {
                    "spotLtp": 83260.0, "pcr": 1.45, "maxPutOiStrike": 82900, "maxCallOiStrike": 83600,
                    "strikes": [{"strike": 83200, "callLtp": 180.0, "putLtp": 90.0, "callOiChg": -200000, "putOiChg": 900000}],
                }
                eng.vwap_acc["SENSEX"]["val"] = 83080.0
                eng.mtf_trends["SENSEX"] = {"alignment": "STRONG_BULL"}
                eng.spot_histories["SENSEX"].clear()
                for k in range(12):
                    eng.spot_histories["SENSEX"].append({"ts": now_q - 240 + k * 20, "time": "10:05", "spot": 83150.0 + k * 10.0, "vwap": 83080.0, "pcr": 1.45})
                eng._update_open_position_locked(ch_bull, "SENSEX", slot_key="open_position_2")
                assert eng.state["open_position_2"] is not None
                assert eng.state["open_position_2"]["quantum_hold"] is True
                assert eng.state["open_position_2"]["sl_ltp"] == 132.0, f"Expected widened 1.32x hold floor, got {eng.state['open_position_2']['sl_ltp']}"

                # Telemetry live lot preview + VIX move + straddle + Supply/Demand Zones populated
                tel_sx = eng._build_quantum_gamma_telemetry_locked(100000.0)["indices"]["SENSEX"]
                assert tel_sx["est_ce_lots"] >= 5 and tel_sx["est_pe_lots"] >= 5 and tel_sx["vix_exp_move"] > 400 and tel_sx["atm_straddle"] > 100
                assert tel_sx["supply_zone"] != "--" and tel_sx["demand_zone"] != "--"
                # Cloud Telegram Checkpoint slots: 09:10, 10:00, 12:00, 14:00, 14:45 fire once; 10:05 & Sun skip
                eng.state["last_checkpoint_slot"] = ""
                assert eng._maybe_send_checkpoint_report_locked(datetime(2026, 12, 20, 9, 10)) is False
                assert eng._maybe_send_checkpoint_report_locked(datetime(2026, 12, 24, 10, 5)) is False
                for hh, mm in ((9, 10), (10, 0), (12, 0), (14, 0), (14, 45)):
                    assert eng._maybe_send_checkpoint_report_locked(datetime(2026, 12, 24, hh, mm)) is True
                    assert eng._maybe_send_checkpoint_report_locked(datetime(2026, 12, 24, hh, mm + 1)) is False

                # Continuous-loss block check: 4 consecutive losses (-Rs.60,000) MUST NOT trigger RED_FLAG_RISK or PIT_STOP_RESET!
                td_lc = eng.state["last_trade_date"]
                eng.state["closed_trades"] = [
                    {"id": f"LC-{i}", "date": td_lc, "symbol": "SENSEX", "contract": "SENSEX 83200 CE GAMMA", "kind": "GAMMA_BLAST", "qty": 200, "entry_ltp": 100.0, "exit_ltp": 25.0, "pnl": -15000.0, "exit_reason": "GAMMA_MICRO_SL", "mode": "AUTO"}
                    for i in range(4)
                ]
                eng.state["cash"] = 40000.0
                eng.state["realized_pnl"] = -60000.0
                eng.state["open_position_2"] = None
                eng.last_gamma_exit_ts = 0.0
                eng.last_exit_ts_2 = 0.0
                eng.vwap_acc["SENSEX"]["val"] = 83150.0
                eng.mtf_trends["SENSEX"] = {"alignment": "STRONG_BULL"}
                eng.spot_histories["SENSEX"].clear()
                for k in range(12):
                    eng.spot_histories["SENSEX"].append({"ts": now_q - 240 + k * 20, "time": "10:10", "spot": 83100.0 + k * 7.2, "vwap": 83150.0, "pcr": 1.25})
                eng.spot_histories["SENSEX"][-2]["spot"] = 83182.0
                eng.spot_histories["SENSEX"][-1]["spot"] = 83180.0
                paper_engine.datetime = type("FakeDtLC", (datetime,), {"now": classmethod(lambda cls, tz=None: datetime(2026, 12, 24, 10, 12, 0))})
                eng.latest_chains["SENSEX"] = ch_hyb
                eng._evaluate_f1_team_locked("SENSEX")
                assert eng.f1_telemetry.get("pace_mode") not in ("RED_FLAG_RISK", "PIT_STOP_RESET"), f"Loss block still active! {eng.f1_telemetry}"
                assert eng.state["open_position_2"] is not None, "Entry #5 MUST still fire after 4 consecutive losses when loss lock is OFF!"
            paper_engine.datetime = orig_dt_cls

            html = (Path(paper_engine.__file__).resolve().parent / "paper_dashboard.html").read_text(encoding="utf-8")
            for forbidden in ("budget: 5500", "gamma_shot_budget: 6500", "daily_goal: 7500", "IRON FLY", "BULL PUT", "BEAR CALL", "SAFE 75K", "SMART SPREAD", "CALENDAR", "STRADDLE", "btnCar1Toggle", "Kotak", "kotak"):
                assert forbidden not in html, f"Forbidden selling/legacy element left in buying-only dashboard: {forbidden}"
            for required in ("toggleVix14Shield", "btnVix14Shield", "LIVE MODE", "sahiBalanceBadge", "setStrikeType", "setLotMode", "btnStITM", "btnStATM", "btnStOTM", "btnLotCap", "eqCurveSvg", "stAutoPnl", "stManualPnl", "posContainer2", "sxCeTrig", "nfCeTrig"):
                assert required in html, f"Missing required UI hook in dashboard: {required}"
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv
        paper_engine.datetime = orig_dt_cls
        for k, v in orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_quantum_v3_level3_greeks_regime_and_shadow() -> None:
    """Verify Level-3 Quantum: BS IV solver, Greeks, Chop cap, IV Crush penalty, OI quality & SHADOW mode."""
    import quantum_v3

    # 1) Exact Black-Scholes IV round-trip accuracy (< 0.25% error)
    t_yr = 1.2 / 252.0
    spot, strike, true_iv = 83000.0, 83000.0, 0.145
    mkt_ce = quantum_v3.bs_price(spot, strike, t_yr, true_iv, "CE")
    solved = quantum_v3.solve_iv_bs(mkt_ce, spot, strike, t_yr, "CE")
    assert solved is not None and abs(solved - true_iv) < 0.002, f"IV mismatch: {solved} vs {true_iv}"
    g_ce = quantum_v3.option_greeks(spot, strike, t_yr, mkt_ce, "CE")
    g_pe = quantum_v3.option_greeks(spot, strike, t_yr, quantum_v3.bs_price(spot, strike, t_yr, true_iv, "PE"), "PE")
    assert 0.45 <= g_ce["delta"] <= 0.60 and -0.60 <= g_pe["delta"] <= -0.40
    assert g_ce["gamma"] > 0 and g_ce["theta_hr"] < 0 and g_ce["vega_1pct"] > 0 and g_ce["gt_ratio"] > 0

    # 2) Flat ping-pong chop (Dec 24 82,300-82,340 style) MUST classify CHOP_RANGE and cap Q3 <= 48!
    now_t = 1766560000.0
    chop_hist = [
        {"ts": now_t - (24 - i) * 30, "spot": 82320.0 + (22.0 if i % 2 == 0 else -22.0), "vwap": 82320.0}
        for i in range(24)
    ]
    ch_static = {
        "spotLtp": 82320.0, "pcr": 0.92, "maxCallOiStrike": 82400, "maxPutOiStrike": 82200, "expiry": "2026-12-24",
        "strikes": [{"strike": 82300, "callLtp": 95.0, "putLtp": 80.0, "callOiChg": 0, "putOiChg": 0}],
    }
    q3_chop = quantum_v3.compute_quantum_v3_snapshot(
        "SENSEX", ch_static, chop_hist, vwap_now=82320.0, vix_pct=13.5, v2_score=76, v2_direction="BEAR",
    )
    assert q3_chop["regime"]["regime"] == "CHOP_RANGE", q3_chop["regime"]
    assert q3_chop["q3_score"] <= 48 and q3_chop["q3_verdict"] == "WAIT_CHOP", q3_chop
    assert q3_chop["would_block_l2_chop"] is True
    assert q3_chop["oi"]["oi_data_quality"] == "STATIC_OI"

    # 3) Clean directional trend + live OI unwinding boosts Q3 >= 68
    trend_hist = [
        {"ts": now_t - (24 - i) * 30, "spot": 82800.0 - i * 18.0, "vwap": 82760.0}
        for i in range(24)
    ]
    ch_trend = {
        "spotLtp": 82386.0, "pcr": 0.65, "maxCallOiStrike": 82800, "maxPutOiStrike": 82000, "expiry": "2026-12-24",
        "strikes": [{"strike": 82400, "callLtp": 60.0, "putLtp": 92.0, "callOiChg": 500000, "putOiChg": -250000}],
    }
    q3_tr = quantum_v3.compute_quantum_v3_snapshot(
        "SENSEX", ch_trend, trend_hist, vwap_now=82760.0, vix_pct=13.5, v2_score=80, v2_direction="BEAR",
    )
    assert q3_tr["regime"]["regime"] == "TREND_CLEAN", q3_tr["regime"]
    assert q3_tr["q3_score"] >= 68 and q3_tr["oi"]["oi_data_quality"] == "LIVE_CHG", q3_tr

    # 4) IV Crush tracker penalizes & caps Q3 <= 55
    trk = quantum_v3.IvRegimeTracker()
    trk.record("SENSEX", now_t - 600, 82500.0, 220.0, 15.0)
    trk.record("SENSEX", now_t - 300, 82510.0, 208.0, 14.3)
    iv_c = trk.record("SENSEX", now_t, 82515.0, 195.0, 13.6)
    assert iv_c["iv_state"] == "IV_CRUSH", iv_c
    q3_crush = quantum_v3.compute_quantum_v3_snapshot(
        "SENSEX", ch_trend, trend_hist, vwap_now=82760.0, vix_pct=13.5, v2_score=80, v2_direction="BEAR",
        iv_tracker=trk, now_dt=datetime.fromtimestamp(now_t + 10.0, tz=quantum_v3.IST),
    )
    assert q3_crush["q3_score"] <= 55 and q3_crush["q3_verdict"] == "WAIT_IV_CRUSH", q3_crush


def test_safety_filters_exhaustion_cooldown_and_lot_cap() -> None:
    orig_state = paper_engine.STATE_FILE
    orig_csv = paper_engine.TRADES_CSV
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paper_engine.STATE_FILE = Path(tmp) / "state.json"
            paper_engine.TRADES_CSV = Path(tmp) / "trades.csv"
            eng = paper_engine.PaperTradeEngine(demo_mode=False)
            cfg = eng.state["config"]
            assert float(cfg.get("max_z_exhaustion", 0)) == 2.5
            assert float(cfg.get("post_win_cooldown_sec", 0)) == 60.0
            assert int(cfg.get("max_lots_per_trade", 0)) == 4

            chain = {
                "spotLtp": 82500.0,
                "expiry": "2026-12-31",
                "strikes": [
                    {"strike": 82400, "callLtp": 12.0, "putLtp": 12.0, "callBid": 11.95, "callAsk": 12.0, "putBid": 11.95, "putAsk": 12.0, "callOiChg": -5000, "putOiChg": -5000},
                    {"strike": 82500, "callLtp": 12.0, "putLtp": 12.0, "callBid": 11.95, "callAsk": 12.0, "putBid": 11.95, "putAsk": 12.0, "callOiChg": -5000, "putOiChg": -5000},
                    {"strike": 82600, "callLtp": 12.0, "putLtp": 12.0, "callBid": 11.95, "callAsk": 12.0, "putBid": 11.95, "putAsk": 12.0, "callOiChg": -5000, "putOiChg": -5000},
                ],
            }
            # 1. |Z| > 2.5 Exhaustion Block (after >= 10 ticks)
            for k in range(10):
                eng.spot_histories["SENSEX"].append({"ts": k, "time": "11:00", "spot": 82500.0 + k * 5.0, "vwap": 82500.0, "pcr": 1.0})
            gk_exh = eng._evaluate_q3_gatekeeper_locked("SENSEX", chain, "BEAR", v2_score=85, z_score=-3.15)
            assert gk_exh["blocked"] is True and "EXHAUSTION" in gk_exh["reason"], gk_exh

            # 2. Max Lot Cap (<= 4 lots on Rs.10,000 account even when Rs.12 premium could buy 40+ lots)
            pick_buy = eng._pick_buy_strike_and_lots("SENSEX", chain, "PE", avail_cash=10000.0, max_cost=10000.0)
            assert pick_buy is not None and pick_buy[3] <= 4, f"Expected lots <= 4, got {pick_buy}"

            pick_gamma = eng._pick_gamma_blast_strike("SENSEX", chain, "PE", avail_cash=10000.0, budget=10000.0, z_score=-1.2, quant_score=80)
            assert pick_gamma is not None and pick_gamma[3] <= 4, f"Expected gamma lots <= 4, got {pick_gamma}"
    finally:
        paper_engine.STATE_FILE = orig_state
        paper_engine.TRADES_CSV = orig_csv


if __name__ == "__main__":
    test_healthcheck_and_lot_sizes()
    test_t1_t2_daily_goal_and_telegram_alerts()
    test_credit_spread_and_http_endpoints()
    test_smart_spread_asymmetric_and_vwap_flip()
    test_morning_briefing_patterns_and_schedule()
    test_safe_75k_iron_condor_and_charges()
    test_mtf_filter_backtest_and_scorecard_export()
    test_agy_quant_and_option_a_strategies()
    test_kotak_totp_base32_websocket_and_margin()
    test_institutional_secrets_and_25_entry_quant()
    test_compounding_trailing_gap_summary_and_minimal_ui()
    test_gamma_blast_squeeze_and_rocket_trail()
    test_one_lakh_pro_split_profile()
    test_three_agent_profit_safety_skills()
    test_f1_three_agent_pitwall_team()
    test_nifty_cvd_chart_and_half_hourly_schedule()
    test_anti_machine_gun_quote_glitch_and_audit_ledger()
    test_f1_racecraft_driver_iq_and_25k_milestones()
    test_gamma_50k_car1_toggle_and_regression_fixes()
    test_quantum_v3_level3_greeks_regime_and_shadow()
    test_safety_filters_exhaustion_cooldown_and_lot_cap()
    print("ALL TESTS PASSED")
