"""
contract_guard.py — Zerodha Cross-Engine Contract Collision Guard (V9.5)
=========================================================================
Read-only helpers that collect ACTIVE / PLANNED option contracts from all
Zerodha engines so MACD Far-Month and M-Unit/OS/W1/Intraday executions can
fail-closed on any same (strike, option_type, expiry) overlap.

Sources scanned:
  - zerodha_trader.db        : ACTIVE blocks + non-closed strikes (M1-M3, OS1-OS5),
                               OPEN weekly_st_positions (W1)
  - zerodha_intraday_naked.db: intraday locks / open legs (via intraday_naked_db)
  - zerodha_buying.db        : active Buying Desk symbols (Port 9008)
  - macd_far_positions       : state='ACTIVE' legs (for reciprocal guards)

Missing database/table is treated as "no contracts" (fresh sandbox / feature
not present). Query / parse errors are returned in `errors` so callers can
fail-closed.
"""

import os
import re
import sqlite3
from datetime import datetime
from typing import Any, List, Set, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

ContractKey = Tuple[int, str, str]


def normalize_expiry(value: Any) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%Y%m%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    return s[:10]


def normalize_option(value: Any) -> str:
    u = str(value or "").strip().upper()
    if u in ("CE", "CALL"):
        return "CE"
    if u in ("PE", "PUT"):
        return "PE"
    return ""


def _add(contracts: Set[ContractKey], strike: Any, opt: Any, expiry: Any) -> bool:
    try:
        k = int(float(strike or 0))
    except Exception:
        return False
    o = normalize_option(opt)
    e = normalize_expiry(expiry)
    if k > 0 and o and e:
        contracts.add((k, o, e))
        return True
    return False


def _tables(conn: sqlite3.Connection) -> Set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def get_macd_open_contracts(db_path: str = "") -> Tuple[Set[ContractKey], List[str]]:
    """Returns contracts held by ACTIVE MACD Far-Month positions."""
    contracts: Set[ContractKey] = set()
    errors: List[str] = []
    path = db_path or os.path.join(BASE_DIR, "zerodha_trader.db")
    if not os.path.exists(path):
        return contracts, errors
    try:
        conn = sqlite3.connect(path, timeout=5)
        try:
            if "macd_far_positions" in _tables(conn):
                rows = conn.execute(
                    "SELECT short_strike, short_opt_type, hedge_strike, hedge_opt_type, expiry "
                    "FROM macd_far_positions WHERE UPPER(COALESCE(state,'')) = 'ACTIVE'"
                ).fetchall()
                for r in rows:
                    _add(contracts, r[0], r[1], r[4])
                    _add(contracts, r[2], r[3], r[4])
        finally:
            conn.close()
    except Exception as e:
        errors.append(f"macd_db:{e}")
    return contracts, errors


