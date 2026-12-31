"""
intraday_naked_engine.py — Zerodha Intraday 09:30 Anchor Option Selling Engine (Port 9007)
===========================================================================================
- Isolated DB: zerodha_intraday_naked.db (0% mixing with zerodha_trader.db or zerodha_buying.db)
- Auto Daily Algo vs Manual Switch (auto_daily_mode): OFF or auto-arms daily at 09:30 IST.
- 15th-of-Month Expiry Rule: day <= 15 -> Current Month (T+0); day > 15 -> Next Month (T+1).
- 100-Multiple Strikes <= ₹100 (₹80-₹100 ideal, < ₹80 fallback), 1 CE + 1 PE locked all day.
- Single-Side Exclusive (1x Fund Cap): strictly 1 wing active at a time; next-bar broker-FLAT switch.
- Strict 5-Min Loop (09:35-14:50): Sell < Anchor_0930 - ₹3, Cover > Anchor_0930 + ₹3.
- Same-Expiry Monthly Static Hedge (<= 1000 pts OTM) + CLOSE_WITH_SPREAD (Buying Port 9008 safe).
- Default MIS product mode + 14:55 IST Broker-Verified Retry-Until-FLAT Square-Off.
"""

from collections import defaultdict
import datetime
import html as _html
import os
import re
import sqlite3
from typing import Dict, Any, List, Optional, Set, Tuple
import pandas as pd
import pytz

import intraday_naked_db as idb
import db
import config as cfg
import utils
import telegram_bot as tg
from kite_executor import kite_executor

IST = pytz.timezone("Asia/Kolkata")

MARGIN_ERROR_KEYWORDS = (
    "short of funds",
    "insufficient funds",
    "insufficient margin",
    "margin shortfall",
    "margin deficit",
    "fund shortfall",
    "rms:margin",
    "not enough funds",
)


def _log(msg: str, level: str = "INFO") -> None:
    utils.log(f"[ZRD_INTRADAY_0930] {msg}", level)


