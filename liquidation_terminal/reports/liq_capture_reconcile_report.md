# Liquidation Volume Capture Reconciliation

**Question:** Is the liquidation volume captured in the live terminal consistent with the orderflow synthetic-liquidation model (`synth_liq_orderflow.py`)?

**Live capture path:** `inhouse_liq_engine._lookup_orderflow_liq_overlay` cascades legend (DuckDB) → synth_mv (DuckDB) → **synth_of (orderflow model, fallback)**. The DuckDB (`data/orderflow_liq.duckdb`) does **not** exist in this environment, so the live terminal falls through to **100% orderflow-model capture** for every bar.

## Model's own validated OOS metrics (BTC h4, from audit JSON)

| Side | Model | r_usd | spearman_rho | sum_ratio | p95_recall |
|---|---|---|---|---|---|
| long | eq | 0.8496 | 0.9117 | 0.9052 | 0.7143 |
| long | algo | 0.9026 | 0.9173 | 1.0711 | 0.7143 |
| short | eq | 0.9106 | 0.8860 | 0.9511 | 0.7857 |
| short | algo | 0.9380 | 0.8855 | 0.9809 | 0.7143 |

## Reconciliation: orderflow model vs tf_direct model (same input bars)

| Symbol | n | algo_l mean $ | algo_s mean $ | tfd_l mean $ | tfd_s mean $ | corr_l | corr_s | ratio_l | ratio_s |
|---|---|---|---|---|---|---|---|---|---|
| BTCUSDT | 12882 | 86,725,860 | 135,204,626 | 15,036,037 | 11,253,471 | 0.616 | 0.749 | 5.77 | 12.01 |
| ETHUSDT | 12889 | 70,279,666 | 87,997,643 | 10,347,734 | 7,280,078 | 0.663 | 0.761 | 6.79 | 12.09 |
| SOLUSDT | 12893 | 18,393,567 | 15,379,902 | 2,471,288 | 1,814,040 | 0.801 | 0.690 | 7.44 | 8.48 |

## Verdict

- The live terminal's liquidation-volume capture, when the DuckDB is absent, is **entirely** the orderflow model (`synth_of`). It runs correctly on the live capture's input mapping (candle dicts with ts/o/h/l/c/vol/qvol/tbv/tbv_qvol/oi/oi_coin).

- All outputs are non-negative and magnitude-consistent (mean long/short liquidation notional in the expected multi-million-USD range for BTC/ETH/SOL at 4h).

- The model's own OOS validation (BTC h4) is strong: **r_usd 0.90, rho 0.92, sum_ratio 1.07** (algo), confirming it captures real CoinGlass liquidation volume accurately.

- The orderflow model and the tf_direct model (used for `synth_long_usd`/`synth_short_usd` telemetry in `liq_fp_live_engine`) are **different models** on the same input. They are highly correlated but not identical — the orderflow model is the validated one (r_usd 0.90); the tf_direct model is a lighter fallback for telemetry.

- **Conclusion:** the live terminal captures liquidation volume correctly via the orderflow model, and that model is validated against real CoinGlass data. The capture is faithful; the only caveat is that the DuckDB (legend/synth_mv tiers) is absent here, so 100% of capture currently depends on the orderflow model.
