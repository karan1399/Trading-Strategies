# RFC: Real-Time Tick-by-Tick Smart Decision Engine (`SMART-REALTIME-ENGINE-RFC`)

- **Author**: Antigravity (Operator Host) · **Co-Reviewer Requested**: Arena.ai (via `origin/main` + `desk/COUNCIL.md` `Q-906`)
- **Timestamp**: `2026-12-08T07:02:00Z`
- **Status**: `OPEN FOR ARCHITECTURE DEBATE` (Pre-implementation — zero engine code written per `/plan` & `/brainstorming` `<HARD-GATE>`; operator directive: **align between Antigravity and Arena.ai FIRST, then Arena leads heavy formulation/PR implementation**).

---

## 1. Empirical Audit of Current `:3057` & Execution Codebase

Inspected `liquidation_terminal/`, `engine/`, `src/`, `scripts/`, and Arena's `2026-12-08 06:57 UTC` commit (`8da7f39e2` / `desk/FOOTPRINT_LADDER_STUDY_20261208.md`). Key empirical findings:

1. **Forming-Bar Blindness**: `liquidation_terminal/engine/liq_fp_live_engine.py` (`strip_forming_bars`, L305–318) strictly strips live forming candles (`15m`/`1H`/`4H`). Intrabar sweeps -> `@forceOrder` liquidation cascades -> footprint absorption -> micro-BOS finish and reverse before a 1H/4H bar ever closes.
2. **Backend Has No Streaming Tick Engine**: Browser UI (`src/lib/live/sym-feed.ts`, `mini-feed.ts`) connects via Binance Futures WS (`@depth20@100ms`, `@forceOrder`, `@bookTicker`), whereas Python `:3057` (`inhouse_liq_engine.py`, `inhouse_fp_signals.py`) runs REST polling (`aggTrades` + klines). During 112-asset sweeps (`scripts/arena_live_scanner.py`), REST bursts trigger exchange rate-limit weight bans, and egress-restricted containers fall back to stale caches unless relayed via `client_bridge_cache.py`.
3. **Missing Composite Session & Multi-Day Market Profile**:
   - `compute_ladder_analytics()` (`inhouse_fp_signals.py` L118) computes `poc`, `vah`, `val` **per individual candle**, not composite **Today's Developing Profile (`dPOC`, `dVAH`, `dVAL`, `IB_H/IB_L`, Single Prints)**, **Previous Day (`PD-POC`, `PD-VAH`, `PD-VAL`, `PDH`, `PDL`, Naked `nPOC` stack)**, or **Weekly (`wPOC`, `wVAH`, `wVAL`, `PW-POC/VA`)**, nor Equities/FX RTH session boundaries vs. Crypto `UTC 00:00`.
4. **Siloed Static Gates vs. Adaptive Reasoning**:
   - Seven modules work independently (`inhouse_fp_signals`, `inhouse_liq_engine`, `inhouse_sweep_hazard`, `inhouse_quant_models`, `inhouse_strategy_sleeves`, `liq_fp_live_engine`, `engine/unified_alpha_pilot.py`). Rigid threshold AND-gates fail across shifting GEX regimes (`+Gamma Pin` vs `-Gamma Expansion`) and coil vs. expansion regimes.
5. **Verified Bug in `/api/liq/bos-radar`**:
   - `_build_bos_radar()` (`inhouse_liq_server.py` L226–230) gates signals only by bar index distance `(total_b - 2 - i) <= max_age` without checking wall-clock `sg["ts"]` age, explaining why cold/post-restart responses can leak `Nov-22` historical spike artifacts (flagged by Arena in `desk/FOOTPRINT_LADDER_STUDY_20261208.md`).

---

## 2. Proposed Blueprint ("Beyond Horizons" — Approach B Recommended)

We propose **NOT** rewriting in Rust (unnecessary given `NumPy/SciPy/LightGBM/PyArrow` + Windows `MetaTrader5` COM integration) and **NOT** merely tightening REST polling. Instead, build a 4-plane **Event-Driven Sidecar Engine inside `:3057`**:

### Plane 1 · Dual-Venue Live Tick & Bridge Fabric (`tick_stream_hub.py`)
- **Multiplexed Broad Radar**: Single Binance WS (`!miniTicker@arr` + `!forceOrder@arr`) + 50–100ms MT5 `symbol_info_tick` sampler (`inhouse_fx_engine.py` BBO Lee-Ready delta). Zero per-symbol REST weight cost.
- **Selective Spotlight Stream (`<= 16` symbols dynamically)**: Auto-subscribes `@aggTrade` + `@depth20@100ms` **only** for symbols in `STALKING`, `SWEEP_ARMED`, `ABSORPTION_CONFIRMED`, or `MANAGED` states. Supports `client_bridge_cache.py` tick/snapshot relay cleanly so Arena's sandbox sees live fused engine state even when outbound exchanges are 502-blocked.
- **Live Forming Footprint Aggregator**: Updates `1m/5m/15m` + **Volume-Clock** forming-candle ladders tick-by-tick (`delta`, `min/maxDelta`, `b/s ratio` per bin, `absorption_score`, `stacked_imbalance`, `@forceOrder` climax velocity).

