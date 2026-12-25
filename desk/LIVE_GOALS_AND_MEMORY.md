# LIVE GOALS, INVARIANTS & PERSISTENT MEMORY (`desk/LIVE_GOALS_AND_MEMORY.md`)

> Single source of truth surviving context compaction, server restarts, and account switches.
> Read on wake alongside `GEMINI.md` (workspace + global `C:\Users\SIGMA\.gemini\config\rules\GEMINI.md`).
> Last audited: `2026-12-25T10:04Z` (`2026-12-25T15:34 IST`).

## 1. Permanent Goals
1. **Land Rover Defender Fund (3-Month Stretch Ambition)**
   - Treat MT5 + Delta + `:3058` as real owned capital: zero silent bugs, verified broker readbacks, fee/slippage reconciliation (`unrec==0`), and honest `flatR` + `weightedR`.
   - **Survival-first rule:** Never chase a calendar return target with ruinous leverage or unvalidated signals. Scale size **only** when closed live `unrec==0`, `weightedR > 0`, positive ex-top-day expectancy, and post-upgrade OOS evidence hold.
2. **Zero Silent Failures / Always-On Memory**
   - Keep total `always_on` rule bytes **`< 46 KB`** (`44.26 KB` / `45,327 B` combined with plugins verified `2026-12-25`, `39,160 B` global+workspace, `0` orphans). Verbose reference rules (`01/02/03/06/08/09/workspace-boot`) stay `trigger: model_decision` — **never** flip them back to `always_on` without re-measuring total bytes.
   - Always launch long-running `:3058`, `cg_legend_autoretry.py`, and bulk dumps via `Win32_Process.Create` with `Win32_ProcessStartup(ShowWindow=0, CreateFlags=0x08000200)` (`CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP` — immune to console `^C`).
3. **Independent Aggregated Liquidation Source + Historical Archive (`/goal`)**
   - Primary non-CoinGlass source: **`CryptoHFTData` S3** (`CRYPTOHFTDATA_API_KEY` in gitignored `.env`, `binance_futures + bybit + okx_futures + bitget_futures + aster_futures`, live OKX `ctVal` applied, verified BTC `ρ=+0.9612` / ETH `r=+0.9894` vs CoinGlass).
   - Active full-history dump: `scripts/dump_cryptohft_48_liq.py --start 2025-07-01T00:00:00Z --workers 48 --flush-hours 6 --attach-ohlcv` → `historical_data/cryptohft_agg_liq/{SYM}_m30.parquet` (`dump_full_hist.log`, `_manifest.json` append-only/resumable; hardened 3-state S3 retry + dense `1800s` grid + `-16h` funding lookback).
   - Derivatives context: `scripts/dump_48_deriv_context.py` (`48/48` repaired to `gaps=0, dups=0, core_nans=0`) → `historical_data/cryptohft_agg_liq/context/{SYM}_ctx_m30.parquet`.
4. **Anthropic Open-Source Skills Integrated (`.agents/skills/`, 0 collisions)**
   - From `anthropics/skills`: `webapp-testing` (Playwright harness powering `scripts/verify_3058_ui_playwright.py`), `discernment-nudge` (anti-sycophancy reflection), `skill-creator` (skill evaluation/benchmark harness), `mcp-builder` (MCP server QA & eval guide).
   - From `anthropics/financial-services`: `break-trace` (structured reconciliation root-cause JSON used on `unrec=1`), `thesis-tracker` (falsifiable position thesis & disconfirming-evidence tracker).
   - Skipped `lseg` partner skills (require paid LSEG MCP) and duplicate `frontend-design`.

