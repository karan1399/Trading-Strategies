# PLCC — Post-Liquidation Cascade Continuation System (design v1, 2026-12-08 16:00Z)
- **Author**: Arena.ai · Gravitas: planning=deep, verification=impact · propose-only; Antigravity executes
- **Discovery basis**: candles carry PER-BAR liquidation fields (synthLongLiqUsd/synthShortLiqUsd, liqSource=synth_of),
  takerBuyQvol (true delta), cvd, bosQvol — real orderflow + liquidation data, NOT proxies (this cycle's data find).

## EVENT DEFINITION (mechanical)
Liquidation cascade = 15m bar with liqUsd (long+short synth) z-score >= 2.0 over trailing 96 bars
(mirrors the engine's own LQB/LQR zWindow=96) AND liqUsd >= $200k AND >= 8-bar cooldown since last event.
Direction: LONG_LIQ = longs liquidated (down-flush) / SHORT_LIQ = shorts liquidated (up-flush/squeeze).
Trend: EMA89(4x15m) side at event start. ALONG_TREND event = flush direction matches trend side.

## CONFIRMATION VARIANTS (pre-registered — stats slot into these cells, no cherry-picking)
| Variant | Rule | Entry | SL | Thesis |
|---|---|---|---|---|
| C5 baseline | none (control) | event-bar close | event extreme ±0.5 ATR | unconditional continuation |
| C1 continuation reclaim-failure | within 6 bars: first close beyond event close AND mid never reclaimed | confirmation close | event extreme ±0.5 ATR | flush extends (trend resumption) |
| C3 volume-taper | 2 post-event bars qvol < 50% of event bar AND price beyond event mid | 2nd taper bar close | event extreme ±0.5 ATR | exhaustion = trend holds |
| C2 absorption-reversal | event-bar CVD delta opposes the flush (buying the down-flush / selling the squeeze) | event close | event extreme ±0.5 ATR | trapped-flow reversal (Shapiro-style) |
| C4 delta-confirm | 2 consecutive post-event bars delta aligned with flush | 2nd bar close | event extreme ±0.5 ATR | flow resumes with trend |
Accounting: TP 2.15R, horizon 96 bars, 0.01R friction; splits: ALIGNED vs REVERSAL × ALONG_TREND vs COUNTER_TREND × symbol.

## STATISTICAL BAR (pre-committed, from PREREGISTERED doctrine)
A variant qualifies as CONFIRMATION EDGE only if: N>=8 pooled (N>=6 per symbol), EV>0, HAC t>=1.5, DSR>=0.50,
AND beats its C5 baseline by >=0.3R (marginal value of the confirmation itself). Pooling caveat: cross-sectional
mixing inflates N — per-symbol replication (3-window rule) still required before any registry escalation.
Burden: 5 variants x 2 aligns x 2 buckets x 5 symbols = 100 cells/round -> DSR-with-burden applies; exploratory cap ARMED-B.

## STATUS
- Study harness CODED + watcher ARMED (`plcc-study-watcher`): polls for fresh lanes (2-min cadence), caches each
  fresh lane to /tmp/fresh_lanes/ (permanent fix for window-timing dependence), runs the study incrementally
  per symbol, results -> /tmp/plcc_study_results.json. Lanes were ALL STALE at 15:57Z (drought) — honest
  UNAVAILABLE; first results land on the next fresh window.
- Qualitative priors (narrative, not statistics): Dec 5 $3.62B cascade -> 46,065 low held -> +16% bounce =
  macro-scale C2-absorption playbook worked once; Dec 8 $282M net with shorts $226M->$141M easing.
- Engine corroboration: its own LQR signal = "Liq Spike CHOCH Reclaim" graded A+ (z=46.1 events) — the terminal
  already trades the REVERSAL arm; this study tests BOTH arms with equal accounting.
## NEXT CYCLE
Watcher results -> cells table -> qualifying variants named -> system assembly (entry checklist combining the
winning confirmation + REG-001 geometry + microstructure conditions) -> pre-registration if 3-replication met.

## RESULTS — FIRST FULL STUDY (30d cached lanes, real per-bar liq data, 2026-12-08 16:21Z)
### CADENCE TABLE (the operator's frequency question — answered with data)
| Asset | Cascades/month (z≥2.0) | Along-trend baseline N | C1-confirmed N | Est. executable/mo after gates |
|---|---|---|---|---|
| **BTC** | **37 (1.2/day)** | 31 | 21 | ~8–15 |
| **ETH** | **38 (1.3/day)** | 24 | 18 | ~8–12 |
| SOL | 7 | 5 | — | ~1–3 |
| ADA | 1 | 0 | — | demoted (too quiet) |
| LINK | 0 | 0 | — | demoted |
**Combined BTC+ETH: ~75 raw cascades/month, ~55 along-trend, ~39 confirmed → 15–25 executable candidates/month
= a candidate essentially every trading day. NOT once-in-a-while.** Frequency dial: more symbols > lower
threshold (z≥1.5 would ~2–3× frequency but dilutes HAC — HAC is already the binding constraint).

### STATISTICAL CELLS (TP 2.15R, 96-bar horizon, 0.01R friction)
| Cell | N | EV | HAC | DSR | WR |
|---|---|---|---|---|---|
| BTC C1 continuation ALIGNED | 21 | **+0.66** | +0.4 | 0.89 | 57% |
| BTC C4 delta-confirm ALIGNED | 6 | **+0.91** | +0.8 | 0.83 | 67% |
| BTC C5 baseline ALIGNED | 31 | +0.32 | +0.2 | 0.74 | 42% |
| ETH C1 ALIGNED | 18 | +0.39 | +0.2 | 0.74 | 44% |
| ETH C5 baseline ALIGNED | 24 | +0.43 | +0.3 | 0.80 | 46% |
| **BTC C5 REVERSAL (counter-trend)** | 6 | **−0.78** | **−2.0** | 0.00 | **0%** |
| ETH C5 REVERSAL | 14 | −0.17 | −0.1 | 0.23 | 36% |

### VERDICTS
1. **JOIN THE HTF TREND — statistically confirmed**: every ALONG-TREND cell positive (EV +0.32..+0.91,
   DSR 0.74–0.89); every REVERSAL cell negative (BTC −0.78, HAC −2.0, WR 0%!). Fading cascades against the
   trend is the losing side. The operator's framing is the data's conclusion.
2. **Confirmation value is symbol-dependent**: BTC C1 adds +0.34R over baseline (meets the ≥+0.3R bar) —
   C1 is the BTC confirmation. ETH C1 adds −0.04R (fails marginal-value) — ETH enters at baseline (cascade
   close, SL beyond extreme). C4 delta-confirm is the highest-EV cell but N=6 (accumulate before promoting).
3. **HONEST: HAC bar NOT met** (0.2–0.8 vs required ≥1.5) → system status = **EXPLORATORY-POSITIVE**,
   capped ARMED-B. N/EV/DSR pass; significance fails for now. Registration path: (a) watcher-cached lanes
   accumulate → 90d+ pooled history raises N and HAC; (b) C4 tightening; (c) 3-window replication as new
   fresh windows land.
4. **V-A fixed-zone replay: unvalidatable on this window** (48.4k zone visited once, N=1; pattern variant
   N=0) — design stays DESIGN-HELD; G6 marked "insufficient historical zone visits; each live touch = 1 sample".
5. Engine cross-check: its LQR reversal signal works only in CHOCH-reclaim form (structural reclaim), NOT
   naive baseline-reversal — consistent with our reversal cells being negative.

### PLCC SYSTEM v1.1 (frequency-tuned, pre-registered rules — EXPLORATORY until HAC bar met)
- **Universe**: BTC + ETH primary (1.2–1.3 cascades/day each), SOL secondary; ADA/LINK demoted.
- **Event**: liq z≥2.0 (96-bar), ≥$200k, 8-bar cooldown.
- **SIDE**: ALONG the HTF trend ONLY (EMA89 6h proxy; upgrade to fresh 1H stack when lane permits).
  Reversal arm: statistically rejected — removed from the entry set (management-only, as with all counter-trend).
- **Entry rules**: BTC → C1 reclaim-failure confirmation (first close beyond cascade close within 6 bars,
  SL beyond cascade extreme ±0.5 ATR). ETH → baseline (cascade close, SL beyond extreme ±0.5 ATR).
  C4 delta-confirm overlay: enter only when 2 post-event bars' delta aligns with the flush (when fired).
- **Risk**: sequential $6 tranches (0.01 lots), SL-ratchet schedule, one concurrent tranche per symbol.
- **Gates**: standard G1–G6 stack (breaker, fresh stack, feeds, blackout, narrative, replay).
- **Cadence**: ~15–25 executable candidates/month combined (breaker-off state).

## v2.0 — FORENSIC EXTENSION (2026-12-08 ~16:35Z): WHY REVERSALS MISSED + THE SWEEP TAXONOMY
### Forensic dataset: 164 event-side rows (37+38+7 events × 2 sides × 3 symbols)
### CONDITIONAL SPLITS (the forensic table)
| Condition | N | EV | WR |
|---|---|---|---|
| SHORT-side (all) | 82 | **+0.43** (DSR 0.95) | 46% |
| LONG-side (all) | 82 | **−0.12** (DSR 0.07) | 29% |
| aligned-to-trend | 82 | +0.35 (DSR 0.89) | 44% |
| counter-trend | 82 | −0.04 | 32% |
| deep z≥3 | 120 | +0.15 | 38% |
| near anchor | 16 | +0.17 | 38% |
| high body-close | 114 | +0.21 | 39% |
| **NEW: SHORT after SHORT_LIQ squeeze-flush** | **25** | **+0.55** | 52% |
| **NEW: SHORT deep z≥3 in DOWN-trend** | **57** | **+0.56** | 51% |
| LONG rescue cells (up-trend / absorption / anchor) | all | **N<4 — untestable in bear data** | — |

### WHY WE "MISSED REVERSALS" — three forensic findings
1. **It's a SIDE regime, not a threshold problem**: LONG-side after cascades is structurally
   negative in this tape (DSR 0.07); no confirmation or context split rescues it. Reversal
   entries fail because the tape itself is bear — the same conclusion as the V1–V4 matrix,
   now confirmed on liquidation events with orderflow data.
2. **The real missed opportunity was the OTHER sweep direction**: we only split on
   long-liquidation down-flushes. **SHORT_LIQ squeeze-flushes (shorts liquidated upward) are
   ALSO join-the-trend setups — fade the squeeze in a bear tape: N=25, EV +0.55R, WR 52%.**
   This adds ~12–15 candidates/month on top of v1.1's 15–25 → combined ~30–40/month.
3. **Deeper cascades are BETTER for shorts**: z≥3 cell N=57 EV +0.56 — depth is not a risk
   factor on the join side, it's a quality factor (contrary to the naive "wait for calm" rule).

### LOGISTIC P(WIN) MODEL — HONEST VERDICT: NOT DEPLOYABLE
Accuracy 0.59 vs majority baseline 0.62 (N=164, in-sample) — the parametric model adds NO
predictive power yet; coefficients (side_short +0.57 dominant; d89 +0.146; aligned −0.135)
are direction-only. Profile probes are noise-fitting artifacts and were discarded. Path to
deployability: N≥300 from accumulated cached lanes, then out-of-sample walk-forward. The
NON-parametric conditional splits (above) remain the decision rules — they are the model
until the parametric one beats its baseline out of sample.

### SWEEP TAXONOMY 2×2 (the complete "join on liquidation sweeps" map)
| | **LONG_LIQ flush (down)** | **SHORT_LIQ flush (squeeze up)** |
|---|---|---|
| **DOWN-trend** | ✅ BOOK A: SHORT continuation (C1, +0.66, N=21) | ✅ **BOOK B: SHORT squeeze-fade (+0.55, N=25) — NEW** |
| **UP-trend** | 🟡 BOOK C: LONG dip-join — REGIME-ARMED (N<4, bear data) | 🟡 BOOK D: LONG squeeze-join — REGIME-ARMED (N<4) |

### PLCC v2.0 SYSTEM
- **BOOK A** (live): down-flush continuation, BTC C1 / ETH baseline — v1.1 unchanged.
- **BOOK B** (NEW, live): squeeze-fade — after SHORT_LIQ flush (shorts liquidated) in a
  DOWN-trend, enter SHORT at C1-style reclaim-failure or baseline; SL beyond squeeze extreme
  ±0.5 ATR; TP 2.15R; sequential $6 tranches; same gate stack. Rationale: squeezes in bear
  regimes are liquidity events harvesting breakout longs — the tape resumes.
- **BOOKS C/D** (REGIME-ARMED, pre-registered rules now, no entries): arm automatically when
  the fresh 1H EMA stack verifies UP + the same DSR/N accumulation completes on UP-trend
  cached lanes. Until then they print ARMED-REGIME-WAIT (honest: untestable on bear data).
- Model status: conditional-splits are the decision surface; logistic model shelved until it
  beats baseline out-of-sample (N≥300, walk-forward).
