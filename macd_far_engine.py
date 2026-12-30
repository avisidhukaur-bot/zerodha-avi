"""
macd_far_engine.py -- NIFTY 1-Hour MACD (9, 21, 7) Far-Month 500-pt Option Spread Engine (Zerodha Edition)
===========================================================================================================
Architecture (V9.5 Parity with HDFC):
  - Underlying: NIFTY 50 Index.
  - Indicator : 1-Hour MACD (Fast=9, Slow=21, Signal=7) on CLOSED hourly candles only.
  - Expiry    : Base T+2 Far-Month Monthly Expiry (T+0 never used); day >= 15 rolls +1 month ahead;
                Option B liquid-chain fallback if desired expiry lacks valid x500 +-500 pair.
  - Strike    : 500-ending strikes (% 500 == 0) ONLY. Short leg |delta| >= 0.35 floor (nearest above floor).
  - Helmet    : Strict 500-pt protective hedge.
  - Cadence   : Every 1-Hour candle close (10:15, 11:15, 12:15, 13:15, 14:15, 15:15 IST).
  - Trigger   : Crossover candle is the "Trigger Candle".
                BULLISH (Put spread): stop = 1H candle CLOSE below trigger candle LOW.
                BEARISH (Call spread): stop = 1H candle CLOSE above trigger candle HIGH.
                Close-only (wick does not count).
  - Carry-forward positional trade (NRML; no intraday square-off).
  - Defaults  : macd_far_active = OFF, lots = 1 (65 Qty).
  - Invariant : Buy hedge FIRST -> Sell short SECOND; on exit, Cover short FIRST -> Sell hedge SECOND.
"""

import os
import sys
import math
import time
from datetime import datetime, timedelta
import pytz
import sqlite3
import pandas as pd
import numpy as np
from typing import Dict, Any, Tuple, Optional, List

_ZERODHA_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ZERODHA_ROOT in sys.path:
    sys.path.remove(_ZERODHA_ROOT)
sys.path.insert(0, _ZERODHA_ROOT)

import db
import config as cfg
import utils
import contract_guard
from kite_executor import kite_executor

try:
    import telegram_bot as tg
except Exception:
    tg = None

IST = pytz.timezone("Asia/Kolkata")


def get_db_path() -> str:
    """Returns dynamic DB path honoring test sandbox overrides."""
    return getattr(cfg, "DB_PATH", os.path.join(_ZERODHA_ROOT, "zerodha_trader.db"))


DB_PATH = get_db_path()

# Cache for 1-hour candles
_hourly_cache = {"df": None, "timestamp": 0.0}


# ─────────────────────────────────────────────────────────────────────────────
# 1. DATABASE SCHEMA & PERSISTENCE
# ─────────────────────────────────────────────────────────────────────────────

def init_macd_far_db():
    """Initializes dedicated tables in zerodha_trader.db for MACD Far-Month engine."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS macd_far_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT DEFAULT 'NIFTY',
        regime TEXT NOT NULL,
        state TEXT NOT NULL,
        anchor_line REAL NOT NULL,
        trigger_high REAL,
        trigger_low REAL,
        trigger_time TEXT,
        timeframe TEXT DEFAULT '1H',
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
        created_at TEXT NOT NULL,
        closed_at TEXT,
        exit_reason TEXT
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS macd_far_pulses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pulse_time TEXT NOT NULL,
        spot_price REAL NOT NULL,
        macd_val REAL NOT NULL,
        signal_val REAL NOT NULL,
        hist_val REAL NOT NULL,
        regime TEXT NOT NULL,
        state TEXT NOT NULL,
        anchor_line REAL,
        trigger_high REAL,
        trigger_low REAL,
        action_taken TEXT NOT NULL,
        remarks TEXT
    );
    """)

    for _tbl, _cols in (
        ("macd_far_positions", [
            ("trigger_high", "REAL"),
            ("trigger_low", "REAL"),
            ("trigger_time", "TEXT"),
            ("timeframe", "TEXT DEFAULT '1H'"),
        ]),
        ("macd_far_pulses", [
            ("trigger_high", "REAL"),
            ("trigger_low", "REAL"),
        ]),
    ):
        cur.execute(f"PRAGMA table_info({_tbl})")
        _existing = {row[1] for row in cur.fetchall()}
        for _col, _coldef in _cols:
            if _col not in _existing:
                cur.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_col} {_coldef}")

    cur.execute("""
    CREATE TABLE IF NOT EXISTS macd_far_settings (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """)

    # Sister-safe defaults: OFF until manually armed, strictly 1 lot starter, T+2 + day>=15 roll
    defaults = {
        "macd_far_active": "OFF",
        "lots": "1",
        "fast_period": "9",
        "slow_period": "21",
        "signal_period": "7",
        "target_delta": "0.35",
        "spread_width": "500",
        "slippage_buffer_pct": "3.0",
        "expiry_day15_roll": "ON",
        "expiry_month_mode": "T+2",
        "wait_for_flip_from_regime": "",
    }
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO macd_far_settings (key, value) VALUES (?, ?)", (k, v))

    conn.commit()
    conn.close()


def get_setting(key: str, default: str = "") -> str:
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT value FROM macd_far_settings WHERE key = ?", (key,))
        row = cur.fetchone()
        conn.close()
        return str(row[0]) if row else default
    except Exception:
        return default


def set_setting(key: str, value: str):
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO macd_far_settings (key, value) VALUES (?, ?)", (key, str(value)))
        conn.commit()
        conn.close()
    except Exception as e:
        utils.log(f"[MACD_FAR] Error saving setting {key}: {e}", "ERROR")


# ─────────────────────────────────────────────────────────────────────────────
# 2. BLACK-SCHOLES DELTA & STRIKE MATH
# ─────────────────────────────────────────────────────────────────────────────

def erf_cdf(x: float) -> float:
    """Standard normal cumulative distribution function via erf."""
    return (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0


def calculate_bs_delta(spot: float, strike: float, dte_days: int, iv: float = 0.14, r: float = 0.065, opt_type: str = "CE") -> float:
    """Computes Black-Scholes Delta for European index options."""
    try:
        t = max(dte_days, 1) / 365.0
        d1 = (math.log(spot / strike) + (r + 0.5 * (iv ** 2)) * t) / (iv * math.sqrt(t))
        if opt_type.upper() == "CE":
            return erf_cdf(d1)
        return erf_cdf(d1) - 1.0
    except Exception:
        return 0.5 if opt_type.upper() == "CE" else -0.5


# ─────────────────────────────────────────────────────────────────────────────
# 3. 1-HOUR CANDLES & MACD (9, 21, 7) CALCULATION (NATIVE ZERODHA KITE)
# ─────────────────────────────────────────────────────────────────────────────

def _to_ist_naive(series) -> pd.Series:
    """Converts a timestamp series to naive IST for consistent hourly comparison."""
    s = pd.to_datetime(series)
    if getattr(s.dt, "tz", None) is not None:
        s = s.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    return s


def fetch_hourly_candles(lookback_days: int = 90, force_refresh: bool = False) -> pd.DataFrame:
    """
    Fetches NIFTY 1-hour candles (CLOSED candles only; no live repaint):
    1. Primary: Native Zerodha Kite Connect (interval='60minute').
    2. Persistent Disk Cache: cache/nifty_hourly_candles.csv.
    3. Standalone Fallback: yfinance ^NSEI 60m.
    The currently forming candle is excluded so decisions use only completed 1-hour bars.
    """
    global _hourly_cache
    now_ts = time.time()
    cache_dir = os.path.join(_ZERODHA_ROOT, "cache")
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, "nifty_hourly_candles.csv")

    df = None
    if not force_refresh and _hourly_cache["df"] is not None and (now_ts - _hourly_cache["timestamp"] < 60.0):
        df = _hourly_cache["df"].copy()
    else:
        if kite_executor.ensure_logged_in() and getattr(kite_executor, "kite", None):
            try:
                to_date = datetime.now(IST)
                from_date = to_date - timedelta(days=lookback_days)
                records = kite_executor.kite.historical_data(
                    instrument_token=256265,
                    from_date=from_date,
                    to_date=to_date,
                    interval="60minute",
                )
                if records and len(records) > 20:
                    df = pd.DataFrame(records)
                    df.rename(columns={"date": "Date", "open": "Open", "high": "High", "low": "Low", "close": "Close"}, inplace=True)
                    df["Date"] = _to_ist_naive(df["Date"])
                    df = df.dropna().sort_values("Date").reset_index(drop=True)
                    df.to_csv(cache_file, index=False)
                    _hourly_cache["df"] = df.copy()
                    _hourly_cache["timestamp"] = now_ts
                    utils.log(f"[MACD_FAR] Loaded {len(df)} 1-hour candles directly from Zerodha Kite Connect.", "KITE")
            except Exception as e:
                utils.log(f"[MACD_FAR] Kite 1H fetch notice: {e}", "WARN")

        if df is None or df.empty:
            if os.path.exists(cache_file):
                try:
                    df = pd.read_csv(cache_file)
                    df["Date"] = _to_ist_naive(df["Date"])
                    _hourly_cache["df"] = df.copy()
                    _hourly_cache["timestamp"] = now_ts
                    utils.log("[MACD_FAR] Loaded 1-hour candles from persistent disk cache.", "CACHE")
                except Exception as ex_c:
                    utils.log(f"[MACD_FAR] Hourly cache read error: {ex_c}", "WARN")

        if df is None or df.empty:
            try:
                import yfinance as yf
                raw_yf = yf.download("^NSEI", period="60d", interval="60m", progress=False)
                if not raw_yf.empty:
                    if isinstance(raw_yf.columns, pd.MultiIndex):
                        close_col = [c for c in raw_yf.columns if c[0] == "Close"][0]
                        open_col = [c for c in raw_yf.columns if c[0] == "Open"][0]
                        high_col = [c for c in raw_yf.columns if c[0] == "High"][0]
                        low_col = [c for c in raw_yf.columns if c[0] == "Low"][0]
                        df = pd.DataFrame({
                            "Date": _to_ist_naive(pd.to_datetime(raw_yf.index)),
                            "Open": raw_yf[open_col].values.flatten(),
                            "High": raw_yf[high_col].values.flatten(),
                            "Low": raw_yf[low_col].values.flatten(),
                            "Close": raw_yf[close_col].values.flatten(),
                        })
                    else:
                        df = pd.DataFrame({
                            "Date": _to_ist_naive(pd.to_datetime(raw_yf.index)),
                            "Open": raw_yf["Open"],
                            "High": raw_yf["High"],
                            "Low": raw_yf["Low"],
                            "Close": raw_yf["Close"],
                        })
                    df = df.dropna().sort_values("Date").reset_index(drop=True)
                    df.to_csv(cache_file, index=False)
                    _hourly_cache["df"] = df.copy()
                    _hourly_cache["timestamp"] = now_ts
            except Exception as ex_yf:
                utils.log(f"[MACD_FAR] yfinance 1H download note: {ex_yf}", "WARN")

    if df is not None and not df.empty:
        df = df.copy()
        df["Date"] = _to_ist_naive(df["Date"])
        now_ist_naive = datetime.now(IST).replace(tzinfo=None)
        df = df[df["Date"] + pd.Timedelta(minutes=60) <= now_ist_naive]
        df = df.drop_duplicates(subset=["Date"], keep="last").sort_values("Date").reset_index(drop=True)

    return df if df is not None else pd.DataFrame()


