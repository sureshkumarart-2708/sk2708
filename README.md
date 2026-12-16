# Kotak Safe Paper Trader (Footprint & Imbalance Edition)

> **Safety First:** `PAPER_TRADING_ONLY=true` and `ENABLE_LIVE_ORDERS=false`. No live orders are placed.

## Files
- `kotak_footprint_live.py` — Kotak Neo API v2 (TOTP) Live WebSocket Footprint Server (`http://127.0.0.1:8765`).
- `footprint_engine.py` — Tick-to-Footprint Bid x Ask aggregator, Diagonal Imbalance, POC, and Delta calculator.
- `footprint.html` — Offline interactive Footprint & Imbalance Candle simulator.
- `index.html` — Interactive Candlestick + EMA/VWAP + Trap Filter simulator.
- `.env.example` — Copy to `.env` locally with your Kotak Neo API v2 credentials.

## Quick Run
1. Copy `.env.example` to `.env` and fill your Kotak Neo API v2 details (`KOTAK_CONSUMER_KEY`, `KOTAK_UCC`, `KOTAK_MOBILE_NUMBER`, `KOTAK_MPIN`, `KOTAK_TOTP_SECRET`).
2. To test offline/demo stream right now:
   ```powershell
   python kotak_footprint_live.py --demo
   ```
3. During market hours (9:15 AM - 3:30 PM IST) for live Kotak Neo Footprint:
   ```powershell
   python kotak_footprint_live.py
   ```
4. Open `http://127.0.0.1:8765` in your browser.
