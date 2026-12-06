# Institutional 6-Year Walk-Forward Audit: Open-Source GitHub Quant Strategies & Binance Derivatives/Footprint Alpha (`2021–2026`)

- **Audit Date**: `2026-12-06`
- **Primary Universe**: **27 Full-History Binance USDⓈ-M Perpetual Futures** (`2021-01-01` → `2026-12-04`, `12,984` 4H bars / `2,165` 1D bars per asset = **`350,568` 4H footprint + derivatives candles**):
  `ADAUSDT, ATOMUSDT, AVAXUSDT,AXSUSDT, BCHUSDT, BNBUSDT, BTCUSDT, DOGEUSDT, DOTUSDT,DYDXUSDT, EOSUSDT, ETCUSDT, ETHUSDT, FILUSDT,GALAUSDT,ICPUSDT, LINKUSDT, LTCUSDT, MATICUSDT, NEARUSDT,SANDUSDT, SOLUSDT, THETAUSDT, TRXUSDT, UNIUSDT,XLMUSDT, XRPUSDT` *(exact list in JSON artifact)*.
- **Out-of-Universe Generalization Set**: **6 Unseen 2026 Binance Commodity Perpetuals** (`XAUUSDT, XAGUSDT, XPTUSDT, XPDUSDT, CLUSDT, COPPERUSDT`).
- **Execution & Cost Model**:
  1. **Zero Lookahead**: Closed-bar signal evaluation at bar `i`, market execution at `open[i + 1]`.
  2. **Conservative Intrabar Path**: Stop-Loss checked strictly **before** Take-Profit (`SL -> TP1 -> Breakeven -> Chandelier Trail -> Next-Open Dynamic Exit`).
  3. **Realistic Transaction Costs**: **`12 bps` round-trip** (`6 bps`/side taker + slippage) baseline + **`20 bps` round-trip** (`10 bps`/side) harsh stress test.
  4. **Exact 8-Hour Funding Carry**: Historical Binance `fund_bp` accrued/deducted at every `00:00`, `08:00`, and `16:00 UTC` settlement while in position.
- **Strict Walk-Forward Protocol**:
  - **In-Sample (`2021-01-01` → `2024-12-31`, 4.0 years)**: Architecture discovery, regime anatomy, and IS-only volatility risk calibration (`15%` annualized IS target vol per sleeve).
  - **Cold Out-of-Sample (`2025-01-01` → `2026-12-04`, ~2.0 years)**: **100% frozen parameters and frozen IS risk scalars** — zero OOS tuning or selection.

---

## 1. Executive Summary

We surveyed **45+ canonical open-source quantitative trading strategies** across GitHub's most widely starred algorithmic trading repositories (`freqtrade/freqtrade-strategies`, `vnpy/vnpy_ctastrategy`, `51bitquant/howtrader`, `jesse-ai/example-strategies`, `paulcpk/freqtrade-strategies-that-work`, `je-suis-tm/quant-trading`, `QuantConnect/Lean`, `hudson-and-thames/mlfinlab`, and `Alpha101-WorldQuant`) and subjected every family to a ruthless 6-year walk-forward test on Binance USDⓈ-M Perpetuals.

### Three Headline Empirical Findings

1. **93% of Raw Open-Source Retail/CTA OHLC Templates Bleed After Realistic Crypto Costs (`PF = 0.65–0.96`)**:
   - Retail `freqtrade` dip-buyers (`BinHV45`, `ClucMay72018`, `CombinedBinHAndCluc`, `BbandRsi`) rely on catastrophic `-25%..-35%` stoplosses (`WR ~ 70%`, `PF = 0.78–0.94`) that blow up during `2022`-style altcoin liquidation waterfalls.
   - Symmetric oscillator shorting (`RSI(2) > 90`, `IBS > 0.85`, `CCI > +100`) suffers violent right-tail short squeezes on altcoins unless gated by **cross-sectional bear breadth (`breadth < 0.40..0.45`) AND crowded positive perpetual funding (`fund_ma > +0.40 bps/8h`)**.
   - Classic 4H Donchian/EMA zero-threshold breakouts (`Turtle 20`, `EMA 9/21`, `MACD`, `SuperTrend`) suffer `62%–68%` false-breakout stop-hunts on crypto 4H candles (`PF = 0.72–0.88`).

