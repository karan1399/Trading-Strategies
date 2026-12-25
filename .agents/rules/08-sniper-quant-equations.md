---
description: Permanent Institutional Sniper Quantitative Equations, Statistical Inference, Microstructure Anchoring & Factor-Decomposed Portfolio Kernel.
trigger: model_decision
---

# SNIPER QUANTITATIVE EQUATIONS & PORTFOLIO KERNEL (`08-sniper-quant-equations.md`)

> **PERMANENT OPERATIONAL DIRECTIVE**:
> Zero heuristic guesses or arbitrary round-number entries/stops are permitted. Every trade formulation (`Entry`, `Stop`, `Target`, `Lots`, `Portfolio Allocation`, `Dynamic BE Trigger`) MUST be mathematically derived in Python (`numpy` / `scipy`) across all 8 quantitative stages below (implemented in `research/sniper_quant_engine.py`), honoring `07-code-first-math.md` and `AUTHORITY.md §3.1` (`1.0%` aggregate equity SL risk ceiling).

---

## 1. OVERNIGHT-GAP VOLATILITY (`YANG-ZHANG`) & `GARCH(1,1)` TERM STRUCTURE
Compute strictly from `N >= 960` (preferred `2,000`) M15 OHLCV bars per active instrument:
- **Garman-Klass Intraday Range Variance (`bar_t`)**:
  $$\sigma_{\text{GK},t}^2 = \frac{1}{2}\left[\ln\left(\frac{H_t}{L_t}\right)\right]^2 - (2\ln 2 - 1)\left[\ln\left(\frac{C_t}{O_t}\right)\right]^2$$
- **Yang-Zhang Gap-Aware OHLC Variance (`\sigma_{\text{YZ}}^2`)** (captures Equities/Index session open-close discontinuities):
  $$\sigma_{\text{YZ}}^2 = \sigma_{\text{overnight}}^2 + k\,\sigma_{\text{open-close}}^2 + (1-k)\,\sigma_{\text{RS}}^2,\quad k = \frac{0.34}{1.34 + \frac{n+1}{n-1}}$$
  where $\sigma_{\text{RS}}^2 = \frac{1}{n}\sum \left[\ln\!\left(\frac{H_t}{C_t}\right)\ln\!\left(\frac{H_t}{O_t}\right) + \ln\!\left(\frac{L_t}{C_t}\right)\ln\!\left(\frac{L_t}{O_t}\right)\right]$.
- **EWMA ($\lambda = 0.94$) & GARCH(1,1) Term-Structure Volatility**:
  $$\sigma_t^2 = \omega + \alpha \epsilon_{t-1}^2 + \beta \sigma_{t-1}^2,\quad E[\sigma_{t+h}^2] = \bar{\sigma}^2 + (\alpha+\beta)^{h-1}(\sigma_{t+1}^2 - \bar{\sigma}^2)$$
  Report conditional $\sigma_{H1}$, volatility compression ratio $\text{VolComp} = \sigma_{16\text{bar}} / \sigma_{96\text{bar}}$, excess kurtosis $\kappa_{\text{ex}}$, skewness $\gamma_3$, and empirical 99% worst-bar shock (`CVaR_99_bar`).

---

## 2. STOCHASTIC REGIME: ORNSTEIN-UHLENBECK HALF-LIFE & HURST `VR(4)`
- **Ornstein-Uhlenbeck AR(1) Half-Life (`t_1/2`)** on detrended deviation $X_t = \ln(C_t / \text{EMA}_{89,t})$:
  $$X_t = \phi X_{t-1} + \epsilon_t \implies \theta = -\frac{\ln(\operatorname{clip}(\phi, 10^{-4}, 0.9999))}{\Delta t},\quad t_{1/2} = \frac{\ln 2}{\theta}$$