def calculate_macd_hourly(fast: int = 9, slow: int = 21, signal: int = 7, force_refresh: bool = False) -> Dict[str, Any]:
    """Computes MACD (9, 21, 7) on CLOSED 1-hour candles."""
    df = fetch_hourly_candles(force_refresh=force_refresh)
    if df.empty or len(df) < (slow + signal + 5):
        live_spot = float(kite_executor.get_nifty_spot() or 25800.0)
        now_txt = datetime.now(IST).strftime("%Y-%m-%d %H:%M")
        return {
            "macd": 0.0,
            "signal": 0.0,
            "hist": 0.0,
            "regime": "BULLISH",
            "is_crossover": False,
            "spot": live_spot,
            "crossover_time": now_txt,
            "crossover_date": now_txt,
            "anchor_line": live_spot,
            "trigger_high": live_spot,
            "trigger_low": live_spot,
            "trigger_close": live_spot,
            "candle_high": live_spot,
            "candle_low": live_spot,
            "candle_time": now_txt,
            "last_candle_time": None,
            "data_ok": False,
        }

    close = df["Close"].astype(float)
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    hist = macd_line - signal_line

    df_calc = pd.DataFrame({
        "Date": df["Date"],
        "High": df["High"].astype(float),
        "Low": df["Low"].astype(float),
        "Close": close,
        "MACD": macd_line,
        "Signal": signal_line,
        "Hist": hist,
    })

    df_calc["Regime"] = np.where(df_calc["MACD"] > df_calc["Signal"], "BULLISH", "BEARISH")
    df_calc["Prev_Regime"] = df_calc["Regime"].shift(1)
    df_calc["Crossover"] = (df_calc["Regime"] != df_calc["Prev_Regime"]) & df_calc["Prev_Regime"].notna()

    latest = df_calc.iloc[-1]
    current_regime = latest["Regime"]
    is_crossover_today = bool(latest["Crossover"])

    crossovers = df_calc[df_calc["Crossover"]]
    trig = crossovers.iloc[-1] if not crossovers.empty else latest

    trig_time = trig["Date"].strftime("%Y-%m-%d %H:%M")
    candle_time = latest["Date"].strftime("%Y-%m-%d %H:%M")

    return {
        "macd": round(float(latest["MACD"]), 2),
        "signal": round(float(latest["Signal"]), 2),
        "hist": round(float(latest["Hist"]), 2),
        "regime": current_regime,
        "is_crossover": is_crossover_today,
        "spot": round(float(latest["Close"]), 2),
        "crossover_time": trig_time,
        "crossover_date": trig_time,
        "anchor_line": round(float(trig["Close"]), 2),
        "trigger_high": round(float(trig["High"]), 2),
        "trigger_low": round(float(trig["Low"]), 2),
        "trigger_close": round(float(trig["Close"]), 2),
        "candle_high": round(float(latest["High"]), 2),
        "candle_low": round(float(latest["Low"]), 2),
        "candle_time": candle_time,
        "last_candle_time": candle_time,
        "data_ok": True,
    }


calculate_macd_daily = calculate_macd_hourly


# ─────────────────────────────────────────────────────────────────────────────
# 4. FAR-MONTH EXPIRY & STRIKE CANDIDATE SELECTION (500-PT GRID)
# ─────────────────────────────────────────────────────────────────────────────

EXPIRY_MODE_LABELS = {
    "T+1": "Second Month (T+1)",
    "T+2": "Far Month (T+2 / 3rd Month)",
    "T+3": "4th Month (T+3)",
}


def _norm_exp(exp_str: Any) -> str:
    s = str(exp_str or "").strip()
    if not s:
        return ""
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%Y%m%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    return s[:10]


def _load_nifty_opt_rows() -> List[Dict[str, Any]]:
    """Normalizes Zerodha DataFrame (or list[dict] in tests) into uniform dicts."""
    raw = kite_executor._load_security_master()
    if raw is None:
        return []
    out: List[Dict[str, Any]] = []
    if isinstance(raw, pd.DataFrame):
        if raw.empty:
            return []
        sub = raw[
            (raw["name"].astype(str).str.upper() == "NIFTY")
            & (raw["exchange"].astype(str).str.upper() == "NFO")
            & (raw["instrument_type"].astype(str).str.upper().isin(["CE", "PE"]))
        ]
        for _, r in sub.iterrows():
            out.append({
                "expiry": _norm_exp(r.get("expiry", "")),
                "strike": int(float(r.get("strike") or 0)),
                "option_type": str(r.get("instrument_type", "")).strip().upper(),
                "token": str(r.get("instrument_token", "")).strip(),
                "tradingsymbol": str(r.get("tradingsymbol", "")).strip().upper(),
            })
        return out
    if isinstance(raw, list):
        for r in raw:
            name = str(r.get("name") or r.get("symbol_name") or "NIFTY").upper()
            opt = str(r.get("instrument_type") or r.get("option_type") or "").upper()
            seg = str(r.get("exchange") or r.get("instrument_segment") or "NFO").upper()
            if name == "NIFTY" and seg in ("NFO", "OPTIDX") and opt in ("CE", "PE"):
                out.append({
                    "expiry": _norm_exp(r.get("expiry") or r.get("expiry_date") or ""),
                    "strike": int(float(r.get("strike") or r.get("strike_price") or 0)),
                    "option_type": opt,
                    "token": str(r.get("instrument_token") or r.get("token") or r.get("security_id") or "").strip(),
                    "tradingsymbol": str(r.get("tradingsymbol") or r.get("trading_symbol") or "").strip().upper(),
                })
        return out
    return []


def _monthly_expiries_list() -> List[str]:
    """Returns final expiry of each future calendar month present in Zerodha security master."""
    rows = _load_nifty_opt_rows()
    if not rows:
        return []
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    future_exp = sorted({r["expiry"] for r in rows if r.get("expiry") and r["expiry"] >= today_str})
    months_seen = []
    for exp in future_exp:
        ym = exp[:7]
        if ym not in months_seen:
            months_seen.append(ym)
    monthly_expiries = []
    for ym in months_seen:
        month_contracts = [e for e in future_exp if e.startswith(ym)]
        if month_contracts:
            monthly_expiries.append(month_contracts[-1])
    return monthly_expiries


