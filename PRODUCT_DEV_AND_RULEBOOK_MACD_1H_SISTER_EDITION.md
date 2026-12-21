# 📊 NIFTY 1-HOUR MACD `(9, 21, 7)` FAR-MONTH `x500` SPREAD ENGINE — MASTER BLUEPRINT, RULEBOOK & PRODUCT DEVELOPMENT FILE (V9.5 SISTER EDITION)

> **Target Platform (Sister):** Zerodha Kite Option Selling Dashboard (`Port 9007` / `localhost:9007`) — New Dedicated Page  
> **Reference Parity:** **HDFC Sky (`Port 9004`, `macd_far_engine.py` V9.5 live-verified `14/14`)** ↔ **Zerodha Kite (`macd_far_engine.py` V9.5 Zerodha Edition)**  
> **Prepared On:** `2026-12-21 20:50:00 IST`  
> **Default Safety Posture:** **`macd_far_active = OFF`**, **`lots = 1` (`65 Qty`)**, **`expiry_month_mode = T+2` + Day `>= 15` Roll + Option B Liquid Fallback**, **`x500` Grid Only**, **`|Δ| >= 0.35` Floor**, **Zero-Clash `contract_guard`**

---

## 📌 HOW TO USE THIS PACKAGE (FOR SISTER & GOOGLE GEMINI ANTIGRAVITY IDE)

1. **Unzip** `ZERODHA_MACD_1H_FAR_MONTH_SISTER_PACKAGE.zip`.
2. Open your existing **Zerodha Option Selling** folder in **Google Gemini Antigravity IDE**.
3. Give Antigravity IDE [`ANTIGRAVITY_IDE_START_HERE.md`](ANTIGRAVITY_IDE_START_HERE.md) + this file (`PRODUCT_DEV_AND_RULEBOOK_MACD_1H_SISTER_EDITION.md`) + the 3 Zerodha-ready Python modules (`macd_far_engine.py`, `contract_guard.py`, `test_macd_far_engine_zerodha.py`).
4. Paste the prompt inside `ANTIGRAVITY_IDE_START_HERE.md` so Antigravity adds the **new MACD 1-Hour page** to your Zerodha dashboard, wires the cross-engine guards and `main.py` hourly pulse hook, keeps `macd_far_active = OFF` & `lots = 1` by default, and runs all tests!

---

# PART A — COMPLETE RULEBOOK (STEP-BY-STEP: WHAT TO DO, WHAT NOT TO DO, HOW IT WORKS)

## 1. THE 12 NON-NEGOTIABLE CORE LAWS

