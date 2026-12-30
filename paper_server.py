"""Local HTTP Server & Poller for Kotak Safe Auto Paper-Trade Engine.

Runs auto_healthcheck on startup, launches background market/demo polling,
and serves paper_dashboard.html at http://127.0.0.1:8787.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from auto_healthcheck import HEALTH_FILE, run_healthcheck
from paper_engine import PaperTradeEngine

BASE_DIR = Path(__file__).resolve().parent
DASHBOARD_HTML = BASE_DIR / "paper_dashboard.html"


def detect_lan_ip() -> str:
    """Detect local Wi-Fi / LAN IPv4 address for mobile access."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


def handle_telegram_command(engine: PaperTradeEngine, mobile_url: str, raw_text: str) -> str:
    """Handle interactive commands sent from user's phone to @nifty_sk_bot."""
    cmd = raw_text.strip().lower().split()[0]
    snap = engine.get_snapshot()
    ag = snap["agent"]
    w = snap["wallet"]
    pos = snap.get("open_position")

    if cmd in ("/start", "/help", "help"):
        return (
            "🤖 Kotak Safe Paper-Trade Agent Commands:\n"
            "/status - Live Agent, Scans, Entries & P&L\n"
            "/cvd - Send SENSEX/NIFTY 15m Supply/Demand + CVD Chart PNG\n"
            "/morning - Today S/R, EOD Max Zone & M/W Patterns\n"
            "/quant - Activate Antigravity AGY_QUANT Engine\n"
            "/gamma50k - Activate Rs.50,000 Pure Gamma Mode (Car #1 OFF)\n"
            "/car1_off | /car1_on - Turn Car #1 Option Sell OFF / ON\n"
            "/safe75k - Apply Rs.75,000 Safe Selling Profile\n"
            "/compound - Daily Auto-Compounding Status & Lot Tier\n"
            "/summary - Daily P&L & 30D Strategy Leaderboard\n"
            "/iron_fly | /debit | /calendar | /straddle - Switch Mode\n"
            "/ws - Kotak Base32 TOTP & Live WebSocket Status\n"
            "/set_totp <KEY> - Link Kotak Authenticator Base32 Key\n"
            "/trades - Recent Closed Trades\n"
            "/scorecard - Weekly & Monthly Accuracy Scorecard\n"
            "/backtest - Run 30-Day Replay Backtest\n"
            "/pnl - Today Profit vs Daily Goal\n"
            "/health - System Health Check\n"
            "/auto_on | /auto_off - Toggle Auto Engine\n"
            "/demo_on | /demo_off - Toggle Demo Sim\n"
            "/exit - Exit Current Open Position"
            + (f"\n🌐 Cloud Dashboard: {mobile_url}" if mobile_url else "")
        )

    if cmd in ("/cvd", "/chart", "/sd"):
        cvd_parts = raw_text.strip().upper().split()
        sym_req = cvd_parts[1] if (len(cvd_parts) >= 2 and cvd_parts[1] in ("SENSEX", "NIFTY")) else None
        ok, detail, snap_cvd = engine.send_cvd_supply_demand_chart(symbol=sym_req)
        if ok:
            return ""
        if snap_cvd:
            z = snap_cvd["zones"]
            sym_s = snap_cvd.get("symbol", "SENSEX")
            return (
                f"⚠️ Chart upload issue ({detail}), metrics:\n"
                f"{sym_s} {snap_cvd['spot']} | Supply {z['supply_low']}-{z['supply_high']} | "
                f"Demand {z['demand_low']}-{z['demand_high']} | CVD {snap_cvd['cvd_value']:+,}"
            )
        return f"⚠️ Could not generate CVD chart: {detail}"

    if cmd in ("/morning", "/levels", "/prep"):
        from morning_briefing import format_morning_telegram

        parts = raw_text.strip().upper().split()
        target_sym = "SENSEX" if (len(parts) > 1 and "SENSEX" in parts[1]) else snap["active_symbol"]
        brief = engine.get_morning_briefing(target_sym, force=True)
        if not brief:
            return f"⚠️ Could not build Morning Briefing for {target_sym} right now."
        return format_morning_telegram(brief)

    if cmd in ("/compound", "/compounding"):
        comp = snap.get("compounding", {})
        return (
            f"📈 AUTO-COMPOUNDING DAILY STATUS ({'ON' if comp.get('enabled') else 'OFF'})\n"
            f"Equity: Rs.{comp.get('equity', 0):,.2f} ({comp.get('growth_pct', 0):+.2f}%)\n"
            f"Lot Tier: {comp.get('lot_multiplier', 1)} Lot(s) | Next Tier: Rs.{comp.get('next_milestone', 150000):,.0f} "
            f"(Need Rs.{comp.get('to_next_lot_inr', 0):,.0f})\n"
            f"Today Goal (+5%): Rs.{comp.get('daily_goal', 3750):,.0f} | Risk Lock (-3%): -Rs.{comp.get('daily_risk_lock', 2250):,.0f}\n"
            f"Today P&L: Rs.{comp.get('today_pnl', 0):+,.2f} ({comp.get('today_roi_pct', 0):+.2f}%)"
        )

    if cmd in ("/summary", "/leaderboard", "/eod"):
        with engine.lock:
            return engine.build_daily_leaderboard_text_locked()

    if cmd in ("/ws", "/websocket", "/totp"):
        ws = snap.get("kotak_ws", {})
        lt = (ws.get("live_ticks") or {}).get(snap["active_symbol"], {})
        mg = ws.get("last_margin", {})
        return (
            f"⚡ Kotak WebSocket & TOTP Status ({snap['active_symbol']})\n"
            f"TOTP Mode: {ws.get('totp_mode')} | WS: {ws.get('ws_state')}\n"
            f"Ticks: {ws.get('ticks_received', 0)} | Spot: {lt.get('spot_ltp', 0)} | Fut Bid/Ask: {lt.get('best_bid', 0)}/{lt.get('best_ask', 0)}\n"
            f"Margin: Rs.{float(mg.get('margin', 0)):,.2f} ({mg.get('source', 'ESTIMATE')})\n"
            f"Note: {ws.get('last_error', '--')}"
        )

    if cmd in ("/set_totp",):
        parts = raw_text.strip().split()
        if len(parts) < 2:
            return "Usage: /set_totp <BASE32_SECRET_KEY> [MPIN] [UCC] [MOBILE]"
        ok, msg = engine.configure_kotak_totp(
            secret=parts[1],
            mpin=parts[2] if len(parts) > 2 else None,
            ucc=parts[3] if len(parts) > 3 else None,
            mobile_number=parts[4] if len(parts) > 4 else None,
        )
        return ("✅ " if ok else "⚠️ ") + msg

    if cmd in ("/gamma", "/gamma_blast"):
        parts = raw_text.strip().split()
        bgt = float(parts[1]) if (len(parts) > 1 and parts[1].replace(".", "", 1).isdigit()) else None
        gb = engine.configure_gamma_blast(reset_trades=False, budget_inr=bgt, enable=True)
        return (
            f"⚡ GAMMA_BLAST Hunter Activated! ({gb['active_symbol']})\n"
            f"Budget/Shot: Rs.{gb['config'].get('gamma_budget_inr', 50000):,.0f} | Micro SL: -{gb['config'].get('gamma_sl_pct', 18):.0f}%\n"
            f"Car #1 Sell: {'ON' if gb.get('car1_sell_enabled') else 'OFFLINE'} | T1 (+30%) Partial + 1.25x Lock -> T2 (2x+) Trail!"
        )

    if cmd in ("/qg", "/quant_gamma", "/buy1l"):
        qg = engine.configure_quant_gamma_1l(reset_trades=True)
        _idx_qg = "SENSEX ONLY" if qg["config"].get("gamma_sensex_only") else ("NIFTY ONLY" if qg["config"].get("gamma_nifty_only") else "SENSEX + NIFTY")
        _sl_qg = "OFF (NO LOCK)" if (qg["config"].get("disable_daily_loss_lock") or float(qg["config"]["max_daily_loss"]) <= 0) else f"-Rs.{qg['config']['max_daily_loss']:,.0f}"
        return (
            f"⚛️⚡ QUANT + GAMMA 1L ACTIVE! (BUYING ONLY — SELLING OFF)\n"
            f"Capital: Rs.{qg['wallet']['starting_capital']:,.0f} | Max-Lot Budget: Rs.{qg['config']['gamma_budget_inr']:,.0f} (96% eff)\n"
            f"Target: +Rs.{qg['config']['daily_profit_goal']:,.0f} | Loss Lock: {_sl_qg} | Max {qg['config']['gamma_max_shots_day']} Shots\n"
            f"Focus: {_idx_qg} | Strike: {qg['config'].get('gamma_strike_mode', 'HYBRID')} | Start: {qg['config'].get('gamma_start_hhmmss', '09:16:30')}–{qg['config']['square_off_hhmm']} IST"
            + (f"\n🌐 Cloud Dashboard: {mobile_url}" if mobile_url else "")
        )

    if cmd in ("/gamma50k", "/gamma_50k"):
        g50 = engine.configure_gamma_50k(reset_trades=True)
        _dg = float(g50["config"]["daily_profit_goal"])
        _dg_lbl = "UNLIMITED (∞)" if _dg <= 0 else f"+Rs.{_dg:,.0f}"
        _idx_lbl = "NIFTY ONLY" if g50["config"].get("gamma_nifty_only") else "SENSEX + NIFTY"
        _nb_lbl = "NO-BRAKES CLEAN" if g50["config"].get("gamma_no_brakes") else "FILTERED"
        return (
            f"⚡ CLEAN GAMMA 50K ACTIVE! ({_idx_lbl} | {_nb_lbl})\n"
            f"Capital: Rs.{g50['wallet']['starting_capital']:,.0f} | Max-Lot Budget: Rs.{g50['config']['gamma_budget_inr']:,.0f} (96% eff)\n"
            f"Car #1 Sell: {'ON' if g50.get('car1_sell_enabled') else 'OFFLINE'} | SL: -{g50['config'].get('gamma_sl_pct', 18):.0f}% | Max {g50['config']['gamma_max_shots_day']} Shots\n"
            f"Goal {_dg_lbl} | Risk Lock -Rs.{g50['config']['max_daily_loss']:,.0f} | Till {g50['config']['square_off_hhmm']} IST"
            + (f"\n🌐 Cloud Dashboard: {mobile_url}" if mobile_url else "")
        )

    if cmd in ("/car1_off",):
        s_c = engine.set_car1_enabled(False)
        return f"🔴 Car #1 Sell Driver -> OFFLINE (Gamma Only Mode | Cap Rs.{s_c['wallet']['starting_capital']:,.0f})"

    if cmd in ("/car1_on",):
        s_c = engine.set_car1_enabled(True)
        return f"🟢 Car #1 Sell Driver -> ONLINE (Auto Selling Re-Enabled | Cap Rs.{s_c['wallet']['starting_capital']:,.0f})"

    if cmd in ("/quant", "/agy_quant"):
        parts = raw_text.strip().split()
        max_e = int(parts[1]) if (len(parts) > 1 and parts[1].isdigit()) else 25
        sq = engine.configure_agy_quant(reset_trades=False, max_entries=max_e, daily_goal=5000.0)
        qr = sq.get("quant_regime", {})
        inst = sq.get("institutional_secrets", {})
        return (
            f"⚛️ AGY_QUANT Engine Activated! ({sq['active_symbol']})\n"
            f"Capital: Rs.{sq['wallet']['starting_capital']:,.0f} | Max Entries: {sq['config']['max_auto_trades_per_day']}/day\n"
            f"Target: Rs.{sq['config']['daily_profit_goal']:,.0f} | Loss Lock: -Rs.{sq['config']['max_daily_loss']:,.0f}\n"
            f"Regime: Z={qr.get('z_score', 0):+.2f} | VIX={qr.get('vix', 0):.2f} | IV={inst.get('atm_iv_pct', 0)}%\n"
            f"4 Institutional Secrets: OI={inst.get('oi_verdict')} | Window={inst.get('time_window')} | {inst.get('cross_verdict')}"
        )

    if cmd in ("/iron_fly", "/debit", "/debit_spread", "/calendar", "/straddle"):
        mode_map = {
            "/iron_fly": "IRON_FLY",
            "/debit": "DEBIT_SPREAD",
            "/debit_spread": "DEBIT_SPREAD",
            "/calendar": "CALENDAR",
            "/straddle": "EVENT_STRADDLE",
        }
        chosen = mode_map[cmd]
        engine.set_controls(strategy_mode=chosen)
        return f"⚙️ Strategy Mode switched to {chosen} ({snap['active_symbol']})."

    if cmd in ("/safe75k",):
        s75 = engine.configure_safe_75k(reset_trades=False)
        return (
            f"🛡️ SAFE 75K Profile Active!\n"
            f"Capital: Rs.{s75['wallet']['starting_capital']:,.0f} | Cash: Rs.{s75['wallet']['cash']:,.2f}\n"
            f"Max Loss Lock: -Rs.{s75['config']['max_daily_loss']:,.0f} (3%) | Goal: Rs.{s75['config']['daily_profit_goal']:,.0f} (5%) | Max Entries: {s75['config']['max_auto_trades_per_day']}/day"
        )

    if cmd in ("/1l", "/1lakh", "/onelakh"):
        s1l = engine.configure_one_lakh_pro(reset_trades=True)
        return (
            f"💼 1 LAKH PRO WEEKLY SETUP ACTIVE!\n"
            f"Capital: Rs.{s1l['wallet']['starting_capital']:,.0f} (Cash Rs.{s1l['wallet']['cash']:,.2f})\n"
            f"Split: Selling Rs.{s1l['config']['selling_pool_inr']:,.0f} (1 Lot) + Gamma Rs.{s1l['config']['gamma_pool_inr']:,.0f} (Rs.{s1l['config']['gamma_budget_inr']:,.0f}/shot)\n"
            f"Goal-Aware Rotate Brain: ON (Trail Rs.420+ | 12m Stall Harvest | 5s Rotate)\n"
            f"Goal +Rs.{s1l['config']['daily_profit_goal']:,.0f} | SL -Rs.{s1l['config']['max_daily_loss']:,.0f} | Max {s1l['config']['max_auto_trades_per_day']}/day"
            + (f"\n🌐 Cloud Dashboard: {mobile_url}" if mobile_url else "")
        )

    if cmd in ("/scorecard",):
        sc = snap.get("scorecard", {})
        wk = sc.get("weekly", {})
        mo = sc.get("monthly", {})
        return (
            f"📊 Accuracy Scorecard ({snap['active_symbol']})\n"
            f"Weekly (7d): {wk.get('trades', 0)} trades | Win {wk.get('win_rate', 0)}% | Net Rs.{wk.get('net_pnl', 0):+,.2f} (Charges Rs.{wk.get('charges', 0):,.2f})\n"
            f"Monthly (30d): {mo.get('trades', 0)} trades | Win {mo.get('win_rate', 0)}% | Net Rs.{mo.get('net_pnl', 0):+,.2f}\n"
            f"📥 CSV Export: {mobile_url.rstrip('/')}/api/scorecard/export"
        )

    if cmd in ("/backtest",):
        parts = raw_text.strip().upper().split()
        target_sym = "SENSEX" if any("SENSEX" in p for p in parts[1:]) else snap["active_symbol"]
        strat_arg = "AGY_QUANT" if any("QUANT" in p for p in parts[1:]) else None
        bt = engine.run_backtest(target_sym, strategy=strat_arg)
        return (
            f"🧪 30-Day {bt.get('strategy', 'SAFE_75K')} Replay ({bt['symbol']})\n"
            f"Net Profit: Rs.{bt['net_profit']:+,.0f} ({bt['roi_pct']:+.2f}%)\n"
            f"Days: {bt['green_days']}/{bt['days_tested']} green | Trades: {bt['total_trades']} (Win {bt['win_rate']}%)\n"
            f"Best Day: +Rs.{bt['best_day']:,.0f} | Worst Day: Rs.{bt['worst_day']:,.0f} | Kotak Costs: Rs.{bt['total_charges']:,.0f}"
        )

    if cmd in ("/auto_on",):
        engine.set_controls(auto_trade=True)
        return "✅ Auto Paper-Trade Engine ENABLED."
    if cmd in ("/auto_off",):
        engine.set_controls(auto_trade=False)
        return "⏸️ Auto Paper-Trade Engine PAUSED."
    if cmd in ("/demo_on",):
        engine.set_controls(demo_mode=True)
        return "🧪 Feed switched to DEMO SIM Mode."
    if cmd in ("/demo_off",):
        engine.set_controls(demo_mode=False)
        return "📡 Feed switched to LIVE KOTAK Mode."
    if cmd in ("/exit",):
        _, msg = engine.exit_manual()
        return f"🛑 Manual Exit: {msg}"
    if cmd in ("/health",):
        rep = run_healthcheck(auto_fix=True, check_api=not snap["demo_mode"])
        lines = [f"🩺 Health: {rep['overall']} ({rep['checked_at']})"]
        for c in rep["checks"]:
            lines.append(f"- [{c['status']}] {c['name']}: {c['detail']}")
        return "\n".join(lines)
    if cmd in ("/trades",):
        trades = snap.get("closed_trades", [])[:5]
        if not trades:
            return "📒 No closed paper trades yet."
        lines = ["📒 Last 5 Paper Trades:"]
        for t in trades:
            lines.append(f"• {t.get('contract')} | Rs.{t.get('entry_ltp')} -> {t.get('exit_ltp')} | P&L Rs.{t.get('pnl'):+.2f} ({t.get('exit_reason')})")
        return "\n".join(lines)

    if cmd in ("/why", "why"):
        sahi_st = snap.get("sahi_status") or {}
        pd = snap.get("pro_desk") or {}
        q3_all = (snap.get("quantum_gamma") or {}).get("quantum_v3") or {}
        q3 = q3_all.get(snap.get("active_symbol", "SENSEX")) or {}
        reg = (q3.get("regime") or {}).get("regime", "--")
        iv_st = (q3.get("iv_regime") or {}).get("iv_state", "--")
        blocked_skills = [f"• {sk['skill']}: {sk['detail']}" for sk in (pd.get("skills") or []) if not sk.get("pass")]
        block_txt = "\n".join(blocked_skills) if blocked_skills else "• All 10 Skills PASS (Waiting for trigger/breakout)"
        return (
            f"🧠 WHY / AGENT CO-PILOT ({snap.get('active_symbol')})\n"
            f"🔌 {sahi_st.get('label', 'Sahi: --')} | Agent: {'ON' if ag.get('running') else 'OFF'}\n"
            f"📍 Phase: {ag.get('phase', '--')}\n"
            f"🚫 Last Skip: {ag.get('last_skip_reason', '--')}\n"
            f"⚛️ Quantum L3: {reg} | {iv_st} | Score: {q3.get('q3_score', '--')}/100 ({q3.get('q3_verdict', '--')})\n"
            f"🔟 10-Skill Desk ({pd.get('passed', 0)}/{pd.get('total', 10)}):\n{block_txt}"
        )

    # Default: /status, /pnl, hi
    pos_line = (
        f"Open: {pos['contract']} @ Rs.{pos['entry_ltp']} -> {pos['current_ltp']} (MTM Rs.{pos['unrealized_pnl']:+.2f})"
        if pos
        else "Open Position: None (Scanning)"
    )
    return (
        f"📊 AGENT LIVE STATUS ({'ON' if ag['running'] else 'PAUSED'})\n"
        f"🏁 {snap.get('f1_telemetry', {}).get('pace_mode', 'F1')}: {snap.get('f1_telemetry', {}).get('radio_call', '--')}\n"
        f"Symbol: {snap['active_symbol']} | Mode: {snap['strategy_mode']} ({'DEMO' if snap['demo_mode'] else 'LIVE'}) | Car1: {'ON' if snap.get('car1_sell_enabled', True) else 'OFF'}\n"
        f"⚡ Conviction: {snap.get('quant_regime', {}).get('conviction_score', 0)}/100 ({snap.get('quant_regime', {}).get('conviction_verdict', '--')}) | VWAP: {snap.get('vwap', '--')} ({snap.get('vwap_bias', '--')})\n"
        f"Phase: {ag['phase']}\n"
        f"Scans: {ag['scans_total']} | Signals: {ag['signals_detected']} | Executed: {ag['entries_executed']} | Skipped: {ag['skipped_signals']}\n"
        f"T1 Hits: {ag['t1_hits']} | T2 Hits: {ag['t2_hits']} | SL Hits: {ag['sl_hits']}\n"
        f"{pos_line}\n"
        f"💰 Today P&L: Rs.{w['daily_realized_pnl']:+,.2f} / {'Goal UNLIMITED (∞)' if float(w.get('daily_profit_goal', 0)) <= 0 else ('Goal Rs.' + format(w['daily_profit_goal'], ',.0f') + ' (Left: Rs.' + format(snap.get('compounding', {}).get('remaining_goal_inr', w['daily_profit_goal']), ',.0f') + ')')} | Floor: Rs.{snap.get('compounding', {}).get('day_ratchet_floor_inr', 0):,.0f} | Equity: Rs.{w['equity']:,.2f}"
        + (f"\n🌐 Cloud Dashboard: {mobile_url}" if mobile_url else "")
    )