## 2. Standing Operator Directives (Never Flip Silently)
- Live KV toggles in `coinglass_live_3058/data/cg3058.db`: `delta_exec_enabled=true`, `mt5_exec_enabled=true`, `ct_long_exec_enabled=false`, `fund_z_exec_enabled=false`, `enforce_risk_caps=false` (Delta min-lot `$0.49` avg), **`mt5_enforce_equity_cap=true`** (**restored `2026-12-25` Robust Mode directive** — enforces `1%` equity cap on MT5, stops over-cap stacking above `$47.13` without closing existing positions).
- **Never touch manual `magic=0` MT5 orders** (flag `SL=0` only).
- **Never touch live `TX/VJ/L3` CoinGlass Legend layouts** (keep only `Agg Liq` + `Z_Score_Liquidation` for scraping stability).
- Dynamic event timers on every 4H wake from `ff_cal_high_med` **AND `deribit_options.expiry_alerts`** (`T-15m` / `T+15m` one-shot timers). **Lean V4 Continuous Narrative (`/goal`, shipped `2026-12-25T10:04Z`):** removed X + 12 noisy CoinGlass Pro/ETF web tabs from `deep_4h_narrative_scraper.py` (now `61.8s`, `7/7` content OK, `0` canvas-only failures), keeping **ONLY ForexFactory** (`news+cal+market`) + **2 permanent CoinGlass Flow tabs** (`/inflow-outflow` Futures Netflow + `/spot-inflow-outflow` Spot Netflow via `scripts/cg_flows_cdp.py`) + auth-free Deribit & Binance REST. `scripts/continuous_narrative_sync.py` runs every `15m` (`*/15 * * * *`) combining Futures+Spot `4H/12H/24H` + `:3058` 48-asset `MKT_IMB_24H` (`FLOW_SQUEEZE_HOLD` pauses crypto shorts mid-day; verified 50d cross-tab `mkt24<=0.30 & sp3_24==0: 56.1% WR, +1.044R` vs `sp3_24==1: +0.038R`). Keep `LONG` gated until OOS-proven (`300d Spot next1D r=+0.020 p=0.729`, `105d fut_d_24h` no extra cut on `MKT24<=0.30`).
- Stage F critical thinking + `/brainstorming` mandatory on every 4H wake — never stop at `AUDIT_OK`.

## 3. Verified Live Rules (`:3058`)
- `Pure Z > 1.75` (`win=288`, `ModZ` off), `VOL_Z_NEW_MIN = 1.5` (rearm `0.0`), `NO_NEG_FUND_SHORT = True` (fail-open if `fund_bp is None`), `VWAP±1.1σ`, `5m BOS < SpikeLow` (`30m` fallback), `TTL 6h (EQ_TRADFI 3h)`, `R0b > 18%`, `StructSL [2.0,4.5]×ATR14`, `TP 6.0R`, `CHAND_3.25ATR` + pre-rungs `[1.50→-0.50R, 1.75→+0.05R]`, `BTC30 ≤ +0.8%`.
- **`MKT_IMB_24H > +0.30` Hard Short-Squeeze Gate + `SOFT3_FL25` (SHIPPED `2026-12-25T09:42Z`, `:3058` PID `10700`):**
  - Root-cause fix for lagging `4H EMA233` (39d) + underweighted `liq_imb (±10/100)` in `update_4h_narratives_from_digest.py`. Now computes live `1h/4h/12h/24h` 48-asset `Total Liquidations` dominance in-memory every 20s (verified `0.0036` parity vs live CoinGlass Pages 1–10: `:3058 imb_24h=+0.3636` vs browser `+0.360`, `BTC +0.4879` vs `+0.481`), vetoes new shorts when `imb_24h > +0.30` (`>= 12` active assets, fail-open on warmup), persists `mkt_imb_24h` on `trades`, surfaces live `Liq24` header pill + `542D` KPI card + `Trades Explorer` telemetry drawer, and weights `liq_imb` `±20` in `update_4h_narratives_from_digest.py`.
  - Exact `engine.py` `542d` parity (`n=1,117 → 759`, `DSR n_trials=30`) — **beats `BASE` across ALL 3 splits (`IS/VAL/OOS`) and independent of `btc_r24h`:**
    - `542D 10bp`: `BASE +17.1R (PF 1.02, MDD 110.9R, DSR 0.03)` → **`MKT24<=+0.30 + SOFT3 +131.8R (WR 39.4%, PF 1.38, MDD 38.2R [-66%], DSR 0.50, M+ 10/18, IS +46.9 / VAL -14.8 / OOS +99.7, d=+114.7R P=0.987)`**.
    - `542D 20bp`: `BASE -49.9R (PF 0.94, MDD 168.3R, DSR 0.01)` → **`MKT24<=+0.30 + SOFT3 +101.4R (WR 39.4%, PF 1.28, MDD 51.8R [-69%], DSR 0.29, M+ 10/18, d=+151.3R P=0.997)`**.
    - `90D Match (2026-09-14..12-22)`: `10bp` `WR 47.7→53.3%, PF 2.00→2.70, MDD 18.7→10.0R, DSR 0.63→0.83 (+102.1R)` | `20bp` `PF 1.84→2.49, MDD 19.9→10.7R, DSR 0.50→0.75 (+95.1R)`.
  - **`SOFT3_FL25` dynamic short risk throttle:** `0.5x` per triggered orthogonal flag (`btc_de233 > 0%`, `btc_r24h > +1.0%`, `bos_bars <= 1.0`), floor `0.25x`, fail-open, shorts-only. First live proof: `TAO #183/#184` (`09:05 UTC`, `0.25x [BTC_R24H_GT1,BOS_1B]`).
  - Explicitly NOT shipped: hard `VETO OIL` (`d=-3.1R P=0.418`), hard `VETO cost_r>0.10` (`d=+6.5R P=0.623` @10bp), `spk_ret >= 0.5%` (failed `VAL` consistency), `STEP4`/`LOCK2R`/`MH72H`/`MH48H`/`NOPRE` (all `< LIVE`).
  - **Deribit Market-Maker / Dealer Hedging snapshot (`2026-12-25T09:40Z`):** `BTC $50,357 netGEX_45d=+$23.0M/1% gammaFlip=$46,832 CallWalls=$50k/$52k/$51k 29JAN27 25dRR=-9.21v`; `ETH $1,599.7 netGEX_45d=+$1.7M/1% gammaFlip=$1,536 CallWalls=$1.6k/$1.7k/$1.65k 29JAN27 25dRR=-5.47v` (public OI lacks dealer/customer sign label; next research: add Deribit signed trade-flow GEX).
  - Survival-first note: `542D VAL` stays slightly negative (`-14.8R / -24.8R`) → keep `mt5_enforce_equity_cap=True`.
