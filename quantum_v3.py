"""Level-3 Option-Greeks, Volatility-Regime & Chop-Detection Quant Engine (Pure Python stdlib).

Upgrades the rule-based Level-2 conviction score to Level 3 with:
  1. Exact Black-Scholes Implied Volatility solver (Newton-Raphson + bisection fallback)
  2. Analytical Option Greeks: Delta, Gamma, Theta (per-day & per-hour), Vega (per 1% IV), G/T ratio
  3. Rolling ATM Straddle & IV-Crush / IV-Expansion regime tracker
  4. Market-Regime & Chop Detector (Kaufman Efficiency Ratio, VWAP cross-count, RV/IV edge, coil percentile)
  5. Honest OI Structure & data-quality analyzer (flags LIVE_CHG vs STATIC_OI vs UNAVAILABLE)
  6. Real Option-Tick Recorder inspector (JSONL stats + real-chain replay helper)
  7. Composite Q3 Score (0-100) that actively penalizes CHOP_RANGE & IV_CRUSH

Strictly analytical / 100% PAPER / READ-ONLY — never places broker orders.
"""

from __future__ import annotations

import json
import math
from collections import deque
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))
RISK_FREE_RATE = 0.068
SQRT_2PI = math.sqrt(2.0 * math.pi)
INV_SQRT_2 = 1.0 / math.sqrt(2.0)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x * INV_SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / SQRT_2PI


