# Z2 Multi-Class Multi-Year Audit (propose-only)

- Generated: 2026-12-10T13:49:01Z
- Setup: `30M_LIQ_Z2_SH`
- Universe: 112 catalog assets x 2 sides
- Mandate: **propose-only**. No order was placed; no MT5/Delta execution path was touched. No deployment recommendation is made because the gates below are not all passed.

## Headline

The Z2 setup was replayed under production mechanics across the full catalog in both directions, on two panels: the **production-exact 30m panel** (Z window W288, production ATR, production bracket/exit rules) and a **horizon-matched 4H panel** (Z window W36 = the same 6-day horizon) that can reach the multi-year archives the 30m data does not contain.

| Panel | Cells | Trades | A | B | KILL | INSUFF | Median OOS days |
|---|---|---|---|---|---|---|---|
| 4h (multi-year) | 182 | 9254 | 1 | 116 | 44 | 21 | 233.38 |
| 30m (production-exact) | 78 | 1772 | 0 | 36 | 6 | 36 | 13.01 |

## Panels

### 4H panel (multi-year evidence)

- Cells tested: **182** (91 symbols x 2 sides)
- Trades: **9254**
- Tiers: **A**=1, **B**=116, **INSUFFICIENT**=21, **KILL**=44
- Assets with local history: **94/112** (no local history: 17)
- Split policy: per-asset chronological IS/VAL/untouched-OOS on own bar coverage
- OOS window: median **233.38d**, min 7.29d, max 565.71d
- Venue mix: {'binance_fapi': 42, 'delta': 52}
- Liquidation source mix: {'synth_wt': 94}
- Z window: 36 bars, signal TF 4h

### 30m panel (production-exact mechanics)

- Cells tested: **78** (39 symbols x 2 sides)
- Trades: **1772**
- Tiers: **B**=36, **INSUFFICIENT**=36, **KILL**=6
- Assets with local history: **42/112** (no local history: 70)
- Split policy: per-asset chronological IS/VAL/untouched-OOS on own bar coverage
- OOS window: median **13.01d**, min 11.68d, max 18.04d
- Venue mix: {'binance_fapi': 42}
- Liquidation source mix: {'synth_wt': 42}
- Z window: 288 bars, signal TF 30m

## Tier A allowlist (4H panel)

| Symbol | Side | Class | n tot | OOS n | OOS days | IS exp | OOS exp | OOS PF | FDR q | DSR | boot CI95 | stable sub-periods |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| AVAX | short | CRYPTO | 144 | 43 | 540.96 | 0.162 | 1.195 | 3.644 | 0.0319 | 0.820 | [0.695, 1.696] | 3/3 |

## Tier B (structural edge present, not deployable)

Tier B cells have a positive OOS expectancy but fail at least one Tier-A gate. The dominant failure modes are listed below with counts.

- 107 cells: FDR q
-  99 cells: OOS boot
-  96 cells: OOS HAC
-  65 cells: OOS sub-period
-  59 cells: OOS expectancy
-  58 cells: OOS PF
-  55 cells: IS expectancy
-  33 cells: OOS window
-  22 cells: OOS MaxDD
-  21 cells: DSR None
-   8 cells: cost fragility
-   7 cells: oos_n 3

