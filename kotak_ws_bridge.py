"""Full Kotak TOTP (Base32) + Live Tick WebSocket + Margin Query Bridge.

Maintains strict 100% Paper-Trading & Read-Only Safety:
- Never executes real orders; authenticates read-only market stream & margin API.
- Requires a valid Base32 Authenticator Secret Key (>=16 chars A-Z, 2-7) for auto-TOTP.
"""

from __future__ import annotations

import asyncio
import csv
import os
import re
import threading
import time
import warnings
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pyotp

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
_VOL_PATH = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip() or os.getenv("PERSISTENT_DIR", "").strip()
STORAGE_DIR = Path(_VOL_PATH) if (_VOL_PATH and Path(_VOL_PATH).exists()) else BASE_DIR
ENV_FILE = STORAGE_DIR / ".env"

SYMBOL_WS_PRESETS = {
    "NIFTY": {"fo_exchange": "nse_fo", "cm_exchange": "nse_cm", "spot_token": "Nifty 50"},
    "SENSEX": {"fo_exchange": "bse_fo", "cm_exchange": "bse_cm", "spot_token": "SENSEX"},
}


def normalize_base32(secret: str) -> str:
    s = str(secret or "").strip()
    if "otpauth://" in s.lower():
        m = re.search(r"[?&]secret=([A-Za-z2-7=]+)", s, re.IGNORECASE)
        if m:
            s = m.group(1)
    return re.sub(r"\s+", "", s).upper()


def is_valid_base32_totp(secret: str) -> bool:
    """Return True if secret is a real Base32 TOTP key (>=16 chars), NOT a 6-digit OTP."""
    s = normalize_base32(secret)
    if not s or s.isdigit() or len(s) < 16:
        return False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            code = pyotp.TOTP(s).now()
        return bool(code and len(code) == 6 and code.isdigit())
    except Exception:
        return False


