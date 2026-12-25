# Z2 + BOS · Why stops were hit

**17 December 2026 · Offline decision memo · No production changes**

**Decision: no new trading rule clears validation.** The paper book has 178 losses; 54 visited +1R. That is not the number a stop change would save. The current account has 3 closed engine trades, none recorded at +1.25R. No new stop at that threshold could have protected them on recorded MFE. Fix the accounting and executable-price record before changing exits or increasing risk.

**Evidence boundary.** Zero strict publication-time trades. 85 chronological archive signals, 14 in the holdout and 7 admitted by the test book. Maximum holdout DSR across 68 settings at double cost: 0.786. The archive lacks first-seen liquidation timestamps, historical eligibility, and synchronized broker quotes. No claim of untouched production OOS, unbiased universe coverage, or expected account return follows. All liquidation amounts are estimates.

## 1 · Which ledger is right?

SQLite `engine/data/live_trades.db`, read-only transaction, `latest_snapshot` at **2026-12-17T12:39:53+00:00**. Login 12198074. Balance $4,915.71, equity $4,912.59, floating $-3.12. $287.41 from $5,200 on equity; $284.29 on balance. Open: NVDA short 5.0 #216996907 (manual, $-9.55), EURJPY short 0.1 #217193353 (engine, $6.43). Pending 0. This is a cached book, not a new MT5 query.

Balance minus $5,000 = **$-84.29**. Executor history $-84.29; store exit-only history $-82.85 (gap $1.44). `z2_live_executor.py:783` includes opening commissions and fees; `live_trade_store.py:1304` selects only entry flag 1 and omits fees. Store equity $4912.78 also differs from the same tick’s balance + floating: line 1332 reuses a previous snapshot. The supplied −$90.92 combines exit-only P&L with the old floating mark, not all-in account loss. Reconcile the raw deals before attributing every cent.

The stored account epoch is 2026-12-16T14:53:40+00:00. Current engine exits **$-65.67**; prior exits $-167.25. Other exit P&L by difference $-17.18. Live IDs are not all stopouts: XMR was a win, and a generic `MT5_DEAL_CLOSE` is not a broker reason code.

| ID / ticket | Group | Symbol | Open UTC | Raw close epoch | MFE / MAE R | Exit $ / R | Price R | Band |
|---|---|---|---|---|---|---|---|---|
| 5965 / 21131852 | prior | XMR | 12-15T11:00:14 | 1797345772 | 0.0000 / -0.2528 | 0.54 / 0.025 | 0.029 | win |
| 5967 / 21132564 | prior | HK50 | 12-15T11:30:00 | 1797345756 | 0.0000 / -0.3730 | -7.49 / -0.284 | -0.284 | low MFE, time unknown |
| 5970 / 21136321 | prior | YFI | 12-15T13:30:09 | 1797358945 | 0.0312 / -1.0559 | -32.04 / -1.073 | -1.091 | low MFE, time unknown |
| 5972 / 21138550 | prior | DASH | 12-15T14:00:02 | 1797379249 | 0.0000 / -1.0278 | -2.98 / -0.101 | -0.076 | low MFE, time unknown |
| 5976 / 21140161 | prior | AAVE | 12-15T14:30:12 | 1797379249 | 1.0100 / -0.8960 | -8.58 / -0.327 | -0.312 | round trip 1-1.25 |
| 5982 / 21148467 | prior | YFI | 12-15T17:30:01 | 1797379249 | 0.0000 / -5.7693 | -116.54 / -5.769 | -0.334 | low MFE, time unknown |
| 6146 / 216987586 | prior | SWISS20 | 12-16T14:42:09 | 1797439900 | 0.0000 / -0.3422 | -0.16 / -0.010 | -0.010 | low MFE, time unknown |
| 6148 / 216999150 | current | AMD | 12-16T15:03:47 | 1797453628 | 0.2625 / -1.1676 | -22.34 / -1.188 | -1.150 | noise candidate .25-1 |
| 6150 / 217012328 | current | NVDA | 12-16T15:30:46 | 1797454219 | 1.1208 / -1.0372 | -26.50 / -1.060 | -1.106 | round trip 1-1.25 |
| 6204 / 217117809 | current | AUDUSD | 12-17T03:30:00 | 1797517291 | 0.6588 / -0.9893 | -16.83 / -1.000 | -1.100 | noise candidate .25-1 |

Price R = signed exit move / original logical stop distance, distinct from broker P&L / booked USD risk. Raw close times are broker epochs, not proven UTC. The current duration estimate subtracts two hours, consistent with the alert sequence; prior durations unknown. IDs 5972, 5976 and 5982 have the same raw exit second. YFI #5982 lost far more than the price change implies although the recorded exit remained inside the stop. Reconcile ticket-level fills, conversion rate, fees and swaps; neither a weekend gap nor a stop at −5.769R is established. YFI #5970 has a separate logical-stop event (bid 1307.95, ask 1309.05, ledger exit 1310.05).

| ID | Fill | Logical / initial broker stop | Exit | Adverse vs broker stop | Log lag s | Signed gap vs DRY bp | Excess loss $ |
|---|---|---|---|---|---|---|---|
| 5965 | 353.02000 | 363.86 / 364.94 | 352.71 | -12.23000 | 14 | -28.98 | 0.00 |
| 5967 | 22039.50000 | 22148.36 / 22162.36 | 22070.4 | -91.96000 | 0 | 0.36 | 0.00 |
| 5970 | 1279.90000 | 1307.54 / 1313.04 | 1310.05 | -2.99000 | 9 | 8.59 | 2.19 |
| 5972 | 26.81900 | 27.356 / 27.456 | 26.86 | -0.59600 | 2 | 15.26 | 0.00 |
| 5976 | 87.71000 | 89.73 / 90.43 | 88.34 | -2.09000 | 12 | -1.14 | 0.00 |
| 5982 | 1291.95000 | 1325.06 / 1332.81 | 1303.0 | -29.81000 | 1 | -22.89 | 96.34 |
| 6146 | 14603.95000 | 14675.21 / 14692.39 | 14604.67 | -87.72000 | 729 | 1.34 | 0.00 |
| 6148 | 435.28000 | 446.25 / 447.73 | 447.9 | 0.17000 | 227 | -45.93 | 3.54 |
| 6150 | 120.69000 | 122.76 / 122.98 | 122.98 | -0.00000 | 46 | -21.59 | 1.51 |
| 6204 | 0.64045 | 0.64215 / 0.64232 | 0.64232 | -0.00000 | 0 | -1.25 | 0.00 |

Positive gap is an adverse entry relative to DRY. It mixes venue basis and latency; `opened_ts` is the cycle time, not a GUI acknowledgement. No closed fill has a paired spread record. Negative stop residual means better than the initial server stop, not measured slippage. The GUI alerts for AMD, NVDA and AUDUSD show logical touches, not automatic exits. Current snapshot `trade_expert=False`; broker protection and advisory state differ.

