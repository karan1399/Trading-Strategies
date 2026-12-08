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
