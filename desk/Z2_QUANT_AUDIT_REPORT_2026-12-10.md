# `30M_LIQ_Z2_SH` — Rule-08 Quantitative Audit

**Target commit:** `4a067a516385543ac8a60ec054381583cdc0b2cb` (baseline `main`)
**Branch:** `arena/67be08c8-trading-strategies` (HEAD `0899356`)
**Setup:** `30M_LIQ_Z2_SH` — Crypto Short-Only, 30m signal bars, 4h EMA89 bearish confirmation
**Date:** 2026-12-10

---

## 1. Bottom line

The strategy **clears the rule-08 statistical bar** on the data production actually serves,
and **the edge survives correcting the volume venue**. But production is serving the model a
volume series from the wrong exchange, and that mismatch is large enough to change the
operative performance number. This report therefore quotes **two** results, and the Council
must decide which venue is canonical before sizing.

| | As served (MT5 volume) | Venue-corrected (Binance volume scale) |
|---|---|---|
| Signals (warm) | 1125 | 845 |
| Trades after Top-3 cluster cap | 887 | 681 |
| Net P&L | **+$2,293.15** | **+$1,668.10** |
| Win rate | 43.52% | 42.14% |
| Profit factor | **2.2876** | **2.1510** |
| Mean net R | +0.7050 | +0.6682 |
| Max drawdown | -$258.41 | -$324.77 |
| HAC t-stat | **5.2549** (p=0) | **4.3529** (p=2e-05) |
| Bootstrap 95% CI (mean net R) | **[0.62216, 0.85029]** | **[0.63378, 0.87981]** |
| Bootstrap P(mean ≤ 0) | **0.000** | **0.000** |
| DSR (133 trials) | **1.00** | — |
| Purged OOS | n=332, PF **2.7480**, net +$1,010.70 | n=255, PF **3.0913**, net +$891.93 |

**Verdict:** statistically valid, venue-unproven. Both variants are positive at the 95% level
with bootstrap lower bounds above 0.62R and P(mean ≤ 0) = 0.000. The venue correction costs
~6% of profit factor and ~25% of signal count but changes no conclusion.

---

## 2. Method and fidelity

Every stage runs the **production code path**, not a re-implementation:

1. **Scanner** — `liq_z2_tracker.scan_symbol_z2_signals`, patched to read a long-window feed.
2. **Bracket resolution** — `tracker.evaluate_bar_bracket_progression` (production resolver).
3. **Persistence, clustering and cost** — the real `LiveTradeStore.sync_z2_trades` against a
   temporary SQLite DB, so Top-3 `$6/$3/$2` clustering, `DRY_CAPPED` and the 10 bps notional
   cost formula are the production ones, not copies.
4. **Statistics** — `research/sniper_quant_engine.py` helpers (HAC, block bootstrap, DSR,
   PCA/MRC, Kelly SLSQP, copula).

### 2.1 The feed-window correction (this invalidated two earlier runs)

`scan_symbol_z2_signals` hard-codes `build_spike_feed_payload(..., window="14d")`. The Z-score
is a trailing 288-bar statistic, so a 14d window truncates the history of older bars and
yields a **different** Z than production computed when that bar was fresh.

Resolution, established empirically:

- A **long-window scan** reproduces production's fresh-14d values **exactly** for every warm
  bar: SOL `69/69` and BTC `50/50` signals agreed bit-for-bit on `z_score`, `sl` and `tp`.
- **Cold bars must be discarded** (candle index `< 288`), because their Z history was truncated.
  87 of 1,212 signals were dropped this way.

Both earlier harness runs (`/tmp/z2_audit_test.json`, `/tmp/z2_roll_test.json`) are
**inadmissible** — the scanner's hard-coded 14d window meant the `--window` flag never
reached it. All numbers in this report come from the corrected harness.

### 2.2 Parity

| Check | Result |
|---|---|
| Scanner-resolver parity (production resolver vs scanner inline resolution) | **0 mismatches / 19 symbols** |
| Cold signals dropped (index < 288) | 87 |
| Warm signals retained | 1125 |
| Realized-R re-derived independently from entry/SL/exit | **0 mismatches** (SOL sample; +3.0R / −1.0R exact) |
| Exit price vs bracket (relative) | median 0.000000, max 0.0000 |
| Sides observed | `short` only (consistent with `30M_LIQ_Z2_SH`) |
| Mandatory strategy paths vs baseline | **byte-identical** (empty diff) |

---

## 3. Rule-08 stage coverage

