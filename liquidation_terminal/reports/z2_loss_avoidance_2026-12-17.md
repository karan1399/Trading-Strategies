# Z2 + BOS Losing-Trade Forensic Study, P0 Fixes & Live Verification (2026-12-17)

**Scope**: Empirical forensic audit of all `DRY_CLOSED` losses (`178` in `z2_stop_audit_2026-12-17.csv`; `179` live in `engine/data/live_trades.db` after 1 additional `delayed_low_mfe` close) and all `LIVE` MT5 closed trades (`11` total: `2W / 9L`, including latest Phase 2 `EURJPY` win `+$34.19 / +2.287R`). Core signal identity (`30M Liq Z > 2 + BOS + 4H EMA233 Markov bidirectional`) and live risk guardrails (`max_book_risk_usd=80.0`, `max_open_positions=0`, `$14-$20` per-trade risk) are strictly preserved.

---

## 1. Losing-Trade Taxonomy (`engine/data/live_trades.db` + `z2_stop_audit_2026-12-17.csv`)

### DRY_CLOSED Losses (`179` current / `178` frozen CSV; `112W / 179L`, WR `38.5%`, Gross `+$1,981.13`, Est. Cost `$671.27`)

| Loss Archetype | Count | Share | Gross Loss ($) | Est. Cost ($) |
|---|---:|---:|---:|---:|
| Immediate adverse (`<=60m`, `MFE < 0.25R`) | 16 | 8.9% | -$200.00 | $36.21 |
| Delayed low-MFE (`>60m`, `MFE < 0.25R`) | 50 (49 CSV) | 27.9% | -$562.50 | $106.68 |
| Partial follow-through (`0.25R <= MFE < 1.0R`) | 59 | 33.0% | -$725.37 | $146.03 |
| Reversal after `1.0R–1.25R` MFE | 10 | 5.6% | -$125.00 | $29.14 |
| Reversal after `1.25R–2.0R` MFE | 28 | 15.6% | -$307.00 | $55.46 |
| Reversal after `>= 2.0R` MFE | 16 | 8.9% | -$162.50 | $31.73 |
| **Total DRY Losses** | **179** | **100%** | **-$2,082.37** | **$405.25** |

### LIVE MT5 Closed Trades (`11` total: `2W / 9L`)
- **Phase 2 (`#12198074`, `4` engine trades, `1W / 3L`, `-$31.48` engine closed)**:
  - `AMD` `#6148`: `-$22.34` (`-1.188R`, `MFE +0.2625R`) — sized to logical SL `$18.80`, executed on wider server SL (`$22.04` + `$0.30` overshoot), stacked with `NVDA`.
  - `NVDA` `#6150`: `-$26.50` (`-1.060R`, `MFE +1.1208R`) — sized `$24.99` on logical SL vs `$26.50` at server SL `122.98`, same US semi/equity beta as `AMD`.
  - `AUDUSD` `#6204`: `-$16.83` (`-1.000R`, `MFE +0.6588R`) — stopped at `0.64232` (exact `exit_sl`).
  - `EURJPY` `#6224`: `+$34.19` (`+2.287R`, closed at `172.656`).
- **Prior Account (`#5132026`, `7` engine trades, `1W / 6L`, `-$167.25`)**:
  - `YFI` `#5982` (`-$116.54 / -5.769R` on `$20.20` booked risk, exit `1303.0` vs entry `1291.95` = only `-0.334R` price move!): **Root cause confirmed in `trading_logs` (`ids 2282–2289`)** — `DASH #5972`, `AAVE #5976`, and `YFI #5982` all closed at `2026-12-16T00:00:49+00:00` (midnight broker rollover) immediately after `rc=10026 AutoTrading disabled by server` (`2026-12-15T23:30:16Z`). Price loss on `0.61` lots was only `$6.74`, leaving `~$109.80` of midnight rollover/swap/fee charge or broker forced-close adjustment.
  - `YFI` `#5970` (`-$32.04 / -1.073R`, logical SL closed at ask `1310.05`), `AAVE` `#5976` (`-$8.58`, `MFE +1.01R`), `HK50` `#5967` (`-$7.49`), `DASH` `#5972` (`-$2.98`), `SWISS20` `#6146` (`-$0.16`), `XMR` `#5965` (`+$0.54`).