**Where the equity risk came from.** AMD and NVDA short exposure overlapped. At observed size, using the USD/share moves implied by their exits, AMD: 1.77 × (447.73 − 435.28) = $22.04 to the server stop versus $18.80 booked; $0.17/share beyond that stop adds $0.30. NVDA: 11.57 × (122.98 − 120.69) = $26.50 versus $24.99 booked; no overshoot is needed. AUDUSD reached 0.64232, not its 0.64215 logical stop. These are historical tickets, not proof the current launcher produced them. Lot-step metadata at those fills is missing.

## 2 · Paper losses and friction

112W / 178L; WR 38.6%. Gross $1,988.63, PF 1.958. Estimated cost $666.78 (33.5% of gross net P&L). Closed after 1× $1,321.85, PF 1.534; after 2× $655.07, PF 1.228. Open paper mark $21.04; marked total less closed costs $1,342.89. No forward claim: 2444 archived and 15 capped Z2 rows are outside this selected cohort. Ledger insertion order includes historical backfills.

`live_trade_store.py:1959` charges risk × 0.001 / max(stop fraction, 0.0001). This is assumed 10 bp round trip, not measured MT5 friction. FX alone carries $393.42. Narrow stops buy more notional per dollar at risk. The single paper gross tail is GBPNZD #6048; count net tails separately because cost pushes any ordinary −1R beyond −1R.

| Dry loss type | n | Gross $ | Cost $ | Median Z | Median MFE | Median MAE | Gross below −1R |
|---|---|---|---|---|---|---|---|
| delayed low MFE | 49 | -555.00 | 102.19 | 2.79 | 0.12 | -1.14 | 0 |
| immediate | 16 | -200.00 | 36.21 | 2.50 | 0.01 | -1.20 | 0 |
| noise candidate .25-1 | 59 | -725.37 | 146.03 | 2.83 | 0.45 | -1.15 | 1 |
| round trip 1-1.25 | 10 | -125.00 | 29.14 | 2.66 | 1.09 | -1.17 | 0 |
| round trip 1.25-2 | 28 | -307.00 | 55.46 | 2.62 | 1.57 | -1.27 | 0 |
| round trip >=2 | 16 | -162.50 | 31.73 | 2.91 | 2.45 | -1.14 | 0 |

Immediate = stop in ≤60 min with MFE <0.25R. Remaining sub-0.25R cases stay separate. “Noise” describes MFE, not causation. Nested loss counts: **54 at ≥1R, 44 at ≥1.25R, 16 at ≥2R**. SUDO_TP is a label, not a realized partial. MAE can include the full stop candle. GUI MFE can use the wrong side (`z2_live_executor.py:1490` uses bid for shorts and ask for longs); do not equate MFE with executable profit.

| DRY segment | n | Losses | ≥1R reversals | Gross $ | Cost $ | Net 2× $ | PF 2× |
|---|---|---|---|---|---|---|---|
| COMMODITY | 8 | 8 | 3 | -112.50 | 13.58 | -139.66 | 0.00 |
| CRYPTO | 77 | 44 | 13 | 414.00 | 34.89 | 344.22 | 1.62 |
| EQUITY | 55 | 40 | 11 | 101.25 | 66.28 | -31.31 | 0.94 |
| FX | 76 | 42 | 10 | 868.38 | 393.42 | 81.54 | 1.09 |
| INDEX_ETF | 74 | 44 | 17 | 717.50 | 158.61 | 400.28 | 1.57 |
| Asia | 47 | 29 | 9 | 474.75 | 98.59 | 277.57 | 1.58 |
| London | 92 | 59 | 18 | 499.38 | 251.19 | -3.00 | 1.00 |
| NY mid | 79 | 44 | 14 | 657.25 | 159.16 | 338.93 | 1.50 |
| NY open | 38 | 20 | 5 | 283.50 | 77.14 | 129.22 | 1.43 |
| NY preclose | 7 | 5 | 0 | 57.50 | 15.69 | 26.12 | 1.44 |
| Other | 27 | 21 | 8 | 16.25 | 65.01 | -113.77 | 0.70 |
| compressed | 8 | 5 | 1 | 45.00 | 4.51 | 35.98 | 1.55 |
| expanding | 28 | 8 | 3 | 390.00 | 11.46 | 367.08 | 4.79 |
| unknown | 254 | 165 | 50 | 1553.63 | 650.81 | 252.01 | 1.09 |
| fast | 11 | 4 | 1 | 200.00 | 6.17 | 187.66 | 4.77 |
| slow | 21 | 7 | 1 | 208.75 | 8.22 | 192.31 | 3.15 |
| unknown | 254 | 165 | 50 | 1553.63 | 650.81 | 252.01 | 1.09 |
| unstable | 4 | 2 | 2 | 26.25 | 1.58 | 23.09 | 1.98 |

**Bar evidence:** latest warehouse close 2026-12-05T20:30:00+00:00. No live path covered. Matched 13/178 paper losses by symbol, exact BOS time and close within 1 ppm; 4 exceeded 1.5 ATR range and 3 exceeded 1.5 ATR body. 10 complete stop paths; 1 returned to +1R from original entry within the next 16 bars. A 0.4 ATR shelf was wider than the close stop in 9/13 matched cases. No diagnosis for missing paths. OU is a descriptive AR(1) of 96 log closes: −ln2/lnφ for 0<φ<1, fast ≤12 bars. Expanding = trailing 288-bar ATR% rank ≥0.5.

| ID | Body / range ATR | Wick / shelf ATR | Signed EMA ATR | OU bars | Stop-bar penetration ATR | +1R within 8h |
|---|---|---|---|---|---|---|
| 5728 | 1.92 / 2.28 | 3.76 / 3.76 | -21.97 | — | — | — |
| 5797 | 1.81 / 1.89 | 2.55 / 2.55 | -30.53 | 3.13 | 0.83 | True |
| 5799 | 0.41 / 0.57 | 1.75 / 1.75 | -30.22 | 1415.90 | — | — |
| 5826 | 0.55 / 1.20 | 2.19 / 2.19 | -25.95 | 8.69 | 0.11 | False |
| 5841 | 1.11 / 1.34 | 1.88 / 1.88 | -12.12 | 11.22 | 0.72 | False |
| 5872 | 1.03 / 1.12 | 2.01 / 2.01 | -12.02 | 15.10 | 0.93 | False |
| 5873 | 1.29 / 1.89 | 1.65 / 1.69 | -28.75 | 11.82 | 1.08 | False |
| 5874 | 1.14 / 1.37 | 1.86 / 1.86 | -25.82 | 12.76 | 0.91 | False |
| 5947 | 0.45 / 0.73 | 2.02 / 2.02 | -9.02 | 14.97 | 0.70 | False |
| 5948 | 0.89 / 1.03 | 1.35 / 1.35 | -2.54 | — | 0.96 | False |
| 5989 | 0.87 / 1.30 | 2.13 / 2.13 | -7.94 | 42.70 | 1.12 | False |
| 5990 | 1.05 / 1.34 | 1.81 / 1.81 | -13.97 | 58.98 | 1.46 | False |
| 6000 | 1.60 / 2.14 | 3.79 / 3.79 | -23.34 | 57.07 | — | — |

