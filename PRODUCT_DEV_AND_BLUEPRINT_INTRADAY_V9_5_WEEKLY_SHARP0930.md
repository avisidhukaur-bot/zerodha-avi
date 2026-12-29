# 📘 PRODUCT DEVELOPMENT & FINAL SIMPLE BLUEPRINT — INTRADAY `09:30` (`V9.5` WEEKLY + ENTRY-ANCHOR)
> **Target System:** Zerodha Intraday `09:30` Engine (`Port 9007`, `intraday_naked_engine.py` / `intraday_naked_db.py`)  
> **Reference Parity:** Gurjeet Mamu's Final Simple `V9.5` Blueprint (HDFC `V9.4` Weekly Parity)  
> **Date:** `29-Dec-2026` | **Status:** `BLUEPRINT FOR REVIEW ONLY — NO CODE WRITTEN YET`

---

## 1. SIDE-BY-SIDE COMPARISON (CURRENT ZERODHA vs FINAL `V9.5` BLUEPRINT)

| Parameter | Current Zerodha (`V9.3 / Law 11`) | Final `V9.5` Simple Blueprint | Impact / Benefit |
|---|---|---|---|
| **Start & Loop** | `09:35 AM` start (`5-min` loop `09:35–14:50`) | **`09:35 AM` start (`5-min` loop `09:35–14:50`)** | Same clean 5-min cadence (no sharp 09:30/09:25 rule) |
| **Entry Filter** | `5m Close < 09:30 Ref Price` | **`5m Close < 09:30 Ref Price`** (`1x` Single-Side) | Unchanged |
| **Active Exit Anchor** | Fixed `09:30` Ref Price (`₹210`) | **Actual Trade Entry Price (`₹195`)** | Eliminates big drift losses (`-₹14` $\rightarrow$ small exit!) |
| **Late Start** | `09:40` cutoff | **Works anytime (`09:31, 10:00, 12:00...`)** | Never blocked on late start |
| **Profit Target** | **`15.0%` (`SINGLE_LEG`)** | **`15.0%` ONLY (`SINGLE_LEG` on Entry Price)** | Locked per Mamu's mandate |
| **Emergency SL** | `+30.0%` | **`+30.0%` (on Entry Anchor)** | Tighter catastrophe stop |
| **Expiry** | Monthly (`15th` roll) | **Next-Week Weekly (`2nd` upcoming expiry)** | Fast theta decay & faster `15%` booking |
| **Hedge** | `1000 pts` | **`500 pts`** (Hedge FIRST $\rightarrow$ Short SECOND) | Lower margin & tighter risk |
| **Strike Selection** | OTM `100`-grid near `₹200` | **`x00` closest to `₹200` (`[₹130–₹270]`, floor `₹80`) — ITM / ATM / OTM ANY allowed** | Always picks truest `~₹200` liquidity |
| **EOD & Safety** | `14:55` Hard EOD + `contract_guard` | **`14:55` Hard EOD + Broker-FLAT + 0% overlap (`M1–M3, OS, W1, MACD, OB 9008`)** | 100% isolated |

---

## 2. THE 4 SIMPLE TRADING RULES (`V9.5`)

1. **Start & Entry Comparison (`09:35–14:50`):**
   - `09:30 AM` captures reference prices (`ref_0930_ce`, `ref_0930_pe`) for `x00` strikes closest to `₹200` (**ITM, ATM, or OTM — whichever is closest to `₹200`** within `[₹130–₹270]`, backup floor `₹80`).
   - Whenever `FLAT` at any 5-min bar (`09:35..14:50`), compare against **`09:30` Ref Price**:
     - `CE < ref_0930_ce` $\rightarrow$ `CE SELL`
     - `PE < ref_0930_pe` $\rightarrow$ `PE SELL`
     - If both qualify $\rightarrow$ pick whichever dropped larger `%` (`1x` Single-Side Cap).

2. **Dynamic Entry-Price Anchor (Core Upgrade):**
   - The **exact fill price of the trade (`entry_price`) becomes the active Anchor** for that trade!
   - Example: `09:30 Ref = ₹210`, `09:35 Entry = ₹195` $\rightarrow$ **Active Anchor = `₹195`** (NOT `₹210`).
   - On subsequent 5-min bars: if `5m Close > Entry Anchor (₹195)` $\rightarrow$ **Immediate EXIT** (Cover Short FIRST $\rightarrow$ Sell Hedge SECOND).
   - If later `FLAT` and price is still `< 09:30 Ref (₹210)`, re-entry at `₹190` sets **new Anchor = `₹190`**.

3. **Always `15.0%` Profit Target + `30.0%` SL:**
   - **Profit Target:** **`15.0%` (`SINGLE_LEG` on actual entry price)** $\rightarrow$ Book profit & **LOCK/STOP for the day**.
   - **Emergency SL:** **`+30.0%`** (on actual entry price) $\rightarrow$ Exit + cooldown.

4. **Next-Week Weekly + `500`-pt Hedge + Zero-Clash:**
   - **Expiry:** `2nd` upcoming Weekly expiry (HDFC `V9.4` parity).
   - **Hedge:** `500 pts` same weekly expiry.
   - **Zero-Clash:** Execution-time `contract_guard.py` ensures `0%` overlap with `M1–M3`, `OS1–OS5`, `W1`, `MACD 1H`, `ST30 Cheenna`, and `Option Buying (9008)`.
   - **`14:55:00 IST`:** Hard EOD square-off + Broker-FLAT verification + auto-disarm.

---

## 3. PLANNED IMPLEMENTATION (ONLY AFTER EXPLICIT APPROVAL)

1. **`intraday_naked_db.py`:** Add `expiry_mode = "NEXT_WEEK_WEEKLY"`, `hedge_dist = "500"`, `profit_target_pct = "15.0"`, `active_entry_anchor`, `allow_itm_otm_near_200 = "ON"`.
2. **`intraday_naked_engine.py`:**
   - Switch expiry selector to Next-Week Weekly (`2nd` upcoming expiry) + `contract_guard.py` execution-time check.
   - Update strike picker to select `x00` strike closest to `₹200` (`[130–270]`, floor `₹80`) **regardless of ITM/ATM/OTM**.
   - Update active monitor so exit checks `5m Close > entry_price` (`Entry Anchor`), while `FLAT` entry checks `5m Close < ref_0930`.
   - Set static hedge default `500` pts; keep `09:35` start, `15.0%` target, `30.0%` SL, `14:55` EOD.
3. **Tests & Deploy:** Update/run unit tests (`TESTING=1`), `py_compile`, deploy to VPS (`zerodha_engine` + `zerodha_dashboard`), update `memory.md`, push to GitHub.

---

> **Ready for your final `"Approve Coding"` to implement & test!**