### Dominant Empirical Root-Cause Drivers
1. **Tight-Stop Friction Tax (Largest Verified Driver)**: In the 60-symbol 30m panel (`769` signals), `TP` median `SL% = 1.366%` (`cost_r = 0.027R`) vs `SL` median `SL% = 0.321%` (`cost_r = 0.089R`). In `DRY_CLOSED`, trades with `SL% < 0.25%` (`n=54`) earned `+0.989R` gross but flipped to **`-0.063R` (`-$92.80`)** at `2x` cost (`avgCostR = 0.526R`). FX alone paid `$393.42` of `$671.27` total friction.
2. **Broker SL / Spread / Swap Execution Leakage**: Pre-fix runtime GUI fallback kept the widened API catastrophic SL; post-fill slippage was not recomputed into `risk_usd`; GUI MFE used Bid for shorts / Ask for longs (crediting the spread); and `live_trade_store.py:1304` omitted opening-deal commissions/fees (`-$1.44` discrepancy).
3. **Correlated Same-Bar Loss Clusters**: `30` simultaneous multi-loss clusters in `DRY_CLOSED` (e.g., `AUDUSD+AUDCAD+AUDSGD`, `AMD+NVDA`, `SPY+QQQ+ETH`, `AUDCHF+NZDCHF`).

---

## 2. Walk-Forward OOS Comparison (`z2_loss_avoidance_research.py` — 60 Symbols, 769 Signals, 111 Trials w/ `±20%` Perturbations)

Strict global chronological splits (`$5,000` FundedNext Phase 2, **`$80` max book risk**, **No Cap positions**, `$14-$20` risk band, `$150` daily DD, `3%` trailing DD, 10,000-path stationary block-bootstrap MC):
- **IS**: `2026-09-11` -> `2026-10-29` (`48.4d`, `n=384`)
- **VAL**: `2026-10-29` -> `2026-11-13` (`15.3d`, `n=192`)
- **OOS (Held-Out)**: `2026-11-13` -> `2026-12-05` (`21.4d`, `n=193`)

*Evidence note*: Archive rows lack point-in-time `liqAvailableAt` publication stamps; all results below are chronological event-time archive replays (`liquidation_terminal/reports/z2_loss_avoidance_2026-12-17.json`).

| Policy | IS 2x ($) | VAL 2x ($) | OOS 1x ($) | OOS 2x ($) | OOS n | WR % | PF 2x | EV 2x (R) | Ann SR | DSR (`M=111`) | HAC t | MaxDD ($) | MC Pass `+$200` (2x) | MC Breach | `±20%` OOS 2x ($) | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `baseline_hold` (`3.5R` hold) | $116.5 | $399.5 | $448.6 | $427.1 | 23 | 47.8% | 3.13 | +1.023 | 6.49 | 0.177 | 2.39 | $117.6 | 99.6% | 0.4% | — | Baseline |
| **`cost_r_le_0.18` (SHIPPED)** | **$314.8** | **$456.8** | **$601.2** | **$579.8** | **24** | **58.3%** | **4.56** | **+1.333** | **7.48** | **0.249** | **2.31** | **$117.6** | **99.9%** | **0.1%** | **[427, 579]** | **SHIP** |
| `cost_r_le_0.14` | $313.1 | $289.8 | $596.9 | $578.7 | 23 | 56.5% | 4.55 | +1.389 | 7.44 | 0.243 | 2.31 | $117.6 | 99.9% | 0.1% | [512, 580] | Sub-opt VAL |
| `corr_rho_0.75` | $129.2 | $432.7 | $448.6 | $427.1 | 23 | 47.8% | 3.13 | +1.023 | 6.49 | 0.177 | 2.39 | $117.6 | 99.6% | 0.4% | [427, 427] | Neutral OOS |
| `bos_range_le_1.5` | $93.9 | $567.0 | $529.6 | $499.1 | 25 | 56.0% | 3.49 | +1.142 | 7.37 | 0.246 | 1.89 | $100.3 | 99.8% | 0.2% | [447, 567] | **REJECT** (IS -20% = -$206) |
| `stag_8b_0.5R` | -$75.8 | $270.1 | $403.8 | $370.4 | 34 | 52.9% | 2.53 | +0.597 | 5.62 | 0.113 | 2.27 | $105.1 | 97.4% | 2.6% | [286, 461] | **REJECT** |
| `stag_8b_0.5R_adv` | $26.1 | $231.6 | $451.9 | $423.8 | 28 | 42.9% | 2.91 | +0.832 | 6.21 | 0.145 | 2.32 | $105.1 | 98.0% | 2.0% | [344, 456] | **REJECT** |
| `be_1.25_0.05` | $259.6 | $187.3 | $478.7 | $440.4 | 36 | 44.4% | 2.55 | +0.650 | 6.52 | 0.198 | 2.23 | $132.1 | 98.3% | 1.7% | [432, 446] | **REJECT** (VAL -53%, DD↑) |
| `live_trail_2.00` | -$130.3 | $271.3 | $428.0 | $379.2 | 41 | 48.8% | 1.95 | +0.509 | 6.57 | 0.236 | 2.52 | $108.6 | 96.9% | 3.1% | [324, 464] | **REJECT** |
| `meta_p_0.25` (Ridge-logit) | $198.8 | $345.0 | $293.3 | $268.2 | 27 | 37.0% | 1.85 | +0.518 | 3.74 | 0.047 | 1.41 | $135.9 | 86.6% | 13.4% | [179, 290] | **REJECT** |
| `z_cap_3.5` | $456.2 | $340.4 | $382.6 | $361.4 | 24 | 45.8% | 2.71 | +0.842 | 6.60 | 0.201 | 2.40 | $117.6 | 99.9% | 0.1% | [315, 431] | **REJECT** (OOS↓) |
| `ema_ext_le_25` | $205.6 | $383.4 | $347.3 | $315.4 | 27 | 44.4% | 2.10 | +0.648 | 4.24 | 0.065 | 1.79 | $127.0 | 87.5% | 12.5% | [315, 360] | **REJECT** |
| `is_quarantine` | $83.6 | $274.7 | $302.9 | $258.2 | 30 | 36.7% | 1.71 | +0.468 | 4.13 | 0.074 | 1.41 | $157.0 | 76.6% | 23.4% | — | **REJECT** |