| Rule # | Law | Exact Mathematical / Operational Specification |
|---|---|---|
| **R-01** | **Underlying & Timeframe** | **NIFTY 50 Index** only, **1-Hour (`60minute`) closed candles ONLY**. Currently forming candle is strictly excluded (`candle_start + 60m <= now_ist`) — zero live repaint. |
| **R-02** | **Indicator Formula** | **MACD `(9, 21, 7)`**: `MACD = EMA(9, Close) - EMA(21, Close)`; `Signal = EMA(7, MACD)`; `Hist = MACD - Signal`. `MACD > Signal` $\implies$ **BULLISH** (Sell Put Spread); `MACD < Signal` $\implies$ **BEARISH** (Sell Call Spread). |
| **R-03** | **Hourly Pulse Cadence** | Evaluates **6 times/day** right after each NSE 1H candle closes: **`10:15`, `11:15`, `12:15`, `13:15`, `14:15`, `15:15 IST`** (`5-min` window each, deduplicated to max `1` evaluation per pulse). Staleness guard waits (`WAITING`) if the latest closed 1H bar is not ready yet. |
| **R-04** | **Trigger Candle & Close-Only Stop** | Most recent **MACD crossover candle** is the **Trigger Candle**. Its `High` and `Low` define the stop boundary:<br>• **BULLISH (Put Spread):** Safe while `1H Close >= trigger_low`. Stop triggers ONLY if `1H Close < trigger_low`.<br>• **BEARISH (Call Spread):** Safe while `1H Close <= trigger_high`. Stop triggers ONLY if `1H Close > trigger_high`.<br>• **Close-only rule:** Intra-candle wicks (`High`/`Low`) never trigger stop-outs. |
| **R-05** | **Breach, Flip & Recovery State Machine** | • **`ACTIVE` + MACD Flip:** Close old spread $\rightarrow$ immediately deploy opposite spread with new crossover candle as trigger.<br>• **`ACTIVE` + Trigger Breach (No Flip):** Close spread (`FLAT_TRIGGER_BREACH`), sit in **CASH**.<br>• **`FLAT_TRIGGER_BREACH` + Same Regime Recovery:** When a later `1H Close` closes back inside trigger range (`>= trigger_low` for Bullish, `<= trigger_high` for Bearish), **re-enter same direction**, and that **recovery candle becomes the NEW Trigger Candle** (its `High`/`Low` becomes the new stop!).<br>• **Idle Standby (`STANDBY_TRIGGER_BREACH`):** If flat and current `1H Close` is already outside trigger range, wait in CASH until recovery or flip. |
| **R-06** | **Positional Carry-Forward** | **No intraday square-off.** Spreads carry overnight (`NRML` on Zerodha) until trigger breach, MACD flip, or manual square-off. |
| **R-07** | **Expiry Rule (`T+2` + `15th` Roll + Option B Fallback)** | • **Current Month (`T+0`) is NEVER traded** (fail-closed if only T+0 exists).<br>• Base target = **`T+2`** (3rd distinct future monthly expiry).<br>• **`15th`-of-Month Roll (`expiry_day15_roll = ON`):** On/after calendar day `>= 15`, fresh entries roll **`+1` month ahead** (`T+3`). An already-open spread keeps its original expiry mid-trade.<br>• **Option B Liquid-Chain Fallback:** If the rolled target (e.g., sparse `1500`-step quarterly contract) lacks a valid `x500` `±500` pair meeting `|Δ| >= 0.35`, automatically fall back to the nearest listed non-current monthly expiry that has a valid pair (with UI warning & log). |
| **R-08** | **Strike Grid (`500`-Multiples Only)** | Strictly **`strike % 500 == 0`** (`25000`, `25500`, `26000`, `26500`...). **`100`-multiples are NEVER allowed.** Protective hedge is strictly **`±500` points** same expiry & same option type (`PE - 500` for Bull Put, `CE + 500` for Bear Call). |
| **R-09** | **Delta Floor (`|Δ| >= 0.35` Hard Floor)** | Black-Scholes `|Delta|` (`IV=0.14`, `r=0.065`, `DTE`). Evaluates `x500` strikes in `Spot ± 3500`, strictly keeping ONLY strikes with **`|Δ| >= 0.35`** (never below `0.35`), and picks the qualifying strike **closest to `0.35`** whose `±500` hedge also has a valid listed token. Fails closed (`delta_ok = False` / `tokens_ok = False`) if none qualifies. |
| **R-10** | **1-Lot Starter & 1-Spread Cap** | Defaults to **`lots = 1` (`65 Qty`)** and **`macd_far_active = OFF`**. Strictly **1 active spread** at a time (no stacking, no averaging). |
| **R-11** | **Margin-Safe Order Sequencing (Zero Naked)** | • **Entry:** **BUY Hedge FIRST** (confirm `COMPLETE`) $\rightarrow$ **SELL Short SECOND**. If Hedge fails $\rightarrow$ abort Short. If Short fails after Hedge fills $\rightarrow$ **immediately sell back Hedge** (`Zero Orphan`).<br>• **Exit:** **BUY-to-cover Short FIRST** (confirm `COMPLETE`) $\rightarrow$ **SELL Hedge SECOND**. If Short cover fails $\rightarrow$ **REFUSE to sell Hedge** (fail-closed; position stays `ACTIVE`). |
| **R-12** | **Bidirectional Zero-Collision Guard (`contract_guard.py`)** | Before any entry/flip, both short & hedge `(strike, opt_type, expiry)` are checked against **M1–M3, OS1–OS5, W1, Intraday 09:30, and Buying Desk**; fails closed on overlap or unreadable DB. Reciprocal guards in `block_manager.py`, `os_engine.py`, `weekly_st_engine.py`, and `intraday_naked_engine.py` exclude `ACTIVE` MACD legs. |

---

## 2. CHRONOLOGICAL WORKFLOW (HOW IT RUNS AUTOMATICALLY)