| Symbol | Side | n tot | OOS n | OOS exp | OOS PF | IS exp | Key Tier-A failures |
|---|---|---|---|---|---|---|---|
| AMZN | short | 11 | 1 | 2.989 | inf | -1.065 | n_total 11 < 15;  oos_n 1 < 5;  IS expectancy -1.065 < 0.0 |
| 1000PEPE | short | 27 | 3 | 2.987 | inf | 0.250 | oos_n 3 < 5;  FDR q None > 0.1;  DSR None < 0.65 |
| EURGBP | short | 15 | 1 | 2.935 | inf | -0.683 | oos_n 1 < 5;  IS expectancy -0.683 < 0.0;  FDR q None > 0.1 |
| PAXG | short | 32 | 8 | 2.413 | 17.629 | 0.250 | FDR q None > 0.1;  OOS boot CI95 lo None <= 0;  OOS HAC p nan > 0.1 |
| NVDA | short | 19 | 9 | 2.270 | 13.907 | -1.053 | IS expectancy -1.053 < 0.0;  FDR q None > 0.1;  DSR 0.5673402368030892 < 0.65 |
| COIN | short | 14 | 8 | 2.146 | 11.572 | -0.061 | n_total 14 < 15;  IS expectancy -0.061 < 0.0;  FDR q None > 0.1 |
| COPPER | short | 21 | 12 | 1.642 | 5.769 | -1.020 | IS expectancy -1.020 < 0.0;  FDR q 0.2428482994204065 > 0.1;  DSR 0.37240503607493713 < 0.65 |
| 1000SHIB | short | 26 | 9 | 1.607 | 5.556 | 1.288 | FDR q None > 0.1;  DSR 0.21785302236358628 < 0.65;  OOS boot CI95 lo None <= 0 |
| PLTR | short | 8 | 7 | 1.602 | 5.553 | -1.229 | n_total 8 < 15;  IS expectancy -1.229 < 0.0;  FDR q None > 0.1 |
| CRCL | short | 20 | 6 | 1.590 | 5.416 | -1.036 | IS expectancy -1.036 < 0.0;  FDR q None > 0.1;  DSR 0.21227411633276716 < 0.65 |
| XAG | short | 22 | 12 | 1.533 | 5.171 | -0.340 | IS expectancy -0.340 < 0.0;  DSR 0.3927654485682989 < 0.65;  OOS window 82.88d < 90.0d (too short to be acceptance evidence) |
| APT | short | 59 | 15 | 1.432 | 4.601 | -0.227 | IS expectancy -0.227 < 0.0;  DSR 0.40194696935034036 < 0.65 |
| XPD | short | 30 | 16 | 1.386 | 4.425 | 0.807 | FDR q 0.26018558756769944 > 0.1;  DSR 0.43880163143309553 < 0.65;  OOS window 77.12d < 90.0d (too short to be acceptance evidence) |
| XPT | short | 26 | 15 | 1.272 | 3.935 | -1.013 | IS expectancy -1.013 < 0.0;  FDR q 0.24191082795489996 > 0.1;  DSR 0.32327896524153166 < 0.65 |
| SEI | short | 74 | 15 | 1.251 | 3.826 | 0.101 | FDR q 0.26018558756769944 > 0.1;  DSR 0.31080270577831326 < 0.65 |
| XAU | short | 27 | 11 | 1.201 | 3.643 | -0.293 | IS expectancy -0.293 < 0.0;  FDR q 0.18245526220909983 > 0.1;  DSR 0.14527188125695184 < 0.65 |
| ZEC | long | 171 | 59 | 1.135 | 3.430 | -0.192 | IS expectancy -0.192 < 0.0 |
| BNB | long | 176 | 52 | 1.068 | 3.204 | 0.431 | expectancy sign flips across panels (30m 0.0, 4h 1.0682) |
| LTC | short | 117 | 41 | 0.994 | 2.975 | 0.352 | FDR q 0.11652482758634083 > 0.1;  DSR 0.5979244339627856 < 0.65 |
| TRX | long | 202 | 52 | 0.984 | 2.939 | 0.509 | expectancy sign flips across panels (30m 0.0, 4h 0.9843) |
| PENDLE | short | 72 | 15 | 0.980 | 2.916 | -0.050 | IS expectancy -0.050 < 0.0;  FDR q 0.4668929849109979 > 0.1;  DSR 0.11883963302620892 < 0.65 |
| SNDK | short | 15 | 8 | 0.971 | 2.893 | -1.030 | IS expectancy -1.030 < 0.0;  FDR q None > 0.1;  DSR None < 0.65 |
| USDJPY | long | 22 | 6 | 0.960 | 2.847 | -0.300 | IS expectancy -0.300 < 0.0;  FDR q None > 0.1;  DSR 0.03968193661992271 < 0.65 |
| USDCAD | long | 16 | 7 | 0.955 | 2.833 | 0.109 | FDR q None > 0.1;  DSR 0.039336136344445334 < 0.65;  OOS boot CI95 lo None <= 0 |
| EWY | short | 10 | 3 | 0.942 | 2.812 | -1.009 | n_total 10 < 15;  oos_n 3 < 5;  IS expectancy -1.009 < 0.0 |
| FARTCOIN | short | 41 | 11 | 0.942 | 2.783 | -1.034 | IS expectancy -1.034 < 0.0;  FDR q 0.44847433608066556 > 0.1;  DSR 0.05842843701360384 < 0.65 |
| QQQ | short | 21 | 9 | 0.925 | 2.723 | -1.047 | IS expectancy -1.047 < 0.0;  FDR q 0.3268620479785368 > 0.1;  DSR 0.056036669577496416 < 0.65 |
| SOL | short | 123 | 39 | 0.823 | 2.509 | -0.204 | IS expectancy -0.204 < 0.0;  FDR q 0.11674807220807751 > 0.1;  DSR 0.35479239331204415 < 0.65 |
| DOGE | short | 144 | 43 | 0.679 | 2.166 | -0.095 | IS expectancy -0.095 < 0.0;  FDR q 0.26018558756769944 > 0.1;  DSR 0.2388024886559571 < 0.65 |
| SEI | long | 46 | 13 | 0.643 | 2.078 | 0.085 | FDR q 0.42124820608242947 > 0.1;  DSR 0.036454648211079944 < 0.65;  OOS boot CI95 lo -0.025482283719756194 <= 0 |
| BNB | short | 113 | 30 | 0.621 | 2.040 | -0.206 | IS expectancy -0.206 < 0.0;  FDR q 0.3020051488118848 > 0.1;  DSR 0.11035647154194178 < 0.65 |
| USDCHF | long | 21 | 5 | 0.572 | 1.928 | 0.425 | FDR q None > 0.1;  DSR 0.009725654753405494 < 0.65;  OOS boot CI95 lo None <= 0 |
| 1000BONK | short | 29 | 6 | 0.563 | 1.911 | 1.234 | FDR q None > 0.1;  DSR 0.009598821029728382 < 0.65;  OOS boot CI95 lo None <= 0 |
| EURCHF | long | 15 | 5 | 0.549 | 1.872 | -0.473 | IS expectancy -0.473 < 0.0;  FDR q None > 0.1;  DSR 0.009303801322267142 < 0.65 |
| AAVE | short | 115 | 37 | 0.543 | 1.882 | -0.529 | IS expectancy -0.529 < 0.0;  FDR q 0.42124820608242947 > 0.1;  DSR 0.09420444052963295 < 0.65 |
| UNI | long | 154 | 44 | 0.542 | 1.880 | -0.115 | IS expectancy -0.115 < 0.0;  OOS MaxDD -14.06R worse than -12.0;  FDR q 0.4143255385802448 > 0.1 |
| NATGAS | long | 28 | 14 | 0.530 | 1.854 | 0.000 | FDR q 0.5001519205257122 > 0.1;  DSR 0.025628286700736715 < 0.65;  OOS HAC p 0.25316331779696544 > 0.1 |
| XMR | long | 173 | 47 | 0.527 | 1.850 | -0.030 | IS expectancy -0.030 < 0.0;  FDR q 0.33866139640899984 > 0.1;  DSR 0.1638875096552942 < 0.65 |
| ARB | long | 48 | 13 | 0.525 | 1.840 | -0.156 | IS expectancy -0.156 < 0.0;  FDR q 0.6038035438288839 > 0.1;  DSR 0.025120375119731263 < 0.65 |
| BZ | long | 26 | 11 | 0.443 | 1.688 | -0.353 | IS expectancy -0.353 < 0.0;  FDR q 0.6173760526411857 > 0.1;  DSR 0.01477174138345658 < 0.65 |