def estimate_time_to_expiry_years(expiry_str: str, now_dt: Optional[datetime] = None) -> float:
    """Compute remaining trading-equivalent time to expiry in years (floored safely for 0DTE afternoon)."""
    cur = now_dt or datetime.now(IST)
    if cur.tzinfo is not None:
        cur = cur.astimezone(IST).replace(tzinfo=None)
    exp_dt = None
    raw = str(expiry_str or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
        try:
            exp_dt = datetime.strptime(raw[:11], fmt).replace(hour=15, minute=30, second=0)
            break
        except Exception:
            continue
    if exp_dt is None:
        # Conservative fallback: 1.5 trading days remaining
        return 1.5 / 252.0
    rem_sec = (exp_dt - cur).total_seconds()
    # Floor at 12 trading minutes (~0.00018 yr) so 0DTE close never divides by zero
    min_sec = 12.0 * 60.0
    if rem_sec < min_sec:
        rem_sec = min_sec
    # Map calendar remaining hours cleanly onto market-equivalent decay time (252 trading days * 6.25h)
    # Within same day (<= 24h), exact intraday trading minutes dominate; multi-day uses calendar days/365.
    if rem_sec <= 24.0 * 3600.0:
        return max(min_sec / (252.0 * 6.25 * 3600.0), rem_sec / (252.0 * 6.25 * 3600.0))
    return max(0.001, rem_sec / (365.0 * 86400.0))


def bs_price(spot: float, strike: float, t_years: float, sigma: float, opt_type: str, r: float = RISK_FREE_RATE) -> float:
    """Exact European Black-Scholes option price."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return max(0.0, (spot - strike) if opt_type == "CE" else (strike - spot))
    st = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * st)
    d2 = d1 - sigma * st
    disc = math.exp(-r * t_years)
    if opt_type == "CE":
        return max(0.0, spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2))
    return max(0.0, strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1))


def solve_iv_bs(
    market_ltp: float,
    spot: float,
    strike: float,
    t_years: float,
    opt_type: str,
    r: float = RISK_FREE_RATE,
) -> Optional[float]:
    """Solve exact implied volatility (annualized decimal, e.g. 0.132 = 13.2%) from option LTP."""
    if market_ltp <= 0.1 or spot <= 0 or strike <= 0 or t_years <= 0:
        return None
    disc = math.exp(-r * t_years)
    intrinsic = max(0.0, spot - strike * disc) if opt_type == "CE" else max(0.0, strike * disc - spot)
    if market_ltp <= intrinsic + 0.05:
        return 0.02
    # Newton-Raphson first (fast, high precision)
    sigma = 0.18
    st = math.sqrt(t_years)
    for _ in range(18):
        p = bs_price(spot, strike, t_years, sigma, opt_type, r)
        diff = p - market_ltp
        if abs(diff) < 0.02:
            return max(0.02, min(2.50, sigma))
        d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * st)
        vega = spot * _norm_pdf(d1) * st
        if vega < 1e-6:
            break
        step = diff / vega
        sigma = max(0.02, min(2.50, sigma - max(-0.5, min(0.5, step))))
    # Bisection fallback (guaranteed bracketed convergence)
    lo, hi = 0.02, 2.50
    p_lo = bs_price(spot, strike, t_years, lo, opt_type, r)
    p_hi = bs_price(spot, strike, t_years, hi, opt_type, r)
    if market_ltp < p_lo or market_ltp > p_hi:
        return None
    for _ in range(30):
        mid = 0.5 * (lo + hi)
        pm = bs_price(spot, strike, t_years, mid, opt_type, r)
        if abs(pm - market_ltp) < 0.03:
            return mid
        if pm < market_ltp:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def option_greeks(
    spot: float,
    strike: float,
    t_years: float,
    market_ltp: float,
    opt_type: str,
    fallback_iv: float = 0.14,
    r: float = RISK_FREE_RATE,
) -> Dict[str, Any]:
    """Compute real Black-Scholes Greeks (IV %, Delta, Gamma, Theta/day, Theta/hr, Vega/1%, G/T efficiency)."""
    ot = "CE" if str(opt_type).upper().startswith("C") else "PE"
    iv = solve_iv_bs(market_ltp, spot, strike, t_years, ot, r)
    iv_solved = iv is not None
    sigma = float(iv if iv is not None else max(0.05, min(1.50, fallback_iv)))
    st = math.sqrt(max(1e-7, t_years))
    d1 = (math.log(max(1e-6, spot / max(1e-6, strike))) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * st)
    d2 = d1 - sigma * st
    pdf1 = _norm_pdf(d1)
    disc = math.exp(-r * t_years)

    delta = _norm_cdf(d1) if ot == "CE" else (_norm_cdf(d1) - 1.0)
    gamma = pdf1 / max(1e-6, spot * sigma * st)
    theta_yr = -(spot * pdf1 * sigma) / (2.0 * st)
    if ot == "CE":
        theta_yr -= r * strike * disc * _norm_cdf(d2)
    else:
        theta_yr += r * strike * disc * _norm_cdf(-d2)
    theta_day = theta_yr / 252.0
    theta_hr = theta_day / 6.25
    vega_1pct = (spot * pdf1 * st) / 100.0
    # Gamma-to-Theta efficiency: how much convexity you buy per Rs.1 of hourly theta burn
    gamma_dollar = 0.5 * gamma * (spot * 0.0025) ** 2  # rupee acceleration on a 0.25% impulse move
    gt_ratio = gamma_dollar / max(0.25, abs(theta_hr))

    return {
        "iv_pct": round(sigma * 100.0, 2),
        "iv_solved": iv_solved,
        "delta": round(delta, 3),
        "gamma": round(gamma, 6),
        "theta_day": round(theta_day, 2),
        "theta_hr": round(theta_hr, 2),
        "vega_1pct": round(vega_1pct, 2),
        "gt_ratio": round(gt_ratio, 2),
    }


class IvRegimeTracker:
    """Rolling tracker for ATM Straddle & ATM IV to detect live IV_EXPANDING vs IV_CRUSH."""

    def __init__(self, maxlen: int = 180) -> None:
        self.samples: Dict[str, Deque[Tuple[float, float, float, float]]] = {}
        self.maxlen = maxlen

    def record(self, symbol: str, ts: float, spot: float, atm_straddle: float, atm_iv_pct: float) -> Dict[str, Any]:
        dq = self.samples.setdefault(symbol, deque(maxlen=self.maxlen))
        if atm_straddle > 0 and atm_iv_pct > 0:
            if not dq or (ts - dq[-1][0]) >= 5.0:
                dq.append((float(ts), float(spot), float(atm_straddle), float(atm_iv_pct)))
        if len(dq) < 3:
            return {
                "iv_state": "IV_WARMUP",
                "iv_chg_pct_pts": 0.0,
                "straddle_chg_pct": 0.0,
                "straddle_open": round(atm_straddle, 2),
                "samples": len(dq),
            }
        # Compare current reading against ~5-15 mins ago (or oldest sample available)
        ref = dq[0]
        for item in dq:
            if (ts - item[0]) <= 900.0:
                ref = item
                break
        iv_chg = round(atm_iv_pct - ref[3], 2)
        str_chg_pct = round(((atm_straddle - ref[2]) / max(1.0, ref[2])) * 100.0, 2)
        spot_mv_pct = abs((spot - ref[1]) / max(1.0, ref[1])) * 100.0

        if iv_chg <= -0.60 or (str_chg_pct <= -6.0 and spot_mv_pct < 0.35):
            state = "IV_CRUSH"
        elif iv_chg >= 0.45 or (str_chg_pct >= 5.0 and spot_mv_pct >= 0.10):
            state = "IV_EXPANDING"
        else:
            state = "IV_NEUTRAL"
        return {
            "iv_state": state,
            "iv_chg_pct_pts": iv_chg,
            "straddle_chg_pct": str_chg_pct,
            "straddle_open": round(dq[0][2], 2),
            "samples": len(dq),
        }


def detect_market_regime(
    symbol: str,
    spot_history: List[dict],
    implied_iv_pct: float = 14.0,
    vwap_now: float = 0.0,
) -> Dict[str, Any]:
    """Detect TREND_CLEAN, GAMMA_COIL, CHOP_RANGE, EXHAUSTION, or WARMUP from spot series."""
    hist = list(spot_history or [])
    if len(hist) < 8:
        return {
            "regime": "WARMUP",
            "efficiency_ratio": 0.0,
            "vwap_crosses": 0,
            "realized_vol_pct": 0.0,
            "rv_iv_ratio": 0.0,
            "coil_score": 0,
            "range_recent": 0.0,
            "trend_dir": "FLAT",
            "is_chop": False,
        }

    is_sx = "SENSEX" in symbol.upper()
    window = hist[-24:]
    spots = [float(x.get("spot") or 0.0) for x in window if float(x.get("spot") or 0.0) > 0]
    vwaps = [float(x.get("vwap") or vwap_now or 0.0) for x in window if float(x.get("spot") or 0.0) > 0]
    if len(spots) < 8:
        return {
            "regime": "WARMUP",
            "efficiency_ratio": 0.0,
            "vwap_crosses": 0,
            "realized_vol_pct": 0.0,
            "rv_iv_ratio": 0.0,
            "coil_score": 0,
            "range_recent": 0.0,
            "trend_dir": "FLAT",
            "is_chop": False,
        }

    # 1. Kaufman Efficiency Ratio (0 = pure sideways noise, 1 = pure directional trend)
    er_slice = spots[-12:]
    net_move = abs(er_slice[-1] - er_slice[0])
    path_len = sum(abs(er_slice[i] - er_slice[i - 1]) for i in range(1, len(er_slice)))
    er = round(net_move / path_len, 3) if path_len > 1e-6 else 0.0
    trend_dir = "BULL" if (er_slice[-1] - er_slice[0]) > (15.0 if is_sx else 5.0) else ("BEAR" if (er_slice[-1] - er_slice[0]) < -(15.0 if is_sx else 5.0) else "FLAT")

    # 2. VWAP Cross Count (ping-pong across VWAP screams choppy range!)
    cross_buf = 10.0 if is_sx else 3.0
    sides: List[int] = []
    for sp, vw in zip(spots, vwaps):
        if vw <= 0:
            continue
        if sp > vw + cross_buf:
            sides.append(1)
        elif sp < vw - cross_buf:
            sides.append(-1)
    vwap_crosses = sum(1 for i in range(1, len(sides)) if sides[i] != sides[i - 1])

    # 3. Annualized Realized Volatility (RV) vs Implied Volatility (IV) edge
    ts_list = [float(x.get("ts") or 0.0) for x in window if float(x.get("spot") or 0.0) > 0]
    span_sec = (ts_list[-1] - ts_list[0]) if (len(ts_list) >= 2 and ts_list[-1] > ts_list[0]) else (len(spots) * 20.0)
    # Use log returns across steps, scaled accurately to 252 trading days * 22500s/day
    rets = [math.log(spots[i] / spots[i - 1]) for i in range(1, len(spots)) if spots[i] > 0 and spots[i - 1] > 0]
    if len(rets) >= 4 and span_sec > 5.0:
        avg_dt = max(1.0, span_sec / len(rets))
        mu = sum(rets) / len(rets)
        var_r = sum((x - mu) ** 2 for x in rets) / max(1, len(rets) - 1)
        ann_factor = (252.0 * 6.25 * 3600.0) / avg_dt
        rv_pct = round(math.sqrt(max(0.0, var_r) * ann_factor) * 100.0, 2)
    else:
        rv_pct = 0.0
    iv_ref = max(5.0, float(implied_iv_pct or 14.0))
    rv_iv = round(rv_pct / iv_ref, 2) if rv_pct > 0 else 0.0

    # 4. Compression / Coil score (tight recent range relative to full session)
    rng_recent = max(spots[-10:]) - min(spots[-10:])
    all_spots = [float(x.get("spot") or 0.0) for x in hist[-120:] if float(x.get("spot") or 0.0) > 0]
    rng_sess = max(all_spots) - min(all_spots) if all_spots else rng_recent
    base_tight = 120.0 if is_sx else 38.0
    if rng_sess > base_tight:
        ratio_c = rng_recent / max(1.0, rng_sess)
        coil_score = int(max(0, min(100, round((1.0 - ratio_c) * 125.0))))
    else:
        coil_score = int(max(0, min(100, round((1.0 - rng_recent / max(1.0, base_tight * 1.4)) * 100.0))))

    # Classify clean Regime
    min_trend_rng = 85.0 if is_sx else 28.0
    vwap_dist = abs(spots[-1] - vwap_now) if vwap_now > 0 else 0.0
    away_from_vwap = vwap_dist >= (50.0 if is_sx else 15.0)
    if vwap_crosses >= 4 or (len(spots) >= 12 and path_len > 1e-6 and er < 0.25 and rng_recent < (160.0 if is_sx else 50.0) and not away_from_vwap):
        regime = "CHOP_RANGE"
        is_chop = True
    elif coil_score >= 65 and rng_recent <= (150.0 if is_sx else 45.0):
        regime = "GAMMA_COIL"
        is_chop = False
    elif (er >= 0.45 and rng_recent >= min_trend_rng and vwap_crosses <= 2) or (away_from_vwap and vwap_crosses <= 1):
        regime = "TREND_CLEAN"
        is_chop = False
    elif vwap_now > 0 and abs(spots[-1] - vwap_now) >= (spots[-1] * 0.0085):
        regime = "EXHAUSTION"
        is_chop = False
    else:
        regime = "MIXED_TRANSITION"
        is_chop = er < 0.30

    return {
        "regime": regime,
        "efficiency_ratio": er,
        "vwap_crosses": vwap_crosses,
        "realized_vol_pct": rv_pct,
        "rv_iv_ratio": rv_iv,
        "coil_score": coil_score,
        "range_recent": round(rng_recent, 1),
        "trend_dir": trend_dir,
        "is_chop": is_chop,
    }


def analyze_oi_structure(symbol: str, chain: Optional[dict], spot: float, vix_pct: float = 13.5) -> Dict[str, Any]:
    """Inspect live OI walls, PCR, net OI change & honest data quality (never fabricates OI-fuel)."""
    ch = chain or {}
    strikes = ch.get("strikes") or []
    if not strikes or spot <= 0:
        return {
            "oi_data_quality": "UNAVAILABLE",
            "call_wall": 0,
            "put_wall": 0,
            "pcr": 0.0,
            "oi_bias": "NEUTRAL",
            "ce_oi_chg_sum": 0,
            "pe_oi_chg_sum": 0,
            "wall_dist_up": 0.0,
            "wall_dist_dn": 0.0,
            "pin_risk": False,
        }
    cw = int(ch.get("maxCallOiStrike") or 0)
    pw = int(ch.get("maxPutOiStrike") or 0)
    pcr = float(ch.get("pcr") or 0.0)
    ce_chgs = [int(r.get("callOiChg") or 0) for r in strikes]
    pe_chgs = [int(r.get("putOiChg") or 0) for r in strikes]
    ce_sum = sum(ce_chgs)
    pe_sum = sum(pe_chgs)
    has_live_chg = any(x != 0 for x in ce_chgs) or any(x != 0 for x in pe_chgs)
    quality = "LIVE_CHG" if has_live_chg else "STATIC_OI"

    if has_live_chg and (pe_sum > ce_sum * 1.15 or ce_sum < -5000):
        oi_bias = "BULL"
    elif has_live_chg and (ce_sum > pe_sum * 1.15 or pe_sum < -5000):
        oi_bias = "BEAR"
    elif pcr >= 1.10:
        oi_bias = "BULL"
    elif 0 < pcr <= 0.85:
        oi_bias = "BEAR"
    else:
        oi_bias = "NEUTRAL"

    exp_1d = max(100.0 if "SENSEX" in symbol.upper() else 35.0, spot * (max(8.0, vix_pct) / 100.0) / math.sqrt(252.0))
    dist_up = round(cw - spot, 1) if cw > spot else 0.0
    dist_dn = round(spot - pw, 1) if (0 < pw < spot) else 0.0
    pin_band = exp_1d * 0.14
    pin_risk = bool(cw > 0 and pw > 0 and abs(cw - pw) <= (exp_1d * 0.55) and abs(spot - (cw + pw) / 2.0) <= pin_band)

    return {
        "oi_data_quality": quality,
        "call_wall": cw,
        "put_wall": pw,
        "pcr": round(pcr, 2),
        "oi_bias": oi_bias,
        "ce_oi_chg_sum": ce_sum,
        "pe_oi_chg_sum": pe_sum,
        "wall_dist_up": dist_up,
        "wall_dist_dn": dist_dn,
        "pin_risk": pin_risk,
    }


def summarize_recorded_ticks(chain_history_path: Path) -> Dict[str, Any]:
    """Summarize real recorded Kotak 1-minute option-chain snapshots for walk-forward tuning."""
    p = Path(chain_history_path)
    if not p.exists():
        return {"exists": False, "snapshots": 0, "days": [], "size_kb": 0.0}
    days = set()
    count = 0
    last_ts = ""
    try:
        with p.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                count += 1
                try:
                    obj = json.loads(line)
                    dt_s = str(obj.get("ts") or obj.get("date") or "")
                    if len(dt_s) >= 10:
                        days.add(dt_s[:10])
                    last_ts = dt_s
                except Exception:
                    continue
        return {
            "exists": True,
            "snapshots": count,
            "days": sorted(days),
            "last_ts": last_ts,
            "size_kb": round(p.stat().st_size / 1024.0, 1),
        }
    except Exception:
        return {"exists": False, "snapshots": 0, "days": [], "size_kb": 0.0}


def compute_quantum_v3_snapshot(
    symbol: str,
    chain: Optional[dict],
    spot_history: List[dict],
    vwap_now: float,
    vix_pct: float = 13.5,
    v2_score: int = 0,
    v2_direction: str = "BULL",
    z_score: float = 0.0,
    iv_tracker: Optional[IvRegimeTracker] = None,
    chain_history_path: Optional[Path] = None,
    now_dt: Optional[datetime] = None,
    mode: str = "ACTIVE",
) -> Dict[str, Any]:
    """Compute complete Level-3 Quantum snapshot (Greeks, IV Crush, Chop Regime, OI Quality, Q3 Score)."""
    sym = "SENSEX" if "SENSEX" in str(symbol).upper() else "NIFTY"
    ch = chain or {}
    spot = float(ch.get("spotLtp") or (spot_history[-1].get("spot") if spot_history else 0.0) or 0.0)
    step = 100 if sym == "SENSEX" else 50
    strikes = ch.get("strikes") or []
    t_years = estimate_time_to_expiry_years(str(ch.get("expiry") or ""), now_dt=now_dt)

    # 1. Live ATM Straddle & real BS Implied Volatility / Greeks
    atm_strike = int(round(spot / step) * step) if spot > 0 else 0
    atm_row = next((r for r in strikes if int(r.get("strike") or 0) == atm_strike), None) if atm_strike else None
    ce_ltp = float(atm_row.get("callLtp") or 0.0) if atm_row else 0.0
    pe_ltp = float(atm_row.get("putLtp") or 0.0) if atm_row else 0.0
    atm_straddle = round(ce_ltp + pe_ltp, 2) if (ce_ltp > 0 and pe_ltp > 0) else 0.0
    fb_iv = max(0.08, float(vix_pct or 13.5) / 100.0)

    ce_g = option_greeks(spot, atm_strike, t_years, ce_ltp, "CE", fallback_iv=fb_iv) if (spot > 0 and ce_ltp > 0) else {}
    pe_g = option_greeks(spot, atm_strike, t_years, pe_ltp, "PE", fallback_iv=fb_iv) if (spot > 0 and pe_ltp > 0) else {}
    atm_iv_vals = [float(g["iv_pct"]) for g in (ce_g, pe_g) if g.get("iv_solved")]
    atm_iv_pct = round(sum(atm_iv_vals) / len(atm_iv_vals), 2) if atm_iv_vals else round(vix_pct, 2)

    # 2. IV-Crush / IV-Expansion rolling tracker
    now_ts = (now_dt.timestamp() if now_dt else datetime.now(IST).timestamp())
    if iv_tracker is not None:
        iv_info = iv_tracker.record(sym, now_ts, spot, atm_straddle, atm_iv_pct)
    else:
        iv_info = {"iv_state": "IV_NEUTRAL", "iv_chg_pct_pts": 0.0, "straddle_chg_pct": 0.0, "straddle_open": atm_straddle, "samples": 1}

    # 3. Real Chop / Volatility Regime Detector
    reg = detect_market_regime(sym, spot_history, implied_iv_pct=atm_iv_pct, vwap_now=vwap_now)

    # 4. Honest OI Structure & Quality
    oi = analyze_oi_structure(sym, ch, spot, vix_pct=atm_iv_pct)

    # 5. Composite Level-3 Q3 Score (0..100) — actively penalizes CHOP_RANGE & IV_CRUSH!
    # Start from Level-2 momentum foundation (scaled 0..55), then add Level-3 structural edges!
    base_pts = round(max(0.0, min(100.0, float(v2_score))) * 0.55)
    regime_pts = {
        "TREND_CLEAN": 20,
        "GAMMA_COIL": 14,
        "MIXED_TRANSITION": 6,
        "EXHAUSTION": -8,
        "CHOP_RANGE": -20,
        "WARMUP": 0,
    }.get(reg["regime"], 0)
    rv_iv = float(reg["rv_iv_ratio"])
    rv_pts = 15 if rv_iv >= 1.15 else (8 if rv_iv >= 0.85 else (-6 if rv_iv > 0 else 0))
    iv_pts = 10 if iv_info["iv_state"] == "IV_EXPANDING" else (-18 if iv_info["iv_state"] == "IV_CRUSH" else 0)
    # OI alignment bonus (only when real live OI data aligns with direction)
    oi_align_pts = 8 if (oi["oi_bias"] == v2_direction and oi["oi_data_quality"] == "LIVE_CHG") else (4 if oi["oi_bias"] == v2_direction else 0)
    pin_pen = -12 if oi["pin_risk"] else 0
    # Greeks convexity check: favor high Gamma-to-Theta ratio
    pref_g = ce_g if v2_direction == "BULL" else pe_g
    gt_val = float(pref_g.get("gt_ratio") or 0.0)
    gt_pts = 6 if gt_val >= 1.25 else (3 if gt_val >= 0.70 else (-4 if gt_val > 0 else 0))

    raw_q3 = base_pts + regime_pts + rv_pts + iv_pts + oi_align_pts + pin_pen + gt_pts
    # Hard safety cap in confirmed Chop Range or IV Crush (solves Dec 24 Q=71..78 false entries!)
    if reg["regime"] == "CHOP_RANGE":
        raw_q3 = min(48, raw_q3)
    if iv_info["iv_state"] == "IV_CRUSH":
        raw_q3 = min(55, raw_q3)
    q3_score = int(max(0, min(100, raw_q3)))

    if reg["regime"] == "CHOP_RANGE":
        verdict = "WAIT_CHOP"
    elif iv_info["iv_state"] == "IV_CRUSH":
        verdict = "WAIT_IV_CRUSH"
    elif oi["pin_risk"]:
        verdict = "WAIT_OI_PIN"
    elif q3_score >= 78 and reg["regime"] in ("TREND_CLEAN", "GAMMA_COIL"):
        verdict = f"A+_GAMMA_{'CE' if v2_direction == 'BULL' else 'PE'}"
    elif q3_score >= 68:
        verdict = f"TREND_BUY_{'CE' if v2_direction == 'BULL' else 'PE'}"
    else:
        verdict = "NEUTRAL_HOLD"

    rec_info = summarize_recorded_ticks(chain_history_path) if chain_history_path is not None else {"exists": False, "snapshots": 0, "days": [], "size_kb": 0.0}

    return {
        "version": "L3.0",
        "mode": str(mode or "ACTIVE").upper(),
        "symbol": sym,
        "spot": round(spot, 2),
        "atm_strike": atm_strike,
        "atm_straddle": atm_straddle,
        "atm_iv_pct": atm_iv_pct,
        "t_days_equiv": round(t_years * 252.0, 2),
        "iv_regime": iv_info,
        "regime": reg,
        "oi": oi,
        "greeks": {
            "CE": ce_g,
            "PE": pe_g,
            "active_side": "CE" if v2_direction == "BULL" else "PE",
        },
        "v2_score": int(v2_score),
        "v2_direction": v2_direction,
        "q3_score": q3_score,
        "q3_verdict": verdict,
        "score_delta": q3_score - int(v2_score),
        "would_block_l2_chop": bool(v2_score >= 70 and q3_score < 60),
        "tick_store": rec_info,
    }