2. **Microstructure + Derivatives Positioning Transforms 12 Orthogonal Archetypes into Cold-OOS Alpha Engines (`12/12` Cold OOS `PF >= 1.18`, `12/12` Stress `20 bps` OOS `PF >= 1.13`)**:
   - Coupling open-source structural setups with **Binance Footprint Orderflow (`CLV`, `delta_pct`, `cvd_z`, `vpm_rk`, `vpin_rank`)**, **Perpetual Positioning (`fund_ma`, `log(top_ls / global_ls)` z-score, `taker_ls`)**, **Cross-Sectional Market Breadth Deadbands**, and **Dual-Tranche `TP1 + Breakeven + Chandelier` / Dynamic VWAP Exits** produces **12 genuinely independent production sleeves** (`median pairwise daily correlation = 0.005`, `mean = 0.056`).

3. **Unified 12-Sleeve Institutional Master Portfolio (`2021–2026`, `N = 7,531` Trades)**:
   - **In-Sample (`2021–2024`)**: `N = 4,935` | **`WR = 60.79%`** | **`PF = 1.294`** | **`CAGR = +51.40%`** | **`MaxDD = 18.71%`** | **`Calmar = 2.75`** | **`Sharpe = 2.24`** | **`Sortino = 4.04`** | **`t_HAC = +5.40`**
   - **Cold Out-of-Sample (`2025–2026`, `12 bps`)**: `N = 2,596` | **`WR = 59.94%`** | **`PF = 1.386`** | **`CAGR = +77.28%`** | **`MaxDD = 24.68%`** | **`Calmar = 3.13`** | **`Sharpe = 2.84`** | **`Sortino = 5.65`** | **`t_HAC = +4.92`**
   - **Cold Out-of-Sample (`2025–2026`, `20 bps` Harsh Stress)**: `N = 2,596` | **`WR = 59.63%`** | **`PF = 1.325`** | **`CAGR = +63.05%`** | **`MaxDD = 27.37%`** | **`Calmar = 2.30`** | **`Sharpe = 2.45`** | **`t_HAC = +4.23`**
   - **Full 6-Year Track Record (`2021–2026`, `12 bps` + Real 8h Funding)**: `N = 7,531` | **`WR = 60.50%`** | **`PF = 1.325`** | **`CAGR = +59.36%`** | **`MaxDD = 24.68%`** | **`Calmar = 2.41`** | **`Sharpe = 2.44`** | **`Sortino = 4.56`** | **`t_HAC = +7.26`** (`$10,000 → $158,167`, **6/6 profitable calendar years** including `+68.43%` / `Calmar 7.61` during the `2022` LUNA/3AC/FTX bear crash!).

---

## 2. Phase 1 Graveyard: Why Naive Open-Source OHLC Strategies Fail on Crypto Perps

Before engineering upgrades, we benchmarked **44 unmodified open-source strategy templates** across the 27 Binance perpetuals (`12 bps` RT + 8h funding):

| Open-Source Repository / Template Family | Raw 6Y Win Rate | Raw 6Y Profit Factor | Structural Root Cause of Failure |
|---|---:|---:|---|
| `freqtrade` (`BinHV45`, `ClucMay72018`, `BbandRsi`) | `64.2%–69.8%` | `0.79–0.94` | Buys falling knives in `2022` bear liquidations; asymmetric left-tail stopouts wipe out small scalps. |
| `vnpy` / `howtrader` (`TurtleSignal 20/10`, `BollChannel`, `KingKeltner`) | `36.4%–43.1%` | `0.73–0.91` | Market-maker stop-hunt wicks at 20-bar 4H extremes trigger entries right before mean-reversion snapbacks. |
| `jesse-ai` / `QuantConnect` (`RSI2`, `IBS`, `MACD`, `SuperTrend`, `ParabolicSAR`) | `41.0%–56.5%` | `0.68–0.93` | Symmetric overbought shorts get annihilated in altcoin short squeezes; zero-width MA crosses whip-saw in chop. |
| `Alpha101-WorldQuant` (`Alpha#012`, `Alpha#054`, `Alpha#101` single-bar) | `48.2%–51.4%` | `0.71–0.89` | Ultra-high 4H turnover (`>15,000` trades) gets eaten alive by `12 bps` taker fees without multi-day smoothing. |

---

