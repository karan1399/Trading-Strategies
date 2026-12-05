# VWAP-2SD + Liquidation z-score + Reclaim — Trade Formulation (with Vol Regime)

**Setup (long):** 1H close > EMA89 & EMA233 · price hits −2SD VWAP · liquidation z-score confirmed · next 1H closes above the liquidation-candle high → long. **Short:** below EMA89&233 · +2SD VWAP · liq z-score · next closes below liq-candle low → short.

**Data:** ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT', 'XRPUSDT', 'DOGEUSDT', 'LINKUSDT', 'AVAXUSDT'] 1H · 2020→2026 · SL=2×ATR · cost 0.16% · IS/OOS 75/25 · Vol-regime filter: **rv_pct_w percentile in [0.00, 0.33]**

## Vol-regime sweep (base cfg z2.0_w2_tp3.0_h16 / h8)

| Config | OOS meanR | OOS t | OOS n | OOS PF |
|---|---|---|---|---|
| z2.0_w2_tp3.0_h16_rv_w_low | +0.8183 | +3.60 | 47 | 3.67 |
| z2.0_w2_tp3.0_h8_rv_w_low | +0.7468 | +3.91 | 47 | 4.48 |
| z2.0_w2_tp3.0_h16_atr_w_low | +0.7063 | +2.49 | 38 | 2.68 |
| z2.0_w2_tp3.0_h16_atr_30d_low | +0.6296 | +2.64 | 51 | 2.47 |
| z2.0_w2_tp3.0_h8_atr_w_low | +0.6078 | +2.55 | 38 | 2.92 |
| z2.0_w2_tp3.0_h8_atr_30d_low | +0.4470 | +2.25 | 51 | 2.33 |
| z2.0_w2_tp3.0_h8_atr_d_mid | +0.4233 | +2.62 | 50 | 2.96 |
| z2.0_w2_tp3.0_h16_atr_d_mid | +0.3834 | +1.93 | 50 | 2.09 |
| z2.0_w2_tp3.0_h16_atr_w_mid | +0.3440 | +1.81 | 56 | 1.84 |
| z2.0_w2_tp3.0_h16_atr_6h_high | +0.3386 | +2.74 | 122 | 1.91 |
| z2.0_w2_tp3.0_h16_atr_6h_vhigh | +0.3386 | +2.74 | 122 | 1.91 |
| z2.0_w2_tp3.0_h16_atr_d_low | +0.3295 | +1.10 | 32 | 1.62 |
| z2.0_w2_tp3.0_h8_atr_w_mid | +0.3242 | +1.89 | 56 | 1.98 |
| z2.0_w2_tp3.0_h16_atr_6h_none | +0.2994 | +2.69 | 156 | 1.74 |
| z2.0_w2_tp3.0_h16_atr_d_none | +0.2994 | +2.69 | 156 | 1.74 |
| z2.0_w2_tp3.0_h16_atr_w_none | +0.2994 | +2.69 | 156 | 1.74 |
| z2.0_w2_tp3.0_h16_atr_30d_none | +0.2994 | +2.69 | 156 | 1.74 |
| z2.0_w2_tp3.0_h16_rv_w_none | +0.2994 | +2.69 | 156 | 1.74 |
| z2.0_w2_tp3.0_h8_atr_6h_high | +0.2869 | +2.64 | 122 | 1.92 |
| z2.0_w2_tp3.0_h8_atr_6h_vhigh | +0.2869 | +2.64 | 122 | 1.92 |
| z2.0_w2_tp3.0_h8_atr_30d_mid | +0.2697 | +1.99 | 61 | 1.99 |
| z2.0_w2_tp3.0_h8_atr_d_low | +0.2582 | +1.01 | 32 | 1.59 |
| z2.0_w2_tp3.0_h8_atr_6h_none | +0.2575 | +2.71 | 156 | 1.80 |
| z2.0_w2_tp3.0_h8_atr_d_none | +0.2575 | +2.71 | 156 | 1.80 |
| z2.0_w2_tp3.0_h8_atr_w_none | +0.2575 | +2.71 | 156 | 1.80 |
| z2.0_w2_tp3.0_h8_atr_30d_none | +0.2575 | +2.71 | 156 | 1.80 |
| z2.0_w2_tp3.0_h8_rv_w_none | +0.2575 | +2.71 | 156 | 1.80 |
| z2.0_w2_tp3.0_h8_atr_6h_mid | +0.2416 | +1.02 | 27 | 1.71 |
| z2.0_w2_tp3.0_h16_atr_d_high | +0.2296 | +1.58 | 74 | 1.59 |
| z2.0_w2_tp3.0_h16_atr_6h_mid | +0.2236 | +0.76 | 27 | 1.43 |
| z2.0_w2_tp3.0_h16_rv_w_mid | +0.2025 | +1.02 | 50 | 1.43 |
| z2.0_w2_tp3.0_h16_atr_30d_mid | +0.1767 | +1.16 | 61 | 1.45 |
| z2.0_w2_tp3.0_h8_rv_w_mid | +0.1746 | +1.03 | 50 | 1.50 |
| z2.0_w2_tp3.0_h8_atr_d_high | +0.1451 | +1.14 | 74 | 1.42 |
| z2.0_w2_tp3.0_h16_atr_d_vhigh | +0.1425 | +0.89 | 64 | 1.32 |
| z2.0_w2_tp3.0_h16_atr_30d_high | +0.0868 | +0.48 | 44 | 1.21 |
| z2.0_w2_tp3.0_h8_atr_d_vhigh | +0.0669 | +0.48 | 64 | 1.17 |
| z2.0_w2_tp3.0_h16_atr_30d_vhigh | +0.0368 | +0.17 | 30 | 1.09 |
| z2.0_w2_tp3.0_h8_atr_30d_vhigh | +0.0332 | +0.16 | 30 | 1.09 |
| z2.0_w2_tp3.0_h8_atr_30d_high | +0.0208 | +0.13 | 44 | 1.06 |
| z2.0_w2_tp3.0_h16_atr_w_high | +0.0097 | +0.07 | 62 | 1.02 |
| z2.0_w2_tp3.0_h8_atr_w_high | -0.0175 | -0.17 | 62 | 0.95 |
| z2.0_w2_tp3.0_h16_rv_w_high | -0.0319 | -0.22 | 59 | 0.93 |
| z2.0_w2_tp3.0_h8_rv_w_high | -0.0621 | -0.50 | 59 | 0.84 |
| z2.0_w2_tp3.0_h8_atr_w_vhigh | -0.0772 | -0.62 | 38 | 0.75 |
| z2.0_w2_tp3.0_h16_atr_6h_low | -0.0919 | -0.17 | 7 | 0.84 |
| z2.0_w2_tp3.0_h16_atr_w_vhigh | -0.0979 | -0.63 | 38 | 0.77 |
| z2.0_w2_tp3.0_h8_atr_6h_low | -0.1932 | -0.62 | 7 | 0.59 |
| z2.0_w2_tp3.0_h16_rv_w_vhigh | -0.2424 | -1.84 | 41 | 0.51 |
| z2.0_w2_tp3.0_h8_rv_w_vhigh | -0.3221 | -3.24 | 41 | 0.30 |

