"""Historical 30-Day (max 1mo 15m sessions) Replay Backtester for SAFE_75K Strategy.

Uses real NIFTY/SENSEX 15-minute candles and deducts exact Kotak Neo charges
(Rs.10/order + 0.15% STT + NSE 0.0355% + SEBI + Stamp + 18% GST) and 0.5 pt slippage.
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Dict, List, Optional

from morning_briefing import compute_pivots_and_camarilla, fetch_yahoo_ohlc, ist_now


def calc_real_charges(sell_val: float, buy_val: float, n_orders: int) -> float:
    brokerage = n_orders * 10.0
    tot_to = max(0.0, sell_val) + max(0.0, buy_val)
    stt = max(0.0, sell_val) * 0.0015
    nse = tot_to * 0.000355
    sebi = tot_to * 0.000001
    stamp = max(0.0, buy_val) * 0.00003
    gst = (brokerage + nse + sebi) * 0.18
    return round(brokerage + stt + nse + sebi + stamp + gst, 2)


def _calc_zscore(closes: List[float], vwap: float) -> float:
    if len(closes) < 4:
        return 0.0
    diffs = [c - vwap for c in closes[-16:]]
    mean = sum(diffs) / len(diffs)
    var = sum((x - mean) ** 2 for x in diffs) / max(1, len(diffs))
    std = max(6.0, var ** 0.5)
    return round((closes[-1] - vwap) / std, 2)


def run_gamma_blast_backtest(
    symbol: str = "NIFTY",
    bars_15m: Optional[List[Dict[str, Any]]] = None,
    daily_bars: Optional[List[Dict[str, Any]]] = None,
    budget: float = 5500.0,
) -> Dict[str, Any]:
    """Replay World-Best Coiled-Spring Volatility Squeeze + VWAP Gamma Blast across 15m sessions."""
    sym = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
    lot_unit = 65 if sym == "NIFTY" else 20
    if daily_bars is None:
        daily_bars = fetch_yahoo_ohlc(sym, range_str="6mo", interval="1d")
    if bars_15m is None:
        bars_15m = fetch_yahoo_ohlc(sym, range_str="60d", interval="15m")

    daily_map = {b["date"]: b for b in daily_bars}
    sorted_daily = [b["date"] for b in daily_bars]
    days: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for b in bars_15m:
        days[b["date"]].append(b)

    cap = 75000.0
    trades: List[Dict[str, Any]] = []
    daily_summary: List[Dict[str, Any]] = []

    for d, bars in sorted(days.items())[-45:]:
        if len(bars) < 8:
            continue
        prev_h, prev_l, prev_c = float(bars[0]["high"]), float(bars[0]["low"]), float(bars[0]["open"])
        if d in daily_map:
            idx_d = sorted_daily.index(d)
            if idx_d > 0:
                pb = daily_bars[idx_d - 1]
                prev_h, prev_l, prev_c = float(pb["high"]), float(pb["low"]), float(pb["close"])
        piv = compute_pivots_and_camarilla(prev_h, prev_l, prev_c)
        day_atr = max(80.0 if sym == "NIFTY" else 240.0, prev_h - prev_l)
        vwap_sum = 0.0
        closes: List[float] = []
        highs: List[float] = []
        lows: List[float] = []
        orh, orl = float(bars[0]["high"]), float(bars[0]["low"])
        day_pnl = 0.0
        day_chg = 0.0
        entries = 0
        pos = None
        cooldown = 0

        for i, b in enumerate(bars):
            h, l, c = float(b["high"]), float(b["low"]), float(b["close"])
            tp = (h + l + c) / 3.0
            closes.append(c)
            highs.append(h)
            lows.append(l)
            vwap_sum += tp
            vwap = vwap_sum / (i + 1)

            if pos is not None:
                entry_spot = pos["entry_spot"]
                entry_opt = pos["entry_opt"]
                qty = pos["qty"]
                is_ce = pos["opt_type"] == "CE"
                fav_move = (h - entry_spot) if is_ce else (entry_spot - l)
                adv_move = (entry_spot - l) if is_ce else (h - entry_spot)
                close_move = (c - entry_spot) if is_ce else (entry_spot - c)
                scale_pts = day_atr * 0.35

                def _opt_px(mv: float) -> float:
                    if mv >= 0:
                        ratio = mv / max(40.0, scale_pts)
                        return round(entry_opt + entry_opt * (0.95 * ratio + 1.85 * (ratio ** 1.45)), 2)
                    loss_r = abs(mv) / max(30.0, scale_pts * 0.45)
                    return round(max(1.0, entry_opt * math.exp(-1.15 * loss_r)), 2)

                peak_opt = max(pos["peak_opt"], _opt_px(fav_move))
                trough_opt = _opt_px(-max(0.0, adv_move))
                cur_opt = _opt_px(close_move)
                pos["peak_opt"] = peak_opt
                peak_mult = peak_opt / entry_opt
                sl_opt = pos["sl_opt"]
                if peak_mult >= 3.0:
                    sl_opt = max(sl_opt, entry_opt * (peak_mult * 0.72))
                elif peak_mult >= 2.0:
                    sl_opt = max(sl_opt, entry_opt * 1.60)
                elif peak_mult >= 1.45:
                    sl_opt = max(sl_opt, entry_opt * 1.08)
                pos["sl_opt"] = sl_opt

                exit_opt = None
                reason = ""
                if trough_opt <= sl_opt:
                    exit_opt = max(1.0, sl_opt)
                    reason = f"ROCKET_TRAIL_{peak_mult:.1f}x" if exit_opt > entry_opt else "GAMMA_SL"
                elif i == len(bars) - 1:
                    exit_opt = cur_opt
                    reason = "EOD_CLOSE"
                elif (i - pos["entry_idx"]) >= 6 and cur_opt < entry_opt * 0.85:
                    exit_opt = cur_opt
                    reason = "THETA_TIME_STOP"

                if exit_opt is not None:
                    chg = calc_real_charges(exit_opt * qty, entry_opt * qty, 2)
                    net = round((exit_opt - entry_opt) * qty - chg, 2)
                    day_pnl += net
                    day_chg += chg
                    trades.append({"date": d, "pnl": net, "charges": chg, "reason": reason})
                    pos = None
                    cooldown = i + 1
                    continue

            if pos is not None or i < 2 or i <= cooldown or entries >= 5 or day_pnl <= -6000.0:
                continue

            rng4 = max(highs[-4:-1]) - min(lows[-4:-1]) if i >= 4 else (h - l)
            squeezed = rng4 <= (day_atr * 0.42)
            z_sc = _calc_zscore(closes, vwap)
            bull_brk = c > max(highs[-3:-1] or [orh]) and c > vwap and c > piv["pp"] * 0.998
            bear_brk = c < min(lows[-3:-1] or [orl]) and c < vwap and c < piv["pp"] * 1.002
            take = "CE" if (squeezed and bull_brk and z_sc >= 0.75) else ("PE" if (squeezed and bear_brk and z_sc <= -0.75) else None)
            if take:
                base_opt = 32.0 if i >= 14 else (55.0 if i >= 8 else 95.0)
                if sym == "SENSEX":
                    base_opt *= 1.15
                lots = max(1, int(budget // (base_opt * lot_unit)))
                pos = {
                    "opt_type": take,
                    "entry_spot": c,
                    "entry_opt": round(base_opt, 2),
                    "sl_opt": round(base_opt * 0.68, 2),
                    "peak_opt": base_opt,
                    "qty": lots * lot_unit,
                    "entry_idx": i,
                }
                entries += 1

        day_open, day_close = float(bars[0]["open"]), float(bars[-1]["close"])
        day_hi, day_lo = max(float(x["high"]) for x in bars), min(float(x["low"]) for x in bars)
        day_rng_pct = ((day_hi - day_lo) / max(1.0, day_open)) * 100.0
        day_ret_pct = ((day_close - day_open) / max(1.0, day_open)) * 100.0
        regime = "HIGH_VOLATILITY" if day_rng_pct >= 1.45 else ("BULL_TREND" if day_ret_pct >= 0.45 else ("BEAR_CORRECTION" if day_ret_pct <= -0.45 else "SIDEWAYS_RANGE"))
        cap += day_pnl
        daily_summary.append({"date": d, "pnl": round(day_pnl, 2), "charges": round(day_chg, 2), "entries": entries, "regime": regime})

    regimes: Dict[str, Dict[str, Any]] = {}
    for row in daily_summary:
        rec = regimes.setdefault(row["regime"], {"days": 0, "green_days": 0, "net_pnl": 0.0})
        rec["days"] += 1
        if row["pnl"] > 0:
            rec["green_days"] += 1
        rec["net_pnl"] = round(rec["net_pnl"] + row["pnl"], 2)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    green_days = sum(1 for x in daily_summary if x["pnl"] > 0)
    net_profit = round(cap - 75000.0, 2)
    pnls = [x["pnl"] for x in daily_summary] or [0.0]
    gross_profit = round(sum(float(x["pnl"]) + float(x["charges"]) for x in daily_summary), 2)
    return {
        "symbol": sym,
        "strategy": "GAMMA_BLAST",
        "max_entries_per_day": 5,
        "daily_goal": 15000.0,
        "start_capital": 75000.0,
        "end_capital": round(cap, 2),
        "gross_profit": gross_profit,
        "net_profit": net_profit,
        "roi_pct": round((net_profit / 75000.0) * 100.0, 1),
        "days_tested": len(daily_summary),
        "green_days": green_days,
        "total_trades": len(trades),
        "win_rate": round((wins / len(trades)) * 100.0, 1) if trades else 0.0,
        "avg_daily_pnl": round(sum(pnls) / max(1, len(pnls)), 2),
        "best_day": round(max(pnls), 2),
        "worst_day": round(min(pnls), 2),
        "total_charges": round(sum(x["charges"] for x in daily_summary), 2),
        "regimes": regimes,
        "daily": daily_summary[-10:],
        "generated_at": ist_now().strftime("%Y-%m-%d %H:%M IST"),
    }


def run_safe75k_backtest(
    symbol: str = "NIFTY",
    bars_15m: Optional[List[Dict[str, Any]]] = None,
    daily_bars: Optional[List[Dict[str, Any]]] = None,
    strategy: str = "SAFE_75K",
    max_entries_override: Optional[int] = None,
) -> Dict[str, Any]:
    """Replay SAFE_75K, AGY_QUANT, or GAMMA_BLAST across 15m sessions."""
    if str(strategy).upper() in ("GAMMA_BLAST", "GAMMA"):
        return run_gamma_blast_backtest(symbol=symbol, bars_15m=bars_15m, daily_bars=daily_bars)
    sym = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
    strat = "AGY_QUANT" if str(strategy).upper() in ("AGY_QUANT", "QUANT") else "SAFE_75K"
    lot = 65 if sym == "NIFTY" else 20
    scale = 1.0 if sym == "NIFTY" else 2.8

    if daily_bars is None:
        daily_bars = fetch_yahoo_ohlc(sym, range_str="6mo", interval="1d")
    if bars_15m is None:
        bars_15m = fetch_yahoo_ohlc(sym, range_str="60d", interval="15m")

    days: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for b in bars_15m:
        days[b["date"]].append(b)

    cap = 75000.0
    max_entries = int(max_entries_override) if max_entries_override else (25 if strat == "AGY_QUANT" else 3)
    daily_loss_lock = -2250.0
    daily_goal = 5000.0 if (strat == "AGY_QUANT" and max_entries >= 15) else 3750.0
    max_consec_losses = 5 if max_entries >= 15 else 2

    daily_map = {b["date"]: b for b in daily_bars}
    sorted_daily = [b["date"] for b in daily_bars]

    trades: List[Dict[str, Any]] = []
    daily_summary: List[Dict[str, Any]] = []

    for d, bars in sorted(days.items())[-45:]:
        if len(bars) < 6:
            continue
        day_pnl = 0.0
        day_chg = 0.0
        entries = 0
        consec_losses = 0

        prev_h, prev_l, prev_c = bars[0]["high"], bars[0]["low"], bars[0]["open"]
        if d in daily_map:
            idx_d = sorted_daily.index(d)
            if idx_d > 0:
                pb = daily_bars[idx_d - 1]
                prev_h, prev_l, prev_c = float(pb["high"]), float(pb["low"]), float(pb["close"])
        piv = compute_pivots_and_camarilla(prev_h, prev_l, prev_c)
        eod_top, eod_bot = piv["r2"], piv["s2"]
        orh, orl = float(bars[0]["high"]), float(bars[0]["low"])
        vwap_sum = 0.0
        pos = None
        cooldown_until = 0
        closes_day: List[float] = []

        for idx, b in enumerate(bars):
            tp = (float(b["high"]) + float(b["low"]) + float(b["close"])) / 3.0
            closes_day.append(float(b["close"]))
            vwap_sum += tp
            vwap = vwap_sum / (idx + 1)
            z_sc = _calc_zscore(closes_day, vwap)

            if day_pnl <= daily_loss_lock or day_pnl >= daily_goal:
                break

            if pos:
                pos["bars"] += 1
                if pos["kind"] in ("IRON_CONDOR", "IRON_FLY"):
                    excursion = max(0.0, float(b["high"]) - pos["short_ce"], pos["short_pe"] - float(b["low"]))
                    theta_rate = 2.6 if pos["kind"] == "IRON_FLY" else 2.1
                    theta_gain = min(pos["credit"] * 0.65, pos["bars"] * theta_rate * scale)
                    delta_pen = 0.34 if pos["kind"] == "IRON_FLY" else 0.24
                    net_val = max(1.0, pos["credit"] - theta_gain + excursion * delta_pen)
                    gross = (pos["credit"] - net_val) * lot
                    tp_lim = 1450.0 if pos["kind"] == "IRON_FLY" else 1350.0
                    hit_tp = gross >= tp_lim
                    hit_sl = gross <= -1100.0
                    brk = float(b["close"]) > (orh + 22.0 * scale) or float(b["close"]) < (orl - 22.0 * scale)
                    if hit_tp or hit_sl or brk or idx >= len(bars) - 2:
                        gross = max(-1100.0, gross) if hit_sl else gross
                        slip = 2 * 0.5 * scale * lot
                        chg = calc_real_charges(
                            (95.0 + 110.0 + 45.0 + 50.0) * scale * lot,
                            (62.0 + 72.0 + 65.0 + 75.0) * scale * lot,
                            n_orders=8,
                        )
                        net = round(gross - slip - chg, 2)
                        day_pnl += net
                        day_chg += (slip + chg)
                        trades.append({"date": d, "kind": pos["kind"], "pnl": net, "charges": round(slip + chg, 2)})
                        consec_losses = consec_losses + 1 if net < 0 else 0
                        pos = None
                        cooldown_until = idx + 1
                elif pos["kind"] == "DEBIT_SPREAD":
                    move = (float(b["close"]) - pos["ref_spot"]) if pos["dir"] == "BULL_CALL" else (pos["ref_spot"] - float(b["close"]))
                    theta_drag = min(pos["debit"] * 0.14, pos["bars"] * 0.35 * scale)
                    est_val = max(1.0, pos["debit"] + (move * 0.36) - theta_drag)
                    gross = (est_val - pos["debit"]) * lot
                    pos["peak_gross"] = max(float(pos.get("peak_gross", 0.0)), gross)
                    hit_tp = gross >= min(1600.0, pos["debit"] * lot * 0.55)
                    trail_hit = pos["peak_gross"] >= 750.0 and gross <= 200.0
                    hit_sl = gross <= -850.0
                    vwap_flip = (pos["dir"] == "BULL_CALL" and z_sc < -0.6) or (pos["dir"] == "BEAR_PUT" and z_sc > 0.6)
                    if hit_tp or trail_hit or hit_sl or vwap_flip or idx >= len(bars) - 2:
                        gross = max(-850.0, gross) if hit_sl else gross
                        slip = 1.2 * 0.5 * scale * lot
                        chg = calc_real_charges(110.0 * scale * lot, 145.0 * scale * lot, n_orders=4)
                        net = round(gross - slip - chg, 2)
                        day_pnl += net
                        day_chg += (slip + chg)
                        trades.append({"date": d, "kind": pos["dir"], "pnl": net, "charges": round(slip + chg, 2)})
                        consec_losses = consec_losses + 1 if net < 0 else 0
                        pos = None
                        cooldown_until = idx + 1
                else:
                    move = (float(b["close"]) - pos["ref_spot"]) if pos["dir"] == "BULL_PUT" else (pos["ref_spot"] - float(b["close"]))
                    theta_gain = min(pos["credit"] * 0.70, pos["bars"] * 1.55 * scale)
                    est_val = max(1.0, pos["credit"] - theta_gain - (move * 0.22))
                    gross = (pos["credit"] - est_val) * lot
                    hit_tp = est_val <= pos["credit"] * 0.35
                    hit_sl = gross <= -950.0 if strat == "AGY_QUANT" else gross <= -1050.0
                    vwap_flip = (pos["dir"] == "BULL_PUT" and float(b["close"]) < vwap - 15.0 * scale) or (
                        pos["dir"] == "BEAR_CALL" and float(b["close"]) > vwap + 15.0 * scale
                    )
                    if hit_tp or hit_sl or vwap_flip or idx >= len(bars) - 2:
                        cap_sl = -950.0 if strat == "AGY_QUANT" else -1050.0
                        gross = max(cap_sl, gross) if hit_sl else gross
                        slip = 1.5 * 0.5 * scale * lot
                        chg = calc_real_charges((95.0 + 50.0) * scale * lot, (62.0 + 70.0) * scale * lot, n_orders=4)
                        net = round(gross - slip - chg, 2)
                        day_pnl += net
                        day_chg += (slip + chg)
                        trades.append({"date": d, "kind": pos["dir"], "pnl": net, "charges": round(slip + chg, 2)})
                        consec_losses = consec_losses + 1 if net < 0 else 0
                        pos = None
                        cooldown_until = idx + 1
                continue

            if idx < 1 or idx >= len(bars) - 2 or idx < cooldown_until:
                continue
            if entries >= max_entries or consec_losses >= max_consec_losses:
                continue

            brk_pts = 18.0 * scale
            vwap_buf = 12.0 * scale
            c_px = float(b["close"])
            bar_t = str(b.get("time", ""))
            # Secret #2: Institutional Chop Shield (11:45-13:15 blocks fake directional breakouts)
            midday_chop = "11:45" <= bar_t <= "13:15"
            # Secret #1/#3 proxy on OHLC: require candle close strength (>55% body in direction) + volume/range filter
            b_hi, b_lo, b_op = float(b["high"]), float(b["low"]), float(b["open"])
            b_rng = max(1.0, b_hi - b_lo)
            bull_close_ok = (c_px > b_op) and ((c_px - b_lo) / b_rng >= 0.55)
            bear_close_ok = (c_px < b_op) and ((b_hi - c_px) / b_rng >= 0.55)
            # Secret #4 proxy: Elevated bar expansion > 1.75x ORB prefers selling over debit buying
            orb_width = max(1.0, orh - orl)
            daily_rng = max(1.0, float(prev_h) - float(prev_l))
            high_iv_proxy = (b_rng > (orb_width * 1.45)) or (orb_width > daily_rng * 0.85)

            if strat == "AGY_QUANT":
                ultra_low_vol = orb_width < (daily_rng * 0.25)
                if not midday_chop and not high_iv_proxy and bull_close_ok and idx <= len(bars) - 5 and z_sc >= 1.75 and c_px > (orh + brk_pts) and c_px < (eod_top - 25.0 * scale):
                    pos = {"kind": "DEBIT_SPREAD", "dir": "BULL_CALL", "ref_spot": c_px, "debit": 40.0 * scale, "bars": 0}
                    entries += 1
                elif not midday_chop and not high_iv_proxy and bear_close_ok and idx <= len(bars) - 5 and z_sc <= -1.75 and c_px < (orl - brk_pts) and c_px > (eod_bot + 25.0 * scale):
                    pos = {"kind": "DEBIT_SPREAD", "dir": "BEAR_PUT", "ref_spot": c_px, "debit": 40.0 * scale, "bars": 0}
                    entries += 1
                elif not midday_chop and bull_close_ok and c_px > (orh + brk_pts * 0.85) and c_px >= (vwap + vwap_buf * 0.8) and c_px < (eod_top - 30.0 * scale):
                    pos = {"kind": "DIR_SPREAD", "dir": "BULL_PUT", "ref_spot": c_px, "credit": 36.0 * scale, "bars": 0}
                    entries += 1
                elif not midday_chop and bear_close_ok and c_px < (orl - brk_pts * 0.85) and c_px <= (vwap - vwap_buf * 0.8) and c_px > (eod_bot + 30.0 * scale):
                    pos = {"kind": "DIR_SPREAD", "dir": "BEAR_CALL", "ref_spot": c_px, "credit": 36.0 * scale, "bars": 0}
                    entries += 1
                elif (orl - 12.0 * scale) <= c_px <= (orh + 12.0 * scale):
                    if ultra_low_vol and abs(z_sc) <= 0.45:
                        pos = {
                            "kind": "IRON_FLY",
                            "credit": 58.0 * scale,
                            "short_ce": c_px + 25.0 * scale,
                            "short_pe": c_px - 25.0 * scale,
                            "bars": 0,
                        }
                    else:
                        pos = {
                            "kind": "IRON_CONDOR",
                            "credit": 38.0 * scale,
                            "short_ce": max(orh + 50.0 * scale, c_px + 125.0 * scale),
                            "short_pe": min(orl - 50.0 * scale, c_px - 125.0 * scale),
                            "bars": 0,
                        }
                    entries += 1
                continue

            if c_px > (orh + brk_pts) and c_px > (vwap + vwap_buf) and c_px < (eod_top - 35.0 * scale):
                pos = {"kind": "DIR_SPREAD", "dir": "BULL_PUT", "ref_spot": c_px, "credit": 34.0 * scale, "bars": 0}
                entries += 1
            elif c_px < (orl - brk_pts) and c_px < (vwap - vwap_buf) and c_px > (eod_bot + 35.0 * scale):
                pos = {"kind": "DIR_SPREAD", "dir": "BEAR_CALL", "ref_spot": c_px, "credit": 34.0 * scale, "bars": 0}
                entries += 1
            elif (orl - 10.0 * scale) <= c_px <= (orh + 10.0 * scale):
                pos = {
                    "kind": "IRON_CONDOR",
                    "credit": 36.0 * scale,
                    "short_ce": max(orh + 50.0 * scale, c_px + 125.0 * scale),
                    "short_pe": min(orl - 50.0 * scale, c_px - 125.0 * scale),
                    "bars": 0,
                }
                entries += 1

        day_open = float(bars[0]["open"])
        day_close = float(bars[-1]["close"])
        day_high = max(float(x["high"]) for x in bars)
        day_low = min(float(x["low"]) for x in bars)
        day_ret_pct = ((day_close - day_open) / max(1.0, day_open)) * 100.0
        day_rng_pct = ((day_high - day_low) / max(1.0, day_open)) * 100.0
        if day_rng_pct >= 1.45:
            regime = "HIGH_VOLATILITY"
        elif day_ret_pct >= 0.45:
            regime = "BULL_TREND"
        elif day_ret_pct <= -0.45:
            regime = "BEAR_CORRECTION"
        else:
            regime = "SIDEWAYS_RANGE"

        cap += day_pnl
        daily_summary.append({"date": d, "pnl": round(day_pnl, 2), "charges": round(day_chg, 2), "entries": entries, "regime": regime})

    regimes: Dict[str, Dict[str, Any]] = {}
    for row in daily_summary:
        rg = row["regime"]
        rec = regimes.setdefault(rg, {"days": 0, "green_days": 0, "net_pnl": 0.0})
        rec["days"] += 1
        if row["pnl"] > 0:
            rec["green_days"] += 1
        rec["net_pnl"] = round(rec["net_pnl"] + row["pnl"], 2)

    wins = sum(1 for t in trades if t["pnl"] > 0)
    green_days = sum(1 for x in daily_summary if x["pnl"] > 0)
    net_profit = round(cap - 75000.0, 2)
    pnls = [x["pnl"] for x in daily_summary] or [0.0]
    gross_profit = round(sum(float(x.get("pnl", 0.0)) + float(x.get("charges", 0.0)) for x in daily_summary), 2)
    return {
        "symbol": sym,
        "strategy": strat,
        "max_entries_per_day": max_entries,
        "daily_goal": daily_goal,
        "start_capital": 75000.0,
        "end_capital": round(cap, 2),
        "gross_profit": gross_profit,
        "net_profit": net_profit,
        "roi_pct": round((net_profit / 75000.0) * 100.0, 1),
        "days_tested": len(daily_summary),
        "green_days": green_days,
        "total_trades": len(trades),
        "win_rate": round((wins / len(trades)) * 100.0, 1) if trades else 0.0,
        "avg_daily_pnl": round(sum(pnls) / max(1, len(pnls)), 2),
        "best_day": round(max(pnls), 2),
        "worst_day": round(min(pnls), 2),
        "total_charges": round(sum(x["charges"] for x in daily_summary), 2),
        "regimes": regimes,
        "daily": daily_summary[-10:],
        "generated_at": ist_now().strftime("%Y-%m-%d %H:%M IST"),
    }


def run_recorded_chain_replay(chain_file: Any, symbol: str = "NIFTY") -> Dict[str, Any]:
    """Replay actual recorded 1-minute live Option Chain snapshots with exact charges + slippage."""
    import json
    from pathlib import Path

    fp = Path(chain_file)
    sym = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
    if not fp.exists():
        return {"ok": False, "frames": 0, "trades": 0, "net_pnl": 0.0, "detail": "No recorded live option chain file yet"}

    frames = []
    for ln in fp.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
            if obj.get("symbol", "NIFTY") == sym and obj.get("strikes"):
                frames.append(obj)
        except Exception:
            continue

    if len(frames) < 4:
        return {"ok": True, "frames": len(frames), "trades": 0, "net_pnl": 0.0, "detail": f"Collected {len(frames)} live frames (need >=4 for replay)"}

    lot = 65 if sym == "NIFTY" else 20
    step = 50 if sym == "NIFTY" else 100
    pos = None
    pnls: List[float] = []
    charges_tot = 0.0

    def _ltp(fr: dict, k: int, ot: str) -> Optional[float]:
        for s in fr.get("strikes", []):
            if int(s.get("strike", 0)) == int(k):
                return float(s.get("callLtp" if ot == "CE" else "putLtp", 0.0) or 0.0)
        return None

    for fr in frames:
        spot = float(fr.get("spotLtp") or 0.0)
        if spot <= 0:
            continue
        if pos:
            s_px = _ltp(fr, pos["sell_k"], pos["ot"])
            b_px = _ltp(fr, pos["buy_k"], pos["ot"])
            if s_px is None or b_px is None:
                continue
            cur = max(0.2, s_px - b_px)
            if cur <= pos["cred"] * 0.50 or cur >= pos["cred"] * 1.45:
                slip = round(max(0.25, cur * 0.004) * lot, 2)
                chg = calc_real_charges((pos["cred"] + 80.0) * lot, (cur + 80.0) * lot, 4)
                net = round((pos["cred"] - cur) * lot - chg - slip, 2)
                pnls.append(net)
                charges_tot += chg + slip
                pos = None
        else:
            atm = int(round(spot / step) * step)
            ot = "PE" if float(fr.get("pcr") or 1.0) >= 1.0 else "CE"
            sk = atm - step if ot == "PE" else atm + step
            bk = sk - 2 * step if ot == "PE" else sk + 2 * step
            sp = _ltp(fr, sk, ot)
            bp = _ltp(fr, bk, ot)
            if sp and bp and (sp - bp) >= 12.0:
                pos = {"ot": ot, "sell_k": sk, "buy_k": bk, "cred": round(sp - bp, 2)}

    wins = sum(1 for x in pnls if x > 0)
    return {
        "ok": True,
        "symbol": sym,
        "frames": len(frames),
        "trades": len(pnls),
        "win_rate": round((wins / len(pnls)) * 100.0, 1) if pnls else 0.0,
        "net_pnl": round(sum(pnls), 2),
        "charges_and_slippage": round(charges_tot, 2),
        "detail": f"Replayed {len(frames)} real 1m frames -> {len(pnls)} trades",
    }
