# Beyond-Horizon P1-P6 Upgrades & FundedNext Capital-Velocity Report

- **Generated (UTC)**: `2026-12-18T07:51:30Z`
- **Datasets Audited**:
  - **6-Year Crypto Z2+BOS (`2021-12` .. `2026-12`)**: `7,454` signals joined backward-asof to real `15M` Binance footprint (`207,736` BTC bars, `cg_trap`/`cg_abs`/`vpin_rank`/`cvd_z24`/`buy_imb`/`sell_imb`/`poc`/`nt`) + `1M` OHLC (`m1_ohlc`)
  - **2-Year Live Broker MT5 History**: `50,000` M15 bars (`~735-819` days) & `H1` across `14` FX / Index / Metal instruments (`EURUSD`..`NZDUSD`, `SPX500`, `NDX100`, `UK100`, `JP225`, `XAUUSD`)

---

## 1. Empirical Discoveries & What Beat Baseline (`IS 2021-2023` -> `VAL 2024` -> `OOS1 2025` -> `OOS2 2026`)

### A. Payoff Geometry (Real 1-Minute `m1_ohlc` Truth Test)
- **Tight BE (`+1.00R -> +0.02R`) & Early Partial Scales (`50% @ +1.25R/+1.50R`)**: **REJECTED.** Choked right-tail `Z2+BOS` runners (`PF` fell from `1.45` gross / `1.32` net down to `1.05–1.13`, Calmar `10.43 -> 0.50–1.51`).
- **Preserved Winner (`live_cush_350`: `+1.50R -> -0.65R` soft cushion, `+3.50R` TP)**: Retained **`+0.2146R` 1x NET OOS EV** (`+0.1485R` 2x NET), **`HAC t = 3.91`**, **`DSR = 1.00`**.

### B. Beyond-Horizon 15M Microstructure & Event-Clock Factors (`live_cush_350`)
| Factor / Ensemble | VAL 2024 (`n`, EV gross) | OOS 2025-2026 (`n`, PF, Calmar, HAC t) | Key Impact |
|---|---|---|---|
| `F0_LIVE_COST18` (Baseline) | `848`, `-0.028R` | `n=3067 · PF 1.45 · Cal 10.43 · t=3.91` | Baseline OOS |
| `F1_OI_NO_FLUSH` (`spkOiChg1b > -0.35`) | `739`, `-0.032R` | `n=2655 · PF 1.50 · Cal 11.59 · t=4.14` | Active in live `quant_meta_scorer.py` |
| `F2_HAWKES_105` (`EMA3/EMA24 flow >= 1.05`) | `300`, **`+0.044R`** | `n=1087 · PF 1.38 · DD -43R · t=2.70` | **Turned VAL 2024 positive & cut OOS DD ~48%** |
| `F3_VPIN_ELEVATED_45` (`vpin_rank >= 0.45`) | `459`, **`+0.028R`** | `n=1463 · PF 1.46 · DD -39R · Cal 10.57` | **Turned VAL 2024 positive & cut OOS DD ~53%** |
| `F9_MARKOV_ALIGNED` | `209`, **`+0.046R`** | `n=695 · PF 1.80 · DD -41R · t=3.78` | Highest single-factor `PF 1.80` |
| `BH_ML31_q50` (31-feat LightGBM+HGB+LR) | `424`, **`+0.053R`** | `n=1313 · PF 1.51 · OOS2 +0.496R · t=3.31` | Causal Hawkes+VPIN+BTC+Imb ML |

### C. Orthogonal Non-Z2 Sleeve Screening (Honest Rejections)
- **Non-Z2 MT5 M15 & H1 breakouts/sweeps** (`S_SWEEP_LONDON_NY`, `S_COIL_BREAKOUT`, `S_VWAP_EXTREME_MR`, `S_ORB_PULLBACK`, `MT5_H1_DONCHIAN_TREND`, `MT5_H1_LONDON_BREAK`, `MT5_H1_TREND_SOFT35`, `MT5_H1_SESSION_CONT_SOFT35`) ALL failed OOS profitability (`PF 0.58–0.94`, `-0.032R` to `-0.269R`).
- **Non-Z2 Crypto 15M generic signals** (`FP_CVD_VPIN_TREND_CONT`, `FP_STACKED_IMB_BREAK`, `FP_SOFT_TREND_CVD_IMB`, `FP_SOFT_OI_SQUEEZE_CONT`) also lost OOS (`PF 0.71–0.97`). None were promoted.

### D. FundedNext `$5,000` True Net-of-Cost Fast-Pass Leap (`10,000` 7-Day Block-Bootstrap Paths)
| Portfolio Variant | Target | Pass Prob | Overall Breach (Daily) | Median Days | Mean Net PnL |
|---|---|---|---|---|---|
| `NET1x_Base_Fixed20_NoThr` (Old Live) | `+$200` | `68.91%` | `31.09% (14.38%)` | `4.0` | `+$27.41` |
| `NET1x_Fixed15_Thr150` | `+$200` | `86.61%` | `12.21% (1.02%)` | `8.0` | `+$131.67` |
| `NET1x_NoFlush_Fixed14_Thr150` | `+$200` | `90.47%` | `6.82% (0.07%)` | `9.0` | `+$162.69` |
| **`NET1x_NoFlush_ConvictionSplit_Thr150`** | `+$200` | **`91.19%`** | **`5.53% (0.39%)`** | `10.0` | **`+$167.34`** |
| `NET2x_NoFlush_ConvictionSplit_Thr150` (`2x` Cost) | `+$200` | **`86.53%`** | `9.55% (0.86%)` | `11.0` | `+$136.72` |
| `NET1x_NoFlush_Conviction_P1_400` (Phase 1) | `+$400` | **`82.66%`** | `10.08% (4.20%)` | `20.0` | `+$304.40` |

---

## 2. Production Upgrades Shipped & Verified
1. **Correlation-Cluster Risk Splitting (`P6`)**: `z2_live_executor.py`, `liq_z2_tracker.py`, `start_live_terminal.py` (`corr_cluster_max_legs=3`, `corr_split_mode=True`, `corr_split_floor_usd=6.0`, `factor_bucket_max_pos=3`). Unlocks simultaneous `BTC + ETH + SOL` inside bounded `$36` correlation risk pool (`$40` bucket risk) while retaining `corr_hard_rho=0.94`.
2. **Adaptive Drawdown-Throttle (`FundedNext Protection`)**: `z2_live_executor.py`, `liq_z2_tracker.py`, `start_live_terminal.py` (`dd_throttle_pct=1.5`, `dd_throttle_scale=0.65`). Automatically scales per-trade risk to `65%` once drawdown reaches `1.5%` or `50%` of daily loss halt (`$75`), cutting account breach risk `5.6x`.
3. **Causal Hawkes Flow Intensity (`P2`)**: `quant_meta_scorer.py` (`compute_causal_hawkes_series`, `HAWKES_BURST_MIN=1.05`) wired into `liq_z2_tracker.py` signals (`hawkesRatio`, `hawkesBurst`).
4. **Live L2/MLOFI/GEX/Signal Audit Recorder (`P1 + P3`)**: `liquidation_terminal/engine/microstructure_recorder.py` persists `microstructure_snapshots` (MLOFI, spread, net GEX, gamma flip, 25d skew) and `signal_audit_log` (Legend trap/abs, physics score, `oiFlowState`, `hawkesRatio`, decision) into `engine/data/live_trades.db`.
