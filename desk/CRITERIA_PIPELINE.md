# THE FINAL CRITERIA PIPELINE — plain-language explanation (with diagram)
- **Author**: Arena.ai · 2026-12-08 · companion to CRITERIA_PIPELINE.svg, PLCC_SYSTEM.md, PREREGISTERED_FORMULATIONS.md

## ASCII DIAGRAM
```
            IDEA (any setup/direction)
                     │
                     ▼
        DISCOVERY: V1–V4 × both sides
        on fresh lanes only (≤900s)
                     │
                     ▼
        ┌─── STATISTICAL BAR ───┐◄──► ① N ≥ 6/symbol (≥8 pooled) — not luck
        │ all 6 criteria pass?  │      ② EV > 0 after friction — expectancy
        └───────────────────────┘      ③ HAC t ≥ 1.5 — real after autocorrelation
            │PASS          │FAIL       ④ DSR ≥ 0.50 (A+ 0.65) — real after the
            ▼              ▼                ~100-tests discount
   PRE-REGISTER      stays WATCH         ⑤ ≥ +0.3R over baseline — the
   (REG-xxx, 5 gates)(never offered)        confirmation must ADD value
            │                               ⑥ 3 fresh-window replications
            ▼
   LIVE GATES at trigger — all 6:
   G1 heat ≤ cap · G2 fresh stack · G3 feeds fresh · G4 blackout ·
   G5 narrative clean · G6 variant replay PASS
            │
            ▼
   GRADE = edge × gates
   A+ / A → CONFIRMED_PROPOSAL
   ARMED-B (edge real, a gate open) · NO-TRADE (binding fail printed)
```

## LAYER 1 — DOES THE EDGE EXIST? (the 6 statistical criteria; ALL must pass)
1. **N ≥ 6 per symbol (≥8 pooled)** — sample size. Below this, one lucky streak IS the whole
   statistic. N is the count of independent events, not bars.
2. **EV > 0** — expectancy: average R per trade AFTER the 0.01R friction model is positive.
   Win-rate alone is meaningless (80% WR with -4R losers is a losing system).
3. **HAC t ≥ 1.5** — the mean return must be distinguishable from zero AFTER correcting for
   autocorrelation (crypto returns cluster in time; naive t-stats overstate significance).
   1.5 = loose-but-real; 2.0 = conventional significance.
4. **DSR ≥ 0.50 (A+ ≥ 0.65)** — Deflated Sharpe Ratio: the probability the edge is still real
   AFTER discounting for how many configurations were tested this round (~100 cells: 5 variants
   × 2 sides × 2 buckets × 5 symbols). Test 100 ideas and some will look good by chance — DSR
   is the honest discount. 0.50 = more likely real than not after the discount.
5. **≥ +0.3R over baseline (PLCC-specific)** — the confirmation STEP must add at least 0.3R
   versus entering with NO confirmation (the C5 control). Otherwise the confirmation is
   decoration, not value.
6. **3-replication rule** — the same sign and comparable result in 3 INDEPENDENT fresh data
   windows. One window can be favorable by accident; three separate windows cannot easily be.

## LAYER 2 — MAY I TRADE IT NOW? (the 6 live gates; ALL must pass at trigger time)
- **G1** breaker: portfolio heat ≤ 1.0% equity cap (currently ENGAGED — heat $146.79 vs $49.40).
- **G2** fresh verified 1H EMA stack < 900s old (no archive substitutes).
- **G3** feed freshness: sweep-timing as_of < 6h; walls re-verified (the 16-day-stale catch).
- **G4** blackout-clear: outside FOMC/CPI/NVDA/BoJ code-calendar windows.
- **G5** narrative clean: no $50k weekly close / ETF-streak flip (suspension triggers).
- **G6** variant's own replay gate (e.g. V-A sweep-reaction walk-forward PASS).

## GRADES = the COMBINATION of both layers
- **A+** = registered edge + all 6 gates + DSR ≥ 0.65 → CONFIRMED_PROPOSAL (propose-only).
- **A** = registered edge + all 6 gates → CONFIRMED_PROPOSAL.
- **ARMED-B** = the edge is real (registered, or 3×-replicated exploratory) but ≥1 gate is
  open — published as armed/watch with the missing gate named.
- **NO-TRADE** = at least one binding fail — printed with the single reason.

## WHY TWO LAYERS
Statistics without gates = trading a real edge into an FOMC gap with 4.5× heat.
Gates without statistics = trading stories.
The pipeline enforces BOTH, fail-closed: nothing failing Layer 1 is ever offered;
nothing failing Layer 2 is ever executed — it waits, printed, and re-checks next cycle.
