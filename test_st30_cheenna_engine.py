"""
test_st30_cheenna_engine.py — Unit Tests for SuperTrend 30 Minute (Cheenna) Engine
"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd
import pytz

import st30_cheenna_engine as st30
import contract_guard

IST = pytz.timezone("Asia/Kolkata")


def _fake_sm():
    rows = []
    for exp in ("2027-01-25", "2027-02-23", "2027-03-30"):
        for k in range(23500, 27600, 100):
            for opt in ("CE", "PE"):
                rows.append({
                    "name": "NIFTY",
                    "expiry": exp,
                    "strike": float(k),
                    "instrument_type": opt,
                    "instrument_token": int(f"9{k}{'1' if opt=='CE' else '2'}"),
                    "tradingsymbol": f"NIFTY_{exp}_{k}_{opt}",
                })
    return pd.DataFrame(rows)


class TestST30CheennaEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.db_path = self.tmp.name
        self.tmp.close()
        st30.init_st30_db(self.db_path)

    def tearDown(self):
        try:
            os.remove(self.db_path)
        except OSError:
            pass

    def test_01_db_init_and_defaults(self):
        self.assertEqual(st30.get_setting("st30_active", db_path=self.db_path), "OFF")
        self.assertEqual(st30.get_setting("lots", db_path=self.db_path), "1")
        self.assertEqual(st30.get_setting("st_period", db_path=self.db_path), "8")
        self.assertEqual(st30.get_setting("st_multiplier", db_path=self.db_path), "3.2")
        self.assertEqual(st30.get_setting("delta_min", db_path=self.db_path), "0.20")
        self.assertEqual(st30.get_setting("delta_max", db_path=self.db_path), "0.30")
        self.assertEqual(st30.get_setting("sl_pct", db_path=self.db_path), "25.0")

    def test_02_supertrend_8_32_direction_and_flip(self):
        base = datetime(2026, 12, 20, 9, 15, tzinfo=IST)
        rows = []
        for i in range(25):
            c = 25000 + i * 25 if i < 15 else 25375 - (i - 14) * 60
            rows.append({
                "date": base + timedelta(minutes=30 * i),
                "open": c - 10, "high": c + 20, "low": c - 20, "close": c,
            })
        df = pd.DataFrame(rows)
        out = st30.compute_supertrend(df, period=8, multiplier=3.2)
        self.assertEqual(out.iloc[14]["st_dir"], "BULLISH")
        self.assertEqual(out.iloc[-1]["st_dir"], "BEARISH")

    def test_03_monthly_expiry_day15_new_trade_roll(self):
        sm = _fake_sm()
        with patch.object(st30.kite_executor, "_load_security_master", return_value=sm):
            exp_before = st30.get_st30_monthly_expiry("T+1", datetime(2027, 1, 14, 10, 15, tzinfo=IST))
            exp_after = st30.get_st30_monthly_expiry("T+1", datetime(2027, 1, 15, 10, 15, tzinfo=IST))
            self.assertEqual(exp_before, "2027-01-25")
            self.assertEqual(exp_after, "2027-02-23")

    def test_04_delta_020_030_and_2pct_otm_non_clashing(self):
        sm = _fake_sm()
        with patch.object(st30.kite_executor, "_load_security_master", return_value=sm), \
             patch.object(st30.kite_executor, "search_option_symbol", return_value=None), \
             patch.object(st30.kite_executor, "get_ltp", return_value=120.0), \
             patch("contract_guard.get_foreign_contracts_for_st30", return_value=(set(), [])):
            cand = st30.inspect_st30_candidates(
                25400.0, "BULLISH", db_path=self.db_path, now_dt=datetime(2027, 1, 5, 10, 15, tzinfo=IST)
            )
            self.assertTrue(cand["tokens_ok"])
            self.assertGreaterEqual(cand["short_delta"], 0.20)
            self.assertLessEqual(cand["short_delta"], 0.30)
            self.assertEqual(cand["hedge_strike"], cand["short_strike"] - 500)

    def test_05_zero_naked_hedge_first_and_orphan_evac(self):
        seq = []
        def _buy(tok, sym, qty, **kw):
            seq.append(("BUY", sym))
            return {"success": True, "fill_price": 40.0}
        def _sell(tok, sym, qty, **kw):
            seq.append(("SELL", sym))
            if "24900" in sym or "24800" in sym or "24700" in sym or "24600" in sym or "25000" in sym:
                return {"success": False, "message": "Rejected"}
            return {"success": True, "fill_price": 40.0}

        with patch("st30_cheenna_engine.inspect_st30_candidates") as mc, \
             patch("contract_guard.get_foreign_contracts_for_st30", return_value=(set(), [])), \
             patch.object(st30.kite_executor, "execute_buy_and_confirm", side_effect=_buy), \
             patch.object(st30.kite_executor, "execute_sell_and_confirm", side_effect=_sell), \
             patch.object(st30.telegram_alerts, "send_telegram"):
            mc.return_value = {
                "tokens_ok": True, "expiry": "2027-01-25", "dte": 20, "direction": "BULLISH",
                "opt_type": "PE", "short_strike": 24900, "short_token": "TS", "short_sym": "S24900PE",
                "short_ltp": 120.0, "short_delta": 0.25, "hedge_strike": 24400, "hedge_token": "TH",
                "hedge_sym": "H24400PE", "hedge_ltp": 40.0, "net_credit": 80.0,
            }
            res = st30.deploy_st30_spread("BULLISH", 25400.0, db_path=self.db_path)
            self.assertFalse(res["success"])
            self.assertEqual(seq, [("BUY", "H24400PE"), ("SELL", "S24900PE"), ("SELL", "H24400PE")])

    def test_06_25pct_sl_books_and_stops(self):
        st30.set_setting("st30_active", "ON", self.db_path)
        with patch("st30_cheenna_engine.inspect_st30_candidates") as mc, \
             patch("contract_guard.get_foreign_contracts_for_st30", return_value=(set(), [])), \
             patch.object(st30.kite_executor, "execute_buy_and_confirm", return_value={"success": True, "fill_price": 40.0}), \
             patch.object(st30.kite_executor, "execute_sell_and_confirm", return_value={"success": True, "fill_price": 100.0}), \
             patch.object(st30.telegram_alerts, "send_telegram"):
            mc.return_value = {
                "tokens_ok": True, "expiry": "2027-01-25", "dte": 20, "direction": "BULLISH",
                "opt_type": "PE", "short_strike": 24900, "short_token": "TS", "short_sym": "S24900PE",
                "short_ltp": 100.0, "short_delta": 0.25, "hedge_strike": 24400, "hedge_token": "TH",
                "hedge_sym": "H24400PE", "hedge_ltp": 40.0, "net_credit": 60.0,
            }
            dep = st30.deploy_st30_spread("BULLISH", 25400.0, db_path=self.db_path)
            self.assertTrue(dep["success"])
            self.assertEqual(dep["sl_price"], 125.0)

        with patch.object(st30.kite_executor, "get_ltp", return_value=126.0), \
             patch.object(st30.kite_executor, "execute_buy_and_confirm", return_value={"success": True, "fill_price": 126.0}), \
             patch.object(st30.kite_executor, "execute_sell_and_confirm", return_value={"success": True, "fill_price": 45.0}), \
             patch.object(st30.telegram_alerts, "send_telegram"):
            chk = st30.check_st30_sl_monitor(self.db_path)
            self.assertEqual(chk["status"], "SL_STOPPED")
            pos = st30.get_open_or_stopped_position(self.db_path)
            self.assertEqual(pos["state"], "FLAT_SL_STOPPED")

    def test_07_reentry_on_flip_or_same_price_cut(self):
        # Insert FLAT_SL_STOPPED BULLISH @ entry_spot=25400
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
        INSERT INTO st30_positions (regime, state, entry_spot, expiry, short_strike, short_opt_type, short_token, short_sym, short_entry_price, hedge_strike, hedge_opt_type, hedge_token, hedge_sym, hedge_entry_price, quantity)
        VALUES ('BULLISH', 'FLAT_SL_STOPPED', 25400.0, '2027-01-25', 24900, 'PE', 'TS', 'S24900PE', 100.0, 24400, 'PE', 'TH', 'H24400PE', 40.0, 65)
        """)
        conn.commit()
        conn.close()

        # Case A: Same BULLISH, Spot=25300 (< 25400), LTP=120 (> 100) -> WAIT_AFTER_SL
        with patch("st30_cheenna_engine.get_live_supertrend_30m", return_value={"status": "OK", "spot": 25300.0, "supertrend": 25200.0, "direction": "BULLISH", "candle_time": "2027-01-05 11:15"}), \
             patch.object(st30.kite_executor, "get_ltp", return_value=120.0):
            r1 = st30.evaluate_st30_pulse(force_pulse=True, db_path=self.db_path)
            self.assertEqual(r1["action"], "WAIT_AFTER_SL")

        # Case B: Same BULLISH, Spot recovers >= 25400 -> REENTER_PRICE_CUT_BULLISH
        with patch("st30_cheenna_engine.get_live_supertrend_30m", return_value={"status": "OK", "spot": 25410.0, "supertrend": 25250.0, "direction": "BULLISH", "candle_time": "2027-01-05 11:45"}), \
             patch.object(st30.kite_executor, "get_ltp", return_value=95.0), \
             patch("st30_cheenna_engine.deploy_st30_spread", return_value={"success": True}) as mock_dep:
            r2 = st30.evaluate_st30_pulse(force_pulse=True, db_path=self.db_path)
            self.assertEqual(r2["action"], "REENTER_PRICE_CUT_BULLISH")
            mock_dep.assert_called_once()

    def test_08_wait_for_supertrend_flip_skips_stale_and_deploys_on_flip(self):
        st30.set_setting("st30_active", "ON", self.db_path)
        st30.set_setting("wait_for_flip_from_regime", "BULLISH", self.db_path)

        # Still BULLISH -> stays in CASH, keeps guard armed
        with patch("st30_cheenna_engine.get_live_supertrend_30m", return_value={"status": "OK", "spot": 25280.0, "supertrend": 25217.45, "direction": "BULLISH", "candle_time": "2026-12-30 11:45"}), \
             patch("st30_cheenna_engine.deploy_st30_spread") as mock_dep:
            r1 = st30.evaluate_st30_pulse(force_pulse=True, db_path=self.db_path)
            self.assertEqual(r1["action"], "WAIT_FOR_FLIP_FROM_BULLISH")
            mock_dep.assert_not_called()
            self.assertEqual(st30.get_setting("wait_for_flip_from_regime", "", self.db_path), "BULLISH")

        # Flips to BEARISH -> clears guard and deploys BEARISH spread
        with patch("st30_cheenna_engine.get_live_supertrend_30m", return_value={"status": "OK", "spot": 25200.0, "supertrend": 25350.0, "direction": "BEARISH", "candle_time": "2026-12-30 12:15"}), \
             patch("st30_cheenna_engine.deploy_st30_spread", return_value={"success": True}) as mock_dep:
            r2 = st30.evaluate_st30_pulse(force_pulse=True, db_path=self.db_path)
            self.assertEqual(r2["action"], "DEPLOY_BEARISH")
            mock_dep.assert_called_once()
            self.assertEqual(st30.get_setting("wait_for_flip_from_regime", "", self.db_path), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
