# Full-Stack Audit & Hardening Report — `liquidation_terminal/` (2026-12-06)

## Scope & Methodology

Line-by-line review of all production, research, launcher, and UI modules under `liquidation_terminal/`:

- **Execution & ML Engine (`engine/`)**: `liq_fp_live_engine.py`, `live_trade_store.py`, `liq_fp_features.py`, `liq_fp_ml.py`, `synth_liq_orderflow.py`, `synth_liq_wt.py`, `orderflow_liq_db.py`
- **HTTP API, Cache & Market Adapters (`server/`)**: `inhouse_liq_server.py`, `cache.py`, `feed_health.py`, `inhouse_liq_engine.py`, `inhouse_fp_signals.py`, `inhouse_fx_engine.py`, `inhouse_whale_tracker.py`, `inhouse_sweep_hazard.py`, `inhouse_quant_models.py`, `institutional_flows.py`
- **Frontend UI & Realtime Transport (`ui/src/`)**: `App.tsx`, `store/terminalStore.ts`, `services/wsManager.ts`, `services/terminalApi.ts`, `services/tradeSpikeMonitor.ts`, `utils/realtimeBook.ts`, `utils/riskCalc.ts`, `components/RiskPanel.tsx`
- **Research & Portfolio Layer (`research/`)**: `harness.py`, `risk_engine.py`, `validate_edge.py`
- **Launcher, Tests & DX**: `start_live_terminal.py`, `tests/`, `tests/browser/playwright.config.mjs`, `README.md`

---

## Ranked Concrete Improvements & Implemented Fixes

### 1. [CRITICAL · Execution Safety & Risk Governance] Unverified/Wrong-Account/`$2,500` Fallback Equity Poisoned Intraday DD Breaker, Leaked Into `/api/liq/quant`, & Sized `$2.50` Risk on Negative-EV `REJECT` Setups
- **Locations**: `engine/liq_fp_live_engine.py`, `engine/live_trade_store.py`, `server/inhouse_liq_server.py`, `server/inhouse_quant_models.py`
- **Findings**:
  1. When MT5 connected to a non-matching login (e.g., `$100,000` demo `#11808165` instead of authorized `#5126976`) or fell back to `$2,500` simulation equity, `probe_mt5_status()` and `step_once()` fed that unverified equity into `check_and_enforce_breakers()`, anchoring `dd_anchor["peak_eq"]` at `$100,000` and immediately tripping a false `INTRADAY_DD_BREAKER` when real `#5126976` (`$2,466`) connected.
  2. `SIMULATE_REPLAY` and offline DRY snapshots saved `equity_usd = 2500.0`, which `build_live_engine_payload()` forwarded directly into `/api/liq/quant` as live equity.
  3. `build_quant_telemetry()` floored `recommendedRiskUsd` to `max(2.50, ...)` even when both long and short barrier candidates were `REJECT` (`evR <= 0.0`, `halfKellyPct == 0.0`).
- **Fix**:
  - `probe_mt5_status()` zeroes `equity` / `balance` when `account_match` is `False` (retaining `reported_equity` for diagnostics), and `step_once()` only feeds verified `account_match` equity into `check_and_enforce_breakers()`.
  - `check_and_enforce_breakers()` ignores non-finite or `<= 0` equity without mutating `dd_anchor`.
  - `build_live_engine_payload()` and `/api/liq/quant` require `mt5_status.connected and mt5_status.account_match is True and scan_mode != "SIMULATE_REPLAY"` before exposing live `equity_usd`.
  - `build_quant_telemetry()` returns `recommendedRiskUsd = 0.0` and `preferredSide = None` whenever `kelly_full <= 0.0` or `best_ev <= 0.0`.

### 2. [CRITICAL · Broker Routing] Resolved MT5 Broker Suffix Symbol (`BTCUSD.pi` / `mt5_candidates`) Dropped Before `execute_setup()` and `manage_trailing_stops()`
- **Locations**: `engine/liq_fp_live_engine.py`
- **Findings**: `step_once()` resolved broker-specific symbol suffixes via `_resolve_mt5_symbol()`, but candidate dicts kept hardcoded `meta["mt5"]` (`BTCUSD`), causing order placement and `manage_trailing_stops()` `mt5_to_bsym` reverse lookups to miss suffixed symbols.
- **Fix**: Stamped resolved `res["mt5_symbol"] = msym` on every evaluated candidate and expanded `mt5_to_bsym` in `manage_trailing_stops()` across all `mt5_candidates` plus dot-suffix fallback.

### 3. [HIGH · Feature Parity] Live REST Kline Overlay Wiped Cached CoinGlass Footprint Columns
- **Locations**: `engine/liq_fp_live_engine.py`
- **Findings**: `fetch_closed_tf_bars_and_oi()` overwrote `bars_map[bts]` wholesale when stitching live `/fapi/v1/klines` rows, erasing cached 2H/4H CoinGlass Footprint columns (`poc`, `zero_top`, `zero_bot`, `buy_imb`, `sell_imb`, `cg_*`, `vpin_rank`, `vwz48`) on overlapping bars.
- **Fix**: Merged live REST OHLCV into `**(bars_map.get(bts) or {})` so cached Footprint features remain intact.

