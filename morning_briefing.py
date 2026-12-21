"""Morning Pre-Market Briefing, Support/Resistance, EOD Max Range & Double Top/Bottom Analyzer.

Provides clean deterministic technical levels (Floor Pivots, Camarilla H3/H4/L3/L4,
14-Day ATR, Option-Implied Expected Move, Near-ATM OI Walls, Max Pain) plus
Double Top ("M") and Double Bottom ("W") swing pattern detection on 15m & Daily bars.
No live broker order placement — 100% analytical/paper-safe.
"""

from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

IST_TZ = timezone(timedelta(hours=5, minutes=30))

INDEX_SPEC = {
    "NIFTY": {"yahoo": "^NSEI", "step": 50, "near_band": 600, "round_to": 5},
    "SENSEX": {"yahoo": "^BSESN", "step": 100, "near_band": 1500, "round_to": 10},
}


def ist_now() -> datetime:
    """Return current time in Asia/Kolkata regardless of container OS timezone."""
    return datetime.now(IST_TZ).replace(tzinfo=None)


def fetch_yahoo_ticker_quote(yahoo_symbol: str) -> Optional[Dict[str, Any]]:
    """Fetch latest price, prev close, change, and % change from Yahoo Finance."""
    ticker = urllib.request.quote(yahoo_symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=5d&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        return None
    meta = res[0].get("meta") or {}
    closes = [float(x) for x in (((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []) if x is not None]
    ltp = float(meta.get("regularMarketPrice") or (closes[-1] if closes else 0.0) or 0.0)
    prev_c = float(closes[-2]) if len(closes) >= 2 else float(meta.get("chartPreviousClose") or ltp or 0.0)
    if len(closes) >= 2 and abs(ltp - closes[-1]) < max(0.05, ltp * 0.0001):
        prev_c = float(closes[-2])
    elif closes:
        prev_c = float(closes[-1]) if abs(ltp - closes[-1]) >= max(0.05, ltp * 0.0001) else (float(closes[-2]) if len(closes) >= 2 else ltp)
    chg = round(ltp - prev_c, 2)
    pct = round((chg / prev_c) * 100.0, 2) if prev_c > 0 else 0.0
    return {"ltp": round(ltp, 2), "prev_close": round(prev_c, 2), "chg": chg, "pct": pct}


def fetch_live_market_ticker() -> Dict[str, Any]:
    """Fetch NIFTY 50, SENSEX, INDIA VIX, BANKNIFTY & RELIANCE snapshots for cross-index confirmation."""
    out: Dict[str, Any] = {
        "NIFTY": None,
        "SENSEX": None,
        "VIX": None,
        "BANKNIFTY": None,
        "RELIANCE": None,
        "vix_mood": "NORMAL (14-18)",
        "updated_at": ist_now().strftime("%H:%M:%S"),
    }
    sym_map = {
        "NIFTY": "^NSEI",
        "SENSEX": "^BSESN",
        "VIX": "^INDIAVIX",
        "BANKNIFTY": "^NSEBANK",
        "RELIANCE": "RELIANCE.NS",
    }
    for key, ysym in sym_map.items():
        try:
            q = fetch_yahoo_ticker_quote(ysym)
            if q and q["ltp"] > 0:
                out[key] = q
        except Exception:
            pass
    vix = out.get("VIX")
    if vix:
        vx = float(vix["ltp"])
        out["vix_mood"] = "CALM (<14)" if vx < 14.0 else ("HIGH RISK (>18)" if vx > 18.0 else "NORMAL (14-18)")
    return out


def compute_ema(values: List[float], period: int) -> float:
    """Compute final Exponential Moving Average value over a series."""
    if not values:
        return 0.0
    k = 2.0 / (period + 1)
    ema = float(values[0])
    for v in values[1:]:
        ema = float(v) * k + ema * (1.0 - k)
    return round(ema, 2)


def compute_rsi(closes: List[float], period: int = 14) -> float:
    """Compute Wilders RSI over close series."""
    if len(closes) < 3:
        return 50.0
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    window = diffs[-period:] if len(diffs) >= period else diffs
    gains = sum(d for d in window if d > 0) / max(1, len(window))
    losses = sum(-d for d in window if d < 0) / max(1, len(window))
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = gains / losses
    return round(100.0 - (100.0 / (1.0 + rs)), 1)


def _single_tf_bias(bars: List[Dict[str, Any]]) -> Dict[str, Any]:
    if len(bars) < 8:
        return {"bias": "NEUTRAL", "ema9": 0.0, "ema21": 0.0, "rsi": 50.0}
    closes = [float(b["close"]) for b in bars]
    ema9 = compute_ema(closes[-40:], 9)
    ema21 = compute_ema(closes[-50:], 21)
    rsi = compute_rsi(closes, 14)
    last_c = closes[-1]
    spread_pct = ((ema9 - ema21) / max(1.0, last_c)) * 100.0
    if last_c > ema9 > ema21 and spread_pct >= 0.03 and rsi >= 52.0:
        bias = "BULLISH"
    elif last_c < ema9 < ema21 and spread_pct <= -0.03 and rsi <= 48.0:
        bias = "BEARISH"
    else:
        bias = "SIDEWAYS"
    return {"bias": bias, "ema9": ema9, "ema21": ema21, "rsi": rsi}


def analyze_mtf_trend(
    symbol: str,
    bars_5m: List[Dict[str, Any]],
    bars_15m: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Compute Multi-Timeframe (5m + 15m) EMA/RSI alignment to block false breakouts."""
    sym = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
    tf5 = _single_tf_bias(bars_5m)
    tf15 = _single_tf_bias(bars_15m)
    b5, b15 = tf5["bias"], tf15["bias"]
    if b5 == "BULLISH" and b15 == "BULLISH":
        alignment = "STRONG_BULL"
    elif b5 == "BEARISH" and b15 == "BEARISH":
        alignment = "STRONG_BEAR"
    elif b5 == "SIDEWAYS" and b15 == "SIDEWAYS":
        alignment = "SIDEWAYS_RANGE"
    else:
        alignment = "MIXED_SIDEWAYS"
    return {
        "symbol": sym,
        "alignment": alignment,
        "tf5m": tf5,
        "tf15m": tf15,
        "updated_at": ist_now().strftime("%H:%M:%S"),
    }


def fetch_mtf_trend(symbol: str = "NIFTY") -> Dict[str, Any]:
    """Fetch 5m & 15m bars from Yahoo Finance and return MTF alignment."""
    sym = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
    b5 = fetch_yahoo_ohlc(sym, range_str="5d", interval="5m")
    b15 = fetch_yahoo_ohlc(sym, range_str="5d", interval="15m")
    return analyze_mtf_trend(sym, b5, b15)


def fetch_yahoo_ohlc(symbol: str, range_str: str = "1mo", interval: str = "1d") -> List[Dict[str, Any]]:
    """Fetch OHLC bars from Yahoo Finance chart API with zero third-party deps."""
    spec = INDEX_SPEC.get("SENSEX" if "SENSEX" in symbol.upper() else "NIFTY")
    ticker = urllib.request.quote(spec["yahoo"], safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range={range_str}&interval={interval}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        return []
    r0 = result[0]
    timestamps = r0.get("timestamp") or []
    quote = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []

    bars: List[Dict[str, Any]] = []
    for i, ts in enumerate(timestamps):
        try:
            o = opens[i]
            h = highs[i]
            l = lows[i]
            c = closes[i]
        except IndexError:
            continue
        if None in (o, h, l, c):
            continue
        vol = 0
        if i < len(volumes) and volumes[i] is not None:
            try:
                vol = int(volumes[i])
            except Exception:
                vol = 0
        dt = datetime.fromtimestamp(int(ts), IST_TZ).replace(tzinfo=None)
        bars.append(
            {
                "ts": int(ts),
                "date": dt.strftime("%Y-%m-%d"),
                "time": dt.strftime("%H:%M"),
                "label": dt.strftime("%d-%b %H:%M") if interval != "1d" else dt.strftime("%d-%b"),
                "open": round(float(o), 2),
                "high": round(float(h), 2),
                "low": round(float(l), 2),
                "close": round(float(c), 2),
                "volume": vol,
            }
        )
    return bars


def compute_atr(bars: List[Dict[str, Any]], period: int = 14) -> float:
    """Compute Average True Range over the given OHLC bars."""
    if len(bars) < 2:
        if len(bars) == 1:
            return round(max(1.0, float(bars[0]["high"]) - float(bars[0]["low"])), 2)
        return 0.0
    trs: List[float] = []
    for i in range(1, len(bars)):
        hi = float(bars[i]["high"])
        lo = float(bars[i]["low"])
        prev_c = float(bars[i - 1]["close"])
        tr = max(hi - lo, abs(hi - prev_c), abs(lo - prev_c))
        trs.append(tr)
    window = trs[-period:] if len(trs) >= period else trs
    return round(sum(window) / max(1, len(window)), 2)


def compute_pivots_and_camarilla(high: float, low: float, close: float) -> Dict[str, float]:
    """Compute Classic Floor Pivots and Camarilla Reversal Levels from prior session H/L/C."""
    rng = max(1.0, high - low)
    pp = (high + low + close) / 3.0
    return {
        "pp": round(pp, 1),
        "r1": round(2 * pp - low, 1),
        "s1": round(2 * pp - high, 1),
        "r2": round(pp + rng, 1),
        "s2": round(pp - rng, 1),
        "r3": round(high + 2 * (pp - low), 1),
        "s3": round(low - 2 * (high - pp), 1),
        "cam_h3": round(close + rng * 1.1 / 4.0, 1),
        "cam_h4": round(close + rng * 1.1 / 2.0, 1),
        "cam_l3": round(close - rng * 1.1 / 4.0, 1),
        "cam_l4": round(close - rng * 1.1 / 2.0, 1),
    }


def detect_double_patterns(
    bars: List[Dict[str, Any]],
    timeframe: str = "15m",
    pivot_window: int = 3,
    tol_pct: float = 0.40,
    min_depth_pct: float = 0.35,
) -> Dict[str, Any]:
    """Scan OHLC bars for Double Top ('M') and Double Bottom ('W') chart structures.

    Returns active/forming Double Top & Double Bottom descriptors plus latest Swing High/Low.
    """
    if len(bars) < (pivot_window * 2 + 5):
        hi = max((b["high"] for b in bars), default=0.0)
        lo = min((b["low"] for b in bars), default=0.0)
        return {
            "timeframe": timeframe,
            "double_top": None,
            "double_bottom": None,
            "swing_high": round(hi, 1),
            "swing_low": round(lo, 1),
            "summary": f"{timeframe}: Insufficient bars",
        }

    peaks: List[Tuple[int, float, str]] = []
    troughs: List[Tuple[int, float, str]] = []
    n = len(bars)

    for i in range(pivot_window, n - pivot_window):
        window_hi = max(float(bars[j]["high"]) for j in range(i - pivot_window, i + pivot_window + 1))
        window_lo = min(float(bars[j]["low"]) for j in range(i - pivot_window, i + pivot_window + 1))
        cur_hi = float(bars[i]["high"])
        cur_lo = float(bars[i]["low"])
        if cur_hi >= window_hi:
            # Avoid back-to-back duplicate equal peaks inside same plateau
            if not peaks or (i - peaks[-1][0]) >= max(2, pivot_window):
                peaks.append((i, cur_hi, bars[i].get("label", str(i))))
            elif cur_hi > peaks[-1][1]:
                peaks[-1] = (i, cur_hi, bars[i].get("label", str(i)))
        if cur_lo <= window_lo:
            if not troughs or (i - troughs[-1][0]) >= max(2, pivot_window):
                troughs.append((i, cur_lo, bars[i].get("label", str(i))))
            elif cur_lo < troughs[-1][1]:
                troughs[-1] = (i, cur_lo, bars[i].get("label", str(i)))

    latest_close = float(bars[-1]["close"])
    swing_high = round(peaks[-1][1] if peaks else max(float(b["high"]) for b in bars[-15:]), 1)
    swing_low = round(troughs[-1][1] if troughs else min(float(b["low"]) for b in bars[-15:]), 1)

    double_top = None
    # Check most recent peak pairs for Double Top ('M')
    for idx2 in range(len(peaks) - 1, 0, -1):
        i2, p2, lbl2 = peaks[idx2]
        if (n - 1 - i2) > 45:
            break
        for idx1 in range(idx2 - 1, -1, -1):
            i1, p1, lbl1 = peaks[idx1]
            span = i2 - i1
            if span < max(4, pivot_window + 1):
                continue
            if span > 70:
                break
            avg_top = (p1 + p2) / 2.0
            diff_pct = abs(p1 - p2) / max(1.0, avg_top) * 100.0
            if diff_pct > tol_pct:
                continue
            intervening_low = min(float(bars[k]["low"]) for k in range(i1, i2 + 1))
            depth_pct = (avg_top - intervening_low) / max(1.0, avg_top) * 100.0
            if depth_pct < min_depth_pct:
                continue
            # Invalidated if price has closed meaningfully above the double top
            if latest_close > max(p1, p2) * 1.0035:
                continue
            height = avg_top - intervening_low
            if latest_close < intervening_low:
                status = "BREAKDOWN"
            elif latest_close >= avg_top * (1.0 - 0.0055):
                status = "AT_TOP2_REJECT_ZONE"
            else:
                status = "FORMING_M_TOP"
            double_top = {
                "pattern": "DOUBLE_TOP",
                "timeframe": timeframe,
                "status": status,
                "top1": round(p1, 1),
                "top2": round(p2, 1),
                "zone": round(avg_top, 1),
                "neckline": round(intervening_low, 1),
                "target": round(intervening_low - height, 1),
                "labels": f"{lbl1} & {lbl2}",
            }
            break
        if double_top:
            break

    double_bottom = None
    # Check most recent trough pairs for Double Bottom ('W')
    for idx2 in range(len(troughs) - 1, 0, -1):
        i2, t2, lbl2 = troughs[idx2]
        if (n - 1 - i2) > 45:
            break
        for idx1 in range(idx2 - 1, -1, -1):
            i1, t1, lbl1 = troughs[idx1]
            span = i2 - i1
            if span < max(4, pivot_window + 1):
                continue
            if span > 70:
                break
            avg_bot = (t1 + t2) / 2.0
            diff_pct = abs(t1 - t2) / max(1.0, avg_bot) * 100.0
            if diff_pct > tol_pct:
                continue
            intervening_hi = max(float(bars[k]["high"]) for k in range(i1, i2 + 1))
            depth_pct = (intervening_hi - avg_bot) / max(1.0, avg_bot) * 100.0
            if depth_pct < min_depth_pct:
                continue
            if latest_close < min(t1, t2) * 0.9965:
                continue
            height = intervening_hi - avg_bot
            if latest_close > intervening_hi:
                status = "BREAKOUT"
            elif latest_close <= avg_bot * (1.0 + 0.0055):
                status = "AT_BOTTOM2_BOUNCE_ZONE"
            else:
                status = "FORMING_W_BOTTOM"
            double_bottom = {
                "pattern": "DOUBLE_BOTTOM",
                "timeframe": timeframe,
                "status": status,
                "bottom1": round(t1, 1),
                "bottom2": round(t2, 1),
                "zone": round(avg_bot, 1),
                "neckline": round(intervening_hi, 1),
                "target": round(intervening_hi + height, 1),
                "labels": f"{lbl1} & {lbl2}",
            }
            break
        if double_bottom:
            break

    parts: List[str] = []
    if double_top:
        parts.append(
            f"Double Top (M) @ {double_top['zone']} [Neckline {double_top['neckline']} | {double_top['status']}]"
        )
    if double_bottom:
        parts.append(
            f"Double Bottom (W) @ {double_bottom['zone']} [Neckline {double_bottom['neckline']} | {double_bottom['status']}]"
        )
    if not parts:
        parts.append(f"No strict M/W yet (Swing High {swing_high} | Swing Low {swing_low})")

    return {
        "timeframe": timeframe,
        "double_top": double_top,
        "double_bottom": double_bottom,
        "swing_high": swing_high,
        "swing_low": swing_low,
        "summary": " | ".join(parts),
    }


def _extract_near_oi_levels(chain: Optional[dict], symbol: str, spot: float) -> Dict[str, Any]:
    if not chain or not chain.get("strikes") or spot <= 0:
        return {
            "near_support": None,
            "near_resistance": None,
            "major_put_wall": chain.get("maxPutOiStrike") if chain else None,
            "major_call_wall": chain.get("maxCallOiStrike") if chain else None,
            "max_pain": chain.get("maxPain") if chain else None,
            "pcr": chain.get("pcr") if chain else None,
            "atm_straddle": None,
            "expiry": chain.get("expiry") if chain else None,
        }

    spec = INDEX_SPEC[symbol]
    step = spec["step"]
    band = spec["near_band"]
    strikes = chain["strikes"]
    atm_row = min(strikes, key=lambda s: abs(float(s.get("strike", 0)) - spot))
    atm_straddle = round(float(atm_row.get("callLtp") or 0.0) + float(atm_row.get("putLtp") or 0.0), 1)
    if atm_straddle <= 0:
        atm_straddle = None

    sup_cands = [s for s in strikes if (spot - band) <= float(s["strike"]) <= (spot + step * 0.5)]
    res_cands = [s for s in strikes if (spot - step * 0.5) <= float(s["strike"]) <= (spot + band)]
    near_sup = max(sup_cands, key=lambda s: int(s.get("putOi") or 0))["strike"] if sup_cands else chain.get("maxPutOiStrike")
    near_res = max(res_cands, key=lambda s: int(s.get("callOi") or 0))["strike"] if res_cands else chain.get("maxCallOiStrike")

    return {
        "near_support": int(near_sup) if near_sup else None,
        "near_resistance": int(near_res) if near_res else None,
        "major_put_wall": chain.get("maxPutOiStrike"),
        "major_call_wall": chain.get("maxCallOiStrike"),
        "max_pain": chain.get("maxPain"),
        "pcr": chain.get("pcr"),
        "atm_straddle": atm_straddle,
        "expiry": chain.get("expiry"),
    }


def _round_level(val: float, step_round: int) -> int:
    return int(round(val / step_round) * step_round)


def build_symbol_briefing(
    symbol: str,
    daily_bars: Optional[List[Dict[str, Any]]] = None,
    intraday_bars: Optional[List[Dict[str, Any]]] = None,
    chain: Optional[dict] = None,
) -> Dict[str, Any]:
    """Build complete morning S/R, EOD max boundary, Double Top/Bottom & playbook for one index."""
    sym = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
    spec = INDEX_SPEC[sym]

    if daily_bars is None:
        try:
            daily_bars = fetch_yahoo_ohlc(sym, range_str="1mo", interval="1d")
        except Exception:
            daily_bars = []
    if intraday_bars is None:
        try:
            intraday_bars = fetch_yahoo_ohlc(sym, range_str="5d", interval="15m")
        except Exception:
            intraday_bars = []

    if not daily_bars and chain and float(chain.get("spotLtp") or 0) > 0:
        sp0 = float(chain["spotLtp"])
        band = sp0 * 0.008
        daily_bars = [
            {
                "ts": int(ist_now().timestamp()),
                "date": ist_now().strftime("%Y-%m-%d"),
                "time": "15:30",
                "label": "ChainFallback",
                "open": round(sp0, 2),
                "high": round(sp0 + band, 2),
                "low": round(sp0 - band, 2),
                "close": round(sp0, 2),
            }
        ]
    if not daily_bars:
        raise ValueError(f"No daily OHLC bars available for {sym}")

    # Pick latest completed session bar (or today's closed bar after 15:30 / weekend)
    ref_bar = daily_bars[-1]
    now = ist_now()
    today_str = now.strftime("%Y-%m-%d")
    if ref_bar["date"] == today_str and now.strftime("%H:%M") < "15:30" and len(daily_bars) >= 2:
        ref_bar = daily_bars[-2]

    prev_h = float(ref_bar["high"])
    prev_l = float(ref_bar["low"])
    prev_c = float(ref_bar["close"])
    spot = float((chain or {}).get("spotLtp") or prev_c)
    atr_14 = compute_atr(daily_bars, period=14)
    pivots = compute_pivots_and_camarilla(prev_h, prev_l, prev_c)
    oi = _extract_near_oi_levels(chain, sym, spot)

    # Expected daily move: blend 14-day ATR and near-term ATM Straddle if available
    exp_move = atr_14 * 0.90 if atr_14 > 0 else max(prev_h - prev_l, spot * 0.008)
    if oi["atm_straddle"] and oi["atm_straddle"] > 0:
        straddle_move = oi["atm_straddle"] * 0.85
        exp_move = max(exp_move * 0.75, min(exp_move * 1.20, straddle_move))
    exp_move = round(exp_move, 1)

    # Minor Support (S1 - first bounce down zone) & Minor Resistance (R1 - first hurdle up)
    r = spec["round_to"]
    s1_cands = [v for v in (pivots["s1"], pivots["cam_l3"], oi["near_support"]) if v and v < spot]
    s1_level = _round_level(max(s1_cands) if s1_cands else (spot - exp_move * 0.55), r)
    s1_low = _round_level(min([v for v in (pivots["s1"], pivots["cam_l3"], s1_level - spec["step"] * 0.5) if v]), r)
    if s1_low >= s1_level:
        s1_low = s1_level - spec["step"]

    r1_cands = [v for v in (pivots["r1"], pivots["cam_h3"], oi["near_resistance"]) if v and v > spot]
    r1_level = _round_level(min(r1_cands) if r1_cands else (spot + exp_move * 0.55), r)
    r1_high = _round_level(max([v for v in (pivots["r1"], pivots["cam_h3"], r1_level + spec["step"] * 0.5) if v]), r)
    if r1_high <= r1_level:
        r1_high = r1_level + spec["step"]

    # EOD Max Boundary / Reversal Zones ("இங்க தொட்டா Return ஆகுறதுக்கு வாய்ப்பு அதிகம்")
    eod_high_anchor = max(pivots["r2"], round(spot + exp_move * 0.92, 1))
    if pivots["cam_h4"] > spot:
        eod_high_anchor = round((eod_high_anchor + max(pivots["cam_h4"], spot + exp_move * 0.85)) / 2.0, 1)
    eod_max_high_low = _round_level(min(eod_high_anchor, spot + exp_move * 0.90), r)
    eod_max_high_top = _round_level(max(eod_high_anchor, spot + exp_move * 1.15), r)
    if eod_max_high_top <= eod_max_high_low:
        eod_max_high_top = eod_max_high_low + spec["step"]

    eod_low_anchor = min(pivots["s2"], round(spot - exp_move * 0.92, 1))
    if pivots["cam_l4"] < spot:
        eod_low_anchor = round((eod_low_anchor + min(pivots["cam_l4"], spot - exp_move * 0.85)) / 2.0, 1)
    eod_max_low_top = _round_level(max(eod_low_anchor, spot - exp_move * 0.90), r)
    eod_max_low_bot = _round_level(min(eod_low_anchor, spot - exp_move * 1.15), r)
    if eod_max_low_bot >= eod_max_low_top:
        eod_max_low_bot = eod_max_low_top - spec["step"]

    # Double Top ('M') & Double Bottom ('W') across 15m & Daily charts
    pat_15m = detect_double_patterns(intraday_bars or [], timeframe="15m", pivot_window=3, tol_pct=0.40, min_depth_pct=0.35)
    pat_1d = detect_double_patterns(daily_bars, timeframe="Daily", pivot_window=2, tol_pct=0.75, min_depth_pct=0.85)

    # Active primary pattern summary & Easy 3-step morning method
    active_patterns: List[Dict[str, Any]] = []
    for p in (pat_15m["double_top"], pat_15m["double_bottom"], pat_1d["double_top"], pat_1d["double_bottom"]):
        if p:
            active_patterns.append(p)

    # Trend bias from Prev Close relative to PP & PCR
    if oi["pcr"] and oi["pcr"] >= 1.10 and spot >= pivots["pp"]:
        bias = "BULLISH_TO_RANGE (Buy on Dip near S1)"
    elif oi["pcr"] and 0 < oi["pcr"] <= 0.85 and spot <= pivots["pp"]:
        bias = "BEARISH_TO_RANGE (Sell on Rise near R1)"
    else:
        bias = "TWO_WAY_RANGE (Play Bounce @ S1 / Reject @ R1)"

    easy_method = [
        f"1) கீழே வந்தால் (Bounce Plan): {s1_low}–{s1_level} (S1) தொட்டவுடன் Green Candle வந்தால் Bull Put / CE Buy -> Target {r1_level}.",
        f"2) மேலே போனால் (Resistance Plan): {r1_level}–{r1_high} (R1) முதல் தடை; இதையும் உடைத்தால் தான் EOD Max {eod_max_high_low} நோக்கி போகும்.",
        f"3) EOD Reversal Rule (Return Zone): இன்று அதிகபட்சம் மேலே {eod_max_high_low}–{eod_max_high_top} அல்லது கீழே {eod_max_low_bot}–{eod_max_low_top} தொட்டால் Return ஆக 70%+ வாய்ப்பு (Profit Book / Opposite Entry)!",
    ]
    if pat_15m["double_top"] and pat_15m["double_top"]["status"] in ("AT_TOP2_REJECT_ZONE", "BREAKDOWN"):
        dt = pat_15m["double_top"]
        easy_method.append(
            f"4) M-Pattern Alert (Double Top @ {dt['zone']} | {dt['status']}): இங்கே Rejection வந்தால் Call Sell / PE Buy -> Neckline {dt['neckline']}."
        )
    if pat_15m["double_bottom"]:
        db = pat_15m["double_bottom"]
        easy_method.append(
            f"5) W-Pattern (Double Bottom @ {db['zone']} | {db['status']}): {db['neckline']} மேலே தாண்டினால் Up Move Target {db['target']}!"
        )
    elif pat_15m["double_top"] and pat_15m["double_top"]["status"] == "FORMING_M_TOP":
        dt = pat_15m["double_top"]
        easy_method.append(
            f"4) M-Pattern Forming (Double Top @ {dt['zone']}): {dt['neckline']} கீழே உடைத்தால் Down Move Target {dt['target']}!"
        )
    if not pat_15m["double_top"] and not pat_15m["double_bottom"]:
        easy_method.append(
            f"4) M/W Pattern Watch: 15m Swing High {pat_15m['swing_high']} (2nd touch reject = M-Top) | Swing Low {pat_15m['swing_low']} (2nd touch bounce = W-Bottom)."
        )

    return {
        "symbol": sym,
        "generated_at": now.strftime("%Y-%m-%d %H:%M IST"),
        "ref_session_date": ref_bar["date"],
        "spot": round(spot, 1),
        "prev_high": round(prev_h, 1),
        "prev_low": round(prev_l, 1),
        "prev_close": round(prev_c, 1),
        "atr_14": atr_14,
        "expected_daily_move": exp_move,
        "bias": bias,
        "pivots": pivots,
        "oi": oi,
        "levels": {
            "minor_support_low": s1_low,
            "minor_support": s1_level,
            "minor_resistance": r1_level,
            "minor_resistance_high": r1_high,
            "eod_max_high_low": eod_max_high_low,
            "eod_max_high_top": eod_max_high_top,
            "eod_max_low_bot": eod_max_low_bot,
            "eod_max_low_top": eod_max_low_top,
            "max_pain": oi["max_pain"],
        },
        "patterns": {
            "15m": pat_15m,
            "daily": pat_1d,
            "active": active_patterns,
        },
        "easy_method": easy_method,
    }


def format_morning_telegram(brief: Dict[str, Any]) -> str:
    """Format a crisp, mobile-ready Tamil + numbers Morning Briefing for Telegram."""
    sym = brief["symbol"]
    lv = brief["levels"]
    oi = brief["oi"]
    p15 = brief["patterns"]["15m"]
    p1d = brief["patterns"]["daily"]

    lines = [
        f"☀️ GOOD MORNING! {sym} MARKET PREP ({brief['generated_at']})",
        f"📍 Last Close: {brief['prev_close']} (H {brief['prev_high']} / L {brief['prev_low']}) | ATR: {brief['atr_14']} pts",
        f"🧭 Bias: {brief['bias']}",
        "",
        f"🟢 Minor Support (தொட்டுட்டு மேல போகும் இடம்): {lv['minor_support_low']} – {lv['minor_support']}",
        f"🔴 Minor Resistance (சின்ன தடை): {lv['minor_resistance']} – {lv['minor_resistance_high']}",
        f"⛔ EOD MAX HIGH (அதிகபட்ச உச்சம் - Return Down Zone): {lv['eod_max_high_low']} – {lv['eod_max_high_top']}",
        f"🛡️ EOD MAX LOW (அதிகபட்ச கீழ் எல்லை - Bounce Up Zone): {lv['eod_max_low_bot']} – {lv['eod_max_low_top']}",
    ]
    if oi.get("max_pain"):
        lines.append(
            f"📊 OI Levels: Put Wall {oi.get('near_support')} | MaxPain {oi.get('max_pain')} | Call Wall {oi.get('near_resistance')} | PCR {oi.get('pcr')}"
        )
    lines.extend(
        [
            "",
            "📐 Double Top (M) & Double Bottom (W) Check:",
            f"• 15m Chart: {p15['summary']}",
            f"• Daily Chart: {p1d['summary']}",
            "",
            "🎯 இன்றைய ஈஸி மெத்தட் (Morning Playbook):",
            *brief["easy_method"],
        ]
    )
    return "\n".join(lines)


def generate_live_briefing(
    symbol: str = "NIFTY",
    chain: Optional[dict] = None,
    consumer_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Fetch Yahoo OHLC (+ optional Kotak Option Chain) and generate full briefing."""
    sym = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
    ck = (consumer_key or os.getenv("KOTAK_CONSUMER_KEY", "")).strip()
    if chain is None and ck and "your_" not in ck:
        try:
            from kotak_footprint_live import fetch_option_chain_oi

            chain = fetch_option_chain_oi(ck, sym)
        except Exception:
            chain = None
    return build_symbol_briefing(sym, chain=chain)


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent / ".env")
    for s in ("NIFTY", "SENSEX"):
        b = generate_live_briefing(s)
        print(format_morning_telegram(b))
        print("=" * 60)
