# 📘 PRODUCT DEVELOPMENT & RULEBOOK — SUPERTREND 30 MINUTE (CHEENNA)
> **System:** Zerodha Option Selling Engine (`Port 9007` — HostAsia VPS `5.75.250.104`)  
> **Tab / Page Name:** `⚡ SuperTrend 30 Minute (Cheenna)` (`Cheenna 30 Minute`)  
> **Document Type:** Product Development Specification & Locked Strategy Rulebook (Pre-Coding Blueprint)  
> **Date:** `24-Dec-2026` | **Status:** `DRAFT FOR APPROVAL (NO CODE WRITTEN YET)`

---

## 1. EXECUTIVE SUMMARY & PRODUCT GOAL

**SuperTrend 30 Minute (Cheenna)** is an isolated, positional **Monthly NIFTY Option Selling Spread Engine** designed for Zerodha (`XK7125`) with:
- **Dedicated Dashboard Tab (`Port 9007`)** completely separated from `M1–M3`, `OS1–OS5`, `W1`, `Intraday 09:30`, `MACD 1H`, and `Option Buying (9008)`.
- **30-Minute Closed-Candle SuperTrend `(8, 3.2)`** trend engine.
- **`0.20–0.30` Delta & `~2%` OTM Strike Selection** with compulsory protective **Hedge** (zero naked selling).
- **Strict `+25%` Short-Premium Stop-Loss (Book & Stop)** with dual re-entry logic (**Signal Flip** OR **Same-Price Cut**).
- **Monthly Expiry (`T+1` / `T+2`) with `15th`-of-Month New-Trade Roll Law** (running trades are NEVER force-rolled; only new trades on/after the `15th` use Next Month).
- **100% Bidirectional Zero-Clash Protection (`contract_guard.py`)** across all other engines.

---

## 2. THE 10 CORE LAWS (RULEBOOK SPECIFICATION)

1. **Law 1 — Dedicated Page & Isolated Database:**
   - New standalone Streamlit tab in `app.py`: **`⚡ SuperTrend 30 Minute (Cheenna)`**.
   - Isolated SQLite tables (`st30_positions`, `st30_settings`, `st30_pulses`) in `zerodha_trader.db` (or dedicated DB), so zero state overwrites can occur with any other engine.

2. **Law 2 — Indicator & 30-Minute Closed-Candle Cadence:**
   - **Indicator:** `SuperTrend(period=8, multiplier=3.2)` computed strictly on **30-minute closed NIFTY Spot candles** (`09:45, 10:15, 10:45, 11:15, 11:45, 12:15, 12:45, 13:15, 13:45, 14:15, 14:45, 15:15 IST`).
   - Zero intra-bar signal evaluation for entries/flips; evaluates only after the 30m candle closes.

3. **Law 3 — Directional Spread Mapping:**
   - **`BULLISH` (Green SuperTrend `8/3.2`):** Sell **PUT Spread** (`SHORT PE` + `LONG PE` Hedge).
   - **`BEARISH` (Red SuperTrend `8/3.2`):** Sell **CALL Spread** (`SHORT CE` + `LONG CE` Hedge).

4. **Law 4 — Strike Selection (`0.20–0.30` Delta & `~2%` OTM Distance):**
   - Short strike must satisfy **`0.20 <= |Delta| <= 0.30`** and target **`~2%` OTM** distance from NIFTY Spot (`100`-multiple strikes), avoiding strikes already held by other engines.
   - **Compulsory Protective Armor:** Every short leg is paired with a protective long hedge (`±500` pts or defined spread width). **Zero naked selling.**

5. **Law 5 — Monthly Expiry & `15th`-of-Month No-Force-Rollover Rule:**
   - Base expiry: **Monthly (`T+1` / `T+2`)** (`NRML` positional carry-forward).
   - **Before `15th` (`Day < 15`):** New entries use current target Monthly expiry (`T+1` / `T+2`).
   - **On/After `15th` (`Day >= 15`):**
     - **Existing Running Trade:** Continues undisturbed until its own SL or Signal Flip exit (**NO force rollover**).
     - **Any NEW Trade (`Day >= 15`):** Automatically selects **Next Month (`+1` Monthly)** expiry.