### 4. [HIGH · Data Honesty & API Semantics] Silent Stale Parquet Fallback, Stale-Flag Laundering, Ignored `?refresh=1`, Ignored `&imb=`, & `tick_mult=0` ("Auto") 4× Row Bloat
- **Locations**: `server/cache.py`, `server/inhouse_liq_engine.py`, `server/inhouse_liq_server.py`, `ui/src/services/wsManager.ts`
- **Findings**:
  1. When live Binance REST failed while local 1m parquet existed, `load_hybrid_klines_and_oi()` served disk archive bars without `stale: True`, allowing `TTLCache` and the UI to treat outdated archive data as fresh live candles, footprints, and sweep timers.
  2. `TTLCache.get_or_build()` lacked `force=True`, so `?refresh=1` retry buttons returned cached payloads.
  3. `/api/liq/fp` ignored `&imb=` and clamped `tick_mult=0` ("Auto" in `terminalStore.ts`) to `0.25` instead of `1.0x` base tick, inflating footprint row counts 4× by default and rebuilding full 2D liquidation heatmaps on cold cache.
- **Fix**:
  - Marked REST-failed parquet fallbacks with `stale`, `staleAgeSec`, `degraded`, `liveFetchFailed`, and `reason`, propagating them through `build_chart_payload()`, `build_light_bos_candles()`, `build_spike_feed_payload()`, `build_quant_telemetry()`, `/api/liq/fp`, and `/api/liq/sweep-timing`.
  - Added `force: bool = False` and `peek()` to `TTLCache`; wired `?refresh=1` across `/api/liq/chart`, `/api/liq/signals`, `/api/liq/fp`, `/api/liq/sweep-timing`, and `/api/liq/quant`.
  - Mapped `tick_mult <= 0` to `1.0` ("Auto"), accepted both `imb` and `imb_ratio`, and decoupled cold `/api/liq/fp` from `build_chart_payload()` via `CACHE.peek()`.

### 5. [HIGH · Paper-Trading Realism] DRY `LIMIT` Orders Filled Immediately Without Price Touch
- **Locations**: `engine/live_trade_store.py`
- **Findings**: `record_trade_entry()` marked DRY `LIMIT` orders `DRY_OPEN` immediately at creation even when market price never traded back to `entry_price`.
- **Fix**: Introduced `DRY_PENDING` lifecycle for non-`MARKET` DRY entries: pending limits wait until closed/intrabar range touches `entry_price` (with conservative fill-bar SL check) and expire as `DRY_EXPIRED` after 96 hours if untouched, while `MARKET` DRY entries remain immediate `DRY_OPEN`.

### 6. [HIGH · Frontend Realtime & State Resilience] 1000× Spot WS Price-Scale Bug, Unmount Socket Leaks, Stuck Radar Spinner on Timeout, Frozen BOS Radar on FX View, & Corrupt `localStorage` Crashes
- **Locations**: `ui/src/utils/realtimeBook.ts`, `ui/src/utils/layoutSanitizer.ts`, `ui/src/services/wsManager.ts`, `ui/src/App.tsx`, `ui/src/store/terminalStore.ts`, `ui/src/components/RiskPanel.tsx`
- **Findings**:
  1. When `fstream.binance.com` fell back to `data-stream.binance.vision` for `1000PEPE` / `1000SHIB` / `1000BONK` / `1000FLOKI`, Spot streams delivered 1× token prices and 1000× quantities without rescaling `@bookTicker`, `@depth20`, `@aggTrade`, or `@kline_`.
  2. `loadSweepRadar()` caught `AbortError` without resetting `sweepRadarLoading`, so a 10s `fetchTerminal` deadline left `sweepRadarLoading: true` stuck permanently.
  3. `loadBosRadar()` returned early whenever an FX pair was selected, freezing cross-market BOS alerts.
  4. `App.tsx` unmount cleanup left module-level WebSockets (`ws`, `bybitWs`, `okxWs`) and timers running.
  5. `terminalStore.ts` restored unvalidated `localStorage` layout fields, and `RiskPanel.tsx` reset `peakEquity` on non-equity config edits.
- **Fix**: Added `spotFallbackPriceScale()` and `scaleDepthLevels()` across all 4 Spot WS channels; replaced permanent `fstreamBlocked`/`bybitWsBlocked` flags with 5-minute TTLs; fixed `loadSweepRadar()` `finally` cleanup and `loadBosRadar()` FX guard; added `disconnectAllWs()` on `App` unmount; added enum/type-safe `layoutSanitizer.ts`; and preserved `peakEquity` across non-equity config edits in `RiskPanel.tsx`.

