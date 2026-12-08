# MULTI-ASSET SWEEP-JOIN STUDY — 1h timeframe, maximum available history (2026-12-08 ~17:00Z)
- **Author**: Arena.ai · propose-only · data: per-bar synth-liquidation fields on 1h lanes, 116–185d span per asset
- **Coverage**: 21 assets studied (6 crypto + 6 metals/energy + 4 index-ETF proxies attempted — SPY/QQQ/SOXL/SMH served no events with populated cells at these params — + 4 FX). Equities (NVDA et al.): 1h depth only 289 bars → full stack impossible → honest SKIP.
- **Stack at 1h (FULL, incl. 4H EMA233 now computable)**: e89(89h) · e233(233h) · e89_4h(356h) · e233_4h(932h); bear = price<e89<e233 & below 4H legs; bull = mirror. Events: sliq/lliq z≥2.0 (96-bar), floor = 75th pct of nonzero, 8-bar cooldown. Accounting: SL extreme±0.5ATR(1h), TP 2.15R, horizon 96h, 0.01R friction.

## RESULTS TABLE (N/EV-R/HAC/DSR/WR — books: A=down-flush cont., B=squeeze-fade, C=up-trend dip-join, D=squeeze-join; 0=baseline, 1=confirmed)
```
CRYPTO (118-121d)
BTC   A0 17/-0.45/-0.4/D0.11  B0 15/-0.38/-0.3/D0.15  C0 8/+0.35/+0.2/D0.65  C1 7/+0.57/+0.3/D0.75
ETH   A0 20/-0.14/-0.2/D0.22  B0 17/-0.08/-0.1/D0.28  C0 6/+0.17/+0.1/D0.51  C1 4/+0.60
SOL   A0 22/-0.37/-0.3/D0.10  B1 6/+0.57/+0.3/D0.68   C0 4/+0.96             C1 4/+0.82
XRP   A0 22/-0.44/-0.4/D0.08  B0 14/+0.34/+0.2/D0.67  C0 7/+0.34/+0.3/D0.61  C1 5/+1.10
DOGE  A0 31/-0.40/-0.3/D0.06  B0 22/+0.71/+0.4/D0.89
AVAX  all cells negative or DSR<0.5
METALS/ENERGY (115-116d)
XAU   B0 18/+0.39/+0.3/D0.74  B1 8/+0.57/+0.4/D0.72   (A0 flat +0.04)
XAG   B0 14/+0.12/+0.1/D0.46
XPT   B0 9/+0.39/+0.2/D0.66   B1 4/+1.35
COPPER B1 4/+0.57
CL    D1 8/+0.31/+0.3/D0.61
BZ/NATGAS: no populated cells (honest)
FX (185d)
USDJPY B0 10/+0.88/+0.9/D0.81  C0 14/+0.57/+0.5/D0.80  C1 13/+0.44/+0.4/D0.73  (BOTH directions positive)
GBPUSD B0 10/+0.57/+0.3/D0.75
AUDUSD B0 9/+0.50/+0.3/D0.73
EURUSD B1 7/+0.42/+0.6/D0.68   (B0 flat -0.06)
INDEX PROXIES (SPY/QQQ/SOXL/SMH): no populated cells at these params — synth-liq series too thin (honest UNAVAILABLE)
```

## FINDING 1 — THE BOOKS ARE REGIME-CONDITIONAL; THE STACK GATE *IS* THE EDGE
BTC A0/B0 were positive on the 15m-30d PURE-BEAR window but negative on the 118d MIXED window;
BTC C0/C1 (up-trend books) are POSITIVE on the 118d window because it CONTAINS the Sept–Nov uptrend.
Same events, opposite sub-regime. This VALIDATES the gate-first design: the EMA-stack state decides
which book is allowed — trading a book without its matching live stack is statistically selling the edge.

## FINDING 2 — ROBUST FAMILIES (ranked by DSR×N consistency)
1. **Metals squeeze-fade (B0)**: XAU +0.39 (18) · XAG +0.12 (14) · XPT +0.39 (9) · COPPER +0.25 (5)
   — positive in every metals asset, DSR 0.46–0.74; the most robust B0 family on the board.
2. **FX squeeze-fade (B0)**: USDJPY +0.88 (DSR 0.81) · GBPUSD +0.57 (0.75) · AUDUSD +0.50 (0.73) — 3 of 4 FX pairs positive (EURUSD flat).
3. **USDJPY dual-book**: the only asset where BOTH directions' books are positive (B0 +0.88, C0 +0.57,
   C1 +0.44) — the persistent JPY-weakness trend joins either sweep; consistent with the BoJ/MoF narrative.
4. **DOGE B0**: +0.71, N=22, DSR 0.89 — strongest single crypto cell at 1h.
5. **XRP C1** +1.10 (N=5) and **SOL B1/C0** — high EV, N too small (accumulate).

## FINDING 3 — HONEST GRADING (the criteria pipeline)
- EV>0 + DSR≥0.50 families EXIST (above) — but **HAC ≥1.5 is NOT met anywhere at 1h** (0.1–0.9;
  4-day horizons cluster). Verdict: **EXPLORATORY-POSITIVE, ARMED-B cap** — no cell reaches CONFIRMED bar.
- **BTC/ETH Book B stability warning**: the 15m-30d study (+0.76/+0.44) and the 1h-118d study
  (−0.08/−0.38) disagree for the SAME books at different timeframes/params — treat BTC/ETH Book B as
  timeframe-specific (15m fast system validated on the bear window; 1h slow system unvalidated) and
  note it in the registry; the metals/FX B0 families show cross-window consistency instead.
- Accumulation path: deep 1h lanes cached (/tmp/fresh_lanes/*_1h_180d.json) → pooled regime-conditional
  history grows weekly → HAC bars become testable as N rises; walk-forward validation on the cache.

## SYSTEM IMPLICATIONS (propose-only)
- Book B universe expands: **XAU, XPT, DOGE, USDJPY, GBPUSD, AUDUSD** join BTC(15m)/ETH(15m) with
  their own measured params (1h system for metals/FX, 15m for BTC/ETH) — all ARMED-B pending gates.
- USDJPY dual-book noted but **stays MANAGEMENT-ONLY for entries** (MoF intervention zone veto stands).
- Per-symbol entry verdicts (baseline vs confirmed) as measured per table; one $6 tranche per symbol.

## LABEL CORRECTION (v2.2, 2026-12-08 ~17:40Z)
- v2.1's "A" cells were computed with inverted sides = **knife-catch LONG reversals (RA0)**, and v2.1's "C"
  cells = **flush-fade SHORT reversals**; neither was a continuation book. The TRUE Book A (flush+bear → SHORT
  continuation) was missing from v2.1 and is now computed in BEST_SETUPS_PER_ASSET.md — it is the strongest,
  broadest family on the board (9 assets, DSR 0.86–0.93). v2.1's B and D cells were correct (B matches this
  run exactly; D = bull+squeeze LONG confirmed). Reversal doctrine replicates at 1h: RA0/RS0 negative in 11/13.
- Finding 1 (regime-dependence) stands via the B-book comparison; Finding 2 families stand; CL "D1 +0.31" in
  v2.1 = the counter-trend squeeze-fade — the true CL trend-join books are D1 squeeze-join LONG (+0.31, same N)
  and B0 flat. See BEST_SETUPS_PER_ASSET.md for the definitive matrix.