def save_totp_secret(
    secret: Optional[str] = None,
    mpin: Optional[str] = None,
    ucc: Optional[str] = None,
    mobile_number: Optional[str] = None,
    env_path: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Validate Base32 TOTP secret (and optional MPIN/UCC/Mobile) and persist safely into .env."""
    raw_s = str(secret or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", raw_s):
        return False, "That looks like your Kotak Consumer Key (already saved!). Paste only the Base32 TOTP Setup Key (A-Z, 2-7 without hyphens)."
    norm = normalize_base32(raw_s)
    updates: Dict[str, str] = {}
    if norm:
        if not is_valid_base32_totp(norm):
            return False, "Invalid TOTP key: Enter your Authenticator Base32 Secret Key (16+ chars A-Z/2-7, NOT the 6-digit OTP)."
        updates["KOTAK_TOTP_SECRET"] = norm

    if mpin and mpin.strip():
        clean_mpin = mpin.strip()
        if not (clean_mpin.isdigit() and 4 <= len(clean_mpin) <= 8):
            return False, "Invalid MPIN format (must be 4-8 digits)."
        updates["KOTAK_MPIN"] = clean_mpin

    if ucc and ucc.strip():
        clean_ucc = re.sub(r"\s+", "", ucc.strip()).upper()
        if not re.fullmatch(r"[A-Z0-9]{3,16}", clean_ucc):
            return False, "Invalid UCC format (expected 3-16 alphanumeric chars, e.g. Z1CLJ)."
        updates["KOTAK_UCC"] = clean_ucc

    if mobile_number and mobile_number.strip():
        clean_mob = re.sub(r"\s+", "", mobile_number.strip())
        digits = re.sub(r"\D", "", clean_mob)
        if len(digits) < 10:
            return False, "Invalid Mobile Number (enter 10-digit mobile or +91XXXXXXXXXX)."
        updates["KOTAK_MOBILE_NUMBER"] = clean_mob

    if not updates:
        return False, "Invalid TOTP key: Enter your Authenticator Base32 Secret Key (16+ chars A-Z/2-7, NOT the 6-digit OTP)."

    target = env_path or ENV_FILE
    lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []

    seen = set()
    new_lines = []
    for ln in lines:
        stripped = ln.strip()
        replaced = False
        for k, v in updates.items():
            if stripped.startswith(f"{k}="):
                new_lines.append(f"{k}={v}")
                seen.add(k)
                replaced = True
                break
        if not replaced:
            new_lines.append(ln)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")

    target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    for k, v in updates.items():
        os.environ[k] = v
    return True, "Kotak credentials validated & saved securely."


def resolve_future_token(exchange_segment: str, symbol: str) -> Tuple[str, str]:
    """Find nearest unexpired FUTIDX token & trading symbol from CSV."""
    csv_map = {"nse_fo": DATA_DIR / "nse_fo.csv", "bse_fo": DATA_DIR / "bse_fo.csv"}
    csv_path = csv_map.get(exchange_segment)
    if not csv_path or not csv_path.exists():
        return "", ""
    matches = []
    with csv_path.open("r", encoding="utf-8", errors="ignore") as f:
        for row in csv.DictReader(f):
            if (row.get("pSymbolName") or "").strip().upper() != symbol:
                continue
            if (row.get("pInstType") or "").strip().upper() in ("FUTIDX", "FUTSTK"):
                exp = int(float(row.get("pExpiryDate") or 0))
                matches.append((exp, str(row.get("pSymbol") or ""), str(row.get("pTrdSymbol") or "")))
    if not matches:
        return "", ""
    matches.sort(key=lambda x: x[0])
    return matches[0][1], matches[0][2]


def resolve_option_token(exchange_segment: str, symbol: str, strike: int, opt_type: str) -> str:
    """Resolve nearest unexpired option instrument token from downloaded Scrip Master CSV."""
    csv_map = {"nse_fo": DATA_DIR / "nse_fo.csv", "bse_fo": DATA_DIR / "bse_fo.csv"}
    csv_path = csv_map.get(exchange_segment)
    if not csv_path or not csv_path.exists():
        return ""
    ot = opt_type.upper().strip()
    matches = []
    with csv_path.open("r", encoding="utf-8", errors="ignore") as f:
        for row in csv.DictReader(f):
            if (row.get("pSymbolName") or "").strip().upper() != symbol:
                continue
            if (row.get("pOptionType") or "").strip().upper() != ot:
                continue
            try:
                sp = int(round(float(row.get("dStrikePrice;") or row.get("pStrikePrice") or 0) / (100.0 if float(row.get("dStrikePrice;") or 0) > 1000000 else 1.0)))
            except Exception:
                continue
            if sp == int(strike):
                exp = int(float(row.get("pExpiryDate") or 0))
                matches.append((exp, str(row.get("pSymbol") or "")))
    if not matches:
        return ""
    matches.sort(key=lambda x: x[0])
    return matches[0][1]


class KotakLiveSessionBridge:
    """Manages Full 2FA Kotak TOTP Session, Real-Time WebSocket Ticks, and Broker Margin API."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.client: Any = None
        self.authenticated: bool = False
        self.ws_state: str = "IDLE"
        self.last_error: str = ""
        self.connected_at: str = ""
        self.ticks_received: int = 0
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.live_ticks: Dict[str, Dict[str, Any]] = {
            "NIFTY": {"spot_ltp": 0.0, "fut_ltp": 0.0, "best_bid": 0.0, "best_ask": 0.0, "fut_sym": "", "updated_at": "--"},
            "SENSEX": {"spot_ltp": 0.0, "fut_ltp": 0.0, "best_bid": 0.0, "best_ask": 0.0, "fut_sym": "", "updated_at": "--"},
        }
        self.last_margin: Dict[str, Any] = {"source": "ESTIMATE", "margin": 0.0, "detail": "Not queried yet"}

    def clear_live_ticks(self) -> None:
        """Reset cached WS/demo ticks so stale demo numbers never pollute live feeds."""
        with self.lock:
            for sym in ("NIFTY", "SENSEX"):
                fut_sym = self.live_ticks[sym].get("fut_sym", "")
                self.live_ticks[sym] = {
                    "spot_ltp": 0.0,
                    "fut_ltp": 0.0,
                    "best_bid": 0.0,
                    "best_ask": 0.0,
                    "fut_sym": fut_sym,
                    "updated_at": "--",
                }
            if not self.authenticated:
                self.ticks_received = 0

    def _read_env_var(self, key: str) -> str:
        candidates = [ENV_FILE]
        base_env = BASE_DIR / ".env"
        if base_env != ENV_FILE and ENV_FILE.name == ".env":
            candidates.append(base_env)
        for path in candidates:
            if path.exists():
                for ln in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    s = ln.strip()
                    if s.startswith(f"{key}="):
                        val = s.split("=", 1)[1].strip()
                        if val:
                            return val
        return os.getenv(key, "").strip()

    def _effective_secret(self) -> str:
        return normalize_base32(self._read_env_var("KOTAK_TOTP_SECRET"))

    def _effective_mpin(self) -> str:
        return self._read_env_var("KOTAK_MPIN")

    def _effective_ucc(self) -> str:
        return self._read_env_var("KOTAK_UCC").upper()

    def _effective_mobile(self) -> str:
        mob = self._read_env_var("KOTAK_MOBILE_NUMBER")
        if mob and mob.isdigit() and len(mob) == 10:
            return "+91" + mob
        return mob

    def get_totp_mode(self) -> str:
        sec = self._effective_secret()
        if is_valid_base32_totp(sec):
            return "BASE32_READY"
        if sec.isdigit() and len(sec) == 6:
            return "OTP_6_DIGIT_ONLY"
        return "MISSING"

    def get_status(self, demo_mode: bool = False) -> Dict[str, Any]:
        totp_mode = self.get_totp_mode()
        with self.lock:
            ws = "DEMO_SIM" if demo_mode else (
                self.ws_state if self.ws_state not in ("IDLE",) else ("WAITING_BASE32" if totp_mode != "BASE32_READY" else "READY")
            )
            ucc_val = self._effective_ucc()
            mob_val = self._effective_mobile()
            mpin_val = self._effective_mpin()
            return {
                "totp_mode": totp_mode,
                "has_base32": totp_mode == "BASE32_READY",
                "has_mpin": bool(mpin_val),
                "has_ucc": bool(ucc_val),
                "has_mobile": bool(mob_val),
                "has_consumer_key": bool(self._read_env_var("KOTAK_CONSUMER_KEY")),
                "ucc_hint": ucc_val,
                "mobile_hint": (f"******{mob_val[-4:]}" if len(mob_val) >= 4 else ""),
                "mpin_hint": ("Saved (••••••)" if mpin_val else ""),
                "authenticated": self.authenticated,
                "ws_state": ws,
                "connected_at": self.connected_at or "--",
                "ticks_received": self.ticks_received,
                "last_error": self.last_error or "--",
                "live_ticks": {k: dict(v) for k, v in self.live_ticks.items()},
                "last_margin": dict(self.last_margin),
            }

    def authenticate_session(self) -> Tuple[bool, str]:
        """Authenticate Kotak Neo v2 session using Base32 TOTP + MPIN."""
        ck = self._read_env_var("KOTAK_CONSUMER_KEY")
        ucc = self._effective_ucc()
        mob = self._effective_mobile()
        mpin = self._effective_mpin()
        sec = self._effective_secret()

        if not is_valid_base32_totp(sec):
            msg = "Base32 Authenticator Secret Key required in .env (currently 6-digit OTP or empty)."
            with self.lock:
                self.authenticated = False
                self.ws_state = "WAITING_BASE32"
                self.last_error = msg
            return False, msg

        if not all([ck, ucc, mob, mpin]):
            msg = "Missing KOTAK_CONSUMER_KEY / KOTAK_UCC / KOTAK_MOBILE_NUMBER / KOTAK_MPIN."
            with self.lock:
                self.authenticated = False
                self.ws_state = "CONFIG_MISSING"
                self.last_error = msg
            return False, msg

        try:
            from neo_api_client import NeoAPI

            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                totp_code = pyotp.TOTP(sec).now()
            client = NeoAPI(consumer_key=ck, environment="prod")
            r1 = client.totp_login(mobile_number=mob, ucc=ucc, totp=totp_code) or {}
            if isinstance(r1, dict) and r1.get("error"):
                raise ValueError(f"totp_login failed: {r1.get('error')}")
            r2 = client.totp_validate(mpin=mpin) or {}
            if isinstance(r2, dict) and r2.get("error"):
                raise ValueError(f"totp_validate failed: {r2.get('error')}")
            cfg = getattr(client, "configuration", None)
            if not (getattr(cfg, "edit_token", None) and getattr(cfg, "edit_sid", None)):
                raise ValueError(f"2FA token missing after validate (login={r1}, val={r2})")
            with self.lock:
                self.client = client
                self.authenticated = True
                self.last_error = ""
                self.connected_at = time.strftime("%H:%M:%S")
            return True, "Kotak 2FA Base32 TOTP + MPIN Authenticated!"
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            with self.lock:
                self.authenticated = False
                self.ws_state = "AUTH_ERROR"
                self.last_error = err[:180]
            return False, err

    def query_margin_required(
        self, symbol: str, strike: int, opt_type: str, qty: int, price: float, transaction_type: str = "S"
    ) -> Dict[str, Any]:
        """Query exact live broker margin_required() when 2FA session is active."""
        sym = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
        exch = SYMBOL_WS_PRESETS[sym]["fo_exchange"]
        with self.lock:
            client = self.client
            authed = self.authenticated

        if not authed or client is None:
            est = round(max(18000.0, price * qty * 0.45), 2)
            out = {"source": "LOCAL_ESTIMATE", "margin": est, "detail": "Authenticate Base32 TOTP for live broker margin"}
            with self.lock:
                self.last_margin = out
            return out

        tok = resolve_option_token(exch, sym, strike, opt_type)
        if not tok:
            out = {"source": "LOCAL_ESTIMATE", "margin": 22000.0, "detail": f"Token not found in {exch}.csv for {strike} {opt_type}"}
            with self.lock:
                self.last_margin = out
            return out

        try:
            resp = client.margin_required(
                exchange_segment=exch,
                price=str(round(float(price), 2)),
                order_type="MKT",
                product="NRML",
                quantity=str(int(qty)),
                instrument_token=str(tok),
                transaction_type=transaction_type,
            )
            req_m = 0.0
            if isinstance(resp, dict):
                data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                for key in ("reqdMargin", "requiredMargin", "totalMargin", "marginRequired"):
                    if data.get(key) is not None:
                        req_m = float(data[key])
                        break
            out = {
                "source": "KOTAK_BROKER_API",
                "margin": round(req_m, 2),
                "symbol": f"{sym} {strike} {opt_type}",
                "detail": str(resp)[:160],
            }
            with self.lock:
                self.last_margin = out
            return out
        except Exception as exc:
            out = {"source": "ERROR_FALLBACK", "margin": 22000.0, "detail": f"{type(exc).__name__}: {exc}"}
            with self.lock:
                self.last_margin = out
            return out

    async def _ws_stream_loop(self) -> None:
        from kotak_footprint_live import fetch_option_chain_oi
        from neo_api_client.websocket.feed import WsToken

        ok, msg = self.authenticate_session()
        if not ok:
            return

        ck = self._read_env_var("KOTAK_CONSUMER_KEY")
        fut_route: Dict[str, str] = {}
        spot_route: Dict[str, str] = {}
        scrip_tokens = []
        index_tokens = []

        for sym, cfg in SYMBOL_WS_PRESETS.items():
            tok, trd_sym = "", sym
            try:
                oi = fetch_option_chain_oi(ck, underlying=sym)
                tok = (oi or {}).get("futureToken", "")
                trd_sym = (oi or {}).get("futureSymbol", sym)
            except Exception:
                pass
            if not tok:
                tok, trd_sym = resolve_future_token(cfg["fo_exchange"], sym)
            if tok:
                fut_route[tok] = sym
                scrip_tokens.append(WsToken(cfg["fo_exchange"], tok))
                with self.lock:
                    self.live_ticks[sym]["fut_sym"] = trd_sym
            spot_route[cfg["spot_token"]] = sym
            index_tokens.append(WsToken(cfg["cm_exchange"], cfg["spot_token"]))

        with self.lock:
            self.ws_state = "CONNECTING"

        try:
            async with self.client.create_websocket() as ws:
                if scrip_tokens:
                    await ws.subscribe_scrips(scrip_tokens)
                    await ws.subscribe_depth(scrip_tokens)
                try:
                    await ws.subscribe_index(index_tokens)
                except Exception:
                    pass
                with self.lock:
                    self.ws_state = "CONNECTED"
                    self.last_error = ""

                async for message in ws:
                    if self._stop_event.is_set():
                        break
                    msg_type = getattr(message, "type", "")
                    msg_tok = str(getattr(message, "instrument_token", "") or "")
                    ltp = float(getattr(message, "last_traded_price", 0.0) or 0.0)
                    now_str = time.strftime("%H:%M:%S")

                    if msg_type == "index" or msg_tok in spot_route:
                        sym = spot_route.get(msg_tok, "NIFTY")
                        if ltp > 0:
                            with self.lock:
                                self.live_ticks[sym]["spot_ltp"] = round(ltp, 2)
                                self.live_ticks[sym]["updated_at"] = now_str
                                self.ticks_received += 1
                        continue

                    sym = fut_route.get(msg_tok)
                    if not sym:
                        continue
                    buy_levels = getattr(message, "buy", None) or []
                    sell_levels = getattr(message, "sell", None) or []
                    bid = float(buy_levels[0].price) if buy_levels else 0.0
                    ask = float(sell_levels[0].price) if sell_levels else 0.0
                    with self.lock:
                        if ltp > 0:
                            self.live_ticks[sym]["fut_ltp"] = round(ltp, 2)
                        if bid > 0:
                            self.live_ticks[sym]["best_bid"] = round(bid, 2)
                        if ask > 0:
                            self.live_ticks[sym]["best_ask"] = round(ask, 2)
                        self.live_ticks[sym]["updated_at"] = now_str
                        self.ticks_received += 1
        except Exception as exc:
            with self.lock:
                self.ws_state = "DISCONNECTED"
                self.last_error = f"{type(exc).__name__}: {exc}"[:180]

    def connect_async(self, force: bool = False) -> Tuple[bool, str]:
        if self.get_totp_mode() != "BASE32_READY":
            with self.lock:
                self.ws_state = "WAITING_BASE32"
            return False, "Waiting for Base32 Authenticator Secret Key in .env"
        if self._thread and self._thread.is_alive() and not force:
            return True, f"WebSocket worker already active ({self.ws_state})"
        if force:
            self.stop()

        self._stop_event.clear()

        def _runner() -> None:
            try:
                asyncio.run(self._ws_stream_loop())
            except Exception as exc:
                with self.lock:
                    self.ws_state = "ERROR"
                    self.last_error = str(exc)[:180]

        self._thread = threading.Thread(target=_runner, daemon=True)
        self._thread.start()
        return True, "Kotak TOTP + WebSocket connection initiated."

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        with self.lock:
            if self.ws_state == "CONNECTED":
                self.ws_state = "STOPPED"
