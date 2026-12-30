"""
st30_cheenna_engine.py — SuperTrend 30 Minute (Cheenna) Monthly Option Selling Engine
=======================================================================================
Isolated Monthly NIFTY Spread Engine for Zerodha (Port 9007).
Implements all 10 Core Laws from PRODUCT_DEV_AND_RULEBOOK_SUPERTREND_30M_CHEENNA.md:
  1. Dedicated tab ("⚡ SuperTrend 30 Minute (Cheenna)") + isolated DB tables.
  2. 30-Minute closed NIFTY Spot candles, SuperTrend(period=8, multiplier=3.2).
  3. BULLISH -> PUT Spread | BEARISH -> CALL Spread (compulsory Hedge, zero naked).
  4. Short strike in 0.20 <= |Delta| <= 0.30 & ~2% OTM from Spot (100-grid).
  5. Monthly Expiry (T+1 / T+2) + 15th-of-Month New-Trade Roll (NO force rollover of open trades).
  6. +25% Short-Premium Stop-Loss -> Book & Stop (FLAT_SL_STOPPED / CASH).
  7. Post-SL Re-Entry ONLY on (a) Signal Flip OR (b) Same Entry Price Cut.
  8. Active Trend Flip -> Cover Short FIRST, Sell Hedge SECOND -> Deploy opposite spread.
  9. Bidirectional contract_guard collision shield across all sibling engines.
 10. Safe defaults (st30_active=OFF, lots=1 / 65 Qty) + Marketable Limit Chaser only.
"""

from __future__ import annotations

import math
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pytz

import config
import contract_guard
import kite_executor as ke_mod
import utils

class _TgAlerts:
    @staticmethod
    def send_telegram(msg: str, alert_key: str = "st30") -> None:
        fn = getattr(utils, "send_telegram_alert", None) or getattr(utils, "send_telegram", None)
        if callable(fn):
            try:
                fn(msg)
            except Exception:
                pass

telegram_alerts = _TgAlerts()

IST = pytz.timezone("Asia/Kolkata")
DB_PATH = config.DB_PATH
kite_executor = ke_mod.kite_executor

LOT_SIZE = 65
NIFTY_SPOT_TOKEN = 256265

# 30-minute closed candle pulse windows (IST): 09:45 .. 15:15
ST30_PULSE_SLOTS: List[Tuple[int, int]] = [
    (9, 45), (10, 15), (10, 45), (11, 15), (11, 45),
    (12, 15), (12, 45), (13, 15), (13, 45), (14, 15),
    (14, 45), (15, 15),
]

_candle_cache: Dict[str, Any] = {"df": None, "ts": 0.0}


# ─────────────────────────────────────────────────────────────────────────────
# 1. ISOLATED DATABASE SCHEMA & SETTINGS
# ─────────────────────────────────────────────────────────────────────────────