def get_far_month_expiry(month_mode: Optional[str] = None) -> str:
    """
    Identifies the target non-current Monthly Expiry from Zerodha Security Master.
    Rule: Never Current Month (T+0). Base T+2; on/after 15th rolls +1 month ahead.
    """
    mode = (month_mode or get_setting("expiry_month_mode", "T+2")).upper().strip()
    mode_to_idx = {"T+1": 1, "T+2": 2, "T+3": 3}
    base_idx = mode_to_idx.get(mode, 2)
    day15_roll = str(get_setting("expiry_day15_roll", "ON") or "ON").strip().upper() != "OFF"
    target_idx = base_idx + (1 if (day15_roll and datetime.now(IST).day >= 15) else 0)

    monthly_expiries = _monthly_expiries_list()
    if not monthly_expiries:
        raw = kite_executor._load_security_master()
        if raw is None or (isinstance(raw, pd.DataFrame) and raw.empty) or (isinstance(raw, list) and not raw):
            dt = datetime.now(IST)
            m = dt.month + target_idx
            y = dt.year
            while m > 12:
                m -= 12
                y += 1
            return f"{y:04d}-{m:02d}-25"
        return ""

    if len(monthly_expiries) > target_idx:
        return monthly_expiries[target_idx]
    if len(monthly_expiries) > 1:
        return monthly_expiries[-1]
    return ""


def get_entry_expiry_candidates(month_mode: Optional[str] = None) -> List[str]:
    """V9.5 Option B liquid-chain fallback: desired expiry first, then nearest non-current expiries."""
    target = get_far_month_expiry(month_mode=month_mode)
    if not target:
        return []
    monthly = _monthly_expiries_list()
    if len(monthly) <= 1:
        return [target]
    others = [e for e in monthly[1:] if e != target]
    try:
        t_dt = datetime.strptime(target, "%Y-%m-%d")
    except Exception:
        return [target] + others

    def _dist(e):
        try:
            return abs((datetime.strptime(e, "%Y-%m-%d") - t_dt).days)
        except Exception:
            return 99999

    others.sort(key=lambda e: (_dist(e), e))
    return [target] + others


def _available_x500_strikes(expiry: str, opt_type: str) -> Optional[set]:
    rows = _load_nifty_opt_rows()
    if not rows:
        return None
    avail = set()
    for r in rows:
        if r["expiry"] == expiry and r["option_type"] == opt_type and r["strike"] % 500 == 0:
            avail.add(r["strike"])
    return avail


def _lookup_option_symbol(expiry: str, strike: int, opt_type: str) -> Optional[dict]:
    """Calls kite_executor.search_option_symbol using expiry_date= (safe against expiry= kwarg bug)."""
    try:
        return kite_executor.search_option_symbol(expiry_date=expiry, strike_price=strike, option_type=opt_type)
    except TypeError:
        return kite_executor.search_option_symbol(expiry, strike, opt_type)


def _build_candidate_for_expiry(spot: float, regime: str, expiry: str, total_delta: float) -> Dict[str, Any]:
    opt_type = "PE" if regime == "BULLISH" else "CE"
    spread_width = 500
    try:
        exp_dt = datetime.strptime(expiry, "%Y-%m-%d")
        dte = max((exp_dt.date() - datetime.now(IST).date()).days, 1)
    except Exception:
        dte = 90

    base_strike = int(round(spot / 500.0) * 500)
    search_range = range(base_strike - 3500, base_strike + 3500, 500)
    evaluated = []
    for k in search_range:
        delta = calculate_bs_delta(spot, k, dte, opt_type=opt_type)
        evaluated.append((k, abs(delta)))
    qualified = [(k, ad) for k, ad in evaluated if ad >= total_delta - 1e-9]
    ordered = sorted(qualified or evaluated, key=lambda x: (abs(x[1] - total_delta), x[0]))

    avail = _available_x500_strikes(expiry, opt_type)
    selected = None
    if qualified:
        for k, ad in ordered:
            hedge = k - spread_width if regime == "BULLISH" else k + spread_width
            if avail is not None and (k not in avail or hedge not in avail):
                continue
            sm = _lookup_option_symbol(expiry, k, opt_type)
            hm = _lookup_option_symbol(expiry, hedge, opt_type)
            st = str(sm.get("token", "") or "") if sm else ""
            ht = str(hm.get("token", "") or "") if hm else ""
            if st and ht:
                selected = (k, hedge, ad, st, ht, sm, hm)
                break

    delta_ok = bool(qualified)
    pair_ok = selected is not None
    if selected is None:
        k, ad = ordered[0] if ordered else (base_strike, 0.0)
        hedge = k - spread_width if regime == "BULLISH" else k + spread_width
        sm = _lookup_option_symbol(expiry, k, opt_type)
        hm = _lookup_option_symbol(expiry, hedge, opt_type)
        st = str(sm.get("token", "") or "") if sm else ""
        ht = str(hm.get("token", "") or "") if hm else ""
        selected = (k, hedge, ad, st, ht, sm, hm)

    short_strike, hedge_strike, best_abs_delta, short_token, hedge_token, short_meta, hedge_meta = selected
    short_sym = short_meta.get("trading_symbol", f"NIFTY_{expiry}_{short_strike}_{opt_type}") if short_meta else ""
    hedge_sym = hedge_meta.get("trading_symbol", f"NIFTY_{expiry}_{hedge_strike}_{opt_type}") if hedge_meta else ""

    short_ltp = float(kite_executor.get_ltp(short_token, short_sym) or 0.0) if short_token else 0.0
    hedge_ltp = float(kite_executor.get_ltp(hedge_token, hedge_sym) or 0.0) if hedge_token else 0.0
    tokens_ok = bool(short_token and hedge_token)
    liquidity_ok = bool(tokens_ok and short_ltp > 0.0 and hedge_ltp > 0.0)
    net_credit = round(max(0.0, short_ltp - hedge_ltp), 2) if tokens_ok else 0.0

    return {
        "expiry": expiry,
        "dte": dte,
        "regime": regime,
        "opt_type": opt_type,
        "short_strike": short_strike,
        "short_token": short_token,
        "short_sym": short_sym,
        "short_ltp": short_ltp,
        "hedge_strike": hedge_strike,
        "hedge_token": hedge_token,
        "hedge_sym": hedge_sym,
        "hedge_ltp": hedge_ltp,
        "net_credit": net_credit,
        "max_risk": round(spread_width - net_credit, 2),
        "delta_ok": delta_ok,
        "delta_floor": total_delta,
        "short_delta": round(best_abs_delta, 4),
        "tokens_ok": tokens_ok,
        "pair_ok": pair_ok,
        "liquidity_ok": liquidity_ok,
    }


def inspect_far_month_candidates(spot: float, regime: str, target_delta: float = 0.35, spread_width: int = 500, month_mode: Optional[str] = None) -> Dict[str, Any]:
    """V9.5 500-multiple Far-Month strike selection with |Delta| >= 0.35 floor and Option B fallback."""
    requested_expiry = get_far_month_expiry(month_mode=month_mode)
    total_delta = max(0.35, float(target_delta or 0.35))
    opt_type = "PE" if regime == "BULLISH" else "CE"
    if not requested_expiry:
        return {
            "expiry": "", "expiry_requested": "", "expiry_fallback": False,
            "fallback_expiries_tried": [], "dte": 90, "regime": regime, "opt_type": opt_type,
            "short_strike": 0, "short_token": "", "short_sym": "", "short_ltp": 0.0,
            "hedge_strike": 0, "hedge_token": "", "hedge_sym": "", "hedge_ltp": 0.0,
            "net_credit": 0.0, "max_risk": 500.0, "delta_ok": False, "delta_floor": total_delta,
            "short_delta": 0.0, "tokens_ok": False, "pair_ok": False, "liquidity_ok": False,
        }

    tried = []
    first_cand = None
    chosen = None
    for exp in get_entry_expiry_candidates(month_mode=month_mode):
        cand = _build_candidate_for_expiry(spot, regime, exp, total_delta)
        if first_cand is None:
            first_cand = cand
        if cand.get("pair_ok") and cand.get("delta_ok") and cand.get("tokens_ok") and cand.get("liquidity_ok"):
            chosen = cand
            break
        tried.append({
            "expiry": exp,
            "delta_ok": cand.get("delta_ok"),
            "tokens_ok": cand.get("tokens_ok"),
            "pair_ok": cand.get("pair_ok"),
            "liquidity_ok": cand.get("liquidity_ok"),
        })
    if chosen is None:
        chosen = first_cand or _build_candidate_for_expiry(spot, regime, requested_expiry, total_delta)
    chosen["expiry_requested"] = requested_expiry
    chosen["expiry_fallback"] = str(chosen.get("expiry")) != str(requested_expiry)
    chosen["fallback_expiries_tried"] = tried
    return chosen


