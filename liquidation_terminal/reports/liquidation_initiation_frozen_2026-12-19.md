# Liquidation initiation — offline proposal

**Disposition:** No all-gates breakthrough can be certified from this snapshot. Offline / propose-only.

Minute archive ends at `2026-12-05T00:00:00+00:00`. [JSON](liquidation_initiation_frozen_2026-12-19.json) · [Six-panel chart](liquidation_initiation_frozen_2026-12-19.png)

Reproduce from the repository root:

```powershell
python -m liquidation_terminal.research.liquidation_initiation --out liquidation_terminal/reports/liquidation_initiation_frozen_2026-12-19
```

| Exact rule | Economic mechanism | ALL33 OOS Maker R / PF / HAC t; Taker R | What broke |
| --- | --- | --- | --- |
| `cusum_release`: Control + prior volComp <= 0.85 and first aligned CUSUM crossing of 3 ATR units (drift 0.5) | Compression releases when accumulated signed movement exceeds ordinary noise | 84.008 / 1.132 / 0.897; 26.429 | PF/HAC, basket transport, DSR/bootstrap, reported hurdle, capped increment |
| `granger_flow`: Control + forecast and incremental forecast aligned in expanding linear ARX(2) vs AR(2) | Lagged synthetic imbalance may add information beyond lagged returns | 358.927 / 1.083 / 1.375; -115.822 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `pc1_laggard`: Altcoin control + both BTC and ETH prior-bar signed flows aligned and current trend-signed leave-one-asset-out PC1 residual negative | Remove the expanding-window common crypto mode before selecting laggards | 47.921 / 1.012 / 0.187; -307.289 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `bocpd_shift`: Control + recent-change posterior > 0.5 and posterior drift aligned; fixed one-day prior hazard | An abrupt change in return drift can precede continuation | -18.540 / 0.975 / -0.151; -71.696 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `haar_release`: Control + aligned trailing Haar 4-vs-4 log-price contrast whose energy exceeds the trailing prior-day median | New low-frequency directional structure rather than noise in a level | -115.661 / 0.993 / -0.183; -1468.910 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `major_contagion`: Altcoin control + both BTC and ETH prior-bar signed flows aligned and current trend-signed BTC/ETH beta residual negative | Delayed transmission to an idiosyncratic laggard; no hedge leg simulated | -57.018 / 0.983 / -0.234; -328.594 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `long_capitulation`: Long 20-bar sweep BOS + positive long liquidation on two adjacent bars, intensity rising then impact per liquidation USD falling, positive delta recovery | Absorption of sustained forced selling followed by a new auction | -31.991 / 0.965 / -0.375; -106.549 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `cascade_acceleration`: Control + direction-signed synthetic net liquidation / quote volume > 0 and positive second difference | Acceleration of forced demand may reinforce an aligned break | -280.176 / 0.984 / -0.414; -1752.927 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `funding_unwind`: Crypto control + signed funding change over two closed bars aligned and current OI falling | Funding repricing plus position contraction may signal a forced unwind | -147.654 / 0.854 / -1.515; -233.863 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `sweep20_oi`: Reclaim prior 20-bar extreme on an OI flush, then first contiguous BOS within 12 bars with rising OI and 4H trend alignment | Failed auction with renewed position formation | -588.966 / 0.910 / -2.137; -1127.004 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `sweep48_oi`: As sweep20_oi, using a prior 48-bar extreme | Daily-scale failed auction versus shorter microstructure sweep | -390.859 / 0.885 / -2.226; -664.515 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |
| `breakout_control`: Closed 20-bar extreme break, in 4H EMA233 direction | Common raw-bar opportunity set, not a proposed edge | -438.465 / 0.977 / -0.615; -2031.999 | PF/HAC, cost stress, basket transport, IS/year consistency, DSR/bootstrap, reported hurdle, capped increment |

## ALL33 Yearly Maker R

| Rule | 2023 | 2024 | 2025 | 2026 |
| --- | ---: | ---: | ---: | ---: |
| `core_rescue` | 159.708 | 70.529 | 154.877 | 270.678 |
| `breakout_control` | -341.339 | 40.877 | -112.015 | -25.989 |
| `cascade_acceleration` | -307.279 | 115.136 | -126.944 | 38.910 |
| `bocpd_shift` | -36.890 | 37.921 | 74.358 | -93.929 |
| `cusum_release` | -16.970 | 45.361 | 10.094 | 45.524 |
| `sweep20_oi` | -130.010 | -152.258 | -208.728 | -97.970 |
| `sweep48_oi` | -95.061 | -107.138 | -147.997 | -40.663 |
| `granger_flow` | -58.272 | 102.301 | 136.393 | 178.505 |
| `haar_release` | -84.255 | 157.138 | -210.917 | 22.373 |
| `major_contagion` | 95.184 | -29.592 | -29.724 | -92.886 |
| `pc1_laggard` | 9.982 | 81.279 | -41.257 | -2.084 |
| `funding_unwind` | -26.884 | -16.333 | -94.132 | -10.305 |
| `long_capitulation` | 53.630 | -44.938 | -7.843 | -32.840 |

## D11c Exit Scenarios

| Exit | Taker R | +8% pass (EOD scenario) | Median days if passed | CVaR99 peak DD |
| --- | ---: | ---: | ---: | ---: |
| `step5` | 154.853 | 70.41% | 64.000 | 16.79% |
| `step3` | 163.188 | 72.01% | 64.000 | 16.52% |
| `chandelier` | 127.998 | 63.97% | 64.000 | 16.73% |
| `partial` | 126.551 | 65.43% | 73.000 | 16.03% |
| `step5_bellman_support` | 151.595 | 69.75% | 65.000 | 16.48% |
| `bellman` | 107.911 | 60.32% | 77.000 | 15.65% |

## Limits

- Canonical liquidation inputs are synthetic order-flow estimates from archived bundles whose point-in-time training provenance is not established, not liquidation executions. CoinGlass bars cannot identify event order; OKX/Gate captures are endpoint snapshots without continuous exposure. No true Hawkes MLE or physical causal identification is reported. ARX is predictive, not structural Granger proof.
- No synchronized Coinbase basis, spot/perp venue tape or hedge-leg cost history. BTC/ETH beta and leave-one-out PCA residuals select directional laggards; no hedge legs are simulated. OI changes use USD OI divided by price as a position-unit proxy.
- Reference is a cache-derived reconstruction of the written Core + Rescue recipe, not a live account audit. Strict replay censors missing minutes before exit; archived counts and failure rates are separate. Passive execution and modeled full-taker costs do not include funding, latency or unobserved market impact.
- Publicized calendar folds are not untouched OOS. DSR trial counts across prior research are incomplete and the available archived histories omit the named December 13 example. A negative long result is not a proof that longs cannot work.
- Bellman is an empirical finite-horizon discretization with static entry compression regime, not a continuous HJB calibrated to quotes. Exits replay minute bars, but scenario paths mark only daily realized P&L: no intraday floating breach, MT5 sizing or program-rule parity. scenario risk is normalized at 0.5% per R, no compounding.
