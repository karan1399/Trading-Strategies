# Pure Orderflow Strategy (OF-MR / OF-TF) — Design & Validation

**Universe:** 33 assets · **358,657** 4h orderflow bars · IS 294,610 / OOS 64,047 (2026, never tuned)

**Stops:** ATR-based SL/TP (R = sl_atr*ATR; TP = tp_r*R) — cost-absorbing. **Costs:** taker 0.05% + slippage 0.03%, stressed 1.5x/2.0x.


## Candidate configs — OOS (with costs)

| Config | Mode | N | WR% | PF | mean R | t(HAC) | 95% CI mean R | Sharpe | maxDD(R) | %≥1R | BH-q |
|---|---|---|---|---|---|---|---|---|---|---|---|
| ECTF_vspike_conf3_tp2 | tf | 1864 | 41.68 | 0.972 | -0.0167 | -0.556 | [-0.0757, 0.0401] | -0.566 | 5.629 | 27.95 | 0.578210854772423 |
| ECTF_vspike_conf3 | tf | 1864 | 38.89 | 0.956 | -0.0265 | -0.777 | [-0.0887, 0.036] | -0.811 | 7.634 | 21.94 | 0.46144536868224784 |
| ECTF_sl3.0 | tf | 14007 | 46.7 | 0.932 | -0.0155 | -2.073 | [-0.0252, -0.0058] | -3.09 | 1.965 | 4.88 | 0.04266313598512267 |
| ECTF_sl2.0 | tf | 14007 | 45.78 | 0.936 | -0.0217 | -2.134 | [-0.0352, -0.0081] | -3.103 | 2.971 | 11.19 | 0.039000802221828085 |
| ECTF_FULL | tf | 6959 | 39.56 | 0.927 | -0.0444 | -2.202 | [-0.0748, -0.0131] | -2.904 | 5.125 | 28.05 | 0.03504272406068405 |
| ECTF_sl1.5 | tf | 14007 | 44.11 | 0.934 | -0.0287 | -2.397 | [-0.0454, -0.012] | -3.396 | 3.94 | 16.82 | 0.022433467896484132 |
| ECTF_h12 | tf | 14007 | 37.87 | 0.931 | -0.0452 | -2.805 | [-0.0678, -0.023] | -3.963 | 5.23 | 31.36 | 0.007353961657688228 |
| ECTF_h8 | tf | 14007 | 38.92 | 0.911 | -0.0546 | -3.683 | [-0.0763, -0.0329] | -5.049 | 6.219 | 27.96 | 0.0003649665025577768 |
| ECTF_sl1.0 | tf | 14007 | 40.46 | 0.902 | -0.0563 | -4.11 | [-0.0766, -0.0367] | -5.478 | 6.366 | 24.98 | 6.834112027210747e-05 |
| ECTF_h4 | tf | 14007 | 41.22 | 0.855 | -0.074 | -6.332 | [-0.0922, -0.0564] | -7.992 | 7.693 | 19.85 | 4.5980670382306245e-10 |
| ECTF_sl0.75 | tf | 14007 | 37.29 | 0.852 | -0.0994 | -7.157 | [-0.121, -0.0766] | -8.868 | 10.22 | 29.7 | 1.7409777323488622e-12 |
| ECMR_conf3_sl1 | mr | 5615 | 40.84 | 0.768 | -0.1256 | -8.327 | [-0.1541, -0.0967] | -8.684 | 12.867 | 18.58 | 0.0 |
| ECTF_h2 | tf | 14007 | 41.54 | 0.761 | -0.0988 | -11.418 | [-0.1132, -0.0844] | -13.088 | 9.918 | 12.09 | 0.0 |
| ECMR_sl2.0 | mr | 25887 | 46.75 | 0.785 | -0.0612 | -13.142 | [-0.0693, -0.0535] | -14.978 | 6.148 | 5.37 | 0.0 |
| ECMR_sl1.5 | mr | 25887 | 45.29 | 0.782 | -0.0808 | -14.326 | [-0.0906, -0.0706] | -15.926 | 8.113 | 9.68 | 0.0 |
| ECMR_sl1.0 | mr | 25887 | 41.44 | 0.775 | -0.1163 | -16.681 | [-0.1294, -0.1032] | -17.784 | 11.661 | 17.36 | 0.0 |
| ECTF_sl0.5 | tf | 14007 | 33.08 | 0.711 | -0.2299 | -16.987 | [-0.2532, -0.2067] | -19.606 | 23.126 | 31.24 | 0.0 |
| ECMR_sl0.75 | mr | 25887 | 37.76 | 0.741 | -0.1625 | -20.771 | [-0.1772, -0.1483] | -21.9 | 16.257 | 22.69 | 0.0 |
| ECMR_sl0.5 | mr | 25887 | 33.17 | 0.666 | -0.2581 | -29.564 | [-0.2751, -0.2413] | -31.319 | 25.835 | 27.88 | 0.0 |

## Baseline vs. FULL — IS / OOS

### ECMR_sl1.0
- IS: n=75931 WR=42.18% PF=0.785 meanR=-0.1096 t=-26.037
- OOS: n=25887 WR=41.44% PF=0.775 meanR=-0.1163 t=-16.681 CI=[np.float64(-0.1294), np.float64(-0.1032)] Sharpe=-17.784 maxDD=11.661R

