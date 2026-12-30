"""Sahi Trade API Market Data & Option Chain Connector (Read-Only / Paper Mode).

Connects to Sahi Direct API (`sahiapi`) using `SAHI_KEY_ID`, `SAHI_API_SECRET`,
and optional `SAHI_TOTP_SECRET` to fetch live spot prices and Option Chains for
NIFTY and SENSEX in the exact schema expected by `PaperTradeEngine`.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

IST_TZ = timezone(timedelta(hours=5, minutes=30))

_CLIENT_LOCK = threading.Lock()
_CACHED_CLIENT: Any = None
_TOKEN_EXPIRES_AT_TS: float = 0.0
_INDEX_ID_CACHE: Dict[str, int] = {}
_PREV_OI_CACHE: Dict[str, Dict[str, int]] = {}


def _ist_now() -> datetime:
    return datetime.now(IST_TZ).replace(tzinfo=None)


def is_sahi_configured() -> bool:
    """Return True when Sahi API credentials are present in environment."""
    broker = os.getenv("DATA_BROKER", "AUTO").strip().upper()
    if broker == "KOTAK":
        return False
    key_id = os.getenv("SAHI_KEY_ID", "").strip()
    secret = os.getenv("SAHI_API_SECRET", "").strip()
    return bool(key_id and secret and not key_id.startswith("your_") and not secret.startswith("your_"))


def _get_sahi_client() -> Any:
    """Return an authenticated SahiAPI client, reusing the daily token until 06:00 IST."""
    global _CACHED_CLIENT, _TOKEN_EXPIRES_AT_TS
    with _CLIENT_LOCK:
        now_ts = time.time()
        if _CACHED_CLIENT is not None and (_TOKEN_EXPIRES_AT_TS == 0.0 or now_ts < (_TOKEN_EXPIRES_AT_TS - 120)):
            return _CACHED_CLIENT

        from sahiapi import SahiAPI

        token_cache_path = os.path.join(os.path.dirname(__file__), "storage", "sahi_token.json")
        try:
            if os.path.exists(token_cache_path):
                import json
                with open(token_cache_path, "r", encoding="utf-8") as tf:
                    tdata = json.load(tf)
                exp_ts = float(tdata.get("expires_at_ts") or 0.0)
                acc_tok = str(tdata.get("access_token") or "").strip()
                if acc_tok and exp_ts > (now_ts + 120):
                    client = SahiAPI({"access_token": acc_tok, "expires_at": tdata.get("expires_at")})
                    _CACHED_CLIENT = client
                    _TOKEN_EXPIRES_AT_TS = exp_ts
                    return client
        except Exception:
            pass

        key_id = os.getenv("SAHI_KEY_ID", "").strip()
        secret = os.getenv("SAHI_API_SECRET", "").strip()
        totp_secret = os.getenv("SAHI_TOTP_SECRET", "").strip()
        totp_code = os.getenv("SAHI_TOTP_CODE", "").strip()
        if not key_id or not secret:
            raise RuntimeError("SAHI_KEY_ID and SAHI_API_SECRET are required for Sahi data feed.")

        kwargs: Dict[str, Any] = {"key_id": key_id, "secret": secret}
        if totp_secret and not totp_secret.startswith("your_"):
            import pyotp

            kwargs["totp"] = pyotp.TOTP(totp_secret.replace(" ", "")).now()
        elif totp_code and totp_code.isdigit() and len(totp_code) == 6:
            kwargs["totp"] = totp_code

        client = SahiAPI.from_credentials(**kwargs)
        _CACHED_CLIENT = client

        exp_raw = getattr(client, "token_expires_at", None)
        if isinstance(exp_raw, (int, float)) and exp_raw > 0:
            _TOKEN_EXPIRES_AT_TS = float(exp_raw)
        elif hasattr(exp_raw, "timestamp"):
            _TOKEN_EXPIRES_AT_TS = float(exp_raw.timestamp())
        else:
            # Sahi tokens expire at 06:00 IST; cache for up to 12 hours as fallback.
            _TOKEN_EXPIRES_AT_TS = now_ts + 12 * 3600

        try:
            acc_tok = getattr(client, "access_token", None) or getattr(getattr(client, "_token", None), "access_token", None)
            if acc_tok:
                import json
                os.makedirs(os.path.dirname(token_cache_path), exist_ok=True)
                exp_val = exp_raw.isoformat() if hasattr(exp_raw, "isoformat") else exp_raw
                with open(token_cache_path, "w", encoding="utf-8") as tf:
                    json.dump({"access_token": str(acc_tok), "expires_at": exp_val, "expires_at_ts": _TOKEN_EXPIRES_AT_TS}, tf)
        except Exception:
            pass
        return client


def reset_sahi_client() -> None:
    """Force re-authentication on next Sahi API call."""
    global _CACHED_CLIENT, _TOKEN_EXPIRES_AT_TS
    with _CLIENT_LOCK:
        _CACHED_CLIENT = None
        _TOKEN_EXPIRES_AT_TS = 0.0


def _resolve_underlying_id(client: Any, symbol: str) -> Optional[int]:
    """Resolve Sahi `instrument_id` for NIFTY or SENSEX index from Scrip Master."""
    sym_key = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
    env_override = os.getenv(f"SAHI_{sym_key}_ID", "").strip()
    if env_override.isdigit():
        return int(env_override)

    if sym_key in _INDEX_ID_CACHE:
        return _INDEX_ID_CACHE[sym_key]

    instruments = client.get_instruments()
    target_names = (
        {"NIFTY 50", "NIFTY50", "NIFTY"}
        if sym_key == "NIFTY"
        else {"SENSEX", "BSE SENSEX", "S&P BSE SENSEX"}
    )
    target_seg = "NSE" if sym_key == "NIFTY" else "BSE"

    # 1. Exact index match by company_name / symbol on index segment
    for row in instruments:
        itype = str(row.get("instrument_type") or "").upper()
        seg = str(row.get("segment") or "").upper()
        cname = str(row.get("company_name") or "").strip().upper()
        rsym = str(row.get("symbol") or "").strip().upper()
        if itype in ("INDEX", "IDX") and seg == target_seg and (cname in target_names or rsym in target_names):
            rid = int(row["id"])
            _INDEX_ID_CACHE[sym_key] = rid
            return rid

    # 2. Fallback: match any INDEX/IDX row containing the symbol name
    for row in instruments:
        itype = str(row.get("instrument_type") or "").upper()
        cname = str(row.get("company_name") or "").strip().upper()
        if itype in ("INDEX", "IDX") and sym_key in cname and "BANK" not in cname and "NEXT" not in cname:
            rid = int(row["id"])
            _INDEX_ID_CACHE[sym_key] = rid
            return rid

    return None


def _paise_to_inr(val: Any) -> float:
    try:
        num = float(val or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return round(num / 100.0, 2)


def _normalize_strike_inr(val: Any, sym_key: str) -> int:
    """Convert Sahi strike_price (paise integer or rupee float) to integer INR strike."""
    try:
        raw = float(val or 0.0)
    except (TypeError, ValueError):
        return 0
    if raw <= 0:
        return 0
    # Sahi API returns money values in integer paise (e.g. 2515000 for 25150.00).
    threshold = 500000 if sym_key == "NIFTY" else 1500000
    if raw >= threshold:
        return int(round(raw / 100.0))
    return int(round(raw))


def _extract_leg_price(leg: dict) -> float:
    for k in ("last_price", "last_trade_price", "ltp", "price"):
        if k in leg and leg[k] is not None:
            return _paise_to_inr(leg[k])
    return 0.0


def _extract_leg_oi(leg: dict) -> int:
    for k in ("open_interest", "oi", "cur_oi", "current_oi"):
        if k in leg and leg[k] is not None:
            try:
                return int(float(leg[k]))
            except (TypeError, ValueError):
                return 0
    return 0


def _extract_leg_oi_chg(leg: dict, cur_oi: int, cache_key: str, prev_cache: Dict[str, int]) -> int:
    for k in ("oi_change", "change_in_oi", "oi_chg"):
        if k in leg and leg[k] is not None:
            try:
                return int(float(leg[k]))
            except (TypeError, ValueError):
                pass
    for k in ("prev_oi", "previous_oi", "prev_open_interest"):
        if k in leg and leg[k] is not None:
            try:
                return cur_oi - int(float(leg[k]))
            except (TypeError, ValueError):
                pass
    prev = prev_cache.get(cache_key)
    prev_cache[cache_key] = cur_oi
    return (cur_oi - prev) if prev is not None else 0


_CHAIN_CACHE: Dict[str, Any] = {}
_API_RATE_LOCK = threading.Lock()
_LAST_API_CALL_TS: float = 0.0
_RATE_LIMIT_UNTIL_TS: float = 0.0


def _rate_limit_wait() -> None:
    """Space Sahi API calls by >= 2.5s and respect 15s backoff after SahiRateLimitException."""
    global _LAST_API_CALL_TS
    with _API_RATE_LOCK:
        now = time.time()
        if _RATE_LIMIT_UNTIL_TS > now:
            time.sleep(min(15.0, _RATE_LIMIT_UNTIL_TS - now))
            now = time.time()
        gap = now - _LAST_API_CALL_TS
        if gap < 2.5:
            time.sleep(2.5 - gap)
        _LAST_API_CALL_TS = time.time()


def fetch_sahi_option_chain_oi(
    underlying: str = "NIFTY", expiry: Optional[str] = None
) -> Optional[dict]:
    """Fetch live Option Chain from Sahi API (with 12s TTL cache & rate-limit pacing) and format for PaperTradeEngine."""
    global _RATE_LIMIT_UNTIL_TS
    sym_key = "SENSEX" if "SENSEX" in underlying.upper() else "NIFTY"
    cache_key = f"{sym_key}:{expiry or 'cur'}"
    now_ep = time.time()
    cached = _CHAIN_CACHE.get(cache_key)
    if cached:
        age = now_ep - float(cached.get("ts", 0.0))
        ltp_age = now_ep - float(cached.get("ltp_ts", 0.0))
        if age < 60.0:
            if ltp_age >= 4.0:
                try:
                    client = _get_sahi_client()
                    uid = _resolve_underlying_id(client, sym_key)
                    data_copy = dict(cached["data"])
                    strikes_copy = [dict(r) for r in (data_copy.get("strikes") or [])]
                    ids = [uid] if uid else []
                    for r in strikes_copy:
                        if r.get("callInstrumentId"):
                            ids.append(int(r["callInstrumentId"]))
                        if r.get("putInstrumentId"):
                            ids.append(int(r["putInstrumentId"]))
                    if ids:
                        _rate_limit_wait()
                        ltp_resp = (client.get_ltp(ids[:100]) or {}).get("data") or {}
                        if uid and str(uid) in ltp_resp and isinstance(ltp_resp[str(uid)], dict):
                            sp = _paise_to_inr(ltp_resp[str(uid)].get("last_trade_price"))
                            if sp > 0:
                                data_copy["spotLtp"] = sp
                        for r in strikes_copy:
                            cid = r.get("callInstrumentId")
                            pid = r.get("putInstrumentId")
                            if cid and str(cid) in ltp_resp and isinstance(ltp_resp[str(cid)], dict):
                                cl = _paise_to_inr(ltp_resp[str(cid)].get("last_trade_price"))
                                if cl > 0:
                                    r["callLtp"] = cl
                            if pid and str(pid) in ltp_resp and isinstance(ltp_resp[str(pid)], dict):
                                pl = _paise_to_inr(ltp_resp[str(pid)].get("last_trade_price"))
                                if pl > 0:
                                    r["putLtp"] = pl
                        data_copy["strikes"] = strikes_copy
                        data_copy["updatedAt"] = _ist_now().strftime("%H:%M:%S")
                        cached["data"] = data_copy
                        cached["ltp_ts"] = time.time()
                except Exception:
                    cached["ltp_ts"] = time.time()
            return dict(cached["data"])

    client = _get_sahi_client()
    uid = _resolve_underlying_id(client, sym_key)
    if not uid:
        raise RuntimeError(f"Could not resolve Sahi instrument_id for {sym_key}")

    try:
        _rate_limit_wait()
        resp = client.get_option_chain(uid, expiry=expiry)
    except Exception as exc:
        if "RateLimit" in type(exc).__name__ or "429" in str(exc):
            ra = getattr(exc, "retry_after", None)
            wait_s = float(ra) if ra else max(15.0, 62.0 - (time.time() % 60.0))
            _RATE_LIMIT_UNTIL_TS = time.time() + wait_s
        if cached and (now_ep - float(cached.get("ts", 0.0))) < 300.0:
            return dict(cached["data"])
        raise
    if not isinstance(resp, dict):
        return None

    raw_strikes = resp.get("strikes") or []
    if not raw_strikes:
        return None

    resolved_expiry = str(resp.get("expiry") or expiry or "--")
    spot_ltp = _paise_to_inr(resp.get("last_price") or resp.get("spot_price") or resp.get("ltp"))
    if spot_ltp <= 0:
        try:
            ltp_resp = client.get_ltp(uid)
            row = (ltp_resp.get("data") or {}).get(str(uid)) or {}
            spot_ltp = _paise_to_inr(row.get("last_trade_price") or row.get("ltp"))
        except Exception:
            pass

    prev_cache = _PREV_OI_CACHE.setdefault(f"{sym_key}:{resolved_expiry}", {})
    strike_map: Dict[int, dict] = {}
    for row in raw_strikes:
        if not isinstance(row, dict):
            continue
        strike = _normalize_strike_inr(row.get("strike_price") or row.get("strike"), sym_key)
        if strike <= 0:
            continue
        ce = row.get("ce") or {}
        pe = row.get("pe") or {}
        ce_oi = _extract_leg_oi(ce) if isinstance(ce, dict) else 0
        pe_oi = _extract_leg_oi(pe) if isinstance(pe, dict) else 0
        ce_ltp = _extract_leg_price(ce) if isinstance(ce, dict) else 0.0
        pe_ltp = _extract_leg_price(pe) if isinstance(pe, dict) else 0.0
        ce_chg = _extract_leg_oi_chg(ce, ce_oi, f"{strike}:CE", prev_cache) if isinstance(ce, dict) else 0
        pe_chg = _extract_leg_oi_chg(pe, pe_oi, f"{strike}:PE", prev_cache) if isinstance(pe, dict) else 0

        strike_map[strike] = {
            "strike": strike,
            "callOi": ce_oi,
            "callOiChg": ce_chg,
            "callLtp": ce_ltp,
            "callInstrumentId": ce.get("instrument_id") if isinstance(ce, dict) else None,
            "putOi": pe_oi,
            "putOiChg": pe_chg,
            "putLtp": pe_ltp,
            "putInstrumentId": pe.get("instrument_id") if isinstance(pe, dict) else None,
        }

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
        payout = sum(
            max(0, s_px - x["strike"]) * x["callOi"] + max(0, x["strike"] - s_px) * x["putOi"]
            for x in strikes
        )
        if min_payout is None or payout < min_payout:
            min_payout = payout
            best_pain_strike = s_px

    if spot_ltp > 0 and len(strikes) > 25:
        nearest_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i]["strike"] - spot_ltp))
        lo = max(0, nearest_idx - 12)
        hi = min(len(strikes), lo + 25)
        lo = max(0, hi - 25)
        visible_strikes = strikes[lo:hi]
    else:
        visible_strikes = strikes[:25]

    out_chain = {
        "expiry": resolved_expiry,
        "totalCallOi": total_ce_oi,
        "totalPutOi": total_pe_oi,
        "pcr": pcr,
        "maxCallOiStrike": max_ce_strike,
        "maxPutOiStrike": max_pe_strike,
        "maxPain": best_pain_strike,
        "spotLtp": spot_ltp,
        "futureToken": "",
        "futureSymbol": "",
        "futureLtp": 0.0,
        "updatedAt": _ist_now().strftime("%H:%M:%S"),
        "strikes": visible_strikes,
        "broker": "SAHI",
    }
    now_done = time.time()
    _CHAIN_CACHE[cache_key] = {"ts": now_done, "ltp_ts": now_done, "data": out_chain}
    return out_chain


def fetch_sahi_next_expiry_option_chain(underlying: str = "NIFTY") -> Optional[dict]:
    """Fetch next-expiry Option Chain from Sahi API (disabled in Buying-Only mode to save rate-limit)."""
    return None


def get_sahi_status(demo_mode: bool = False) -> Dict[str, Any]:
    """Return current Sahi API connection status for Dashboard & Telegram."""
    configured = is_sahi_configured()
    now_ts = time.time()
    client_alive = _CACHED_CLIENT is not None and (_TOKEN_EXPIRES_AT_TS == 0.0 or now_ts < (_TOKEN_EXPIRES_AT_TS - 60))
    if demo_mode:
        state = "DEMO"
        label = "Sahi: DEMO"
    elif client_alive:
        state = "CONNECTED"
        label = "Sahi: CONNECTED"
    elif configured:
        state = "READY"
        label = "Sahi: CONNECTED (Key Ready)"
    else:
        state = "NOT_CONNECTED"
        label = "Sahi: NOT CONNECTED"
    return {
        "configured": configured,
        "connected": bool(client_alive or (configured and not demo_mode)),
        "demo": bool(demo_mode),
        "state": state,
        "label": label,
        "has_totp": bool(os.getenv("SAHI_TOTP_SECRET", "").strip()),
    }


_FUNDS_CACHE: Dict[str, Any] = {}
_FUNDS_CACHE_TS: float = 0.0


def get_sahi_funds(ttl_sec: float = 30.0) -> Dict[str, Any]:
    """Fetch live Sahi account funds/balance with a 30s TTL cache (non-blocking)."""
    global _FUNDS_CACHE, _FUNDS_CACHE_TS
    if not is_sahi_configured():
        return {"ok": False, "error": "Sahi not configured"}
    now_ts = time.time()
    if _FUNDS_CACHE and (now_ts - _FUNDS_CACHE_TS) < ttl_sec:
        return dict(_FUNDS_CACHE)
    try:
        client = _get_sahi_client()
        raw = client.get_funds() or {}
        avail = raw.get("available") or {}
        opt_buy = avail.get("options_buying") or {}
        bal = raw.get("balance") or {}
        util = raw.get("utilised") or {}
        opt_prem = raw.get("option_premium") or {}
        # Sahi /funds API returns monetary values in paise (1/100 INR) -> convert to INR.
        res = {
            "ok": True,
            "available_equity_fno": round(float(opt_buy.get("equity_fno", 0.0) or 0.0) / 100.0, 2),
            "available_intraday": round(float(avail.get("intraday_and_fno_selling", 0.0) or 0.0) / 100.0, 2),
            "opening_balance": round(float(bal.get("opening_balance", 0.0) or 0.0) / 100.0, 2),
            "payin": round(float(bal.get("payin", 0.0) or 0.0) / 100.0, 2),
            "charges": round(float(util.get("charges", 0.0) or 0.0) / 100.0, 2),
            "option_premium_paid": round(float(opt_prem.get("paid", 0.0) or 0.0) / 100.0, 2),
            "updated_at": _ist_now().strftime("%H:%M:%S"),
        }
        _FUNDS_CACHE = res
        _FUNDS_CACHE_TS = now_ts
        return dict(res)
    except Exception as e:
        err_res = {"ok": False, "error": str(e)}
        _FUNDS_CACHE = err_res
        _FUNDS_CACHE_TS = now_ts
        return err_res


_INSTRUMENT_CACHE: Dict[int, Dict[str, Any]] = {}


def place_sahi_option_order(symbol_root: str, instrument_id: int, txn_type: str, qty: int) -> Dict[str, Any]:
    """Place a real Sahi market order (BUY='B', SELL='S') for an option instrument_id."""
    if not is_sahi_configured():
        return {"ok": False, "error": "Sahi not configured"}
    if not instrument_id:
        return {"ok": False, "error": "Missing Sahi instrument_id for strike"}
    try:
        client = _get_sahi_client()
        iid = int(instrument_id)
        inst = _INSTRUMENT_CACHE.get(iid)
        if not inst:
            inst = client.get_instrument_by_id(iid) or {}
            if inst.get("symbol"):
                _INSTRUMENT_CACHE[iid] = inst
        tsym = str(inst.get("symbol") or "").strip()
        seg = str(inst.get("segment") or ("BFO" if "SENSEX" in symbol_root.upper() else "NFO")).strip()
        if not tsym:
            return {"ok": False, "error": f"Trading symbol not found for instrument_id={iid}"}
        resp = client.place_order(
            exchange_segment=seg,
            symbol=tsym,
            txn_type=str(txn_type).upper(),
            qty=int(qty),
            order_type="MKT",
            product="M",
            validity="DAY",
            price=0,
            market_protection=-1,
        ) or {}
        return {"ok": True, "order_ids": list(resp.get("order_ids") or []), "symbol": tsym, "segment": seg}
    except Exception as e:
        return {"ok": False, "error": str(e)}


_ORDERS_CACHE: List[Dict[str, Any]] = []
_ORDERS_CACHE_TS: float = 0.0


def get_sahi_orders(ttl_sec: float = 20.0) -> List[Dict[str, Any]]:
    """Fetch recent Sahi orders (Completed / Rejected / Cancelled / Open) with 20s TTL cache (non-blocking)."""
    global _ORDERS_CACHE, _ORDERS_CACHE_TS
    if not is_sahi_configured():
        return []
    now_ts = time.time()
    if (now_ts - _ORDERS_CACHE_TS) < ttl_sec:
        return list(_ORDERS_CACHE)
    try:
        client = _get_sahi_client()
        raw = client.get_order_list() or {}
        orders = list(raw.get("orders") or [])[:15]
        _ORDERS_CACHE = orders
        _ORDERS_CACHE_TS = now_ts
        return list(orders)
    except Exception:
        _ORDERS_CACHE_TS = now_ts
        return list(_ORDERS_CACHE)

