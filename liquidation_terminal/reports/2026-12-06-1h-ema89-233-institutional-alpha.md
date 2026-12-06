# Institutional Quantitative Strategy & Local-Terminal Engineering Report
**Date:** 2026-12-06  
**Scope:** End-to-End Local Terminal Reliability Fixes + 6-Year (`2021–2026`) Walk-Forward Validated **1H EMA 89 & 1H EMA 233** Multi-Sleeve Alpha Suite

---

## 1. Local Terminal Diagnostic & Root-Cause Fixes

1. **`/api/liq/institutional-flows` Chain Provider Resilience (`liquidation_terminal/server/institutional_flows.py` & `ui/src/components/InstitutionalFlowsPanel.tsx`)**
   - **Root Cause:** Single-endpoint calls to `mempool.space/api` timed out or rate-limited locally (`HTTP 502` / `429`), surfacing a sticky error in `.api-health-banner`.
   - **Fix:** Added multi-provider Esplora failover (`mempool.space/api` → `blockstream.info/api` → `mempool.emzy.de/api`) inside `_json(path)` and cleared `/api/liq/institutional-flows` transport health when unmounting or selecting reference-only entries.

2. **Multi-Venue Kline & Trend Fallback (`liquidation_terminal/server/inhouse_liq_engine.py` & `inhouse_liq_server.py`)**
   - **Root Cause:** `fetch_binance_klines` failed for non-Binance perps (`CRCL` on Hyperliquid `xyz:CRCL`, `WIF`/`PEPE` 1000x naming mismatches, or Binance `429` bursts), causing `/api/liq/spike-feed` to fail (`7 off` in the scanner header). In addition, `7d` of `15m` candles only resampled to `168` `1H` bars (`< 233` bars required for `1H EMA 233`).
   - **Fix:** Added automatic multi-venue kline fallback (`Binance FAPI` → `Binance Vision` → `OKX SWAP` → `Hyperliquid candleSnapshot` incl. `xyz:` TradFi perps) and upgraded `/api/liq/spike-feed` + `_get_htf_bos_context` to deliver `320` closed `1H` OHLCV `trendCandles`.

3. **Canonical `historical_data/` Parquet Layout Integration**
   - **Root Cause:** Legacy flat path lookups (`{SYM}_klines_1m.parquet`, `{SYM}_aggtrades_1m.parquet`, `{SYM}_metrics_5m.parquet`) missed the reorganized `historical_data/{derived,raw}/...` layout.
   - **Fix:** Wired `historical_data.paths` (`klines_path`, `orderflow_tf_path`, `agg_tail_path`, `metrics_full_path`, `metrics_tail_path`, `funding_path`, `list_agg_tail_symbols`) across `inhouse_liq_engine.py`, `inhouse_fp_signals.py`, `engine/{liq_fp_live_engine,orderflow_liq_db,liq_fp_ml,synth_liq_orderflow}.py`, and `scripts/reproduce_p3_oos.py`.

---

## 2. Mandatory HTF Structural Law: `1H EMA 89 & 1H EMA 233`

Every live trade sleeve in `liquidation_terminal` (`LQB`, `LQR`, `KRJ`, `OFB`, and the 97-market background scanner) enforces causal **1H EMA 89 & 1H EMA 233** stack alignment on closed bars (`1H Close > 1H EMA 89 >= 1H EMA 233` for longs; `1H Close < 1H EMA 89 <= 1H EMA 233` for shorts, plus macro `4H EMA 233` non-contradiction when available). Counter-trend 1H fades (`COUNTER_1H`) have been retired and replaced by **1H EMA 89/233-aligned** `TREND_LIQ_1H` and `OFB_DON48_1H`.

### Why Resting Limit Pullback Entries Were Rejected
Walk-forward testing across 12 assets (`2021–2026`, conservative intrabar SL-first execution) proved that resting limit retests suffer severe adverse selection (`-0.041R` IS / `-0.092R` OOS at `16 bps` RT): real trend continuations run away unfilled while structural breakdowns fill the limit order on the way to the stop. All three production sleeves therefore use **confirmed bar-close triggers** with structural `max(2.5 × 1H ATR, 1.4%)` risk and convex `Chandelier` trailing exits.

---

## 3. 6-Year Walk-Forward Validation (`2021-01-01` → `2026-12-05`, 12 Liquid Perps)

