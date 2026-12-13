# Synthetic liquidation and Z2 terminal audit

11 December 2026 · Working tree at `83844a20f` plus local changes · Local terminal `:3057`

## 1. Severity-ranked findings

**Fix the point-in-time and source contracts before tuning signals.** On the BTC 30m sample, the production fallback had **24 Z>2 crossings** among **73 eligible side-bars** with insufficient same-source recent history. On **435** side-bars eligible under both baselines, forcing a pooled baseline produced **14 mixed-only** and **3 same-source-only** crossings. This is a sensitivity comparison at the Z gate. It does not estimate a false-positive rate against exchange events or count confirmed trades.

The running profile was `30M_DUAL_Z2_SQZ`, **4H EMA233**, **2.00 ATR Z2**, **1.75 ATR SQZ**, **2.5R** target. The implementation is in `liq_z2_tracker.py`. The requested `engine/z2_single_strategy.py` path is absent. The current code replaces a watch with the latest eligible spike even when its Z is lower, and funding is telemetry in this profile. The code and tests confirm those behaviors. Restore EMA89, 1.25 ATR, a higher-Z-only shift, or a funding gate only under a new strategy version and measure each change.

**Evidence labels.** V = VERIFIED in this session by source inspection, observed data, or reproduction as specified. U = UNVERIFIED-BY-AGENT for effect size, historical input availability, or deployment identity. Source review refers to the working tree. HTTP evidence refers to the running process.

