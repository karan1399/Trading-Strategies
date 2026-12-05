# 1-Minute Orderflow Edge Study

**Data:** Binance spot 1m klines (OHLCV + taker_buy_volume + trade_count) · assets: BTCUSDT, ETHUSDT, AAVEUSDT · BTCUSDT 1,530,720 bars, ETHUSDT 1,530,720 bars, AAVEUSDT 1,530,720 bars

**True orderflow delta** = 2·taker_buy_volume − volume (real buy/sell pressure from trade data). Round-trip cost: taker 0.05% + slippage 0.03% = 0.08%.

**Best single feature at h=1:** `vwz` · **half-life:** ~None bars

## Rank IC by horizon (mean across assets, cross-sectional t, %positive)

| Feature | h=1 | h=2 | h=4 | h=8 | h=16 | h=32 | h=64 |
|---|---|---|---|---|---|---|---|
| delta_pct | -0.0031 (t-0.6) | -0.0086 (t-2.4) | -0.0100 (t-4.0) | -0.0112 (t-4.9) | -0.0123 (t-6.7) | -0.0115 (t-6.8) | -0.0099 (t-5.2) |
| clv | +0.0111 (t+1.5) | +0.0037 (t+0.8) | +0.0012 (t+0.4) | -0.0016 (t-0.7) | -0.0034 (t-2.7) | -0.0035 (t-3.2) | -0.0032 (t-4.6) |
| body | +0.0018 (t+0.3) | -0.0047 (t-1.1) | -0.0063 (t-2.0) | -0.0077 (t-3.2) | -0.0078 (t-5.4) | -0.0066 (t-6.7) | -0.0052 (t-9.8) |
| vwz | -0.0180 (t-3.7) | -0.0234 (t-4.1) | -0.0301 (t-4.8) | -0.0371 (t-6.1) | -0.0415 (t-8.1) | -0.0403 (t-10.0) | -0.0352 (t-9.8) |
| vol_z | +0.0010 (t+0.6) | +0.0013 (t+1.5) | +0.0016 (t+2.3) | +0.0011 (t+1.4) | +0.0010 (t+1.6) | +0.0002 (t+0.3) | -0.0017 (t-1.8) |
| tc_z | +0.0008 (t+0.5) | +0.0016 (t+1.6) | +0.0020 (t+2.2) | +0.0019 (t+2.3) | +0.0010 (t+1.3) | -0.0006 (t-0.5) | -0.0022 (t-1.6) |

## Cost-vs-edge (is the edge large enough to clear cost?)

| h | median rvol | cost in R | delta_pct_ic | clv_ic | body_ic | vwz_ic | vol_z_ic | tc_z_ic |
|---|---|---|---|---|---|---|---|---|
| 1 | 0.000473 | 1.690R | -0.0031 | +0.0111 | +0.0018 | -0.0180 | +0.0010 | +0.0008 |
| 2 | 0.000473 | 1.195R | -0.0086 | +0.0037 | -0.0047 | -0.0234 | +0.0013 | +0.0016 |
| 4 | 0.000473 | 0.845R | -0.0100 | +0.0012 | -0.0063 | -0.0301 | +0.0016 | +0.0020 |
| 8 | 0.000473 | 0.598R | -0.0112 | -0.0016 | -0.0077 | -0.0371 | +0.0011 | +0.0019 |
| 16 | 0.000473 | 0.423R | -0.0123 | -0.0034 | -0.0078 | -0.0415 | +0.0010 | +0.0010 |
| 32 | 0.000473 | 0.299R | -0.0115 | -0.0035 | -0.0066 | -0.0403 | +0.0002 | -0.0006 |
| 64 | 0.000473 | 0.211R | -0.0099 | -0.0032 | -0.0052 | -0.0352 | -0.0017 | -0.0022 |

A feature is tradeable at horizon h if |IC| > cost_in_R (the edge must exceed the cost expressed in R-multiples). `cost_in_R = COST / (rvol·√h)`.

## Vol-regime robustness (BTC, best feature)

| horizon | Q1 (low vol) | Q2 | Q3 | Q4 (high vol) |
|---|---|---|---|---|
| 1 | -0.0114 | -0.0139 | -0.0172 | -0.0228 |
| 4 | -0.0261 | -0.0309 | -0.0327 | -0.0350 |

## Conditional edge (mean fwd return at extreme signal deciles)

IC is a correlation; a selective strategy trades only extreme-signal bars. The mean forward return at the top/bottom decile vs the full-sample cost is the true tradeable edge.

| Feature | h=1 | h=2 | h=4 | h=8 | h=16 | h=32 | h=64 |
|---|---|---|---|---|---|---|---|
| delta_pct | +0.0015% | +0.0006% | -0.0001% | -0.0013% | -0.0030% | -0.0041% | -0.0056% |
| clv | +0.0049% | +0.0047% | +0.0048% | +0.0042% | +0.0038% | +0.0040% | +0.0035% |
| body | +0.0037% | +0.0038% | +0.0039% | +0.0034% | +0.0034% | +0.0043% | +0.0056% |
| vwz | -0.0013% | -0.0023% | -0.0041% | -0.0072% | -0.0096% | -0.0137% | -0.0142% |
| vol_z | +0.0010% | +0.0014% | +0.0026% | +0.0030% | +0.0032% | +0.0014% | -0.0005% |
| tc_z | +0.0008% | +0.0010% | +0.0018% | +0.0019% | +0.0000% | -0.0030% | -0.0056% |

## Confluence composite (CLV − delta_pct, mean-reversion setup)

| h | mean IC | cross-sec t |
|---|---|---|
| 1 | +0.01475 | +4.10 |
| 2 | +0.01317 | +4.49 |
| 4 | +0.01215 | +5.10 |
| 8 | +0.01045 | +4.27 |
| 16 | +0.00967 | +3.68 |
| 32 | +0.00862 | +3.28 |
| 64 | +0.00704 | +2.83 |

## Interpretation

The 4h footprint study found CLV mean-reversion (IC -0.045) but it was too small to trade after 4h costs. At 1m we have TRUE orderflow delta (from taker_buy_volume) and a far better cost-to-horizon ratio. The cost-vs-edge table shows the raw IC (max ~0.015R) is far below the 1.69R cost at h=1 — so a naive always-on trade fails. The conditional-edge table is the real test: the spread between the top and bottom signal deciles, which a selective scalping strategy would capture. Compare that spread to the round-trip cost to judge whether selectivity can make the 1m orderflow edge tradeable. The confluence composite tests whether combining CLV with delta improves signal quality beyond either alone.