## 3 · Fixed calendar replay

Event-time only. Read all local M30 warehouse partitions. Use paired `real_*_liq_usd` CoinGlass estimates only (BTC, ETH, SOL, XRP, XAU), never fitted synthetic estimates or the current toggle set. Require closed, complete bars. No publication field was found. Do not backdate the December parity snapshot. Only BTC and ETH overlap today’s enabled set. The tape is not representative of stock CFDs, spot FX, earnings or gap risk.

`scan_candles_z2_state` with Markov bidirectional, SQZ off, MIXED as a neutral universe assumption. Positive-median log1p Z over trailing 288 slots; short >2, long >3. Completed H4 EMA233, prior day state, breakout within 12 bars, ≤50 ATR extension. The scanner already vetoes excessive signed 1h movement. Prefix scores and signals checked at both cuts. Use prior price history for ATR/EMA warmup. No use of the scanner’s forward outcomes. IS Oct 19–Nov 8, validation Nov 9–18, holdout Nov 19–29, 2026 UTC. Separate flat-start books, boundary positions marked not counted as cash. No historical macro, publication or training vintage inferred. These dates have been examined before; not a virgin test.

Baseline buys/sells next M15 open after M30 BOS, not the BOS close. Drift veto 0.75R. SL 2.25 ATR from fill; TP 3.5R. Next-bar changes only. Gap exits at worse open, SL first on ambiguous bars. Test-book proxy: $20 risk, $50 total, ≤3 positions, one per represented class, one per symbol, current-day risk check, same-stamp priority Z then symbol. No FX conversion, actual margin, live order routing or quote-based spread gates simulated. Limits tie up capacity until expiry or exit. Fixed 10/20 bp total friction; not incremental on top of live costs.

**Holdout matrix · constrained book.** IS/Val/OOS are net R per fill at 1×, then holdout 2×. Remaining metrics at 2×. WR and PF on net R incl. boundary marks. Sharpe/Sortino are unannualized daily USD ratios; DD uses adverse intrabar marks. CI is daily USD mean from 4,000 circular stationary resamples (mean 3 days). HAC uses Bartlett weights, floor(n⅓) lags. DSR uses the repository skew/kurtosis adjustment and null SR dispersion 1/√(days−1). Full results for both stresses, closed-only stats, gross and net tails and paired deltas in JSON.

| Policy | n | IS | Val | OOS | OOS 2× | WR | PF | SR | So | DSR | HAC t | DD $ | Net $ | 95% $/day | Gross tail | Net tail |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| bracket | 7 | 0.939 | 2.014 | 0.866 | 0.804 | 42.9% | 2.25 | 0.48 | 1.36 | 0.168 | 2.30 | 76.20 | 112.58 | 1.88 to 18.49 | 0.0% | 57.1% |
| retest25 | 7 | 0.816 | 2.591 | 0.866 | 0.803 | 42.9% | 2.25 | 0.40 | 1.07 | 0.111 | 1.17 | 94.76 | 112.47 | -5.34 to 25.66 | 0.0% | 57.1% |
| retest382 | 5 | 0.618 | 2.600 | -0.163 | -0.227 | 20.0% | 0.75 | -0.09 | -0.12 | 0.004 | -0.26 | 98.18 | -22.68 | -14.48 to 11.67 | 0.0% | 80.0% |
| retest50 | 5 | 0.113 | 2.609 | 0.737 | 0.673 | 40.0% | 2.00 | 0.23 | 0.40 | 0.056 | 0.74 | 71.37 | 67.31 | -9.28 to 20.19 | 0.0% | 60.0% |
| retest8h | 6 | 0.391 | 2.613 | 0.433 | 0.366 | 33.3% | 1.49 | 0.14 | 0.24 | 0.026 | 0.49 | 105.84 | 43.89 | -10.47 to 18.39 | 0.0% | 66.7% |
| shelf | 7 | 0.953 | 1.571 | 0.581 | 0.502 | 42.9% | 1.74 | 0.27 | 0.67 | 0.042 | 1.37 | 76.23 | 70.27 | -2.00 to 15.00 | 0.0% | 57.1% |
| anti_chase | 6 | 0.690 | 2.014 | 0.209 | 0.146 | 33.3% | 1.19 | 0.08 | 0.15 | 0.013 | 0.26 | 93.57 | 17.56 | -9.10 to 12.91 | 0.0% | 66.7% |
| micro | 4 | 1.475 | 1.567 | -0.490 | -0.555 | 25.0% | 0.36 | -0.27 | -0.30 | 0.000 | -1.34 | 71.41 | -44.41 | -10.27 to 1.83 | 0.0% | 75.0% |
| stagnation | 7 | 0.197 | 1.189 | 1.337 | 1.274 | 42.9% | 8.30 | 0.91 | 5.37 | 0.699 | 3.76 | 57.68 | 178.42 | 8.75 to 24.15 | 0.0% | 0.0% |
| be1 | 7 | 1.021 | 2.014 | 0.866 | 0.804 | 42.9% | 2.25 | 0.48 | 1.36 | 0.168 | 2.30 | 76.20 | 112.58 | 1.88 to 18.49 | 0.0% | 57.1% |
| be125 | 7 | 0.908 | 2.014 | 0.866 | 0.804 | 42.9% | 2.25 | 0.48 | 1.36 | 0.168 | 2.30 | 76.20 | 112.58 | 1.88 to 18.49 | 0.0% | 57.1% |
| partial | 7 | 0.799 | 1.438 | 0.541 | 0.478 | 42.9% | 1.74 | 0.36 | 0.81 | 0.094 | 1.54 | 76.20 | 66.99 | -0.81 to 13.16 | 0.0% | 57.1% |
| meta | 6 | 0.285 | 2.007 | 1.190 | 1.130 | 50.0% | 3.01 | 0.57 | 1.63 | 0.276 | 2.46 | 76.20 | 135.55 | 3.23 to 21.26 | 0.0% | 50.0% |
| kelly | 7 | 0.939 | 2.014 | 0.866 | 0.804 | 42.9% | 2.25 | 0.53 | 1.50 | 0.227 | 2.44 | 76.20 | 124.07 | 2.59 to 19.55 | 0.0% | 57.1% |
| unbucketed | 7 | 0.768 | 1.159 | 0.605 | 0.550 | 42.9% | 1.85 | 0.38 | 0.93 | 0.100 | 2.09 | 112.77 | 76.95 | 0.18 to 14.05 | 0.0% | 57.1% |
| corr | 7 | 0.946 | 2.014 | 0.866 | 0.804 | 42.9% | 2.25 | 0.48 | 1.36 | 0.168 | 2.30 | 76.20 | 112.58 | 1.88 to 18.49 | 0.0% | 57.1% |
| overlay | 7 | 0.939 | 2.014 | 0.866 | 0.804 | 42.9% | 2.25 | 0.48 | 1.36 | 0.168 | 2.30 | 76.20 | 112.58 | 1.88 to 18.49 | 0.0% | 57.1% |
| avoid_open | 6 | 0.692 | 2.014 | 0.209 | 0.146 | 33.3% | 1.19 | 0.08 | 0.15 | 0.013 | 0.26 | 93.57 | 17.56 | -9.10 to 12.91 | 0.0% | 66.7% |
| avoid_close | 7 | 0.939 | 2.014 | 0.866 | 0.804 | 42.9% | 2.25 | 0.48 | 1.36 | 0.168 | 2.30 | 76.20 | 112.58 | 1.88 to 18.49 | 0.0% | 57.1% |
| early15 | 1 | -0.451 | 2.602 | -1.039 | -1.078 | 0.0% | 0.00 | -0.30 | -0.30 | 0.000 | -1.19 | 21.55 | -21.55 | -5.88 to 0.00 | 0.0% | 100.0% |