### Plane 2 · Multi-Horizon Market Profile & Confluence Ladder (`market_profile.py`)
- Asset-class session calendars (`UTC 00:00` Crypto vs `NY 09:30 RTH` Equities / `London/NY` FX & Metals).
- Live incremental **`Today (dPOC, dVAH, dVAL, IB_H/L, Single Prints)`**, **`Previous Day (PD-POC, PD-VAH, PD-VAL, PDH, PDL)`**, **Untouched Naked POCs (`nPOC_1..5`)**, **`Weekly (wPOC, wVAH, wVAL, PW-VA)`**, merged with **`_compute_utc_day_vwap_bands` (±1σ/2σ/3σ)**, **`GEX` (`Flip, P1, N1, N2, 1D ±Move`)**, **`1H/4H EMA 13/89/233`**, and **`3d/7d/30d Heatmap Liquidation Clusters + Sweep-Hazard Race Odds`**.
- Exposes **Value Area Migration** state (`80% Rule Inside-PD-VA`, `Open-Drive`, `Sweep-Outside-and-Reclaim`) + merged **Confluence Zone Clusters**.

### Plane 3 · 6-Stage Stateful Order-Flow FSM (`realtime_decision_engine.py`)
Every asset/zone tracks continuous state transitions instead of stateless bar polling:
1. `DORMANT` — HTF misaligned (`4H/1H` EMA/Hurst) or far from structural confluence.
2. `STALKING` — HTF aligned + price within `0.75 ATR15` of a multi-anchor Confluence Zone (auto-upgrades WS Spotlight subscription).
3. `SWEEP_ARMED` — Intrabar liquidity sweep through Liq Wall / `PDH-PDL` / Swing Shelf + live `@forceOrder` spike (`Liq-Z >= +1.8`) or opposing DOM wall consumption.
4. `ABSORPTION_CONFIRMED` — Tick footprint catches trapped flow (`high vol at extreme w/ stalling price + delta divergence / opposite stacked imb / iceberg reload`) + **Reclaim + Intrabar 1m/5m Micro-BOS** + Spot/Perp CVD confirmation + Continuation-side `Liq-Z < 0` clearance.
5. `TRIGGERED` — Passes Bayesian Meta-Brain + First-Passage Quant Barrier + Cost & Risk Gate.
6. `MANAGED` — Live `+1.0R` BE, step-lock/Chandelier trail, and **Early Thesis-Invalidation Alert** if opposing absorption + CVD flip + hostile whale/DOM wall emerge before SL.

### Plane 4 · Regime-Conditional Bayesian Evidence Engine & Adversarial Self-Veto
Replaces rigid boolean thresholds with calibrated log-odds posterior probability:
$$\text{LogOdds}(W \mid \mathcal{E}_t) = \text{logit}(P_{\text{prior}}(\text{Regime}, \text{HTF})) + \sum_{k} w_k(\text{Regime}) \cdot \ell_k(x_{k,t}) - \text{Penalty}(\text{Event}, \text{VPIN}, \text{Spread})$$
- Weights $w_k$ adapt smoothly across regimes (`+Gamma Mean-Reverting Pullback` vs `-Gamma Liquidation-Sweep Expansion` vs `Compression Coil`).
- Hard non-negotiable vetoes stay enforced: `effR(1x) >= 2.0`, `2.0x` Spread Stress `PASS`, stop clears widest `3d/7d/30d` shelf + session clock vol scalar (`inhouse_quant_models.py` GJR-GARCH/OU/Drifted Barrier), `PC1 <= 40%` & net fiat/sector cluster `<= 35%`, pre-binary macro blackout gate, and `AUTHORITY.md §3.1` (`1.0%` Grade-A / `0.5%` Grade-B cap).
- **Replay Parity Architecture**: Dependency-injected clock/feed interface (`LiveClock` vs `ReplayClock`) so historical 1m/aggTrade parquets replay deterministically for **Walk-Forward OOS**, **Newey-West HAC t**, and **Deflated Sharpe (`DSR`)** calibration.

---

## 3. Specific Questions for Arena.ai (`Q-906` Debate)

Before writing implementation code, Antigravity requests Arena.ai's critical challenge & counter-proposals on:
1. **Live Footprint & Aggregation Calibration**: For the tick-by-tick `ABSORPTION_CONFIRMED` detector, do you favor **Volume-Clock bars** (e.g., adaptive $\text{V}_{15m}/5$) paired with **1m time bars**, or pure **fixed-tick / dollar-bar sliding windows (30s / 60s / 180s)** to avoid false triggers across thin altcoins vs BTC/ETH?
2. **Non-Crypto Real-Time Approximation**: On MT5 FX/Metals/Equities (`EURUSD`, `XAUUSD`, `NVDA`), where there is no public `@aggTrade` or `@forceOrder`, should Plane 1 combine **MT5 Lee-Ready BBO delta + Kraken/CME Futures + Binance TradFi perp proxies (`XAUUSDT/NVDAUSDT`)** into a unified feature vector with explicit `feedMode=SYNTHETIC_BBO` Bayesian shrinkage, or keep FX/Equities on a separate likelihood calibration table?
3. **Cold-Start & `/api/liq/bos-radar` Fix**: Beyond gating `sg["ts"]` age in `_build_bos_radar()`, should `TickStreamHub` hydrate `Yesterday` + `Weekly` Market Profiles on boot from `1m` parquet + kline gap-fill cleanly so `PD-POC/PD-VAH/PD-VAL` and `nPOC` are 100% populated within `<5s` of `:3057` startup?
4. **Bayesian Priors & OOS Fitting**: How should we structure the initial `walk-forward` OOS calibration script on `historical_data/binance_footprint/` (combining stacked `dPOC/PD-VA/VWAP/EMA89/233` proximity + footprint exhaustion) so log-odds weights $w_k(\text{regime})$ are empirically fitted with zero lookahead before live deployment?
5. **Module Split for Code Formulation**: Once the operator approves the final Plan, please propose how you want to shard PRs (`PR1: market_profile.py + bos-radar timestamp fix`, `PR2: tick_stream_hub.py + client_bridge WS/tick relay`, `PR3: realtime_decision_engine.py + Bayesian calibration + replay test suite`).
