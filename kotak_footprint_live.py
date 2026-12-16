"""
Kotak Neo API v2 Safe Read-Only Live Footprint, Imbalance Candle, Delta, OI & Max Pain Server.
- Supports optional live switching between NIFTY (nse_fo) and SENSEX (bse_fo).
- Authenticates using TOTP + MPIN (Option A) for live WebSocket Footprint ticks.
- Polls live Kotak Neo Option Chain for Open Interest (OI), Max Pain, PCR, and CE/PE Walls.
- Serves a local web dashboard at http://127.0.0.1:8765 (read-only + paper mode).
- Supports `--demo` mode to test the live server when NSE/BSE is closed.
"""

import argparse
import asyncio
import csv
import json
import os
import random
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv

from footprint_engine import FootprintCandle

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

PAPER_TRADING_ONLY = os.getenv("PAPER_TRADING_ONLY", "true").lower() == "true"
ENABLE_LIVE_ORDERS = os.getenv("ENABLE_LIVE_ORDERS", "false").lower() == "true"

if not PAPER_TRADING_ONLY or ENABLE_LIVE_ORDERS:
    raise RuntimeError("Safety Lock: Only PAPER_TRADING_ONLY=true and ENABLE_LIVE_ORDERS=false are allowed.")


SYMBOL_PRESETS = {
    "NIFTY": {
        "fo_exchange": "nse_fo",
        "cm_exchange": "nse_cm",
        "spot_token": "Nifty 50",
        "default_tick": 25.0,
        "wide_min": 25500.0,
        "wide_max": 26150.0,
    },
    "SENSEX": {
        "fo_exchange": "bse_fo",
        "cm_exchange": "bse_cm",
        "spot_token": "SENSEX",
        "default_tick": 50.0,
        "wide_min": 83800.0,
        "wide_max": 85200.0,
    },
}


class LiveFootprintState:
    """Thread-safe container for live ticks, dynamic timeframe candles, Delta, and OI metrics."""

    def __init__(self, tick_size: float, timeframe_sec: int, ratio: float, min_vol: int, symbol: str):
        self.lock = threading.Lock()
        self.tick_size = tick_size
        self.timeframe_sec = timeframe_sec
        self.ratio = ratio
        self.min_vol = min_vol
        self.symbol = symbol
        self.status = "Initializing..."
        self.last_ltp: Optional[float] = None
        self.spot_ltp: Optional[float] = None
        self.best_bid: float = 0.0
        self.best_ask: float = 0.0
        self.prev_total_vol: Optional[int] = None
        self.raw_ticks: Deque[Tuple[int, float, int, float, float]] = deque(maxlen=80000)
        self.candles: List[FootprintCandle] = []
        self.oi_data: Optional[dict] = None

    def set_status(self, msg: str) -> None:
        with self.lock:
            self.status = msg

    def set_spot(self, spot_ltp: float) -> None:
        if spot_ltp <= 0:
            return
        with self.lock:
            self.spot_ltp = spot_ltp

    def set_oi_data(self, oi_data: dict) -> None:
        with self.lock:
            self.oi_data = oi_data

    def _append_to_candles(self, ts: int, ltp: float, qty: int, bid: float, ask: float) -> None:
        bucket = ts - (ts % self.timeframe_sec)
        if not self.candles or self.candles[-1].bucket_ts != bucket:
            if self.candles and bucket < self.candles[-1].bucket_ts:
                return
            self.candles.append(FootprintCandle(bucket_ts=bucket, tick_size=self.tick_size))
            if len(self.candles) > 400:
                self.candles.pop(0)
        self.candles[-1].add_tick(ltp=ltp, ltq=qty, best_bid=bid, best_ask=ask)

    def update_config(
        self,
        timeframe_sec: Optional[int] = None,
        ratio: Optional[float] = None,
        min_vol: Optional[int] = None,
        tick_size: Optional[float] = None,
    ) -> None:
        with self.lock:
            rebuild = False
            if timeframe_sec and timeframe_sec in (15, 60, 180, 300, 900, 3600) and timeframe_sec != self.timeframe_sec:
                self.timeframe_sec = timeframe_sec
                rebuild = True
            if tick_size and tick_size in (5.0, 10.0, 25.0, 50.0, 100.0) and tick_size != self.tick_size:
                self.tick_size = tick_size
                rebuild = True
            if ratio and 1.2 <= ratio <= 10.0:
                self.ratio = ratio
            if min_vol and 1 <= min_vol <= 5000:
                self.min_vol = min_vol
            if rebuild:
                self.candles = []
                for ts, ltp, qty, bid, ask in self.raw_ticks:
                    self._append_to_candles(ts, ltp, qty, bid, ask)

    def on_tick(self, ltp: float, ltq: int, best_bid: float, best_ask: float, ts: Optional[int] = None, total_vol: Optional[int] = None) -> None:
        now = ts or int(time.time())
        with self.lock:
            if best_bid > 0:
                self.best_bid = best_bid
            if best_ask > 0:
                self.best_ask = best_ask

            effective_qty = ltq
            if effective_qty <= 0 and total_vol is not None:
                if self.prev_total_vol is not None and total_vol >= self.prev_total_vol:
                    effective_qty = total_vol - self.prev_total_vol
                self.prev_total_vol = total_vol
            elif total_vol is not None:
                self.prev_total_vol = total_vol

            self.last_ltp = ltp
            if effective_qty <= 0:
                return

            self.raw_ticks.append((now, ltp, effective_qty, self.best_bid, self.best_ask))
            self._append_to_candles(now, ltp, effective_qty, self.best_bid, self.best_ask)

    def to_dict(self) -> dict:
        with self.lock:
            serialized = []
            running_cvd = 0
            for c in self.candles:
                summary = c.analyze(ratio=self.ratio, min_vol=self.min_vol)
                running_cvd += summary["delta"]
                rows = [
                    {
                        "price": p,
                        "bid": r.bid_vol,
                        "ask": r.ask_vol,
                        "buyImb": r.buy_imbalance,
                        "sellImb": r.sell_imbalance,
                    }
                    for p, r in sorted(c.rows.items())
                ]
                lt = time.localtime(c.bucket_ts)
                serialized.append({
                    "bucketTs": c.bucket_ts,
                    "timeLabel": time.strftime("%H:%M", lt) if self.timeframe_sec >= 60 else time.strftime("%H:%M:%S", lt),
                    "dateLabel": time.strftime("%d %b", lt),
                    "dateTimeLabel": time.strftime("%d %b %H:%M", lt),
                    "open": c.open_price,
                    "high": c.high_price,
                    "low": c.low_price,
                    "close": c.close_price,
                    "totalBid": summary["total_bid"],
                    "totalAsk": summary["total_ask"],
                    "totalVol": summary["total_volume"],
                    "delta": summary["delta"],
                    "deltaPct": summary["delta_pct"],
                    "maxDelta": summary["max_delta"],
                    "minDelta": summary["min_delta"],
                    "cvd": running_cvd,
                    "poc": summary["poc"],
                    "buyImbCount": summary["buy_imb_count"],
                    "sellImbCount": summary["sell_imb_count"],
                    "stackedBuy": summary["stacked_buy"],
                    "stackedSell": summary["stacked_sell"],
                    "candleType": summary["candle_type"],
                    "rows": rows,
                })
            preset = SYMBOL_PRESETS.get(self.symbol, SYMBOL_PRESETS["NIFTY"])
            return {
                "status": self.status,
                "symbol": self.symbol,
                "wideMin": preset["wide_min"],
                "wideMax": preset["wide_max"],
                "tickSize": self.tick_size,
                "timeframeSec": self.timeframe_sec,
                "ratio": self.ratio,
                "minVol": self.min_vol,
                "lastLtp": self.last_ltp,
                "spotLtp": self.spot_ltp,
                "premium": round(self.last_ltp - self.spot_ltp, 2) if (self.last_ltp and self.spot_ltp) else None,
                "bestBid": self.best_bid,
                "bestAsk": self.best_ask,
                "oi": self.oi_data,
                "candles": serialized[-400:],
            }


