# Liquidation x HTF — Relation & Trade Formulation

**Data:** synthetic 4h liquidations (1m cascade detector) × 4h footprint HTF (EMA89/233) · ['BTCUSDT', 'ETHUSDT'] · 2024→2026 · cascade = top 90% of total liquidation notional (rolling 252 bars) · cost 0.16% · ATR stop + 2R TP · IS/OOS 75/25

## Descriptive relation: forward return after a cascade, by direction × HTF regime

Mean log forward return after a cascade bar (h=4,8,16 4h bars). Positive = price rose after the event.

### BTCUSDT h=4
| cascade dir / HTF | n | mean fwd ret |
|---|---|---|
| long/up | 506 | +0.219% |
| long/down | 401 | +0.223% |
| short/up | 158 | +0.256% |
| short/down | 122 | +0.039% |

### BTCUSDT h=8
| cascade dir / HTF | n | mean fwd ret |
|---|---|---|
| long/up | 506 | +0.356% |
| long/down | 401 | +0.307% |
| short/up | 158 | +0.613% |
| short/down | 122 | -0.406% |

### BTCUSDT h=16
| cascade dir / HTF | n | mean fwd ret |
|---|---|---|
| long/up | 506 | +0.588% |
| long/down | 401 | +0.399% |
| short/up | 158 | +1.004% |
| short/down | 122 | -0.454% |

### ETHUSDT h=4
| cascade dir / HTF | n | mean fwd ret |
|---|---|---|
| long/up | 153 | +0.317% |
| long/down | 245 | +0.403% |
| short/up | 168 | +0.734% |
| short/down | 102 | +0.412% |

### ETHUSDT h=8
| cascade dir / HTF | n | mean fwd ret |
|---|---|---|
| long/up | 153 | +0.354% |
| long/down | 245 | +0.131% |
| short/up | 168 | +1.092% |
| short/down | 102 | -0.197% |

### ETHUSDT h=16
| cascade dir / HTF | n | mean fwd ret |
|---|---|---|
| long/up | 153 | +0.517% |
| long/down | 245 | -0.155% |
| short/up | 168 | +1.805% |
| short/down | 102 | -0.458% |

## Trade formulations (OOS)

| Formulation | h4 OOS R | h4 t | h8 OOS R | h8 t | h16 OOS R | h16 t |
|---|---|---|---|---|---|---|
| FADE | +0.098 (t+2.5) | +0.114 (t+2.3) | +0.095 (t+1.7) |
| RIDE | -0.072 (t-2.1) | -0.077 (t-1.7) | -0.125 (t-2.2) |
| C1_fade_vs_trend | +0.170 (t+3.0) | +0.272 (t+3.7) | +0.309 (t+3.6) |
| C2_ride_w_trend | -0.018 (t-0.4) | +0.048 (t+0.7) | +0.080 (t+0.9) |
| C4_fade_w_trend | +0.037 (t+0.7) | -0.019 (t-0.3) | -0.083 (t-1.1) |

## Interpretation

**Best formulation: C1_fade_vs_trend at h=16** — OOS meanR **+0.309R**, t **+3.62**, n=152, PF 2.09, win 60%. A tradeable formulation needs positive OOS R with |t|>2.

The descriptive table shows the liquidation→HTF relation: how forward returns after a cascade depend on whether the cascade is a long-liq dump or short-liq spike, and whether the HTF is up or down. The formulations test whether conditioning the trade on that relation (fade vs ride, trend-filtered) produces an edge.