### Why Rejected Filters Failed
- **Stagnation cuts (`8b`/`12b` `MFE < 0.5R`)**: Cut winning trades that needed `>4h` to develop (in `DRY_CLOSED`, holds `>12h` have `58.6%` WR and `+$2,828` gross); collapsed IS (`-$75.8` to `-$213.4`) and lowered OOS EV (`+1.023R -> +0.597R`).
- **BE Ratchets (`1.0R`/`1.25R`/`1.5R` -> `+0.05R`) & `live_trail_2.00`**: Lowered VAL (`$399.5 -> $187.3`), cut OOS EV per trade (`+1.023R -> +0.650R`), increased MaxDD (`$117.6 -> $132.1`), and tripled 5-loss streak risk (`11.1% -> 33.1%`).
- **Ridge-logit meta-gate (`p >= 0.25/0.30/0.35`)**: Severe OOS degradation (`$427.1 -> $268.2`, WR `47.8% -> 37.0%`, MC breach `0.4% -> 13.4%`).
- **Z-cap (`3.5`), BOS range cap (`1.5 ATR`), EMA extension (`25 ATR`), IS symbol quarantine**: Either degraded OOS or collapsed under `-20%` perturbation (`bos_range * 0.8` fell to `-$206.3` in IS).

---

## 3. Code Changes Shipped (P0 Bugs + Verified Filter Only)