1. **Before `10:15 IST` (and between hours):** Engine sleeps silently (except UI live MTM monitoring).
2. **At `10:15`, `11:15`, `12:15`, `13:15`, `14:15`, `15:15 IST` (`5-min` pulse window):**
   - `main.py` checks `last_m_pulse_{tag}_{today_str}` so each hourly pulse fires **only once**.
   - `evaluate_macd_far_pulse()` fetches closed `60minute` NIFTY 50 candles (`kite.historical_data(256265, ..., "60minute")`).
   - Verifies staleness (`last_candle_time + 60m >= expected_close`).
   - Evaluates MACD `(9, 21, 7)` regime (`BULLISH` vs `BEARISH`) and compares closed candle `Close` against active/trigger `trigger_high` / `trigger_low`.
   - Executes state transition (`DEPLOY`, `HOLD_ACTIVE`, `FLIP_TO_*`, `TRIGGER_BREACH_EXIT`, `RE_ENTER_*`, `WAIT_IN_CASH`, or `STANDBY_TRIGGER_BREACH`) and writes full telemetry to `macd_far_pulses` and `macd_far_positions`.

---

## 3. OPERATOR PLAYBOOK — WHAT TO DO vs WHAT NOT TO DO

### ✅ WHAT YOU SHOULD DO
1. **Start Safe (`OFF` + `1 Lot`):** Keep `macd_far_active = OFF` and `lots = 1 (65 Qty)` until you preview the live candidate strikes, delta (`>= 0.35`), expiry (`T+2` / rolled / Option B), and net credit (`> 0`).
2. **Check Login & Margin Every Morning (`09:00–10:00 IST`):** Ensure Zerodha Kite is `🟢 CONNECTED` and free margin covers a `500-pt` positional NIFTY `NRML` spread (`~₹55,000–₹75,000` per lot + buffer).
3. **Inspect Foreign Positions Before Arming:** Verify the **Collision Guard** passes cleanly against your running `M1–M3`, `OS`, `W1`, `Intraday 09:30`, and `Option Buying` trades.
4. **Use Dashboard Controls Only:** Use `🚀 Deploy Spread Now`, `🔄 Trigger Pulse Audit Now`, or `🚪 Square Off Spread Cleanly` on the UI so DB state and Zerodha terminal stay 100% synced.
5. **Slow Scaling Only After Track Record:** Stay at **`1 Lot` (`65 Qty`)** for at least `1` full monthly cycle / proven net positive P&L before increasing `Lots` (only while `FLAT`).

### ❌ WHAT YOU MUST NEVER DO
1. **NEVER reverse order sequence manually** (never sell short before buying the `500-pt` hedge, and never sell the hedge before covering the short!).
2. **NEVER force Current Month (`T+0`) expiry** or **100-multiple strikes** in MACD — `T+0` and `100`-strikes belong to Intraday/M-Units/Buying.
3. **NEVER manually delete or edit an `ACTIVE` row in `macd_far_positions`** while live contracts exist on Zerodha Kite.
4. **NEVER change `Lots`, `Expiry Mode`, or `MACD periods` mid-trade** while a spread is `ACTIVE`.
5. **NEVER exit on intra-hour wicks manually** expecting the engine to ignore them — the strategy is strictly **1H Candle Close-Only** (`10:15..15:15`).
6. **NEVER bypass the `contract_guard` clash block** if another engine (`M1`, `OS`, `W1`, `Intraday`, `Buying`) already holds that `(strike, opt_type, expiry)`.

---

## 4. ZERODHA ↔ HDFC PARITY MATRIX (VERIFIED ACROSS BOTH PLATFORMS)

| Component | HDFC Sky (`Port 9004`, Live `V9.5`) | Zerodha Kite (`Sister Edition V9.5`) |
|---|---|---|
| **Strategy Engine** | `macd_far_engine.py` (`14/14` pytest passed) | `macd_far_engine.py` (ported to `kite_executor`, `15/15` pytest passed) |
| **Signal Data** | Cross-imports Mother Zerodha Kite `60minute` -> CSV cache -> `yfinance` | Native `kite_executor.kite.historical_data(256265, "60minute")` -> CSV cache -> `yfinance` |
| **Security Master** | `hdfc_executor._load_security_master()` (`list[dict]`) | `kite_executor._load_security_master()` (`pd.DataFrame` + `list[dict]` safe adapter) |
| **Order Product** | `hdfc_executor` positional (`OVERNIGHT`) | `kite_executor` positional (`product="NRML"` + Marketable `LIMIT` + AMO/Holiday guard) |
| **Token Lookup Fix** | `search_option_symbol(expiry=...)` fixed in `hdfc_executor.py` | Calls `expiry_date=expiry` safely + Part B fixes `kite_executor.py` `expiry=` alias too |
| **Cross-Engine Guard** | `contract_guard.py` (`hdfc_trader.db`, `hdfc_intraday_naked.db`, `hdfc_buying.db`) | `contract_guard.py` (`zerodha_trader.db`, `zerodha_intraday_naked.db`, `zerodha_buying.db`) |
| **Default State** | `macd_far_active = OFF`, `lots = 1`, `T+2`, `day>=15 roll = ON`, `Option B = ON` | `macd_far_active = OFF`, `lots = 1`, `T+2`, `day>=15 roll = ON`, `Option B = ON` |

