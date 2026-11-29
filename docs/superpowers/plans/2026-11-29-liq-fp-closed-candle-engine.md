# Causal Liquidation & Footprint Closed-Candle Live Engine Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans with strict TDD and /verification-before-completion.

**Goal:** Deliver a verified 100% zero-lookahead closed-candle `4H` causal liquidation trading engine on Blueberry MT5 `#5126976` (with strict minimal-lot sizing, shared `$24.66` / `1.0%` book risk cap, server-side SL/TP brackets, real-time historical replay simulation, and synchronized `:3057` UI visibility for signals + live trades).

**Architecture:**
1. **Shared Causal Engine Module (`engine/liq_fp_live_engine.py`)**: Houses `compute_causal_walls_4h()` (zero future normalization/lifespan sorting, scale-invariant log grid, prefix-truncation invariant), closed-bar Binance + parquet stitcher (`klines_1m + agg_footprint + live REST`, strictly discarding forming candles), causal `EMA 233` & `ATR14` stop construction, `scripts/mt5_order_risk.py` reuse (`validate_bracket` + `size_order` minimal-lot/non-compression), `PRE_TRADE_INTERLOCK_RULE §11B` gate, total MT5 account risk guard across all open positions + pending orders, `4H` TTL/EMA-flip order cancellation, and `--dry`, `--simulate-replay`, and `--live --i-understand-live-risk` CLI runners writing `engine/data/liq_fp_live_state.json`.
2. **`:3057` Signal & Footprint Parity Fix (`scripts/inhouse_fp_signals.py`, `scripts/inhouse_liq_server.py`, `scripts/legend_ui/`)**: Fix `aggTrades` tail gap blackout (`80`-batch pagination / deep tail coverage instead of `4500s`/`10`-batch cap), align `fp_tick` closer to CoinGlass `ROW_LADDER` density (cap `280` rows), annotate `causalConfirmTs` (`a+3` for `sdiv`, `i2` for `trap`, `l` for single-bar) and `isClosed`, expose `/api/liq/live-engine`, and display live signals + engine setups/trades inside `:3057`.
3. **TDD & Replay Verification (`tests/test_liq_fp_live_engine.py`)**: Fail-first tests proving zero forming-candle triggers, prefix-truncation causality, `SDIV`/`TRAP` confirmation lag alignment, `[PIT-18]` & `1.0%` book cap rejection (`never compress stops`), minimal-lot MT5 sizing, TTL/EMA cancellation, end-to-end closed-bar replay simulation, and `:3057` HTTP endpoint integration.

**Tech Stack:** Python 3.14, DuckDB, NumPy, SciPy, MetaTrader5 API, Node/Tailwind/TypeScript (`scripts/legend_ui/build.mjs`), pytest.

---

## Review Focus (Critical Edge Cases Pinned by Tests)
1. **Forming / Running Candle Guard**: Passing an in-flight `4H` bar whose `close_ms > now_ms` MUST strip that forming bar before computing EMA233, causal walls, or order placement — never punch mid-candle.
2. **Zero-Lookahead Prefix Invariance**: `compute_causal_walls_4h(bars[:t+1])` MUST equal `compute_causal_walls_4h(bars[:N])[:t+1]` bit-for-bit across all thresholds & walls.
3. **Book Risk Cap & Stop Non-Compression**: When live Blueberry `#5126976` risk across all positions & pending orders already exceeds `1.0%` (`$24.66` — currently `$72.30`), engine MUST emit `BOOK_RISK_CAP_REACHED`, punch ZERO live MT5 orders, and NEVER compress stops below `max(2.8*ATR, 5*spread, 1.8%)`.
4. **Minimal-Lot Sizing & `[PIT-18]` Gate**: Uses broker `volume_min` (`0.01` / `0.1` BCH) via `scripts/mt5_order_risk.size_order` & `validate_bracket` (`Spread/SL <= 20%`, `TP >= 2.0R`); rejects symbols failing `[PIT-18]` or min-lot risk cap cleanly.
5. **Real-Time Replay Parity & `:3057` Sync**: End-to-end replay simulation streams closed `4H` historical bars into `LiqFpLiveEngine.step_closed_bar()`, asserts signal/order decisions match offline causal backtester, persists `liq_fp_live_state.json`, and serves identical signals/trades from `:3057` `/api/liq/live-engine` & `/api/liq/signals`.

---

### Task 1: TDD Red Phase — Write Failing Tests (`tests/test_liq_fp_live_engine.py`)
- Create `tests/test_liq_fp_live_engine.py` covering all 5 Review Focus invariants + causal `SDIV`/`TRAP` metadata + `:3057` endpoint JSON check.
- Run `pytest tests/test_liq_fp_live_engine.py` and verify it fails on missing `engine.liq_fp_live_engine` / missing causal fields.

### Task 2: Fix `:3057` Footprint Tail Blackout, Ladder Resolution & Causal Timestamps
- Update `scripts/inhouse_fp_signals.py` (`_load_parquet_fp_buckets`, `build_footprint_bars`, `compute_signals_and_study`) using Code Map lines.
- Verify `tests/test_telemetry_parity.py` & `/api/liq/signals`.

### Task 3: Implement `engine/liq_fp_live_engine.py` & Wire `:3057` `/api/liq/live-engine`
- Implement `LiqFpLiveEngine` reusing `scripts/mt5_order_risk.py` (`validate_bracket`, `size_order`), `sovereign_core_engine` interlock rules, `CORE-9` approved MT5 specs, and strict `4H` closed-candle processing.
- Add `GET /api/liq/live-engine` route in `scripts/inhouse_liq_server.py` and concise live-engine dock tab / status badge in `scripts/legend_ui/index.html` & `src/app.ts`, compiled with `node scripts/legend_ui/build.mjs`.
- Run `pytest tests/test_liq_fp_live_engine.py` -> GREEN.

### Task 4: End-to-End Real-Time Replay Simulation, `:3057` Server Restart & Verification-Before-Completion
- Run `--simulate-replay` on historical closed bars + `--dry` live probe on `#5126976`, restart `:3057` cleanly, probe `/health`, `/api/liq/signals?sym=SOLUSDT`, `/api/liq/live-engine`, and run full `pytest` (`rc=0`).