- **`liquidation_terminal/engine/live_trade_store.py:1015`, `liquidation_terminal/engine/live_trade_store.py:1331`, `liquidation_terminal/engine/live_trade_store.py:1365`**: Fixed `$1.44` MT5 closed P&L discrepancy by including opening-deal (`entry=0`) commissions/fees/swaps (deduplicated by deal ticket) in both per-trade close reconciliation and `mt5_live_book.closed_pnl_usd`, and accepted fresh `mt5_status` directly so `mt5_live_book.equity_usd` never lags behind `latest_snapshot`.
- **`liquidation_terminal/engine/live_trade_store.py:839`**: Added optional PIT metadata columns (`spike_at`, `z_score`, `liq_usd`, `fr_bps`) to `record_trade_entry`.
- **`liquidation_terminal/engine/z2_live_executor.py:230`, `liquidation_terminal/engine/z2_live_executor.py:519`, `liquidation_terminal/engine/z2_live_executor.py:2290`**: Added OOS-verified `max_total_cost_sl_ratio` gate (`(live_spread + class_cost_floor) / sl_dist <= 0.18`).
- **`liquidation_terminal/engine/z2_live_executor.py:249`, `liquidation_terminal/engine/z2_live_executor.py:521`, `liquidation_terminal/engine/z2_live_executor.py:2339`**: Added `estimate_daily_adverse_swap_usd` + `max_daily_swap_risk_ratio=0.35` rollover-trap guard blocking `YFI`-class overnight swap shocks (`>35%` of trade risk per day).
- **`liquidation_terminal/engine/z2_live_executor.py:1547`**: Fixed GUI MFE executable side sign (`ask` for short cover, `bid` for long liquidation) so spread is never credited as phantom MFE.
- **`liquidation_terminal/engine/z2_live_executor.py:2500`, `liquidation_terminal/engine/z2_live_executor.py:2532`, `liquidation_terminal/engine/z2_live_executor.py:2599`**: Fixed runtime `10026/10027` GUI fallback to re-anchor `live_sl = exit_sl` (instead of widened API catastrophic SL), recomputed post-fill `risk_usd` via `order_calc_profit` when fill price slips, and persisted full PIT entry telemetry (`submit_ts_ms`, `ack_ts_ms`, `submit_latency_ms`, `bid_at_submit`, `ask_at_submit`, `fill_slippage_bps`, `liq_source`, `bos_delay_bars`, `total_cost_sl_ratio`, `daily_swap_usd`).
- **`liquidation_terminal/engine/mt5_gui_executor.py:544`, `liquidation_terminal/engine/mt5_gui_executor.py:614`**: Captured exact GUI `submit_ts_ms` and `ack_ts_ms` timestamps on F9 order dispatch.
- **`liquidation_terminal/engine/liq_z2_tracker.py:1207`, `liquidation_terminal/engine/liq_z2_tracker.py:1606`**: Attached `liqSource`, `bosDelayBars`, and `firstSeenTs` to emitted Z2 signals and wired `max_total_cost_sl_ratio` / `max_daily_swap_risk_ratio` kwargs into `Z2LiveExecutor`.
- **`liquidation_terminal/start_live_terminal.py:189`, `liquidation_terminal/start_live_terminal.py:397`, `liquidation_terminal/start_live_terminal.py:419`**: Passed fresh `mt5_status` in `run_logical_sl_watcher`, preserved `max_book_risk_usd=80.0` and `max_open_positions=0`, and enabled `max_total_cost_sl_ratio=0.18` + `max_daily_swap_risk_ratio=0.35`.
- **`liquidation_terminal/tests/test_z2_execution_hardening.py`**: Added 6 new regression tests (29 total in file) covering opening-commission P&L reconciliation, GUI MFE side sign, `total_cost_sl_ratio` gate, `YFI`-class swap guard, PIT columns + post-fill risk recomputation, and runtime GUI fallback SL anchoring.

---

## 4. Verification & Live `:3057` Health Check

- **Python suite**: `python -m pytest liquidation_terminal/tests -q` -> **`497 passed`**, `0 failed` (`90.77s`).
- **JS suite**: `node --test liquidation_terminal/tests/*.test.mjs` -> **`55 passed`**, `0 failed` (`0.71s`).
- **UI**: No `.ts/.tsx` files changed; existing `liquidation_terminal/ui/dist` remains in sync.
- **Safe `:3057` Restart**: Stopped only old port-`3057` PID `12932` and relaunched detached `python -m liquidation_terminal.start_live_terminal --no-browser --host 0.0.0.0` (listening PID `16392`).
- **Live HTTP Verification (`2026-12-17T13:29:33+00:00`)**:
  - `GET http://127.0.0.1:3057/health` -> **HTTP 200** (`ok: true`, `outbound_exchange_reachable: true`).
  - `GET http://127.0.0.1:3057/api/liq/live-engine` -> **HTTP 200**:
    - `max_book_risk_usd = 80.0`, `max_open_positions = 0` ("No Cap"), `min_trade_risk_usd = 14.0`, `per_trade_risk_usd = 20.0`
    - `mt5_closed_pnl_usd = -50.10`, `mt5_status.closed_pnl = -50.10`, `pnl_summary.mt5_closed_pnl_usd = -50.10` (**`$0.00` discrepancy**; `balance = $4,949.90`, `equity = $4,940.35`, `floating = -$9.55`)
    - `spread_gate`: `max_sl_ratio = 0.14`, `max_total_cost_sl_ratio = 0.18`, `max_daily_swap_risk_ratio = 0.35`, `min_eff_r = 2.2`
    - Active MT5 position (`NVDA` short `5.0` `#216996907`) completely untouched.
