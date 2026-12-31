"""
test_intraday_v95_weekly_entry_anchor.py — Unit Tests for Intraday 09:30 V9.5 Upgrade
"""
import datetime
import os
import unittest
from unittest.mock import patch

import pytz

os.environ["TESTING"] = "1"
import intraday_naked_db as idb
import intraday_naked_engine as ine

IST = pytz.timezone("Asia/Kolkata")


class TestIntradayV95WeeklyEntryAnchor(unittest.TestCase):
    def setUp(self):
        dbp = idb.get_db_path()
        if os.path.exists(dbp):
            try:
                os.remove(dbp)
            except OSError:
                pass
        idb.init_db()
        for k, v in {
            "profit_target_pct": "15.0",
            "hedge_dist": "500",
            "expiry_mode": "NEXT_WEEK_WEEKLY",
            "entry_anchor_mode": "ON",
            "allow_itm_otm_near_200": "ON",
            "band_min": "130.0",
            "band_max": "270.0",
            "target_premium": "200.0",
        }.items():
            idb.set_setting(k, v)

    def tearDown(self):
        dbp = idb.get_db_path()
        if os.path.exists(dbp):
            try:
                os.remove(dbp)
            except OSError:
                pass

    def test_01_v95_defaults(self):
        cfg = idb.get_all_settings()
        self.assertEqual(cfg["profit_target_pct"], "15.0")
        self.assertEqual(cfg["hedge_dist"], "500")
        self.assertEqual(cfg["expiry_mode"], "NEXT_WEEK_WEEKLY")
        self.assertEqual(cfg["entry_anchor_mode"], "ON")
        self.assertEqual(cfg["allow_itm_otm_near_200"], "ON")

    def test_02_next_week_weekly_expiry_picks_2nd_upcoming(self):
        fake_rows = [
            {"expiry": "2026-12-29", "strike": 25300, "option_type": "CE", "token": "1", "tradingsymbol": "A"},
            {"expiry": "2027-01-05", "strike": 25300, "option_type": "CE", "token": "2", "tradingsymbol": "B"},
            {"expiry": "2027-01-12", "strike": 25300, "option_type": "CE", "token": "3", "tradingsymbol": "C"},
        ]
        with patch.object(ine, "_load_nifty_option_rows", return_value=fake_rows):
            exp = ine.get_target_monthly_expiry(datetime.date(2026, 12, 29))
            self.assertEqual(exp, "2027-01-12")

    def test_03_near_200_allows_itm_or_otm(self):
        fake_rows = [
            {"expiry": "2027-01-12", "strike": 25200, "option_type": "CE", "token": "T25200", "tradingsymbol": "NIFTY25200CE"},
            {"expiry": "2027-01-12", "strike": 25400, "option_type": "CE", "token": "T25400", "tradingsymbol": "NIFTY25400CE"},
            {"expiry": "2027-01-12", "strike": 25700, "option_type": "CE", "token": "T25700", "tradingsymbol": "NIFTY25700CE"},
        ]
        ltps = {"T25200": 202.0, "T25400": 110.0, "T25700": 35.0}
        cand = ine._resolve_candidate_for_side(
            "CE", "2027-01-12", 25350.0, fake_rows, ltps, set(), 130.0, 270.0, 80.0, True, 500, target_premium=200.0
        )
        self.assertIsNotNone(cand)
        self.assertEqual(cand["strike"], 25200)  # ITM CE closest to Rs 200
        self.assertEqual(cand["hedge_strike"], 25700)  # 500-pt hedge

    def test_04_entry_anchor_exits_above_entry_price_not_0930(self):
        now = datetime.datetime(2026, 12, 29, 9, 40, 15, tzinfo=IST)
        idb.set_many_state({
            "trade_date": "2026-12-29",
            "last_reset_date": "2026-12-29",
            "daily_armed": "ON",
            "day_locked": "NO",
            "target_expiry": "2027-01-12",
            "ce_strike": "25400", "ce_token": "TC", "ce_sym": "NIFTY25400CE",
            "ce_anchor_0930": "210.0", "ce_state": "SHORT", "ce_entry_price": "195.0", "ce_qty": "65",
            "ce_hedge_open": "NO",
            "pe_strike": "25200", "pe_token": "TP", "pe_sym": "NIFTY25200PE",
            "pe_anchor_0930": "205.0", "pe_state": "FLAT", "pe_entry_price": "0.0", "pe_qty": "0",
            "pe_hedge_open": "NO",
            "last_eval_slot": "09:35",
        })
        idb.set_setting("use_static_hedge", "OFF")
        # CE LTP = 200.0 (> EntryAnchor 195.0, even though < 09:30 Ref 210.0!) -> MUST EXIT!
        with patch.object(ine.kite_executor, "ensure_logged_in", return_value=True), \
             patch.object(ine, "get_batch_kite_ltps", return_value={"TC": 200.0, "TP": 215.0}), \
             patch.object(ine, "_fetch_closed_5m_bar_close", return_value=0.0), \
             patch.object(ine, "_execute_cover_buy", return_value=-325.0) as mock_cov, \
             patch.object(ine.kite_executor, "get_nifty_spot", return_value=25350.0):
            res = ine.evaluate_cycle(now_dt=now, force_cycle=True)
            mock_cov.assert_called_once()
            self.assertIn("EntryAnchor 195.00", mock_cov.call_args[0][4])
            self.assertEqual(mock_cov.call_args[1].get("set_cooldown_slot"), "09:40")

    def test_05_v96_first_sell_day_anchor_blocks_deadzone_reentry(self):
        now = datetime.datetime(2026, 12, 30, 10, 0, 15, tzinfo=IST)
        idb.set_many_state({
            "trade_date": "2026-12-30", "last_reset_date": "2026-12-30",
            "daily_armed": "ON", "day_locked": "NO", "target_expiry": "2027-01-12",
            "ce_strike": "25600", "ce_token": "TC", "ce_sym": "NIFTY25600CE",
            "ce_anchor_0930": "188.9", "ce_first_sell_anchor": "0.0", "ce_state": "FLAT",
            "pe_strike": "25500", "pe_token": "TP", "pe_sym": "NIFTY25500PE",
            "pe_anchor_0930": "196.4", "pe_first_sell_anchor": "180.30", "pe_state": "FLAT",
            "last_eval_slot": "09:55",
        })
        idb.set_setting("use_static_hedge", "OFF")
        # PE LTP 191.30 < 09:30 Ref 196.40, BUT > locked FirstSellAnchor 180.30 -> MUST STAY FLAT!
        with patch.object(ine.kite_executor, "ensure_logged_in", return_value=True), \
             patch.object(ine, "get_batch_kite_ltps", return_value={"TC": 195.0, "TP": 191.30}), \
             patch.object(ine, "_fetch_closed_5m_bar_close", return_value=0.0), \
             patch.object(ine, "_execute_short_sell") as mock_sell, \
             patch.object(ine.kite_executor, "get_nifty_spot", return_value=25400.0):
            ine.evaluate_cycle(now_dt=now, force_cycle=True)
            mock_sell.assert_not_called()

    def test_06_v96_first_sell_anchor_never_overwritten_on_reentry(self):
        now = datetime.datetime(2026, 12, 30, 9, 35, 15, tzinfo=IST)
        idb.set_many_state({
            "trade_date": "2026-12-30", "last_reset_date": "2026-12-30",
            "daily_armed": "ON", "day_locked": "NO", "target_expiry": "2027-01-12",
            "ce_strike": "25600", "ce_token": "TC", "ce_sym": "NIFTY25600CE", "ce_state": "FLAT",
            "pe_strike": "25500", "pe_token": "TP", "pe_sym": "NIFTY25500PE",
            "pe_anchor_0930": "196.4", "pe_first_sell_anchor": "0.0", "pe_state": "FLAT",
        })
        idb.set_setting("use_static_hedge", "OFF")
        with patch.object(ine.kite_executor, "ensure_logged_in", return_value=True), \
             patch.object(ine, "_is_broker_wing_flat", return_value=(True, "OK")), \
             patch.object(ine.kite_executor, "execute_sell_and_confirm", return_value=("ORD1", True)), \
             patch.object(ine.kite_executor, "get_order_fill_price", side_effect=[180.30, 175.00]):
            self.assertTrue(ine._execute_short_sell("pe", idb.get_all_state(), 65, 180.30, "First sell", now))
            self.assertEqual(idb.get_state("pe_first_sell_anchor"), "180.3")
            idb.set_state("pe_state", "FLAT")
            self.assertTrue(ine._execute_short_sell("pe", idb.get_all_state(), 65, 175.00, "Re-entry", now))
            self.assertEqual(idb.get_state("pe_entry_price"), "175.0")
            self.assertEqual(idb.get_state("pe_first_sell_anchor"), "180.3")

    def test_07_v96_fallback_floor_zero(self):
        cfg = idb.get_all_settings()
        self.assertEqual(cfg["fallback_floor"], "0.0")
        self.assertEqual(cfg["first_sell_anchor_mode"], "ON")
        self.assertEqual(cfg["max_trades_per_side"], "3")
        self.assertEqual(cfg["entry_buffer"], "2.0")
        self.assertEqual(cfg["exit_buffer"], "2.0")

    def test_08_v97_per_side_max_3_cap_blocks_4th_but_allows_other_side(self):
        now = datetime.datetime(2026, 12, 31, 11, 5, 15, tzinfo=IST)
        idb.set_many_state({
            "trade_date": "2026-12-31", "last_reset_date": "2026-12-31",
            "daily_armed": "ON", "day_locked": "NO", "target_expiry": "2027-01-12",
            "ce_strike": "25300", "ce_token": "TC", "ce_sym": "NIFTY25300CE",
            "ce_anchor_0930": "183.0", "ce_first_sell_anchor": "164.0", "ce_state": "FLAT", "ce_trades_today": "1",
            "pe_strike": "25200", "pe_token": "TP", "pe_sym": "NIFTY25200PE",
            "pe_anchor_0930": "221.0", "pe_first_sell_anchor": "222.0", "pe_state": "FLAT", "pe_trades_today": "3",
            "last_eval_slot": "11:00",
        })
        idb.set_setting("use_static_hedge", "OFF")
        # PE is at 200 (< 220) but already has 3 trades -> MUST be blocked; CE is at 150 (< 162) with 1 trade -> SELL CE!
        with patch.object(ine.kite_executor, "ensure_logged_in", return_value=True), \
             patch.object(ine, "get_batch_kite_ltps", return_value={"TC": 150.0, "TP": 200.0}), \
             patch.object(ine, "_fetch_closed_5m_bar_close", return_value=0.0), \
             patch.object(ine, "_execute_short_sell", return_value=True) as mock_sell, \
             patch.object(ine.kite_executor, "get_nifty_spot", return_value=25250.0):
            ine.evaluate_cycle(now_dt=now, force_cycle=True)
            mock_sell.assert_called_once()
            self.assertEqual(mock_sell.call_args[0][0], "ce")

    def test_09_v97_buffer_2_rs_prevents_small_whipsaw_exit_and_entry(self):
        now = datetime.datetime(2026, 12, 31, 11, 10, 15, tzinfo=IST)
        idb.set_many_state({
            "trade_date": "2026-12-31", "last_reset_date": "2026-12-31",
            "daily_armed": "ON", "day_locked": "NO", "target_expiry": "2027-01-12",
            "ce_strike": "25300", "ce_token": "TC", "ce_sym": "NIFTY25300CE",
            "ce_anchor_0930": "183.0", "ce_first_sell_anchor": "164.0", "ce_state": "FLAT", "ce_trades_today": "1",
            "pe_strike": "25200", "pe_token": "TP", "pe_sym": "NIFTY25200PE",
            "pe_anchor_0930": "221.0", "pe_first_sell_anchor": "200.0", "pe_state": "SHORT", "pe_entry_price": "200.0", "pe_qty": "65", "pe_trades_today": "1",
            "last_eval_slot": "11:05",
        })
        idb.set_setting("use_static_hedge", "OFF")
        # PE LTP = 201.50 (only +1.50 above 200.0, within Rs 2.0 exit buffer) -> MUST NOT EXIT!
        with patch.object(ine.kite_executor, "ensure_logged_in", return_value=True), \
             patch.object(ine, "get_batch_kite_ltps", return_value={"TC": 180.0, "TP": 201.50}), \
             patch.object(ine, "_fetch_closed_5m_bar_close", return_value=0.0), \
             patch.object(ine, "_execute_cover_buy") as mock_cov, \
             patch.object(ine.kite_executor, "get_nifty_spot", return_value=25250.0):
            ine.evaluate_cycle(now_dt=now, force_cycle=True)
            mock_cov.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
