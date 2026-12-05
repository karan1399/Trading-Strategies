# CVD-Peak Breakout — $5,000 Account Backtest

**Capital:** $5,000 · **Per-trade risk:** $5.00 (constitution $5-6) · **Max concurrent:** 2 · **Round-trip cost:** 0.16% (corrected: 0.08%/side × 2) · **Brackets:** SL=2.0×ATR, TP≥2.0R · **Universe:** 27 assets

## Account-level results (IS/OOS 75/25 by time)

| Config | Trades | Final $ | Return | Max DD | OOS R | OOS PF | OOS win | Sharpe |
|---|---|---|---|---|---|---|---|---|
| ema89_tp0.0 | 700 | $5,377 | +7.55% | -4.37% | +0.266 | 1.34 | 30% | 0.81 |
| ema89_tp2.0 | 777 | $4,785 | -4.31% | -6.35% | -0.064 | 0.83 | 34% | -0.89 |
| ema89_tp2.5 | 747 | $4,828 | -3.45% | -5.55% | -0.071 | 0.82 | 32% | -0.67 |
| ema89_tp3.0 | 723 | $4,762 | -4.77% | -6.86% | -0.082 | 0.81 | 31% | -0.92 |
| ema89_tp4.0 | 713 | $4,857 | -2.86% | -4.89% | -0.039 | 0.88 | 31% | -0.51 |
| ema233_tp2.0 | 824 | $4,724 | -5.53% | -7.33% | -0.083 | 0.80 | 34% | -1.09 |
| ema233_tp2.5 | 788 | $4,757 | -4.87% | -6.18% | -0.083 | 0.80 | 33% | -0.92 |

## Exit-reason diagnosis (ema89, the core config)

The edge lives in the SLOW time-stop winners. Comparing tp=0 (no TP) vs the constitution-mandated tp=2.0:

| TP | TP exits | TIME exits (avg R) | SL exits | Net avg R | Verdict |
|---|---|---|---|---|---|
| 0.0 | 0 (+0.00R) | 81 (+2.16R) | 121 (-1.00R) | +0.266R | profit |
| 2.0 | 51 (+2.00R) | 47 (+0.23R) | 127 (-1.00R) | -0.064R | loss |
| 4.0 | 15 (+4.00R) | 69 (+0.78R) | 122 (-1.00R) | -0.039R | loss |

**Mechanism:** with no TP, the time-stop winners average ~+1.6R (slow 5-day trend moves). A 2R TP captures some at +2R but weakens the remaining time-stop winners to ~+0.4R and, via concurrency, admits more SL losers — flipping the edge negative. Even a 4R TP does not recover it: the winners are slow trend moves, not fast 2R+ scalps. The TP bracket is structurally mismatched to this edge.

## Interpretation

**Verdict: the CVD-peak breakout has a real edge, but it is NOT viable under the constitution's mandated TP bracket at $5K.** With a time-stop (no TP) the account returns +7.55% (OOS PF 1.34) — but that violates the bracket rule. Under the constitution-compliant 2.0R+ TP, every config loses (−3% to −5.5%, OOS PF 0.80–0.88, negative Sharpe).

**Path to viability (requires council approval, as each deviates from current rules):**

1. **Lower the TP** (e.g. 1.0R or a trailing stop) — matches the slow-winner structure, but conflicts with the min-2.0R TP rule.

2. **Time-stop + SL only** (drop the TP) — matches the edge, violates the bracket rule.

3. **Find a signal variant with fast 2R+ directional winners** — so the TP is appropriate. The current signal's winners are slow; a momentum/breakout variant may fit the bracket.

**TC-09 governance note:** this is a counter-trend LONG in a downtrend, which the macro-trend gate ('zero longing against the macro trend') would normally prohibit. This backtest is a proposal for council review — it does not authorize execution.