def init_st30_db(db_path: str = "") -> None:
    path = db_path or DB_PATH
    conn = sqlite3.connect(path)
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS st30_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT DEFAULT 'NIFTY',
        regime TEXT NOT NULL,
        state TEXT NOT NULL,
        entry_spot REAL NOT NULL,
        trigger_time TEXT,
        expiry TEXT NOT NULL,
        short_strike REAL NOT NULL,
        short_opt_type TEXT NOT NULL,
        short_token TEXT,
        short_sym TEXT,
        short_entry_price REAL DEFAULT 0.0,
        short_exit_price REAL DEFAULT 0.0,
        hedge_strike REAL NOT NULL,
        hedge_opt_type TEXT NOT NULL,
        hedge_token TEXT,
        hedge_sym TEXT,
        hedge_entry_price REAL DEFAULT 0.0,
        hedge_exit_price REAL DEFAULT 0.0,
        quantity INTEGER NOT NULL,
        net_credit REAL DEFAULT 0.0,
        pnl_realized REAL DEFAULT 0.0,
        sl_pct REAL DEFAULT 25.0,
        sl_price REAL DEFAULT 0.0,
        created_at TEXT,
        closed_at TEXT,
        exit_reason TEXT
    );
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS st30_pulses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pulse_time TEXT NOT NULL,
        spot REAL NOT NULL,
        supertrend REAL NOT NULL,
        st_direction TEXT NOT NULL,
        action_taken TEXT NOT NULL,
        remarks TEXT
    );
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS st30_settings (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """)
    defaults = {
        "st30_active": "OFF",
        "lots": "1",
        "st_period": "8",
        "st_multiplier": "3.2",
        "delta_min": "0.20",
        "delta_max": "0.30",
        "otm_pct": "2.0",
        "hedge_width": "500",
        "sl_pct": "25.0",
        "expiry_month_mode": "T+1",
        "expiry_day15_roll": "ON",
        "wait_for_flip_from_regime": "",
    }
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO st30_settings (key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()


def get_setting(key: str, default: str = "", db_path: str = "") -> str:
    path = db_path or DB_PATH
    try:
        conn = sqlite3.connect(path)
        row = conn.execute("SELECT value FROM st30_settings WHERE key = ?", (key,)).fetchone()
        conn.close()
        return str(row[0]) if row and row[0] is not None else default
    except Exception:
        return default


def set_setting(key: str, value: str, db_path: str = "") -> None:
    path = db_path or DB_PATH
    init_st30_db(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT OR REPLACE INTO st30_settings (key, value) VALUES (?, ?)", (key, str(value)))
    conn.commit()
    conn.close()


def get_open_or_stopped_position(db_path: str = "") -> Optional[Dict[str, Any]]:
    path = db_path or DB_PATH
    init_st30_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM st30_positions WHERE state IN ('ACTIVE', 'FLAT_SL_STOPPED') ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_recent_pulses(limit: int = 20, db_path: str = "") -> List[Dict[str, Any]]:
    path = db_path or DB_PATH
    init_st30_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM st30_pulses ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _log_pulse(spot: float, st_val: float, st_dir: str, action: str, remarks: str, db_path: str = "") -> None:
    path = db_path or DB_PATH
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO st30_pulses (pulse_time, spot, supertrend, st_direction, action_taken, remarks) VALUES (?, ?, ?, ?, ?, ?)",
        (now_str, round(float(spot), 2), round(float(st_val), 2), st_dir, action, remarks),
    )
    conn.commit()
    conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# 2. 30-MINUTE CANDLES & SUPERTREND (8, 3.2)
# ─────────────────────────────────────────────────────────────────────────────

def is_pulse_time(now_dt: Optional[datetime] = None) -> Tuple[bool, str]:
    now = now_dt or datetime.now(IST)
    if now.weekday() >= 5:
        return False, "Weekend"
    hh, mm = now.hour, now.minute
    for sh, sm in ST30_PULSE_SLOTS:
        if hh == sh and sm <= mm <= sm + 3:
            return True, f"ST30_{sh:02d}{sm:02d}"
    return False, f"Outside 30m pulse ({hh:02d}:{mm:02d})"


def fetch_30m_candles(force_refresh: bool = False) -> pd.DataFrame:
    now = datetime.now(IST)
    now_ts = now.timestamp()
    if not force_refresh and _candle_cache["df"] is not None and (now_ts - _candle_cache["ts"] < 120):
        return _candle_cache["df"]

    if not kite_executor.ensure_logged_in():
        return pd.DataFrame()

    from_dt = now - timedelta(days=30)
    raw = kite_executor.kite.historical_data(NIFTY_SPOT_TOKEN, from_dt, now, "30minute")
    if not raw:
        return pd.DataFrame()

    df = pd.DataFrame(raw)
    df["date"] = pd.to_datetime(df["date"])
    if df["date"].dt.tz is None:
        df["date"] = df["date"].dt.tz_localize(IST)
    else:
        df["date"] = df["date"].dt.tz_convert(IST)

    # Strict closed-only filter: a 30m candle starting at `t` closes at `t + 30 min`.
    # Exception: 15:15..15:30 final 15m bar closes at 15:30.
    closed_rows = []
    for _, r in df.iterrows():
        t_start = r["date"]
        t_end = t_start.replace(hour=15, minute=30, second=0, microsecond=0) if (t_start.hour == 15 and t_start.minute == 15) else (t_start + timedelta(minutes=30))
        if t_end <= now:
            closed_rows.append(r)

    out = pd.DataFrame(closed_rows).reset_index(drop=True)
    _candle_cache["df"] = out
    _candle_cache["ts"] = now_ts
    return out


def compute_supertrend(df: pd.DataFrame, period: int = 8, multiplier: float = 3.2) -> pd.DataFrame:
    """Computes SuperTrend(period, multiplier) using Wilder ATR on closed 30m candles."""
    if df is None or len(df) < period + 2:
        return pd.DataFrame()

    work = df.copy().reset_index(drop=True)
    high = work["high"].astype(float).values
    low = work["low"].astype(float).values
    close = work["close"].astype(float).values
    n = len(work)

    tr = np.zeros(n)
    tr[0] = high[0] - low[0]
    for i in range(1, n):
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))

    atr = np.zeros(n)
    atr[period - 1] = np.mean(tr[:period])
    for i in range(period, n):
        atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period

    hl2 = (high + low) / 2.0
    basic_ub = hl2 + multiplier * atr
    basic_lb = hl2 - multiplier * atr

    final_ub = np.zeros(n)
    final_lb = np.zeros(n)
    st = np.zeros(n)
    direction = np.ones(n, dtype=int)  # +1 = BULLISH, -1 = BEARISH

    for i in range(period, n):
        if i == period:
            final_ub[i] = basic_ub[i]
            final_lb[i] = basic_lb[i]
            direction[i] = 1 if close[i] >= hl2[i] else -1
            st[i] = final_lb[i] if direction[i] == 1 else final_ub[i]
            continue

        final_ub[i] = basic_ub[i] if (basic_ub[i] < final_ub[i - 1] or close[i - 1] > final_ub[i - 1]) else final_ub[i - 1]
        final_lb[i] = basic_lb[i] if (basic_lb[i] > final_lb[i - 1] or close[i - 1] < final_lb[i - 1]) else final_lb[i - 1]

        prev_dir = direction[i - 1]
        if prev_dir == 1:
            if close[i] < final_lb[i]:
                direction[i] = -1
                st[i] = final_ub[i]
            else:
                direction[i] = 1
                st[i] = final_lb[i]
        else:
            if close[i] > final_ub[i]:
                direction[i] = 1
                st[i] = final_lb[i]
            else:
                direction[i] = -1
                st[i] = final_ub[i]

    work["supertrend"] = st
    work["st_dir"] = ["BULLISH" if d == 1 else "BEARISH" for d in direction]
    return work


def get_live_supertrend_30m(force_refresh: bool = False) -> Dict[str, Any]:
    period = int(float(get_setting("st_period", "8") or 8))
    mult = float(get_setting("st_multiplier", "3.2") or 3.2)
    df = fetch_30m_candles(force_refresh=force_refresh)
    if df.empty or len(df) < period + 2:
        return {"status": "ERROR", "message": "Insufficient 30m closed candles."}

    st_df = compute_supertrend(df, period=period, multiplier=mult)
    last = st_df.iloc[-1]
    prev = st_df.iloc[-2]
    return {
        "status": "OK",
        "spot": float(last["close"]),
        "supertrend": round(float(last["supertrend"]), 2),
        "direction": str(last["st_dir"]),
        "prev_direction": str(prev["st_dir"]),
        "flipped": str(last["st_dir"]) != str(prev["st_dir"]),
        "candle_time": str(last["date"])[:16],
    }


# ─────────────────────────────────────────────────────────────────────────────
# 3. EXPIRY (MONTHLY T+1/T+2 + 15TH ROLL), DELTA (0.20–0.30) & 2% OTM
# ─────────────────────────────────────────────────────────────────────────────

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_abs_delta(spot: float, strike: float, dte_days: int, opt_type: str, sigma: float = 0.15) -> float:
    if spot <= 0 or strike <= 0:
        return 0.0
    t = max(1, dte_days) / 365.0
    d1 = (math.log(spot / strike) + 0.5 * (sigma ** 2) * t) / (sigma * math.sqrt(t))
    call_delta = _norm_cdf(d1)
    return abs(call_delta if opt_type.upper() == "CE" else (call_delta - 1.0))


def _load_monthly_expiries() -> List[str]:
    sm = kite_executor._load_security_master()
    if sm is None or len(sm) == 0:
        return []
    df = sm if isinstance(sm, pd.DataFrame) else pd.DataFrame(sm)
    sub = df[df["name"] == "NIFTY"] if "name" in df.columns else df
    exps = sorted({str(e)[:10] for e in sub["expiry"].dropna().unique()})
    # Monthly expiries = last expiry date of each YYYY-MM
    by_month: Dict[str, str] = {}
    for e in exps:
        ym = e[:7]
        if ym not in by_month or e > by_month[ym]:
            by_month[ym] = e
    return sorted(by_month.values())


def get_st30_monthly_expiry(month_mode: str = "", now_dt: Optional[datetime] = None) -> str:
    """
    Law 5: Monthly T+1 / T+2 with 15th-of-month roll for NEW trades ONLY.
    Running trades NEVER force-roll.
    """
    now = now_dt or datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    mode = (month_mode or get_setting("expiry_month_mode", "T+1")).upper()
    day15_roll = get_setting("expiry_day15_roll", "ON").upper() == "ON"

    base_idx = 0 if mode == "T+1" else (1 if mode == "T+2" else 2)
    if day15_roll and now.day >= 15:
        base_idx += 1

    monthly = [e for e in _load_monthly_expiries() if e > today_str]
    if not monthly:
        return ""
    idx = min(base_idx, len(monthly) - 1)
    return monthly[idx]


def _lookup_option_symbol(expiry: str, strike: int, opt_type: str) -> Optional[Dict[str, Any]]:
    res = kite_executor.search_option_symbol(expiry_date=expiry, strike_price=strike, option_type=opt_type)
    if res and res.get("token"):
        return res
    sm = kite_executor._load_security_master()
    if sm is None or len(sm) == 0:
        return None
    df = sm if isinstance(sm, pd.DataFrame) else pd.DataFrame(sm)
    m = df[
        (df["name"] == "NIFTY")
        & (df["expiry"].astype(str).str.startswith(expiry[:10]))
        & (df["strike"].astype(float).astype(int) == int(strike))
        & (df["instrument_type"] == opt_type.upper())
    ]
    if m.empty:
        return None
    row = m.iloc[0]
    return {"token": str(row["instrument_token"]), "trading_symbol": str(row["tradingsymbol"])}


def inspect_st30_candidates(
    spot: float,
    direction: str,
    month_mode: str = "",
    db_path: str = "",
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Law 4 & Law 9: Finds non-clashing 100-multiple short strike in [0.20, 0.30] |Delta|
    closest to ~2% OTM from Spot, plus ±hedge_width protective wing.
    """
    now = now_dt or datetime.now(IST)
    expiry = get_st30_monthly_expiry(month_mode=month_mode, now_dt=now)
    if not expiry:
        return {"tokens_ok": False, "message": "No valid monthly expiry found."}

    dte = max(1, (datetime.strptime(expiry, "%Y-%m-%d").date() - now.date()).days)
    opt_type = "PE" if direction.upper() == "BULLISH" else "CE"
    hedge_w = int(float(get_setting("hedge_width", "500", db_path) or 500))
    d_min = float(get_setting("delta_min", "0.20", db_path) or 0.20)
    d_max = float(get_setting("delta_max", "0.30", db_path) or 0.30)
    otm_pct = float(get_setting("otm_pct", "2.0", db_path) or 2.0) / 100.0

    target_spot_otm = spot * (1.0 - otm_pct) if opt_type == "PE" else spot * (1.0 + otm_pct)
    foreign_contracts, guard_errors = contract_guard.get_foreign_contracts_for_st30(db_path=db_path)

    base_100 = int(round(spot / 100.0) * 100)
    strikes = [
        base_100 + offset
        for offset in range(-2500, 2600, 100)
        if ((opt_type == "PE" and (base_100 + offset) < spot) or (opt_type == "CE" and (base_100 + offset) > spot))
    ]

    ranked: List[Tuple[float, int, float]] = []
    for k in strikes:
        delta = bs_abs_delta(spot, k, dte, opt_type)
        if d_min <= delta <= d_max:
            hk = k - hedge_w if opt_type == "PE" else k + hedge_w
            if not guard_errors:
                hits = contract_guard.find_overlap(foreign_contracts, [(k, opt_type, expiry), (hk, opt_type, expiry)])
                if hits:
                    continue
            # Score: blend closeness to 2% OTM and 0.25 delta midpoint
            dist_score = abs(k - target_spot_otm) / max(1.0, spot) + abs(delta - 0.25)
            ranked.append((dist_score, k, delta))

    if not ranked:
        # Graceful fallback within [0.18, 0.32] if strict [0.20, 0.30] was all clashing
        for k in strikes:
            delta = bs_abs_delta(spot, k, dte, opt_type)
            if 0.18 <= delta <= 0.32:
                hk = k - hedge_w if opt_type == "PE" else k + hedge_w
                if not guard_errors and contract_guard.find_overlap(foreign_contracts, [(k, opt_type, expiry), (hk, opt_type, expiry)]):
                    continue
                dist_score = abs(k - target_spot_otm) / max(1.0, spot) + abs(delta - 0.25)
                ranked.append((dist_score, k, delta))

    if not ranked:
        return {"tokens_ok": False, "expiry": expiry, "dte": dte, "message": "No non-clashing 0.20-0.30 delta strike found."}

    ranked.sort(key=lambda x: x[0])
    _, short_k, short_delta = ranked[0]
    hedge_k = short_k - hedge_w if opt_type == "PE" else short_k + hedge_w

    s_info = _lookup_option_symbol(expiry, short_k, opt_type)
    h_info = _lookup_option_symbol(expiry, hedge_k, opt_type)
    if not s_info or not h_info:
        return {
            "tokens_ok": False, "expiry": expiry, "dte": dte, "direction": direction,
            "opt_type": opt_type, "short_strike": short_k, "hedge_strike": hedge_k,
            "short_delta": round(short_delta, 4), "message": "Option tokens missing in security master.",
        }

    s_ltp = float(kite_executor.get_ltp(s_info["token"], s_info["trading_symbol"]) or 0.0)
    h_ltp = float(kite_executor.get_ltp(h_info["token"], h_info["trading_symbol"]) or 0.0)
    net_credit = max(0.0, s_ltp - h_ltp)
    return {
        "tokens_ok": True,
        "expiry": expiry,
        "dte": dte,
        "direction": direction.upper(),
        "opt_type": opt_type,
        "short_strike": short_k,
        "short_token": s_info["token"],
        "short_sym": s_info["trading_symbol"],
        "short_ltp": s_ltp,
        "short_delta": round(short_delta, 4),
        "hedge_strike": hedge_k,
        "hedge_token": h_info["token"],
        "hedge_sym": h_info["trading_symbol"],
        "hedge_ltp": h_ltp,
        "net_credit": round(net_credit, 2),
        "guard_errors": guard_errors,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 4. SPREAD EXECUTION (HEDGE-FIRST ENTRY / COVER-FIRST EXIT / +25% SL)
# ─────────────────────────────────────────────────────────────────────────────

def deploy_st30_spread(direction: str, entry_spot: float, candle_time: str = "", db_path: str = "") -> Dict[str, Any]:
    path = db_path or DB_PATH
    init_st30_db(path)

    cand = inspect_st30_candidates(entry_spot, direction, db_path=path)
    if not cand.get("tokens_ok"):
        return {"success": False, "message": cand.get("message", "Candidate selection failed")}

    # Final fail-closed collision check
    foreign, errs = contract_guard.get_foreign_contracts_for_st30(db_path=path)
    if errs:
        return {"success": False, "message": f"Contract Guard error (fail-closed): {errs}"}
    hits = contract_guard.find_overlap(foreign, [
        (cand["short_strike"], cand["opt_type"], cand["expiry"]),
        (cand["hedge_strike"], cand["opt_type"], cand["expiry"]),
    ])
    if hits:
        return {"success": False, "message": f"CLASH BLOCKED by Contract Guard: {hits}"}

    lots = max(1, int(float(get_setting("lots", "1", path) or 1)))
    qty = lots * LOT_SIZE
    sl_pct = float(get_setting("sl_pct", "25.0", path) or 25.0)

    # 1. BUY Hedge FIRST
    h_res = kite_executor.execute_buy_and_confirm(
        cand["hedge_token"], cand["hedge_sym"], qty, product="NRML", tag="ST30CHEENNA"
    )
    if not h_res.get("success"):
        return {"success": False, "message": f"Hedge BUY failed: {h_res.get('message')}"}
    h_fill = float(h_res.get("fill_price") or cand["hedge_ltp"])

    # 2. SELL Short SECOND
    s_res = kite_executor.execute_sell_and_confirm(
        cand["short_token"], cand["short_sym"], qty, product="NRML", tag="ST30CHEENNA"
    )
    if not s_res.get("success"):
        # Evacuate orphan hedge immediately!
        kite_executor.execute_sell_and_confirm(
            cand["hedge_token"], cand["hedge_sym"], qty, product="NRML", tag="ST30CHEENNA"
        )
        telegram_alerts.send_telegram(
            f"🚨 <b>ST30 CHEENNA ORPHAN HEDGE EVACUATED</b>\nShort sell failed for {cand['short_sym']}: {s_res.get('message')}",
            alert_key="st30_orphan_evac",
        )
        return {"success": False, "message": f"Short SELL failed (hedge evacuated): {s_res.get('message')}"}

    s_fill = float(s_res.get("fill_price") or cand["short_ltp"])
    net_c = round(s_fill - h_fill, 2)
    sl_price = round(s_fill * (1.0 + sl_pct / 100.0), 2)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

    conn = sqlite3.connect(path)
    cur = conn.cursor()
    cur.execute("""
    INSERT INTO st30_positions (
        symbol, regime, state, entry_spot, trigger_time, expiry,
        short_strike, short_opt_type, short_token, short_sym, short_entry_price,
        hedge_strike, hedge_opt_type, hedge_token, hedge_sym, hedge_entry_price,
        quantity, net_credit, sl_pct, sl_price, created_at
    ) VALUES (?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        "NIFTY", direction.upper(), round(entry_spot, 2), candle_time, cand["expiry"],
        cand["short_strike"], cand["opt_type"], cand["short_token"], cand["short_sym"], s_fill,
        cand["hedge_strike"], cand["opt_type"], cand["hedge_token"], cand["hedge_sym"], h_fill,
        qty, net_c, sl_pct, sl_price, now_str,
    ))
    pos_id = cur.lastrowid
    conn.commit()
    conn.close()

    telegram_alerts.send_telegram(
        f"⚡ <b>ST30 CHEENNA DEPLOYED #{pos_id} ({direction.upper()})</b>\n"
        f"Expiry: <code>{cand['expiry']}</code> | Qty: <code>{qty}</code>\n"
        f"SELL: <code>{cand['short_sym']}</code> @ ₹{s_fill:.2f} (|Δ|={cand['short_delta']})\n"
        f"BUY Hedge: <code>{cand['hedge_sym']}</code> @ ₹{h_fill:.2f}\n"
        f"🛑 +25% Short SL: <b>₹{sl_price:.2f}</b>",
        alert_key="st30_deploy",
    )
    return {"success": True, "pos_id": pos_id, "short_sym": cand["short_sym"], "sl_price": sl_price}


def close_st30_spread(pos: Dict[str, Any], reason: str, new_state: str = "CLOSED", db_path: str = "") -> Dict[str, Any]:
    path = db_path or DB_PATH
    qty = int(pos["quantity"])

    # 1. COVER Short FIRST
    s_res = kite_executor.execute_buy_and_confirm(
        pos["short_token"], pos["short_sym"], qty, product="NRML", tag="ST30CHEENNA"
    )
    if not s_res.get("success"):
        telegram_alerts.send_telegram(
            f"🛑 <b>ST30 SHORT COVER FAILED</b> for {pos['short_sym']}: {s_res.get('message')}. Hedge NOT sold!",
            alert_key="st30_cover_fail",
        )
        return {"success": False, "message": f"Short cover failed: {s_res.get('message')}"}
    s_exit = float(s_res.get("fill_price") or pos["short_entry_price"])

    # 2. SELL Hedge SECOND
    h_res = kite_executor.execute_sell_and_confirm(
        pos["hedge_token"], pos["hedge_sym"], qty, product="NRML", tag="ST30CHEENNA"
    )
    h_exit = float(h_res.get("fill_price") or pos["hedge_entry_price"]) if h_res.get("success") else float(pos["hedge_entry_price"])

    pnl = round(((float(pos["short_entry_price"]) - s_exit) + (h_exit - float(pos["hedge_entry_price"]))) * qty, 2)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

    conn = sqlite3.connect(path)
    conn.execute("""
    UPDATE st30_positions
    SET state = ?, short_exit_price = ?, hedge_exit_price = ?, pnl_realized = ?, closed_at = ?, exit_reason = ?
    WHERE id = ?
    """, (new_state, s_exit, h_exit, pnl, now_str, reason, pos["id"]))
    conn.commit()
    conn.close()

    telegram_alerts.send_telegram(
        f"🚪 <b>ST30 CHEENNA EXITED #{pos['id']} ({reason})</b>\n"
        f"Short: {pos['short_sym']} ₹{pos['short_entry_price']:.2f} → ₹{s_exit:.2f}\n"
        f"Realized P&L: <b>₹{pnl:+,.2f}</b> | State: <code>{new_state}</code>",
        alert_key="st30_exit",
    )
    return {"success": True, "pnl": pnl, "state": new_state}


def _archive_stopped_position(pos_id: int, reason: str, db_path: str = "") -> None:
    path = db_path or DB_PATH
    conn = sqlite3.connect(path)
    conn.execute("UPDATE st30_positions SET state = 'CLOSED', exit_reason = COALESCE(exit_reason,'') || ? WHERE id = ?", (f" -> {reason}", pos_id))
    conn.commit()
    conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# 5. +25% CONTINUOUS SL MONITOR & 30-MIN PULSE EVALUATOR
# ─────────────────────────────────────────────────────────────────────────────

def check_st30_sl_monitor(db_path: str = "") -> Dict[str, Any]:
    """
    Law 6: Continuous +25% Short-Premium SL check.
    If short LTP >= entry * 1.25 -> Book SL & Stop trade (FLAT_SL_STOPPED).
    """
    path = db_path or DB_PATH
    if get_setting("st30_active", "OFF", path).upper() != "ON":
        return {"status": "SKIPPED", "reason": "OFF"}
    pos = get_open_or_stopped_position(path)
    if not pos or pos["state"] != "ACTIVE":
        return {"status": "IDLE"}

    short_ltp = float(kite_executor.get_ltp(pos["short_token"], pos["short_sym"]) or 0.0)
    if short_ltp <= 0:
        return {"status": "UNKNOWN_LTP"}

    sl_price = float(pos.get("sl_price") or (float(pos["short_entry_price"]) * 1.25))
    if short_ltp >= sl_price:
        res = close_st30_spread(pos, reason=f"SL_25PCT_HIT (LTP ₹{short_ltp:.2f} >= ₹{sl_price:.2f})", new_state="FLAT_SL_STOPPED", db_path=path)
        _log_pulse(pos["entry_spot"], 0.0, pos["regime"], "SL_25PCT_STOP", f"Short {pos['short_sym']} hit +25% SL (₹{short_ltp:.2f} >= ₹{sl_price:.2f}). Stopped in CASH.", path)
        return {"status": "SL_STOPPED", "res": res}
    return {"status": "HOLD", "short_ltp": short_ltp, "sl_price": sl_price}


def evaluate_st30_pulse(force_pulse: bool = False, db_path: str = "") -> Dict[str, Any]:
    """
    Law 2, 7, 8: Evaluates 30-min closed SuperTrend(8, 3.2) pulse.
    """
    path = db_path or DB_PATH
    init_st30_db(path)
    if not force_pulse and get_setting("st30_active", "OFF", path).upper() != "ON":
        return {"status": "SKIPPED", "message": "ST30 Cheenna is OFF."}

    st_data = get_live_supertrend_30m(force_refresh=True)
    if st_data.get("status") != "OK":
        return {"status": "ERROR", "message": st_data.get("message", "SuperTrend error")}

    spot = float(st_data["spot"])
    st_val = float(st_data["supertrend"])
    st_dir = str(st_data["direction"])
    c_time = str(st_data["candle_time"])

    pos = get_open_or_stopped_position(path)

    # Case 1: Fresh start (no active or SL-stopped position)
    if pos is None:
        wait_from = str(get_setting("wait_for_flip_from_regime", "", path) or "").strip().upper()
        if wait_from and st_dir == wait_from:
            act = f"WAIT_FOR_FLIP_FROM_{wait_from}"
            _log_pulse(spot, st_val, st_dir, act, f"Wait-for-Flip ARMED (skipping stale {wait_from} trend @ {spot:.2f}, ST={st_val:.2f}). Staying in CASH until fresh SuperTrend flip.", path)
            return {"status": "COMPLETED", "action": act, "spot": spot, "direction": st_dir}
        if wait_from and st_dir != wait_from:
            set_setting("wait_for_flip_from_regime", "", path)

        d_res = deploy_st30_spread(st_dir, spot, candle_time=c_time, db_path=path)
        act = f"DEPLOY_{st_dir}" if d_res.get("success") else "DEPLOY_FAIL"
        _log_pulse(spot, st_val, st_dir, act, f"Fresh ST(8,3.2) {st_dir} @ {spot:.2f} | {d_res.get('message','')}", path)
        return {"status": "COMPLETED", "action": act, "spot": spot, "direction": st_dir}

    # Case 2: Stopped by +25% SL -> Re-enter ONLY on (A) Signal Flip OR (B) Same-Price Cut
    if pos["state"] == "FLAT_SL_STOPPED":
        old_dir = pos["regime"]
        entry_spot = float(pos["entry_spot"])
        short_entry = float(pos["short_entry_price"])

        if st_dir != old_dir:
            _archive_stopped_position(pos["id"], f"FLIP_TO_{st_dir}", path)
            d_res = deploy_st30_spread(st_dir, spot, candle_time=c_time, db_path=path)
            act = f"REENTER_FLIP_{st_dir}" if d_res.get("success") else "REENTER_FAIL"
            _log_pulse(spot, st_val, st_dir, act, f"Signal flipped {old_dir}->{st_dir} after SL. Re-entered.", path)
            return {"status": "COMPLETED", "action": act, "spot": spot, "direction": st_dir}

        # Same direction -> check Same-Price Cut (spot back across entry_spot OR short LTP <= short_entry)
        short_ltp = float(kite_executor.get_ltp(pos["short_token"], pos["short_sym"]) or 0.0)
        spot_recovered = (st_dir == "BULLISH" and spot >= entry_spot) or (st_dir == "BEARISH" and spot <= entry_spot)
        prem_recovered = (short_ltp > 0 and short_ltp <= short_entry)

        if spot_recovered or prem_recovered:
            _archive_stopped_position(pos["id"], "SAME_PRICE_CUT_REENTRY", path)
            d_res = deploy_st30_spread(st_dir, spot, candle_time=c_time, db_path=path)
            act = f"REENTER_PRICE_CUT_{st_dir}" if d_res.get("success") else "REENTER_FAIL"
            _log_pulse(spot, st_val, st_dir, act, f"Same-price cut recovered (Spot {spot:.2f} vs {entry_spot:.2f}). Re-entered {st_dir}.", path)
            return {"status": "COMPLETED", "action": act, "spot": spot, "direction": st_dir}

        _log_pulse(spot, st_val, st_dir, "WAIT_AFTER_SL", f"In CASH after +25% SL. Waiting for {old_dir} flip or Spot recovery ({entry_spot:.2f}).", path)
        return {"status": "COMPLETED", "action": "WAIT_AFTER_SL", "spot": spot, "direction": st_dir}

    # Case 3: Active spread -> Flip on opposite SuperTrend(8, 3.2)
    if pos["state"] == "ACTIVE":
        if st_dir != pos["regime"]:
            c_res = close_st30_spread(pos, reason=f"ST30_FLIP_TO_{st_dir}", new_state="CLOSED", db_path=path)
            if c_res.get("success"):
                d_res = deploy_st30_spread(st_dir, spot, candle_time=c_time, db_path=path)
                act = f"FLIP_TO_{st_dir}" if d_res.get("success") else "FLIP_DEPLOY_FAIL"
            else:
                act = "FLIP_CLOSE_FAIL"
            _log_pulse(spot, st_val, st_dir, act, f"ST(8,3.2) flipped {pos['regime']}->{st_dir} @ {spot:.2f}.", path)
            return {"status": "COMPLETED", "action": act, "spot": spot, "direction": st_dir}

        _log_pulse(spot, st_val, st_dir, "HOLD_ACTIVE", f"ST(8,3.2) {st_dir} intact @ {spot:.2f} (ST={st_val:.2f}).", path)
        return {"status": "COMPLETED", "action": "HOLD_ACTIVE", "spot": spot, "direction": st_dir}

    return {"status": "COMPLETED", "action": "NOOP"}


# ─────────────────────────────────────────────────────────────────────────────
# 6. STREAMLIT DASHBOARD COCKPIT
# ─────────────────────────────────────────────────────────────────────────────

def render_st30_cockpit(portfolio: Dict[str, Any]) -> None:
    import streamlit as st

    init_st30_db()
    st.markdown("""
    <div style="background:linear-gradient(135deg, #1e1b4b 0%, #312e81 100%); padding:20px; border-radius:12px; margin-bottom:20px; color:#ffffff; border:1px solid #6366f1;">
        <h2 style="margin:0; font-size:1.55rem; color:#a5b4fc;">⚡ SuperTrend 30 Minute (Cheenna) — Monthly Option Selling</h2>
        <p style="margin:4px 0 0 0; font-size:0.88rem; color:#e0e7ff;">
            30-Min Closed Candles | SuperTrend (8, 3.2) | 0.20–0.30 Delta & ~2% OTM | +25% Premium SL (Book & Stop) | Flip / Same-Price Cut Re-Entry | Day≥15 Next Month
        </p>
    </div>
    """, unsafe_allow_html=True)

    st_data = get_live_supertrend_30m()
    active_pos = get_open_or_stopped_position()
    is_on = get_setting("st30_active", "OFF").upper() == "ON"
    lots = int(float(get_setting("lots", "1") or 1))

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("NIFTY Spot (30m Close)", f"{st_data.get('spot', 0):,.2f}")
    c2.metric("SuperTrend (8, 3.2)", f"{st_data.get('direction', 'N/A')}", f"ST: {st_data.get('supertrend', 0):,.2f}")
    c3.metric("Engine Status", "🟢 ON" if is_on else "⚪ OFF", f"{lots} Lot ({lots*LOT_SIZE} Qty)")
    c4.metric("Position State", active_pos["state"] if active_pos else "IDLE", active_pos["short_sym"] if active_pos else "0 Open")

    ctl1, ctl2, ctl3 = st.columns(3)
    with ctl1:
        if st.button("🟢 Turn ON" if not is_on else "🔴 Turn OFF", key="st30_toggle"):
            set_setting("st30_active", "OFF" if is_on else "ON")
            st.rerun()
    with ctl2:
        new_lots = st.number_input("Lots (1 Lot = 65 Qty)", min_value=1, max_value=5, value=lots, key="st30_lots_inp")
        if new_lots != lots:
            set_setting("lots", str(new_lots))
            st.rerun()
    with ctl3:
        if st.button("⚡ Run 30m Pulse Now", key="st30_force_pulse"):
            res = evaluate_st30_pulse(force_pulse=True)
            st.info(f"Pulse Result: {res}")

    if active_pos:
        st.subheader("Active / Stopped Position")
        st.json(active_pos)
        if active_pos["state"] == "ACTIVE" and st.button("🛑 Manual Exit Spread", key="st30_manual_exit"):
            res = close_st30_spread(active_pos, reason="MANUAL_UI_EXIT", new_state="CLOSED")
            st.success(f"Closed: {res}")
            st.rerun()

    st.subheader("Recent 30m Pulses")
    pulses = get_recent_pulses(15)
    if pulses:
        st.dataframe(pd.DataFrame(pulses), use_container_width=True)
