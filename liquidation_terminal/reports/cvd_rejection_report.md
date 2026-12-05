# CVD-Peak-High Rejection Test (short)

**Pattern:** HTF downtrend → mark previous CVD high (high of CVD-peak candle) → price TESTS the level but NO candle closes above it (rejection) → SHORT. Trend-aligned (short in downtrend) = TC-09-compliant.

**Universe:** 27 4h assets · CVD = rolling sum of delta (24 bars) · maxwait=32 · cost 0.11% · IS/OOS 75/25 · SHORT with ATR stop/time-stop

**Control:** identical rejection logic but level = a *random* prior candle high. If CVD-peak level is special for rejection, CVD OOS R > control OOS R.

## OOS results

| Config | CVD meanR | CVD t | CVD n | Control meanR | Ctrl t | Ctrl n |
|---|---|---|---|---|---|---|
| cvd_tnone_h8_sl0.0 | +0.0542 | +1.29 | 2740 | +0.0111 | +0.23 | 1803 |
| cvd_tnone_h8_sl2.0 | +0.0575 | +3.39 | 2740 | +0.0189 | +0.95 | 1803 |
| cvd_tnone_h16_sl0.0 | +0.0468 | +0.74 | 2740 | -0.0782 | -0.96 | 1803 |
| cvd_tnone_h16_sl2.0 | +0.0728 | +3.42 | 2740 | +0.0340 | +1.29 | 1803 |
| cvd_tnone_h32_sl0.0 | -0.1400 | -1.46 | 2740 | -0.0616 | -0.51 | 1803 |
| cvd_tnone_h32_sl2.0 | +0.0432 | +1.65 | 2740 | +0.0508 | +1.53 | 1803 |
| cvd_tema89_h8_sl0.0 | +0.1247 | +2.32 | 1534 | +0.0430 | +0.73 | 1305 |
| cvd_tema89_h8_sl2.0 | +0.0855 | +3.74 | 1534 | +0.0250 | +1.05 | 1305 |
| cvd_tema89_h16_sl0.0 | +0.0502 | +0.61 | 1534 | +0.0072 | +0.07 | 1305 |
| cvd_tema89_h16_sl2.0 | +0.0771 | +2.79 | 1534 | +0.0558 | +1.75 | 1305 |
| cvd_tema89_h32_sl0.0 | -0.1862 | -1.37 | 1534 | +0.0156 | +0.11 | 1305 |
| cvd_tema89_h32_sl2.0 | +0.0279 | +0.81 | 1534 | +0.0722 | +1.81 | 1305 |
| cvd_tema233_h8_sl0.0 | +0.1094 | +2.10 | 1669 | +0.0702 | +1.16 | 1275 |
| cvd_tema233_h8_sl2.0 | +0.0726 | +3.35 | 1669 | +0.0360 | +1.48 | 1275 |
| cvd_tema233_h16_sl0.0 | +0.0535 | +0.65 | 1669 | +0.0152 | +0.15 | 1275 |
| cvd_tema233_h16_sl2.0 | +0.0674 | +2.51 | 1669 | +0.0504 | +1.57 | 1275 |
| cvd_tema233_h32_sl0.0 | -0.1328 | -1.04 | 1669 | -0.0261 | -0.18 | 1275 |
| cvd_tema233_h32_sl2.0 | +0.0068 | +0.21 | 1669 | +0.0392 | +0.98 | 1275 |

## Interpretation

**18 configs tested. 15 positive CVD OOS. 12/18 CVD configs beat their random-high control.** A real rejection edge must show (1) positive OOS meanR after cost, and (2) CVD-peak level outperforming the random-high control for rejection. If CVD ≈ control, the rejection is just 'any resistance holding', not orderflow-specific.