**Entry selection.** Retests are limit prices at BOS close minus direction × range × retrace fraction, good for four M30 bars or sixteen for 8h. Require strict trade-through, no price improvement, no fill-bar TP or MFE credit. These are fill proxies, not queue simulations. The following table removes book competition. Missed TP counts exclude unresolved marks.

| OOS isolated | Filled / offered | Missed TP | Missed positive marks incl. TP | Missed baseline net R | Net $ per signal 2× |
|---|---|---|---|---|---|
| bracket | 14 / 14 | 0 | 0 | 0.00 | 30.29 |
| retest25 | 8 / 14 | 2 | 6 | 12.25 | 12.78 |
| retest382 | 6 / 14 | 4 | 8 | 19.01 | 3.12 |
| retest50 | 6 / 14 | 4 | 8 | 19.01 | 9.55 |
| retest8h | 7 / 14 | 3 | 7 | 15.68 | 7.88 |
| micro | 5 / 14 | 5 | 8 | 19.75 | 1.62 |

`micro` waits for the first post-BOS M15 close beyond the BOS extreme and takes the next open. `early15` is a different population: use a fresh production watch at spike close, require the first M15 break through the spike and aligned EMA/Markov/crowding, enter next open with spike ATR. It does not condition on eventual M30 success or pretend a completed Z was known inside the spike. No test of unrecorded intrabar liquidation updates. `shelf` replaces distance by the adverse BOS/spike extreme plus 0.4 ATR. `anti_chase` vetoes BOS range >1.5 ATR.

Across all splits, 3/39 baseline stop paths had a 0.2–0.6 ATR penetration of the wider wick and complete eight-hour follow-up; 1 returned to +1R. This is a post-exit label, never a feature. The warehouse evidence does not establish widespread stop hunting.

**Why the older result differs.** The earlier archive reported 0.5763R on 333 asset-relative OOS outcomes; 249 full-panel observations were open marks. `z2_multiclass_research.py:516` does not pin the Markov/SQZ settings. `z2_exit_policy_research.py:227` splits by entry without purging overlapping labels; line 229 prices different costs. Line 345 checks pullbacks beyond an already completed TP. Its 44% statistic is not a valid pre-TP giveback probability. This corrects the earlier recommendation: the old result did not justify enabling hold-bracket. A loss-conditioned MFE rate does not count winners forfeited, fees, or replacement trades.

| Split | Policy | SL improved | TP reduced | Paired change $ 2× incl. marks |
|---|---|---|---|---|
| IS | be1 | 8 | 4 | -120.00 |
| IS | be125 | 7 | 4 | -129.00 |
| IS | partial | 6 | 13 | -169.70 |
| IS | stagnation | 11 | 6 | -266.91 |
| VAL | be1 | 1 | 2 | -193.00 |
| VAL | be125 | 1 | 2 | -187.00 |
| VAL | partial | 1 | 15 | -334.69 |
| VAL | stagnation | 3 | 7 | -493.51 |
| OOS | be1 | 0 | 0 | -17.88 |
| OOS | be125 | 0 | 0 | -16.88 |
| OOS | partial | 0 | 5 | -55.44 |
| OOS | stagnation | 4 | 2 | -65.32 |

`be1` locks gross 0 at 1R, `be125` locks gross 0.05R at 1.25R. Neither guarantees net breakeven. `partial` sells half at the next open only after 1.25R and opposite eligible Z>2. `stagnation` exits next open after 8 M30 bars if MFE <0.5R. Below: conditional remaining gross R (exit minus current mark) for still-open, stalled entries. Negative means holding hurt. The sign changed across splits; see JSON for 6/8/10/12 bars.

| Split / elapsed / state / current R | n | E[remaining R] |
|---|---|---|
| IS/8/stalled/negative | 12 | 1.200 |
| IS/8/stalled/nonnegative | 5 | -0.210 |
| OOS/8/stalled/negative | 3 | -0.745 |
| OOS/8/stalled/nonnegative | 3 | 1.840 |
| VAL/8/stalled/negative | 10 | 2.143 |
| VAL/8/stalled/nonnegative | 1 | 3.255 |

**Meta model.** Expanding ridge-logit, L2=10, unpenalized intercept. Refit on ≥15 prior resolved outcomes, both classes, strictly before each decision; normalize on training history, impute missing standardized values to zero. Cold start uses baseline. Target = TP before stop. This is prequential testing, not a fixed model trained on future labels. Inputs: spike Z, log long/short ratio, prior same-side cluster, BOS range/body/ATR, CLV, rejection wick, EMA slope and standardized extension, simple 30m/1h RSI, trailing Garman–Klass and ATR ranks, taker delta, prior-bar BTC/ETH flow, funding, OI and price/OI signs. No timestamped Coinbase, L2, ETF, earnings or value-area series joined. No optimization of missing variables.

`meta` admits p≥0.25. `kelly` uses half of (p×gain−(1−p)×loss)/(gain×loss) on a fixed $5,000 base with 1× cost-adjusted payoff; scalar clipped to 0.5–1.5, then $20 hard cap. This is a research throttle, potentially below the launcher floor. `unbucketed` keeps book limits; `corr` substitutes signed aligned 240-bar log-return correlation ≥0.70, ≥60 observations, same-class fallback on missing data. `overlay` adds this veto to static limits. No aligned AMD/NVDA series for a measured beta. Avoid-open and avoid-close are calendar proxies, not earnings blackouts.

## 4 · Account survival scenarios