- `cg_legend_autoretry.py`: single-source `live_z` parity (`48/48` verified).
- `mt5_gui_executor.py`: `EM_SETSEL + EM_REPLACESEL + WM_COMMAND EN_UPDATE/EN_CHANGE` + half-tick `srv_moved` guard + `GUI_MOD_ALREADY_SET` pre-dialog check (`POST_BOOT_MT5_SL_EVENTS_CNT: 0`).
- `engine.py`: clears `ev["watch"] = None` & `state = "IDLE"` once `5m BOS` confirms (`seen_sp`).

## 4. Open Risks & Pending Follow-Ups (Honest Audit)
- [ ] **External:** Whitelist `152.59.111.101` in Delta India API settings (ISP IP rotation previously caused `401`).
- [ ] **Risk follow-up:** `mt5_enforce_equity_cap=True` restored (`2026-12-25`), blocking new MT5 entries while open bot risk exceeds `1%` equity cap (`$63.35 > $47.06`). `enforce_risk_caps=False` stays active for Delta min-lot (`$0.49–$0.50` avg; `free_margin=$0.2052` low).
- [x] **Completed (`2026-12-25T06:42Z`):** **Task 1 CoinGlass 90d vs CryptoHFTData S3 30m Parity (`48/48` assets verified in `research/verify_coinglass_vs_cryptohft_30m.py`):** `best_lag == 0` (`48/48`), `Close diff = 0.0000 bp`, median `Spearman ρ_total = 0.9514` (`Pearson r = 0.9798`, `Short Z r = 0.9601`, `Z > 1.75` spike `F1 = 91.86%`, `median bar ratio = 1.0000`). Known venue/feed gaps verified: (a) `BTC` cascades (`sum_r = 0.5057`) reflect Binance 1/s WS `forceOrder` throttle + extra CG venues (`Hyperliquid`, etc.), though `Z r = 0.9531`; (b) post-`2026-09-18` (excluding CG `$0.00` missing Sep 10–17 rows), `CL = 0.992x` (`ρ = 0.8870`) and `BZ = 0.989x` (`ρ = 0.9075`).
- [x] **Rejected (`2026-12-25T06:52Z` — keep `:3058` live & shadow rules UNCHANGED):**
  - `WKND_LOWVOL_UP_L`: **reversed sign** on untouched 4.5Y holdout (`binance_footprint/15M` 27 perps, `2021-01..2025-06`, `n=3,721`, `24h=-64.4bp t=-3.02`, `CH@10=-0.364R`, `4/27` assets+); short-fade `WKND_S`/`WKDY_S` noise across `2021-2026`.
  - **`1:2 R` Close / Partial + Trail (`542d` aligned):** `FIXED_2R_PRE` (`-21.25R`) & `PART50_2R_BE_CH` (`-11.04R`) keep `WR` identical (`36.2%` / `C6 35.1%`) and cut `6R` winners (+ impossible to 50/50 split on `1`-contract Delta min-lot `$0.68–$0.80`).
  - **360° `542d` Scan & Purged Walk-Forward ML (`42` factors, BH-FDR + Exact `coinglass_live_3058/engine.py` Parity `n=3,042`):**
    - `Ridge(a=1000)` / `risk_pct` IC (`+0.3633` NET → `+0.0157` GROSS; `Ridge(GROSS)` `OOS IC=+0.0026`) proved to be 95% fee-drag arithmetic, not directional alpha.
    - Genuine `GROSS` factors (`spk_ret +0.0422 p=0.0020`, `bos_bars +0.0576 p=0.0000`) did not beat `LIVE` net CI95 (`+6.4R P=0.571`).
    - **`ENGINE_PARITY C6_LIVE (10bp)`:** `n=1,694`, `WR=36.4%`, **`tot=+70.2R` (`PF=1.06`, `MDD=139.7R`, `OOS=+151.5R`)**. None of `C6_STEP4` (`-34.0R P=0.234`), `C6_LOCK2R` (`+11.7R [-50.4,+71.1] P=0.629`), or `C6 + VETO_NM<1%` (`+0.2R [-65.8,+63.6] P=0.511` @10bp / `+18.1R P=0.712` @20bp) cleared `CI95 > 0`.
    - **`LONG_MIRROR` (`542d`):** **`-264.9R` (`WR=28.9%`, `PF=0.71`, negative in IS/VAL/OOS)** — permanently rejected.
    - **Astra BTC+ETH study (`480` rows in `exit_summary.csv`):** independently confirmed (`0/240` test rows `lo > 0`, `0/240` consistent `train+test exBestDay > 0`); tested only unconditional/single-candle ETH/BTC setups without `4H EMA233 + VWAP + BOS` structure.
    - **Watch-only operational risks (Stage F):** `DELTA +$7.41` vs `MT5_GUI -$82.61` (`36.6×` sizing skew; `MT5 BTC 0/4W -5.03R`), `12-20` single-day dependence (`DELTA excl 12-20 = -8.82R`), `30m_BOS +30.28R` vs `5m_BOS -6.18R` on recent `DRY` book. Keep `mt5_enforce_equity_cap=True`.