class MultiSymbolHub:
    """Manages active symbol switching between NIFTY and SENSEX seamlessly."""

    def __init__(self, initial_symbol: str, timeframe: int, ratio: float, min_vol: int):
        self.lock = threading.Lock()
        self.active_symbol = "SENSEX" if "SENSEX" in initial_symbol.upper() else "NIFTY"
        self.states: Dict[str, LiveFootprintState] = {
            sym: LiveFootprintState(
                tick_size=cfg["default_tick"],
                timeframe_sec=timeframe,
                ratio=ratio,
                min_vol=min_vol,
                symbol=sym,
            )
            for sym, cfg in SYMBOL_PRESETS.items()
        }

    def get(self, symbol: Optional[str] = None) -> LiveFootprintState:
        with self.lock:
            key = (symbol or self.active_symbol).upper()
            return self.states.get(key, self.states["NIFTY"])

    def set_active(self, symbol: str) -> None:
        sym = symbol.upper()
        if sym in self.states:
            with self.lock:
                self.active_symbol = sym


LIVE_HTML = """<!DOCTYPE html>
<html lang="ta">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>NIFTY / SENSEX — Live Footprint, Imbalance, Delta &amp; OI</title>
  <style>
    * { box-sizing: border-box; }
    body { margin: 0; padding: 16px; background: #0b1120; color: #f1f5f9; font-family: system-ui, -apple-system, sans-serif; }
    .wrap { max-width: 1240px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
    .card { background: #111827; border: 1px solid #1e293b; border-radius: 10px; padding: 12px 16px; }
    .top { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; }
    .badge { padding: 3px 9px; border-radius: 999px; font-size: 11px; font-weight: 600; background: rgba(34,197,94,0.15); color: #22c55e; border: 1px solid rgba(34,197,94,0.3); }
    .muted { color: #94a3b8; font-size: 12px; }
    .controls { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; padding-bottom: 10px; border-bottom: 1px solid #1e293b; margin-bottom: 12px; font-size: 12px; }
    .tf-group { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
    .btn { padding: 5px 10px; border-radius: 6px; border: 1px solid #334155; background: #0b1120; color: #cbd5e1; cursor: pointer; font-size: 12px; }
    .btn.active { background: #2563eb; border-color: #2563eb; color: #fff; font-weight: 600; }
    .btn.sym-active { background: #10b981; border-color: #10b981; color: #052e16; font-weight: 700; }
    select { background: #0b1120; color: #f1f5f9; border: 1px solid #334155; border-radius: 6px; padding: 4px 8px; font-size: 12px; }
    .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 10px; }
    .kpi-title { font-size: 11px; color: #94a3b8; }
    .kpi-val { font-size: 17px; font-weight: 700; font-family: monospace; margin-top: 4px; }
    .kpi-sub { font-size: 11px; font-family: monospace; color: #94a3b8; margin-top: 2px; }
    canvas { width: 100%; height: 470px; display: block; border-radius: 8px; }
    table { width: 100%; border-collapse: collapse; font-size: 12px; text-align: left; }
    th { color: #94a3b8; font-weight: 600; padding: 8px 10px; border-bottom: 1px solid #1e293b; white-space: nowrap; }
    td { padding: 7px 10px; border-bottom: 1px solid #1e293b; font-family: monospace; white-space: nowrap; }
    .tag { padding: 2px 7px; border-radius: 4px; font-size: 11px; font-family: system-ui, sans-serif; font-weight: 600; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card top">
      <div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <strong id="title" style="font-size:16px;">NIFTY — Live Footprint</strong>
          <div class="tf-group" style="margin-left:6px;">
            <button class="btn sym-active" data-sym="NIFTY">NIFTY</button>
            <button class="btn" data-sym="SENSEX">SENSEX</button>
          </div>
          <span class="badge">PAPER / READ-ONLY</span>
        </div>
        <div class="muted" id="statusLine" style="margin-top:4px;">Connecting...</div>
      </div>
      <div style="font-family: monospace; font-size: 13px;" id="quoteLine">SPOT: -- | FUT: -- | Bid: -- | Ask: --</div>
    </div>

    <div class="kpis">
      <div class="card">
        <div class="kpi-title">Timeframe &amp; Last Price</div>
        <div class="kpi-val" id="kpiTf">1m | --</div>
        <div class="kpi-sub" id="kpiPoc">POC: -- | Total Vol: --</div>
      </div>
      <div class="card">
        <div class="kpi-title">Last Candle Delta &amp; Delta %</div>
        <div class="kpi-val" id="kpiDelta">0 (0%)</div>
        <div class="kpi-sub" id="kpiMinMax">Min Δ: 0 | Max Δ: 0</div>
      </div>
      <div class="card">
        <div class="kpi-title">CVD &amp; Bid / Ask Split</div>
        <div class="kpi-val" id="kpiCvd">CVD: 0</div>
        <div class="kpi-sub" id="kpiSplit">Bid: 0 | Ask: 0</div>
      </div>
      <div class="card">
        <div class="kpi-title">Imbalance Candle Signal</div>
        <div class="kpi-val" id="kpiImb" style="font-family:system-ui,sans-serif;">BALANCED</div>
        <div class="kpi-sub" id="kpiImbCnt">Buy Imb: 0 | Sell Imb: 0</div>
      </div>
      <div class="card">
        <div class="kpi-title">Live OI, Max Pain &amp; PCR</div>
        <div class="kpi-val" id="kpiMaxPain" style="color:#c084fc;">Max Pain: --</div>
        <div class="kpi-sub" id="kpiOiWalls">PCR: -- | CE: -- | PE: --</div>
      </div>
    </div>

    <div class="card">
      <div class="controls">
        <div class="tf-group">
          <span class="muted">Timeframe:</span>
          <button class="btn" data-tf="15">15s</button>
          <button class="btn" data-tf="60">1m</button>
          <button class="btn" data-tf="180">3m</button>
          <button class="btn" data-tf="300">5m</button>
          <button class="btn" data-tf="900">15m</button>
          <button class="btn" data-tf="3600">1H (1D)</button>
        </div>
        <div class="tf-group">
          <button id="btnLineTool" class="btn" title="Click on chart to mark Horizontal Level">─ Mark Line</button>
          <select id="lineColor" title="Line Color">
            <option value="#facc15">Yellow</option>
            <option value="#fb923c">Orange</option>
            <option value="#f43f5e">Red</option>
            <option value="#22c55e">Green</option>
          </select>
          <button id="btnUndoLine" class="btn">Undo</button>
          <button id="btnClearLines" class="btn">Clear</button>
          <label class="muted" style="display:flex;align-items:center;gap:4px;cursor:pointer;">
            <input id="chkShowOi" type="checkbox" checked /> OI &amp; Max Pain
          </label>
        </div>
        <div class="tf-group">
          <label class="muted">Price Step:
            <select id="selTick">
              <option value="5">5 pts</option>
              <option value="10">10 pts</option>
              <option value="25" selected>25 pts</option>
              <option value="50">50 pts</option>
              <option value="100">100 pts</option>
            </select>
          </label>
          <label class="muted">Y-Levels:
            <select id="selYRange">
              <option value="auto">Auto Fit</option>
              <option value="wide" selected>Wide Range</option>
            </select>
          </label>
          <label class="muted">Ratio:
            <select id="selRatio">
              <option value="2.0">2.0x</option>
              <option value="2.5">2.5x</option>
              <option value="3.0" selected>3.0x</option>
              <option value="4.0">4.0x</option>
            </select>
          </label>
          <label class="muted">Min Vol:
            <select id="selMinVol">
              <option value="20">20</option>
              <option value="40" selected>40</option>
              <option value="80">80</option>
              <option value="150">150</option>
            </select>
          </label>
        </div>
      </div>
      <div style="position:relative;overflow-x:auto;">
        <canvas id="fp"></canvas>
      </div>
      <div style="display:flex;align-items:center;gap:10px;margin-top:8px;">
        <span class="muted" style="white-space:nowrap;">Scroll History:</span>
        <input id="scrollSlider" type="range" min="0" max="0" value="0" style="flex:1;accent-color:#2563eb;cursor:pointer;" />
        <button id="btnLive" class="btn active" style="white-space:nowrap;">Live ⏭</button>
      </div>
      <div class="muted" style="margin-top:6px;">
        <strong>Switch Symbol:</strong> மேலே <strong>NIFTY / SENSEX</strong> click செய்து மாற்றலாம் | <strong>Mark Line:</strong> `─ Mark Line` அழுத்தி சார்ட்டில் click செய்தால் Level Line + Price Tag வரும்.
      </div>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:8px;">
        <strong id="oiTitle" style="font-size:14px;">Live Option Chain — Open Interest (OI) &amp; Max Pain</strong>
        <span class="muted" id="oiMeta">Fetching Kotak Neo Option Chain...</span>
      </div>
      <div style="overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>Call OI</th>
              <th>Call Chg</th>
              <th>CE LTP</th>
              <th>Strike</th>
              <th>PE LTP</th>
              <th>Put Chg</th>
              <th>Put OI</th>
              <th style="min-width:140px;">OI Balance (PE vs CE)</th>
            </tr>
          </thead>
          <tbody id="oiTable">
            <tr><td colspan="8" style="text-align:center;color:#94a3b8;">Loading live OI from Kotak Neo...</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
        <strong style="font-size:14px;">Candle-by-Candle Delta &amp; Imbalance Details</strong>
        <span class="muted" id="rowCount">0 candles</span>
      </div>
      <div style="overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>Time</th>
              <th>O / H / L / C</th>
              <th>POC</th>
              <th>Bid Vol</th>
              <th>Ask Vol</th>
              <th>Total Vol</th>
              <th>Delta (Δ)</th>
              <th>Delta %</th>
              <th>Min / Max Δ</th>
              <th>CVD</th>
              <th>Imb (B/S)</th>
              <th>Imbalance Type</th>
            </tr>
          </thead>
          <tbody id="deltaTable"></tbody>
        </table>
      </div>
    </div>
  </div>

  <script>
    const canvas = document.getElementById("fp");
    const ctx = canvas.getContext("2d");
    const scrollSlider = document.getElementById("scrollSlider");
    const btnLive = document.getElementById("btnLive");
    const btnLineTool = document.getElementById("btnLineTool");

    let latestData = null;
    let viewCount = 8;
    let scrollOffset = 0;
    let lineToolActive = false;
    let hover = null;
    let dragState = null;
    let chartGeo = null;

    function lineKey(sym) { return `kotak_fp_lines_${sym || "NIFTY"}`; }
    function loadLines(sym) { return JSON.parse(localStorage.getItem(lineKey(sym)) || "[]"); }
    function saveLines(sym, lines) { localStorage.setItem(lineKey(sym), JSON.stringify(lines)); }

    function fmtPrice(p) {
      return Number(p).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }

    btnLineTool.onclick = () => {
      lineToolActive = !lineToolActive;
      btnLineTool.classList.toggle("active", lineToolActive);
      canvas.style.cursor = lineToolActive ? "crosshair" : "grab";
    };
    canvas.style.cursor = "grab";

    document.getElementById("btnUndoLine").onclick = () => {
      const sym = latestData ? latestData.symbol : "NIFTY";
      const lines = loadLines(sym);
      lines.pop();
      saveLines(sym, lines);
      if (latestData) draw(latestData);
    };
    document.getElementById("btnClearLines").onclick = () => {
      const sym = latestData ? latestData.symbol : "NIFTY";
      saveLines(sym, []);
      if (latestData) draw(latestData);
    };

    btnLive.onclick = () => { scrollOffset = 0; if (latestData) draw(latestData); };
    scrollSlider.oninput = () => {
      const maxOff = Number(scrollSlider.max) || 0;
      scrollOffset = Math.max(0, maxOff - Number(scrollSlider.value));
      if (latestData) draw(latestData);
    };

    function tfLabel(sec) {
      if (sec === 3600) return "1H (1D)";
      return sec < 60 ? `${sec}s` : `${sec / 60}m`;
    }

    function badgeStyle(type) {
      if (type.includes("BUY IMB")) return "background:rgba(34,197,94,0.2);color:#22c55e;";
      if (type.includes("SELL IMB")) return "background:rgba(239,68,68,0.2);color:#ef4444;";
      if (type.includes("TRAP")) return "background:rgba(245,158,11,0.2);color:#f59e0b;";
      if (type.includes("BUY")) return "background:rgba(34,197,94,0.12);color:#4ade80;";
      if (type.includes("SELL")) return "background:rgba(239,68,68,0.12);color:#f87171;";
      return "background:rgba(148,163,184,0.15);color:#cbd5e1;";
    }

    async function setConfig(params) {
      const qs = new URLSearchParams(params).toString();
      await fetch(`/api/config?${qs}`);
      poll();
    }

    document.querySelectorAll("button[data-sym]").forEach(btn => {
      btn.onclick = () => { scrollOffset = 0; setConfig({ symbol: btn.dataset.sym }); };
    });
    document.querySelectorAll("button[data-tf]").forEach(btn => {
      btn.onclick = () => { scrollOffset = 0; setConfig({ tf: btn.dataset.tf }); };
    });
    document.getElementById("selTick").onchange = (e) => setConfig({ tick: e.target.value });
    document.getElementById("selYRange").onchange = () => { if (latestData) draw(latestData); };
    document.getElementById("selRatio").onchange = (e) => setConfig({ ratio: e.target.value });
    document.getElementById("selMinVol").onchange = (e) => setConfig({ min_vol: e.target.value });
    document.getElementById("chkShowOi").onchange = () => { if (latestData) draw(latestData); };

    function drawPricePill(xRight, y, text, bgColor, textColor) {
      const w = 84, h = 18;
      ctx.fillStyle = bgColor;
      ctx.fillRect(xRight + 2, y - h / 2, w, h);
      ctx.fillStyle = textColor;
      ctx.font = "bold 10px monospace";
      ctx.textAlign = "left";
      ctx.fillText(text, xRight + 6, y + 3.5);
    }

    function draw(data) {
      latestData = data;
      const tfTxt = tfLabel(data.timeframeSec);
      document.getElementById("title").textContent = `${data.symbol} — Live Footprint (${tfTxt})`;
      document.getElementById("oiTitle").textContent = `Live ${data.symbol} Option Chain — Open Interest (OI) & Max Pain`;
      document.getElementById("statusLine").textContent = data.status;
      const premTxt = data.premium !== null && data.premium !== undefined ? ` (${data.premium >= 0 ? "+" : ""}${data.premium})` : "";
      document.getElementById("quoteLine").textContent = `SPOT: ${data.spotLtp ? fmtPrice(data.spotLtp) : "--"} | FUT: ${data.lastLtp ? fmtPrice(data.lastLtp) : "--"}${premTxt} | Bid: ${data.bestBid ? fmtPrice(data.bestBid) : "--"} | Ask: ${data.bestAsk ? fmtPrice(data.bestAsk) : "--"}`;

      document.querySelectorAll("button[data-sym]").forEach(btn => {
        btn.classList.toggle("sym-active", btn.dataset.sym === data.symbol);
      });
      document.querySelectorAll("button[data-tf]").forEach(btn => {
        btn.classList.toggle("active", Number(btn.dataset.tf) === data.timeframeSec);
      });

      const candles = data.candles || [];
      const last = candles[candles.length - 1];
      document.getElementById("kpiTf").textContent = `${tfTxt} | ${data.lastLtp ? fmtPrice(data.lastLtp) : "--"}`;

      if (last) {
        document.getElementById("kpiPoc").textContent = `POC: ${last.poc ? fmtPrice(last.poc) : "--"} | Vol: ${last.totalVol}`;
        const dEl = document.getElementById("kpiDelta");
        dEl.textContent = `${last.delta >= 0 ? "+" : ""}${last.delta} (${last.deltaPct >= 0 ? "+" : ""}${last.deltaPct}%)`;
        dEl.style.color = last.delta >= 0 ? "#22c55e" : "#ef4444";
        document.getElementById("kpiMinMax").textContent = `Min Δ: ${last.minDelta} | Max Δ: ${last.maxDelta}`;

        const cvdEl = document.getElementById("kpiCvd");
        cvdEl.textContent = `CVD: ${last.cvd >= 0 ? "+" : ""}${last.cvd}`;
        cvdEl.style.color = last.cvd >= 0 ? "#22c55e" : "#ef4444";
        document.getElementById("kpiSplit").textContent = `Bid: ${last.totalBid} | Ask: ${last.totalAsk}`;

        const imbEl = document.getElementById("kpiImb");
        imbEl.textContent = last.candleType;
        imbEl.style.color = last.candleType.includes("BUY") ? "#22c55e" : last.candleType.includes("SELL") ? "#ef4444" : last.candleType.includes("TRAP") ? "#f59e0b" : "#f1f5f9";
        document.getElementById("kpiImbCnt").textContent = `Buy Imb: ${last.buyImbCount} | Sell Imb: ${last.sellImbCount}`;
      }

      if (data.oi) {
        const oi = data.oi;
        document.getElementById("kpiMaxPain").textContent = `Max Pain: ${fmtPrice(oi.maxPain).replace(".00", "")}`;
        document.getElementById("kpiOiWalls").textContent = `PCR: ${oi.pcr} | CE: ${oi.maxCallOiStrike} | PE: ${oi.maxPutOiStrike}`;
        document.getElementById("oiMeta").textContent = `Expiry: ${oi.expiry} | Total CE OI: ${(oi.totalCallOi / 100000).toFixed(2)}L | PE OI: ${(oi.totalPutOi / 100000).toFixed(2)}L | Updated: ${oi.updatedAt}`;
        const maxStrikeOi = Math.max(1, ...oi.strikes.map(s => Math.max(s.callOi, s.putOi)));
        document.getElementById("oiTable").innerHTML = oi.strikes.map(s => {
          const isMp = s.strike === oi.maxPain;
          const ceW = Math.round((s.callOi / maxStrikeOi) * 65);
          const peW = Math.round((s.putOi / maxStrikeOi) * 65);
          const rowBg = isMp ? "background:rgba(192,132,252,0.12);" : "";
          return `<tr style="${rowBg}">
            <td style="color:#fca5a5;">${s.callOi.toLocaleString("en-IN")}</td>
            <td style="color:${s.callOiChg >= 0 ? "#ef4444" : "#94a3b8"};">${s.callOiChg >= 0 ? "+" : ""}${s.callOiChg.toLocaleString("en-IN")}</td>
            <td>${s.callLtp}</td>
            <td style="font-weight:700;color:${isMp ? "#c084fc" : "#f8fafc"};">${s.strike}${isMp ? " ★MP" : ""}</td>
            <td>${s.putLtp}</td>
            <td style="color:${s.putOiChg >= 0 ? "#22c55e" : "#94a3b8"};">${s.putOiChg >= 0 ? "+" : ""}${s.putOiChg.toLocaleString("en-IN")}</td>
            <td style="color:#86efac;">${s.putOi.toLocaleString("en-IN")}</td>
            <td>
              <div style="display:flex;align-items:center;gap:4px;">
                <span style="display:inline-block;height:8px;width:${ceW}px;background:#ef4444;border-radius:2px;" title="Call OI"></span>
                <span style="display:inline-block;height:8px;width:${peW}px;background:#22c55e;border-radius:2px;" title="Put OI"></span>
              </div>
            </td>
          </tr>`;
        }).join("");
      } else {
        document.getElementById("kpiMaxPain").textContent = "Max Pain: --";
        document.getElementById("kpiOiWalls").textContent = "PCR: -- | CE: -- | PE: --";
        document.getElementById("oiTable").innerHTML = `<tr><td colspan="8" style="text-align:center;color:#94a3b8;">Loading live ${data.symbol} OI from Kotak Neo...</td></tr>`;
      }

      document.getElementById("rowCount").textContent = `${candles.length} candles`;
      document.getElementById("deltaTable").innerHTML = candles.slice().reverse().slice(0, 25).map(c => `
        <tr>
          <td>${c.dateTimeLabel || c.timeLabel}</td>
          <td>${c.open} / ${c.high} / ${c.low} / ${c.close}</td>
          <td style="color:#f59e0b;">${c.poc ?? "--"}</td>
          <td>${c.totalBid}</td>
          <td>${c.totalAsk}</td>
          <td>${c.totalVol}</td>
          <td style="color:${c.delta >= 0 ? "#22c55e" : "#ef4444"};font-weight:700;">${c.delta >= 0 ? "+" : ""}${c.delta}</td>
          <td style="color:${c.deltaPct >= 0 ? "#22c55e" : "#ef4444"};">${c.deltaPct >= 0 ? "+" : ""}${c.deltaPct}%</td>
          <td>${c.minDelta} / ${c.maxDelta}</td>
          <td style="color:${c.cvd >= 0 ? "#22c55e" : "#ef4444"};">${c.cvd >= 0 ? "+" : ""}${c.cvd}</td>
          <td>${c.buyImbCount} / ${c.sellImbCount}</td>
          <td><span class="tag" style="${badgeStyle(c.candleType)}">${c.candleType}</span></td>
        </tr>
      `).join("");

      if (!candles.length) {
        const dpr = window.devicePixelRatio || 1;
        const w = Math.max(canvas.clientWidth || 860, 760);
        const h = 320;
        canvas.style.height = `${h}px`;
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.fillStyle = "#0b1120";
        ctx.fillRect(0, 0, w, h);
        ctx.fillStyle = "#94a3b8";
        ctx.font = "14px sans-serif";
        ctx.fillText(`Waiting for live ${data.symbol} ticks / trades...`, 24, 48);
        return;
      }

      const maxOff = Math.max(0, candles.length - viewCount);
      scrollOffset = Math.min(scrollOffset, maxOff);
      scrollSlider.max = String(maxOff);
      scrollSlider.value = String(maxOff - scrollOffset);
      btnLive.classList.toggle("active", scrollOffset === 0);

      const endIdx = candles.length - scrollOffset;
      const startIdx = Math.max(0, endIdx - viewCount);
      const view = candles.slice(startIdx, endIdx);

      const tick = data.tickSize || 25;
      document.getElementById("selTick").value = String(tick);
      const yMode = document.getElementById("selYRange").value;
      let minP = Infinity, maxP = -Infinity;
      view.forEach(c => {
        if (c.low < minP) minP = c.low;
        if (c.high > maxP) maxP = c.high;
        c.rows.forEach(r => { if (r.price < minP) minP = r.price; if (r.price > maxP) maxP = r.price; });
      });

      if (yMode === "wide") {
        minP = data.wideMin || 25500;
        maxP = data.wideMax || 26150;
      } else {
        minP = Math.floor(minP / tick) * tick - tick;
        maxP = Math.ceil(maxP / tick) * tick + tick;
      }

      const pad = { top: 26, right: 94, bottom: 86, left: 10 };
      const bins = Math.max(8, Math.round((maxP - minP) / tick) + 1);
      const rowH = Math.min(20, Math.max(13, Math.floor(420 / bins)));
      const plotH = (bins - 1) * rowH;
      const h = Math.max(510, pad.top + plotH + pad.bottom);
      canvas.style.height = `${h}px`;

      const dpr = window.devicePixelRatio || 1;
      const w = Math.max(canvas.clientWidth || 860, 760);
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.fillStyle = "#0b1120";
      ctx.fillRect(0, 0, w, h);

      const plotW = w - pad.left - pad.right;
      const colW = plotW / viewCount;
      const yOf = p => pad.top + ((maxP - p) / tick) * rowH;
      const pOf = y => +(maxP - ((y - pad.top) / rowH) * tick).toFixed(2);
      chartGeo = { pad, plotW, plotH, w, h, minP, maxP, colW, yOf, pOf, view };

      ctx.strokeStyle = "#1e293b";
      ctx.beginPath();
      ctx.moveTo(w - pad.right, pad.top);
      ctx.lineTo(w - pad.right, pad.top + plotH);
      ctx.moveTo(pad.left, pad.top + plotH);
      ctx.lineTo(w - pad.right, pad.top + plotH);
      ctx.stroke();

      const span = maxP - minP;
      const labelStep = data.symbol === "SENSEX" ? (span >= 800 ? 100 : 50) : (span >= 400 ? 50 : Math.max(tick, 25));
      const startGrid = Math.ceil(minP / labelStep) * labelStep;
      ctx.font = "10px monospace";
      for (let p = startGrid; p <= maxP + 0.01; p += labelStep) {
        const y = yOf(p);
        const isRound = data.symbol === "SENSEX" ? Math.abs(p % 500) < 0.01 : Math.abs(p % 100) < 0.01;
        ctx.strokeStyle = isRound ? "#334155" : "#1e293b";
        ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(w - pad.right, y); ctx.stroke();
        ctx.fillStyle = isRound ? "#e2e8f0" : "#94a3b8";
        ctx.fillText(fmtPrice(p), w - pad.right + 6, y + 3.5);
      }

      ctx.save();
      ctx.beginPath();
      ctx.rect(pad.left, pad.top - 2, plotW, plotH + 4);
      ctx.clip();

      view.forEach((c, idx) => {
        const x0 = pad.left + idx * colW + 4;
        const cellW = Math.max(62, colW - 8);
        const up = (c.close ?? c.open) >= c.open;

        ctx.fillStyle = up ? "#22c55e" : "#ef4444";
        const bTop = yOf(Math.max(c.open, c.close));
        const bBot = yOf(Math.min(c.open, c.close));
        ctx.fillRect(x0, bTop, 4, Math.max(4, bBot - bTop));

        c.rows.forEach(r => {
          const cy = yOf(r.price) - rowH / 2;
          const bx = x0 + 7;
          const hw = (cellW - 8) / 2;
          if (r.sellImb) { ctx.fillStyle = "rgba(239,68,68,0.38)"; ctx.fillRect(bx, cy + 1, hw - 1, rowH - 2); }
          if (r.buyImb) { ctx.fillStyle = "rgba(34,197,94,0.38)"; ctx.fillRect(bx + hw + 1, cy + 1, hw - 1, rowH - 2); }
          if (r.price === c.poc) { ctx.strokeStyle = "#f59e0b"; ctx.strokeRect(bx, cy + 1, cellW - 8, rowH - 2); }

          ctx.font = "10px monospace";
          ctx.textAlign = "right"; ctx.fillStyle = r.sellImb ? "#f8fafc" : "#94a3b8";
          ctx.fillText(String(r.bid), bx + hw - 3, cy + rowH * 0.72);
          ctx.textAlign = "left"; ctx.fillStyle = r.buyImb ? "#f8fafc" : "#94a3b8";
          ctx.fillText(String(r.ask), bx + hw + 4, cy + rowH * 0.72);
        });
      });
      ctx.restore();

      view.forEach((c, idx) => {
        const x0 = pad.left + idx * colW + 4;
        const cellW = Math.max(62, colW - 8);
        if (c.stackedBuy || c.stackedSell || c.candleType.includes("TRAP")) {
          ctx.textAlign = "center";
          ctx.font = "bold 9px sans-serif";
          ctx.fillStyle = c.candleType.includes("TRAP") ? "#f59e0b" : c.stackedBuy ? "#22c55e" : "#ef4444";
          ctx.fillText(c.candleType.includes("TRAP") ? "⚠ TRAP" : c.stackedBuy ? "⚡BUY IMB" : "⚡SELL IMB", x0 + cellW / 2, 14);
        }

        const fBase = pad.top + plotH;
        ctx.textAlign = "center";
        ctx.font = "bold 10px monospace";
        ctx.fillStyle = c.delta >= 0 ? "#22c55e" : "#ef4444";
        ctx.fillText(`Δ ${c.delta >= 0 ? "+" : ""}${c.delta} (${c.deltaPct}%)`, x0 + cellW / 2, fBase + 16);
        ctx.font = "10px monospace";
        ctx.fillStyle = "#cbd5e1";
        ctx.fillText(`Vol:${c.totalVol} | CVD:${c.cvd}`, x0 + cellW / 2, fBase + 32);
        ctx.fillStyle = "#94a3b8";
        ctx.fillText(c.timeLabel, x0 + cellW / 2, fBase + 50);
        ctx.fillStyle = "#64748b";
        ctx.font = "bold 10px sans-serif";
        ctx.fillText(c.dateLabel || "", x0 + cellW / 2, fBase + 66);
        ctx.textAlign = "left";
      });

      if (data.lastLtp && data.lastLtp >= minP && data.lastLtp <= maxP) {
        const ly = yOf(data.lastLtp);
        ctx.save();
        ctx.strokeStyle = "#10b981";
        ctx.setLineDash([2, 3]);
        ctx.beginPath(); ctx.moveTo(pad.left, ly); ctx.lineTo(w - pad.right, ly); ctx.stroke();
        ctx.restore();
        drawPricePill(w - pad.right, ly, fmtPrice(data.lastLtp), "#10b981", "#052e16");
      }

      if (data.spotLtp && data.spotLtp >= minP && data.spotLtp <= maxP) {
        const sy = yOf(data.spotLtp);
        ctx.save();
        ctx.strokeStyle = "#38bdf8";
        ctx.setLineDash([3, 3]);
        ctx.beginPath(); ctx.moveTo(pad.left, sy); ctx.lineTo(w - pad.right, sy); ctx.stroke();
        ctx.restore();
        drawPricePill(w - pad.right, sy, "S " + fmtPrice(data.spotLtp), "#0284c7", "#f8fafc");
      }

      if (data.oi && document.getElementById("chkShowOi").checked) {
        const oi = data.oi;
        const maxOi = Math.max(1, ...oi.strikes.map(s => Math.max(s.callOi, s.putOi)));
        oi.strikes.forEach(s => {
          if (s.strike < minP || s.strike > maxP) return;
          const y = yOf(s.strike);
          const ceLen = (s.callOi / maxOi) * 75;
          const peLen = (s.putOi / maxOi) * 75;
          ctx.fillStyle = "rgba(239,68,68,0.32)";
          ctx.fillRect(w - pad.right - ceLen, y - 5, ceLen, 4);
          ctx.fillStyle = "rgba(34,197,94,0.32)";
          ctx.fillRect(w - pad.right - peLen, y + 1, peLen, 4);
        });

        [
          { price: oi.maxCallOiStrike, color: "#ef4444", tag: "CE " + oi.maxCallOiStrike },
          { price: oi.maxPutOiStrike, color: "#22c55e", tag: "PE " + oi.maxPutOiStrike },
          { price: oi.maxPain, color: "#c084fc", tag: "MP " + oi.maxPain }
        ].forEach(ln => {
          if (!ln.price || ln.price < minP || ln.price > maxP) return;
          const y = yOf(ln.price);
          ctx.save();
          ctx.strokeStyle = ln.color;
          ctx.setLineDash([6, 4]);
          ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(w - pad.right, y); ctx.stroke();
          ctx.restore();
          drawPricePill(w - pad.right, y, ln.tag, ln.color, "#0b1120");
        });
      }

      loadLines(data.symbol).forEach(ln => {
        if (ln.price < minP || ln.price > maxP) return;
        const y = yOf(ln.price);
        ctx.strokeStyle = ln.color;
        ctx.lineWidth = 1.6;
        ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(w - pad.right, y); ctx.stroke();
        ctx.lineWidth = 1;
        drawPricePill(w - pad.right, y, fmtPrice(ln.price), ln.color, "#0b1120");
      });

      if (hover && hover.x >= pad.left && hover.x <= w - pad.right && hover.y >= pad.top && hover.y <= pad.top + plotH) {
        const hp = pOf(hover.y);
        ctx.save();
        ctx.strokeStyle = lineToolActive ? document.getElementById("lineColor").value : "#64748b";
        ctx.setLineDash([4, 4]);
        ctx.beginPath();
        ctx.moveTo(pad.left, hover.y); ctx.lineTo(w - pad.right, hover.y);
        if (!lineToolActive) { ctx.moveTo(hover.x, pad.top); ctx.lineTo(hover.x, pad.top + plotH); }
        ctx.stroke();
        ctx.restore();
        drawPricePill(w - pad.right, hover.y, fmtPrice(hp), "#334155", "#f8fafc");

        const colIdx = Math.floor((hover.x - pad.left) / colW);
        if (colIdx >= 0 && colIdx < view.length) {
          const dt = view[colIdx].dateTimeLabel || view[colIdx].timeLabel;
          const bw = 96, bx = Math.max(pad.left, Math.min(w - pad.right - bw, hover.x - bw / 2));
          ctx.fillStyle = "#334155";
          ctx.fillRect(bx, pad.top + plotH + 40, bw, 18);
          ctx.fillStyle = "#f8fafc";
          ctx.font = "bold 10px monospace";
          ctx.textAlign = "center";
          ctx.fillText(dt, bx + bw / 2, pad.top + plotH + 53);
          ctx.textAlign = "left";
        }
      }
    }

    canvas.addEventListener("mousedown", (e) => {
      if (!chartGeo || !latestData) return;
      const rect = canvas.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;

      if (lineToolActive) {
        if (y >= chartGeo.pad.top && y <= chartGeo.pad.top + chartGeo.plotH && x <= chartGeo.w - chartGeo.pad.right) {
          const price = chartGeo.pOf(y);
          const lines = loadLines(latestData.symbol);
          lines.push({ price, color: document.getElementById("lineColor").value });
          saveLines(latestData.symbol, lines);
          draw(latestData);
        }
        return;
      }
      dragState = { startX: e.clientX, startOffset: scrollOffset };
      canvas.style.cursor = "grabbing";
    });

    window.addEventListener("mousemove", (e) => {
      const rect = canvas.getBoundingClientRect();
      hover = { x: e.clientX - rect.left, y: e.clientY - rect.top };
      if (dragState && chartGeo && latestData) {
        const dx = e.clientX - dragState.startX;
        const colsMoved = Math.round(dx / Math.max(30, chartGeo.colW));
        const maxOff = Math.max(0, (latestData.candles || []).length - viewCount);
        scrollOffset = Math.max(0, Math.min(maxOff, dragState.startOffset + colsMoved));
      }
      if (latestData) draw(latestData);
    });

    window.addEventListener("mouseup", () => {
      if (dragState) {
        dragState = null;
        canvas.style.cursor = lineToolActive ? "crosshair" : "grab";
      }
    });

    canvas.addEventListener("mouseleave", () => {
      hover = null;
      if (latestData) draw(latestData);
    });

    canvas.addEventListener("wheel", (e) => {
      if (!latestData) return;
      e.preventDefault();
      const maxOff = Math.max(0, (latestData.candles || []).length - viewCount);
      const step = (e.deltaY > 0 || e.deltaX > 0) ? -1 : 1;
      scrollOffset = Math.max(0, Math.min(maxOff, scrollOffset + step));
      draw(latestData);
    }, { passive: false });

    async function poll() {
      try {
        const res = await fetch("/api/state");
        const data = await res.json();
        draw(data);
      } catch (e) {}
    }
    setInterval(poll, 500);
    poll();
  </script>
</body>
</html>
"""


