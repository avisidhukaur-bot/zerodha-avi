# ⚡ PRODUCT DEVELOPMENT & COMPLETE RULEBOOK — BHARAT OPTION BUYING ENGINE (`NSL v6.6`)

> **Target System:** Zerodha Kite Autonomous Option Buying Engine (`ZERODHA-OPTION-BUYING`)  
> **Active Production Version:** `v6.6-45PCT-TURBO-ROLLOVER` (`Port 9008` Dashboard / `Port 9016` Engine Lock)  
> **Document Purpose:** Complete Step-by-Step Rulebook, Code Ground-Truth Audit & Cross-Check Specification for Brother's Comparison  
> **Prepared On:** `2026-12-18 16:20 IST` | **Isolation:** `100%` Independent from Option Selling (`Port 9007`)  

---

## 📌 1. SYSTEM IDENTITY, INFRASTRUCTURE & ISOLATION

| Parameter | Exact Production Value (`config.py` / VPS) | Notes |
|---|---|---|
| **Application Name** | `BHARAT OPTION BUYING (NSL v6.6)` | Standalone FastAPI/Streamlit + Python Daemon |
| **Version Tag** | `6.6-45PCT-TURBO-ROLLOVER` | Order Tag: `NSLBUY` (Kite Connect) |
| **Product Type** | `NRML` *(Carry-Forward Overnight Permitted)* | Never places `MIS` or `MARKET` orders |
| **Underlying & Exchange** | `NIFTY` (`NFO-OPT` Options Only) | `LOT_SIZE = 65` |
| **Default / Max Lots** | `DEFAULT_LOTS = 1` \| **`MAX_ALLOWED_LOTS = 5`** | **`HARD_MAX_QTY = 325`** (Currently live at `lots = 2` / `130 Qty`) |
| **Capital Allocation Model** | `BASE_CAPITAL_PER_LOT = ₹30,000` | `~₹11.5k` avg buy margin + `~₹18.5k` cushion per lot |
| **VPS Directory** | `/root/BHARAT-SYSTEMS/ZERODHA-OPTION-BUYING/` | Dedicated Linux systemd services |
| **Systemd Services** | `zerodha_buying_engine.service`, `zerodha_buying_dashboard.service` | Dashboard Port `9008` \| Singleton Socket Lock `9016` |
| **Database** | `zerodha_buying.db` (SQLite WAL mode) | Tables: `system_state`, `trades` (0% shared with `zerodha_trader.db`) |
| **Network Invariant** | `urllib3_conn.HAS_IPV6 = False` (IPv4 only) | Prevents IPv6 broker rejection |

---

## 📋 2. CHRONOLOGICAL STEP-BY-STEP TRADING RULES (BLUEPRINT)

### Step 0: Daily Startup, Auth & Morning Reset (`09:15:00 IST`)
1. **Singleton Lock (`acquire_singleton_lock`)**: Binds `127.0.0.1:9016` to guarantee only ONE engine loop runs at any time.
2. **Kite Auth Sentinel (`kite_auth.py`)**: Checks stored `kite_access_token`; if expired, auto-logs in headlessly using `KITE_USER_ID`, `KITE_PASSWORD`, `KITE_TOTP_KEY`, `KITE_API_KEY`, and `KITE_API_SECRET` from `secrets.txt`.
3. **Trading Session Window (`engine.py`)**: Loops only during **`09:15 – 15:29 IST`** when `algo_running == "ON"`.
4. **Daily Reset (First Cycle After `09:15` on New Date)**:
   - Sets `gate_1045_evaluated = "NO"`, `gate_1315_evaluated = "NO"`, `gate_300_evaluated = "NO"`.
   - Sets `ce_rollover_count = "0"`, `pe_rollover_count = "0"`.
   - Runs `startup_sync(kite)` using the **Triple Long-Only Shield**: verifies every DB-active leg (`ce_active_token` / `pe_active_token`) has `quantity > 0` on Kite; if Kite holds `0` (and no API error), cleans stale DB flags. **Zero auto-adoption** of external/Option-Selling contracts.
