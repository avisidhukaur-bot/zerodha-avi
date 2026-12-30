"""
test_macd_far_engine_zerodha.py -- Unit Tests for Zerodha NIFTY 1-Hour MACD (9, 21, 7) V9.5 Engine
====================================================================================================
Verifies all 15 invariants on Zerodha Kite executor & isolated test_zerodha_macd.db:
  1. DB Schema, Trigger Columns, & Sister Defaults (macd_far_active=OFF, lots=1, T+2).
  2. BS Delta & 500-pt Grid Math.
  3. Pulse Timing Windows (10:15..15:15 IST).
  4. Closed-only 1H Candle Filtering via native Kite 60minute interval.
  5. Trigger Candle Close-Only Breach -> FLAT_TRIGGER_BREACH -> Recovery Re-Entry (NEW Trigger).
  6. MACD Flip -> Close Old & Deploy Opposite with New Trigger.
  7. Zero Naked Invariant (Buy Hedge FIRST -> Sell Short SECOND, NRML).
  8. Fail-Closed Close (Short cover failure must NOT sell hedge).
  9. Orphan Hedge Evacuation when Short SELL rejects after Hedge BUY fills.
 10. Base T+2 & Day>=15 Roll + Never Current Month.
 11. Delta Floor >= 0.35 (never below 0.35).
 12. Foreign Contract Clash Block (blocks deploy before any order).
 13. Reciprocal MACD Guard Source (`contract_guard.get_macd_open_contracts`).
 14. Option B Liquid-Chain Fallback (sparse quarterly -> nearest valid non-current expiry).
 15. `expiry_date=` safe lookup on Zerodha DataFrame security master.
"""

import os
import sys
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import sqlite3
import pandas as pd
from datetime import datetime, timedelta, timezone

os.environ["TESTING"] = "1"
IST_FIXED = timezone(timedelta(hours=5, minutes=30))

_PKG_ROOT = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_PKG_ROOT, "..", ".."))
for p in (_REPO_ROOT, _PKG_ROOT):
    if p in sys.path:
        sys.path.remove(p)
sys.path.insert(0, _REPO_ROOT)
sys.path.insert(0, _PKG_ROOT)

TEST_DB = os.path.join(_PKG_ROOT, "test_zerodha_macd.db")
if os.path.exists(TEST_DB):
    try:
        os.remove(TEST_DB)
    except Exception:
        pass

import config as cfg
cfg.DB_PATH = os.path.abspath(TEST_DB)

import db
db.DB_PATH = cfg.DB_PATH
db.init_db()

import contract_guard
import macd_far_engine as mfe
mfe.DB_PATH = cfg.DB_PATH


def _md(
    regime="BULLISH",
    spot=25850.0,
    th=25900.0,
    tl=25700.0,
    trig_time="2026-12-21 09:15",
    candle_high=None,
    candle_low=None,
    candle_time="2026-12-21 09:15",
    is_crossover=False,
):
    mid = (float(th) + float(tl)) / 2.0
    return {
        "macd": 30.0,
        "signal": 20.0,
        "hist": 10.0,
        "regime": regime,
        "is_crossover": is_crossover,
        "spot": spot,
        "crossover_time": trig_time,
        "crossover_date": trig_time,
        "anchor_line": mid,
        "trigger_high": th,
        "trigger_low": tl,
        "trigger_close": mid,
        "candle_high": th if candle_high is None else candle_high,
        "candle_low": tl if candle_low is None else candle_low,
        "candle_time": candle_time,
        "last_candle_time": candle_time,
        "data_ok": True,
    }


def _df_security_master():
    rows = []
    def _add(exp, strikes):
        for k in strikes:
            for opt in ("CE", "PE"):
                rows.append({
                    "name": "NIFTY",
                    "exchange": "NFO",
                    "instrument_type": opt,
                    "expiry": exp,
                    "strike": float(k),
                    "instrument_token": int(f"{exp.replace('-', '')[2:]}{k}{1 if opt=='CE' else 2}") % 90000000,
                    "tradingsymbol": f"NIFTY_{exp}_{k}_{opt}",
                    "lot_size": 65,
                })
    _add("2026-12-29", [25000, 25500, 26000])
    _add("2027-01-25", list(range(24000, 27600, 500)))
    _add("2027-02-23", list(range(23000, 28100, 500)))
    _add("2027-03-30", list(range(18000, 30100, 1500)))
    return pd.DataFrame(rows)


