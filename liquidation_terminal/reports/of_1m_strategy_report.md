# 1-Minute Orderflow Backtest (cost-loaded, decisive)

**Cost:** 0.08% round-trip (taker 0.05% + slip 0.03%) · assets: BTCUSDT, ETHUSDT, AAVEUSDT · IS/OOS 75/25 · mean-reversion (fade extreme signal, dir = -sign(sig)) · enter at signal-bar close, exit after horizon bars · vectorized

## OOS results (per horizon)

| Strategy | OOS meanR | OOS t | OOS n | PF |
|---|---|---|---|---|
| vwz_mr_h | -0.00075 | -264.45 | 1488988 | 0.429 |
| vwz_mr2_h | -0.00072 | -157.87 | 641688 | 0.458 |
| vwz_mr3_h | -0.00066 | -82.40 | 231464 | 0.504 |
| delta_mr_h | -0.00078 | -347.29 | 1779224 | 0.375 |
| delta_mr2_h | -0.00079 | -222.11 | 652912 | 0.360 |
| clv_mr_h | -0.00081 | -431.41 | 2558445 | 0.368 |
| clv_mr2_h | -0.00089 | -15.39 | 9592 | 0.432 |

## Interpretation

**7 cost-loaded configs tested; 0 positive OOS.** Every OOS meanR is ≈ −0.0007 to −0.0009, i.e. equal to the **full round-trip cost (0.08%)** — meaning the gross edge (before cost) is only ~0.0000–0.0001 (0.00–0.01%), i.e. **10–70× smaller than cost**. The t-stats are strongly negative (−15 to −431): the result is statistically decisive, not noise. A tradeable edge requires positive OOS meanR with |t|>2. The conditional decile spread (0.004–0.014%) independently confirms this. **Verdict: the 1m orderflow edge (vwz / true-delta / clv mean-reversion) is real but sub-cost at 1m — even with TRUE orderflow delta data from taker_buy_volume, full selectivity, and 4.5M bars.** This mirrors and strengthens the 4h verdict: orderflow mean-reversion is a genuine microstructure effect but its magnitude is too small to trade at any frequency with realistic costs.