## KILL

| Symbol | Side | Class | n tot | OOS n | OOS exp | OOS PF | Reason |
|---|---|---|---|---|---|---|---|
| XAG | long | COMMODITY | 15 | 0 | 0.000 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.000R < 0.8R |
| XPD | long | COMMODITY | 8 | 1 | 0.000 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.000R < 0.8R |
| COPPER | long | COMMODITY | 15 | 0 | 0.000 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.000R < 0.8R |
| ARM | short | EQUITY | 10 | 3 | 0.000 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.000R < 0.8R |
| HOOD | short | EQUITY | 11 | 5 | 0.000 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.000R < 0.8R |
| SPY | short | INDEX_ETF | 13 | 4 | -0.039 | 0.949 | non-positive expectancy in IS and OOS; OOS PF 0.949 < 1.0 |
| FARTCOIN | long | CRYPTO | 29 | 9 | -0.165 | 0.798 | non-positive expectancy in IS and OOS; OOS PF 0.798 < 1.0 |
| AUDUSD | short | FX | 19 | 6 | -0.227 | 0.723 | non-positive expectancy in IS and OOS; OOS PF 0.723 < 1.0; OOS avg MFE 0.789R < 0.8R |
| NZDUSD | short | FX | 26 | 8 | -0.353 | 0.584 | non-positive expectancy in IS and OOS; OOS PF 0.584 < 1.0 |
| TRUMP | long | CRYPTO | 18 | 6 | -0.384 | 0.562 | non-positive expectancy in IS and OOS; OOS PF 0.562 < 1.0 |
| HYPE | long | CRYPTO | 48 | 11 | -0.651 | 0.294 | non-positive expectancy in IS and OOS; OOS PF 0.294 < 1.0 |
| APT | long | CRYPTO | 65 | 11 | -0.661 | 0.289 | non-positive expectancy in IS and OOS; OOS PF 0.289 < 1.0 |
| BCH | long | CRYPTO | 149 | 24 | -0.672 | 0.271 | non-positive expectancy in IS and OOS; OOS PF 0.271 < 1.0; OOS avg MFE 0.747R < 0.8R |
| ONDO | short | CRYPTO | 84 | 19 | -0.768 | 0.205 | non-positive expectancy in IS and OOS; OOS PF 0.205 < 1.0; OOS avg MFE 0.604R < 0.8R |
| SOXL | short | INDEX_ETF | 17 | 5 | -1.009 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.000R < 0.8R |
| SOXL | long | INDEX_ETF | 10 | 1 | -1.009 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.070R < 0.8R |
| CL | short | COMMODITY | 10 | 3 | -1.012 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.587R < 0.8R |
| CL | long | COMMODITY | 20 | 5 | -1.012 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.785R < 0.8R |
| TAO | long | CRYPTO | 54 | 9 | -1.013 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0 |
| PAXG | long | CRYPTO | 12 | 2 | -1.013 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.480R < 0.8R |
| XPT | long | COMMODITY | 14 | 1 | -1.016 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.219R < 0.8R |
| AUDJPY | short | FX | 15 | 6 | -1.020 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.551R < 0.8R |
| USDJPY | short | FX | 22 | 6 | -1.022 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.118R < 0.8R |
| CADJPY | short | FX | 29 | 7 | -1.024 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.492R < 0.8R |
| AUDUSD | long | FX | 21 | 5 | -1.025 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.648R < 0.8R |
| CRCL | long | EQUITY | 17 | 1 | -1.025 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.242R < 0.8R |
| PLTR | long | EQUITY | 15 | 1 | -1.025 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.264R < 0.8R |
| USDCHF | short | FX | 18 | 3 | -1.029 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.619R < 0.8R |
| AUDJPY | long | FX | 29 | 6 | -1.030 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.797R < 0.8R |
| NZDUSD | long | FX | 24 | 6 | -1.031 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.620R < 0.8R |
| GBPJPY | short | FX | 18 | 7 | -1.031 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.401R < 0.8R |
| INTC | short | EQUITY | 13 | 6 | -1.032 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.409R < 0.8R |
| EURJPY | short | FX | 16 | 5 | -1.033 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.073R < 0.8R |
| TSLA | short | EQUITY | 13 | 2 | -1.034 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.074R < 0.8R |
| GBPUSD | short | FX | 17 | 3 | -1.036 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0 |
| GBPUSD | long | FX | 25 | 6 | -1.039 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.791R < 0.8R |
| TSM | short | EQUITY | 10 | 5 | -1.045 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0 |
| TSLA | long | EQUITY | 20 | 6 | -1.049 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.401R < 0.8R |
| INJ | short | CRYPTO | 68 | 8 | -1.049 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0 |
| 1000SHIB | long | CRYPTO | 8 | 2 | -1.052 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.199R < 0.8R |
| EURGBP | long | FX | 16 | 3 | -1.064 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.344R < 0.8R |
| TSM | long | EQUITY | 8 | 1 | -1.064 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.121R < 0.8R |
| COIN | long | EQUITY | 10 | 1 | -1.078 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.150R < 0.8R |
| AMZN | long | EQUITY | 19 | 5 | -1.090 | 0.000 | non-positive expectancy in IS and OOS; OOS PF 0.000 < 1.0; OOS avg MFE 0.488R < 0.8R |

