"""Pure-Python NIFTY Supply/Demand Zone & Cumulative Volume Delta (CVD) PNG Chart Generator.

Zero third-party graphics dependencies (uses only stdlib zlib + struct) so it deploys
cleanly on both Windows and Railway containers without Pillow/matplotlib overhead.
100% Analytical / Learning & Paper-Only — never places real orders.
"""

from __future__ import annotations

import json
import struct
import urllib.request
import zlib
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from morning_briefing import fetch_yahoo_ohlc, ist_now

# Compact 5x7 uppercase + symbols bitmap font (each row is a 5-bit integer)
_FONT_5X7: Dict[str, Tuple[int, ...]] = {
    " ": (0, 0, 0, 0, 0, 0, 0),
    "A": (0b01110, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001),
    "B": (0b11110, 0b10001, 0b10001, 0b11110, 0b10001, 0b10001, 0b11110),
    "C": (0b01110, 0b10001, 0b10000, 0b10000, 0b10000, 0b10001, 0b01110),
    "D": (0b11100, 0b10010, 0b10001, 0b10001, 0b10001, 0b10010, 0b11100),
    "E": (0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b11111),
    "F": (0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b10000),
    "G": (0b01110, 0b10001, 0b10000, 0b10111, 0b10001, 0b10001, 0b01110),
    "H": (0b10001, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001),
    "I": (0b01110, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110),
    "J": (0b00111, 0b00010, 0b00010, 0b00010, 0b10010, 0b10010, 0b01100),
    "K": (0b10001, 0b10010, 0b10100, 0b11000, 0b10100, 0b10010, 0b10001),
    "L": (0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b11111),
    "M": (0b10001, 0b11011, 0b10101, 0b10101, 0b10001, 0b10001, 0b10001),
    "N": (0b10001, 0b11001, 0b10101, 0b10011, 0b10001, 0b10001, 0b10001),
    "O": (0b01110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110),
    "P": (0b11110, 0b10001, 0b10001, 0b11110, 0b10000, 0b10000, 0b10000),
    "Q": (0b01110, 0b10001, 0b10001, 0b10001, 0b10101, 0b10010, 0b01101),
    "R": (0b11110, 0b10001, 0b10001, 0b11110, 0b10100, 0b10010, 0b10001),
    "S": (0b01111, 0b10000, 0b10000, 0b01110, 0b00001, 0b00001, 0b11110),
    "T": (0b11111, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100),
    "U": (0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110),
    "V": (0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01010, 0b00100),
    "W": (0b10001, 0b10001, 0b10001, 0b10101, 0b10101, 0b11011, 0b10001),
    "X": (0b10001, 0b10001, 0b01010, 0b00100, 0b01010, 0b10001, 0b10001),
    "Y": (0b10001, 0b10001, 0b01010, 0b00100, 0b00100, 0b00100, 0b00100),
    "Z": (0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b10000, 0b11111),
    "0": (0b01110, 0b10001, 0b10011, 0b10101, 0b11001, 0b10001, 0b01110),
    "1": (0b00100, 0b01100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110),
    "2": (0b01110, 0b10001, 0b00001, 0b00110, 0b01000, 0b10000, 0b11111),
    "3": (0b11110, 0b00001, 0b00001, 0b01110, 0b00001, 0b00001, 0b11110),
    "4": (0b00010, 0b00110, 0b01010, 0b10010, 0b11111, 0b00010, 0b00010),
    "5": (0b11111, 0b10000, 0b11110, 0b00001, 0b00001, 0b10001, 0b01110),
    "6": (0b01110, 0b10000, 0b11110, 0b10001, 0b10001, 0b10001, 0b01110),
    "7": (0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b01000, 0b01000),
    "8": (0b01110, 0b10001, 0b10001, 0b01110, 0b10001, 0b10001, 0b01110),
    "9": (0b01110, 0b10001, 0b10001, 0b01111, 0b00001, 0b00001, 0b01110),
    "+": (0b00000, 0b00100, 0b00100, 0b11111, 0b00100, 0b00100, 0b00000),
    "-": (0b00000, 0b00000, 0b00000, 0b11111, 0b00000, 0b00000, 0b00000),
    ":": (0b00000, 0b00100, 0b00100, 0b00000, 0b00100, 0b00100, 0b00000),
    ".": (0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b01100, 0b01100),
    ",": (0b00000, 0b00000, 0b00000, 0b00000, 0b00100, 0b00100, 0b01000),
    "/": (0b00001, 0b00010, 0b00010, 0b00100, 0b01000, 0b01000, 0b10000),
    "%": (0b11001, 0b11010, 0b00010, 0b00100, 0b01000, 0b01011, 0b10011),
    "(": (0b00010, 0b00100, 0b01000, 0b01000, 0b01000, 0b00100, 0b00010),
    ")": (0b01000, 0b00100, 0b00010, 0b00010, 0b00010, 0b00100, 0b01000),
    "|": (0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100),
    "=": (0b00000, 0b00000, 0b11111, 0b00000, 0b11111, 0b00000, 0b00000),
    "_": (0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b11111),
    ">": (0b10000, 0b01000, 0b00100, 0b00010, 0b00100, 0b01000, 0b10000),
    "<": (0b00001, 0b00010, 0b00100, 0b01000, 0b00100, 0b00010, 0b00001),
    "[": (0b01110, 0b01000, 0b01000, 0b01000, 0b01000, 0b01000, 0b01110),
    "]": (0b01110, 0b00010, 0b00010, 0b00010, 0b00010, 0b00010, 0b01110),
}


