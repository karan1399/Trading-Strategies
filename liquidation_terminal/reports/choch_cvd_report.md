# CHOCH + CVD Confirmation Study

**Setup:** CHOCH along with price AND CVD — price breaks its last swing (structure CHOCH) **and** CVD breaks its last CVD swing (orderflow CHOCH) at the same time. Price CHOCH down + CVD CHOCH down → SHORT; up + up → LONG. Controls: price-only CHOCH, CVD-only CHOCH.

**Universe:** 27 4h assets · CVD = rolling sum of delta (24 bars) · pivots k=2, max age 40 bars · cost 0.16% · IS/OOS 75/25 · SL=2×ATR, TP=tp_r×ATR, time-stop

**Events:** price CHOCH=31674, CVD CHOCH=45035, conjunction=5462 (17.2% of price CHOCHs confirmed by CVD)

## OOS results

| Config | OOS meanR | OOS t | OOS n | OOS PF | OOS win |
|---|---|---|---|---|---|
| conj_gnone_h8_tp2.0 | -0.0062 | -0.26 | 1495 | 1.05 | 45% |
| conj_gnone_h8_tp3.0 | -0.0126 | -0.52 | 1495 | 1.03 | 45% |
| conj_gnone_h16_tp2.0 | -0.0569 | -2.06 | 1495 | 0.93 | 41% |
| conj_gnone_h16_tp3.0 | -0.0744 | -2.55 | 1495 | 0.88 | 39% |
| conj_gnone_h32_tp2.0 | -0.0150 | -0.46 | 1495 | 1.03 | 39% |
| conj_gnone_h32_tp3.0 | -0.0311 | -0.87 | 1495 | 0.98 | 36% |
| conj_gema89_h8_tp2.0 | +0.0094 | +0.34 | 1113 | 1.13 | 45% |
| conj_gema89_h8_tp3.0 | -0.0011 | -0.04 | 1113 | 1.09 | 45% |
| conj_gema89_h16_tp2.0 | -0.0413 | -1.26 | 1113 | 1.01 | 41% |
| conj_gema89_h16_tp3.0 | -0.0587 | -1.67 | 1113 | 0.94 | 39% |
| conj_gema89_h32_tp2.0 | +0.0242 | +0.63 | 1113 | 1.14 | 40% |
| conj_gema89_h32_tp3.0 | +0.0121 | +0.28 | 1113 | 1.08 | 37% |
| conj_gema233_h8_tp2.0 | +0.0287 | +0.96 | 964 | 1.18 | 47% |
| conj_gema233_h8_tp3.0 | +0.0180 | +0.59 | 964 | 1.14 | 47% |
| conj_gema233_h16_tp2.0 | -0.0042 | -0.12 | 964 | 1.07 | 42% |
| conj_gema233_h16_tp3.0 | -0.0236 | -0.62 | 964 | 1.00 | 40% |
| conj_gema233_h32_tp2.0 | +0.0734 | +1.76 | 964 | 1.24 | 41% |
| conj_gema233_h32_tp3.0 | +0.0624 | +1.34 | 964 | 1.19 | 38% |
| price_gnone_h8_tp2.0 | +0.0056 | +0.55 | 8041 | 1.02 | 46% |
| price_gnone_h8_tp3.0 | +0.0036 | +0.34 | 8041 | 1.02 | 46% |
| price_gnone_h16_tp2.0 | -0.0235 | -1.93 | 8041 | 0.96 | 42% |
| price_gnone_h16_tp3.0 | -0.0290 | -2.23 | 8041 | 0.95 | 41% |
| price_gnone_h32_tp2.0 | -0.0001 | -0.01 | 8041 | 1.01 | 39% |
| price_gnone_h32_tp3.0 | -0.0066 | -0.42 | 8041 | 1.00 | 36% |
| price_gema89_h8_tp2.0 | +0.0227 | +1.85 | 5800 | 1.07 | 47% |
| price_gema89_h8_tp3.0 | +0.0160 | +1.26 | 5800 | 1.05 | 46% |
| price_gema89_h16_tp2.0 | +0.0076 | +0.51 | 5800 | 1.03 | 42% |
| price_gema89_h16_tp3.0 | +0.0004 | +0.03 | 5800 | 1.01 | 41% |
| price_gema89_h32_tp2.0 | +0.0380 | +2.22 | 5800 | 1.08 | 39% |
| price_gema89_h32_tp3.0 | +0.0310 | +1.62 | 5800 | 1.06 | 36% |
| price_gema233_h8_tp2.0 | +0.0292 | +2.23 | 5116 | 1.09 | 47% |
| price_gema233_h8_tp3.0 | +0.0217 | +1.60 | 5116 | 1.07 | 47% |
| price_gema233_h16_tp2.0 | +0.0166 | +1.05 | 5116 | 1.05 | 42% |
| price_gema233_h16_tp3.0 | +0.0069 | +0.41 | 5116 | 1.02 | 41% |
| price_gema233_h32_tp2.0 | +0.0508 | +2.78 | 5116 | 1.10 | 40% |
| price_gema233_h32_tp3.0 | +0.0400 | +1.97 | 5116 | 1.08 | 37% |
| cvd_gnone_h8_tp2.0 | +0.0054 | +0.68 | 11627 | 1.02 | 47% |
| cvd_gnone_h8_tp3.0 | +0.0092 | +1.10 | 11627 | 1.03 | 47% |
| cvd_gnone_h16_tp2.0 | -0.0053 | -0.53 | 11627 | 0.99 | 43% |
| cvd_gnone_h16_tp3.0 | -0.0004 | -0.03 | 11627 | 1.00 | 43% |
| cvd_gnone_h32_tp2.0 | +0.0071 | +0.60 | 11627 | 1.02 | 39% |
| cvd_gnone_h32_tp3.0 | +0.0021 | +0.16 | 11627 | 1.01 | 37% |
| cvd_gema89_h8_tp2.0 | +0.0261 | +2.24 | 5918 | 1.09 | 46% |
| cvd_gema89_h8_tp3.0 | +0.0300 | +2.44 | 5918 | 1.10 | 46% |
| cvd_gema89_h16_tp2.0 | +0.0334 | +2.32 | 5918 | 1.09 | 44% |
| cvd_gema89_h16_tp3.0 | +0.0445 | +2.84 | 5918 | 1.11 | 43% |
| cvd_gema89_h32_tp2.0 | +0.0691 | +4.11 | 5918 | 1.13 | 41% |
| cvd_gema89_h32_tp3.0 | +0.0773 | +4.10 | 5918 | 1.14 | 39% |
| cvd_gema233_h8_tp2.0 | +0.0278 | +2.37 | 5797 | 1.09 | 47% |
| cvd_gema233_h8_tp3.0 | +0.0318 | +2.58 | 5797 | 1.10 | 47% |
| cvd_gema233_h16_tp2.0 | +0.0445 | +3.06 | 5797 | 1.11 | 44% |
| cvd_gema233_h16_tp3.0 | +0.0547 | +3.48 | 5797 | 1.13 | 43% |
| cvd_gema233_h32_tp2.0 | +0.0759 | +4.47 | 5797 | 1.15 | 41% |
| cvd_gema233_h32_tp3.0 | +0.0735 | +3.88 | 5797 | 1.13 | 38% |