### ECTF_sl1.0
- IS: n=38509 WR=41.05% PF=0.981 meanR=-0.0107 t=-1.331
- OOS: n=14007 WR=40.46% PF=0.902 meanR=-0.0563 t=-4.11 CI=[np.float64(-0.0766), np.float64(-0.0367)] Sharpe=-5.478 maxDD=6.366R

### ECTF_vspike_conf3
- IS: n=3807 WR=39.43% PF=1.126 meanR=0.0728 t=2.964
- OOS: n=1864 WR=38.89% PF=0.956 meanR=-0.0265 t=-0.777 CI=[np.float64(-0.0887), np.float64(0.036)] Sharpe=-0.811 maxDD=7.634R

### ECTF_FULL
- IS: n=15417 WR=40.33% PF=1.017 meanR=0.0102 t=0.776
- OOS: n=6959 WR=39.56% PF=0.927 meanR=-0.0444 t=-2.202 CI=[np.float64(-0.0748), np.float64(-0.0131)] Sharpe=-2.904 maxDD=5.125R

### ECTF_h4
- IS: n=38509 WR=42.76% PF=0.958 meanR=-0.0203 t=-2.952
- OOS: n=14007 WR=41.22% PF=0.855 meanR=-0.074 t=-6.332 CI=[np.float64(-0.0922), np.float64(-0.0564)] Sharpe=-7.992 maxDD=7.693R

## Cost stress (OOS)

| Config | cost mult | N | WR% | PF | mean R | t(HAC) |
|---|---|---|---|---|---|---|
| ECTF_vspike_conf3@1.0x | 1.0x | 1864 | 38.89 | 0.956 | -0.0265 | -0.777 |
| ECTF_vspike_conf3@1.5x | 1.5x | 1864 | 37.88 | 0.878 | -0.078 | -2.269 |
| ECTF_vspike_conf3@2.0x | 2.0x | 1864 | 37.02 | 0.808 | -0.1294 | -3.722 |
| ECTF_FULL@1.0x | 1.0x | 6959 | 39.56 | 0.927 | -0.0444 | -2.202 |
| ECTF_FULL@1.5x | 1.5x | 6959 | 38.88 | 0.849 | -0.0964 | -4.724 |
| ECTF_FULL@2.0x | 2.0x | 6959 | 38.32 | 0.779 | -0.1485 | -7.164 |
| ECMR_sl1.0@1.0x | 1.0x | 25887 | 41.44 | 0.775 | -0.1163 | -16.681 |
| ECMR_sl1.0@1.5x | 1.5x | 25887 | 39.94 | 0.692 | -0.1689 | -23.809 |
| ECMR_sl1.0@2.0x | 2.0x | 25887 | 38.61 | 0.619 | -0.2214 | -30.483 |

## Deflated Sharpe Ratio

- Best OOS config: **ECTF_vspike_conf3_tp2** (t-HAC -0.556, mean R -0.0167)
- Trials M = 19 · DSR = **1.0** (annualized SR -0.566)

## Strategy design

**Entry** — confluence gate (>= CONF_MIN of {CLV, delta, VWZ/vol} aligned with the side), gated by VPIN flow-quality (vpin12 >= thr) and ATR-percentile + BTC-macro regime. **Timing**: enter at the signal-bar CLOSE (`enter_close=True`), which captures exactly the return window the orderflow IC measures (CLV[i] -> ret[i->i+1]); the fairest test of whether the edge is tradeable. Two modes are tested:

- **MR (mean-reversion)**: fade CLV/delta/VWZ exhaustion against the move (short after high CLV / buy-dominant delta / price above VWAP; long inverse).
- **TF (trend-following)**: orderflow initiative continuation with an EMA233 trend gate (short only below EMA233 with delta<0 + CLV<0 + volume spike; long inverse).

**Exit**: ATR-based SL (sl_atr × ATR) and TP (tp_r × R); time-stop at `horizon` bars. **Sizing**: 1R per trade (R = SL distance).

**Finding (decisive, enter-at-close)**: entering at the signal-bar CLOSE — which captures exactly the return window the orderflow IC measures (CLV[i] -> ret[i->i+1]) — makes EVERY config lose money out-of-sample. Mean-reversion is decisively rejected (ECMR: -0.06 to -0.26R, t up to -29.6); trend-following loses on every stop/horizon (best ECTF_sl3.0 -0.0155R, t -2.07). The least-bad selective variant (ECTF_vspike_conf3_tp2, -0.0167R, t -0.56) is not significant and reverses under 1.5x cost stress. **Conclusion**: the CLV orderflow edge is real and highly consistent cross-sectionally (IC -0.045, 97% assets), but its magnitude is below the ~0.16% round-trip cost burden at 4h bars with ATR-based stops — the edge is a microstructure signal that cannot be profitably traded on 4h data after realistic costs. A purely orderflow, cost-robust, statistically significant strategy is NOT achievable on this 4h cache; it requires higher-frequency (1m/tick) orderflow data where the cost-to-signal-horizon ratio is favorable.