## Cross-panel concordance (30m production-exact vs 4H horizon-matched)

- Cells comparable in both panels: **78**
- Expectancy **sign flips** between panels: **25** (sign agreement 68.0%)
- Positive expectancy in **both** panels: **20**

A cell that flips sign across the timeframe change is blocked from TIER A: the edge does not survive the change.

| Symbol | Side | 30m OOS exp | 4H OOS exp | 30m tier | 4H tier |
|---|---|---|---|---|---|
| XAG | short | 2.969 | 1.533 | B | B |
| XPD | short | 2.402 | 1.386 | B | B |
| XPT | short | 2.972 | 1.272 | INSUFFICIENT | B |
| XAU | short | 2.943 | 1.201 | B | B |
| AVAX | short | 1.338 | 1.195 | B | A |
| LTC | short | 2.029 | 0.994 | B | B |
| USDCAD | long | 2.886 | 0.955 | B | B |
| SOL | short | 0.161 | 0.823 | B | B |
| DOGE | short | 1.118 | 0.679 | B | B |
| BNB | short | 1.749 | 0.621 | B | B |
| AAVE | short | 0.856 | 0.543 | B | B |
| ETH | short | 1.722 | 0.374 | B | B |
| ADA | short | 1.088 | 0.361 | B | B |
| DOT | short | 1.652 | 0.329 | B | B |
| XRP | short | 0.985 | 0.327 | B | B |
| EURAUD | long | 1.580 | 0.294 | INSUFFICIENT | B |
| XMR | short | 1.237 | 0.258 | B | B |
| BTC | short | 1.981 | 0.242 | B | B |
| LINK | short | 0.696 | 0.184 | B | B |
| XLM | short | 0.982 | 0.176 | B | B |