def start_http_server(hub: MultiSymbolHub, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/api/state":
                body = json.dumps(hub.get().to_dict()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif parsed.path == "/api/config":
                qs = parse_qs(parsed.query)
                if "symbol" in qs:
                    hub.set_active(qs["symbol"][0])
                active = hub.get()
                tf = int(qs["tf"][0]) if "tf" in qs else None
                ratio = float(qs["ratio"][0]) if "ratio" in qs else None
                min_vol = int(qs["min_vol"][0]) if "min_vol" in qs else None
                tick = float(qs["tick"][0]) if "tick" in qs else None
                active.update_config(timeframe_sec=tf, ratio=ratio, min_vol=min_vol, tick_size=tick)
                body = json.dumps({"ok": True, "symbol": active.symbol}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                body = LIVE_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run_demo_feed(hub: MultiSymbolHub) -> None:
    now = int(time.time())
    configs = {
        "NIFTY": {"price": 25620.0, "min": 25525.0, "max": 26125.0, "step": 5.0, "prem": 65.0},
        "SENSEX": {"price": 84100.0, "min": 83850.0, "max": 85150.0, "step": 10.0, "prem": 400.0},
    }
    total_steps = 22500 // 15
    for sym, cfg in configs.items():
        st = hub.get(sym)
        st.set_status(f"DEMO MODE ({sym} 1-Day session + Live Kotak OI if .env key set)")
        p = cfg["price"]
        for idx, offset in enumerate(range(22500, 0, -15)):
            ts = now - offset
            phase = idx / max(1, total_steps)
            drift = 3.0 if phase < 0.35 else (-2.2 if phase < 0.65 else 2.4)
            step = random.choice([-2, -1, 0, 1, 2]) * cfg["step"] + drift * (cfg["step"] / 5.0)
            p = max(cfg["min"], min(cfg["max"], round((p + step) / cfg["step"]) * cfg["step"]))
            bid, ask = p - 1.0, p + 1.0
            ltp = ask if random.random() > (0.35 if drift > 0 else 0.65) else bid
            st.on_tick(ltp=ltp, ltq=random.randint(40, 240), best_bid=bid, best_ask=ask, ts=ts)
        cfg["price"] = p
        st.set_spot(p - cfg["prem"])

    while True:
        for sym, cfg in configs.items():
            st = hub.get(sym)
            step = random.choice([-2, -1, 0, 1, 2]) * cfg["step"]
            cfg["price"] = max(cfg["min"], min(cfg["max"], cfg["price"] + step))
            p = cfg["price"]
            bid, ask = p - 1.0, p + 1.0
            ltp = ask if random.random() > 0.45 else bid
            st.set_spot(p - cfg["prem"])
            st.on_tick(ltp=ltp, ltq=random.randint(25, 225), best_bid=bid, best_ask=ask)
        time.sleep(0.4)


def fetch_option_chain_oi(
    consumer_key: str, underlying: str = "NIFTY", expiry: Optional[str] = None
) -> Optional[dict]:
    """Fetch live Option Chain from Kotak Neo and compute Max Pain, PCR, Future token, and OI Walls."""
    from neo_api_client import NeoAPI

    sym_key = "SENSEX" if "SENSEX" in underlying.upper() else "NIFTY"
    exchange = SYMBOL_PRESETS[sym_key]["fo_exchange"]
    client = NeoAPI(consumer_key=consumer_key, environment="prod")
    kwargs = {"exchange": exchange, "underlying": sym_key, "count": 40}
    if expiry:
        kwargs["expiry"] = expiry
    resp = client.option_chain(**kwargs)
    if not isinstance(resp, dict) or not resp.get("call") or not resp.get("put"):
        return None

    strike_map: dict[int, dict] = {}
    for side, items in (("call", resp.get("call", [])), ("put", resp.get("put", []))):
        for item in items:
            inst = item.get("inst") or {}
            oi = item.get("oi") or {}
            quote = item.get("quote") or {}
            try:
                strike = int(float(inst.get("strkPrc") or 0))
            except (TypeError, ValueError):
                continue
            if strike <= 0:
                continue
            entry = strike_map.setdefault(
                strike,
                {
                    "strike": strike,
                    "callOi": 0,
                    "callOiChg": 0,
                    "callLtp": 0.0,
                    "putOi": 0,
                    "putOiChg": 0,
                    "putLtp": 0.0,
                },
            )
            cur_oi = int(float(oi.get("cur") or 0))
            prev_oi = int(float(oi.get("prev") or 0))
            ltp = round(float(quote.get("ltp") or 0.0), 2)
            if side == "call":
                entry["callOi"] = cur_oi
                entry["callOiChg"] = cur_oi - prev_oi
                entry["callLtp"] = ltp
            else:
                entry["putOi"] = cur_oi
                entry["putOiChg"] = cur_oi - prev_oi
                entry["putLtp"] = ltp

    strikes = [strike_map[k] for k in sorted(strike_map.keys())]
    if not strikes:
        return None

    total_ce_oi = sum(s["callOi"] for s in strikes)
    total_pe_oi = sum(s["putOi"] for s in strikes)
    pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 0.0
    max_ce_strike = max(strikes, key=lambda s: s["callOi"])["strike"]
    max_pe_strike = max(strikes, key=lambda s: s["putOi"])["strike"]

    best_pain_strike = strikes[0]["strike"]
    min_payout = None
    for cand in strikes:
        s_px = cand["strike"]
        payout = sum(max(0, s_px - x["strike"]) * x["callOi"] + max(0, x["strike"] - s_px) * x["putOi"] for x in strikes)
        if min_payout is None or payout < min_payout:
            min_payout = payout
            best_pain_strike = s_px

    spot_info = resp.get("spot") or {}
    fut_info = resp.get("future") or {}
    spot_ltp = float(spot_info.get("ltp") or 0.0)
    if spot_ltp > 0 and len(strikes) > 15:
        nearest_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i]["strike"] - spot_ltp))
        lo = max(0, nearest_idx - 7)
        hi = min(len(strikes), lo + 15)
        lo = max(0, hi - 15)
        visible_strikes = strikes[lo:hi]
    else:
        visible_strikes = strikes[:15]

    return {
        "expiry": (resp.get("common_data") or {}).get("expiryDt", "--"),
        "totalCallOi": total_ce_oi,
        "totalPutOi": total_pe_oi,
        "pcr": pcr,
        "maxCallOiStrike": max_ce_strike,
        "maxPutOiStrike": max_pe_strike,
        "maxPain": best_pain_strike,
        "spotLtp": spot_ltp,
        "futureToken": str(fut_info.get("exchId") or ""),
        "futureSymbol": str(fut_info.get("symbol") or ""),
        "futureLtp": float(fut_info.get("ltp") or 0.0),
        "updatedAt": time.strftime("%H:%M:%S"),
        "strikes": visible_strikes,
    }