def get_foreign_contracts_for_macd(db_path: str = "") -> Tuple[Set[ContractKey], List[str]]:
    """
    Returns all contracts currently held/planned by OTHER Zerodha systems:
    M-Units (M1-M3), OS, W1, Intraday 09:30, Buying Desk (Port 9008).
    """
    contracts: Set[ContractKey] = set()
    errors: List[str] = []
    path = db_path or os.path.join(BASE_DIR, "zerodha_trader.db")

    # 1. zerodha_trader.db : active blocks/strikes + open W1 positions
    try:
        if os.path.exists(path):
            conn = sqlite3.connect(path, timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                tbls = _tables(conn)
                if "blocks" in tbls and "strikes" in tbls:
                    rows = conn.execute(
                        """
                        SELECT s.strike_price, s.option_type,
                               COALESCE(NULLIF(s.expiry_date,''), b.expiry_date) AS exp
                        FROM strikes s
                        JOIN blocks b ON b.block_id = s.block_id
                        WHERE UPPER(COALESCE(b.status,'')) = 'ACTIVE'
                          AND UPPER(COALESCE(s.status,'')) NOT IN ('CLOSED','EXITED','CANCELLED')
                        """
                    ).fetchall()
                    for r in rows:
                        _add(contracts, r["strike_price"], r["option_type"], r["exp"])
                if "weekly_st_positions" in tbls:
                    rows = conn.execute(
                        "SELECT sell_strike, sell_option_type, hedge_strike, hedge_option_type, expiry_date "
                        "FROM weekly_st_positions WHERE UPPER(COALESCE(status,'')) = 'OPEN'"
                    ).fetchall()
                    for r in rows:
                        _add(contracts, r["sell_strike"], r["sell_option_type"], r["expiry_date"])
                        _add(contracts, r["hedge_strike"], r["hedge_option_type"], r["expiry_date"])
                if "st30_positions" in tbls:
                    rows = conn.execute(
                        "SELECT short_strike, short_opt_type, hedge_strike, hedge_opt_type, expiry "
                        "FROM st30_positions WHERE UPPER(COALESCE(state,'')) = 'ACTIVE'"
                    ).fetchall()
                    for r in rows:
                        _add(contracts, r["short_strike"], r["short_opt_type"], r["expiry"])
                        _add(contracts, r["hedge_strike"], r["hedge_opt_type"], r["expiry"])
            finally:
                conn.close()
    except Exception as e:
        errors.append(f"trader_db:{e}")

    # 2. Intraday 09:30 locks / open legs (missing module treated as absent)
    try:
        import intraday_naked_db as idb
        for item in (idb.get_locked_contracts() or []):
            if not item or len(item) < 3:
                errors.append(f"intraday_bad_row:{item!r}")
                continue
            if not _add(contracts, item[0], item[1], item[2]):
                errors.append(f"intraday_bad_row:{item!r}")
    except ImportError:
        pass
    except Exception as e:
        errors.append(f"intraday_locks:{e}")

    # 3. Buying Desk active symbols (read-only; Port 9008 zerodha_buying.db uses table `state`)
    buying_paths = (
        "/root/BHARAT-SYSTEMS/ZERODHA-BUYING/zerodha_buying.db",
        os.path.join(BASE_DIR, "OPTION_BUYING_PACKAGE", "zerodha_buying.db"),
        os.path.join(BASE_DIR, "ZERODHA_OPTION_BUYING_PACKAGE", "zerodha_buying.db"),
    )
    for bpath in buying_paths:
        if not os.path.exists(bpath):
            continue
        try:
            conn = sqlite3.connect(bpath, timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                tbls = _tables(conn)
                tbl_name = "state" if "state" in tbls else ("system_state" if "system_state" in tbls else "")
                if tbl_name:
                    st = {r["key"]: r["value"] for r in conn.execute(f"SELECT key, value FROM {tbl_name}").fetchall()}
                    exp = st.get("forward_weekly_expiry", "")
                    for prefix in ("ce", "pe"):
                        if str(st.get(f"{prefix}_trade_active", "NO")).upper() == "YES":
                            sym = str(st.get(f"{prefix}_active_symbol", "") or "")
                            m = re.search(r"(\d{3,6})\s*(CE|PE)\b", sym.upper())
                            if not m or not normalize_expiry(exp):
                                errors.append(f"buying_unparsed:{prefix}:{sym}:{exp}")
                                continue
                            _add(contracts, m.group(1), m.group(2), exp)
            finally:
                conn.close()
            break
        except Exception as e:
            errors.append(f"buying_db:{e}")
            break

    return contracts, errors


def find_overlap(contracts: Set[ContractKey], legs: List[Tuple[Any, Any, Any]]) -> List[ContractKey]:
    """Returns normalized leg keys that exist in `contracts`."""
    hits: List[ContractKey] = []
    for strike, opt, expiry in legs:
        try:
            k = int(float(strike or 0))
        except Exception:
            continue
        o = normalize_option(opt)
        e = normalize_expiry(expiry)
        key = (k, o, e)
        if k > 0 and o and e and key in contracts:
            hits.append(key)
    return hits


def get_st30_open_contracts(db_path: str = "") -> Tuple[Set[ContractKey], List[str]]:
    """Returns contracts held by ACTIVE SuperTrend 30-Min (Cheenna) positions."""
    contracts: Set[ContractKey] = set()
    errors: List[str] = []
    path = db_path or os.path.join(BASE_DIR, "zerodha_trader.db")
    if not os.path.exists(path):
        return contracts, errors
    try:
        conn = sqlite3.connect(path, timeout=5)
        try:
            if "st30_positions" in _tables(conn):
                rows = conn.execute(
                    "SELECT short_strike, short_opt_type, hedge_strike, hedge_opt_type, expiry "
                    "FROM st30_positions WHERE UPPER(COALESCE(state,'')) = 'ACTIVE'"
                ).fetchall()
                for r in rows:
                    _add(contracts, r[0], r[1], r[4])
                    _add(contracts, r[2], r[3], r[4])
        finally:
            conn.close()
    except Exception as e:
        errors.append(f"st30_db:{e}")
    return contracts, errors


def get_foreign_contracts_for_st30(db_path: str = "") -> Tuple[Set[ContractKey], List[str]]:
    """Returns all contracts held by M1-M3, OS, W1, Intraday 09:30, Buying Desk, and MACD 1H."""
    contracts, errors = get_foreign_contracts_for_macd(db_path=db_path)
    # Remove any ST30 self-contracts if present, then union MACD 1H open contracts
    st30_self, _ = get_st30_open_contracts(db_path=db_path)
    contracts = contracts - st30_self
    macd_c, macd_err = get_macd_open_contracts(db_path=db_path)
    contracts |= macd_c
    errors.extend(macd_err)
    return contracts, errors