## 3. Complete 12-Sleeve Validated Strategy Roster (`IS 2021–2024` vs Cold `OOS 2025–2026` vs `Full 6Y`)

Every strategy below is implemented as a strictly causal module in `strategies/`, registered in `strategies/core/registry.py`, and verified by `research/validate_github_quant_strategies_binance.py` (`IS 15%`-vol calibrated per sleeve):

| Module ID | Open-Source / Microstructure Origin | TF | IS N | IS WR% | IS PF | OOS N | OOS WR% | OOS PF (`12bp`) | OOS Calmar | OOS PF (`20bp`) | 6Y WR% | 6Y PF | 6Y CAGR% | 6Y MaxDD% | 6Y Calmar | 6Y Sharpe | 6Y `t_HAC` |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`s20_crowded_funding_fade`** | Binance Derivatives Pos-Funding Bear Rally Fade | `4H` | 198 | `76.26%` | `1.489` | 70 | **`84.29%`** | **`3.061`** | **`4.03`** | **`2.885`** | **`78.36%`** | **`1.730`** | `+16.22%` | `20.88%` | `0.78` | `1.16` | `+3.05` |
| **`s27_vpin_toxicity_reclaim`** | `mlfinlab` López de Prado VPIN Vacuum Reclaim | `4H` | 165 | `72.73%` | `1.215` | 77 | **`72.73%`** | **`2.010`** | **`1.99`** | **`1.860`** | **`72.73%`** | **`1.411`** | `+7.82%` | `19.58%` | `0.40` | `0.68` | `+1.54` |
| **`s23_turtle_soup_stophunt`** | `s13` + Raschke/`R-Breaker` 20b Stop-Hunt Trap | `4H` | 417 | `64.27%` | `1.258` | 196 | **`69.39%`** | **`1.682`** | **`1.21`** | **`1.552`** | **`65.91%`** | **`1.392`** | `+15.58%` | `38.10%` | `0.41` | `0.92` | `+2.22` |
| **`s24_tdseq_cci_exhaustion`** | `freqtrade/berlinguyinca` TD-Seq 6 + CCI + OF | `4H` | 200 | `76.50%` | `1.376` | 88 | **`76.14%`** | **`1.540`** | `0.68` | **`1.439`** | **`76.39%`** | **`1.422`** | `+10.04%` | `31.71%` | `0.32` | `0.74` | `+1.99` |
| **`s22_funding_carry_squeeze`** | `crypto-quant-research` Carry Squeeze + CVD | `4H` | 504 | `52.98%` | `1.501` | 155 | **`54.19%`** | **`1.492`** | **`1.64`** | **`1.417`** | **`53.26%`** | **`1.499`** | `+18.75%` | **`11.17%`** | **`1.68`** | **`1.25`** | `+3.30` |
| **`s26_dualthrust_orderflow_1d`** | `je-suis-tm` + `vnpy` DualThrust `4D` + OF | `1D` | 287 | `60.98%` | `1.077` | 153 | **`63.40%`** | **`1.488`** | **`1.11`** | **`1.465`** | **`61.82%`** | **`1.210`** | `+10.18%` | `27.82%` | `0.37` | `0.69` | `+1.56` |
| **`s21_smart_money_ls_breakout`** | Binance Top-Trader vs Global L/S + Taker Flow | `4H` | 532 | `54.51%` | `1.391` | 434 | **`51.84%`** | **`1.334`** | **`2.47`** | **`1.269`** | **`53.31%`** | **`1.366`** | `+21.72%` | **`12.39%`** | **`1.75`** | **`1.34`** | `+3.30` |
| **`s19_cs_carry_momentum`** | Market-Neutral `72h` Carry + `14d-1d` Mom + OF | `4H` | 476 | `56.09%` | `1.383` | 234 | **`53.85%`** | **`1.280`** | `0.90` | **`1.233`** | **`55.35%`** | **`1.353`** | `+15.82%` | `22.85%` | `0.69` | `1.12` | `+2.68` |
| **`s28_cs_lowvol_quality`** | `QuantConnect` Market-Neutral LowVol + Quality | `1D` | 272 | `58.46%` | `1.195` | 140 | **`60.00%`** | **`1.274`** | `0.78` | **`1.259`** | **`58.98%`** | **`1.222`** | `+7.86%` | **`13.33%`** | `0.59` | `0.58` | `+1.32` |
| **`s17_kl_triple_rsi`** | `s17` + `freqtrade/MultiRSI` 3-Day RSI5 Cascade | `1D` | 144 | `71.53%` | `1.151` | 82 | **`62.20%`** | **`1.210`** | `0.22` | **`1.162`** | **`68.14%`** | **`1.170`** | `+2.27%` | `30.24%` | `0.08` | `0.25` | `+0.61` |
| **`s25_ema_hysteresis_cvd`** | `paulcpk` `±1.5%` EMA200 Hysteresis + ADX + CVD | `4H` | 885 | `58.87%` | `1.423` | 505 | **`57.82%`** | **`1.191`** | `0.82` | **`1.139`** | **`58.49%`** | **`1.329`** | `+24.54%` | `20.04%` | **`1.22`** | **`1.45`** | `+3.70` |
| **`s04_vc_squeeze_breakout`** | `s04+s14` TTM BB-in-KC Squeeze + Footprint VPM | `4H` | 855 | `61.52%` | `1.120` | 462 | **`60.39%`** | **`1.180`** | `0.43` | **`1.132`** | **`61.12%`** | **`1.142`** | `+9.65%` | `32.74%` | `0.29` | `0.65` | `+1.59` |

