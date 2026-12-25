# Standard 4H + Continuous Flow/Liq Narrative Checklist (Canonical v4 · FF + CoinGlass Dual Flows + 48-Asset Liq)

> **Cadence:** Deep ForexFactory + Macro wake every `4 hours` (`0 */4 * * *`) + Continuous Flow+Liq sync every `15 minutes` (`*/15 * * * *`, `scripts/continuous_narrative_sync.py`) + `:3058` live `20s` `MKT_IMB_24H` gate · **Owner:** Antigravity
> **Permanent Debug Chrome Tabs:** `localhost:3058`, Legend tri-layout (`txUEEkvT`, `vJPv8Gt3`, `IOrW8ObS`, optional `HZngHpOo`), **CoinGlass Futures Netflow** (`coinglass.com/inflow-outflow`), and **CoinGlass Spot Netflow** (`coinglass.com/spot-inflow-outflow`).
> **Fail-Closed Rule:** Never fabricate missing sources. Disclose any `BLOCKED_CHALLENGE`, `LOGIN_REQUIRED`, or `ERR:*` honestly. Never bypass Cloudflare/CAPTCHA. Never touch live MT5 toggle. Preserve `:3058` KV toggles (`mt5_enforce_equity_cap=True`).

---

## 1. Execution Sequence

```powershell
python liquidation_terminal/scripts/refresh_coinglass_macro_checklist.py
python scripts/deep_4h_narrative_scraper.py
python scripts/operator_positioning_4h.py
python scripts/update_4h_narratives_from_digest.py
python -m pytest liquidation_terminal/tests/test_macro_narrative.py::test_live_macro_narrative_file_schema_health -q
python scripts/audit_running_trades_3058.py
python scripts/capital_allocator_3058.py
python scripts/forensic_stage_f_3058.py
```

---

## 2. Stage A — Encrypted CoinGlass API + Cross-Asset Macro (`refresh_coinglass_macro_checklist.py`)

Output: `historical_data/coinglass_macro/checklist_4h.json` (`T-1_FINALIZED_DAY_ONLY` on daily series, zero lookahead) + canonical CSVs (`crypto_etf_netflows_1d.csv`, `{btc,eth,sol}_spot_netflow_1d.csv`).

| # | Dimension | Endpoint / Source |
|---|---|---|
| 1 | Crypto ETF Net Flows (`BTC/ETH/SOL/XRP`, 1D/5D/10D) | `capi.coinglass.com/api/etf/overview` |
| 2 | Spot Taker Netflow 1D/5D (`BTC, ETH, SOL` + `27` extra alts) | `capi.coinglass.com/api/v2/kline?...&symbol=ALL#<SYM>#aggregated_spot_buy_sell_usd` |
| 3 | Coinbase Premium Index (1D / 5D avg) | `capi.coinglass.com/api/v2/kline?...&symbol=Coinbase_BTCUSD#Binance_BTCUSDT#coinbase_premium_index` |
| 4 | Puell Multiple & Valuation Zone | `capi.coinglass.com/api/index/puellMultiple` |
| 5 | Fear & Greed Index | `capi.coinglass.com/api/index/fearGreed` |
| 6 | AHR999 Index | `capi.coinglass.com/api/index/ahr999` |
| 7 | Bitcoin Bubble Index | `capi.coinglass.com/api/index/bitcoinBubbleIndex` |
| 8 | BTC Long/Short Ratio | `capi.coinglass.com/api/futures/longShortChart?symbol=BTC&timeType=4` |
| 9 | Cross-Exchange Funding Rates (`32/32` assets, `973`-coin home feed) | `capi.coinglass.com/api/fundingRate/v2/home` |
| 10 | Live Multi-Horizon Liquidations (`1h/4h/12h/24h` L vs S, 10 majors) | `capi.coinglass.com/api/futures/liquidation/info?symbol=<SYM>` |
| 11 | Cross-Asset TradFi Macro (`DXY`, `VIX`, `US10Y`, `SPY`, `QQQ`, `GOLD`, `SILVER`, `OIL`, 1D/5D) | `query1.finance.yahoo.com/v8/finance/chart/<TICKER>` |

---

## 3. Stage B — Lean Debug Chrome CDP Scrape (`deep_4h_narrative_scraper.py`, V4)