**Not pass forecasts.** 10,000 stationary resamples of the 11 holdout UTC days, 60-day horizon, geometric mean block 3 days. Start $5,000. Resample each day’s closed net cash, ordered exit flags and adverse intraday equity relative to opening balance together. Count end-of-day realized balance ≥$5,200 / ≥$5,500 before a breach; check daily $150 and total **assumed $500** loss floor first. No contract-specific overall rule verified; $400/$600 scenarios in JSON. These are analytical boundaries, not verified firm terms. Carry and pending state are not rebuilt across resampled block seams. Medians count successful paths only. VaR and worst-1% mean use signed 60-day losses, continuing after targets and stopping at breach. Streak uses gross SL/gap exits; same-day ordering is approximate on breach. No new extreme can be generated outside observed day shocks. With so few days, near-certain simulated passes and zero breaches are especially unreliable.

| Policy | Cost | +200 p / days / closes | +500 p / days / closes | Breach | ≥5 SL | Worst run | VaR95 $ | CVaR99 $ | +200 omit best day |
|---|---|---|---|---|---|---|---|---|---|
| bracket | 1 | 99.60% / 17.0 / 10.0 | 83.73% / 40.0 / 26.0 | 0.0% | 47.4% | 17 | -336.07 | -126.57 | 83.7% |
| bracket | 2 | 99.12% / 17.0 / 10.0 | 76.69% / 42.0 / 27.0 | 0.0% | 47.4% | 17 | -288.45 | -74.05 | 75.0% |
| retest25 | 1 | 97.73% / 16.0 / 11.0 | 77.04% / 37.0 / 24.0 | 0.0% | 78.3% | 22 | -205.31 | 68.42 | 12.2% |
| retest25 | 2 | 96.86% / 16.0 / 11.0 | 71.19% / 39.0 / 25.0 | 0.0% | 78.3% | 22 | -158.81 | 116.52 | 10.1% |
| retest382 | 1 | 12.01% / 33.0 / 14.0 | 0.07% / 47.0 / 18.0 | 0.8% | 94.7% | 29 | 362.14 | 509.53 | 0.0% |
| retest382 | 2 | 10.43% / 31.0 / 11.0 | 0.05% / 48.0 / 21.0 | 1.6% | 94.7% | 29 | 403.15 | 525.33 | 0.0% |
| retest50 | 1 | 90.40% / 22.0 / 10.0 | 40.13% / 46.0 / 21.0 | 0.0% | 66.9% | 21 | -39.98 | 175.95 | 26.2% |
| retest50 | 2 | 88.09% / 22.0 / 10.0 | 33.19% / 46.0 / 20.0 | 0.0% | 66.9% | 21 | -0.57 | 218.27 | 22.3% |
| retest8h | 1 | 78.30% / 28.0 / 15.0 | 18.07% / 50.0 / 26.0 | 0.0% | 78.3% | 22 | 32.55 | 250.85 | 10.1% |
| retest8h | 2 | 71.66% / 28.0 / 14.0 | 12.87% / 50.0 / 25.0 | 0.0% | 78.3% | 22 | 77.70 | 299.96 | 6.6% |
| shelf | 1 | 77.57% / 31.0 / 17.0 | 10.14% / 51.0 / 26.0 | 0.0% | 61.8% | 21 | -2.01 | 183.35 | 9.3% |
| shelf | 2 | 66.03% / 33.0 / 18.0 | 6.09% / 51.0 / 27.0 | 0.0% | 61.8% | 21 | 58.00 | 249.51 | 5.7% |
| anti_chase | 1 | 9.60% / 34.0 / 14.0 | 0.02% / 55.0 / 23.0 | 0.9% | 95.4% | 27 | 365.84 | 510.34 | 0.0% |
| anti_chase | 2 | 6.14% / 34.0 / 14.0 | 0.01% / 52.0 / 24.0 | 1.9% | 95.4% | 27 | 405.85 | 526.95 | 0.0% |
| micro | 1 | 0.00% / — / — | 0.00% / — / — | 2.1% | 100.0% | 25 | 472.89 | 527.49 | 0.0% |
| micro | 2 | 0.00% / — / — | 0.00% / — / — | 6.8% | 100.0% | 23 | 505.88 | 531.27 | 0.0% |
| stagnation | 1 | 100.00% / 13.0 / 8.0 | 99.96% / 29.0 / 18.0 | 0.0% | 0.0% | 0 | -752.12 | -583.23 | 100.0% |
| stagnation | 2 | 100.00% / 13.0 / 8.0 | 99.83% / 31.0 / 20.0 | 0.0% | 0.0% | 0 | -703.57 | -535.44 | 100.0% |
| be1 | 1 | 99.60% / 17.0 / 10.0 | 83.73% / 40.0 / 26.0 | 0.0% | 47.4% | 17 | -336.07 | -126.57 | 83.7% |
| be1 | 2 | 99.12% / 17.0 / 10.0 | 76.69% / 42.0 / 27.0 | 0.0% | 47.4% | 17 | -288.45 | -74.05 | 75.0% |
| be125 | 1 | 99.60% / 17.0 / 10.0 | 83.73% / 40.0 / 26.0 | 0.0% | 47.4% | 17 | -336.07 | -126.57 | 83.7% |
| be125 | 2 | 99.12% / 17.0 / 10.0 | 76.69% / 42.0 / 27.0 | 0.0% | 47.4% | 17 | -288.45 | -74.05 | 75.0% |
| partial | 1 | 93.95% / 24.0 / 15.0 | 36.90% / 49.0 / 30.0 | 0.0% | 47.4% | 17 | -127.18 | 53.58 | 31.0% |
| partial | 2 | 90.13% / 26.0 / 16.0 | 27.33% / 51.0 / 31.0 | 0.0% | 47.4% | 17 | -78.38 | 108.20 | 20.9% |
| meta | 1 | 99.92% / 14.0 / 7.0 | 93.07% / 36.0 / 20.0 | 0.0% | 41.5% | 17 | -431.40 | -217.07 | 95.4% |
| meta | 2 | 99.82% / 14.0 / 7.0 | 90.06% / 38.0 / 20.0 | 0.0% | 41.5% | 17 | -388.60 | -171.11 | 92.9% |
| kelly | 1 | 99.82% / 15.0 / 10.0 | 89.42% / 38.0 / 24.0 | 0.0% | 47.4% | 17 | -387.22 | -174.22 | 91.2% |
| kelly | 2 | 99.60% / 16.0 / 10.0 | 85.25% / 40.0 / 25.0 | 0.0% | 47.4% | 17 | -341.35 | -125.31 | 86.9% |
| unbucketed | 1 | 79.95% / 27.0 / 15.0 | 20.10% / 48.0 / 27.0 | 0.0% | 74.0% | 23 | 43.85 | 240.34 | 6.0% |
| unbucketed | 2 | 75.26% / 26.0 / 14.0 | 16.35% / 49.0 / 26.0 | 0.0% | 74.0% | 22 | 86.90 | 286.30 | 4.5% |
| corr | 1 | 99.60% / 17.0 / 10.0 | 83.73% / 40.0 / 26.0 | 0.0% | 47.4% | 17 | -336.07 | -126.57 | 83.7% |
| corr | 2 | 99.12% / 17.0 / 10.0 | 76.69% / 42.0 / 27.0 | 0.0% | 47.4% | 17 | -288.45 | -74.05 | 75.0% |
| overlay | 1 | 99.60% / 17.0 / 10.0 | 83.73% / 40.0 / 26.0 | 0.0% | 47.4% | 17 | -336.07 | -126.57 | 83.7% |
| overlay | 2 | 99.12% / 17.0 / 10.0 | 76.69% / 42.0 / 27.0 | 0.0% | 47.4% | 17 | -288.45 | -74.05 | 75.0% |
| avoid_open | 1 | 9.60% / 34.0 / 14.0 | 0.02% / 55.0 / 23.0 | 0.9% | 95.4% | 27 | 365.84 | 510.34 | 0.0% |
| avoid_open | 2 | 6.14% / 34.0 / 14.0 | 0.01% / 52.0 / 24.0 | 1.9% | 95.4% | 27 | 405.85 | 526.95 | 0.0% |
| avoid_close | 1 | 99.60% / 17.0 / 10.0 | 83.73% / 40.0 / 26.0 | 0.0% | 47.4% | 17 | -336.07 | -126.57 | 83.7% |
| avoid_close | 2 | 99.12% / 17.0 / 10.0 | 76.69% / 42.0 / 27.0 | 0.0% | 47.4% | 17 | -288.45 | -74.05 | 75.0% |
| early15 | 1 | 0.00% / — / — | 0.00% / — / — | 0.0% | 69.9% | 12 | 166.21 | 215.86 | 0.0% |
| early15 | 2 | 0.00% / — / — | 0.00% / — / — | 0.0% | 69.9% | 12 | 172.42 | 223.93 | 0.0% |