## Class-level OOS aggregates (4H panel)

| Class | Side | OOS n | Expectancy (R) | PF | Win rate | MaxDD (R) | Calmar | Symbols |
|---|---|---|---|---|---|---|---|---|
| COMMODITY | long | 33 | 0.1503 | 1.209 | 29.0% | -6.11 | 0.76 | 8 |
| COMMODITY | short | 90 | 0.9340 | 2.797 | 48.7% | -17.36 | 4.20 | 8 |
| CRYPTO | long | 923 | 0.0662 | 1.090 | 26.9% | -81.31 | 0.75 | 40 |
| CRYPTO | short | 1027 | 0.2679 | 1.388 | 32.1% | -53.57 | 4.49 | 40 |
| EQUITY | long | 34 | -0.9594 | 0.084 | 2.9% | -31.48 | -1.04 | 22 |
| EQUITY | short | 104 | 0.5897 | 1.959 | 41.1% | -12.59 | 2.62 | 24 |
| FX | long | 80 | -0.3704 | 0.571 | 16.7% | -33.76 | -0.86 | 15 |
| FX | short | 79 | -0.5304 | 0.411 | 12.5% | -36.65 | -0.93 | 15 |
| INDEX_ETF | long | 7 | -1.0878 | 0.000 | 0.0% | -6.60 | -1.15 | 4 |
| INDEX_ETF | short | 25 | 0.5412 | 1.867 | 40.0% | -4.15 | 1.95 | 6 |

## Portfolio diagnostics (4H panel)

| Portfolio | n | Net R | Sharpe | MaxDD (R) | Win rate | PF |
|---|---|---|---|---|---|---|
| crypto_short_only | 3730 | 160.63 | 1.518 | -466.90 | 25.5% | 1.060 |
| crypto_short+fx_short | 4029 | 34.74 | 0.320 | -554.63 | 24.6% | 1.012 |
| crypto_short+index_both | 3854 | 132.85 | 1.239 | -466.90 | 25.3% | 1.048 |
| crypto_short+cmd_short | 3905 | 207.14 | 1.909 | -478.15 | 25.7% | 1.074 |
| crypto_short+equity_both | 4225 | 150.41 | 1.342 | -466.90 | 25.3% | 1.050 |
| crypto_short_all_classes | 5304 | 17.68 | 0.142 | -561.19 | 24.5% | 1.005 |
| all_cells | 9254 | 306.62 | 1.834 | -556.38 | 25.6% | 1.045 |