5. **NFO Instruments Cache (`market_data.py`)**: Refreshes `nfo_instruments.csv` once daily for `NIFTY` (`NFO-OPT`).

---

### Step 1: Strictly Non-Monthly Weekly Expiry Selection (`get_target_non_monthly_weekly_expiry`)
1. **Master Blueprint / `memory.md` Rule (`NSL v6.1`)**: Strictly avoid **Monthly Expiry** (last expiry of each calendar month, reserved for `M1–M3` and `Intraday 09:30`). Target the **4th week forward (~21–28 DTE)**; if the 4th week itself is Monthly, auto-cascade back to the **3rd week (~14–21 DTE)**.
2. **Actual `market_data.py` Implementation**:
   - Groups all active `NIFTY` `NFO-OPT` expiries (`>= today`) by `(year, month)` and identifies the **last expiry of every month** as `monthly_expiries`.
   - Filters ALL `monthly_expiries` out first (`weekly_non_monthly`).
   - Selects **`weekly_non_monthly[2]`** (`index 2` = 3rd non-monthly weekly expiry; fallback `weekly_non_monthly[-1]`).
   - **Live Math Equivalence & 5-Week Exception:** Whenever a Monthly expiry sits within positions 1–4 (standard 4-week cycle, e.g., **`18-Dec-2026`** where `[22-Dec, 29-Dec(M), 05-Jan, 12-Jan]` selects **`12-Jan-2027` = Pos 4 / 25 DTE**), **`weekly_non_monthly[2]` picks the exact same 4th calendar week (or 3rd if 4th is Monthly)**. Only in a rare **5-weekly** window where Pos 1–4 are all non-monthly does `weekly_non_monthly[2]` pick `Pos 3` (`~18–21 DTE`) instead of `Pos 4` (`~25–28 DTE`).
3. Hard Assertion: `assert target not in monthly_expiries` — guarantees **0% collision** with Monthly engines.

---

### Step 2: Modulo-100 Strike Hunting & Liquidity Filter (`find_best_100_modulo_strike`)
1. Filters `target_expiry` and `instrument_type` (`CE` or `PE`) strictly for **`strike % 100 == 0`** (eliminating all `50`-ending `OS1–OS5` strikes).
2. Batch-fetches `kite.quote()` in chunks of 50 contracts and scans 4 priority tiers in order:
   - **Tier 1 (Preferred):** `₹160.0 <= LTP <= ₹200.0` with `volume > 0` AND `ohlc.open > 0`.
   - **Tier 2:** `LTP > ₹100.0` with `volume > 0` AND `ohlc.open > 0`.
   - **Tier 3:** `₹160.0 <= LTP <= ₹200.0` (liquidity check relaxed).
   - **Tier 4:** `LTP > ₹100.0` (liquidity check relaxed).
3. Inside the winning tier, sorts by **`abs(LTP - 160.0)`** ascending and picks the strike **closest to `₹160.0`**.

---

### Step 3: `09:30 AM` Reference Candle Baseline (`get_historical_930_candle_price`)
1. Fetches today's Kite `minute` historical bars for the contract's `instrument_token`.
2. Extracts the exact **`09:30` minute candle `close` price** (`fallback`: any bar in `09:28–09:32`).
3. Core Trend Rule:
   - **Breakout / Momentum Alive:** `Current LTP > 09:30 Ref Price`
   - **Momentum Exhausted / Cut:** `Current LTP <= 09:30 Ref Price`

---

### Step 4: The 3 Daily Decision Halts (`10:45 AM`, `01:15 PM`, `03:00 PM` IST)