`mc_recovery` in JSON starts at the frozen equity with the same absolute targets and assumes no inherited positions. It is a stress scenario, not the actual open book. The simulation does not model minimum trading days, session rules, rejected orders, earnings gaps, spread tails, swaps or profit distributions outside this sample.

## 5 · Ranked engineering decisions

Ranked by control priority, not by maximizing holdout profit. The first three are correctness work: no defensible WR, PF or equity lift can be assigned without historical fills. The last two are rejected shadow experiments. No code or account setting has been changed by this audit.

1. **Reconcile one account snapshot.** `engine/live_trade_store.py:985` → `update_open_marks`: group deals by login, stable position ID and unique deal ticket; include IN, OUT, INOUT and OUT_BY profit + commission + fee + swap once. Separate cash operations. Publish balance, equity, marks and broker-clock correction from one probe. Reject if cash or equity reconciliation exceeds one account cent or if a ticket lacks an unambiguous owner. Reconstruct YFI before treating it as a gap.

2. **Size the actual protection.** `engine/z2_live_executor.py:1818` → `_execute_fresh_signals`, `scripts/mt5_order_risk.py:38` → `size_order`: solve the broker lot grid with `−order_calc_profit(side, symbol, lots, adverse_fill, server_SL) + fees ≤ min($20, factor room, book room, daily room, overall room)`. For a short use executable ask at exit; do not add spread twice. Recheck after fill. Reject uncertain or over-budget sizes, gaps outside stress and unresolved orders. Compare submitted and confirmed ticket, volume, stop and price; do not increase minimum-lot exceptions.

3. **Capture events, not hindsight.** `engine/liq_z2_tracker.py:939` → `scan_candles_z2_state`, `engine/mt5_gui_executor.py:351` → `place_market_order_via_gui`, `engine/z2_live_executor.py:1442` → `_track_gui_position_states`: record first-seen source/version, gate snapshot, rejected candidates, signal, submit and acknowledgement clocks, bid/ask and depth. For shorts measure MFE on ask lows, longs bid highs, only after fill. Reject stale or untimeable observations. A GUI advisory is not a venue amendment.

4. **Retain the static cap as the control.** `engine/z2_live_executor.py:1591` → `_signed_return_corr`: shadow `overlay`, never replace the static family rule on this evidence. Record rejected same-factor opportunities, all manual and pending risk. Reject if missing joint history weakens the static cap or if the stressed paired lower bound is nonpositive.

5. **Shadow stagnation, not an automatic BE.** `engine/z2_live_executor.py:1202` → `_manage_trailing_stops`: test the next-open time rule specified above without routing orders. Reject on weaker validation, increased DD, failed sensitivity or if the executable route cannot implement it. Do not substitute a simulated partial for an actual GUI exit.

| Observed vs bracket 2× | ΔWR pp | ΔPF | ΔOOS $ | ΔVal $ | Paired 95% $/day | ±20% OOS $ range |
|---|---|---|---|---|---|---|
| retest25 | 0.00 | -0.00 | -0.11 | -42.99 | -13.60 to 12.25 | 43.90 to 112.48 |
| retest382 | -22.86 | -1.50 | -135.26 | -42.41 | -25.32 to 1.95 | -22.68 to 67.32 |
| retest50 | -2.86 | -0.25 | -45.26 | -41.89 | -19.40 to 9.38 | -22.68 to 90.93 |
| retest8h | -9.52 | -0.76 | -68.69 | -40.91 | -18.05 to 6.35 | -22.68 to 133.88 |
| shelf | 0.00 | -0.50 | -42.31 | -14.08 | -6.84 to -1.30 | 69.96 to 70.51 |
| anti_chase | -9.52 | -1.05 | -95.02 | 0.00 | -18.35 to -0.80 | 17.56 to 85.26 |
| micro | -17.86 | -1.89 | -156.98 | -75.00 | -22.36 to -6.05 | — |
| stagnation | 0.00 | 6.05 | 65.84 | -82.52 | 1.03 to 11.09 | 116.97 to 177.56 |
| be1 | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 to 0.00 | 112.58 to 112.58 |
| be125 | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 to 0.00 | 112.58 to 112.58 |
| partial | 0.00 | -0.50 | -45.59 | -57.55 | -6.50 to -1.95 | 48.91 to 76.10 |
| meta | 7.14 | 0.77 | 22.98 | -1.39 | 0.00 to 6.27 | 135.55 to 135.55 |
| kelly | 0.00 | 0.00 | 11.49 | -34.20 | 0.00 to 3.13 | 124.07 to 124.07 |
| unbucketed | 0.00 | -0.39 | -35.63 | -17.06 | -9.75 to 1.98 | — |
| corr | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 to 0.00 | 112.58 to 112.58 |
| overlay | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 to 0.00 | 112.58 to 112.58 |
| avoid_open | -9.52 | -1.05 | -95.02 | 0.00 | -18.35 to -0.80 | — |
| avoid_close | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 to 0.00 | — |
| early15 | -42.86 | -2.25 | -134.13 | -42.39 | -21.88 to -2.86 | — |