---

# PART B — PRODUCT DEVELOPMENT SPECIFICATION (ANTIGRAVITY IDE INTEGRATION BLUEPRINT)

## 1. FILE INVENTORY (INCLUDED IN `ZERODHA_MACD_1H_FAR_MONTH_SISTER_PACKAGE.zip`)

| File | Role |
|---|---|
| `PRODUCT_DEV_AND_RULEBOOK_MACD_1H_SISTER_EDITION.md` | This complete Blueprint, Rulebook & Product Development Spec |
| `ANTIGRAVITY_IDE_START_HERE.md` | Copy-paste prompt & checklist for Sister's Google Gemini Antigravity IDE |
| `macd_far_engine.py` | Complete Zerodha-native 1H MACD `(9,21,7)` Far-Month V9.5 Engine + Streamlit Cockpit |
| `contract_guard.py` | Bidirectional Zero-Clash Collision Guard (`zerodha_trader.db` + `zerodha_intraday_naked.db` + `zerodha_buying.db`) |
| `test_macd_far_engine_zerodha.py` | Offline 15-test unit/regression suite (`TESTING=1`, isolated `test_zerodha_macd.db`) |

---

## 2. SQLITE SCHEMA (INSIDE `zerodha_trader.db`)

Three dedicated tables created cleanly by `init_macd_far_db()` (zero impact on existing `blocks`, `strikes`, `weekly_st_positions`, `settings` tables):
1. **`macd_far_positions`**: `id`, `symbol`, `regime`, `state` (`ACTIVE`, `FLAT_TRIGGER_BREACH`, `CLOSED`), `anchor_line`, `trigger_high`, `trigger_low`, `trigger_time`, `timeframe='1H'`, `expiry`, `short_strike`, `short_opt_type`, `short_token`, `short_sym`, `short_entry_price`, `short_exit_price`, `hedge_strike`, `hedge_opt_type`, `hedge_token`, `hedge_sym`, `hedge_entry_price`, `hedge_exit_price`, `quantity`, `net_credit`, `pnl_realized`, `created_at`, `closed_at`, `exit_reason`.
2. **`macd_far_pulses`**: `id`, `pulse_time`, `spot_price`, `macd_val`, `signal_val`, `hist_val`, `regime`, `state`, `anchor_line`, `trigger_high`, `trigger_low`, `action_taken`, `remarks`.
3. **`macd_far_settings`**: `macd_far_active='OFF'`, `lots='1'`, `fast_period='9'`, `slow_period='21'`, `signal_period='7'`, `target_delta='0.35'`, `spread_width='500'`, `slippage_buffer_pct='3.0'`, `expiry_day15_roll='ON'`, `expiry_month_mode='T+2'`.

---

## 3. EXACT 7 INTEGRATION HOOKS IN SISTER'S EXISTING ZERODHA REPO

Antigravity IDE must inspect Sister's existing Zerodha codebase and wire these **7 minimal hooks**:

### Hook 1: New Dashboard Page in `app.py`
- Add `"📊 MACD 1H Far-Month (NIFTY)"` to `NAV_VIEWS` (or `st.tabs` if using tab layout).
- Add a read-only summary row in `render_overview_matrix(portfolio)` + 1-click jump button.
- Route the view to:
  ```python
  import macd_far_engine as mfe
  mfe.render_macd_far_cockpit(portfolio)
  ```

