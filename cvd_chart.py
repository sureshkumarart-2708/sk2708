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


def fetch_etf_vol_5m_bars(ticker: str = "NIFTYBEES.NS", range_str: str = "5d") -> List[Dict[str, Any]]:
    """Fetch real NSE 5m ETF volume bars from Yahoo Finance for honest Volume Delta proxy."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(ticker, safe='')}?range={range_str}&interval=5m"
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


def fetch_niftybees_5m_bars(range_str: str = "5d") -> List[Dict[str, Any]]:
    """Fetch real NSE 5m NIFTYBEES ETF volume bars from Yahoo Finance for honest Volume Delta proxy."""
    return fetch_etf_vol_5m_bars("NIFTYBEES.NS", range_str=range_str)


def _compute_supply_demand_zones(
    session_bars: List[Dict[str, Any]],
    spot: float,
    chain: Optional[dict] = None,
    briefing: Optional[dict] = None,
    symbol: str = "NIFTY",
) -> Dict[str, Any]:
    """Identify Strongest Supply Zone (Upper Resistance/Rejection) and Strongest Demand Zone (Lower Support/Absorption)."""
    sc = 3.0 if "SENSEX" in symbol.upper() else 1.0
    highs = [float(b["high"]) for b in session_bars]
    lows = [float(b["low"]) for b in session_bars]
    day_high = max(highs) if highs else spot + 60.0 * sc
    day_low = min(lows) if lows else spot - 60.0 * sc
    vol_norm = 2000.0 if sc > 1.5 else 80000.0

    # Score candidate bearish order-blocks / swing rejection highs for Supply Zone
    best_sup_score = -1.0
    sup_low, sup_high = round(day_high - 25.0 * sc, 1), round(day_high + 15.0 * sc, 1)
    for i, b in enumerate(session_bars):
        o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        rng = max(1.0, h - l)
        upper_wick = h - max(o, c)
        bear_body = max(0.0, o - c)
        next_drop = max(0.0, c - float(session_bars[i + 1]["close"])) if i + 1 < len(session_bars) else 0.0
        vol_boost = 1.0 + min(1.5, float(b.get("bar_vol") or 0) / vol_norm)
        score = (upper_wick * 1.3 + bear_body + next_drop * 1.4) * vol_boost
        if h >= spot - 15.0 * sc and score > best_sup_score:
            best_sup_score = score
            zone_bot = max(min(o, c), h - max(18.0 * sc, rng * 0.65))
            sup_low = round(min(zone_bot, h - 18.0 * sc), 1)
            sup_high = round(h + 8.0 * sc, 1)

    # Score candidate bullish order-blocks / swing rejection lows for Demand Zone
    best_dem_score = -1.0
    dem_low, dem_high = round(day_low - 15.0 * sc, 1), round(day_low + 25.0 * sc, 1)
    for i, b in enumerate(session_bars):
        o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        rng = max(1.0, h - l)
        lower_wick = min(o, c) - l
        bull_body = max(0.0, c - o)
        next_push = max(0.0, float(session_bars[i + 1]["close"]) - c) if i + 1 < len(session_bars) else 0.0
        vol_boost = 1.0 + min(1.5, float(b.get("bar_vol") or 0) / vol_norm)
        score = (lower_wick * 1.3 + bull_body + next_push * 1.4) * vol_boost
        if l <= spot + 15.0 * sc and score > best_dem_score:
            best_dem_score = score
            zone_top = min(max(o, c), l + max(18.0 * sc, rng * 0.65))
            dem_low = round(l - 8.0 * sc, 1)
            dem_high = round(max(zone_top, l + 18.0 * sc), 1)

    # Blend OI Wall & Briefing S/R confluence when tight to intraday structure
    call_wall = (chain or {}).get("maxCallOiStrike")
    put_wall = (chain or {}).get("maxPutOiStrike")
    if call_wall and float(call_wall) >= spot - 20.0 * sc and abs(float(call_wall) - sup_high) <= 140.0 * sc:
        sup_low = round(min(sup_low, float(call_wall) - 18.0 * sc), 1)
        sup_high = round(max(sup_high, float(call_wall) + 12.0 * sc), 1)
    if put_wall and float(put_wall) <= spot + 20.0 * sc and abs(float(put_wall) - dem_low) <= 140.0 * sc:
        dem_low = round(min(dem_low, float(put_wall) - 12.0 * sc), 1)
        dem_high = round(max(dem_high, float(put_wall) + 18.0 * sc), 1)

    if briefing and briefing.get("levels"):
        lv = briefing["levels"]
        r1 = float(lv.get("minor_resistance") or 0.0)
        s1 = float(lv.get("minor_support") or 0.0)
        if r1 > spot and sup_high < spot:
            sup_low, sup_high = round(r1 - 15.0 * sc, 1), round(float(lv.get("minor_resistance_high") or (r1 + 25.0 * sc)), 1)
        if 0 < s1 < spot and dem_low > spot:
            dem_low, dem_high = round(float(lv.get("minor_support_low") or (s1 - 25.0 * sc)), 1), round(s1 + 15.0 * sc, 1)

    # Ensure clean separation Supply > Demand
    if sup_low <= dem_high:
        mid = round((sup_low + dem_high) / 2.0, 1)
        sup_low = max(mid + 12.0 * sc, round(day_high - 28.0 * sc, 1))
        sup_high = max(sup_low + 20.0 * sc, round(day_high + 10.0 * sc, 1))
        dem_high = min(mid - 12.0 * sc, round(day_low + 28.0 * sc, 1))
        dem_low = min(dem_high - 20.0 * sc, round(day_low - 10.0 * sc, 1))

    return {
        "supply_low": int(round(sup_low)),
        "supply_high": int(round(sup_high)),
        "demand_low": int(round(dem_low)),
        "demand_high": int(round(dem_high)),
        "call_wall": int(call_wall) if call_wall else None,
        "put_wall": int(put_wall) if put_wall else None,
    }


def _aggregate_to_15m_bars(bars_5m_enriched: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group enriched 5m session bars into crisp 15m IST candle buckets (09:15, 09:30, 09:45, ...)."""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []
    for b in bars_5m_enriched:
        t_str = str(b.get("time") or "09:15")
        try:
            hh, mm = (int(x) for x in t_str.split(":")[:2])
        except Exception:
            hh, mm = 9, 15
        b_mm = (mm // 15) * 15
        key = f"{hh:02d}:{b_mm:02d}"
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(b)

    out: List[Dict[str, Any]] = []
    cvd_run = 0.0
    for key in order:
        grp = buckets[key]
        o = float(grp[0]["open"])
        h = max(float(x["high"]) for x in grp)
        l = min(float(x["low"]) for x in grp)
        c = float(grp[-1]["close"])
        b_vol = sum(float(x.get("buy_vol") or 0.0) for x in grp)
        s_vol = sum(float(x.get("sell_vol") or 0.0) for x in grp)
        tot_vol = max(1.0, b_vol + s_vol)
        delta = round(b_vol - s_vol)
        cvd_run = round(cvd_run + delta)
        out.append({
            "ts": int(grp[-1].get("ts") or 0),
            "date": str(grp[-1].get("date") or ""),
            "time": key,
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "bar_vol": int(round(tot_vol)),
            "buy_vol": int(round(b_vol)),
            "sell_vol": int(round(s_vol)),
            "buy_pct": round((b_vol / tot_vol) * 100.0, 1),
            "sell_pct": round((s_vol / tot_vol) * 100.0, 1),
            "delta": int(delta),
            "cvd": int(cvd_run),
            "vwap": float(grp[-1]["vwap"]),
        })
    return out


def _evaluate_three_pillar_confluence(
    spot: float,
    vwap: float,
    zones: Dict[str, Any],
    sess_buy_pct: float,
    sess_sell_pct: float,
    last_bar: Dict[str, Any],
    cvd_current: int,
    chain: Optional[dict] = None,
    symbol: str = "NIFTY",
) -> Dict[str, Any]:
    """Combine 3 pillars: (1) 15m Flow/CVD, (2) VWAP side, (3) OI Walls + PCR/OI change."""
    is_sx = "SENSEX" in symbol.upper()
    vw_buf = 8.0 if is_sx else 2.0
    wall_near = 85.0 if is_sx else 25.0
    wall_past = 50.0 if is_sx else 15.0
    last_d = int(last_bar.get("delta") or 0)
    last_bp = float(last_bar.get("buy_pct") or 50.0)
    last_sp = float(last_bar.get("sell_pct") or 50.0)
    pcr = (chain or {}).get("pcr")
    pcr_val = float(pcr) if pcr is not None else 0.0
    call_wall = int((chain or {}).get("maxCallOiStrike") or zones.get("call_wall") or 0)
    put_wall = int((chain or {}).get("maxPutOiStrike") or zones.get("put_wall") or 0)
    strikes = (chain or {}).get("strikes") or []

    # Pillar 1: 15m Order Flow
    if (sess_buy_pct >= 54.0 and last_d >= 0) or (last_bp >= 58.0 and last_d > 0):
        flow_vote = "BULL"
    elif (sess_sell_pct >= 54.0 and last_d <= 0) or (last_sp >= 58.0 and last_d < 0):
        flow_vote = "BEAR"
    else:
        flow_vote = "MIXED"

    # Pillar 2: VWAP Position
    if spot > vwap + vw_buf:
        vwap_vote = "BULL"
    elif spot < vwap - vw_buf:
        vwap_vote = "BEAR"
    else:
        vwap_vote = "FLAT"

    # Pillar 3: OI Walls + PCR + Net OI Change
    ce_chg = sum(int(r.get("callOiChg") or 0) for r in strikes)
    pe_chg = sum(int(r.get("putOiChg") or 0) for r in strikes)
    cw_row = next((r for r in strikes if int(r.get("strike") or 0) == call_wall), {}) if call_wall else {}
    pw_row = next((r for r in strikes if int(r.get("strike") or 0) == put_wall), {}) if put_wall else {}
    cw_oi_chg = int(cw_row.get("callOiChg") or 0)
    pw_oi_chg = int(pw_row.get("putOiChg") or 0)
    ce_unwind = (cw_oi_chg < 0) or (ce_chg < -5000)
    pe_unwind = (pw_oi_chg < 0) or (pe_chg < -5000)
    at_call_wall = bool(call_wall > 0 and (call_wall - wall_near) <= spot <= (call_wall + wall_past) and not ce_unwind)
    at_put_wall = bool(put_wall > 0 and (put_wall - wall_past) <= spot <= (put_wall + wall_near) and not pe_unwind)

    has_oi = bool(call_wall or put_wall or pcr_val > 0 or strikes)
    if not has_oi:
        oi_vote = "NONE"
    elif at_call_wall:
        oi_vote = "WALL_CE"
    elif at_put_wall:
        oi_vote = "WALL_PE"
    elif (pcr_val >= 1.05) or (pe_chg > ce_chg + 10000) or ce_unwind:
        oi_vote = "BULL"
    elif (0 < pcr_val <= 0.90) or (ce_chg > pe_chg + 10000) or pe_unwind:
        oi_vote = "BEAR"
    else:
        oi_vote = "MIXED"

    bull_pts = (1 if flow_vote == "BULL" else 0) + (1 if vwap_vote == "BULL" else 0) + (1 if oi_vote == "BULL" else 0)
    bear_pts = (1 if flow_vote == "BEAR" else 0) + (1 if vwap_vote == "BEAR" else 0) + (1 if oi_vote == "BEAR" else 0)

    if bull_pts >= bear_pts:
        conf_dir = "CE" if bull_pts > bear_pts else "MIXED"
        conf_score = bull_pts
    else:
        conf_dir = "PE"
        conf_score = bear_pts

    return {
        "flow_vote": flow_vote,
        "vwap_vote": vwap_vote,
        "oi_vote": oi_vote,
        "bull_pts": bull_pts,
        "bear_pts": bear_pts,
        "conf_dir": conf_dir,
        "conf_score": conf_score,
        "call_wall": call_wall or None,
        "put_wall": put_wall or None,
        "at_call_wall": at_call_wall,
        "at_put_wall": at_put_wall,
        "ce_unwind": ce_unwind,
        "pe_unwind": pe_unwind,
        "pcr": pcr_val if pcr_val > 0 else None,
        "summary": f"OI:{oi_vote} | VWAP:{vwap_vote} | 15M:{flow_vote}",
    }


def _build_trade_opinion(
    spot: float,
    vwap: float,
    zones: Dict[str, Any],
    sess_buy_pct: float,
    sess_sell_pct: float,
    last_bar: Dict[str, Any],
    cvd_current: int,
    pcr: Optional[float] = None,
    confluence: Optional[Dict[str, Any]] = None,
    symbol: str = "NIFTY",
) -> Dict[str, str]:
    """Generate sharp 3-Pillar (OI Walls + VWAP + 15m Flow) decision in ASCII banner & neat Tamil action plan."""
    is_sx = "SENSEX" in symbol.upper()
    near_pad = 70.0 if is_sx else 22.0
    past_pad = 50.0 if is_sx else 15.0
    sup_l, sup_h = int(zones["supply_low"]), int(zones["supply_high"])
    dem_l, dem_h = int(zones["demand_low"]), int(zones["demand_high"])
    last_d = int(last_bar.get("delta") or 0)
    last_bp = float(last_bar.get("buy_pct") or 50.0)
    last_sp = float(last_bar.get("sell_pct") or 50.0)
    last_t = str(last_bar.get("time") or "--:--")

    near_supply = (sup_l - near_pad) <= spot <= (sup_h + past_pad)
    near_demand = (dem_l - past_pad) <= spot <= (dem_h + near_pad)
    pcr_note = f" | PCR {pcr}" if pcr else ""
    cf = confluence or {}
    oi_v = str(cf.get("oi_vote", "NONE"))
    vw_v = str(cf.get("vwap_vote", "FLAT"))
    fl_v = str(cf.get("flow_vote", "MIXED"))
    b_pts = int(cf.get("bull_pts", 0))
    r_pts = int(cf.get("bear_pts", 0))
    cw = cf.get("call_wall")
    pw = cf.get("put_wall")
    at_cw = bool(cf.get("at_call_wall"))
    at_pw = bool(cf.get("at_put_wall"))

    # 1. Zone & OI Wall Defense Warnings (HIGHEST SAFETY PRIORITY!)
    if at_cw and (b_pts >= 1 or last_d >= 0):
        return {
            "code": "OI_CALL_WALL_CAREFUL",
            "color": "AMBER",
            "banner": f"CE SKIP: CALL WALL {cw} | OI:{oi_v} VWAP:{vw_v} 15M:{fl_v}",
            "title": f"🛑 CE SKIP — Call Wall {cw:,} Sellers Defend",
            "action_plan": f"{cw:,} மேல Break + Unwinding ஆனா மட்டும் CE | Rejection வந்தா PE",
            "tamil": (
                f"Call Wall {cw} பக்கத்துல Call Writers strong-ஆ defend பண்றாங்க (Unwinding இல்ல)."
                f" புது CE-ல Careful! {cw} மேல break + Short Covering ஆனா மட்டும் CE.{pcr_note}"
            ),
        }
    if at_pw and (r_pts >= 1 or last_d <= 0):
        return {
            "code": "OI_PUT_WALL_CAREFUL",
            "color": "AMBER",
            "banner": f"PE SKIP: PUT WALL {pw} | OI:{oi_v} VWAP:{vw_v} 15M:{fl_v}",
            "title": f"🛑 PE SKIP — Put Wall {pw:,} Buyers Defend (Bounce Watch)",
            "action_plan": f"Bounce hold ஆனா CE | {pw:,} கீழ Break + Unwinding ஆனா மட்டும் PE",
            "tamil": (
                f"Put Wall {pw} பக்கத்துல Put Writers strong-ஆ defend பண்றாங்க (Unwinding இல்ல)."
                f" புது PE-ல Careful! {pw} கீழ break + Unwinding ஆனா மட்டும் PE.{pcr_note}"
            ),
        }
    if near_supply and last_d < 0:
        return {
            "code": "SUPPLY_SELLERS_CAREFUL",
            "color": "AMBER",
            "banner": f"CE SKIP: SELLERS AT SUPPLY {sup_l}-{sup_h} | {r_pts}/3 BEAR",
            "title": f"⚠️ CE SKIP — Supply ({sup_l:,}–{sup_h:,}) Sellers Entry",
            "action_plan": f"{sup_l:,} கீழ Reject உறுதி ஆனா PE | {sup_h:,} மேல Hold ஆனா CE",
            "tamil": (
                f"Supply ({sup_l}–{sup_h}) பக்கத்துல Sellers என்ட்ரி ஆயிட்டாங்க (Last 15m {last_t}: {_fmt_compact(last_d)} | Sell {last_sp:.0f}%)."
                f" புது CE-ல Careful! Rejection உறுதி ஆனா PE பார்க்கலாம்.{pcr_note}"
            ),
        }
    if near_demand and last_d > 0:
        return {
            "code": "DEMAND_BUYERS_CAREFUL",
            "color": "AMBER",
            "banner": f"BOUNCE WATCH: DEMAND {dem_l}-{dem_h} | PE SKIP | {b_pts}/3 BULL",
            "title": f"⚠️ PE SKIP — Demand ({dem_l:,}–{dem_h:,}) Bounce Watch",
            "action_plan": f"{dem_h:,} மேல Bounce Hold ஆனா CE | {dem_l:,} கீழ Break ஆனா PE",
            "tamil": (
                f"Demand ({dem_l}–{dem_h}) பக்கத்துல Buyers தடுக்குறாங்க (Last 15m {last_t}: {_fmt_compact(last_d)} | Buy {last_bp:.0f}%)."
                f" புது PE-ல Careful! Bounce உறுதி ஆனா CE பார்க்கலாம்.{pcr_note}"
            ),
        }

    # 2. Sharp 3/3 A+ Confluence Signals (OI Walls + VWAP + 15m Flow ALL AGREE!)
    if b_pts == 3:
        cw_txt = f" | CW {cw:,}" if cw else ""
        return {
            "code": "A+_CE_SETUP",
            "color": "GREEN",
            "banner": f"A+ CE BUY (3/3) | OI+VWAP+15M BULL | BUY {sess_buy_pct:.0f}%",
            "title": "🔥🟢 CE BUY (3/3 A+) — OI + VWAP + 15m BULL",
            "action_plan": f"Strong CE Setup | VWAP {vwap:,.0f} மேல hold | Supply {sup_l:,}–{sup_h:,}{cw_txt}-ல book",
            "tamil": (
                f"15m Buyers ({sess_buy_pct:.0f}%, Last {_fmt_compact(last_d)}) + VWAP மேல + OI Bullish மூணும் ஒண்ணா align ஆயிருக்கு!"
                f" Strong CE Side வாய்ப்பு! (Supply {sup_l}–{sup_h}{cw_txt} பக்கத்துல profit book).{pcr_note}"
            ),
        }
    if r_pts == 3:
        pw_txt = f" | PW {pw:,}" if pw else ""
        return {
            "code": "A+_PE_SETUP",
            "color": "RED",
            "banner": f"A+ PE BUY (3/3) | OI+VWAP+15M BEAR | SELL {sess_sell_pct:.0f}%",
            "title": "🔥🔴 PE BUY (3/3 A+) — OI + VWAP + 15m BEAR",
            "action_plan": f"Strong PE Setup | VWAP {vwap:,.0f} கீழ hold | Demand {dem_l:,}–{dem_h:,}{pw_txt}-ல book",
            "tamil": (
                f"15m Sellers ({sess_sell_pct:.0f}%, Last {_fmt_compact(last_d)}) + VWAP கீழ + OI Bearish மூணும் ஒண்ணா align ஆயிருக்கு!"
                f" Strong PE Side வாய்ப்பு! (Demand {dem_l}–{dem_h}{pw_txt} பக்கத்துல profit book).{pcr_note}"
            ),
        }

    # 3. Early Reversal Shift Alerts
    if cvd_current < 0 and last_bp >= 58.0 and last_d > 0:
        return {
            "code": "REVERSAL_BUYERS_ENTERING",
            "color": "AMBER",
            "banner": f"BOUNCE SHIFT: BUYERS IN ({last_bp:.0f}%) | PE SKIP | {b_pts}/3 BULL",
            "title": f"🔄 PE SKIP — Fresh Buyers Entry ({last_bp:.0f}%)",
            "action_plan": f"VWAP {vwap:,.0f} மேல cross + hold ஆனா CE | இல்லனா Wait",
            "tamil": (
                f"மொத்த Session Sell {sess_sell_pct:.0f}%, ஆனா Last 15m ({last_t})-ல Buyers {_fmt_compact(last_d)} ({last_bp:.0f}%) வந்துருக்காங்க!"
                f" புது PE-ல Careful; VWAP ({vwap:,.0f}) மேல & OI confirm ஆனா CE வாய்ப்பு.{pcr_note}"
            ),
        }
    if cvd_current > 0 and last_sp >= 58.0 and last_d < 0:
        return {
            "code": "REVERSAL_SELLERS_ENTERING",
            "color": "AMBER",
            "banner": f"REJECTION SHIFT: SELLERS IN ({last_sp:.0f}%) | CE SKIP | {r_pts}/3 BEAR",
            "title": f"🔄 CE SKIP — Fresh Sellers Entry ({last_sp:.0f}%)",
            "action_plan": f"VWAP {vwap:,.0f} கீழ cross + hold ஆனா PE | இல்லனா Wait",
            "tamil": (
                f"மொத்த Session Buy {sess_buy_pct:.0f}%, ஆனா Last 15m ({last_t})-ல Sellers {_fmt_compact(last_d)} ({last_sp:.0f}%) வந்துருக்காங்க!"
                f" புது CE-ல Careful; VWAP ({vwap:,.0f}) கீழ & OI confirm ஆனா PE வாய்ப்பு.{pcr_note}"
            ),
        }

    # 4. 2/3 Moderate Bias (explicitly name the missing pillar!)
    if b_pts == 2 and r_pts <= 1:
        miss = "OI" if oi_v != "BULL" else ("VWAP" if vw_v != "BULL" else "15M")
        return {
            "code": "CE_SIDE_BIAS",
            "color": "GREEN",
            "banner": f"CE BIAS (2/3) | WAIT {miss} | BUY {sess_buy_pct:.0f}%",
            "title": f"🟢 CE BIAS (2/3) — {miss} Confirm Pending",
            "action_plan": f"{sup_l:,}–{sup_h:,} நோக்கி CE (light) | {miss} align ஆனா full 3/3 CE!",
            "tamil": (
                f"2/3 Pillars BULLISH (OI:{oi_v} | VWAP:{vw_v} | 15M:{fl_v})."
                f" சின்ன size-ல CE வாய்ப்பு; {miss} align ஆனா 3/3 A+ ஆகும்! (Supply {sup_l}–{sup_h}).{pcr_note}"
            ),
        }
    if r_pts == 2 and b_pts <= 1:
        miss = "OI" if oi_v != "BEAR" else ("VWAP" if vw_v != "BEAR" else "15M")
        return {
            "code": "PE_SIDE_BIAS",
            "color": "RED",
            "banner": f"PE BIAS (2/3) | WAIT {miss} | SELL {sess_sell_pct:.0f}%",
            "title": f"🔴 PE BIAS (2/3) — {miss} Confirm Pending",
            "action_plan": f"{dem_l:,}–{dem_h:,} நோக்கி PE (light) | {miss} align ஆனா full 3/3 PE!",
            "tamil": (
                f"2/3 Pillars BEARISH (OI:{oi_v} | VWAP:{vw_v} | 15M:{fl_v})."
                f" சின்ன size-ல PE வாய்ப்பு; {miss} align ஆனா 3/3 A+ ஆகும்! (Demand {dem_l}–{dem_h}).{pcr_note}"
            ),
        }

    return {
        "code": "SIDEWAYS_WAIT",
        "color": "AMBER",
        "banner": f"WAIT ({max(b_pts, r_pts)}/3) | OI:{oi_v} VWAP:{vw_v} 15M:{fl_v}",
        "title": f"🟡 WAIT / MIXED ({max(b_pts, r_pts)}/3) — No Clean Trend",
        "action_plan": f"{sup_h:,} மேல Break = CE | {dem_l:,} கீழ Break = PE | நடுவுல Skip!",
        "tamil": (
            f"3 Pillars ஒண்ணா align ஆகல (OI:{oi_v} | VWAP:{vw_v} | 15M:{fl_v})."
            f" {sup_h} மேல break ஆனா CE | {dem_l} கீழ break ஆனா PE — அதுவரை Wait!{pcr_note}"
        ),
    }


def compute_nifty_cvd_snapshot(
    bars_5m: Optional[List[Dict[str, Any]]] = None,
    vol_bars_5m: Optional[List[Dict[str, Any]]] = None,
    chain: Optional[dict] = None,
    briefing: Optional[dict] = None,
    live_fut_cvd: Optional[float] = None,
    symbol: str = "NIFTY",
) -> Dict[str, Any]:
    """Build SENSEX or NIFTY 15m decision candles, Supply/Demand zones, Buyers% vs Sellers% & CVD opinion."""
    sym = "SENSEX" if "SENSEX" in str(symbol or "NIFTY").upper() else "NIFTY"
    etf_ticker = "HDFCSENSEX.NS" if sym == "SENSEX" else "NIFTYBEES.NS"
    etf_label = "HDFCSENSEX 15M VOL PROXY" if sym == "SENSEX" else "NIFTYBEES 15M VOL PROXY"
    if bars_5m is None:
        bars_5m = fetch_yahoo_ohlc(sym, range_str="5d", interval="5m")
    if not bars_5m:
        raise ValueError(f"No {sym} 5m bars available for chart generation")

    if vol_bars_5m is None:
        try:
            vol_bars_5m = fetch_etf_vol_5m_bars(etf_ticker, "5d") if sym == "SENSEX" else fetch_niftybees_5m_bars("5d")
        except Exception:
            vol_bars_5m = []

    vol_by_ts: Dict[int, Dict[str, Any]] = {int(b["ts"]): b for b in (vol_bars_5m or [])}

    # Select today's trading session bars if >=3 bars exist, otherwise latest full trading day (drop post-15:29 0-range auction ticks)
    now = ist_now()
    today_str = now.strftime("%Y-%m-%d")
    valid_bars = [b for b in bars_5m if str(b.get("time") or "") < "15:30"] or bars_5m
    today_bars = [b for b in valid_bars if b.get("date") == today_str]
    if len(today_bars) >= 3:
        session_bars_raw = today_bars[-75:]
    else:
        last_date = valid_bars[-1].get("date")
        session_bars_raw = [b for b in valid_bars if b.get("date") == last_date][-75:]

    bars_5m_enriched: List[Dict[str, Any]] = []
    cvd_running = 0.0
    matched_vol_count = 0
    price_vol_sum = 0.0
    vol_sum = 0.0

    for b in session_bars_raw:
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

        clv = max(-1.0, min(1.0, clv))
        buy_vol = bar_vol * (0.5 + 0.5 * clv)
        sell_vol = bar_vol * (0.5 - 0.5 * clv)
        bar_delta = round(buy_vol - sell_vol)
        cvd_running = round(cvd_running + bar_delta)
        price_vol_sum += c * max(1.0, bar_vol)
        vol_sum += max(1.0, bar_vol)
        vwap = round(price_vol_sum / max(1.0, vol_sum), 2)

        row = dict(b)
        row["bar_vol"] = int(round(bar_vol))
        row["buy_vol"] = buy_vol
        row["sell_vol"] = sell_vol
        row["delta"] = int(bar_delta)
        row["cvd"] = int(cvd_running)
        row["vwap"] = vwap
        bars_5m_enriched.append(row)

    # Aggregate into crisp 15-minute candles (<= 25 candles/day, phone-readable & aligned to 15m close alerts!)
    session_bars = _aggregate_to_15m_bars(bars_5m_enriched)
    # Normalize each 15m candle's delta AND session CVD to clean -200..+200 readable scores
    max_abs_d = max([abs(int(x["delta"])) for x in session_bars] + [1])
    for row in session_bars:
        d_val = int(row["delta"])
        if d_val == 0:
            sc = 0
        else:
            raw_sc = int(round((d_val / max_abs_d) * 200.0))
            sc = max(-200, min(200, raw_sc if raw_sc != 0 else (1 if d_val > 0 else -1)))
        row["delta_score"] = sc
        row["vol_strength"] = abs(sc)

    max_abs_cvd = max([abs(int(x["cvd"])) for x in session_bars] + [1])
    for row in session_bars:
        cv_val = int(row["cvd"])
        row["cvd_score"] = int(round((cv_val / max_abs_cvd) * 200.0)) if cv_val != 0 else 0

    tot_buy = sum(float(x["buy_vol"]) for x in session_bars)
    tot_sell = sum(float(x["sell_vol"]) for x in session_bars)
    tot_all = max(1.0, tot_buy + tot_sell)
    sess_buy_pct = round((tot_buy / tot_all) * 100.0, 1)
    sess_sell_pct = round((tot_sell / tot_all) * 100.0, 1)

    spot = float((chain or {}).get("spotLtp") or session_bars[-1]["close"])
    cvd_source = etf_label
    cvd_current = int(session_bars[-1]["cvd"])
    if live_fut_cvd is not None and abs(float(live_fut_cvd)) > 0:
        cvd_source = "KOTAK FUTURES LIVE WS"
        cvd_current = int(round(float(live_fut_cvd)))
    elif matched_vol_count == 0:
        cvd_source = f"{sym} 15M PRICE FLOW"

    # Last 30m (last 2 x 15m candles) + Last 15m candle
    recent_delta_sum = sum(int(x["delta"]) for x in session_bars[-2:])
    last_bar = session_bars[-1]
    last_15m_delta = int(last_bar["delta"])

    zones = _compute_supply_demand_zones(session_bars, spot, chain=chain, briefing=briefing, symbol=sym)
    confluence = _evaluate_three_pillar_confluence(
        spot=spot,
        vwap=float(last_bar["vwap"]),
        zones=zones,
        sess_buy_pct=sess_buy_pct,
        sess_sell_pct=sess_sell_pct,
        last_bar=last_bar,
        cvd_current=cvd_current,
        chain=chain,
        symbol=sym,
    )
    opinion = _build_trade_opinion(
        spot=spot,
        vwap=float(last_bar["vwap"]),
        zones=zones,
        sess_buy_pct=sess_buy_pct,
        sess_sell_pct=sess_sell_pct,
        last_bar=last_bar,
        cvd_current=cvd_current,
        pcr=(chain or {}).get("pcr"),
        confluence=confluence,
        symbol=sym,
    )

    if opinion["code"] in ("A+_CE_SETUP", "CE_SIDE_BIAS"):
        cvd_bias = "BULLISH BUY FLOW"
    elif opinion["code"] in ("A+_PE_SETUP", "PE_SIDE_BIAS"):
        cvd_bias = "BEARISH SELL FLOW"
    elif "BUYERS" in opinion["code"] or opinion["code"] == "OI_PUT_WALL_CAREFUL":
        cvd_bias = "NEGATIVE CVD · BUYERS SHIFT" if cvd_current < 0 else "BULLISH BUY FLOW"
    elif "SELLERS" in opinion["code"] or opinion["code"] == "OI_CALL_WALL_CAREFUL":
        cvd_bias = "POSITIVE CVD · SELLERS SHIFT" if cvd_current >= 0 else "BEARISH SELL FLOW"
    elif cvd_current > 0:
        cvd_bias = "POSITIVE CVD · MIXED"
    elif cvd_current < 0:
        cvd_bias = "NEGATIVE CVD · MIXED"
    else:
        cvd_bias = "NEUTRAL FLOW"

    session_date = str(session_bars[-1].get("date") or today_str)
    last_bar_time = str(session_bars[-1].get("time") or now.strftime("%H:%M"))

    return {
        "symbol": sym,
        "timeframe": "15m",
        "generated_at": now.strftime("%Y-%m-%d %H:%M IST"),
        "session_date": session_date,
        "last_bar_time": last_bar_time,
        "spot": round(spot, 1),
        "day_high": round(max(float(x["high"]) for x in session_bars), 1),
        "day_low": round(min(float(x["low"]) for x in session_bars), 1),
        "vwap": round(float(last_bar["vwap"]), 1),
        "pcr": (chain or {}).get("pcr"),
        "cvd_value": cvd_current,
        "cvd_score": int(last_bar.get("cvd_score", 0)),
        "recent_delta_30m": int(recent_delta_sum),
        "last_15m_delta": last_15m_delta,
        "last_15m_score": int(last_bar.get("delta_score", 0)),
        "last_15m_buy_pct": float(last_bar["buy_pct"]),
        "last_15m_sell_pct": float(last_bar["sell_pct"]),
        "session_buy_pct": sess_buy_pct,
        "session_sell_pct": sess_sell_pct,
        "decision_code": opinion["code"],
        "decision_color": opinion["color"],
        "decision_banner": opinion["banner"],
        "decision_title": opinion["title"],
        "action_plan": opinion.get("action_plan", ""),
        "decision_tamil": opinion["tamil"],
        "confluence": confluence,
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
    """Render a crisp 1000x670 Dark-Mode NIFTY 15m Candlestick + Decision Banner + Supply/Demand + CVD PNG."""
    W, H = 1000, 670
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
    buy_pct = float(snapshot.get("session_buy_pct", 50.0))
    sell_pct = float(snapshot.get("session_sell_pct", 50.0))
    d_col_key = str(snapshot.get("decision_color", "AMBER"))
    d_banner = str(snapshot.get("decision_banner") or f"CVD {_fmt_compact(cvd_val)}")
    last_15d = int(snapshot.get("last_15m_delta", 0))

    # Header bar
    sym_hdr = "SENSEX" if "SENSEX" in str(snapshot.get("symbol", "NIFTY")).upper() else "NIFTY 50"
    is_sx = sym_hdr == "SENSEX"
    cv.fill_rect(12, 10, W - 12, 74, C_PANEL)
    cv.draw_rect_border(12, 10, W - 12, 74, C_BORDER, 1)
    cv.draw_text(24, 16, f"{sym_hdr}  15M DECISION CHART  ({snapshot['session_date']} {snapshot['last_bar_time']} IST)", C_TEXT, scale=2)
    cv.draw_text(24, 34, f"SRC: {snapshot['cvd_source']} | VWAP: {snapshot['vwap']} | 15M DELTA: {_fmt_compact(last_15d)}", C_MUTED, scale=1)

    # 4 KPI Cards inside Header bottom strip
    cvd_col = C_GREEN if buy_pct >= sell_pct else C_RED
    cards = [
        (24, f"SPOT: {spot:,.1f}", C_CYAN),
        (225, f"SUP: {int(sup_l)}-{int(sup_h)}", C_RED),
        (485, f"DEM: {int(dem_l)}-{int(dem_h)}", C_GREEN),
        (740, f"BUY {buy_pct:.0f}% / SELL {sell_pct:.0f}%", cvd_col),
    ]
    for cx, label, col in cards:
        cv.draw_text(cx, 50, label, col, scale=2)

    # Full-width Action Verdict Banner
    if d_col_key == "GREEN":
        bn_bg, bn_fg = (20, 83, 45), (187, 247, 208)
    elif d_col_key == "RED":
        bn_bg, bn_fg = (127, 29, 29), (254, 202, 202)
    else:
        bn_bg, bn_fg = (120, 53, 15), (254, 240, 138)
    cv.fill_rect(12, 80, W - 12, 112, bn_bg)
    cv.draw_rect_border(12, 80, W - 12, 112, bn_fg, 1)
    cv.draw_text(24, 89, d_banner[:78], bn_fg, scale=2)

    # Upper Price Pane
    px1, py1, px2, py2 = 20, 118, 885, 424
    cv.fill_rect(px1, py1, px2, py2, (13, 19, 33))
    cv.draw_rect_border(px1, py1, px2, py2, C_BORDER, 1)

    all_prices = [float(b["high"]) for b in bars] + [float(b["low"]) for b in bars] + [sup_h, dem_l, spot]
    p_pad = 55.0 if is_sx else 18.0
    p_max = max(all_prices) + p_pad
    p_min = min(all_prices) - p_pad
    p_span = max(80.0 if is_sx else 25.0, p_max - p_min)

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

    # Demand Zone shaded band
    dy_top = max(py1 + 2, min(py2 - 6, py(dem_h)))
    dy_bot = max(dy_top + 6, min(py2 - 2, py(dem_l)))
    cv.fill_rect(px1 + 2, dy_top, px2 - 2, dy_bot, C_GREEN, alpha=0.20)
    cv.draw_dashed_hline(px1 + 2, px2 - 2, dy_top, C_GREEN, dash=8, gap=4)
    cv.draw_dashed_hline(px1 + 2, px2 - 2, dy_bot, C_GREEN, dash=8, gap=4)

    # Plot chunky 15m candlesticks + VWAP line
    n = len(bars)
    plot_w = px2 - px1 - 28
    slot_w = plot_w / max(1, n)
    candle_w = max(5, min(22, int(slot_w * 0.62)))
    prev_vwap_pt: Optional[Tuple[int, int]] = None
    xs: List[int] = []

    for i, b in enumerate(bars):
        cx = int(round(px1 + 14 + (i + 0.5) * slot_w))
        xs.append(cx)
        o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        col = C_GREEN if c >= o else C_RED
        y_hi, y_lo = py(h), py(l)
        y_o, y_c = py(o), py(c)
        cv.draw_line(cx, y_hi, cx, y_lo, col, thickness=2)
        top_b = min(y_o, y_c)
        bot_b = max(top_b + 3, max(y_o, y_c))
        half_w = candle_w // 2
        cv.fill_rect(cx - half_w, top_b, cx + half_w, bot_b, col)

        vw_pt = (cx, py(float(b["vwap"])))
        if prev_vwap_pt is not None:
            cv.draw_line(prev_vwap_pt[0], prev_vwap_pt[1], vw_pt[0], vw_pt[1], C_AMBER, thickness=2)
        prev_vwap_pt = vw_pt

    # Draw Supply/Demand label badges ON TOP of candles so text is never obscured
    sup_lbl = f"SUPPLY {int(sup_l)}-{int(sup_h)} (SELLERS)"
    cv.fill_rect(px1 + 8, sy_top + 2, px1 + 14 + len(sup_lbl) * 6, sy_top + 13, (65, 18, 24), alpha=0.92)
    cv.draw_text(px1 + 11, sy_top + 4, sup_lbl, (254, 202, 202), scale=1)
    dem_lbl = f"DEMAND {int(dem_l)}-{int(dem_h)} (BUYERS)"
    cv.fill_rect(px1 + 8, dy_bot - 13, px1 + 14 + len(dem_lbl) * 6, dy_bot - 2, (12, 54, 34), alpha=0.92)
    cv.draw_text(px1 + 11, dy_bot - 11, dem_lbl, (187, 247, 208), scale=1)

    # Draw OI Call Wall & Put Wall dashed reference lines when inside visible pane
    cf = snapshot.get("confluence") or {}
    cw_val = cf.get("call_wall") or zones.get("call_wall")
    pw_val = cf.get("put_wall") or zones.get("put_wall")
    if cw_val and p_min <= float(cw_val) <= p_max:
        cwy = max(py1 + 10, min(py2 - 10, py(float(cw_val))))
        cv.draw_dashed_hline(px1 + 2, px2 - 2, cwy, (251, 113, 133), dash=4, gap=3)
        cv.draw_text(px2 - 96, cwy - 9, f"CW {int(cw_val)}", (254, 205, 211), scale=1)
    if pw_val and p_min <= float(pw_val) <= p_max:
        pwy = max(py1 + 10, min(py2 - 10, py(float(pw_val))))
        cv.draw_dashed_hline(px1 + 2, px2 - 2, pwy, (74, 222, 128), dash=4, gap=3)
        cv.draw_text(px2 - 96, pwy + 3, f"PW {int(pw_val)}", (187, 247, 208), scale=1)

    # Spot reference tag
    spot_y = max(py1 + 8, min(py2 - 12, py(spot)))
    cv.draw_dashed_hline(px1 + 2, px2 - 2, spot_y, C_CYAN, dash=3, gap=4)
    cv.fill_rect(px2 + 4, spot_y - 9, W - 8, spot_y + 9, (14, 116, 144))
    cv.draw_text(px2 + 8, spot_y - 6, f"{spot:,.0f}", C_WHITE, scale=2)

    # Lower 15m Buyers vs Sellers Numeric Score (-200..+200) + CVD Curve Pane
    cx1, cy1, cx2, cy2 = 20, 438, 885, 626
    cv.fill_rect(cx1, cy1, cx2, cy2, (13, 19, 33))
    cv.draw_rect_border(cx1, cy1, cx2, cy2, C_BORDER, 1)
    last_sc = int(snapshot.get("last_15m_score", 0))
    last_sc_txt = f"+{last_sc}" if last_sc > 0 else f"{last_sc}"
    cv.draw_text(
        cx1 + 10, cy1 + 6,
        f"15M FLOW SCORE (-200 TO +200)  |  LAST 15M: {last_sc_txt}  |  CVD: {_fmt_compact(cvd_val)}",
        C_TEXT, scale=1,
    )

    y_zero = (cy1 + 26 + cy2 - 14) // 2  # ~538
    max_bar_h = max(32, (cy2 - 26 - y_zero))  # ~62px headroom for bar + number!

    def sy_score(sc_val: float) -> int:
        clamped = max(-200.0, min(200.0, float(sc_val)))
        return int(round(y_zero - (clamped / 200.0) * max_bar_h))

    cv.draw_dashed_hline(cx1 + 2, cx2 - 2, y_zero, C_BORDER, dash=5, gap=4)
    cv.draw_dashed_hline(cx1 + 2, cx2 - 2, sy_score(200), C_GRID, dash=3, gap=6)
    cv.draw_dashed_hline(cx1 + 2, cx2 - 2, sy_score(-200), C_GRID, dash=3, gap=6)
    cv.draw_text(cx2 + 8, sy_score(200) - 4, "+200", (74, 222, 128), scale=1)
    cv.draw_text(cx2 + 8, y_zero - 4, "0", C_MUTED, scale=2)
    cv.draw_text(cx2 + 8, sy_score(-200) - 4, "-200", (248, 113, 113), scale=1)

    # Thick 15m Green(Buyers) / Red(Sellers) Bars on exact -200..+200 scale
    scores = [int(b.get("delta_score", 0)) for b in bars]
    for i, sc in enumerate(scores):
        bx = xs[i]
        bh = int(round((abs(sc) / 200.0) * (max_bar_h - 10)))
        if sc != 0 and bh < 3:
            bh = 3
        bcol = (34, 197, 94) if sc >= 0 else (239, 68, 68)
        hw = max(2, int(candle_w * 0.40))
        if sc >= 0:
            cv.fill_rect(bx - hw, max(cy1 + 26, y_zero - bh), bx + hw, y_zero, bcol, alpha=0.58)
        else:
            cv.fill_rect(bx - hw, y_zero, bx + hw, min(cy2 - 18, y_zero + bh), bcol, alpha=0.58)

    # Normalized CVD cumulative curve BEHIND score numbers
    cvd_line_col = C_CYAN if cvd_val >= 0 else C_AMBER
    prev_cvd_pt: Optional[Tuple[int, int]] = None
    for i, b in enumerate(bars):
        pt = (xs[i], sy_score(float(b.get("cvd_score", 0)) * 0.90))
        if prev_cvd_pt is not None:
            cv.draw_line(prev_cvd_pt[0], prev_cvd_pt[1], pt[0], pt[1], cvd_line_col, thickness=2)
        prev_cvd_pt = pt

    # Crisp Signed Numeric Score (+1..+200 Green, -1..-200 Red) ON TOP of every 15m bar!
    C_NUM_GREEN = (74, 222, 128)
    C_NUM_RED = (248, 113, 113)
    for i, sc in enumerate(scores):
        bx = xs[i]
        bh = int(round((abs(sc) / 200.0) * (max_bar_h - 10)))
        if sc != 0 and bh < 3:
            bh = 3
        lbl = f"+{sc}" if sc > 0 else (f"{sc}" if sc < 0 else "0")
        lw = len(lbl) * 6
        lx = max(cx1 + 3, min(cx2 - lw - 2, bx - lw // 2))
        if sc >= 0:
            ly = max(cy1 + 17, y_zero - bh - 10)
            # Slight vertical stagger on tight adjacent bars if needed
            if i > 0 and scores[i - 1] >= 0 and slot_w < 26 and (i % 2 == 1):
                ly = max(cy1 + 17, ly - 9)
            fg = C_NUM_GREEN if sc > 0 else C_MUTED
        else:
            ly = min(cy2 - 11, y_zero + bh + 3)
            if i > 0 and scores[i - 1] < 0 and slot_w < 26 and (i % 2 == 1):
                ly = min(cy2 - 11, ly + 9)
            fg = C_NUM_RED
        cv.fill_rect(lx - 1, ly - 1, lx + lw, ly + 7, (13, 19, 33), alpha=0.88)
        cv.draw_text(lx, ly, lbl, fg, scale=1)

    # Final 15m Score badge on Y-axis (Green if +, Red if -)
    last_sc_y = max(cy1 + 18, min(cy2 - 18, sy_score(float(last_sc))))
    badge_bg = (21, 128, 61) if last_sc >= 0 else (185, 28, 28)
    cv.fill_rect(cx2 + 4, last_sc_y - 9, W - 8, last_sc_y + 9, badge_bg)
    cv.draw_text(cx2 + 8, last_sc_y - 6, last_sc_txt, C_WHITE, scale=2)

    # X-axis timestamps & footer (avoid overlapping last tick)
    tick_step = max(1, n // 8)
    last_x = -999
    for idx in range(0, n, tick_step):
        if xs[idx] - last_x >= 46:
            tstr = str(bars[idx].get("time") or "")
            cv.draw_text(max(20, xs[idx] - 18), cy2 + 6, tstr, C_MUTED, scale=1)
            last_x = xs[idx]
    if n > 1 and (xs[-1] - last_x) >= 42:
        cv.draw_text(max(20, xs[-1] - 18), cy2 + 6, str(bars[-1].get("time") or ""), C_MUTED, scale=1)

    cv.draw_text(
        20, H - 18,
        f"15M PROXY FLOW ({'HDFCSENSEX' if is_sx else 'NIFTYBEES'}) - CONFIRM WITH OI AND VWAP | RED=SUPPLY/SELLERS  GREEN=DEMAND/BUYERS  AMBER=VWAP",
        C_MUTED, scale=1,
    )
    return cv.to_png_bytes()


def format_cvd_telegram_caption(snap: Dict[str, Any]) -> str:
    """Clean, accurate 7-line SENSEX/NIFTY 15m Decision + Supply/Demand + OI + CVD Telegram card."""
    sym = "SENSEX" if "SENSEX" in str(snap.get("symbol", "NIFTY")).upper() else "NIFTY"
    z = snap["zones"]
    buy_pct = float(snap.get("session_buy_pct", 50.0))
    sell_pct = float(snap.get("session_sell_pct", 50.0))
    cf = snap.get("confluence") or {}
    last_sc = int(snap.get("last_15m_score", 0))
    sc_icon = "🟢" if last_sc > 0 else ("🔴" if last_sc < 0 else "⚪")
    score_strip = " | ".join(
        f"{str(b.get('time', ''))}:{'+' if int(b.get('delta_score', 0)) > 0 else ''}{int(b.get('delta_score', 0))}"
        for b in (snap.get("bars") or [])[-4:]
    )
    pw = f"PW {int(z['put_wall']):,}" if z.get("put_wall") else ""
    cw = f"CW {int(z['call_wall']):,}" if z.get("call_wall") else ""
    pcr = f"PCR {snap['pcr']}" if snap.get("pcr") else ""
    wall_pcr = " | ".join(x for x in (pw, cw, pcr) if x)
    title = str(snap.get("decision_title", snap["cvd_bias"])).strip()
    plan = str(snap.get("action_plan") or "").strip() or f"{int(z['supply_high']):,} மேல CE | {int(z['demand_low']):,} கீழ PE"
    vw_arr = "▲" if float(snap["spot"]) >= float(snap["vwap"]) else "▼"
    src_short = "HDFCSENSEX ETF" if "HDFCSENSEX" in str(snap.get("cvd_source", "")) else ("NIFTYBEES ETF" if "NIFTYBEES" in str(snap.get("cvd_source", "")) else "15M FLOW")
    return (
        f"📊 {sym} 15M ({snap['last_bar_time']} IST) | {snap['spot']:,.0f} | VWAP {snap['vwap']:,.0f} {vw_arr}\n"
        f"{title} ({cf.get('conf_score', 0)}/3 {cf.get('conf_dir', 'MIXED')})\n"
        f"✅ Plan: {plan}\n"
        f"🔢 Score (-200..+200): {sc_icon} {last_sc:+d}  ({score_strip})\n"
        f"📍 Supply: {int(z['supply_low']):,}–{int(z['supply_high']):,} (Skip CE) | Demand: {int(z['demand_low']):,}–{int(z['demand_high']):,} (Bounce)\n"
        f"🏦 {wall_pcr + ' | ' if wall_pcr else ''}Buy {buy_pct:.0f}% / Sell {sell_pct:.0f}%\n"
        f"ℹ️ OI={cf.get('oi_vote', 'NONE')} | VWAP={cf.get('vwap_vote', 'FLAT')} | 15M={cf.get('flow_vote', 'MIXED')} [{src_short}]"
    )


compute_cvd_snapshot = compute_nifty_cvd_snapshot
render_cvd_png = render_nifty_cvd_png
