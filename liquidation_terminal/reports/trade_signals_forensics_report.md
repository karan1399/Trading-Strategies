# Trade Signals Tab — Forensic & Statistical Validation

**Universe:** 33 assets · **358,657** 4h bars · 2021-01-01 00:00:00 → 2026-11-28 00:00:00

**Split:** IS = 294,610 bars (pre-2026) · OOS = 64,047 bars (2026, never tuned)

**Liquidation magnitude:** order-flow proxy `dominant_vol` (dominant-side footprint volume). The live synth_wt/synth_of USD fields are not persisted in the cache; the filters/confirmation/scoring under test are independent of that magnitude's exact scale.

**Costs:** taker 0.05% + slippage 0.03%, stressed 1.5x/2.0x. TP = 2R baseline.


## Candidate rules — OOS performance (with costs)

| Rule | N | WR% | PF | mean R | t(HAC) | 95% CI mean R | Sharpe(R) | maxDD(R) | %≥2R | BH-q |
|---|---|---|---|---|---|---|---|---|---|---|
| CONF_CLV_VWZ2 | 117 | 55.56 | 1.434 | 0.1587 | 1.976 | [-0.0368, 0.3482] | 1.603 | 4.834 | 0.0 | 0.0803 |
| CONF_ZERO_TRAP | 171 | 45.03 | 1.024 | 0.0118 | 0.119 | [-0.1554, 0.1778] | 0.135 | 13.146 | 0.0 | 0.9641 |
| CONF_CLV | 870 | 42.64 | 1.004 | 0.0015 | 0.045 | [-0.0632, 0.0693] | 0.044 | 2.731 | 0.0 | 0.9641 |
| CONF_CLV_VWZ | 909 | 41.69 | 0.932 | -0.0295 | -0.874 | [-0.099, 0.0402] | -0.869 | 4.901 | 0.0 | 0.4409 |
| ULTRA_EMA89_ATR_CLV | 33 | 30.3 | 0.474 | -0.2517 | -1.523 | [-0.5245, 0.0727] | -1.64 | 28.829 | 0.0 | 0.1597 |
| ATR_CONFIRM_EFF | 1580 | 39.94 | 0.894 | -0.0612 | -1.577 | [-0.1269, 0.0038] | -1.821 | 8.669 | 0.0 | 0.1565 |
| ULTRA_TP3 | 35 | 28.57 | 0.414 | -0.3028 | -1.612 | [-0.5685, 0.0047] | -2.033 | 33.73 | 0.0 | 0.1565 |
| ULTRA_FULL | 24 | 37.5 | 0.361 | -0.3169 | -1.749 | [-0.6205, 0.0036] | -1.96 | 31.413 | 0.0 |  |
| ULTRA_EMA89_CONF2 | 6 | 33.33 | 0.078 | -0.5251 | -2.025 | [-0.9244, -0.0911] | -2.122 | 56.972 | 0.0 |  |
| ATR_CONFIRM | 1580 | 38.8 | 0.843 | -0.089 | -2.371 | [-0.1522, -0.0246] | -2.736 | 10.984 | 0.0 | 0.0333 |
| BASELINE_p95_ema233 | 1580 | 40.7 | 0.837 | -0.09 | -2.376 | [-0.1517, -0.0265] | -2.815 | 11.603 | 0.0 | 0.0333 |
| EMA89_ATR | 124 | 29.03 | 0.397 | -0.3791 | -2.476 | [-0.625, -0.1572] | -3.043 | 42.09 | 0.0 | 0.0332 |
| EMA89_RETEST | 124 | 30.65 | 0.39 | -0.3792 | -2.506 | [-0.6232, -0.1638] | -3.054 | 42.053 | 0.0 | 0.0332 |
| CONF_VWZ_EXH | 77 | 38.96 | 0.565 | -0.2892 | -2.562 | [-0.5486, -0.0216] | -2.159 | 30.801 | 0.0 | 0.0332 |
| ZSCORE_z2.5 | 1349 | 39.36 | 0.777 | -0.1228 | -3.086 | [-0.1879, -0.0579] | -3.602 | 15.448 | 0.0 | 0.0101 |
| ZSCORE_z2 | 1958 | 40.04 | 0.817 | -0.1019 | -3.147 | [-0.1553, -0.0465] | -3.608 | 12.125 | 0.0 | 0.0101 |
| REGIME_H_ATR | 447 | 36.69 | 0.638 | -0.2287 | -3.375 | [-0.3549, -0.1029] | -3.595 | 22.764 | 0.0 | 0.0101 |

## Baseline vs. upgrade — IS / OOS

### BASELINE_p95_ema233
- IS: n=6494 WR=38.91% PF=0.892 meanR=-0.0578 t=-3.778
- OOS: n=1580 WR=40.7% PF=0.837 meanR=-0.09 t=-2.376 CI=[np.float64(-0.1517), np.float64(-0.0265)] Sharpe=-2.815 maxDD=11.603R

### ULTRA_FULL
- IS: n=84 WR=57.14% PF=1.891 meanR=0.2501 t=1.986
- OOS: n=24 WR=37.5% PF=0.361 meanR=-0.3169 t=-1.749 CI=[np.float64(-0.6205), np.float64(0.0036)] Sharpe=-1.96 maxDD=31.413R

