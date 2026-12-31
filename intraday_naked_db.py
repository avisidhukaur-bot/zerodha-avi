"""
intraday_naked_db.py — Isolated SQLite Database for Zerodha Intraday 09:30 Anchor Option Selling
==============================================================================================
Stores settings, daily session state (auto/manual switch, 09:30 locked strikes/anchors,
single-side 1x lock, cooldowns, static hedge state), 5-min pulse logs, and trade history in
`zerodha_intraday_naked.db`. 100% isolated from `zerodha_trader.db`, `mcx_ttft.db`,
`stock_options_ttft.db`, and `zerodha_buying.db`.
"""

import os
import sys
import sqlite3
import datetime
import pytz
from typing import Dict, List, Tuple, Any

IST = pytz.timezone("Asia/Kolkata")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def get_db_path() -> str:
    if os.environ.get("TESTING") == "1" or "pytest" in sys.modules:
        return os.path.join(BASE_DIR, "test_zerodha_intraday_naked_isolated.db")
    return os.path.join(BASE_DIR, "zerodha_intraday_naked.db")


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path(), timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    return conn


DEFAULT_SETTINGS: Dict[str, str] = {
    "lots": "1",
    "lot_size": "65",
    "profit_target_pct": "15.0",
    "target_basis": "SINGLE_LEG",      # SINGLE_LEG (15% on actual sell entry price) or NET_DAY
    "emergency_sl_pct": "30.0",        # 30s/5m catastrophe SL; 0 disables
    "use_static_hedge": "ON",          # ON (500 pt same-expiry weekly margin hedge) or OFF
    "hedge_dist": "500",               # V9.5: 500 pts (HDFC V9.4 parity; Buying Desk Port 9008 safe)
    "band_min": "130.0",
    "band_max": "270.0",
    "target_premium": "200.0",         # Near Rs 200 (ITM / ATM / OTM any allowed)
    "expiry_mode": "NEXT_WEEK_WEEKLY", # V9.5: Next-Week Weekly (2nd upcoming expiry)
    "entry_anchor_mode": "ON",         # V9.5: Actual trade entry price becomes active Exit/SL Anchor
    "first_sell_anchor_mode": "ON",    # V9.6: First-sell fill locks whole-day Anchor for BOTH Exit & Re-entry
    "allow_itm_otm_near_200": "ON",    # V9.5: Allow ITM/ATM/OTM x00 strikes near Rs 200
    "midday_anchor_time": "11:30",     # Auto Mid-Day Snapshot capture time IST (or OFF for manual-only)
    "fallback_floor": "0.0",           # V9.6: Pure Near Rs 200 with zero floor
    "product_mode": "MIS",             # MIS (broker-guaranteed intraday) or NRML
    "entry_buffer": "2.0",             # V9.7: Rs 2.0 entry buffer below Anchor
    "exit_buffer": "2.0",              # V9.7: Rs 2.0 exit buffer above Anchor
    "max_trades_per_side": "3",        # V9.7: Max 3 entries per side per day (CE max 3, PE max 3)
    "strict_5m_silent_mode": "ON",     # ON: 100% silent between 5-min bars
    "anchor_candle_mode": "EXACT_0930_OPEN",  # EXACT_0930_OPEN or BAR_0930_5M_CLOSE
    "hedge_close_mode": "CLOSE_WITH_SPREAD",  # CLOSE_WITH_SPREAD or HOLD_STATIC_ALL_DAY
    "single_side_only": "ON",          # ON: strictly 1 wing open at a time (1x fund cap)
    "auto_daily_mode": "OFF",          # OFF: manual daily arm; ON: auto-arms every morning
    "late_start_cutoff": "14:50",      # V9.5: Late start works anytime (09:31, 10:00, 12:00...)
    "max_entry_decay_pct": "0.0",      # V9.2 Optional Anti-Chase Guard (0=OFF; e.g. 18.0 skips >=18% decayed option)
}

