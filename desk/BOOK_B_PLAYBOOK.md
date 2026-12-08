# BOOK B PLAYBOOK — Operator's Own System, Operationalized (2026-12-08 ~16:45Z)
- **Author**: Arena.ai · propose-only; Antigravity executes
- **Operator's rule (verbatim intent)**: trend DOWN on 1H + 4H EMA89/233 → wait for SHORTS getting
  liquidated (the opposite liquidation sweep — shorts squeezed upward) → join the mean-reversion move
  = enter SHORT along the HTF trend.

## HTF STACK — availability honesty
| Leg | Status on 30d×15m lanes |
|---|---|
| 1H EMA89 | ✅ computed (356-bar EMA on 15m) |
| 1H EMA233 | ✅ computed (932-bar EMA on 15m) |
| 4H EMA89 | ✅ proxy (560-bar EMA on 15m ≈ 4H89 over ~14d of 4H bars) |
| 4H EMA233 | ❌ UNAVAILABLE (needs ~39d of 4H bars = 3,728×15m) — arms automatically once cached lanes reach 90d |
**Bear stack (strict)**: close < 1H-EMA89 < 1H-EMA233 **and** close < 4H89-proxy.

## EVENT (the opposite sweep)
SHORT-liquidation squeeze: synthShortLiqUsd z-score ≥ 2.0 over trailing 96 bars, ≥ $150k, 8-bar cooldown.
Sweep-strict variant (tracked, not yet gated): event high > prior 24-bar high (true stop-hunt above).

## ENTRY RULES (symbol-specific — measured, not assumed)
- **ETH**: enter at cascade close (baseline). SL = squeeze extreme + 0.5 ATR. TP 2.15R.
- **BTC**: REQUIRE reclaim-failure confirmation (within 6 bars: close back below the pre-event 4-bar mean).
  Same SL/TP. (BTC naive baseline = flat +0.01 — the confirmation is what makes BTC tradeable.)
- **SOL**: baseline (N=9 — secondary, smaller size only).

## RESULTS (30d cached lanes, real per-bar synth liquidation data)
| Cell | N | EV | HAC | DSR | WR |
|---|---|---|---|---|---|
| **ETH B0 baseline bear-strict** | **32** | **+0.76** | +0.5 | **0.94** | **56%** |
| ETH B1 reclaim-fail | 15 | +0.54 | +0.3 | 0.81 | 53% |
| ETH B1 bear + true-sweep | 4 | +1.64 | n.m. | n.m. | 100% ⚠ tiny N |
| BTC B1 reclaim-fail bear-strict | 12 | +0.44 | +0.4 | 0.75 | 42% |
| BTC B0 baseline | 29 | +0.01 | 0.0 | 0.31 | 34% → **do not trade BTC without B1** |
| SOL B0 bear-strict | 7 | +0.79 | +0.8 | 0.75 | 57% |

## CADENCE (the operator's frequency requirement)
- ETH: 32 squeezes/30d ≈ **1.1 candidates/day** (all in bear stack this month)
- BTC: 29 squeezes/30d ≈ 1.0/day raw → **~2.8/week after B1 confirmation**
- SOL: ~1.5/week secondary
- **Combined executable ≈ 18–25/month** — daily-workflow cadence, not once-in-a-while.

## GRADING (criteria pipeline)
- Layer 1: N ✓ (32/29/12), EV ✓, DSR ✓ (0.75–0.94) — **HAC 0.3–0.8 < 1.5 ✗** → **EXPLORATORY-POSITIVE,
  capped ARMED-B** (unchanged verdict; registration path = cache accumulation to 90d+ + 3-window replication).
- Layer 2 gates at trigger: G1 breaker-off (heat ≤ $49.40) · G2 fresh 1H stack < 900s (upgrades the proxy
  legs to real) · G3 feeds fresh · G4 blackout-clear · G5 narrative clean (squeeze-fade SUSPENDS on $50k
  weekly close / ETF-streak flip — a real bull regime makes squeezes continuations, not fades) · G6 n/a.

## RISK
Sequential $6 tranches (0.01 lots), one per symbol concurrently max; SL-ratchet schedule
(+0.8R → BE · +1.5R → lock +1.17R · 47,160/47,040/46,860/46,650 rungs for BTC; ETH equivalents by ATR).
Time-stop note: funding carry — during squeezes funding spikes positive (shorts get PAID) — favorable carry
for this playbook's holding window.

## TRACKED UPGRADE HYPOTHESIS
Sweep-strict subset (ETH N=4 +1.64) — accumulate; when N≥10 with DSR≥0.50, promote true-sweep to a
required gate (it would cut cadence ~4× but raise quality — operator's call at that point).