def _norm_exp(exp_str: str) -> str:
    v = str(exp_str or "").strip()
    if not v:
        return ""
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%d %b %Y", "%d/%m/%Y", "%Y%m%d"):
        try:
            return datetime.datetime.strptime(v, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return v[:10]


def _norm_opt(val: str) -> str:
    v = str(val or "").upper().strip()
    if v in ("PE", "PUT") or v.endswith("PE") or "PUT" in v:
        return "PE"
    if v in ("CE", "CALL") or v.endswith("CE") or "CALL" in v:
        return "CE"
    return ""


def _is_margin_error(err_msg: str) -> bool:
    low = str(err_msg or "").lower()
    return any(kw in low for kw in MARGIN_ERROR_KEYWORDS)


def _floor_5m_slot(now_dt: datetime.datetime) -> str:
    minute = (now_dt.minute // 5) * 5
    return f"{now_dt.hour:02d}:{minute:02d}"


def _slot_dt_from_hm(now_dt: datetime.datetime, slot_hm: str) -> datetime.datetime:
    hh, mm = int(slot_hm[:2]), int(slot_hm[3:5])
    naive = datetime.datetime(now_dt.year, now_dt.month, now_dt.day, hh, mm, 0)
    return IST.localize(naive) if now_dt.tzinfo is not None else naive


def _fetch_closed_5m_bar_close(token: str, slot_dt: datetime.datetime) -> float:
    """Returns exact close of the just-completed 5-min bar [slot_dt-5m .. slot_dt) from Kite 1m candles."""
    kite_obj = getattr(kite_executor, "kite", None)
    hist_fn = getattr(kite_obj, "historical_data", None) if kite_obj else None
    if not token or not callable(hist_fn):
        return 0.0
    try:
        prev_dt = slot_dt - datetime.timedelta(minutes=5)
        bars = hist_fn(int(token), prev_dt, slot_dt, "minute") or []
        closed_closes: List[Tuple[datetime.datetime, float]] = []
        for b in bars:
            dt_b = b.get("date")
            if dt_b is None:
                continue
            if hasattr(dt_b, "tzinfo") and dt_b.tzinfo is None:
                dt_b = IST.localize(dt_b)
            elif hasattr(dt_b, "astimezone"):
                dt_b = dt_b.astimezone(IST)
            if prev_dt <= dt_b < slot_dt:
                c_val = float(b.get("close") or 0.0)
                if c_val > 0:
                    closed_closes.append((dt_b, c_val))
        if closed_closes:
            closed_closes.sort(key=lambda x: x[0])
            return round(closed_closes[-1][1], 2)
    except Exception as e:
        _log(f"Closed 5m bar fetch fallback note ({token}): {e}", "DEBUG")
    return 0.0


def _get_product_mode() -> str:
    mode = idb.get_setting("product_mode", "MIS").upper().strip()
    return mode if mode in ("MIS", "NRML") else "MIS"


def _get_wing_product(state: dict, prefix: str) -> str:
    raw = str(state.get(f"{prefix}_product") or "").strip().upper()
    if raw in ("MIS", "NRML"):
        return raw
    return _get_product_mode()


def _load_nifty_option_rows() -> List[Dict[str, Any]]:
    """Normalizes Kite instruments DataFrame (or mock list) into uniform dicts."""
    raw = kite_executor._load_security_master()
    if raw is None:
        return []
    if isinstance(raw, pd.DataFrame):
        if raw.empty:
            return []
        sub = raw[
            (raw["name"].astype(str).str.upper() == "NIFTY")
            & (raw["exchange"].astype(str).str.upper() == "NFO")
            & (raw["instrument_type"].astype(str).str.upper().isin(["CE", "PE"]))
        ]
        out: List[Dict[str, Any]] = []
        for _, r in sub.iterrows():
            out.append({
                "token": str(r.get("instrument_token", "")).strip(),
                "tradingsymbol": str(r.get("tradingsymbol", "")).strip().upper(),
                "expiry": _norm_exp(str(r.get("expiry", ""))),
                "strike": int(float(r.get("strike") or 0)),
                "option_type": str(r.get("instrument_type", "")).strip().upper(),
            })
        return out
    if isinstance(raw, list):
        out = []
        for r in raw:
            name = str(r.get("name") or r.get("symbol_name") or "NIFTY").upper()
            opt = str(r.get("instrument_type") or r.get("option_type") or "").upper()
            if name == "NIFTY" and opt in ("CE", "PE"):
                out.append({
                    "token": str(r.get("instrument_token") or r.get("token") or r.get("security_id") or "").strip(),
                    "tradingsymbol": str(r.get("tradingsymbol") or r.get("trading_symbol") or "").strip().upper(),
                    "expiry": _norm_exp(str(r.get("expiry") or r.get("expiry_date") or "")),
                    "strike": int(float(r.get("strike") or r.get("strike_price") or 0)),
                    "option_type": opt,
                })
        return out
    return []


# ─────────────────────────────────────────────────────────────────────────────
# 1. 15TH-OF-MONTH MONTHLY EXPIRY RESOLVER
# ─────────────────────────────────────────────────────────────────────────────

def get_target_monthly_expiry(today_date: Optional[datetime.date] = None) -> str:
    """
    V9.5 Expiry Selector:
      - NEXT_WEEK_WEEKLY (default): 2nd upcoming NIFTY expiry (Next-Week Weekly, HDFC V9.4 parity).
      - MONTHLY (legacy): <=15th current month, >15th next month.
    """
    if today_date is None:
        today_date = datetime.datetime.now(IST).date()
    today_str = today_date.strftime("%Y-%m-%d")
    today_ym = today_date.strftime("%Y-%m")

    rows = _load_nifty_option_rows()
    expiries = sorted({r["expiry"] for r in rows if r.get("expiry") and r["expiry"] >= today_str})
    if not expiries:
        return ""

    exp_mode = str(idb.get_setting("expiry_mode", "NEXT_WEEK_WEEKLY") or "NEXT_WEEK_WEEKLY").upper()
    if exp_mode == "NEXT_WEEK_WEEKLY":
        future_exps = [e for e in expiries if e > today_str]
        if len(future_exps) >= 2:
            return future_exps[1]
        if future_exps:
            return future_exps[0]
        return expiries[min(1, len(expiries) - 1)]

    month_groups: Dict[str, List[str]] = defaultdict(list)
    for exp in expiries:
        month_groups[exp[:7]].append(exp)

    monthly_list = sorted(exp_list[-1] for exp_list in month_groups.values() if exp_list)
    if not monthly_list:
        return ""

    if today_date.day <= 15:
        for exp in monthly_list:
            if exp[:7] == today_ym and exp >= today_str:
                return exp
        return monthly_list[0]

    future_months = [exp for exp in monthly_list if exp[:7] > today_ym]
    if future_months:
        return future_months[0]
    return monthly_list[-1]


# ─────────────────────────────────────────────────────────────────────────────
# 2. ZERO-COLLISION BLACKLIST SHIELD (BROKER + M1-M3 + OS + W1 + PORT 9008)
# ─────────────────────────────────────────────────────────────────────────────

def build_collision_blacklist(target_expiry: str = "") -> Tuple[Set[Tuple[int, str, str]], List[str]]:
    norm_target = _norm_exp(target_expiry)
    blacklist: Set[Tuple[int, str, str]] = set()
    notes: List[str] = []

    rows = _load_nifty_option_rows()
    by_tok: Dict[str, Dict[str, Any]] = {r["token"]: r for r in rows if r.get("token")}
    by_sym: Dict[str, Dict[str, Any]] = {r["tradingsymbol"]: r for r in rows if r.get("tradingsymbol")}

    def _add(stk_raw: Any, opt_raw: Any, exp_raw: Any, src: str) -> None:
        try:
            stk = int(float(stk_raw or 0))
        except Exception:
            stk = 0
        opt = _norm_opt(str(opt_raw or ""))
        exp = _norm_exp(str(exp_raw or ""))
        if stk > 0 and opt in ("CE", "PE") and exp:
            if not norm_target or exp == norm_target:
                key = (stk, opt, exp)
                if key not in blacklist:
                    blacklist.add(key)
                    notes.append(f"{stk}{opt}({src})")

    # 1. Live Zerodha Kite Broker Ground Truth
    try:
        if kite_executor.ensure_logged_in():
            for p in (kite_executor.get_net_positions() or []):
                qty = int(p.get("net_qty") or p.get("quantity") or 0)
                if qty == 0:
                    continue
                tok = str(p.get("token") or p.get("instrument_token") or "")
                sym = str(p.get("trading_symbol") or p.get("tradingsymbol") or "").upper()
                meta = by_tok.get(tok) or by_sym.get(sym)
                if meta:
                    _add(meta["strike"], meta["option_type"], meta["expiry"], "BROKER")
                elif sym.startswith("NIFTY"):
                    _add(p.get("strike_price"), p.get("option_type") or sym, p.get("expiry_date") or norm_target, "BROKER")
    except Exception as e:
        _log(f"Blacklist broker scan note: {e}", "DEBUG")

    # 2. M-Units & OS-Units in zerodha_trader.db (OPEN, PENDING, EXECUTING)
    try:
        for b in (db.get_all_blocks(status_filter="ACTIVE") or []):
            uname = (b.get("anchor_unit_name") or f"M{b.get('block_number', '')}").strip()
            b_exp = b.get("expiry_date", "")
            for s in (db.get_strikes_by_block(b["block_id"]) or []):
                if str(s.get("status", "")).upper() in ("OPEN", "PENDING", "EXECUTING"):
                    _add(s.get("strike_price"), s.get("option_type"), b_exp, uname)
    except Exception as e:
        _log(f"Blacklist blocks scan note: {e}", "DEBUG")

    # 3. Weekly ST (W1) OPEN positions in zerodha_trader.db
    try:
        db_path = getattr(cfg, "DB_PATH", os.path.join(cfg.BASE_DIR, "zerodha_trader.db"))
        if os.path.exists(db_path):
            conn = sqlite3.connect(db_path, timeout=5)
            conn.row_factory = sqlite3.Row
            exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='weekly_st_positions'").fetchone()
            if exists:
                for r in conn.execute("SELECT * FROM weekly_st_positions WHERE status='OPEN'").fetchall():
                    rd = dict(r)
                    exp_v = rd.get("expiry_date", "")
                    opt_v = rd.get("sell_option_type", "")
                    _add(rd.get("sell_strike"), opt_v, exp_v, "W1")
                    _add(rd.get("hedge_strike"), opt_v, exp_v, "W1_H")
            conn.close()
    except Exception as e:
        _log(f"Blacklist W1 scan note: {e}", "DEBUG")

    # 4. Option Buying Desk (Port 9008 — zerodha_buying.db)
    buying_paths = (
        "/root/BHARAT-SYSTEMS/ZERODHA-OPTION-BUYING/zerodha_buying.db",
        "/root/BHARAT-SYSTEMS/ZERODHA-BUYING/zerodha_buying.db",
        os.path.join(cfg.BASE_DIR, "OPTION_BUYING_PACKAGE", "zerodha_buying.db"),
    )
    for bp in buying_paths:
        if not os.path.exists(bp):
            continue
        try:
            conn = sqlite3.connect(bp, timeout=3)
            rows_b = []
            for tbl_name in ("system_state", "state"):
                if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (tbl_name,)).fetchone():
                    rows_b = conn.execute(f"SELECT key, value FROM {tbl_name}").fetchall()
                    break
            conn.close()
            b_state = {r[0]: r[1] for r in rows_b}
            b_exp = b_state.get("target_expiry") or b_state.get("forward_weekly_expiry") or b_state.get("monthly_expiry") or ""
            for pfx, opt in (("ce", "CE"), ("pe", "PE")):
                if b_state.get(f"{pfx}_trade_active") == "YES":
                    tok = str(b_state.get(f"{pfx}_active_token", "") or "")
                    sym = str(b_state.get(f"{pfx}_active_symbol", "") or "").upper()
                    meta = by_tok.get(tok) or by_sym.get(sym)
                    if meta:
                        _add(meta["strike"], opt, meta["expiry"], "BUYING_9008")
                    elif sym:
                        m = re.search(r"(\d{4,6})(CE|PE)$", sym)
                        if m:
                            _add(m.group(1), opt, b_exp, "BUYING_9008")
            break
        except Exception:
            continue

    # 5. MACD 1H Far-Month ACTIVE contracts
    try:
        import contract_guard as _cg_in
        _mc_in, _ = _cg_in.get_macd_open_contracts(cfg.DB_PATH)
        for _stk, _opt, _exp in _mc_in:
            _add(_stk, _opt, _exp, "MACD_1H_FAR")
    except Exception as e:
        _log(f"Blacklist MACD 1H scan note: {e}", "DEBUG")

    return blacklist, notes


# ─────────────────────────────────────────────────────────────────────────────
# 3. LIVE QUOTES, STRIKE LOCK & TRUE 09:30 ANCHOR
# ─────────────────────────────────────────────────────────────────────────────

def get_batch_kite_ltps(contracts: List[Tuple[str, str]]) -> Dict[str, float]:
    """
    Batch fetches live LTPs via kite.ltp() for [(token, tradingsymbol), ...].
    Returns {token: float_ltp}.
    """
    out: Dict[str, float] = {}
    valid = [(str(tok), str(sym).upper()) for tok, sym in contracts if tok and sym]
    if not valid:
        return out

    if kite_executor.ensure_logged_in() and getattr(kite_executor, "kite", None):
        for idx in range(0, len(valid), 200):
            chunk = valid[idx:idx + 200]
            try:
                resp = kite_executor.kite.ltp([f"NFO:{s}" for _, s in chunk]) or {}
                for tok, sym in chunk:
                    px = float((resp.get(f"NFO:{sym}") or {}).get("last_price") or 0.0)
                    if px > 0:
                        out[tok] = round(px, 2)
            except Exception as e:
                _log(f"Batch kite.ltp fallback note: {e}", "DEBUG")

    for tok, sym in valid:
        if tok not in out or out[tok] <= 0:
            px = float(kite_executor.get_ltp(tok, sym) or 0.0)
            if px > 0:
                out[tok] = round(px, 2)
    return out


def get_true_live_option_ltp(token: str, strike: int, opt_type: str, expiry: str, tradingsymbol: str = "") -> Tuple[float, str]:
    sym = tradingsymbol
    if not sym and strike > 0 and expiry:
        info = kite_executor.search_option_symbol(expiry, int(strike), opt_type)
        if info:
            sym = info.get("trading_symbol", "")
            token = token or info.get("token", "")
    px = float(kite_executor.get_ltp(str(token or ""), str(sym or "")) or 0.0)
    return (round(px, 2), "KITE_LIVE") if px > 0 else (0.0, "UNAVAILABLE")


def _resolve_candidate_for_side(
    opt_type: str,
    target_expiry: str,
    spot: float,
    rows: List[Dict[str, Any]],
    ltp_by_token: Dict[str, float],
    blacklist: Set[Tuple[int, str, str]],
    band_min: float,
    band_max: float,
    fallback_floor: float,
    use_static_hedge: bool,
    hedge_dist: int,
    snapshot_prices: Optional[Dict[Tuple[int, str, str], float]] = None,
    target_premium: float = 200.0,
) -> Optional[Dict[str, Any]]:
    norm_exp = _norm_exp(target_expiry)
    opt_u = opt_type.upper()

    allow_itm_otm = str(idb.get_setting("allow_itm_otm_near_200", "ON") or "ON").upper() == "ON"
    side_rows: List[Tuple[int, Dict[str, Any]]] = []
    all_side_by_stk: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        if r["option_type"] == opt_u and r["expiry"] == norm_exp:
            stk = int(r["strike"])
            if stk <= 0 or stk % 100 != 0:
                continue
            all_side_by_stk[stk] = r
            if spot > 0:
                if not allow_itm_otm:
                    if opt_u == "CE" and stk < spot:
                        continue
                    if opt_u == "PE" and stk > spot:
                        continue
                if abs(stk - spot) > 2500:
                    continue
            side_rows.append((stk, r))

    if not side_rows:
        return None

    clean_candidates = []
    for stk, r in side_rows:
        if (stk, opt_u, norm_exp) in blacklist:
            continue
        tok = r["token"]
        sym = r["tradingsymbol"]
        snap_p = float((snapshot_prices or {}).get((stk, opt_u, norm_exp), 0.0))
        ltp = snap_p if snap_p > 0.0 else float(ltp_by_token.get(tok, 0.0))
        if ltp <= 0.0:
            continue
        clean_candidates.append({
            "strike": stk,
            "option_type": opt_u,
            "expiry": norm_exp,
            "token": tok,
            "tradingsymbol": sym,
            "ltp": round(ltp, 2),
            "from_0930_snapshot": snap_p > 0.0,
        })

    if not clean_candidates:
        return None

    tgt = float(target_premium or 0.0)
    if tgt > 0.0:
        # Variable Near-Target Selector (default Near Rs 200): nearest OTM 100-strike within [0.65*T .. 1.35*T], else >= fallback_floor
        lo = max(float(fallback_floor), tgt * 0.65)
        hi = tgt * 1.35
        corridor = [c for c in clean_candidates if lo <= c["ltp"] <= hi]
        pool = corridor if corridor else [c for c in clean_candidates if c["ltp"] >= fallback_floor]
        if not pool:
            return None
        chosen = min(pool, key=lambda c: (abs(c["ltp"] - tgt), -c["ltp"]))
    else:
        tier1 = [c for c in clean_candidates if band_min <= c["ltp"] <= band_max]
        if band_min >= 140.0:
            ge_min = tier1 or [c for c in clean_candidates if c["ltp"] >= band_min]
            if ge_min:
                chosen = min(ge_min, key=lambda c: c["ltp"])
            else:
                tier2 = [c for c in clean_candidates if fallback_floor <= c["ltp"] < band_min]
                if not tier2:
                    return None
                chosen = max(tier2, key=lambda c: c["ltp"])
        elif tier1:
            chosen = max(tier1, key=lambda c: c["ltp"])
        else:
            tier2 = [c for c in clean_candidates if fallback_floor <= c["ltp"] < band_min]
            if not tier2:
                return None
            chosen = max(tier2, key=lambda c: c["ltp"])

    chosen["hedge_strike"] = 0
    chosen["hedge_token"] = ""
    chosen["hedge_sym"] = ""
    chosen["hedge_ltp"] = 0.0

    if use_static_hedge:
        # Strictly <= 1000 pts OTM so Port 9008 Buying _is_paired_otm_spread_hedge (300..1000) matches cleanly!
        capped_dist = min(1000, max(500, int(hedge_dist or 1000)))
        sign = 1 if opt_u == "CE" else -1
        for d_try in (capped_dist, max(500, capped_dist - 100), max(500, capped_dist - 200)):
            h_stk = chosen["strike"] + sign * int(d_try)
            if h_stk <= 0 or h_stk == chosen["strike"] or (h_stk, opt_u, norm_exp) in blacklist:
                continue
            hr = all_side_by_stk.get(h_stk)
            if hr:
                h_tok = hr["token"]
                h_sym = hr["tradingsymbol"]
                h_ltp = float(ltp_by_token.get(h_tok, 0.0))
                if h_ltp <= 0.0:
                    h_ltp, _ = get_true_live_option_ltp(h_tok, h_stk, opt_u, norm_exp, h_sym)
                chosen["hedge_strike"] = h_stk
                chosen["hedge_token"] = h_tok
                chosen["hedge_sym"] = h_sym
                chosen["hedge_ltp"] = round(h_ltp, 2)
                break

    return chosen


def capture_0930_snapshot_if_due(now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """
    Passive 09:30:00-09:34:59 IST Snapshot Collector via single batch kite.ltp().
    Runs inside main.py even when daily_armed == OFF (0 orders placed).
    """
    now = now_dt or datetime.datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    idb.ensure_daily_reset(today_str)

    if not utils.is_trading_day(now):
        return {"ok": False, "skipped": "not_trading_day"}
    if not (datetime.time(9, 30) <= now.time() <= datetime.time(9, 34, 59)):
        return {"ok": False, "skipped": "outside_0930_window"}
    if idb.get_state("snapshot_0930_date", "") == today_str:
        return {"ok": True, "skipped": "already_captured"}
    if not kite_executor.ensure_logged_in():
        return {"ok": False, "skipped": "kite_not_logged_in"}

    target_exp = get_target_monthly_expiry(now.date())
    if not target_exp:
        return {"ok": False, "skipped": "no_monthly_expiry"}
    norm_exp = _norm_exp(target_exp)
    spot = float(kite_executor.get_nifty_spot() or 0.0)
    rows = _load_nifty_option_rows()

    targets = []
    for r in rows:
        if r["expiry"] == norm_exp and r["strike"] % 100 == 0:
            if spot > 0 and abs(r["strike"] - spot) > 2500:
                continue
            targets.append(r)

    if not targets:
        return {"ok": False, "skipped": "no_tokens"}

    ltp_map = get_batch_kite_ltps([(t["token"], t["tradingsymbol"]) for t in targets])
    snap_rows = []
    for t in targets:
        px = float(ltp_map.get(t["token"], 0.0))
        if px > 0:
            snap_rows.append({
                "strike": t["strike"],
                "option_type": t["option_type"],
                "expiry_date": norm_exp,
                "token": t["token"],
                "price_0930": px,
            })

    if not snap_rows:
        return {"ok": False, "skipped": "empty_quotes"}

    saved = idb.save_morning_0930_snapshots(today_str, snap_rows, spot, f"{now.strftime('%H:%M:%S IST')} (KITE_LIVE)")
    idb.set_state("snapshot_0930_date", today_str)
    _log(f"Captured {saved} 09:30 snapshots via KITE_LIVE for {norm_exp} (Spot ₹{spot:,.2f}).", "SNAPSHOT")
    return {"ok": True, "count": saved, "expiry": norm_exp, "source": "KITE_LIVE"}


def _fetch_kite_exact_0930(token: str, target_date: datetime.date, candle_mode: str = "") -> Tuple[float, str]:
    if not token or not kite_executor.ensure_logged_in() or not getattr(kite_executor, "kite", None):
        return 0.0, "Kite session/token unavailable"
    if not candle_mode:
        candle_mode = idb.get_setting("anchor_candle_mode", "EXACT_0930_OPEN").upper()

    try:
        start_dt = IST.localize(datetime.datetime.combine(target_date, datetime.time(9, 28)))
        end_dt = IST.localize(datetime.datetime.combine(target_date, datetime.time(9, 36)))
        bars = kite_executor.kite.historical_data(int(token), start_dt, end_dt, "minute") or []
        bar_map = {}
        for b in bars:
            dt_b = b.get("date")
            if hasattr(dt_b, "astimezone"):
                dt_b = dt_b.astimezone(IST)
            if getattr(dt_b, "date", lambda: None)() == target_date and getattr(dt_b, "hour", -1) == 9:
                bar_map[dt_b.minute] = b

        if candle_mode == "BAR_0930_5M_CLOSE":
            mins_5m = [m for m in sorted(bar_map.keys()) if 30 <= m <= 34]
            if mins_5m:
                m_last = 34 if 34 in bar_map else mins_5m[-1]
                p = float(bar_map[m_last].get("close") or bar_map[m_last].get("open") or 0.0)
                if p > 0:
                    return round(p, 2), "KITE_5M_0930_CLOSE"

        if 30 in bar_map:
            p = float(bar_map[30].get("open") or bar_map[30].get("close") or 0.0)
            if p > 0:
                return round(p, 2), "KITE_1M_0930"
        if 29 in bar_map:
            p = float(bar_map[29].get("close") or 0.0)
            if p > 0:
                return round(p, 2), "KITE_1M_0929_CLOSE"
        if 31 in bar_map:
            p = float(bar_map[31].get("open") or 0.0)
            if p > 0:
                return round(p, 2), "KITE_1M_0931_OPEN"
        return 0.0, f"Kite returned {len(bars)} bars, none at 09:30"
    except Exception as e:
        return 0.0, f"Kite historical error: {e}"


def fetch_true_0930_price(
    strike: int,
    opt_type: str,
    expiry: str,
    token: str,
    live_ltp: float = 0.0,
    now_dt: Optional[datetime.datetime] = None,
) -> Tuple[float, str, str]:
    now = now_dt or datetime.datetime.now(IST)
    today_date = now.date()
    today_str = now.strftime("%Y-%m-%d")
    norm_exp = _norm_exp(expiry)
    candle_mode = idb.get_setting("anchor_candle_mode", "EXACT_0930_OPEN").upper()
    diags: List[str] = []

    if candle_mode != "BAR_0930_5M_CLOSE" and utils.is_trading_day(now) and datetime.time(9, 30) <= now.time() < datetime.time(9, 33) and live_ltp > 0:
        return round(float(live_ltp), 2), f"LIVE_0930 @ {now.strftime('%H:%M:%S')}", "OK"

    kp, k_msg = _fetch_kite_exact_0930(token, today_date, candle_mode=candle_mode)
    if kp > 0:
        return kp, k_msg, "OK"
    diags.append(k_msg)

    snap_p = idb.get_morning_0930_price(today_str, strike, opt_type, norm_exp)
    if snap_p > 0:
        return round(snap_p, 2), "ZERODHA_0930_SNAPSHOT", "OK"
    diags.append("No 09:30 snapshot")

    return 0.0, "UNAVAILABLE", " | ".join(diags)


def backfill_0930_corridor_snapshots(
    now_dt: datetime.datetime,
    spot: float,
    norm_exp: str,
    rows: List[Dict[str, Any]],
) -> Dict[Tuple[int, str, str], float]:
    if spot <= 0 or not utils.is_trading_day(now_dt) or now_dt.time() < datetime.time(9, 35):
        return {}
    today_date = now_dt.date()
    today_str = now_dt.strftime("%Y-%m-%d")
    candle_mode = idb.get_setting("anchor_candle_mode", "EXACT_0930_OPEN").upper()

    corridor_targets: List[Dict[str, Any]] = []
    for r in rows:
        if r["expiry"] == norm_exp and r["strike"] % 100 == 0:
            stk = r["strike"]
            opt = r["option_type"]
            if opt == "CE" and not (spot <= stk <= spot + 1300):
                continue
            if opt == "PE" and not (spot - 1300 <= stk <= spot):
                continue
            if r.get("token"):
                corridor_targets.append(r)

    if not corridor_targets:
        return {}

    snap_rows = []
    out_map: Dict[Tuple[int, str, str], float] = {}
    src_used = ""
    for r in corridor_targets:
        p, s_src = _fetch_kite_exact_0930(r["token"], today_date, candle_mode=candle_mode)
        if p > 0:
            src_used = src_used or s_src
            out_map[(r["strike"], r["option_type"], norm_exp)] = p
            snap_rows.append({
                "strike": r["strike"],
                "option_type": r["option_type"],
                "expiry_date": norm_exp,
                "token": r["token"],
                "price_0930": p,
            })

    if snap_rows:
        idb.save_morning_0930_snapshots(today_str, snap_rows, spot, f"{now_dt.strftime('%H:%M:%S IST')} (BACKFILL_{src_used})")
        idb.set_state("snapshot_0930_date", today_str)
        _log(f"Backfilled {len(snap_rows)} true 09:30 snapshots via {src_used} for {norm_exp}.", "SNAPSHOT")
    return out_map


def preview_clean_candidates(now_dt: Optional[datetime.datetime] = None, use_live_only: bool = False) -> Dict[str, Any]:
    now = now_dt or datetime.datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    target_exp = get_target_monthly_expiry(now.date())
    if not target_exp:
        return {"ok": False, "message": "No Monthly Expiry resolved."}
    norm_exp = _norm_exp(target_exp)
    spot = float(kite_executor.get_nifty_spot() or 0.0)
    rows = _load_nifty_option_rows()
    if not rows:
        return {"ok": False, "message": "Zerodha Instruments Master empty."}

    corridor = [
        (r["token"], r["tradingsymbol"])
        for r in rows
        if r["expiry"] == norm_exp and r["strike"] % 100 == 0 and (spot <= 0 or abs(r["strike"] - spot) <= 2500)
    ]
    ltp_by_tok = get_batch_kite_ltps(corridor)

    if use_live_only:
        snap_price_map = {}
    else:
        snaps = idb.get_morning_0930_snapshots(today_str, norm_exp)
        snap_price_map = {k: float(v.get("price_0930") or 0.0) for k, v in snaps.items()}
        if not snap_price_map and utils.is_trading_day(now) and now.time() >= datetime.time(9, 35):
            snap_price_map.update(backfill_0930_corridor_snapshots(now, spot, norm_exp, rows))

    cfg_map = idb.get_all_settings()
    band_min = float(cfg_map.get("band_min", "130.0") or 130.0)
    band_max = float(cfg_map.get("band_max", "270.0") or 270.0)
    target_premium = float(cfg_map.get("target_premium", "200.0") or 200.0)
    fallback_floor = float(cfg_map.get("fallback_floor", "80.0") or 80.0)
    use_static_hedge = cfg_map.get("use_static_hedge", "ON") == "ON"
    hedge_dist = int(float(cfg_map.get("hedge_dist", "500") or 500))

    blacklist, notes = build_collision_blacklist(norm_exp)
    ce_cand = _resolve_candidate_for_side(
        "CE", norm_exp, spot, rows, ltp_by_tok, blacklist, band_min, band_max, fallback_floor, use_static_hedge, hedge_dist, snap_price_map, target_premium=target_premium
    )
    pe_cand = _resolve_candidate_for_side(
        "PE", norm_exp, spot, rows, ltp_by_tok, blacklist, band_min, band_max, fallback_floor, use_static_hedge, hedge_dist, snap_price_map, target_premium=target_premium
    )
    return {
        "ok": bool(ce_cand and pe_cand),
        "expiry": norm_exp,
        "spot": spot,
        "ce": ce_cand,
        "pe": pe_cand,
        "blacklist_notes": notes,
        "has_0930_snapshot": bool(snap_price_map),
    }


def set_manual_0930_anchors(ce_price: float, pe_price: float, source_tag: str = "MANUAL_0930", now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    now = now_dt or datetime.datetime.now(IST)
    if ce_price <= 0 or pe_price <= 0:
        return {"ok": False, "message": "Both CE and PE prices must be > 0."}
    state = idb.get_all_state()
    if int(float(state.get("ce_strike", "0") or 0)) <= 0 or int(float(state.get("pe_strike", "0") or 0)) <= 0:
        return {"ok": False, "message": "Strikes not selected yet."}
    lock_ts = now.strftime("%H:%M:%S IST")
    updates = {
        "ce_anchor_0930": str(round(float(ce_price), 2)),
        "pe_anchor_0930": str(round(float(pe_price), 2)),
        "anchor_locked_at": lock_ts,
        "anchor_source": source_tag,
        "anchor_status": "CUSTOM_LATE" if "CUSTOM" in source_tag else "LOCKED",
        "last_action": f"{source_tag} Locked: {state.get('ce_strike')}CE @ ₹{ce_price:.2f} | {state.get('pe_strike')}PE @ ₹{pe_price:.2f}",
    }
    if state.get("active_anchor_mode", "MORNING_0930") == "MORNING_0930":
        updates["m0930_ce_anchor"] = updates["ce_anchor_0930"]
        updates["m0930_pe_anchor"] = updates["pe_anchor_0930"]
        updates["m0930_locked_at"] = lock_ts
        updates["m0930_source"] = source_tag
    idb.set_many_state(updates)
    return {"ok": True, "message": f"Anchors locked ({source_tag})."}


def lock_0930_anchors(now_dt: Optional[datetime.datetime] = None, allow_late_start: bool = False) -> Dict[str, Any]:
    now = now_dt or datetime.datetime.now(IST)
    if not utils.is_trading_day(now) or now.time() < datetime.time(9, 30):
        return {"ok": False, "status": "OFF_HOURS_BLOCKED", "message": "Market closed or pre-09:30 IST: True 09:30 lock blocked."}

    cur_state = idb.get_all_state()
    if (
        cur_state.get("ce_state", "FLAT") != "FLAT"
        or cur_state.get("pe_state", "FLAT") != "FLAT"
        or cur_state.get("ce_hedge_open", "NO") != "NO"
        or cur_state.get("pe_hedge_open", "NO") != "NO"
    ):
        return {
            "ok": False,
            "status": "ACTIVE_POSITION_LOCKED",
            "message": "Close open spread/hedge before re-locking 09:30 strikes (prevents live contract overwrite).",
        }

    hm = now.strftime("%H:%M")
    cutoff = str(idb.get_setting("late_start_cutoff", "09:40") or "09:40").strip()
    if not allow_late_start and cutoff and hm > cutoff:
        msg = f"LATE_START_HOLD ({hm} > {cutoff}): Old 09:30 anchor auto-lock blocked — click 'Set Fresh Live Anchor Now' to trade."
        idb.set_many_state({
            "anchor_status": "LATE_START_HOLD",
            "anchor_source": "BLOCKED_LATE_START",
            "last_action": msg,
        })
        tg.send(
            f"⏸️ <b>ZERODHA INTRADAY 09:30 LATE-START HOLD (V9.2)</b>\n"
            f"Time: <code>{hm} IST</code> (Grace cutoff: <code>{cutoff} IST</code>)\n"
            f"Action: Sitting safely in CASH (stale 09:30 anchor blocked).\n"
            f"Tap <b>⏱️ Set Fresh Live Anchor Now</b> on dashboard if you want to start from live price.",
            alert_key="zrd_intraday_late_start_hold",
            cooldown_sec=3600,
        )
        return {"ok": False, "status": "LATE_START_HOLD", "message": msg}

    prev = preview_clean_candidates(now)
    if not prev.get("ok"):
        ce_ok = "OK" if prev.get("ce") else "NONE"
        pe_ok = "OK" if prev.get("pe") else "NONE"
        msg = prev.get("message") or f"Clean strike selection incomplete (CE={ce_ok}, PE={pe_ok})."
        idb.set_state("last_action", msg)
        return {"ok": False, "message": msg}

    norm_exp = prev["expiry"]
    ce_cand = prev["ce"]
    pe_cand = prev["pe"]
    notes = prev.get("blacklist_notes") or []
    use_static_hedge = idb.get_setting("use_static_hedge", "ON") == "ON"

    ce_anchor, ce_src, ce_diag = fetch_true_0930_price(ce_cand["strike"], "CE", norm_exp, ce_cand["token"], ce_cand["ltp"], now)
    pe_anchor, pe_src, pe_diag = fetch_true_0930_price(pe_cand["strike"], "PE", norm_exp, pe_cand["token"], pe_cand["ltp"], now)

    bl_text = ", ".join(notes[:20]) if notes else "None (0 active conflicts)"
    base_fields = {
        "target_expiry": norm_exp,
        "ce_strike": str(ce_cand["strike"]),
        "ce_token": ce_cand["token"],
        "ce_sym": ce_cand["tradingsymbol"],
        "ce_hedge_strike": str(ce_cand["hedge_strike"]),
        "ce_hedge_token": ce_cand["hedge_token"],
        "ce_hedge_sym": ce_cand["hedge_sym"],
        "pe_strike": str(pe_cand["strike"]),
        "pe_token": pe_cand["token"],
        "pe_sym": pe_cand["tradingsymbol"],
        "pe_hedge_strike": str(pe_cand["hedge_strike"]),
        "pe_hedge_token": pe_cand["hedge_token"],
        "pe_hedge_sym": pe_cand["hedge_sym"],
        "blacklist_summary": bl_text,
    }

    if ce_anchor <= 0 or pe_anchor <= 0:
        diag_msg = f"CE({ce_diag}) | PE({pe_diag})"
        base_fields.update({
            "ce_anchor_0930": "0.0",
            "pe_anchor_0930": "0.0",
            "anchor_source": "UNAVAILABLE",
            "anchor_status": "ANCHOR_0930_UNAVAILABLE",
            "last_action": f"ANCHOR_0930_UNAVAILABLE: {diag_msg}",
        })
        idb.set_many_state(base_fields)
        return {"ok": False, "status": "ANCHOR_0930_UNAVAILABLE", "message": diag_msg}

    lock_ts = now.strftime("%H:%M:%S IST")
    src_label = ce_src if ce_src == pe_src else f"{ce_src}/{pe_src}"
    base_fields.update({
        "ce_anchor_0930": str(ce_anchor),
        "pe_anchor_0930": str(pe_anchor),
        "anchor_locked_at": lock_ts,
        "anchor_source": src_label,
        "anchor_status": "LOCKED",
        "active_anchor_mode": "MORNING_0930",
        "m0930_ce_strike": str(ce_cand["strike"]),
        "m0930_ce_token": ce_cand["token"],
        "m0930_ce_sym": ce_cand["tradingsymbol"],
        "m0930_ce_anchor": str(ce_anchor),
        "m0930_ce_hedge_strike": str(ce_cand["hedge_strike"]),
        "m0930_ce_hedge_token": ce_cand["hedge_token"],
        "m0930_ce_hedge_sym": ce_cand["hedge_sym"],
        "m0930_pe_strike": str(pe_cand["strike"]),
        "m0930_pe_token": pe_cand["token"],
        "m0930_pe_sym": pe_cand["tradingsymbol"],
        "m0930_pe_anchor": str(pe_anchor),
        "m0930_pe_hedge_strike": str(pe_cand["hedge_strike"]),
        "m0930_pe_hedge_token": pe_cand["hedge_token"],
        "m0930_pe_hedge_sym": pe_cand["hedge_sym"],
        "m0930_locked_at": lock_ts,
        "m0930_source": src_label,
        "last_action": f"09:30 Locked ({src_label}): {ce_cand['strike']}CE @ ₹{ce_anchor:.2f} | {pe_cand['strike']}PE @ ₹{pe_anchor:.2f}",
    })
    idb.set_many_state(base_fields)
    tg.send(
        f"⚡ <b>ZERODHA INTRADAY 09:30 ANCHORS LOCKED</b>\n"
        f"Source: <code>{src_label}</code> | Expiry: <code>{norm_exp}</code> | Product: <code>{_get_product_mode()}</code>\n"
        f"CE: <code>{ce_cand['strike']} CE</code> @ ₹{ce_anchor:.2f} (Hedge: {ce_cand['hedge_strike'] or 'OFF'})\n"
        f"PE: <code>{pe_cand['strike']} PE</code> @ ₹{pe_anchor:.2f} (Hedge: {pe_cand['hedge_strike'] or 'OFF'})"
    )
    return {"ok": True, "ce": ce_cand, "pe": pe_cand, "ce_anchor": ce_anchor, "pe_anchor": pe_anchor, "source": src_label}


def capture_midday_anchors(
    now_dt: Optional[datetime.datetime] = None,
    activate: bool = False,
    silent_auto: bool = False,
) -> Dict[str, Any]:
    """
    Captures live Near-Target (~Rs 200) CE & PE Mid-Day anchors into `midday_*` keys
    WITHOUT overwriting `m0930_*` morning baselines. When `activate=True` (only permitted
    while both wings & hedges are FLAT), switches active evaluation to Mid-Day from next 5m bar.
    """
    now = now_dt or datetime.datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    idb.ensure_daily_reset(today_str)

    if not utils.is_trading_day(now) or now.time() < datetime.time(9, 30):
        return {"ok": False, "message": "Market closed or pre-09:30 IST: Mid-Day snapshot unavailable."}
    if now.strftime("%H:%M") >= "14:55":
        return {"ok": False, "message": "Post-14:55 IST cutoff: Mid-Day capture blocked."}

    state = idb.get_all_state()
    if activate:
        if state.get("day_locked", "NO") == "YES":
            return {"ok": False, "message": f"Day locked ({state.get('lock_reason', 'DAY_LOCKED')}). Clear Day Lock first."}
        if (
            state.get("ce_state", "FLAT") != "FLAT"
            or state.get("pe_state", "FLAT") != "FLAT"
            or state.get("ce_hedge_open", "NO") != "NO"
            or state.get("pe_hedge_open", "NO") != "NO"
        ):
            return {"ok": False, "message": "Close open spread/hedge before activating Mid-Day anchors."}

    prev = preview_clean_candidates(now, use_live_only=True)
    if not prev.get("ok"):
        ce_ok = "OK" if prev.get("ce") else "NONE"
        pe_ok = "OK" if prev.get("pe") else "NONE"
        msg = prev.get("message") or f"Mid-Day strike selection incomplete (CE={ce_ok}, PE={pe_ok})."
        if not silent_auto:
            idb.set_state("last_action", msg)
        return {"ok": False, "message": msg}

    ce_cand = prev["ce"]
    pe_cand = prev["pe"]
    ce_anc = round(float(ce_cand.get("ltp") or 0.0), 2)
    pe_anc = round(float(pe_cand.get("ltp") or 0.0), 2)
    if ce_anc <= 0 or pe_anc <= 0:
        return {"ok": False, "message": "Live LTP unavailable for Mid-Day strikes."}

    norm_exp = prev["expiry"]
    notes = prev.get("blacklist_notes") or []
    bl_text = ", ".join(notes[:20]) if notes else "None (0 active conflicts)"
    hm_str = now.strftime("%H:%M")
    lock_ts = now.strftime("%H:%M:%S IST")
    src_tag = f"MIDDAY_AUTO ({hm_str})" if silent_auto else f"LIVE_OVERRIDE ({hm_str})"

    updates: Dict[str, Any] = {
        "target_expiry": norm_exp,
        "midday_ce_strike": str(ce_cand["strike"]),
        "midday_ce_token": ce_cand["token"],
        "midday_ce_sym": ce_cand["tradingsymbol"],
        "midday_ce_anchor": str(ce_anc),
        "midday_ce_hedge_strike": str(ce_cand["hedge_strike"]),
        "midday_ce_hedge_token": ce_cand["hedge_token"],
        "midday_ce_hedge_sym": ce_cand["hedge_sym"],
        "midday_pe_strike": str(pe_cand["strike"]),
        "midday_pe_token": pe_cand["token"],
        "midday_pe_sym": pe_cand["tradingsymbol"],
        "midday_pe_anchor": str(pe_anc),
        "midday_pe_hedge_strike": str(pe_cand["hedge_strike"]),
        "midday_pe_hedge_token": pe_cand["hedge_token"],
        "midday_pe_hedge_sym": pe_cand["hedge_sym"],
        "midday_locked_at": lock_ts,
        "midday_source": src_tag,
    }
    slot_cur = _floor_5m_slot(now)

    if activate:
        updates.update({
            "daily_armed": "ON",
            "armed_at": state.get("armed_at") or f"OVERRIDE ({lock_ts})",
            "active_anchor_mode": "MIDDAY_ANCHOR",
            "ce_strike": str(ce_cand["strike"]),
            "ce_token": ce_cand["token"],
            "ce_sym": ce_cand["tradingsymbol"],
            "ce_hedge_strike": str(ce_cand["hedge_strike"]),
            "ce_hedge_token": ce_cand["hedge_token"],
            "ce_hedge_sym": ce_cand["hedge_sym"],
            "ce_anchor_0930": str(ce_anc),
            "ce_cooldown_slot": "",
            "pe_strike": str(pe_cand["strike"]),
            "pe_token": pe_cand["token"],
            "pe_sym": pe_cand["tradingsymbol"],
            "pe_hedge_strike": str(pe_cand["hedge_strike"]),
            "pe_hedge_token": pe_cand["hedge_token"],
            "pe_hedge_sym": pe_cand["hedge_sym"],
            "pe_anchor_0930": str(pe_anc),
            "pe_cooldown_slot": "",
            "anchor_locked_at": lock_ts,
            "anchor_source": src_tag,
            "anchor_status": "CUSTOM_LIVE_OVERRIDE",
            "blacklist_summary": bl_text,
            "last_eval_slot": slot_cur,
            "last_action": f"Mid-Day Override ({hm_str}): {ce_cand['strike']}CE @ ₹{ce_anc:.2f} | {pe_cand['strike']}PE @ ₹{pe_anc:.2f} (Starts Next 5m Bar)",
        })

    idb.set_many_state(updates)
    if activate:
        tg.send(
            f"⏱️ <b>ZERODHA INTRADAY LIVE ANCHOR OVERRIDE</b>\n"
            f"Time: <code>{lock_ts}</code> | Expiry: <code>{norm_exp}</code> | Spot: ₹{prev.get('spot', 0.0):,.2f}\n"
            f"CE: <code>{ce_cand['strike']} CE</code> @ ₹{ce_anc:.2f} (Hedge: {ce_cand['hedge_strike'] or 'OFF'})\n"
            f"PE: <code>{pe_cand['strike']} PE</code> @ ₹{pe_anc:.2f} (Hedge: {pe_cand['hedge_strike'] or 'OFF'})\n"
            f"Mode: <i>Armed — entry starts next 5-min bar if LTP &lt; Anchor - buffer</i>"
        )
    elif not silent_auto:
        _log(f"Mid-Day Snapshot captured @ {lock_ts}: {ce_cand['strike']}CE=₹{ce_anc:.2f} | {pe_cand['strike']}PE=₹{pe_anc:.2f}", "SNAPSHOT")

    return {
        "ok": True,
        "ce": ce_cand,
        "pe": pe_cand,
        "ce_anchor": ce_anc,
        "pe_anchor": pe_anc,
        "source": src_tag,
        "next_slot_after": slot_cur,
        "activated": bool(activate),
        "message": (
            f"Live Anchors set ({ce_cand['strike']}CE @ ₹{ce_anc:.2f}, {pe_cand['strike']}PE @ ₹{pe_anc:.2f}); watching from next 5m bar."
            if activate else
            f"Mid-Day Snapshot saved ({ce_cand['strike']}CE @ ₹{ce_anc:.2f}, {pe_cand['strike']}PE @ ₹{pe_anc:.2f}); 09:30 Morning preserved."
        ),
    }


def switch_active_anchor_mode(mode: str, now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """Switches active anchor basis between 'MORNING_0930' and 'MIDDAY_ANCHOR' strictly while FLAT."""
    now = now_dt or datetime.datetime.now(IST)
    target_mode = str(mode or "").upper().strip()
    if target_mode not in ("MORNING_0930", "MIDDAY_ANCHOR"):
        return {"ok": False, "message": f"Invalid anchor mode: {mode}"}

    state = idb.get_all_state()
    if state.get("day_locked", "NO") == "YES":
        return {"ok": False, "message": f"Day locked ({state.get('lock_reason', 'DAY_LOCKED')})."}
    if (
        state.get("ce_state", "FLAT") != "FLAT"
        or state.get("pe_state", "FLAT") != "FLAT"
        or state.get("ce_hedge_open", "NO") != "NO"
        or state.get("pe_hedge_open", "NO") != "NO"
    ):
        return {"ok": False, "message": "Close open spread/hedge before switching anchor mode."}

    src_pfx = "m0930" if target_mode == "MORNING_0930" else "midday"
    c_stk = int(float(state.get(f"{src_pfx}_ce_strike", "0") or 0))
    p_stk = int(float(state.get(f"{src_pfx}_pe_strike", "0") or 0))
    c_anc = float(state.get(f"{src_pfx}_ce_anchor", "0") or 0.0)
    p_anc = float(state.get(f"{src_pfx}_pe_anchor", "0") or 0.0)
    if c_stk <= 0 or p_stk <= 0 or c_anc <= 0 or p_anc <= 0:
        return {"ok": False, "message": f"{target_mode} anchors not captured yet."}

    slot_cur = _floor_5m_slot(now)
    lock_ts = state.get(f"{src_pfx}_locked_at", "") or now.strftime("%H:%M:%S IST")
    src_lbl = state.get(f"{src_pfx}_source", "") or target_mode
    idb.set_many_state({
        "active_anchor_mode": target_mode,
        "ce_strike": str(c_stk),
        "ce_token": state.get(f"{src_pfx}_ce_token", ""),
        "ce_sym": state.get(f"{src_pfx}_ce_sym", ""),
        "ce_anchor_0930": str(round(c_anc, 2)),
        "ce_hedge_strike": state.get(f"{src_pfx}_ce_hedge_strike", "0"),
        "ce_hedge_token": state.get(f"{src_pfx}_ce_hedge_token", ""),
        "ce_hedge_sym": state.get(f"{src_pfx}_ce_hedge_sym", ""),
        "ce_cooldown_slot": "",
        "pe_strike": str(p_stk),
        "pe_token": state.get(f"{src_pfx}_pe_token", ""),
        "pe_sym": state.get(f"{src_pfx}_pe_sym", ""),
        "pe_anchor_0930": str(round(p_anc, 2)),
        "pe_hedge_strike": state.get(f"{src_pfx}_pe_hedge_strike", "0"),
        "pe_hedge_token": state.get(f"{src_pfx}_pe_hedge_token", ""),
        "pe_hedge_sym": state.get(f"{src_pfx}_pe_hedge_sym", ""),
        "pe_cooldown_slot": "",
        "anchor_locked_at": lock_ts,
        "anchor_source": src_lbl,
        "anchor_status": "LOCKED" if target_mode == "MORNING_0930" else "CUSTOM_LIVE_OVERRIDE",
        "last_eval_slot": slot_cur,
        "last_action": f"Switched to {target_mode}: {c_stk}CE @ ₹{c_anc:.2f} | {p_stk}PE @ ₹{p_anc:.2f} (Starts Next 5m Bar)",
    })
    return {"ok": True, "mode": target_mode, "message": f"Active anchor switched to {target_mode} ({c_stk}CE @ ₹{c_anc:.2f}, {p_stk}PE @ ₹{p_anc:.2f})."}


def set_live_override_anchors(now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """
    Mid-Day Manual Override: pulls clean CE & PE near-target strikes at current live prices,
    saves them to Mid-Day snapshot (preserving Morning 09:30), activates MIDDAY_ANCHOR, and
    waits until the next 5-min bar (Option 2A) before placing any entry order.
    """
    return capture_midday_anchors(now_dt=now_dt, activate=True, silent_auto=False)


def update_manual_anchors(
    ce_anchor: Optional[float] = None,
    pe_anchor: Optional[float] = None,
    source_tag: str = "MANUAL_EDIT",
    eval_now: bool = False,
    now_dt: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """
    Strike-Safe Mid-Trade & Flat Anchor Editor:
    Updates ONLY `ce_anchor_0930` and/or `pe_anchor_0930` (never touches strike/token/sym/entry/hedge).
    Works safely both when FLAT and while a SHORT spread is open.
    """
    now = now_dt or datetime.datetime.now(IST)
    state = idb.get_all_state()
    ce_stk = int(float(state.get("ce_strike", "0") or 0))
    pe_stk = int(float(state.get("pe_strike", "0") or 0))
    if ce_stk <= 0 or pe_stk <= 0:
        return {"ok": False, "message": "Strikes not selected yet. Lock or pull strikes first."}

    cur_ce = float(state.get("ce_anchor_0930", "0.0") or 0.0)
    cur_pe = float(state.get("pe_anchor_0930", "0.0") or 0.0)
    new_ce = round(float(ce_anchor), 2) if (ce_anchor is not None and float(ce_anchor) > 0) else cur_ce
    new_pe = round(float(pe_anchor), 2) if (pe_anchor is not None and float(pe_anchor) > 0) else cur_pe
    if new_ce <= 0 or new_pe <= 0:
        return {"ok": False, "message": "Both CE and PE anchor prices must be > 0."}

    lock_ts = now.strftime("%H:%M:%S IST")
    active_mode = state.get("active_anchor_mode", "MORNING_0930")
    updates: Dict[str, str] = {
        "ce_anchor_0930": str(new_ce),
        "pe_anchor_0930": str(new_pe),
        "anchor_locked_at": lock_ts,
        "anchor_source": source_tag,
        "anchor_status": "CUSTOM_EDIT",
        "last_action": f"{source_tag}: {ce_stk}CE Anchor=₹{new_ce:.2f} | {pe_stk}PE Anchor=₹{new_pe:.2f}",
    }
    if active_mode == "MIDDAY_ANCHOR":
        updates["midday_ce_anchor"] = str(new_ce)
        updates["midday_pe_anchor"] = str(new_pe)
    else:
        updates["m0930_ce_anchor"] = str(new_ce)
        updates["m0930_pe_anchor"] = str(new_pe)
    if eval_now:
        updates["last_eval_slot"] = ""
    idb.set_many_state(updates)
    return {
        "ok": True,
        "ce_anchor": new_ce,
        "pe_anchor": new_pe,
        "message": f"Updated Anchors ({source_tag}): {ce_stk}CE=₹{new_ce:.2f} | {pe_stk}PE=₹{new_pe:.2f}",
    }


def refresh_flat_wing_candidate(prefix: str, now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """
    Re-picks a fresh near-target strike & live anchor ONLY for a FLAT wing,
    preserving the opposite active SHORT wing untouched (safe for late-start alignment).
    """
    pfx = str(prefix or "").lower().strip()
    if pfx not in ("ce", "pe"):
        return {"ok": False, "message": "Invalid wing prefix."}
    now = now_dt or datetime.datetime.now(IST)
    state = idb.get_all_state()
    if state.get(f"{pfx}_state", "FLAT") != "FLAT" or state.get(f"{pfx}_hedge_open", "NO") != "NO":
        return {"ok": False, "message": f"{pfx.upper()} wing is active — cannot replace its strike."}

    prev = preview_clean_candidates(now, use_live_only=True)
    cand = prev.get(pfx)
    if not prev.get("ok") or not cand or float(cand.get("ltp") or 0.0) <= 0:
        return {"ok": False, "message": prev.get("message") or f"No clean {pfx.upper()} candidate found."}

    anc = round(float(cand["ltp"]), 2)
    lock_ts = now.strftime("%H:%M:%S IST")
    idb.set_many_state({
        f"{pfx}_strike": str(cand["strike"]),
        f"{pfx}_token": cand["token"],
        f"{pfx}_sym": cand["tradingsymbol"],
        f"{pfx}_hedge_strike": str(cand["hedge_strike"]),
        f"{pfx}_hedge_token": cand["hedge_token"],
        f"{pfx}_hedge_sym": cand["hedge_sym"],
        f"{pfx}_anchor_0930": str(anc),
        f"{pfx}_cooldown_slot": "",
        "anchor_locked_at": lock_ts,
        "anchor_source": f"WING_LIVE_PICK ({now.strftime('%H:%M')})",
        "last_action": f"Updated FLAT {pfx.upper()} -> {cand['strike']}{pfx.upper()} @ ₹{anc:.2f}",
    })
    return {"ok": True, "message": f"FLAT {pfx.upper()} updated to {cand['strike']}{pfx.upper()} @ ₹{anc:.2f}"}


def switch_active_wing_manual(target_prefix: str, now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """
    Safe 1-Click Manual Wing Flip (Single-Side Exclusive):
    1. Closes active opposite wing spread (Short FIRST -> Hedge SECOND).
    2. Verifies broker net position is 0 Qty FLAT.
    3. Immediately sells target wing spread (Hedge FIRST -> Short SECOND).
    """
    tgt = str(target_prefix or "").lower().strip()
    if tgt not in ("ce", "pe"):
        return {"ok": False, "message": "Target wing must be 'ce' or 'pe'."}
    other = "pe" if tgt == "ce" else "ce"
    now = now_dt or datetime.datetime.now(IST)
    state = idb.get_all_state()
    if state.get("day_locked", "NO") == "YES":
        return {"ok": False, "message": f"Day locked ({state.get('lock_reason', 'DAY_LOCKED')})."}

    exp = state.get("target_expiry", "")
    if _is_wing_active(state, other):
        o_opt = "CE" if other == "ce" else "PE"
        o_ltp, _ = get_true_live_option_ltp(
            state.get(f"{other}_token", ""),
            int(float(state.get(f"{other}_strike", "0") or 0)),
            o_opt,
            exp,
            state.get(f"{other}_sym", ""),
        )
        close_wing_spread(other, o_ltp, f"Manual Wing Switch -> {tgt.upper()}", now)

    state = idb.get_all_state()
    if _is_wing_active(state, other):
        return {"ok": False, "message": f"Failed to close {other.upper()} spread completely. Aborting switch."}
    flat_ok, flat_msg = _is_broker_wing_flat(other, state)
    if not flat_ok:
        return {"ok": False, "message": f"Broker still holds {other.upper()}: {flat_msg}"}

    if state.get(f"{tgt}_state") == "SHORT":
        return {"ok": False, "message": f"{tgt.upper()} is already SHORT."}

    cfg_map = idb.get_all_settings()
    qty = int(float(cfg_map.get("lots", "1") or 1)) * int(float(cfg_map.get("lot_size", "65") or 65))
    t_opt = "CE" if tgt == "ce" else "PE"
    t_ltp, _ = get_true_live_option_ltp(
        state.get(f"{tgt}_token", ""),
        int(float(state.get(f"{tgt}_strike", "0") or 0)),
        t_opt,
        exp,
        state.get(f"{tgt}_sym", ""),
    )
    if t_ltp <= 0:
        return {"ok": False, "message": f"Live LTP unavailable for {tgt.upper()}."}

    ok = _execute_short_sell(tgt, state, qty, t_ltp, f"Manual Switch from {other.upper()}", now)
    if ok:
        return {"ok": True, "message": f"Switched: Closed {other.upper()} -> Sold {state.get(f'{tgt}_strike')}{t_opt} @ ₹{t_ltp:.2f}"}
    return {"ok": False, "message": f"Short entry failed for {tgt.upper()} (check logs/margin)."}


def get_equity_margin_summary() -> Dict[str, Any]:
    """Read-only equity margin telemetry for cockpit display."""
    try:
        if not kite_executor.ensure_logged_in() or not getattr(kite_executor, "kite", None):
            return {}
        m = kite_executor.kite.margins("equity") or {}
        av = m.get("available") or {}
        return {
            "net": float(m.get("net") or 0.0),
            "cash": float(av.get("cash") or 0.0),
            "live_balance": float(av.get("live_balance") or 0.0),
            "collateral": float(av.get("collateral") or 0.0),
        }
    except Exception:
        return {}


# ─────────────────────────────────────────────────────────────────────────────
# 4. ARMING, AUTO DAILY ALGO, BROKER VERIFICATION & EXECUTION
# ─────────────────────────────────────────────────────────────────────────────

def arm_for_today(now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    now = now_dt or datetime.datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    idb.ensure_daily_reset(today_str)
    if idb.get_state("day_locked", "NO") == "YES":
        reason = idb.get_state("lock_reason", "DAY_LOCKED")
        return {"ok": False, "message": f"Day already locked ({reason}). Clear day lock only if intended."}

    armed_ts = now.strftime("%H:%M:%S IST")
    idb.set_many_state({
        "daily_armed": "ON",
        "armed_at": armed_ts,
        "last_action": f"Manually Armed @ {armed_ts}",
    })
    return {"ok": True, "message": f"Engine manually armed at {armed_ts}"}


def disarm_today(reason: str = "Manual Disarm") -> Dict[str, Any]:
    idb.set_many_state({
        "daily_armed": "OFF",
        "last_action": reason,
    })
    return {"ok": True, "message": reason}


def set_auto_daily_mode(enabled: bool, now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    now = now_dt or datetime.datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    idb.ensure_daily_reset(today_str)
    idb.set_setting("auto_daily_mode", "ON" if enabled else "OFF")

    if enabled:
        state = idb.get_all_state()
        if state.get("day_locked", "NO") != "YES" and state.get("daily_armed", "OFF") != "ON":
            armed_ts = now.strftime("%H:%M:%S IST")
            idb.set_many_state({
                "daily_armed": "ON",
                "armed_at": f"AUTO ({armed_ts})",
                "last_action": f"AUTO DAILY ALGO Enabled & Armed @ {armed_ts}",
            })
        else:
            idb.set_state("last_action", "AUTO DAILY ALGO Enabled (auto-arms every morning)")
        tg.send("🤖 <b>ZERODHA INTRADAY 09:30 AUTO DAILY ALGO ENABLED</b>\nEngine will auto-arm & trade every trading day from 09:30 IST.")
        return {"ok": True, "auto_daily_mode": "ON", "message": "AUTO DAILY ALGO enabled."}

    idb.set_state("last_action", "Switched to MANUAL DAILY mode")
    return {"ok": True, "auto_daily_mode": "OFF", "message": "Switched to MANUAL DAILY mode."}


def _trip_margin_cb(reason: str, now_dt: datetime.datetime) -> None:
    idb.set_many_state({
        "daily_armed": "OFF",
        "day_locked": "YES",
        "lock_reason": "FAILED_MARGIN",
        "last_action": f"MARGIN CIRCUIT BREAKER: {reason}",
    })
    tg.send(
        f"🚨 <b>ZERODHA INTRADAY 09:30 MARGIN CIRCUIT BREAKER TRIPPED</b>\n"
        f"Reason: <code>{_html.escape(reason)}</code>\n"
        f"Action: Trading halted & disarmed for today ({now_dt.strftime('%H:%M:%S IST')})."
    )


def _match_broker_pos(p: dict, token: str, sym: str, req_product: str = "") -> bool:
    p_tok = str(p.get("token") or p.get("instrument_token") or "").strip()
    p_sym = str(p.get("trading_symbol") or p.get("tradingsymbol") or "").strip().upper()
    p_prod = str(p.get("product") or "").upper().strip()
    if req_product and p_prod and p_prod != req_product.upper().strip():
        return False
    return (bool(token) and p_tok == str(token)) or (bool(sym) and p_sym == sym.upper().strip())


def _get_broker_short_qty_for_contract(token: str, sym: str, req_product: Optional[str] = None) -> Optional[int]:
    try:
        if not kite_executor.ensure_logged_in():
            return None
        pos = kite_executor.get_net_positions()
        if pos is None or not isinstance(pos, list):
            return None
        req_prod = (req_product or _get_product_mode()).upper().strip()
        for p in pos:
            if _match_broker_pos(p, token, sym, req_prod):
                net_q = int(p.get("net_qty") or p.get("quantity") or 0)
                return abs(net_q) if net_q < 0 else 0
        return 0
    except Exception:
        return None


def _get_broker_long_qty_for_contract(token: str, sym: str, req_product: Optional[str] = None) -> Optional[int]:
    try:
        if not kite_executor.ensure_logged_in():
            return None
        pos = kite_executor.get_net_positions()
        if pos is None or not isinstance(pos, list):
            return None
        req_prod = (req_product or _get_product_mode()).upper().strip()
        for p in pos:
            if _match_broker_pos(p, token, sym, req_prod):
                net_q = int(p.get("net_qty") or p.get("quantity") or 0)
                return net_q if net_q > 0 else 0
        return 0
    except Exception:
        return None


def _is_wing_active(state: dict, prefix: str) -> bool:
    return (
        state.get(f"{prefix}_state", "FLAT") != "FLAT"
        or state.get(f"{prefix}_hedge_open", "NO") != "NO"
    )


def _is_broker_wing_flat(prefix: str, state: dict) -> Tuple[bool, str]:
    """Verifies via live Kite positions that both short & hedge legs of `prefix` are 0 Qty."""
    try:
        if not kite_executor.ensure_logged_in():
            return False, "Broker session inactive"
        pos = kite_executor.get_net_positions()
        if pos is None or not isinstance(pos, list):
            return False, "Broker positions unavailable"

        opt = "CE" if prefix == "ce" else "PE"
        req_prod = _get_wing_product(state, prefix)
        s_tok = str(state.get(f"{prefix}_token", "") or "")
        s_sym = str(state.get(f"{prefix}_sym", "") or "")
        h_tok = str(state.get(f"{prefix}_hedge_token", "") or "")
        h_sym = str(state.get(f"{prefix}_hedge_sym", "") or "")

        for p in pos:
            net_q = int(p.get("net_qty") or p.get("quantity") or 0)
            if net_q == 0:
                continue
            if (s_tok or s_sym) and _match_broker_pos(p, s_tok, s_sym, req_prod):
                return False, f"Broker still holds {opt} SHORT_LEG ({net_q} Qty)"
            if (h_tok or h_sym) and _match_broker_pos(p, h_tok, h_sym, req_prod):
                return False, f"Broker still holds {opt} HEDGE_LEG ({net_q} Qty)"
        return True, "OK"
    except Exception as e:
        return False, f"Broker check error: {e}"


def _reconcile_stuck_transient_states(now_dt: datetime.datetime) -> None:
    state = idb.get_all_state()
    has_stuck = any(
        state.get(f"{pfx}_state") in ("EXECUTING", "EXITING")
        or state.get(f"{pfx}_hedge_open") in ("EXECUTING", "EXITING")
        for pfx in ("ce", "pe")
    )
    if not has_stuck:
        return
    updates: Dict[str, str] = {}
    for pfx in ("ce", "pe"):
        if state.get(f"{pfx}_state") in ("EXECUTING", "EXITING"):
            b_short = _get_broker_short_qty_for_contract(
                state.get(f"{pfx}_token", ""), state.get(f"{pfx}_sym", ""), req_product=_get_wing_product(state, pfx)
            )
            if b_short is not None:
                if b_short > 0:
                    updates[f"{pfx}_state"] = "SHORT"
                    updates[f"{pfx}_qty"] = str(b_short)
                else:
                    updates[f"{pfx}_state"] = "FLAT"
                    updates[f"{pfx}_qty"] = "0"
                    updates[f"{pfx}_entry_price"] = "0.0"
        if state.get(f"{pfx}_hedge_open") in ("EXECUTING", "EXITING"):
            b_long = _get_broker_long_qty_for_contract(
                state.get(f"{pfx}_hedge_token", ""), state.get(f"{pfx}_hedge_sym", ""), req_product=_get_wing_product(state, pfx)
            )
            if b_long is not None:
                if b_long > 0:
                    updates[f"{pfx}_hedge_open"] = "YES"
                    updates[f"{pfx}_hedge_qty"] = str(b_long)
                else:
                    updates[f"{pfx}_hedge_open"] = "NO"
                    updates[f"{pfx}_hedge_qty"] = "0"
                    updates[f"{pfx}_hedge_entry_price"] = "0.0"
    if updates:
        updates["last_action"] = f"Auto-reconciled transient state @ {now_dt.strftime('%H:%M:%S IST')}"
        idb.set_many_state(updates)
        _log(f"Recovered stuck transient state(s): {updates}", "WARN")


def _resolve_static_hedge_contract(
    short_strike: int,
    opt_type: str,
    expiry: str,
    blacklist: Set[Tuple[int, str, str]],
    hedge_dist: int = 1000,
) -> Optional[Dict[str, Any]]:
    norm_exp = _norm_exp(expiry)
    opt_u = opt_type.upper()
    rows = _load_nifty_option_rows()
    by_stk = {r["strike"]: r for r in rows if r["option_type"] == opt_u and r["expiry"] == norm_exp and r["strike"] % 100 == 0}

    capped_dist = min(1000, max(500, int(hedge_dist or 1000)))
    sign = 1 if opt_u == "CE" else -1
    for d_try in (capped_dist, max(500, capped_dist - 100), max(500, capped_dist - 200)):
        h_stk = int(short_strike) + sign * int(d_try)
        if h_stk <= 0 or h_stk == int(short_strike) or (h_stk, opt_u, norm_exp) in blacklist:
            continue
        hr = by_stk.get(h_stk)
        if hr:
            h_ltp, _ = get_true_live_option_ltp(hr["token"], h_stk, opt_u, norm_exp, hr["tradingsymbol"])
            return {
                "hedge_strike": h_stk,
                "hedge_token": hr["token"],
                "hedge_sym": hr["tradingsymbol"],
                "hedge_ltp": round(h_ltp, 2),
            }
    return None


def _ensure_static_hedge_open(prefix: str, state: dict, qty: int, now_dt: datetime.datetime) -> bool:
    if state.get(f"{prefix}_hedge_open") == "YES":
        return True
    if not idb.claim_atomic_transition(f"{prefix}_hedge_open", "NO", "EXECUTING"):
        return idb.get_state(f"{prefix}_hedge_open", "NO") == "YES"

    h_tok = state.get(f"{prefix}_hedge_token", "")
    h_sym = state.get(f"{prefix}_hedge_sym", "")
    h_stk = int(float(state.get(f"{prefix}_hedge_strike", "0") or 0))
    exp = state.get("target_expiry", "")
    opt = "CE" if prefix == "ce" else "PE"
    if not h_tok or not h_sym or h_stk <= 0:
        idb.set_state(f"{prefix}_hedge_open", "NO")
        _log(f"Static hedge requested for {opt} but hedge contract missing.", "ERROR")
        return False

    broker_long = _get_broker_long_qty_for_contract(h_tok, h_sym)
    if broker_long is not None and broker_long >= qty:
        h_ltp, _ = get_true_live_option_ltp(h_tok, h_stk, opt, exp, h_sym)
        idb.set_many_state({
            f"{prefix}_hedge_open": "YES",
            f"{prefix}_hedge_entry_price": str(round(h_ltp, 2)),
            f"{prefix}_hedge_qty": str(qty),
        })
        _log(f"Static hedge {h_sym} already held on broker ({broker_long} Qty). Synced YES.", "INFO")
        return True

    h_ltp, _ = get_true_live_option_ltp(h_tok, h_stk, opt, exp, h_sym)
    buy_limit = round((h_ltp + max(2.0, h_ltp * 0.10)) * 20) / 20 if h_ltp > 0 else 0.0
    prod = _get_product_mode()

    oid, ok = kite_executor.execute_buy_and_confirm(
        trading_symbol=h_sym,
        symbol_token=h_tok,
        qty=qty,
        limit_price=buy_limit,
        product=prod,
    )
    if not ok:
        idb.set_state(f"{prefix}_hedge_open", "NO")
        err = getattr(kite_executor, "last_order_error", "Hedge buy failed")
        if _is_margin_error(err):
            _trip_margin_cb(err, now_dt)
        _log(f"Static hedge BUY failed for {h_sym}: {err}. Aborting short.", "ERROR")
        return False

    fill = float(kite_executor.get_order_fill_price(oid) or 0.0)
    if fill <= 0:
        fill = h_ltp
    idb.set_many_state({
        f"{prefix}_hedge_open": "YES",
        f"{prefix}_hedge_entry_price": str(round(fill, 2)),
        f"{prefix}_hedge_qty": str(qty),
        f"{prefix}_product": prod,
    })
    idb.log_trade(opt, h_sym, h_tok, h_stk, opt, exp, "HEDGE_BUY", fill, qty, str(oid or ""), 0.0, f"Static Hedge ({prod})", now_dt)
    tg.send(f"🛡️ <b>ZERODHA INTRADAY HEDGE BOUGHT ({opt} | {prod})</b>\nContract: <code>{h_sym}</code>\nQty: {qty} @ ₹{fill:.2f}")
    return True


def _close_static_hedge(prefix: str, state: dict, reason: str, now_dt: datetime.datetime) -> float:
    if state.get(f"{prefix}_hedge_open") != "YES":
        return 0.0
    if not idb.claim_atomic_transition(f"{prefix}_hedge_open", "YES", "EXITING"):
        return 0.0
    h_tok = state.get(f"{prefix}_hedge_token", "")
    h_sym = state.get(f"{prefix}_hedge_sym", "")
    h_stk = int(float(state.get(f"{prefix}_hedge_strike", "0") or 0))
    h_qty = int(float(state.get(f"{prefix}_hedge_qty", "0") or 0))
    h_entry = float(state.get(f"{prefix}_hedge_entry_price", "0.0") or 0.0)
    exp = state.get("target_expiry", "")
    opt = "CE" if prefix == "ce" else "PE"
    if h_qty <= 0 or not h_tok:
        idb.set_many_state({f"{prefix}_hedge_open": "NO", f"{prefix}_hedge_qty": "0", f"{prefix}_hedge_entry_price": "0.0"})
        return 0.0

    prod = _get_wing_product(state, prefix)
    broker_long = _get_broker_long_qty_for_contract(h_tok, h_sym, req_product=prod)
    if broker_long == 0:
        _log(f"Hedge {h_sym} already FLAT on broker. Syncing hedge_open=NO.", "WARN")
        idb.set_many_state({f"{prefix}_hedge_open": "NO", f"{prefix}_hedge_qty": "0", f"{prefix}_hedge_entry_price": "0.0"})
        return 0.0

    sell_qty = min(h_qty, broker_long) if (broker_long is not None and broker_long > 0) else h_qty
    h_ltp, _ = get_true_live_option_ltp(h_tok, h_stk, opt, exp, h_sym)
    sell_limit = round(max(0.05, h_ltp - max(2.0, h_ltp * 0.10)) * 20) / 20 if h_ltp > 0 else 0.0

    oid, ok = kite_executor.execute_sell_and_confirm(
        trading_symbol=h_sym,
        symbol_token=h_tok,
        qty=sell_qty,
        limit_price=sell_limit,
        product=prod,
    )
    if not ok:
        idb.set_state(f"{prefix}_hedge_open", "YES")
        _log(f"Static hedge SELL exit failed for {h_sym}", "ERROR")
        return 0.0

    fill = float(kite_executor.get_order_fill_price(oid) or 0.0)
    if fill <= 0:
        fill = h_ltp
    pnl = round((fill - h_entry) * sell_qty, 2)
    cur_realized = float(idb.get_state("realized_pnl_today", "0.0") or 0.0)
    idb.set_many_state({
        f"{prefix}_hedge_open": "NO",
        f"{prefix}_hedge_qty": "0",
        f"{prefix}_hedge_entry_price": "0.0",
        "realized_pnl_today": str(round(cur_realized + pnl, 2)),
    })
    idb.log_trade(opt, h_sym, h_tok, h_stk, opt, exp, "HEDGE_SELL", fill, sell_qty, str(oid or ""), pnl, reason, now_dt)
    tg.send(f"🛡️ <b>ZERODHA INTRADAY HEDGE CLOSED ({opt})</b>\nContract: <code>{h_sym}</code>\nQty: {sell_qty} @ ₹{fill:.2f}\nP&L: <b>₹{pnl:+,.2f}</b> ({_html.escape(reason)})")
    return pnl


def _execute_short_sell(prefix: str, state: dict, qty: int, ltp_fallback: float, reason: str, now_dt: datetime.datetime) -> bool:
    single_side = idb.get_setting("single_side_only", "ON").upper() == "ON"
    other = "pe" if prefix == "ce" else "ce"
    if single_side:
        if _is_wing_active(state, other):
            _log(f"Single-Side Guard blocked {prefix.upper()} entry: {other.upper()} still active in DB.", "INFO")
            return False
        other_flat, flat_reason = _is_broker_wing_flat(other, state)
        if not other_flat:
            _log(f"Single-Side Broker Guard blocked {prefix.upper()} entry: {flat_reason}", "WARN")
            return False

    if not idb.claim_single_side_entry(prefix, require_single_side=single_side):
        return False

    opt = "CE" if prefix == "ce" else "PE"
    stk = int(float(state.get(f"{prefix}_strike", "0") or 0))
    tok = state.get(f"{prefix}_token", "")
    sym = state.get(f"{prefix}_sym", "")
    exp = state.get("target_expiry", "")
    prod = _get_product_mode()

    hedge_was_open = idb.get_state(f"{prefix}_hedge_open", "NO") == "YES"
    if idb.get_setting("use_static_hedge", "ON") == "ON":
        if not _ensure_static_hedge_open(prefix, idb.get_all_state(), qty, now_dt):
            idb.set_state(f"{prefix}_state", "FLAT")
            return False

    sell_limit = round(max(0.05, ltp_fallback - max(2.0, ltp_fallback * 0.10)) * 20) / 20 if ltp_fallback > 0 else 0.0
    oid, ok = kite_executor.execute_sell_and_confirm(
        trading_symbol=sym,
        symbol_token=tok,
        qty=qty,
        limit_price=sell_limit,
        product=prod,
    )
    if not ok:
        idb.set_state(f"{prefix}_state", "FLAT")
        err = getattr(kite_executor, "last_order_error", "Short SELL failed")
        if not hedge_was_open and idb.get_state(f"{prefix}_hedge_open", "NO") == "YES":
            _log(f"Short SELL failed for {sym}; unwinding newly bought static hedge...", "WARN")
            _close_static_hedge(prefix, idb.get_all_state(), "Unwind hedge after Short SELL failure", now_dt)
        if _is_margin_error(err):
            _trip_margin_cb(err, now_dt)
        _log(f"Short SELL failed for {sym}: {err}", "ERROR")
        return False

    fill = float(kite_executor.get_order_fill_price(oid) or 0.0)
    if fill <= 0:
        fill = ltp_fallback
    trades_cnt = int(float(state.get(f"{prefix}_trades_today", "0") or 0)) + 1
    existing_first_anc = float(idb.get_state(f"{prefix}_first_sell_anchor", state.get(f"{prefix}_first_sell_anchor", "0.0")) or 0.0)
    sell_updates = {
        f"{prefix}_state": "SHORT",
        f"{prefix}_entry_price": str(round(fill, 2)),
        f"{prefix}_qty": str(qty),
        f"{prefix}_trades_today": str(trades_cnt),
        f"{prefix}_product": prod,
        "last_action": f"SELL {sym} @ ₹{fill:.2f} ({reason})",
    }
    if existing_first_anc <= 0.0:
        sell_updates[f"{prefix}_first_sell_anchor"] = str(round(fill, 2))
    idb.set_many_state(sell_updates)
    idb.log_trade(opt, sym, tok, stk, opt, exp, "SELL", fill, qty, str(oid or ""), 0.0, f"{reason} ({prod})", now_dt)
    tg.send(f"📉 <b>ZERODHA INTRADAY 09:30 SELL ({opt} | {prod})</b>\nContract: <code>{sym}</code>\nQty: {qty} @ ₹{fill:.2f}\nReason: {_html.escape(reason)}")
    return True


def _execute_cover_buy(
    prefix: str,
    state: dict,
    ltp_fallback: float,
    action_tag: str,
    reason: str,
    now_dt: datetime.datetime,
    set_cooldown_slot: str = "",
    close_hedge: Optional[bool] = None,
) -> float:
    if state.get(f"{prefix}_state") != "SHORT":
        return 0.0
    if not idb.claim_atomic_transition(f"{prefix}_state", "SHORT", "EXITING"):
        return 0.0

    if close_hedge is None:
        close_hedge = idb.get_setting("hedge_close_mode", "CLOSE_WITH_SPREAD").upper() == "CLOSE_WITH_SPREAD"

    opt = "CE" if prefix == "ce" else "PE"
    stk = int(float(state.get(f"{prefix}_strike", "0") or 0))
    tok = state.get(f"{prefix}_token", "")
    sym = state.get(f"{prefix}_sym", "")
    exp = state.get("target_expiry", "")
    qty = int(float(state.get(f"{prefix}_qty", "0") or 0))
    entry = float(state.get(f"{prefix}_entry_price", "0.0") or 0.0)
    prod = _get_wing_product(state, prefix)

    broker_short = _get_broker_short_qty_for_contract(tok, sym, req_product=prod)
    if broker_short == 0:
        _log(f"{sym} already FLAT on broker. Reconciling DB to FLAT without duplicate order.", "WARN")
        updates = {
            f"{prefix}_state": "FLAT",
            f"{prefix}_qty": "0",
            f"{prefix}_entry_price": "0.0",
            "last_action": f"Synced {sym} FLAT (already closed on broker)",
        }
        if set_cooldown_slot:
            updates[f"{prefix}_cooldown_slot"] = set_cooldown_slot
        idb.set_many_state(updates)
        if close_hedge:
            fresh = idb.get_all_state()
            if fresh.get(f"{prefix}_hedge_open") == "YES":
                _close_static_hedge(prefix, fresh, reason, now_dt)
        return 0.0

    cover_qty = min(qty, broker_short) if (broker_short is not None and broker_short > 0) else qty
    if cover_qty <= 0:
        idb.set_state(f"{prefix}_state", "SHORT")
        return 0.0

    buy_limit = round((ltp_fallback + max(2.0, ltp_fallback * 0.10)) * 20) / 20 if ltp_fallback > 0 else 0.0
    oid, ok = kite_executor.execute_buy_and_confirm(
        trading_symbol=sym,
        symbol_token=tok,
        qty=cover_qty,
        limit_price=buy_limit,
        product=prod,
    )
    if not ok:
        idb.set_state(f"{prefix}_state", "SHORT")
        _log(f"BUY-to-cover failed for {sym}", "ERROR")
        return 0.0

    fill = float(kite_executor.get_order_fill_price(oid) or 0.0)
    if fill <= 0:
        fill = ltp_fallback
    pnl = round((entry - fill) * cover_qty, 2)
    cur_realized = float(idb.get_state("realized_pnl_today", "0.0") or 0.0)

    updates = {
        f"{prefix}_state": "FLAT",
        f"{prefix}_qty": "0",
        f"{prefix}_entry_price": "0.0",
        "realized_pnl_today": str(round(cur_realized + pnl, 2)),
        "last_action": f"{action_tag} {sym} @ ₹{fill:.2f} (P&L ₹{pnl:+,.2f})",
    }
    if set_cooldown_slot:
        updates[f"{prefix}_cooldown_slot"] = set_cooldown_slot
    idb.set_many_state(updates)
    idb.log_trade(opt, sym, tok, stk, opt, exp, action_tag, fill, cover_qty, str(oid or ""), pnl, reason, now_dt)
    tg.send(f"💰 <b>ZERODHA INTRADAY 09:30 COVER ({opt})</b>\nContract: <code>{sym}</code>\nQty: {cover_qty} @ ₹{fill:.2f}\nP&L: <b>₹{pnl:+,.2f}</b> ({_html.escape(reason)})")

    if close_hedge:
        fresh = idb.get_all_state()
        if fresh.get(f"{prefix}_hedge_open") == "YES":
            _close_static_hedge(prefix, fresh, reason, now_dt)
    return pnl


def close_wing_spread(prefix: str, ltp_fallback: float = 0.0, reason: str = "MANUAL_SPREAD_CLOSE", now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    now = now_dt or datetime.datetime.now(IST)
    state = idb.get_all_state()
    short_pnl = 0.0
    hedge_pnl = 0.0
    if state.get(f"{prefix}_state") == "SHORT":
        short_pnl = _execute_cover_buy(prefix, state, ltp_fallback, "MANUAL_EXIT", reason, now, close_hedge=False)
    fresh = idb.get_all_state()
    if fresh.get(f"{prefix}_state") == "FLAT" and fresh.get(f"{prefix}_hedge_open") == "YES":
        hedge_pnl = _close_static_hedge(prefix, fresh, reason, now)
    return {"ok": True, "short_pnl": short_pnl, "hedge_pnl": hedge_pnl, "total_pnl": round(short_pnl + hedge_pnl, 2)}


def square_off_all_and_disarm(reason: str = "EOD_1455_CLOSED", lock_reason: str = "", now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """
    Margin-safe square off: Cover Short legs FIRST -> Close Static Hedges SECOND.
    Only locks day & disarms after confirming every short & hedge leg closed cleanly.
    """
    now = now_dt or datetime.datetime.now(IST)
    _reconcile_stuck_transient_states(now)
    state = idb.get_all_state()
    exp = state.get("target_expiry", "")

    for prefix, opt in (("ce", "CE"), ("pe", "PE")):
        if state.get(f"{prefix}_state") == "SHORT":
            tok = state.get(f"{prefix}_token", "")
            sym = state.get(f"{prefix}_sym", "")
            stk = int(float(state.get(f"{prefix}_strike", "0") or 0))
            ltp, _ = get_true_live_option_ltp(tok, stk, opt, exp, sym)
            _execute_cover_buy(prefix, state, ltp, "EOD_EXIT" if ("14:55" in reason or "1455" in reason) else "PROFIT_LOCK_EXIT", reason, now, close_hedge=False)

    state = idb.get_all_state()
    for prefix in ("ce", "pe"):
        if state.get(f"{prefix}_hedge_open") == "YES":
            _close_static_hedge(prefix, state, reason, now)

    post_state = idb.get_all_state()
    remnants = []
    for pfx, opt in (("ce", "CE"), ("pe", "PE")):
        if post_state.get(f"{pfx}_state", "FLAT") != "FLAT":
            remnants.append(f"{opt}_SHORT({post_state.get(f'{pfx}_state')})")
        if post_state.get(f"{pfx}_hedge_open", "NO") != "NO":
            remnants.append(f"{opt}_HEDGE({post_state.get(f'{pfx}_hedge_open')})")

    final_pnl = float(post_state.get("realized_pnl_today", "0.0") or 0.0)
    if remnants:
        rem_txt = ", ".join(remnants)
        idb.set_state("last_action", f"EXIT_RETRY_PENDING ({reason}): {rem_txt}")
        tg.send(
            f"🚨 <b>ZERODHA INTRADAY EXIT INCOMPLETE — RETRYING</b>\n"
            f"Reason: <code>{_html.escape(reason)}</code>\n"
            f"Pending Legs: <code>{rem_txt}</code>\n"
            f"Engine stays ARMED to auto-retry until FLAT.",
            alert_key="zrd_intraday_exit_retry",
            cooldown_sec=60,
        )
        return {"ok": False, "retry_pending": True, "remnants": remnants, "realized_pnl": final_pnl}

    lr = lock_reason or reason
    idb.set_many_state({
        "daily_armed": "OFF",
        "day_locked": "YES",
        "lock_reason": lr,
        "last_action": f"{lr} | Net Realized: ₹{final_pnl:+,.2f} | Disarmed",
    })
    tg.send(
        f"🏁 <b>ZERODHA INTRADAY 09:30 SESSION CLOSED ({lr})</b>\n"
        f"Realized P&L: <b>₹{final_pnl:+,.2f}</b>\n"
        f"Engine Status: <b>DISARMED (OFF)</b> for today."
    )
    return {"ok": True, "realized_pnl": final_pnl, "lock_reason": lr}


# ─────────────────────────────────────────────────────────────────────────────
# 5. MAIN CYCLE (SINGLE-SIDE 1x + 5-MIN LOOP + 14:55 HARD EXIT)
# ─────────────────────────────────────────────────────────────────────────────

def compute_live_day_pnl(
    state: dict,
    cfg_map: dict,
    ce_ltp: float = 0.0,
    pe_ltp: float = 0.0,
    ce_hedge_ltp: float = 0.0,
    pe_hedge_ltp: float = 0.0,
) -> Dict[str, float]:
    realized = float(state.get("realized_pnl_today", "0.0") or 0.0)
    unr_ce = 0.0
    unr_pe = 0.0
    if state.get("ce_state") == "SHORT":
        c_entry = float(state.get("ce_entry_price", "0.0") or 0.0)
        c_qty = int(float(state.get("ce_qty", "0") or 0))
        if c_entry > 0 and ce_ltp > 0:
            unr_ce = (c_entry - ce_ltp) * c_qty
    if state.get("pe_state") == "SHORT":
        p_entry = float(state.get("pe_entry_price", "0.0") or 0.0)
        p_qty = int(float(state.get("pe_qty", "0") or 0))
        if p_entry > 0 and pe_ltp > 0:
            unr_pe = (p_entry - pe_ltp) * p_qty

    unr_ce_h = 0.0
    unr_pe_h = 0.0
    if state.get("ce_hedge_open") == "YES":
        ch_entry = float(state.get("ce_hedge_entry_price", "0.0") or 0.0)
        ch_qty = int(float(state.get("ce_hedge_qty", "0") or 0))
        if ch_entry > 0 and ce_hedge_ltp > 0 and ch_qty > 0:
            unr_ce_h = (ce_hedge_ltp - ch_entry) * ch_qty
    if state.get("pe_hedge_open") == "YES":
        ph_entry = float(state.get("pe_hedge_entry_price", "0.0") or 0.0)
        ph_qty = int(float(state.get("pe_hedge_qty", "0") or 0))
        if ph_entry > 0 and pe_hedge_ltp > 0 and ph_qty > 0:
            unr_pe_h = (pe_hedge_ltp - ph_entry) * ph_qty

    total_unr = unr_ce + unr_pe + unr_ce_h + unr_pe_h
    net_pnl = round(realized + total_unr, 2)
    lots = int(float(cfg_map.get("lots", "1") or 1))
    lot_size = int(float(cfg_map.get("lot_size", "65") or 65))
    qty = lots * lot_size
    tgt_basis = str(cfg_map.get("target_basis", "SINGLE_LEG") or "SINGLE_LEG").upper()
    ce_anc = float(state.get("ce_anchor_0930", "0.0") or 0.0)
    pe_anc = float(state.get("pe_anchor_0930", "0.0") or 0.0)
    ce_ent = float(state.get("ce_entry_price", "0.0") or 0.0)
    pe_ent = float(state.get("pe_entry_price", "0.0") or 0.0)
    ce_traded = (state.get("ce_state") == "SHORT") or (int(float(state.get("ce_trades_today", "0") or 0)) > 0)
    pe_traded = (state.get("pe_state") == "SHORT") or (int(float(state.get("pe_trades_today", "0") or 0)) > 0)
    single_side = str(cfg_map.get("single_side_only", "ON") or "ON").upper() == "ON"

    if tgt_basis == "SINGLE_LEG" and state.get("ce_state") == "SHORT" and ce_ent > 0:
        active_anc = ce_ent
        basis_tag = "CE SELL ENTRY"
    elif tgt_basis == "SINGLE_LEG" and state.get("pe_state") == "SHORT" and pe_ent > 0:
        active_anc = pe_ent
        basis_tag = "PE SELL ENTRY"
    elif single_side:
        if state.get("ce_state") == "SHORT":
            active_anc = ce_anc
            basis_tag = "CE ONLY"
        elif state.get("pe_state") == "SHORT":
            active_anc = pe_anc
            basis_tag = "PE ONLY"
        elif ce_traded or pe_traded:
            active_anc = max(ce_anc if ce_traded else 0.0, pe_anc if pe_traded else 0.0)
            basis_tag = "1x SINGLE"
        else:
            active_anc = max(ce_anc, pe_anc)
            basis_tag = "AWAITING_TRADE"
    elif ce_traded or pe_traded:
        active_anc = (ce_anc if ce_traded else 0.0) + (pe_anc if pe_traded else 0.0)
        basis_tag = "CE+PE" if (ce_traded and pe_traded) else ("CE ONLY" if ce_traded else "PE ONLY")
    else:
        active_anc = ce_anc + pe_anc
        basis_tag = "AWAITING_TRADE"

    ref_credit = active_anc * qty
    tgt_pct = float(cfg_map.get("profit_target_pct", "15.0") or 15.0)
    target_rupees = round(ref_credit * (tgt_pct / 100.0), 2)
    return {
        "realized": round(realized, 2),
        "unrealized": round(total_unr, 2),
        "unrealized_short": round(unr_ce + unr_pe, 2),
        "unrealized_hedge": round(unr_ce_h + unr_pe_h, 2),
        "ce_short_mtm": round(unr_ce, 2),
        "pe_short_mtm": round(unr_pe, 2),
        "ce_hedge_mtm": round(unr_ce_h, 2),
        "pe_hedge_mtm": round(unr_pe_h, 2),
        "net_day_pnl": net_pnl,
        "target_rupees": target_rupees,
        "ref_credit": round(ref_credit, 2),
        "target_basis_tag": basis_tag,
    }


def evaluate_cycle(now_dt: Optional[datetime.datetime] = None, force_cycle: bool = False) -> Dict[str, Any]:
    now = now_dt or datetime.datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    idb.ensure_daily_reset(today_str)

    if not force_cycle and not utils.is_trading_day(now):
        return {"ok": True, "message": "Market closed / holiday."}

    state = idb.get_all_state()
    if state.get("daily_armed", "OFF") != "ON":
        return {"ok": True, "message": "Disarmed (waiting for arm or Auto Daily)."}
    if state.get("day_locked", "NO") == "YES":
        return {"ok": True, "message": f"Day locked ({state.get('lock_reason')})."}

    hm = now.strftime("%H:%M")
    if hm < "09:30":
        return {"ok": True, "message": f"Armed — waiting for 09:30 IST ({hm})."}

    if not kite_executor.ensure_logged_in():
        return {"ok": False, "message": "Zerodha Kite session inactive."}

    _reconcile_stuck_transient_states(now)

    # 1. Hard 14:55 IST EOD Square-Off & Auto-Disarm
    if hm >= "14:55":
        return square_off_all_and_disarm(reason="14:55 IST Hard EOD Exit", lock_reason="EOD_1455_CLOSED", now_dt=now)

    # 2. Lock 09:30 strikes & anchors if not locked yet (V9.2: <=09:40 Grace, >09:40 Late-Start Hold)
    ce_stk = int(float(state.get("ce_strike", "0") or 0))
    pe_stk = int(float(state.get("pe_strike", "0") or 0))
    ce_anc_val = float(state.get("ce_anchor_0930", "0") or 0.0)
    pe_anc_val = float(state.get("pe_anchor_0930", "0") or 0.0)
    if ce_stk <= 0 or pe_stk <= 0 or ce_anc_val <= 0 or pe_anc_val <= 0:
        if state.get("anchor_status") == "LATE_START_HOLD":
            return {"ok": False, "status": "LATE_START_HOLD", "message": state.get("last_action") or "Late-Start Hold (>09:40). Click Set Fresh Live Anchor Now."}
        if state.get("anchor_status") == "ANCHOR_0930_UNAVAILABLE" and not force_cycle:
            return {"ok": False, "status": "ANCHOR_0930_UNAVAILABLE", "message": "True 09:30 anchor unavailable."}
        lock_res = lock_0930_anchors(now, allow_late_start=False)
        if not lock_res.get("ok"):
            return lock_res
        state = idb.get_all_state()
    elif state.get("anchor_status") == "LATE_START_HOLD":
        return {"ok": False, "status": "LATE_START_HOLD", "message": state.get("last_action") or "Late-Start Hold (>09:40). Click Set Fresh Live Anchor Now."}

    exp = state.get("target_expiry", "")
    ce_tok = state.get("ce_token", "")
    pe_tok = state.get("pe_token", "")
    ce_sym = state.get("ce_sym", "")
    pe_sym = state.get("pe_sym", "")
    ce_stk = int(float(state.get("ce_strike", "0") or 0))
    pe_stk = int(float(state.get("pe_strike", "0") or 0))
    cfg_map = idb.get_all_settings()

    if cfg_map.get("use_static_hedge", "ON") == "ON":
        h_dist = int(float(cfg_map.get("hedge_dist", "500") or 500))
        bl_set = None
        for pfx, opt_u, s_stk in (("ce", "CE", ce_stk), ("pe", "PE", pe_stk)):
            if s_stk > 0 and int(float(state.get(f"{pfx}_hedge_strike", "0") or 0)) <= 0:
                if bl_set is None:
                    bl_set, _ = build_collision_blacklist(exp)
                h_meta = _resolve_static_hedge_contract(s_stk, opt_u, exp, bl_set, h_dist)
                if h_meta:
                    idb.set_many_state({
                        f"{pfx}_hedge_strike": str(h_meta["hedge_strike"]),
                        f"{pfx}_hedge_token": h_meta["hedge_token"],
                        f"{pfx}_hedge_sym": h_meta["hedge_sym"],
                    })
                    state = idb.get_all_state()
            if state.get(f"{pfx}_state") == "SHORT" and state.get(f"{pfx}_hedge_open") != "YES":
                s_qty = int(float(state.get(f"{pfx}_qty", "0") or 0))
                if s_qty > 0:
                    _ensure_static_hedge_open(pfx, state, s_qty, now)
                    state = idb.get_all_state()

    slot_hm = _floor_5m_slot(now)
    strict_silent = cfg_map.get("strict_5m_silent_mode", "ON").upper() == "ON"

    state = idb.get_all_state()
    if strict_silent and not force_cycle and (slot_hm < "09:35" or slot_hm == state.get("last_eval_slot", "")):
        return {"ok": True, "silent": True, "message": f"Silent mode between 5-min bars (last={state.get('last_eval_slot') or '--'})"}
    if strict_silent and not force_cycle and os.environ.get("TESTING", "") != "1" and now.second < 10:
        return {"ok": True, "silent": True, "message": f"Waiting for {slot_hm} closed 5-min bar ({now.second}s < 10s)"}

    # Batch live quote fetch for all 4 legs
    quote_pairs = [(ce_tok, ce_sym), (pe_tok, pe_sym)]
    if state.get("ce_hedge_open") == "YES":
        quote_pairs.append((state.get("ce_hedge_token", ""), state.get("ce_hedge_sym", "")))
    if state.get("pe_hedge_open") == "YES":
        quote_pairs.append((state.get("pe_hedge_token", ""), state.get("pe_hedge_sym", "")))
    ltps = get_batch_kite_ltps(quote_pairs)
    ce_ltp = float(ltps.get(ce_tok, 0.0))
    pe_ltp = float(ltps.get(pe_tok, 0.0))
    ce_h_ltp = float(ltps.get(state.get("ce_hedge_token", ""), 0.0)) if state.get("ce_hedge_open") == "YES" else 0.0
    pe_h_ltp = float(ltps.get(state.get("pe_hedge_token", ""), 0.0)) if state.get("pe_hedge_open") == "YES" else 0.0
    idb.set_state("live_feed_source", "KITE_LIVE" if (ce_ltp > 0 or pe_ltp > 0) else "UNAVAILABLE")

    # 3. Emergency Catastrophe Stop-Loss (V9.6: FirstSellAnchor > EntryAnchor > 09:30 Ref)
    em_sl_pct = float(cfg_map.get("emergency_sl_pct", "30.0") or 0.0)
    use_entry_anchor = str(cfg_map.get("entry_anchor_mode", "ON") or "ON").upper() == "ON"
    use_first_sell_anchor = str(cfg_map.get("first_sell_anchor_mode", "ON") or "ON").upper() == "ON"

    def _active_wing_anchor(st: dict, pfx: str) -> Tuple[float, str]:
        first_anc = float(st.get(f"{pfx}_first_sell_anchor", "0.0") or 0.0)
        if use_first_sell_anchor and first_anc > 0.0:
            return first_anc, "FirstSellAnchor"
        ent_px_val = float(st.get(f"{pfx}_entry_price", "0.0") or 0.0)
        if use_entry_anchor and st.get(f"{pfx}_state") == "SHORT" and ent_px_val > 0.0:
            return ent_px_val, "EntryAnchor"
        return float(st.get(f"{pfx}_anchor_0930", "0.0") or 0.0), "Anchor"

    if em_sl_pct > 0:
        for prefix, opt_ltp in (("ce", ce_ltp), ("pe", pe_ltp)):
            state = idb.get_all_state()
            if state.get(f"{prefix}_state") == "SHORT" and opt_ltp > 0:
                sl_base, _ = _active_wing_anchor(state, prefix)
                if sl_base > 0 and opt_ltp >= sl_base * (1.0 + em_sl_pct / 100.0):
                    _execute_cover_buy(
                        prefix,
                        state,
                        opt_ltp,
                        "EMERGENCY_SL_EXIT",
                        f"Emergency SL (+{em_sl_pct:.0f}% vs ₹{sl_base:.2f})",
                        now,
                        set_cooldown_slot=slot_hm,
                    )

    # 4. Discrete 5-Minute Evaluation Loop (09:35 .. 14:50)
    state = idb.get_all_state()
    if not strict_silent and not force_cycle and (slot_hm < "09:35" or slot_hm == state.get("last_eval_slot", "")):
        return {"ok": True, "message": f"Watchdog OK (CE={ce_ltp:.2f}, PE={pe_ltp:.2f})"}

    idb.set_state("last_eval_slot", slot_hm)
    lots = int(float(cfg_map.get("lots", "1") or 1))
    lot_size = int(float(cfg_map.get("lot_size", "65") or 65))
    qty = lots * lot_size
    entry_buf = float(cfg_map.get("entry_buffer", "0.0") or 0.0)
    exit_buf = float(cfg_map.get("exit_buffer", "0.0") or 0.0)
    tgt_pct = float(cfg_map.get("profit_target_pct", "15.0") or 15.0)
    tgt_basis = cfg_map.get("target_basis", "SINGLE_LEG").upper()

    midday_at = str(cfg_map.get("midday_anchor_time", "11:30") or "11:30").strip().upper()
    if midday_at not in ("", "OFF") and slot_hm >= midday_at and not state.get("midday_locked_at", ""):
        capture_midday_anchors(now_dt=now, activate=False, silent_auto=True)
        state = idb.get_all_state()

    # 4A. Dynamic Profit Target Check (Baseline 25%)
    pnl_info = compute_live_day_pnl(state, cfg_map, ce_ltp, pe_ltp, ce_hedge_ltp=ce_h_ltp, pe_hedge_ltp=pe_h_ltp)
    any_trade_today = (
        int(float(state.get("ce_trades_today", "0") or 0))
        + int(float(state.get("pe_trades_today", "0") or 0))
    ) > 0

    target_hit = False
    if tgt_basis == "SINGLE_LEG":
        for prefix, opt_ltp in (("ce", ce_ltp), ("pe", pe_ltp)):
            if state.get(f"{prefix}_state") == "SHORT" and opt_ltp > 0:
                ent = float(state.get(f"{prefix}_entry_price", "0.0") or 0.0)
                if ent > 0 and opt_ltp <= ent * (1.0 - tgt_pct / 100.0):
                    target_hit = True
    else:
        if any_trade_today and pnl_info["target_rupees"] > 0 and pnl_info["net_day_pnl"] >= pnl_info["target_rupees"]:
            target_hit = True

    if target_hit:
        res = square_off_all_and_disarm(
            reason=f"{tgt_pct:.0f}% Dynamic Profit Target Hit",
            lock_reason="PROFIT_TARGET_DONE",
            now_dt=now,
        )
        spot_now = float(kite_executor.get_nifty_spot() or 0.0)
        idb.log_pulse(slot_hm, spot_now, ce_ltp, pe_ltp, pnl_info["net_day_pnl"], f"PROFIT_TARGET_DONE ({tgt_pct:.0f}%)", now)
        return res

    # 4B. 5-Min Anchor Checks (Closed 5-Min Bar Close — V9.3 Bug #1 Fix; Single-Side Exclusive OR Dual-Wing)
    hedge_close_with_spread = cfg_map.get("hedge_close_mode", "CLOSE_WITH_SPREAD").upper() == "CLOSE_WITH_SPREAD"
    single_side_only = cfg_map.get("single_side_only", "ON").upper() == "ON"
    max_decay_pct = float(cfg_map.get("max_entry_decay_pct", "0.0") or 0.0)
    max_per_side = int(float(cfg_map.get("max_trades_per_side", "3") or 0))
    actions: List[str] = []

    slot_dt = _slot_dt_from_hm(now, slot_hm)
    ce_bar_close = _fetch_closed_5m_bar_close(ce_tok, slot_dt) if (not force_cycle and "09:35" <= slot_hm <= "14:50") else 0.0
    pe_bar_close = _fetch_closed_5m_bar_close(pe_tok, slot_dt) if (not force_cycle and "09:35" <= slot_hm <= "14:50") else 0.0
    ce_sig = ce_bar_close if ce_bar_close > 0 else ce_ltp
    pe_sig = pe_bar_close if pe_bar_close > 0 else pe_ltp
    ce_tag = "5mClose" if ce_bar_close > 0 else "5m"
    pe_tag = "5mClose" if pe_bar_close > 0 else "5m"

    if single_side_only:
        for prefix, opt_label, opt_sig, opt_ltp, sig_tag in (("ce", "CE", ce_sig, ce_ltp, ce_tag), ("pe", "PE", pe_sig, pe_ltp, pe_tag)):
            state = idb.get_all_state()
            if state.get("day_locked") == "YES":
                break
            exit_anc, exit_lbl = _active_wing_anchor(state, prefix)
            cur_state = state.get(f"{prefix}_state", "FLAT")
            if cur_state == "SHORT" and opt_sig > 0 and exit_anc > 0 and opt_sig > (exit_anc + exit_buf):
                pnl = _execute_cover_buy(
                    prefix, state, opt_ltp, "ANCHOR_EXIT", f"{sig_tag} {opt_sig:.2f} > {exit_lbl} {exit_anc:.2f}", now,
                    set_cooldown_slot=slot_hm,
                    close_hedge=hedge_close_with_spread,
                )
                actions.append(f"COVER {opt_label} (₹{pnl:+,.0f})")

            if hedge_close_with_spread:
                w_after = idb.get_all_state()
                if w_after.get(f"{prefix}_state") == "FLAT" and w_after.get(f"{prefix}_hedge_open") == "YES":
                    h_pnl = _close_static_hedge(prefix, w_after, f"Spread closed ({opt_label} wing FLAT)", now)
                    actions.append(f"CLOSE {opt_label} HEDGE (₹{h_pnl:+,.0f})")

        state = idb.get_all_state()
        if state.get("day_locked") != "YES":
            ce_active = _is_wing_active(state, "ce")
            pe_active = _is_wing_active(state, "pe")
            if ce_active or pe_active:
                active_lbl = "CE" if ce_active else "PE"
                other_lbl = "PE" if ce_active else "CE"
                other_pfx = "pe" if ce_active else "ce"
                other_sig = pe_sig if ce_active else ce_sig
                other_anc, _ = _active_wing_anchor(state, other_pfx)
                if other_sig > 0 and other_anc > 0 and other_sig < (other_anc - entry_buf):
                    actions.append(f"{other_lbl} locked (1x {active_lbl} active)")
            else:
                eligible = []
                for prefix, opt_label, opt_sig, opt_ltp, sig_tag in (("ce", "CE", ce_sig, ce_ltp, ce_tag), ("pe", "PE", pe_sig, pe_ltp, pe_tag)):
                    trades_cnt = int(float(state.get(f"{prefix}_trades_today", "0") or 0))
                    if max_per_side > 0 and trades_cnt >= max_per_side:
                        actions.append(f"{opt_label} max {max_per_side}/side cap")
                        continue
                    anc, anc_lbl = _active_wing_anchor(state, prefix)
                    cooldown_slot = state.get(f"{prefix}_cooldown_slot", "")
                    if opt_sig > 0 and anc > 0 and cooldown_slot != slot_hm and opt_sig < (anc - entry_buf):
                        decay_pct = (anc - opt_sig) / anc
                        decay_pct_val = decay_pct * 100.0
                        if max_decay_pct > 0.0 and decay_pct_val >= max_decay_pct:
                            actions.append(f"{opt_label} anti-chase skip ({decay_pct_val:.1f}% >= {max_decay_pct:.0f}%)")
                        else:
                            eligible.append((decay_pct, prefix, opt_label, opt_sig, opt_ltp, anc, sig_tag, anc_lbl))
                if eligible:
                    eligible.sort(key=lambda x: x[0], reverse=True)
                    _, best_pfx, best_lbl, best_sig, best_ltp, best_anc, best_tag, best_anc_lbl = eligible[0]
                    if _execute_short_sell(best_pfx, state, qty, best_ltp, f"{best_tag} {best_sig:.2f} < {best_anc_lbl} {best_anc:.2f}", now):
                        actions.append(f"SELL {best_lbl}")
                    if len(eligible) > 1:
                        actions.append(f"{eligible[1][2]} skipped (1x Single-Side)")
    else:
        for prefix, opt_label, opt_sig, opt_ltp, sig_tag in (("ce", "CE", ce_sig, ce_ltp, ce_tag), ("pe", "PE", pe_sig, pe_ltp, pe_tag)):
            state = idb.get_all_state()
            if state.get("day_locked") == "YES":
                break
            anc, anc_lbl = _active_wing_anchor(state, prefix)
            cur_state = state.get(f"{prefix}_state", "FLAT")
            cooldown_slot = state.get(f"{prefix}_cooldown_slot", "")

            if opt_sig > 0 and anc > 0:
                if cur_state == "FLAT":
                    trades_cnt = int(float(state.get(f"{prefix}_trades_today", "0") or 0))
                    if cooldown_slot == slot_hm:
                        actions.append(f"{opt_label} cooldown")
                    elif max_per_side > 0 and trades_cnt >= max_per_side:
                        actions.append(f"{opt_label} max {max_per_side}/side cap")
                    elif opt_sig < (anc - entry_buf):
                        decay_pct_val = ((anc - opt_sig) / anc) * 100.0
                        if max_decay_pct > 0.0 and decay_pct_val >= max_decay_pct:
                            actions.append(f"{opt_label} anti-chase dual skip ({decay_pct_val:.1f}% >= {max_decay_pct:.0f}%)")
                        elif _execute_short_sell(prefix, state, qty, opt_ltp, f"{sig_tag} {opt_sig:.2f} < {anc_lbl} {anc:.2f}", now):
                            actions.append(f"SELL {opt_label}")
                elif cur_state == "SHORT":
                    if opt_sig > (anc + exit_buf):
                        pnl = _execute_cover_buy(
                            prefix, state, opt_ltp, "ANCHOR_EXIT", f"{sig_tag} {opt_sig:.2f} > {anc_lbl} {anc:.2f}", now,
                            close_hedge=hedge_close_with_spread,
                        )
                        actions.append(f"COVER {opt_label} (₹{pnl:+,.0f})")

            if hedge_close_with_spread:
                w_after = idb.get_all_state()
                if w_after.get(f"{prefix}_state") == "FLAT" and w_after.get(f"{prefix}_hedge_open") == "YES":
                    h_pnl = _close_static_hedge(prefix, w_after, f"Spread closed ({opt_label} wing FLAT)", now)
                    actions.append(f"CLOSE {opt_label} HEDGE (₹{h_pnl:+,.0f})")

    final_state = idb.get_all_state()
    final_pnl = compute_live_day_pnl(final_state, cfg_map, ce_ltp, pe_ltp, ce_hedge_ltp=ce_h_ltp, pe_hedge_ltp=pe_h_ltp)["net_day_pnl"]
    spot_now = float(kite_executor.get_nifty_spot() or 0.0)
    summary = ", ".join(actions) if actions else f"Hold/Wait ({slot_hm})"
    idb.log_pulse(slot_hm, spot_now, ce_ltp, pe_ltp, final_pnl, summary, now)
    idb.set_state("last_action", f"{slot_hm} IST: {summary}")
    return {"ok": True, "message": summary, "net_day_pnl": final_pnl}
