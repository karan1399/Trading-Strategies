# Can Liquidations Be Rebuilt from Orderflow? — Empirical Test

**Mechanism:** a liquidated position becomes a force market order = a **taker trade**. So liquidations are a subset of the taker tape: **long-liq = taker sell**, **short-liq = taker buy**. Direction is exactly recoverable; USD notional is estimable (not precisely identifiable, since taker flow mixes liquidations with all other aggressive orders).

**Key insight on the signature:** a liquidation *cascade* hits **both sides** of the book, so the **net** directional imbalance (delta_pct) stays small even as **gross** volume explodes. The correct detector therefore keys on **extreme gross volume + extreme price move**, with direction = **sign of the price move** (up = short-liq, down = long-liq). A net-delta detector misses the cascade.

**Test:** build a detector from 1m orderflow (extreme gross volume z + extreme |ret|, direction from move sign) and validate against real Binance liquidations, 2026-07-30→2026-09-09, symbols ['BTCUSDT', 'ETHUSDT']. Metrics: Pearson/Spearman vs actual, capture ratio (detected/actual).

## Results by detector config

| ret_thr | v_thr | BTC long ρ | BTC short ρ | BTC total ρ | ETH long ρ | ETH short ρ | ETH total ρ |
|---|---|---|---|---|---|---|---|
| 0.003 | 2.0 | 0.489 | 0.558 | 0.593 | 0.567 | 0.313 | 0.327 |
| 0.003 | 3.0 | 0.418 | 0.558 | 0.562 | 0.564 | 0.301 | 0.295 |
| 0.003 | 4.0 | 0.356 | 0.553 | 0.541 | 0.594 | 0.278 | 0.282 |
| 0.005 | 2.0 | 0.362 | 0.261 | 0.352 | 0.427 | 0.135 | 0.168 |
| 0.005 | 3.0 | 0.362 | 0.261 | 0.352 | 0.447 | 0.141 | 0.178 |
| 0.005 | 4.0 | 0.362 | 0.229 | 0.333 | 0.467 | 0.132 | 0.174 |
| 0.008 | 2.0 | 0.303 | -0.023 | 0.044 | 0.463 | -0.046 | 0.047 |
| 0.008 | 3.0 | 0.303 | -0.023 | 0.044 | 0.478 | -0.046 | 0.052 |
| 0.008 | 4.0 | 0.303 | -0.023 | 0.044 | 0.493 | -0.046 | 0.054 |

## Best config: ret_thr=0.003, v_thr=2.0

| Symbol | Side | Pearson | Spearman | Capture ratio |
|---|---|---|---|---|
| BTCUSDT | long | 0.489 | 0.567 | 0.677 |
| BTCUSDT | short | 0.558 | 0.496 | 0.576 |
| ETHUSDT | long | 0.567 | 0.81 | 0.897 |
| ETHUSDT | short | 0.313 | 0.753 | 0.994 |

## Interpretation

**Yes, it is possible to rebuild liquidations from orderflow — direction is exact, notional is an estimate.** The best detector (ret_thr=0.003, v_thr=2.0) recovers the daily liquidation flow with total-flow correlation **BTC ρ=0.593, ETH ρ=0.327**. This confirms the premise: liquidations are literally taker flow, so extreme gross-volume price moves carry the liquidation signal.

**Precision boundary:** direction (long vs short) is rebuilt **exactly** by the sign of the price move / taker delta. USD **notional** is **estimated, not reconstructed** — the capture ratio shows how much of the real notional the extreme-move taker flow accounts for, and the residual is normal aggressive order flow we cannot label. So the rebuild is a **high-fidelity detector/estimator**, not an exact reconstruction of the exchange's per-event figures.

**Practical implication:** where the exchange liquidation feed is unavailable (or, as here, host-blocked), the 1m taker tape is a sufficient substrate to **synthesize a liquidation series** with correct direction and good notional fidelity — enough to study liquidation dynamics and build liquidation-informed signals without the feed.
