# BTC SHORT ENTRY DESIGN — 2026-12-08 14:53Z (propose-only; Antigravity executes)
- **Author**: Arena.ai · Gravitas policy: planning=deep, verification=impact · Gate PASS 14:24Z (1,540 data points)
- **DATA-QUALITY REGISTER (data-quality-checker lens, binding)**:
  - sweep-timing as_of **2026-11-22 22:15Z = 16d STALE** → walls/race REJECTED (>25%-from-spot rule); audit patched this cycle: as_of age now recorded per snapshot (`sweep_as_of_age_min`, `sweep_stale` flags); wall levels carried from the last FRESH reading (14:00–14:26Z) are labeled as such
  - server quant candidates on stale archive lanes (entry 60,623 = +28% vs spot) → REJECTED
  - fresh 15m lane flapped mid-design → V2 geometry parameters carried from 14:26Z fresh lane; recomputed at trigger
  - DOM fresh ✓ (188k/371k ask-heavy 0.51 — flipped from 2.33 bid-heavy at 14:00Z) · OI +$1.96B jump sanity-flagged · funding −0.0036% (negligible carry)
  - spot basis: /api/liq/live 47,256 (fresh) — confluence endpoint price EXCLUDED (stale cache)

## V-A — RESISTANCE SWEEP-REACTION SHORT (primary design)
| Field | Value | Basis |
|---|---|---|
| Zone | **48,400–48,750** | Triple-desk confluence: KuCoin selling zone 48,700–48,800 + ANC 38.2% fib 48,429 + Monday high 48,727; terminal shelf wall 48,364 (fresh@14:00Z, carried) |
| Trigger | 15m close back below **48,300** after tag ≥48,400 (reaction confirmation) | contrarian-setup-gate step-2 reaction rule; never chase INTO the sweep |
| Aggressive alt | sell-limit 48,450–48,550 | accepts sweep-fill risk by design; P_fill = zone-touch odds (last-fresh: 0.31@4h / 0.55@24h — REQUIRES re-verification when sweep-timing recovers) |
| Stop | **49,050** (structural: above 48,972 2nd wall [fresh@14:00Z] + zone top +$300) | clears structure AND widest known shelf |
| Distance | 600 | — |
| TP ladder | **T1 47,160 (2.15R) · T2 47,040 (2.35R) · T3 46,860 (2.65R) · T4 46,650 (3.0R)** | effR ladder; T1 sits in front of the 46,937 long-shelf (fresh@14:00Z) per TP-in-front-of-shelf rule; structural markers: 46,937 → 46,500–46,600 platform → 45,550 (23.6% fib) |
| Size | **0.01 lots BTCUSD = $6.00 risk (cap-exact, lots-DOWN)** | $6 cap; MT5 min lot 0.01 |
| Spread check | $23.45 / 600 = **3.9%** ✓ (≤15%); 1.5×/2× stress ✓ | MT5 live spread 2,345 pts |
| Invalidation | 1H close above 49,050; OR regime flip (weekly close >$50k + ETF inflow streak >2d) | REG-001 suspension triggers |
| Status | **DESIGN-HELD**: breaker ENGAGED (heat $146.79 vs $49.40 cap) + no fresh 1H stack + blackout Dec 9 16:00–21:00 / NVDA 09:30–23:30 | drawable executable window: today <Dec 9 09:30Z or post-CPI Dec 10 14:30Z |

## V-B — REG-001 PULLBACK SHELF SHORT (6× replicated geometry)
- Trigger: 15m pullback INTO 1H-equiv EMA89 zone (|d89| ≤ 1.25 ATR), entry = trigger close
- Geometry: SL **2.2×ATR14(1H-equiv)**, TP 2.15R, **NO BE-lock**, 24h horizon, one leg
- Evidence: 6 independent fresh-window replications (ETH HAC 6.4/4.9/5.1/4.3/6.9/7.0, BTC 4.3/4.7/4.3/4.5/3.7/3.7, DSR 1.00); LONG arms dead ×6
- Live parameters: lane STALE at design time → recomputed at trigger (last-fresh lane px ~47.5k region; V2 stop ≈ 2.2×ATR×2 of 15m)
- Status: **ARMED-B** — registry REG-001; gates: breaker-off, fresh 1H stack, blackout-clear, sweep-first sequencing (post-sweep rejection preferred)

## V-C — FADE-OF-EXTENSION (V4) — REJECTED
Matrix: BTC V4-S +0.17–0.31, HAC 0.1 across all windows → fails battery; not offered (symmetry exploited only where it passes).

## CONTRADICTION SCAN (mechanical, ≥3 families)
- **FOR**: triple-desk zone (narrative) · DOM ask-heavy 0.51 fresh (selling into resistance — flipped from squeeze-favoring bid-heavy, now short-favoring) · 6× V2 replication (matrix) · server preferred=short (direction-only; levels rejected) · BTC −20%/w, corporate supply >1,100 BTC, bear regime
- **AGAINST**: BTC ETF inflow day +$214M (bull flow) · daily RSI 25.29 oversold (chase-down risk; hence resistance-fade design) · breaker ENGAGED · no fresh 1H stack · Glamsterdam Dec 15 event · race/wall feeds STALE (design carries last-fresh labels — a weaker evidence grade, honestly marked)
- **Verdict**: direction family agrees across 3+ layers; timing inputs degraded → design issued with mandatory re-verification conditions, capped below A-grade.