Output: `historical_data/coinglass_macro/deep_4h_digest.json` (plus summary merged into `checklist_4h.json`) + `historical_data/coinglass_macro/live_flows_cdp.json`.
**Tab Hygiene Invariant:** Every temporary **ForexFactory** tab opens via `PUT /json/new?<url>` and closes inside `finally` via `/json/close/<id>`. **Removed (v4):** X scraping and the 12 noisy CoinGlass ETF/Pro/Options/CFTC/Onchain web tabs. **Permanent tabs NEVER closed:** `http://localhost:3058/`, `txUEEkvT`, `vJPv8Gt3`, `IOrW8ObS`, `HZngHpOo`, `coinglass.com/inflow-outflow`, `coinglass.com/spot-inflow-outflow`.

| Group | Links / Method | Depth |
|---|---|---|
| **ForexFactory News** | `https://www.forexfactory.com/news` + up to `10` story URLs (+ external stub links if `< 400` chars) | `5×` scroll, full article body read, comment replies excluded, Central Bank Rates captured (ONLY external web source kept) |
| **ForexFactory Calendar** | `https://www.forexfactory.com/calendar` | `3×` scroll, all `HIGH` + `MED` rows with `dt, tm, cur, imp, ev, act, fc, pv` (drives dynamic `T-15m`/`T+15m` timers) |
| **ForexFactory Market** | `https://www.forexfactory.com/market` | Live session/instrument snapshot |
| **CoinGlass Futures Netflow (Permanent Tab)** | `https://www.coinglass.com/inflow-outflow` via `scripts/cg_flows_cdp.py` | Non-destructive DOM extraction (`5m/15m/1h/4h/12h/24h` across Top 20 ex-stables + majors) |
| **CoinGlass Spot Netflow (Permanent Tab)** | `https://www.coinglass.com/spot-inflow-outflow` via `scripts/cg_flows_cdp.py` | Non-destructive DOM extraction (`5m/15m/1h/4h/12h/24h` across Top 20 ex-stables + majors) + `capi.coinglass.com` `h4` backup |
| **Auth-Free REST Positioning** | Deribit Options (`DVOL`, `P/C`, `Max Pain`, `<=24h` expiry alerts) + Binance Futures (`mark/basis/funding/OI/L-S`) | Zero Chrome tabs |

## 3c. Continuous Intra-Day Sync (`continuous_narrative_sync.py`, every 15m)

Synthesizes **Futures Netflow (`/inflow-outflow`) + Spot Netflow (`/spot-inflow-outflow` + REST `4h` fallback) + `:3058` 48-asset `MKT_IMB_24H` (`1h/4h/12h/24h`)**:
- **`FLOW_SQUEEZE_HOLD`** (immediately pauses crypto shorts `SHORT -> MIXED` mid-day; never blindly triggers unvalidated `LONG`): triggered on **`MKT_IMB_24H > +0.30`** (`542D` `P=0.996/0.999`), **`SPOT_ALL3_24H_BULL`** (`BTC+ETH+SOL` `24H` Spot Netflow `> 0`), or **`DUAL_FLOW_BULL`** (`Futures+Spot` `4/12/24H` aligned positive). Surfaces `15M_REVERSAL_WATCH` when both Futures+Spot `15m` turn negative while `4/12/24H` remain bullish.
- **Scope guard:** Modifies **only** `:3058` crypto assets (`CRYPTO_EXEMPT_TRADFI`, FX, and equities remain untouched).

---

## 3b. Stage B2 — Market-Maker / Operator Positioning (`operator_positioning_4h.py`)