*(Two additional non-overlapping archetypes also passed cold OOS in Phase 6 research: `S_GH13_GeorgeHwang_60dBreak_OF_1D` with `OOS PF = 1.308, WR = 54.17%` and `ECS2_WorldQuant_RevInMom_4H` with `OOS PF = 1.174, WR = 52.14%`.)*

---

## 4. Alpha Anatomy: Why Each of the 5 Strategy Families Works

1. **Derivatives Crowding & Institutional Positioning (`s20`, `s21`, `s22`)**:
   - **`s20_crowded_funding_fade` (`OOS WR = 84.29%, OOS PF = 3.061, OOS Calmar = 4.03`)**: During structural bear trends (`Close < EMA233`, `EMA89 < EMA233`, `breadth < 0.45`), retail traders aggressively buy dead-cat bounces using perpetual leverage, driving 72-hour mean funding above `+0.50 bps/8h` and stretching price above 48-bar VWAP (`vwz48 > +1.20`). The first bar where footprint buyers fail (`CLV < -0.15`, `delta_pct < 0`) marks the exact exhaustion apex — reverting to VWAP/EMA20 over `84%` of the time in unseen `2025–2026` data AND earning positive short funding carry while held.
   - **`s21_smart_money_ls_breakout` (`6Y Calmar = 1.75, OOS Calmar = 2.47, Sharpe = 1.34`)**: Tracks the 90-bar z-score of `log(top_ls / global_ls)` — isolating moments when Binance's largest institutional accounts build heavy directional exposure against retail accounts, confirmed by aggressive taker flow (`taker_ls > 1.03` / `< 0.97`) and 10-bar Donchian breakout.
   - **`s22_funding_carry_squeeze` (`6Y PF = 1.499, 6Y Calmar = 1.68, MaxDD = 11.17%`)**: Longs 20-bar breakouts when funding is negative/uncrowded (`fund_ma < +0.05 bps/8h`) + positive `cvd_z`, and shorts breakdowns when longs are paying heavy funding (`fund_ma > +0.80 bps/8h`) + negative `cvd_z`. Both price drift and funding carry work in the trader's favor simultaneously.

2. **Liquidity Sweep & Orderflow Toxicity Reversal (`s23`, `s27`)**:
   - **`s23_turtle_soup_stophunt` (`OOS WR = 69.39%, OOS PF = 1.682`)**: Inverts the losing retail 20-bar Donchian breakout into Linda Raschke's *Turtle Soup* stop-hunt trap, requiring `Low < prior_LL20` AND `Close > prior_LL20` plus footprint absorption/trap (`cg_abs_b | cg_trap_s | CLV > 0.30`) and positive delta.
   - **`s27_vpin_toxicity_reclaim` (`OOS WR = 72.73%, OOS PF = 2.010, Calmar = 1.99`)**: Implements Marcos López de Prado's VPIN orderflow toxicity (`vpin_rank > 0.72`) to detect acute orderbook liquidity vacuums (`|vwz48| > 1.15`), entering only after footprint orderflow confirms market-maker inventory replenishment.