One-at-a-time ±20% perturbations of nonzero numeric policy knobs, rounding discrete bars. Fixed identity thresholds, market clocks, book limits and data windows are design constants, not fitted knobs. Block size and loss-limit sensitivity are reported separately. The full trial count includes perturbations. No parameter search or OOS-selected winner. These are sample differences, not expected dollar gains.

**Release gate:** no deployment before a new forward-only sample with complete point-in-time evidence, logged borrow/spread/slippage, unambiguous broker identity and verified account rules. Lock one candidate before testing. Require positive 2× paired lower 95% bounds in validation and holdout, DSR ≥0.95, no worsening of stressed DD or tail rate, and positive stressed deltas across all perturbations. Require no unresolved reconciliation errors. Until then, no risk increase or target-driven sizing. Post-funding: start in shadow, then an operator-approved reduced-size pilot only after those gates; roll back on any failure and require a fresh holdout before scaling.

## Appendix · Heterogeneity and data coverage

One-sided exact binomial tests against gross bracket break-even 1/4.5 with Benjamini–Hochberg across all closed paper symbols. Beta-binomial prior fitted by marginal likelihood within classes containing ≥5 symbols, pooled otherwise. Posterior EV assumes fixed −1/+3.5 payoffs less mean double cost, not gap-proof. Priors are retrospective only. Per-symbol DSR uses close-ordered net R at 2× where estimable, not the daily portfolio series. No name clears a 5% false-discovery cutoff. Even a perfect historical record is not promotion evidence.

| DRY | W/n | Gross $ | Cost $ | Net 2× $ | Shrunk WR | 95% WR | Shrunk 2× R | q | DSR |
|---|---|---|---|---|---|---|---|---|---|
| AAPL | 2/9 | -10.00 | 17.27 | -44.54 | 26.4% | 10.5% to 46.5% | -0.16 | 1.00 | 0.01 |
| AAVE | 2/12 | -87.50 | 5.54 | -98.58 | 25.9% | 9.1% to 47.6% | 0.09 | 1.00 | 0.01 |
| ADS | 1/1 | 17.50 | 0.45 | 16.60 | 34.7% | 12.8% to 60.9% | 0.38 | 1.00 | — |
| AMD | 1/4 | -8.75 | 1.84 | -12.43 | 28.4% | 10.1% to 51.6% | 0.18 | 1.00 | — |
| AMZN | 0/8 | -95.00 | 11.43 | -117.86 | 17.9% | 5.0% to 36.7% | -0.44 | 1.00 | 0.00 |
| AU200 | 2/3 | 20.00 | 8.80 | 2.40 | 47.6% | 22.5% to 73.3% | 0.47 | 1.00 | — |
| AUDCAD | 2/5 | 51.25 | 24.98 | 1.29 | 43.4% | 25.6% to 62.2% | -0.02 | 1.00 | 0.01 |
| AUDCHF | 0/4 | -42.50 | 13.17 | -68.84 | 37.3% | 20.1% to 56.4% | 0.09 | 1.00 | — |
| AUDJPY | 0/1 | -7.50 | 2.30 | -12.10 | 42.3% | 23.2% to 62.6% | 0.29 | 1.00 | — |
| AUDSGD | 2/4 | 60.00 | 13.91 | 32.18 | 45.1% | 26.8% to 64.2% | 0.05 | 1.00 | — |
| AUDUSD | 5/12 | 138.75 | 67.41 | 3.93 | 43.3% | 27.3% to 60.1% | 0.13 | 1.00 | 0.01 |
| BABA | 2/9 | 1.25 | 10.08 | -18.91 | 26.4% | 10.5% to 46.5% | -0.01 | 1.00 | 0.01 |
| BCH | 4/8 | 111.25 | 4.09 | 103.07 | 47.3% | 23.0% to 72.4% | 1.04 | 1.00 | 0.16 |
| BTC | 4/5 | 65.00 | 1.34 | 62.32 | 60.1% | 31.5% to 85.3% | 1.60 | 1.00 | 0.54 |
| CADCHF | 1/2 | 37.50 | 13.29 | 10.92 | 44.7% | 25.7% to 64.6% | 0.13 | 1.00 | — |
| CHINA50 | 2/3 | 90.00 | 7.93 | 74.14 | 47.6% | 22.5% to 73.3% | 0.79 | 1.00 | — |
| DASH | 8/10 | 205.00 | 4.31 | 196.38 | 66.3% | 42.3% to 86.4% | 1.89 | 1.00 | 0.80 |
| ETH | 7/13 | 106.50 | 5.99 | 94.52 | 50.6% | 29.0% to 72.1% | 1.18 | 1.00 | 0.38 |
| EURCHF | 1/3 | 37.50 | 15.71 | 6.08 | 42.9% | 24.5% to 62.4% | -0.22 | 1.00 | — |
| EURGBP | 1/3 | 22.50 | 28.56 | -34.62 | 42.9% | 24.5% to 62.4% | -0.34 | 1.00 | — |
| EURJPY | 2/4 | 75.00 | 32.07 | 10.86 | 45.1% | 26.8% to 64.2% | -0.04 | 1.00 | — |
| EURUSD | 4/5 | 143.75 | 22.25 | 99.25 | 50.9% | 32.4% to 69.3% | 0.28 | 1.00 | 0.32 |
| FR40 | 2/4 | 47.50 | 10.38 | 26.74 | 44.3% | 20.6% to 69.5% | 0.49 | 1.00 | — |
| GBPAUD | 0/1 | -5.00 | 2.07 | -9.14 | 42.3% | 23.2% to 62.6% | 0.07 | 1.00 | — |
| GBPCAD | 4/4 | 113.75 | 18.76 | 76.23 | 52.9% | 33.9% to 71.5% | 0.12 | 1.00 | — |
| GBPNZD | 0/3 | -30.37 | 12.34 | -55.05 | 38.8% | 21.0% to 58.4% | -0.17 | 1.00 | — |
| GBPSGD | 1/2 | 2.50 | 13.37 | -24.24 | 44.7% | 25.7% to 64.6% | -0.41 | 1.00 | — |
| GBPUSD | 1/2 | 11.25 | 12.69 | -14.13 | 44.7% | 25.7% to 64.6% | -0.15 | 1.00 | — |
| GOOGL | 2/6 | 20.00 | 6.14 | 7.72 | 30.7% | 12.5% to 52.9% | 0.15 | 1.00 | 0.02 |
| HK50 | 5/10 | 212.50 | 23.68 | 165.14 | 46.0% | 25.4% to 67.2% | 0.67 | 1.00 | 0.11 |
| JP225 | 2/13 | -70.00 | 20.12 | -110.24 | 27.2% | 11.6% to 46.5% | -0.03 | 1.00 | 0.00 |
| MC | 3/3 | 131.25 | 3.73 | 123.79 | 43.2% | 20.4% to 67.6% | 0.75 | 1.00 | — |
| MSFT | 3/7 | 105.00 | 10.26 | 84.48 | 34.3% | 15.5% to 56.1% | 0.34 | 1.00 | 0.05 |
| NDX100 | 1/7 | -33.75 | 7.67 | -49.09 | 30.8% | 12.1% to 53.7% | 0.15 | 1.00 | 0.01 |
| NVDA | 1/8 | -60.00 | 5.08 | -70.16 | 22.8% | 7.9% to 42.8% | -0.12 | 1.00 | 0.01 |
| NZDCAD | 1/4 | -18.75 | 20.57 | -59.89 | 41.2% | 23.4% to 60.4% | 0.04 | 1.00 | — |
| NZDCHF | 1/4 | -20.00 | 17.07 | -54.14 | 41.2% | 23.4% to 60.4% | 0.09 | 1.00 | — |
| NZDSGD | 0/2 | -22.50 | 11.32 | -45.14 | 40.5% | 22.1% to 60.4% | -0.19 | 1.00 | — |
| NZDUSD | 4/6 | 126.25 | 21.76 | 82.73 | 49.1% | 31.0% to 67.3% | 0.50 | 1.00 | 0.20 |
| QQQ | 2/6 | 55.00 | 9.74 | 35.52 | 38.8% | 17.5% to 62.7% | 0.51 | 1.00 | 0.02 |
| SPY | 8/13 | 266.25 | 31.55 | 203.15 | 52.9% | 33.0% to 72.3% | 0.98 | 1.00 | 0.40 |
| STOXX50 | 0/1 | -5.00 | 0.74 | -6.48 | 38.3% | 13.8% to 66.8% | 0.43 | 1.00 | — |
| SWISS20 | 1/3 | -2.50 | 5.09 | -12.68 | 40.1% | 16.6% to 66.4% | 0.40 | 1.00 | — |
| UK100 | 1/7 | -46.25 | 24.54 | -95.33 | 30.8% | 12.1% to 53.7% | -0.23 | 1.00 | 0.01 |
| US2000 | 3/3 | 157.50 | 7.07 | 143.36 | 55.1% | 29.1% to 79.7% | 1.17 | 1.00 | — |
| US30 | 1/1 | 26.25 | 1.30 | 23.65 | 47.2% | 20.4% to 74.9% | 0.78 | 1.00 | — |
| USDCHF | 4/5 | 195.00 | 29.82 | 135.36 | 50.9% | 32.4% to 69.3% | 0.50 | 1.00 | 0.37 |
| XAU | 0/8 | -112.50 | 13.58 | -139.66 | 17.7% | 3.4% to 40.3% | -0.45 | 1.00 | 0.00 |
| XLM | 2/8 | 21.25 | 3.38 | 14.49 | 33.2% | 12.2% to 58.7% | 0.41 | 1.00 | 0.01 |
| XMR | 1/10 | -82.50 | 4.99 | -92.48 | 22.9% | 6.6% to 45.5% | -0.04 | 1.00 | 0.01 |
| YFI | 5/11 | 75.00 | 5.25 | 64.50 | 44.9% | 22.9% to 68.0% | 0.91 | 1.00 | 0.15 |