def make_handler(engine: PaperTradeEngine, server_urls: Optional[dict] = None):
    """Create HTTP handler bound to the shared PaperTradeEngine instance."""
    urls = server_urls or {"pc": "http://127.0.0.1:8787", "mobile": "http://127.0.0.1:8787"}

    class PaperHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return {}

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                html = DASHBOARD_HTML.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if self.path == "/api/state":
                snap = engine.get_snapshot()
                snap["urls"] = urls
                self._send_json(200, snap)
                return

            if self.path.startswith("/api/morning-briefing"):
                brief = engine.get_morning_briefing()
                self._send_json(200, {"ok": bool(brief), "briefing": brief})
                return

            if self.path == "/api/quantum/v3":
                snap = engine.get_snapshot()
                q3 = (snap.get("quantum_gamma") or {}).get("quantum_v3", {})
                self._send_json(200, {"ok": True, "mode": snap.get("config", {}).get("quant_v3_mode", "ACTIVE"), "quantum_v3": q3})
                return

            if self.path == "/api/scorecard":
                snap = engine.get_snapshot()
                self._send_json(200, {"ok": True, "scorecard": snap.get("scorecard", {})})
                return

            if self.path == "/api/compounding":
                snap = engine.get_snapshot()
                self._send_json(200, {"ok": True, "compounding": snap.get("compounding", {})})
                return

            if self.path == "/api/summary":
                with engine.lock:
                    txt = engine.build_daily_leaderboard_text_locked()
                self._send_json(200, {"ok": True, "summary": txt})
                return

            if self.path.startswith("/api/recorder/replay"):
                from backtest_engine import run_recorded_chain_replay

                snap = engine.get_snapshot()
                rec_file = (snap.get("recorder") or {}).get("file", "")
                res = run_recorded_chain_replay(rec_file, snap["active_symbol"])
                self._send_json(200, res)
                return

            if self.path == "/api/scorecard/export":
                csv_bytes = engine.export_scorecard_csv().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="kotak_safe_scorecard.csv"')
                self.send_header("Content-Length", str(len(csv_bytes)))
                self.end_headers()
                self.wfile.write(csv_bytes)
                return

            if self.path.startswith("/api/backtest"):
                snap = engine.get_snapshot()
                sym = "SENSEX" if "SENSEX" in self.path.upper() else snap["active_symbol"]
                req_strat = (
                    "GAMMA_BLAST" if "GAMMA" in self.path.upper()
                    else ("AGY_QUANT" if "QUANT" in self.path.upper() else ("SAFE_75K" if "SAFE_75K" in self.path.upper() else None))
                )
                with engine.lock:
                    cached = engine.latest_backtest.get(sym)
                if not cached or "run=1" in self.path.lower() or (req_strat and cached.get("strategy") != req_strat):
                    cached = engine.run_backtest(sym, strategy=req_strat)
                self._send_json(200, {"ok": True, "backtest": cached})
                return

            if self.path.startswith("/api/kotak/margin"):
                res = engine.query_broker_margin()
                snap = engine.get_snapshot()
                self._send_json(200, {"ok": True, "margin": res, "kotak_ws": snap.get("kotak_ws", {})})
                return

            if self.path == "/api/health":
                if HEALTH_FILE.exists():
                    self._send_json(200, json.loads(HEALTH_FILE.read_text(encoding="utf-8")))
                else:
                    self._send_json(200, run_healthcheck(auto_fix=True, check_api=False))
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            data = self._read_json()

            if self.path == "/api/cvd-chart/send":
                ok, msg, cvd_snap = engine.send_cvd_supply_demand_chart()
                self._send_json(200, {"ok": ok, "message": msg, "cvd": cvd_snap})
                return

            if self.path == "/api/morning-briefing/send":
                ok, msg = engine.send_morning_briefing(data.get("symbol"))
                self._send_json(200, {"ok": ok, "message": msg, "state": engine.get_snapshot()})
                return

            if self.path.startswith("/api/morning-briefing"):
                brief = engine.get_morning_briefing()
                self._send_json(200, {"ok": bool(brief), "briefing": brief})
                return

            if self.path.startswith("/api/backtest"):
                res = engine.run_backtest(
                    data.get("symbol"),
                    strategy=data.get("strategy"),
                    max_entries=data.get("max_entries"),
                )
                self._send_json(200, {"ok": True, "backtest": res, "state": engine.get_snapshot()})
                return

            if self.path == "/api/kotak/connect":
                ok, msg = engine.configure_kotak_totp(
                    secret=data.get("totp_secret"),
                    mpin=data.get("mpin"),
                    ucc=data.get("ucc"),
                    mobile_number=data.get("mobile_number"),
                )
                self._send_json(200, {"ok": ok, "message": msg, "state": engine.get_snapshot()})
                return

            if self.path == "/api/kotak/reconnect":
                ok, msg = engine.kotak_bridge.connect_async(force=True)
                self._send_json(200, {"ok": ok, "message": msg, "state": engine.get_snapshot()})
                return

            if self.path == "/api/car1":
                en = data.get("enabled") if "enabled" in data else None
                snap = engine.set_car1_enabled(enabled=en)
                self._send_json(200, snap)
                return

            if self.path == "/api/quant_gamma":
                _dg_raw = data.get("daily_goal")
                _dg_val = float(_dg_raw) if _dg_raw is not None else float(os.getenv("DAILY_GOAL", "500000") or 500000.0)
                _nll_def = os.getenv("DISABLE_DAILY_LOSS_LOCK", "1").strip() in ("1", "true", "True")
                _ml_raw = data.get("max_daily_loss")
                _ml_val = float(_ml_raw) if _ml_raw is not None else float(os.getenv("MAX_DAILY_LOSS", "0" if _nll_def else "50000") or 0.0)
                _me_raw = data.get("max_entries")
                _me_val = int(_me_raw) if _me_raw is not None else int(os.getenv("MAX_ENTRIES", "25") or 25)
                _gn_def = os.getenv("GAMMA_NIFTY_ONLY", "0").strip() in ("1", "true", "True")
                _gs_def = os.getenv("GAMMA_SENSEX_ONLY", "1").strip() in ("1", "true", "True")
                _gsm_def = os.getenv("GAMMA_STRIKE_MODE", "HYBRID").strip().upper() or "HYBRID"
                _gst_def = os.getenv("GAMMA_START_HHMMSS", "09:16:30").strip() or "09:16:30"
                snap = engine.configure_quant_gamma_1l(
                    reset_trades=bool(data.get("reset_trades", True)),
                    capital=float(data.get("capital", os.getenv("GAMMA_CAPITAL", "100000")) or 100000.0),
                    budget_inr=float(data.get("budget", os.getenv("GAMMA_SHOT_BUDGET", "100000")) or 100000.0),
                    daily_goal=_dg_val,
                    max_daily_loss=_ml_val,
                    max_entries=_me_val,
                    gamma_nifty_only=bool(data["gamma_nifty_only"]) if "gamma_nifty_only" in data else _gn_def,
                    gamma_sensex_only=bool(data["gamma_sensex_only"]) if "gamma_sensex_only" in data else _gs_def,
                    gamma_strike_mode=str(data.get("gamma_strike_mode", _gsm_def) or _gsm_def),
                    gamma_start_hhmmss=str(data.get("gamma_start_hhmmss", _gst_def) or _gst_def),
                    disable_daily_loss_lock=bool(data["disable_daily_loss_lock"]) if "disable_daily_loss_lock" in data else _nll_def,
                    active_symbol=data.get("active_symbol"),
                    square_off_hhmm=str(data.get("square_off_hhmm", os.getenv("SQUARE_OFF_HHMM", "15:25")) or "15:25"),
                )
                self._send_json(200, snap)
                return

            if self.path == "/api/gamma50k":
                _dg_raw = data.get("daily_goal")
                if _dg_raw is None:
                    _dg_env = os.getenv("DAILY_GOAL")
                    _dg_val = float(_dg_env) if (_dg_env is not None and _dg_env.strip() != "") else 0.0
                else:
                    _dg_val = float(_dg_raw)
                _ml_raw = data.get("max_daily_loss")
                _ml_val = float(_ml_raw) if _ml_raw is not None else float(os.getenv("MAX_DAILY_LOSS", "50000") or 50000.0)
                _me_raw = data.get("max_entries")
                _me_val = int(_me_raw) if _me_raw is not None else int(os.getenv("MAX_ENTRIES", "25") or 25)
                _gn_default = os.getenv("GAMMA_NIFTY_ONLY", "0").strip() in ("1", "true", "True")
                _nb_default = os.getenv("PURE_GAMMA_NO_BRAKES", "1").strip() in ("1", "true", "True")
                snap = engine.configure_gamma_50k(
                    reset_trades=bool(data.get("reset_trades", True)),
                    capital=float(data.get("capital", os.getenv("GAMMA_CAPITAL", "50000")) or 50000.0),
                    budget_inr=float(data.get("budget", os.getenv("GAMMA_SHOT_BUDGET", "50000")) or 50000.0),
                    daily_goal=_dg_val,
                    max_daily_loss=_ml_val,
                    max_entries=_me_val,
                    car1_sell_enabled=bool(data.get("car1_sell_enabled", False)),
                    gamma_nifty_only=bool(data["gamma_nifty_only"]) if "gamma_nifty_only" in data else _gn_default,
                    gamma_no_brakes=bool(data["gamma_no_brakes"]) if "gamma_no_brakes" in data else _nb_default,
                    active_symbol=data.get("active_symbol"),
                    square_off_hhmm=str(data.get("square_off_hhmm", os.getenv("SQUARE_OFF_HHMM", "15:25")) or "15:25"),
                )
                self._send_json(200, snap)
                return

            if self.path == "/api/gamma":
                if data.get("expiry_50k"):
                    snap = engine.configure_gamma_50k(
                        reset_trades=bool(data.get("reset_trades", True)),
                        capital=float(data.get("capital", 50000.0) or 50000.0),
                        budget_inr=float(data.get("budget", 50000.0) or 50000.0),
                        max_entries=int(data.get("max_entries", 50) or 50),
                        car1_sell_enabled=bool(data.get("car1_sell_enabled", False)),
                    )
                elif data.get("expiry_25k"):
                    snap = engine.configure_gamma_25k_expiry(
                        reset_trades=bool(data.get("reset_trades", True)),
                        capital=float(data.get("capital", 25000.0) or 25000.0),
                        budget_inr=float(data.get("budget", 20000.0) or 20000.0),
                        max_entries=int(data.get("max_entries", 50) or 50),
                    )
                else:
                    req_bgt = float(data["budget"]) if data.get("budget") is not None else None
                    snap = engine.configure_gamma_blast(
                        reset_trades=bool(data.get("reset_trades", False)),
                        budget_inr=req_bgt,
                        keep_quant=data.get("keep_quant") if "keep_quant" in data else None,
                        enable=data.get("enable") if "enable" in data else None,
                    )
                self._send_json(200, snap)
                return

            if self.path == "/api/gamma25k":
                snap = engine.configure_gamma_25k_expiry(
                    reset_trades=bool(data.get("reset_trades", True)),
                    capital=float(data.get("capital", 25000.0) or 25000.0),
                    budget_inr=float(data.get("budget", 20000.0) or 20000.0),
                    max_entries=int(data.get("max_entries", 50) or 50),
                )
                self._send_json(200, snap)
                return

            if self.path == "/api/quant":
                snap = engine.configure_agy_quant(
                    reset_trades=bool(data.get("reset_trades", False)),
                    max_entries=int(data.get("max_entries", 25) or 25),
                    daily_goal=float(data.get("daily_goal", 5000.0) or 5000.0),
                    max_daily_loss=float(data["max_daily_loss"]) if data.get("max_daily_loss") is not None else None,
                    capital=float(data["capital"]) if data.get("capital") is not None else None,
                )
                self._send_json(200, snap)
                return

            if self.path == "/api/auto_index":
                with engine.lock:
                    cur = bool(engine.state["config"].get("auto_index_switch", False))
                    new_val = bool(data["enabled"]) if "enabled" in data else (not cur)
                    engine.state["config"]["auto_index_switch"] = new_val
                    engine._log_signal_locked(f"🔄 AUTO INDEX SCANNER -> {'ON (NIFTY↔SENSEX)' if new_val else 'OFF'}")
                    engine._save_state_locked()
                    snap = engine.get_snapshot_locked()
                self._send_json(200, snap)
                return

            if self.path == "/api/one_lakh":
                snap = engine.configure_one_lakh_pro(
                    reset_trades=bool(data.get("reset_trades", True)),
                    capital=float(data.get("capital", 100000.0) or 100000.0),
                    gamma_pool=float(data.get("gamma_pool", 25000.0) or 25000.0),
                    gamma_shot_budget=float(data.get("gamma_shot_budget", 20000.0) or 20000.0),
                    daily_goal=float(data.get("daily_goal", 25000.0) or 25000.0),
                    max_daily_loss=float(data.get("max_daily_loss", 15000.0) or 15000.0),
                    max_entries=int(data.get("max_entries", 50) or 50),
                    auto_index_switch=bool(data.get("auto_index_switch", True)),
                    f1_team_enabled=bool(data.get("f1_team_enabled", True)),
                    gamma_nifty_only=bool(data.get("gamma_nifty_only", True)),
                    square_off_hhmm=str(data.get("square_off_hhmm", "15:25") or "15:25"),
                    gamma_max_shots_day=int(data.get("max_entries", 50) or 50),
                )
                self._send_json(200, snap)
                return

            if self.path == "/api/compounding":
                en = data.get("enabled") if "enabled" in data else None
                snap = engine.configure_compounding(enabled=en)
                self._send_json(200, snap)
                return

            if self.path == "/api/summary/send":
                with engine.lock:
                    txt = engine.build_daily_leaderboard_text_locked()
                ok, msg = engine.notifier.send_sync(txt)
                self._send_json(200, {"ok": ok, "message": msg, "summary": txt})
                return

            if self.path.startswith("/api/kotak/margin"):
                res = engine.query_broker_margin()
                snap = engine.get_snapshot()
                self._send_json(200, {"ok": True, "margin": res, "kotak_ws": snap.get("kotak_ws", {})})
                return

            if self.path == "/api/health":
                report = run_healthcheck(auto_fix=True, check_api=not engine.state.get("demo_mode", False))
                self._send_json(200, report)
                return

            if self.path == "/api/control":
                snap = engine.set_controls(
                    active_symbol=data.get("active_symbol"),
                    auto_trade=data.get("auto_trade_enabled"),
                    demo_mode=data.get("demo_mode"),
                    strategy_mode=data.get("strategy_mode"),
                    strike_type=data.get("strike_type"),
                    lot_mode=data.get("lot_mode"),
                    gamma_blast_enabled=data.get("gamma_blast_enabled"),
                    vix14_safeguard_enabled=data.get("vix14_safeguard_enabled"),
                    execution_mode=data.get("execution_mode"),
                    daily_profit_goal=data.get("daily_profit_goal"),
                    max_auto_trades_per_day=data.get("max_auto_trades_per_day"),
                )
                engine.poll_once()
                self._send_json(200, engine.get_snapshot() if snap else {})
                return

            if self.path == "/api/order":
                ok, msg = engine.place_manual_order(
                    opt_type=str(data.get("opt_type", "CE")),
                    strike=data.get("strike"),
                    kind=str(data.get("kind", "BUY_OPTION")),
                )
                self._send_json(200, {"ok": ok, "message": msg, "state": engine.get_snapshot()})
                return

            if self.path == "/api/telegram/test":
                ok, msg = engine.notifier.send_sync(
                    "📲 Test Alert from Kotak Safe Auto Paper-Trader!\n"
                    f"Symbol: {engine.state['active_symbol']} | Equity: Rs.{engine.state['cash']:,.2f} | Goal: Rs.{engine.state['config']['daily_profit_goal']:,.0f}"
                )
                self._send_json(200, {"ok": ok, "message": msg, "state": engine.get_snapshot()})
                return

            if self.path == "/api/exit":
                slot = int(data.get("slot", 1) or 1)
                ok, msg = engine.exit_manual(slot=slot)
                self._send_json(200, {"ok": ok, "message": msg, "state": engine.get_snapshot()})
                return

            if self.path == "/api/capital":
                cap = float(data.get("capital", 75000.0) or 75000.0)
                if cap >= 70000.0:
                    snap = engine.configure_safe_75k(reset_trades=bool(data.get("reset_trades", False)))
                else:
                    snap = engine.reset_wallet(starting_capital=cap)
                self._send_json(200, snap)
                return

            if self.path == "/api/reset":
                snap = engine.reset_wallet(starting_capital=data.get("capital"))
                self._send_json(200, snap)
                return

            self._send_json(404, {"error": "Not found"})

    return PaperHandler