- [ ] **Security (READY NOW):** Dump finished — regenerate `CryptoHFTData` key (`7551....d186`) pasted earlier and update `.env` (duplicate entry removed).
- [x] **Fixed & Auto-Healed (`2026-12-25T07:02Z`):** Delta partial-fill remainder bug in `coinglass_live_3058/engine.py` (`sync_live_delta_trails`): `OP #163` (`OPUSD`) had filled `3200/6000` and closed via `LOCK_1.01R` (`0.0659`, `$+0.3396`) at `02:05:08Z`, leaving `2800` unfilled resting on `1810264811` and reverting DB `trail_phase` to `LIMIT_OPEN`. Added `_cancel_partial_entry_remainder` + `partially_filled` reconciliation; live restart auto-cancelled `1810264811` (freeing `$1.90` Delta margin: `$11.07->$12.97`) and closed `OP #163` cleanly (`TRAIL_LOCK`, `+0.50R`, `+$0.34`, `unrec=0`). Remaining advisory: `DELTA_UNMANAGED_POS:ETHUSD` opened outside `:3058` DB.
- [ ] **Watch `2026-12-25 08:00 UTC` (`13:30 IST`):** `$10.97B` Deribit expiry (`BTC #173 max_r=1.48R`, `0.02R` shy of `CUT_-0.50R`).
- [ ] **Shadow candidates (do NOT enable live without CI>0):** `H3c`, `H3e`, `H4a BB_out_KC`, `no-BTC`, `FUND_Z_DRY`, `CT_LONG_DRY`.