- **Universe (12 Assets):** `BTC`, `ETH`, `SOL`, `BNB`, `XRP`, `DOGE`, `ADA`, `AVAX`, `LINK`, `AAVE`, `ZEC`, `XAU`
- **Split:** In-Sample `2021-01-01` – `2024-12-31` (`4.00y`) · Out-of-Sample `2025-01-01` – `2026-12-05` (`1.93y`)
- **Friction:** `16 bps` round-trip baseline (`24 bps` round-trip stress test)

### Individual Sleeve Performance (`16 bps` Round-Trip Net Cost)

| Sleeve | Split | Trades (`N`) | Win Rate | Net Exp (`R`) | Total Net `R` | Profit Factor | Ann. Sharpe | Newey-West `t` (`p`) | DSR | Asset Breadth |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`LQB` (`LQB_Squeeze_Reclaim`)** | IS `2021–2024` | 1,717 | 28.95% | `+0.0273R` | `+46.96R` | 1.045 | 0.25 | `0.48` | — | `8/11` |
| **`LQB` (`LQB_Squeeze_Reclaim`)** | **OOS `2025–2026`** | **901** | **32.96%** | **`+0.3001R`** | **`+270.35R`** | **1.514** | **2.34** | **`2.31` (`0.0104`)** | **0.9711** | **`11/12`** |
| **`KRJ` (`KRJ_EMA89_233_Shelf`)** | IS `2021–2024` | 1,495 | 32.37% | `+0.0760R` | `+113.62R` | 1.129 | 0.65 | `1.07` | — | `8/11` |
| **`KRJ` (`KRJ_EMA89_233_Shelf`)** | **OOS `2025–2026`** | **806** | **31.39%** | **`+0.1545R`** | **`+124.55R`** | **1.249** | **1.20** | **`1.29` (`0.0987`)** | **0.5112** | **`9/11`** |
| **`OFB` (`OFB_Donchian48_Orderflow`)** | IS `2021–2024` | 1,406 | 29.73% | `+0.1239R` | `+174.20R` | 1.194 | 1.02 | `1.59` | — | `10/11` |
| **`OFB` (`OFB_Donchian48_Orderflow`)** | **OOS `2025–2026`** | **903** | **33.00%** | **`+0.2736R`** | **`+247.10R`** | **1.461** | **2.32** | **`2.11` (`0.0175`)** | **0.9593** | **`12/12` (100%)** |

### Governed 3-Sleeve Institutional Portfolio (`max 5 concurrent`, `max 1/symbol`)

- **Daily PnL Cross-Sleeve Correlations:** `LQB × OFB = 0.348`, `KRJ × OFB = 0.371`, `LQB × KRJ = 0.504`
- **In-Sample (`2021–2024`, `16 bps`):** `N = 2,239`, `Exp = +0.1253R` (`+280.44R`), `PF = 1.207`, `Sharpe = 1.31`, `t_HAC = 2.00` (`p = 0.0229`), `9/11` assets positive
- **Out-of-Sample (`2025–2026`, `16 bps`):** `N = 1,206`, `Exp = +0.1844R` (`+222.35R`), `PF = 1.299`, `Sharpe = 1.70`, `t_HAC = 1.71` (`p = 0.0437`), `11/12` assets positive
- **Full 6-Year (`2021–2026`, `16 bps`):** `N = 3,445`, `Exp = +0.1459R` (**`+502.78R`**), `PF = 1.240`, `Sharpe = 1.45`, **`t_HAC = 2.63` (`p = 0.0043`)**, **`DSR = 0.9774`**
- **harsh `24 bps` Stress Test (`Full 6Y`):** `N = 3,445`, **`+398.71R`** (`IS +215.73R`, `OOS +182.97R`, `10/12` OOS assets positive, `t_HAC = 2.08`, `p = 0.0186`, `DSR = 0.8688`)
- **6 / 6 Profitable Calendar Years (`16 bps`):**
  - `2021` (Bull): `+145.91R` (`PF 1.576`)
  - `2022` (Crypto Winter Bear): `+64.33R` (`PF 1.186`)
  - `2023` (Low-Vol Chop / Recovery): `+18.88R` (`PF 1.050`)
  - `2024` (ETF Trend Expansion): `+51.33R` (`PF 1.138`)
  - `2025` (OOS Year 1): `+146.57R` (`PF 1.377`)
  - `2026` (OOS Year 2 YTD): `+75.77R` (`PF 1.213`)