class _RGBCanvas:
    """Fast pure-Python RGB framebuffer that encodes straight to PNG via zlib."""

    def __init__(self, width: int, height: int, bg: Tuple[int, int, int] = (11, 16, 27)) -> None:
        self.w = int(width)
        self.h = int(height)
        self.stride = self.w * 3
        self.buf = bytearray(bytes(bg) * (self.w * self.h))

    def fill_rect(self, x1: int, y1: int, x2: int, y2: int, color: Tuple[int, int, int], alpha: float = 1.0) -> None:
        ax1 = max(0, min(x1, x2))
        ax2 = min(self.w - 1, max(x1, x2))
        ay1 = max(0, min(y1, y2))
        ay2 = min(self.h - 1, max(y1, y2))
        if ax1 > ax2 or ay1 > ay2:
            return
        r, g, b = color
        if alpha >= 0.999:
            row_bytes = bytes((r, g, b)) * (ax2 - ax1 + 1)
            row_len = len(row_bytes)
            for y in range(ay1, ay2 + 1):
                start = y * self.stride + ax1 * 3
                self.buf[start : start + row_len] = row_bytes
            return
        inv = 1.0 - alpha
        buf = self.buf
        for y in range(ay1, ay2 + 1):
            base = y * self.stride + ax1 * 3
            for _ in range(ax1, ax2 + 1):
                buf[base] = int(buf[base] * inv + r * alpha)
                buf[base + 1] = int(buf[base + 1] * inv + g * alpha)
                buf[base + 2] = int(buf[base + 2] * inv + b * alpha)
                base += 3

    def draw_rect_border(self, x1: int, y1: int, x2: int, y2: int, color: Tuple[int, int, int], thickness: int = 1) -> None:
        self.fill_rect(x1, y1, x2, y1 + thickness - 1, color)
        self.fill_rect(x1, y2 - thickness + 1, x2, y2, color)
        self.fill_rect(x1, y1, x1 + thickness - 1, y2, color)
        self.fill_rect(x2 - thickness + 1, y1, x2, y2, color)

    def draw_dashed_hline(self, x1: int, x2: int, y: int, color: Tuple[int, int, int], dash: int = 6, gap: int = 4) -> None:
        if not (0 <= y < self.h):
            return
        x = max(0, x1)
        lim = min(self.w - 1, x2)
        while x <= lim:
            end = min(lim, x + dash - 1)
            self.fill_rect(x, y, end, y, color)
            x += dash + gap

    def draw_line(self, x0: int, y0: int, x1: int, y1: int, color: Tuple[int, int, int], thickness: int = 1) -> None:
        dx = abs(x1 - x0)
        dy = abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx - dy
        x, y = x0, y0
        half = max(0, (thickness - 1) // 2)
        r, g, b = color
        w, h, stride, buf = self.w, self.h, self.stride, self.buf
        while True:
            if half == 0:
                if 0 <= x < w and 0 <= y < h:
                    idx = y * stride + x * 3
                    buf[idx] = r
                    buf[idx + 1] = g
                    buf[idx + 2] = b
            else:
                self.fill_rect(x - half, y - half, x + half, y + half, color)
            if x == x1 and y == y1:
                break
            e2 = 2 * err
            if e2 > -dy:
                err -= dy
                x += sx
            if e2 < dx:
                err += dx
                y += sy

    def draw_text(self, x: int, y: int, text: str, color: Tuple[int, int, int], scale: int = 2) -> None:
        cx = int(x)
        cy = int(y)
        step_x = 6 * scale
        for ch in str(text).upper():
            glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
            for row_idx, bits in enumerate(glyph):
                if bits == 0:
                    continue
                for col_idx in range(5):
                    if (bits >> (4 - col_idx)) & 1:
                        px = cx + col_idx * scale
                        py = cy + row_idx * scale
                        self.fill_rect(px, py, px + scale - 1, py + scale - 1, color)
            cx += step_x

    def to_png_bytes(self) -> bytes:
        raw = bytearray()
        stride = self.stride
        buf = self.buf
        for y in range(self.h):
            raw.append(0)  # Filter type 0 (None)
            row_start = y * stride
            raw.extend(buf[row_start : row_start + stride])
        compressed = zlib.compress(bytes(raw), level=6)

        def chunk(tag: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(tag + data) & 0xFFFFFFFF
            return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

        ihdr = struct.pack("!IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", compressed)
            + chunk(b"IEND", b"")
        )


def fetch_niftybees_5m_bars(range_str: str = "5d") -> List[Dict[str, Any]]:
    """Fetch real NSE 5m NIFTYBEES ETF volume bars from Yahoo Finance for honest Volume Delta proxy."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/NIFTYBEES.NS?range={range_str}&interval=5m"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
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
    out: List[Dict[str, Any]] = []
    for i, ts in enumerate(timestamps):
        try:
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
        except IndexError:
            continue
        if None in (o, h, l, c):
            continue
        v = int(volumes[i] or 0) if i < len(volumes) and volumes[i] is not None else 0
        out.append(
            {
                "ts": int(ts),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": v,
            }
        )
    return out


def _compute_supply_demand_zones(
    session_bars: List[Dict[str, Any]],
    spot: float,
    chain: Optional[dict] = None,
    briefing: Optional[dict] = None,
) -> Dict[str, Any]:
    """Identify Strongest Supply Zone (Upper Resistance/Rejection) and Strongest Demand Zone (Lower Support/Absorption)."""
    highs = [float(b["high"]) for b in session_bars]
    lows = [float(b["low"]) for b in session_bars]
    day_high = max(highs) if highs else spot + 60.0
    day_low = min(lows) if lows else spot - 60.0

    # Score candidate bearish order-blocks / swing rejection highs for Supply Zone
    best_sup_score = -1.0
    sup_low, sup_high = round(day_high - 25.0, 1), round(day_high + 15.0, 1)
    for i, b in enumerate(session_bars):
        o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        rng = max(1.0, h - l)
        upper_wick = h - max(o, c)
        bear_body = max(0.0, o - c)
        next_drop = max(0.0, c - float(session_bars[i + 1]["close"])) if i + 1 < len(session_bars) else 0.0
        vol_boost = 1.0 + min(1.5, float(b.get("bar_vol") or 0) / 80000.0)
        score = (upper_wick * 1.3 + bear_body + next_drop * 1.4) * vol_boost
        if h >= spot - 15.0 and score > best_sup_score:
            best_sup_score = score
            zone_bot = max(min(o, c), h - max(18.0, rng * 0.65))
            sup_low = round(min(zone_bot, h - 18.0), 1)
            sup_high = round(h + 8.0, 1)

    # Score candidate bullish order-blocks / swing rejection lows for Demand Zone
    best_dem_score = -1.0
    dem_low, dem_high = round(day_low - 15.0, 1), round(day_low + 25.0, 1)
    for i, b in enumerate(session_bars):
        o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        rng = max(1.0, h - l)
        lower_wick = min(o, c) - l
        bull_body = max(0.0, c - o)
        next_push = max(0.0, float(session_bars[i + 1]["close"]) - c) if i + 1 < len(session_bars) else 0.0
        vol_boost = 1.0 + min(1.5, float(b.get("bar_vol") or 0) / 80000.0)
        score = (lower_wick * 1.3 + bull_body + next_push * 1.4) * vol_boost
        if l <= spot + 15.0 and score > best_dem_score:
            best_dem_score = score
            zone_top = min(max(o, c), l + max(18.0, rng * 0.65))
            dem_low = round(l - 8.0, 1)
            dem_high = round(max(zone_top, l + 18.0), 1)

    # Blend OI Wall & Briefing S/R confluence when tight to intraday structure
    call_wall = (chain or {}).get("maxCallOiStrike")
    put_wall = (chain or {}).get("maxPutOiStrike")
    if call_wall and float(call_wall) >= spot - 20.0 and abs(float(call_wall) - sup_high) <= 140.0:
        sup_low = round(min(sup_low, float(call_wall) - 18.0), 1)
        sup_high = round(max(sup_high, float(call_wall) + 12.0), 1)
    if put_wall and float(put_wall) <= spot + 20.0 and abs(float(put_wall) - dem_low) <= 140.0:
        dem_low = round(min(dem_low, float(put_wall) - 12.0), 1)
        dem_high = round(max(dem_high, float(put_wall) + 18.0), 1)

    if briefing and briefing.get("levels"):
        lv = briefing["levels"]
        r1 = float(lv.get("minor_resistance") or 0.0)
        s1 = float(lv.get("minor_support") or 0.0)
        if r1 > spot and sup_high < spot:
            sup_low, sup_high = round(r1 - 15.0, 1), round(float(lv.get("minor_resistance_high") or (r1 + 25.0)), 1)
        if 0 < s1 < spot and dem_low > spot:
            dem_low, dem_high = round(float(lv.get("minor_support_low") or (s1 - 25.0)), 1), round(s1 + 15.0, 1)

    # Ensure clean separation Supply > Demand
    if sup_low <= dem_high:
        mid = round((sup_low + dem_high) / 2.0, 1)
        sup_low = max(mid + 12.0, round(day_high - 28.0, 1))
        sup_high = max(sup_low + 20.0, round(day_high + 10.0, 1))
        dem_high = min(mid - 12.0, round(day_low + 28.0, 1))
        dem_low = min(dem_high - 20.0, round(day_low - 10.0, 1))

    return {
        "supply_low": int(round(sup_low)),
        "supply_high": int(round(sup_high)),
        "demand_low": int(round(dem_low)),
        "demand_high": int(round(dem_high)),
        "call_wall": int(call_wall) if call_wall else None,
        "put_wall": int(put_wall) if put_wall else None,
    }


def compute_nifty_cvd_snapshot(
    bars_5m: Optional[List[Dict[str, Any]]] = None,
    vol_bars_5m: Optional[List[Dict[str, Any]]] = None,
    chain: Optional[dict] = None,
    briefing: Optional[dict] = None,
    live_fut_cvd: Optional[float] = None,
) -> Dict[str, Any]:
    """Build NIFTY 5m session bars, Supply/Demand zones, and Cumulative Volume Delta (CVD) metrics."""
    if bars_5m is None:
        bars_5m = fetch_yahoo_ohlc("NIFTY", range_str="5d", interval="5m")
    if not bars_5m:
        raise ValueError("No NIFTY 5m bars available for chart generation")

    if vol_bars_5m is None:
        try:
            vol_bars_5m = fetch_niftybees_5m_bars("5d")
        except Exception:
            vol_bars_5m = []

    vol_by_ts: Dict[int, Dict[str, Any]] = {int(b["ts"]): b for b in (vol_bars_5m or [])}

    # Select today's trading session bars if >=3 bars exist, otherwise latest full trading day
    now = ist_now()
    today_str = now.strftime("%Y-%m-%d")
    today_bars = [b for b in bars_5m if b.get("date") == today_str]
    if len(today_bars) >= 3:
        session_bars_raw = today_bars[-75:]
    else:
        last_date = bars_5m[-1].get("date")
        session_bars_raw = [b for b in bars_5m if b.get("date") == last_date][-75:]

    session_bars: List[Dict[str, Any]] = []
    cvd_running = 0.0
    matched_vol_count = 0
    price_vol_sum = 0.0
    vol_sum = 0.0

    for idx, b in enumerate(session_bars_raw):
        o = float(b["open"])
        h = float(b["high"])
        l = float(b["low"])
        c = float(b["close"])
        ts = int(b.get("ts") or 0)
        bar_vol = float(b.get("volume") or 0.0)
        vb = vol_by_ts.get(ts)

        # Match NIFTYBEES real NSE volume by exact timestamp and use Close-Location-Value pressure
        if bar_vol <= 0 and vb and float(vb.get("volume") or 0) > 0:
            bar_vol = float(vb["volume"])
            vb_rng = max(0.01, float(vb["high"]) - float(vb["low"]))
            clv = ((float(vb["close"]) - float(vb["low"])) - (float(vb["high"]) - float(vb["close"]))) / vb_rng
            matched_vol_count += 1
        elif bar_vol > 0:
            rng = max(0.05, h - l)
            clv = ((c - l) - (h - c)) / rng
            matched_vol_count += 1
        else:
            # Price-range flow fallback when no external volume bar matched
            rng = max(0.5, h - l)
            clv = ((c - l) - (h - c)) / rng
            bar_vol = max(50.0, rng * 45.0)

        bar_delta = round(bar_vol * clv)
        cvd_running = round(cvd_running + bar_delta)
        price_vol_sum += c * max(1.0, bar_vol)
        vol_sum += max(1.0, bar_vol)
        vwap = round(price_vol_sum / max(1.0, vol_sum), 2)

        row = dict(b)
        row["bar_vol"] = int(round(bar_vol))
        row["delta"] = int(bar_delta)
        row["cvd"] = int(cvd_running)
        row["vwap"] = vwap
        session_bars.append(row)

    spot = float((chain or {}).get("spotLtp") or session_bars[-1]["close"])
    cvd_source = "NSE NIFTYBEES 5M VOL PROXY"
    cvd_current = int(session_bars[-1]["cvd"])
    if live_fut_cvd is not None and abs(float(live_fut_cvd)) > 0:
        cvd_source = "KOTAK FUTURES LIVE WS"
        # Shift final readout accurately with live Futures tick CVD if active
        cvd_current = int(round(float(live_fut_cvd)))
    elif matched_vol_count == 0:
        cvd_source = "INTRADAY PRICE-RANGE DELTA"

    # Recent momentum across last 6 bars vs start
    recent_delta_sum = sum(int(x["delta"]) for x in session_bars[-6:])
    if cvd_current > 0 and recent_delta_sum >= 0:
        cvd_bias = "BULLISH BUY FLOW"
    elif cvd_current < 0 and recent_delta_sum <= 0:
        cvd_bias = "BEARISH SELL FLOW"
    elif cvd_current >= 0 and recent_delta_sum < 0:
        cvd_bias = "POSITIVE CVD · COOLING"
    elif cvd_current < 0 and recent_delta_sum > 0:
        cvd_bias = "NEGATIVE CVD · BOUNCE"
    else:
        cvd_bias = "NEUTRAL FLOW"

    zones = _compute_supply_demand_zones(session_bars, spot, chain=chain, briefing=briefing)
    session_date = str(session_bars[-1].get("date") or today_str)
    last_bar_time = str(session_bars[-1].get("time") or now.strftime("%H:%M"))

    return {
        "symbol": "NIFTY",
        "generated_at": now.strftime("%Y-%m-%d %H:%M IST"),
        "session_date": session_date,
        "last_bar_time": last_bar_time,
        "spot": round(spot, 1),
        "day_high": round(max(float(x["high"]) for x in session_bars), 1),
        "day_low": round(min(float(x["low"]) for x in session_bars), 1),
        "vwap": round(float(session_bars[-1]["vwap"]), 1),
        "pcr": (chain or {}).get("pcr"),
        "cvd_value": cvd_current,
        "recent_delta_30m": int(recent_delta_sum),
        "cvd_bias": cvd_bias,
        "cvd_source": cvd_source,
        "zones": zones,
        "bars": session_bars,
    }


def _fmt_compact(val: float) -> str:
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    av = abs(float(val))
    if av >= 1_000_000:
        return f"{sign}{av / 1_000_000:.2f}M"
    if av >= 1_000:
        return f"{sign}{av / 1_000:.1f}K"
    return f"{sign}{int(round(av))}"


def render_nifty_cvd_png(snapshot: Dict[str, Any]) -> bytes:
    """Render a crisp 1000x640 Dark-Mode NIFTY Candlestick + Supply/Demand + CVD PNG chart."""
    W, H = 1000, 640
    cv = _RGBCanvas(W, H, bg=(10, 15, 26))

    # Palette
    C_PANEL = (17, 24, 39)
    C_BORDER = (45, 58, 82)
    C_GRID = (28, 37, 56)
    C_TEXT = (241, 245, 249)
    C_MUTED = (148, 163, 184)
    C_GREEN = (34, 197, 94)
    C_RED = (239, 68, 68)
    C_AMBER = (245, 158, 11)
    C_CYAN = (56, 189, 248)
    C_WHITE = (255, 255, 255)

    bars: List[Dict[str, Any]] = snapshot["bars"]
    zones = snapshot["zones"]
    sup_l, sup_h = float(zones["supply_low"]), float(zones["supply_high"])
    dem_l, dem_h = float(zones["demand_low"]), float(zones["demand_high"])
    spot = float(snapshot["spot"])
    cvd_val = int(snapshot["cvd_value"])

    # Header bar
    cv.fill_rect(12, 10, W - 12, 82, C_PANEL)
    cv.draw_rect_border(12, 10, W - 12, 82, C_BORDER, 1)
    cv.draw_text(24, 18, f"NIFTY 50  5M CHART + CVD  ({snapshot['session_date']} {snapshot['last_bar_time']} IST)", C_TEXT, scale=2)
    cv.draw_text(24, 37, f"SRC: {snapshot['cvd_source']} | VWAP: {snapshot['vwap']}", C_MUTED, scale=1)

    # 4 KPI Cards inside Header bottom strip
    cvd_col = C_GREEN if cvd_val >= 0 else C_RED
    cards = [
        (24, f"SPOT: {spot:,.1f}", C_CYAN),
        (215, f"SUPPLY: {int(sup_l)}-{int(sup_h)}", C_RED),
        (485, f"DEMAND: {int(dem_l)}-{int(dem_h)}", C_GREEN),
        (755, f"CVD: {_fmt_compact(cvd_val)}", cvd_col),
    ]
    for cx, label, col in cards:
        cv.draw_text(cx, 56, label, col, scale=2)

    # Upper Price Pane
    px1, py1, px2, py2 = 20, 94, 885, 412
    cv.fill_rect(px1, py1, px2, py2, (13, 19, 33))
    cv.draw_rect_border(px1, py1, px2, py2, C_BORDER, 1)

    all_prices = [float(b["high"]) for b in bars] + [float(b["low"]) for b in bars] + [sup_h, dem_l, spot]
    p_max = max(all_prices) + 18.0
    p_min = min(all_prices) - 18.0
    p_span = max(25.0, p_max - p_min)

    def py(price: float) -> int:
        ratio = (price - p_min) / p_span
        return int(round(py2 - 14 - ratio * (py2 - py1 - 28)))

    # Horizontal grid + Right Y-axis ticks
    for step_i in range(5):
        frac = step_i / 4.0
        pv = p_min + frac * p_span
        gy = py(pv)
        cv.draw_dashed_hline(px1 + 1, px2 - 1, gy, C_GRID, dash=4, gap=6)
        cv.draw_text(px2 + 8, gy - 5, f"{pv:,.0f}", C_MUTED, scale=2)

    # Supply Zone shaded band
    sy_top = max(py1 + 2, min(py2 - 6, py(sup_h)))
    sy_bot = max(sy_top + 6, min(py2 - 2, py(sup_l)))
    cv.fill_rect(px1 + 2, sy_top, px2 - 2, sy_bot, C_RED, alpha=0.20)
    cv.draw_dashed_hline(px1 + 2, px2 - 2, sy_top, C_RED, dash=8, gap=4)
    cv.draw_dashed_hline(px1 + 2, px2 - 2, sy_bot, C_RED, dash=8, gap=4)
    sup_lbl = f"STRONGEST SUPPLY {int(sup_l)}-{int(sup_h)}"
    cv.fill_rect(px1 + 8, sy_top + 2, px1 + 14 + len(sup_lbl) * 6, sy_top + 13, (65, 18, 24), alpha=0.88)
    cv.draw_text(px1 + 11, sy_top + 4, sup_lbl, (254, 202, 202), scale=1)

    # Demand Zone shaded band
    dy_top = max(py1 + 2, min(py2 - 6, py(dem_h)))
    dy_bot = max(dy_top + 6, min(py2 - 2, py(dem_l)))
    cv.fill_rect(px1 + 2, dy_top, px2 - 2, dy_bot, C_GREEN, alpha=0.20)
    cv.draw_dashed_hline(px1 + 2, px2 - 2, dy_top, C_GREEN, dash=8, gap=4)
    cv.draw_dashed_hline(px1 + 2, px2 - 2, dy_bot, C_GREEN, dash=8, gap=4)
    dem_lbl = f"STRONGEST DEMAND {int(dem_l)}-{int(dem_h)}"
    cv.fill_rect(px1 + 8, dy_bot - 13, px1 + 14 + len(dem_lbl) * 6, dy_bot - 2, (12, 54, 34), alpha=0.88)
    cv.draw_text(px1 + 11, dy_bot - 11, dem_lbl, (187, 247, 208), scale=1)

    # Plot candlesticks + VWAP line
    n = len(bars)
    plot_w = px2 - px1 - 24
    slot_w = plot_w / max(1, n)
    candle_w = max(3, min(10, int(slot_w * 0.62)))
    prev_vwap_pt: Optional[Tuple[int, int]] = None
    xs: List[int] = []

    for i, b in enumerate(bars):
        cx = int(round(px1 + 12 + (i + 0.5) * slot_w))
        xs.append(cx)
        o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        col = C_GREEN if c >= o else C_RED
        y_hi, y_lo = py(h), py(l)
        y_o, y_c = py(o), py(c)
        cv.draw_line(cx, y_hi, cx, y_lo, col, thickness=1)
        top_b = min(y_o, y_c)
        bot_b = max(top_b + 2, max(y_o, y_c))
        half_w = candle_w // 2
        cv.fill_rect(cx - half_w, top_b, cx + half_w, bot_b, col)

        vw_pt = (cx, py(float(b["vwap"])))
        if prev_vwap_pt is not None:
            cv.draw_line(prev_vwap_pt[0], prev_vwap_pt[1], vw_pt[0], vw_pt[1], C_AMBER, thickness=2)
        prev_vwap_pt = vw_pt

    # Spot reference tag
    spot_y = max(py1 + 8, min(py2 - 12, py(spot)))
    cv.draw_dashed_hline(px1 + 2, px2 - 2, spot_y, C_CYAN, dash=3, gap=4)
    cv.fill_rect(px2 + 4, spot_y - 9, W - 8, spot_y + 9, (14, 116, 144))
    cv.draw_text(px2 + 8, spot_y - 6, f"{spot:,.0f}", C_WHITE, scale=2)

    # Lower CVD Pane
    cx1, cy1, cx2, cy2 = 20, 426, 885, 600
    cv.fill_rect(cx1, cy1, cx2, cy2, (13, 19, 33))
    cv.draw_rect_border(cx1, cy1, cx2, cy2, C_BORDER, 1)
    cv.draw_text(cx1 + 10, cy1 + 6, f"CUMULATIVE VOLUME DELTA (CVD): {_fmt_compact(cvd_val)}  |  {snapshot['cvd_bias']}", C_TEXT, scale=1)

    cvd_vals = [float(b["cvd"]) for b in bars] + [0.0]
    deltas = [float(b["delta"]) for b in bars]
    c_max = max(cvd_vals)
    c_min = min(cvd_vals)
    c_pad = max(100.0, (c_max - c_min) * 0.14)
    c_max += c_pad
    c_min -= c_pad
    c_span = max(1.0, c_max - c_min)

    def cy_fn(v: float) -> int:
        ratio = (v - c_min) / c_span
        return int(round(cy2 - 14 - ratio * (cy2 - cy1 - 36)))

    y_zero = cy_fn(0.0)
    cv.draw_dashed_hline(cx1 + 2, cx2 - 2, y_zero, C_BORDER, dash=5, gap=4)
    cv.draw_text(cx2 + 8, y_zero - 5, "0", C_MUTED, scale=2)
    cv.draw_text(cx2 + 8, cy1 + 14, _fmt_compact(c_max), C_MUTED, scale=1)
    cv.draw_text(cx2 + 8, cy2 - 18, _fmt_compact(c_min), C_MUTED, scale=1)

    # Bar delta impulse overlay (scaled cleanly near zero line)
    max_abs_d = max([abs(d) for d in deltas] + [1.0])
    impulse_h = max(10, (cy2 - cy1 - 44) // 3)
    for i, d in enumerate(deltas):
        bx = xs[i]
        bh = int(round((abs(d) / max_abs_d) * impulse_h))
        bcol = (22, 101, 52) if d >= 0 else (127, 29, 29)
        hw = max(1, candle_w // 2)
        if d >= 0:
            cv.fill_rect(bx - hw, max(cy1 + 18, y_zero - bh), bx + hw, y_zero, bcol)
        else:
            cv.fill_rect(bx - hw, y_zero, bx + hw, min(cy2 - 6, y_zero + bh), bcol)

    # Thick CVD cumulative curve on top
    cvd_line_col = C_CYAN if cvd_val >= 0 else C_AMBER
    prev_cvd_pt: Optional[Tuple[int, int]] = None
    for i, b in enumerate(bars):
        pt = (xs[i], cy_fn(float(b["cvd"])))
        if prev_cvd_pt is not None:
            cv.draw_line(prev_cvd_pt[0], prev_cvd_pt[1], pt[0], pt[1], cvd_line_col, thickness=3)
        prev_cvd_pt = pt

    # Final CVD badge on Y-axis
    last_cvd_y = max(cy1 + 16, min(cy2 - 16, cy_fn(float(cvd_val))))
    badge_bg = (21, 128, 61) if cvd_val >= 0 else (185, 28, 28)
    cv.fill_rect(cx2 + 4, last_cvd_y - 9, W - 8, last_cvd_y + 9, badge_bg)
    cv.draw_text(cx2 + 8, last_cvd_y - 6, _fmt_compact(cvd_val), C_WHITE, scale=2)

    # X-axis timestamps & footer
    tick_step = max(1, n // 7)
    for idx in range(0, n, tick_step):
        tstr = str(bars[idx].get("time") or "")
        cv.draw_text(max(20, xs[idx] - 18), cy2 + 6, tstr, C_MUTED, scale=1)
    if n > 1:
        cv.draw_text(max(20, xs[-1] - 18), cy2 + 6, str(bars[-1].get("time") or ""), C_MUTED, scale=1)

    cv.draw_text(20, H - 16, "LEARNING MODE ONLY (NO AUTO-TRADE CHANGE) | RED=SUPPLY  GREEN=DEMAND  AMBER=VWAP  CYAN=CVD", C_MUTED, scale=1)
    return cv.to_png_bytes()


def format_cvd_telegram_caption(snap: Dict[str, Any]) -> str:
    """Format crisp Tamil + English Telegram caption accompanying the 30-min NIFTY chart."""
    z = snap["zones"]
    cvd_v = int(snap["cvd_value"])
    d30 = int(snap["recent_delta_30m"])
    pcr_txt = f" | PCR: {snap['pcr']}" if snap.get("pcr") else ""
    walls = []
    if z.get("put_wall"):
        walls.append(f"Put Wall {z['put_wall']}")
    if z.get("call_wall"):
        walls.append(f"Call Wall {z['call_wall']}")
    oi_line = f"\n🏦 OI Reference: {' | '.join(walls)}{pcr_txt}" if walls else ""
    return (
        f"📊 NIFTY SUPPLY / DEMAND + CVD ({snap['session_date']} {snap['last_bar_time']} IST)\n"
        f"📍 NIFTY Spot: {snap['spot']:,.1f} | VWAP: {snap['vwap']:,.1f}\n"
        f"🔴 Strongest Supply Zone: {z['supply_low']} – {z['supply_high']} (விற்பனை / தடை)\n"
        f"🟢 Strongest Demand Zone: {z['demand_low']} – {z['demand_high']} (வாங்கும் / ஆதரவு)\n"
        f"⚡ CVD Value: {cvd_v:+,} ({_fmt_compact(cvd_v)}) | Last 30m Delta: {d30:+,}\n"
        f"🧭 Flow Mood: {snap['cvd_bias']} [{snap['cvd_source']}]"
        f"{oi_line}\n"
        f"📝 Learning Observation Only (F1 Auto-Trade untouched)"
    )