### Hook 2: Hourly Pulse Watchdog & Wake-Up in `main.py`
1. In the wake-up check at the top of the `while True:` loop, include:
   ```python
   macd_active = False
   try:
       import macd_far_engine as _mfe_wake
       macd_active = _mfe_wake.get_setting("macd_far_active", "OFF").upper() == "ON"
   except Exception:
       macd_active = False
   ```
   Do not sleep-skip the loop when `macd_active` is `True`.
2. Add **`E1-e` MACD 1-Hour Pulse Watchdog** inside the trading-day loop:
   ```python
   try:
       import macd_far_engine as mfe
       in_m_pulse, m_pulse_desc = mfe.is_pulse_time()
       if in_m_pulse:
           pulse_tag = m_pulse_desc.split("(")[0].strip().replace(" ", "_")
           last_m_pulse_key = f"last_m_pulse_{pulse_tag}_{today_str}"
           if db.get(last_m_pulse_key, "") != today_str:
               utils.log(f"⏰ MACD 1-Hour Pulse Watchdog Triggered: {m_pulse_desc}...", "M_PULSE")
               m_res = mfe.evaluate_macd_far_pulse(force_pulse=False)
               utils.log(f"MACD 1-Hour Pulse result: {m_res.get('message', 'Complete')}", "M_PULSE")
               if m_res.get("status") in ("COMPLETED", "SKIPPED"):
                   db.set(last_m_pulse_key, today_str)
   except Exception as m_err:
       utils.log(f"Error in MACD 1-Hour Pulse watchdog: {m_err}", "ERROR")
   ```

### Hook 3: `kite_executor.py` `search_option_symbol(expiry=...)` Alias Fix
In `kite_executor.py` (`search_option_symbol`), update the `if` branch so `expiry=` works alongside `strike_price=` / `option_type=`:
```python
if "expiry_date" in kwargs or "expiry" in kwargs or "strike_price" in kwargs or "option_type" in kwargs:
    expiry_date  = kwargs.get("expiry_date") or kwargs.get("expiry")
    strike_price = kwargs.get("strike_price")
    option_type  = kwargs.get("option_type")
    symbol       = kwargs.get("symbol", "NIFTY")
```

### Hook 4: Reciprocal Guard in `block_manager.py` (M-Units & Super Sukhoi)
1. In `block_manager.py`, add `_get_macd_open_contracts_guard()` calling `contract_guard.get_macd_open_contracts(cfg.DB_PATH)`.
2. In `inspect_m_unit_candidates()`, exclude any `(strike, opt_type)` matching `ACTIVE` MACD contracts on `aligned_exp` (fail-closed if `_macd_errs`).
3. In `execute_strike()`, block pre-order release if `(sell_strike, opt_type, exp)` or linked hedge overlaps an `ACTIVE` MACD leg.

### Hook 5: Reciprocal Guard in `os_engine.py`
Inside `get_occupied_strikes(expiry_date)`, include strikes from `contract_guard.get_macd_open_contracts(cfg.DB_PATH)` matching `norm_exp`.

### Hook 6: Reciprocal Guard in `weekly_st_engine.py`
Inside `_scan_expiry()`, skip any `(strike, opt_type)` matching `contract_guard.get_macd_open_contracts(cfg.DB_PATH)` for `expiry_to_scan`.

### Hook 7: Reciprocal Guard in `intraday_naked_engine.py`
Inside `build_collision_blacklist(target_expiry)`, include `(short_strike, opt_type, expiry)` and `(hedge_strike, opt_type, expiry)` from `contract_guard.get_macd_open_contracts(cfg.DB_PATH)`!

---

## 4. VERIFICATION & GO-LIVE CHECKLIST

1. Run `python -m py_compile macd_far_engine.py contract_guard.py app.py main.py block_manager.py os_engine.py weekly_st_engine.py intraday_naked_engine.py kite_executor.py`.
2. Run `$env:TESTING="1"; python -m pytest test_macd_far_engine_zerodha.py -v` — must pass **`15/15`**.
3. Run Sister's existing tests (`test_weekly_st_engine.py`, `test_os_engine.py`, `test_intraday_0930_short_zerodha.py`, `test_v5_broker_ground_truth_and_sentinel.py`).
4. Clean `__pycache__/`, restart both engine & dashboard, confirm `macd_far_active = OFF`, `lots = 1`, verify Candidate Preview shows `T+2` / Option B liquid expiry with valid tokens & `|Δ| >= 0.35`, then arm manually when ready!