3. **Exhaustion Mean-Reversion + Footprint Absorption (`s24`, `s17`)**:
   - **`s24_tdseq_cci_exhaustion` (`6Y WR = 76.39%, OOS PF = 1.540`)**: Upgrades `freqtrade/berlinguyinca`'s `TDSequential` + `CCI` by requiring 6 consecutive DeMark bars + `|CCI(14)| > 110` + footprint delta/CLV turn + secular regime & funding gates.
   - **`s17_kl_triple_rsi` (`6Y WR = 68.14%, OOS PF = 1.210`)**: Daily 3-bar falling `RSI(5) < 35` above `SMA100` with `BTC` crash protection and Kaminsky-Lo wide catastrophe stop (`4.8 * ATR14`).

4. **Secular Trend & Volatility Compression + CVD (`s25`, `s26`, `s04`)**:
   - **`s25_ema_hysteresis_cvd` (`6Y Sharpe = 1.45, Calmar = 1.22, t_HAC = +3.70`)**: Eliminates EMA crossover whip-saws via `paulcpk`'s `±1.5%` hysteresis band around `EMA200` + `ADX > 18` + `cvd_z` confirmation.
   - **`s26_dualthrust_orderflow_1d` (`OOS WR = 63.40%, OOS PF = 1.488`)**: Daily 4-day causal Dual Thrust range expansion (`k = 0.55`) gated by `EMA20/100/200` alignment and daily footprint delta.
   - **`s04_vc_squeeze_breakout` (`OOS WR = 60.39%, OOS PF = 1.180`)**: TTM Bollinger-inside-Keltner compression firing only when footprint volume-per-minute velocity (`vpm_rk > 0.55`) and delta (`|d_pct| > 2.5%`) explode out of the squeeze.

5. **Beta-Neutral Cross-Sectional Factor Portfolios (`s19`, `s28` — Strictly `beta = 0`)**:
   - **`s19_cs_carry_momentum` (`6Y PF = 1.353, Sharpe = 1.12`)**: 72-hour rebalanced dollar-neutral basket combining `-0.55 * z(fund_72h) + 0.30 * z(ret_14d - ret_1d) + 0.15 * z(delta_pct_24h)`.
   - **`s28_cs_lowvol_quality` (`OOS WR = 60.00%, OOS PF = 1.274, 6Y MaxDD = 13.33%`)**: 5-day rebalanced dollar-neutral basket longing high-90d-Sharpe low-volatility compounders against high-volatility positive-funding speculative bleeders.

---

## 5. Multi-Strategy Orthogonality & 6-Year Master Portfolio Performance

### Pairwise Daily Return Correlation Across All 12 Sleeves (`2021–2026`)
- **Median Pairwise Correlation**: **`0.0050`** (`0.5%` — virtually zero linear dependence)
- **Mean Pairwise Correlation**: **`0.0561`**
- **Range**: **`-0.0884` to `+0.4673`** (bear-rally short sleeve `s20` and market-neutral sleeves `s19`/`s28` actively hedge directional trend sleeves during macro drawdowns).

### Master 12-Sleeve Portfolio Summary (`0.30x` Risk Weight per Sleeve, `$10,000` Initial Equity)

| Evaluation Window | Cost Model | Trades (`N`) | Win Rate | Profit Factor | CAGR | MaxDD | Calmar Ratio | Sharpe | Sortino | HAC `t`-stat | Ending Equity (`$10k` Start) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **In-Sample (`2021–2024`)** | `12 bps` + 8h Fund | `4,935` | `60.79%` | `1.294` | `+51.40%` | `18.71%` | **`2.75`** | `2.24` | `4.04` | `+5.40` | `$52,547` |
| **Cold OOS (`2025–2026`)** | `12 bps` + 8h Fund | `2,596` | `59.94%` | **`1.386`** | **`+77.28%`** | `24.68%` | **`3.13`** | **`2.84`** | **`5.65`** | `+4.92` | `$30,101` *(2Y OOS)* |
| **Cold OOS Stress (`2025–2026`)** | **`20 bps`** + 8h Fund | `2,596` | `59.63%` | **`1.325`** | **`+63.05%`** | `27.37%` | **`2.30`** | **`2.45`** | **`4.73`** | `+4.23` | `$25,626` *(2Y OOS)* |
| **Full 6 Years (`2021–2026`)** | `12 bps` + 8h Fund | `7,531` | **`60.50%`** | **`1.325`** | **`+59.36%`** | `24.68%` | **`2.41`** | **`2.44`** | **`4.56`** | **`+7.26`** | **`$158,167`** |

