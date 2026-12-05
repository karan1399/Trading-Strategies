# Liquidation-Spike Reclaim — 4H Validation
**Concept:** 4H liquidation spike (per-side Z>2, 96-bar window) → watch the bar → CHOCH + break of its high (long-liq) / low (short-liq) → reclaim entry, gated on 4H EMA233.
**Data:** 33 Binance footprint symbols, 4H, with `synthLongLiqUsd`/`synthShortLiqUsd` from the TF-Direct synthetic model. Backtest: entry=retest, SL, TP=2R, time-stop=24 bars.
## Baseline (Z=2.0, gated)
- **Aggregate:** n=14937 · win=51.9% · avgR=+0.174 · PF=1.48 · maxDD=21.52R
- **IS (pre-2024):** n=7529 · win=51.6% · avgR=+0.164 · PF=1.44
- **OOS (2024+):** n=7408 · win=52.1% · avgR=+0.183 · PF=1.51
- **No-gate baseline:** n=23833 · win=47.8% · avgR=+0.090 · PF=1.22 (OOS PF=1.24) — the 4H EMA233 gate is the delta.
## Z-threshold sweep (OOS)
| Z | OOS n | OOS win | OOS avgR | OOS PF | IS n | IS PF |
|--:|--:|--:|--:|--:|--:|--:|
| >1.5 | 10664 | 51.5% | +0.186 | 1.51 | 10656 | 1.44 |
| >2.0 | 7408 | 52.1% | +0.183 | 1.51 | 7529 | 1.44 |
| >2.5 | 5357 | 52.5% | +0.180 | 1.51 | 5509 | 1.47 |
| >3.0 | 3900 | 53.3% | +0.179 | 1.53 | 4111 | 1.47 |
| >3.5 | 2911 | 53.9% | +0.183 | 1.56 | 3174 | 1.54 |
| >4.0 | 2173 | 54.6% | +0.183 | 1.58 | 2438 | 1.57 |

## Window sweep (Z=2.0, gated)
| Window (4H bars) | OOS n | OOS win | OOS avgR | OOS PF | IS n | IS win | IS PF |
|--:|--:|--:|--:|--:|--:|--:|--:|
| 24 | 12106 | 51.2% | +0.186 | 1.50 | 11867 | 52.6% | 1.53 |
| 48 | 9042 | 51.1% | +0.173 | 1.47 | 9191 | 52.5% | 1.52 |
| 96 | 7408 | 52.1% | +0.183 | 1.51 | 7529 | 51.6% | 1.44 |
| 192 | 6292 | 52.1% | +0.179 | 1.50 | 6422 | 51.6% | 1.45 |

## Side split (Z=2.0, gated)
- **LONG:** n=8653 · win=50.2% · avgR=+0.174 · PF=1.46
- **SHORT:** n=6284 · win=54.2% · avgR=+0.174 · PF=1.51
