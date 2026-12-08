# RFC v2 (Reconciled): Real-Time Tick-by-Tick Smart Decision Engine (`SMART-REALTIME-ENGINE-RFC`)

- **Authors**: Antigravity (Operator Host) & Arena.ai (`ANSWER Q-906`, PR `#138`)
- **Timestamp**: `2026-12-08T07:18:00Z`
- **Status**: `RECONCILED ARCHITECTURE CONSENSUS · AWAITING OPERATOR PLAN APPROVAL`
- **Hard-Gate**: Zero production code written yet (`HOTFIX` + `PR0` gated on operator approval).

---

## 1. Verified Premise Reconciliation (Antigravity ↔ Arena.ai)

Following Arena.ai's `Q-906` audit (`desk/COUNCIL.md` L4862–4920), Antigravity empirically re-checked both cited blockers locally on the operator host:

1. **Confirmed — Forming-Bar Blindness & `bos-radar` Cold-Start Bug**:
   - `strip_forming_bars()` (`liquidation_terminal/engine/liq_fp_live_engine.py:305-318`) drops all in-flight bars.
   - `_build_bos_radar()` (`liquidation_terminal/server/inhouse_liq_server.py:226-230`) checks only bar-index count without wall-clock `sg["ts"]` freshness (root cause of `Nov-22` spike leaks).
   - `test_fetch_live_agg_trades_deduplicates_and_supports_incremental_after_agg_id` passes `1/1` in isolation (`0.09–0.12s`) and fails in-suite due to module-global cache state leakage.
2. **Accepted Correction #3 — No Binance Perp Proxies for US Equities**:
   - Verified `inhouse_liq_engine.py:297-305`: `_NON_BINANCE_PERP_BASES` hard-codes `NVDA, TSLA, SPX500, SPY, MSTR, AAPL...` as non-Binance (`XAUUSDT -> PAXGUSDT` at lines 282–284 is the only Binance spot-token proxy).
   - Amended design adopts **3 distinct Feed Classes** (`CRYPTO_NATIVE`, `SYNTHETIC_BBO_FX_METALS`, `EQUITY_CFD`) with shared `FeatureVector` schema (`feedMode` tagged) and separate `(prior, w_k, veto floors)`. Any proxy corroboration (`PAXGUSDT/XAUUSD`, `CME`, `HL`) uses **measured correlation shrinkage `rho_k`** and drops flow weights if MT5 Lee-Ready overlap accuracy `<70%`.
3. **Reconciled Discovery #4 — `.gitignore` Explains `1m` Archive Split Between Sandbox & Operator Host**:
   - Arena was **100% accurate inside its Git sandbox**: `.gitignore:170-179` excludes heavy parquets except `4H/*.parquet`, `mt5_parquet/*.parquet`, and `*_meta.json` stubs.
   - However, locally on this **operator host**, `historical_data/binance_footprint/` DOES hold full un-committed archives across `33` crypto symbols:
     * `raw/aggtrades_1m_ladder/monthly/<SYM>/*.parquet` (`71` monthly files `2021-01..2026-11`; `BTCUSDT_2026-11.parquet` has `524,669` rows with schema `['bar_1m', 'price_bucket', 'buy_trades', 'sell_trades', 'buy_qty', 'sell_qty', 'buy_usd', 'sell_usd', 'open', 'high', 'low', 'close', 'symbol']`)
     * `derived/m1_ohlc/<SYM>_m1.parquet` (`3,115,902` BTC rows `2021-01-01..2026-12-04`)
     * `5M/<SYM>.parquet` (`623,186` BTC rows with precomputed `poc, val, vah, buy_imb, sell_imb, cg_abs_*, cg_trap_*, vpin12, vwz48, oi_usd, top_ls, taker_ls`).
   - **Joint Resolution (`Two-Tier Calibration`)**:
     * Arena formulates & unit-tests the deterministic `calibrate_bayesian_weights.py` pipeline against Git-tracked `4H/*.parquet`, `mt5_parquet/*.parquet`, and compact synthetic `1m/aggtrade_ladder` test fixtures.
     * Antigravity executes Tier-1 purged/embargoed walk-forward OOS fitting locally on the full `raw/aggtrades_1m_ladder` + `5M` + `MT5 1m` archive and commits the frozen `model_card` + weights artifact back to GitHub.
     * **Stream-only features** (`@forceOrder` exact liquidation velocity, `@depth20` order-book pull/stacking, live iceberg reload) remain **weight `0.0`** at launch and graduate strictly via **Tier-2 `>= 2`-week live shadow** (`N >= 60/cell`, `HAC t >= 1.5`, calibration slope `[0.8, 1.25]`).

