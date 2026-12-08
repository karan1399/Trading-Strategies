# FLUSH DYNAMICS — post-flush POC trajectory + close-below-flush-candle confirmations (2026-12-08 ~19:45Z)
- **Author**: Arena.ai · propose-only · answers operator's question: "after a liquidation flush, how does the
  POC move downward / closing below flush candle at different timeframes?"
- **⚠ RENDER DISCLOSURE**: archive lanes are RE-RENDERED between fetches (BTC A0 N17→N42 across today's runs
  on the same nominal window). Family directions replicate across renders; exact per-cell numbers are
  render-sensitive. **REGISTER UPDATE: archive re-rendering joins the broken-equipment register — studies must
  pin a cached render; execution rules must verify on the live render at trade time.**
- Method: flush events = long-liq z≥2.0/96-bar, 75th-pct floor, 8-bar cooldown, BEAR stack per TF (1h: 89/233/
  356/932 · 30m: 178/466/712 · 4h: 89/233/534); rolling 24h volume-profile POC (OHLCV approx, 0.25-ATR bins);
  SL flush-high +0.5 ATR, TP 2.15R; horizons 96/192/24 bars. Audit gate PASS (micro feeds 502 unchanged).

## ANSWER 1 — DOES THE POC FOLLOW PRICE DOWN AFTER A FLUSH? YES (mechanism confirmed)
- Pooled median post-flush POC migration: **−0.54 ATR within 12h** (1h).
- P(POC drops ≥0.5 ATR within 12 bars | flush) = **50%** vs 41% unconditional baseline → flushes accelerate
  value migration downward ~9pp above random. Value FOLLOWS price after a flush — acceptance, not just spike.
- Forensic split (look-ahead-labeled, context only): A0 EV when POC followed down +0.24 vs held +0.01 pooled —
  direction right but PER-ASSET UNSTABLE (ETH inverted: follow −0.42/held +0.18; XAU inverted: follow +0.79/
  held +1.62; XPT aligned: +1.44 vs +0.25) → **NOT promotable as a gate**; the PRE-flush value-intact filter
  (POC_MIGRATION_STUDY.md) remains the better POC lens.

## ANSWER 2 — "CLOSE BELOW THE FLUSH CANDLE" AS CONFIRMATION (1h, per asset)
Base rates pooled: P(next bar closes below flush CLOSE) = 43% · P(within 3 bars closes below flush LOW) = 41%.
| Asset | A0 immediate | A next-close | A 3-bar-low | verdict |
|---|---|---|---|---|
| **XRP** | +0.59 (WR51) | +0.95 (WR67) | **+1.00 (WR73)** | confirmation pays → track 3-bar-low variant |
| **XAU** | +1.04 (WR65) | +1.34 (WR80) | **+1.41 (WR82)** | both work; confirmation variant tracked |
| **BTC** | +0.08 (WR36) | **+0.28** | +0.24 | confirmation ~3× the baseline |
| **ETH** | −0.01 | +0.12 | **+0.40 (WR50)** | confirmation RESCUES ETH (baseline dead this render) |
| EURUSD | −0.11 | +0.09 | **+0.19** | confirmation flips FX from pass→candidate |
| AUDUSD | −0.11 | +0.10 | +0.06 | same pattern |
| SOL | +0.39 | +0.38 | +0.07 | immediate entry (waiting bleeds EV) |
| XAG | +0.80 | +0.79 | −0.02 | immediate entry |
| XPT | +0.78 | −0.07 | −0.28 | **immediate entry — waiting hurts badly** |
| DOGE | +0.21 | +0.16 | +0.55 | 3-bar-low variant interesting (N12) |
| GBPUSD/USDJPY/AVAX/COPPER/CL | ≤0 everywhere | | | no flush-join book this render |
**Pattern**: on metals-with-strong-baseline + crypto, waiting costs EV (the flush IS the entry); on XRP/XAU/
ETH/BTC/FX the confirming close adds WR and EV. This is the SAME asset-specific structure as the 15m B1 study.

## ANSWER 3 — TIMEFRAME DIAL for flush-join (this render)
- **30m: immediate entry is fine** — A0 positive nearly board-wide (XAG +1.03/WR65, DOGE +0.60, ETH +0.65,
  BTC +0.54, CL +0.57, BZ +0.46, AVAX +0.38); confirmations mixed (help CL +1.62/WR83, BZ +0.93, XAU +1.09,
  XRP 3-low +1.16/WR69; hurt SOL, NATGAS).
- **1h: confirmation adds value** on the assets above; immediate on XAG/XPT/SOL.
- **4h: too few samples (N4–19), evidence weak** — no rules adopted; accumulate.
- 30m POC-trajectory fields returned degenerate (24h window = 48 bars on a 51d lane → POC12 ~0 artifacts) —
  30m POC dynamics UNAVAILABLE honestly; 1h only.

## RULES UPDATE (per asset, flush-join — all EXPLORATORY-POSITIVE, ARMED-B, render-sensitive)
1. XRP: flush in bear stack → wait for close below flush LOW (≤3 bars) → entry. (+1.00/WR73)
2. XAU: flush → immediate entry stays registered; 3-bar-low variant tracked for promotion. (+1.04/+1.41)
3. BTC: flush → wait for next-bar close below flush close → entry. (+0.28)
4. ETH: flush → 3-bar-low confirmation REQUIRED. (+0.40; baseline dead this render)
5. XAG/XPT/SOL/DOGE: flush → immediate entry; do NOT wait.
6. FX (EUR/AUD): flush-join only WITH confirmation; GBP/USDJPY/AVAX/COPPER: NO-TRADE this render.
7. Grading honesty: HAC ≥1.5 unmet; confirmation-variant cells N7–31; render re-rendering disclosure above.