class TestMACDFarEngineZerodha(unittest.TestCase):

    def setUp(self):
        mfe.DB_PATH = cfg.DB_PATH
        mfe.init_macd_far_db()
        conn = sqlite3.connect(cfg.DB_PATH)
        conn.execute("DELETE FROM macd_far_positions")
        conn.execute("DELETE FROM macd_far_pulses")
        conn.commit()
        conn.close()

    def _insert_active(self, regime="BULLISH", th=25900.0, tl=25700.0, tt="2026-12-21 09:15"):
        conn = sqlite3.connect(cfg.DB_PATH)
        conn.execute("""
            INSERT INTO macd_far_positions (
                symbol, regime, state, anchor_line, trigger_high, trigger_low, trigger_time, timeframe, expiry,
                short_strike, short_opt_type, short_token, short_sym, short_entry_price,
                hedge_strike, hedge_opt_type, hedge_token, hedge_sym, hedge_entry_price,
                quantity, net_credit, created_at
            ) VALUES (
                'NIFTY', ?, 'ACTIVE', 25800.0, ?, ?, ?, '1H', '2027-02-23',
                25500, 'PE', '1001', 'NIFTY_25500_PE', 180.0,
                25000, 'PE', '1002', 'NIFTY_25000_PE', 90.0,
                65, 90.0, '2026-12-21 10:15:00'
            )
        """, (regime, th, tl, tt))
        conn.commit()
        conn.close()

    def test_01_db_initialization_and_sister_defaults(self):
        conn = sqlite3.connect(cfg.DB_PATH)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        self.assertIn("macd_far_positions", tables)
        self.assertIn("macd_far_pulses", tables)
        self.assertIn("macd_far_settings", tables)
        pos_cols = {r[1] for r in conn.execute("PRAGMA table_info(macd_far_positions)").fetchall()}
        for col in ("trigger_high", "trigger_low", "trigger_time", "timeframe"):
            self.assertIn(col, pos_cols)
        conn.close()

        self.assertEqual(mfe.get_setting("macd_far_active"), "OFF")
        self.assertEqual(mfe.get_setting("lots"), "1")
        self.assertEqual(mfe.get_setting("expiry_month_mode"), "T+2")
        self.assertEqual(mfe.get_setting("expiry_day15_roll"), "ON")

    def test_02_bs_delta_and_500_pt_grid(self):
        df_sm = _df_security_master()
        with patch.object(mfe.kite_executor, "_load_security_master", return_value=df_sm), \
             patch.object(mfe.kite_executor, "get_ltp", return_value=45.0), \
             patch("macd_far_engine.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 12, 10, 11, 0, 0, tzinfo=IST_FIXED)
            mock_dt.strptime = datetime.strptime
            cand = mfe.inspect_far_month_candidates(25800.0, "BULLISH")
            self.assertEqual(cand["short_strike"] % 500, 0)
            self.assertEqual(cand["hedge_strike"] % 500, 0)
            self.assertEqual(cand["short_strike"] - cand["hedge_strike"], 500)
            self.assertEqual(cand["opt_type"], "PE")

            cand_b = mfe.inspect_far_month_candidates(25800.0, "BEARISH")
            self.assertEqual(cand_b["short_strike"] % 500, 0)
            self.assertEqual(cand_b["hedge_strike"] - cand_b["short_strike"], 500)
            self.assertEqual(cand_b["opt_type"], "CE")

    def test_03_pulse_timing_windows(self):
        with patch("macd_far_engine.datetime") as mock_dt:
            for hour, label in [(10, "Pulse 1"), (11, "Pulse 2"), (12, "Pulse 3"), (13, "Pulse 4"), (14, "Pulse 5"), (15, "Pulse 6")]:
                mock_dt.now.return_value = datetime(2026, 12, 21, hour, 16, 0, tzinfo=IST_FIXED)
                in_p, desc = mfe.is_pulse_time()
                self.assertTrue(in_p)
                self.assertIn(label, desc)

            mock_dt.now.return_value = datetime(2026, 12, 21, 10, 50, 0, tzinfo=IST_FIXED)
            self.assertFalse(mfe.is_pulse_time()[0])
            mock_dt.now.return_value = datetime(2026, 12, 21, 9, 30, 0, tzinfo=IST_FIXED)
            self.assertFalse(mfe.is_pulse_time()[0])

    def test_04_hourly_candles_closed_only(self):
        tmp_dir = tempfile.mkdtemp(prefix="zrd_macd_1h_")
        try:
            start = datetime(2026, 12, 18, 11, 15, tzinfo=IST_FIXED)
            records = [
                {
                    "date": start + timedelta(hours=i),
                    "open": 25800.0 + i, "high": 25900.0 + i,
                    "low": 25700.0 + i, "close": 25850.0 + i, "volume": 0,
                }
                for i in range(25)
            ]
            mock_kite = MagicMock()
            mock_kite.historical_data.return_value = records
            mfe._hourly_cache = {"df": None, "timestamp": 0.0}
            with patch.object(mfe, "_ZERODHA_ROOT", tmp_dir), \
                 patch.object(mfe.kite_executor, "ensure_logged_in", return_value=True), \
                 patch.object(mfe.kite_executor, "kite", mock_kite), \
                 patch("macd_far_engine.datetime") as mock_dt:
                mock_dt.now.return_value = datetime(2026, 12, 19, 11, 16, 0, tzinfo=IST_FIXED)
                mock_dt.strptime = datetime.strptime
                df = mfe.fetch_hourly_candles(force_refresh=True)
            self.assertEqual(len(df), 24)
            self.assertEqual(df.iloc[-1]["Date"], datetime(2026, 12, 19, 10, 15))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_05_trigger_breach_recovery_and_new_trigger(self):
        self._insert_active("BULLISH", th=25900.0, tl=25700.0)
        with patch("macd_far_engine.calculate_macd_hourly", return_value=_md(regime="BULLISH", spot=25650.0)), \
             patch("macd_far_engine.close_macd_spread", return_value={"success": True, "message": "ok"}) as mock_close:
            res = mfe.evaluate_macd_far_pulse(force_pulse=True)
            self.assertEqual(res["action"], "TRIGGER_BREACH_EXIT")
            self.assertEqual(mock_close.call_args[1]["set_state"], "FLAT_TRIGGER_BREACH")

        conn = sqlite3.connect(cfg.DB_PATH)
        conn.execute("UPDATE macd_far_positions SET state = 'FLAT_TRIGGER_BREACH'")
        conn.commit()
        conn.close()

        with patch("macd_far_engine.calculate_macd_hourly", return_value=_md(regime="BULLISH", spot=25680.0)):
            res = mfe.evaluate_macd_far_pulse(force_pulse=True)
            self.assertEqual(res["action"], "WAIT_IN_CASH")

        with patch("macd_far_engine.calculate_macd_hourly", return_value=_md(
                regime="BULLISH", spot=25750.0, th=25800.0, tl=25720.0,
                candle_high=25800.0, candle_low=25720.0, candle_time="2026-12-21 11:15")), \
             patch("macd_far_engine.deploy_macd_spread") as mock_deploy:
            res = mfe.evaluate_macd_far_pulse(force_pulse=True)
            self.assertEqual(res["action"], "RE_ENTER_BULLISH")
            self.assertEqual(mock_deploy.call_args[1]["trigger_high"], 25800.0)
            self.assertEqual(mock_deploy.call_args[1]["trigger_low"], 25720.0)

    def test_06_macd_flip_closes_old_and_deploys_opposite(self):
        self._insert_active("BEARISH", th=26000.0, tl=25700.0)
        with patch("macd_far_engine.calculate_macd_hourly", return_value=_md(
                regime="BULLISH", spot=26050.0, th=26100.0, tl=25900.0,
                candle_high=26100.0, candle_low=25950.0, candle_time="2026-12-21 12:15",
                trig_time="2026-12-21 12:15", is_crossover=True)), \
             patch("macd_far_engine.close_macd_spread", return_value={"success": True, "message": "ok"}) as mock_close, \
             patch("macd_far_engine.deploy_macd_spread") as mock_deploy:
            res = mfe.evaluate_macd_far_pulse(force_pulse=True)
            self.assertEqual(res["action"], "FLIP_TO_BULLISH")
            mock_close.assert_called_once()
            mock_deploy.assert_called_once()

    def test_07_zero_naked_trade_invariant_on_deploy_nrml(self):
        seq = []
        def _buy(**kw):
            seq.append(("BUY", kw.get("symbol_token"), kw.get("product")))
            return "OID_B", True
        def _sell(**kw):
            seq.append(("SELL", kw.get("symbol_token"), kw.get("product")))
            return "OID_S", True

        with patch.object(mfe.kite_executor, "ensure_logged_in", return_value=True), \
             patch.object(mfe.kite_executor, "execute_buy_and_confirm", side_effect=_buy), \
             patch.object(mfe.kite_executor, "execute_sell_and_confirm", side_effect=_sell), \
             patch.object(mfe.kite_executor, "get_order_fill_price", return_value=50.0), \
             patch("contract_guard.get_foreign_contracts_for_macd", return_value=(set(), [])), \
             patch("macd_far_engine.inspect_far_month_candidates") as mock_cand:
            mock_cand.return_value = {
                "expiry": "2027-02-23", "dte": 64, "regime": "BULLISH", "opt_type": "PE",
                "short_strike": 25500, "short_token": "T_SHORT", "short_sym": "SYM_SHORT", "short_ltp": 120.0,
                "hedge_strike": 25000, "hedge_token": "T_HEDGE", "hedge_sym": "SYM_HEDGE", "hedge_ltp": 50.0,
                "net_credit": 70.0, "max_risk": 430.0, "delta_ok": True, "tokens_ok": True,
            }
            res = mfe.deploy_macd_spread("BULLISH", 25800.0, trigger_high=25900.0, trigger_low=25700.0)
            self.assertTrue(res["success"])
            self.assertEqual(seq, [("BUY", "T_HEDGE", "NRML"), ("SELL", "T_SHORT", "NRML")])

    def test_08_close_fail_closed_when_short_cover_fails(self):
        position = {
            "id": 99, "quantity": 65, "short_token": "S", "hedge_token": "H",
            "short_sym": "SYM_SHORT", "hedge_sym": "SYM_HEDGE",
            "short_entry_price": 100.0, "hedge_entry_price": 50.0,
        }
        with patch.object(mfe.kite_executor, "execute_buy_and_confirm", return_value=(None, False)) as mb, \
             patch.object(mfe.kite_executor, "execute_sell_and_confirm") as ms:
            res = mfe.close_macd_spread(position, "unit-test", set_state="FLAT_TRIGGER_BREACH")
            self.assertFalse(res["success"])
            mb.assert_called_once()
            ms.assert_not_called()

    def test_09_orphan_hedge_evacuated_on_short_sell_reject(self):
        seq = []
        def _buy(**kw):
            seq.append(("BUY", kw.get("symbol_token")))
            return "OID_B", True
        def _sell(**kw):
            seq.append(("SELL", kw.get("symbol_token")))
            if kw.get("symbol_token") == "T_SHORT":
                return None, False
            return "OID_EVAC", True

        with patch.object(mfe.kite_executor, "ensure_logged_in", return_value=True), \
             patch.object(mfe.kite_executor, "execute_buy_and_confirm", side_effect=_buy), \
             patch.object(mfe.kite_executor, "execute_sell_and_confirm", side_effect=_sell), \
             patch.object(mfe.kite_executor, "get_order_fill_price", return_value=50.0), \
             patch("contract_guard.get_foreign_contracts_for_macd", return_value=(set(), [])), \
             patch("macd_far_engine.inspect_far_month_candidates") as mock_cand:
            mock_cand.return_value = {
                "expiry": "2027-02-23", "dte": 64, "regime": "BULLISH", "opt_type": "PE",
                "short_strike": 25500, "short_token": "T_SHORT", "short_sym": "SYM_SHORT", "short_ltp": 120.0,
                "hedge_strike": 25000, "hedge_token": "T_HEDGE", "hedge_sym": "SYM_HEDGE", "hedge_ltp": 50.0,
                "net_credit": 70.0, "max_risk": 430.0, "delta_ok": True, "tokens_ok": True,
            }
            res = mfe.deploy_macd_spread("BULLISH", 25800.0)
            self.assertFalse(res["success"])
            self.assertEqual(seq, [("BUY", "T_HEDGE"), ("SELL", "T_SHORT"), ("SELL", "T_HEDGE")])

    def test_10_expiry_t2_and_day15_roll(self):
        df_sm = _df_security_master()
        mfe.set_setting("expiry_day15_roll", "ON")
        with patch.object(mfe.kite_executor, "_load_security_master", return_value=df_sm), \
             patch("macd_far_engine.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 12, 14, 10, 15, 0, tzinfo=IST_FIXED)
            mock_dt.strptime = datetime.strptime
            self.assertEqual(mfe.get_far_month_expiry("T+1"), "2027-01-25")
            self.assertEqual(mfe.get_far_month_expiry("T+2"), "2027-02-23")
            self.assertEqual(mfe.get_far_month_expiry("T+3"), "2027-03-30")

            mock_dt.now.return_value = datetime(2026, 12, 15, 10, 15, 0, tzinfo=IST_FIXED)
            self.assertEqual(mfe.get_far_month_expiry("T+1"), "2027-02-23")
            self.assertEqual(mfe.get_far_month_expiry("T+2"), "2027-03-30")

    def test_11_delta_floor_never_below_0_35(self):
        with patch("macd_far_engine.get_far_month_expiry", return_value="2027-03-30"), \
             patch("macd_far_engine.datetime") as mock_dt, \
             patch.object(mfe.kite_executor, "_load_security_master", return_value=[]), \
             patch.object(mfe.kite_executor, "search_option_symbol", return_value=None), \
             patch.object(mfe.kite_executor, "get_ltp", return_value=0.0):
            mock_dt.now.return_value = datetime(2026, 12, 21, 11, 0, 0, tzinfo=IST_FIXED)
            mock_dt.strptime = datetime.strptime
            cand = mfe.inspect_far_month_candidates(25587.65, "BEARISH", target_delta=0.35, month_mode="T+2")
            self.assertEqual(cand["short_strike"], 26500)
            self.assertEqual(cand["hedge_strike"], 27000)
            self.assertGreaterEqual(cand["short_delta"], 0.35)
            self.assertTrue(cand["delta_ok"])
            self.assertFalse(cand["tokens_ok"])
            self.assertEqual(cand["net_credit"], 0.0)

    def test_12_deploy_blocked_on_foreign_contract_clash(self):
        mock_buy = MagicMock()
        mock_sell = MagicMock()
        with patch("contract_guard.get_foreign_contracts_for_macd", return_value=({(25500, "PE", "2027-02-23")}, [])), \
             patch.object(mfe.kite_executor, "execute_buy_and_confirm", mock_buy), \
             patch.object(mfe.kite_executor, "execute_sell_and_confirm", mock_sell), \
             patch("macd_far_engine.inspect_far_month_candidates") as mock_cand:
            mock_cand.return_value = {
                "expiry": "2027-02-23", "dte": 64, "regime": "BULLISH", "opt_type": "PE",
                "short_strike": 25500, "short_token": "T_SHORT", "short_sym": "SYM_SHORT", "short_ltp": 120.0,
                "hedge_strike": 25000, "hedge_token": "T_HEDGE", "hedge_sym": "SYM_HEDGE", "hedge_ltp": 50.0,
                "net_credit": 70.0, "max_risk": 430.0, "delta_ok": True, "tokens_ok": True,
            }
            res = mfe.deploy_macd_spread("BULLISH", 25800.0)
        self.assertFalse(res["success"])
        self.assertIn("CLASH", res["message"].upper())
        mock_buy.assert_not_called()
        mock_sell.assert_not_called()

    def test_13_reciprocal_guard_exposes_active_macd_contracts(self):
        self._insert_active()
        contracts, errors = contract_guard.get_macd_open_contracts(cfg.DB_PATH)
        self.assertEqual(errors, [])
        self.assertIn((25500, "PE", "2027-02-23"), contracts)
        self.assertIn((25000, "PE", "2027-02-23"), contracts)

    def test_14_option_b_liquid_chain_fallback(self):
        df_sm = _df_security_master()
        mfe.set_setting("expiry_month_mode", "T+2")
        mfe.set_setting("expiry_day15_roll", "ON")

        def _fake_search(expiry_date=None, strike_price=None, option_type=None, **kw):
            if str(expiry_date) == "2027-03-30":
                return None  # sparse quarterly lacks pair
            return {"token": f"T{expiry_date}{strike_price}{option_type}", "trading_symbol": f"NIFTY_{expiry_date}_{strike_price}_{option_type}"}

        with patch.object(mfe.kite_executor, "_load_security_master", return_value=df_sm), \
             patch.object(mfe.kite_executor, "search_option_symbol", side_effect=_fake_search), \
             patch.object(mfe.kite_executor, "get_ltp", return_value=50.0), \
             patch("macd_far_engine.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 12, 21, 12, 20, 0, tzinfo=IST_FIXED)
            mock_dt.strptime = datetime.strptime
            cand = mfe.inspect_far_month_candidates(25587.65, "BEARISH", target_delta=0.35, month_mode="T+2")
            self.assertEqual(cand["expiry_requested"], "2027-03-30")
            self.assertEqual(cand["expiry"], "2027-02-23")
            self.assertTrue(cand["expiry_fallback"])
            self.assertTrue(cand["tokens_ok"])
            self.assertGreaterEqual(cand["short_delta"], 0.35)

    def test_15_lookup_uses_expiry_date_safely_on_real_kite_executor(self):
        df_sm = _df_security_master()
        with patch.object(mfe.kite_executor, "_load_security_master", return_value=df_sm):
            res = mfe._lookup_option_symbol("2027-02-23", 25500, "PE")
            self.assertIsNotNone(res)
            self.assertEqual(res["trading_symbol"], "NIFTY_2027-02-23_25500_PE")

    def test_16_wait_for_fresh_flip_skips_stale_and_deploys_on_flip(self):
        mfe.set_setting("macd_far_active", "ON")
        mfe.set_setting("wait_for_flip_from_regime", "BEARISH")

        stale_macd = {
            "status": "OK",
            "spot": 25420.0, "macd": -64.8, "signal": -43.7, "hist": -21.1,
            "regime": "BEARISH", "crossover_time": "2026-12-21 10:15",
            "anchor_line": 25615.65,
            "trigger_high": 25637.35, "trigger_low": 25551.10, "trigger_close": 25615.65,
            "candle_time": "2026-12-22 10:15",
        }
        with patch("macd_far_engine.calculate_macd_hourly", return_value=stale_macd), \
             patch("macd_far_engine.deploy_macd_spread") as mock_deploy:
            res1 = mfe.evaluate_macd_far_pulse(force_pulse=True)
            self.assertEqual(res1["status"], "COMPLETED")
            self.assertEqual(res1["action"], "WAIT_FOR_FLIP_FROM_BEARISH")
            mock_deploy.assert_not_called()
            self.assertEqual(mfe.get_setting("wait_for_flip_from_regime"), "BEARISH")

        flip_macd = {
            "status": "OK",
            "spot": 25650.0, "macd": 12.5, "signal": 4.2, "hist": 8.3,
            "regime": "BULLISH", "crossover_time": "2026-12-22 12:15",
            "anchor_line": 25640.0,
            "trigger_high": 25660.0, "trigger_low": 25580.0, "trigger_close": 25640.0,
            "candle_time": "2026-12-22 12:15",
        }
        with patch("macd_far_engine.calculate_macd_hourly", return_value=flip_macd), \
             patch("macd_far_engine.deploy_macd_spread") as mock_deploy:
            res2 = mfe.evaluate_macd_far_pulse(force_pulse=True)
            self.assertEqual(res2["status"], "COMPLETED")
            self.assertEqual(res2["action"], "DEPLOY_BULLISH")
            mock_deploy.assert_called_once()
            self.assertEqual(mfe.get_setting("wait_for_flip_from_regime"), "")

    def test_17_option_b_skips_illiquid_zero_hedge_ltp_expiry(self):
        df_sm = _df_security_master()
        mfe.set_setting("expiry_month_mode", "T+2")
        mfe.set_setting("expiry_day15_roll", "ON")

        def _fake_search(expiry_date=None, strike_price=None, option_type=None, **kw):
            return {"token": f"T{expiry_date}{strike_price}{option_type}", "trading_symbol": f"NIFTY_{expiry_date}_{strike_price}_{option_type}"}

        def _fake_ltp(token, sym=""):
            # Simulate illiquid 2027-03-30 hedge leg returning 0.0 LTP while 2027-02-23 has live quotes on both legs.
            if "2027-03-30" in str(sym) and "25000_PE" in str(sym):
                return 0.0
            return 120.0

        with patch.object(mfe.kite_executor, "_load_security_master", return_value=df_sm), \
             patch.object(mfe.kite_executor, "search_option_symbol", side_effect=_fake_search), \
             patch.object(mfe.kite_executor, "get_ltp", side_effect=_fake_ltp), \
             patch("macd_far_engine.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 12, 21, 12, 20, 0, tzinfo=IST_FIXED)
            mock_dt.strptime = datetime.strptime
            cand = mfe.inspect_far_month_candidates(25427.25, "BULLISH", target_delta=0.35, month_mode="T+2")
            self.assertEqual(cand["expiry_requested"], "2027-03-30")
            self.assertEqual(cand["expiry"], "2027-02-23")
            self.assertTrue(cand["expiry_fallback"])
            self.assertTrue(cand["liquidity_ok"])
            self.assertGreater(cand["hedge_ltp"], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