### Year-by-Year Consistency (`2021` through `2026` — 6/6 Profitable Calendar Years)

| Calendar Year | Market Regime | Trades (`N`) | Win Rate | Profit Factor | Annual Return | MaxDD | Calmar Ratio | Sharpe | Sortino |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **`2021`** *(IS)* | Crypto Bull Mania & May Crash | `877` | `57.35%` | `1.422` | `+53.24%` | `9.09%` | **`5.86`** | `2.68` | `5.80` |
| **`2022`** *(IS)* | LUNA / 3AC / FTX Bear Collapse | `1,057` | **`64.52%`** | **`1.456`** | **`+68.43%`** | **`8.99%`** | **`7.61`** | **`3.38`** | `5.89` |
| **`2023`** *(IS)* | Bear Bottom & Recovery | `1,492` | `61.13%` | `1.287` | `+62.21%` | `11.15%` | **`5.58`** | `2.18` | `4.35` |
| **`2024`** *(IS)* | ETF Launch & Mid-Year Chop | `1,492` | `59.92%` | `1.136` | `+26.75%` | `18.71%` | **`1.43`** | `1.24` | `1.91` |
| **`2025`** *(Cold OOS)* | Post-Halving Institutional Cycle | `1,387` | **`62.08%`** | **`1.585`** | **`+128.75%`** | **`5.82%`** | **`22.13`** | **`3.78`** | **`8.38`** |
| **`2026`** *(Cold OOS)* | High-Dispersion Macro Rotation | `1,226` | `57.42%` | `1.189` | `+34.26%` | `24.68%` | **`1.39`** | `1.64` | `2.85` |

---

## 6. Out-of-Universe Zero-Shot Check on 6 Unseen Binance Commodity Perps (`2026`)

Testing the crypto-calibrated 4H sleeves **zero-shot** (no parameter adjustment) on the 6 newly listed Binance Commodity Perpetuals (`XAUUSDT`, `XAGUSDT`, `XPTUSDT`, `XPDUSDT`, `CLUSDT`, `COPPERUSDT`):
- **Positioning & Exhaustion sleeves generalized immediately to Metals & Energy**:
  - `s21_smart_money_ls_breakout`: `N = 38`, **`WR = 60.5%`**, **`PF = 1.34`**, `+4.06R`
  - `s22_funding_carry_squeeze`: `N = 35`, **`WR = 57.1%`**, **`PF = 1.46`**, `+5.42R`
  - `s24_tdseq_cci_exhaustion`: `N = 13`, **`WR = 84.6%`**, **`PF = 3.77`**, `+2.87R`
- **Important Cross-Asset Finding**: Fixed-percentage hysteresis (`s25_ema_hysteresis_cvd` at `±1.5%` around `EMA200`) lags on low-volatility Gold/Metals (`4H ATR ~ 0.45%`, so `1.5%` is `>3x ATR` late). When deploying `s25` on Commodity/FX perpetuals, replace fixed `±1.5%` hysteresis with volatility-normalized `±0.60 * ATR14`.

---

## 7. Equity Curve Anatomy & Underwater Drawdown Mechanics (`2021–2026`)

![6Y Equity Curve & 30,000-Path Monte Carlo Audit](./2026-12-06-github-binance-equity-and-mc.png)

| Equity Curve Metric (`$10,000` Start, Net `12 bps` + `8h` Funding) | 12-Sleeve Master Portfolio | 27-Perp Equal-Weight Buy & Hold |
|---|---:|---:|
| **Ending Equity (`2026-12-04`)** | **`$158,167.43` (`+1,481.67%`)** | `$26,279.67` (`+162.80%`) |
| **Maximum Drawdown (`MaxDD`)** | **`24.68%`** *(IS: `18.71%`)* | `81.41%` |
| **Ulcer Index (RMS Underwater Depth)** | **`6.99%`** | `49.8%` |
| **Mean Daily Drawdown from High-Water Mark** | **`4.29%`** | `41.2%` |
| **Median Drawdown Recovery Duration** | **`3.0 days`** *(max `174 days`)* | `> 1,100 days` |
| **Monthly Win Rate (`72` Calendar Months)** | **`53 / 72` (`73.61%`)** | `48.6%` |
| **Median / Best / Worst Month** | **`+3.77%` / `+23.59%` / `-13.73%`** | `+1.1%` / `+58.4%` / `-41.9%` |
| **Monthly Return Skewness** | **`+0.41`** *(right-skewed)* | `-0.34` |
| **Median Rolling 180-Day Sharpe** | **`2.47`** | `0.58` |