def _extract_sorted_expiries(raw: Any) -> List[str]:
    """Normalize ISO expiry date strings from client.expiries() response."""
    items: List[str] = []
    if isinstance(raw, dict):
        for key in ("expiries", "data", "expiryDates", "result"):
            val = raw.get(key)
            if isinstance(val, list):
                items.extend(str(x) for x in val if x)
    elif isinstance(raw, list):
        items.extend(str(x) for x in raw if x)
    iso = sorted({x[:10] for x in items if len(x) >= 10 and x[4] == "-"})
    return iso


def fetch_next_expiry_option_chain(consumer_key: str, underlying: str = "NIFTY") -> Optional[dict]:
    """Fetch next-expiry Option Chain from Kotak Neo for live Calendar Spreads (no TOTP needed)."""
    try:
        from neo_api_client import NeoAPI

        sym_key = "SENSEX" if "SENSEX" in underlying.upper() else "NIFTY"
        exchange = SYMBOL_PRESETS[sym_key]["fo_exchange"]
        client = NeoAPI(consumer_key=consumer_key, environment="prod")
        exp_resp = client.expiries(exchange=exchange, underlying=sym_key, instrument_type="option")
        dates = _extract_sorted_expiries(exp_resp)
        if len(dates) < 2:
            return None
        return fetch_option_chain_oi(consumer_key, underlying=sym_key, expiry=dates[1])
    except Exception:
        return None