6. **Law 6 — `+25%` Short-Premium Stop-Loss (`Book & Stop`):**
   - Track the exact execution `entry_premium` of the Short leg (`SHORT_ENTRY_PRICE`).
   - If live Short leg LTP reaches **`>= entry_premium × 1.25` (`+25%` loss on sold premium)**:
     - Immediately **Book SL & Stop the Trade** (Buy-to-Cover Short FIRST $\rightarrow$ Sell Hedge SECOND) and move to **`CASH` / `FLAT_SL_STOPPED`**.
     - Record `sl_exit_spot` / `sl_exit_premium` and `sl_regime` for re-entry tracking.

7. **Law 7 — Post-SL Re-Entry Rule (2 Trigger Conditions Only):**
   - After a `+25%` SL exit puts the engine in `CASH`, a new trade is allowed **ONLY** when one of these two conditions occurs on a 30-min closed check:
     1. **Signal Flip:** `SuperTrend(8, 3.2)` flips to the opposite direction (`BULLISH ↔ BEARISH`), **OR**
     2. **Same-Price Cut (Recovery):** While SuperTrend remains in the same direction, price/premium cuts back across the **previous entry reference price** cleanly.

8. **Law 8 — Trend Flip While Active:**
   - If a spread is `ACTIVE` (SL not hit) and a 30-min closed candle flips `SuperTrend(8, 3.2)`:
     - Close existing spread cleanly (Cover Short FIRST $\rightarrow$ Sell Hedge SECOND) and immediately deploy the opposite-direction spread (Buy Hedge FIRST $\rightarrow$ Sell Short SECOND).

9. **Law 9 — Zero-Clash Shield (`contract_guard.py`) & Margin Protection:**
   - Before placing any order, `contract_guard.py` checks `(strike, option_type, expiry)` against **`M1–M3`, `OS1–OS5`, `W1`, `Intraday 09:30`, `MACD 1H`, and `Option Buying (9008)`**.
   - If a clash is detected, automatically picks the next non-clashing `0.20–0.30` Delta strike or aborts safely.
   - **Order Execution:** Marketable `LIMIT` Chaser only (100% ban on plain `MARKET` orders). **Entry:** Buy Hedge FIRST $\rightarrow$ Sell Short SECOND. **Exit:** Cover Short FIRST $\rightarrow$ Sell Hedge SECOND.

10. **Law 10 — Safe Sister Defaults & 3-State Broker Truth:**
    - Default state on deploy: `st30_active = OFF`, `lots = 1` (`65 Qty`), max `1` open spread at a time.
    - Broker Ground Truth (`kite.positions()['net']`) uses 3-state reconciliation (`SHORT` / `FLAT` / `UNKNOWN` $\rightarrow$ fail-safe NO-OP).

---

## 3. PLANNED ARCHITECTURE & INTEGRATION HOOKS (POST-APPROVAL)

| Component | Planned File / Hook | Responsibility |
|---|---|---|
| **Core Engine** | `st30_cheenna_engine.py` | DB init, 30m Kite candle fetch, `SuperTrend(8, 3.2)`, `0.20–0.30` Delta + `2%` OTM selector, `+25%` SL monitor, Dual Re-Entry (`Flip` / `Same-Price Cut`), Spread execution, `render_st30_cockpit()` UI |
| **Collision Guard** | `contract_guard.py` | Expose `get_st30_open_contracts()` & `get_foreign_contracts_for_st30()` across all 6 sibling engines |
| **Scheduler** | `main.py` | Continuous `+25%` SL monitor + 30-min closed-candle pulse trigger (`09:45..15:15 IST`) |
| **Dashboard UI** | `app.py` | Add new tab **`⚡ SuperTrend 30 Minute (Cheenna)`** |
| **Unit Tests** | `test_st30_cheenna_engine.py` | Full offline suite: `ST(8,3.2)` math, `0.20–0.30` delta, `15th` no-force-rollover, `+25%` SL book-and-stop, Flip & Same-Price re-entry, Zero-Clash guard, Hedge-First / Cover-First ordering |

---

## 4. FINAL PRE-CODING SIGN-OFF CHECKLIST

Before writing code under Gurjas's Lego Protocol, confirm:
1. **`"2% door"`:** Confirmed as `~2%` OTM from Spot (alongside `0.20–0.30` Delta) + `500`-pt Hedge?
2. **Monthly Base:** `T+1` Monthly (`15th` ke baad Next Month for new trades only)?
3. **Approval:** Reply **"Approve Coding"** to start implementation + tests + VPS deployment.
