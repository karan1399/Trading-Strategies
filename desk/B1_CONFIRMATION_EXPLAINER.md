# WHY BTC REQUIRES THE B1 CONFIRMATION — explained with real traces (2026-12-08)
- **Author**: Arena.ai · companion to BOOK_B_PLAYBOOK.md

## THE MECHANISM
Book B fades a short-squeeze: shorts get liquidated upward, price spikes — in a bear stack you
expect that spike to FAIL and price to resume falling. **B1 = the failure becoming FACT**: within
6 bars after the squeeze bar, price must close back below the pre-squeeze 4-bar mean. That close
is the entry. No close below = no trade.

## WHY BTC NEEDS IT (the numbers)
- **Naive baseline** (short every squeeze at the cascade close): N=29, **EV +0.01R**, WR 34%,
  DSR 0.31 — a coin flip with zero edge. The BTC squeeze-fade *population* is a mix of two
  populations: (a) squeezes that die immediately (the trade you want) and (b) squeezes that
  RUN (the start of a real up-leg — you get run over). Without a filter you buy both.
- **With B1**: N=12, **EV +0.44R**, WR 42%, DSR 0.75 — the confirmation selects population (a).
- **Clustering evidence**: 56% of adjacent baseline outcomes share the same sign — outcomes
  come in streaks (squeeze regimes). Conditioning on the reclaim-failure trades the favorable
  streak half and skips the unfavorable one. That's also why HAC deflates: the events are not
  independent, so a conditioning signal (which changes the population) is worth more than a
  threshold tweak (which doesn't).
- **Cost, honestly stated**: B1 halves the trade count (12 of 28 bear events confirmed) and the
  entry price is *lower* than the squeeze close (worse R:R on paper: wider stop from a lower
  entry). The EV improvement comes purely from **population selection**, not from a better fill.

## REAL TRACES FROM THE LANE (deterministic replay)
```
CASE WIN — squeeze bar 11-13 15:30 UTC, price 69,742 (SL would be 70,270)
  +1 bar: close 69,480 vs pre-mean 69,170 -> still above (squeeze holding)
  +2 bar: close 69,262 vs pre-mean 69,170 -> still above
  +3 bar: close 69,096 vs pre-mean 69,170 -> CONFIRMED -> ENTRY short
  outcome: +2.14R (full TP hit)

CASE LOSS — squeeze bar 11-14 17:30 UTC, price 65,675
  +1 bar: 65,687 vs 65,638 -> still above
  +2 bar: 65,256 vs 65,638 -> CONFIRMED -> ENTRY
  outcome: -1.01R (stopped; the 2.15:1 geometry takes its toll — that's priced into EV)

CASE NO-CONFIRMATION — squeeze bar 11-12 17:45 UTC, price 71,612
  +1..+6 bars: closes 71,900 / 71,842 / 71,432 / 71,678 / 71,626 / 71,962
  -> price NEVER closed back below the pre-mean: the squeeze KEPT RUNNING
  -> NO TRADE (this is exactly the case the naive baseline lost money on)
```

## CONFIRMATION TIMING (measured)
Delays when B1 fired: bar +1 ×3, +2 ×4, +3 ×2, +4 ×1, +6 ×2 — typically 1–2 bars (15–30 min)
after the squeeze. The 6-bar cap prevents chasing stale setups.

## WHY ETH DOESN'T NEED IT
ETH's baseline already works out of the box: N=32, EV +0.76R, DSR 0.94, WR 56% — on ETH the
squeeze-fade population is cleaner (adding B1 to ETH *lowers* EV to +0.54: the confirmation
mainly removes winners). Symbol asymmetry is measured, not assumed: **BTC = confirmed entries
only; ETH = immediate entries; both rules are in the playbook.**

## ONE-LINE SUMMARY
B1 doesn't improve the trade — it **declines the wrong trade**. On BTC, half of all squeeze-fades
run instead of dying; the reclaim-failure close is the mechanical signature of the ones that die.