DEFAULT_SESSION: Dict[str, str] = {
    "trade_date": "",
    "last_reset_date": "",
    "daily_armed": "OFF",
    "armed_at": "",
    "day_locked": "NO",
    "lock_reason": "",
    "target_expiry": "",
    "ce_strike": "0",
    "ce_token": "",
    "ce_sym": "",
    "ce_anchor_0930": "0.0",
    "ce_first_sell_anchor": "0.0",
    "ce_state": "FLAT",
    "ce_entry_price": "0.0",
    "ce_qty": "0",
    "ce_hedge_strike": "0",
    "ce_hedge_token": "",
    "ce_hedge_sym": "",
    "ce_hedge_open": "NO",
    "ce_hedge_entry_price": "0.0",
    "ce_hedge_qty": "0",
    "ce_product": "",
    "ce_cooldown_slot": "",
    "ce_trades_today": "0",
    "pe_strike": "0",
    "pe_token": "",
    "pe_sym": "",
    "pe_anchor_0930": "0.0",
    "pe_first_sell_anchor": "0.0",
    "pe_state": "FLAT",
    "pe_entry_price": "0.0",
    "pe_qty": "0",
    "pe_hedge_strike": "0",
    "pe_hedge_token": "",
    "pe_hedge_sym": "",
    "pe_hedge_open": "NO",
    "pe_hedge_entry_price": "0.0",
    "pe_hedge_qty": "0",
    "pe_product": "",
    "pe_cooldown_slot": "",
    "pe_trades_today": "0",
    "realized_pnl_today": "0.0",
    "last_eval_slot": "",
    "anchor_locked_at": "",
    "anchor_source": "",
    "anchor_status": "PENDING",
    "active_anchor_mode": "MORNING_0930",  # MORNING_0930 (default) or MIDDAY_ANCHOR
    "m0930_ce_strike": "0",
    "m0930_ce_token": "",
    "m0930_ce_sym": "",
    "m0930_ce_anchor": "0.0",
    "m0930_ce_hedge_strike": "0",
    "m0930_ce_hedge_token": "",
    "m0930_ce_hedge_sym": "",
    "m0930_pe_strike": "0",
    "m0930_pe_token": "",
    "m0930_pe_sym": "",
    "m0930_pe_anchor": "0.0",
    "m0930_pe_hedge_strike": "0",
    "m0930_pe_hedge_token": "",
    "m0930_pe_hedge_sym": "",
    "m0930_locked_at": "",
    "m0930_source": "",
    "midday_ce_strike": "0",
    "midday_ce_token": "",
    "midday_ce_sym": "",
    "midday_ce_anchor": "0.0",
    "midday_ce_hedge_strike": "0",
    "midday_ce_hedge_token": "",
    "midday_ce_hedge_sym": "",
    "midday_pe_strike": "0",
    "midday_pe_token": "",
    "midday_pe_sym": "",
    "midday_pe_anchor": "0.0",
    "midday_pe_hedge_strike": "0",
    "midday_pe_hedge_token": "",
    "midday_pe_hedge_sym": "",
    "midday_locked_at": "",
    "midday_source": "",
    "snapshot_0930_date": "",
    "blacklist_summary": "",
    "live_feed_source": "",
    "last_action": "Initialized (Disarmed — Manual Daily Arm or Enable Auto Daily)",
}