| Gate | Time (IST) | If Already Holding Same Side | If Holding Opposite Side (`Flip`) | If Account Is `FLAT` |
|---|---|---|---|---|
| **Gate 1** | **`10:45 AM`** | Holds (`ALREADY HOLDING`) if same side `LTP > 09:30 Ref`; *(does NOT force-exit held leg unless opposite side breaks `> 09:30 Ref`)* | If opposing leg candidate `LTP > its 09:30 Ref` → **Exits held leg** → waits **`30s`** settlement → **Buys new leg** | Scans fresh `CE` & `PE`; buys if `LTP > 09:30 Ref` |
| **Gate 2** | **`01:15 PM`** *(Midday Halt)* | Evaluates held leg at `13:15–14:59` (`held_at_start` guard): `LTP > 09:30 Ref` → **HOLD**; `LTP <= 09:30 Ref` → **EXIT** (`Cut Bleed`) | After `<= 09:30 Ref` exit → **`30s`** sleep → scans opposite candidate; if `LTP > 09:30 Ref` → **Immediate Flip BUY** | Checks fresh `CE` & `PE` (`> 09:30 Ref`); if both qualify, buys **higher `% = (LTP - Ref) / Ref`** |
| **Gate 3** | **`03:00 PM`** *(Carry Review)* | `LTP > 09:30 Ref` → **HOLD & CARRY OVERNIGHT (`NRML`)**; `LTP <= 09:30 Ref` → **EXIT** + **`30s`** sleep | After exit (or flat), checks each flat leg `LTP > 09:30 Ref` for `15:00` breakout entry | Checks `CE` & `PE` (`> 09:30 Ref`) for overnight carry entry |

- **Gate Evaluation Locks:** Each gate sets `gate_1045_evaluated`, `gate_1315_evaluated`, `gate_300_evaluated` to `"YES"` so each gate executes strictly once per trading day.

---

### Step 5: Continuous `+45%` Auto-Book & Rollover + `+40%` Pre-Arm `5s` Turbo Watchdog (`NSL v6.6`)
1. **Live P&L Polling (`run_one_cycle`)**: On every cycle (`09:15–15:29`), calculates:
   $$\text{PnL \%} = \frac{\text{Curr LTP} - \text{Entry Premium}}{\text{Entry Premium}} \times 100$$
2. **Pre-Arm `5-Second` Turbo Mode (`PRE_ARM_PROFIT_PCT = 40.0`, `TURBO_WATCHDOG_SECONDS = 5`)**:
   - Normal cadence: sleeps **`30s`** aligned to `:00` / `:30`.
   - As soon as ANY active leg reaches **`>= +40.0%`** unrealized gain, sleep interval drops to **`5 seconds`** (`Pre-Armed`) to catch `+45%` before reversal spikes.
3. **Instant `+45%` Profit Rollover (`PROFIT_TARGET_PCT = 45.0`)**:
   - When `pnl_pct >= 45.0` (unless `mid_trade_freeze == "YES"`):
     1. **SELL Exit**: Squares off full broker `quantity` (`reason = "45% Profit Rollover Target Hit"`).
     2. **30-Second Settlement Sleep**: `time.sleep(30)` so Zerodha credits cash/margin cleanly.
     3. **Re-Scan & Fresh BUY**: Finds best `~₹160–₹200` `Modulo-100` contract in the **same direction** (`CALL` or `PUT`) on `target_exp` and places fresh `BUY` (`reason = "45% Profit Rollover Fresh Entry"`).
     4. Increments `ce_rollover_count` / `pe_rollover_count` and sends Telegram notification.

---

### Step 6: Order Execution, Safety Caps & Stop-Loss Policy (`executor.py`)
1. **Zero `MARKET` Orders (SEBI / Volatility Safe Marketable `LIMIT`):**
   - **BUY Entry / Top-up:** `limit_price = round((est_ltp * 1.05) / 0.05) * 0.05` (`+5%` upper cap).
   - **SELL Exit:** `limit_price = max(0.05, round((exit_ltp * 0.92) / 0.05) * 0.05)` (`-8%` floor).