# ─────────────────────────────────────────────────────────────────────────────
# 5. PULSE TIMING & STATE MACHINE EVALUATION
# ─────────────────────────────────────────────────────────────────────────────

PULSE_SLOTS = [
    ("10:15", "10:20", "Pulse 1 (10:15 IST 1H Close)"),
    ("11:15", "11:20", "Pulse 2 (11:15 IST 1H Close)"),
    ("12:15", "12:20", "Pulse 3 (12:15 IST 1H Close)"),
    ("13:15", "13:20", "Pulse 4 (13:15 IST 1H Close)"),
    ("14:15", "14:20", "Pulse 5 (14:15 IST 1H Close)"),
    ("15:15", "15:20", "Pulse 6 (15:15 IST 1H Close)"),
]


def is_pulse_time() -> Tuple[bool, str]:
    now_ist = datetime.now(IST)
    hm = now_ist.strftime("%H:%M")
    for start, end, label in PULSE_SLOTS:
        if start <= hm < end:
            return True, label
    return False, ""


def get_active_macd_position() -> Optional[Dict[str, Any]]:
    init_macd_far_db()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("""
        SELECT * FROM macd_far_positions
        WHERE state IN ('ACTIVE', 'FLAT_TRIGGER_BREACH', 'FLAT_ANCHOR_BREACH')
        ORDER BY id DESC LIMIT 1
    """)
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def deploy_macd_spread(
    regime: str,
    anchor_line: float,
    force_live: bool = True,
    month_mode: Optional[str] = None,
    trigger_high: Optional[float] = None,
    trigger_low: Optional[float] = None,
    trigger_time: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Deploys Far-Month 500-pt Spread with Zero Naked Invariant (Zerodha NRML):
      Step 1: BUY Hedge FIRST
      Step 2: SELL Short SECOND
    """
    init_macd_far_db()
    existing = get_active_macd_position()
    if existing and existing.get("state") == "ACTIVE":
        return {
            "success": False,
            "message": f"Active MACD spread #{existing.get('id')} already open. Close it before a new entry.",
        }

    if trigger_high is None:
        trigger_high = float(anchor_line)
    if trigger_low is None:
        trigger_low = float(anchor_line)
    if trigger_time is None:
        trigger_time = datetime.now(IST).strftime("%Y-%m-%d %H:%M")

    lot_size = int(db.get("lot_size", "65") or 65)
    num_lots = int(get_setting("lots", "1") or 1)
    total_qty = num_lots * lot_size

    spot = float(kite_executor.get_nifty_spot() or anchor_line)
    target_delta = max(0.35, float(get_setting("target_delta", "0.35") or 0.35))
    cand = inspect_far_month_candidates(spot, regime, target_delta=target_delta, month_mode=month_mode)

    if not cand.get("delta_ok", True):
        err_msg = (
            f"No 500-multiple strike with |delta| >= {cand.get('delta_floor', 0.35)} on expiry "
            f"{cand.get('expiry', '')}. Entry blocked (fail-closed)."
        )
        utils.log(f"[MACD_FAR] 🛑 {err_msg}", "ERROR")
        return {"success": False, "message": err_msg}
    if int(cand.get("short_strike") or 0) % 500 != 0 or int(cand.get("hedge_strike") or 0) % 500 != 0:
        err_msg = (
            f"Non-500-multiple strike rejected (short={cand.get('short_strike')}, "
            f"hedge={cand.get('hedge_strike')}). MACD trades ONLY 500-multiples."
        )
        utils.log(f"[MACD_FAR] 🛑 {err_msg}", "ERROR")
        return {"success": False, "message": err_msg}

    if cand.get("expiry_fallback"):
        utils.log(
            f"🔄 [MACD_FAR] Option B liquid-chain fallback: requested {cand.get('expiry_requested')} "
            f"has no valid x500 ±500 pair -> using {cand.get('expiry')}.",
            "WARNING",
        )

    short_token = cand["short_token"]
    hedge_token = cand["hedge_token"]
    short_sym = cand["short_sym"]
    hedge_sym = cand["hedge_sym"]

    if not short_token or not hedge_token:
        err_msg = f"Failed to resolve security tokens for {cand['short_strike']} / {cand['hedge_strike']} on {cand['expiry']}"
        utils.log(f"[MACD_FAR] {err_msg}", "ERROR")
        return {"success": False, "message": err_msg}

    try:
        foreign_contracts, guard_errors = contract_guard.get_foreign_contracts_for_macd(DB_PATH)
    except Exception as guard_ex:
        foreign_contracts, guard_errors = set(), [str(guard_ex)]
    if guard_errors:
        err_msg = "Collision guard unavailable — entry BLOCKED (fail-closed): " + "; ".join(guard_errors)
        utils.log(f"[MACD_FAR] 🛑 {err_msg}", "CRITICAL")
        return {"success": False, "message": err_msg}

    legs = [
        (cand["short_strike"], cand["opt_type"], cand["expiry"]),
        (cand["hedge_strike"], cand["opt_type"], cand["expiry"]),
    ]
    overlaps = contract_guard.find_overlap(foreign_contracts, legs)
    if overlaps:
        txt = ", ".join(f"{k} {o} ({e})" for k, o, e in overlaps)
        err_msg = (
            f"V9.5 CONTRACT CLASH GUARD BLOCKED entry: {txt} already active/planned in another engine. "
            "No order was placed."
        )
        utils.log(f"[MACD_FAR] 🛑 {err_msg}", "ALERT")
        if tg:
            tg.send(f"🛡️ <b>MACD ENTRY BLOCKED — CONTRACT CLASH</b>\n{err_msg}", alert_key="macd_far_clash_block")
        return {"success": False, "message": err_msg, "collision": [f"{k} {o} ({e})" for k, o, e in overlaps]}

    logged_in = kite_executor.ensure_logged_in()
    if not logged_in and not getattr(kite_executor, "is_logged_in", False):
        err_msg = "Zerodha Kite session inactive. Login required via Dashboard."
        utils.log(f"[MACD_FAR] {err_msg}", "ERROR")
        return {"success": False, "message": err_msg}

    utils.log(
        f"🚀 [MACD_FAR] Deploying {regime} Spread (NRML): Hedge {cand['hedge_strike']} {cand['opt_type']} "
        f"-> Sell {cand['short_strike']} {cand['opt_type']} ({total_qty} qty)...",
        "ORDER",
    )

    # STEP 1: BUY HEDGE FIRST
    hedge_fill = 0.0
    try:
        hedge_order_id, hedge_ok = kite_executor.execute_buy_and_confirm(
            trading_symbol=hedge_sym,
            symbol_token=hedge_token,
            qty=total_qty,
            limit_price=0.0,
            product="NRML",
        )
        if not hedge_ok and db.get("paper_mode", "NO") != "YES":
            last_err = getattr(kite_executor, "last_order_error", "") or "Rejected"
            err_msg = f"Hedge buy failed for {hedge_sym} ({last_err}). Aborting short sell to prevent naked exposure!"
            utils.log(f"[MACD_FAR] 🛑 {err_msg}", "CRITICAL")
            if tg:
                tg.send(f"🚨 <b>MACD FAR-MONTH ENTRY ABORTED</b>\n{err_msg}", alert_key="macd_far_hedge_fail")
            return {"success": False, "message": err_msg}
        hedge_fill = float(kite_executor.get_order_fill_price(hedge_order_id) or 0.0) if hedge_order_id else cand["hedge_ltp"]
        if hedge_fill <= 0:
            hedge_fill = cand["hedge_ltp"]
    except Exception as ex_h:
        err_msg = f"Exception buying hedge: {ex_h}. Aborting short sell!"
        utils.log(f"[MACD_FAR] 🛑 {err_msg}", "CRITICAL")
        return {"success": False, "message": err_msg}

    # STEP 2: SELL SHORT SECOND
    short_fill = 0.0
    try:
        short_order_id, short_ok = kite_executor.execute_sell_and_confirm(
            trading_symbol=short_sym,
            symbol_token=short_token,
            qty=total_qty,
            limit_price=0.0,
            product="NRML",
        )
        if not short_ok and db.get("paper_mode", "NO") != "YES":
            last_err = getattr(kite_executor, "last_order_error", "") or "Rejected"
            err_msg = f"Short sell failed for {short_sym} ({last_err}) after Hedge was bought! Evacuating orphan hedge {hedge_sym} immediately!"
            utils.log(f"[MACD_FAR] ⚠️ {err_msg}", "CRITICAL")
            kite_executor.execute_sell_and_confirm(
                trading_symbol=hedge_sym,
                symbol_token=hedge_token,
                qty=total_qty,
                limit_price=0.0,
                product="NRML",
            )
            if tg:
                tg.send(f"🚨 <b>MACD FAR-MONTH ENTRY FAILED</b>\n{err_msg}\nOrphan hedge evacuated.", alert_key="macd_far_orphan_hedge_evac")
            return {"success": False, "message": err_msg}
        short_fill = float(kite_executor.get_order_fill_price(short_order_id) or 0.0) if short_order_id else cand["short_ltp"]
        if short_fill <= 0:
            short_fill = cand["short_ltp"]
    except Exception as ex_s:
        err_msg = f"Exception selling short: {ex_s}"
        utils.log(f"[MACD_FAR] ⚠️ {err_msg}", "ERROR")
        return {"success": False, "message": err_msg}

    net_credit = round(max(0.0, short_fill - hedge_fill), 2)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO macd_far_positions (
            symbol, regime, state, anchor_line, trigger_high, trigger_low, trigger_time, timeframe, expiry,
            short_strike, short_opt_type, short_token, short_sym, short_entry_price,
            hedge_strike, hedge_opt_type, hedge_token, hedge_sym, hedge_entry_price,
            quantity, net_credit, created_at
        ) VALUES (?, ?, 'ACTIVE', ?, ?, ?, ?, '1H', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        "NIFTY", regime, anchor_line, float(trigger_high), float(trigger_low), trigger_time, cand["expiry"],
        cand["short_strike"], cand["opt_type"], short_token, short_sym, short_fill,
        cand["hedge_strike"], cand["opt_type"], hedge_token, hedge_sym, hedge_fill,
        total_qty, net_credit, now_str,
    ))
    pos_id = cur.lastrowid
    conn.commit()
    conn.close()

    msg = f"✅ Deployed MACD Far-Month #{pos_id} ({regime}): Sell {cand['short_strike']} @ ₹{short_fill:.2f} + Hedge {cand['hedge_strike']} @ ₹{hedge_fill:.2f} (Net Credit: +₹{net_credit:.2f}/sh)"
    utils.log(f"[MACD_FAR] {msg}", "SUCCESS")
    if tg:
        tg.send(f"🚀 <b>MACD FAR-MONTH DEPLOYED</b>\n{msg}", alert_key="macd_far_deploy_success")
    return {"success": True, "position_id": pos_id, "message": msg}


def close_macd_spread(position: Dict[str, Any], reason: str, set_state: str = "CLOSED") -> Dict[str, Any]:
    """Squares off active Far-Month spread cleanly: Cover Short FIRST -> Sell Hedge SECOND."""
    pos_id = position["id"]
    qty = position["quantity"]
    short_token = position["short_token"]
    hedge_token = position["hedge_token"]
    short_sym = position.get("short_sym", "SHORT")
    hedge_sym = position.get("hedge_sym", "HEDGE")

    utils.log(f"🚪 [MACD_FAR] Closing Position #{pos_id} ({reason}): Buy Short {short_sym} FIRST -> Sell Hedge {hedge_sym} SECOND...", "ORDER")
    paper_mode = db.get("paper_mode", "NO") == "YES"

    short_exit = 0.0
    if not short_token:
        err_msg = f"Missing short token for position #{pos_id}. Refusing to sell hedge {hedge_sym}."
        utils.log(f"[MACD_FAR] 🛑 {err_msg}", "CRITICAL")
        return {"success": False, "message": err_msg}
    try:
        s_order_id, s_ok = kite_executor.execute_buy_and_confirm(
            trading_symbol=short_sym,
            symbol_token=short_token,
            qty=qty,
            limit_price=0.0,
            product="NRML",
        )
        if (not s_ok) and (not paper_mode):
            last_err = getattr(kite_executor, "last_order_error", "") or "Rejected"
            err_msg = f"Short cover FAILED for {short_sym} ({last_err}). Hedge {hedge_sym} NOT sold; position remains open."
            utils.log(f"[MACD_FAR] 🛑 {err_msg}", "CRITICAL")
            if tg:
                tg.send(f"🚨 <b>MACD FAR-MONTH COVER FAILED</b>\n{err_msg}", alert_key="macd_far_cover_fail")
            return {"success": False, "message": err_msg}
        if s_ok and s_order_id:
            short_exit = float(kite_executor.get_order_fill_price(s_order_id) or 0.0)
        if short_exit <= 0:
            short_exit = float(kite_executor.get_ltp(short_token, short_sym) or position.get("short_entry_price", 0.0))
    except Exception as e:
        err_msg = f"Exception covering short for position #{pos_id}: {e}. Hedge {hedge_sym} NOT sold."
        utils.log(f"[MACD_FAR] 🛑 {err_msg}", "CRITICAL")
        return {"success": False, "message": err_msg}

    hedge_exit = 0.0
    if hedge_token:
        try:
            h_order_id, h_ok = kite_executor.execute_sell_and_confirm(
                trading_symbol=hedge_sym,
                symbol_token=hedge_token,
                qty=qty,
                limit_price=0.0,
                product="NRML",
            )
            if h_ok and h_order_id:
                hedge_exit = float(kite_executor.get_order_fill_price(h_order_id) or 0.0)
            if hedge_exit <= 0:
                hedge_exit = float(kite_executor.get_ltp(hedge_token, hedge_sym) or position.get("hedge_entry_price", 0.0))
        except Exception as e:
            utils.log(f"[MACD_FAR] Error exiting hedge: {e}", "ERROR")

    short_entry = float(position.get("short_entry_price", 0.0))
    hedge_entry = float(position.get("hedge_entry_price", 0.0))
    short_pnl = (short_entry - short_exit) * qty if short_exit > 0 else 0.0
    hedge_pnl = (hedge_exit - hedge_entry) * qty if hedge_exit > 0 else 0.0
    total_realized_pnl = round(short_pnl + hedge_pnl, 2)

    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        UPDATE macd_far_positions
        SET state = ?,
            short_exit_price = ?,
            hedge_exit_price = ?,
            pnl_realized = ?,
            closed_at = ?,
            exit_reason = ?
        WHERE id = ?
    """, (set_state, short_exit, hedge_exit, total_realized_pnl, now_str, reason, pos_id))
    conn.commit()
    conn.close()

    msg = f"Closed MACD Far #{pos_id} ({reason}) -> P&L: ₹{total_realized_pnl:,.2f} | State: {set_state}"
    utils.log(f"[MACD_FAR] {msg}", "SUCCESS")
    if tg:
        tg.send(f"🚪 <b>MACD FAR-MONTH SPREAD CLOSED</b>\n{msg}", alert_key="macd_far_close")
    return {"success": True, "pnl": total_realized_pnl, "message": msg}