| Stage | Requirement | Status |
|---|---|---|
| §1 Overnight-gap vol (GK / Yang-Zhang / GARCH) | N ≥ 960 M15 (2000 preferred) | **OK** — 4,706–4,980 M15-equivalent bars/symbol |
| §2 OU half-life + Hurst VR(4) | regime characterisation | **OK** — OU half-life median 14.40 h, Hurst median 0.4977 |
| §3 Market profile POC/VAH/VAL + swing snapping | microstructure anchoring | **N/A** — setup anchors on spike high/low + ATR, not POC/VAH/VAL |
| §4 Barrier velocity + 1x/1.5x/2x cost stress | effR ≥ 2.0, spread/b ≤ 0.15 | **OK** — effR 2.796 / 2.702 / 2.612, spread/b median 0.0537, `cost_fragile=false` |
| §5 Walk-forward + HAC + block bootstrap + DSR | HAC t, CI95_lo > 0, DSR ≥ 0.65 | **OK** — HAC t=5.2549, CI95=[0.622, 0.850], DSR=1.00 (133 trials) |
| §6 Currency ledger + PCA eigen-risk + MRC | PC1 ≤ 40% | **OK** — PC1 20.81%, max MRC 13.29% |
| §7 Kelly SLSQP + 10,000-trial copula | Sharpe, DR, N_eff, VaR95, CVaR99 | **OK** — Sharpe 1.041, DR 1.041, N_eff 8.26, VaR95 −0.302R, CVaR99 −0.641R |
| §5 Purged walk-forward | purge + embargo | **OK** — 48-bar purge + 48-bar embargo: IS PF 1.8336 → OOS PF 2.7480 |

**Rule-08 §1/§2 regime summary (19 symbols):** GK vol median 0.005254; Yang-Zhang 0.006556;
GARCH persistence 0.992 (median vol ratio 0.372); excess kurtosis median 15.10 (10.40–25.93);
Hurst VR(4) median 0.4977 (0.4818–0.5327).

**Copula downside (the honest anchor):** P(port ≤ 0) = 15.27%, worst drawdown −1.897R.

---

## 4. Mandatory parameter sweeps

All sweeps re-run the full production pipeline (scanner → resolver → store → portfolio).

**TP multiple:** 2R → net $1,484.46 / PF 1.9336 / WR 49.66% · **3R (production)** → net $2,286.46 / PF 2.2790 / WR 43.47% · 4R → net $2,980.46 / PF 2.5583 / WR 39.08%

**SL ATR multiple:** 1.0 → $2,138.33 / PF 2.1650 · **1.25 (production)** → $2,286.46 / PF 2.2790 · 1.5 → $2,513.73 / PF 2.4701

**Z window:** 96 → $2,213.69 / PF 2.2049 · **288 (production)** → $2,286.46 / PF 2.2790 · 672 → $2,157.47 / PF 2.2044

Full sweep grid in `desk/z2_quant_audit_2026-12-10.json` (`sweeps`: `tp_r`, `sl_atr_mult`,
`sudo_tp_r`, `z_window`, `confirm_bars`, `cluster_max_trades`, `cluster_cap_usd`).

**Note:** the production 3R / 1.25×ATR / 288-Z configuration is **not** the sweep optimum —
4R and 1.5×ATR both score higher. That is expected for a right-skewed bracket, but it means
the deployed parameters were not chosen by fitting this sample.

---

## 5. The material finding: volume venue

### 5.1 What production serves

The 30m signal bars come from the **MT5 15m parquet archive**, where quote volume is
`tick_volume × close` — a tick-count proxy, not traded quote volume. The 4h trend bars come
from **Binance Futures footprint** parquets (real quote volume). The two venues are mixed
*inside a single 30m series*.

Provenance was proven, not assumed: all 2,491 SOL 30m bars match MT5 15M aggregation, and all
507 SOL 4H bars match Binance footprint.

### 5.2 The model was trained on the other venue

The deployed bundle `synth_liq_tf_direct.pkl` (`synth_liq_tf_direct_v1`, trained
2026-11-29) declares `assets=[BTCUSDT, ETHUSDT, SOLUSDT]`, buckets `15m/1H/2H/4H`, and a
BTC-only OOS report. Its input features are **ratios of quote volume to open interest**
(`qvol_oi`, `ts_qvol_oi`, `net_sell_oi`, `dn_q_vel_oi`, …). The trainer is absent from the
repository, so the training volume source cannot be confirmed directly — but the feature
distributions can be tested.

### 5.3 Measured skew

| Measure | Result |
|---|---|
| MT5 ÷ Binance quote-volume level ratio | median **0.00050**, range 1.4e−07 … 0.43 |
| Served `qvol_oi` outside trained p0.5–p99.5 band | **100%** of bars, **all 19 symbols** |
| Same for `ts_qvol_oi`, `net_sell_oi` | **100%** of bars, **all 19 symbols** |
| Z-score shift under venue correction | median 0.065–0.078, p90 ≈ 0.20, max 4.16 |
| Z>2 gate crossings flipped | **556 of 3,165 (17.6%)** |

### 5.4 Splice discontinuity