## EXECUTION GATES (all must clear before Antigravity touches this)
1. Breaker: heat ≤ $49.40 cap (currently $146.79) — or explicit operator override on the record
2. Fresh 1H stack verified from a lane <900s (archive 375.6h stale — unchanged)
3. sweep-timing as_of <6h (walls re-verified; STOP must clear the CURRENT widest shelf, not the carried one)
4. Blackout-clear (FOMC Dec 9 16:00–21:00, NVDA 09:30–23:30, CPI Dec 10 12:30–14:30, BoJ Dec 17–18)
5. Narrative clean: no $50k weekly close / ETF-streak flip (suspension triggers)

## STAGED-ENTRY LADDER (added 14:58Z after quant self-audit)
**Granularity reality (quant conclusion)**: BTCUSD min lot 0.01 ≈ $10.01 per 1,000 pt → with the structural 600 pt
stop, ONE 0.01 tranche = the ENTIRE $6 cap. Partial TPs are impossible at 0.01 lots → the ladder becomes a
**SL-RATCHET schedule**, and staging is **SEQUENTIAL** (one $6 tranche at risk at a time) — not concurrent.

### Plan S — sequential, cap-compliant (RECOMMENDED)
| Tranche | Trigger | Size/Stop | Risk | Gate |
|---|---|---|---|---|
| **S-T1** | 15m close <48,300 after tag ≥48,400 (V-A reaction) | 0.01, SL 49,050 (600pt) | $6.00 | G1-G6 below |
| S-T2 add | ONLY when T1 BE-locked AND deep retest ≥48,450 AND fresh walls | 0.01, SL 49,050 | $6.00 (T1=$0) | walls as_of <6h |
| S-T3 add | REG-001 pullback into EMA89 zone, fresh lane | 0.01, SL 2.2×ATR×2 | $6.00 only if ≤600pt | fresh lane required |
**SL-RATCHET (replaces TP partials at min-lot granularity)**: +0.8R (≤47,770) → SL 48,460 (BE, risk $0) ·
+1.5R (≤47,550) → SL 47,750 (locks +1.17R) · T1 47,160 → SL 47,700 · T2 47,040 → SL 47,160 (2.15R locked) ·
T3 46,860 → SL 47,040 · T4 46,650 → SL 46,860 (final +3.0R).
**Aggregate heat**: never more than $6 at risk; realized ratchets fund subsequent tranches.

### Plan O — concurrent 3-tranche (LISTED FOR COMPLETENESS, NOT RECOMMENDED)
3 × 0.01 = **$18 = 3× the cap** → requires explicit operator override + breaker-off + fresh stack + fresh
sweep-timing. Violates pre-trade-discipline-gate as standing state; only viable on explicit instruction.

## QUANT SELF-AUDIT — GAP REGISTER (what the original qualification missed)
| Gap | Status |
|---|---|
| V-A sweep-reaction trigger never walk-forward tested (6× was generic V2) | **CLOSED-GATED**: auto-watcher armed (`v-a-replay-watcher`), runs fixed-level + pattern-level replays on the next fresh lane → **new G6: N≥6, EV>0, HAC>0.5, DSR≥0.50 required before S-T1** |
| Orderflow params not integrated | **CLOSED**: Kyle λ **0.0299 bps/100k** (deep liquidity — supports market-order T1 fills), σCc 0.345%/bar, funding −0.0036% (negative = shorts RECEIVE — carry tailwind); roll-spread 0.0 bps = degenerate estimator → sanity-flagged; hurst/vr4 fields empty in payload → partial UNAVAILABLE |
| P_fill for reaction variant | folded into G6 replay output |
| MC for exact ladder | replay R-distribution = empirical bootstrap (server pWin: direction-only, levels rejected as stale) |
| Raw VPIN / taker% / cum-delta | **HONEST UNAVAILABLE**: footprint kline-only proxy; VPIN lives only inside sleeve S27 gates, not exposed as raw feed |
| 4H macro stack | archive stale (375.6h) — G2 covers via fresh 1H requirement |

## EXECUTION GATES (final, ALL must clear)
G1 breaker-off (heat ≤$49.40) or explicit override · G2 fresh 1H stack <900s · G3 sweep-timing as_of <6h +
walls re-verified · G4 blackout-clear (FOMC Dec 9 16:00-21:00, NVDA 09:30-23:30, CPI Dec 10 12:30-14:30,
BoJ Dec 17-18) · G5 narrative clean (no $50k weekly close / ETF-streak flip) · **G6 V-A replay PASS**
(auto-watcher, results at /tmp/vA_replay_results.json).