| ID | Severity | Exact location | Failure mode and evidence |
|---|---|---|---|
| 01 | CRITICAL | [synth_liq_orderflow.py · build_causal_leverage_pool · 120](../liquidation_terminal/engine/synth_liq_orderflow.py#L120) | **V, reproduced.** The sub-dollar log grid uses the full slice's minimum low and maximum close. Appending one future price altered earlier synthetic long sweeps by up to **$9,961.93** in a fixture, starting at index 1. Even a later sub-dollar observation can change the earlier grid branch. Both historical model features and backfilled signals require a rebuild after this fix. |
| 02 | CRITICAL | [inhouse_liq_engine.py · build_liq_heatmap · 1815](../liquidation_terminal/server/inhouse_liq_engine.py#L1815), [LegendChartEngine.ts · historical wall rendering · 428](../liquidation_terminal/ui/src/charts/LegendChartEngine.ts#L428) | **V, code.** Whole-window OI median, positive-ΔOI quantile, volatility median and grid extrema influence earlier cells and births. Timestamp filtering in the renderer cannot reconstruct what the historical operator saw. Historical heatmap shelves, wall annotations and backtest features using these surfaces need an as-of build. Missing exact OI pairs default to zero change, and the first-column seed is fabricated by design. |
| 03 | CRITICAL | [live_trade_store.py · _rebalance_z2_clusters · 1285](../liquidation_terminal/engine/live_trade_store.py#L1285), [live_trade_store.py · sync_z2_trades · 1708](../liquidation_terminal/engine/live_trade_store.py#L1708) | **V, code.** Late signals can rerank `DRY_CLOSED` rows, zero their PnL, change historical risk and uncap trades. Raw liquidation USD ranks across products and suppresses SQZ when Z2 occupies the slots. Freeze admission and size at a decision watermark. Replays may produce a separately identified revision. |
| 04 | HIGH | [liq_z2_tracker.py · scan_candles_z2_state · 735](../liquidation_terminal/engine/liq_z2_tracker.py#L735), [liquidationSpikeSignal.ts · scanLiquidationSpikeSignals · 624](../liquidation_terminal/ui/src/utils/liquidationSpikeSignal.ts#L624) | **V, reproduced.** The scanner prefers same-source observations when it has at least 48 of the preceding 96 slots. Otherwise it pools eligible sources in its 288-slot history, including at the seams. Switches can raise or lower Z even with the same current value. In a deterministic fixture, $4,000 scored **4.575** with one baseline and **−2.271** when historical notionals alone were multiplied by eight. |
| 05 | HIGH | [orderflow_liq_db.py · build_asset_tf_table · 234](../liquidation_terminal/engine/orderflow_liq_db.py#L234), [inhouse_liq_engine.py · _lookup_orderflow_liq_overlay · 2016](../liquidation_terminal/server/inhouse_liq_engine.py#L2016) | **V, code and rows.** The warehouse replaces some Algo rows with the multi-venue lane in situ and preferentially takes Legend `oi_c` over Binance `oi_usd`. The server calls every warehouse Algo row `synth_mv` even when the Binance estimate remained in place. **U** for a material cross-venue denominator shift on sampled BTC. On 4,000 paired Legend m15 rows, median `oi_c/oi_usd` was **0.99994** and p10–p90 **0.99963–1.00020**. That is consistent with near-common coverage or convention on this slice. Add explicit provenance before inferring the size or direction elsewhere. |
| 06 | HIGH | [inhouse_liq_engine.py · load_hybrid_klines_and_oi · 1315](../liquidation_terminal/server/inhouse_liq_engine.py#L1315), [inhouse_liq_engine.py · _lookup_orderflow_liq_overlay · 2084](../liquidation_terminal/server/inhouse_liq_engine.py#L2084), [synth_liq_orderflow.py · predict_orderflow_liquidations · 815](../liquidation_terminal/engine/synth_liq_orderflow.py#L815) | **V, code.** Runtime `synth_of` receives aggregate bars/OI without the 1m, 5m or ladder arguments. Some hybrid archive bars use MT5 real/tick volume × close and CLV-implied taker share. `m30` can reuse an m15 model on 30m data. The same tag covers materially different input regimes. Require native quote USD and exact feature mask or a separately trained and tagged degraded lane. |
| 07 | HIGH | [synth_liq_orderflow.py · _fit_side_pipeline · 638](../liquidation_terminal/engine/synth_liq_orderflow.py#L638), [synth_liq_orderflow.py · train_universal_orderflow_bundle · 1097](../liquidation_terminal/engine/synth_liq_orderflow.py#L1097) | **V, code.** Equation, classifier, residual ensemble and target cap use both IS and validation. Calibration then predicts the same validation rows. Per-asset fractional cutoffs also permit another asset's train period to overlap a held-out asset's calendar OOS. Each asset's last quarter is sliced out of its own training rows. On the local input files the split points align for m15/h1/h4/d1, while BTC/ETH m5 starts OOS one 5m bar before SOL/XRP. The manifest does not record these cutoffs or feature vintages. Universal fit reads base OHLC/quote/OI from Legend bars, with Binance auxiliary features. Its Binance-only base feature parity must be verified per file. |
| 08 | HIGH | [synth_liq_orderflow.py · compute_orderflow_liq_features · 259](../liquidation_terminal/engine/synth_liq_orderflow.py#L259), [binance_synth_liq.py · load_pure_binance_series · 151](../liquidation_terminal/engine/binance_synth_liq.py#L151), [orderflow_liq_db.py · build_asset_tf_table · 215](../liquidation_terminal/engine/orderflow_liq_db.py#L215) | **V, code.** Close-keyed OI joins accept exact timestamps and unlimited ages without publication time. Live standalone passes interval-native OI into the feature path intended for 5m data, fetches only 1,500 minutes, and accepts partly covered buckets as fully observed. OI dollars fall when price falls even if contract counts are unchanged. **U** for actual upstream publication delays. Persist event and availability clocks and distinguish a true position flush from mark-to-market. |
| 09 | HIGH | [liq_z2_tracker.py · scan_candles_z2_state · 663](../liquidation_terminal/engine/liq_z2_tracker.py#L663), [binance_synth_liq.py · scan_binance_z2_signals · 298](../liquidation_terminal/engine/binance_synth_liq.py#L298), [liquidationSpikeSignal.ts · scanLiquidationSpikeSignals · 582](../liquidation_terminal/ui/src/utils/liquidationSpikeSignal.ts#L582) | **V, reproduced.** An otherwise closed tail is skipped until a successor arrives. Fixture advances `lastClosedAt` from 108000 to 109800 solely by appending a successor. Standalone advances cutoff to a nominal future close, including for forming bars, and sends non-30m bars into a 30m state machine. Even its status can look at a different tail bar from the one evaluated for signals. |
| 10 | HIGH | [liq_z2_tracker.py · reconcile_open_z2_trades · 453](../liquidation_terminal/engine/liq_z2_tracker.py#L453), [liq_z2_tracker.py · evaluate_bar_bracket_progression · 341](../liquidation_terminal/engine/liq_z2_tracker.py#L341) | **V, reproduced.** Catch-up discards venue/freshness metadata, caps the fetch at 30 days, and can advance a watermark across missing bars. For long entry 100, stop 99, next open 90 and high 95, it reports a fill at **99 and −1R**. That price was outside the entire bar. Also guard future opens explicitly. Same-bar stop-first is conservative for unordered OHLC, but the source of gap or intrabar sequencing must travel with the result. |
| 11 | HIGH | [tradeSpikeMonitor.ts · scheduleBackendZ2Sync · 98](../liquidation_terminal/ui/src/services/tradeSpikeMonitor.ts#L98), [inhouse_liq_server.py · LiqHandler.do_POST · 1711](../liquidation_terminal/server/inhouse_liq_server.py#L1711), [liq_z2_tracker.py · LiqZ2DryTracker.step_once · 1125](../liquidation_terminal/engine/liq_z2_tracker.py#L1125) | **V, code.** Browser and backend both produce dry ledger inputs. Browser cutoff, cache and persistence differ from the tracker. The tracker sends the full reconstructed window downstream and the store may insert a trade already resolved on first sight. Distinguish live paper observation from retrospective simulation. Use one lifecycle writer and persist decision-time identity, revision and fill evidence. |
| 12 | HIGH | [inhouse_liq_engine.py · _lookup_orderflow_liq_overlay · 1993](../liquidation_terminal/server/inhouse_liq_engine.py#L1993), [orderflow_liq_db.py · maintain_orderflow_liq_db · 381](../liquidation_terminal/engine/orderflow_liq_db.py#L381) | **V, code and isolated Windows reproduction.** Overlay cache ignores prices, OI values, model version, store generation and finality. Both Parquet writes target visible files directly. A temporary DuckDB writer in one process blocked a read-only open in another. Exceptions in the live overlay silently change source. **U** for live contention incidence under the current sync workload. |
| 13 | HIGH | [synth_liq_orderflow.py · _compute_intra_mdd_mru · 198](../liquidation_terminal/engine/synth_liq_orderflow.py#L198), [synth_liq_orderflow.py · compute_orderflow_liq_features · 283](../liquidation_terminal/engine/synth_liq_orderflow.py#L283) | **V, code.** Stable-sort by bucket preserves input order within the bucket, so shuffled 1m inputs corrupt sequential features. The current minute's high and low are included together in each directional extremum, assuming both possible sequences simultaneously. Exact taker-buy quote available in a bar can also be bypassed by base volume × close. Keep exact quote USD, require sorted deduplicated minute keys, and model intra-minute uncertainty. |
| 14 | HIGH | [z2_multiclass_research.py · generate_signals · 610](../liquidation_terminal/scripts/z2_multiclass_research.py#L610), [z2_multiclass_research.py · split_trades · 1210](../liquidation_terminal/scripts/z2_multiclass_research.py#L1210) | **V, code.** Research stops anchor to the spike extremum while production anchors to trigger close. The research split assigns by entry alone and can import a post-boundary outcome into IS/VAL. A test named parity can pass on signal identity while stop, time, net R and portfolio admission differ. The existing DSR helper models the null dispersion as approximately `1/sqrt(T-1)`, which requires an assumption about comparable independent trials. |
| 15 | HIGH | [binance_synth_liq.py · _binance_get · 46](../liquidation_terminal/engine/binance_synth_liq.py#L46), [inhouse_liq_engine.py · _http_get_json · 284](../liquidation_terminal/server/inhouse_liq_engine.py#L284), [liq_z2_tracker.py · _safe_scan_z2_state · 1161](../liquidation_terminal/engine/liq_z2_tracker.py#L1161) | **V, code.** The standalone fetcher bypasses the terminal's cooldown. An OI/LSR request failure can abort the series, while a 1m failure silently changes the feature set. The tracker converts all scan errors to empty states and retries laggards only if the returned watch set is populated. Failed or delayed unseen signals can be mistaken for a valid empty scan. |
| 16 | MEDIUM | [orderflow_liq_db.py · _causal_log_zscore · 57](../liquidation_terminal/engine/orderflow_liq_db.py#L57), [binance_synth_liq.py · load_pure_binance_series · 254](../liquidation_terminal/engine/binance_synth_liq.py#L254), [LegendChartEngine.ts · hover Z · 2624](../liquidation_terminal/ui/src/charts/LegendChartEngine.ts#L2624) | **V, reproduced.** Warehouse Z48/96 uses current-inclusive log USD and sample SD. Strategy Z uses past-only positive-median scaling and population SD. Standalone precomputes Z without the scanner's recent coverage and notional gates, then the scanner recomputes. Hover has a fourth family of modes and neither endpoint returns authoritative strategy Z. A fixture gave **2.154** versus **3.741** under the warehouse and strategy definitions at matched $W=48$. |
| 17 | MEDIUM | [synth_liq_orderflow.py · reconcile_multiresolution_predictions · 850](../liquidation_terminal/engine/synth_liq_orderflow.py#L850), [inhouse_liq_engine.py · _lookup_orderflow_liq_overlay · 2039](../liquidation_terminal/server/inhouse_liq_engine.py#L2039) | **V, reproduced.** No call sites beyond the helper definition were found in the inspected project. Its count tests long values only, skips short NULLs in SUM and accepts duplicate or off-grid children. Two duplicate fine opens with long 100/100 and short 100/NaN moved a coarse 400/400 to **310/265**. Runtime SQL's separate 30m fold requires two rows, but still lacks exact child-open, per-child source and finality checks. |
| 18 | MEDIUM | [synth_liq_orderflow.py · predict_side_from_bundle · 706](../liquidation_terminal/engine/synth_liq_orderflow.py#L706), [synth_liq_orderflow.py · load_orderflow_bundle_for_symbol · 778](../liquidation_terminal/engine/synth_liq_orderflow.py#L778), [synth_liq_wt.py · predict_tf_direct_liquidations · 269](../liquidation_terminal/engine/synth_liq_wt.py#L269) | **V, code.** Gate is `min(1,p/0.35)`, so its output is a heuristic scale. Residuals target uncalibrated equation errors, then are added to gamma-calibrated scores. Missing asset artifacts can flow to universal/ETH/default paths without response identity. TF-direct OI and volume fallbacks need their own validation and feature flags. Dust thresholds and sample-weighting must be versioned. |
| 19 | MEDIUM | [inhouse_liq_server.py · LiqHandler.do_GET · 853](../liquidation_terminal/server/inhouse_liq_server.py#L853), [cache.py · TTLCache.get_or_build · 46](../liquidation_terminal/server/cache.py#L46), [inhouse_liq_server.py · LiqHandler.do_GET · 1390](../liquidation_terminal/server/inhouse_liq_server.py#L1390) | **V, code and timing.** Spike key rotates at the wall-clock bucket, then stays up to 180s even if first built from an unfinalized predecessor. Chart TTL differs by caller. Quant preloads chart and builds the live-engine payload before consulting its own cache. Chart, spike, sweep and quant can be generated from different revisions without a shared snapshot ID. |
| 20 | MEDIUM | [inhouse_sweep_hazard.py · compute_causal_sweep_timing · 484](../liquidation_terminal/server/inhouse_sweep_hazard.py#L484), [inhouse_liq_server.py · LiqHandler.do_GET · 1251](../liquidation_terminal/server/inhouse_liq_server.py#L1251), [inhouse_quant_models.py · build_quant_telemetry · 515](../liquidation_terminal/server/inhouse_quant_models.py#L515) | **V, code.** Sweep can score the chart tail or silently use an alternate route when chart retrieval fails. Quant can process a preloaded tail and marks stale late in response assembly. Independent horizon scores are forced monotonic by cumulative max. **U** for probability calibration and production asset transfer. Expose snapshot and fallback age and evaluate reliability, time-to-hit and competing-risk coverage separately. |
| 21 | MEDIUM | [liq_z2_tracker.py · scan_candles_z2_state · 719](../liquidation_terminal/engine/liq_z2_tracker.py#L719), [live_trade_store.py · _calc_z2_notional_cost · 1441](../liquidation_terminal/engine/live_trade_store.py#L1441), [BottomAnalyticsDrawer.tsx · trade row PnL · 1680](../liquidation_terminal/ui/src/components/BottomAnalyticsDrawer.tsx#L1680) | **V, code.** Feed ATR includes the current candle, which widens the bracket and also makes the range filter easier to pass. Close fills assume an attainable post-trigger price. Sudo TP latches MFE at 1.25R and a later SL still realizes −1R. The UI mixes gross row PnL with a net-after-estimated-cost aggregate. Show gross, net, cost components, simulated fill assumptions and mark age distinctly. |
| 22 | MEDIUM | [orderflow_liq_db.py · _load_k1_all · 74](../liquidation_terminal/engine/orderflow_liq_db.py#L74), [orderflow_liq_db.py · _load_tape_agg · 92](../liquidation_terminal/engine/orderflow_liq_db.py#L92), [orderflow_liq_db.py · build_asset_tf_table · 132](../liquidation_terminal/engine/orderflow_liq_db.py#L132) | **V, code.** `ANY_VALUE` plus min/max can manufacture a bar from mutually inconsistent raw and live revisions. Tape has no explicit event-ID dedup, coverage check or seconds/milliseconds validation. With an owned connection the function closes it after initial inputs, before optional downstream queries. Missing archive alone short-circuits eligible live-only histories. |
| 23 | MEDIUM | [synth_liq_orderflow.py · compute_orderflow_liq_features · 386](../liquidation_terminal/engine/synth_liq_orderflow.py#L386), [synth_liq_orderflow.py · train_universal_orderflow_bundle · 1105](../liquidation_terminal/engine/synth_liq_orderflow.py#L1105) | **V, code.** Neither inspected trainer supplies the optional footprint dataframe, so those concentration columns default to zero during those fits. The standalone offline path can fill them while warehouse/runtime do not wire the raw ladder into inference. Prior funding is read from `fr` by the feature builder although the Legend/warehouse inputs expose `fr_o`; changing that at inference changes the feature distribution. Global account L/S ratio is centered at 2.0 despite 1.0 representing account balance. Make each column available and consistent or omit it from the model, and test a centered log ratio. |
| 24 | LOW | [liq_z2_tracker.py · _ema_trend_series_89 · 288](../liquidation_terminal/engine/liq_z2_tracker.py#L288), [LegendChartEngine.ts · bracket projection · 1643](../liquidation_terminal/ui/src/charts/LegendChartEngine.ts#L1643), [TradeSignalsPanel.tsx · Wait/Confirmed controls · 904](../liquidation_terminal/ui/src/components/TradeSignalsPanel.tsx#L904) | **V, code.** An EMA89 helper name currently evaluates EMA233. A chart projection label uses the default Z2 stop multiplier for SQZ while other rendering paths use the signal's multiplier. SQZ rows overload `zScore` with volume Z or ATR percentile. Read typed, strategy-versioned metadata for chart, tooltip and tabs. |

### A. Source seams and provenance

BTC HTTP source runs, in order, were `legend` **176**, `synth_mv` **239**, `synth_of` **257**. XAU's run counts were **176 / 256 / 240**. For BTC the replay used the exact Python scoring helper, preceding 288 wall-clock slots, 48 qualifying bars and at least 10 positive side values in the preceding 96 slots, plus current liquidation USD ≥ 0.0025 × prior median qvol. Held-out crossing counts were computed per side before trend, volume-Z, range, watch and confirm rules. One near-simultaneous chart/feed comparison matched the selected timestamp, source, side values and qvol for **671 of 672** BTC rows. The batch spanned different computation times and the differing row was within a payload whose last candle was still forming. These figures establish sensitivity and source churn. Ground-truth precision requires observing whichever venue set defines the target.

Define the source key as instrument + contract + TF + venue set + model/version + feature tier + quote/OI conventions. Use a continuously computed, native-Binance **strategy** series for Binance contracts and parallel display series for observed Legend, multi-venue estimate, equation, TF-direct, and heatmap sweeps. Fallback without matched history should publish a degraded state and a null strategy Z. Where parallel source streams overlap, measure a strictly lagged bridge as a research variant. Dedupe venue events, attribute source completeness and avoid counting the same trade tape and Legend again. The public Binance USD-M liquidation stream publishes at most one liquidation snapshot per symbol per second. Treat that tape as censored during bursts and distinguish no observed message from complete zero coverage. [Binance USD-M connector](https://github.com/binance/binance-connector-python/blob/master/clients/derivatives_trading_usds_futures/src/binance_sdk_derivatives_trading_usds_futures/websocket_streams/websocket_streams.py)

**Answer to the Council's quote-volume question.** Choose native Binance Futures quote turnover for a Binance-model signal. The local path check found BTC/ETH/SOL/XRP/XAU raw 1m and metrics files; qualify them at the exact decision timestamps and aggregate actual minutes. Where the archive is MT5 or a synthetic footprint, keep a separate venue-native feature/model research lane and withhold Binance-model classification until its native inputs exist. This supersedes the old path-availability assumption for these five symbols on this host.

### B. Event time, forming bars and restart

| Stage | Existing behavior | Proposed boundary |
|---|---|---|
| 1m OHLC and ladder | Some readers create OHLC from revisions, keep an unfinished minute or use base volume × close and infer taker share. The minute order is not enforced by the drawdown helper. | Use half-open intervals `[open, close)`, a canonical row per venue/instrument/open and source-native quote and taker quote. Preserve exchange closing millisecond and normalized exclusive boundary. Finalize using a venue final bit or a subsequent closed REST read with an availability timestamp, ordered event IDs and expected child-minute coverage. |
| 5m OI, LSR, funding | Joins by event clock or a synthetic bucket. Standalone uses same-TF OI for its 5m function. Historic close-reported timestamps and live open-aligned mapping are conflated. LSR tolerates lag in one feature and can be unbounded in joins. Funding on a boundary may post later. | Persist observed timestamp, venue series period, available timestamp, provenance and age. Join by availability plus event semantics. If a 5m OI snapshot is a close sample at $t$, pair its change with the return over $(t-5m,t]$. A computed 30m snapshot receives data available at its explicitly logged decision time. |
| 15m / 30m / 1h / 4h | Warehouse buckets get nominal `close_ts` from time arithmetic even with missing children. 30m route folds m15 when it finds two database rows. OI interpolation/forward fill obscures gaps. | Use an explicit session calendar, exact unique child times, completeness and closed-child watermark. Store native and reconciled series separately. Gap and stale status should be distinct. |
| 4H EMA mapping | The code maps the latest nominally closed HTF candle backward with `closeAt <= confirm_at`, and expires context after two HTF periods. That ordering is causal when the rows are closed, chronological and observable. The apparent EMA89 label is stale. | Require both `htf.close_ts_ms <= trigger.close_ts_ms` and `htf.available_at_ms <= decision_ts_ms`. Where simultaneous closes arrive out of order, wait under a bounded watermark or record the older eligible EMA. Carry session-aware staleness, contract and initialized EMA state. |
| Signal cutoff | Row position and API build time act as proxies for closure. Waiting watches can be dropped after a gap, and the chart can render a provisional row with the same label as finalized history. | Confirm only from finalized rows. Provisional estimates stay display-only. In a time-of-bar research lane normalize elapsed-fraction against historical observations truncated at the same minute. Persist the original decision and later revisions individually. |
| Boot catch-up | Reconciles stored paper trades from latest hybrid bars, without an exact entry tape or continuity proof. It can resolve a still-forming row, and a browser scanner may post another version. | Page contiguously from the saved fill/replay watermark, validate feed and timestamps, and emit a `gap_unresolved` state when data is incomplete. Consume ordered bid/ask or 1m proxies from after fill. Record exit, cursor and audit event atomically. |

The forming estimate can understate a late liquidation burst, or overstate it via stale OI, partial trade coverage, directional reconsideration, or a model trained on completed bars. There is no reliable sign for that error. Measure signed error and threshold flips by elapsed minute against the immutable first finalized result. Binance gives separate opening/closing timestamps and publishes quote and taker-buy quote fields. [Binance USD-M market data](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#kline-candlestick-data)

### C. Universal model coverage and training

The supplied model audit has m5/m15/h1/h4/d1 entries for BTC, ETH, SOL and XRP, with no native m30 evaluation. Its **reported** m15 file has **1,000 OOS rows per asset** and Algo p95 recall **0.64–0.84** across the eight side cells, alongside predicted/actual sum ratios **0.8884–2.2861**. This is an artifact reading, not an independently rerun model fit. The strongest overprediction in that slice is ETH short. A target based on reported multi-venue liquidations can be modeled from Binance inputs, with agreement limited by venue coverage and instrument mapping. The evidence does not establish unseen assets or true Binance liquidation-dollar accuracy.

Local canonical 1m / metrics / ladder checks all returned present for BTC, ETH, SOL, XRP, XAU, XAG and CL. They all returned absent at the expected paths for 1000PEPE, WIF, SEI, TSLA and NVDA. This establishes path coverage only. For XAU, XAG and CL, assess listed-venue session, reference cash-session state, contract multiplier, basis, quote currency, roll/event windows and low-liquidity intervals. For 1000PEPE check the contract multiplier and fractional prices. For WIF and SEI include listing and thin-book regimes. For TSLA and NVDA collect separate underlying-session and perp-session flags before making extrapolation claims. Spot/CFD products without a relevant leveraged-perp target should return an unavailable liquidation field. Training on a qvol-only proxy creates a separate estimand and requires an explicit label.

### D. Localhost latency and cache behavior

Read-only HTTP probes used localhost, BTC 30m 14d for chart, and one BTC symbol for radar. First observations can include warm downstream caches. The small burst measures elapsed client latency including payload transfer. It cannot estimate steady-state p95 or the incremental effect of the running sync.

| Route | HTTP and response size | First elapsed | Immediate repeats |
|---|---|---:|---:|
| `/api/liq/chart` BTC | 200 · 470,997 B | 1,755.3 ms | 30.5 / 21.3 / 23.4 ms |
| `/api/liq/spike-feed` BTC | 200 · 274,192 B | 1,748.2 ms | 25.6 / 37.2 / 16.9 ms |
| `/api/liq/spike-feed` XAU | 200 · 263,789 B | 1,253.3 ms | 10.3 ms |
| `/api/liq/live-engine` | 200 · 1,341,410 B | 114.3 ms | 39.7 ms |
| `/api/liq/sweep-timing` | 200 · 4,786 B | 2,843.5 ms | — |
| `/api/liq/sweep-radar` | 200 · 3,305 B | 2,387.8 ms | — |
| `/api/liq/quant` | 200 · 1,935 B | 1,411.4 ms | — |

On 10,000 synthetic deterministic values and full $W=288$ windows, calling the scalar score helper for each row took **1.007 s**. NumPy batches of sliding views with per-row positive median, `log1p` and population SD took **0.125 s** with max absolute error **1.78e−15**. This benchmark excludes source and gate filtering and HTTP overhead. A regular SQL rolling mean over precomputed log USD cannot replace the per-current-window rescaling. Start with an incremental finalized-bar calculation and vectorize backfills by bounded chunks. For a SQL reference, build a prior-only lateral/self-join and aggregate using `median(value) FILTER (WHERE value>0)` and `stddev_pop` after applying each target bar's scale. SQL should serve as a dual-run parity check until measured.

For publish contention use immutable, validated versioned Parquet shards plus a manifest or a single service that owns the DuckDB writer. A request pins one generation. On Windows, close file handles before retiring old generations, put temp/final paths on the same volume and retry a failed manifest replacement while the last manifest remains readable. For atomic single-file replacements use `os.replace` after fsync and validation. Avoid holding an in-process global lock over outbound requests or model inference. Measure download, disk fetch, materialization, feature build, encode and response time independently and add a response `Server-Timing` header. Test reader/writer overlap against copied data. [DuckDB concurrency](https://duckdb.org/docs/1.4/connect/concurrency)

### E. Strategy and frontend behavior

The current Z2 watch gates are prior-side liquidation Z, minimum notional, trend, spike range and quote-volume Z. A subsequent closed bar confirms a directional break within the configured watch horizon. SQZ uses prior ATR percentile and breakout/volume rules. A high-range confirmation bar can inflate current ATR, enlarge the stop, and increase the allowable absolute trend-distance measure. A large spike already faces an ATR-normalized range veto, which measures a moving denominator partly influenced by that spike. A trigger-close theoretical entry should be its own benchmark. For the deployable test use first executable bid/ask after `decision_ts + processing/transport latency`, retain fill shortfall, invalid brackets and no-fill outcomes, and require level/price validity after tick rounding.

Use one footprint hypothesis per ablation before combinations. With direction $s=+1$ long or $-1$ short, test signed aggressor imbalance `s × (buy_usd − sell_usd)/(buy_usd + sell_usd)` and its prior-only percentile, same-side absorption with verified ladder coverage, and a predeclared exhaustion/auction confirmation. Read the completed footprint print only after its availability clock. The trap detector's snapback can mature up to three bars later. Carry `eventTs` and `confirmedAt` separately so it cannot act at the original trap candle. An absent ladder is unknown. `zeroTop` / `zeroBot` proxies and true cell-level finished/unfinished auctions need distinct methods in the hover and tooltips. Delta divergence should avoid centered pivots unless each pivot is emitted at its confirmation time. Funding and OI extremes should use source-local, lagged ranks with explicit missingness. Compare informed/absorbed versus continuation regimes under a single registered test family. [Footprint signal definitions](../liquidation_terminal/server/inhouse_fp_signals.py#L9)

Render a strategy-Z badge only when `decisionZ` is ready and foreground exploratory hover modes separately. Wait should display `armed`, `waiting_for_data`, or a reason for expiry. Confirmed should read persisted actual decision, not recompute size or bracket from a moving chart. Add badges for partial footprint, source changes, source quality and stale marks. Show Sudo TP as an excursion milestone alongside the actual SL/TP execution reason. In the trade drawer provide gross PnL, accrued funding/swap, fees, modeled slippage, net PnL and realized R based on originally admitted risk. Keep open marks time-stamped. The frontend review used TypeScript source and Node tests. It did not drive the running browser because that client can POST dry ledger updates.

### F. Failure modes and telemetry

The server already backs off in its own HTTP helper and distinguishes 418/429, but that state does not cover the standalone client. Consolidate request weights, endpoint-specific rolling quotas, error/timeout shape, `Retry-After` parsing when supplied, bounded cool-down and status propagation. Classify delisted, pre-listing, geo-blocked, timeout, transport failure, stale OI, partial footprint, venue substitution, missing model and lock/read errors independently. Circuit tests must inject 429 then 418 without hitting Binance. Under a valid cached-final data contract, show the age of the last publication and stall the next signal. Binance documents 429 throttling and 418 bans, and its OI statistics endpoint provides recent history only. [Binance API general information](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/general-info) · [Binance market-data reference](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data)

Collect `requiredThroughTs`, `finalThroughTs`, lag by input, expected/available minutes, source/model/feature tier, missing/zero counts, seam state, observed age, refresh outcome, circuit state and fallback reasons. Track score availability, Z crossings and confirm transitions per venue/strategy version, revisions after finalization, retries without prior watches, SQLite busy/watermark failures and Sudo TP rates both with and without eventual TP. Prefer tags bounded by the catalog and versions, plus structured row-level diagnostics for rare errors.

## 2. Column and schema diff

The live DuckDB object is a **100-column VIEW** over Parquet with `union_by_name=true`. The read-only audit covered **2,923,367 rows and 33 symbols**, across m5/m15/h1/h4/d1. Duplicate `(symbol, tf, ts)` count and interval-arithmetic `close_ts` mismatch count were both zero. There is no m30 materialization. A clean nominal close is compatible with an incomplete bar. All current columns are nullable in the view. The column profile at the end of this report measures each column in the local snapshot.

| Existing column(s) | Contract and proposed change |
|---|---|
| `symbol,tf,ts,close_ts` | Keep compatibility keys. Add `instrument_id, price_venue, contract_id, ts_open_ms, ts_close_ms, observed_at_ms, available_at_ms, revision_id, is_closed, expected_child_count, observed_child_count, quality_flags`. Enforce unique base-bar key in writer and allow explicit version rows in history. |
| `o,h,l,c,vol,tbv,qvol,tbv_qvol,trades_cnt` | Native positive OHLC, high/low consistency, volumes ≥0, taker ≤ total. Quote fields carry USD conversion provenance or quote units until converted. Separate estimated MT5 turnover. Migrate integral `trades_cnt` to nullable BIGINT. Warehouse aggregate should sum minute quote fields from native data. |
| `fp_bUsd,fp_sUsd,fp_maxRowB,fp_maxRowS,fp_b_imb_usd,fp_s_imb_usd,fp_imb_ratio` | Keep nonnegative ladder USD values and define row depth, time/price resolution and exact completeness denominator. `fp_imb_ratio=(B_{imb}-S_{imb})/(B_{imb}+S_{imb})`; distinguish missing and zero denominator. In the snapshot, **1,158,563** m15 rows have no `fp_bUsd` yet report neutral `fp_imb_ratio=0`. |
| `oi_coin,oi_usd,oi_o,oi_h,oi_l,oi_c,oi_chg_1b,oi_chg_3b` | Keep native quantities with multiplier and unit. Materialize `oi_bn_qty,oi_bn_usd_open/close,oi_cg_usd_open/close,oi_venue_set,oi_event_ts_ms,oi_available_at_ms,oi_age_ms`. Derive changes from same series, null on denominator 0, stale or seam. Explicitly label mark-to-market change versus contract change. |
| `top_ls,global_ls,taker_ls,pre_top_ls,pre_global_ls,fr_o` | LSR should specify population/cadence, positive ratio and publication age. Store neutral ratio separately from missing. Split funding source, settled/indicative type, observed/settlement/availability timestamp and numeric rate; no zero fill on lookup failure. |
| `real_long_liq_usd,real_short_liq_usd,tape_long_liq_usd,tape_short_liq_usd` | Expose provider-observed estimates and tape independently. Keep NULL for unknown coverage, 0 only with confirmed coverage. Preserve venue set and timestamp, label quality, tape dedup and period completeness. |
| `bybit_h,bybit_l,bybit_qvol,okx_h,okx_l,okx_qvol,bybit_oi_{o,h,l,c},okx_oi_{o,h,l,c},gate_oi_{o,h,l,c}` | Keep venue-specific observations plus their instrument mapping and timestamps. Validate base/contracts vs USD and reference price for conversion. A missing venue is unknown. Track the actual venue set behind each derived multi-venue output. |
| `synth_eq_l,synth_eq_s,synth_algo_l,synth_algo_s` | Persist separate Eq, pure OF, MV and TF-direct estimates. Keep legacy `synth_algo_{l,s}` as a compatibility projection during migration. Add `bundle_id, trained_through_ms, feature_mask, input_snapshot_id, prediction_kind, model_tf, s_ref_usd` to each estimate series. |
| `intra_mdd,intra_mru,sim_l_swept,sim_s_swept` | Store MDD/MRU as fractions with method, minute count and lower/upper bounds if there is unresolved intra-minute order. Pool sweeps are nonnegative USD proxies. Version the grid, mark-price, side assumptions and nominal leverage tiers. |
| `legacy_l,legacy_s,legacy_l_rk,legacy_s_rk,wt1,wt2,wt_hist,atr14,e233` | Keep TF-direct and WaveTrend diagnostics at their native TF. Specify rank lookback/tie method, model input tier, indicator initialization, ATR method and warm-up. Daily ATR follows a different branch. No-rank/warm-up maps to NULL. |
| `ema21,ema55,ema89,rsi2,clv,wick_lo_pct,wick_hi_pct,taker_delta_usd,taker_delta_pct,vwz48` | Carry TF/indicator recipe. `clv` and wicks need a flat-range convention. Derive exact `2 × taker_buy_quote − quote` and distinguish missing/zero turnover. `vwz48` currently divides a weighted-price deviation by an unweighted price SD. Document that definition or add separately versioned weighted variance. |
| `algo_l_rk,algo_s_rk,real_l_rk,real_s_rk,algo_l_z48,algo_s_z48,algo_l_z96,algo_s_z96,algo_l_oi_z,algo_s_oi_z,real_l_z96,real_s_z96,liq_skew` | Keep named legacy diagnostics for existing callers. Current percentile window is TF-dependent and current-inclusive. Isolate estimates by source and rename diagnostics to expose window/method. `liq_skew` is long-minus-short divided by total with a USD floor. Score normalization cannot treat imputed OI as observed. |
| `htf_h4_close,htf_h4_ema233,htf_h4_ema89,htf_h4_dir` | Preserve numeric data, add ref open/close, HTF provider and HTF availability. Map against decision time and allow null direction until initialized/fresh. Validate that selected HTF rows are finalized. |

Materialize finalized **Algo Z288** per side in a shared signal table and return it to chart, backend and research scanner. Also materialize Eq Z288 if comparing structural versus residual scores, under its own `prediction_kind` and identical method semantics. Preserve scalar output and eligibility separately so a legitimate Z of zero remains valid. The schema pattern below keeps the current view as a migration surface while allowing several predictions for one candle.

```sql
CREATE TABLE liquidation_score_v2 (
    instrument_id VARCHAR NOT NULL,
    tf_sec INTEGER NOT NULL,
    ts_open_ms BIGINT NOT NULL,
    ts_close_ms BIGINT NOT NULL,
    available_at_ms BIGINT NOT NULL,
    is_closed BOOLEAN NOT NULL,
    source_key VARCHAR NOT NULL,
    prediction_kind VARCHAR NOT NULL,
    input_snapshot_id VARCHAR NOT NULL,
    score_version VARCHAR NOT NULL,
    long_usd DOUBLE,
    short_usd DOUBLE,
    long_z DOUBLE,
    short_z DOUBLE,
    n_recent_long SMALLINT NOT NULL,
    n_recent_short SMALLINT NOT NULL,
    n_positive_long SMALLINT NOT NULL,
    n_positive_short SMALLINT NOT NULL,
    quality_flags UBIGINT NOT NULL,
    PRIMARY KEY (instrument_id, tf_sec, ts_open_ms, source_key,
                 prediction_kind, score_version, input_snapshot_id),
    CHECK (tf_sec > 0 AND ts_close_ms = ts_open_ms + tf_sec::BIGINT * 1000),
    CHECK (long_usd IS NULL OR (isfinite(long_usd) AND long_usd >= 0)),
    CHECK (short_usd IS NULL OR (isfinite(short_usd) AND short_usd >= 0)),
    CHECK (long_z IS NULL OR (is_closed AND isfinite(long_z))),
    CHECK (short_z IS NULL OR (is_closed AND isfinite(short_z)))
);
```

Additive JSON change for both `/api/liq/spike-feed` and `/api/liq/chart`. Preserve compatibility fields during dual-read validation. Null means unavailable, including failed inputs. Reject NaN and Infinity on serialization after normalizing them to null with a reason. An illustrative record, using symbolic field values, is:

```json
{
  "schemaVersion": 2,
  "marketSnapshotId": "<immutable-generation>",
  "asOfMs": "<UTC epoch ms>",
  "closedThroughMs": "<UTC epoch ms or null>",
  "freshness": {"state": "degraded", "reasons": ["oi_late"]},
  "candles": [{
    "time": "<legacy epoch seconds>",
    "openTsMs": "<UTC epoch ms>",
    "closeTsMs": "<UTC epoch ms>",
    "availableAtMs": null,
    "isClosed": false,
    "quality": {"priceVenue": "binance_usdm", "minuteCount": null, "oiAgeMs": null},
    "liquidation": {"displaySource": "synth_of", "strategySourceKey": null,
                    "bundleId": null, "eqLongUsd": null, "eqShortUsd": null},
    "strategyZ": {"version": "posmed288_v2", "long": null, "short": null,
                  "state": "forming", "baselineCountLong": 0, "baselineCountShort": 0}
  }]
}
```

Send existing camelCase display estimates, source and bar seconds until clients migrate. The chart may additionally expose `displayZ`, `displayZMethod` and a toggle for Eq/MV/TF-direct. Spike feed should publish signal/watermark and the optionally paged candle context. Live-engine, sweep and quant should echo the snapshot and decision clock they consumed.

## 3. Mathematical and statistical upgrades

### Source-causal score

For side $d$, define $H_t$ as available, finalized, compatible side values `L_j ≥ 0` in `[t−288Δ,t)`. Zero is a valid observation if coverage is established. Define $m_t = max(USD 1, median(L_j : L_j>0))$, $y_{j,t}=log(1+L_j/m_t)$, and:

```text
mu_t = sum(y_jt) / n_t
sd_t = sqrt(sum((y_jt - mu_t)^2) / n_t)
z_t = (log1p(L_t / m_t) - mu_t) / max(sd_t, 0.15)
eligible = recent_n >= 48 and recent_positive_n >= 10
           and L_t >= 0.0025 * median(prior_same_source_quote_usd)
trigger_candidate = eligible and z_t > 2
```

Use the existing 96-slot recent gate and positive-observation convention in phase one, with missing distinct from zero. Store counts, threshold and reason so clients can reproduce decisions. Confirm $0.15$ against the code constant for the score version being migrated. Compare any alternate score with prior-only quantile $p_t=(1+Σ_{j∈H_t}1[L_j≥L_t])/(n_t+1)$ as an empirical upper-tail statistic. Sparse/unavailable sources require explicit support telemetry.

For an overlap bridge, use lagged paired positive logs $x=\log(1+L/s_*)$ at fixed symbol/side/TF reference scale $s_*$. With $b=median(x_{ref}-x_{src})$, map to `s_* × expm1(max(0, x_src + b))`. Preserve true zeros separately and monitor zero-mass change, sample size, ratio drift and out-of-support. Use robust slope/intercept only if pre-registered paired validation shows a benefit. Never fit a bridge by comparing consecutive non-overlap windows that also change market regime.

### Structural model, OI and resolution

Current Eq uses $u_i=\log(1+L_i/s_i)$, $e_i=b_0+x_i^ᵀw-u_i$, and minimizes:

```text
sum_i weight_i * delta^2 * (sqrt(1+(e_i/delta)^2)-1) + lambda*||w||^2
delta = 1.5, lambda = 15, -8 <= b0 <= 8, 0 <= w_k <= 2.5
eq_usd = scale_eq * s * expm1(clip(gamma*(b0+x'w), 0, cap))
algo_usd = scale_algo * s * expm1(clip(gamma*(b0+x'w)+residual,0,cap))
           * min(1,p_activity/0.35)
```

The equation is closed form at inference, with numerical constrained fitting. Check optimizer convergence, reject incomplete/invalid labels and align fitted residuals with the equation actually used in inference. Fit the base strictly on IS, calibrate Eq and residual using blocked cross-fitted outputs or a fully disjoint calibration split, and write caps and library versions into the artifact. The current ensemble can use LightGBM and CatBoost plus HistGradientBoosting. Build a true hurdle competitor $E[L|x]=p(A|x)E[L|A,x]$ plus the modeled below-threshold contribution when the activity label uses a dust cutoff. Evaluate Brier/PR and conditional tail calibration separately. Re-transform using calibrated conditional residuals or fit a nonnegative USD loss directly. Quantify prediction intervals and avoid treating point estimates as realized forced-order dollars.

Use $Q_t$ in normalized contract/base units, mark $P_t$ and multiplier $M$. For a linear contract, $OI^{USD}_t=M Q_t P_t$. Isolate position decline $D_t=M P_{t-1}\max(0,Q_{t-1}-Q_t)$. Allocate it with same-interval signed returns and half/explicit unknown when both direction and wick evidence are unavailable. It remains a proxy because voluntary closures also reduce OI. Add a stale age cutoff to forward fill. Build the pool on a predeclared price/log-tick grid defined from contract metadata, optionally use sparse integer indices `floor(log(P)/log(1+relative_step))` or native tick levels. Test prefix invariance. Seed previous OI growth by side and estimate mark-price liquidation distances net maintenance margin, fee, tier and cross-margin uncertainty. Fixed leverage weights are assumptions. Repeated penetration of the same bin should be attributed once or governed by an explicitly versioned residual liquidity model.

For prior completed minutes $j$, $MDD_{lower}=\max_j(1-l_j/\max(\max_{k<j}h_k,o_j))_+$. $MDD_{upper}$ adds $h_j$ to the max. Run-up bounds analogously use a prior running minimum plus the current open or the current low. With trade or mark ticks derive exact event order. Use direct source quote and taker-quote sums where available. Make coverage flags and `feature_mask` explicit and train the resulting feature regime.

Pre-register scales compared on the same labels and feature availability:

```text
s0 = max(100 USD, 1e-5 * OI_usd_prior)
s1 = max(100 USD, k_sigma * OI_usd_prior * sigma_prior_TF)
s2 = max(100 USD, k_adv * median(prior same-session bar taker quote USD))
s3 = max(100 USD, k_depth * median(prior same-side executable depth USD at fixed bps))
```

All calibration constants are fit in IS and frozen by fold. A prior session-specific estimate of $sigma$ uses log-return variation at the target horizon and can include a separate opening-gap flag. Zero OI with no trusted prior is unavailable. Permit a thin-liquidity or TradFi lane only if there is a supported target, matched venue and a trained missing-OI feature regime. A hybrid can use $log(s)=a+b\,log(OI)+c\,log(sigma)+d\,log(ADV)$ with constrained/shrunk coefficients and explicit interactions. Test against the plain scale and measure conditional biases at the floor, asset open/close, and changes in contract specification.

Use exact bottom-up summation of complete, compatible fine bars as the conservation baseline and keep native 30m predictions as the comparison. If coherent multi-resolution forecasts add value, fit covariance $W$ on calibration residuals and solve `min_(b>=0) (S b - f)' W^-1 (S b - f)` separately by side, where `S` maps disjoint child bars to coarser sums. Never reconcile observed provider aggregates unless their definition and coverage match. Use no child estimate before its availability, and leave the parent degraded on partial children.

### Strategy execution and validation

Freeze baseline profile and data version. Use lagged Wilder ATR $A_{t-1}$ as one preregistered comparator for the range filter and stop, report filter sensitivity alongside range/current-ATR. Evaluate structural stop beyond adverse shelf, a lower/upper-stop geometry band and a declared no-trade region. With sign $d=+1$ long and $-1$ short, entry $E$, adverse outer shelf $L$, clearance $b$ and structural distance $D_{struct}>0$:

```text
D = max(D_struct, k*A_prev, d*(E-L)+b)
SL = E - d*D
TP = E + d*2.5*D
net_R = [d*(exit_fill-entry_fill)*qty*M - fees - funding_or_swap] / planned_cash_risk
```

Apply shelf term only with relevant adverse-side evidence; the desk requires clearing its widest material 3d/7d/30d shelf with roughly one ATR of clearance. Consider skipping geometries with excessive risk distance or spread. The stop and target are executable-price simulations. Benchmark **10 bps round trip plus incremental slippage**, include commissions and spread without double counting, actual funding events/swap for held intervals, and adverse gap fills. Stress all-in costs at **1.5× and 2×**. One simple price-impact hypothesis uses `impact_fraction = η × σ_exec × sqrt(order_usd/ADV_usd)`, calibrated on observed fills with a minimum spread/tick floor appropriate to order type. SQZ and Z2 share clustered exposure even if signal logic differs. Admission policy must cap aggregate risk before fills, freeze admission at a consistent watermark and disclose tie-breaking. Any execution implementation remains governed by the operator's interlock and equity caps. [Desk authority](../desk/AUTHORITY.md#3-standing-hard-rules--no-agent-may-override)

**Validation protocol**

1. Freeze feature code, exact targets and data vintages. For historical Z2, prevent reconstructed predictions trained on later bars from entering past decisions by selecting a model whose `trained_through_ms < decision_ts_ms`. Test append-only prefix invariance across features, bars, sources, walls, Z, state and ledger. Include archived first-availability data or mark the exercise as an event-time approximation.
2. Run common UTC chronological train / calibration / final OOS 60/15/25 where data supports it. Purge every sample with a label or hold interval intersecting the next partition. Use embargo for shared-feature/label dependence, with a preregistered horizon based on actual holding period, using `W` warm-up as past-only context. Refit each fold solely on eligible history. Reserve a common forward-period final lockbox across all assets and never use it to choose the model, source bridge or signal rules.
3. Run four leave-one-major-out folds, with the held major excluded from training **and calibration**, plus forward zero-shot evaluations on 1000PEPE/WIF/SEI, XAU/XAG/CL, TSLA/NVDA and a leave-asset-class-out split once there is matched target coverage. Label any few-shot calibration separately. Compare Eq, residual, TF-direct, previous conditional volume-rate baseline and coherent aggregation. Report support, PR-AUC, precision/recall against a threshold frozen in calibration, Brier for events, tail dollar MAE, total notional ratio and interval coverage per asset/side/venue, followed by micro and macro averages and clustered confidence intervals. The current p95 recall selects equal-size top sets and does not test an operational threshold.
4. Evaluate on a synchronized daily portfolio return series with inactive days, realized costs and fixed risk rules. Report trades, coverage/abstention, gross/net EV, MAE/MFE, drawdown and classes separately. Keep event-cluster diagnostics as secondary. Newey–West long-run variance `Ω = γ0 + 2*sum[(1-k/(L+1))*γk, k=1..L]`; `t_HAC = sqrt(T)*mean(r)/sqrt(Ω)`. Set $L$ before looking at results using hold/cluster dependence, and report sensitivity. Require **HAC t ≥ 2.0** and **DSR ≥ 0.65** as requested, in addition to positive net edge with stress uncertainty disclosed. Estimate DSR benchmark `SR0 = sd_trial_SRs * [(1−γ)*Φ⁻¹(1−1/N_eff) + γ*Φ⁻¹(1−1/(N_eff*e))]` under a zero-skill null, using a complete registry of attempts and a dependence-aware effective trial count with conservative full-trial sensitivity. Then `DSR = Φ((SR−SR0)*sqrt(T−1) / sqrt(1−skew*SR+(kurtosis−1)*SR^2/4))`. Use unannualized consistent-frequency Sharpe and Pearson kurtosis. Report dependence-aware bootstrap as the uncertainty authority when IID DSR assumptions fit poorly. [Bailey and López de Prado, The Deflated Sharpe Ratio](https://ssrn.com/abstract=2460551)
5. Use synchronized block permutation of eligible Z/event streams relative to subsequent returns within the same session/regime, or block circular shifts longer than the predeclared horizon where stationarity permits. Re-run the whole family including stop variants and portfolio admission under each draw. Use `p=(1+#null_max>=observed)/(B+1)` with `B≥9999` predeclared. Synchronous class/market blocks preserve common shocks and simultaneous candidates. Also bootstrap date blocks for paired net-EV differences and report both under conservative tie and next-executable-fill assumptions. Inspect wide confidence intervals or sparse OOS as insufficient evidence.

## 4. Prioritized patch plan

| Phase | Implement | Regression and release evidence |
|---|---|---|
| **P0 · point-in-time and paper ledger** | Patch `synth_liq_orderflow.py` grid and 1m aggregation. Add immutable bar/HTF finality and source/availability at ingest. Update `liq_z2_tracker.py` to use explicit timestamps and accept only 30m. Fix catch-up gap fill and cursor transitions. Make the backend the sole writer for Z2 strategy state, freeze ledger admission, and give replay its own namespace. | Future-append prefix test with sub-dollar regime change; no-successor final bar confirms once; late simultaneous 4h joins use published data; duplicate, out-of-order and session-gap checks; crash between state/events rolls back; gap out of bracket, both hits in one minute, partial forming updates, repeated boot and late candidates preserve committed risk and PnL. |
| **P1 · source and score contract** | Update warehouse to persist native/multi-venue and measured/proxy OI separately. Compute tagged Eq/Algo W288 on finalized m30 from clean input. Publish manifest/snapshot revision. Decode tagged failures instead of catching all exceptions silently. API and UI consume one score with readiness and provenance. | Freeze paired chart/spike/backend/browser golden fixtures across seams and near 2.0 boundary, source remapping that cannot synthesize activity out of a missing feed, NaN/Infinity strict JSON, partial minute and late correction, comparable Eq/Algo, API compatibility. Shadow live before switching the canonical display. |
| **P2 · throughput and observability** | Keep single-flight for finalized work, key by input/model/finality generation, page the live-engine ledger and allow client ETag/revision reuse. Consolidate market-data rate limiting. Vectorize bulk score computation and materialize via immutable Parquet generations. | Windows parallel publication/read fixture with an interrupted writer, deterministic reader manifest, 429→418 mocked cooldown and delayed OI, startup stale cache, forced/minute rollover and observation-lag metrics. On copied data benchmark warm/cold p50/p95/p99, upstream usage, queue depth and writer concurrency. |
| **P3 · model and strategy EV** | Retrain genuine 30m assets and degraded feature lanes on matched units, time and labels. Validate OI+vol/depth scaling, calibrated EQ/hurdle, event-time fills, funding and footprint additions against the clean fixed strategy. Keep deployment gates and experiment registry separate from hyperparameter search. | Common lockbox, held-asset tests, calibrated horizons, net-cost paired comparisons and no lookahead/revision violations. Explicitly compare Z2 and SQZ incremental contribution after exposure constraints. |

Minimal implementation shape for P0/P1:

```python
# Resolve actual finality and availability upstream, then share this series
# between the tracker, chart, research harness and backend decision record.
def eligible_closed_bar(bar, decision_ms):
    return (
        bar.is_closed
        and bar.open_ms < bar.close_ms <= decision_ms
        and bar.available_at_ms <= decision_ms
        and bar.minute_count == bar.expected_minute_count
    )

def prior_metric(samples, bar, decision_ms, max_age_ms):
    eligible = [
        row for row in samples
        if 0 <= bar.close_ms - row.effective_at_ms <= max_age_ms
        and row.available_at_ms <= decision_ms
        and row.instrument_id == bar.instrument_id
        and row.venue == bar.oi_venue
    ]
    return max(eligible, key=lambda row: (row.effective_at_ms, row.available_at_ms), default=None)

def gap_aware_stop_fill(side, open_px, stop_px):
    return min(open_px, stop_px) if side == "long" else max(open_px, stop_px)
```

In the online scorer, index source-local comparable observations by time and expire by wall clock or an explicitly validated session horizon. Replace the existing mixed fallback with a readiness condition. Store score version and branch decision just before emitting `Z2`; UI formats those fields without thresholding rounded output. In reconciliation, fetch outside the SQLite transaction, then revalidate row version and expected cursor inside the transaction. On conditional UPDATE report actual changed rows, and atomically insert the close event with a stable identity. With 30m OHLC only, assign a close-time observation and a fill-time interval. An actual opening gap uses open plus adverse execution friction, and any unknown barrier race retains its conservative replay flag.

The following is a replacement for the mixed-source selection block. Prebuild `rows` as a time-ordered source-local window from persisted scores/observations. Use raw side estimate and quote fields before UI rounding.

```python
from math import isfinite, log1p, sqrt
from statistics import median

def score_side(bar, rows, side, decision_ms, tf_ms):
    if not eligible_closed_bar(bar, decision_ms):
        return None, "bar_not_final"
    if bar.quote_usd is None or not isfinite(bar.quote_usd) or bar.quote_usd <= 0:
        return None, "quote_turnover_unavailable"
    field = f"{side}_usd"
    current = getattr(bar, field)
    if current is None or not isfinite(current) or current < 0:
        return None, "liquidation_unavailable"
    hist = [
        row for row in rows
        if bar.open_ms - 288 * tf_ms <= row.open_ms < bar.open_ms
        and row.source_key == bar.source_key
        and eligible_closed_bar(row, decision_ms)
        and row.quote_usd is not None and isfinite(row.quote_usd)
        and row.quote_usd > 0
        and getattr(row, field) is not None
        and isfinite(getattr(row, field)) and getattr(row, field) >= 0
    ]
    recent = [row for row in hist if row.open_ms >= bar.open_ms - 96 * tf_ms]
    if len(recent) < 48 or sum(getattr(row, field) > 0 for row in recent) < 10:
        return None, "source_warmup"
    window_values = [getattr(row, field) for row in hist]
    scale = max(1.0, median(value for value in window_values if value > 0))
    values = [log1p(value / scale) for value in window_values]
    mean = sum(values) / len(values)
    sd = max(0.15, sqrt(sum((value - mean) ** 2 for value in values) / len(values)))
    z = (log1p(current / scale) - mean) / sd
    state = "eligible" if current >= 0.0025 * median(row.quote_usd for row in recent) else "below_notional_floor"
    return z, state
```

Enforce the corresponding consumer guard as `state == "eligible" and z > 2`. Filter for the originally visible event/revision at the decision watermark before calling the function. If the point-in-time execution policy treats each historical bar as its first final version, the caller should retrieve the first final identity for all prior bars as well. For adverse gap-through stop fills apply spread and impact after the gap-aware price and persist both fill price and event-time confidence.

### Verification and limits

- **60 Python tests passed** across synthetic model, Z2, liquidation/BOS and multiclass research suites, and **20 Node tests passed** for the signal/UI utility suite. Existing tests deliberately permit seam fallback, latest-spike replacement and funding-independent confirmation.
- Read-only SQLite check of `engine/data/live_trades.db` confirmed WAL and dry statuses. The root-level `data/live_trades.db` is a separate empty file. Boot behavior was examined through the real functions and existing fixtures. A live restart and deliberate rate-limit/lock injection against the active service were outside the measurements.
- Source audit artifacts and current HTTP samples can differ in deployed bundle or commit. The running process did not advertise a source revision or model hash for each bar. This review did not run a fresh four-asset fit, long-horizon net strategy backtest or a production latency load test. The measured crossing sensitivity is evidence of baseline dependence, with subsequent trade EV still open.

## Appendix. Physical column profile

Counts are from a read-only scan of the current view. NULL and IEEE nonfinite are counted separately. The numeric range for each finite, non-null column helps detect units, sentinels and outliers, and is pooled over TF and venue where populated. The semantic constraints in section 2 apply within the relevant instrument and source.

Profile contains **2,923,367**.

| Column | Type | NULL | NaN / infinity | Finite min | Finite max |
|---|---|---:|---:|---:|---:|
| `ts` | BIGINT | 0 | 0 | 1609459200 | 1796503500 |
| `close_ts` | BIGINT | 0 | 0 | 1609473600 | 1796515200 |
| `o` | DOUBLE | 0 | 0 | 0.003485 | 125986.1 |
| `h` | DOUBLE | 0 | 0 | 0.003505 | 126208.5 |
| `l` | DOUBLE | 0 | 0 | 0.003397 | 125185.1 |
| `c` | DOUBLE | 0 | 0 | 0.003485 | 125986 |
| `vol` | DOUBLE | 0 | 0 | 0 | 5.0864468e+10 |
| `tbv` | DOUBLE | 0 | 0 | 0 | 2.5607817e+10 |
| `qvol` | DOUBLE | 0 | 0 | 0 | 6.8790708e+10 |
| `tbv_qvol` | DOUBLE | 0 | 0 | 0 | 3.3310546e+10 |
| `trades_cnt` | DOUBLE | 0 | 0 | 0 | 30866560 |
| `fp_bUsd` | DOUBLE | 2,797,899 | 0 | 6.02406 | 2.1807953e+10 |
| `fp_sUsd` | DOUBLE | 2,797,899 | 0 | 0 | 2.3575474e+10 |
| `fp_maxRowB` | DOUBLE | 2,797,899 | 0 | 6.02406 | 1.9127767e+08 |
| `fp_maxRowS` | DOUBLE | 2,797,899 | 0 | 0 | 2.2897497e+08 |
| `fp_b_imb_usd` | DOUBLE | 2,797,899 | 0 | 0 | 6.4799043e+09 |
| `fp_s_imb_usd` | DOUBLE | 2,797,899 | 0 | 0 | 7.5840446e+09 |
| `oi_coin` | DOUBLE | 55,413 | 0 | 0 | 4.0241296e+09 |
| `oi_usd` | DOUBLE | 55,413 | 0 | 0 | 1.2720447e+10 |
| `top_ls` | DOUBLE | 316,117 | 0 | 0.296379 | 8.571726 |
| `global_ls` | DOUBLE | 71,207 | 0 | 0.19553729 | 15.589706 |
| `taker_ls` | DOUBLE | 164,844 | 0 | 0 | 239416.44 |
| `pre_top_ls` | DOUBLE | 74,585 | 0 | 0.298333 | 8.569808 |
| `pre_global_ls` | DOUBLE | 74,585 | 0 | 0.18952091 | 15.484955 |
| `fr_o` | DOUBLE | 1 | 0 | -0.02 | 0.00654947 |
| `real_long_liq_usd` | DOUBLE | 2,857,757 | 0 | 0 | 4.6580977e+09 |
| `real_short_liq_usd` | DOUBLE | 2,857,757 | 0 | 0 | 1.3728732e+09 |
| `oi_c` | DOUBLE | 54,721 | 0 | 0 | 1.2720447e+10 |
| `tape_long_liq_usd` | DOUBLE | 2,923,367 | 0 | — | — |
| `tape_short_liq_usd` | DOUBLE | 2,923,367 | 0 | — | — |
| `synth_eq_l` | DOUBLE | 0 | 0 | 0 | 2.627975e+09 |
| `synth_eq_s` | DOUBLE | 0 | 0 | 0 | 2.3705157e+09 |
| `synth_algo_l` | DOUBLE | 0 | 0 | 0 | 2.3802155e+09 |
| `synth_algo_s` | DOUBLE | 0 | 0 | 0 | 1.9971776e+09 |
| `intra_mdd` | DOUBLE | 0 | 0 | 0 | 0.76248109 |
| `intra_mru` | DOUBLE | 0 | 0 | 0 | 2.3322718 |
| `sim_l_swept` | DOUBLE | 0 | 0 | 0 | 2.0291486e+10 |
| `sim_s_swept` | DOUBLE | 0 | 0 | 0 | 2.0492386e+10 |
| `legacy_l` | DOUBLE | 8,955 | 0 | 0 | 1.9968225e+09 |
| `legacy_s` | DOUBLE | 8,955 | 0 | 0 | 1.4035218e+09 |
| `legacy_l_rk` | DOUBLE | 8,955 | 0 | 0 | 1 |
| `legacy_s_rk` | DOUBLE | 8,955 | 0 | 0 | 1 |
| `wt1` | DOUBLE | 0 | 0 | -118.71905 | 117.11193 |
| `wt2` | DOUBLE | 0 | 0 | -114.88837 | 114.4059 |
| `wt_hist` | DOUBLE | 0 | 0 | -38.113604 | 38.452408 |
| `atr14` | DOUBLE | 0 | 0 | 0 | 9441.2465 |
| `e233` | DOUBLE | 0 | 0 | 0 | 120701.39 |
| `ema21` | DOUBLE | 138,560 | 0 | 0 | 124622.26 |
| `ema55` | DOUBLE | 138,560 | 0 | 0 | 123883.68 |
| `ema89` | DOUBLE | 0 | 0 | 0 | 123073.28 |
| `rsi2` | DOUBLE | 0 | 0 | 0 | 100 |
| `clv` | DOUBLE | 0 | 0 | -1 | 1 |
| `wick_lo_pct` | DOUBLE | 138,560 | 0 | 0 | 1 |
| `wick_hi_pct` | DOUBLE | 138,560 | 0 | 0 | 1 |
| `taker_delta_usd` | DOUBLE | 0 | 0 | -3.2726984e+09 | 2.2139516e+09 |
| `taker_delta_pct` | DOUBLE | 0 | 0 | -100 | 100 |
| `oi_chg_1b` | DOUBLE | 138,560 | 0 | -99.466344 | 18655.996 |
| `oi_chg_3b` | DOUBLE | 138,560 | 0 | -99.990237 | 127109.06 |
| `fp_imb_ratio` | DOUBLE | 138,560 | 0 | -1 | 1 |
| `vwz48` | DOUBLE | 0 | 0 | -6.1747221 | 6.0302983 |
| `algo_l_rk` | DOUBLE | 0 | 0 | 0 | 1 |
| `algo_s_rk` | DOUBLE | 0 | 0 | 0 | 1 |
| `real_l_rk` | DOUBLE | 2,858,213 | 0 | 0.0083333333 | 1 |
| `real_s_rk` | DOUBLE | 2,858,213 | 0 | 0.0083333333 | 1 |
| `algo_l_z48` | DOUBLE | 138,560 | 0 | -5.999591 | 6.7838657 |
| `algo_s_z48` | DOUBLE | 138,560 | 0 | -5.9805625 | 6.7838657 |
| `algo_l_z96` | DOUBLE | 138,560 | 0 | -7.2963556 | 9.6849527 |
| `algo_s_z96` | DOUBLE | 138,560 | 0 | -7.3880618 | 9.6185667 |
| `algo_l_oi_z` | DOUBLE | 138,560 | 0 | -4.8372748 | 9.6954518 |
| `algo_s_oi_z` | DOUBLE | 138,560 | 0 | -4.6420873 | 9.6670648 |
| `real_l_z96` | DOUBLE | 2,878,252 | 0 | -5.8208629 | 6.3065839 |
| `real_s_z96` | DOUBLE | 2,878,252 | 0 | -5.7417506 | 9.6958969 |
| `liq_skew` | DOUBLE | 138,560 | 0 | -1 | 1 |
| `symbol` | VARCHAR | 0 | 0 | AAVE | ZRX |
| `tf` | VARCHAR | 0 | 0 | d1 | m5 |
| `htf_h4_close` | DOUBLE | 370,708 | 0 | 0.003635 | 125357.3 |
| `htf_h4_ema233` | DOUBLE | 370,708 | 0 | 0.0046659632 | 116500.36 |
| `htf_h4_ema89` | DOUBLE | 370,708 | 0 | 0 | 119328.74 |
| `htf_h4_dir` | BIGINT | 0 | 0 | -1 | 1 |
| `oi_o` | DOUBLE | 2,857,762 | 0 | 224137 | 1.2484283e+10 |
| `oi_h` | DOUBLE | 2,857,762 | 0 | 1770125 | 1.2768546e+10 |
| `oi_l` | DOUBLE | 2,857,762 | 0 | 224137 | 1.213897e+10 |
| `bybit_h` | DOUBLE | 2,857,780 | 0 | 0.3179 | 126150 |
| `bybit_l` | DOUBLE | 2,857,780 | 0 | 0.2867 | 122989.1 |
| `bybit_qvol` | DOUBLE | 2,857,780 | 0 | 0 | 3.1738459e+10 |
| `bybit_oi_o` | DOUBLE | 2,857,797 | 0 | 61373 | 8.7903883e+09 |
| `bybit_oi_h` | DOUBLE | 2,857,797 | 0 | 382470 | 9.007637e+09 |
| `bybit_oi_l` | DOUBLE | 2,857,797 | 0 | 61373 | 8.3894776e+09 |
| `bybit_oi_c` | DOUBLE | 2,857,797 | 0 | 382470 | 8.7903883e+09 |
| `okx_h` | DOUBLE | 2,857,757 | 0 | 0.318 | 126173.6 |
| `okx_l` | DOUBLE | 2,857,757 | 0 | 0.28661 | 123038 |
| `okx_qvol` | DOUBLE | 2,857,757 | 0 | 750.136 | 3.3945512e+10 |
| `okx_oi_o` | DOUBLE | 2,857,768 | 0 | 612330 | 3.6991211e+09 |
| `okx_oi_h` | DOUBLE | 2,857,768 | 0 | 1765848 | 3.9295341e+09 |
| `okx_oi_l` | DOUBLE | 2,857,768 | 0 | 249925 | 3.6207509e+09 |
| `okx_oi_c` | DOUBLE | 2,857,768 | 0 | 612330 | 3.6991211e+09 |
| `gate_oi_o` | DOUBLE | 2,857,764 | 0 | 117947 | 9.7565115e+09 |
| `gate_oi_h` | DOUBLE | 2,857,764 | 0 | 146175 | 1.0696606e+10 |
| `gate_oi_l` | DOUBLE | 2,857,764 | 0 | 109149 | 9.4218675e+09 |
| `gate_oi_c` | DOUBLE | 2,857,764 | 0 | 115472 | 9.7565115e+09 |