## Conjunction vs controls (same gate/horizon/tp)

| gate | h | tp | conj R | price R | cvd R | conj t | price t | cvd t |
|---|---|---|---|---|---|---|---|---|
| none | 8 | 2.0 | -0.0062 | +0.0056 | +0.0054 | -0.26 | +0.55 | +0.68 |
| none | 8 | 3.0 | -0.0126 | +0.0036 | +0.0092 | -0.52 | +0.34 | +1.10 |
| none | 16 | 2.0 | -0.0569 | -0.0235 | -0.0053 | -2.06 | -1.93 | -0.53 |
| none | 16 | 3.0 | -0.0744 | -0.0290 | -0.0004 | -2.55 | -2.23 | -0.03 |
| none | 32 | 2.0 | -0.0150 | -0.0001 | +0.0071 | -0.46 | -0.01 | +0.60 |
| none | 32 | 3.0 | -0.0311 | -0.0066 | +0.0021 | -0.87 | -0.42 | +0.16 |
| ema89 | 8 | 2.0 | +0.0094 | +0.0227 | +0.0261 | +0.34 | +1.85 | +2.24 |
| ema89 | 8 | 3.0 | -0.0011 | +0.0160 | +0.0300 | -0.04 | +1.26 | +2.44 |
| ema89 | 16 | 2.0 | -0.0413 | +0.0076 | +0.0334 | -1.26 | +0.51 | +2.32 |
| ema89 | 16 | 3.0 | -0.0587 | +0.0004 | +0.0445 | -1.67 | +0.03 | +2.84 |
| ema89 | 32 | 2.0 | +0.0242 | +0.0380 | +0.0691 | +0.63 | +2.22 | +4.11 |
| ema89 | 32 | 3.0 | +0.0121 | +0.0310 | +0.0773 | +0.28 | +1.62 | +4.10 |
| ema233 | 8 | 2.0 | +0.0287 | +0.0292 | +0.0278 | +0.96 | +2.23 | +2.37 |
| ema233 | 8 | 3.0 | +0.0180 | +0.0217 | +0.0318 | +0.59 | +1.60 | +2.58 |
| ema233 | 16 | 2.0 | -0.0042 | +0.0166 | +0.0445 | -0.12 | +1.05 | +3.06 |
| ema233 | 16 | 3.0 | -0.0236 | +0.0069 | +0.0547 | -0.62 | +0.41 | +3.48 |
| ema233 | 32 | 2.0 | +0.0734 | +0.0508 | +0.0759 | +1.76 | +2.78 | +4.47 |
| ema233 | 32 | 3.0 | +0.0624 | +0.0400 | +0.0735 | +1.34 | +1.97 | +3.88 |

## Interpretation

**54 configs tested. 37 positive OOS.** Conjunction (price+CVD CHOCH): 7/18 configs positive OOS.

### Verdict: the conjunction is WEAK; CVD CHOCH alone is the strong signal.

- **Conjunction (price CHOCH + CVD CHOCH):** best OOS **+0.0734R**, t +1.76, n=964 (ema233, h32). Below the |t|>2 tradeable bar. Requiring BOTH price and CVD to break their last swing at the same bar is too strict: it only confirms 17.2% of price CHOCHs and **dilutes** the edge.

- **CVD-only CHOCH (control):** best OOS **+0.0773R**, t +4.10, n=5918 (ema233, h32). Statistically significant (t>4) and stronger than the conjunction on every paired comparison.

- **Price-only CHOCH (control):** positive but weaker than CVD-only.

**Why:** CVD CHOCH is a leading orderflow signal — the cumulative delta breaks its own last swing *before/independently* of price structure. Waiting for price to also break its swing delays entry into a less favorable part of the move. The orderflow break IS the edge; the price-structure confirmation adds latency and dilutes it.

**Conclusion:** CHOCH in terms of CVD has good setups — but as a **CVD-only CHOCH** (trade the orderflow structure break, trend-gated by EMA233, h32, TP 2R), NOT as a price+CVD conjunction. The conjunction is not tradeable (t<2).