def _trigger_levels(pos: Dict[str, Any]) -> Tuple[float, float]:
    th = pos.get("trigger_high")
    tl = pos.get("trigger_low")
    if th is None:
        th = float(pos.get("anchor_line") or 0.0)
    if tl is None:
        tl = float(pos.get("anchor_line") or 0.0)
    return float(th), float(tl)


def _mark_position_closed(pos_id: int):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE macd_far_positions SET state = 'CLOSED', closed_at = ? WHERE id = ?",
        (datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"), pos_id),
    )
    conn.commit()
    conn.close()


def evaluate_macd_far_pulse(force_pulse: bool = False) -> Dict[str, Any]:
    """Evaluates 1H MACD (9, 21, 7) on CLOSED 1H candles & Trigger-Candle High/Low stop."""
    init_macd_far_db()
    is_active = get_setting("macd_far_active", "OFF").upper() == "ON"
    if not is_active and not force_pulse:
        return {"status": "SKIPPED", "message": "Engine is toggled OFF in settings."}

    in_pulse, pulse_desc = is_pulse_time()
    if not in_pulse and not force_pulse:
        return {"status": "SKIPPED", "message": "Outside pulse window."}

    fast = int(get_setting("fast_period", "9"))
    slow = int(get_setting("slow_period", "21"))
    sig = int(get_setting("signal_period", "7"))
    macd_data = calculate_macd_hourly(fast=fast, slow=slow, signal=sig, force_refresh=True)

    if not macd_data.get("data_ok", True):
        return {"status": "WAITING", "message": "1H candle data unavailable/insufficient; no action taken."}

    if not force_pulse and macd_data.get("last_candle_time"):
        now_ist = datetime.now(IST).replace(tzinfo=None)
        expected_close = now_ist.replace(minute=15, second=0, microsecond=0)
        last_dt = datetime.strptime(macd_data["last_candle_time"], "%Y-%m-%d %H:%M")
        if last_dt + timedelta(minutes=60) < expected_close:
            return {
                "status": "WAITING",
                "message": f"Awaiting closed 1H candle for {expected_close.strftime('%H:%M')} IST (latest={macd_data['last_candle_time']}).",
            }

    spot = float(macd_data["spot"])
    regime = macd_data["regime"]
    calc_anchor = float(macd_data["anchor_line"])
    trig_high = float(macd_data["trigger_high"])
    trig_low = float(macd_data["trigger_low"])
    trig_close = float(macd_data.get("trigger_close", calc_anchor))
    trig_time = macd_data.get("crossover_time", "")
    candle_high = float(macd_data.get("candle_high", spot))
    candle_low = float(macd_data.get("candle_low", spot))
    candle_time = macd_data.get("candle_time", "")

    def _right_side(reg: str, px: float, lo: float, hi: float) -> bool:
        return (px >= lo) if reg == "BULLISH" else (px <= hi)

    active_pos = get_active_macd_position()
    action_taken = "HOLD"
    remarks = f"1H Close: {spot:.2f} ({candle_time}) | MACD: {macd_data['macd']} | Sig: {macd_data['signal']} | Regime: {regime}"

    if active_pos is None:
        wait_from = get_setting("wait_for_flip_from_regime", "").strip().upper()
        if wait_from and regime == wait_from:
            action_taken = f"WAIT_FOR_FLIP_FROM_{wait_from}"
            remarks += f" | Wait-for-Next-Flip ARMED (skipping stale {wait_from} trend). Staying in CASH until fresh MACD flip."
        else:
            if wait_from and regime != wait_from:
                set_setting("wait_for_flip_from_regime", "")
                remarks += f" | Fresh MACD flip detected ({wait_from} -> {regime}); Wait-for-Flip guard cleared."
            if _right_side(regime, spot, trig_low, trig_high):
                action_taken = f"DEPLOY_{regime}"
                remarks += f" | Trigger candle {trig_time} High {trig_high:.2f} / Low {trig_low:.2f}. Deploying {regime} spread."
                deploy_macd_spread(regime, trig_close, trigger_high=trig_high, trigger_low=trig_low, trigger_time=trig_time)
            else:
                action_taken = "STANDBY_TRIGGER_BREACH"
                remarks += f" | 1H close {spot:.2f} is outside trigger range (High {trig_high:.2f} / Low {trig_low:.2f}). Standing by in CASH."

    elif active_pos["state"] == "ACTIVE":
        pos_regime = active_pos["regime"]
        pos_high, pos_low = _trigger_levels(active_pos)

        if regime != pos_regime:
            action_taken = f"FLIP_TO_{regime}"
            remarks += f" | 1H MACD flipped from {pos_regime} to {regime}."
            close_res = close_macd_spread(active_pos, f"MACD 1H Flip to {regime}", set_state="CLOSED")
            if close_res.get("success"):
                deploy_macd_spread(regime, trig_close, trigger_high=trig_high, trigger_low=trig_low, trigger_time=trig_time)
            else:
                action_taken = "FLIP_CLOSE_FAILED"
                remarks += f" | Old spread close FAILED ({close_res.get('message')}); opposite deploy skipped."
        else:
            breached = (
                (pos_regime == "BULLISH" and spot < pos_low)
                or (pos_regime == "BEARISH" and spot > pos_high)
            )
            if breached:
                level = pos_low if pos_regime == "BULLISH" else pos_high
                level_name = "Low" if pos_regime == "BULLISH" else "High"
                action_taken = "TRIGGER_BREACH_EXIT"
                remarks += f" | 1H close {spot:.2f} breached trigger candle {level_name} {level:.2f}. Trade closed (close-only)."
                close_res = close_macd_spread(active_pos, f"Trigger Candle Close Breach ({spot:.2f} vs {level:.2f})", set_state="FLAT_TRIGGER_BREACH")
                if not close_res.get("success"):
                    action_taken = "TRIGGER_BREACH_EXIT_FAILED"
                    remarks += f" | Exit FAILED ({close_res.get('message')}); position remains open."
            else:
                action_taken = "HOLD_ACTIVE"
                remarks += f" | 1H close inside trigger range (High {pos_high:.2f} / Low {pos_low:.2f}). Holding spread."

    elif active_pos["state"] in ("FLAT_TRIGGER_BREACH", "FLAT_ANCHOR_BREACH"):
        pos_regime = active_pos["regime"]
        pos_high, pos_low = _trigger_levels(active_pos)

        if regime != pos_regime:
            action_taken = f"FLIP_TO_{regime}"
            remarks += f" | 1H MACD flipped to {regime} while flat."
            _mark_position_closed(active_pos["id"])
            deploy_macd_spread(regime, trig_close, trigger_high=trig_high, trigger_low=trig_low, trigger_time=trig_time)
        else:
            if _right_side(pos_regime, spot, pos_low, pos_high):
                action_taken = f"RE_ENTER_{pos_regime}"
                remarks += f" | 1H close {spot:.2f} recovered inside trigger range; recovery candle {candle_time} = NEW trigger."
                _mark_position_closed(active_pos["id"])
                deploy_macd_spread(pos_regime, spot, trigger_high=candle_high, trigger_low=candle_low, trigger_time=candle_time)
            else:
                action_taken = "WAIT_IN_CASH"
                remarks += f" | 1H close {spot:.2f} still outside trigger range. Sitting in cash."

    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    log_high, log_low = _trigger_levels(active_pos) if active_pos else (trig_high, trig_low)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO macd_far_pulses (
            pulse_time, spot_price, macd_val, signal_val, hist_val,
            regime, state, anchor_line, trigger_high, trigger_low, action_taken, remarks
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        now_str, spot, macd_data["macd"], macd_data["signal"], macd_data["hist"],
        regime, active_pos["state"] if active_pos else "IDLE",
        active_pos["anchor_line"] if active_pos else calc_anchor,
        log_high, log_low, action_taken, remarks,
    ))
    conn.commit()
    conn.close()

    utils.log(f"⏰ [MACD_FAR] 1H Pulse Audit ({pulse_desc or 'Force'}): {action_taken} -> {remarks}", "PULSE")
    return {
        "status": "COMPLETED",
        "action": action_taken,
        "spot": spot,
        "regime": regime,
        "message": remarks,
    }