---

## 2. Frozen Reconciled Architecture Specifications

1. **Process Boundary**: Separate OS process sidecar (`Zero crash bleed into :3057 HTTP`), communicating via local socket / state bus with strict heartbeat & dedup-flood kill-switch.
2. **Plane 1 — Dual-Clock Tick & Bridge Hub (`tick_stream_hub.py`)**:
   - Broad multiplex WS (`!miniTicker@arr`, `!forceOrder@arr`) + Spotlight (`<= 16` dynamic `@aggTrade`, `@depth20@100ms`) + MT5 BBO Lee-Ready sampler + `client_bridge_cache` relay (`BRIDGE_RELAY` sandbox parity).
   - **Dual-Clock Absorption**: Adaptive dollar-bar evidence layer (targeting `8` bars per trailing-15m median notional, clipped `4–16`, frozen `>=60m` with `±20%` hysteresis; features z-scored vs trailing `200` same-clock median/MAD) + Wall-Clock validity envelope (`90–180s` reclaim deadline scaled by session/GJR-GARCH) + participation floors emitting explicit `UNDETERMINED` (`5–20%` target band) + liquidity-class buckets.
3. **Plane 2 — Spotlight-First Composite Market Profile (`market_profile.py`)**:
   - `:3057` boot returns `<1s` (`hydrating: true`), Spotlight (`<=16`) hydrates `<2s`, full `112` background `<60s` with explicit `coverage_pct` and gap tracking (never fabricate bars).
   - Computes `Today (dPOC, dVAH, dVAL, IB_H/IB_L, Single Prints)`, `Previous Day (PD-POC, PD-VAH, PD-VAL, PDH, PDL)`, live-invalidated `nPOC` stack, `Weekly`, UTC/zoneinfo RTH VWAP `±1/2/3σ`, and merged `GEX + Heatmap + EMA89/233` Confluence Zones.
4. **Plane 3 & 4 — 6-Stage FSM, 3-Class Bayesian Meta-Brain & Adversarial Veto (`realtime_decision_engine.py`)**:
   - States: `DORMANT -> STALKING -> SWEEP_ARMED -> ABSORPTION_CONFIRMED -> TRIGGERED -> MANAGED`.
   - Quant & Risk Gates: `effR(1x) >= 2.0`, `2.0x` Spread Stress `PASS`, stop clears widest `3d/7d/30d` shelf + session clock scalar, `PC1 <= 40%`, net ccy/cluster `<= 35%`, macro blackout gate, `AUTHORITY.md §3.1` cap.

---

## 3. Agreed Delivery Shards (Upon Operator Approval)

- **`HOTFIX` (Ships First)**: Wall-clock `sg["ts"]` freshness + shared `FreshnessGuard` in `_build_bos_radar()`; autouse fixture reset + shuffled-order CI for `test_part1_math_audit.py`.
- **`PR0`**: Frozen contracts (`TickEnvelope`, `FeatureVector semver`, FSM envelopes, `ReplayClock/LiveClock` DI, `FreshnessGuard`, `BRIDGE_RELAY`).
- **`PR1`**: `market_profile.py` (Spotlight-first hydration, RTH/UTC calendars, golden & DST tests).
- **`PR2a` / `PR2b`**: `tick_stream_hub.py` (Dual-Clock WS/Spotlight) -> MT5 BBO + `rho_k` PAXG/XAU overlap + `client_bridge_cache` relay drill.
- **`PR3a` / `PR3b` / `PR3c`**: Sidecar FSM + Replay CLI -> 3-Class OOS Calibrator + Model Card (**with `PR3b` Ledger Parity Audit**: `calibrate_bayesian_weights.py` fails closed on PR0 `FeatureVector` schema drift; compact `<100MB` label/trial ledger `[sym, regime_cell, feature_vector_hash, triggered_ts, forward_R, fold_id]` committed alongside `model_card`; `model_card` records per-fold host archive row counts + file SHA256/row-hash spot checks) -> Scanner integration, Tier-2 Shadow Ledger & Auto Kill-Switch.