Output: `historical_data/coinglass_macro/operator_positioning_4h.json` (**advisory context layer**; does not override the validated `4H EMA233 + Macro Score` gate until proven out-of-sample).
1. **Exchange Liquidation Map (`api/index/2/exLiqMap`)**: Binance + OKX + Bybit aggregated **`1D` (`1d`), `3D` (`3`), `7D` (`7d`), `30D` (`30d`) across all 48 assets** (paced `2.15s` to stay inside CoinGlass's `~30 req/min` ceiling; `14D` returns API `code 40001`). Stores compact quantitative metrics (full + `±3%`/`±5%` band skew, peak distances, cross-asset Z-scores, term-structure slopes) into `exliq_term_structure.jsonl` with zero raw bin dumping.
2. **Hyperliquid Whale Top-Position Liq Map (`api/hyperliquid/topPosition/liqMap`)**: net whale long vs short USD and top individual whale liquidation zones (`BTC, ETH`).
3. **Large Orderbook Statistics (`coinglass.com/large-orderbook-statistics/BTC`)**: sums `By exchange` open `>= $1M` walls (avoiding summary pill truncation), nearest bid/ask walls, largest wall age/size, and CoinGlass's `Wall structure · last 12` 7-day statistical read. Read-only on existing tab if open; temp tabs always closed in `finally`.

---

## 4. Stage C — Composite Macro Score & 48-Asset Decision (`update_4h_narratives_from_digest.py`)

Score range: **`-100` (extreme bearish) to `+100` (extreme bullish)**:

| Component | Max Weight | Bearish Trigger | Bullish Trigger |
|---|---:|---|---|
| ETF 5D Net Flow | `±25` | `<= -$500M` (`-25`), `< 0` (`-12`) | `>= +$500M` (`+25`), `> 0` (`+12`) |
| Coinbase Premium (`1D + 5D`) | `±15` | `pct_1d < 0` (`-8`), `pct_5d < 0` (`-7`) | `pct_1d > 0` (`+8`), `pct_5d > 0` (`+7`) |
| BTC Spot 5D Netflow | `±10` | `< -$50M` (`-10`), `< 0` (`-4`) | `> +$50M` (`+10`), `> 0` (`+4`) |
| Cross-Asset (`DXY, 10Y, OIL, QQQ`) | `±20` | Strong USD, 10Y ≥ 4.75%, Oil spike, QQQ drop | Weak USD, 10Y ≤ 4.0%, Oil drop, QQQ rally |
| Live 24h Flow + Liq Regime (`:3058` + `/inflow-outflow` + `/spot-inflow-outflow`) | `±20` | Long-liq flush (`< -0.30`) & dual bear flow (`-15`) | `MktLiq24 > +0.30` / `DUAL_FLOW_BULL` / `SPOT_ALL3_24H_BULL` (`+20` + forces crypto `MIXED`) |
| Deep FF Macro Sentiment | `±20` | `bear_share_pct > 50%` | `bear_share_pct < 50%` |
| Deribit Options P/C Context | `±8` | Options P/C `>= 0.85` (`-4`) | Options P/C `<= 0.55` (`+4`) |

- `score <= -25` → **`RISK_OFF_SHORT`**: asset gets `SHORT` iff `d_ema233_pct < -0.5%`, else `MIXED`.
- `score >= +25` → **`RISK_ON_LONG`**: asset gets `LONG` iff `d_ema233_pct > +0.5%`, else `MIXED`.
- Otherwise → **`NEUTRAL_MIXED`**: `MIXED`.
- Metals (`XAU`, `XAG`) also require 5D gold/silver price trend agreement (`<= +0.5%` for `SHORT`, `> +1.0%` for `LONG`).
- Writes atomically via `narrative_write_lock` + `invalidate_macro_narrative_cache()` (`evu = now + 8h`). Legacy `enabled=False` retained on `BCH, XMR, YFI, XLM, DASH`.

---

## 5. Verification Gate (Mandatory Every 4H Run)

1. `python -m pytest liquidation_terminal/tests/test_macro_narrative.py::test_live_macro_narrative_file_schema_health -q` → `1 passed`.
2. `GET http://127.0.0.1:3058/api/status` → `assets_live == 48/48`, `narrative_stale == []`, `missing == []` (preserve operator toggles `delta_exec_enabled`, `mt5_exec_enabled`).
3. `GET http://127.0.0.1:9222/json/list` → **zero** stray automation tabs outside permanent set (`localhost:3058`, `txUEEkvT`, `vJPv8Gt3`, `IOrW8ObS`, `HZngHpOo`, `coinglass.com/inflow-outflow`, `coinglass.com/spot-inflow-outflow`; leave user-opened tabs untouched).

---

## 6. Stage D — Running & Closed Trades Setup Audit (`audit_running_trades_3058.py`)

Mandatory on every 4H wake-up:
1. Run `python scripts/audit_running_trades_3058.py`.
2. Verifies **every open & recent closed trade** across `:3058` DB, live Delta Exchange India, and live MT5:
   - Setup compliance: `ModZ > 3.0`, `TP_R == 6.0` (legacy `12-19` `3.0R` flagged as warning), narrative alignment (warns on post-entry flips to `MIXED` / opposed).
   - Delta execution safety: `100%` resting `reduce_only` `stop_loss_order`, `stop_trigger_method == 'mark_price'`, **`0` `LIQ_BEFORE_SL`**, `CHAND_3.25ATR` (`+0.35R` floor at `>=2.0R`) lock matches `max_r`, no unbackfilled `CLOSED_ON_VENUE` gaps.
   - MT5 execution safety: cushioned `server_sl > 0`, `risk_usd <= $45` (target `[$20, $25]` or min-lot under `1%` equity; Delta `₹60–₹70`/trade), `0` naked positions, `trade_allowed`, broker clock offset.
   - Exits `0` (`AUDIT_OK`) or `1` (`AUDIT_FAIL` — surface violations immediately and never silence them!).

---

## 7. Stage E — Capital & Fund Allocation Optimization (`capital_allocator_3058.py`)

Mandatory on every 4H wake-up (read-only advisory + deployment plan; never auto-closes manual `magic=0` MT5 orders or silently raises hard risk caps):
1. Run `python scripts/capital_allocator_3058.py` (or `--json` for structured reads).
2. Audits and reports:
   - **Delta Exchange India**: wallet balance, locked margin, utilization %, free-margin headroom (alerts `< $2.00`), unrealized PnL, Return-on-Margin (`RoM%`), `RISK_FREE` locked winners vs `INITIAL` unhedged SL risk.
   - **MT5**: equity, `1%` equity cap, total open SL risk split between managed bot orders vs manual `magic=0`, remaining headroom (`$`).
   - **Factor-Bucket & Twin Concentration**: flags duplicate proxy exposure (`GOLD: XAU+PAXG`, `OIL: CL+BZ`) and any bucket `> 35%` of venue margin or MT5 cap.
   - **Top-Ranked Capital Deployment Queue**: ranks narrative-aligned eligible assets from `backtest_summary.json` by OOS risk-adjusted expectancy (`eff_score`), showing exact binding constraints (`WAIT_FREE_MARGIN`, `BLOCKED_TWIN`, `WAIT_RISK_HEADROOM`, `OPEN_SAME`, `ELIGIBLE`).
   - **Actionable Recommendations**: highlights where trapped or duplicate margin should be consolidated on exit/operator trim so capital rotates into highest-expected-return uncorrelated setups.

---

## 8. Stage F — Proactive Critical-Thinking & `/brainstorming` Postmortem (`forensic_stage_f_3058.py`)

Mandatory on **every** 4H wake-up — **NEVER stop at `AUDIT_OK: 0 violations`**. Operational compliance is not economic edge.
1. Run `python scripts/forensic_stage_f_3058.py`.
2. Explicitly read `RED_FLAGS` and `BRAINSTORM_PROMPTS`, challenge the current setup as a skeptical principal owner (not a checklist robot), and report plainly:
   - **Real-money bleeding attribution**: MT5 split into `3058_GUI_BOT` (matched by `venue_pos_id` / `CG3058`) vs `3057_OLD_BOT` vs `MANUAL_NO_CMT`, plus naked `SL=0.0` pending limits.
   - **Venue sizing skew**: `MT5 / Delta` mean dollar risk multiple (`flatR` vs `weightedR` vs USD).
   - **Excl-top-day robustness**: does profit survive removing the single best macro-drop day (`SINGLE_DAY_DEPENDENT`)?
   - **Asset/cluster bleed & live validation**: `0/N` live streaks (e.g., `GOLD_CLUSTER_0W`), `UNBACKTESTED_LIVE` (`maker=None`), and `NEG_90D_LIVE` (`oos<=0` or `maker<=0`).
   - **Giveback & regime clashes**: open positions peaking `+1.0..1.49R` and giving back, `CT_LONG_DRY` vs core short divergences, `SL_OVERRUN` slippage, and live `5m` vs `30m` BOS tracker.
3. Whenever **any** `RED_FLAG` fires, proactively **brainstorm 2–3 concrete fix approaches with tradeoffs** and recommend one in the wake report (read-only: never silently mutate operator-owned live KV toggles without approval, and always surface structural code bugs immediately instead of waiting for the user to ask!).

---

## 9. Dynamic Event-Driven Scheduling (Alongside `0 */4 * * *`)

Every wake-up inspects `ff_cal_high_med` in `historical_data/coinglass_macro/deep_4h_digest.json` (or live ForexFactory calendar if `ff_cal_high_med` was empty) and schedules **one-shot event wake timers** whenever a `HIGH`-impact macro event falls inside the next `8` hours:
- **`T-15m` pre-event wake**: run Stage D + Stage E to confirm active stops, `RISK_FREE` locks, and exposure ahead of volatility.
- **`T+15m` post-event wake**: pull actual vs forecast/previous, verify post-news fills/stops/overrides (`DELTA_RISK_OVERRIDDEN`, `MT5_RISK_OVERRIDDEN`, `MT5_CAP_BYPASSED`), and trigger an immediate narrative refresh (Stages A–C) if the surprise shifts macro regime or BTC moves `> 2%`.