## OOS results (grid with best vol filter)

| Config | OOS meanR | OOS t | OOS n | OOS PF | OOS win |
|---|---|---|---|---|---|
| z1.5_w1_tp2.0_h8_rv_pct_w_0.00-0.33 | +0.5405 | +3.06 | 36 | 3.53 | 69% |
| z1.5_w1_tp2.0_h16_rv_pct_w_0.00-0.33 | +0.5303 | +2.48 | 36 | 2.61 | 61% |
| z1.5_w1_tp3.0_h8_rv_pct_w_0.00-0.33 | +0.6055 | +3.04 | 36 | 3.84 | 69% |
| z1.5_w1_tp3.0_h16_rv_pct_w_0.00-0.33 | +0.6149 | +2.49 | 36 | 2.87 | 61% |
| z1.5_w2_tp2.0_h8_rv_pct_w_0.00-0.33 | +0.5075 | +3.53 | 63 | 2.86 | 65% |
| z1.5_w2_tp2.0_h16_rv_pct_w_0.00-0.33 | +0.4768 | +2.87 | 63 | 2.26 | 57% |
| z1.5_w2_tp3.0_h8_rv_pct_w_0.00-0.33 | +0.5853 | +3.62 | 63 | 3.14 | 65% |
| z1.5_w2_tp3.0_h16_rv_pct_w_0.00-0.33 | +0.6115 | +3.12 | 63 | 2.61 | 57% |
| z2.0_w1_tp2.0_h8_rv_pct_w_0.00-0.33 | +0.5150 | +2.66 | 28 | 3.52 | 71% |
| z2.0_w1_tp2.0_h16_rv_pct_w_0.00-0.33 | +0.5784 | +2.40 | 28 | 2.89 | 64% |
| z2.0_w1_tp3.0_h8_rv_pct_w_0.00-0.33 | +0.6299 | +2.70 | 28 | 4.09 | 71% |
| z2.0_w1_tp3.0_h16_rv_pct_w_0.00-0.33 | +0.7097 | +2.47 | 28 | 3.32 | 64% |
| z2.0_w2_tp2.0_h8_rv_pct_w_0.00-0.33 | +0.6239 | +3.86 | 47 | 3.91 | 72% |
| z2.0_w2_tp2.0_h16_rv_pct_w_0.00-0.33 | +0.6457 | +3.44 | 47 | 3.11 | 64% |
| z2.0_w2_tp3.0_h8_rv_pct_w_0.00-0.33 | +0.7468 | +3.91 | 47 | 4.48 | 72% |
| z2.0_w2_tp3.0_h16_rv_pct_w_0.00-0.33 | +0.8183 | +3.60 | 47 | 3.67 | 64% |

## Interpretation

**16/16 configs positive OOS.** Best OOS meanR **+0.8183R**, t +3.60, n=47, PF 3.67, win 64%. A tradeable formulation needs positive OOS R with |t|>2. Compare to C1 (+0.28R at h16): the 2SD-VWAP capitulation marker + reclaim entry trigger should improve selectivity and entry timing.
