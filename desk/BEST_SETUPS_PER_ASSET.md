# BEST SETUP PER ASSET — trade-level stats (2026-12-08 ~17:40Z)
- **Author**: Arena.ai · propose-only; operator executes · companion to MULTI_ASSET_STUDY.md (v2.2 corrected matrix)
- **Method**: 1h lanes 116–185d (full stack incl. 4H EMA233); events z≥2.0/96-bar, 75th-pct floor, 8-bar cooldown;
  SL beyond extreme ±0.5 ATR(1h), TP 2.15R, 96h horizon, 0.01R friction. "Best" = highest-EV cell among
  trend-join books with N≥4 & EV>0 (QUALIFIED = DSR≥0.50). Selection is in-sample → treat as ranking; DSR is
  the deflated lens; HAC≥1.5 remains UNMET → all cells stay **EXPLORATORY-POSITIVE, ARMED-B**.

## ⚠ LABEL CORRECTION (v2.2 — supersedes the book labels in MULTI_ASSET_STUDY.md v2.1)
The v2.1 table's "A" cells were computed with inverted sides: they were **knife-catch LONGs in a bear stack
(RA0 — a reversal baseline)**, not flush-continuation shorts; its "C" cells were **flush-fade SHORTs in a bull
stack (also reversal)**. The TRUE Book A (flush+bear → SHORT continuation, the original PLCC join-the-trend
book) had never been computed at 1h. Now computed — **it is the strongest family on the board**. B/D cells
were correct in v2.1 (B numbers match this run exactly; D = bull+squeeze LONG confirmed). Reversal baselines
(RA0/RS0) are negative in 11/13 assets → the PLCC v1.1 doctrine (join, don't catch) **replicates at 1h**.

## MASTER TABLE — best setup per asset ($@6 = ΣR × $6 tranche risk; MCL = max consecutive losses)
| Asset | Best setup | TF | N | WR | PF | EV/trade | ΣR | R/mo | ≈$@6 | DSR | MCL | Live stack | Status |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **BTC** | **A1 flush-cont SHORT (confirmed)** | 1h | 16 | 56% | 2.56 | **+0.69** | +11.0 | +2.8 | **+66** | 0.86 | 4 | BEAR | **←REGIME-ACTIVE** |
| **ETH** | **B0 squeeze-fade SHORT (15m system)** | 15m | 11 | 55% | 2.54 | +0.71 | +7.8 | +16.5 | +47 | 0.80 | 3 | MIXED | gated (15m stack) |
| **SOL** | **A1 flush-cont SHORT (confirmed)** | 1h | 19 | 63% | 3.31 | **+0.86** | +16.3 | +4.1 | **+98** | 0.91 | 4 | MIXED | gated |
| **XRP** | **A1 flush-cont SHORT (confirmed)** | 1h | 21 | 62% | 3.31 | **+0.89** | +18.7 | +4.8 | **+112** | 0.92 | 2 | BEAR | **←REGIME-ACTIVE** |
| **DOGE** | **B0 squeeze-fade SHORT (baseline)** | 1h | 22 | 55% | 2.54 | **+0.71** | +15.6 | +3.9 | **+94** | 0.89 | 4 | MIXED | gated |
| AVAX | D1 squeeze-join LONG | 1h | 17 | 35% | 1.23 | +0.14 | +2.4 | +0.6 | +14 | 0.48 | 7 | MIXED | BELOW-DSR-BAR |
| **XAU** | **A0 flush-cont SHORT (baseline)** | 1h | 18 | 61% | 3.33 | **+0.92** | +16.5 | +4.3 | **+99** | 0.90 | 2 | BEAR | **←REGIME-ACTIVE** |
| **XAG** | **A0 flush-cont SHORT (baseline)** | 1h | 20 | 60% | 2.98 | **+0.80** | +16.0 | +4.2 | **+96** | 0.91 | 4 | BEAR | **←REGIME-ACTIVE** |
| **XPT** | **A0 flush-cont SHORT (baseline)** | 1h | 14 | 57% | 3.20 | **+0.84** | +11.8 | +3.1 | **+71** | 0.87 | 2 | BEAR | **←REGIME-ACTIVE** |
| CL | D1 squeeze-join LONG | 1h | 8 | 50% | 1.61 | +0.31 | +2.5 | +0.6 | +15 | 0.61 | 2 | MIXED | gated, small-N |
| COPPER | B1 squeeze-fade SHORT | 1h | 4 | 50% | 2.12 | +0.57 | +2.3 | +0.6 | +14 | 0.00 | 1 | BEAR | BELOW-DSR-BAR (tiny N) |
| **EURUSD** | **B1 squeeze-fade SHORT (confirmed)** | 1h | 7 | 57% | 1.98 | +0.42 | +3.0 | +0.5 | +18 | 0.68 | 1 | BEAR | **←REGIME-ACTIVE** |
| **GBPUSD** | **B0 squeeze-fade SHORT (baseline)** | 1h | 10 | 50% | 2.12 | **+0.57** | +5.7 | +0.9 | **+34** | 0.75 | 4 | BEAR | **←REGIME-ACTIVE** |
| USDJPY | B0 squeeze-fade SHORT | 1h | 10 | 60% | 3.18 | **+0.88** | +8.8 | +1.4 | **+53** | 0.81 | 1 | MIXED | **mgmt-only (MoF veto)** |
| **AUDUSD** | **A1 flush-cont SHORT (confirmed)** | 1h | 19 | 53% | 2.58 | **+0.69** | +13.1 | +2.1 | **+79** | 0.89 | 3 | BEAR | **←REGIME-ACTIVE** |
| SPY/QQQ/SOXL/SMH | — | — | **UNAVAILABLE — 0 bars served** at 1h-180d/1h-90d/15m-30d | | | | | | | | | | |
| BZ / NATGAS | — | — | no trend-join cell with N≥4 & EV>0 (honest) | | | | | | | | | | |

## READING THE NUMBERS
- **EV/trade** = expectancy in R (risk units). **ΣR** = sum over all 118–185d trades; **R/mo** normalizes span.
- **≈$@6** = ΣR × $6 (your $6-risk tranche at 0.01 lots) — e.g. XRP A1 would have returned ≈$112 on $6 risk
  over ~4 months at 21 trades. **This is in-sample history, not a forecast.**
- **PF** = gross profit / gross loss; **MCL** = worst losing streak (size tranches to survive it ×$6).
- **WR<50% with PF>2** is normal here: the 2.15R TP geometry pays for many small stops.

## THE HEADLINE — BOOK A IS THE STRONGEST, BROADEST FAMILY (the original join-the-trend book, at 1h)
Flush-continuation in the direction of the stack: **A1 confirmed** on BTC (+0.69/16), SOL (+0.86/19),
XRP (+0.89/21), AUDUSD (+0.69/19); **A0 baseline** on XAU (+0.92/18), XAG (+0.80/20), XPT (+0.84/14);
ETH A0 (+0.31/20), DOGE A1 (+0.63/30, DSR 0.93). **9 assets, DSR 0.86–0.93, PF 2.5–3.3, WR 53–63%** —
and the mirror reversal baseline (knife-catch) is negative in the same assets. Cross-asset replication is
the strongest robustness evidence in the program to date (family-level 3-replication satisfied; per-cell
HAC still <1.5 → ARMED-B cap unchanged).

## PER-ASSET CANDIDATE LADDER (all trend-join cells, N≥4, EV>0, sorted by EV)
```
BTC   : A1 N16 +0.69/D0.86 | A0 N17 +0.22/D0.59            (15m system: B1 cached N6 +0.71/D0.75, B0 +0.04 flat)
ETH   : C0 N6 +0.57/D0.68 | A0 N20 +0.31/D0.70 | A1 N20 +0.13/D0.49   (15m system: B0 +0.71/D0.80, B1 +0.57)
SOL   : A1 N19 +0.86/D0.91 | B1 N6 +0.57/D0.68 | A0 N22 +0.53/D0.86 | D0 N9 +0.21 | B0 N19 +0.15
XRP   : A1 N21 +0.89/D0.92 | A0 N22 +0.68/D0.89 | B0 N14 +0.34/D0.67
DOGE  : B0 N22 +0.71/D0.89 | A1 N30 +0.63/D0.93 | D1 N6 +0.57 | A0 N31 +0.40/D0.83
XAU   : A0 N18 +0.92/D0.90 | A1 N18 +0.83/D0.90 | B1 N8 +0.57/D0.72 | B0 N18 +0.39/D0.74
XAG   : A0 N20 +0.80/D0.91 | A1 N20 +0.79/D0.91 | B1 N4 +0.38 | B0 N14 +0.12
XPT   : A0 N14 +0.84/D0.87 | A1 N14 +0.59/D0.81 | B0 N9 +0.39/D0.66 | B1 N4 +1.35
CL    : D1 N8 +0.31/D0.61 | D0 N8 +0.17/D0.51 | B0 N6 +0.04
EURUSD: B1 N7 +0.42/D0.68 | D0/D1 N11 +0.14 | A0 N23 +0.01
GBPUSD: B0 N10 +0.57/D0.75 | C0 N16 +0.17 | B1 N8 +0.17 | D0 N18 +0.10
USDJPY: B0 N10 +0.88/D0.81 | D1 N20 +0.25/D0.61 | D0 N21 +0.04   (MoF-zone veto on entries)
AUDUSD: A1 N19 +0.69/D0.89 | B0 N9 +0.50/D0.73 | B1 N7 +0.40 | A0 N20 +0.31 | C1/D0/D1 small
AVAX  : D1 N17 +0.14/D0.48 (below bar)
```

## LANE-STABILITY NOTE (15m)
BTC/ETH 15m cached lanes were rewritten by the watcher since the Dec-6 study (1,365→1,787/1,687 bars):
today's 15m recompute differs from the registered BOOK_B_PLAYBOOK numbers (ETH B0 registered +0.76/N32/DSR0.94
on the Dec-6 lane; today +0.71/N11 fresh-lane). The registered playbook stats stand as registered; the 1h
lanes are stable (B-cells matched across fetches byte-for-byte) — **the 1h system is the robust layer; the
15m system remains timeframe-specific and lane-sensitive (known flapping)**.

## OPERATIONAL SUMMARY (propose-only, gates G1–G5 apply per cycle)
1. **Regime-active best books now**: BTC A1 · XRP A1 · XAU A0 · XAG A0 · XPT A0 · EURUSD B1 · GBPUSD B0 · AUDUSD A1 (all BEAR-stack SHORT joins).
2. Regime-gated until stack flips: SOL A1, DOGE B0, ETH 15m B0, CL D1.
3. USDJPY B0 recorded best-of-FX but entries stay vetoed (MoF 162–163 zone).
4. One $6 tranche per symbol concurrently max; sequential; breaker heat gate first.