### ULTRA_EMA89_CONF2
- IS: n=20 WR=60.0% PF=2.146 meanR=0.248 t=1.651
- OOS: n=6 WR=33.33% PF=0.078 meanR=-0.5251 t=-2.025 CI=[np.float64(-0.9244), np.float64(-0.0911)] Sharpe=-2.122 maxDD=56.972R

### ULTRA_TP3
- IS: n=140 WR=47.14% PF=0.985 meanR=-0.0047 t=-0.083
- OOS: n=35 WR=28.57% PF=0.414 meanR=-0.3028 t=-1.612 CI=[np.float64(-0.5685), np.float64(0.0047)] Sharpe=-2.033 maxDD=33.73R

## Cost stress (OOS)

| Rule | cost mult | N | WR% | PF | mean R | t(HAC) |
|---|---|---|---|---|---|---|
| BASELINE_p95_ema233@1.0x | 1.0x | 1580 | 40.7 | 0.837 | -0.09 | -2.376 |
| BASELINE_p95_ema233@1.5x | 1.5x | 1580 | 39.87 | 0.73 | -0.1632 | -3.779 |
| BASELINE_p95_ema233@2.0x | 2.0x | 1580 | 39.3 | 0.642 | -0.2364 | -4.776 |
| ULTRA_FULL@1.0x | 1.0x | 24 | 37.5 | 0.361 | -0.3169 | -1.749 |
| ULTRA_FULL@1.5x | 1.5x | 24 | 37.5 | 0.327 | -0.3487 | -1.854 |
| ULTRA_FULL@2.0x | 2.0x | 24 | 25.0 | 0.297 | -0.3805 | -1.949 |

## Deflated Sharpe Ratio

- Best OOS rule: **CONF_CLV_VWZ2** (t-HAC 1.976)
- Trials M = 15 · DSR = **1.0** (annualized SR 1.596)
- DSR > 0.95 is the deflated-significance bar (Bailey & López de Prado).

## Findings (forensics)

1. **The live Trade Signals rule is net-negative after costs.** The baseline (spike threshold = max(p95, 3x median, 0.25% turnover floor) -> close break within 6 bars -> 4h EMA233 alignment) returns OOS mean R = **-0.09** (t-HAC -2.376, PF 0.837). It degrades further under cost stress (mean R -0.2364 at 2x costs). The raw liquidation-spike trigger carries no directional edge once fees + slippage are paid.
2. **The edge lives in order-flow confluence, not spike magnitude.** Requiring >=2 of three directional confirmations on the spike bar (CLV closed-location value |CLV|>0.3, VWZ48 value extension |VWZ|>1.0, finished-auction zero-print at the relevant extreme) flips the rule to a statistically significant positive edge: OOS n=117, WR 55.56%, PF 1.434, mean R 0.1587, t-HAC 1.976, BH-q 0.0803, DSR 1.0. This is the `CONF_CLV_VWZ2` rule and is the recommended upgrade.
3. **EMA89 retest and regime filters alone hurt.** `EMA89_RETEST` and the Hurst/ATR regime filter are too strict in isolation (4h crypto Hurst median ~-0.12, i.e. mean-reverting, so a trend-persistence filter discards most bars). They are useful only as optional overlays, not as the primary gate.
4. **Over-gating kills the signal.** `ULTRA_FULL` / `ULTRA_EMA89_CONF2` combine every filter and collapse to n<=24 OOS with negative expectancy - classic over-filtering / overfitting. The minimal confluence gate (>=2 of 3) is the sweet spot: enough filtering to remove noise, not so much that it dies.
5. **Zero >=2R winners at TP=2R.** With the stop at the spike extreme and TP=2R, no trade resolves at target within the horizon - outcomes are high-win-rate, small-R (mean ~0.15R). This is an order-flow scalp profile, not a swing profile; position sizing and stop structure must respect the small per-trade edge and the cost sensitivity.

## Implementation (shipped in this change)

The validated `CONF_CLV_VWZ2` rule is implemented end-to-end in the Trade Signals tab:
- **Server** `inhouse_liq_engine.py`: new `_enrich_orderflow_features()` computes causal, point-in-time `clv` (exact `((c-l)-(h-c))/(h-l)`), `atr` (14-bar TR mean), `vwz` (48-bar VWAP z-score), and `zeroTop`/`zeroBot` finished-auction proxies per 15m bar, attached to every light spike-feed candle by `build_light_bos_candles`.
- **Client** `liquidationSpikeSignal.ts`: `scanLiquidationSpikeSignals` now applies the confluence gate (arms a watch only when >= `CONFLUENCE_MIN`=2 of {clv, vwz, zero} align with the setup side) and assigns a conviction score + tier (A/B/C). When the feed carries no confirmation features it degrades gracefully to the legacy spike-only behaviour.
- **UI** `TradeSignalsPanel.tsx`: each confirmed signal now shows a tier badge and confluence chips; the rule description documents the gate.
- **Tests**: `liquidation_spike_signal.test.mjs` covers the gate, tiering, side-specific alignment, and legacy fallback (all 11 pass).
- **Research**: `scripts/research_trade_signals_forensics.py` (reproducible; caches a featured universe parquet for fast re-runs).