| Archive only / unstacked | OOS n | Gross EV | 1× EV | 2× EV |
|---|---|---|---|---|
| BTC | 3 | 1.3742 | 1.3210 | 1.2678 |
| ETH | 3 | 3.0425 | 3.0002 | 2.9579 |
| SOL | 2 | 0.0559 | 0.0057 | -0.0445 |
| XAU | 2 | 1.2500 | 1.1621 | 1.0741 |
| XRP | 4 | 1.7235 | 1.6696 | 1.6158 |

SOL flips negative at double modeled cost, not proven empirical broker spread. No defensible empirical negative-EV list exists without fill-time spreads and matched overnight paths. BABA, EURGBP, GBPSGD and GBPUSD went from positive paper gross to negative after double cost in the selected ledger, not in a blind holdout. The December parity snapshot is a cross-section only; a minimum lot near the risk band can leave no second affordable increment. Do not apply current specs to older trades.

| Parity symbol | MT5 | Tick | Lot step | Min lot $ | Spread/stop |
|---|---|---|---|---|---|
| BTC | BTCUSD | 0.01 | 0.01 | 6.36 | 3.8% |
| ETH | ETHUSD | 0.01 | 0.01 | 0.21 | 10.7% |
| EURUSD | EURUSD | 1e-05 | 0.01 | 1.65 | 1.2% |
| GBPUSD | GBPUSD | 1e-05 | 0.01 | 1.9 | 1.1% |
| AUDUSD | AUDUSD | 1e-05 | 0.01 | 1.47 | 2.8% |
| USDCAD | USDCAD | 1e-05 | 0.01 | 1.13 | 2.5% |
| USDCHF | USDCHF | 1e-05 | 0.01 | 2.4 | 4.5% |
| NZDUSD | NZDUSD | 1e-05 | 0.01 | 1.19 | 2.6% |
| SPY | SPX500 | 0.01 | 0.01 | 2.31 | 3.3% |
| HK50 | HK50 | 0.01 | 0.01 | 1.7 | 6.0% |
| US30 | US30 | 0.01 | 0.01 | 14.71 | 1.5% |
| GER30 | GER30 | 0.01 | 0.01 | 15.71 | 1.4% |
| UK100 | UK100 | 0.01 | 0.01 | 5.13 | 4.8% |
| FR40 | FRA40 | 0.01 | 0.01 | 4.54 | 5.0% |
| AU200 | AUS200 | 0.01 | 0.01 | 1.99 | 9.8% |
| US2000 | US2000 | 0.1 | 0.01 | 1.16 | 7.4% |
| SWISS20 | SWI20 | 0.01 | 0.01 | 8.79 | 9.9% |
| EURJPY | EURJPY | 0.001 | 0.01 | 1.37 | 2.3% |
| AUDJPY | AUDJPY | 0.001 | 0.01 | 1.4 | 4.6% |
| GBPCAD | GBPCAD | 1e-05 | 0.01 | 1.46 | 6.0% |
| AUDCAD | AUDCAD | 1e-05 | 0.01 | 1.27 | 6.4% |

**Reproduction.** From repo root: `python -B liquidation_terminal/scripts/z2_stop_audit.py` uses the adjacent frozen SQLite extract; `--render` only regenerates tables and CSV. `--refresh` deliberately replaces the frozen cohort with a new read-only sample; treat the dated narrative as specific to this run. The JSON records SHA-256 inputs, split epochs, raw logs, ordered opportunities, event IDs, per-configuration stats, cash scenarios and sensitivities. CSV gives one row per closed ticket; empty fields mean unavailable, not zero. NY labels use New York civil time weekdays 09:30–11:00 / 11:00–15:00 / 15:00–16:00; otherwise Asia 00–07 UTC, London 07–14:30, other hours residual. No exchange holiday calendar used.