def init_db() -> None:
    conn = _conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS intraday_settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_session_state (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS intraday_trades (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp     TEXT NOT NULL,
            trade_date    TEXT NOT NULL,
            time_ist      TEXT NOT NULL,
            wing          TEXT NOT NULL,
            symbol        TEXT NOT NULL,
            token         TEXT NOT NULL,
            strike        INTEGER NOT NULL,
            option_type   TEXT NOT NULL,
            expiry_date   TEXT NOT NULL,
            action        TEXT NOT NULL,
            price         REAL NOT NULL,
            qty           INTEGER NOT NULL,
            order_id      TEXT,
            realized_pnl  REAL DEFAULT 0.0,
            reason        TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pulse_logs (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp      TEXT NOT NULL,
            trade_date     TEXT NOT NULL,
            slot_hm        TEXT NOT NULL,
            spot_ltp       REAL DEFAULT 0.0,
            ce_ltp         REAL DEFAULT 0.0,
            pe_ltp         REAL DEFAULT 0.0,
            net_day_pnl    REAL DEFAULT 0.0,
            action_summary TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS morning_0930_snapshots (
            trade_date   TEXT NOT NULL,
            strike       INTEGER NOT NULL,
            option_type  TEXT NOT NULL,
            expiry_date  TEXT NOT NULL,
            token        TEXT NOT NULL,
            price_0930   REAL NOT NULL,
            spot_at_0930 REAL DEFAULT 0.0,
            captured_at  TEXT NOT NULL,
            PRIMARY KEY (trade_date, strike, option_type, expiry_date)
        )
    """)
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO intraday_settings (key, value) VALUES (?, ?)", (k, str(v)))
    # One-time migration from legacy 80-100 band to v8.9.1 >=150 nearest band
    mig_row = conn.execute("SELECT value FROM intraday_settings WHERE key = 'band_150_migrated'").fetchone()
    if not mig_row:
        bmin_r = conn.execute("SELECT value FROM intraday_settings WHERE key = 'band_min'").fetchone()
        bmax_r = conn.execute("SELECT value FROM intraday_settings WHERE key = 'band_max'").fetchone()
        if bmin_r and bmin_r["value"] == "80.0" and bmax_r and bmax_r["value"] == "100.0":
            conn.execute("UPDATE intraday_settings SET value = '150.0' WHERE key = 'band_min'")
            conn.execute("UPDATE intraday_settings SET value = '260.0' WHERE key = 'band_max'")
            conn.execute("UPDATE intraday_settings SET value = '80.0' WHERE key = 'fallback_floor'")
        conn.execute("INSERT OR IGNORE INTO intraday_settings (key, value) VALUES ('band_150_migrated', '1')")
    # One-time migration to v8.9.2 Near-Rs 200 variable target + Rs 5.0 anti-whipsaw buffer
    mig2_row = conn.execute("SELECT value FROM intraday_settings WHERE key = 'v8_9_2_migrated'").fetchone()
    if not mig2_row:
        conn.execute(
            "INSERT INTO intraday_settings (key, value) VALUES ('target_premium', '200.0') ON CONFLICT(key) DO UPDATE SET value='200.0'"
        )
        conn.execute(
            "INSERT INTO intraday_settings (key, value) VALUES ('entry_buffer', '5.0') ON CONFLICT(key) DO UPDATE SET value='5.0'"
        )
        conn.execute(
            "INSERT INTO intraday_settings (key, value) VALUES ('exit_buffer', '5.0') ON CONFLICT(key) DO UPDATE SET value='5.0'"
        )
        conn.execute("INSERT OR IGNORE INTO intraday_settings (key, value) VALUES ('v8_9_2_migrated', '1')")
    # One-time migration to v9.0 Zero Anchor Buffer (pure 5-min crossover)
    mig3_row = conn.execute("SELECT value FROM intraday_settings WHERE key = 'v9_0_zero_buffer_migrated'").fetchone()
    if not mig3_row:
        conn.execute("INSERT INTO intraday_settings (key, value) VALUES ('entry_buffer', '0.0') ON CONFLICT(key) DO UPDATE SET value='0.0'")
        conn.execute("INSERT INTO intraday_settings (key, value) VALUES ('exit_buffer', '0.0') ON CONFLICT(key) DO UPDATE SET value='0.0'")
        conn.execute("INSERT OR IGNORE INTO intraday_settings (key, value) VALUES ('v9_0_zero_buffer_migrated', '1')")
    # One-time migration to v9.1 SINGLE_LEG 25% profit target (HDFC parity)
    mig4_row = conn.execute("SELECT value FROM intraday_settings WHERE key = 'v9_1_single_leg_migrated'").fetchone()
    if not mig4_row:
        conn.execute("INSERT INTO intraday_settings (key, value) VALUES ('target_basis', 'SINGLE_LEG') ON CONFLICT(key) DO UPDATE SET value='SINGLE_LEG'")
        conn.execute("INSERT OR IGNORE INTO intraday_settings (key, value) VALUES ('v9_1_single_leg_migrated', '1')")
    # One-time migration to v9.6 FIRST_SELL_DAY_ANCHOR + Pure Near Rs 200 (fallback_floor=0.0)
    mig5_row = conn.execute("SELECT value FROM intraday_settings WHERE key = 'v9_6_first_sell_anchor_migrated'").fetchone()
    if not mig5_row:
        conn.execute("INSERT INTO intraday_settings (key, value) VALUES ('first_sell_anchor_mode', 'ON') ON CONFLICT(key) DO UPDATE SET value='ON'")
        conn.execute("INSERT INTO intraday_settings (key, value) VALUES ('fallback_floor', '0.0') ON CONFLICT(key) DO UPDATE SET value='0.0'")
        conn.execute("INSERT OR IGNORE INTO intraday_settings (key, value) VALUES ('v9_6_first_sell_anchor_migrated', '1')")
    # One-time migration to v9.7 Per-Side Max 3 Trades Cap + Rs 2.0 Buffer
    mig6_row = conn.execute("SELECT value FROM intraday_settings WHERE key = 'v9_7_cap3_buf2_migrated'").fetchone()
    if not mig6_row:
        conn.execute("INSERT INTO intraday_settings (key, value) VALUES ('max_trades_per_side', '3') ON CONFLICT(key) DO UPDATE SET value='3'")
        conn.execute("INSERT INTO intraday_settings (key, value) VALUES ('entry_buffer', '2.0') ON CONFLICT(key) DO UPDATE SET value='2.0'")
        conn.execute("INSERT INTO intraday_settings (key, value) VALUES ('exit_buffer', '2.0') ON CONFLICT(key) DO UPDATE SET value='2.0'")
        conn.execute("INSERT OR IGNORE INTO intraday_settings (key, value) VALUES ('v9_7_cap3_buf2_migrated', '1')")
    for k, v in DEFAULT_SESSION.items():
        conn.execute("INSERT OR IGNORE INTO daily_session_state (key, value) VALUES (?, ?)", (k, str(v)))
    conn.commit()
    conn.close()


def get_setting(key: str, default: str = "") -> str:
    init_db()
    conn = _conn()
    row = conn.execute("SELECT value FROM intraday_settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    init_db()
    conn = _conn()
    conn.execute(
        "INSERT INTO intraday_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    conn.commit()
    conn.close()


def get_all_settings() -> Dict[str, str]:
    init_db()
    conn = _conn()
    rows = conn.execute("SELECT key, value FROM intraday_settings").fetchall()
    conn.close()
    return {r["key"]: r["value"] for r in rows}


def get_state(key: str, default: str = "") -> str:
    init_db()
    conn = _conn()
    row = conn.execute("SELECT value FROM daily_session_state WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_state(key: str, value: str) -> None:
    init_db()
    conn = _conn()
    conn.execute(
        "INSERT INTO daily_session_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    conn.commit()
    conn.close()


def set_many_state(updates: Dict[str, Any]) -> None:
    init_db()
    conn = _conn()
    for k, v in updates.items():
        conn.execute(
            "INSERT INTO daily_session_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (k, str(v)),
        )
    conn.commit()
    conn.close()


def get_all_state() -> Dict[str, str]:
    init_db()
    conn = _conn()
    rows = conn.execute("SELECT key, value FROM daily_session_state").fetchall()
    conn.close()
    return {r["key"]: r["value"] for r in rows}


def claim_atomic_transition(key: str, expected_val: str, new_val: str) -> bool:
    """SQLite BEGIN IMMEDIATE compare-and-swap lock preventing duplicate order bursts."""
    init_db()
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM daily_session_state WHERE key = ?", (key,)).fetchone()
        cur = row["value"] if row else ""
        if cur != expected_val:
            conn.rollback()
            return False
        conn.execute(
            "INSERT INTO daily_session_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(new_val)),
        )
        conn.commit()
        return True
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        conn.close()


def claim_single_side_entry(prefix: str, require_single_side: bool = True) -> bool:
    """
    Atomic SQLite BEGIN IMMEDIATE guard for wing entry.
    When require_single_side=True, enforces BOTH that this wing is FLAT AND that the
    opposing wing's short & hedge are completely FLAT/NO before transitioning to EXECUTING.
    """
    pfx = str(prefix or "").lower().strip()
    if pfx not in ("ce", "pe"):
        return False
    other = "pe" if pfx == "ce" else "ce"
    init_db()
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT key, value FROM daily_session_state WHERE key IN (?, ?, ?, ?, ?)",
            (f"{pfx}_state", f"{other}_state", f"{other}_hedge_open", "day_locked", "daily_armed"),
        ).fetchall()
        smap = {r["key"]: r["value"] for r in rows}
        if smap.get("day_locked", "NO") == "YES" or smap.get("daily_armed", "OFF") != "ON":
            conn.rollback()
            return False
        if smap.get(f"{pfx}_state", "FLAT") != "FLAT":
            conn.rollback()
            return False
        if require_single_side and (
            smap.get(f"{other}_state", "FLAT") != "FLAT"
            or smap.get(f"{other}_hedge_open", "NO") != "NO"
        ):
            conn.rollback()
            return False
        conn.execute(
            "INSERT INTO daily_session_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"{pfx}_state", "EXECUTING"),
        )
        conn.commit()
        return True
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        conn.close()


def ensure_daily_reset(trade_date_str: str) -> bool:
    """
    Resets daily session state on a new calendar date.
    - auto_daily_mode == 'OFF' (Manual): sets daily_armed='OFF'.
    - auto_daily_mode == 'ON'  (Auto Daily Algo): sets daily_armed='ON' automatically.
    """
    init_db()
    last_reset = get_state("last_reset_date", "")
    if last_reset == trade_date_str:
        return False

    auto_mode = get_setting("auto_daily_mode", "OFF").upper() == "ON"
    reset_payload = dict(DEFAULT_SESSION)
    reset_payload["trade_date"] = trade_date_str
    reset_payload["last_reset_date"] = trade_date_str
    if auto_mode:
        reset_payload["daily_armed"] = "ON"
        reset_payload["armed_at"] = "AUTO_DAILY (09:30)"
        reset_payload["last_action"] = f"Daily Reset ({trade_date_str}) — AUTO DAILY ALGO ARMED"
    else:
        reset_payload["daily_armed"] = "OFF"
        reset_payload["last_action"] = f"Daily Reset ({trade_date_str}) — Awaiting Manual Arm"
    set_many_state(reset_payload)
    return True


def log_trade(
    wing: str,
    symbol: str,
    token: str,
    strike: int,
    option_type: str,
    expiry_date: str,
    action: str,
    price: float,
    qty: int,
    order_id: str = "",
    realized_pnl: float = 0.0,
    reason: str = "",
    now_dt: datetime.datetime = None,
) -> None:
    init_db()
    now = now_dt or datetime.datetime.now(IST)
    conn = _conn()
    conn.execute(
        """
        INSERT INTO intraday_trades
            (timestamp, trade_date, time_ist, wing, symbol, token, strike, option_type, expiry_date, action, price, qty, order_id, realized_pnl, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            now.strftime("%Y-%m-%d %H:%M:%S IST"),
            now.strftime("%Y-%m-%d"),
            now.strftime("%H:%M:%S"),
            wing,
            symbol,
            str(token),
            int(strike),
            option_type.upper(),
            expiry_date,
            action,
            round(float(price), 2),
            int(qty),
            str(order_id or ""),
            round(float(realized_pnl), 2),
            reason,
        ),
    )
    conn.commit()
    conn.close()


def log_pulse(
    slot_hm: str,
    spot_ltp: float,
    ce_ltp: float,
    pe_ltp: float,
    net_day_pnl: float,
    action_summary: str,
    now_dt: datetime.datetime = None,
) -> None:
    init_db()
    now = now_dt or datetime.datetime.now(IST)
    conn = _conn()
    conn.execute(
        """
        INSERT INTO pulse_logs (timestamp, trade_date, slot_hm, spot_ltp, ce_ltp, pe_ltp, net_day_pnl, action_summary)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            now.strftime("%Y-%m-%d %H:%M:%S IST"),
            now.strftime("%Y-%m-%d"),
            slot_hm,
            round(float(spot_ltp), 2),
            round(float(ce_ltp), 2),
            round(float(pe_ltp), 2),
            round(float(net_day_pnl), 2),
            action_summary,
        ),
    )
    conn.commit()
    conn.close()


def get_recent_trades(limit: int = 30, trade_date: str = "") -> List[Dict[str, Any]]:
    init_db()
    conn = _conn()
    if trade_date:
        rows = conn.execute(
            "SELECT * FROM intraday_trades WHERE trade_date = ? ORDER BY id DESC LIMIT ?",
            (trade_date, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM intraday_trades ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_recent_pulses(limit: int = 30, trade_date: str = "") -> List[Dict[str, Any]]:
    init_db()
    conn = _conn()
    if trade_date:
        rows = conn.execute(
            "SELECT * FROM pulse_logs WHERE trade_date = ? ORDER BY id DESC LIMIT ?",
            (trade_date, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM pulse_logs ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def save_morning_0930_snapshots(
    trade_date: str,
    rows: List[Dict[str, Any]],
    spot_at_0930: float,
    captured_at: str,
) -> int:
    init_db()
    conn = _conn()
    saved = 0
    for r in rows:
        price = float(r.get("price_0930") or 0.0)
        stk = int(float(r.get("strike") or 0))
        opt = str(r.get("option_type") or "").upper()
        exp = str(r.get("expiry_date") or "").strip()
        tok = str(r.get("token") or "").strip()
        if stk > 0 and opt in ("CE", "PE") and exp and price > 0:
            conn.execute(
                """
                INSERT INTO morning_0930_snapshots
                    (trade_date, strike, option_type, expiry_date, token, price_0930, spot_at_0930, captured_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, strike, option_type, expiry_date) DO UPDATE SET
                    token=excluded.token, price_0930=excluded.price_0930,
                    spot_at_0930=excluded.spot_at_0930, captured_at=excluded.captured_at
                """,
                (trade_date, stk, opt, exp, tok, round(price, 2), round(float(spot_at_0930), 2), captured_at),
            )
            saved += 1
    conn.commit()
    conn.close()
    return saved


def get_morning_0930_snapshots(trade_date: str, expiry_date: str = "") -> Dict[Tuple[int, str, str], Dict[str, Any]]:
    init_db()
    conn = _conn()
    if expiry_date:
        rows = conn.execute(
            "SELECT * FROM morning_0930_snapshots WHERE trade_date = ? AND expiry_date = ?",
            (trade_date, expiry_date),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM morning_0930_snapshots WHERE trade_date = ?",
            (trade_date,),
        ).fetchall()
    conn.close()
    return {
        (int(r["strike"]), str(r["option_type"]).upper(), str(r["expiry_date"])): dict(r)
        for r in rows
    }


def get_morning_0930_price(trade_date: str, strike: int, option_type: str, expiry_date: str) -> float:
    init_db()
    conn = _conn()
    row = conn.execute(
        """
        SELECT price_0930 FROM morning_0930_snapshots
        WHERE trade_date = ? AND strike = ? AND option_type = ? AND expiry_date = ?
        """,
        (trade_date, int(strike), option_type.upper(), expiry_date),
    ).fetchone()
    conn.close()
    return float(row["price_0930"]) if row else 0.0


def clear_locked_anchors(reason: str = "Cleared off-hours / stale lock") -> None:
    set_many_state({
        "ce_strike": "0", "ce_token": "", "ce_sym": "", "ce_anchor_0930": "0.0", "ce_first_sell_anchor": "0.0",
        "ce_hedge_strike": "0", "ce_hedge_token": "", "ce_hedge_sym": "",
        "pe_strike": "0", "pe_token": "", "pe_sym": "", "pe_anchor_0930": "0.0", "pe_first_sell_anchor": "0.0",
        "pe_hedge_strike": "0", "pe_hedge_token": "", "pe_hedge_sym": "",
        "anchor_locked_at": "",
        "anchor_source": "",
        "anchor_status": "PENDING",
        "active_anchor_mode": "MORNING_0930",
        "m0930_ce_strike": "0", "m0930_ce_token": "", "m0930_ce_sym": "", "m0930_ce_anchor": "0.0",
        "m0930_ce_hedge_strike": "0", "m0930_ce_hedge_token": "", "m0930_ce_hedge_sym": "",
        "m0930_pe_strike": "0", "m0930_pe_token": "", "m0930_pe_sym": "", "m0930_pe_anchor": "0.0",
        "m0930_pe_hedge_strike": "0", "m0930_pe_hedge_token": "", "m0930_pe_hedge_sym": "",
        "m0930_locked_at": "", "m0930_source": "",
        "midday_ce_strike": "0", "midday_ce_token": "", "midday_ce_sym": "", "midday_ce_anchor": "0.0",
        "midday_ce_hedge_strike": "0", "midday_ce_hedge_token": "", "midday_ce_hedge_sym": "",
        "midday_pe_strike": "0", "midday_pe_token": "", "midday_pe_sym": "", "midday_pe_anchor": "0.0",
        "midday_pe_hedge_strike": "0", "midday_pe_hedge_token": "", "midday_pe_hedge_sym": "",
        "midday_locked_at": "", "midday_source": "",
        "last_action": reason,
    })


def get_locked_contracts(today_str: str = "") -> List[Tuple[int, str, str]]:
    """
    Returns [(strike, option_type, expiry_date), ...] actively locked or open today
    (both short strikes and static hedge strikes) for bidirectional collision avoidance.
    """
    state = get_all_state()
    if not today_str:
        today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
    if state.get("trade_date", "") != today_str:
        return []
    exp = str(state.get("target_expiry", "")).strip()
    if not exp:
        return []

    locked: List[Tuple[int, str, str]] = []
    for prefix, opt in (("ce", "CE"), ("pe", "PE")):
        stk = int(float(state.get(f"{prefix}_strike", "0") or 0))
        is_open = state.get(f"{prefix}_state") == "SHORT"
        is_armed = state.get("daily_armed") == "ON" and state.get("day_locked") != "YES"
        if stk > 0 and (is_open or is_armed):
            locked.append((stk, opt, exp))
        h_stk = int(float(state.get(f"{prefix}_hedge_strike", "0") or 0))
        h_open = state.get(f"{prefix}_hedge_open") == "YES"
        if h_stk > 0 and (h_open or (is_armed and get_setting("use_static_hedge", "OFF") == "ON")):
            locked.append((h_stk, opt, exp))
    return locked


def get_unhedged_open_short_map(today_str: str = "") -> Dict[str, int]:
    """
    Returns {token_or_symbol: open_short_qty} ONLY for unhedged active Intraday 09:30 short legs
    so Zerodha's Active Naked Short Sentinel exempts intentional unhedged intraday legs
    while preserving 100% naked protection on M1-M3, OS1-OS5, and W1.
    """
    state = get_all_state()
    if not today_str:
        today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
    if state.get("trade_date", "") != today_str:
        return {}

    res: Dict[str, int] = {}
    for prefix in ("ce", "pe"):
        if state.get(f"{prefix}_state") == "SHORT" and state.get(f"{prefix}_hedge_open") != "YES":
            tok = str(state.get(f"{prefix}_token", "") or "").strip()
            sym = str(state.get(f"{prefix}_sym", "") or "").strip().upper()
            qty = int(float(state.get(f"{prefix}_qty", "0") or 0))
            if qty > 0:
                if tok:
                    res[tok] = res.get(tok, 0) + qty
                if sym:
                    res[sym] = res.get(sym, 0) + qty
    return res


def _tier_requirements(target_lots: int) -> Tuple[float, int, float]:
    """
    Sister Progressive Lot-Scaling Ladder:
      Tier 1 (1 Lot) : ₹0 profit,      0 days,   ₹85,000 margin
      Tier 2 (2 Lots): +₹15,000 profit, 10 days, ₹2,20,000 margin
      Tier 3 (3 Lots): +₹35,000 profit, 20 days, ₹3,05,000 margin
      Tier 4 (4 Lots): +₹60,000 profit, 30 days, ₹3,90,000 margin
      Tier N (5+)    : +₹25,000 & +10 days per extra lot, N*₹85,000 + ₹50,000 margin
    """
    n = max(1, int(target_lots))
    if n == 1:
        return 0.0, 0, 85000.0
    if n == 2:
        return 15000.0, 10, 220000.0
    if n == 3:
        return 35000.0, 20, 305000.0
    if n == 4:
        return 60000.0, 30, 390000.0
    return 60000.0 + (n - 4) * 25000.0, 30 + (n - 4) * 10, n * 85000.0 + 50000.0


def get_progressive_lot_advisor(free_margin: float = 0.0) -> Dict[str, Any]:
    """
    Evaluates Sister's realized P&L, completed trading days, equity peak drawdown, and
    available margin from `intraday_trades` to recommend safe slow lot scaling (1 -> 2 -> 3 -> 4+).
    Never modifies `lots` silently; operator must click Step Up while FLAT.
    """
    init_db()
    current_lots = max(1, int(float(get_setting("lots", "1") or 1)))
    conn = _conn()
    rows = conn.execute(
        "SELECT trade_date, action, realized_pnl FROM intraday_trades ORDER BY id ASC"
    ).fetchall()
    conn.close()

    total_realized = 0.0
    peak_pnl = 0.0
    traded_dates = set()
    for r in rows:
        pnl = float(r["realized_pnl"] or 0.0)
        total_realized += pnl
        if total_realized > peak_pnl:
            peak_pnl = total_realized
        act = str(r["action"] or "").upper()
        if act in ("SELL", "BUY_COVER", "ANCHOR_EXIT", "EMERGENCY_SL_EXIT", "PROFIT_LOCK_EXIT", "EOD_EXIT", "MANUAL_EXIT", "HEDGE_SELL"):
            if r["trade_date"]:
                traded_dates.add(str(r["trade_date"]))

    total_realized = round(total_realized, 2)
    peak_pnl = round(peak_pnl, 2)
    drawdown = round(max(0.0, peak_pnl - total_realized), 2)
    traded_days = len(traded_dates)

    earned_max_lots = 1
    for cand in range(2, 51):
        req_p, req_d, req_m = _tier_requirements(cand)
        margin_ok = (free_margin <= 0.0) or (free_margin >= req_m)
        if total_realized >= req_p and traded_days >= req_d and margin_ok:
            earned_max_lots = cand
        else:
            break

    dd_limit = current_lots * 5000.0
    step_down_advised = (current_lots > 1) and (drawdown > dd_limit)
    advised_lots = max(1, current_lots - 1) if step_down_advised else min(current_lots, earned_max_lots)

    next_lot = current_lots + 1
    next_p, next_d, next_m = _tier_requirements(next_lot)
    profit_remaining = round(max(0.0, next_p - total_realized), 2)
    days_remaining = max(0, next_d - traded_days)
    margin_ok_next = (free_margin <= 0.0) or (free_margin >= next_m)
    can_step_up = (
        not step_down_advised
        and total_realized >= next_p
        and traded_days >= next_d
        and margin_ok_next
    )

    if step_down_advised:
        status_msg = f"Drawdown ₹{drawdown:,.0f} > ₹{dd_limit:,.0f} limit — step down to {advised_lots} Lot(s) advised."
    elif can_step_up:
        status_msg = f"Milestone reached! Ready to step up slowly from {current_lots} -> {next_lot} Lot(s)."
    else:
        status_msg = f"Stay at {current_lots} Lot(s) — need ₹{profit_remaining:,.0f} more profit & {days_remaining} more day(s) for {next_lot} Lots."

    return {
        "current_lots": current_lots,
        "earned_max_lots": earned_max_lots,
        "recommended_max_lots": earned_max_lots,
        "total_realized_pnl": total_realized,
        "peak_pnl": peak_pnl,
        "drawdown": drawdown,
        "traded_days": traded_days,
        "next_lot": next_lot,
        "next_profit_req": next_p,
        "next_days_req": next_d,
        "next_margin_req": next_m,
        "profit_remaining": profit_remaining,
        "days_remaining": days_remaining,
        "margin_ok_for_next": margin_ok_next,
        "can_step_up": can_step_up,
        "step_down_advised": step_down_advised,
        "advised_lots": advised_lots,
        "status_msg": status_msg,
    }