---

## 8. 30,000-Path Institutional Monte Carlo Stress Simulations (`quant_audits/2026-12-06-github-binance-monte-carlo.json`)

We ran three independent **10,000-path (`30,000` total paths)** Monte Carlo suites preserving real cross-sleeve concurrency and serial volatility clustering:

| Monte Carlo Suite (`10,000` Paths Each) | `P05` CAGR | Median (`P50`) CAGR | `P95` CAGR | Median (`P50`) MaxDD | `P95` MaxDD | `P99` MaxDD | Median Calmar | Median Sharpe | `P(Loss)` | `P(Calmar > 1.0)` |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Suite 1A: 6Y Politis-Romano Stationary Block Bootstrap** *(mean block = `14d`)* | **`+35.06%`** | **`+59.42%`** | `+87.92%` | **`19.84%`** | `30.72%` | `37.25%` | **`2.98`** | **`2.45`** | **`0.00%`** | **`98.07%`** |
| **Suite 1B: Cold OOS (`2025–2026`) Stationary Block Bootstrap** *(mean block = `14d`)* | **`+29.52%`** | **`+76.78%`** | `+139.37%` | **`14.18%`** | `25.00%` | `30.90%` | **`5.31`** | **`2.84`** | **`0.14%`** | **`97.38%`** |
| **Suite 2: 6Y Execution Degradation Stress** *(+`0..8 bps` extra slip + `10%` signal dropout + `5%` `-0.5R` stop gap)* | **`+14.72%`** | **`+33.43%`** | `+55.15%` | **`23.17%`** | `36.31%` | `43.64%` | **`1.44`** | **`1.67`** | **`0.06%`** | **`73.06%`** |
| **Suite 3: 6Y `2x` Crash-Clustered Tail Stress** *(2x sampling weight on worst-decile crash weeks)* | **`+5.17%`** | **`+23.68%`** | `+46.24%` | **`30.07%`** | `48.14%` | `56.99%` | **`0.78`** | **`1.16`** | **`1.55%`** | `36.32%` |

---

## 9. Liquidation Terminal Integration (`:3057`) & Reproducibility Commands

All 12 validated profitable sleeves (`S04`, `S17`, `S19`, `S20`..`S28`) plus companion active registry sleeves (`S01`, `S07`, `S09`, `S10`, `S18`) are wired end-to-end into the Legend Pro Liquidation Terminal:
- **Backend Causal Evaluator**: `liquidation_terminal/server/inhouse_strategy_sleeves.py`
- **HTTP Routes**: `GET /api/liq/strategy-sleeves?sym=BTC&lookback_bars=36` + enriched `GET /api/liq/signals` & `GET /api/liq/live-engine` (`liquidation_terminal/server/inhouse_liq_server.py`)
- **Live Engine**: `liquidation_terminal/engine/liq_fp_live_engine.py` (`strategy_sleeves` cycle snapshot)
- **Terminal UI**: `Sleeves` tab in `TradeSignalsPanel.tsx` (Confirmed 12-Sleeve Setups with chart level pinning, Dollar-Neutral `S19`/`S28` Baskets, Per-Symbol 12-Sleeve Criteria Matrix, and `N-1` Armed Watches)

```bash
# 1. Run all 257 Python strategy + terminal backend/engine tests and 26 UI Node tests
PYTHONPATH=. .venv/bin/pytest strategies/tests/ liquidation_terminal/tests/ -q
npm run terminal:test:ui

# 2. Rebuild production Terminal UI bundle (dist/app.js + dist/app.css)
npm run terminal:build

# 3. Reproduce full 6-year walk-forward backtest + 30,000-path Monte Carlo & equity figure
PYTHONPATH=. .venv/bin/python research/validate_github_quant_strategies_binance.py
PYTHONPATH=. .venv/bin/python research/monte_carlo_and_equity_audit.py
```