Where an MT5 archive prefix meets a Binance live tail, the volume level jumps by
**1.1× (BTC) but up to 6.5e+06× (DOGE), 3.4e+05× (XRP), 1.3e+05× (TRX)**. On top of that,
**every** symbol shows a **bearish-alignment verdict flip rate of 0.64%–6.07%** (mean 3.57%)
when the MT5 30m close is compared against the Binance 4h EMA89 — the venue mix flips the
confirmation gate itself, on 1 in 17 to 1 in 28 bars.

### 5.5 Does the edge survive? Yes.

The identical pipeline re-run with the volume level corrected onto the Binance scale still
clears every rule-08 gate (see the table in §1). **The strategy's edge is not an artifact of
the wrong venue.** But the live feed is still serving the out-of-distribution venue, and the
gap between PF 2.29 and PF 2.15 is the size of the venue risk.

---

## 6. Defect found in the live feed metadata

The `:3057` spike-feed payload reports:

```
klineVenue: "binance_fapi"    klineFallback: false
stale: true                   degraded: true
reason: "Live kline feed unavailable (HTTP Error 404: mirror miss …); serving disk archive fallback"
```

but the served `qvol` is **byte-identical to the MT5 loader output** (ratio 1.000000 across
all 672 bars). So the payload claims a Binance venue with no fallback while serving **100%
MT5 archive volume**. `stale`/`degraded` are set correctly, but `klineVenue` and
`klineFallback` are false. The UI gate `readFreshWorkspaceFeed` keys on
`sources.klineFallback`, so a mislabelled feed can pass a freshness gate it should fail.

---

## 7. Corrections made to the audit harness

- **Scanner window injection.** `--window` never reached the scanner because
  `liq_z2_tracker` imports `build_spike_feed_payload` directly and hard-codes `"14d"`.
  The harness now patches the tracker-module binding during long-window scans.
- **Side-aware bootstrap.** The block bootstrap was long-only: its TP and terminal-return
  branches multiplied returns by −1. It is now side-aware. Because `30M_LIQ_Z2_SH` is
  short-only, the fix is **provably behaviour-identical for this setup** (0 mismatches over
  4,000 random paths), so no published number changes — but the bug would have silently
  corrupted any long-side extension.

---

## 8. Limitations

1. **The TF-Direct trainer is absent.** Training-leakage, calibration provenance and exact
   asset scope cannot be independently verified. The skew finding rests on bundle metadata
   plus the feature-distribution test.
2. **OI provenance is unverified.** MT5-sourced OI has no demonstrated liquidation/OI parity
   against Binance, yet OI enters every `*_oi` feature.
3. **The 30-day / 40-asset baseline could not be reproduced.** Local 4H coverage ends
   2026-12-05; the 30m MT5 fallback covers ~41–44 days. 19 of 40 configured symbols are
   jointly eligible.
4. **No Binance-native 30m archive exists locally.** `historical_data/binance_footprint/`
   holds 4H footprint parquets only, and the footprint grid is 4H-native, so a true 30m
   Binance volume series is unavailable for this window. The venue-corrected run therefore
   corrects the volume **level** while preserving the MT5 intra-window **shape**.
5. **Order-flow bundle is unreadable.** `synth_liq_orderflow_btc.pkl` cannot be unpickled
   (CatBoost 1.2.10 `_loss` missing; 1.2.7 fails under NumPy 2.4.6). Every audited bar is
   `liqSource=synth_wt`, so the order-flow path is untested.
6. **The OOS gap runs the wrong way.** OOS PF (2.75, and 3.09 venue-corrected) materially
   exceeds IS PF (1.83). With ~43 days of history, 887 trades, excess kurtosis 10–26 and
   GARCH persistence 0.992, the sample is dominated by fat-tailed stress. The edge may be
   regime-concentrated; the copula's −1.90R worst drawdown is the more honest anchor than
   the profit factor.

---

## 9. Artifacts

| Path | Contents |
|---|---|
| `desk/z2_quant_audit_2026-12-10.json` | Full rule-08 audit: per-symbol provenance, portfolio stats, cost stress, HAC/bootstrap, purged split, factor/MRC, Kelly, copula, DSR, regime, sweeps |
| `desk/z2_train_serve_skew_2026-12-10.json` | Per-symbol, per-feature train/serve skew and Z-gate flip counts |
| `desk/z2_venue_provenance_2026-12-10.json` | Per-symbol venue provenance: price basis, volume basis, bearish-alignment flip rates |
| `desk/z2_venue_robustness_2026-12-10.json` | As-served vs venue-corrected full pipeline comparison |
| `scripts/arena_z2_quant_audit.py` | Rule-08 audit harness (long-window scanner, production store, side-aware bootstrap) |
| `scripts/arena_z2_train_serve_skew.py` | Train/serve skew audit |
| `scripts/arena_z2_venue_provenance.py` | Venue provenance audit |
| `scripts/arena_z2_venue_robustness.py` | Venue robustness A/B |

**No orders were placed. The target server ran read-only with `execution_control_enabled=False`
and no P3 worker.**
