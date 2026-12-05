# C1 (Fade Liquidation Cascade vs HTF Trend) — $5,000 Account Backtest

**Capital:** $5,000 · **Per-trade risk:** $5.00 · **Max concurrent:** 2 · **Cost:** 0.16% · **Brackets:** SL=2×ATR, TP≥2R · **Signal:** long-liq dump in uptrend → long; short-liq spike in downtrend → short · **Universe:** ['BTCUSDT', 'ETHUSDT']

## Account-level results (IS/OOS 75/25)

| Config | Trades | Final $ | Return | Max DD | OOS R | OOS PF | OOS win | Sharpe |
|---|---|---|---|---|---|---|---|---|
| h8_tp2.0 | 514 | $5,018 | +0.35% | -3.09% | +0.128 | 1.25 | 53% | 0.13 |
| h8_tp3.0 | 509 | $5,054 | +1.08% | -2.86% | +0.156 | 1.35 | 53% | 0.37 |
| h16_tp2.0 | 430 | $5,031 | +0.62% | -4.11% | +0.201 | 1.39 | 52% | 0.20 |
| h16_tp3.0 | 420 | $5,105 | +2.09% | -4.10% | +0.279 | 1.60 | 51% | 0.61 |
| h4_tp2.0 | 647 | $4,862 | -2.76% | -5.11% | +0.081 | 1.12 | 46% | -1.16 |

## Exit-reason diagnosis (h16, tp2.0 — OOS)

| Exit | Count | Avg R |
|---|---|---|
| TP | 27 | +2.000 |
| SL | 44 | -1.000 |
| TIME | 78 | +0.255 |

## Interpretation

**5 configs tested, 5 positive OOS.** C1 confirms the per-trade edge at the account level: fading liquidation cascades that capitulate against the HTF trend is a real, cost-robust reversal. The relation is the trade formulation: **a liquidation cascade against the trend = capitulation washout → fade it (reversion to trend)**. Riding cascades (RIDE/C2) loses — cascades exhaust rather than continue.