2. **Fill Confirmation:** Polls `kite.order_history(order_id)` up to `10 × 1.5s = 15s` for `COMPLETE` and records exact `average_price`.
3. **Triple Long-Only & Lot-Cap Invariants:**
   - **Never Accidental Short:** `execute_leg_exit()` verifies live broker `quantity > 0` before placing `SELL` and exits strictly `int(pos["quantity"])` (actual broker held quantity).
   - **Anti-Duplicate Lot Ceiling:** `execute_leg_entry()` checks both DB `trade_active` (`"Rollover"` exempt) and live Kite `net` positions (`quantity > 0`); aborts with alert if open qty `>= target_qty` or `>= 325`.
4. **Stop-Loss Policy (Important Cross-Check Point for Brother!):**
   - There is **NO percentage intra-bar hard SL** in `engine.py` (`NSL v6.6`). Losses are controlled exclusively via the **3 Scheduled Time Gates (`10:45`, `13:15`, `15:00`)** whenever `LTP <= 09:30 Ref`, or via manual Dashboard Square-Off (`Square Off CALL Only` / `Square Off PUT Only`).

---

## 🔧 3. DATABASE SCHEMA (`zerodha_buying.db`)

- **`system_state(key TEXT PRIMARY KEY, value TEXT)`**: Stores `algo_running`, `lots` (`1..5`), `profit_target_pct` (`45.0`), `mid_trade_freeze` (`NO`/`YES`), `trade_active`, `ce_trade_active`/`pe_trade_active`, `ce_active_symbol`/`pe_active_symbol`, `ce_active_token`/`pe_active_token`, `ce_entry_premium`/`pe_entry_premium`, `ce_current_ltp`/`pe_current_ltp`, `ce_unrealized_pnl_pct`/`pe_unrealized_pnl_pct`, `ref_ce_*`/`ref_pe_*`, `gate_1045_evaluated`, `gate_1315_evaluated`, `gate_300_evaluated`, `ce_rollover_count`/`pe_rollover_count`, `target_expiry`, `nifty_spot`, `kite_access_token`.
- **`trades(id, timestamp, date, time, leg, symbol, action, price, qty, order_id, reason)`**: Full audit trail of every BUY/SELL fill.

---

## 🔍 4. BROTHER CROSS-CHECK CHECKLIST (COMPARE AGAINST BROTHER'S BUYING ENGINE)

1. **Expiry Selection:** Rulebook targets **4th weekly (`~21–28 DTE`); cascade to 3rd if 4th is Monthly** — code executes `weekly_non_monthly[2]` (currently live on **`2027-01-12` = 4th calendar expiry / `25 DTE`**, differs only in rare 5-non-monthly-week stretches). Check if Brother uses `Pos 4 (if M -> Pos 3)` strictly or `weekly_non_monthly[2]`!
2. **Strike Selection:** `strike % 100 == 0` in `[₹160–₹200]` closest to `₹160` (`fallback > ₹100`) — same?
3. **Reference Baseline:** Exact `09:30 AM` 1-minute candle `close` of the option contract — same or Spot SuperTrend?
4. **Decision Gates:** Exact 3 gates (`10:45`, `13:15`, `15:00`), with `Gate 1 (10:45)` only flipping if opposing side breaks `> 09:30 Ref` (note: in `Gate 1`, CE check runs before PE check sequentially, whereas `Gate 2` uses strongest `% momentum` tie-breaker when flat).
5. **Profit Target & Watchdog:** `+45%` instant book + `30s` wait + fresh rollover (`+40%` triggers `5s` Turbo Watchdog) vs Brother's target (`50%` or `45%`)?
6. **Stop-Loss Policy:** Exit ONLY at `10:45 / 13:15 / 15:00` if `<= 09:30 Ref` (no fixed `-35%` intra-day hard SL in code) — confirm if Brother also has zero intra-gate hard SL or has a `-35%` SL!
7. **Product & Lots:** `NRML` overnight carry, dynamic `1–5` lots (`MAX 325 Qty`), Marketable `LIMIT` (`+5%` BUY / `-8%` SELL).