def start_oi_poller(hub: MultiSymbolHub) -> None:
    consumer_key = os.getenv("KOTAK_CONSUMER_KEY", "").strip()
    if not consumer_key or "your_" in consumer_key:
        return

    def loop():
        while True:
            for sym in ("NIFTY", "SENSEX"):
                try:
                    oi = fetch_option_chain_oi(consumer_key, underlying=sym)
                    if oi:
                        st = hub.get(sym)
                        st.set_oi_data(oi)
                        if oi.get("spotLtp", 0) > 0:
                            st.set_spot(oi["spotLtp"])
                except Exception:
                    pass
            time.sleep(15)

    threading.Thread(target=loop, daemon=True).start()


def resolve_token_from_csv(exchange_segment: str, symbol: str) -> tuple[str, str]:
    """Find nearest unexpired FUTIDX from downloaded CSV."""
    data_dir = BASE_DIR / "data"
    csv_map = {
        "nse_fo": data_dir / "nse_fo.csv",
        "bse_fo": data_dir / "bse_fo.csv",
        "nse_cm": data_dir / "nse_cm-v1.csv",
        "bse_cm": data_dir / "bse_cm-v1.csv",
    }
    csv_path = csv_map.get(exchange_segment)
    if not csv_path or not csv_path.exists():
        return "", ""

    matches = []
    with csv_path.open("r", encoding="utf-8", errors="ignore") as f:
        reader = csv.DictReader(f)
        for row in reader:
            sym_name = (row.get("pSymbolName") or "").strip().upper()
            inst_type = (row.get("pInstType") or "").strip().upper()
            if sym_name != symbol:
                continue
            if exchange_segment.endswith("_fo") and inst_type in ("FUTIDX", "FUTSTK"):
                exp = int(float(row.get("pExpiryDate") or 0))
                matches.append((exp, str(row.get("pSymbol") or ""), str(row.get("pTrdSymbol") or "")))

    if not matches:
        return "", ""
    matches.sort(key=lambda x: x[0])
    _, tok, trd_sym = matches[0]
    return tok, trd_sym


