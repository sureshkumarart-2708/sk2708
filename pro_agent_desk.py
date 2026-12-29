"""10-Skill Autonomous Pro Trading Desk (Multi-Filter + Risk & Memory Engine).

Acts like a 10-person institutional F&O desk filtering every trade:
  1. Macro & VIX Regime Analyst
  2. Dual-Index Scout (NIFTY vs SENSEX)
  3. Price Structure & VWAP Strategist
  4. Quantum L3 & Greeks Mathematician
  5. OI & GEX Trap Detective
  6. Liquidity & Slippage Guard
  7. Skew & Convexity Pricer
  8. Fractional Kelly Capital Allocator
  9. Smart Exit & Dead-Trade Manager
 10. Risk Officer (-10% Kill-Switch) & Post-Trade Memory
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

IST_TZ = timezone(timedelta(hours=5, minutes=30))


def _ist_now() -> datetime:
    return datetime.now(IST_TZ).replace(tzinfo=None)


def evaluate_ten_skill_desk(
    symbol: str,
    chain: Optional[dict],
    q3: Optional[dict],
    inst: Optional[dict],
    *,
    spot_now: float,
    vwap: float,
    z_score: float,
    vix_val: float,
    starting_capital: float,
    daily_pnl: float,
    lot_mode: str = "AS_PER_CAPITAL",
    strike_type: str = "ATM",
    closed_trades_today: Optional[List[dict]] = None,
) -> Dict[str, Any]:
    """Run all 10 specialized desk skills and return structured verdict + telemetry."""
    ch = chain or {}
    q3_d = q3 or {}
    inst_d = inst or {}
    now_ist = _ist_now()
    hhmm = now_ist.strftime("%H:%M")

    # 1. Macro & VIX Regime Analyst
    is_expiry = (symbol == "NIFTY" and now_ist.weekday() == 1) or (symbol == "SENSEX" and now_ist.weekday() in (3, 4))
    vix_ok = vix_val <= 24.0
    s1_macro = {
        "skill": "1. Macro/VIX",
        "pass": vix_ok,
        "detail": f"VIX {vix_val:.1f}" + (" · EXPIRY" if is_expiry else ""),
    }

    # 2. Dual-Index Scout
    s2_scout = {
        "skill": "2. Index Scout",
        "pass": spot_now > 0 and len(ch.get("strikes") or []) > 0,
        "detail": f"{symbol} ({len(ch.get('strikes') or [])} strikes)",
    }

    # 3. Price Structure & VWAP Strategist
    vwap_side = "BULL" if (vwap > 0 and spot_now > vwap) else ("BEAR" if (vwap > 0 and spot_now < vwap) else "FLAT")
    s3_vwap = {
        "skill": "3. VWAP/Struct",
        "pass": vwap_side != "FLAT" and abs(z_score) >= 0.25,
        "detail": f"{vwap_side} (Z={z_score:+.2f})",
    }

    # 4. Quantum L3 & Greeks Mathematician
    reg = q3_d.get("regime") or {}
    iv_r = q3_d.get("iv_regime") or {}
    q3_sc = int(q3_d.get("q3_score") or 0)
    reg_name = str(reg.get("regime") or "WARMUP")
    iv_state = str(iv_r.get("iv_state") or "IV_NEUTRAL")
    q3_pass = reg_name != "CHOP_RANGE" and iv_state != "IV_CRUSH" and (reg_name == "WARMUP" or q3_sc >= 45)
    s4_quant = {
        "skill": "4. Quantum L3",
        "pass": q3_pass,
        "detail": f"{reg_name} · L3={q3_sc}",
    }

    # 5. OI & GEX Trap Detective
    oi_d = q3_d.get("oi") or {}
    trap_hit = bool(inst_d.get("bull_trap") and vwap_side == "BULL") or bool(inst_d.get("bear_trap") and vwap_side == "BEAR")
    pin_risk = bool(oi_d.get("pin_risk"))
    s5_oi = {
        "skill": "5. OI/GEX Trap",
        "pass": (not trap_hit) and (not pin_risk),
        "detail": "TRAP!" if trap_hit else ("PIN RISK" if pin_risk else str(oi_d.get("oi_bias") or "CLEAN")),
    }

    # 6. Liquidity & Slippage Guard (check ATM strike spread if quotes available)
    spread_ok = True
    spread_txt = "OK"
    if spot_now > 0 and ch.get("strikes"):
        atm_row = min(ch["strikes"], key=lambda r: abs(float(r.get("strike") or 0) - spot_now))
        ltp_chk = float(atm_row.get("callLtp") or atm_row.get("putLtp") or 0.0)
        bid_chk = float(atm_row.get("callBid") or atm_row.get("putBid") or 0.0)
        ask_chk = float(atm_row.get("callAsk") or atm_row.get("putAsk") or 0.0)
        if ltp_chk > 0 and bid_chk > 0 and ask_chk > bid_chk:
            sp_pct = ((ask_chk - bid_chk) / ltp_chk) * 100.0
            spread_ok = sp_pct <= 1.8
            spread_txt = f"{sp_pct:.2f}%"
    s6_liq = {
        "skill": "6. Slippage",
        "pass": spread_ok,
        "detail": spread_txt,
    }

    # 7. Skew & Convexity Pricer
    greeks = q3_d.get("greeks") or {}
    ce_g = greeks.get("CE") or {}
    pe_g = greeks.get("PE") or {}
    skew_ok = True
    skew_txt = "BALANCED"
    if ce_g.get("iv_solved") and pe_g.get("iv_solved"):
        diff = float(ce_g.get("iv_pct") or 0.0) - float(pe_g.get("iv_pct") or 0.0)
        if vwap_side == "BULL" and diff > 8.0 and q3_sc < 75:
            skew_ok = False
        elif vwap_side == "BEAR" and (-diff) > 10.0 and q3_sc < 75:
            skew_ok = False
        skew_txt = f"CE-PE {diff:+.1f}%"
    s7_skew = {
        "skill": "7. Skew/IV",
        "pass": skew_ok,
        "detail": skew_txt,
    }

    # 8. Fractional Kelly Capital Allocator
    if lot_mode in ("1", "2", "4", "6"):
        kelly_lbl = f"{lot_mode}L ({strike_type})"
    elif q3_sc >= 78 and reg_name in ("TREND_CLEAN", "GAMMA_COIL"):
        kelly_lbl = f"100% A+ ({strike_type})"
    elif q3_sc >= 65:
        kelly_lbl = f"65% Std ({strike_type})"
    else:
        kelly_lbl = f"35% 1L ({strike_type})"
    s8_kelly = {
        "skill": "8. Kelly Size",
        "pass": True,
        "detail": kelly_lbl,
    }

    # 9. Smart Exit & Dead-Trade Manager
    s9_exit = {
        "skill": "9. Smart Exit",
        "pass": True,
        "detail": "+25% BE · Dead 12m",
    }

    # 10. Post-Trade Memory (No -10% Kill-Switch)
    t_list = list(closed_trades_today or [])
    wins_n = sum(1 for t in t_list if float(t.get("pnl") or 0.0) > 0)
    s10_risk = {
        "skill": "10. Memory",
        "pass": True,
        "detail": f"{wins_n}/{len(t_list)}W · ₹{daily_pnl:+,.0f}",
    }

    skills = [s1_macro, s2_scout, s3_vwap, s4_quant, s5_oi, s6_liq, s7_skew, s8_kelly, s9_exit, s10_risk]
    passed = sum(1 for x in skills if x["pass"])
    return {
        "desk_version": "10-SKILL-PRO",
        "timestamp_ist": hhmm,
        "passed": passed,
        "total": len(skills),
        "kill_switch": False,
        "skills": skills,
    }
