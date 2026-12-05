# VWAP-2SD + Liquidation z-score + Reclaim (+ Vol Regime) — $5,000 Account Backtest

**Capital:** $5,000 · **Per-trade risk:** $5.00 · **Max concurrent:** 2 · **Cost:** 0.16% · **Brackets:** SL=2×ATR, TP≥2R · **Vol filter:** rv_pct_w < 0.33 (calm vol) · **Universe:** ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT', 'XRPUSDT', 'DOGEUSDT', 'LINKUSDT', 'AVAXUSDT']

**Setup:** 1H EMA89&233 gate · ±2SD VWAP hit · liq z-score confirmed · next 1H reclaim of liq-candle high/low → trade in trend.

## Account-level results (IS/OOS 75/25)

| Config | Trades | Final $ | Return | Max DD | OOS R | OOS PF | OOS win | Sharpe |
|---|---|---|---|---|---|---|---|---|
| z2.0_w2_tp3.0_h16 | 158 | $5,146 | +2.93% | -1.83% | +0.886 | 3.18 | 62% | 1.22 |
| z2.0_w2_tp3.0_h8 | 158 | $5,040 | +0.80% | -2.30% | +0.737 | 3.59 | 65% | 0.41 |
| z2.0_w2_tp2.0_h16 | 158 | $5,127 | +2.54% | -0.97% | +0.658 | 2.53 | 62% | 1.19 |
| z2.0_w2_tp2.0_h8 | 158 | $5,038 | +0.77% | -1.79% | +0.605 | 3.03 | 65% | 0.43 |
| z1.5_w2_tp3.0_h16 | 208 | $5,112 | +2.23% | -1.36% | +0.648 | 2.20 | 55% | 0.83 |
| z1.5_w2_tp3.0_h8 | 208 | $5,061 | +1.22% | -1.72% | +0.558 | 2.42 | 59% | 0.56 |

## Exit-reason diagnosis (z2.0_w2_tp3.0_h16 — OOS)

| Exit | Count | Avg R |
|---|---|---|
| TP | 10 | +3.000 |
| SL | 10 | -1.000 |
| TIME | 17 | +0.753 |

## Interpretation

**6 configs tested, 6 positive OOS.** The vol-regime filter (calm realized-vol week) is decisive: the setup is a capitulation reclaim that works in calm markets (clean -2SD touch, controlled liquidation cascade, tidy reclaim) and fails in expanding vol (whipsaw). Confirms the formulation at the account level with brackets and cost.