- **Hurst Variance-Ratio (`q = 4`)**:
  $$\text{VR}(4) = \frac{\operatorname{Var}(r_t^{(4)})}{4\,\operatorname{Var}(r_t)},\quad H = \frac{1}{2} + \frac{\ln \text{VR}(4)}{2\ln 4}$$
  ($H < 0.45$: anti-persistent retest/sweep fading; $H > 0.55$: persistent trend continuation).

---

## 3. MICROSTRUCTURE ANCHORING: VOLUME PROFILE (`POC`/`VAH`/`VAL`) & SWING SHELF SNAPPING
Replace pure floating grid decimals with structural market-geometry anchors bounded by conditional volatility:
- **Trailing 72h Volume-Weighted Market Profile** (volume-weighted price histogram `24-bin` over trailing `288` M15 bars): extracts exact `POC`, `VAH` / `VAL` (`70%` mass bounds), and anchored `VWAP ±1σ/2σ`.
- **Fractal Swing Pivots** (`5`-bar M15 swing highs/lows over trailing `192` bars):
  - **Sniper Entry Snapping**: Prefer nearest structural liquidity magnet (`POC`, `VAH/VAL`, or swing pivot) falling inside `[0.10\,\sigma_{H1},\, 0.85\,\sigma_{H1}]` pullback depth, adding tiny `0.05\,\sigma_{M15}` front-run pad for realistic limit fill probability.
  - **Structural Stop Clearance**: Enforce $b \ge \max(1.35\,\sigma_{H1},\, \text{Local\_Swing\_Shelf} + 0.25\,\text{ATR}_{M15})$ so stops never rest inside ordinary swing sweep noise.

---