### 7. [MEDIUM · Concurrency & Fault Recovery] Thread-Unsafe `_LIVE_FP_CACHE` Trade Double-Counting & Permanent `_FAPI_GEO_BLOCKED` Latches
- **Locations**: `server/inhouse_fp_signals.py`, `server/inhouse_liq_engine.py`
- **Findings**: Concurrent `/api/liq/fp` and `/api/liq/signals` requests mutated `_LIVE_FP_CACHE[ck]["tail_map"]` without synchronization, double-counting incremental `aggTrades`. Transient HTTP 403/451 responses permanently latched `_FAPI_GEO_BLOCKED = True` for the entire process lifetime.
- **Fix**: Added per-key locks (`_get_fp_key_lock(ck)`) around `_LIVE_FP_CACHE` reads/updates and replaced permanent geo-block booleans with 300-second TTL timestamps.

### 8. [MEDIUM · Constitutional Sizing & Attribution] Footprint Conviction Boost Could Exceed 1% Equity Ceiling, `NaN` Equity Unguarded, & Non-`liq_` MT5 Comments Defaulted to `WALL_LIM`
- **Locations**: `engine/liq_fp_live_engine.py`, `engine/liq_fp_ml.py`
- **Findings**: Post-scoring `1.10x`/`1.15x` footprint conviction boosts capped at `$25.0` without re-applying `equity_usd * 0.01`; `compute_target_risk_usd()` / `compute_er_target_risk_usd()` lacked `math.isfinite()` guards; and manual MT5 comments without `liq_` defaulted to `WALL_LIM`.
- **Fix**: Enforced `min(25.0, equity_usd * 0.01)` after conviction multipliers, guarded non-finite inputs, aligned `strategy_profile` labels, and added `_infer_setup_from_mt5_comment()` mapping non-`liq_` comments to `EXTERNAL`.

### 9. [MEDIUM · Zero-Lookahead Causality & Research Integrity] `.bfill()` Future Leakage, `_near_wall` Same-Bar Leak, `validate_edge.py` `i + liq_win` Leak, IS/OOS Curve Leakage in `harness.py`, & `RiskEngine` Stop Validation
- **Locations**: `engine/synth_liq_orderflow.py`, `engine/liq_fp_features.py`, `engine/liq_fp_ml.py`, `server/inhouse_fp_signals.py`, `research/harness.py`, `research/validate_edge.py`, `research/risk_engine.py`
- **Findings**: `.bfill()` on rolling ATR/OI/24-bar extrema leaked early-window future values into index 0; `_near_wall` matched walls with `start_ts == ts`; `vwap2sd_signals()` scanned `i + liq_win` past entry bar `i + 1`; `harness.py` passed full-sample `eq_curve` into `is_metrics` and `oos_metrics`; and Python `RiskEngine.size_signal()` accepted wrong-side stops (`abs(entry - stop)`).
- **Fix**: Eliminated all `.bfill()` calls in favor of strictly causal seeding, restricted `_near_wall` to `start_ts < ts`, capped `validate_edge.py` confirmation window at `i + 1`, built slice-isolated equity curves in `harness.py`, and enforced directional stop/target & portfolio exposure gates in `RiskEngine`.

### 10. [LOW-MEDIUM · Upstream Health, Resource Cleanup & DX] GEX Outage Cached as `200`, Empty Whale Filter Returned `502`, Unpaired Divergence Arrays, Unclosed DuckDB Handles, Missing Static Asset Crash, Custom `--db-path` State Sharing, & Playwright `.venv` Python Resolution
- **Locations**: `server/inhouse_liq_engine.py`, `server/inhouse_whale_tracker.py`, `server/inhouse_liq_server.py`, `engine/orderflow_liq_db.py`, `start_live_terminal.py`, `tests/browser/playwright.config.mjs`
- **Fix**: Added `sourceHealth` tracking to `fetch_live_gex_levels()` on supported options symbols; preserved `available: True` (HTTP `200`) on `fetch_live_whale_orders()` when strict filters match 0 wallets while Hyperliquid is healthy; paired per-bar indices in `_compute_liq_divergence()`; wrapped DuckDB connections in `try ... finally`; returned HTTP `404` JSON on missing static assets; isolated `<db>.state.json` + PID-verified lock unlinking in `start_live_terminal.py`; and auto-detected `.venv/bin/python` / `python3` in `playwright.config.mjs`.

---

## Verification Summary (`VERIFIED`)

- `npm run terminal:build`: **PASS** (`dist/app.css` + `dist/app.js` compiled cleanly)
- `npm run terminal:test:ui`: **PASS** (`26/26` Node `--experimental-strip-types` unit tests, including new 1000× Spot WS scaling and `layoutSanitizer` suites)
- `.venv/bin/python -m pytest liquidation_terminal/tests -q`: **PASS** (`237/237` Python tests, including 16 new end-to-end audit regression tests in `tests/test_audit_regressions.py`)
- Browser fixture suite (`npm run terminal:test:browser`): Executed in GitHub Actions CI (`liquidation-terminal.yml` with Chromium installed) on the pull request prior to merge; local sandbox lacks a preinstalled Chromium binary and blocks browser CDN downloads.
- Live exchange / MT5 host boundary (`UNVERIFIED-BY-AGENT` in sandbox): Outbound exchange/chain hosts remain blocked in the Arena sandbox; live market/MT5 acceptance remains an operator-host check per `README.md` and `desk/AUTHORITY.md`.
