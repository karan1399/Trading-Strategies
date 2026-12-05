# Edge Validation — vwap2sd

## Base configuration
- Trades: **158**
- Return: **+1.472%** · MaxDD **2.15%** · PF **1.18**
- Sharpe **0.79** · Sortino **2.03** · Win **46.2%** · ExpR **0.09R**

## Out-of-sample (last 25%)
- Trades: 41
- Return **+1.472%** · MaxDD 2.15% · PF **2.73** · ExpR 0.66R

## Walk-forward (rolling OOS)
- Fold 1 (n=41): +2.377% · MaxDD 0.37% · PF 2.63
- Fold 2 (n=41): +0.575% · MaxDD 0.41% · PF 1.36
- Fold 3 (n=41): +0.137% · MaxDD 0.63% · PF 1.06
- Fold 4 (n=41): -1.617% · MaxDD 1.73% · PF 0.37
- **Aggregate OOS**: +1.472% · PF **1.18** · ExpR 0.09R

## Monte Carlo (2000 sims)
- Probability of profit: **80.0%**
- Median return +1.380% · p5 -1.312% · p95 +4.129%
- Median MaxDD 1.29% · p95 MaxDD 2.56%

## Capacity analysis
- Limit scale: **1.0**x (capital)

| scale | capital | return | maxDD | PF |
|---|---|---|---|---|
| 1.0x | $5,000 | +0.562% | 2.35% | 1.07 |
| 2.0x | $10,000 | -0.175% | 1.32% | 0.96 |
| 5.0x | $25,000 | -0.616% | 0.88% | 0.71 |
| 10.0x | $50,000 | -0.764% | 0.78% | 0.43 |
| 25.0x | $125,000 | -0.852% | 0.86% | 0.10 |
| 50.0x | $250,000 | -0.881% | 0.88% | 0.01 |
| 100.0x | $500,000 | -0.896% | 0.90% | 0.00 |

## Deflated P&L (multiple-testing honesty)
- Trials tested: **27**
- Best OOS return: +1.030%
- Bonferroni correction: ×27
- Deflated expectation: +0.198%
- **Still profitable after correction: True**

## Per-signal statistics

### By confluence tier
| tier | n | win% | expectancy $ | PF |
|---|---|---|---|---|
| A | 158 | 46.2% | +0.47 | 1.18 |

### By vol regime
| regime | n | win% | expectancy $ | PF |
|---|---|---|---|---|
| calm | 158 | 46.2% | +0.47 | 1.18 |

## Parameter sensitivity (top rows by OOS PF)

| z_thr | liq_win | tp_r | n | return | OOS return | OOS PF |
|---|---|---|---|---|---|---|
| 2.5 | 2 | 4.0 | 120 | +1.030% | +1.030% | 2.84 |
| 2.0 | 2 | 4.0 | 164 | +1.431% | +1.431% | 2.73 |
| 2.0 | 2 | 3.0 | 164 | +1.472% | +1.472% | 2.73 |
| 2.5 | 1 | 4.0 | 65 | -0.337% | -0.337% | 2.61 |
| 2.5 | 2 | 3.0 | 120 | +0.513% | +0.513% | 2.51 |
| 2.0 | 1 | 3.0 | 100 | +0.512% | +0.512% | 2.35 |
| 2.0 | 1 | 4.0 | 100 | +0.130% | +0.130% | 2.34 |
| 2.0 | 2 | 2.0 | 164 | +1.080% | +1.080% | 2.24 |
| 2.5 | 3 | 4.0 | 176 | +2.423% | +2.423% | 2.21 |
| 2.5 | 1 | 3.0 | 65 | -0.612% | -0.612% | 2.09 |
| 1.5 | 1 | 3.0 | 138 | +0.206% | +0.206% | 2.03 |
| 1.5 | 1 | 4.0 | 138 | -0.076% | -0.076% | 2.02 |