## 4. ABSORBING BARRIER VELOCITY, `2.0x` COST STRESS & OPTIMAL `+1R` BE TRIGGER
Let entry offset $d = |P_0 - E|$, stop distance $b = |S - E|$, target distance $a = |T - E|$, live broker spread $s_p$:
- **1x Baseline & `1.5x / 2.0x` Cost-Stressed Net Asymmetry**:
  $$\text{effR}_{k\times} = \frac{\max(0,\, a - k s_p)}{b + k s_p},\quad \text{effR}_{1\times} \ge 2.0,\quad \frac{s_p}{b} \le 0.15\ (\le 0.18\text{ hard max})$$
  Explicitly flag **`COST_FRAGILE`** if $s_p/b > 0.12$ or if $\text{EV}_{\text{mc}}(s_p' = 2.0 s_p) \le 0$.
- **Sniper Velocity Objective (`\tau <= 24h`)**:
  $$\text{VelocityScore} = \frac{\text{EV}_{\text{mc}} \cdot \mathbf{1}[P_{\text{fill}} \ge 0.45] \cdot \mathbf{1}[P_{\text{win}} \ge 0.30]}{\sqrt{\max(1.0,\, \tau_{\text{med}})}}$$
- **Dynamic Breakeven / Optimal Stopping Audit**: Compare conditional $E[\Delta\$]$ of keeping raw SL vs locking Breakeven (`+0.05R` pad) once unrealized gain clears $+1.0R$ or $+1.5\,\sigma_{H1}$.

---

## 5. BILATERAL VALIDATION, NEWEY-WEST `HAC` & DEFLATED SHARPE RATIO (`DSR`)
Every selected setup must pass **bilateral positive validation** over `N >= 960` (`2,000` preferred) M15 bars:
1. **Empirical Historical Walk-Forward Pullback Replay (`Hist EV`)** with causal bar checks and pessimistic SL-first tie-breaking (`N_hist >= 6`, `Hist EV > 0`), audited by **Newey-West HAC t-statistic** ($L = \lfloor N^{1/3}\rfloor$ Bartlett kernel):
   $$\widehat{\text{Var}}_{\text{HAC}}(\bar{x}) = \frac{1}{N}\left(\hat{\gamma}_0 + 2\sum_{l=1}^L \left(1-\frac{l}{L+1}\right)\hat{\gamma}_l\right),\quad t_{\text{HAC}} = \frac{\bar{x}}{\sqrt{\widehat{\text{Var}}_{\text{HAC}}(\bar{x})}}$$
2. **Stationary Block-Bootstrap Monte Carlo (`>= 1,500` paths over `48h = 192` M15 bars, `L = 8`)** on paired intraday `(H, L, C)` log-blocks with shrunk drift ($\mu_{\text{shrunk}} = 0.25\bar{r}_{96} + 0.75\bar{r}_{\text{all}}$), enforcing `CI95_lo > 0`.
3. **Multiple-Testing Deflated Sharpe Ratio (`DSR`, Bailey–López de Prado)** across $M$ tested grid/asset trials ($\gamma_{\text{EM}} \approx 0.5772$, skewness $\hat{\gamma}_3$, kurtosis $\hat{\kappa}_4$):
   $$\widehat{SR}_0 \propto \left[(1-\gamma_{\text{EM}})\Phi^{-1}\!\left(1-\frac{1}{M}\right) + \gamma_{\text{EM}}\Phi^{-1}\!\left(1-\frac{1}{Me}\right)\right],\quad \text{DSR} = \Phi\!\left(\frac{(\widehat{SR}-\widehat{SR}_0)\sqrt{N-1}}{\sqrt{1 - \hat{\gamma}_3 \widehat{SR} + \frac{\hat{\kappa}_4 - 1}{4}\widehat{SR}^2}}\right)$$
   Prefer $\text{DSR} \ge 0.65$; explicitly tag lower DSR candidates as `SPECULATIVE / THIN_DSR`.

---

## 6. CURRENCY-LEDGER FACTOR MATRIX, `PCA` EIGEN-RISK & EULER `MRC`
Never rely on cluster labels alone — decompose true linear FX/asset factor exposures across **open + pending positions**:
- **Currency Ledger Net Exposure ($\mathbf{f}_{\text{ccy}} = \mathbf{B}^\top \mathbf{r}$)**: Compute exact net dollar risk weight per underlying currency (`USD, EUR, GBP, CHF, JPY, CAD, AUD, NZD, CRYPTO, EU_EQ, ASIA_EQ, US_EQ, COMMOD`). Reject adding legs that stack any single net currency or sector above **`35%` of total equity risk cap**.
- **PCA Eigen-Risk & Euler Marginal Risk Contribution (`MRC`)**:
  $$\mathbf{C}\mathbf{v}_k = \lambda_k \mathbf{v}_k \implies \text{PC1\%} = \frac{\lambda_1}{\sum_k \lambda_k},\qquad \text{RC}_i = \frac{r_i\,(\mathbf{C}\mathbf{r})_i}{\mathbf{r}^\top \mathbf{C}\mathbf{r}}\quad\left(\sum_i \text{RC}_i = 100\%\right)$$
  Prevent any single trade or hidden PC1 mode from hijacking `> 40%` of total portfolio variance.

---

## 7. CONSTRAINED `SLSQP` KELLY OPTIMIZATION & `10,000`-TRIAL COPULA PROOF
Solve jointly over all non-BE open legs + new bilateral winners using PSD eigenvalue-clipped correlation $\mathbf{\Psi}$ and return-per-risk covariance $\mathbf{C}$:
$$\max_{\mathbf{r}\ge\mathbf{0}} \left( \mathbf{r}^\top \boldsymbol{\eta} - \frac{\gamma}{2}\,\mathbf{r}^\top \mathbf{C}\,\mathbf{r} \right)\quad\text{s.t.}\quad \sum r_i \le 0.01\cdot E_{\text{equity}},\quad |\mathbf{f}_{\text{ccy}}| \le 0.35\,\text{CAP}$$
Verify discrete broker `volume_min` / `volume_step` lots via `MetaTrader5.order_calc_profit` and validate `10,000`-trial Gaussian/empirical Copula outcomes: **95% CI, Portfolio Sharpe, Diversification Ratio ($\text{DR}$), Effective Independent Bets ($N_{\text{eff}}$), VaR95, and CVaR99**.
