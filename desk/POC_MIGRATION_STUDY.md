# POC MIGRATION STUDY — does the Point-of-Control carry predictive info for the next candles? (2026-12-08 ~18:50Z)
- **Author**: Arena.ai · propose-only · data: 1h lanes (16 assets, lanes end ~Nov 22 + COPPER partial — lane-end history)
- **Method (honest approximation)**: volume profiles per UTC day built from OHLCV by distributing each candle's
  qvol uniformly across its high-low range (NO tick data — approximation disclosed); bin = 0.25×median ATR(1h).
  POC = highest-volume bin center. Migration = day-over-day POC change in ATR units. Tests: (T1) drift after
  ±0.5 ATR migration; (T2) naked-POC magnet + first-touch rejection; (T3) Book A0 (flush-cont SHORT) split by
  last-completed-day POC migration (down ≤ −0.25 ATR vs flat/up).

## T1 — MIGRATION DIRECTION → NEXT-DAY DRIFT: NOT a continuation signal
- Pooled (16 assets): after **down**-migration +0.06 ATR (zero edge); after **up**-migration **−0.19 ATR**
  (mild FADE tendency — up-migrating value tends to stall/revert next day: ETH −0.64, XRP −0.83, AUDUSD −0.54).
- Per-asset signs are mixed (dnWR 26–55%) → **migration direction alone is NOT a book. Recorded as a
  negative result: POC migration is a follower, not a leader** (it confirms after price has already moved).

## T2 — NAKED POC: the revisit lore FAILS at 3 days, but the REJECTION works
- Naked rate: 19–35% of sessions leave an untouched POC. **P(visited within 3 days | naked) = 13–50%,
  pooled mean 35%** — the classic "naked POC gets visited" lore is NOT confirmed on 1h-approximated daily
  profiles at a 3-day horizon (metals lowest: XAG 13%, XPT 21%). Honest negative for the magnet trade.
- **The tradable part — first-touch rejection**: when price touches the prior day's POC, the touch bar CLOSES
  back on the approach side (rejection) at:
  - from below: **XRP 83% · GBPUSD 83% · SOL 69% · BTC 67% · AUDUSD 67% · ETH 56%** (N≥6 each)
  - from above: SOL 86% · AVAX 71% · ETH 67% · USDJPY 62%
  → **POC behaves as a rejection shelf, not a magnet** (~2/3 pooled). Usable as a LOCATION FILTER for the
  squeeze-fade books (Book B at prior-day POC = the highest-quality location).

## T3 — THE FINDING: Book A is ~2.4× better when the POC is NOT already rolling over
| Asset | A0 EV when POC already migrating DOWN | A0 EV when POC flat/up (value intact) |
|---|---|---|
| XAU | +0.04 (N6) | **+1.35 (N12)** |
| SOL | +0.08 (N13) | **+1.18 (N9)** |
| XRP | +0.41 (N15) | **+1.24 (N7)** |
| AUDUSD | +0.00 (N13) | **+0.87 (N7)** |
| XAG | +0.72 (N10) | +0.88 (N10) |
| ETH | +0.57 (N10) | +0.05 (N10) ← opposite |
| DOGE | +0.70 (N18) | −0.02 (N13) ← prefers down |
| **Pooled** | **≈ +0.28** | **≈ +0.66** |
**Mechanism (narrative)**: if value has ALREADY been migrating lower for a day, the liquidation flush is the
*confirmation* of a move already in progress — much of the continuation is spent. If value is still INTACT
(POC holding) when the flush hits, the flush is a *surprise* against intact value — the continuation is the
repricing. Exceptions (ETH, DOGE) noted; split Ns are small.

## VERDICTS (fail-closed)
1. POC-migration direction standalone: **NO-TRADE** (negative result recorded).
2. Naked-POC magnet trade: **NO-TRADE** at 3d horizon (lore not confirmed); re-test at 7–10d when archive repaired.
3. POC-touch rejection ~65% pooled: **EXPLORATORY** — add "price at prior-day POC" as location context to
   Book B candidates; accumulate N before grading.
4. **Book A value-intact filter (POC flat/up at flush time): EXPLORATORY-POSITIVE, ARMED-B** — promotes to
   registry when pooled split N ≥ 30 per side on accumulated lanes; flag ETH/DOGE as exceptions to re-test.
- Grading honesty: all cells small-N, HAC bar unmet, OHLCV-approximated profiles, lanes stale (archive freeze
  registered). No execution claims. This study ADDS to the broken-lore register: two popular profile concepts
  (naked-POC magnet, migration-continuation) do NOT replicate on this data.