def start_polling_loop(engine: PaperTradeEngine, stop_event: threading.Event) -> threading.Thread:
    """Continuously circulate Option Chain ticks, MTM, SL/Target, and Auto signals."""

    def loop() -> None:
        while not stop_event.is_set():
            engine.poll_once()
            # 1.0s Fast Execution Scan when Market Live Open, Open Trade active, or Demo Sim; 3.0s idle off-hours
            fast = bool(engine.state.get("demo_mode") or engine.state.get("open_position") is not None or engine.is_live_market_open())
            interval = 1.0 if fast else 3.0
            stop_event.wait(interval)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


def main() -> int:
    default_port = int(os.getenv("PORT", "8787") or "8787")
    parser = argparse.ArgumentParser(description="Kotak Safe Paper-Trade Engine Server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--demo", action="store_true", help="Start in Demo Simulation Mode")
    parser.add_argument("--auto-trade", action="store_true", help="Enable Auto Paper Trading on boot")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    parser.add_argument("--no-telegram", action="store_true", help="Disable Telegram polling/startup ping (Cloud handles Telegram)")
    args = parser.parse_args()

    print("=== Running Startup Self-Check ===")
    health = run_healthcheck(auto_fix=True, check_api=not args.demo)
    print(f"Health Status: {health['overall']} (Ready: {health['ready']})")

    engine = PaperTradeEngine(demo_mode=args.demo)
    if args.auto_trade:
        engine.set_controls(auto_trade=True)
    engine.poll_once()

    lan_ip = detect_lan_ip()
    pc_url = f"http://127.0.0.1:{args.port}"
    cloud_domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    env_public = os.getenv("PUBLIC_URL", "").strip()
    public_url = env_public or render_url or (f"https://{cloud_domain}" if cloud_domain else "")
    mobile_url = public_url or f"http://{lan_ip}:{args.port}"
    urls = {"pc": public_url or pc_url, "mobile": mobile_url}

    stop_event = threading.Event()
    start_polling_loop(engine, stop_event)
    tg_url = public_url if public_url else ""
    disable_tg = bool(args.no_telegram or os.getenv("DISABLE_TELEGRAM", "").strip().lower() in ("1", "true", "yes"))
    if not disable_tg:
        engine.notifier.start_command_listener(lambda txt: handle_telegram_command(engine, tg_url, txt), stop_event)
    else:
        print("Telegram Listener    : DISABLED locally (24/7 Cloud handles @nifty_sk_bot)")

    server = ThreadingHTTPServer((args.host, args.port), make_handler(engine, urls))
    print(f"PC Dashboard Link    : {pc_url}")
    print(f"Cloud / Web Link     : {mobile_url}")
    print("Tip: Reply /status anytime to @nifty_sk_bot on Telegram (Ctrl+C to stop)")

    if not disable_tg:
        cloud_line = f"\n🌐 Cloud Dashboard: {public_url}" if public_url else ""
        engine.notifier.send_async(
            f"🟢 Paper-Trade Agent Online!\n"
            f"Health: {health['overall']} | Capital: Rs.{engine.state['starting_capital']:,.0f} | Goal: Rs.{engine.state['config']['daily_profit_goal']:,.0f}"
            f"{cloud_line}\n"
            f"💬 Send /status or /trades here anytime for live updates!"
        )

    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(pc_url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop_event.set()
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