def get_recent_pulses(limit: int = 15) -> List[Dict[str, Any]]:
    init_macd_far_db()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT * FROM macd_far_pulses ORDER BY id DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_positions(limit: int = 20) -> List[Dict[str, Any]]:
    init_macd_far_db()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT * FROM macd_far_positions ORDER BY id DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────────────────────────────────────
# 6. STREAMLIT COCKPIT RENDERER (DEDICATED ZERODHA PAGE)
# ─────────────────────────────────────────────────────────────────────────────

def render_macd_far_cockpit(portfolio: Dict[str, Any]):
    """Renders the dedicated Streamlit cockpit for Zerodha MACD 1H Far-Month Spread Engine."""
    import streamlit as st

    init_macd_far_db()

    st.markdown("""
    <div style="background:linear-gradient(135deg, #091e3a 0%, #2b4162 100%); padding:20px; border-radius:12px; margin-bottom:20px; color:#ffffff; border:1px solid #3b82f6;">
        <h2 style="margin:0; font-size:1.6rem; color:#60a5fa; display:flex; align-items:center; gap:10px;">
            📊 NIFTY 1-Hour MACD (9, 21, 7) Far-Month Spread Engine (Zerodha)
        </h2>
        <p style="margin:4px 0 0 0; font-size:0.88rem; color:#cbd5e1;">
            Hourly Closed-Candle MACD | Pulses 10:15–15:15 IST | Trigger Candle High/Low Stop (Close-Only) | <b>V9.5: 500-Multiple Grid ONLY | |Delta| &ge; 0.35 | T+2 Base + Day&ge;15 Roll</b> | 500-pt Helmet | 1 Lot Starter
        </p>
    </div>
    """, unsafe_allow_html=True)

    fast = int(get_setting("fast_period", "9"))
    slow = int(get_setting("slow_period", "21"))
    sig = int(get_setting("signal_period", "7"))
    macd_data = calculate_macd_hourly(fast=fast, slow=slow, signal=sig)

    active_pos = get_active_macd_position()
    engine_active = get_setting("macd_far_active", "OFF").upper() == "ON"
    expiry_mode = get_setting("expiry_month_mode", "T+2").upper()
    if expiry_mode not in EXPIRY_MODE_LABELS:
        expiry_mode = "T+2"

    kpi_col1, kpi_col2, kpi_col3, kpi_col4 = st.columns(4)
    with kpi_col1:
        st.markdown(f"""
        <div style="background:#ffffff; border:1.5px solid #e2e8f0; border-radius:10px; padding:12px; box-shadow:0 2px 4px rgba(0,0,0,0.03);">
            <div style="font-size:0.75rem; font-weight:800; color:#64748b; text-transform:uppercase;">NIFTY Spot Price</div>
            <div style="font-size:1.5rem; font-weight:900; color:#0f172a;">{macd_data['spot']:,.2f}</div>
            <div style="font-size:0.75rem; color:#059669; font-weight:700;">Live Kite Feed (1H Closed)</div>
        </div>
        """, unsafe_allow_html=True)

    with kpi_col2:
        regime_color = "#16a34a" if macd_data["regime"] == "BULLISH" else "#dc2626"
        regime_badge = "🟢 BULLISH" if macd_data["regime"] == "BULLISH" else "🔴 BEARISH"
        st.markdown(f"""
        <div style="background:#ffffff; border:1.5px solid #e2e8f0; border-radius:10px; padding:12px; box-shadow:0 2px 4px rgba(0,0,0,0.03);">
            <div style="font-size:0.75rem; font-weight:800; color:#64748b; text-transform:uppercase;">1-Hour MACD Regime</div>
            <div style="font-size:1.35rem; font-weight:900; color:{regime_color};">{regime_badge}</div>
            <div style="font-size:0.75rem; color:#475569;">MACD: {macd_data['macd']:.1f} | Sig: {macd_data['signal']:.1f}</div>
        </div>
        """, unsafe_allow_html=True)

    with kpi_col3:
        if active_pos:
            _k_high, _k_low = _trigger_levels(active_pos)
            _k_reg = active_pos["regime"]
        else:
            _k_high, _k_low = macd_data["trigger_high"], macd_data["trigger_low"]
            _k_reg = macd_data["regime"]
        _sl_side = "Low" if _k_reg == "BULLISH" else "High"
        _sl_val = _k_low if _k_reg == "BULLISH" else _k_high
        st.markdown(f"""
        <div style="background:#ffffff; border:1.5px solid #e2e8f0; border-radius:10px; padding:12px; box-shadow:0 2px 4px rgba(0,0,0,0.03);">
            <div style="font-size:0.75rem; font-weight:800; color:#64748b; text-transform:uppercase;">Trigger Candle (1H High / Low)</div>
            <div style="font-size:1.15rem; font-weight:900; color:#0f172a;">H {_k_high:,.2f} / L {_k_low:,.2f}</div>
            <div style="font-size:0.75rem; color:#dc2626; font-weight:700;">SL: 1H Close beyond {_sl_side} {_sl_val:,.2f}</div>
        </div>
        """, unsafe_allow_html=True)

    with kpi_col4:
        state_label = "⚪ IDLE"
        state_color = "#64748b"
        if active_pos:
            if active_pos["state"] == "ACTIVE":
                state_label = f"🛡️ ACTIVE ({active_pos['regime']})"
                state_color = "#0284c7"
            elif active_pos["state"] in ("FLAT_TRIGGER_BREACH", "FLAT_ANCHOR_BREACH"):
                state_label = "🟡 FLAT (TRIGGER BREACHED)"
                state_color = "#d97706"
        st.markdown(f"""
        <div style="background:#ffffff; border:1.5px solid #e2e8f0; border-radius:10px; padding:12px; box-shadow:0 2px 4px rgba(0,0,0,0.03);">
            <div style="font-size:0.75rem; font-weight:800; color:#64748b; text-transform:uppercase;">Spread Engine State</div>
            <div style="font-size:1.25rem; font-weight:900; color:{state_color};">{state_label}</div>
            <div style="font-size:0.75rem; color:#475569;">Engine: <b>{'ON' if engine_active else 'OFF'}</b> | Lots: <b>{get_setting('lots', '1')}</b></div>
        </div>
        """, unsafe_allow_html=True)

    st.markdown("<br/>", unsafe_allow_html=True)

    _wait_from = get_setting("wait_for_flip_from_regime", "").strip().upper()
    if not active_pos and _wait_from:
        st.info(
            f"⏳ **Wait-for-Next-Flip Guard ARMED:** Skipping stale **{_wait_from}** trend (`{macd_data['crossover_time']}`). "
            f"Engine is **{'ON' if engine_active else 'OFF'} in CASH** and will auto-deploy on the first fresh MACD flip."
        )

    if active_pos:
        _ref_high, _ref_low = _trigger_levels(active_pos)
        _reg_now = active_pos["regime"]
    else:
        _ref_high, _ref_low = macd_data["trigger_high"], macd_data["trigger_low"]
        _reg_now = macd_data["regime"]
    _spot_now = macd_data["spot"]
    _adverse = (_reg_now == "BEARISH" and _spot_now > _ref_high) or (_reg_now == "BULLISH" and _spot_now < _ref_low)
    if _adverse:
        _side_txt = f"ABOVE trigger High {_ref_high:,.2f}" if _reg_now == "BEARISH" else f"BELOW trigger Low {_ref_low:,.2f}"
        st.warning(
            f"🛡️ **Trigger Armor Standby (CASH):** 1H MACD is **{_reg_now}** (`MACD {macd_data['macd']:.2f}` vs `Sig {macd_data['signal']:.2f}`, trigger `{macd_data['crossover_time']}`), "
            f"but 1H Close (`{_spot_now:,.2f}`) is **{_side_txt}**. Engine stays **CASH / FLAT** until recovery or flip."
        )

    st.markdown("### 🛡️ Active Position & Execution Monitor")
    _wait_from = get_setting("wait_for_flip_from_regime", "").strip().upper()
    if not active_pos and _wait_from:
        st.info(
            f"⏳ **Wait-for-Next-Flip Guard ARMED:** Skipping stale **{_wait_from}** trend (`{macd_data['crossover_time']}`). "
            f"Engine is **{'ON' if engine_active else 'OFF'} in CASH** and will auto-deploy on the first fresh MACD flip."
        )

    if active_pos:
        pos_id = active_pos["id"]
        pos_state = active_pos["state"]
        short_s = int(active_pos["short_strike"])
        hedge_s = int(active_pos["hedge_strike"])
        opt_t = active_pos["short_opt_type"]
        exp_s = active_pos["expiry"]
        qty = active_pos["quantity"]
        net_c = active_pos["net_credit"]
        _p_th, _p_tl = _trigger_levels(active_pos)

        short_ltp = float(kite_executor.get_ltp(active_pos.get("short_token", ""), active_pos.get("short_sym", "")) or active_pos.get("short_entry_price", 0.0))
        hedge_ltp = float(kite_executor.get_ltp(active_pos.get("hedge_token", ""), active_pos.get("hedge_sym", "")) or active_pos.get("hedge_entry_price", 0.0))
        curr_spread = max(0.0, short_ltp - hedge_ltp)
        unrealized_pnl = (net_c - curr_spread) * qty if pos_state == "ACTIVE" else 0.0
        pnl_color = "#16a34a" if unrealized_pnl >= 0 else "#dc2626"

        st.markdown(f"""
        <div style="background:#ffffff; border:2px solid #3b82f6; border-radius:12px; padding:16px; margin-bottom:16px; box-shadow:0 4px 10px rgba(0,0,0,0.05);">
            <div style="display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid #e2e8f0; padding-bottom:8px; margin-bottom:12px;">
                <div>
                    <span style="font-size:1.1rem; font-weight:900; color:#0f172a;">Position #{pos_id}: {active_pos['regime']} Far-Month Spread</span>
                    <span style="margin-left:12px; background:#eff6ff; color:#1d4ed8; padding:3px 8px; border-radius:6px; font-weight:700; font-size:0.78rem;">Expiry: {exp_s}</span>
                </div>
                <div style="font-size:1.2rem; font-weight:900; color:{pnl_color};">Unrealized P&L: ₹{unrealized_pnl:+,.2f}</div>
            </div>
            <div style="display:grid; grid-template-columns: repeat(4, 1fr); gap:12px;">
                <div style="background:#f8fafc; padding:8px 12px; border-radius:8px;">
                    <div style="font-size:0.72rem; color:#64748b; font-weight:700;">SHORT LEG ({opt_t})</div>
                    <div style="font-size:1.0rem; font-weight:900; color:#0f172a;">{short_s} {opt_t}</div>
                    <div style="font-size:0.75rem; color:#475569;">Entry: ₹{active_pos['short_entry_price']:.2f} | LTP: ₹{short_ltp:.2f}</div>
                </div>
                <div style="background:#f8fafc; padding:8px 12px; border-radius:8px;">
                    <div style="font-size:0.72rem; color:#64748b; font-weight:700;">HEDGE HELMET (500-PT)</div>
                    <div style="font-size:1.0rem; font-weight:900; color:#0f172a;">{hedge_s} {opt_t}</div>
                    <div style="font-size:0.75rem; color:#475569;">Entry: ₹{active_pos['hedge_entry_price']:.2f} | LTP: ₹{hedge_ltp:.2f}</div>
                </div>
                <div style="background:#f8fafc; padding:8px 12px; border-radius:8px;">
                    <div style="font-size:0.72rem; color:#64748b; font-weight:700;">NET SPREAD CREDIT</div>
                    <div style="font-size:1.0rem; font-weight:900; color:#16a34a;">+₹{net_c:.2f} / share</div>
                    <div style="font-size:0.75rem; color:#475569;">Total: +₹{net_c * qty:,.2f} ({qty} Qty)</div>
                </div>
                <div style="background:#f8fafc; padding:8px 12px; border-radius:8px;">
                    <div style="font-size:0.72rem; color:#64748b; font-weight:700;">TRIGGER CANDLE (1H)</div>
                    <div style="font-size:1.0rem; font-weight:900; color:#0f172a;">H {_p_th:,.2f} / L {_p_tl:,.2f}</div>
                    <div style="font-size:0.75rem; color:#64748b;">{active_pos.get('trigger_time') or active_pos.get('anchor_line')} | SL {'Active' if pos_state == 'ACTIVE' else 'TRIGGERED (FLAT)'}</div>
                </div>
            </div>
        </div>
        """, unsafe_allow_html=True)

        col_act1, _ = st.columns([1, 4])
        with col_act1:
            if st.button("🚪 Square Off Spread Cleanly", key=f"btn_close_macd_{pos_id}", use_container_width=True):
                close_res = close_macd_spread(active_pos, "Manual Operator Square-Off", set_state="CLOSED")
                if close_res.get("success"):
                    st.success(close_res["message"])
                    st.rerun()
                else:
                    st.error(close_res["message"])
    else:
        st.info("✨ **No Active Far-Month Spread.** Preview candidate strikes below or turn Engine ON to trade hourly pulses.")

    st.markdown("<br/>", unsafe_allow_html=True)

    with st.expander(f"🔍 Candidate Strike Preview ({EXPIRY_MODE_LABELS.get(expiry_mode, expiry_mode)} | V9.5 500-Multiple Grid, |Delta| >= 0.35, T+2 + Day>=15 Roll)", expanded=True):
        mode_keys = list(EXPIRY_MODE_LABELS.keys())
        sel_mode = st.radio(
            "Base Expiry Month (auto day>=15 one-month roll applied on fresh entries; T+0 excluded)",
            options=mode_keys,
            index=mode_keys.index(expiry_mode),
            format_func=lambda k: EXPIRY_MODE_LABELS[k],
            horizontal=True,
            key="macd_preview_expiry_mode",
        )
        if sel_mode != expiry_mode:
            set_setting("expiry_month_mode", sel_mode)
            expiry_mode = sel_mode

        cand = inspect_far_month_candidates(macd_data["spot"], macd_data["regime"], month_mode=expiry_mode)
        c_col1, c_col2, c_col3, c_col4 = st.columns(4)
        c_col1.metric(f"Expiry ({expiry_mode})", cand["expiry"], f"{cand['dte']} DTE")
        c_col2.metric(f"Short Strike ({cand['opt_type']})", f"{cand['short_strike']} {cand['opt_type']}", f"LTP: ₹{cand['short_ltp']:.2f} | |Δ| {cand.get('short_delta', 0.0):.3f}")
        c_col3.metric(f"Hedge Helmet ({cand['opt_type']})", f"{cand['hedge_strike']} {cand['opt_type']}", f"LTP: ₹{cand['hedge_ltp']:.2f}")
        c_col4.metric("Net Credit Yield", f"+₹{cand['net_credit']:.2f}/sh", f"Max Risk: ₹{cand['max_risk']:.2f}")

        if cand.get("expiry_fallback"):
            st.warning(
                f"🔄 Option B Liquid-Chain Fallback: requested {cand.get('expiry_requested')} lacks a valid x500 ±500 pair; "
                f"using nearest valid listed expiry **{cand.get('expiry')}**."
            )
        if not cand.get("delta_ok", True):
            st.error(f"⛔ No 500-multiple strike meets |delta| >= {cand.get('delta_floor', 0.35)} on {cand.get('expiry', '')}.")
        elif cand["short_strike"] % 500 != 0 or cand["hedge_strike"] % 500 != 0:
            st.error("⛔ Non-500-multiple strike selected — deploy blocked.")
        elif not cand.get("tokens_ok", True):
            st.error(f"⛔ Both legs not listed on {cand.get('expiry', '')} — deploy blocked (fail-closed).")

        d_col1, d_col2 = st.columns([1.5, 3])
        with d_col1:
            if st.button(
                f"🚀 Deploy {cand['regime']} Spread Now (Live NRML)",
                key="btn_manual_deploy_macd",
                type="primary",
                use_container_width=True,
                disabled=(
                    (not cand.get("delta_ok", True))
                    or (not cand.get("tokens_ok", True))
                    or (cand["short_strike"] % 500 != 0)
                    or (cand["hedge_strike"] % 500 != 0)
                ),
            ):
                dep_res = deploy_macd_spread(
                    cand["regime"],
                    macd_data["trigger_close"],
                    month_mode=expiry_mode,
                    trigger_high=macd_data["trigger_high"],
                    trigger_low=macd_data["trigger_low"],
                    trigger_time=macd_data["crossover_time"],
                )
                if dep_res.get("success"):
                    st.success(dep_res["message"])
                    st.rerun()
                else:
                    st.error(dep_res["message"])
        with d_col2:
            st.caption("⚠️ **Zero Naked Guarantee**: Executes **Buy Hedge FIRST -> Sell Short SECOND** (`NRML`). Stop is 1H **close-only** beyond trigger High/Low.")

    st.markdown("<br/>", unsafe_allow_html=True)
    col_hist, col_set = st.columns([2.5, 1.5])
    with col_hist:
        st.markdown("### ⏰ 1-Hour Pulse Audit History (10:15, 11:15, 12:15, 13:15, 14:15, 15:15 IST)")
        pulses = get_recent_pulses(10)
        if pulses:
            pdf = pd.DataFrame(pulses)
            for _c in ("trigger_high", "trigger_low"):
                if _c not in pdf.columns:
                    pdf[_c] = None
            pdf = pdf[["pulse_time", "spot_price", "macd_val", "signal_val", "regime", "state", "trigger_high", "trigger_low", "action_taken", "remarks"]]
            st.dataframe(pdf, use_container_width=True, hide_index=True)
        else:
            st.info("No pulse logs yet.")
        if st.button("🔄 Trigger Pulse Audit Now (Force Pulse)", key="btn_force_macd_pulse"):
            p_res = evaluate_macd_far_pulse(force_pulse=True)
            st.info(f"Pulse Execution: {p_res['action']} -> {p_res['message']}")
            st.rerun()

    with col_set:
        st.markdown("### ⚙️ Engine Parameters")
        with st.form("form_macd_settings"):
            new_active = st.selectbox("Engine State", ["ON", "OFF"], index=0 if engine_active else 1)
            mode_keys = list(EXPIRY_MODE_LABELS.keys())
            new_exp_mode = st.selectbox(
                "Base Expiry Month (T+2 recommended; auto day>=15 roll; T+0 avoided)",
                options=mode_keys,
                index=mode_keys.index(expiry_mode),
                format_func=lambda k: EXPIRY_MODE_LABELS[k],
            )
            new_lots = st.number_input("Lots (65 Qty/Lot — Start at 1 Lot)", min_value=1, max_value=20, value=int(get_setting("lots", "1") or 1))
            new_fast = st.number_input("MACD Fast EMA", min_value=3, max_value=20, value=fast)
            new_slow = st.number_input("MACD Slow EMA", min_value=10, max_value=50, value=slow)
            new_sig = st.number_input("Signal EMA", min_value=3, max_value=20, value=sig)
            if st.form_submit_button("💾 Save Settings", use_container_width=True):
                set_setting("macd_far_active", new_active)
                set_setting("expiry_month_mode", new_exp_mode)
                set_setting("lots", str(new_lots))
                set_setting("fast_period", str(new_fast))
                set_setting("slow_period", str(new_slow))
                set_setting("signal_period", str(new_sig))
                st.success("Settings saved!")
                st.rerun()