## Production-fidelity findings

1. **The Z2 gate is driven by the ML predictor, not archived liquidation.** `liqSource=synth_wt` on every served bar: the archived CoinGlass/orderflow overlay database (`data/orderflow_liq.duckdb`) is absent from this environment, so the engine falls back to `predict_tf_direct_liquidations`. Where the footprint parquet *does* carry archived `synthLongLiqUsd`/`synthShortLiqUsd`, the served values differ from them by a median of ~578% (long) and ~41% (short) in relative terms, with 0% exact matches over 12,984 bars. Every result below is therefore evidence about the predictor's behaviour, not about archived liquidation events.
2. **The production trend feed is short.** The engine fetches 300 Binance 4H bars (or a 90d FX window) for the HTF EMA89, so the causal EMA89 cannot warm over multi-year history. The 4H panel injects the full 4H series as the explicit trend feed so the warm-up is real; the 30m panel uses the engine's own short feed unchanged.
3. **Delta archives are not wired into the production loader.** Index/ETF/equity symbols fall through to blocked Yahoo live klines, so 49 of the 112 assets were loaded from the venue's own Delta archive through the production feature pipeline (`predict_tf_direct_liquidations` + `_enrich_orderflow_features`). Delta archives carry no per-bar OI, so the predictor's documented qvol fallback applies -- a stated degradation versus the Binance-served assets.
4. **Session costs are venue-derived, not duration-derived.** The overnight-gap premium is charged only when a hold actually crosses a session closure observed in that asset's own bar spacing. A 24/7 Delta perp that is held for 17 hours is not charged a gap premium; an MT5 FX hold that spans the daily close is.
5. **Per-asset chronological splits replace the global median calendar.** The previous shared calendar left the nominal multi-year assets with only ~12 days of OOS. Each asset is now split on its own bar coverage (50% IS / 25% VAL / 25% untouched OOS), giving a median OOS of 233.38 days.
6. **ATR semantics were realigned.** The engine's feed ATR is a simple mean of the last 14 true ranges and the tracker prefers it over its own Wilder ATR14; the harness now follows that preference order instead of using Wilder throughout.

## Known evidence gaps

- **17 assets have no local history at all** in any archive (Binance footprint, MT5, Delta) and therefore cannot be audited: ASML, CRWD, EWJ, GDX, GS, IBIT, IWM, JPM, LLY, NFLX, OPENAI, RENDER, SMCI, SMH, SOXS, XLE, XOM
- **1 assets have a local archive shorter than the 120-bar floor** and are excluded from the panel: ANT
- The 30m panel has only 42/112 assets and a median OOS of 13.01 days. It is a mechanics-parity panel, not multi-year acceptance evidence.
- The 4H panel is a *horizon-matched* replication (W36 at 4H = the same 6-day window as W288 at 30m), not the production timeframe. It is reported separately and must not be read as 30m production performance.

## Verdict

**1 cell(s) passed every Tier-A gate in the 4H panel.** Deployment is still **not** recommended. The blocking reasons are structural, not statistical:

- The evidence is **horizon-matched, not production timeframe**: the 4H panel rescales the Z window to W36 so it spans the same 6 days as the production W288 at 30m. The production-exact 30m panel cannot reach Tier A at all because its untouched OOS window is only ~13 days, which is the artefact the mandate explicitly rejects.
- The production-exact 30m panel yields **no** Tier-A cell once the minimum OOS-window length is enforced.
- Across both panels, 25 of 78 comparable cells **flip sign** between the production-exact and horizon-matched timeframes, and only 20 are positive in both.
- The Z2 gate consumed the **ML predictor's** synthetic liquidation, not archived liquidation events (the archived overlay database is absent), so these results characterise the predictor, not the underlying liquidation series.
- The OOS windows are **asset-specific** rather than one untouched shared calendar, so the cells are not mutually independent trials and the FDR correction across 182 cells is, if anything, generous.

The allowlist below is a **research priority list, not an approval to trade**.

## Files

- Machine-readable report: `liquidation_terminal/reports/z2_multiclass_2026-12-10.json`
- Per-cell allowlist CSV: `desk/z2_multiclass_allowlist_2026-12-10.csv`
- This report: `desk/Z2_MULTICLASS_AUDIT_2026-12-10.md`