async def run_kotak_live_feed(hub: MultiSymbolHub) -> None:
    import pyotp
    from neo_api_client import NeoAPI
    from neo_api_client.websocket.feed import WsToken

    consumer_key = os.getenv("KOTAK_CONSUMER_KEY", "").strip()
    ucc = os.getenv("KOTAK_UCC", "").strip()
    mobile = os.getenv("KOTAK_MOBILE_NUMBER", "").strip()
    if mobile and mobile.isdigit() and len(mobile) == 10:
        mobile = "+91" + mobile
    mpin = os.getenv("KOTAK_MPIN", "").strip()
    totp_secret = os.getenv("KOTAK_TOTP_SECRET", "").strip().replace(" ", "")

    if not all([consumer_key, ucc, mobile, mpin]) or "your_" in consumer_key:
        raise ValueError("Please copy env.example to .env and fill your Kotak Neo credentials first.")

    if totp_secret and not totp_secret.isdigit() and len(totp_secret) >= 16:
        totp_code = pyotp.TOTP(totp_secret).now()
    else:
        totp_code = input("Enter fresh 6-digit TOTP from Authenticator: ").strip()

    for sym in ("NIFTY", "SENSEX"):
        hub.get(sym).set_status("Logging into Kotak Neo API v2 (TOTP)...")

    client = NeoAPI(consumer_key=consumer_key, environment="prod")
    client.totp_login(mobile_number=mobile, ucc=ucc, totp=totp_code)
    client.totp_validate(mpin=mpin)

    # Resolve both NIFTY and SENSEX live future tokens (via option_chain first, then CSV fallback).
    fut_route: Dict[str, str] = {}
    spot_route: Dict[str, str] = {}
    scrip_tokens: List[WsToken] = []
    index_tokens: List[WsToken] = []

    for sym, cfg in SYMBOL_PRESETS.items():
        oi = fetch_option_chain_oi(consumer_key, underlying=sym)
        tok = (oi or {}).get("futureToken", "")
        trd_sym = (oi or {}).get("futureSymbol", sym)
        if not tok:
            tok, csv_sym = resolve_token_from_csv(cfg["fo_exchange"], sym)
            if csv_sym:
                trd_sym = csv_sym
        if tok:
            fut_route[tok] = sym
            scrip_tokens.append(WsToken(cfg["fo_exchange"], tok))
            hub.get(sym).set_status(f"Connected! Streaming {trd_sym} ({cfg['fo_exchange']}:{tok}) + {sym} Spot + Live OI")
        spot_route[cfg["spot_token"]] = sym
        index_tokens.append(WsToken(cfg["cm_exchange"], cfg["spot_token"]))

    if not scrip_tokens:
        raise RuntimeError("Could not resolve NIFTY/SENSEX future tokens.")

    async with client.create_websocket() as ws:
        await ws.subscribe_scrips(scrip_tokens)
        await ws.subscribe_depth(scrip_tokens)
        try:
            await ws.subscribe_index(index_tokens)
        except Exception:
            pass

        async for message in ws:
            msg_type = getattr(message, "type", "")
            msg_tok = str(getattr(message, "instrument_token", "") or "")
            ltp = float(getattr(message, "last_traded_price", 0.0) or 0.0)

            if msg_type == "index" or msg_tok in spot_route:
                sym = spot_route.get(msg_tok, "NIFTY")
                if ltp > 0:
                    hub.get(sym).set_spot(ltp)
                continue

            sym = fut_route.get(msg_tok)
            if not sym:
                continue
            st = hub.get(sym)
            ltq = int(getattr(message, "last_trade_qty", 0) or 0)
            total_vol = int(getattr(message, "volume_traded_today", 0) or 0)
            buy_levels = getattr(message, "buy", None) or []
            sell_levels = getattr(message, "sell", None) or []
            best_bid = float(buy_levels[0].price) if buy_levels else 0.0
            best_ask = float(sell_levels[0].price) if sell_levels else 0.0
            if best_bid > 0 or best_ask > 0:
                with st.lock:
                    if best_bid > 0:
                        st.best_bid = best_bid
                    if best_ask > 0:
                        st.best_ask = best_ask
            if ltp > 0:
                st.on_tick(ltp=ltp, ltq=ltq, best_bid=best_bid, best_ask=best_ask, total_vol=total_vol)


def main():
    parser = argparse.ArgumentParser(description="Kotak Neo Live NIFTY/SENSEX Footprint & OI Dashboard")
    parser.add_argument("--demo", action="store_true", help="Run simulated tick stream without TOTP login")
    args = parser.parse_args()

    timeframe = int(os.getenv("TIMEFRAME_SECONDS", "60"))
    ratio = float(os.getenv("IMBALANCE_RATIO", "3.0"))
    min_vol = int(os.getenv("IMBALANCE_MIN_VOL", "40"))
    symbol = os.getenv("SYMBOL", "NIFTY")
    port = int(os.getenv("PORT", "8765"))

    hub = MultiSymbolHub(initial_symbol=symbol, timeframe=timeframe, ratio=ratio, min_vol=min_vol)
    start_http_server(hub, port)
    start_oi_poller(hub)
    print(f"Live NIFTY & SENSEX Footprint Dashboard running at http://127.0.0.1:{port}")

    if args.demo:
        run_demo_feed(hub)
    else:
        asyncio.run(run_kotak_live_feed(hub))


if __name__ == "__main__":
    main()
